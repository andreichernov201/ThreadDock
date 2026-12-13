"""Forced SSH command. Accept an age ciphertext, never a client-provided path."""

import argparse
import hashlib
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import BinaryIO

MAX_BYTES = 32 * 1024**3
HEADER = b"age-encryption.org/v1\n"


def receive(directory: Path, command: str, source: BinaryIO) -> str:
    if not directory.is_dir() or directory.is_symlink() or not os.access(directory, os.W_OK | os.X_OK):
        raise ValueError("Unavailable destination")
    if command == "probe":
        return "ready"
    match = re.fullmatch(r"put ([0-9a-f]{64}) ([1-9][0-9]{0,11})", command)
    if not match or not len(HEADER) < int(match[2]) <= MAX_BYTES:
        raise ValueError("Invalid request")
    digest, remaining = match[1], int(match[2])
    destination = directory / (digest + ".full.tar.age")
    with tempfile.NamedTemporaryFile(dir=directory) as output:
        actual = hashlib.sha256()
        while remaining:
            chunk = source.read(min(1024**2, remaining))
            if not chunk or (not output.tell() and not chunk.startswith(HEADER)):
                raise ValueError("Incomplete or unrecognised upload")
            output.write(chunk)
            actual.update(chunk)
            remaining -= len(chunk)
        if source.read(1) or actual.hexdigest() != digest:
            raise ValueError("Incorrect length or checksum")
        output.flush()
        os.fsync(output.fileno())
        try:
            os.link(output.name, destination)
        except FileExistsError:
            # Retrying after a lost acknowledgement must never replace a copy.
            if destination.is_symlink() or not destination.is_file():
                raise
            with destination.open("rb") as previous:
                if hashlib.file_digest(previous, "sha256").hexdigest() != digest:
                    raise
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return "stored"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        print(receive(args.directory, os.environ.get("SSH_ORIGINAL_COMMAND", ""), sys.stdin.buffer))
    except (OSError, ValueError):
        parser.exit(1, "Snapshot rejected.\n")
