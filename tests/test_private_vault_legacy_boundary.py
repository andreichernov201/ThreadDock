"""The legacy management interfaces must not claim to manage a Private Vault."""

import asyncio
import json
import sqlite3
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import make_mocked_request

from archive.private_vault import VaultKeyPair, key_fingerprint
from archive.private_vault_default import COHORT, ROUTING_STARTED, VAULT_STARTED, default_ingress
from archive.private_vault_paired_http import PairedPrivateVaultWeb
from archive.private_vault_pairs import PairAnswers, PairedVaultEnrollment
from archive.web import create_web_app
from core import texts as T
from core.errors import MediaError
from handlers.archive import archive_command
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from tests.test_archive import ArchiveFixture
from tests.test_private_vault_enrollment import FixtureSealer, session
from tests.test_private_vault_paired_http import KEYS

LEGACY, NEIGHBOR, PAUSED, PRIVATE = 10, 20, 30, 40
ACTIONS = {
    "/api/delete-me": {"confirmation": "delete_archive"},
    "/api/history/delete": {"confirmation": "clear_history"},
    "/api/stats/delete": {"confirmation": "reset_statistics"},
    "/api/export": {"format": "json"},
}


class LegacyBoundaryTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        for owner in (PAUSED, PRIVATE):
            self.repo.ensure_owner(owner)
        # A legacy export initiated before the cutover by an account with no
        # old archive must not later report an empty legacy export as success.
        self.old_export = self.repo.request_export(PAUSED, {"format": "json"}, session_hash=None)
        self.service._ingress = default_ingress(self.repo.db)
        self.app = create_web_app(self.service)
        self.app.freeze()
        self.sessions = {owner: self.repo.create_session(owner, 3600) for owner in (LEGACY, NEIGHBOR, PAUSED, PRIVATE)}

    async def request(self, owner, path, body, *, app=None, bad_csrf=False):
        app = self.app if app is None else app
        token, csrf = self.sessions[owner]
        headers = {
            "Authorization": "Bearer " + token,
            "X-CSRF-Token": "wrong" if bad_csrf else csrf,
            "Content-Type": "application/json",
        }
        request = make_mocked_request("POST", path, headers=headers, app=app)
        request._read_bytes = json.dumps(body).encode()
        match = await app.router.resolve(request)
        request._match_info = match
        match.add_app(app)
        return await app.middlewares[0](request, match.handler)

    def assert_rejected(self, response):
        self.assertEqual(response.status, 400)
        result = json.loads(response.body)
        self.assertEqual(result["message_key"], "private_archive_legacy_only")
        self.assertNotIn("ok", result)
        self.assertNotIn("task_id", result)

    async def test_unprepared_owner_cannot_get_a_delete_or_export_receipt(self):
        self.assertFalse(self.service.legacy_archive_available(PAUSED))
        before = list(self.repo.db.iterdump())
        for path, body in ACTIONS.items():
            with self.subTest(path=path):
                self.assert_rejected(await self.request(PAUSED, path, body))
        self.assertEqual(list(self.repo.db.iterdump()), before)
        self.assertEqual(
            (await self.request(PAUSED, "/api/delete-me", ACTIONS["/api/delete-me"], bad_csrf=True)).status, 403
        )

    async def test_enrolled_owner_has_no_legacy_success_and_pair_is_unchanged(self):
        self.database.set_state(VAULT_STARTED, "prepared")
        with closing(sqlite3.connect(":memory:")) as vault_db:
            vault_db.executescript(EXPERIMENT_SCHEMA)
            store = SQLiteVaultStore(vault_db)
            record, attachment = FixtureSealer(), FixtureSealer()
            enrollment = PairedVaultEnrollment(store, record, attachment)
            now = int(time.time())
            actor = session(PRIVATE, now=now)
            pair = VaultKeyPair(record_key=KEYS["record"], attachment_key=KEYS["attachment"])
            challenge = enrollment.begin_enrollment(actor, pair, now=now)
            proof = enrollment.confirm(
                actor,
                challenge.ref.scope.challenge_id,
                "enroll",
                PairAnswers(
                    record=record.payloads[challenge.record_ciphertext]["answer"],
                    attachment=attachment.payloads[challenge.attachment_ciphertext]["answer"],
                ),
                now=now,
            )
            state = enrollment.set_capture(
                actor, expected_epoch=0, enabled=True, retention_seconds=3600, proof_id=proof.challenge_id, now=now
            )
            with vault_db:
                vault_db.execute(
                    "INSERT INTO private_vault_records_v2 VALUES (?,?,?,?,?,?,?,?)",
                    (
                        state.vault_id,
                        "a" * 32,
                        state.key_epoch,
                        state.consent_epoch,
                        key_fingerprint(pair.record_key),
                        now + 3600,
                        b"opaque fixture bytes",
                        None,
                    ),
                )
            paired_app = create_web_app(self.service, paired_vault=PairedPrivateVaultWeb(enrollment))
            paired_app.freeze()
            vault_before = list(vault_db.iterdump())
            legacy_before = list(self.repo.db.iterdump())
            for path, body in ACTIONS.items():
                with self.subTest(path=path):
                    self.assert_rejected(await self.request(PRIVATE, path, body, app=paired_app))
            self.assertEqual(list(vault_db.iterdump()), vault_before)
            self.assertEqual(list(self.repo.db.iterdump()), legacy_before)
            self.assertTrue(store.paired_status(PRIVATE).capture_enabled)

    async def test_legacy_owner_can_export_clear_and_delete_without_touching_neighbor(self):
        first = self.ingest(owner=LEGACY, archived=True)
        neighbor = self.ingest(owner=NEIGHBOR, archived=True)
        exported = await self.request(LEGACY, "/api/export", ACTIONS["/api/export"])
        self.assertEqual(exported.status, 202)
        self.assertTrue(self.repo.export_authorized(LEGACY, json.loads(exported.body)["task_id"]))
        cleared = await self.request(LEGACY, "/api/history/delete", ACTIONS["/api/history/delete"])
        self.assertEqual(cleared.status, 200)
        self.assertIsNone(self.repo.message(LEGACY, first))
        self.assertIsNotNone(self.repo.message(NEIGHBOR, neighbor))
        self.assertEqual((await self.request(LEGACY, "/api/stats/delete", ACTIONS["/api/stats/delete"])).status, 200)
        another = self.ingest(owner=LEGACY, telegram_id=5, archived=True)
        self.assertEqual((await self.request(LEGACY, "/api/delete-me", ACTIONS["/api/delete-me"])).status, 200)
        self.assertIsNone(self.repo.message(LEGACY, another))
        self.assertIsNotNone(self.repo.message(NEIGHBOR, neighbor))
        self.assertIsNone(self.repo.session(self.sessions[LEGACY][0]))

    async def test_corrupt_or_missing_policy_denies_legacy_actions(self):
        self.assertTrue(self.service.legacy_archive_available(LEGACY))
        self.database.set_state(COHORT, "not-json")
        for path, body in ACTIONS.items():
            with self.subTest(path=path):
                self.assert_rejected(await self.request(LEGACY, path, body))
        with self.repo.db:
            self.repo.db.execute("DELETE FROM state WHERE key IN (?,?)", (COHORT, ROUTING_STARTED))
        for path, body in ACTIONS.items():
            with self.subTest(path=path):
                self.assert_rejected(await self.request(LEGACY, path, body))

    async def test_deletion_rechecks_mode_after_waiting_for_owner_lock(self):
        own = self.ingest(owner=LEGACY, archived=True)
        lock = self.service.owner_lock(LEGACY)
        async with lock:
            with patch.object(self.service, "owner_lock", return_value=lock) as waiting:
                task = asyncio.create_task(self.request(LEGACY, "/api/delete-me", ACTIONS["/api/delete-me"]))
                self.addAsyncCleanup(self._cancel, task)
                await asyncio.sleep(0)
                waiting.assert_called_once_with(LEGACY)
                self.assertFalse(task.done())
                self.database.set_state(COHORT, "[10,20,30]")
        self.assert_rejected(await task)
        self.assertIsNotNone(self.repo.message(LEGACY, own))

    @staticmethod
    async def _cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_pending_legacy_export_is_not_started_after_routing_changes(self):
        task = self.repo.task(PAUSED, self.old_export)
        with patch.object(self.service, "_pack_and_deliver", new_callable=AsyncMock) as deliver:
            with self.assertRaises(MediaError) as raised:
                await self.service._export(task, self.repo.owner(PAUSED))
            self.assertEqual(raised.exception.code, "export_invalidated")
            deliver.assert_not_awaited()

    async def test_commands_in_both_languages_do_not_offer_legacy_delete_or_export_for_new_owners(self):
        app = SimpleNamespace(archive=self.service)
        before = list(self.repo.db.iterdump())
        for owner in (PAUSED, PRIVATE):
            for language in ("ru", "en"):
                for command in ("/delete_me", "/export csv"):
                    message = SimpleNamespace(
                        from_user=SimpleNamespace(id=owner, is_bot=False, language_code=language),
                        text=command,
                        answer=AsyncMock(),
                    )
                    with self.subTest(owner=owner, language=language, command=command), T.use_language(language):
                        await archive_command(message, app)
                        message.answer.assert_awaited_once()
                        self.assertEqual(
                            message.answer.await_args.args[0], T.text("ARCHIVE_REPOSITORY_PRIVATE_LEGACY_ONLY")
                        )
        self.assertEqual(list(self.repo.db.iterdump()), before)
        for command, expected in (
            ("/delete_me", "HANDLERS_ARCHIVE_DELETE_NO_WEB"),
            ("/export csv", "HANDLERS_ARCHIVE_EXPORT_QUEUED"),
        ):
            message = SimpleNamespace(
                from_user=SimpleNamespace(id=LEGACY, is_bot=False, language_code="ru"),
                text=command,
                answer=AsyncMock(),
            )
            with T.use_language("ru"):
                await archive_command(message, app)
                self.assertEqual(message.answer.await_args.args[0], T.text(expected))
