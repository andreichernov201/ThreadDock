import asyncio
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from archive.blobs import BlobRef
from tests.test_archive import ArchiveFixture


class ArchiveMediaCleanupTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def item(self, telegram_id, *, owner=10, relative=None):
        message_id = self.ingest(owner=owner, telegram_id=telegram_id, media=[self.photo()], archived=True)
        row = self.repo.db.execute("SELECT id FROM archive_media WHERE message_id=?", (message_id,)).fetchone()
        if relative is not None:
            with self.repo.db:
                self.repo.db.execute("UPDATE archive_media SET local_path=? WHERE id=?", (relative, row["id"]))
        return self.repo.media(owner, row["id"])

    def file(self, relative, *, old=False):
        path = self.service.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic attachment")
        if old:
            at = time.time() - 7200
            os.utime(path, (at, at))
        info = path.stat()
        self.service.previews._cached[path] = (info.st_mtime_ns, info.st_size, b"synthetic preview")
        return path

    def erase(self, media):
        with self.repo.db:
            self.repo.db.execute(
                "DELETE FROM archive_media WHERE owner_id=? AND id=?",
                (media["owner_id"], media["id"]),
            )

    @staticmethod
    def relative(media, area="blobs"):
        return f"{area}/{media['owner_id']}/{media['id']}"

    def test_only_selected_blob_cache_and_preview_are_removed(self):
        item = self.item(1)
        blob = self.file(self.relative(item))
        cache = self.file(self.relative(item, "cache"))
        neighbors = (
            self.file("blobs/10/another"),
            self.file("cache/10/another"),
            self.file("blobs/20/another"),
            self.file("cache/20/another"),
        )
        self.erase(item)
        self.service.cleanup_deleted_media(10, item)
        self.service.cleanup_deleted_media(10, item)
        self.assertFalse(blob.exists())
        self.assertFalse(cache.exists())
        self.assertNotIn(blob, self.service.previews._cached)
        self.assertNotIn(cache, self.service.previews._cached)
        for neighbor in neighbors:
            self.assertTrue(neighbor.is_file())
            self.assertIn(neighbor, self.service.previews._cached)

    def test_shared_legacy_filename_survives_until_its_last_reference(self):
        relative = "blobs/10/previous-name.mp4"
        item = self.item(1, relative=relative)
        sibling = self.item(2, relative=relative)
        path = self.file(relative)
        self.erase(item)
        self.service.cleanup_deleted_media(10, item)
        self.assertTrue(path.is_file())
        self.assertIn(path, self.service.previews._cached)
        self.assertEqual(self.repo.media(10, sibling["id"])["local_path"], relative)

        self.erase(sibling)
        self.service.cleanup_deleted_media(10, sibling)
        self.assertFalse(path.exists())
        self.assertNotIn(path, self.service.previews._cached)

    def test_does_not_remove_other_owners_path_or_a_live_canonical_location(self):
        other = self.item(1, owner=20)
        foreign = self.file(self.relative(other))
        item = self.item(1, relative=self.relative(other))
        self.erase(item)
        self.service.cleanup_deleted_media(10, item)
        self.service.cleanup_deleted_media(10, other)
        self.assertTrue(foreign.is_file())

        sibling = self.item(2)
        retained = self.file(self.relative(sibling))
        alias = self.item(3, relative=self.relative(sibling))
        self.erase(alias)
        self.service.cleanup_deleted_media(10, alias)
        self.assertTrue(retained.is_file())

    def test_uncommitted_and_active_media_are_deferred_to_maintenance(self):
        item = self.item(1)
        blob = self.file(self.relative(item), old=True)
        cache = self.file(self.relative(item, "cache"))
        with self.repo.db:
            self.repo.db.execute("DELETE FROM archive_media WHERE id=?", (item["id"],))
            self.service.cleanup_deleted_media(10, item)
            self.assertTrue(blob.is_file())
            self.assertTrue(cache.is_file())

        self.service._media_in_flight.add(item["id"])
        self.service.cleanup_deleted_media(10, item)
        self.service.maintain()
        self.assertTrue(blob.is_file())
        self.assertTrue(cache.is_file())
        self.service._media_in_flight.remove(item["id"])
        self.service.maintain()
        self.assertFalse(blob.exists())
        self.assertFalse(cache.exists())
        self.assertNotIn(blob, self.service.previews._cached)

    def test_unlink_failure_is_post_commit_and_retriable_without_exposing_a_path(self):
        item = self.item(1, relative="blobs/10/previous-name.mp4")
        blob = self.file(item["local_path"], old=True)
        cache = self.file(self.relative(item, "cache"))
        original_unlink = Path.unlink

        def unavailable(path, **kwargs):
            if path in {blob, cache}:
                raise PermissionError("fixture path must not be logged")
            return original_unlink(path, **kwargs)

        self.erase(item)
        with patch.object(Path, "unlink", unavailable), self.assertLogs("archive.service", "WARNING") as emitted:
            self.service.cleanup_deleted_media(10, item)
            self.service.maintain()
        self.assertIsNone(self.repo.media(10, item["id"]))
        self.assertTrue(blob.is_file())
        self.assertTrue(cache.is_file())
        self.assertTrue(all("deferred_local_file" in line for line in emitted.output))
        self.assertTrue(all("previous-name" not in line and "fixture path" not in line for line in emitted.output))

        self.service.maintain()
        self.assertFalse(blob.exists())
        self.assertFalse(cache.exists())

    def test_protected_cleanup_uses_selected_canonical_store_paths(self):
        item = self.item(1)
        blob = self.file(self.relative(item))
        cache = self.file(self.relative(item, "cache"))
        encrypted_path = Mock(side_effect=lambda ref, *, cached: cache if cached else blob)
        self.service.protected = SimpleNamespace(encrypted_path=encrypted_path)
        self.erase(item)
        self.service.cleanup_deleted_media(10, item)
        ref = BlobRef(10, item["id"], 0)
        self.assertEqual([call.args for call in encrypted_path.call_args_list], [(ref,), (ref,)])
        self.assertEqual([call.kwargs for call in encrypted_path.call_args_list], [{"cached": False}, {"cached": True}])
        self.assertFalse(blob.exists())
        self.assertFalse(cache.exists())

    def test_managed_paths_do_not_follow_links(self):
        item = self.item(1)
        foreign = self.file("blobs/20/other")
        link = self.service.root / self.relative(item)
        link.parent.mkdir(parents=True)
        try:
            link.symlink_to(foreign)
        except (NotImplementedError, OSError):
            self.skipTest("Symlinks not available")
        self.erase(item)
        self.service.cleanup_deleted_media(10, item)
        self.assertTrue(foreign.is_file())
        self.assertTrue(link.is_symlink())

    def test_shared_filesystem_links_are_not_modified(self):
        item = self.item(1)
        foreign = self.file("blobs/20/other")
        link = self.service.root / self.relative(item)
        link.parent.mkdir(parents=True)
        try:
            os.link(foreign, link)
        except (NotImplementedError, OSError):
            self.skipTest("Hardlinks not available")
        self.erase(item)
        self.service.cleanup_deleted_media(10, item)
        self.assertTrue(link.is_file())
        self.assertEqual(foreign.read_bytes(), b"synthetic attachment")

    async def test_preview_in_flight_cannot_recache_a_removed_blob(self):
        item = self.item(1)
        blob = self.file(self.relative(item))
        self.service.previews.forget(blob)
        started, resume = asyncio.Event(), asyncio.Event()

        async def render(*_args):
            started.set()
            await resume.wait()
            return b"RIFFfakeWEBPfixture"

        self.service.previews.remote = SimpleNamespace(preview=AsyncMock(side_effect=render))
        pending = asyncio.create_task(self.service.previews.get(blob, "video/mp4"))
        try:
            await asyncio.wait_for(started.wait(), 1)
            self.erase(item)
            self.service.cleanup_deleted_media(10, item)
        finally:
            resume.set()
        self.assertIsNone(await asyncio.wait_for(pending, 2))
        self.assertNotIn(blob, self.service.previews._cached)
