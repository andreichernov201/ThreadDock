"""Offline v2 migration tests. Only the read-only mount bit is simulated on the synthetic copy."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from archive.blobs import BLOCK_BYTES, BlobRef
from archive.encrypted_blobs import EncryptedBlobs
from archive.repository import ArchiveRepository
from core.models import Asset, Destination, MediaBundle
from scripts import protected_backup as vault
from scripts import protected_migrate as migration
from storage.chat_sounds import Sound, SoundLibrary
from storage.database import Database
from storage.keys import CoreKeys, FileKeyProvider, KeyID
from tests.test_archive import ArchiveFixture


class ProtectedMigration(ArchiveFixture, unittest.TestCase):
    database_name = vault.DATABASE

    def setUp(self):
        super().setUp()
        output = tempfile.TemporaryDirectory()
        self.addCleanup(output.cleanup)
        base = Path(output.name).resolve()
        self.dest, self.pins = base / "output", base / "keys"
        self.pins.mkdir(mode=0o700)
        for role in (KeyID("database", 5), KeyID("attachments", 3)):
            key = self.pins / role.filename
            key.write_bytes(os.urandom(32))
            key.chmod(0o400)
        self.args = [
            "--key-directory",
            self.pins,
            "--database-version",
            "5",
            "--attachment-version",
            "3",
            "--storage-generation",
            "17",
        ]
        self.refs = {}
        for index, owner in enumerate((10, 20, 10), 1):
            content = f"attachment-{index}!".encode() * (BLOCK_BYTES // 10)
            item = self.ingest(
                owner=owner,
                telegram_id=index,
                body=f"syntheticfixture{index}",
                media=[self.photo(str(index), size=len(content) if index == 1 else 1)],
                archived=index != 3,
            )
            identifier = self.repo.db.execute(
                "SELECT id FROM archive_media WHERE owner_id=? AND message_id=?", (owner, item)
            ).fetchone()[0]
            ref = BlobRef(owner, identifier, len(content))
            self.refs[index] = ref, content
            if index == 1:
                self.service.blob_store.write_stream(ref, [content])
                self.service._store_archive_file(
                    self.repo.media(owner, ref.identifier), self.service.root / ref.relative
                )
            else:
                path = self.service.root / "cache" / str(owner) / ref.identifier
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                with self.repo.db:
                    self.repo.db.execute(
                        "INSERT INTO archive_media_cache VALUES (?,?,0,?)",
                        (ref.identifier, len(content), int(index == 2)),
                    )
        job = self.job()
        self.database.delivered_piece(job.id, 0, [99])
        self.database.status(job.id, "uncertain")
        self.database.enqueue([("queued", "https://youtu.be/abc", "key")], Destination(10, 2, 20), "video", 100)
        self.receipts = self.receipt_rows(self.repo.db)
        self.database.close()
        statvfs = os.statvfs

        def mounted(path):
            stats = statvfs(path)
            if path == self.root:
                fields = list(stats)
                fields[8] |= os.ST_RDONLY
                return os.statvfs_result(fields)
            return stats

        self.readonly = mounted

    @staticmethod
    def receipt_rows(db):
        return [
            [tuple(row) for row in db.execute(query)]
            for query in ("SELECT * FROM jobs ORDER BY id", "SELECT * FROM deliveries ORDER BY job_id,piece")
        ]

    def cli(self, *args, fail=False, mount=True):
        argv = ["migrate", *map(str, args)]
        stdout, stderr = io.StringIO(), io.StringIO()
        current = os.umask(0o077)
        try:
            with (
                redirect_stdout(stdout),
                redirect_stderr(stderr),
                patch.object(sys, "argv", argv),
                patch("os.statvfs", side_effect=self.readonly if mount else os.statvfs),
            ):
                if not fail:
                    migration.main()
                    return json.loads(stdout.getvalue())
                with self.assertRaises(SystemExit) as exc:
                    migration.main()
                self.assertNotEqual(exc.exception.code, 0)
                self.assertFalse(stdout.getvalue())
                self.assertNotIn(str(self.root), stderr.getvalue())
                self.assertNotIn("syntheticfixture", stderr.getvalue())
        finally:
            os.umask(current)

    def pin(self):
        return self.cli("inspect", self.root, "--stopped")["source_sha256"]

    def prepare(self, digest, *, fail=False):
        return self.cli("prepare", self.root, self.dest, "--stopped", "--source-sha256", digest, *self.args, fail=fail)

    @staticmethod
    def schema(db):
        return [tuple(row) for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name")]

    @staticmethod
    def early_v2(db, *, orphan=False):
        # These triggers belong to the parent tables and survive DROP TABLE.
        if not orphan:
            for name in ("archive_export_lock", "archive_export_pin", "archive_export_terminal"):
                db.execute("DROP TRIGGER " + name)
        for name in ("archive_export_grants", "inline_tickets", "reply_jobs"):
            db.execute("DROP TABLE " + name)

    def test_early_v2_adds_only_empty_tables_after_exact_copy(self):
        path = self.root / self.database_name
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE archive_vault_topic_attempts")
            expected = self.schema(db)
            self.early_v2(db)
            db.execute("INSERT INTO guest_replies VALUES ('fixture-receipt', 9999999999)")
            db.execute(
                """INSERT INTO archive_tasks(owner_id,kind,payload,status,created_at,updated_at)
                   VALUES (10,'export','{}','uncertain',1,1)"""
            )
            compared = sum(
                db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                for table in migration.TABLES - migration.EARLY_V2_MISSING
            )
        digest = self.pin()
        receipt = self.prepare(digest)
        self.assertEqual(receipt["compared_rows"], compared)
        self.assertEqual(receipt["promoted"], 1)
        root = self.dest / "candidate"
        keys = CoreKeys.load(
            FileKeyProvider(self.pins, root), database_version=5, attachment_version=3, expected_generation=17
        )
        # Core initialization must not mask missing or noncanonical migration objects.
        with closing(keys.open_existing(root / self.database_name, readonly=True)) as db:
            self.assertEqual(self.schema(db), expected)
            for table in migration.EARLY_V2_MISSING:
                self.assertFalse(db.execute(f'SELECT 1 FROM "{table}"').fetchone())
            self.assertEqual(
                db.execute("SELECT status FROM archive_tasks WHERE kind='export'").fetchone()[0], "uncertain"
            )
            self.assertEqual(db.execute("SELECT query_hash FROM guest_replies").fetchone()[0], "fixture-receipt")
            self.assertEqual(self.receipt_rows(db), self.receipts)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertFalse(db.execute("PRAGMA cipher_integrity_check").fetchone())
        with closing(Database(root / self.database_name, root, cipher=keys)) as db:
            repo = ArchiveRepository(db)
            self.assertEqual(db.recover(), 0)
            self.assertEqual(db.recover_replies(), [])
            self.assertEqual(self.receipt_rows(db.connection), self.receipts)
            self.assertTrue(repo.search(10, "syntheticfixture1")["items"])
            self.assertFalse(repo.search(20, "syntheticfixture1")["items"])
            self.assertFalse(repo.search(10, "syntheticfixture3")["items"])
        self.assertEqual(self.pin(), digest)

    def test_early_v2_with_optional_topics_preserves_attempts(self):
        with closing(sqlite3.connect(self.root / self.database_name)) as db, db:
            self.early_v2(db)
            db.execute(
                """INSERT INTO archive_vault_topic_attempts
                   SELECT owner_id,id,200,500,42 FROM archive_chats WHERE owner_id=10 LIMIT 1"""
            )
        digest = self.pin()
        self.prepare(digest)
        root = self.dest / "candidate"
        keys = CoreKeys.load(
            FileKeyProvider(self.pins, root), database_version=5, attachment_version=3, expected_generation=17
        )
        with closing(keys.open_existing(root / self.database_name, readonly=True)) as db:
            row = db.execute("SELECT owner_id,task_id FROM archive_vault_topic_attempts").fetchone()
            self.assertEqual(tuple(row), (10, 500))
        self.assertEqual(self.pin(), digest)

    def test_sound_library_roundtrip_keeps_only_owner_scoped_metadata(self):
        path = self.root / self.database_name
        with closing(sqlite3.connect(path)) as db:
            library = SoundLibrary(db, 100)
            self.assertTrue(library.save(10, Sound("a" * 20, "My fixture", "fixture-file-id")))
            self.assertTrue(library.save(20, Sound("a" * 20, "Other owner", "other-fixture-id")))
        digest = self.pin()
        self.prepare(digest)
        root = self.dest / "candidate"
        keys = CoreKeys.load(
            FileKeyProvider(self.pins, root), database_version=5, attachment_version=3, expected_generation=17
        )
        with closing(keys.open_existing(root / self.database_name, readonly=True)) as db:
            library = SoundLibrary(db, 100)
            self.assertEqual(library.search(10), (Sound("a" * 20, "My fixture", "fixture-file-id"),))
            self.assertEqual(library.search(20), (Sound("a" * 20, "Other owner", "other-fixture-id"),))
            self.assertEqual(library.search(30), ())
            self.assertEqual(SoundLibrary(db, 200).search(10), ())
            self.assertEqual(self.receipt_rows(db), self.receipts)
        self.assertEqual(self.pin(), digest)

    def test_sound_library_rejects_unknown_shapes_and_bad_references(self):
        path = self.root / self.database_name
        before = path.read_bytes()
        for scenario in ("shape", "foreign", "identifier", "file_id", "scope"):
            with self.subTest(scenario=scenario):
                path.write_bytes(before)
                with closing(sqlite3.connect(path)) as db, db:
                    library = SoundLibrary(db, 100)
                    self.assertTrue(library.save(10, Sound("a" * 20, "Fixture", "fixture-file-id")))
                    if scenario == "shape":
                        db.execute("ALTER TABLE chat_tool_sounds ADD COLUMN archive_reference TEXT")
                    elif scenario == "foreign":
                        db.execute("CREATE INDEX sound_extra ON chat_tool_sounds(title)")
                    elif scenario == "identifier":
                        db.execute("UPDATE chat_tool_sounds SET clip_id=?", ("x" * 20,))
                    elif scenario == "file_id":
                        db.execute("UPDATE chat_tool_sounds SET file_id=?", ("\x01",))
                    else:
                        db.executemany(
                            "INSERT INTO chat_tool_sounds VALUES(100,10,?,'Fixture','fixture-id',1)",
                            ((f"{index:020x}",) for index in range(50)),
                        )
                self.dest = self.dest.with_name("sound-" + scenario)
                digest = self.pin()
                self.prepare(digest, fail=True)
                self.assertEqual(self.pin(), digest)
                self.assertFalse(list(self.dest.iterdir()))

    def test_reject_other_shapes_orphan_objects_and_active_exports(self):
        path = self.root / self.database_name
        current = path.read_bytes()
        for scenario in (
            "partial",
            "extra",
            "missing",
            "orphan",
            "parent",
            "pending",
            "running",
            "sending",
        ):
            with self.subTest(scenario=scenario):
                path.write_bytes(current)  # prepare independent synthetic fixtures before taking their fingerprints
                with closing(sqlite3.connect(path)) as db, db:
                    if scenario == "partial":
                        db.execute("DROP TABLE inline_tickets")
                    else:
                        self.early_v2(db, orphan=scenario == "orphan")
                    if scenario == "missing":
                        db.execute("DROP TABLE guest_replies")
                    elif scenario == "extra":
                        db.execute("CREATE TABLE unexpected(value TEXT)")
                    elif scenario == "parent":
                        db.execute("ALTER TABLE archive_sessions RENAME COLUMN unlocked_until TO old_time")
                    elif scenario in ("pending", "running", "sending"):
                        db.execute(
                            """INSERT INTO archive_tasks(owner_id,kind,payload,status,created_at,updated_at)
                               VALUES (10,'export','{}',?,1,1)""",
                            (scenario,),
                        )
                self.dest = self.dest.with_name("attempt-" + scenario)
                digest = self.pin()
                self.prepare(digest, fail=True)
                self.assertEqual(self.pin(), digest)
                self.assertFalse(list(self.dest.iterdir()))

    def test_receipts_owner_fts_pins_and_candidate(self):
        no_cache_bytes = self.pin()
        cache_key = "a" * 64
        cache = self.root / "cache" / (cache_key + "-" + "b" * 16)
        cache.mkdir(parents=True)
        asset = Asset("video.mp4", "video")
        cached_movie = cache / asset.filename
        cached_movie.write_bytes(b"fixture disposable media")
        self.assertEqual(self.pin(), no_cache_bytes)
        link = "https://youtu.be/fixture"
        bundle = MediaBundle(cache, link, "YouTube", "fixture", asset)
        alias = "c" * 64
        with closing(Database(self.root / self.database_name, self.root)) as db:
            db.put_cache(cache_key, bundle, 10**4)
            db.remember_delivery(cache_key, bundle)
            db.remember_cache_alias(alias, cache_key, link)
            db.save_file_id(42, cache_key, asset.filename, asset.kind, "fixture-telegram-file")
        digest = self.pin()
        receipt = self.prepare(digest)
        self.assertEqual(self.pin(), digest)
        self.assertEqual(receipt["promoted"], 1)
        self.assertEqual(receipt["storage_generation"], 17)
        self.assertGreater(receipt["compared_rows"], 10)
        root = self.dest / "candidate"
        self.assertEqual({p.name for p in self.dest.iterdir()}, {"candidate"})
        self.assertEqual(receipt["tree_sha256"], vault.fingerprint(vault.inventory(root)))
        self.prepare(digest, fail=True)
        self.assertEqual(receipt["tree_sha256"], vault.fingerprint(vault.inventory(root)))
        keys = CoreKeys.load(
            FileKeyProvider(self.pins, root), database_version=5, attachment_version=3, expected_generation=17
        )
        self.assertNotIn(b"syntheticfixture", (root / self.database_name).read_bytes())
        with closing(Database(root / self.database_name, root, cipher=keys)) as db:
            repo = ArchiveRepository(db)
            self.assertEqual(self.receipt_rows(db.connection), self.receipts)
            self.assertEqual(db.recover(), 0)
            self.assertEqual(self.receipt_rows(db.connection), self.receipts)
            self.assertFalse(db.connection.execute("SELECT 1 FROM archive_media_cache").fetchone())
            self.assertIsNone(db.get_cache(cache_key))
            self.assertEqual(db.get_cache_alias(alias), (cache_key, link))
            self.assertIsNotNone(db.get_delivery_cache(42, cache_key, "video"))
            self.assertEqual(db.file_id(42, cache_key, asset.filename, asset.kind), "fixture-telegram-file")
            self.assertFalse((root / "cache").exists())
            self.assertTrue(repo.search(10, "syntheticfixture1")["items"])
            self.assertFalse(repo.search(20, "syntheticfixture1")["items"])
            self.assertTrue(repo.search(20, "syntheticfixture2")["items"])
            self.assertFalse(repo.search(10, "syntheticfixture2")["items"])
            self.assertFalse(repo.search(10, "syntheticfixture3")["items"])
            self.assertEqual(
                db.connection.execute(
                    "SELECT count(*) FROM archive_search WHERE owner_id=10 AND archive_search MATCH ?",
                    ("syntheticfixture3",),
                ).fetchone()[0],
                1,
            )
            store = EncryptedBlobs(root / "archive", 3, keys.attachment_key)
            self.assertEqual(store.verify_existing(db.connection), 2)
            for i in (1, 2):
                ref, content = self.refs[i]
                self.assertEqual(b"".join(store.read_range(ref)), content)
                self.assertNotIn(content, (root / "archive" / ref.relative).read_bytes())
            self.assertFalse((root / "archive" / self.refs[3][0].relative).exists())
        self.assertEqual(self.pin(), digest)
        self.assertEqual(cached_movie.read_bytes(), b"fixture disposable media")
        with closing(sqlite3.connect(self.root / self.database_name)) as old:
            self.assertEqual(old.execute("SELECT key FROM cache").fetchall(), [(cache_key,)])

    def test_unknown_bundle_paths_and_hardlinks_are_not_disposable(self):
        cache = self.root / "cache" / ("a" * 64 + "-" + "b" * 16)
        cache.mkdir(parents=True)
        unexpected = cache / "unknown.txt"
        unexpected.write_bytes(b"fixture")
        self.cli("inspect", self.root, "--stopped", fail=True)
        unexpected.unlink()
        (cache / "video.mp4").hardlink_to(self.root / self.database_name)
        self.cli("inspect", self.root, "--stopped", fail=True)

    def test_interrupted_rename_and_no_lost_pinned_media(self):
        ref, _ = self.refs[2]
        cached = self.service.root / "cache" / str(ref.owner_id) / ref.identifier
        final = self.service.root / ref.relative
        final.parent.mkdir(parents=True, exist_ok=True)
        cached.rename(final)
        digest = self.pin()
        self.assertEqual(self.prepare(digest)["promoted"], 1)
        self.assertEqual(self.pin(), digest)

    def test_refuse_mutable_source_stale_pin_wrong_keys_and_sidecars(self):
        self.cli("inspect", self.root, "--stopped", mount=False, fail=True)
        self.cli("inspect", self.root, fail=True)
        self.prepare("0" * 64, fail=True)
        digest = self.pin()
        (self.pins / "backup-v2.key").write_bytes(os.urandom(32))
        self.prepare(digest, fail=True)
        self.assertFalse(self.dest.exists())
        for name in ("-wal", "-journal", "-shm"):
            path = self.root / (self.database_name + name)
            path.touch()
            self.cli("inspect", self.root, "--stopped", fail=True)
            path.unlink()

    def test_missing_pinned_or_inconsistent_owner_rejected(self):
        ref, _ = self.refs[2]
        cached = self.service.root / "cache" / str(ref.owner_id) / ref.identifier
        cached.unlink()
        self.prepare(self.pin(), fail=True)
        self.assertFalse((self.dest / "candidate").exists())

    def test_unretained_permanent_blocks_before_writing_any_encrypted_blobs(self):
        ref, content = self.refs[1]
        with closing(sqlite3.connect(self.root / self.database_name)) as db, db:
            message = db.execute("SELECT message_id FROM archive_media WHERE id=?", (ref.identifier,)).fetchone()[0]
            removed = db.execute(
                "DELETE FROM archive_events WHERE owner_id=? AND message_id=?", (ref.owner_id, message)
            )
            self.assertGreater(removed.rowcount, 0)
        digest = self.pin()
        with patch.object(EncryptedBlobs, "write_stream", side_effect=AssertionError("premature copy")):
            self.prepare(digest, fail=True)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(self.pin(), digest)
        self.assertEqual((self.root / "archive" / ref.relative).read_bytes(), content)

    def test_reject_fts_and_owner_mismatch(self):
        with closing(sqlite3.connect(self.root / self.database_name)) as db, db:
            db.execute("UPDATE archive_versions SET owner_id=20 WHERE owner_id=10")
        self.prepare(self.pin(), fail=True)
        self.assertFalse((self.dest / "candidate").exists())

    def test_no_publication_on_source_change_or_interruption(self):
        original = vault._prepare_copy

        def drift(*args):
            result = original(*args)
            (self.root / "app.lock").touch()
            return result

        for replacement in (OSError("interruption"), drift):
            self.dest = self.dest.with_name(self.dest.name + "x")
            with patch.object(vault, "_prepare_copy", side_effect=replacement):
                self.prepare(self.pin(), fail=True)
            self.assertTrue(self.dest.exists())
            self.assertFalse(list(self.dest.iterdir()))
