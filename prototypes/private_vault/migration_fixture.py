"""Synthetic protected archive and client-only HPKE migration fixture."""

import base64
import hashlib
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from secrets import token_bytes
from unittest.mock import patch

import sqlcipher3

from archive.blobs import BLOCK_BYTES, BlobRef
from archive.content import message_payload
from archive.encrypted_blobs import EncryptedBlobs
from archive.intake import captured_messages
from archive.private_vault import RecordRef
from archive.private_vault_enrollment import VaultEnrollment
from archive.repository import ArchiveRepository
from prototypes.private_vault.hpke_sealer import HpkeSealer
from prototypes.private_vault.migration_rehearsal import MigrationConsent, migrate_rehearsal, source_fingerprint
from prototypes.private_vault.migration_source import SOURCE_FORMAT, SOURCE_MARKER
from prototypes.private_vault.rehearsal import NOW, actor, enroll, fixture, receive, require, send
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from storage.cipher import SqlCipher
from storage.database import SCHEMA, Database

UNSELECTED = "synthetic source owner never selected for migration"
UNRETAINED = "synthetic ordinary message outside retained archive history"
SAVED_BYTES_MARKER = b"synthetic authenticated saved media, not a Telegram resource\n"


def protected_source(path: Path, *, tied_edits: bool = False) -> SqlCipher:
    cipher = SqlCipher(token_bytes(32))
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlcipher3.connect(path.as_uri() + "?mode=rw", uri=True)) as bootstrap:
        bootstrap.set_key(cipher.key.hex())
        bootstrap.execute("PRAGMA cipher_log_level=NONE")
        bootstrap.executescript(SCHEMA)
    with closing(Database(path, path.parent, cipher=cipher)) as database:
        repo = ArchiveRepository(database)
        with database.connection:
            database.connection.execute("INSERT INTO state(key,value) VALUES (?,?)", (SOURCE_MARKER, SOURCE_FORMAT))
        for owner in (1, 2, 3):
            repo.ensure_owner(owner)
            repo.update_owner(owner, {"enabled": True, "retention_days": 30})

        def insert(owner: int):
            message = fixture(owner)
            (capture,) = captured_messages(
                message, owner_id=owner, edited=False, update_id=owner + 100, author_excluded=lambda _: False
            )
            capture["sent_at"] = capture["changed_at"] = NOW - 30
            if owner == 1:
                capture["payload"].update(protected=True, ephemeral=True, temporary_kind="view_once")
            else:
                capture["payload"]["media"] = []
            if owner == 3:
                capture["payload"]["body"] = UNSELECTED
            return repo.ingest(**capture), capture

        with patch("archive.repository.time.time", return_value=NOW - 20):
            first, incoming = insert(1)
            edited = incoming["payload"] | {"body": "Updated synthetic archive version — проверка"}
            repo.ingest(
                **(incoming | {"payload": edited, "changed_at": NOW - 28, "edited_update": True, "update_id": 322})
            )
            if tied_edits:
                later = edited | {"body": "Final edit at the same second — проверка"}
                repo.ingest(
                    **(incoming | {"payload": later, "changed_at": NOW - 28, "edited_update": True, "update_id": 323})
                )
            repo.delete_messages(
                1,
                incoming["connection_id"],
                incoming["source_chat_id"],
                [incoming["telegram_id"]],
                incoming["title"],
                incoming["username"],
            )
            _, second = insert(2)
            repo.delete_messages(
                2,
                second["connection_id"],
                second["source_chat_id"],
                [second["telegram_id"]],
                second["title"],
                second["username"],
            )
            hidden = second | {
                "telegram_id": 902,
                "update_id": 902,
                "payload": message_payload(fixture(2)) | {"body": UNRETAINED},
            }
            repo.ingest(**hidden)
            insert(3)
        with database.connection:
            # Files/Telegram copies are not acquired in this fixture. Preserve only
            # the real legacy disposition written for the existing reference.
            database.connection.execute("UPDATE archive_media SET status='protected' WHERE message_id=?", (first,))
            database.connection.execute("UPDATE archive_tasks SET status='done'")
        database.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        database.connection.execute("PRAGMA journal_mode=DELETE")
    return cipher


def saved_fixture_file(path: Path, cipher: SqlCipher, blobs: EncryptedBlobs, size: int) -> tuple[BlobRef, str, str]:
    digest = hashlib.sha256()

    def chunks():
        pattern = (SAVED_BYTES_MARKER * (BLOCK_BYTES // len(SAVED_BYTES_MARKER) + 1))[:BLOCK_BYTES]
        for offset in range(0, size, BLOCK_BYTES):
            block = pattern[: size - offset]
            digest.update(block)
            yield block

    with closing(cipher.open_existing(path)) as db:
        identifier = db.execute("SELECT id FROM archive_media WHERE owner_id=1").fetchone()[0]
        ref = BlobRef(1, identifier, size)
        saved = blobs.write_stream(ref, chunks())
        with db:
            db.execute(
                "UPDATE archive_media SET size=?,status='ready',local_path=? WHERE id=?",
                (size, saved.relative, identifier),
            )
    with blobs.encrypted_path(ref).open("rb") as stream:
        ciphertext = hashlib.file_digest(stream, "sha256").hexdigest()
    return ref, digest.hexdigest(), ciphertext


def held_consents(store: SQLiteVaultStore, snapshot: str) -> tuple[MigrationConsent, ...]:
    approvals = []
    for owner in (1, 2):
        state = store.status(owner)
        recipient = store.recipient_for_capture(owner)
        require(state is not None and recipient is not None, "Missing confirmed migration owner")
        approvals.append(MigrationConsent(actor(owner, "original"), recipient, snapshot, state.retention_seconds))
    return tuple(approvals)


def main() -> None:
    keys = receive()
    require(isinstance(keys, list) and len(keys) == 2, "Expected two public migration recipients")
    with tempfile.TemporaryDirectory() as work, closing(sqlite3.connect(":memory:")) as registry:
        root = Path(work).resolve()
        registry.executescript(EXPERIMENT_SCHEMA)
        store = SQLiteVaultStore(registry)
        sealer = HpkeSealer()
        enroll(store, VaultEnrollment(store, sealer), keys)
        source = root / "source.sqlite3"
        cipher = protected_source(source)
        snapshot = source_fingerprint(source)
        grants = held_consents(store, snapshot)
        destination = root / "candidate.sqlite3"
        receipt = migrate_rehearsal(
            source,
            destination,
            cipher=cipher,
            source_sha256=snapshot,
            consents=grants,
            enrollment=store,
            routing_key=token_bytes(32),
            sealer=sealer,
            clock=lambda: NOW,
        )
        projected = []
        with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as db:
            for grant in grants:
                records = []
                for row in db.execute(
                    """SELECT vault_id,record_id,key_epoch,consent_epoch,recipient_fingerprint,
                                          expires_at,ciphertext FROM migration_records WHERE vault_id=?""",
                    (grant.recipient.vault_id,),
                ):
                    records.append(
                        {"ref": asdict(RecordRef(*row[:6])), "ciphertext": base64.b64encode(row[6]).decode("ascii")}
                    )
                projected.append(records)
        send("candidate", {"receipt": asdict(receipt), "scopes": projected})


if __name__ == "__main__":
    main()
