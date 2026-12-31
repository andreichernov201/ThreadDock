"""Index visible capture times; ciphertext remains the only source of content."""

import hmac
import json
import secrets
import sqlite3
from collections import OrderedDict

from prototypes.private_vault.deferred_media import SCHEMA as RETRY_SCHEMA

_BOOT = secrets.token_bytes(32)

# Store decreasing sort components as negatives, so all three fields use an
# ascending tuple seek and the primary record ID is a deterministic tie breaker.
TIMELINE_SCHEMA = """
CREATE TABLE private_vault_page_order (
 vault_id TEXT NOT NULL, record_id TEXT NOT NULL, event_key INTEGER NOT NULL DEFAULT 0,
 sequence_key INTEGER NOT NULL DEFAULT 0, visible INTEGER NOT NULL DEFAULT 1 CHECK(visible IN (0,1)),
 proof BLOB, proof_until INTEGER,
 CHECK((proof IS NULL)=(proof_until IS NULL)),
 PRIMARY KEY (vault_id,record_id),
 FOREIGN KEY (vault_id,record_id) REFERENCES private_vault_records_v2(vault_id,record_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;
CREATE INDEX private_vault_page_seek ON private_vault_page_order(vault_id,event_key,sequence_key,record_id)
 WHERE visible=1;
CREATE INDEX private_vault_proof_expiry ON private_vault_page_order(proof_until) WHERE proof IS NOT NULL;
CREATE TABLE private_vault_view_revision (
 vault_id TEXT PRIMARY KEY REFERENCES private_vaults(vault_id) ON DELETE CASCADE, revision INTEGER NOT NULL, revoked INTEGER NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TRIGGER private_vault_page_new AFTER INSERT ON private_vault_records_v2 BEGIN
 INSERT INTO private_vault_page_order(vault_id,record_id) VALUES(NEW.vault_id,NEW.record_id);
END;
CREATE TRIGGER private_vault_page_live AFTER INSERT ON private_vault_live_history BEGIN
 UPDATE private_vault_page_order SET event_key=-NEW.changed_at,sequence_key=-NEW.position,visible=NEW.retained
 WHERE vault_id=NEW.vault_id AND record_id=NEW.record_id;
END;
CREATE TRIGGER private_vault_page_promote AFTER UPDATE OF retained ON private_vault_live_history
 WHEN OLD.retained!=NEW.retained BEGIN
 UPDATE private_vault_page_order SET visible=NEW.retained WHERE vault_id=NEW.vault_id AND record_id=NEW.record_id;
END;
CREATE INDEX private_vault_owner_deadline ON private_vault_records_v2(vault_id,expires_at)
 WHERE expires_at IS NOT NULL;
"""


def _revision_triggers():
    # Keep one cheap revision per vault. Never invalidate another owner's cache.
    bump = """INSERT INTO private_vault_view_revision
    SELECT vault_id,1,{revoked} FROM private_vaults WHERE vault_id={alias}.vault_id
    ON CONFLICT(vault_id) DO UPDATE SET revision=revision+1,revoked=revoked+excluded.revoked;"""
    return "".join(
        f"CREATE TRIGGER private_vault_stamp_{label}_{action.split()[0]} AFTER {action} ON {table} BEGIN "
        + bump.format(
            alias="OLD" if action == "DELETE" else "NEW", revoked=int(action != "INSERT" and label != "order")
        )
        + " END;\n"
        for label, table, actions in (
            ("record", "private_vault_records_v2", ("INSERT", "DELETE", "UPDATE")),
            ("order", "private_vault_page_order", ("UPDATE OF event_key,sequence_key,visible",)),
            ("file", "private_vault_attachments", ("INSERT", "DELETE", "UPDATE")),
            ("account", "private_vaults", ("UPDATE",)),
        )
        for action in actions
    )


TIMELINE_SCHEMA += _revision_triggers() + RETRY_SCHEMA


