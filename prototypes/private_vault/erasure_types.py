"""SQLite marker for an erasure applied to the stopped prototype archive."""

ERASURE_APPLIED_SCHEMA = """
CREATE TABLE private_vault_erasure_applied (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 lineage TEXT NOT NULL CHECK(length(lineage)=32),
 sequence INTEGER NOT NULL CHECK(sequence>=0),
 intent_mac BLOB NOT NULL CHECK(length(intent_mac)=32)
) STRICT;
"""

CLEAR_FROZEN = "Private vault is frozen for owner erasure"

_CLEAR_FENCE = """
CREATE TABLE private_vault_clear_pending (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 vault_id TEXT NOT NULL REFERENCES private_vaults(vault_id),
 request_id TEXT NOT NULL CHECK(length(request_id)=32),
 body BLOB NOT NULL CHECK(length(body) BETWEEN 1 AND 98304),
 mac BLOB NOT NULL CHECK(length(mac)=32)
) STRICT;
"""


def _freeze_trigger(table: str, action: str) -> str:
    fields = (
        ("NEW.vault_id", "OLD.vault_id")
        if action == "UPDATE"
        else (("NEW.vault_id",) if action == "INSERT" else ("OLD.vault_id",))
    )
    return f"""
CREATE TRIGGER {table}_owner_clear_{action.lower()} BEFORE {action} ON {table}
WHEN EXISTS(SELECT 1 FROM private_vault_clear_pending WHERE vault_id IN ({",".join(fields)}))
BEGIN
 SELECT RAISE(ABORT, '{CLEAR_FROZEN}');
END;
"""


OWNER_CLEAR_SCHEMA = _CLEAR_FENCE + "".join(
    _freeze_trigger(table, action)
    for table, actions in (
        ("private_vaults", ("UPDATE", "DELETE")),
        ("private_vault_challenges", ("INSERT", "UPDATE")),
        ("private_vault_records_v2", ("INSERT", "UPDATE", "DELETE")),
        ("private_vault_attachments", ("INSERT", "UPDATE", "DELETE")),
        ("private_vault_live_history", ("INSERT", "UPDATE")),
        ("private_vault_ordinary_captures", ("INSERT", "UPDATE")),
    )
    for action in actions
)

RECORD_ERASED = "Private archive entry was erased"


def _exclude_trigger(table: str, action: str, kind: str, column: str) -> str:
    return f"""
CREATE TRIGGER {table}_record_erasure_{action.lower()} BEFORE {action} ON {table}
WHEN EXISTS(SELECT 1 FROM private_vault_record_exclusions
            WHERE (vault_id,kind,identity)=(NEW.vault_id,'{kind}',NEW.{column}))
BEGIN
 SELECT RAISE(ABORT, '{RECORD_ERASED}');
END;
"""


RECORD_ERASURE_SCHEMA = """
CREATE TABLE private_vault_record_exclusions (
 vault_id TEXT NOT NULL REFERENCES private_vaults(vault_id),
 kind TEXT NOT NULL CHECK(kind IN ('record','route','attachment')),
 identity TEXT NOT NULL CHECK(length(identity)=32 AND identity NOT GLOB '*[^0-9a-f]*'),
 PRIMARY KEY(vault_id,kind,identity)
) STRICT, WITHOUT ROWID;
""" + "".join(
    _exclude_trigger(table, action, kind, column)
    for table, kind, column in (
        ("private_vault_records_v2", "record", "record_id"),
        ("private_vault_live_history", "route", "route_id"),
        ("private_vault_attachments", "attachment", "record_id"),
    )
    for action in ("INSERT", "UPDATE")
)
