"""Hold the maintenance lock through the first authorized protected start."""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from scripts.protected_cutover_fence import CutoverPins, FenceRefused, locked_cutover
from scripts.protected_writer_readiness import verify_cutover_readiness
from scripts.verify_maintenance_receipt import ReceiptPins, verify_maintenance_receipt


@dataclass(frozen=True)
class OffsiteProof:
    receipt: bytes
    signature: bytes
    public_key_der: bytes
    pins: ReceiptPins


@contextmanager
def authorize_first_start(
    base: Path,
    pins: CutoverPins,
    offsite: OffsiteProof,
    *,
    old_container_id: str,
    old_image_id: str,
    verify_migration: Callable[[CutoverPins], bool],
    before_admission: Callable[[CutoverPins], None] | None = None,
) -> Iterator[str]:
    """Yield the receipt hash after durable admission; caller starts under the lock.

    The caller must pass out-of-band host pins and a real read-only migration
    verifier, not flags from workflow inputs. Failure during startup does not
    reopen the legacy writer.
    """
    if (offsite.pins.commit, offsite.pins.snapshot_sha256) != (pins.commit, pins.backup_sha256):
        raise FenceRefused("Off-host restore receipt does not match the fenced release")
    receipt_hash = ""

    def verify(expected: CutoverPins) -> bool:
        nonlocal receipt_hash
        receipt_hash = verify_maintenance_receipt(
            offsite.receipt, offsite.signature, offsite.public_key_der, offsite.pins, now=int(time.time())
        )
        if verify_migration(expected) is not True:
            return False
        verify_cutover_readiness(
            old_container_id=old_container_id,
            old_image_id=old_image_id,
            source_volume=expected.source_volume,
            candidate_volume=expected.candidate_volume,
        )
        if before_admission is not None:
            before_admission(expected)
        return True

    with locked_cutover(base) as fence:
        fence.allow_candidate_writes(pins, verify)
        yield receipt_hash
