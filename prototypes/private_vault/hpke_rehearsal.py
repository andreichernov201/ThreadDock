"""Run the existing key proof and record writer with synthetic HPKE recipients."""

import base64
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from secrets import token_bytes

from archive.private_vault import PrivateVaultWriter
from archive.private_vault_enrollment import VaultEnrollment
from prototypes.private_vault.hpke_sealer import HpkeSealer
from prototypes.private_vault.rehearsal import NOW, enroll, receive, require, send, write_fixtures
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore


def main() -> None:
    keys = receive()
    require(isinstance(keys, list) and len(keys) == 2, "Expected two public HPKE recipients")
    with tempfile.TemporaryDirectory() as work, closing(sqlite3.connect(Path(work) / "fixture.sqlite3")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(EXPERIMENT_SCHEMA)
        store = SQLiteVaultStore(db, author_key=token_bytes(32))
        store.initialize_author_policy()
        sealer = HpkeSealer()
        proof_markers = enroll(store, VaultEnrollment(store, sealer), keys)
        records, markers = write_fixtures(store, PrivateVaultWriter(sealer, store))
        for file in Path(work).glob("fixture.sqlite3*"):
            raw = file.read_bytes()
            require(
                all(marker not in raw for marker in (*proof_markers, *markers)), "Found plaintext in the HPKE fixture"
            )
        stored = []
        for owner_id, record in enumerate(records, 1):
            saved = store.get(owner_id, record.ref.record_id, now=NOW)
            require(saved == record, "HPKE record changed inside SQLite")
            require(store.get(3 - owner_id, record.ref.record_id, now=NOW) is None, "HPKE fixture owner mismatch")
            stored.append({"ref": asdict(saved.ref), "ciphertext": base64.b64encode(saved.ciphertext).decode("ascii")})
        send("records", stored)


if __name__ == "__main__":
    main()