def populate_v1(db: sqlite3.Connection) -> None:
    db.execute("""INSERT INTO private_vault_media_usage
        SELECT vault_id,sum(ciphertext_size) FROM private_vault_attachments GROUP BY vault_id""")
    db.execute("""INSERT INTO private_vault_page_order(vault_id,record_id,event_key,sequence_key,visible)
        SELECT r.vault_id,r.record_id,-coalesce(h.changed_at,0),-coalesce(h.position,0),coalesce(h.retained,1)
        FROM private_vault_records_v2 r LEFT JOIN private_vault_live_history h USING(vault_id,record_id)""")


def upgrade_order(db: sqlite3.Connection) -> None:
    from prototypes.private_vault.backup import _prototype_schema, _schema

    current = _schema(db)
    if current == _prototype_schema():
        return
    if current != _prototype_schema(legacy=True):
        raise ValueError("Unexpected Vault schema before timeline upgrade")
    # DDL, population and compatibility marker commit together before intake opens.
    try:
        db.executescript("BEGIN IMMEDIATE;\n" + TIMELINE_SCHEMA)
        populate_v1(db)
        db.commit()
    except BaseException:
        db.rollback()
        raise


# Delta state is local to the running SQLite connection. Main database schema
# and old backups are unchanged; restart/external writer invalidate old cursors.
_DELTA_LIMIT = 8192
_MARK_LIMIT = 4096
_marks = OrderedDict()


class DeltaUnavailable(ValueError):
    """The client must rescan from a fresh revision."""


def _delta_clock(db):
    nonce = db.execute("SELECT name FROM temp.sqlite_schema WHERE name='td_delta_instance'").fetchone()
    if nonce is None:
        if db.in_transaction:
            raise DeltaUnavailable()
        db.execute("SAVEPOINT td_delta_initialize")
        try:
            db.execute("CREATE TEMP TABLE td_delta_instance(token TEXT NOT NULL)")
            db.execute("INSERT INTO td_delta_instance VALUES(?)", (secrets.token_hex(16),))
            db.execute("""CREATE TEMP TABLE td_delta_rows(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id TEXT NOT NULL, record_id TEXT NOT NULL, kind TEXT NOT NULL)""")
            db.execute("CREATE INDEX temp.td_delta_owner ON td_delta_rows(vault_id,seq)")
            db.execute("CREATE INDEX temp.td_delta_record ON td_delta_rows(vault_id,record_id,seq)")
            for label, action, table, column, kind in (
                ("record", "INSERT", "private_vault_records_v2", "record_id", "'insert'"),
                (
                    "order",
                    "UPDATE OF event_key,sequence_key,visible",
                    "private_vault_page_order",
                    "record_id",
                    "CASE WHEN OLD.visible=1 AND NEW.visible=0 THEN 'hide' ELSE 'order' END",
                ),
                ("file", "INSERT", "private_vault_attachments", "parent_id", "'file'"),
            ):
                db.execute(f"""CREATE TEMP TRIGGER td_delta_{label} AFTER {action} ON main.{table} BEGIN
                    INSERT INTO td_delta_rows(vault_id,record_id,kind) VALUES(NEW.vault_id,NEW.{column},{kind});
                    DELETE FROM td_delta_rows WHERE seq<=last_insert_rowid()-{_DELTA_LIMIT};
                    END""")
            db.execute("RELEASE td_delta_initialize")
        except BaseException:
            db.execute("ROLLBACK TO td_delta_initialize")
            db.execute("RELEASE td_delta_initialize")
            raise
    instance = db.execute("SELECT token FROM temp.td_delta_instance").fetchone()[0]
    version = db.execute("PRAGMA data_version").fetchone()[0]
    sequence = db.execute("SELECT seq FROM temp.sqlite_sequence WHERE name='td_delta_rows'").fetchone()
    return instance, version, sequence[0] if sequence else 0


def _remember(revision, erasure, vault, owner, clock):
    key = clock[0], revision
    _marks[key] = erasure, vault, owner, clock[2]
    _marks.move_to_end(key)
    if len(_marks) > _MARK_LIMIT:
        _marks.popitem(last=False)


