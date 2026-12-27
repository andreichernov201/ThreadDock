import json
import logging
import os
import unittest
from dataclasses import replace
from unittest.mock import patch

from core.logging import SafeFormatter
from core.models import CacheScope
from services.jobs import JobQueue
from services.links import normalize_url
from storage.database import Database
from tests.support import DatabaseFixture
from worker.settings import load_worker


class LoaderPrivacyTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.queue = JobQueue(self.settings, self.database, None, None)

    def test_completed_no_button_delivery_keeps_only_duplicate_evidence(self):
        raw = "https://youtu.be/fixture?secret=marker"
        first = self.job(url=raw, requester_id=1234567)
        self.database.delivered_piece(first.id, 0, [778899])
        self.queue._complete(first, replace(self.bundle(), has_audio=False))
        row = dict(self.database.get_job(first.id))
        self.assertNotIn("marker", str(row))
        self.assertNotIn("1234567", row["request_key"])
        self.assertEqual(row["url"], "")
        self.assertEqual(row["publication_digest"], normalize_url(raw).cache_key)
        self.assertEqual(self.database.connection.execute("SELECT message_ids FROM deliveries").fetchone()[0], "[]")
        mirror = self.job(url="https://youtube.com/watch?v=fixture")
        self.assertTrue(self.queue._has_matching_delivery(mirror))
        self.database.status(mirror.id, "cancelled")
        self.assertEqual(self.database.get_job(mirror.id)["url"], "")
        self.assertEqual(self.database.request_media(mirror.id, "audio", 50), "expired")

    def test_alternative_format_remains_available_after_cache_eviction(self):
        job = self.job(url="https://youtu.be/fixture?token=marker")
        self.queue._complete(job, self.bundle())
        self.assertEqual(self.database.request_media(job.id, "audio", 50), "accepted")
        audio = self.database.claim()
        self.assertEqual(audio.url, "https://www.youtube.com/watch?v=fixture")
        self.assertEqual(audio.cache_key, job.cache_key)

    def test_both_manifests_omit_source_and_stay_scoped(self):
        bundle = replace(self.bundle(), source_url="https://youtu.be/fixture?secret=marker")
        key = CacheScope.user(1).key("publication")
        self.database.put_cache(key, bundle, 60)
        self.database.remember_delivery(key, bundle)
        self.database.save_file_id(1, key, "video.mp4", "video", "fixture-id")
        for table in ("cache", "telegram_cache"):
            payload = self.database.connection.execute(f"SELECT bundle FROM {table}").fetchone()[0]
            self.assertNotIn("youtu.be", payload)
            self.assertEqual(json.loads(payload)["source_url"], "")
        self.assertEqual(self.database.get_delivery_cache(1, key, "video"), bundle)
        for other in (CacheScope.user(2), CacheScope.user(1).for_job("cookies-v1:profile:value")):
            self.assertIsNone(self.database.get_cache(other.key("publication")))
            self.assertIsNone(self.database.get_delivery_cache(1, other.key("publication"), "video"))

    def test_restart_minimizes_existing_manifests_and_keeps_delivery_checkpoint(self):
        job = self.job()
        self.database.delivered_piece(job.id, 0, [12345])
        self.database.put_cache(job.cache_key, self.bundle(), 3600)
        db = self.database.connection
        with db:
            db.execute("ALTER TABLE jobs DROP COLUMN publication_digest")
            db.execute("UPDATE deliveries SET message_ids='[12345]'")
            db.execute(
                """UPDATE cache SET bundle=json_set(json_remove(bundle,'$.story'),
                    '$.source_url','https://www.tiktok.com/@marker/story/123','$.platform','TikTok')"""
            )
            db.executemany(
                "INSERT INTO telegram_cache SELECT ?,bundle,accessed_at FROM cache", [(str(i),) for i in range(520)]
            )
        self.database.close()
        self.database = Database(self.root / self.database_name, self.root)
        self.addCleanup(self.database.close)
        db = self.database.connection
        self.assertEqual(self.database.get_job(job.id)["progress"], 1)
        self.assertEqual(db.execute("SELECT message_ids FROM deliveries").fetchone()[0], "[]")
        self.assertEqual(
            db.execute("SELECT COUNT(*) FROM telegram_cache WHERE bundle LIKE '%marker%'").fetchone()[0], 0
        )
        restored = self.database.get_cache(job.cache_key)
        self.assertEqual(restored.source_url, "")
        self.assertIs(restored.story, True)


