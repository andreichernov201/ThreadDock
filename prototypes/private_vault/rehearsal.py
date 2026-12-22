"""Rehearse encryption and restore with two synthetic owners; no production inputs."""

import argparse
import base64
import json
import sqlite3
import sys
import tempfile
import uuid
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

from aiogram.types import Message

from archive.intake import captured_messages
from archive.private_vault import PrivateVaultWriter, RecordRef, VaultRecipient
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, RecordConflict, SQLiteVaultRecords

NOW = 1760000000


def fixture(owner_id: int) -> Message:
    return Message.model_validate(
        {
            "message_id": owner_id + 4,
            "date": NOW,
            "chat": {
                "id": owner_id + 100,
                "type": "private",
                "first_name": f"Fixture peer {owner_id}",
                "username": f"fixture_handle_{owner_id}",
            },
            "business_connection_id": f"fixture-routing-{owner_id}",
            "from": {"id": owner_id, "first_name": "Synthetic", "is_bot": False},
            "caption": f"Confidential fixture {owner_id} — проверка",
            "document": {
                "file_id": f"fixture-file-token-{owner_id}",
                "file_unique_id": f"fixture-unique-{owner_id}",
                "file_name": f"synthetic-{owner_id}.txt",
                "file_size": 18,
            },
        }
    )


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def rehearse(public_keys: list[str], sealer: AgeSealer) -> list[dict]:
    markers = []
    sealed = []
    with tempfile.TemporaryDirectory(prefix="threaddock-vault-fixture-") as directory:
        root = Path(directory)
        primary, backup = root / "synthetic.sqlite3", root / "synthetic-backup.sqlite3"
        with closing(sqlite3.connect(primary)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(EXPERIMENT_SCHEMA)
            store = SQLiteVaultRecords(db)
            writer = PrivateVaultWriter(sealer, store)
            for owner_id, public_key in enumerate(public_keys, start=1):
                message = fixture(owner_id)
                (capture,) = captured_messages(
                    message, owner_id=owner_id, edited=False, update_id=owner_id + 50, author_excluded=lambda _: False
                )
                recipient = VaultRecipient(owner_id, uuid.uuid4().hex, 1, public_key)
                ref = RecordRef(recipient.vault_id, uuid.uuid4().hex, recipient.key_epoch, NOW + 60)
                record = writer.prepare(recipient, ref, capture, now=NOW)
                require(writer.publish(record, now=NOW), "First private record was not inserted")
                require(not writer.publish(record, now=NOW), "Write retry created a duplicate")
                other_ciphertext = writer.prepare(recipient, ref, capture, now=NOW).ciphertext
                require(other_ciphertext != record.ciphertext, "Encryption reused the same envelope")
                try:
                    writer.publish(replace(record, ciphertext=other_ciphertext), now=NOW)
                except RecordConflict:
                    pass
                else:
                    raise RuntimeError("Private record replacement accepted")
                markers.extend(
                    text.encode()
                    for text in (
                        capture["title"],
                        capture["username"],
                        capture["connection_id"],
                        capture["payload"]["body"],
                        capture["payload"]["media"][0]["file_id"],
                        capture["payload"]["media"][0]["unique_id"],
                        capture["payload"]["media"][0]["filename"],
                    )
                )
                sealed.append(record)

            require(
                store.get(sealed[0].ref.vault_id, sealed[1].ref.record_id, now=NOW) is None,
                "Private record leaked across vaults",
            )
            with closing(sqlite3.connect(backup)) as snapshot:
                db.backup(snapshot)
            for path in root.glob("synthetic*"):
                raw = path.read_bytes()
                require(not any(marker in raw for marker in markers), "Found plaintext in the store or backup")

        with closing(sqlite3.connect(backup)) as restored:
            reopened = SQLiteVaultRecords(restored)
            require(
                all(reopened.get(record.ref.vault_id, record.ref.record_id, now=NOW) == record for record in sealed),
                "Ciphertext changed in the restored store",
            )
            require(
                all(reopened.get(record.ref.vault_id, record.ref.record_id, now=NOW + 60) is None for record in sealed),
                "Expired private record still readable",
            )
            require(reopened.purge_expired(now=NOW + 60) == 2, "Expiry did not remove both records")

    return [
        {"ref": asdict(record.ref), "ciphertext": base64.b64encode(record.ciphertext).decode("ascii")}
        for record in sealed
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--age", required=True, type=Path)
    args = parser.parse_args()
    public_keys = json.loads(sys.stdin.buffer.read(8193))
    if type(public_keys) is not list or len(public_keys) != 2 or not all(isinstance(key, str) for key in public_keys):
        raise SystemExit("Supply exactly two public recipients")
    if public_keys[0] == public_keys[1]:
        raise SystemExit("Fixture recipients must be distinct")
    print(json.dumps(rehearse(public_keys, AgeSealer(args.age))))


if __name__ == "__main__":
    main()
