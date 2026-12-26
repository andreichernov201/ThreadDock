"""Rehearse private vault enrollment and restore using two synthetic owners."""

import argparse
import asyncio
import base64
import hashlib
import json
import secrets
import sqlite3
import sys
import tempfile
import tracemalloc
import uuid
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from aiogram.types import Message

from archive.intake import CapturedMessage, captured_messages
from archive.private_vault import AuthorWritePermit, PrivateVaultWriter, SealedRecord
from archive.private_vault_enrollment import KeyChallenge, VaultEnrollment, VerifiedVaultSession
from archive.private_vault_media import CHUNK_BYTES, Attachment
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.attachment_store import CiphertextFiles, StoredAttachment
from prototypes.private_vault.author_policy import AuthorCheckpoint
from prototypes.private_vault.backup import (
    DATABASE,
    OBJECTS,
    ErasureCheckpoint,
    VaultBackupError,
    backup_stopped,
    restore_paused,
)
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, RecordConflict, SQLiteVaultStore

NOW = 1760000000
RETAIN_SECONDS = 60
CAPTURED_AT = NOW + 1
EXPIRES = CAPTURED_AT + RETAIN_SECONDS
ERASURE_SENDER = 777
ERASURE_BODY = "Synthetic erasure fixture, never restore this event after opt-out."


