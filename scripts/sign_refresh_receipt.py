"""Sign an operator-verified raw protected refresh report locally on the Mac."""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from scripts.sign_maintenance_receipt import _file, _private, _publish_receipt
from scripts.verify_maintenance_receipt import RefreshPins, _unique, refresh_record


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("report", "signer", "destination"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("previous", "candidate", "manifest-sha256", "nonce", "snapshot-sha256", "operator-key-sha256"):
        parser.add_argument("--" + name, required=True)
    for name in ("snapshot-created-at", "storage-generation", "database-version", "attachment-version"):
        parser.add_argument("--" + name, type=int, required=True)
    parser.add_argument("--vault-checkpoint-sha256", help="Digest of the independently held current Vault checkpoint")
    parser.add_argument("--openssl", default="openssl", help="OpenSSL 3, not system LibreSSL")
    parser.add_argument(
        "--verified-offline",
        action="store_true",
        required=True,
        help="Attest that a verified offline Backup image produced the exact checked report",
    )
    args = parser.parse_args()
    try:
        home = Path.home().resolve(strict=True)
        _private(args.report.parent)
        _private(args.destination.parent)
        if (
            sys.platform != "darwin"
            or args.report == args.signer
            or not all(
                path.is_relative_to(home) and path.stat().st_dev == home.stat().st_dev
                for path in (args.report, args.signer, args.destination.parent)
            )
            or home.stat().st_dev != Path("/System/Volumes/Data").stat().st_dev
            or not subprocess.run(
                ["/usr/bin/fdesetup", "status"],
                capture_output=True,
                check=True,
                timeout=15,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            ).stdout.startswith(b"FileVault is On.")
        ):
            raise ValueError("FileVault-protected Mac local inputs required")
        with _file(args.signer):
            pass
        with _file(args.report) as report:
            raw = report.read(8193)
        if len(raw) > 8192:
            raise ValueError("Excessive report")
        pins = RefreshPins(
            args.previous,
            args.candidate,
            args.manifest_sha256,
            args.nonce,
            args.snapshot_sha256,
            args.snapshot_created_at,
            args.storage_generation,
            args.database_version,
            args.attachment_version,
            args.operator_key_sha256,
            vault_checkpoint_sha256=args.vault_checkpoint_sha256,
        )
        receipt = refresh_record(pins, json.loads(raw, object_pairs_hook=_unique), int(time.time()))
        _publish_receipt(
            args.destination,
            json.dumps(receipt, sort_keys=True).encode() + b"\n",
            args.signer,
            pins.operator_key_sha256,
            args.openssl,
        )
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        parser.exit(1, "Refresh receipt signing refused. No admission receipt was produced.\n")
    print("protected-refresh-receipt-ready")


if __name__ == "__main__":
    main()
