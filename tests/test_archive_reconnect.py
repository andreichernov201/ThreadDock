import time
import unittest
from unittest.mock import AsyncMock, patch

from archive.analytics import statistics_for
from archive.repository import ArchiveRepository
from tests.test_archive import ArchiveFixture


class ArchiveReconnectTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def capture(self, identifier, *, connection="connection-10", at=None, **options):
        sent = time.time() - 100 if at is None else at
        return self.repo.ingest(
            owner_id=10,
            connection_id=connection,
            source_chat_id=options.get("peer", 30),
            title=options.get("title", "Test chat"),
            username=options.get("username", "test"),
            telegram_id=identifier,
            sent_at=sent,
            changed_at=options.get("changed", sent),
            outgoing=False,
            sender_id=options.get("peer", 30),
            media_group=None,
            payload={
                "body": options.get("body", "Original text"),
                "protected": False,
                "media": options.get("media", []),
                "reply_to": None,
            },
            update_id=options.get("update_id"),
        )

    def legacy_capture_chat(self, owner, connection, peer, title, username, at):
        self.repo.db.execute(
            """INSERT OR IGNORE INTO archive_chats(owner_id,connection_id,telegram_id,title,username,last_at)
            VALUES (?,?,?,?,?,?)""",
            (owner, connection, peer, title, username, at),
        )
        return self.repo.db.execute(
            "SELECT * FROM archive_chats WHERE owner_id=? AND connection_id=? AND telegram_id=?",
            (owner, connection, peer),
        ).fetchone()

    def test_legacy_merge_preserves_distinct_edits_within_one_second(self):
        sent = time.time() - 100
        self.repo.db.execute("DROP INDEX archive_chats_owner_telegram")
        with patch.object(self.repo, "_capture_chat", side_effect=self.legacy_capture_chat):
            first = self.capture(1, at=sent, update_id=1)
            self.capture(1, at=sent, changed=sent + 1, body="A", update_id=2)
            second = self.capture(1, connection="connection-new", at=sent, update_id=3)
            for update_id, body in enumerate(("A", "B", "A"), 4):
                self.capture(1, connection="connection-new", at=sent, changed=sent + 1, body=body, update_id=update_id)

        self.repo = ArchiveRepository(self.database)
        message = self.repo.message(10, second)
        self.assertEqual(message["id"], first)
        self.assertEqual(message["body"], "A")
        self.assertEqual([version["body"] for version in message["versions"]], ["Original text", "A", "B", "A"])

    def test_legacy_merge_keeps_shared_last_edit_after_an_intermediate_edit(self):
        sent = time.time() - 100
        self.repo.db.execute("DROP INDEX archive_chats_owner_telegram")
        with patch.object(self.repo, "_capture_chat", side_effect=self.legacy_capture_chat):
            first = self.capture(1, at=sent, update_id=1)
            for update_id, body in enumerate(("A", "C"), 2):
                self.capture(1, at=sent, changed=sent + 1, body=body, update_id=update_id)
            second = self.capture(1, connection="connection-new", at=sent, update_id=4)
            for update_id, body in enumerate(("A", "B", "C"), 5):
                self.capture(1, connection="connection-new", at=sent, changed=sent + 1, body=body, update_id=update_id)

        self.repo = ArchiveRepository(self.database)
        message = self.repo.message(10, second)
        self.assertEqual(message["id"], first)
        self.assertEqual(message["body"], "C")
        self.assertEqual([version["body"] for version in message["versions"]], ["Original text", "A", "B", "C"])
        latest = message["versions"][-1]
        self.assertEqual(self.repo.previous_version(10, first, latest["id"])["body"], "B")
        self.assertEqual(self.repo.delete_messages(10, "connection-new", 30, [1], "Test chat"), 1)
        self.assertEqual(self.repo.events(10, kind="deleted")["items"][0]["body"], "C")

    def test_chat_profile_uses_the_latest_update_for_the_same_telegram_id(self):
        sent = time.time() - 100
        first = self.capture(1, at=sent, title="Original name", username="original", update_id=21)
        chat_id = self.repo.message(10, first)["chat_id"]
        second = self.capture(
            2, connection="connection-new", at=sent + 1, title="New name", username="new_handle", update_id=24
        )
        self.capture(3, at=sent + 1, title="Original name", username="original", update_id=23)
        self.capture(4, at=sent - 1, title="Original name", username="original", update_id=22)
        other = self.capture(1, peer=40, at=sent + 2, title="New name", username="another_handle")
        other_chat_id = self.repo.message(10, other)["chat_id"]
        self.assertEqual(self.repo.message(10, second)["chat_id"], chat_id)
        self.assertEqual(self.repo.message(10, first)["chat_title"], "New name")
        self.assertEqual(self.repo.message(10, first)["chat_username"], "new_handle")
        self.assertEqual([row["id"] for row in self.repo.chats(10, query="new_handle")], [chat_id])
        self.assertEqual(self.repo.chats(10, query="original"), [])
        self.assertEqual(len(self.repo.chats(10)), 2)
        stats = statistics_for(self.repo, 10)["insights"]["top_chats"]
        self.assertEqual(
            [(row["chat_id"], row["title"], row["username"], row["messages"]) for row in stats],
            [(chat_id, "New name", "new_handle", 4), (other_chat_id, "New name", "another_handle", 1)],
        )
        self.capture(5, at=sent + 3, title="New name", username="", update_id=25)
        self.assertEqual(self.repo.chat(10, chat_id)["username"], "")

    async def test_switch_preserves_chat_policy_and_routes_reads_to_current_connection(self):
        first = self.capture(1)
        chat = self.repo.message(10, first)["chat_id"]
        self.repo.update_owner(10, {"read_mode": "selected", "auto_delete_disconnected": True})
        self.repo.update_chat(10, chat, {"muted": True, "mark_read": True})
        self.repo.save_connection("connection-10", 10, True, {"can_read_messages": True}, connected_at=100)
        self.repo.save_connection("connection-new", 10, True, {"can_read_messages": True}, connected_at=200)
        self.repo.save_connection("connection-stale", 10, True, {"can_read_messages": True}, connected_at=150)
        self.repo.save_connection("connection-10", 10, False, {}, connected_at=100)
        self.assertEqual(self.capture(1, connection="connection-new"), first)
        self.assertEqual(self.repo.delete_messages(10, "connection-new", 30, [1], "Test chat"), 1)
        self.assertEqual(self.repo.delete_messages(10, "connection-new", 30, [1], "Test chat"), 0)
        second = self.capture(2, connection="connection-new")
        self.assertEqual(self.repo.message(10, second)["chat_id"], chat)
        self.assertTrue(self.repo.chat(10, chat)["muted"])
        self.assertEqual(statistics_for(self.repo, 10)["totals"]["chats"], 1)
        self.assertEqual(self.repo.clear_disconnected(10, time.time() + 60), 0)
        self.bot.read_business_message = AsyncMock()
        await self.service._read({"payload": {"chat_id": chat, "telegram_id": 2}}, self.repo.owner(10))
        self.bot.read_business_message.assert_awaited_once_with(
            business_connection_id="connection-new", chat_id=30, message_id=2
        )
        self.repo.update_chat(10, chat, {"excluded": True})
        self.assertIsNone(self.capture(3, connection="connection-new"))
        await self.service._read({"payload": {"chat_id": chat, "telegram_id": 2}}, self.repo.owner(10))
        self.assertEqual(self.bot.read_business_message.await_count, 1)
        self.repo.save_connection("connection-new", 10, False, {}, connected_at=200)
        self.assertFalse(any(row["enabled"] for row in self.repo.connections(10)))
        self.assertEqual(self.repo.clear_disconnected(10, time.time() + 60), 2)

    def test_legacy_merge_keeps_history_links_and_stats_owner_scoped(self):
        sent = time.time() - 1000
        self.repo.db.execute("DROP INDEX archive_chats_owner_telegram")
        with patch.object(self.repo, "_capture_chat", side_effect=self.legacy_capture_chat):
            first = self.capture(1, at=sent, media=[self.photo()], update_id=31)
            stable_chat = self.repo.message(10, first)["chat_id"]
            self.repo.update_chat(10, stable_chat, {"muted": True, "mark_read": True})
            self.repo.db.execute("UPDATE archive_chats SET topic_id=710 WHERE id=?", (stable_chat,))
            self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
            copy = self.capture(
                1, connection="connection-new", title="Updated name", at=sent, media=[self.photo()], update_id=41
            )
            duplicate_chat = self.repo.message(10, copy)["chat_id"]
            self.repo.favorite(10, copy, True)
            self.capture(
                1,
                connection="connection-new",
                title="Updated name",
                at=sent,
                changed=sent + 50,
                body="Revised searchable",
                media=[self.photo()],
                update_id=42,
            )
            self.repo.delete_messages(10, "connection-new", 30, [1], "Updated name")
            saved_media = self.repo.media_for_message(10, copy)[0]["id"]
            with self.repo.db:
                self.repo.db.execute(
                    "UPDATE archive_media SET status='ready',local_path='blobs/10/saved',vault_message_id=77 WHERE id=?",
                    (saved_media,),
                )
                self.repo.db.execute(
                    "INSERT INTO archive_vault_copies(owner_id,media_id,chat_id,telegram_id) VALUES (10,?,-99,77)",
                    (saved_media,),
                )
            self.capture(2, connection="connection-new", title="Updated name")
            cleared = self.capture(3, body="Previously cleared")
            self.repo.purge_message(10, cleared)
            removed_copy = self.capture(3, connection="connection-new", title="Updated name", body="Previously cleared")
            foreign = self.ingest(owner=20, archived=True, title="Updated name")
            export = self.repo.enqueue(10, "export", {"chat_id": duplicate_chat})
        self.repo.save_connection("connection-new", 10, True, {})
        self.repo.save_connection("connection-10", 10, False, {})
        with self.repo.db:
            for table in ("archive_current_connections", "archive_chat_aliases", "archive_message_aliases"):
                self.repo.db.execute(f"DROP TABLE {table}")
            self.repo.db.execute("ALTER TABLE archive_connection_details DROP COLUMN connected_at")
            self.repo.db.execute("ALTER TABLE archive_versions DROP COLUMN sequence")
            self.repo.db.execute("ALTER TABLE archive_chats DROP COLUMN profile_at")
            self.repo.db.execute("ALTER TABLE archive_chats DROP COLUMN profile_update_id")

        for _ in range(2):
            self.repo = ArchiveRepository(self.database)
            self.assertEqual(self.repo.current_connection(10)["connection_id"], "connection-new")
            self.assertEqual(self.repo.db.execute("PRAGMA foreign_key_check").fetchall(), [])
            chats = self.repo.chats(10)
            self.assertEqual([(row["id"], row["title"]) for row in chats], [(stable_chat, "Updated name")])
            self.assertEqual(self.repo.chat(10, duplicate_chat)["topic_id"], 710)
            self.assertTrue(self.repo.chat(10, duplicate_chat)["muted"])
            self.assertTrue(self.repo.chat(10, duplicate_chat)["mark_read"])
            self.assertIsNone(self.repo.chat(20, duplicate_chat))
            self.assertIsNone(self.repo.message(20, copy))
            self.assertIsNotNone(self.repo.message(20, foreign))
            message = self.repo.message(10, copy)
            self.assertEqual(message["id"], first)
            self.assertEqual(message["body"], "Revised searchable")
            self.assertTrue(message["favorite"])
            self.assertEqual(len(message["versions"]), 2)
            self.assertEqual(self.repo.search(10, "searchable", chat_id=duplicate_chat)["items"][0]["id"], first)
            self.assertEqual(self.repo.gallery(10, chat_id=duplicate_chat)["items"][0]["id"], saved_media)
            self.assertEqual(self.repo.media(10, saved_media)["local_path"], "blobs/10/saved")
            self.assertEqual(self.repo.media(10, saved_media)["vault_message_id"], 77)
            self.assertEqual(
                self.repo.db.execute(
                    "SELECT state FROM archive_vault_copies WHERE media_id=?", (saved_media,)
                ).fetchone()[0],
                "live",
            )
            self.assertEqual(self.repo.events(10, chat_id=duplicate_chat)["counts"], {"deleted": 1, "edited": 1})
            self.assertIsNone(self.repo.message(10, removed_copy))
            summary = statistics_for(self.repo, 10, chat_id=duplicate_chat)
            self.assertEqual(summary["totals"]["messages"], 3)
            self.assertEqual(summary["totals"]["deleted"], 1)
            self.assertEqual(summary["totals"]["chats"], 1)
            self.assertEqual(
                self.repo.db.execute(
                    "SELECT json_extract(payload,'$.chat_id') FROM archive_tasks WHERE id=?", (export,)
                ).fetchone()[0],
                stable_chat,
            )
        self.assertIsNone(self.capture(3, connection="connection-new"))
        self.assertGreater(self.capture(4, connection="connection-new"), removed_copy)
