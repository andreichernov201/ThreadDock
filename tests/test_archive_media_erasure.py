"""Owner-scoped Mini App attachment deletion on a synthetic, mutable archive."""

import asyncio
import json
import os
import sqlite3
import unittest
from contextlib import closing
from importlib.util import find_spec
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from archive.web import create_web_app
from prototypes.private_vault.migration_source import LegacyArchive, MigrationRefused
from tests.test_archive import ArchiveFixture, signed_data


class MediaFixture(ArchiveFixture):
    def media_id(self, owner, message_id, uid):
        return self.repo.db.execute(
            "SELECT id FROM archive_media WHERE owner_id=? AND message_id=? AND unique_id=?",
            (owner, message_id, uid),
        ).fetchone()[0]

    def rows(self, sql, *params):
        return [tuple(row) for row in self.repo.db.execute(sql, params)]


class MediaErasureTests(MediaFixture, unittest.TestCase):
    def test_only_matching_identity_removed_from_all_versions_and_search(self):
        removed = self.photo("gone-opaque-file", filename="RemovedMarker.jpg")
        same_name = self.photo("keep-file", filename="SharedFilename.jpg")
        same_id_other_kind = self.photo("gone-opaque-file", filename="Sibling.png", kind="document")
        record = self.ingest(at=100, body="First caption", media=[removed, same_name, same_id_other_kind])
        self.ingest(at=100, changed=200, body="Second caption", media=[removed, same_name, same_id_other_kind])
        other = self.ingest(telegram_id=2, body="Other message", media=[removed], archived=True)
        foreign = self.ingest(owner=20, body="Other owner", media=[removed], archived=True)
        selected = self.rows(
            "SELECT id FROM archive_media WHERE message_id=? AND kind='photo' AND unique_id=?",
            record,
            removed["unique_id"],
        )[0][0]
        self.assertEqual(self.repo.purge_media(10, selected)[1], 0)
        self.assertIsNone(self.repo.media(10, selected))
        detail = self.repo.message(10, record)
        self.assertEqual([x["body"] for x in detail["versions"]], ["First caption", "Second caption"])
        self.assertEqual([x["attachments"] for x in detail["versions"]], [["SharedFilename.jpg", "Sibling.png"]] * 2)
        self.assertEqual({x["filename"] for x in detail["media"]}, {"SharedFilename.jpg", "Sibling.png"})
        self.assertEqual(
            self.rows(
                "SELECT count(*) FROM archive_search WHERE archive_search MATCH ? AND message_id=?",
                "RemovedMarker",
                record,
            ),
            [(0,)],
        )
        self.assertEqual(
            self.rows(
                "SELECT count(*) FROM archive_search WHERE archive_search MATCH ? AND message_id=?", "caption", record
            ),
            [(2,)],
        )
        self.assertIsNotNone(self.repo.media(10, self.media_id(10, other, removed["unique_id"])))
        self.assertIsNotNone(self.repo.media(20, self.media_id(20, foreign, removed["unique_id"])))
        # A filename can be shared by two files; it is not an erase key.
        identical = self.ingest(telegram_id=4, media=[self.photo("a"), self.photo("b")], archived=True)
        self.repo.purge_media(10, self.media_id(10, identical, "a"))
        self.assertEqual([x["attachments"] for x in self.repo.message(10, identical)["versions"]], [["picture.jpg"]])
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])

    def test_media_only_disappears_siblings_keep_record_then_last_removes_it(self):
        first, second = (
            self.photo("one"),
            self.photo("two", kind="video", filename="only-video.mp4", mime_type="video/mp4"),
        )
        record = self.ingest(body="", media=[first, second], archived=True)
        first_id, second_id = (self.media_id(10, record, x) for x in ("one", "two"))
        self.assertEqual(self.repo.purge_media(10, first_id)[1], 0)
        self.assertEqual([x["id"] for x in self.repo.message(10, record)["media"]], [second_id])
        self.assertEqual(self.repo.purge_media(10, second_id)[1], 1)
        self.assertIsNone(self.repo.message(10, record))
        for table, field in (
            ("archive_events", "message_id"),
            ("archive_versions", "message_id"),
            ("archive_search", "message_id"),
        ):
            self.assertEqual(self.rows(f"SELECT count(*) FROM {table} WHERE {field}=?", record), [(0,)])
        with self.assertRaises(LookupError):
            self.repo.purge_media(10, second_id)

    def test_empty_edited_event_does_not_hide_hidden_initial_caption_or_duplicate_a_version(self):
        original = self.ingest(at=100, body="Keep historical text")
        self.ingest(
            at=100,
            changed=200,
            body="",
            media=[self.photo("edited-video", kind="video", filename="video.mp4", mime_type="video/mp4")],
        )
        self.repo.purge_media(10, self.media_id(10, original, "edited-video"))
        detail = self.repo.message(10, original)
        self.assertEqual(detail["body"], "Keep historical text")
        self.assertEqual([x["body"] for x in detail["versions"]], ["Keep historical text"])
        self.assertEqual(
            len(self.rows("SELECT id FROM archive_events WHERE message_id=? AND kind='edited'", original)), 1
        )

    def test_empty_version_drops_only_its_events_when_another_retained_version_exists(self):
        record = self.ingest(at=100, body="Initial")
        self.ingest(at=100, changed=200, body="Retained edit")
        self.ingest(at=100, changed=300, body="", media=[self.photo("last-video")])
        before = self.rows(
            "SELECT e.id,v.body FROM archive_events e JOIN archive_versions v ON v.id=e.version_id WHERE e.kind='edited' AND e.message_id=? ORDER BY e.id",
            record,
        )
        self.assertEqual(len(before), 2)
        self.assertEqual(self.repo.purge_media(10, self.media_id(10, record, "last-video"))[1], 1)
        self.assertEqual(
            self.rows("SELECT id FROM archive_events WHERE kind='edited' AND message_id=?", record), [(before[0][0],)]
        )
        self.assertEqual(self.repo.message(10, record)["body"], "Retained edit")

    def test_reused_version_id_still_delivers_foreign_owners_edit_notification_and_sync(self):
        other = self.ingest(owner=20, at=100, body="Original for another owner")
        selected = self.ingest(at=100, body="Keep original")
        self.ingest(at=100, changed=200, body="", media=[self.photo("erase-v", kind="video")])
        version = self.rows(
            "SELECT version_id FROM archive_events WHERE owner_id=10 AND message_id=? AND kind='edited'", selected
        )[0][0]
        self.assertEqual(self.repo.purge_media(10, self.media_id(10, selected, "erase-v"))[1], 0)
        self.ingest(owner=20, at=100, changed=300, body="Different real edit")
        self.assertEqual(self.rows("SELECT max(id) FROM archive_versions"), [(version,)])
        event = self.rows(
            "SELECT id FROM archive_events WHERE owner_id=20 AND message_id=? AND kind='edited' AND version_id=?",
            other,
            version,
        )
        self.assertEqual(len(event), 1)
        self.assertEqual(
            self.rows("SELECT owner_id,status FROM archive_tasks WHERE dedupe=?", f"notify:{event[0][0]}"),
            [(20, "pending")],
        )
        self.assertEqual(
            self.rows(
                "SELECT owner_id,json_extract(payload,'$.message_id') FROM archive_tasks WHERE dedupe=?",
                f"sync:{version}",
            ),
            [(20, other)],
        )
        self.assertEqual(self.repo.message(10, selected)["body"], "Keep original")

    def test_whole_record_releases_read_and_copy_keys_without_affecting_reused_message_id(self):
        message = self.ingest(body="", media=[self.photo("emptied")], archived=True)
        with self.repo.db:
            old_read = self.repo._enqueue(10, "read", {"chat_id": 1, "telegram_id": 1}, f"read:{message}")
        old_copy = self.rows("SELECT id FROM archive_tasks WHERE dedupe=?", f"deleted_copy:{message}")[0][0]
        self.repo.purge_media(10, self.media_id(10, message, "emptied"))
        for task in (old_read, old_copy):
            self.assertEqual(self.rows("SELECT status,dedupe FROM archive_tasks WHERE id=?", task), [("done", None)])
        self.repo.update_owner(20, {"read_mode": "all"})
        again = self.ingest(owner=20, body="Fresh record", archived=True)
        self.assertEqual(again, message)  # exercise real SQLite rowid reuse
        for key in (f"read:{again}", f"deleted_copy:{again}"):
            self.assertEqual(
                self.rows("SELECT owner_id,status FROM archive_tasks WHERE dedupe=?", key), [(20, "pending")]
            )

    def test_removing_empty_edit_keeps_separate_message_deletion_and_its_original_id(self):
        message = self.ingest(at=100, body="Original")
        self.ingest(at=100, changed=200, body="Independent retained edit")
        self.ingest(at=100, changed=300, body="", media=[self.photo("removed")], archived=True)
        old_id = self.rows("SELECT id FROM archive_events WHERE message_id=? AND kind='deleted'", message)
        self.assertEqual(len(old_id), 1)
        self.assertEqual(self.repo.purge_media(10, self.media_id(10, message, "removed"))[1], 1)
        self.assertEqual(
            self.rows("SELECT id FROM archive_events WHERE message_id=? AND kind='deleted'", message), old_id
        )
        self.assertEqual(self.repo.message(10, message)["body"], "Independent retained edit")

    def test_erasing_video_only_event_preserves_uncertain_notification_receipt(self):
        message = self.ingest(body="", media=[self.photo("only", kind="video")], archived=True)
        event_id = self.rows("SELECT id FROM archive_events WHERE message_id=? AND kind='deleted'", message)[0][0]
        with self.repo.db:
            task = self.repo.db.execute(
                "UPDATE archive_tasks SET status='uncertain', error_code='notification_uncertain' WHERE dedupe=? RETURNING id",
                (f"notify:{event_id}",),
            ).fetchone()[0]
        self.assertEqual(self.repo.purge_media(10, self.media_id(10, message, "only"))[1], 1)
        self.assertEqual(
            self.rows("SELECT status,error_code,dedupe FROM archive_tasks WHERE id=?", task),
            [("uncertain", "notification_uncertain", None)],
        )

    def test_transaction_rolls_back_receipt_snapshots_index_and_jobs_together(self):
        message = self.ingest(body="Caption", media=[self.photo("retry")], archived=True)
        media_id = self.media_id(10, message, "retry")
        before = self.rows("SELECT payload,content_hash FROM archive_versions WHERE message_id=?", message)
        self.repo.db.execute("""
            CREATE TEMP TRIGGER fail_removal BEFORE DELETE ON main.archive_media
            BEGIN SELECT RAISE(ABORT,'synthetic removal error'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic removal error"):
            self.repo.purge_media(10, media_id)
        self.assertIsNotNone(self.repo.media(10, media_id))
        self.assertEqual(
            self.rows("SELECT payload,content_hash FROM archive_versions WHERE message_id=?", message), before
        )
        self.assertEqual(self.rows("SELECT 1 FROM archive_media_removals"), [])
        self.assertEqual(
            self.rows(
                "SELECT count(*) FROM archive_search WHERE archive_search MATCH 'picture' AND message_id=?", message
            ),
            [(1,)],
        )

    def test_replay_after_reconnect_original_edit_or_nested_reply_never_recreates_media(self):
        selected = self.photo("same-identity", filename="GoneMarker.jpg")
        record = self.ingest(at=100, body="Caption", media=[selected], archived=True)
        self.repo.purge_media(10, self.media_id(10, record, "same-identity"))
        self.repo.save_connection("reconnected", 10, True, {"can_reply": True})
        payload = {
            "body": "Caption",
            "media": [selected | {"file_id": "rotated"}],
            "protected": False,
            "ephemeral": False,
        }
        kwargs = dict(
            owner_id=10,
            connection_id="reconnected",
            source_chat_id=30,
            title="Chat",
            username="",
            telegram_id=1,
            sent_at=100,
            changed_at=100,
            outgoing=False,
            sender_id=30,
            media_group=None,
            payload=payload,
        )
        self.assertEqual(self.repo.ingest(**kwargs), record)
        self.assertEqual(self.repo.ingest(**(kwargs | {"captured_from_reply": True})), record)
        self.assertIsNone(self.repo.ingest(**(kwargs | {"changed_at": 210, "payload": payload | {"body": ""}})))
        self.assertEqual(
            self.repo.ingest(
                **(
                    kwargs
                    | {
                        "changed_at": 220,
                        "payload": payload | {"body": "New caption", "media": [selected, self.photo("new")]},
                    }
                )
            ),
            record,
        )
        self.assertEqual(self.rows("SELECT unique_id FROM archive_media WHERE message_id=?", record), [("new",)])
        self.assertEqual(
            self.rows(
                "SELECT count(*) FROM archive_search WHERE archive_search MATCH 'GoneMarker' AND message_id=?", record
            ),
            [(0,)],
        )
        # Only the selected owner/message/item is denied; same source file in a different peer is valid.
        another = self.repo.ingest(**(kwargs | {"source_chat_id": 31}))
        self.assertNotEqual(another, record)
        self.assertEqual(
            self.rows("SELECT unique_id FROM archive_media WHERE message_id=?", another), [("same-identity",)]
        )
        self.assertEqual(
            self.rows("SELECT owner_id,typeof(token),length(token) FROM archive_media_removals"), [(10, "blob", 32)]
        )
        with self.assertRaisesRegex(MigrationRefused, "erasure"):
            LegacyArchive(self.repo.db).inventory(10)
        LegacyArchive(self.repo.db).inventory(20)

    def test_pending_copy_cache_grants_and_jobs_retired_without_spoofing_uncertain_deliveries(self):
        message = self.ingest(media=[self.photo("a"), self.photo("b")], archived=True)
        a, b = (self.media_id(10, message, uid) for uid in ("a", "b"))
        with self.repo.db:
            self.repo.db.execute("INSERT INTO archive_media_cache VALUES (?,?,?,1)", (a, 4, 0))
            self.repo.db.executemany(
                "INSERT INTO archive_vault_copies(owner_id,media_id,chat_id,telegram_id) VALUES (10,?,555,?)",
                [(a, 1), (b, 2)],
            )
            self.repo._enqueue(10, "send_media", {"media_id": a}, "selected")
            uncertain = self.repo._enqueue(10, "send_media", {"media_id": a}, "receipt")
            self.repo.db.execute("UPDATE archive_tasks SET status='uncertain' WHERE id=?", (uncertain,))
            self.repo._enqueue(10, "send_media", {"media_id": b}, "other")
        export = self.repo.request_export(10, {"chat_id": 0}, session_hash=None)
        self.assertTrue(self.repo.export_authorized(10, export))
        self.repo.purge_media(10, a)
        self.assertFalse(self.repo.export_authorized(10, export))
        self.assertEqual(self.rows("SELECT media_id FROM archive_media_cache WHERE media_id=?", a), [])
        self.assertEqual(
            self.rows("SELECT media_id,state FROM archive_vault_copies ORDER BY telegram_id"),
            [(a, "pending"), (b, "live")],
        )
        self.assertEqual(self.rows("SELECT status FROM archive_tasks WHERE id=?", uncertain), [("uncertain",)])
        self.assertEqual(self.rows("SELECT status FROM archive_tasks WHERE dedupe='other'"), [("pending",)])
        self.assertEqual(
            self.rows("SELECT status FROM archive_tasks WHERE error_code='record_removed' AND kind='send_media'"),
            [("done",)],
        )

    @unittest.skipUnless(find_spec("sqlcipher3"), "SQLCipher test dependency")
    def test_new_restore_keeps_scope_receipt_and_source_without_optional_table_still_migrates(self):
        from scripts.protected_migrate import _export
        from storage.cipher import SqlCipher
        from storage.keys import CoreKeys

        record = self.ingest(body="Kept", media=[self.photo("file-restore")], archived=True)
        self.repo.purge_media(10, self.media_id(10, record, "file-restore"))
        receipt = self.rows("SELECT token FROM archive_media_removals")[0][0]
        keys = CoreKeys(SqlCipher(os.urandom(32)), 1, os.urandom(32), 1, 1)
        for new in (True, False):
            if not new:
                self.repo.db.execute("DROP TABLE archive_media_removals")
                self.repo.db.commit()
            self.repo.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            target = self.root / f"protected-{new}.sqlite"
            self.assertGreater(_export(self.root / self.database_name, target, keys), 0)
            with closing(keys.cipher.open_existing(target, readonly=True)) as restored:
                if new:
                    self.assertEqual(
                        bytes(restored.execute("SELECT token FROM archive_media_removals").fetchone()[0]), receipt
                    )
                else:
                    self.assertIsNone(
                        restored.execute("SELECT 1 FROM sqlite_schema WHERE name='archive_media_removals'").fetchone()
                    )


class MediaErasureHttpTests(MediaFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = TestClient(TestServer(create_web_app(self.service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        auth = await (await self.client.post("/api/auth", json={"init_data": signed_data(self.settings.token)})).json()
        self.headers = {"Authorization": "Bearer " + auth["token"], "X-CSRF-Token": auth["csrf"]}

    async def test_session_revoked_while_waiting_for_owner_lock_keeps_media(self):
        record = self.ingest(media=[self.photo("revoked")], archived=True)
        media_id = self.media_id(10, record, "revoked")
        # A marker confirms the handler reached the lock after parsing the authenticated body.
        reached = asyncio.Event()
        release = asyncio.Event()

        class TestOwnerLock:
            async def __aenter__(inner):
                reached.set()
                await release.wait()

            async def __aexit__(inner, *errors):
                pass

        with patch.object(self.service, "owner_lock", return_value=TestOwnerLock()):
            pending = asyncio.create_task(
                self.client.post(
                    f"/api/media/{media_id}/delete", headers=self.headers, json={"confirmation": "delete_media"}
                )
            )
            try:
                await asyncio.wait_for(reached.wait(), 3)
                with self.repo.db:
                    self.repo.db.execute("DELETE FROM archive_sessions WHERE owner_id=10")
            finally:
                release.set()
            self.assertEqual((await pending).status, 401)
        self.assertIsNotNone(self.repo.media(10, media_id))

    async def test_real_mutation_requires_scope_csrf_confirmation_and_refreshes_both_apis(self):
        selected = self.ingest(body="Keep caption", media=[self.photo("selected")], archived=True)
        other = self.ingest(owner=20, body="", media=[self.photo("same")], archived=True)
        hidden = self.ingest(telegram_id=3, body="", media=[self.photo("hidden")])
        own_id = self.media_id(10, selected, "selected")

        async def erase(media_id, body=None, headers=None):
            return await self.client.post(
                f"/api/media/{media_id}/delete",
                json={"confirmation": "delete_media"} if body is None else body,
                headers=self.headers if headers is None else headers,
            )

        self.assertIn((await erase(own_id, headers={})).status, (401, 403))
        self.assertEqual((await erase(own_id, headers={"Authorization": self.headers["Authorization"]})).status, 403)
        for invalid in ({}, {"confirmation": "delete_event"}, {"confirmation": "delete_media", "owner": 20}):
            self.assertEqual((await erase(own_id, invalid)).status, 400)
        for invalid_id in (self.media_id(20, other, "same"), self.media_id(10, hidden, "hidden"), "0" * 32):
            self.assertEqual((await erase(invalid_id)).status, 404)
        self.assertIsNotNone(self.repo.media(10, own_id))
        response = await erase(own_id)
        self.assertEqual((response.status, await response.json()), (200, {"ok": True, "events_removed": 0}))
        self.assertEqual((await erase(own_id)).status, 404)
        for url in (f"/api/media/{own_id}/file", f"/api/media/{own_id}/preview"):
            self.assertEqual((await self.client.get(url, headers=self.headers)).status, 404)
        for url in (f"/api/messages/{selected}", "/api/gallery", "/api/events"):
            response = await self.client.get(url, headers=self.headers)
            self.assertEqual(response.status, 200)
            result = json.dumps(await response.json())
            self.assertNotIn(own_id, result)
            if url != "/api/gallery":
                self.assertIn("Keep caption", result)
