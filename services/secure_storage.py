"""Compose the selected Core storage once before any Telegram session is opened."""

import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from config import Settings
from core.paths import local_path
from services.disk_spool import require_disk_spool
from services.media_scratch import require_media_scratch
from storage.database import Database
from storage.keys import CoreKeys, FileKeyProvider, KeyID

if TYPE_CHECKING:
    from archive.blobs import ProtectedBlobStore


def pinned_keys(settings: Settings) -> CoreKeys:
    if settings.storage_mode != "sqlcipher" or settings.storage_key_directory is None:
        raise ValueError("Expected explicitly pinned Core storage")
    provider = FileKeyProvider(settings.storage_key_directory, settings.data_dir)
    provider.require_only(
        KeyID("database", settings.database_key_version), KeyID("attachments", settings.attachment_key_version)
    )
    return CoreKeys.load(
        provider,
        database_version=settings.database_key_version,
        attachment_version=settings.attachment_key_version,
        expected_generation=settings.storage_expected_generation,
    )


def protected_scratch(settings: Settings) -> Path:
    scratch = settings.storage_media_scratch
    if scratch is None or settings.storage_key_directory is None:
        raise ValueError("Missing protected scratch directory")
    scratch = require_media_scratch(scratch, settings.data_dir)
    key_root = settings.storage_key_directory.resolve(strict=True)
    if scratch.is_relative_to(key_root) or key_root.is_relative_to(scratch):
        raise ValueError("Scratch and key directories must be separate")
    # Do not let startup or later maintenance adopt or remove legacy plaintext.
    # archive/cache is different: it holds tracked, encrypted prefetch receipts.
    for name in ("work", "cache", "archive/exports", "archive/uploads"):
        previous = local_path(settings.data_dir, name)
        if previous.exists() and (not previous.is_dir() or any(previous.iterdir())):
            raise ValueError("Legacy media requires offline reconciliation")
    for name in ("work", "cache"):
        child = local_path(scratch, name)
        if child.exists() and (not child.is_dir() or child.stat().st_dev != scratch.stat().st_dev):
            raise ValueError("Unexpected scratch filesystem")
    downloader_bytes = 0 if settings.media_disk_spool else 2 * settings.max_download_bytes
    reserve = settings.media_scratch_min_free_bytes or settings.min_free_bytes
    if shutil.disk_usage(scratch).free < reserve + downloader_bytes:
        raise ValueError("Insufficient protected scratch capacity")
    return scratch


@dataclass(frozen=True, slots=True)
class RuntimeStorage:
    keys: CoreKeys | None
    blobs: "ProtectedBlobStore | None"
    media_root: Path

    @classmethod
    def prepare(cls, settings: Settings) -> "RuntimeStorage":
        if settings.storage_mode == "sqlite":
            with closing(sqlite3.connect(":memory:")) as probe:
                probe.execute("CREATE VIRTUAL TABLE archive_probe USING fts5(body)")
            settings.data_dir.mkdir(parents=True, exist_ok=True)
            return cls(None, None, cls._media_root(settings, settings.data_dir))

        # Never create a directory, initialize a plaintext DB or select a
        # LocalBlobStore after a failure in this branch.
        try:
            from archive.encrypted_blobs import EncryptedBlobs

            keys = pinned_keys(settings)
            scratch = protected_scratch(settings)
            blobs = EncryptedBlobs(
                local_path(settings.data_dir, "archive"), keys.attachment_version, keys.attachment_key, scratch=scratch
            )
            with closing(keys.open_existing(settings.data_dir / "threaddock.sqlite3", readonly=True)) as db:
                db.execute("SELECT rowid FROM archive_search LIMIT 1").fetchone()
                blobs.verify_existing(db)
        except Exception:
            raise RuntimeError("Encrypted storage preflight failed") from None
        return cls(keys, blobs, cls._media_root(settings, scratch))

    @staticmethod
    def _media_root(settings: Settings, default: Path) -> Path:
        if settings.media_disk_spool is None:
            return default
        return require_disk_spool(
            settings.media_disk_spool,
            needed=settings.min_free_bytes + 2 * settings.max_download_bytes,
            separate_from=tuple(
                path
                for path in (
                    settings.data_dir,
                    settings.storage_media_scratch,
                    settings.storage_key_directory,
                    settings.api_files_directory,
                )
                if path is not None
            ),
        )

    def open_database(self, settings: Settings) -> Database:
        encrypted = settings.storage_mode == "sqlcipher"
        if encrypted != (self.keys is not None) or encrypted != (self.blobs is not None):
            raise ValueError("Storage configuration mismatch")
        if self.keys is not None and (
            settings.storage_expected_generation != self.keys.expected_generation
            or settings.database_key_version != self.keys.database_version
            or settings.attachment_key_version != self.keys.attachment_version
        ):
            raise ValueError("Storage pins changed after preflight")
        return Database(
            settings.data_dir / "threaddock.sqlite3",
            self.media_root,
            request_timeout=settings.request_timeout,
            cipher=self.keys,
        )
