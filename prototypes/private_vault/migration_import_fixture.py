"""Public-key-only wire fixture for the existing timeline and attachment clients."""

import asyncio
import base64
import os
import sqlite3
import tempfile
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from secrets import token_bytes
from uuid import uuid4

from archive.blobs import BLOCK_BYTES
from archive.encrypted_blobs import EncryptedBlobs
from archive.private_vault import VaultKeyPair
from archive.private_vault_pairs import PairAnswers, PairedVaultEnrollment
from archive.private_vault_read import TIMELINE_FORMAT, page_records
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
from prototypes.private_vault.hpke_sealer import HpkeSealer
from prototypes.private_vault.migration_fixture import protected_source, saved_fixture_file
from prototypes.private_vault.migration_import import ImportApproval, _check_imported_view, import_saved_rehearsal
from prototypes.private_vault.migration_saved_bytes import (
    DATABASE,
    OBJECTS,
    SavedBlobApproval,
    SavedMigrationConsent,
    migrate_saved_bytes_rehearsal,
    source_fingerprint,
)
from prototypes.private_vault.migration_source import SOURCE_FORMAT, MigrationRefused
from prototypes.private_vault.rehearsal import NOW, actor, receive, require, send
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from prototypes.private_vault.timeline_read_adapter import SQLiteManagedCiphertextHistory
from prototypes.private_vault.timeline_store import SQLiteCiphertextHistory


def proof_recipients(store, sealer, age):
    keys = receive()
    require(isinstance(keys, list) and len(keys) == 2, "Expected two pairs of public recipients")
    sessions = [actor(owner, "import-client") for owner in (1, 2)]
    enrollment = PairedVaultEnrollment(store, sealer, age)
    challenges = [
        enrollment.begin_enrollment(session, VaultKeyPair(key["record"], key["attachment"]), now=NOW)
        for key, session in zip(keys, sessions, strict=True)
    ]
    send(
        "proof",
        [
            {
                "ref": asdict(challenge.ref),
                "ciphertexts": {
                    "record": base64.b64encode(challenge.record_ciphertext).decode("ascii"),
                    "attachment": base64.b64encode(challenge.attachment_ciphertext).decode("ascii"),
                },
            }
            for challenge in challenges
        ],
    )
    for answer, session, challenge in zip(receive(), sessions, challenges, strict=True):
        proof = enrollment.confirm(session, challenge.ref.scope.challenge_id, "enroll", PairAnswers(**answer), now=NOW)
        enrollment.set_capture(
            session, expected_epoch=0, enabled=True, retention_seconds=60, proof_id=proof.challenge_id, now=NOW
        )
    return sessions


def timeline_shape_cases() -> list[dict]:
    base = {
        "connection_id": "synthetic-shape",
        "source_chat_id": -12,
        "telegram_id": 9,
        "sent_at": NOW - 30,
        "changed_at": NOW - 28,
        "title": "Synthetic earlier edit",
        "outgoing": False,
        "edited_update": True,
        "captured_from_reply": False,
        "update_id": None,
        "payload": {
            "body": "Synthetic earlier body",
            "protected": False,
            "ephemeral": False,
            "temporary_kind": None,
            "media": [{"kind": "document", "filename": "synthetic.txt", "mime_type": "text/plain", "size": 1}],
            "legacy_import": {"format": SOURCE_FORMAT, "position_from_latest": 1, "sequence": None},
        },
    }
    cases = [("null sequence", base, True)]
    for field, value, valid in (
        ("filename", "😀" * 160, True),
        ("filename", "😀" * 161, False),
        ("mime_type", "x" * 256, True),
        ("mime_type", "x" * 257, False),
        ("mime_type", ["text/plain"], False),
        ("kind", "x" * 33, False),
        ("size", 1.0, True),
        ("size", -1, False),
        ("size", 2**53 - 1, True),
        ("size", 2**53, False),
    ):
        case = deepcopy(base)
        case["payload"]["media"][0][field] = value
        cases.append((f"historical media {field} #{len(cases)}", case, valid))
    for value, valid in ((2**53 - 1, True), (2**53, False), (-1, False), ("old", False)):
        case = deepcopy(base)
        case["payload"]["legacy_import"]["sequence"] = value
        cases.append((f"historical sequence {value}", case, valid))
    results = []
    for label, capture, expected in cases:
        try:
            _check_imported_view(capture)
            accepted = True
        except MigrationRefused:
            accepted = False
        require(accepted == expected, "Python disagrees with the historical projection fixture")
        results.append({"name": label, "capture": capture, "accepted": accepted})
    return results


