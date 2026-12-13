"""Back up a stopped bot. Use --recipients for a streaming encrypted .tar.age copy.

The legacy tar.gz format remains available for deployment compatibility.
Only timestamped database-only deployment copies are eligible for pruning.
"""

import argparse
import hashlib
import os
import re
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path

BLOB = re.compile(r"archive/blobs/[0-9]+/[0-9a-f]{32}")
PARTIAL = re.compile(r"[0-9a-f]{32}(?:\.[0-9a-f]{32})?\.part")
DATABASE = "threaddock.sqlite3"
DATABASE_FILES = {DATABASE + suffix for suffix in ("", "-wal", "-shm", "-journal")}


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


def _write_archive(archive: tarfile.TarFile, source: Path, database_only: bool) -> None:
    for path in _persistent_files(source, database_only):
        with path.open("rb") as stream:
            entry = tarfile.TarInfo(path.relative_to(source).as_posix())
            entry.size = os.fstat(stream.fileno()).st_size
            entry.mode = 0o600
            entry.pax_headers = {
                "ThreadDock.scope": "database" if database_only else "full",
                "ThreadDock.sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
            }
            stream.seek(0)
            archive.addfile(entry, stream)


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
) -> None:
    source = source.resolve(strict=True)
    if not source.is_dir() or destination.resolve().is_relative_to(source):
        raise ValueError("Backup destination must be outside the data volume")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Backup already exists")
    if keep < 0 or destination.name.lower().endswith(".age") != (recipients is not None):
        raise ValueError("Use --recipients with an .age destination and a nonnegative retention count")
    if recipients is not None:
        if recipients.is_symlink():
            raise ValueError("Invalid recipients path")
        recipients = recipients.resolve(strict=True)
        if not recipients.is_file() or recipients.is_relative_to(source):
            raise ValueError("Keep the age recipients file outside the data volume")
    if check:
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
    parser.add_argument("--recipients", type=Path, help="age recipients file outside the data volume")
    parser.add_argument("--keep", type=int, default=0)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    arguments = parser.parse_args()
    try:
        backup(**vars(arguments))
    except (OSError, ValueError, tarfile.TarError, subprocess.TimeoutExpired):
        parser.exit(1, "Backup failed. Check the stopped volume, output path, free space and age configuration.\n")
