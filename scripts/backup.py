"""Back up a stopped bot. Use --recipients for a streaming encrypted .tar.age copy.

The legacy tar.gz format remains available for deployment compatibility.
Only timestamped database-only deployment copies are eligible for pruning.
"""

import argparse
import hashlib
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

BLOB = re.compile(r"archive/blobs/[0-9]+/[0-9a-f]{32}")
PARTIAL = re.compile(r"[0-9a-f]{32}(?:\.[0-9a-f]{32})?\.part")
DATABASE = "threaddock.sqlite3"
DATABASE_FILES = {DATABASE + suffix for suffix in ("", "-wal", "-shm", "-journal")}


def fingerprint(files) -> str:
    # Same canonical path/byte commitment as the offline migration rehearsal.
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("ascii") + b"\0" + files[name][1])
    return digest.hexdigest()


def age_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR"}}


def _persistent_files(source: Path, database_only: bool):
    # Explicitly exclude credentials, diagnostics, temporary uploads and caches.
    if database_only and not any(source.iterdir()):
        return  # Initial deployment on a newly created empty volume.
    for name in sorted(DATABASE_FILES):
        path = source / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            if name == DATABASE:
                raise
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Invalid database file")
        yield path
    if database_only:
        return
    blobs = source / "archive" / "blobs"
    if any(p.is_symlink() or p.is_junction() for p in (blobs.parent, blobs)):
        raise ValueError("Invalid blob directory")
    if blobs.exists():
        for owner in blobs.iterdir():
            if owner.is_symlink() or owner.is_junction() or not owner.is_dir() or not owner.name.isdecimal():
                raise ValueError("Invalid owner directory")
            for path in owner.iterdir():
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Invalid blob")
                if PARTIAL.fullmatch(path.name):
                    continue
                if not BLOB.fullmatch(path.relative_to(source).as_posix()):
                    raise ValueError("Unexpected attachment name")
                yield path


