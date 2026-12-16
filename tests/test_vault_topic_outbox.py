import asyncio
import sqlite3
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import CreateForumTopic

from archive.service import ArchiveService
from storage.database import Database
from tests.test_archive import ArchiveFixture


class SimulatedCrash(BaseException):
    """Skip the worker's graceful cancellation handling."""


class VaultTopicTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_owners SET vault_chat_id=-100 WHERE owner_id=10")
        self.bot.get_chat = AsyncMock(return_value=SimpleNamespace(username=None))
        self.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="creator"))
        self.bot.get_chat_member_count = AsyncMock(return_value=2)
        self.bot.create_forum_topic = AsyncMock(return_value=SimpleNamespace(message_thread_id=71))
        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(b"jpeg")
        self.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=123))

    def restart(self):
        self.database.close()
        self.database = Database(self.root / self.database_name, self.root)
        self.addCleanup(self.database.close)
        self.service = ArchiveService(self.settings, self.database, self.bot, self.service.config)
        self.repo = self.service.repository
        self.repo.recover()

    def enqueue(self, number):
        self.ingest(telegram_id=number, media=[self.photo(f"photo-{number}")], archived=True)
        return self.repo.db.execute("SELECT max(id) FROM archive_tasks WHERE kind='media'").fetchone()[0]

    def claim(self):
        task = self.repo.claim()
        self.assertEqual(task["kind"], "media")
        return task

    def status(self, identifier):
        return self.repo.task(10, identifier)["status"]

    def topic(self):
        return self.repo.db.execute("SELECT topic_id FROM archive_chats WHERE owner_id=10").fetchone()[0]

    async def test_real_worker_seals_before_api_then_reuses_durable_topic(self):
        identifier = self.enqueue(1)
        observed = []

        def observe(*args, **kwargs):
            self.service.stopping.set()
            with closing(sqlite3.connect(self.root / self.database_name)) as db:
                observed.append(
                    db.execute(
                        """SELECT t.status,a.vault_id FROM archive_tasks t JOIN archive_vault_topic_attempts a
                    ON a.task_id=t.id AND a.owner_id=t.owner_id WHERE t.id=?""",
                        (identifier,),
                    ).fetchone()
                )
            return SimpleNamespace(message_thread_id=71)

        self.bot.create_forum_topic.side_effect = observe
        await asyncio.wait_for(self.service._worker("all"), 3)
        self.assertEqual(observed, [("sending", -100)])
        self.assertEqual(self.status(identifier), "done")
        self.restart()
        self.assertEqual(self.topic(), 71)
        second = self.enqueue(2)
        await self.service._process(self.claim())
        self.assertEqual(self.status(second), "done")
        self.bot.create_forum_topic.assert_awaited_once()
        self.assertEqual([call.kwargs["message_thread_id"] for call in self.bot.send_photo.await_args_list], [71, 71])

    async def test_timeout_blocks_next_file_even_after_task_pruning_and_restart(self):
        first = self.enqueue(1)
        self.bot.create_forum_topic.side_effect = TimeoutError
        await self.service._process(self.claim())
        self.assertEqual(self.status(first), "uncertain")
        with self.repo.db:
            self.repo.db.execute("DELETE FROM archive_tasks WHERE id=?", (first,))
        self.restart()
        second = self.enqueue(2)
        await self.service._process(self.claim())
        self.assertEqual(self.status(second), "uncertain")
        self.bot.create_forum_topic.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()

    async def test_crash_during_creation_is_not_replayed(self):
        first = self.enqueue(1)
        self.bot.create_forum_topic.side_effect = SimulatedCrash
        with self.assertRaises(SimulatedCrash):
            await asyncio.wait_for(self.service._worker("all"), 3)
        self.assertEqual(self.status(first), "sending")
        self.restart()
        self.assertEqual(self.status(first), "uncertain")
        second = self.enqueue(2)
        await self.service._process(self.claim())
        self.assertEqual(self.status(second), "uncertain")
        self.bot.create_forum_topic.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()

    async def test_crash_after_receipt_recovers_without_a_second_topic(self):
        first = self.enqueue(1)
        with patch.object(self.service, "_copy_caption", side_effect=SimulatedCrash), self.assertRaises(SimulatedCrash):
            await self.service._process(self.claim())
        self.assertEqual(self.status(first), "running")
        self.restart()
        self.assertEqual(self.status(first), "pending")
        await self.service._process(self.claim())
        self.assertEqual(self.status(first), "done")
        self.bot.create_forum_topic.assert_awaited_once()
        self.bot.send_photo.assert_awaited_once()
        self.assertEqual(self.bot.send_photo.await_args.kwargs["message_thread_id"], 71)

    async def test_receipt_write_failure_keeps_barrier(self):
        first = self.enqueue(1)
        self.repo.db.execute("""CREATE TEMP TRIGGER fail_receipt BEFORE UPDATE OF topic_id ON archive_chats
            BEGIN SELECT raise(ABORT,'receipt failure'); END""")
        await self.service._process(self.claim())
        self.assertEqual(self.status(first), "uncertain")
        self.restart()
        self.assertIsNone(self.topic())
        second = self.enqueue(2)
        await self.service._process(self.claim())
        self.assertEqual(self.status(second), "uncertain")
        self.bot.create_forum_topic.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()

    async def test_definite_rate_limit_can_retry(self):
        identifier = self.enqueue(1)
        self.bot.create_forum_topic.side_effect = TelegramRetryAfter(
            method=CreateForumTopic(chat_id=-100, name="Test"), message="retry", retry_after=1
        )
        await self.service._process(self.claim())
        self.assertEqual(self.status(identifier), "pending")
        self.bot.create_forum_topic.side_effect = None
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_tasks SET available_at=0 WHERE id=?", (identifier,))
        await self.service._process(self.claim())
        self.assertEqual(self.status(identifier), "done")
        self.assertEqual(self.bot.create_forum_topic.await_count, 2)
        self.bot.send_photo.assert_awaited_once()

    async def test_two_inflight_files_do_not_create_two_topics(self):
        self.enqueue(1)
        first = self.claim()
        second = self.enqueue(2)
        competing = self.claim()

        async def during_create(*args, **kwargs):
            await self.service._process(competing)
            return SimpleNamespace(message_thread_id=71)

        self.bot.create_forum_topic.side_effect = during_create
        await self.service._process(first)
        self.assertEqual(self.status(first["id"]), "done")
        self.assertEqual(self.status(second), "pending")
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_tasks SET available_at=0 WHERE id=?", (second,))
        await self.service._process(self.claim())
        self.assertEqual(self.status(second), "done")
        self.bot.create_forum_topic.assert_awaited_once()
        self.assertEqual(self.bot.send_photo.await_count, 2)
