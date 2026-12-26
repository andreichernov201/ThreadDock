import asyncio
import json
import os
import tarfile
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from aiohttp.test_utils import TestClient, TestServer

from archive.auth import hash_pin
from archive.config import PREFETCH_TTL
from archive.exports import bundle_export
from archive.service import ArchiveService
from archive.web import create_web_app
from scripts.backup import DATABASE, backup
from storage.database import Database
from tests.test_archive import ArchiveFixture, signed_data


class PrefetchLifecycleTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bot.download.side_effect = lambda name, *, destination, **_: destination.write(name.encode())

    def media_row(self, message_id):
        return self.repo.db.execute("SELECT * FROM archive_media WHERE message_id=?", (message_id,)).fetchone()

    def cached_row(self, media_id):
        return self.repo.db.execute("SELECT * FROM archive_media_cache WHERE media_id=?", (media_id,)).fetchone()

    async def test_eviction_commits_before_unlink_and_rechecks_pinning(self):
        message = self.ingest(media=[self.photo("file")])
        await self.service._process(self.repo.claim())
        row = self.media_row(message)
        path = self.service.prefetch_cache / "10" / row["id"]
        with self.repo.db:
            self.repo.db.execute(
                """CREATE TEMP TRIGGER stop_eviction BEFORE DELETE ON archive_media_cache
                   BEGIN SELECT RAISE(ABORT, 'synthetic storage failure'); END"""
            )
        with self.assertRaises(self.database.error_types):
            self.service._discard_prefetch(row)
        self.assertEqual(path.read_bytes(), b"file")
        self.assertEqual(self.cached_row(row["id"])["pinned"], 0)
        with self.repo.db:
            self.repo.db.execute("DROP TRIGGER stop_eviction")
        self.assertFalse(self.repo.drop_prefetch_cache(20, row["id"]))
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        self.assertFalse(self.service._discard_prefetch(row))
        self.assertEqual(self.cached_row(row["id"])["pinned"], 1)
        self.assertEqual(path.read_bytes(), b"file")

    async def test_failed_eviction_unlink_leaves_only_a_recoverable_orphan(self):
        message = self.ingest(media=[self.photo("file")])
        await self.service._process(self.repo.claim())
        row = self.media_row(message)
        path = self.service.prefetch_cache / "10" / row["id"]
        with patch.object(Path, "unlink", side_effect=OSError), self.assertRaises(OSError):
            self.service._discard_prefetch(row)
        self.assertIsNone(self.cached_row(row["id"]))
        self.assertTrue(path.is_file())
        self.service._clean_prefetch_orphans()
        self.assertFalse(path.exists())

    async def test_ordinary_copy_expires_but_late_deletion_can_download_again(self):
        message = self.ingest(media=[self.photo("file")])
        media = self.media_row(message)
        await self.service._process(self.repo.claim())
        path = self.service.prefetch_cache / "10" / media["id"]
        cached = self.cached_row(media["id"])
        self.assertEqual(path.read_bytes(), b"file")
        self.assertAlmostEqual(cached["expires_at"], time.time() + PREFETCH_TTL, delta=2)
        self.assertIsNone(self.media_row(message)["local_path"])
        self.assertIsNone(self.repo.media(10, media["id"]))
        with patch("archive.service.time.time", return_value=cached["expires_at"] + 1):
            self.service.maintain()
            self.assertFalse(path.exists())
            self.assertIsNone(self.cached_row(media["id"]))
            self.assertEqual(self.media_row(message)["file_id"], "file")
            self.assertEqual(self.repo.message(10, message)["body"], "Original text")
            self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
            await self.service._process(self.repo.claim())
        self.assertEqual(self.bot.download.await_count, 2)
        local = self.service.safe_path(self.repo.media(10, media["id"])["local_path"], self.service.blobs)
        self.assertEqual(local.read_bytes(), b"file")

    async def test_event_pins_live_copy_until_promotion_even_past_the_deadline(self):
        message = self.ingest(media=[self.photo("file")])
        media = self.media_row(message)
        self.service._copy_to_vault = AsyncMock()
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_owners SET vault_chat_id=-100 WHERE owner_id=10")
        await self.service._process(self.repo.claim())
        self.service._copy_to_vault.assert_not_awaited()
        deadline = self.cached_row(media["id"])["expires_at"]
        with patch("archive.service.time.time", return_value=deadline - 1):
            self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        self.assertEqual(self.cached_row(media["id"])["pinned"], 1)
        with patch("archive.service.time.time", return_value=deadline + 1):
            self.service.maintain()
        self.assertIsNone(self.cached_row(media["id"]))
        self.assertFalse((self.service.prefetch_cache / "10" / media["id"]).exists())
        self.assertEqual((self.service.blobs / "10" / media["id"]).read_bytes(), b"file")
        self.assertEqual(self.repo.media(10, media["id"])["status"], "ready")
        with patch("archive.service.time.time", return_value=deadline + 1):
            await self.service._process(self.repo.claim())
        self.service._copy_to_vault.assert_awaited_once()
        self.bot.download.assert_awaited_once()

    async def test_deletion_during_download_moves_completed_file_directly_into_archive(self):
        message = self.ingest(media=[self.photo("file")])
        media = self.media_row(message)
        started = asyncio.Event()
        finish = asyncio.Event()

        async def download(*_, destination, **__):
            started.set()
            await finish.wait()
            destination.write(b"file")

        self.bot.download.side_effect = download
        download_task = asyncio.create_task(self.service._process(self.repo.claim()))
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        finally:
            finish.set()
            await download_task
        self.assertIsNone(self.cached_row(media["id"]))
        self.assertEqual((self.service.blobs / "10" / media["id"]).read_bytes(), b"file")
        self.assertEqual(list((self.service.prefetch_cache / "10").iterdir()), [])

    async def test_restart_can_recover_an_interrupted_promotion(self):
        message = self.ingest(media=[self.photo("file")])
        media = self.media_row(message)
        await self.service._process(self.repo.claim())
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        local = self.service.blobs / "10" / media["id"]
        local.parent.mkdir()
        (self.service.prefetch_cache / "10" / media["id"]).replace(local)
        self.assertIsNone(self.media_row(message)["local_path"])
        self.service.cleanup_owner_blobs(10)
        self.assertEqual(local.read_bytes(), b"file")
        self.service._maintain_prefetch_cache(time.time(), reconcile=True)
        self.assertEqual(
            self.repo.media(10, media["id"])["local_path"], local.relative_to(self.service.root).as_posix()
        )
        self.assertIsNone(self.cached_row(media["id"]))
        self.bot.download.assert_awaited_once()

    async def test_expired_copy_is_not_used_before_the_cleanup_worker_runs(self):
        message = self.ingest(media=[self.photo("file")])
        media = self.media_row(message)
        await self.service._process(self.repo.claim())
        deadline = self.cached_row(media["id"])["expires_at"]
        with patch("archive.service.time.time", return_value=deadline + 1):
            self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
            self.assertEqual(self.cached_row(media["id"])["pinned"], 0)
            await self.service._process(self.repo.claim())
        self.assertEqual(self.bot.download.await_count, 2)
        self.assertFalse((self.service.prefetch_cache / "10" / media["id"]).exists())

    async def test_archive_can_evict_an_ordinary_copy_when_the_budget_is_full(self):
        self.service.config = replace(self.service.config, storage_bytes=4)
        message = self.ingest(media=[self.photo("temp")])
        await self.service._process(self.repo.claim())
        media = self.media_row(message)
        self.assertIsNotNone(self.cached_row(media["id"]))
        archived = self.ingest(owner=20, archived=True, media=[self.photo("keep")])
        await self.service._process(self.repo.claim())
        self.assertEqual((self.service.blobs / "20" / self.media_row(archived)["id"]).read_bytes(), b"keep")
        self.assertIsNone(self.cached_row(media["id"]))
        self.assertEqual(self.media_row(message)["file_id"], "temp")

    def test_legacy_files_keep_their_original_age_when_moved_to_cache(self):
        now = time.time()
        recent = self.media_row(self.ingest(media=[self.photo("new")]))
        expired = self.media_row(self.ingest(telegram_id=2, media=[self.photo("old")]))
        for media, age in ((recent, 600), (expired, PREFETCH_TTL + 600)):
            path = self.service.blobs / "10" / media["id"]
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"file")
            os.utime(path, (now - age, now - age))
            with self.repo.db:
                self.repo.db.execute(
                    "UPDATE archive_media SET local_path=? WHERE id=?",
                    (path.relative_to(self.service.root).as_posix(), media["id"]),
                )
        with self.repo.db:
            self.repo.db.execute("DROP TABLE archive_media_cache")
        upgraded = ArchiveService(self.settings, self.database, self.bot)
        upgraded._migrate_legacy_prefetch()
        upgraded._migrate_legacy_prefetch()
        self.assertEqual((self.service.prefetch_cache / "10" / recent["id"]).read_bytes(), b"file")
        self.assertAlmostEqual(self.cached_row(recent["id"])["expires_at"], now - 600 + PREFETCH_TTL, delta=1)
        self.assertIsNone(self.cached_row(expired["id"]))
        self.assertEqual(list((self.service.blobs / "10").iterdir()), [])


class ArchiveRestorationTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    database_name = DATABASE

    async def test_full_backup_restores_text_versions_search_and_archive_file(self):
        at = int(time.time()) - 100
        attachment = self.photo(filename="Contract.pdf")
        message = self.ingest(at=at, body="Original draft", media=[attachment])
        self.ingest(at=at, changed=at + 20, body="Updated contract", media=[attachment], archived=True)
        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(b"file")
        media = self.repo.message(10, message)["media"][0]["id"]
        await self.service._save_media({"kind": "media", "payload": {"media_id": media}}, self.repo.owner(10))
        staged = self.ingest(telegram_id=2, media=[self.photo("temporary")])
        cached = self.repo.db.execute("SELECT id FROM archive_media WHERE message_id=?", (staged,)).fetchone()[0]
        await self.service._save_media({"kind": "prefetch", "payload": {"media_id": cached}}, self.repo.owner(10))
        self.database.close()

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            copy = root / "backup.tar.gz"
            backup(self.root, copy)
            restored_root = root / "restored"
            with tarfile.open(copy) as archive:
                self.assertNotIn(f"archive/cache/10/{cached}", archive.getnames())
                archive.extractall(restored_root, filter="data")
            restored_db = Database(restored_root / DATABASE, restored_root)
            try:
                service = ArchiveService(replace(self.settings, data_dir=restored_root), restored_db, self.bot)
                service._maintain_prefetch_cache(time.time(), reconcile=True)
                restored = service.repository
                self.assertEqual(
                    [item["body"] for item in restored.message(10, message)["versions"]],
                    ["Original draft", "Updated contract"],
                )
                self.assertEqual(restored.search(10, "Original")["items"][0]["id"], message)
                self.assertEqual(restored.search(10, "Contract.pdf")["items"][0]["id"], message)
                local = service.safe_path(restored.media(10, media)["local_path"], service.blobs)
                self.assertEqual(local.read_bytes(), b"file")
                self.assertIsNone(restored.db.execute("SELECT 1 FROM archive_media_cache").fetchone())
                self.assertIsNone(restored.media(10, cached))
            finally:
                restored_db.close()

    def test_split_zip_parts_fit_limit_and_reassemble_original_file(self):
        original = bytes(range(256)) * 384
        source = self.root / "original.mp4"
        source.write_bytes(original)
        records = self.root / "records.json"
        records.write_text('{"records":[]}', encoding="utf-8")
        item = {"id": "a" * 32, "filename": source.name, "path": source, "status": "included"}
        missing = {"id": "b" * 32, "filename": "missing.jpg", "path": None, "status": "remote"}
        limit = 90_000
        parts = bundle_export([records], [item, missing], limit, Event())
        self.assertGreater(len(parts), 2)
        assembled = []
        manifest = []
        for part in parts:
            self.assertLessEqual(part.stat().st_size, limit)
            with ZipFile(part) as bundle:
                self.assertIsNone(bundle.testzip())
                for entry in json.loads(bundle.read("manifest.json")):
                    manifest.append(entry)
                    if entry.get("entry"):
                        data = bundle.read(entry["entry"])
                        self.assertEqual(len(data), entry["bytes"])
                        assembled.append((entry["offset"], data))
        offset = 0
        for start, data in sorted(assembled):
            self.assertEqual(start, offset)
            self.assertEqual(data, original[start : start + len(data)])
            offset += len(data)
        self.assertEqual(offset, len(original))
        self.assertEqual([entry["status"] for entry in manifest if entry["id"] == missing["id"]], ["remote"])


class ArchiveIsolationTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = TestClient(TestServer(create_web_app(self.service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.sessions = {}
        for owner in (10, 20):
            response = await self.client.post(
                "/api/auth", json={"init_data": signed_data(self.settings.token, user_id=owner)}
            )
            self.assertEqual(response.status, 200)
            auth = await response.json()
            self.assertEqual(auth["user"]["id"], owner)
            self.sessions[owner] = {"Authorization": "Bearer " + auth["token"], "X-CSRF-Token": auth["csrf"]}

    async def _queue_web_export(self, owner=10):
        response = await self.client.post("/api/export", headers=self.sessions[owner], json={"format": "json"})
        self.assertEqual(response.status, 202)
        identifier = (await response.json())["task_id"]
        self.assertTrue(self.repo.export_authorized(owner, identifier))
        return identifier

    async def test_export_log_out_revokes_only_initiating_session(self):
        first = await self._queue_web_export()
        response = await self.client.post(
            "/api/auth", json={"init_data": signed_data(self.settings.token, user_id=10, query_id="second")}
        )
        auth = await response.json()
        original_headers = self.sessions[10]
        self.sessions[10] = {"Authorization": "Bearer " + auth["token"], "X-CSRF-Token": auth["csrf"]}
        second = await self._queue_web_export()
        other_owner = await self._queue_web_export(20)
        self.assertEqual((await self.client.post("/api/logout", headers=original_headers)).status, 200)
        self.assertFalse(self.repo.export_authorized(10, first))
        self.assertTrue(self.repo.export_authorized(10, second))
        self.assertTrue(self.repo.export_authorized(20, other_owner))
        self.bot.send_document = AsyncMock()
        job = self.repo.claim()
        self.assertEqual(job["id"], first)
        await self.service._process(job)
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.repo.task(10, first)["error_code"], "export_invalidated")

    async def test_export_session_end_and_optional_pin_change(self):
        first = await self._queue_web_export()
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_sessions SET expires_at=0 WHERE owner_id=10")
        self.assertFalse(self.repo.export_authorized(10, first))
        other = await self._queue_web_export(20)
        command = self.repo.request_export(20, {"format": "json"}, session_hash=None)
        self.assertTrue(self.repo.export_authorized(20, command))
        response = await self.client.post("/api/pin", headers=self.sessions[20], json={"new_pin": "123456"})
        self.assertEqual(response.status, 200)
        self.assertFalse(self.repo.export_authorized(20, other))
        self.assertFalse(self.repo.export_authorized(20, command))
        current = await self._queue_web_export(20)
        self.assertEqual((await self.client.post("/api/lock", headers=self.sessions[20])).status, 200)
        response = await self.client.post("/api/unlock", headers=self.sessions[20], json={"pin": "123456"})
        self.assertEqual(response.status, 200)
        self.assertFalse(self.repo.export_authorized(20, current))
        auto_lock = await self._queue_web_export(20)
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_sessions SET unlocked_until=? WHERE owner_id=20", (time.time() - 1,))
        self.assertFalse(self.repo.export_authorized(20, auto_lock))
        response = await self.client.post("/api/unlock", headers=self.sessions[20], json={"pin": "123456"})
        self.assertEqual(response.status, 200)
        self.assertFalse(self.repo.export_authorized(20, auto_lock))
        await self._queue_web_export(20)

    async def test_export_reauthorizes_before_each_part_and_cleans_up(self):
        job_id = await self._queue_web_export()

        async def complete_first_part(owner, document, **_):
            self.assertEqual(owner, 10)
            self.assertTrue(Path(document.path).is_file())
            self.assertEqual((await self.client.post("/api/logout", headers=self.sessions[10])).status, 200)

        self.bot.send_document = AsyncMock(side_effect=complete_first_part)
        with patch("archive.service.bundle_export", side_effect=lambda files, *_: [files[0], files[0]]):
            await self.service._process(self.repo.claim())
        self.bot.send_document.assert_awaited_once()
        self.assertEqual(self.repo.task(10, job_id)["error_code"], "export_invalidated")
        self.assertFalse(list((self.service.exports / "10").iterdir()))

    async def test_export_requires_new_grant_after_upgrade(self):
        legacy = self.repo.enqueue(10, "export", {"format": "json"})
        self.bot.send_document = AsyncMock()
        await self.service._process(self.repo.claim())
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.repo.task(10, legacy)["error_code"], "export_invalidated")
        current = await self._queue_web_export()
        await self.service._process(self.repo.claim())
        self.bot.send_document.assert_awaited_once()
        self.assertEqual(self.repo.task(10, current)["status"], "done")
        self.assertFalse(self.repo.db.execute("SELECT 1 FROM archive_export_grants").fetchone())

    async def test_logout_while_deletion_waits_for_owner_lock(self):
        message = self.ingest(archived=True)
        headers = self.sessions[10]
        entered = asyncio.Event()
        lock = self.service.owner_lock(10)

        def observe_lock(owner_id):
            self.assertEqual(owner_id, 10)
            entered.set()
            return lock

        with patch.object(self.service, "owner_lock", side_effect=observe_lock):
            async with lock:
                request = asyncio.create_task(
                    self.client.post("/api/delete-me", headers=headers, json={"confirmation": "delete_archive"})
                )
                await asyncio.wait_for(entered.wait(), 2)
                self.assertEqual((await self.client.post("/api/logout", headers=headers)).status, 200)
            self.assertEqual((await request).status, 401)
        self.assertTrue(self.repo.owner(10)["enabled"])
        self.assertTrue(self.repo.retained(10, message))

    async def test_logout_during_body_read_invalidates_export(self):
        headers = self.sessions[10]
        reading = asyncio.Event()
        release = asyncio.Event()
        from aiohttp.web import Request

        read = Request.read

        async def paused(request):
            if request.path == "/api/export":
                reading.set()
                await release.wait()
            return await read(request)

        with patch.object(Request, "read", paused):
            job = asyncio.create_task(self.client.post("/api/export", headers=headers, json={}))
            try:
                await asyncio.wait_for(reading.wait(), 2)
                self.assertEqual((await self.client.post("/api/logout", headers=headers)).status, 200)
            finally:
                release.set()
            self.assertEqual((await job).status, 401)
        self.assertFalse(self.repo.db.execute("SELECT 1 FROM archive_tasks WHERE kind='export'").fetchone())

    async def test_hidden_history_stays_hidden_across_filters(self):
        message = self.ingest()
        chat = self.repo.message(10, message)["chat_id"]
        with self.repo.db:
            self.repo.db.execute(
                "UPDATE archive_messages SET edited_at=1,deleted_at=2,favorite=1 WHERE id=?", (message,)
            )
        self.assertFalse(self.repo.retained(10, message))
        for mode in ("all", "edited", "deleted", "favorites"):
            response = await self.client.get(f"/api/chats/{chat}/messages?mode={mode}", headers=self.sessions[10])
            self.assertEqual((await response.json())["items"], [])

    async def test_hidden_message_deletion_is_not_a_public_operation(self):
        message = self.ingest(media=[self.photo()])
        self.assertFalse(self.repo.retained(10, message))
        original = self.repo.message(10, message)
        self.assertIsNotNone(original)
        for owner in (10, 20):
            response = await self.client.post(
                f"/api/messages/{message}/delete", headers=self.sessions[owner], json={"confirmation": "delete_message"}
            )
            self.assertEqual(response.status, 404)
            self.assertEqual(self.repo.message(10, message), original)

    async def test_only_explicit_empty_string_disables_pin(self):
        headers = self.sessions[10]
        route = "/api/pin"
        self.assertEqual((await self.client.post(route, headers=headers, json={"new_pin": "123456"})).status, 200)
        original = self.repo.owner(10)["pin_hash"]
        self.assertTrue(original)
        for payload in ({}, {"new_pin": None}, {"new_pin": False}, {"new_pin": []}, {"new_pin": 0}):
            response = await self.client.post(route, headers=headers, json={"current_pin": "123456", **payload})
            self.assertEqual(response.status, 400)
            self.assertTrue(self.repo.owner(10)["pin_hash"] == original)
        response = await self.client.post(route, headers=headers, json={"current_pin": "123456", "new_pin": ""})
        self.assertEqual(response.status, 200)
        self.assertIsNone(self.repo.owner(10)["pin_hash"])

    async def test_inconsistent_index_and_attachment_owner_fail_closed(self):
        own = self.ingest(archived=True)
        other = self.ingest(owner=20, archived=True, body="uniqueindex", media=[self.photo()])
        media = self.repo.message(20, other)["media"][0]["id"]
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_search SET owner_id=?,message_id=? WHERE owner_id=?", (10, own, 20))
            self.repo.db.execute("UPDATE archive_media SET owner_id=10 WHERE id=?", (media,))
        for route in ("/api/search?q=uniqueindex", "/api/events?q=uniqueindex", "/api/gallery"):
            result = await self.client.get(route, headers=self.sessions[10])
            self.assertEqual((await result.json())["items"], [])
        result = await self.client.get(f"/api/media/{media}/file", headers=self.sessions[10])
        self.assertEqual(result.status, 404)

    async def test_ambiguous_malformed_or_compressed_requests_fail_closed(self):
        headers = {**self.sessions[10], "Content-Type": "application/json"}
        for raw in (
            b'{"format":"json","format":"csv"}',
            b'{"chat_id":Infinity}',
            b'{"chat_id":1e999}',
            b'{"format":[]}',
            b'{"chat_id":9223372036854775808}',
            b'{"x":' + b"[" * 1500 + b"]" * 1500 + b"}",
            b'{"x":"\xff"}',
        ):
            result = await self.client.post("/api/export", headers=headers, data=raw)
            self.assertEqual(result.status, 400)
        compressed = await self.client.post("/api/export", headers={**headers, "Content-Encoding": "gzip"}, data=b"{}")
        self.assertEqual(compressed.status, 415)
        duplicate = await self.client.post(
            "/api/export", headers=[*headers.items(), ("Origin", "null"), ("Origin", "null")], data=b"{}"
        )
        self.assertEqual(duplicate.status, 400)
        self.assertEqual((await self.client.get(f"/api/tasks/{2**63}", headers=headers)).status, 400)

    async def test_internal_errors_do_not_log_exception_payload(self):
        marker = "synthetic-private-marker"
        with (
            patch.object(self.repo, "chats", side_effect=RuntimeError(marker)),
            self.assertLogs("archive.web", level="ERROR") as logs,
        ):
            response = await self.client.get("/api/chats", headers=self.sessions[10])
        self.assertEqual(response.status, 500)
        self.assertNotIn(marker, await response.text())
        self.assertNotIn(marker, " ".join(logs.output))
        self.assertFalse(any(record.exc_info for record in logs.records))

    async def test_bootstrap_filter_and_poll_data_stay_in_the_signed_in_archive(self):
        messages = {
            10: self.ingest(owner=10, title="Alpha contact", body="Alpha record", media=[self.photo()], archived=True),
            20: self.ingest(owner=20, title="Bravo contact", body="Bravo record", archived=True),
        }
        self.ingest(owner=20, telegram_id=2, body="Bravo extra", archived=True)
        for owner, foreign, own_marker, other_marker in ((10, 20, "Alpha", "Bravo"), (20, 10, "Bravo", "Alpha")):
            headers = self.sessions[owner]
            own_chat = self.repo.message(owner, messages[owner])["chat_id"]
            foreign_chat = self.repo.message(foreign, messages[foreign])["chat_id"]
            response = await self.client.post(
                "/api/auth",
                json={
                    "init_data": signed_data(self.settings.token, user_id=owner),
                    "include_session": True,
                    "owner_id": foreign,
                },
            )
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            session = (await response.json())["session"]
            self.assertEqual(session["owner"]["owner_id"], owner)
            self.assertNotIn("pin_hash", session["owner"])
            self.assertNotIn("pin_salt", session["owner"])

            response = await self.client.get(f"/api/chats?summary=1&chat={foreign_chat}", headers=headers)
            listing = await response.json()
            self.assertEqual(listing["selected_chat"], 0)
            self.assertEqual([chat["id"] for chat in listing["items"]], [own_chat])
            self.assertNotIn("preview", listing["items"][0])

            for path in (
                f"/api/events?kind=deleted&chat={foreign_chat}",
                f"/api/events?compact=1&chat={foreign_chat}",
                f"/api/search?q={other_marker}&chat={foreign_chat}&kind=deleted",
                f"/api/gallery?chat={foreign_chat}",
            ):
                response = await self.client.get(path, headers=headers)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual((await response.json())["items"], [])
            response = await self.client.get("/api/events?kind=deleted&compact=1", headers=headers)
            own_events = self.repo.events(owner, kind="deleted")["items"]
            self.assertEqual((await response.json())["items"], [{"id": event["id"]} for event in own_events])
            response = await self.client.get("/api/search?kind=deleted&q=" + own_marker, headers=headers)
            self.assertEqual(len((await response.json())["items"]), len(own_events))
            response = await self.client.get(f"/api/stats?chat={own_chat}&owner_id={foreign}", headers=headers)
            self.assertEqual((await response.json())["totals"]["messages"], len(own_events))
            response = await self.client.get(f"/api/stats?chat={foreign_chat}", headers=headers)
            self.assertEqual(response.status, 404)

            response = await self.client.get(
                f"/api/stats?group=day&chat={own_chat}&owner_id={foreign}", headers=headers
            )
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual((await response.json())["messages"]["current"]["total"], len(own_events))
            response = await self.client.get(f"/api/stats?group=week&chat={foreign_chat}", headers=headers)
            self.assertEqual(response.status, 404)

        response = await self.client.post("/api/pin", headers=self.sessions[10], json={"new_pin": "123456"})
        self.assertEqual(response.status, 200)
        response = await self.client.post(
            "/api/auth",
            json={"init_data": signed_data(self.settings.token, user_id=10), "include_session": True},
        )
        auth = await response.json()
        self.assertTrue(auth["session"]["locked"])
        self.assertNotIn("owner", auth["session"])
        self.assertNotIn("connections", auth["session"])
        response = await self.client.get("/api/events?compact=1", headers={"Authorization": "Bearer " + auth["token"]})
        self.assertEqual(response.status, 423)

    async def test_only_public_assets_are_cacheable(self):
        asset = await self.client.get("/assets/statistics.js")
        self.assertIn("public", asset.headers["Cache-Control"])
        etag = asset.headers["ETag"]
        await asset.read()
        fresh = await self.client.get("/assets/statistics.js", headers={"If-None-Match": etag})
        self.assertEqual(fresh.status, 304)
        for url in ("/", "/api/session", "/api/chats?summary=1", "/api/events?compact=1", "/api/stats"):
            response = await self.client.get(url, headers=self.sessions[10])
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            await response.read()

    async def test_feed_combines_text_category_chat_and_occurrence_date(self):
        from archive.timezones import date_bounds

        owner = self.repo.update_owner(10, {"timezone_name": "Europe/Moscow"})
        date = "2026-03-08"
        start, end = date_bounds(owner, date, date)
        first = self.ingest(at=start - 60, body="Spring fixture", media=[self.photo()], outgoing=True, sender_id=10)
        self.ingest(at=start - 60, changed=start + 60, body="Replacement copy", media=[self.photo()])
        self.ingest(telegram_id=2, at=start - 50, body="Spring schedule")
        self.ingest(owner=20, at=start - 40, body="Spring foreign")
        with patch("archive.repository.time.time", return_value=start + 120):
            self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
            self.repo.delete_messages(20, "connection-20", 30, [1], "Test chat")
        with patch("archive.repository.time.time", return_value=end):
            self.repo.delete_messages(10, "connection-10", 30, [2], "Test chat")
        chat = self.repo.message(10, first)["chat_id"]
        headers = self.sessions[10]
        params = dict(kind="deleted", q="Spring", chat=str(chat), date_start=date, date_end=date)
        response = await self.client.get("/api/events", params=params, headers=headers)
        self.assertEqual(response.status, 200)
        feed = await response.json()
        self.assertEqual(len(feed["items"]), 1)
        row = feed["items"][0]
        self.assertEqual(row["message_id"], first)
        self.assertEqual(row["match_text"], "Spring fixture")
        self.assertEqual(row["category"], "deleted")
        self.assertEqual(row["media_kinds"], ["photo"])
        more = await self.client.get("/api/events", params=params | {"cursor": str(row["id"])}, headers=headers)
        self.assertEqual((await more.json())["items"], [])
        foreign = self.repo.chats(20)[0]["id"]
        denied = await self.client.get("/api/events", params=params | {"chat": str(foreign)}, headers=headers)
        self.assertEqual((await denied.json())["items"], [])
        missing = await self.client.get("/api/events", params={"date_start": date}, headers=headers)
        self.assertEqual(missing.status, 400)
        stats = await self.client.get(
            "/api/stats",
            params={
                "chat": str(foreign),
                "group": "week",
                "date_start": date,
                "date_end": date,
            },
            headers=headers,
        )
        self.assertEqual(stats.status, 404)

    async def test_video_preview_authorizes_owner_pin_and_deletion(self):
        item = self.photo("stored-video", filename="clip.mp4", kind="video", mime_type="video/mp4")
        message = self.ingest(media=[item], archived=True)
        media = self.repo.message(10, message)["media"][0]
        source = self.service.prefetch_cache / "10" / media["id"]
        source.parent.mkdir(exist_ok=True)
        source.write_bytes(b"synthetic video")
        self.service._store_archive_file(self.repo.media(10, media["id"]), source)
        route = f"/api/media/{media['id']}/preview"
        headers = self.sessions[10]
        webp = b"RIFF\x04\x00\x00\x00WEBP"
        with patch.object(self.service.previews, "get", return_value=webp) as render:
            self.assertEqual((await self.client.get(route)).status, 401)
            self.assertEqual((await self.client.get(route, headers=self.sessions[20])).status, 404)
            render.assert_not_awaited()
            response = await self.client.get(route, headers=headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.content_type, "image/webp")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(await response.read(), webp)

        with self.repo.db:
            self.repo.db.execute(
                "UPDATE archive_owners SET pin_hash=?,pin_salt=? WHERE owner_id=10", hash_pin("123456")
            )
        started, release = asyncio.Event(), asyncio.Event()

        async def render_slowly(*_):
            started.set()
            await release.wait()
            return webp

        with patch.object(self.service.previews, "get", side_effect=render_slowly) as render:
            response = await self.client.post("/api/lock", headers=headers, json={})
            self.assertEqual(response.status, 200)
            self.assertEqual((await self.client.get(route, headers=headers)).status, 423)
            render.assert_not_awaited()
            response = await self.client.post("/api/unlock", headers=headers, json={"pin": "123456"})
            self.assertEqual(response.status, 200)
            request = asyncio.create_task(self.client.get(route, headers=headers))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                response = await self.client.post("/api/lock", headers=headers, json={})
                self.assertEqual(response.status, 200)
            finally:
                release.set()
            self.assertEqual((await request).status, 423)

        response = await self.client.post("/api/unlock", headers=headers, json={"pin": "123456"})
        self.assertEqual(response.status, 200)
        response = await self.client.post(
            f"/api/messages/{message}/delete", headers=headers, json={"confirmation": "delete_message"}
        )
        self.assertEqual(response.status, 200)
        self.assertEqual((await self.client.get(route, headers=headers)).status, 404)

    async def test_two_signed_in_owners_have_independent_archives_and_deletion(self):
        self.bot.download.side_effect = lambda name, *, destination, **_: destination.write(name.encode())
        a = self.ingest(owner=10, body="Alpha record", media=[self.photo("AAAA")], archived=True)
        b = self.ingest(owner=20, body="Bravo record", media=[self.photo("BBBB")], archived=True)
        self.ingest(owner=20, telegram_id=2, body="Bravo extra", archived=True)
        owners = {10: self.repo.message(10, a), 20: self.repo.message(20, b)}
        for owner, message in owners.items():
            media = message["media"][0]["id"]
            await self.service._save_media({"kind": "media", "payload": {"media_id": media}}, self.repo.owner(owner))

        jobs = {}
        for owner, foreign in ((10, 20), (20, 10)):
            headers = self.sessions[owner]
            own, other = owners[owner], owners[foreign]
            stats = await self.client.get("/api/stats", headers=headers)
            self.assertEqual((await stats.json())["totals"]["messages"], 1 if owner == 10 else 2)
            response = await self.client.get(f"/api/media/{own['media'][0]['id']}/file", headers=headers)
            self.assertEqual(await response.read(), b"AAAA" if owner == 10 else b"BBBB")
            for denied in (
                f"/api/messages/{other['id']}",
                f"/api/media/{other['media'][0]['id']}/file",
                f"/api/stats?chat={other['chat_id']}",
                f"/api/chats/{other['chat_id']}/messages",
            ):
                self.assertEqual((await self.client.get(denied, headers=headers)).status, 404)
            response = await self.client.post("/api/export", headers=headers, json={"chat_id": other["chat_id"]})
            self.assertEqual(response.status, 404)
            response = await self.client.post("/api/export", headers=headers, json={"chat_id": own["chat_id"]})
            self.assertEqual(response.status, 202)
            jobs[owner] = (await response.json())["task_id"]

        for owner, foreign in ((10, 20), (20, 10)):
            own = await self.client.get(f"/api/tasks/{jobs[owner]}", headers=self.sessions[owner])
            other = await self.client.get(f"/api/tasks/{jobs[foreign]}", headers=self.sessions[owner])
            self.assertEqual(own.status, 200)
            self.assertEqual(other.status, 404)

        exports = {}

        async def send_document(owner, document, **_):
            with ZipFile(document.path) as bundle:
                manifest = json.loads(bundle.read("manifest.json"))
                exports[owner] = (
                    bundle.read("records/threaddock-archive-001.json"),
                    [bundle.read(entry["entry"]) for entry in manifest],
                )

        self.bot.send_document = AsyncMock(side_effect=send_document)
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_tasks SET available_at=? WHERE kind!='export'", (time.time() + 60,))
        for _ in jobs:
            await self.service._process(self.repo.claim())
        self.assertIn(b"Alpha record", exports[10][0])
        self.assertNotIn(b"Bravo record", exports[10][0])
        self.assertIn(b"Bravo record", exports[20][0])
        self.assertNotIn(b"Alpha record", exports[20][0])
        self.assertEqual(exports[10][1], [b"AAAA"])
        self.assertEqual(exports[20][1], [b"BBBB"])

        cache_paths = {}
        for owner, label in ((10, "aaaa"), (20, "bbbb")):
            ordinary = self.ingest(owner=owner, telegram_id=9, media=[self.photo(label)])
            media = self.repo.db.execute("SELECT id FROM archive_media WHERE message_id=?", (ordinary,)).fetchone()[0]
            await self.service._save_media({"kind": "prefetch", "payload": {"media_id": media}}, self.repo.owner(owner))
            cache_paths[owner] = self.service.prefetch_cache / str(owner) / media
            self.assertEqual(cache_paths[owner].read_bytes(), label.encode())

        response = await self.client.post(
            "/api/delete-me",
            headers=self.sessions[10],
            json={"confirmation": "УДАЛИТЬ"},
        )
        self.assertEqual(response.status, 200)
        self.assertIsNone(self.repo.message(10, a))
        self.assertIsNone(self.repo.task(10, jobs[10]))
        self.assertEqual((await self.client.get("/api/stats", headers=self.sessions[10])).status, 401)
        stats = await self.client.get("/api/stats", headers=self.sessions[20])
        self.assertEqual((await stats.json())["totals"]["messages"], 3)
        self.assertFalse(cache_paths[10].exists())
        self.assertEqual(cache_paths[20].read_bytes(), b"bbbb")
        surviving_media = owners[20]["media"][0]["id"]
        response = await self.client.get(f"/api/media/{surviving_media}/file", headers=self.sessions[20])
        self.assertEqual(await response.read(), b"BBBB")
        self.assertEqual((await self.client.get(f"/api/messages/{b}", headers=self.sessions[20])).status, 200)
        self.assertEqual((await self.client.get(f"/api/tasks/{jobs[20]}", headers=self.sessions[20])).status, 200)


class ArchiveEventReliabilityTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def test_out_of_order_updates_still_display_in_event_order(self):
        at = int(time.time()) - 100
        message = self.ingest(at=at, changed=at + 30, body="Last edit")
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        self.ingest(at=at, changed=at + 20, body="First edit")
        self.ingest(at=at, body="Original")
        items = []
        cursor, before = 0, None
        while True:
            page = self.repo.events(10, cursor=cursor, before=before, limit=1)
            items.extend((row["kind"], row["body"]) for row in page["items"])
            cursor = page["next_cursor"]
            before = page["next_before"]
            if cursor is None:
                break
        self.assertEqual(items, [("deleted", "Last edit"), ("edited", "Last edit"), ("edited", "First edit")])
        self.assertEqual(
            [row["body"] for row in self.repo.message(10, message)["versions"]],
            ["Original", "First edit", "Last edit"],
        )

    async def test_search_filters_past_versions_and_attachment_names(self):
        at = int(time.time()) - 100
        original = self.ingest(at=at, body="Archived quote", media=[self.photo(filename="Budget_original.pdf")])
        self.ingest(at=at, changed=at + 10, body="Replacement")
        self.ingest(telegram_id=2, body="Archived quote", media=[self.photo(filename="Budget_ordinary.pdf")])
        self.ingest(owner=20, body="Archived quote", media=[self.photo(filename="Budget_foreign.pdf")], archived=True)
        chat = self.repo.message(10, original)["chat_id"]
        found = self.repo.search(10, "archived quote", chat_id=chat, mode="edited")["items"]
        self.assertEqual([(row["id"], row["match_text"]) for row in found], [(original, "Archived quote")])
        by_filename = self.repo.search(10, "Budget pdf", chat_id=chat)["items"]
        self.assertEqual(
            [(row["id"], row["match_filenames"]) for row in by_filename], [(original, "Budget_original.pdf")]
        )
        self.assertEqual(self.repo.search(10, "Budget", mode="deleted")["items"], [])

    async def test_hidden_edit_notices_use_only_the_event_and_chat(self):
        at = int(time.time()) - 100
        self.ingest(at=at, body="Private original")
        self.ingest(at=at, changed=at + 30, body="Private replacement")
        self.ingest(telegram_id=2, at=at, changed=at + 15, body="Private first edit")
        for _ in range(2):
            await self.service._process(self.repo.claim())
        known, unknown = (call.args[1] for call in self.bot.send_message.await_args_list)
        self.assertEqual(known, "<b>Сообщение изменено</b>\nTest chat")
        self.assertEqual(unknown, known)

    async def test_profile_event_stays_in_archive_without_a_chat_notice(self):
        self.repo.update_owner(10, {"notify_profiles": True})
        self.ingest()
        self.ingest(telegram_id=2, title="New name")
        event = next(row for row in self.repo.events(10)["items"] if row["kind"] == "profile")
        tasks = [
            json.loads(row["payload"])
            for row in self.repo.db.execute("SELECT payload FROM archive_tasks WHERE kind='notify'")
        ]
        self.assertFalse(any(event["id"] in task["event_ids"] for task in tasks))
        legacy_job = self.repo.enqueue(10, "notify", {"event_ids": [event["id"]]})
        await self.service._process(self.repo.claim())
        self.assertEqual(self.repo.task(10, legacy_job)["status"], "done")
        self.bot.send_message.assert_not_awaited()

    async def test_stalled_fetch_is_bounded_and_uncertain_send_is_not_reclaimed(self):
        original_timeout = asyncio.timeout

        async def stall(*args, **kwargs):
            await asyncio.Future()

        self.bot.download.side_effect = stall
        self.bot.send_photo = AsyncMock(side_effect=stall)
        self.ingest(media=[self.photo()])
        with patch("archive.service.asyncio.timeout", side_effect=lambda _: original_timeout(0.01)):
            for expected in ("pending", "pending", "failed"):
                task = self.repo.claim()
                await self.service._process(task)
                status = self.repo.task(10, task["id"])
                self.assertEqual(status["status"], expected)
                with self.repo.db:
                    self.repo.db.execute("UPDATE archive_tasks SET available_at=0 WHERE id=?", (task["id"],))
            message = self.ingest(telegram_id=2, media=[self.photo("send")], archived=True)
            media = self.repo.message(10, message)["media"][0]["id"]
            send = self.repo.request_media(10, media, retry=False)
            with self.repo.db:
                self.repo.db.execute("UPDATE archive_tasks SET available_at=? WHERE id!=?", (time.time() + 60, send))
            await self.service._process(self.repo.claim())
        self.assertEqual(self.repo.task(10, send)["status"], "uncertain")
        self.repo.recover()
        self.assertEqual(self.repo.request_media(10, media, retry=False), send)
        self.assertIsNone(self.repo.claim())
