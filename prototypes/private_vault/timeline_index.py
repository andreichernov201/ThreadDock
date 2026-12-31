"""Index visible capture times; ciphertext remains the only source of content."""

import hmac
import json
import secrets
import sqlite3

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


def account_revision(db, owner: int, mode, now: int) -> dict:
    row = db.execute(
        """SELECT v.vault_id,v.key_epoch,v.consent_epoch,coalesce(u.revision,0),coalesce(u.revoked,0),
        (SELECT max(expires_at) FROM private_vault_records_v2 WHERE vault_id=v.vault_id AND expires_at<=?),
        (SELECT min(expires_at) FROM private_vault_records_v2 WHERE vault_id=v.vault_id AND expires_at>?),
        NOT EXISTS (SELECT 1 FROM private_vault_page_order o WHERE o.vault_id=v.vault_id AND visible=1 AND event_key=0)
        FROM private_vaults v LEFT JOIN private_vault_view_revision u USING(vault_id) WHERE owner_id=?""",
        (now, now, owner),
    ).fetchone()
    if row is None:
        return {
            "timeline_revision": None,
            "timeline_erasure_revision": None,
            "timeline_valid_until": None,
            "timeline_order_complete": True,
            "ordinary": bool(mode),
        }
    vault, epoch, consent, revision, revoked, expired, deadline, complete = row

    def stamp(purpose, counter):
        data = (purpose, owner, vault, epoch, consent, mode, counter, expired)
        return hmac.digest(_BOOT, json.dumps(data, separators=(",", ":")).encode(), "sha256").hex()

    return {
        "timeline_revision": stamp("all", revision),
        "timeline_erasure_revision": stamp("revoke", revoked),
        "timeline_valid_until": deadline,
        "timeline_order_complete": bool(complete),
        "ordinary": bool(mode),
    }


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
