"""Rehearse restoration of a full encrypted ThreadDock backup into a new private directory."""

import argparse
import hashlib
import os
import shutil
import sqlite3
import subprocess
import tarfile
from contextlib import closing
from pathlib import Path

from scripts.backup import BLOB, DATABASE, DATABASE_FILES, VAULT_FILE, age_environment, pinned_media, vault_files

MAX_BYTES = 32 * 1024**3


def _unpack(stream, destination: Path, max_bytes: int) -> None:
    # Never apply tar permissions, owners, links, directory entries or arbitrary paths.
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for entry in archive:
            if (
                entry.type != tarfile.REGTYPE
                or entry.sparse is not None
                or entry.pax_headers.get("ThreadDock.scope") != "full"
                or not 0 <= entry.size <= max_bytes
                or (
                    entry.name not in DATABASE_FILES
                    and not BLOB.fullmatch(entry.name)
                    and not VAULT_FILE.fullmatch(entry.name)
                )
            ):
                raise ValueError("Invalid full backup member")
            max_bytes -= entry.size
            path = destination / entry.name
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (
                archive.extractfile(entry) as source,
                os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output,
            ):
                shutil.copyfileobj(source, output)
            with path.open("rb") as restored:
                if hashlib.file_digest(restored, "sha256").hexdigest() != entry.pax_headers.get("ThreadDock.sha256"):
                    raise ValueError("Bad file digest")


def _verify(destination: Path) -> int:
    # Open only the recovered copy. Never start the application or run migrations.
    if list(vault_files(destination)):
        for directory in ("", "control", "witness", "archive", "archive/objects"):
            folder = destination / "private-vault" / directory
            folder.mkdir(mode=0o700, exist_ok=True)
            folder.chmod(0o700)
    uri = (destination / DATABASE).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("SQLite integrity check failed")
        db.execute("BEGIN")
        try:
            db.execute("INSERT INTO archive_search(archive_search) VALUES ('integrity-check')")
        finally:
            db.rollback()
        blobs = 0
        for owner, identifier, path, size in db.execute(
            "SELECT owner_id,id,local_path,size FROM archive_media WHERE local_path IS NOT NULL"
        ):
            expected = f"archive/blobs/{owner}/{identifier}"
            if (
                not BLOB.fullmatch(expected)
                or f"archive/{path}" != expected
                or (destination / expected).stat().st_size != size
            ):
                raise ValueError("Invalid archive attachment")
            blobs += 1
        for name, size in pinned_media(db):
            if (destination / name).stat().st_size != size:
                raise ValueError("Invalid pending attachment")
            blobs += 1
        return blobs


def require_current_checkpoint(destination: Path, current_checkpoint: Path | None) -> None:
    """Never use the checkpoint bundled with a backup as its own rollback authority."""
    recovered = destination / "private-vault/control/latest.json"
    if not recovered.exists() and current_checkpoint is None:
        return
    if (
        current_checkpoint is None
        or current_checkpoint.is_symlink()
        or current_checkpoint.resolve().is_relative_to(destination.resolve())
        or not current_checkpoint.is_file()
        or not 1 <= current_checkpoint.stat().st_size <= 512
        or not recovered.is_file()
        or recovered.stat().st_size > 512
        or recovered.read_bytes() != current_checkpoint.read_bytes()
    ):
        raise ValueError("Archive requires a matching independent current erasure checkpoint")


def restore(
    source: Path,
    destination: Path,
    identity: Path,
    *,
    max_bytes: int = MAX_BYTES,
    current_checkpoint: Path | None = None,
) -> int:
    if max_bytes <= 0:
        raise ValueError("Invalid restore limit")
    identity = identity.resolve(strict=True)
    destination.mkdir(mode=0o700, exist_ok=False)
    try:
        with (
            source.open("rb") as encrypted,
            subprocess.Popen(
                ["age", "--decrypt", "-i", str(identity)],
                env=age_environment(),
                stdin=encrypted,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process,
        ):
            with process.stdout as stream:
                _unpack(stream, destination, max_bytes)
                # tar stops before EOF. Require authentication of the final age chunk.
                while stream.read(65536):
                    pass
            if process.wait():
                raise ValueError("Backup decryption failed")
        require_current_checkpoint(destination, current_checkpoint)
        return _verify(destination)
    except BaseException:
        shutil.rmtree(destination)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", type=Path, required=True, help="Path to the offline age identity")
    parser.add_argument("--current-checkpoint", type=Path, help="Trusted latest.json kept separately from this backup")
    parser.add_argument("--max-bytes", type=int, default=MAX_BYTES)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    try:
        count = restore(**vars(parser.parse_args()))
    except (OSError, ValueError, tarfile.TarError, sqlite3.Error):
        parser.exit(1, "Restore failed. Check the full backup, identity, output path, limits and database integrity.\n")
    print(f"Verified SQLite, FTS and {count} permanent attachments. The application was not started.")