def pinned_media(db: sqlite3.Connection):
    """Only retained objects waiting for promotion. Older databases had no prefetch index."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='archive_media_cache'").fetchone():
        return
    for owner, identifier, size, path in db.execute(
        """SELECT a.owner_id, a.id, p.size, a.local_path FROM archive_media_cache p
           LEFT JOIN archive_media a ON a.id=p.media_id WHERE p.pinned=1"""
    ):
        name = f"archive/blobs/{owner}/{identifier}"
        if path is not None or not BLOB.fullmatch(name) or not isinstance(size, int) or size < 0:
            raise ValueError("Invalid pinned attachment")
        yield name, size


def estimate_stream_bytes(source: Path) -> int:
    """Preflight metadata only. Include all prefetch candidates without opening live SQLite."""
    size = 1024**2
    for path in _persistent_files(source, False):
        size += path.stat().st_size + 4096
    cache = source / "archive" / "cache"
    if cache.is_symlink() or cache.is_junction():
        raise ValueError("Invalid prefetch cache")
    if cache.exists():
        for owner in cache.iterdir():
            if owner.is_symlink() or owner.is_junction() or not owner.is_dir():
                raise ValueError("Invalid prefetch owner")
            for path in owner.iterdir():
                size += path.lstat().st_size + 4096
    return size + size // 100


def _pending_files(source: Path):
    # The volume is stopped. Without a WAL, immutable prevents SQLite creating
    # sidecars. With a WAL, use a private in-memory WAL index, never ignore commits.
    journal = source / (DATABASE + "-journal")
    if journal.exists() and journal.stat().st_size:
        raise ValueError("Resolve the rollback journal on an isolated copy before reading the archive index")
    wal = source / (DATABASE + "-wal")
    options = "immutable=1"
    if wal.exists() and wal.stat().st_size:
        options = "vfs=win32-none" if os.name == "nt" else "vfs=unix-none"
    uri = (source / DATABASE).as_uri() + "?mode=ro&" + options
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        for name, size in pinned_media(db):
            target = source / name
            cached = source / name.replace("archive/blobs/", "archive/cache/", 1)
            if any(p.is_symlink() or p.is_junction() for p in (cached.parent.parent, cached.parent, cached)):
                raise ValueError("Invalid pinned attachment path")
            if target.exists():
                # The rename completed before the SQLite transaction. The blob
                # was already included by _persistent_files above.
                if cached.exists() or target.stat().st_size != size:
                    raise ValueError("Inconsistent pinned attachment")
                continue
            info = cached.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
                raise ValueError("Invalid pinned attachment")
            yield cached, name


def _members(source: Path, database_only: bool):
    for path in _persistent_files(source, database_only):
        yield path, path.relative_to(source).as_posix()
    if not database_only:
        yield from _pending_files(source)


def _write_member(archive: tarfile.TarFile, path: Path, name: str, *, database_only: bool) -> None:
    with path.open("rb") as stream:
        entry = tarfile.TarInfo(name)
        entry.size = os.fstat(stream.fileno()).st_size
        entry.mode = 0o600
        entry.pax_headers = {
            "ThreadDock.scope": "database" if database_only else "full",
            "ThreadDock.sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
        }
        stream.seek(0)
        archive.addfile(entry, stream)


def _write_archive(archive: tarfile.TarFile, source: Path, database_only: bool) -> None:
    for path, name in _members(source, database_only):
        _write_member(archive, path, name, database_only=database_only)


def _age_command(recipients: Path) -> list[str]:
    return ["age", "--encrypt", "-R", str(recipients)]


def _encrypt(source, output, recipients: Path, database_only: bool):
    with subprocess.Popen(
        _age_command(recipients),
        env=age_environment(),
        stdin=subprocess.PIPE,
        stdout=output,
        stderr=subprocess.DEVNULL,
    ) as process:
        with process.stdin, tarfile.open(fileobj=process.stdin, mode="w|") as archive:
            _write_archive(archive, source, database_only)
        if process.wait():
            raise ValueError("Backup encryption failed")


def _prune(destination: Path, keep: int) -> None:
    pattern = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{40}\.database\.tar\.(?:gz|age)$")
    copies = sorted(
        p for p in destination.parent.iterdir() if p.is_file() and not p.is_symlink() and pattern.fullmatch(p.name)
    )
    for old in copies[:-keep]:
        if old != destination:
            old.unlink()


def backup(
    source: Path,
    destination: Path,
    *,
    database_only: bool = False,
    keep: int = 0,
    recipients: Path | None = None,
    check: bool = False,
    require_space: bool = False,
) -> None:
    source = source.resolve(strict=True)
    stream = destination == Path("-")
    if stream and (recipients is None or keep or database_only):
        raise ValueError("Streaming requires an encrypted full backup without pruning")
    if not source.is_dir() or (not stream and destination.resolve().is_relative_to(source)):
        raise ValueError("Backup destination must be outside the data volume")
    if not stream and (destination.exists() or destination.is_symlink()):
        raise FileExistsError("Backup already exists")
    if keep < 0 or (not stream and destination.name.lower().endswith(".age") != (recipients is not None)):
        raise ValueError("Use --recipients with an .age destination and a nonnegative retention count")
    if require_space and (not check or database_only or recipients is None or stream):
        raise ValueError("Space preflight requires checking a full encrypted backup to a file")
    if recipients is not None:
        if recipients.is_symlink():
            raise ValueError("Invalid recipients path")
        recipients = recipients.resolve(strict=True)
        if not recipients.is_file() or recipients.is_relative_to(source):
            raise ValueError("Keep the age recipients file outside the data volume")
    if check:
        if require_space:
            estimate = estimate_stream_bytes(source)
            if not (source / DATABASE).stat().st_size:
                raise ValueError("An existing nonempty database is required for a controlled update")
            reserve = max(64 * 1024**2, estimate // 10)
            if shutil.disk_usage(destination.parent).free < estimate + reserve:
                raise ValueError("Insufficient space for full backup and safety reserve")
        # Probe the exact age executable and public recipients, never the live database.
        if recipients is not None:
            result = subprocess.run(
                _age_command(recipients),
                env=age_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=False,
            )
            if result.returncode:
                raise ValueError("Invalid age configuration")
        return
    if stream:
        _encrypt(source, sys.stdout.buffer, recipients, False)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=destination.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as output:
            if recipients is not None:
                _encrypt(source, output, recipients, database_only)
            else:
                with tarfile.open(fileobj=output, mode="w:gz", compresslevel=1) as archive:
                    _write_archive(archive, source, database_only)
            output.flush()
            os.fsync(output.fileno())
        # Same filesystem, atomically publish without replacing an existing path.
        os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    if keep:
        _prune(destination, keep)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-only", action="store_true")
    parser.add_argument("--check", action="store_true", help="Check options and age recipients without copying data")
    parser.add_argument("--require-space", action="store_true", help="Require a metadata-only full backup space check")
    parser.add_argument("--recipients", type=Path, help="age recipients file outside the data volume")
    parser.add_argument("--keep", type=int, default=0)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path, help="Output path or - for a full encrypted stream")
    arguments = parser.parse_args()
    try:
        backup(**vars(arguments))
        if arguments.check and arguments.destination == Path("-"):
            print(estimate_stream_bytes(arguments.source.resolve(strict=True)))
    except (OSError, ValueError, tarfile.TarError, subprocess.TimeoutExpired, sqlite3.Error):
        parser.exit(1, "Backup failed. Check the stopped volume, output path, free space and age configuration.\n")