async def imported_wire(restored, approved, auth_key, witness, sha: str, size: int) -> None:
    with closing(sqlite3.connect((restored / DATABASE).as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        vault = SQLiteVaultStore(db, author_key=auth_key)
        with witness.fence() as head:
            head.require_applied(db, auth_key)
            expected = head.checkpoint
        scoped = SQLiteManagedCiphertextHistory(
            SQLiteCiphertextHistory(db, author_key=auth_key),
            witness=witness,
            expected_erasure=lambda: expected,
        )
        pages = []
        for owner in (1, 2):
            with scoped.view(owner) as view:
                scope = view.scope(owner)
                rows = await view.read(scope, after="", limit=32, now=NOW)
            records, after = page_records(rows, scope, after="", limit=32, now=NOW)
            require(after is None, "Unexpected continuation for fixture")
            pages.append(
                {
                    "format": TIMELINE_FORMAT,
                    "owner_id": scope.owner_id,
                    "vault_id": scope.vault_id,
                    "key_epoch": scope.key_epoch,
                    "cursor": None,
                    "next_cursor": None,
                    "records": records,
                }
            )
        with witness.fence() as head:
            require(head.checkpoint == expected, "Erasure witness changed during the fixture check")
            head.require_applied(db, auth_key)
            (item,) = approved.saved.objects
            attachment = vault.get_attachment(1, item.ref.record_id, now=NOW)
            require(
                attachment == item and vault.get_attachment(2, item.ref.record_id, now=NOW) is None,
                "Attachment scope differs",
            )
            require(vault.paired_recipients_for_capture(1) is None, "An import must not enable capture")
        encoded = base64.b64encode((restored / OBJECTS / attachment.object_name).read_bytes()).decode("ascii")
        send(
            "imported",
            {
                "pages": pages,
                "attachment": asdict(attachment),
                "ciphertext": encoded,
                "sha256": sha,
                "size": size,
                "shape_cases": timeline_shape_cases(),
            },
        )


async def main():
    age = AgeSealer(Path(os.environ["VAULT_AGE"]).resolve(strict=True))
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        source_root, registry_root, witness_root = (root / name for name in ("source", "registry", "witness"))
        for path in (source_root, registry_root, witness_root):
            path.mkdir(mode=0o700)
        with closing(sqlite3.connect(registry_root / "archive.sqlite3")) as registry:
            registry.executescript(EXPERIMENT_SCHEMA)
            auth_key = token_bytes(32)
            store = SQLiteVaultStore(registry, author_key=auth_key)
            store.initialize_author_policy()
            witness = SQLiteErasureWitness(
                witness_root, registry_root, lineage=uuid4().hex, authority_key=token_bytes(32)
            )
            witness.bootstrap_stopped(registry, author_key=auth_key)
            actors = proof_recipients(store, HpkeSealer(), age)
            source = source_root / "archive.sqlite3"
            cipher = protected_source(source, tied_edits=True)
            blobs = EncryptedBlobs(source_root, 1, token_bytes(32))
            size = 2 * BLOCK_BYTES + 37
            ref, plain_sha, encrypted_sha = saved_fixture_file(source, cipher, blobs, size)
            snapshot = source_fingerprint(source)
            saved_blob = SavedBlobApproval(ref, encrypted_sha)
            consents = tuple(
                SavedMigrationConsent(
                    actor,
                    store.paired_recipients_for_capture(actor.owner_id),
                    snapshot,
                    60,
                    (saved_blob,) if actor.owner_id == 1 else (),
                )
                for actor in actors
            )
            bundle, restored = root / "candidate", root / "paused"
            routing = token_bytes(32)
            saved = await migrate_saved_bytes_rehearsal(
                source,
                bundle,
                cipher=cipher,
                source_sha256=snapshot,
                source_blobs=blobs,
                consents=consents,
                enrollment=store,
                age=age,
                routing_key=routing,
                clock=lambda: NOW,
            )
            with witness.fence() as head:
                approved = ImportApproval(restored, saved, head)
            import_saved_rehearsal(
                source,
                bundle,
                restored,
                approval=approved,
                cipher=cipher,
                source_blobs=blobs,
                consents=consents,
                registry=registry,
                author_key=auth_key,
                erasure_fence=witness.fence,
                routing_key=routing,
                clock=lambda: NOW,
            )
            await imported_wire(restored, approved, auth_key, witness, plain_sha, size)


if __name__ == "__main__":
    asyncio.run(main())
