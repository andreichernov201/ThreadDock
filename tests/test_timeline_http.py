"""Verify the extracted read routes through the real authenticated archive app."""

import time
import unittest
from unittest.mock import Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from archive.timeline import SearchQuery, TimelineQuery, TimelineReader
from archive.web import create_web_app
from tests.test_archive import ArchiveFixture, signed_data


class TimelineHttpTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reader = Mock(spec_set=TimelineReader, wraps=self.repo.timeline)
        self.repo.timeline = self.reader
        self.client = TestClient(TestServer(create_web_app(self.service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        response = await self.client.post("/api/auth", json={"init_data": signed_data(self.settings.token)})
        self.assertEqual(response.status, 200)
        auth = await response.json()
        self.headers = {"Authorization": "Bearer " + auth["token"]}

    async def get_page(self, path: str, **params):
        response = await self.client.get(path, params=params, headers=self.headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return await response.json()

    async def test_reader_receives_a_session_owner_and_only_supported_filters(self):
        own = self.ingest(body="Known phrase", archived=True)
        self.ingest(telegram_id=2, body="Known but not retained")
        self.ingest(owner=20, body="Known foreign phrase", archived=True)
        chat = self.repo.message(10, own)["chat_id"]
        compact = await self.get_page("/api/events", owner_id=20, compact=1, counts=0, kind="deleted", chat=chat)
        self.reader.events.assert_called_once_with(
            10, TimelineQuery(chat_id=chat, kind="deleted", compact=True, include_counts=False)
        )
        self.assertEqual(len(compact["items"]), 1)
        self.assertEqual(set(compact["items"][0]), {"id"})

        search = await self.get_page("/api/search", owner_id=20, events_only=0, chat=chat, q="know")
        self.reader.search.assert_called_once_with(10, SearchQuery("know", chat_id=chat))
        self.assertEqual([item["id"] for item in search["items"]], [own])

        refused = await self.client.get("/api/events", params={"owner_id": 10})
        self.assertEqual(refused.status, 401)
        invalid = await self.client.get("/api/events?before=nan", headers=self.headers)
        self.assertEqual(invalid.status, 400)
        self.reader.events.assert_called_once()

    async def test_timeline_and_search_return_the_session_chat_label_including_empty_username(self):
        self.ingest(body="Shared phrase", title="My conversation", archived=True)
        self.ingest(owner=20, body="Shared phrase", title="Other conversation", archived=True)
        # Same Telegram peer and matching text in both owners' archives.
        self.repo.db.execute("UPDATE archive_chats SET username='foreign' WHERE owner_id=20")
        for username in ("own_handle", ""):
            self.repo.db.execute("UPDATE archive_chats SET username=? WHERE owner_id=10", (username,))
            for path in ("/api/events", "/api/search"):
                with self.subTest(path=path, username=username):
                    page = await self.get_page(path, owner_id=20, q="shared")
                    self.assertEqual(
                        [(i["chat_title"], i["username"]) for i in page["items"]], [("My conversation", username)]
                    )

    async def test_dense_timeline_and_search_keep_limits_and_tie_order(self):
        occurred = int(time.time()) - 10
        with patch("archive.repository.time.time", return_value=occurred):
            for telegram_id in range(1, 56):
                self.ingest(telegram_id=telegram_id, body=f"Fixture text {telegram_id}", archived=True)
            self.ingest(owner=20, body="Fixture private to another owner", archived=True)

        first = await self.get_page("/api/events", kind="deleted", limit=1)
        self.assertEqual(len(first["items"]), 50)
        self.assertEqual(first["counts"], {"deleted": 55})
        self.assertEqual(first["next_before"], occurred)
        self.assertEqual({row["owner_id"] for row in first["items"]}, {10})
        compact = await self.get_page("/api/events", kind="deleted", compact=1)
        self.assertEqual(compact["items"], [{"id": row["id"]} for row in first["items"]])
        second = await self.get_page("/api/events", kind="deleted", cursor=first["next_cursor"], counts=0)
        explicit = await self.get_page(
            "/api/events", kind="deleted", cursor=first["next_cursor"], before=occurred, counts=0
        )
        self.assertEqual(second, explicit)
        self.assertEqual(len(second["items"]), 5)
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(second["counts"], {})
        ids = [row["id"] for row in first["items"] + second["items"]]
        self.assertEqual(ids, sorted(set(ids), reverse=True))

        matches = await self.get_page("/api/search", q="fixt", kind="deleted")
        remaining = await self.get_page("/api/search", q="fixt", kind="deleted", cursor=matches["next_cursor"])
        self.assertEqual((len(matches["items"]), len(remaining["items"])), (50, 5))
        self.assertEqual({row["owner_id"] for row in matches["items"] + remaining["items"]}, {10})
        self.assertIsNone(remaining["next_cursor"])
        empty = await self.get_page("/api/events", q="!?...", compact=1)
        self.assertEqual(empty, {"items": [], "counts": {}, "next_cursor": None, "next_before": None})
