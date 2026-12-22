"""SQLite marker for an erasure applied to the stopped prototype archive."""

ERASURE_APPLIED_SCHEMA = """
CREATE TABLE private_vault_erasure_applied (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 lineage TEXT NOT NULL CHECK(length(lineage)=32),
 sequence INTEGER NOT NULL CHECK(sequence>=0),
 intent_mac BLOB NOT NULL CHECK(length(intent_mac)=32)
) STRICT;
"""
