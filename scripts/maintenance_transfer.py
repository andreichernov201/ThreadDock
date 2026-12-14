"""Publish only ciphertext to the existing download account; transfer signed evidence separately."""

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

from scripts.begin_protected_release import BASE, COMMIT, HEX, _directory, _file, _unique, load_session
from scripts.maintenance_snapshot import AGE_MAGIC
from scripts.preflight_staged_source import _publish, _sync_dir
from scripts.protected_cutover_fence import locked_cutover
from scripts.verify_maintenance_receipt import ReceiptPins, verify_maintenance_receipt

TRANSFER = Path("/var/lib/threaddock-backup-transfer")
FILES = {"receipt.json": 8192, "receipt.sig": 64, "operator.der": 44}


def _publish_ciphertext(base: Path, commit: str, nonce: str, expected: str) -> None:
    if os.geteuid() != 0:
        raise ValueError("Publishing for the confined download account requires the VPS operator")
    if not COMMIT.fullmatch(commit) or not HEX.fullmatch(nonce) or not HEX.fullmatch(expected):
        raise ValueError("Invalid snapshot challenge")
    source = base / "backups" / "protected" / f"{commit}-{nonce}.tar.age"
    if source.resolve(strict=True) != source or TRANSFER.resolve(strict=True) != TRANSFER:
        raise ValueError("Unexpected transfer path")
    import grp

    group = grp.getgrnam("tdbackup").gr_gid
    info = TRANSFER.stat()
    if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, group, 0o750) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("Unexpected confined transfer directory")
    # Keep any prior ciphertext separate. Never overwrite the original snapshot under /opt.
    target = TRANSFER / "snapshot.tar.age"
    fd = os.open(source, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream, tempfile.NamedTemporaryFile(dir=TRANSFER, prefix=".protected-") as out:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != base.stat().st_uid
            or stat.S_IMODE(info.st_mode) != 0o400
            or stream.read(len(AGE_MAGIC)) != AGE_MAGIC
        ):
            raise ValueError("Only a private age ciphertext snapshot can be transferred")
        stream.seek(0)
        digest = hashlib.sha256()
        while chunk := stream.read(1024**2):
            digest.update(chunk)
            out.write(chunk)
        if not hmac.compare_digest(digest.hexdigest(), expected):
            raise ValueError("Ciphertext digest differs from the maintenance challenge")
        out.flush()
        os.fchown(out.fileno(), 0, group)
        os.fchmod(out.fileno(), 0o640)
        os.fsync(out.fileno())
        if os.path.lexists(target):
            prior = target.lstat()
            if not stat.S_ISREG(prior.st_mode) or prior.st_uid != 0 or prior.st_mode & 0o022:
                raise ValueError("Unexpected previous transfer target")
            with target.open("rb") as previous:
                if previous.read(len(AGE_MAGIC)) != AGE_MAGIC:
                    raise ValueError("Previous transfer is not age ciphertext")
            os.link(target, TRANSFER / f"previous-{nonce}.tar.age", follow_symlinks=False)
        # Keep NamedTemporaryFile's pathname so cleanup cannot remove the target.
        os.link(out.name, TRANSFER / f".ready-{nonce}", follow_symlinks=False)
        os.replace(TRANSFER / f".ready-{nonce}", target)
        _sync_dir(TRANSFER)


def pack_receipt(directory: Path) -> str:
    _directory(directory)
    content = {name: base64.b64encode(_file(directory / name, limit)).decode("ascii") for name, limit in FILES.items()}
    return base64.b64encode(json.dumps(content, sort_keys=True).encode()).decode("ascii")


def import_receipt(base: Path, commit: str, encoded: bytes) -> None:
    if len(encoded) > 16000:
        raise ValueError("Signed confirmation packet exceeds size limit")
    packet = json.loads(base64.b64decode(encoded.strip(), validate=True), object_pairs_hook=_unique)
    if packet.keys() != FILES.keys():
        raise ValueError("Unexpected signed confirmation packet")
    data = {name: base64.b64decode(value, validate=True) for name, value in packet.items()}
    if not all(0 < len(data[name]) <= limit for name, limit in FILES.items()):
        raise ValueError("Invalid signed confirmation file size")
    with locked_cutover(base):
        session = load_session(base, commit)
        if session.snapshot_sha256 is None:
            raise ValueError("No matching complete snapshot")
        signed = json.loads(data["receipt.json"], object_pairs_hook=_unique)
        pins = ReceiptPins(
            commit,
            session.policy.manifest_sha256,
            session.snapshot_sha256,
            session.maintenance_nonce,
            session.policy.operator_key_sha256,
            session.fence_started_at,
            signed["source_sha256"],
        )
        verify_maintenance_receipt(
            data["receipt.json"], data["receipt.sig"], data["operator.der"], pins, now=int(time.time())
        )
        directory = base / "shared" / "protected" / commit
        _directory(directory)
        with tempfile.TemporaryDirectory(dir=directory, prefix=".offsite-") as work:
            scratch = Path(work) / "receipt"
            scratch.mkdir(mode=0o700)
            for name, payload in data.items():
                fd = os.open(scratch / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
            _sync_dir(scratch)
            _publish(scratch, directory / "offsite-receipt")
            _sync_dir(directory)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    publish = modes.add_parser("publish")
    for arg in ("commit", "nonce", "snapshot_sha256"):
        publish.add_argument(arg)
    challenge = modes.add_parser("challenge")
    challenge.add_argument("commit")
    packed = modes.add_parser("pack")
    packed.add_argument("directory", type=Path)
    accept = modes.add_parser("import")
    accept.add_argument("commit")
    args = parser.parse_args()
    try:
        if args.mode == "publish":
            _publish_ciphertext(BASE, args.commit, args.nonce, args.snapshot_sha256)
            print("encrypted-snapshot-transfer-ready")
        elif args.mode == "challenge":
            session = load_session(BASE, args.commit)
            if session.snapshot_sha256 is None:
                raise ValueError("No matching complete snapshot")
            print(
                json.dumps(
                    {
                        "commit": args.commit,
                        "manifest_sha256": session.policy.manifest_sha256,
                        "snapshot_sha256": session.snapshot_sha256,
                        "maintenance_nonce": session.maintenance_nonce,
                        "operator_key_sha256": session.policy.operator_key_sha256,
                        "snapshot_created_at": session.snapshot_created_at,
                    },
                    sort_keys=True,
                )
            )
        elif args.mode == "pack":
            print(pack_receipt(args.directory))
        else:
            import_receipt(BASE, args.commit, sys.stdin.buffer.read(16001))
            print("signed-offsite-restore-confirmed")
    except (OSError, ValueError, TypeError, KeyError, binascii.Error):
        parser.exit(
            1, "Maintenance transfer refused. No service was changed; inspect transfer state before retrying.\n"
        )


if __name__ == "__main__":
    main()
