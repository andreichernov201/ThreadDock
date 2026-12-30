import asyncio
import hashlib
import hmac
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
from zipfile import ZipFile

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Message, Update
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from archive.auth import AuthenticationError, hash_pin, validate_init_data, verify_pin
from archive.config import ArchiveSettings
from archive.content import message_payload
from archive.exports import safe_csv, write_export
from archive.repository import ArchiveRepository
from archive.schema import LEGACY_MEDIA_TYPES, migrate
from archive.service import ArchiveService, LimitedWriter, quiet_delay
from archive.web import create_web_app
from core.errors import MediaError
from handlers.archive import archive_deleted, archive_edit, archive_message
from storage.database import Database
from tests.support import DatabaseFixture


def signed_data(token, user_id=10, at=None, **extra):
    values = {
        "auth_date": str(int(time.time() if at is None else at)),
        "user": json.dumps({"id": user_id, "first_name": "Test"}),
        **extra,
    }
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    check = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    values["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(values)


class ArchiveFixture(DatabaseFixture):
    def setUp(self):
        super().setUp()
        self.bot = SimpleNamespace(id=123456, send_message=AsyncMock(), download=AsyncMock())
        self.service = ArchiveService(self.settings, self.database, self.bot, ArchiveSettings())
        self.repo = self.service.repository
        for owner in (10, 20):
            self.repo.ensure_owner(owner)
            self.repo.update_owner(owner, {"enabled": True})
            self.repo.save_connection(f"connection-{owner}", owner, True, {"can_reply": True})

    def ingest(
        self, owner=10, telegram_id=1, body="Original text", at=None, changed=None, media=None, archived=False, **kwargs
    ):
        at = time.time() - 100 if at is None else at
        identifier = self.repo.ingest(
            owner_id=owner,
            connection_id=f"connection-{owner}",
            source_chat_id=30,
            title=kwargs.pop("title", "Test chat"),
            username="test",
            telegram_id=telegram_id,
            sent_at=at,
            changed_at=at if changed is None else changed,
            outgoing=kwargs.pop("outgoing", False),
            sender_id=kwargs.pop("sender_id", 30),
            media_group=None,
            payload={
                "body": body,
                "media": media or [],
                "protected": kwargs.pop("protected", False),
                "reply_to": kwargs.pop("reply_to", None),
                "ephemeral": kwargs.pop("ephemeral", False),
                "temporary_kind": kwargs.pop("temporary_kind", None),
            },
            **kwargs,
        )

        if archived:
            self.repo.delete_messages(owner, f"connection-{owner}", 30, [telegram_id], "Test chat")
        return identifier

    @staticmethod
    def photo(identifier="photo-1", **values):
        return {
            "file_id": identifier,
            "unique_id": identifier,
            "filename": "picture.jpg",
            "mime_type": "image/jpeg",
            "kind": "photo",
            "size": 4,
            **values,
        }


class ArchivePolicyTests(ArchiveFixture, unittest.TestCase):
    def test_global_author_optout_prevents_content_in_all_owners(self):
        first = self.ingest(owner=10)
        second = self.ingest(owner=20, media=[self.photo()])
        self.assertEqual(self.repo.set_author_optout(30, True), {10, 20})
        self.assertIsNone(self.repo.message(10, first))
        self.assertIsNone(self.repo.message(20, second))
        self.assertEqual(self.repo.db.execute("SELECT count(*) FROM archive_versions").fetchone()[0], 0)
        self.assertEqual(self.repo.db.execute("SELECT count(*) FROM archive_search").fetchone()[0], 0)
        self.assertEqual(self.repo.db.execute("SELECT count(*) FROM archive_media").fetchone()[0], 0)
        self.assertIsNone(self.ingest(owner=10, body="Must not be stored"))
        self.assertIsNone(self.ingest(owner=20, body="Must not be stored"))
        self.repo.set_author_optout(30, False)
        self.assertIsNotNone(self.ingest(owner=10, telegram_id=2))

    def test_feed_shows_changes_and_deletions_instead_of_normal_messages(self):
        at = time.time() - 100
        self.ingest(body="First", at=at)
        self.assertEqual(self.repo.events(10)["items"], [])
        self.ingest(body="Second", at=at, changed=at + 1)
        self.ingest(body="Third", at=at, changed=at + 2)
        events = self.repo.events(10)["items"]
        self.assertEqual([item["body"] for item in events], ["Third", "Second"])
        self.assertEqual({item["kind"] for item in events}, {"edited"})

    def test_protected_reply_has_its_own_event(self):
        identifier = self.ingest(media=[self.photo()], captured_from_reply=True, protected=True)
        events = self.repo.events(10)["items"]
        self.assertEqual([item["kind"] for item in events], ["protected_media"])
        self.assertTrue(events[0]["payload"]["from_reply"])
        self.assertEqual(self.repo.message(10, identifier)["kind"], "protected_media")

    def test_same_text_in_a_nested_reply_does_not_create_an_edit(self):
        at = int(time.time()) - 100
        identifier = self.ingest(at=at, body="Обычный ответ", reply_to=123)
        self.ingest(at=at, body="Обычный ответ", captured_from_reply=True)
        self.ingest(at=at, changed=at + 8, body="Обычный ответ", edited_update=True)
        self.assertEqual(self.repo.events(10)["items"], [])
        self.assertEqual(self.repo.message(10, identifier)["reply_to"], 123)

    def test_legacy_repair_keeps_original_and_real_edit(self):
        at = int(time.time()) - 100
        identifier = self.ingest(at=at, body="Обычный ответ", reply_to=123)
        message = self.repo.message(10, identifier)
        with self.repo.db:
            self.repo.db.execute("DELETE FROM state WHERE key='archive_visible_edits_v1'")
            self.repo._save_version(
                10,
                message["chat_id"],
                identifier,
                at,
                message["body"],
                json.dumps({"body": message["body"], "media": [], "reply_to": None}),
                "legacy",
                True,
            )
        self.ingest(at=at, changed=at + 2, body="Настоящая правка")
        self.assertEqual(self.repo.repair_legacy_edits(), 1)
        self.assertEqual(self.repo.repair_legacy_edits(), 0)
        changes = [v for v in self.repo.message(10, identifier)["versions"] if v["edited"]]
        self.assertEqual([v["body"] for v in changes], ["Настоящая правка"])
        self.assertEqual([e["body"] for e in self.repo.events(10)["items"]], ["Настоящая правка"])

    def test_late_original_and_same_second_edits_keep_real_history(self):
        at = int(time.time()) - 100
        identifier = self.ingest(at=at, body="Стало", edited_update=True, update_id=2)
        self.ingest(at=at, body="Было", edited_update=False, update_id=1)
        self.ingest(at=at, body="Было", edited_update=True, update_id=3)
        self.ingest(at=at, body="Стало", edited_update=True, update_id=2)
        message = self.repo.message(10, identifier)
        self.assertEqual(
            [(v["body"], v["edited"]) for v in message["versions"]],
            [
                ("Было", False),
                ("Стало", True),
                ("Было", True),
            ],
        )
        self.assertEqual(message["body"], "Было")

    def test_late_original_can_disprove_a_first_seen_edit(self):
        at = int(time.time()) - 100
        identifier = self.ingest(at=at, changed=at + 1, body="Same text")
        self.ingest(at=at, body="Same text")
        self.assertEqual(self.repo.events(10)["items"], [])
        self.assertIsNone(self.repo.message(10, identifier)["edited_at"])

    def test_late_snapshot_recovers_deletion_and_chat_preview(self):
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat", "test")
        self.ingest(telegram_id=1, body="Удалённое", media=[self.photo()])
        self.ingest(telegram_id=2, body="Снимок без события")
        self.assertEqual(
            [(e["kind"], e["body"]) for e in self.repo.events(10)["items"]],
            [
                ("deleted", "Удалённое"),
            ],
        )
        self.assertEqual(self.repo.chats(10)[0]["preview"], "Удалённое")

    def test_archive_search_respects_event_scope_and_filter(self):
        self.ingest(body="ordinary word")
        self.ingest(telegram_id=2, body="deleted word")
        self.repo.delete_messages(10, "connection-10", 30, [2], "Test chat")
        result = self.repo.search(10, "word", events_only=True)
        self.assertEqual([item["body"] for item in result["items"]], ["deleted word"])
        self.assertEqual(self.repo.search(10, "word", events_only=True, mode="edited")["items"], [])


class EventMediaPolicyTests(ArchiveFixture, unittest.TestCase):
    def test_live_photos_migrate_defaults_and_requeue_only_for_enabled_owners(self):
        self.repo.update_owner(10, {"media_types": list(LEGACY_MEDIA_TYPES)})
        self.repo.update_owner(20, {"media_types": ["photo"]})
        identifier = self.ingest(media=[self.photo("motion", kind="live_photo")], archived=True)
        self.assertEqual(self.repo.message(10, identifier)["media"], [])
        with self.repo.db:
            self.repo.db.execute("DELETE FROM state WHERE key='archive_media_flags_v1'")
        migrate(self.repo.db)
        migrate(self.repo.db)
        self.assertIn("live_photo", self.repo.owner(10)["media_types"])
        self.assertEqual(self.repo.owner(20)["media_types"], ["photo"])
        self.assertIn("live_photo", self.repo.ensure_owner(30)["media_types"])
        self.repo.stage_untriggered_media()
        self.assertEqual(self.repo.message(10, identifier)["media"][0]["status"], "pending")
        self.assertEqual(self.repo.claim()["kind"], "media")

    def test_legacy_migration_keeps_explicit_protection_separate_from_disappearance(self):
        saved = self.ingest(ephemeral=True, media=[self.photo("ephemeral")])
        protected = self.ingest(telegram_id=2, ephemeral=True, protected=True, media=[self.photo("both")])
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_media SET protected=1,status='protected'")
            self.repo.db.execute("ALTER TABLE archive_media DROP COLUMN ephemeral")
            self.repo.db.execute("DELETE FROM state WHERE key='archive_media_flags_v1'")
        migrate(self.repo.db)
        first = self.repo.message(10, saved)["media"][0]
        second = self.repo.message(10, protected)["media"][0]
        self.assertEqual((first["ephemeral"], first["protected"], first["status"]), (1, 0, "remote"))
        self.assertEqual((second["ephemeral"], second["protected"], second["status"]), (1, 1, "protected"))

    def test_ordinary_replied_media_has_no_archive_task(self):
        identifier = self.ingest(media=[self.photo()], captured_from_reply=True)
        self.assertEqual(self.repo.message(10, identifier)["media"], [])
        self.assertEqual(self.repo.gallery(10)["items"], [])
        self.assertEqual(self.repo.events(10)["items"], [])
        self.assertIsNone(self.repo.claim())

    def test_deletion_promotes_a_file_only_once(self):
        identifier = self.ingest(media=[self.photo()])
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        self.assertTrue(self.repo.retained(10, identifier))
        self.assertEqual(len(self.repo.gallery(10)["items"]), 1)
        self.assertEqual(self.repo.db.execute("SELECT count(*) FROM archive_tasks WHERE kind='media'").fetchone()[0], 1)

    def test_edit_retains_original_and_replacement(self):
        at = time.time() - 100
        identifier = self.ingest(at=at, media=[self.photo("original")])
        self.ingest(at=at, changed=at + 1, media=[self.photo("replacement")])
        self.assertEqual(len(self.repo.message(10, identifier)["media"]), 2)

    def test_keyword_does_not_copy_ordinary_media(self):
        self.repo.update_owner(10, {"keywords": ["meeting"]})
        identifier = self.ingest(body="meeting", media=[self.photo()])
        self.assertEqual(self.repo.message(10, identifier)["media"], [])
        self.assertEqual(self.repo.db.execute("SELECT count(*) FROM archive_tasks WHERE kind='media'").fetchone()[0], 0)

    def test_legacy_copy_is_retired_while_deleted_file_remains(self):
        identifier = self.ingest(media=[self.photo()])
        self.ingest(telegram_id=2, media=[self.photo("deleted")], archived=True)
        with self.repo.db:
            self.repo.db.execute(
                "UPDATE archive_media SET status='ready',local_path='blobs/10/old' WHERE message_id=?", (identifier,)
            )
        self.assertEqual(self.repo.stage_untriggered_media(), ["blobs/10/old"])
        self.assertEqual(len(self.repo.gallery(10)["items"]), 1)

    def test_old_reply_media_event_does_not_keep_an_ordinary_file(self):
        identifier = self.ingest(media=[self.photo()])
        message = self.repo.message(10, identifier)
        with self.repo.db:
            version = self.repo.db.execute(
                "SELECT id FROM archive_versions WHERE message_id=?", (identifier,)
            ).fetchone()[0]
            self.repo._event(10, message["chat_id"], identifier, "reply_media", time.time(), "legacy", version=version)
            self.repo._activate_media(10, identifier, self.repo.owner(10)["media_types"])
        self.repo.stage_untriggered_media()
        self.assertEqual(self.repo.gallery(10)["items"], [])
        self.assertEqual(self.repo.events(10)["items"], [])

    def test_retired_copy_task_does_not_block_a_later_real_deletion(self):
        identifier = self.ingest(media=[self.photo()])
        media_id = self.repo.db.execute("SELECT id FROM archive_media WHERE message_id=?", (identifier,)).fetchone()[0]
        task_id = self.repo.enqueue(10, "media", {"media_id": media_id}, dedupe=f"media:{media_id}")
        self.repo.task_status(task_id, "done")
        self.repo.stage_untriggered_media()
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        task = self.repo.claim()
        self.assertEqual(task["kind"], "media")
        self.assertNotEqual(task["id"], task_id)

    def test_retired_download_is_enqueued_again_after_later_deletion(self):
        identifier = self.ingest(media=[self.photo()])
        with self.repo.db:
            media_id = self.repo.db.execute(
                "SELECT id FROM archive_media WHERE message_id=?", (identifier,)
            ).fetchone()[0]
            self.repo.db.execute("UPDATE archive_media SET status='ready' WHERE id=?", (media_id,))
            self.repo._enqueue(10, "media", {"media_id": media_id}, f"media:{media_id}")
        self.repo.stage_untriggered_media()
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        self.assertEqual(
            self.repo.db.execute(
                "SELECT count(*) FROM archive_tasks WHERE kind='media' AND status='pending'"
            ).fetchone()[0],
            1,
        )

    def test_first_seen_edit_is_retained(self):
        at = time.time() - 100
        identifier = self.ingest(at=at, changed=at + 1, media=[self.photo()])
        self.assertTrue(self.repo.retained(10, identifier))

    def test_ordinary_snapshots_are_absent_from_message_listing(self):
        identifier = self.ingest(media=[self.photo()])
        chat_id = self.repo.message(10, identifier)["chat_id"]
        self.assertEqual(self.repo.messages(10, chat_id)["items"], [])


class AuthTests(unittest.TestCase):
    token = "12345:token"

    def test_hmac_includes_signature_and_unicode(self):
        raw = signed_data(self.token, signature="opaque-signature")
        self.assertEqual(validate_init_data(raw, self.token)["id"], 10)
        with self.assertRaises(AuthenticationError):
            validate_init_data(raw, self.token + "wrong")

    def test_expired_future_duplicate_and_invalid_user(self):
        for raw in (
            signed_data(self.token, at=1),
            signed_data(self.token, at=time.time() + 60),
            signed_data(self.token) + "&auth_date=1",
            signed_data(self.token, user_id=True),
        ):
            with self.subTest(raw=raw), self.assertRaises(AuthenticationError):
                validate_init_data(raw, self.token)

    def test_pin_hash_is_salted_and_compared(self):
        hashed, salt = hash_pin("123456")
        self.assertTrue(verify_pin("123456", hashed, salt))
        self.assertFalse(verify_pin("654321", hashed, salt))
        self.assertFalse(verify_pin(None, hashed, salt))
        self.assertNotEqual(hashed, hash_pin("123456")[0])


class RepositoryTests(ArchiveFixture, unittest.TestCase):
    def test_owner_isolation_and_historical_search(self):
        now = time.time() - 100
        identifier = self.ingest(at=now, body="secret pineapple")
        self.ingest(at=now, changed=now + 20, body="different text")
        foreign = self.ingest(owner=20, body="foreign pineapple")
        self.assertIsNone(self.repo.message(20, identifier))
        self.assertEqual([x["id"] for x in self.repo.search(10, "pineapple")["items"]], [identifier])
        self.assertEqual(len(self.repo.message(10, identifier)["versions"]), 2)
        self.assertIsNone(self.repo.task(20, self.repo.enqueue(10, "export", {})))
        with self.assertRaises(LookupError):
            self.repo.favorite(20, identifier, True)
        with self.assertRaises(LookupError):
            self.repo.purge_message(20, identifier)
        self.assertIsNotNone(self.repo.message(20, foreign))

    def test_repeated_and_out_of_order_versions(self):
        at = time.time() - 100
        identifier = self.ingest(at=at, changed=at + 20, body="Latest")
        self.ingest(at=at, changed=at + 10, body="Older")
        self.ingest(at=at, changed=at + 20, body="Latest")
        message = self.repo.message(10, identifier)
        self.assertEqual(message["body"], "Latest")
        self.assertEqual(len(message["versions"]), 2)

    def test_standard_queue_prefers_an_idle_owner_and_urgent_has_its_own_lane(self):
        for _ in range(50):
            self.repo.enqueue(10, "export", {})
        other = self.repo.enqueue(20, "export", {})
        self.repo.claim(lane="standard")
        self.assertEqual(self.repo.claim(lane="standard", busy_owners={10})["id"], other)
        self.ingest(media=[self.photo()], ephemeral=True)
        urgent = self.repo.claim(lane="urgent")
        self.assertEqual((urgent["owner_id"], urgent["kind"]), (10, "media"))

    def test_rotated_file_id_does_not_create_edit(self):
        at = time.time() - 100
        identifier = self.ingest(at=at, media=[self.photo()])
        self.ingest(at=at, changed=at + 10, media=[self.photo(file_id="rotated")])
        self.assertEqual(len(self.repo.message(10, identifier)["versions"]), 1)

    def test_deletion_tombstone_and_idempotency(self):
        identifier = self.ingest()
        self.assertEqual(self.repo.delete_messages(10, "connection-10", 30, [1, 2, 2], "Test chat"), 2)
        self.assertEqual(self.repo.delete_messages(10, "connection-10", 30, [1, 2], "Test chat"), 0)
        self.assertIsNotNone(self.repo.message(10, identifier)["deleted_at"])
        kinds = {x["kind"] for x in self.repo.events(10, kind="deleted")["items"]}
        self.assertEqual(kinds, {"deleted", "unknown_deleted"})

    def test_album_pagination_never_loses_equal_timestamps(self):
        self.ingest(media=[self.photo(str(index)) for index in range(5)], archived=True)
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_media SET created_at=100")
        found, cursor = [], 0
        while True:
            page = self.repo.gallery(10, limit=2, cursor=cursor)
            found.extend(x["id"] for x in page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(len(set(found)), 5)
        self.assertEqual(self.repo.gallery(20)["items"], [])

    def test_purge_cascades_search_sessions_media_and_tasks(self):
        self.ingest(body="findme", media=[self.photo()])
        self.ingest(owner=20, body="findme")
        token, _ = self.repo.create_session(10, 3600)
        self.repo.purge_owner(10)
        self.assertIsNone(self.repo.session(token))
        self.assertFalse(self.repo.owner(10)["enabled"])
        self.assertEqual(self.repo.search(10, "findme")["items"], [])
        self.assertEqual(len(self.repo.search(20, "findme", events_only=False)["items"]), 1)
        self.assertEqual(self.repo.db.execute("SELECT count(*) FROM archive_tasks WHERE owner_id=10").fetchone()[0], 0)

    def test_paused_and_excluded_are_not_ingested(self):
        self.repo.update_owner(10, {"paused": True})
        self.assertIsNone(self.ingest())
        self.repo.update_owner(10, {"paused": False})
        identifier = self.ingest()
        chat = self.repo.message(10, identifier)["chat_id"]
        self.repo.update_chat(10, chat, {"excluded": True})
        self.assertIsNone(self.ingest(telegram_id=2))
        self.assertEqual(self.repo.delete_messages(10, "connection-10", 30, [3], "Test chat"), 0)

    def test_retention_keeps_favorites(self):
        old = self.ingest(telegram_id=1, at=time.time() - 40 * 86400)
        favorite = self.ingest(telegram_id=2, at=time.time() - 40 * 86400)
        self.repo.favorite(10, favorite, True)
        self.repo.update_owner(10, {"retention_days": 30})
        self.service.maintain()
        self.assertIsNone(self.repo.message(10, old))
        self.assertIsNotNone(self.repo.message(10, favorite))

    def test_recovery_preserves_unknown_send_outcome(self):
        first = self.repo.enqueue(10, "export", {})
        second = self.repo.enqueue(20, "export", {})
        self.repo.task_status(first, "sending")
        self.repo.task_status(second, "running")
        self.repo.recover()
        self.assertEqual(self.repo.task(10, first)["status"], "uncertain")
        self.assertEqual(self.repo.task(20, second)["status"], "pending")
        self.assertEqual(self.repo.db.execute("PRAGMA user_version").fetchone()[0], 2)
        ArchiveRepository(self.database)
        self.assertEqual(self.repo.db.execute("PRAGMA user_version").fetchone()[0], 2)


class WebTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def test_uncertain_send_can_only_be_replaced_by_explicit_confirmation(self):
        identifier = self.ingest(media=[self.photo()], archived=True)
        media = self.repo.message(10, identifier)["media"][0]["id"]
        route = f"/api/media/{media}/send"
        response = await self.request("POST", route, {})
        original = json.loads(response.body)["task_id"]
        self.repo.task_status(original, "sending")
        self.repo.recover()
        with self.repo.db:
            self.repo.db.execute(
                "UPDATE archive_tasks SET updated_at=? WHERE id=?", (time.time() - 8 * 86400, original)
            )
        self.service.maintain()
        self.assertEqual(self.repo.task(10, original)["status"], "uncertain")
        created = self.repo.task(10, original)["created_at"]
        self.assertEqual(json.loads((await self.request("POST", route, {})).body)["task_id"], original)
        self.assertEqual(
            (
                await self.request(
                    "POST",
                    route + "/confirm",
                    {"task_id": original, "created_at": created, "checked_chat": False},
                )
            ).status,
            400,
        )
        other = self.ingest(telegram_id=2, media=[self.photo("other")], archived=True)
        other_media = self.repo.message(10, other)["media"][0]["id"]
        proof = {"task_id": original, "created_at": created, "checked_chat": True}
        self.assertEqual(
            (await self.request("POST", route + "/confirm", proof | {"created_at": created + 1})).status,
            404,
        )
        self.assertEqual((await self.request("POST", f"/api/media/{other_media}/send/confirm", proof)).status, 404)
        results = await asyncio.gather(*[self.request("POST", route + "/confirm", proof) for _ in range(10)])
        self.assertEqual({response.status for response in results}, {202})
        replacements = {json.loads(response.body)["task_id"] for response in results}
        self.assertEqual(len(replacements), 1)
        replacement = replacements.pop()
        self.assertNotEqual(replacement, original)
        self.assertEqual(self.repo.task(10, original)["status"], "superseded")
        self.assertEqual(self.repo.task(10, replacement)["status"], "pending")
        self.assertEqual(json.loads((await self.request("POST", route, {})).body)["task_id"], replacement)
        self.assertEqual(
            self.repo.db.execute("SELECT count(*) FROM archive_tasks WHERE kind='send_media'").fetchone()[0], 2
        )

    async def test_attachment_flags_do_not_block_owner_send_requests(self):
        identifier = self.ingest(media=[self.photo("ephemeral")], ephemeral=True)
        protected = self.ingest(telegram_id=2, media=[self.photo("both")], ephemeral=True, protected=True)
        for message in (identifier, protected):
            media = self.repo.message(10, message)["media"][0]["id"]
            response = await self.request("POST", f"/api/media/{media}/send", {})
            self.assertEqual(response.status, 202)
            task = self.repo.task(10, json.loads(response.body)["task_id"])
            self.assertEqual(task["status"], "pending")

    async def test_clear_history_and_statistics_reset_are_independent(self):
        cleared = self.ingest(media=[self.photo("cleared")], archived=True)
        foreign = self.ingest(owner=20, archived=True)
        self.assertEqual((await self.request("POST", "/api/history/delete", {"confirmation": "wrong"})).status, 400)
        self.assertEqual(
            (await self.request("POST", "/api/history/delete", {"confirmation": "clear_history"})).status, 200
        )
        self.assertIsNone(self.repo.message(10, cleared))
        self.assertIsNotNone(self.repo.message(20, foreign))
        preserved = self.ingest(telegram_id=2, media=[self.photo("saved")], archived=True)
        before = json.loads((await self.request("GET", "/api/stats")).body)
        self.assertEqual(before["totals"]["messages"], 2)
        self.assertEqual(
            (await self.request("POST", "/api/stats/delete", {"confirmation": "reset_statistics"})).status, 200
        )
        self.assertEqual(json.loads((await self.request("GET", "/api/stats")).body)["totals"]["messages"], 0)
        self.assertIsNotNone(self.repo.message(10, preserved))

    async def test_keyword_only_record_has_no_detail_search_result_or_preview(self):
        self.repo.update_owner(10, {"keywords": ["keyword"]})
        identifier = self.ingest(body="keyword ordinary snapshot")
        self.assertEqual((await self.request("GET", f"/api/messages/{identifier}")).status, 404)
        for route in ("/api/events", "/api/search?q=keyword", "/api/chats"):
            response = await self.request("GET", route)
            self.assertNotIn("ordinary snapshot", response.text)

    async def test_multiple_clicks_reuse_archive_media_tasks(self):
        identifier = self.ingest(media=[self.photo()], archived=True)
        media = self.repo.message(10, identifier)["media"][0]["id"]
        for action in ("retry", "send"):
            results = await asyncio.gather(
                *[self.request("POST", f"/api/media/{media}/{action}", {}) for _ in range(10)]
            )
            self.assertEqual({response.status for response in results}, {202})
            self.assertEqual(len({json.loads(response.body)["task_id"] for response in results}), 1)

    async def test_owner_cannot_read_or_mutate_foreign_resources(self):
        own = self.ingest(body="OWN", archived=True)
        foreign = self.ingest(owner=20, body="FOREIGNSECRET", media=[self.photo()], archived=True)
        chat = self.repo.message(20, foreign)["chat_id"]
        media = self.repo.message(20, foreign)["media"][0]["id"]
        task = self.repo.enqueue(20, "export", {})
        for route in (
            f"/api/messages/{foreign}",
            f"/api/tasks/{task}",
            f"/api/media/{media}/file",
            f"/api/stats?chat={chat}",
        ):
            self.assertEqual((await self.request("GET", route)).status, 404, route)
        for route, body in (
            (f"/api/media/{media}/send", {}),
            (f"/api/media/{media}/retry", {}),
            (f"/api/messages/{foreign}/favorite", {"value": True}),
            ("/api/export", {"format": "json", "chat_id": chat}),
            (f"/api/chats/{chat}/reply", {}),
        ):
            # Multipart reply validation may reject before resolving its chat.
            response = await self.request("POST", route, body)
            self.assertIn(response.status, {400, 404}, route)
        for route in (f"/api/events?chat={chat}", f"/api/gallery?chat={chat}", "/api/search?q=FOREIGNSECRET"):
            response = await self.request("GET", route)
            self.assertNotIn("FOREIGNSECRET", response.text)
            self.assertEqual(json.loads(response.body)["items"], [])
        response = await self.request("GET", "/api/stats?owner_id=20")
        self.assertEqual(json.loads(response.body)["totals"]["messages"], 1)
        self.assertIsNotNone(self.repo.message(10, own))
        self.assertFalse(self.repo.message(20, foreign)["favorite"])

    def setUp(self):
        super().setUp()
        self.app = create_web_app(self.service)
        self.app.freeze()
        self.token, self.csrf = self.repo.create_session(10, 3600)

    async def request(self, method, path, body=None, *, token=None, csrf=True, origin=None):
        headers = {"Authorization": "Bearer " + (token or self.token)}
        if csrf:
            headers["X-CSRF-Token"] = self.csrf if csrf is True else csrf
        if body is not None:
            headers["Content-Type"] = "application/json"
        if origin:
            headers["Origin"] = origin
        request = make_mocked_request(method, path, headers=headers, app=self.app)
        request._read_bytes = json.dumps(body or {}).encode()
        match = await self.app.router.resolve(request)
        request._match_info = match
        match.add_app(self.app)
        return await self.app.middlewares[0](request, match.handler)

    async def test_signed_auth_and_consent(self):
        response = await self.request("POST", "/api/auth", {"init_data": signed_data(self.settings.token, user_id=40)})
        self.assertEqual(response.status, 200)
        self.assertFalse(self.repo.owner(40)["enabled"])
        self.repo.update_owner(10, {"enabled": False})
        self.repo.update_owner(20, {"enabled": False})
        response = await self.request("PATCH", "/api/settings", {"enabled": True})
        self.assertEqual(response.status, 400)
        response = await self.request("PATCH", "/api/settings", {"enabled": True, "consent": "archive-permitted-chats"})
        self.assertEqual(response.status, 200)
        self.assertTrue(json.loads(response.body)["enabled"])
        self.assertFalse(self.repo.owner(20)["enabled"])
        self.assertFalse(self.repo.owner(40)["enabled"])

    async def test_localized_api_errors_have_stable_keys_and_hide_details(self):
        self.repo.update_owner(10, {"language": "en", "enabled": False})
        response = await self.request("PATCH", "/api/settings", {"enabled": True})
        expected = json.loads(response.body)
        self.assertEqual(response.status, 400)
        self.assertEqual(expected["code"], "invalid_request")
        self.assertEqual(expected["message_key"], "consent_required")
        self.assertIn("Confirm", expected["error"])
        token, _ = self.repo.create_session(20, 3600)
        foreign = await self.request("GET", "/api/stats?days=invalid", token=token)
        data = json.loads(foreign.body)
        self.assertEqual(data["message_key"], "invalid_query")
        self.assertNotEqual(data["error"], expected["error"])
        unauthorized = await self.request("GET", "/api/session", token="not-a-session")
        self.assertEqual(json.loads(unauthorized.body)["message_key"], "401")

    async def test_csrf_origin_and_foreign_object_denied(self):
        foreign = self.ingest(owner=20, media=[self.photo()], archived=True)
        media = self.repo.message(20, foreign)["media"][0]["id"]
        for path in (f"/api/messages/{foreign}", f"/api/media/{media}/file"):
            self.assertEqual((await self.request("GET", path)).status, 404)
        self.assertEqual(
            (await self.request("POST", f"/api/messages/{foreign}/favorite", {"value": True}, csrf=False)).status, 403
        )
        self.assertEqual((await self.request("GET", "/api/chats", origin="https://evil.test")).status, 403)
        self.assertEqual((await self.request("GET", "/api/chats", token="invalid")).status, 401)

    async def test_legacy_archive_links_resolve_only_for_the_owner(self):
        message = self.ingest(archived=True)
        chat = self.repo.message(10, message)["chat_id"]
        with self.repo.db:
            self.repo.db.execute("INSERT INTO archive_chat_aliases VALUES (100,10,?)", (chat,))
            self.repo.db.execute("INSERT INTO archive_message_aliases VALUES (200,10,?)", (message,))
        self.assertEqual(json.loads((await self.request("GET", "/api/chats?chat=100")).text)["selected_chat"], chat)
        self.assertEqual(json.loads((await self.request("GET", "/api/messages/200")).text)["id"], message)
        other_token, _ = self.repo.create_session(20, 3600)
        self.assertEqual((await self.request("GET", "/api/chats/100/messages", token=other_token)).status, 404)
        self.assertEqual((await self.request("GET", "/api/messages/200", token=other_token)).status, 404)

    async def test_pin_gate_and_failure_counter_shared_by_sessions(self):
        hashed, salt = hash_pin("123456")
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_owners SET pin_hash=?,pin_salt=? WHERE owner_id=10", (hashed, salt))
        self.token, self.csrf = self.repo.create_session(10, 3600)
        self.assertEqual((await self.request("GET", "/api/chats")).status, 423)
        response = await self.request("GET", "/api/session")
        self.assertNotIn("owner", json.loads(response.body))
        for _ in range(5):
            response = await self.request("POST", "/api/unlock", {"pin": "invalid"})
            self.assertEqual(response.status, 403)
        self.token, self.csrf = self.repo.create_session(10, 3600)
        response = await self.request("POST", "/api/unlock", {"pin": "123456"})
        self.assertEqual(response.status, 429)

    async def test_concurrent_pin_checks_charge_once_across_sessions_and_routes(self):
        other, csrf = self.repo.create_session(10, 3600)
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_owners SET pin_hash='test' WHERE owner_id=10")
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_check(*args):
            self.assertFalse(self.repo.db.in_transaction)
            entered.set()
            await release.wait()
            return False

        with patch("archive.web.asyncio.to_thread", side_effect=slow_check) as verify:
            first = asyncio.create_task(self.request("POST", "/api/unlock", {}))
            await asyncio.wait_for(entered.wait(), 2)
            foreign, foreign_csrf = self.repo.create_session(20, 3600)
            independent = await asyncio.wait_for(
                self.request("POST", "/api/unlock", {}, token=foreign, csrf=foreign_csrf), 2
            )
            self.assertEqual(independent.status, 200)
            pending = [
                asyncio.create_task(self.request("POST", "/api/pin", {}, token=other, csrf=csrf)) for _ in range(9)
            ]
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.gather(first, *pending)
            self.assertCountEqual([result.status for result in results], [403] * 5 + [429] * 5)
            self.assertEqual(verify.await_count, 5)
            self.assertEqual((await self.request("POST", "/api/unlock-biometric", {})).status, 429)
            self.assertEqual(json.loads(results[1].body)["message_key"], "pin_incorrect")

    async def test_cancelled_check_survives_restart_and_success_clears_limit(self):
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_owners SET pin_hash='test' WHERE owner_id=10")
        for _ in range(4):
            response = await self.request("POST", "/api/unlock-biometric", {})
            self.assertEqual(json.loads(response.body)["message_key"], "biometric_invalid")
        entered = asyncio.Event()

        async def suspended(*args):
            entered.set()
            await asyncio.Event().wait()

        with patch("archive.web.asyncio.to_thread", side_effect=suspended):
            attempt = asyncio.create_task(self.request("POST", "/api/unlock", {}))
            await asyncio.wait_for(entered.wait(), 2)
            attempt.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await attempt
        self.database.close()
        self.database = Database(self.root / "test.sqlite3", self.root)
        self.addCleanup(self.database.close)
        self.service = ArchiveService(self.settings, self.database, self.bot, ArchiveSettings())
        self.repo = self.service.repository
        self.app = create_web_app(self.service)
        self.app.freeze()
        self.assertEqual((await self.request("POST", "/api/unlock", {})).status, 429)
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_unlock_limits SET blocked_until=0 WHERE owner_id=10")
        for _ in range(4):
            self.assertEqual((await self.request("POST", "/api/unlock-biometric", {})).status, 403)
        with patch("archive.web.verify_pin", return_value=True):
            self.assertEqual((await self.request("POST", "/api/unlock", {})).status, 200)
        self.assertIsNone(self.repo.db.execute("SELECT 1 FROM archive_unlock_limits WHERE owner_id=10").fetchone())

    async def test_logout_during_pin_hash_rejects_stale_update(self):
        async def revoke(*args):
            self.assertEqual((await self.request("POST", "/api/logout")).status, 200)
            return "test", "salt"

        with patch("archive.web.asyncio.to_thread", side_effect=revoke):
            response = await self.request("POST", "/api/pin", {"new_pin": "123456"})
        self.assertEqual(response.status, 401)
        self.assertIsNone(self.repo.owner(10)["pin_hash"])

    async def test_unlock_lock_and_biometric_credential(self):
        hashed, salt = hash_pin("123456")
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_owners SET pin_hash=?,pin_salt=? WHERE owner_id=10", (hashed, salt))
        self.token, self.csrf = self.repo.create_session(10, 3600)
        response = await self.request("POST", "/api/unlock", {"pin": "123456"})
        self.assertEqual(response.status, 200)
        response = await self.request("POST", "/api/biometric", {"device_id": "test-device"})
        credential = json.loads(response.body)["token"]
        await self.request("POST", "/api/lock")
        response = await self.request(
            "POST", "/api/unlock-biometric", {"device_id": "test-device", "token": credential}
        )
        self.assertEqual(response.status, 200)
        self.assertEqual((await self.request("GET", "/api/chats")).status, 200)
        response = await self.request("GET", "/api/session")
        self.assertNotIn("pin_hash", json.loads(response.body)["owner"])

    async def test_delete_requires_confirmation_and_removes_local_file(self):
        identifier = self.ingest(media=[self.photo()], archived=True)
        media = self.repo.message(10, identifier)["media"][0]["id"]
        path = self.service.blobs / "10" / media
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"jpeg")
        with self.repo.db:
            self.repo.db.execute(
                "UPDATE archive_media SET local_path=?,status='ready' WHERE id=?",
                (path.relative_to(self.service.root).as_posix(), media),
            )
        route = f"/api/messages/{identifier}/delete"
        self.assertEqual((await self.request("POST", route, {})).status, 400)
        self.assertEqual((await self.request("POST", route, {"confirmation": "delete_message"})).status, 200)
        self.assertFalse(path.exists())
        self.assertIsNone(self.repo.message(10, identifier))

    async def test_event_deletion_removes_record_and_media_for_one_owner(self):
        at = time.time() - 200
        video = self.photo("video", kind="video", filename="fixture.mp4", mime_type="video/mp4")
        identifier = self.ingest(at=at, body="unique fixture", media=[video])
        self.ingest(at=at, changed=at + 1, body="edited fixture", media=[video], archived=True)
        other = self.ingest(telegram_id=2, archived=True)
        foreign = self.ingest(owner=20, body="foreign fixture", media=[video], archived=True)
        self.repo.favorite(10, identifier, True)
        event = next(item for item in self.repo.events(10)["items"] if item["message_id"] == identifier)
        foreign_event = self.repo.events(20)["items"][0]
        media = self.repo.message(10, identifier)["media"][0]["id"]
        foreign_media = self.repo.message(20, foreign)["media"][0]["id"]
        paths = []
        for owner, media_id in ((10, media), (20, foreign_media)):
            path = self.service.blobs / str(owner) / media_id
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"fixture-video")
            paths.append(path)
            with self.repo.db:
                self.repo.db.execute(
                    "UPDATE archive_media SET local_path=?,status='ready' WHERE id=?",
                    (path.relative_to(self.service.root).as_posix(), media_id),
                )
                self.repo.db.execute(
                    "INSERT INTO archive_vault_copies(owner_id,media_id,chat_id,telegram_id) VALUES (?,?,?,?)",
                    (owner, media_id, -owner, 1),
                )
        route = f"/api/events/{event['id']}/delete"
        confirmation = {"confirmation": "delete_event"}
        self.assertEqual((await self.request("POST", route, {"confirmation": "delete_message"})).status, 400)
        self.assertEqual((await self.request("POST", route, {})).status, 400)
        self.assertEqual((await self.request("POST", route, confirmation, csrf=False)).status, 403)
        self.assertEqual(
            (await self.request("POST", f"/api/events/{foreign_event['id']}/delete", confirmation)).status, 404
        )
        ArchiveRepository(self.database)  # Existing records remain valid after initialization.
        self.assertEqual((await self.request("POST", route, confirmation)).status, 200)
        self.assertEqual((await self.request("POST", route, confirmation)).status, 404)
        self.assertIsNone(self.repo.message(10, identifier))
        self.assertIsNotNone(self.repo.message(10, other))
        self.assertIsNotNone(self.repo.message(20, foreign))
        self.assertEqual(self.repo.gallery(10)["items"], [])
        self.assertEqual([item["id"] for item in self.repo.gallery(20)["items"]], [foreign_media])
        self.assertEqual(self.repo.events(10, kind="favorites")["items"], [])
        self.assertEqual(self.repo.search(10, "unique fixture")["items"], [])
        self.assertTrue(all(item["message_id"] != identifier for item in self.repo.events(10)["items"]))
        self.assertEqual((await self.request("GET", f"/api/media/{media}/file")).status, 404)
        self.assertFalse(paths[0].exists())
        self.assertTrue(paths[1].exists())
        self.assertEqual(self.repo.deletion_status(10)["vault_pending"], 1)
        self.assertEqual(self.repo.deletion_status(20)["vault_pending"], 0)
        self.assertIsNone(self.ingest(at=at, body="unique fixture", media=[video]))

    async def test_delete_standalone_event_keeps_chat_and_other_records(self):
        identifier = self.ingest(archived=True)
        chat = self.repo.message(10, identifier)["chat_id"]
        with self.repo.db:
            event = self.repo._event(10, chat, None, "profile", time.time(), "fixture-profile")
        route = f"/api/events/{event}/delete"
        self.assertEqual((await self.request("POST", route, {"confirmation": "delete_event"})).status, 200)
        self.assertEqual(self.repo.events(10, kind="profile")["items"], [])
        self.assertIsNotNone(self.repo.message(10, identifier))
        self.assertIsNotNone(self.repo.chat(10, chat))

    async def test_delete_actions_require_route_specific_confirmation(self):
        record = self.ingest(media=[self.photo()], archived=True)
        other = self.ingest(owner=20, archived=True)
        chat = self.repo.message(10, record)["chat_id"]
        other_chat = self.repo.message(20, other)["chat_id"]
        routes = {
            f"/api/messages/{record}/delete": "delete_message",
            f"/api/chats/{chat}/delete": "delete_chat_history",
            "/api/history/delete": "clear_history",
            "/api/stats/delete": "reset_statistics",
            "/api/delete-me": "delete_archive",
        }
        for route, action in routes.items():
            for payload in ({}, {"confirmation": True}, {"confirmation": action + "_wrong"}):
                self.assertEqual((await self.request("POST", route, payload)).status, 400)
            self.assertEqual((await self.request("POST", route, {"confirmation": action}, csrf=False)).status, 403)
        for route, action in (
            (f"/api/messages/{other}/delete", "delete_message"),
            (f"/api/chats/{other_chat}/delete", "delete_chat_history"),
        ):
            self.assertEqual((await self.request("POST", route, {"confirmation": action})).status, 404)
        for invalid in ({"days": True}, {"days": 7}, {"exclude": "true"}):
            self.assertEqual(
                (
                    await self.request(
                        "POST", f"/api/chats/{chat}/delete", {"confirmation": "delete_chat_history", **invalid}
                    )
                ).status,
                400,
            )
        self.assertIsNotNone(self.repo.message(10, record))
        self.assertIsNotNone(self.repo.message(20, other))
        self.assertEqual(
            (
                await self.request(
                    "POST",
                    f"/api/chats/{chat}/delete",
                    {"confirmation": "delete_chat_history", "days": 3, "exclude": True},
                )
            ).status,
            200,
        )
        self.assertTrue(self.repo.chat(10, chat)["excluded"])
        self.assertIsNone(self.repo.message(10, record))
        self.assertEqual((await self.request("POST", "/api/delete-me", {"confirmation": "delete_archive"})).status, 200)
        self.assertEqual((await self.request("GET", "/api/session")).status, 401)
        self.assertIsNotNone(self.repo.message(20, other))

    async def test_timezone_settings_and_calendar_filter_are_owner_scoped(self):
        self.repo.update_owner(20, {"timezone_name": "Europe/Berlin", "timezone_auto": False})
        invalid = await self.request("PATCH", "/api/settings", {"timezone_name": "Archive/Invalid"})
        self.assertEqual(invalid.status, 400)
        self.assertEqual(json.loads(invalid.body)["message_key"], "timezone_invalid")
        saved = await self.request(
            "PATCH", "/api/settings", {"timezone_name": "America/New_York", "timezone_auto": False}
        )
        self.assertEqual(saved.status, 200)
        self.assertEqual(json.loads(saved.body)["timezone_name"], "America/New_York")
        self.assertEqual(self.repo.owner(20)["timezone_name"], "Europe/Berlin")
        response = await self.request("GET", "/api/stats?date_start=2026-03-08&date_end=2026-03-08")
        self.assertEqual(response.status, 200)
        period = json.loads(response.body)["period"]
        self.assertEqual(period["end"] - period["start"], 23 * 3600)
        self.assertEqual((await self.request("GET", "/api/stats?date_start=2026-03-08")).status, 400)

    async def test_old_demo_address_serves_only_production_assets(self):
        async with TestClient(TestServer(self.app)) as client:
            response = await client.get("/?demo=1")
            self.assertEqual(response.status, 200)
            self.assertNotIn("demo.js", await response.text())
            self.assertEqual((await client.get("/assets/demo.js")).status, 404)
            for name in ("archive-api.js", "playback.js", "videojs-10.9.0.js"):
                player = await client.get(f"/assets/{name}")
                self.assertEqual(player.status, 200)
                self.assertIn("javascript", player.content_type)
                self.assertIn("style-src 'self';", player.headers["Content-Security-Policy"])
                self.assertTrue(await player.read())
            self.assertEqual((await client.get("/api/session")).status, 401)


class ServiceTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def test_business_payload_preserves_attachment_kind_and_unavailable_status(self):
        self.database.save_connection("connection-10", 10, True, True)
        source = {
            "business_connection_id": "connection-10",
            "date": int(time.time()),
            "chat": {"id": 30, "type": "private", "first_name": "Test contact"},
            "from": {"id": 30, "first_name": "Test contact", "is_bot": False},
            "is_view_once": True,
        }
        file = {"file_id": "fixture-file", "file_unique_id": "fixture-unique"}
        items = {
            "photo": [file | {"width": 10, "height": 10}],
            "video": file | {"width": 10, "height": 10, "duration": 1},
            "voice": file | {"duration": 1},
            "video_note": file | {"length": 10, "duration": 1},
            "document": file | {"file_name": "fixture.pdf", "mime_type": "application/pdf"},
            "sticker": file
            | {
                "type": "regular",
                "width": 10,
                "height": 10,
                "is_animated": False,
                "is_video": True,
            },
        }
        self.repo.update_owner(10, {"media_types": ["photo", "video", "voice", "video_note", "sticker"]})
        for index, (kind, attachment) in enumerate(items.items(), 1):
            await self.service.capture(
                Message.model_validate(source | {"message_id": index, kind: attachment}), update_id=index
            )
            record = self.repo.events(10, kind="view_once")["items"][0]
            self.assertEqual(record["media_kinds"], [kind])
            self.assertEqual(record["category"], "view_once")
            message = self.repo.message(10, record["message_id"])
            if kind == "document":
                self.assertEqual(message["unavailable_media"], [{"kind": "document", "filename": "fixture.pdf"}])
                self.assertEqual(message["media"], [])
            else:
                self.assertEqual(message["media"][0]["kind"], kind)
                self.assertEqual(message["media"][0]["status"], "pending")
                if kind == "sticker":
                    self.assertEqual(message["media"][0]["mime_type"], "video/webm")
            self.assertIsNone(self.repo.message(20, record["message_id"]))

    async def test_business_edit_from_bot_api_reaches_archive_and_notification(self):
        self.database.save_connection("connection-10", 10, True, True)
        self.repo.update_owner(10, {"hide_content": False})
        dispatcher = Dispatcher(app=SimpleNamespace(archive=self.service))
        dispatcher.business_message.register(archive_message)
        dispatcher.edited_business_message.register(archive_edit)
        bot = Bot(self.settings.token)
        self.addAsyncCleanup(bot.session.close)
        sent_at = int(time.time()) - 10
        message = {
            "message_id": 5,
            "business_connection_id": "connection-10",
            "date": sent_at,
            "chat": {"id": 30, "type": "private", "first_name": "Fixture"},
            "from": {"id": 30, "first_name": "Fixture", "is_bot": False},
            "text": "Before edit",
        }
        updates = (
            {"update_id": 1, "business_message": message},
            {
                "update_id": 2,
                "edited_business_message": message | {"edit_date": sent_at + 1, "text": "After edit"},
            },
        )
        for update in updates:
            await dispatcher.feed_update(bot, Update.model_validate(update, context={"bot": bot}))

        event = self.repo.events(10, kind="edited")["items"][0]
        self.assertEqual((event["body"], event["occurred_at"]), ("After edit", sent_at + 1))
        record = self.repo.message(10, event["message_id"])
        self.assertEqual([version["body"] for version in record["versions"]], ["Before edit", "After edit"])
        await self.service._process(self.repo.claim())
        self.bot.send_message.assert_awaited_once()
        notice = self.bot.send_message.call_args.args[1]
        self.assertIn("<b>Было</b>", notice)
        self.assertIn("<b>Стало</b>", notice)
        self.assertIn("<b>Before</b> edit", notice)
        self.assertIn("<b>After</b> edit", notice)
        self.assertNotIn("Предыдущая версия сохранена", notice)

    async def test_live_location_updates_do_not_create_versions_or_notify(self):
        for owner in (10, 20):
            self.database.save_connection(f"connection-{owner}", owner, True, True)
        dispatcher = Dispatcher(app=SimpleNamespace(archive=self.service))
        dispatcher.business_message.register(archive_message)
        dispatcher.edited_business_message.register(archive_edit)
        dispatcher.deleted_business_messages.register(archive_deleted)
        bot = Bot(self.settings.token)
        self.addAsyncCleanup(bot.session.close)
        sent_at = int(time.time()) - 10
        location = {"latitude": 1.0, "longitude": 2.0}
        message = {
            "message_id": 5,
            "business_connection_id": "connection-10",
            "date": sent_at,
            "chat": {"id": 30, "type": "private", "first_name": "Fixture"},
            "from": {"id": 30, "first_name": "Fixture", "is_bot": False},
        }

        async def feed(update_id, kind, body):
            await dispatcher.feed_update(bot, Update.model_validate({"update_id": update_id, kind: body}))

        live = message | {"location": location | {"live_period": 900}}
        await feed(1, "business_message", live)
        moving = {"latitude": 3.0, "longitude": 4.0, "live_period": 900, "heading": 180, "horizontal_accuracy": 3.0}
        await feed(2, "edited_business_message", live | {"edit_date": sent_at + 1, "location": moving})
        dispatcher.workflow_data["app"].archive = ArchiveService(
            self.settings, self.database, self.bot, ArchiveSettings()
        )
        stopped = live | {"edit_date": sent_at + 2, "location": {"latitude": 5.0, "longitude": 6.0}}
        await feed(3, "edited_business_message", stopped)
        pin = message | {"message_id": 6, "location": location}
        await feed(4, "business_message", pin)
        await feed(5, "edited_business_message", pin | {"edit_date": sent_at + 3})
        await feed(
            6,
            "business_message",
            message | {"message_id": 7, "text": "Reply", "reply_to_message": stopped | {"message_id": 8}},
        )

        original, static, reply = self.repo.db.execute(
            "SELECT id,telegram_id,edited_at,reply_to FROM archive_messages WHERE owner_id=10 ORDER BY telegram_id"
        ).fetchall()
        self.assertEqual((original["telegram_id"], static["telegram_id"], reply["telegram_id"]), (5, 6, 7))
        self.assertEqual(reply["reply_to"], 8)
        self.assertIsNone(original["edited_at"])
        self.assertIsNone(static["edited_at"])
        record = self.repo.message(10, original["id"])
        self.assertEqual([version["body"] for version in record["versions"]], ["📍 1.0, 2.0"])
        self.assertEqual(self.repo.db.execute("SELECT count(*) FROM archive_search").fetchone()[0], 3)
        self.assertEqual(self.repo.events(10, kind="edited")["items"], [])
        self.assertIsNone(self.repo.claim())
        self.bot.send_message.assert_not_awaited()
        self.assertIsNone(self.repo.message(20, original["id"]))

        # Coordinate-like text is still a normal edit, even in a mirrored chat.
        text = message | {"business_connection_id": "connection-20", "text": "📍 1.0, 2.0"}
        await feed(7, "business_message", text)
        await feed(8, "edited_business_message", text | {"edit_date": sent_at + 4, "text": "📍 3.0, 4.0"})
        self.assertEqual([event["body"] for event in self.repo.events(20, kind="edited")["items"]], ["📍 3.0, 4.0"])
        self.assertEqual(self.repo.events(10, kind="edited")["items"], [])
        await self.service._process(self.repo.claim())
        self.bot.send_message.assert_awaited_once()

        delete = {"business_connection_id": "connection-10", "chat": message["chat"], "message_ids": [5]}
        await feed(9, "deleted_business_messages", delete)
        event = self.repo.events(10, kind="deleted")["items"][0]
        self.assertEqual((event["message_id"], event["body"]), (original["id"], "📍 1.0, 2.0"))

    async def test_live_photo_captures_and_prefetches_both_components_with_defaults(self):
        self.database.save_connection("connection-10", 10, True, True)
        raw = {
            "message_id": 6,
            "business_connection_id": "connection-10",
            "date": int(time.time()),
            "chat": {"id": 30, "type": "private", "first_name": "Test"},
            "from": {"id": 30, "first_name": "Test", "is_bot": False},
            "live_photo": {
                "file_id": "motion",
                "file_unique_id": "live",
                "width": 5,
                "height": 5,
                "duration": 2,
                "photo": [{"file_id": "still", "file_unique_id": "still", "width": 5, "height": 5}],
            },
        }
        await self.service.capture(Message.model_validate(raw), update_id=3)
        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(b"test")
        for _ in range(2):
            job = self.repo.claim()
            self.assertEqual(job["kind"], "prefetch")
            await self.service._process(job)
        self.assertEqual({call.args[0] for call in self.bot.download.await_args_list}, {"motion", "still"})
        self.assertEqual(self.repo.gallery(10)["items"], [])
        self.repo.delete_messages(10, "connection-10", 30, [6], "Test", "")
        self.assertEqual({media["kind"] for media in self.repo.gallery(10)["items"]}, {"photo", "live_photo"})

    async def test_saved_protected_view_once_attachment_can_be_sent_to_vault_and_owner(self):
        identifier = self.ingest(media=[self.photo("view-once")], ephemeral=True, protected=True)
        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(b"jpeg")
        self.bot.get_chat = AsyncMock(return_value=SimpleNamespace(username=None))
        self.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="creator"))
        self.bot.get_chat_member_count = AsyncMock(return_value=2)
        self.bot.create_forum_topic = AsyncMock(return_value=SimpleNamespace(message_thread_id=7))
        self.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=100))
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_owners SET vault_chat_id=-100 WHERE owner_id=10")
        await self.service._process(self.repo.claim(lane="urgent"))
        media = self.repo.message(10, identifier)["media"][0]
        self.assertEqual((media["status"], media["ephemeral"], media["protected"]), ("ready", 1, 1))
        self.assertEqual(media["vault_message_id"], 100)
        self.assertEqual(self.bot.send_photo.call_args.kwargs["chat_id"], -100)
        self.assertEqual(Path(self.bot.send_photo.call_args.kwargs["photo"].path).read_bytes(), b"jpeg")
        job = self.repo.request_media(10, media["id"], retry=False)
        await self.service._send_media({"id": job, "payload": {"media_id": media["id"]}}, self.repo.owner(10))
        call = self.bot.send_photo.call_args.kwargs
        self.assertEqual(call["chat_id"], 10)
        self.assertEqual(Path(call["photo"].path).read_bytes(), b"jpeg")

    async def test_direct_view_once_media_is_saved_while_another_urgent_download_is_running(self):
        self.database.save_connection("connection-10", 10, True, True)
        raw = {
            "message_id": 5,
            "business_connection_id": "connection-10",
            "date": int(time.time()),
            "chat": {"id": 30, "type": "private", "first_name": "Test"},
            "from": {"id": 30, "first_name": "Test", "is_bot": False},
            "photo": [{"file_id": "file", "file_unique_id": "unique", "width": 5, "height": 5, "is_view_once": True}],
        }
        message = Message.model_validate(raw)
        self.assertTrue(message_payload(message)["ephemeral"])
        self.ingest(telegram_id=4, media=[self.photo("slow")], ephemeral=True)
        started, release = asyncio.Event(), asyncio.Event()

        async def download(file_id, *, destination, **kwargs):
            if file_id == "slow":
                started.set()
                await release.wait()
            destination.write(b"test")

        self.bot.download.side_effect = download
        self.service.start()
        try:
            await asyncio.wait_for(started.wait(), 3)
            await self.service.capture(message, update_id=1)
            event = self.repo.events(10)["items"][0]
            self.assertEqual(event["category"], "view_once")
            self.assertFalse(event["payload"]["from_reply"])
            media = self.repo.message(10, event["message_id"])["media"][0]
            # Completion of the download is not the durable archive receipt.
            async with asyncio.timeout(3):
                while (row := self.repo.media(10, media["id"]))["status"] == "pending":
                    await asyncio.sleep(0.01)
            self.assertEqual(row["status"], "ready")
            self.assertEqual(self.service.safe_path(row["local_path"]).read_bytes(), b"test")
            self.assertFalse(self.repo.db.execute("SELECT 1 FROM archive_tasks WHERE kind='read'").fetchone())
        finally:
            release.set()
            await self.service.close()

    async def test_protected_media_delivered_in_reply_is_saved_at_urgent_priority(self):
        self.database.save_connection("connection-10", 10, True, True)
        chat = {"id": 30, "type": "private", "first_name": "Fixture"}
        now = int(time.time())
        raw = {
            "message_id": 7,
            "business_connection_id": "connection-10",
            "date": now,
            "chat": chat,
            "from": {"id": 10, "first_name": "Owner", "is_bot": False},
            "text": "Reply",
            "reply_to_message": {
                "message_id": 6,
                "date": now - 1,
                "edit_date": now,
                "chat": chat,
                "from": {"id": 30, "first_name": "Fixture", "is_bot": False},
                "has_protected_content": True,
                "photo": [{"file_id": "file", "file_unique_id": "unique", "width": 5, "height": 5}],
            },
        }
        await self.service.capture(Message.model_validate(raw), update_id=1)
        job = self.repo.claim(lane="urgent")
        self.assertEqual(job["kind"], "media")
        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(b"test")
        await self.service._process(job)
        media = self.repo.gallery(10)["items"][0]
        self.assertEqual((media["status"], media["protected"], media["ephemeral"]), ("ready", 1, 0))

    async def test_late_disappearing_flag_promotes_queued_attachment(self):
        at = time.time() - 10
        self.ingest(at=at, media=[self.photo()], archived=True)
        self.assertIsNone(self.repo.claim(lane="urgent"))
        self.ingest(at=at, media=[self.photo()], ephemeral=True, captured_from_reply=True)
        job = self.repo.claim(lane="urgent")
        self.assertEqual(job["kind"], "media")
        self.assertEqual(self.repo.media(10, job["payload"]["media_id"])["ephemeral"], 1)

    async def test_disappearing_update_without_file_reports_unavailability(self):
        self.ingest()
        self.ingest(ephemeral=True, body="", captured_from_reply=True)
        self.repo.stage_untriggered_media()
        event = self.repo.events(10)["items"][0]
        self.assertEqual(event["kind"], "reply_media")
        await self.service._process(self.repo.claim())
        self.assertEqual(self.bot.send_message.call_args.args[1], "<b>Исчезающее вложение недоступно</b>\nTest chat")

    async def test_disappearing_attachment_in_reply_keeps_priority_and_retries_a_fresh_reference(self):
        self.database.save_connection("connection-10", 10, True, True)
        now = int(time.time())
        chat = {"id": 30, "type": "private", "first_name": "Test chat"}
        original = {
            "message_id": 1,
            "business_connection_id": "connection-10",
            "date": now - 1,
            "chat": chat,
            "from": {"id": 30, "first_name": "Contact", "is_bot": False},
        }
        await self.service.capture(Message.model_validate(original | {"is_view_once": True}), update_id=1)
        event = self.repo.events(10)["items"][0]
        self.assertEqual(event["category"], "view_once")
        self.assertIsNone(self.repo.claim(lane="urgent"))

        def reply(file_id, message_id):
            return Message.model_validate(
                original
                | {
                    "message_id": message_id,
                    "date": now,
                    "from": {"id": 10, "first_name": "Owner", "is_bot": False},
                    "text": "Reply",
                    "reply_to_message": original
                    | {"photo": [{"file_id": file_id, "file_unique_id": "same-photo", "width": 5, "height": 5}]},
                }
            )

        self.ingest(owner=20, captured_from_reply=True, media=[self.photo()])
        self.assertEqual(self.repo.events(20)["items"], [])
        await self.service.capture(reply("expired", 2), update_id=2)
        first = self.repo.claim(lane="urgent")
        self.assertEqual(first["kind"], "media")
        self.bot.download.side_effect = TelegramBadRequest(method=SendMessage(chat_id=10, text=""), message="expired")
        await self.service._process(first)
        media_id = first["payload"]["media_id"]
        media = self.repo.media(10, media_id)
        self.assertEqual((media["ephemeral"], media["protected"], media["status"]), (1, 0, "remote"))
        self.assertIsNone(self.repo.media(20, media_id))

        await self.service.capture(reply("expired", 3), update_id=3)
        self.assertIsNone(self.repo.claim(lane="urgent"))
        await self.service.capture(reply("fresh", 4), update_id=4)
        second = self.repo.claim(lane="urgent")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(second["payload"]["media_id"], media_id)

        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(b"test")
        await self.service._process(second)
        self.assertEqual(self.bot.download.await_args.args[0], "fresh")
        media = self.repo.media(10, media_id)
        self.assertEqual(media["status"], "ready")
        self.assertEqual(self.service.safe_path(media["local_path"]).read_bytes(), b"test")
        self.assertEqual([item["id"] for item in self.repo.events(10)["items"]], [event["id"]])
        self.assertIsNone(self.repo.claim(lane="urgent"))

    async def test_disappearing_media_notice_respects_disabled_media_types(self):
        self.repo.update_owner(10, {"media_types": []})
        self.ingest(ephemeral=True, media=[self.photo()])
        self.assertIsNone(self.repo.claim(lane="urgent"))
        await self.service._process(self.repo.claim())
        self.assertEqual(self.bot.send_message.call_args.args[1], "<b>Исчезающее вложение</b>\nTest chat")

    async def test_prefetched_file_survives_delete_and_appears_in_zip_manifest(self):
        identifier = self.ingest(media=[self.photo("before-delete")])
        task = self.repo.claim()
        self.assertEqual(task["kind"], "prefetch")
        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(b"jpeg")
        await self.service._process(task)
        self.assertEqual(self.repo.gallery(10)["items"], [])
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        await self.service._process(self.repo.claim())
        self.bot.download.assert_awaited_once()
        self.ingest(telegram_id=2, media=[self.photo("unavailable")], archived=True)
        self.ingest(owner=20, telegram_id=3, body="other owner", media=[self.photo("foreign")], archived=True)
        self.ingest(telegram_id=4, body="ordinary snapshot")
        exports = []

        async def send_document(owner, document, **kwargs):
            self.assertEqual(owner, 10)
            with ZipFile(document.path) as bundle:
                items = json.loads(bundle.read("manifest.json"))
                records = [name for name in bundle.namelist() if name.startswith("records/")]
                for record in records:
                    self.assertNotIn(b"ordinary snapshot", bundle.read(record))
                    self.assertNotIn(b"other owner", bundle.read(record))
                for item in items:
                    if entry := item.get("entry"):
                        self.assertEqual(bundle.read(entry), b"jpeg")
                    exports.append(item)

        self.bot.send_document = AsyncMock(side_effect=send_document)
        task = self.repo.request_export(10, {}, session_hash=None)
        await self.service._export({"id": task, "payload": {}}, self.repo.owner(10))
        self.assertEqual({(item["message_id"], item["status"]) for item in exports}, {(1, "included"), (2, "pending")})
        self.assertEqual(self.repo.message(10, identifier)["media"][0]["status"], "ready")

    async def test_optout_queues_known_vault_copy_for_removal(self):
        identifier = self.ingest(media=[self.photo()], archived=True)
        media = self.repo.message(10, identifier)["media"][0]
        with self.repo.db:
            self.repo.db.execute(
                "INSERT INTO archive_vault_copies(owner_id,media_id,chat_id,telegram_id) VALUES (?,?,?,?)",
                (10, media["id"], -100, 23),
            )
        self.repo.set_author_optout(30, True)
        self.assertEqual(self.repo.deletion_status(10)["vault_pending"], 1)

        async def delete(*args):
            self.service.stopping.set()
            return True

        self.bot.delete_message = AsyncMock(side_effect=delete)
        await self.service._vault_cleanup()
        self.bot.delete_message.assert_awaited_once_with(-100, 23)
        self.assertEqual(self.repo.deletion_status(10)["vault_pending"], 0)

    async def test_slow_transfer_does_not_block_other_owner_or_urgent_media(self):
        self.ingest(media=[self.photo("slow")])
        started, release, urgent, other = (asyncio.Event() for _ in range(4))

        async def download(file_id, *, destination, **kwargs):
            if file_id == "slow":
                started.set()
                await release.wait()
            else:
                urgent.set()
            destination.write(b"file")

        async def notify(*args, **kwargs):
            self.assertEqual(args[0], 20)
            other.set()

        self.bot.download.side_effect = download
        self.bot.send_message.side_effect = notify
        self.service.start()
        try:
            await asyncio.wait_for(started.wait(), 3)
            self.ingest(telegram_id=2, media=[self.photo("urgent")], ephemeral=True)
            self.ingest(owner=20, archived=True)
            await asyncio.wait_for(asyncio.gather(urgent.wait(), other.wait()), 3)
        finally:
            release.set()
            await self.service.close()

    async def test_exports_escape_html_csv_and_isolate_owners(self):
        self.ingest(body="=SUM(1,2)<script>alert(1)</script>", archived=True)
        self.ingest(owner=20, body="FOREIGN")
        for format_name in ("json", "csv", "html", "md"):
            files = await write_export(self.repo, 10, self.root / format_name, format_name=format_name)
            text = files[0].read_text(encoding="utf-8-sig")
            self.assertNotIn("FOREIGN", text)
            if format_name == "json":
                self.assertEqual(len(json.loads(text)["records"]), 1)
            if format_name in {"html", "md"}:
                self.assertNotIn("<script>", text)
            if format_name == "csv":
                self.assertIn("'=SUM", text)
        self.assertTrue(safe_csv("\t=1").startswith("'"))

    async def test_split_exports_are_valid_independent_documents(self):
        for index in range(6):
            self.ingest(telegram_id=index + 1, body="message" * 30, archived=True)
        files = await write_export(self.repo, 10, self.root / "parts", max_part_bytes=650)
        self.assertGreater(len(files), 1)
        self.assertEqual(sum(len(json.loads(p.read_text(encoding="utf-8"))["records"]) for p in files), 6)

    async def test_grouped_notification_unknown_result_not_retried(self):
        self.ingest()
        self.ingest(telegram_id=2)
        self.repo.delete_messages(10, "connection-10", 30, [1, 2], "Test chat")
        self.bot.send_message.side_effect = TelegramNetworkError(
            method=SendMessage(chat_id=10, text="test"), message="offline"
        )
        task = self.repo.claim()
        self.assertEqual(task["kind"], "notify")
        await self.service._process(task)
        rows = self.repo.db.execute("SELECT status FROM archive_tasks WHERE kind='notify'").fetchall()
        self.assertEqual([r[0] for r in rows], ["uncertain", "uncertain"])
        self.assertEqual(self.bot.send_message.await_count, 1)

    async def test_partial_download_never_becomes_ready(self):
        for size in (0, 4):
            identifier = self.ingest(telegram_id=size + 1, media=[self.photo(size=size)], protected=True)
            media = self.repo.message(10, identifier)["media"][0]["id"]

            async def download(file_id, *, destination, expected=size, **kwargs):
                destination.write(b"abc" if expected else b"")

            self.bot.download.side_effect = download
            await self.service._save_media({"kind": "media", "payload": {"media_id": media}}, self.repo.owner(10))
            self.assertFalse(self.repo.media(10, media)["local_path"])
            self.assertEqual(self.repo.media(10, media)["status"], "protected")

    async def test_protected_media_attempts_bot_api_download(self):
        identifier = self.ingest(media=[self.photo()], protected=True)
        media = self.repo.message(10, identifier)["media"][0]["id"]

        async def download(file_id, *, destination, **kwargs):
            destination.write(b"file")

        self.bot.download.side_effect = download
        await self.service._save_media({"kind": "media", "payload": {"media_id": media}}, self.repo.owner(10))
        self.bot.download.assert_awaited_once()
        self.assertEqual(self.repo.media(10, media)["status"], "ready")

    async def test_telegram_rejected_protected_media_has_explicit_status(self):
        identifier = self.ingest(media=[self.photo()], protected=True)
        media = self.repo.message(10, identifier)["media"][0]["id"]
        self.bot.download.side_effect = TelegramBadRequest(method=SendMessage(chat_id=10, text=""), message="protected")
        await self.service._save_media({"kind": "media", "payload": {"media_id": media}}, self.repo.owner(10))
        self.assertEqual(self.repo.media(10, media)["status"], "protected")

    async def test_keyword_notice_explains_match_without_archive_link(self):
        from dataclasses import replace

        self.service.config = replace(self.service.config, public_url="https://archive.example.org")
        self.repo.update_owner(10, {"keywords": ["meeting"]})
        self.ingest(body="meeting at six")
        task = self.repo.claim()
        self.assertEqual(task["kind"], "notify")
        await self.service._process(task)
        call = self.bot.send_message.call_args
        self.assertIn("meeting", call.args[1])
        self.assertNotIn("meeting at six", call.args[1])  # hide_content remains enforced
        self.assertIsNone(call.kwargs["reply_markup"])

    async def test_download_is_bounded_and_saved_without_public_url(self):
        identifier = self.ingest(media=[self.photo()], archived=True)
        media = self.repo.message(10, identifier)["media"][0]["id"]

        async def download(*args, destination, **kwargs):
            destination.write(b"jpeg")

        self.bot.download.side_effect = download
        await self.service._save_media({"kind": "media", "payload": {"media_id": media}}, self.repo.owner(10))
        row = self.repo.media(10, media)
        self.assertEqual(row["status"], "ready")
        self.assertEqual(self.service.safe_path(row["local_path"]).read_bytes(), b"jpeg")
        self.assertNotIn("file_id", self.repo.message(10, identifier)["media"][0])

    async def test_staged_file_cannot_be_downloaded_by_a_stale_task(self):
        identifier = self.ingest(media=[self.photo()])
        media_id = self.repo.db.execute("SELECT id FROM archive_media WHERE message_id=?", (identifier,)).fetchone()[0]
        await self.service._save_media({"kind": "media", "payload": {"media_id": media_id}}, self.repo.owner(10))
        self.bot.download.assert_not_awaited()

    async def test_export_contains_no_ordinary_message_snapshots(self):
        self.ingest(body="ordinary message")
        files = await write_export(self.repo, 10, self.root / "ordinary-export")
        self.assertEqual(json.loads(files[0].read_text())["records"], [])

    async def test_no_disk_space_stops_download(self):
        identifier = self.ingest(media=[self.photo()], archived=True)
        media = self.repo.message(10, identifier)["media"][0]["id"]
        with patch("archive.service.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            await self.service._save_media({"kind": "media", "payload": {"media_id": media}}, self.repo.owner(10))
        self.bot.download.assert_not_awaited()
        self.assertEqual(self.repo.media(10, media)["status"], "storage_full")

    async def test_vault_rejects_other_members(self):
        self.bot.get_chat = AsyncMock(return_value=SimpleNamespace(type="supergroup", is_forum=True, username=None))
        self.bot.get_chat_member = AsyncMock(
            return_value=SimpleNamespace(status="administrator", can_manage_topics=True)
        )
        self.bot.get_chat_member_count = AsyncMock(return_value=3)
        with self.assertRaises(ValueError):
            await self.service.bind_vault(10, -100123)
        self.assertIsNone(self.repo.owner(10)["vault_chat_id"])

    def test_quiet_hours_cross_midnight_and_writer_limit(self):
        owner = self.repo.owner(10) | {"quiet_start": 23 * 60, "quiet_end": 7 * 60, "utc_offset": 0}
        self.assertGreater(quiet_delay(owner, 24 * 3600), 0)
        self.assertEqual(quiet_delay(owner, 12 * 3600), 0)
        import io

        writer = LimitedWriter(io.BytesIO(), 4)
        with self.assertRaises(MediaError):
            writer.write(b"12345")
        with self.assertRaises(ValueError):
            self.service.safe_path("../../outside", self.service.blobs)


class ArchiveNoticeTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def _queue_deletions(self) -> tuple[int, int]:
        self.ingest(body="First <message>", title="Chat <title>")
        self.ingest(telegram_id=2, body="Second message", title="Chat <title>")
        self.repo.delete_messages(10, "connection-10", 30, [1, 2], "Chat <title>")
        first, second = self.repo.db.execute(
            "SELECT id FROM archive_tasks WHERE owner_id=10 AND kind='notify' ORDER BY id"
        ).fetchall()
        return first[0], second[0]

    async def test_deletion_batch_scopes_owner_and_chat_and_commits_before_send(self):
        self.repo.update_owner(10, {"hide_content": False})
        self.service.config = ArchiveSettings(public_url="https://archive.example.org")
        first, second = self._queue_deletions()
        chat_id = self.repo.events(10)["items"][0]["chat_id"]
        self.ingest(owner=20, archived=True, body="Another owner")
        self.repo.delete_messages(10, "connection-10", 40, [9], "Another chat")
        unrelated = self.repo.db.execute(
            "SELECT owner_id,id FROM archive_tasks WHERE kind='notify' AND id NOT IN (?,?)", (first, second)
        ).fetchall()
        self.assertEqual(len(unrelated), 2)
        at_send = []

        async def send(*args, **kwargs):
            at_send.append(
                (
                    self.repo.db.in_transaction,
                    [self.repo.task(10, job)["status"] for job in (first, second)],
                    [self.repo.task(owner, job)["status"] for owner, job in unrelated],
                )
            )

        self.bot.send_message.side_effect = send
        await self.service._process(self.repo.claim())
        self.bot.send_message.assert_awaited_once()
        (owner_id, text), kwargs = self.bot.send_message.await_args
        self.assertEqual((owner_id, kwargs["parse_mode"]), (10, "HTML"))
        self.assertIn("Удалено сообщений: 2", text)
        self.assertIn("Chat &lt;title&gt;", text)
        self.assertIn("First &lt;message&gt;", text)
        self.assertLess(text.index("First"), text.index("Second"))
        self.assertNotIn("Another", text)
        button = kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.web_app.url, f"https://archive.example.org/?chat={chat_id}")
        self.assertEqual(at_send, [(False, ["sending", "sending"], ["pending", "pending"])])
        self.assertEqual([self.repo.task(10, job)["status"] for job in (first, second)], ["done", "done"])

    async def test_explicit_rate_limit_retries_the_batch_after_the_delay(self):
        first, second = self._queue_deletions()
        self.bot.send_message.side_effect = TelegramRetryAfter(
            method=SendMessage(chat_id=10, text="fixture"), message="limited", retry_after=3
        )
        task = self.repo.claim()
        clock = time.time()
        with patch("archive.service.time.time", return_value=clock):
            await self.service._process(task)
        for job in (first, second):
            row = self.repo.db.execute("SELECT status,error_code,available_at FROM archive_tasks WHERE id=?", (job,))
            self.assertEqual(tuple(row.fetchone()), ("pending", "rate_limit", clock + 4))

        self.bot.send_message.side_effect = None
        with patch("archive.service.time.time", return_value=clock + 4):
            await self.service._process(self.repo.claim())
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual([self.repo.task(10, job)["status"] for job in (first, second)], ["done", "done"])

    async def test_cancellation_keeps_entire_batch_uncertain_after_recovery(self):
        first, second = self._queue_deletions()
        sending = asyncio.Event()

        async def send(*args, **kwargs):
            sending.set()
            await asyncio.Event().wait()

        self.bot.send_message.side_effect = send
        worker = asyncio.create_task(self.service._process(self.repo.claim()))
        try:
            await asyncio.wait_for(sending.wait(), 2)
        finally:
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker

        self.repo.recover()
        for job, error in ((first, "shutdown"), (second, "notification_uncertain")):
            row = self.repo.task(10, job)
            self.assertEqual((row["status"], row["error_code"]), ("uncertain", error))

        self.bot.send_message.side_effect = None
        while task := self.repo.claim():
            self.assertNotEqual(task["kind"], "notify")
            await self.service._process(task)
        self.bot.send_message.assert_awaited_once()

    async def test_queued_notice_obeys_quiet_hours_and_mute(self):
        self.ingest(archived=True)
        self.repo.update_owner(10, {"quiet_start": 23 * 60, "quiet_end": 7 * 60, "utc_offset": 0})
        task = self.repo.claim()
        clock = 86400 * 21_000
        with patch("archive.service.time.time", return_value=clock):
            await self.service._process(task)
        row = self.repo.db.execute("SELECT status,available_at FROM archive_tasks WHERE id=?", (task["id"],))
        self.assertEqual(tuple(row.fetchone()), ("pending", clock + 7 * 3600 + 1))

        event = self.repo.events(10)["items"][0]
        self.repo.update_chat(10, event["chat_id"], {"muted": True})
        with patch("archive.service.time.time", return_value=clock + 7 * 3600 + 1):
            await self.service._process(self.repo.claim())
        self.assertEqual(self.repo.task(10, task["id"])["status"], "done")
        self.bot.send_message.assert_not_awaited()

    async def test_notice_ignores_removed_and_foreign_events(self):
        removed = self.ingest(owner=10, archived=True)
        self.ingest(owner=20, archived=True)
        removed_event = self.repo.events(10)["items"][0]["id"]
        foreign_event = self.repo.events(20)["items"][0]["id"]
        self.repo.purge_message(10, removed)
        identifier = self.repo.enqueue(10, "notify", {"event_ids": [removed_event, foreign_event]})

        task = self.repo.claim(busy_owners={20})
        self.assertEqual(task["id"], identifier)
        await self.service._process(task)
        self.assertEqual(self.repo.task(10, identifier)["status"], "done")
        self.bot.send_message.assert_not_awaited()

    async def test_notice_shows_edit_near_end_of_long_message(self):
        self.repo.update_owner(10, {"hide_content": False})
        at = time.time() - 100
        prefix = "long " * 200
        self.ingest(body=prefix + "old", at=at)
        self.ingest(body=prefix + "<new>", at=at, changed=at + 1)
        await self.service._process(self.repo.claim())
        notice = self.bot.send_message.call_args.args[1]
        self.assertIn("<b>old</b></blockquote>", notice)
        self.assertIn("<b>&lt;new&gt;</b></blockquote>", notice)
        self.assertLess(len(notice), 1000)

    async def test_notice_uses_the_event_snapshot_not_the_latest_edit(self):
        self.repo.update_owner(10, {"hide_content": False})
        at = time.time() - 100
        self.ingest(body="original", at=at)
        self.ingest(body="first edit", at=at, changed=at + 10)
        self.ingest(body="later edit", at=at, changed=at + 20)
        task = self.repo.claim()
        await self.service._process(task)
        notice = self.bot.send_message.call_args.args[1]
        self.assertIn("<b>Было</b>", notice)
        self.assertIn("original", notice)
        self.assertIn("<b>Стало</b>", notice)
        self.assertIn("first edit", notice)
        self.assertNotIn("later edit", notice)
        self.assertIsNone(self.bot.send_message.call_args.kwargs["reply_markup"])

    async def test_notice_only_offers_the_published_archive(self):
        self.service.config = ArchiveSettings(public_url="https://archive.example.org")
        self.ingest()
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        await self.service._process(self.repo.claim())
        keyboard = self.bot.send_message.call_args.kwargs["reply_markup"]
        self.assertEqual(len(keyboard.inline_keyboard), 1)
        self.assertEqual(len(keyboard.inline_keyboard[0]), 1)
        button = keyboard.inline_keyboard[0][0]
        self.assertIsNotNone(button.web_app)
        self.assertIsNone(button.callback_data)
