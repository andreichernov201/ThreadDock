"""Verify an off-host backup/restore receipt; never grant write permission."""

import hashlib
import hmac
import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

SCHEMA = "threaddock-production-offsite-v1"
KEY_PREFIX = bytes.fromhex("302a300506032b6570032100")
CHECKS = frozenset(
    {
        "snapshot_decryption",
        "complete_restore",
        "sqlite_integrity",
        "foreign_keys",
        "archive_inventory",
        "attachment_integrity",
    }
)
HEX = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class ReceiptPins:
    commit: str
    manifest_sha256: str
    snapshot_sha256: str
    maintenance_nonce: str
    operator_key_sha256: str
    fence_started_at: int
    source_sha256: str


def _unique(items: list) -> dict:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Duplicate receipt field")
    return obj


def verify_maintenance_receipt(
    receipt: bytes,
    signature: bytes,
    public_key_der: bytes,
    pins: ReceiptPins,
    *,
    now: int,
    max_age_seconds: int = 3600,
) -> str:
    """Return receipt hash if independently signed and bound to this cutover.

    Pins, current time, and policy must come from the trusted host, not the receipt.
    The signing operator attests the restore checks; no archive is read here.
    """
    if (
        not 0 < len(receipt) <= 8192
        or len(signature) != 64
        or len(public_key_der) != 44
        or not public_key_der.startswith(KEY_PREFIX)
        or not hmac.compare_digest(hashlib.sha256(public_key_der).hexdigest(), pins.operator_key_sha256)
        or not re.fullmatch(r"[a-f0-9]{40}", pins.commit)
        or not all(
            HEX.fullmatch(v)
            for v in (pins.manifest_sha256, pins.snapshot_sha256, pins.maintenance_nonce, pins.source_sha256)
        )
        or not 0 < max_age_seconds <= 86400
    ):
        raise ValueError("Invalid maintenance receipt or trusted pins")

    try:
        with tempfile.TemporaryDirectory() as work:
            for name, value in (
                ("operator.der", public_key_der),
                ("receipt.json", receipt),
                ("receipt.sig", signature),
            ):
                (Path(work) / name).write_bytes(value)
            subprocess.run(
                [
                    "openssl",
                    "pkeyutl",
                    "-verify",
                    "-rawin",
                    "-pubin",
                    "-keyform",
                    "DER",
                    "-inkey",
                    "operator.der",
                    "-in",
                    "receipt.json",
                    "-sigfile",
                    "receipt.sig",
                ],
                cwd=work,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Maintenance receipt signature rejected") from exc

    record = json.loads(receipt, object_pairs_hook=_unique)
    expected = {
        "schema": SCHEMA,
        "commit": pins.commit,
        "manifest_sha256": pins.manifest_sha256,
        "snapshot_sha256": pins.snapshot_sha256,
        "restored_from_sha256": pins.snapshot_sha256,
        "source_sha256": pins.source_sha256,
        "maintenance_nonce": pins.maintenance_nonce,
        "checks": dict.fromkeys(CHECKS, "PASS"),
    }
    timestamps = {"snapshot_created_at", "verified_at"}
    if (
        not isinstance(record, dict)
        or set(record) != expected.keys() | timestamps
        or any(record[key] != value for key, value in expected.items())
        or any(type(record[key]) is not int for key in timestamps)
        or not 0 < pins.fence_started_at <= record["snapshot_created_at"] <= record["verified_at"] <= now
        or now - record["snapshot_created_at"] > max_age_seconds
    ):
        raise ValueError("Receipt does not match the current backup or restore policy")
    return hashlib.sha256(receipt).hexdigest()
