"""Operator-pinned database keys. No discovery, provisioning or plaintext defaults."""

import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from storage.cipher import SqlCipher


@contextmanager
def _private_directory(path: Path) -> Iterator[int]:
    """Pin each component, refusing links and replaceable directories."""
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open("/", flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            # A trusted sticky ancestor (e.g. /tmp) protects the next trusted entry.
            if info.st_uid not in (0, os.geteuid()) or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
                raise ValueError("Untrusted key directory")
        if stat.S_IMODE(os.fstat(directory).st_mode) not in (0o500, 0o700):
            raise ValueError("Expected a private key directory")
        yield directory
    finally:
        os.close(directory)


@dataclass(frozen=True, slots=True)
class FileKeyProvider:
    """One explicitly selected database key, outside the trusted data root."""

    directory: Path
    data_dir: Path

    def database(self, version: int) -> SqlCipher:
        if sys.platform != "linux" or type(version) is not int or not 0 < version < 2**32:
            raise ValueError("Expected a supported key version on Linux")
        if not self.directory.is_absolute() or ".." in self.directory.parts:
            raise ValueError("Expected an absolute key directory")
        data = self.data_dir.resolve(strict=True)
        directory = self.directory.resolve(strict=True)
        if directory.is_relative_to(data) or data.is_relative_to(directory):
            raise ValueError("Key and data directories must be separate")
        with _private_directory(self.directory) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
            fd = os.open(f"database-v{version}.key", flags, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid not in (0, os.geteuid())
                    or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                    or info.st_nlink != 1
                    or info.st_size != 32
                ):
                    raise ValueError("Expected a private 256-bit database key file")
                return SqlCipher(os.read(fd, 33))
            finally:
                os.close(fd)
