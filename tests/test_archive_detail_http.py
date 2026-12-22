"""Exercise the archive detail reader through the authenticated HTTP routes."""

import time
import unittest
from unittest.mock import Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from archive.detail import DetailReader
from archive.web import create_web_app
from tests.test_archive import ArchiveFixture, signed_data


class ArchiveDetailHttpTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reader = Mock(spec_set=DetailReader, wraps=self.repo.detail)
        with patch.object(self.repo, "detail", self.reader):
            app = create_web_app(self.service)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.headers = {}
        for owner in (10, 20):
            async with self.client.post(
                "/api/auth", json={"init_data": signed_data(self.settings.token, user_id=owner)}
            ) as response:
                self.assertEqual(response.status, 200)
                auth = await response.json()
                self.headers[owner] = {"Authorization": "Bearer " + auth["token"]}

    async def get(self, path, *, owner=10, status=200, **query):
        async with self.client.get(path, headers=self.headers.get(owner), params=query) as response:
            self.assertEqual(response.status, status, path)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return await response.json()

    async def test_retained_card_keeps_history_and_attachment_metadata(self):
        sent = time.time() - 100
        photos = [self.photo("retained-file"), self.photo("staged-file", filename="not-ready.jpg")]
        message = self.ingest(at=sent, body="Original caption", media=photos, protected=True, ephemeral=True)
        self.ingest(
            at=sent,
            changed=sent + 2,
            body="Edited caption",
            media=photos,
            protected=True,
            ephemeral=True,
            archived=True,
        )
        unretained = self.ingest(telegram_id=2, media=[self.photo("ordinary-file")])
        foreign = self.ingest(owner=20, archived=True, media=[self.photo("other-file")])
        chat = self.repo.message(10, message)["chat_id"]
        with self.repo.db:
            self.repo.db.execute("INSERT INTO archive_message_aliases VALUES (1000,10,?)", (message,))
            self.repo.db.execute("INSERT INTO archive_chat_aliases VALUES (2000,10,?)", (chat,))
            self.repo.db.execute("UPDATE archive_media SET status='staged' WHERE file_id='staged-file'")

        card = await self.get("/api/messages/1000", owner_id=20)
        self.reader.retained_message.assert_called_once_with(10, 1000)
        self.assertEqual(card["id"], message)
        self.assertEqual(card["owner_id"], 10)
        self.assertEqual(card["category"], "deleted")
        self.assertEqual(
            [(v["body"], v["edited"]) for v in card["versions"]],
            [
                ("Original caption", False),
                ("Edited caption", True),
            ],
        )
        self.assertEqual(card["versions"][1]["attachments"], ["picture.jpg", "not-ready.jpg"])
        self.assertEqual(card["unavailable_media"], [{"kind": "photo", "filename": "not-ready.jpg"}])
        (media,) = card["media"]
        self.assertEqual((media["protected"], media["ephemeral"]), (1, 1))
        self.assertFalse({"file_id", "unique_id", "local_path"} & media.keys())
        self.assertEqual((await self.get("/api/gallery", chat=2000))["items"][0]["id"], media["id"])
        unavailable = await self.get(f"/api/media/{media['id']}/file", status=409)
        self.assertEqual(unavailable["message_key"], "protected_media")

        self.assertIsNotNone(self.repo.message(10, unretained))
        await self.get(f"/api/messages/{unretained}", status=404)
        await self.get(f"/api/messages/{foreign}", status=404)
        await self.get("/api/messages/1000", owner=20, status=404)
        await self.get("/api/chats/2000/messages", owner=20, status=404)
        self.assertEqual(await self.get("/api/gallery", owner=20, chat=2000), {"items": [], "next_cursor": None})

    async def test_locked_or_missing_session_never_reaches_read_port(self):
        message = self.ingest(archived=True)
        chat = self.repo.message(10, message)["chat_id"]
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_owners SET pin_hash='fixture' WHERE owner_id=10")
            self.repo.db.execute("UPDATE archive_sessions SET unlocked_until=0 WHERE owner_id=10")
        for path in (f"/api/messages/{message}", f"/api/chats/{chat}/messages", "/api/gallery"):
            self.assertEqual((await self.get(path, status=423))["message_key"], "locked")
            await self.get(path, owner=None, status=401)
        self.assertEqual(self.reader.mock_calls, [])

    async def test_dense_history_and_gallery_keep_limits_and_row_order(self):
        sent = time.time() - 100
        with patch("time.time", return_value=sent + 1):
            records = [
                self.ingest(telegram_id=i, at=sent, archived=True, media=[self.photo(f"item-{i}")])
                for i in range(1, 53)
            ]
        chat = self.repo.message(10, records[0])["chat_id"]
        history = await self.get(f"/api/chats/{chat}/messages", limit=1, mode="deleted")
        remaining = await self.get(f"/api/chats/{chat}/messages", cursor=history["next_cursor"], mode="deleted")
        self.assertEqual((len(history["items"]), len(remaining["items"])), (50, 2))
        self.assertEqual([item["id"] for item in history["items"] + remaining["items"]], records[::-1])
        self.assertIsNone(remaining["next_cursor"])
        for item in history["items"] + remaining["items"]:
            self.assertEqual(len(item["media"]), 1)

        gallery = await self.get("/api/gallery", chat=chat, limit=1)
        tail = await self.get("/api/gallery", chat=chat, cursor=gallery["next_cursor"])
        self.assertEqual((len(gallery["items"]), len(tail["items"])), (40, 12))
        self.assertEqual([item["message_id"] for item in gallery["items"] + tail["items"]], records[::-1])
        self.assertIsNone(tail["next_cursor"])
        self.assertEqual((await self.get("/api/gallery", cursor=-1, status=400))["message_key"], "invalid_query")
