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


def verify_operator_signature(
    receipt: bytes, signature: bytes, public_key_der: bytes, operator_key_sha256: str
) -> None:
    if (
        not 0 < len(receipt) <= 8192
        or len(signature) != 64
        or len(public_key_der) != 44
        or not public_key_der.startswith(KEY_PREFIX)
        or not HEX.fullmatch(operator_key_sha256)
        or not hmac.compare_digest(hashlib.sha256(public_key_der).hexdigest(), operator_key_sha256)
    ):
        raise ValueError("Invalid signed operator receipt")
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

    verify_operator_signature(receipt, signature, public_key_der, pins.operator_key_sha256)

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


REFRESH_SCHEMA = "threaddock-protected-refresh-offsite-v1"
REFRESH_REPORT = "threaddock-protected-refresh-verified-v1"
VAULT_REFRESH_SCHEMA = "threaddock-protected-vault-refresh-offsite-v2"
VAULT_REFRESH_REPORT = "threaddock-protected-vault-refresh-verified-v2"
ACCOUNT_VAULT_PREDECESSOR = "28ad580a4e5b5a9cd4ffbccd1990adeb1cffc56a"
LEGACY_COBALT_ACCOUNT_PREDECESSORS = frozenset(
    {
        "0acb8002f09a3a9a3e18e36f497100b2064112b4",
        "5c9746d09d7b12172954a076ce988f6dca3e4b6e",
        "5dff12465abd16873d367a94ba86f74509eaabe8",
        "94b6487a032f318ac3dd8402bfc552b40476eb8a",
        ACCOUNT_VAULT_PREDECESSOR,
        "b0ded5d6012761bea3c4f7115356ad0361d2db2b",
        "21a72983c15d83f6a551d708db47a2982583a0ba",
    }
)

# Reviewed Account Vault releases without the old Cobalt socket topology.
ACCOUNT_VAULT_PREDECESSORS = LEGACY_COBALT_ACCOUNT_PREDECESSORS | {
    "b03b075bbc59de120966e82acff62652253e5bbb",
    "eabb81cb0365aa1f60a999f1adda0c2e3e8641d9",
    "a7d3c3d5a927b0ce462b6be5e25c1f72b6d03d5d",
    "b52e26f24de9e54102c12aaf27a3852284277f29",
}


def valid_refresh_checkpoint_pin(previous: str, checkpoint_sha256: str | None) -> bool:
    if previous not in ACCOUNT_VAULT_PREDECESSORS:
        return checkpoint_sha256 is None
    return isinstance(checkpoint_sha256, str) and HEX.fullmatch(checkpoint_sha256) is not None


@dataclass(frozen=True)
class RefreshPins:
    previous: str
    candidate: str
    manifest_sha256: str
    nonce: str
    snapshot_sha256: str
    snapshot_created_at: int
    storage_generation: int
    database_version: int
    attachment_version: int
    operator_key_sha256: str
    vault_checkpoint_sha256: str | None = None

    def __post_init__(self):
        if (
            not re.fullmatch(r"[0-9a-f]{40}", self.previous)
            or not re.fullmatch(r"[0-9a-f]{40}", self.candidate)
            or self.previous == self.candidate
            or not valid_refresh_checkpoint_pin(self.previous, self.vault_checkpoint_sha256)
            or not all(
                HEX.fullmatch(v)
                for v in (self.manifest_sha256, self.nonce, self.snapshot_sha256, self.operator_key_sha256)
            )
            or any(
                type(value) is not int or value <= 0
                for value in (
                    self.snapshot_created_at,
                    self.storage_generation,
                    self.database_version,
                    self.attachment_version,
                )
            )
        ):
            raise ValueError("Invalid refresh receipt pins")


def refresh_record(pins: RefreshPins, report: dict, verified_at: int) -> dict:
    expected = {
        "schema": REFRESH_REPORT,
        "snapshot_sha256": pins.snapshot_sha256,
        "storage_generation": pins.storage_generation,
        "database_version": pins.database_version,
        "attachment_version": pins.attachment_version,
    }
    schema = REFRESH_SCHEMA
    if pins.vault_checkpoint_sha256 is not None:
        schema = VAULT_REFRESH_SCHEMA
        expected.update(schema=VAULT_REFRESH_REPORT, vault_checkpoint_sha256=pins.vault_checkpoint_sha256)
    if (
        not isinstance(report, dict)
        or set(report) != set(expected) | {"source_sha256", "promoted"}
        or any(report[k] != v or type(report[k]) is not type(v) for k, v in expected.items())
        or not isinstance(report["source_sha256"], str)
        or not HEX.fullmatch(report["source_sha256"])
        or type(report["promoted"]) is not int
        or not 0 <= report["promoted"] <= 50000
        or type(verified_at) is not int
        or not pins.snapshot_created_at <= verified_at <= pins.snapshot_created_at + 3600
    ):
        raise ValueError("Protected refresh verification report does not match local pins")
    return {
        "schema": schema,
        "previous": pins.previous,
        "candidate": pins.candidate,
        "manifest_sha256": pins.manifest_sha256,
        "nonce": pins.nonce,
        "snapshot_created_at": pins.snapshot_created_at,
        "verified_at": verified_at,
        "verification": report,
    }


def verify_refresh_receipt(
    receipt: bytes, signature: bytes, public_key_der: bytes, pins: RefreshPins, *, now: int
) -> str:
    verify_operator_signature(receipt, signature, public_key_der, pins.operator_key_sha256)
    record = json.loads(receipt, object_pairs_hook=_unique)
    if (
        not isinstance(record, dict)
        or type(record.get("verified_at")) is not int
        or not 0 <= now - record["verified_at"]
        or not 0 <= now - pins.snapshot_created_at <= 3600
        or record != refresh_record(pins, record.get("verification"), record["verified_at"])
    ):
        raise ValueError("Refresh receipt does not match the current backup or release")
    return hashlib.sha256(receipt).hexdigest()
