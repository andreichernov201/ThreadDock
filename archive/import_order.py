"""Recover old import clocks from owner-scoped Core row IDs, never message bodies."""

import hmac
from uuid import UUID


def source_key(author_key, vault):
    return hmac.digest(author_key, b"ThreadDock/import/v2/" + vault.encode(), "sha256")


def source_identity(key, kind, source_id):
    return UUID(bytes=hmac.digest(key, f"{kind}/{source_id}".encode(), "sha256")[:16], version=4).hex


def backfill_import_order(core, vault_db, author_key):
    owners = vault_db.execute("""SELECT v.owner_id,v.vault_id FROM private_vaults v
        JOIN private_vault_imports i ON v.vault_id=i.vault_id WHERE EXISTS
         (SELECT 1 FROM private_vault_page_order o WHERE o.vault_id=v.vault_id AND o.event_key=0 AND o.visible=1)""")
    for owner, vault in owners.fetchall():
        key = source_key(author_key, vault)
        # Keep no source IDs. Only update already-present authenticated import identities;
        # expired/erased records and newer captures cannot be recreated here.
        with vault_db:
            for kind, source_id, stamp, sequence in core.execute(
                """
                WITH versions AS (
                    SELECT v.id,v.message_id,v.changed_at,
                        first_value(v.id) OVER(PARTITION BY v.message_id ORDER BY v.changed_at DESC,v.id DESC) latest
                    FROM archive_versions v WHERE v.owner_id=?),
                clocks AS (
                    SELECT id AS source,cast(changed_at AS INTEGER) AS stamp,id AS seq FROM versions
                    UNION ALL
                    SELECT coalesce(e.version_id,v.latest),cast(e.occurred_at AS INTEGER),e.id FROM archive_events e
                    LEFT JOIN versions v ON v.message_id=e.message_id AND v.id=v.latest
                    WHERE e.owner_id=? AND e.kind!='unknown_deleted'),
                ordered AS (
                    SELECT source,stamp,seq,row_number() OVER(PARTITION BY source ORDER BY stamp DESC,seq DESC) AS n
                    FROM clocks WHERE source IS NOT NULL)
                SELECT 'record',source,stamp,seq FROM ordered WHERE n=1
                UNION ALL SELECT 'historical-event',id,cast(occurred_at AS INTEGER),id FROM archive_events
                WHERE owner_id=? AND (message_id IS NULL OR kind='unknown_deleted')""",
                (owner, owner, owner),
            ):
                if stamp > 0:
                    vault_db.execute(
                        """UPDATE private_vault_page_order SET event_key=?,sequence_key=?
                        WHERE vault_id=? AND record_id=? AND event_key=0""",
                        (-stamp, -sequence, vault, source_identity(key, kind, source_id)),
                    )