def delta_bounds(db, owner, mode, now, base, target, vault):
    current = account_revision(db, owner, mode, now)
    if target != current["timeline_revision"]:
        raise DeltaUnavailable()
    instance, _, end = _delta_clock(db)
    saved = _marks.get((instance, base))
    if not saved or saved[:3] != (current["timeline_erasure_revision"], vault, owner):
        raise DeltaUnavailable()
    start = saved[3]
    if end < start or end - start > _DELTA_LIMIT:
        raise DeltaUnavailable()
    # An existing visible record disappearing is not an additive change. When
    # a brand-new hidden initial is inserted, its insert+hide are both in the
    # same committed journal window and there was no old visible contribution.
    if db.execute(
        """SELECT 1 FROM temp.td_delta_rows h WHERE h.vault_id=?
        AND h.seq>? AND h.seq<=? AND h.kind='hide'
        AND NOT EXISTS(SELECT 1 FROM temp.td_delta_rows i WHERE i.vault_id=h.vault_id
            AND i.record_id=h.record_id AND i.seq>? AND i.seq<h.seq AND i.kind='insert')
        LIMIT 1""",
        (vault, start, end, start),
    ).fetchone():
        raise DeltaUnavailable()
    return start, end


def account_revision(db, owner: int, mode, now: int) -> dict:
    if db.in_transaction:
        raise DeltaUnavailable()
    ordinary = bool(mode[0] if isinstance(mode, tuple) else mode)
    for _ in range(3):
        before = _delta_clock(db)
        row = db.execute(
            """SELECT v.vault_id,v.key_epoch,v.consent_epoch,coalesce(u.revision,0),coalesce(u.revoked,0),
            (SELECT max(expires_at) FROM private_vault_records_v2 WHERE vault_id=v.vault_id AND expires_at<=?),
            (SELECT min(expires_at) FROM private_vault_records_v2 WHERE vault_id=v.vault_id AND expires_at>?),
            NOT EXISTS (SELECT 1 FROM private_vault_page_order o WHERE o.vault_id=v.vault_id AND visible=1 AND event_key=0)
            FROM private_vaults v LEFT JOIN private_vault_view_revision u USING(vault_id) WHERE owner_id=?""",
            (now, now, owner),
        ).fetchone()
        media_expired, media_deadline = db.execute(
            """SELECT max(CASE WHEN a.expires_at<=? THEN a.expires_at END),
            min(CASE WHEN a.expires_at>? THEN a.expires_at END)
            FROM private_vault_attachments a JOIN private_vaults v ON v.vault_id=a.vault_id WHERE v.owner_id=?""",
            (now, now, owner),
        ).fetchone()
        clock = _delta_clock(db)
        if before == clock:
            break
    else:
        raise DeltaUnavailable()
    if row is None:
        return {
            "timeline_revision": None,
            "timeline_erasure_revision": None,
            "timeline_valid_until": None,
            "timeline_order_complete": True,
            "ordinary": ordinary,
        }
    vault, epoch, consent, revision, revoked, expired, deadline, complete = row
    deadlines = [value for value in (deadline, media_deadline) if value is not None]
    deadline = min(deadlines) if deadlines else None

    def stamp(purpose, counter):
        data = (purpose, owner, vault, epoch, consent, mode, counter, expired, media_expired, *clock[:2])
        return hmac.digest(_BOOT, json.dumps(data, separators=(",", ":")).encode(), "sha256").hex()

    current, erasure = stamp("all", revision), stamp("revoke", revoked)
    _remember(current, erasure, vault, owner, clock)
    return {
        "timeline_revision": current,
        "timeline_erasure_revision": erasure,
        "timeline_valid_until": deadline,
        "timeline_order_complete": bool(complete),
        "ordinary": ordinary,
    }


def _preview_sizes(db):
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='private_vault_media_thumbs'").fetchone():
        return (
            "LEFT JOIN private_vault_media_thumbs t ON (t.vault_id,t.child_id)=(a.vault_id,a.record_id)",
            "coalesce(length(t.ciphertext),0)",
        )
    return "", "0"


