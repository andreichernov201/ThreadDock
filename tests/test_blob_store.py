import unittest
from unittest.mock import create_autospec

from archive.blobs import ArchiveBlobStore, LocalBlobStore, StoredBlob
from archive.service import ArchiveService
from tests.test_archive import ArchiveFixture


class BlobStoreTests(ArchiveFixture, unittest.TestCase):
    def test_publication_and_recovery_require_same_owner_and_attachment(self):
        store = LocalBlobStore(self.service.root)
        identifier = "a" * 32
        source = self.service.prefetch_cache / "10" / identifier
        source.parent.mkdir()
        source.write_bytes(b"test")
        with self.assertRaises(ValueError):
            store.publish(20, identifier, source)
        with self.assertRaises(ValueError):
            store.publish(10, "b" * 32, source)
        with self.assertRaises(ValueError):
            store.publish(10, "fixture", source)
        stored = store.publish(10, identifier, source)
        self.assertEqual(stored, StoredBlob(f"blobs/10/{identifier}", 4))
        with self.assertRaises(ValueError):
            store.path(20, stored.relative)
        target = store.path(10, stored.relative)
        self.assertEqual(store.publish(10, identifier, target), stored)
        self.assertFalse(source.exists())

    def test_service_writes_receipt_only_after_storage_success(self):
        store = create_autospec(ArchiveBlobStore, instance=True)
        service = ArchiveService(self.settings, self.database, self.bot, self.service.config, blob_store=store)
        message = self.ingest(media=[self.photo("test")], archived=True)
        media = self.repo.message(10, message)["media"][0]
        item = self.repo.media(10, media["id"])
        source = self.root / "synthetic"
        store.publish.side_effect = OSError
        with self.assertRaises(OSError):
            service._store_archive_file(item, source)
        self.assertIsNone(self.repo.media(10, item["id"])["local_path"])
        store.publish.side_effect = None
        store.publish.return_value = StoredBlob("blobs/10/fixture", 4)
        service._store_archive_file(item, source)
        store.publish.assert_called_with(10, item["id"], source)
        self.assertEqual(self.repo.media(10, item["id"])["local_path"], "blobs/10/fixture")
