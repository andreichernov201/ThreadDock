import unittest
from unittest.mock import call, create_autospec, patch

from archive.blobs import BLOCK_BYTES, ArchiveBlobStore, BlobRef, LocalBlobStore, StoredBlob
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

    def test_cross_directory_promotion_syncs_both_before_receipt(self):
        message = self.ingest(media=[self.photo()], archived=True)
        identifier = self.repo.message(10, message)["media"][0]["id"]
        media = self.repo.media(10, identifier)
        source = self.service.prefetch_cache / "10" / identifier
        target = self.service.blobs / "10" / identifier
        source.parent.mkdir()
        target.parent.mkdir()
        source.write_bytes(b"test")

        def barrier(directory):
            self.assertTrue(target.is_file())
            self.assertIsNone(self.repo.media(10, identifier)["local_path"])
            if directory == source.parent:
                raise OSError("synthetic directory sync failure")

        with patch("archive.blobs.sync_directory", side_effect=barrier) as sync, self.assertRaises(OSError):
            self.service._store_archive_file(media, source)
        self.assertEqual(sync.call_args_list, [call(target.parent), call(source.parent)])
        self.assertIsNone(self.repo.media(10, identifier)["local_path"])
        self.service._store_archive_file(media, target)
        self.assertEqual(self.repo.media(10, identifier)["local_path"], f"blobs/10/{identifier}")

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

    def test_stream_ranges_and_immutable_publication(self):
        store = LocalBlobStore(self.service.root)
        data = b"A" * BLOCK_BYTES + b"end"
        ref = BlobRef(10, "a" * 32, len(data))
        self.assertEqual(store.write_stream(ref, (data[:12], b"", data[12:])), StoredBlob(ref.relative, ref.size))
        self.assertEqual(list(store.read_range(ref, start=BLOCK_BYTES - 1, stop=BLOCK_BYTES + 1)), [b"Ae"])
        self.assertEqual(list(store.read_range(ref, start=ref.size)), [])
        with self.assertRaises(FileNotFoundError):
            list(store.read_range(BlobRef(20, ref.identifier, ref.size)))
        with self.assertRaises(FileExistsError):
            store.write_stream(ref, [data[::-1]])
        self.assertEqual(list(store.read_range(ref)), [data[:-3], b"end"])
        for start, stop in ((-1, 0), (2, 1), (0, ref.size + 1)):
            with self.assertRaises(ValueError):
                list(store.read_range(ref, start=start, stop=stop))

    def test_stream_rejects_wrong_sizes_and_leaves_no_parts(self):
        store = LocalBlobStore(self.service.root)
        ref = BlobRef(10, "b" * 32, 2)
        target = store.path(10, ref.relative)
        for data in (b"x", b"xyz"):
            with self.assertRaises(ValueError):
                store.write_stream(ref, [data])
            self.assertEqual(list(target.parent.iterdir()), [])
        empty = BlobRef(10, ref.identifier, 0)
        store.write_stream(empty, [])
        self.assertEqual(list(store.read_range(empty)), [])
        with self.assertRaises(ValueError):
            list(store.read_range(ref))
        with self.assertRaises(ValueError):
            BlobRef(10, "../" + ref.identifier, 2)