def history_counter_errors(db):
    join, preview = _preview_sizes(db)
    return db.execute(f"""SELECT count(*) FROM private_vault_live_history h
        JOIN private_vault_records_v2 r USING(vault_id,record_id)
        LEFT JOIN (
            SELECT a.vault_id,a.parent_id,count(*) AS n,sum(a.ciphertext_size+{preview}) AS size
            FROM private_vault_attachments a {join} GROUP BY a.vault_id,a.parent_id
        ) a ON (a.vault_id,a.parent_id)=(h.vault_id,h.record_id)
        WHERE h.objects!=1+coalesce(a.n,0) OR h.ciphertext_bytes!=length(r.ciphertext)+coalesce(a.size,0)
    """).fetchone()[0]


def before_attachment_erasure(db, *, key=None, expires_through=None):
    """Correct surviving parent counters in the transaction removing selected children."""
    if key is not None and expires_through is None:
        where, values = "(a.vault_id,a.record_id)=(?,?)", key
    elif key is None and type(expires_through) is int:
        where, values = "a.expires_at<=?", (expires_through,)
    else:
        raise ValueError("Invalid attachment erasure accounting")
    join, preview = _preview_sizes(db)
    db.execute(
        f"""WITH removed AS MATERIALIZED(
        SELECT a.vault_id,a.record_id,a.parent_id FROM private_vault_attachments a WHERE {where}
    ), parents AS (
        SELECT DISTINCT vault_id,parent_id FROM removed
    ), remaining AS (
        SELECT p.vault_id,p.parent_id,count(a.record_id) AS n,
            coalesce(sum(a.ciphertext_size+{preview}),0) AS size
        FROM parents p LEFT JOIN private_vault_attachments a
            ON (a.vault_id,a.parent_id)=(p.vault_id,p.parent_id)
            AND NOT EXISTS(SELECT 1 FROM removed r WHERE (r.vault_id,r.record_id)=(a.vault_id,a.record_id))
        {join} GROUP BY p.vault_id,p.parent_id
    )
    UPDATE private_vault_live_history AS h SET objects=1+u.n,
        ciphertext_bytes=length(r.ciphertext)+u.size
    FROM remaining u JOIN private_vault_records_v2 r ON (r.vault_id,r.record_id)=(u.vault_id,u.parent_id)
    WHERE (h.vault_id,h.record_id)=(u.vault_id,u.parent_id)""",
        values,
    )


def consistent(db: sqlite3.Connection) -> bool:
    # Called only by offline inventory. Never repair records based on an index.
    from archive.private_vault import HPKE_MAGIC

    if db.execute(
        """SELECT 1 FROM private_vault_media_thumbs WHERE substr(ciphertext,1,?)!=? LIMIT 1""",
        (len(HPKE_MAGIC), HPKE_MAGIC),
    ).fetchone():
        return False
    if db.execute("""WITH sizes AS (
        SELECT vault_id,ciphertext_size AS n FROM private_vault_attachments UNION ALL
        SELECT vault_id,length(ciphertext) FROM private_vault_media_thumbs),
        totals AS (SELECT vault_id,sum(n) AS bytes FROM sizes GROUP BY vault_id)
        SELECT 1 FROM private_vaults v LEFT JOIN totals t USING(vault_id)
        LEFT JOIN private_vault_media_usage u USING(vault_id)
        WHERE coalesce(t.bytes,0)!=coalesce(u.bytes,0) LIMIT 1""").fetchone():
        return False
    return (
        db.execute("""SELECT 1 FROM private_vault_records_v2 r
        LEFT JOIN private_vault_page_order o USING(vault_id,record_id)
        LEFT JOIN private_vault_live_history h USING(vault_id,record_id)
        WHERE o.record_id IS NULL OR o.visible!=coalesce(h.retained,1)
          OR o.event_key>0 OR o.sequence_key>0
          OR (h.record_id IS NOT NULL AND o.event_key!=-h.changed_at)
          OR (o.proof IS NOT NULL AND (h.record_id IS NULL OR h.kind='deleted'
              OR o.proof_until!=h.context_until OR length(o.proof)!=84))
        LIMIT 1""").fetchone()
        is None
    )
