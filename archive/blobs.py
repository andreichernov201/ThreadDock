"""Owner-bound storage of permanent attachments. Temporary downloads belong to the service."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from core.paths import local_path


@dataclass(frozen=True)
class StoredBlob:
    relative: str
    size: int


class ArchiveBlobStore(Protocol):
    def path(self, owner_id: int, relative: str) -> Path: ...
    def publish(self, owner_id: int, identifier: str, source: Path) -> StoredBlob: ...


@dataclass(frozen=True)
class LocalBlobStore:
    root: Path

    def path(self, owner_id: int, relative: str) -> Path:
        local_path(self.root.parent, self.root.name)
        path = local_path(self.root, relative)
        if path.parent != self.root / "blobs" / str(owner_id):
            raise ValueError("Invalid archive owner directory")
        return path

    def publish(self, owner_id: int, identifier: str, source: Path) -> StoredBlob:
        if not re.fullmatch(r"[0-9a-f]{32}", identifier):
            raise ValueError("Invalid attachment identifier")
        relative = f"blobs/{owner_id}/{identifier}"
        target = self.path(owner_id, relative)
        source = local_path(self.root, source.relative_to(self.root))
        if source.parent not in (target.parent, self.root / "cache" / str(owner_id)) or not source.is_file():
            raise ValueError("Invalid archive source")
        if source != target:
            if source.name != identifier and not re.fullmatch(identifier + r"\.[0-9a-f]{32}\.part", source.name):
                raise ValueError("Unexpected archive attachment")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.replace(target)
        return StoredBlob(relative, target.stat().st_size)
