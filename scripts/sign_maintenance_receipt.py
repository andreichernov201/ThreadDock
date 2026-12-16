"""Rehearse a legacy maintenance restore locally and sign a non-secret receipt."""

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import closing
from pathlib import Path, PurePosixPath

from scripts.backup import DATABASE, age_environment, disposable_download_cache, fingerprint
from scripts.restore import MAX_BYTES
from scripts.verify_maintenance_receipt import CHECKS, HEX, KEY_PREFIX, SCHEMA
from storage.v2_schema import validate_legacy_source

OWNER = r"[1-9][0-9]{0,18}"
REGULAR_MEDIA = re.compile(rf"archive/(?:blobs|cache)/{OWNER}/[a-f0-9]{{32}}")
DIR = re.compile(rf"archive(?:/(?:blobs|cache)(?:/{OWNER})?|/(?:exports|uploads))?|cache|work|logs")
DIAGNOSTIC = re.compile(r"app\.lock|logs/app\.log(?:\.[1-4])?")
BINDING = "threaddock-maintenance-receipt"


def _file(path: Path, *, private: bool = True):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    stream = os.fdopen(fd, "rb")
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or (private and info.st_mode & 0o077)
    ):
        stream.close()
        raise ValueError("Untrusted local input")
    return stream


def _private(path: Path) -> None:
    info = path.lstat()
    if (
        path != path.resolve(strict=True)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("Private directory required")


def _untar(stream, root: Path) -> dict[str, int]:
    files: dict[str, int] = {}
    seen: set[str] = set()
    stream_budget = MAX_BYTES
    restore_budget = min(MAX_BYTES, max(0, shutil.disk_usage(root).free - 256 * 1024**2))
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for index, entry in enumerate(archive):
            if index >= 100_002 or not 0 <= entry.size <= stream_budget:
                raise ValueError("Recovery inventory limit exceeded")
            name = entry.name.removeprefix("./")
            parts = PurePosixPath(name).parts
            if name in (".", "") and index == 0 and entry.isdir() and entry.size == 0:
                continue
            if not parts or tuple(name.split("/")) != parts or any(p in (".", "..") for p in parts) or name in seen:
                raise ValueError("Unsafe recovery path")
            seen.add(name)
            destination = root / name
            if entry.type == tarfile.DIRTYPE and entry.size == 0:
                if disposable_download_cache(name, directory=True):
                    continue
                if DIR.fullmatch(name):
                    destination.mkdir(mode=0o700)
                    continue
            stream_budget -= entry.size
            if (
                entry.type == tarfile.REGTYPE
                and entry.sparse is None
                and entry.size > 0
                and disposable_download_cache(name, directory=False)
            ):
                # tarfile consumes this member on the next iteration. The full
                # ciphertext is kept, but its disposable bytes are not restored.
                continue
            if (
                entry.type != tarfile.REGTYPE
                or entry.sparse is not None
                or not (name == DATABASE or REGULAR_MEDIA.fullmatch(name) or DIAGNOSTIC.fullmatch(name))
            ):
                raise ValueError("Unexpected legacy snapshot entry")
            restore_budget -= entry.size
            if restore_budget < 0:
                raise ValueError("Insufficient space for snapshot recovery")
            content = archive.extractfile(entry)
            if content is None:
                raise ValueError("Missing recovery entry")
            with content, os.fdopen(os.open(destination, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb") as target:
                shutil.copyfileobj(content, target)
                if target.tell() != entry.size:
                    raise ValueError("Short recovery entry")
            if name == DATABASE or REGULAR_MEDIA.fullmatch(name):
                files[name] = entry.size
    if not files.get(DATABASE):
        raise ValueError("Legacy database missing")
    while chunk := stream.read(1024**2):
        if any(chunk):
            raise ValueError("Unexpected bytes following the archive")
    return files


def _verify_tree(root: Path, files: dict[str, int]) -> None:
    remaining = set(files) - {DATABASE}
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("ATTACH DATABASE ? AS legacy", (str(root / DATABASE),))
        validate_legacy_source(db)
        db.execute("BEGIN")
        try:
            db.execute("INSERT INTO legacy.archive_search(archive_search) VALUES ('integrity-check')")
        finally:
            db.rollback()
        if db.execute("""SELECT 1 FROM legacy.deliveries d LEFT JOIN legacy.jobs j ON j.id=d.job_id
                         WHERE j.id IS NULL OR d.piece<0 OR NOT json_valid(d.message_ids)
                         OR json_type(d.message_ids)!='array' OR j.status IS NULL LIMIT 1""").fetchone():
            raise ValueError("Invalid delivery references")
        for owner, identifier, size, path, cached, pinned in db.execute(
            """SELECT owner_id,id,size,local_path,0,0 FROM legacy.archive_media WHERE local_path IS NOT NULL
               UNION ALL
               SELECT a.owner_id,a.id,p.size,a.local_path,1,p.pinned FROM legacy.archive_media_cache p
               LEFT JOIN legacy.archive_media a ON a.id=p.media_id"""
        ):
            blob = f"archive/blobs/{owner}/{identifier}"
            cache = f"archive/cache/{owner}/{identifier}"
            if (
                not REGULAR_MEDIA.fullmatch(blob)
                or type(size) is not int
                or size < 0
                or (not cached and f"archive/{path}" != blob)
                or (cached and (path is not None or pinned not in (0, 1)))
            ):
                raise ValueError("Invalid attachment reference")
            if cached and cache in files and blob in files:
                raise ValueError("Ambiguous attachment copy")
            target = cache if cached and cache in files else blob
            if target not in remaining or files[target] != size or (cached and target == blob and pinned != 1):
                raise ValueError("Missing or invalid attachment")
            remaining.remove(target)
        if remaining:
            raise ValueError("Unaccounted snapshot files")


def _decrypt(source, identity: Path, restored: Path) -> dict[str, int]:
    with subprocess.Popen(
        ["age", "--decrypt", "-i", str(identity)],
        stdin=source,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=age_environment(),
    ) as process:
        try:
            with process.stdout as stream:
                files = _untar(stream, restored)
            if process.wait(timeout=15):
                raise ValueError("Snapshot decryption failed")
            return files
        except BaseException:
            process.kill()
            process.wait()
            raise


def _publish_receipt(destination: Path, record: bytes, signer: Path, public_pin: str, openssl: str) -> None:
    public = subprocess.run(
        [openssl, "pkey", "-in", str(signer), "-pubout", "-outform", "DER"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=15,
    ).stdout
    if (
        len(public) != 44
        or not public.startswith(KEY_PREFIX)
        or not hmac.compare_digest(hashlib.sha256(public).hexdigest(), public_pin)
    ):
        raise ValueError("Independent signer does not match the operator pin")
    destination.mkdir(mode=0o700)
    try:
        receipt = destination / "receipt.json"
        receipt.write_bytes(record)
        subprocess.run(
            [
                openssl,
                "pkeyutl",
                "-sign",
                "-rawin",
                "-inkey",
                str(signer),
                "-in",
                str(receipt),
                "-out",
                str(destination / "receipt.sig"),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=15,
        )
        (destination / "operator.der").write_bytes(public)
        for file in destination.iterdir():
            file.chmod(0o600)
    except BaseException:
        shutil.rmtree(destination)
        raise


def sign_receipt(
    *,
    snapshot: Path,
    identity: Path,
    signer: Path,
    work: Path,
    destination: Path,
    commit: str,
    manifest_sha256: str,
    snapshot_sha256: str,
    maintenance_nonce: str,
    operator_key_sha256: str,
    snapshot_created_at: int,
    openssl: str = "openssl",
) -> None:
    if (
        not re.fullmatch(r"[a-f0-9]{40}", commit)
        or not all(HEX.fullmatch(v) for v in (manifest_sha256, snapshot_sha256, maintenance_nonce, operator_key_sha256))
        or not 0 <= time.time() - snapshot_created_at <= 3600
        or identity.resolve(strict=True) == signer.resolve(strict=True)
    ):
        raise ValueError("Invalid release, snapshot or signing pins")
    _private(work)
    _private(destination.parent)
    for path in (identity, signer):
        with _file(path):
            pass
    with _file(snapshot) as encrypted, tempfile.TemporaryDirectory(prefix=BINDING + ".", dir=work) as staged:
        if hashlib.file_digest(encrypted, "sha256").hexdigest() != snapshot_sha256:
            raise ValueError("Ciphertext digest does not match")
        encrypted.seek(0)
        restored = Path(staged)
        files = _decrypt(encrypted, identity, restored)
        checked_bytes = {}
        for name, size in files.items():
            with _file(restored / name) as stream:
                checked_bytes[name] = (size, hashlib.file_digest(stream, "sha256").digest())
        source_sha256 = fingerprint(checked_bytes)
        _verify_tree(restored, files)
        encrypted.seek(0)
        if hashlib.file_digest(encrypted, "sha256").hexdigest() != snapshot_sha256:
            raise ValueError("Ciphertext changed during restore")

    now = int(time.time())
    if not 0 <= now - snapshot_created_at <= 3600:
        raise ValueError("Snapshot expired during recovery")
    receipt = {
        "schema": SCHEMA,
        "commit": commit,
        "manifest_sha256": manifest_sha256,
        "snapshot_sha256": snapshot_sha256,
        "restored_from_sha256": snapshot_sha256,
        "source_sha256": source_sha256,
        "maintenance_nonce": maintenance_nonce,
        "snapshot_created_at": snapshot_created_at,
        "verified_at": now,
        "checks": dict.fromkeys(CHECKS, "PASS"),
    }
    _publish_receipt(
        destination, json.dumps(receipt, sort_keys=True).encode() + b"\n", signer, operator_key_sha256, openssl
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "identity", "signer", "work", "destination"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    for name in ("commit", "manifest-sha256", "snapshot-sha256", "maintenance-nonce", "operator-key-sha256"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--snapshot-created-at", type=int, required=True)
    parser.add_argument("--openssl", default="openssl", help="Path to OpenSSL 3, not the system LibreSSL")
    args = parser.parse_args()
    try:
        home = Path.home().resolve(strict=True)
        if (
            sys.platform != "darwin"
            or not args.work.is_relative_to(home)
            or args.work.stat().st_dev != home.stat().st_dev
            or args.work.stat().st_dev != Path("/System/Volumes/Data").stat().st_dev
            or not subprocess.run(
                ["/usr/bin/fdesetup", "status"],
                check=True,
                capture_output=True,
                timeout=15,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            ).stdout.startswith(b"FileVault is On.")
        ):
            raise ValueError("Use a private working directory on the Mac's FileVault-protected system data volume")
        sign_receipt(**vars(args))
    except (OSError, ValueError, tarfile.TarError, sqlite3.Error, subprocess.SubprocessError):
        parser.exit(1, "Local recovery or receipt signing failed; no PASS receipt was produced.\n")
    print(f"maintenance-receipt-ready: {str(args.destination)!r}")


if __name__ == "__main__":
    main()