def fixture(owner_id: int, *, sent_at: int = NOW) -> Message:
    return Message.model_validate(
        {
            "message_id": owner_id + 4,
            "date": sent_at,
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


def actor(owner_id: int, device: str) -> VerifiedVaultSession:
    return VerifiedVaultSession(owner_id, hashlib.sha256(f"{owner_id}:{device}".encode()).hexdigest(), NOW + 600)


def receive():
    line = sys.stdin.buffer.readline(8193)
    if not line.endswith(b"\n") or len(line) > 8192:
        raise SystemExit("Invalid rehearsal input length")
    return json.loads(line)


def send(kind: str, payload) -> None:
    print(json.dumps({"kind": kind, "payload": payload}), flush=True)


def wire_challenge(challenge: KeyChallenge) -> dict:
    return {"ref": asdict(challenge.ref), "ciphertext": base64.b64encode(challenge.ciphertext).decode("ascii")}


def enroll(store: SQLiteVaultStore, enrollment: VaultEnrollment, public_keys: list[str]) -> list[bytes]:
    actors = [actor(owner, "original") for owner in (1, 2)]
    challenges = [
        enrollment.begin_enrollment(principal, key, now=NOW) for principal, key in zip(actors, public_keys, strict=True)
    ]
    send("enroll", [wire_challenge(item) for item in challenges])
    answers = receive()
    require(isinstance(answers, list) and len(answers) == 2, "Expected two enrollment proofs")
    for principal, challenge, answer in zip(actors, challenges, answers, strict=True):
        proof = enrollment.confirm(principal, challenge.ref.challenge_id, "enroll", answer, now=NOW)
        require(store.recipient_for_capture(principal.owner_id) is None, "Enrollment enabled capture")
        require(
            enrollment.confirm(principal, challenge.ref.challenge_id, "enroll", answer, now=NOW) == proof,
            "Retry mutated enrollment",
        )
        enabled = enrollment.set_capture(
            principal,
            enabled=True,
            retention_seconds=RETAIN_SECONDS,
            expected_epoch=challenge.ref.consent_epoch,
            proof_id=proof.challenge_id,
            now=NOW,
        )
        require(enabled.capture_enabled, "Capture consent was not recorded")

    recovered = actor(1, "recovery")
    recovery = enrollment.begin_recovery(recovered, now=NOW)
    send("recover", wire_challenge(recovery))
    answer = receive()
    proof = enrollment.confirm(recovered, recovery.ref.challenge_id, "recover", answer, now=NOW)
    require(proof.key_epoch == 1, "Recovery replaced the vault key")

    return [text.encode("ascii") for text in [*answers, answer]]


def source_author_permit(store: SQLiteVaultStore, record: SealedRecord, capture: CapturedMessage) -> AuthorWritePermit:
    sender = capture["sender_id"]
    if sender is None:
        raise RuntimeError("Missing synthetic sender")
    return store.prepare_author(record.ref, sender, CAPTURED_AT)


def write_erasure_probe(store: SQLiteVaultStore, writer: PrivateVaultWriter) -> SealedRecord:
    """An unrelated author whose historical record must stay erased after recovery."""
    message = fixture(1, sent_at=CAPTURED_AT)
    sender = message.from_user
    if sender is None:
        raise RuntimeError("Missing synthetic sender")
    message = message.model_copy(
        update={
            "message_id": 88,
            "caption": ERASURE_BODY,
            "from_user": sender.model_copy(update={"id": ERASURE_SENDER}),
        }
    )
    (capture,) = captured_messages(message, owner_id=1, edited=False, update_id=88, author_excluded=lambda _: False)
    recipient = store.recipient_for_capture(1)
    if recipient is None:
        raise RuntimeError("Missing synthetic vault for the erasure fixture")
    ref = recipient.record_ref(uuid.uuid4().hex, EXPIRES)
    record = writer.prepare(recipient, ref, capture, now=CAPTURED_AT)
    require(
        writer.publish(record, now=CAPTURED_AT, author=source_author_permit(store, record, capture)),
        "Erasure fixture was not inserted",
    )
    return record


def write_fixtures(store: SQLiteVaultStore, writer: PrivateVaultWriter) -> tuple[list[SealedRecord], list[bytes]]:
    sealed, markers = [], []
    for owner_id in (1, 2):
        message = fixture(owner_id, sent_at=CAPTURED_AT)
        (capture,) = captured_messages(
            message, owner_id=owner_id, edited=False, update_id=owner_id + 50, author_excluded=lambda _: False
        )
        recipient = store.recipient_for_capture(owner_id)
        if recipient is None:
            raise RuntimeError("Missing authorized test vault")
        ref = recipient.record_ref(uuid.uuid4().hex, EXPIRES)
        record = writer.prepare(recipient, ref, capture, now=CAPTURED_AT)
        author = source_author_permit(store, record, capture)
        require(writer.publish(record, now=CAPTURED_AT, author=author), "First private record was not inserted")
        require(not writer.publish(record, now=CAPTURED_AT, author=author), "Write retry created a duplicate")
        other_ciphertext = writer.prepare(recipient, ref, capture, now=CAPTURED_AT).ciphertext
        require(other_ciphertext != record.ciphertext, "Encryption reused the same envelope")
        try:
            writer.publish(replace(record, ciphertext=other_ciphertext), now=CAPTURED_AT, author=author)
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
    return sealed, markers


async def media_fixture(
    store: SQLiteVaultStore,
    files: CiphertextFiles,
    sealer: AgeSealer,
    parent: SealedRecord,
    size: int,
    owner_id: int,
) -> tuple[StoredAttachment, str, dict]:
    existing = set(files.root.iterdir())
    recipient = store.recipient_for_capture(owner_id)
    if recipient is None:
        raise RuntimeError("Missing authorized test vault")
    media = Attachment(owner_id, parent.ref.record_id, "fixture-private-video.mp4", "video/mp4", size, protected=True)
    ref = recipient.record_ref(uuid.uuid4().hex, EXPIRES)
    marker = b"synthetic streaming private fixture: "
    block = (marker * (CHUNK_BYTES // len(marker) + 1))[:CHUNK_BYTES]
    digest = hashlib.sha256()

    async def source():
        remaining = size
        while remaining:
            part = block[:remaining]
            digest.update(part)
            remaining -= len(part)
            yield part

    tracemalloc.start()
    try:
        async with files.stage(
            recipient, ref, media, source(), sealer, now=CAPTURED_AT, max_bytes=size, timeout=30
        ) as staged:
            _, peak = tracemalloc.get_traced_memory()
            store.append_attachment(staged, files, now=CAPTURED_AT)
            attachment = staged.attachment
    finally:
        tracemalloc.stop()

    # Scan without concatenating the object in memory, including across chunk boundaries.
    carry = b""
    for ciphertext in files.ciphertext(attachment):
        joined = carry + ciphertext
        require(marker not in joined and b"fixture-private-video.mp4" not in joined, "Plaintext in attachment object")
        carry = joined[-len(marker) :]
    require(
        store.get_attachment(3 - owner_id, ref.record_id, now=NOW) is None, "Private attachment leaked across vaults"
    )

    waiting, closed = asyncio.Event(), asyncio.Event()

    async def interrupted():
        try:
            yield b"sample"
            waiting.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def encrypt_interrupted():
        async with files.stage(
            recipient,
            recipient.record_ref(uuid.uuid4().hex, EXPIRES),
            media,
            interrupted(),
            sealer,
            now=CAPTURED_AT,
            max_bytes=size,
            timeout=30,
        ):
            raise RuntimeError("Cancelled fixture became publishable")

    job = asyncio.create_task(encrypt_interrupted())
    try:
        await asyncio.wait_for(waiting.wait(), timeout=10)
    finally:
        job.cancel()
        results = await asyncio.gather(job, return_exceptions=True)
    require(isinstance(results[0], asyncio.CancelledError) and closed.is_set(), "age cancellation did not close input")
    require(set(files.root.iterdir()) == existing | {files.path(attachment)}, "age cancellation left a staged file")

    stats = {"python_peak_allocated": peak, "ciphertext_bytes": attachment.receipt.size}
    if sys.platform.startswith("linux"):
        import resource

        stats["python_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        stats["child_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return attachment, digest.hexdigest(), stats


def send_restored_media(
    store: SQLiteVaultStore,
    restored_files: CiphertextFiles,
    attachment: StoredAttachment,
    clear_digest: str,
    size: int,
    stats: dict,
    owner_id: int,
) -> None:
    restored = store.get_attachment(owner_id, attachment.ref.record_id, now=NOW)
    if restored != attachment:
        raise RuntimeError("Attachment index changed in the restored store")
    require(
        store.get_attachment(3 - owner_id, attachment.ref.record_id, now=NOW) is None,
        "Restored attachment became visible to a different owner",
    )
    restored_files.verify(restored)
    send(
        "attachment",
        {
            "ref": asdict(restored.ref),
            "parent_id": restored.parent_id,
            "path": str(restored_files.path(restored)),
            "size": size,
            "sha256": clear_digest,
            "stats": stats,
        },
    )


class FixtureAuthorWitness:
    """Independent test-side receipt. Not a deployed ledger or a backup artifact."""

    def __init__(self, path: Path):
        self.path = path
        self.lineage = uuid.uuid4().hex
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE witness (id INTEGER PRIMARY KEY CHECK(id=1), revision, head)")

    def record(self, checkpoint: AuthorCheckpoint) -> ErasureCheckpoint:
        head = ErasureCheckpoint(self.lineage, checkpoint.revision, checkpoint.mac.hex(), authority="author-v1")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT revision,head FROM witness WHERE id=1").fetchone()
            if prior is not None and head.sequence <= prior[0]:
                raise RuntimeError("Fixture author witness may only advance")
            db.execute("INSERT OR REPLACE INTO witness VALUES (1,?,?)", (head.sequence, head.head_digest))
        return head

    @contextmanager
    def fence(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision,head FROM witness WHERE id=1").fetchone()
            if row is None:
                raise RuntimeError("Fixture author witness is unavailable")
            yield ErasureCheckpoint(self.lineage, row[0], row[1], authority="author-v1")


def snapshot_after_erasure(
    db: sqlite3.Connection,
    store: SQLiteVaultStore,
    files: CiphertextFiles,
    root: Path,
    witness: FixtureAuthorWitness,
    author_key: bytes,
    erase_attachment: StoredAttachment | None,
) -> tuple[str, ErasureCheckpoint]:
    """The fixture has stopped all ingress jobs; keep the witness outside both snapshots."""
    initial = witness.record(store.author_checkpoint())
    older, refused = root / "before-erasure", root / "refused-restore"
    older_digest = backup_stopped(
        db, files, older, applied_erasure=initial, erasure_fence=witness.fence, author_key=author_key
    )
    optout = store.change_author_policy(ERASURE_SENDER, excluded=True, expected_revision=0, now=NOW + 2)
    require(optout.removed_records == 1, "Author opt-out did not erase exactly one fixture record")
    if erase_attachment is not None:
        require(
            store.get_attachment(1, erase_attachment.ref.record_id, now=NOW + 2) is None,
            "Opted-out fixture attachment stayed readable",
        )
        require(store.reconcile_attachments_stopped(files) == 1, "Erased ciphertext was not cleaned up")
    latest = witness.record(store.author_checkpoint())
    try:
        restore_paused(older, refused, trusted_digest=older_digest, erasure_fence=witness.fence, author_key=author_key)
    except VaultBackupError as error:
        require("Erasure ledger" in str(error), "Old backup was refused for the wrong reason")
    else:
        raise RuntimeError("A pre-opt-out backup was restored")
    require(not refused.exists(), "A refused restore left a publishable directory")
    digest = backup_stopped(
        db, files, root / "sealed-backup", applied_erasure=latest, erasure_fence=witness.fence, author_key=author_key
    )
    return digest, latest


def rehearse(public_keys: list[str], sealer: AgeSealer, *, attachment_size: int | None) -> None:
    with tempfile.TemporaryDirectory(prefix="threaddock-vault-fixture-") as directory:
        root = Path(directory).resolve()
        primary, backup, restored = root / "synthetic.sqlite3", root / "sealed-backup", root / "restored-copy"
        files = CiphertextFiles(root / "media")
        witness = FixtureAuthorWitness(root / "external-author-witness.sqlite3")
        # Access to author policy is separate from the two client-held decryption keys.
        author_key = secrets.token_bytes(32)
        attachments = []
        with closing(sqlite3.connect(primary)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(EXPERIMENT_SCHEMA)
            store = SQLiteVaultStore(db, author_key=author_key)
            store.initialize_author_policy()
            writer = PrivateVaultWriter(sealer, store)
            proof_markers = enroll(store, VaultEnrollment(store, sealer), public_keys)
            sealed, markers = write_fixtures(store, writer)
            erased = write_erasure_probe(store, writer)
            require(store.get(1, sealed[1].ref.record_id, now=NOW) is None, "Private record leaked across vaults")
            erase_attachment = None
            if attachment_size is not None:
                for owner, size in enumerate((attachment_size, min(attachment_size, 2 * CHUNK_BYTES + 79)), 1):
                    media = asyncio.run(media_fixture(store, files, sealer, sealed[owner - 1], size, owner))
                    attachments.append((owner, size, media))
                erase_attachment, _, _ = asyncio.run(
                    media_fixture(store, files, sealer, erased, min(attachment_size, CHUNK_BYTES + 71), 1)
                )
            digest, latest = snapshot_after_erasure(db, store, files, root, witness, author_key, erase_attachment)
            forbidden = [*markers, *proof_markers, b"AGE-SECRET-KEY-", ERASURE_BODY.encode()]
            for path in [*root.glob("synthetic*"), root / "before-erasure" / DATABASE, backup / DATABASE]:
                raw = path.read_bytes()
                require(
                    not any(marker in raw for marker in forbidden),
                    "Found plaintext or a proof secret in the store or backup",
                )

        inventory = restore_paused(
            backup, restored, trusted_digest=digest, erasure_fence=witness.fence, author_key=author_key
        )
        require(len(inventory.attachments) == len(attachments), "Attachment count changed during restore")
        with closing(sqlite3.connect(restored / DATABASE)) as db:
            reopened = SQLiteVaultStore(db, author_key=author_key)
            require(
                all(
                    reopened.get(owner, record.ref.record_id, now=NOW) == record
                    and reopened.get(3 - owner, record.ref.record_id, now=NOW) is None
                    and reopened.recipient_for_capture(owner) is None
                    for owner, record in enumerate(sealed, 1)
                ),
                "Restored records changed, crossed owner scope or re-enabled capture",
            )
            require(
                reopened.get(1, erased.ref.record_id, now=NOW) is None, "Fresh restore resurrected an erased record"
            )
            require(
                db.execute("SELECT count(*) FROM private_vault_challenges").fetchone()[0] == 0,
                "Restore kept old proof grants",
            )
            send(
                "backup",
                {
                    "author_revision": latest.sequence,
                    "stale_refused": True,
                    "records": sum(records for _, records, _ in inventory.counts),
                    "attachments": len(inventory.attachments),
                },
            )
            send(
                "records",
                [
                    {"ref": asdict(record.ref), "ciphertext": base64.b64encode(record.ciphertext).decode("ascii")}
                    for record in sealed
                ],
            )
            restored_files = CiphertextFiles(restored / OBJECTS)
            for owner, size, (attachment, clear_digest, stats) in attachments:
                send_restored_media(reopened, restored_files, attachment, clear_digest, size, stats, owner)
            if attachments:
                require(receive() is True, "Fixture client did not finish")
            require(
                all(
                    reopened.get(owner, item.ref.record_id, now=EXPIRES) is None for owner, item in enumerate(sealed, 1)
                ),
                "Expired private record still readable",
            )
            require(reopened.purge_expired(now=EXPIRES) == 2, "Expiry did not remove both records")
            require(
                reopened.reconcile_attachments_stopped(restored_files) == len(attachments),
                "Expired attachments were retained",
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--age", required=True, type=Path)
    parser.add_argument("--attachment-size", type=int)
    args = parser.parse_args()
    if args.attachment_size is not None and not 6 <= args.attachment_size <= 128 * 1024**2:
        parser.error("Choose a synthetic attachment size between 6 bytes and 128 MiB")
    public_keys = receive()
    if type(public_keys) is not list or len(public_keys) != 2 or not all(isinstance(key, str) for key in public_keys):
        raise SystemExit("Supply exactly two public recipients")
    if public_keys[0] == public_keys[1]:
        raise SystemExit("Fixture recipients must be distinct")
    rehearse(public_keys, AgeSealer(args.age), attachment_size=args.attachment_size)


if __name__ == "__main__":
    main()
