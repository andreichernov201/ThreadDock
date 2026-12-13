import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock

from archive.service import ArchiveService
from core.models import MediaBundle
from services.pipeline import MediaPipeline
from tests.test_archive import ArchiveFixture


class FileBoundaryTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def symlink(self, link, target):
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except OSError:
            self.skipTest("Creating symlinks is unavailable")

    def test_rejects_invalid_manifest_even_when_local_files_expired(self):
        bundle = self.bundle()
        data = json.loads(bundle.serialize(self.root))
        for bad in ("archive/blobs/20", "cache/../archive", "cache/dir/nested", str(bundle.directory), "work/tmp"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                MediaBundle.deserialize(json.dumps(dict(data, directory=bad)), self.root)
        data["video"]["filename"] = "../other"
        with self.assertRaises(ValueError):
            MediaBundle.deserialize(json.dumps(data), self.root)

    def test_mismatched_rows_cannot_read_or_remove_a_different_generation(self):
        public, private = "a" * 64, "b" * 64
        pipeline = MediaPipeline(self.settings, self.database, None)
        fixture = self.bundle()
        for suffix in ("", "-" + "0" * 16):
            directory = pipeline.cache / (private + suffix)
            directory.mkdir()
            bundle = replace(fixture, directory=directory)
            self.database.put_cache(private, bundle, 600)
            with self.database.connection as db:
                db.execute(
                    "INSERT OR REPLACE INTO cache SELECT ?,bundle,0,0,0 FROM cache WHERE key=?", (public, private)
                )
            pipeline.maintain()
            self.assertTrue(directory.exists())
            self.assertEqual(self.database.get_cache(private), bundle)
            with self.database.connection as db:
                db.execute(
                    "INSERT OR REPLACE INTO cache SELECT ?,bundle,expires_at,0,0 FROM cache WHERE key=?",
                    (public, private),
                )
            self.assertIsNone(self.database.get_cache(public))
            self.database.remember_delivery(public, bundle)
            self.database.save_file_id(123, public, "video.mp4", "video", "synthetic")
            self.assertIsNone(self.database.get_delivery_cache(123, public, "video"))

    def test_cache_generation_and_storage_roots_cannot_redirect_to_archive(self):
        bundle = self.bundle()
        self.database.put_cache("key", bundle, 60)
        bundle.directory.rename(bundle.directory.with_name("old"))
        self.symlink(bundle.directory, self.service.blobs)
        self.assertIsNone(self.database.get_cache("key"))
        with self.assertRaises(ValueError):
            bundle.video.path(bundle.directory)
        pipeline = MediaPipeline(self.settings, self.database, None)
        pipeline.cache.rename(self.root / "old-cache")
        self.symlink(pipeline.cache, self.service.blobs)
        with self.assertRaises(ValueError):
            pipeline.maintain()

    def test_cleanup_keeps_active_partial_files(self):
        for parent in (self.service.blobs, self.service.prefetch_cache):
            folder = parent / "10"
            folder.mkdir()
            (folder / "fixture.random.part").write_bytes(b"synthetic")
        self.service._media_in_flight.add("fixture")
        self.service.cleanup_owner_blobs(10)
        for parent in (self.service.blobs, self.service.prefetch_cache):
            self.assertTrue((parent / "10" / "fixture.random.part").exists())

    def test_owner_directory_link_cannot_redirect_reads_or_cleanup(self):
        foreign = self.service.blobs / "20"
        foreign.mkdir()
        marker = foreign / "fixture"
        marker.write_bytes(b"synthetic")
        self.symlink(self.service.blobs / "10", foreign)
        with self.assertRaises(ValueError):
            self.service.safe_path("blobs/10/fixture", self.service.blobs / "10")
        with self.assertRaises(ValueError):
            self.service.cleanup_owner_blobs(10)
        self.assertTrue(marker.exists())
        self.service.blobs.rename(self.service.root / "old")
        self.symlink(self.service.blobs, foreign.parent / "old")
        with self.assertRaises(ValueError):
            ArchiveService(self.settings, self.database, self.bot)

    async def test_foreign_reference_cannot_be_sent_or_exported(self):
        foreign = self.service.blobs / "20"
        foreign.mkdir()
        marker = foreign / "fixture"
        marker.write_bytes(b"synthetic")
        msg = self.ingest(owner=10, media=[self.photo("photo")], archived=True)
        identifier = self.repo.message(10, msg)["media"][0]["id"]
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_media SET local_path='blobs/20/fixture' WHERE id=?", (identifier,))
        media = self.repo.media(10, identifier)
        self.bot.send_photo = AsyncMock()
        with self.assertRaises(ValueError):
            await self.service._send_file(10, media)
        self.bot.send_photo.assert_not_awaited()
        task_id = self.repo.request_export(10, {}, session_hash=None)
        with self.assertRaises(ValueError):
            await self.service._export({"id": task_id, "payload": {}}, self.repo.owner(10))
        self.assertTrue(marker.exists())
