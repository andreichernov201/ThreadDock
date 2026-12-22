"""Rehearse private vault enrollment and restore using two synthetic owners."""

import argparse
import base64
import hashlib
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
from archive.private_vault import PrivateVaultWriter
from archive.private_vault_enrollment import KeyChallenge, VaultEnrollment, VerifiedVaultSession
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, RecordConflict, SQLiteVaultStore

NOW = 1760000000
RETAIN_SECONDS = 60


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


def write_fixtures(store: SQLiteVaultStore, writer: PrivateVaultWriter) -> tuple[list, list[bytes]]:
    sealed, markers = [], []
    for owner_id in (1, 2):
        message = fixture(owner_id)
        (capture,) = captured_messages(
            message, owner_id=owner_id, edited=False, update_id=owner_id + 50, author_excluded=lambda _: False
        )
        recipient = store.recipient_for_capture(owner_id)
        if recipient is None:
            raise RuntimeError("Missing authorized test vault")
        ref = recipient.record_ref(uuid.uuid4().hex, NOW + RETAIN_SECONDS)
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
    return sealed, markers


def rehearse(public_keys: list[str], sealer: AgeSealer) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="threaddock-vault-fixture-") as directory:
        root = Path(directory)
        primary, backup = root / "synthetic.sqlite3", root / "synthetic-backup.sqlite3"
        with closing(sqlite3.connect(primary)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(EXPERIMENT_SCHEMA)
            store = SQLiteVaultStore(db)
            proof_markers = enroll(store, VaultEnrollment(store, sealer), public_keys)
            sealed, markers = write_fixtures(store, PrivateVaultWriter(sealer, store))
            require(store.get(1, sealed[1].ref.record_id, now=NOW) is None, "Private record leaked across vaults")
            with closing(sqlite3.connect(backup)) as snapshot:
                db.backup(snapshot)
            for path in root.glob("synthetic*"):
                raw = path.read_bytes()
                require(
                    not any(marker in raw for marker in [*markers, *proof_markers, b"AGE-SECRET-KEY-"]),
                    "Found plaintext or a proof secret in the store or backup",
                )

        with closing(sqlite3.connect(backup)) as restored:
            reopened = SQLiteVaultStore(restored)
            require(
                all(
                    reopened.get(owner, record.ref.record_id, now=NOW) == record
                    for owner, record in enumerate(sealed, 1)
                ),
                "Ciphertext changed in the restored store",
            )
            require(
                all(
                    reopened.get(owner, record.ref.record_id, now=NOW + RETAIN_SECONDS) is None
                    for owner, record in enumerate(sealed, 1)
                ),
                "Expired private record still readable",
            )
            require(
                reopened.purge_expired(now=NOW + RETAIN_SECONDS) == 2,
                "Expiry did not remove both records",
            )

    return [
        {"ref": asdict(record.ref), "ciphertext": base64.b64encode(record.ciphertext).decode("ascii")}
        for record in sealed
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--age", required=True, type=Path)
    args = parser.parse_args()
    public_keys = receive()
    if type(public_keys) is not list or len(public_keys) != 2 or not all(isinstance(key, str) for key in public_keys):
        raise SystemExit("Supply exactly two public recipients")
    if public_keys[0] == public_keys[1]:
        raise SystemExit("Fixture recipients must be distinct")
    send("records", rehearse(public_keys, AgeSealer(args.age)))


if __name__ == "__main__":
    main()
