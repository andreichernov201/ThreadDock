"""Operator-pinned keys. No discovery, provisioning or plaintext defaults."""

import hmac
import os
import stat
import struct
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from storage.cipher import SqlCipher

STORAGE_BINDING = "encrypted_storage_binding_v2"


@dataclass(frozen=True, slots=True)
class KeyID:
    purpose: Literal["database", "attachments", "backup"]
    version: int

    def __post_init__(self) -> None:
        if type(self.purpose) is not str or self.purpose not in ("database", "attachments", "backup"):
            raise ValueError("Invalid key purpose")
        if type(self.version) is not int or not 0 < self.version < 2**32:
            raise ValueError("Invalid key version")

    @property
    def filename(self) -> str:
        return f"{self.purpose}-v{self.version}.key"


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
    """Only operator-selected key IDs, outside the trusted data root."""

    directory: Path
    data_dir: Path

    def database(self, version: int) -> SqlCipher:
        return SqlCipher(self.read(KeyID("database", version)))

    def _checked_directory(self) -> Path:
        if sys.platform != "linux":
            raise ValueError("Expected a supported key directory on Linux")
        if not self.directory.is_absolute() or ".." in self.directory.parts:
            raise ValueError("Expected an absolute key directory")
        data = self.data_dir.resolve(strict=True)
        directory = self.directory.resolve(strict=True)
        if directory.is_relative_to(data) or data.is_relative_to(directory):
            raise ValueError("Key and data directories must be separate")
        return self.directory

    def require_only(self, *expected: KeyID) -> None:
        """Check names without opening any key outside the provisioned roles."""
        with _private_directory(self._checked_directory()) as parent:
            handle = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                if set(os.listdir(handle)) != {key.filename for key in expected}:
                    raise ValueError("Key directory does not match the provisioned roles")
            finally:
                os.close(handle)

    def read(self, key_id: KeyID) -> bytes:
        if type(key_id) is not KeyID:
            raise ValueError("Expected a supported key ID")
        with _private_directory(self._checked_directory()) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
            fd = os.open(key_id.filename, flags, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid not in (0, os.geteuid())
                    or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                    or info.st_nlink != 1
                    or info.st_size != 32
                ):
                    raise ValueError("Expected a private 256-bit key file")
                key = os.read(fd, 33)
                if len(key) != 32:
                    raise ValueError("Expected a complete 256-bit key")
                return key
            finally:
                os.close(fd)


@dataclass(frozen=True, slots=True)
class CoreKeys:
    """The Core never requests a backup key or trusts versions selected by a volume."""

    cipher: SqlCipher
    database_version: int
    attachment_key: bytes = field(repr=False)
    attachment_version: int
    expected_generation: int

    def __post_init__(self) -> None:
        if type(self.expected_generation) is not int or not 0 < self.expected_generation < 2**63:
            raise ValueError("Invalid expected storage generation")

    @classmethod
    def load(
        cls, provider: FileKeyProvider, *, database_version: int, attachment_version: int, expected_generation: int
    ) -> "CoreKeys":
        cipher = provider.database(database_version)
        key = provider.read(KeyID("attachments", attachment_version))
        if hmac.compare_digest(cipher.key, key):
            raise ValueError("Database and attachment keys must be independent")
        return cls(cipher, database_version, key, attachment_version, expected_generation)

    @property
    def binding(self) -> str:
        # Written only by offline migration of a verified working copy. Even an
        # empty archive must reject a swapped key, wrong version or missing tag.
        # The launcher, never the candidate DB, selects the accepted generation.
        pins = struct.pack(">QII", self.expected_generation, self.database_version, self.attachment_version)
        message = b"ThreadDock.core.binding.v2\0" + pins + self.cipher.key
        tag = hmac.digest(self.attachment_key, message, "sha256").hex()
        return f"{self.expected_generation}:{tag}"

    def verify(self, db) -> None:
        row = db.execute("SELECT value FROM state WHERE key=?", (STORAGE_BINDING,)).fetchone()
        if not row or not isinstance(row[0], str) or not hmac.compare_digest(row[0].encode(), self.binding.encode()):
            raise ValueError("Missing or invalid storage generation or key binding")

    def open_existing(self, path: Path, *, readonly: bool = False):
        # Repeat on the actual writer, before any schema upgrades or recovery.
        db = self.cipher.open_existing(path, readonly=readonly)
        try:
            self.verify(db)
            return db
        except BaseException:
            db.close()
            raise