class LoaderBoundaryTests(unittest.TestCase):
    def test_publication_links_forward_only_media_selectors(self):
        for url in (
            "https://youtube.com/watch?v=123",
            "https://www.tiktok.com/@demo/video/1?comment_id=123",
            "https://www.instagram.com/p/ABC/?img_index=2",
            "https://vk.com/feed?z=video-1_2",
            "https://vimeo.com/123?h=abc",
        ):
            with self.subTest(url=url):
                self.assertEqual(
                    normalize_url(url + "&token=marker&share_user_id=123&utm_source=x"), normalize_url(url)
                )
        self.assertEqual(
            normalize_url("https://x.com/demo/status/1?tracking=marker").url, "https://x.com/demo/status/1"
        )

    def test_logs_redact_encoded_links_relative_queries_and_query_fields(self):
        for value in (
            "HTTPS://example.org/marker",
            "https%3A%2F%2Fexample.org%2Fmarker",
            r"https:\/\/example.org\/marker",
            "/relative?secret=marker",
            "signature=marker",
        ):
            with self.subTest(value=value):
                record = logging.LogRecord("test", logging.ERROR, __file__, 1, "failed %s", (value,), None)
                self.assertNotIn("marker", SafeFormatter("%(message)s").format(record))

    def test_worker_rejects_leaked_core_environment(self):
        for key in ("STORAGE_KEY_DIRECTORY", "VAULT_CONTROL", "ARCHIVE_KEY", "BOT_TOKEN", "APIFY_API_TOKEN"):
            with (
                self.subTest(key=key),
                patch.dict(os.environ, {key: "marker"}, clear=True),
                self.assertRaises(ValueError),
            ):
                load_worker(False)


class PersonalErasureTests(DatabaseFixture, unittest.TestCase):
    def save(self, scope):
        key = scope.key("publication")
        alias = scope.key("short")
        directory = self.root / "cache" / (key + "-0123456789abcdef")
        directory.mkdir(parents=True)
        bundle = replace(self.bundle(), directory=directory)
        (directory / "video.mp4").write_bytes(b"fixture")
        self.database.remember_cache_alias(alias, key, "https://youtu.be/fixture", scope=scope)
        self.database.put_cache(key, bundle, 3600, scope=scope)
        self.database.remember_delivery(key, bundle)
        self.database.save_file_id(42, key, "video.mp4", "video", "attachment")
        return alias, key, directory

    def test_erasure_removes_owned_generations_after_job_prune_keeps_groups_and_foreign_business(self):
        from storage.downloader_privacy import erase_downloads

        db = self.database.connection
        self.database.save_connection("mine", 1, True, True)
        self.database.save_connection("theirs", 2, True, True)
        mine = [self.save(CacheScope.user(1)), self.save(CacheScope.route(2, 2, "mine"))]
        others = [
            self.save(CacheScope.user(2)),
            self.save(CacheScope.route(1, 1, "theirs")),
            self.save(CacheScope.route(-10, 1, "")),
        ]
        self.database.prune_jobs(1)
        own = self.job(chat_id=2, requester_id=2, business_id="mine")
        foreign = self.job(chat_id=1, requester_id=1, business_id="theirs")
        self.database.status(own.id, "done")
        self.database.status(foreign.id, "done")
        for _ in range(2):
            with db:
                erase_downloads(db, 1, self.root)
        for alias, key, directory in mine:
            self.assertIsNone(self.database.get_cache_alias(alias))
            self.assertIsNone(self.database.get_cache(key))
            self.assertIsNone(self.database.file_id(42, key, "video.mp4", "video"))
            self.assertFalse(directory.exists())
        for alias, key, directory in others:
            self.assertEqual(self.database.get_cache_alias(alias)[0], key)
            self.assertEqual(self.database.get_delivery_cache(42, key, "video").directory, directory)
            self.assertTrue(directory.is_dir())
        self.assertIsNone(self.database.get_job(own.id))
        self.assertEqual(self.database.get_job(foreign.id)["status"], "done")
        self.assertIsNotNone(self.database.connection_info("theirs"))

    def test_pending_inline_and_ready_download_block_only_their_owners(self):
        import time
        from types import SimpleNamespace

        from aiohttp import web

        from archive.account_privacy import require_idle
        from storage.replies import ReplyRequest

        runtime = SimpleNamespace(
            service=SimpleNamespace(
                repository=SimpleNamespace(db=self.database.connection), _vault_connections_in_flight={}
            )
        )
        job = self.job(requester_id=1, chat_id=1)
        self.database.status(job.id, "ready")
        self.database.enqueue_reply(
            ReplyRequest("inline", "target", 2, job.url, "video", "ru", time.time() + 30), 10, 5
        )
        for owner in (1, 2):
            with self.assertRaises(web.HTTPConflict):
                require_idle(runtime, owner)
        require_idle(runtime, 3)
