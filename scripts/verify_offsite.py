"""Rehearse a full backup in disposable storage on the isolated recovery machine."""

import argparse
import hashlib
import hmac
import re
import sqlite3
import tarfile
import tempfile
from pathlib import Path

from scripts.restore import restore


def verify(source: Path, identity: Path, scratch: Path, sha256: str) -> int:
    if not re.fullmatch("[0-9a-f]{64}", sha256) or source.is_symlink() or not source.is_file():
        raise ValueError("Expected a regular file and a trusted SHA-256 digest")
    with source.open("rb") as encrypted:
        digest = hashlib.file_digest(encrypted, "sha256").hexdigest()
    if not hmac.compare_digest(sha256, digest):
        raise ValueError("Checksum mismatch")
    with tempfile.TemporaryDirectory(dir=scratch, prefix="restore-") as temporary:
        return restore(source, Path(temporary) / "trial", identity)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--sha256", required=True, help="Trusted checksum from the source host")
    try:
        count = verify(**vars(parser.parse_args()))
    except (OSError, ValueError, tarfile.TarError, sqlite3.Error):
        parser.exit(1, "Offsite restore verification failed. Check the trusted checksum, identity and scratch space.\n")
    print(f"Verified encrypted snapshot, SQLite, FTS and {count} permanent attachments. Trial removed.")
