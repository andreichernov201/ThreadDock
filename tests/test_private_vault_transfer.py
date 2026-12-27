"""The transfer status is owner-bound and does not change archive state."""

import sqlite3
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from archive.account_privacy import PENDING
from archive.private_vault_candidate import CandidateAssets, PrivateVaultCandidateWeb
from archive.private_vault_paired_http import PairedPrivateVaultWeb
from archive.private_vault_pairs import PairedVaultEnrollment
from archive.private_vault_transfer import PROTOCOL, STATUS_PATH
from archive.telegram_identity import TelegramEnvironment, TelegramIdentity, TelegramIdentityError
from archive.web import create_web_app
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from tests.test_archive import ArchiveFixture, signed_data
from tests.test_private_vault_enrollment import FixtureSealer


class TransferStatusTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        vault = self.enterContext(closing(sqlite3.connect(":memory:")))
        vault.executescript(EXPERIMENT_SCHEMA)
        store = SQLiteVaultStore(vault)
        self.service.vault_runtime = SimpleNamespace(service=self.service, db=vault, clear=None)
        self.vault = vault
        candidate = PrivateVaultCandidateWeb(
            CandidateAssets(b"", b"", b"", ""), SimpleNamespace(view=lambda _: None), None
        )
        wiring = PairedPrivateVaultWeb(PairedVaultEnrollment(store, FixtureSealer(), FixtureSealer()))
        self.client = TestClient(
            TestServer(create_web_app(self.service, paired_vault=wiring, vault_candidate=candidate))
        )
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()
        self.init_data = {owner: signed_data(self.settings.token, owner) for owner in (10, 20)}

        def synthetic(raw, *, bot_id, environment=TelegramEnvironment.PRODUCTION):
            for owner, assertion in self.init_data.items():
                if raw == assertion and environment is TelegramEnvironment.PRODUCTION:
                    return TelegramIdentity(bot_id, owner, int(time.time()), environment)
            raise TelegramIdentityError("Fixture signature rejected")

        self.enterContext(patch("archive.web.verify_telegram_identity", side_effect=synthetic))
        self.enterContext(patch("archive.private_vault_http_access.verify_telegram_identity", side_effect=synthetic))
        self.headers = {}
        for owner, init_data in self.init_data.items():
            async with self.client.post("/api/auth", json={"init_data": init_data}) as response:
                self.assertEqual(response.status, 200)
                login = await response.json()
            self.headers[owner] = {
                "Authorization": "Bearer " + login["token"],
                "X-CSRF-Token": login["csrf"],
            }

    async def request(self, owner=10, *, identity=None, expected=200, **extra):
        data = {"protocol": PROTOCOL, "init_data": self.init_data[identity or owner]} | extra
        async with self.client.post(STATUS_PATH, json=data, headers=self.headers[owner]) as response:
            self.assertEqual(response.status, expected)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return await response.json()

    async def test_old_history_with_empty_vault_reports_pending_only_to_owner(self):
        self.ingest(archived=True, body="Fixture private text")
        self.ingest(owner=20, archived=False)
        before = (list(self.repo.db.iterdump()), list(self.vault.iterdump()))

        self.assertEqual(await self.request(), {"status": "pending"})
        self.assertEqual(await self.request(20), {"status": "none"})
        await self.request(20, identity=10, expected=401)
        await self.request(20, owner_id=10, expected=400)
        self.assertEqual((list(self.repo.db.iterdump()), list(self.vault.iterdump())), before)

    async def test_pending_erasure_and_pin_are_enforced(self):
        self.ingest(archived=True)
        self.database.set_state(PENDING + "10", "1")
        await self.request(expected=409)
        self.assertEqual(await self.request(20), {"status": "none"})
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_owners SET pin_hash='fixture' WHERE owner_id=10")
            self.repo.db.execute("UPDATE archive_sessions SET unlocked_until=0 WHERE owner_id=10")
        await self.request(expected=423)

    async def test_receipt_not_presence_of_new_records_marks_completion(self):
        self.ingest(archived=True)
        vault_id = "00000000000040008000000000000001"
        with self.vault:
            self.vault.execute("INSERT INTO private_vaults(owner_id,vault_id) VALUES(10,?)", (vault_id,))
        self.assertEqual(await self.request(), {"status": "pending"})
        with self.vault:
            self.vault.execute("INSERT INTO private_vault_imports VALUES(?,zeroblob(32),zeroblob(32))", (vault_id,))
        self.assertEqual(await self.request(), {"status": "transferred"})
        self.assertEqual(await self.request(20), {"status": "none"})

    async def test_status_uses_separate_read_only_budget(self):
        from archive.private_vault_paired_http import PROTOCOL as PAIRED_PROTOCOL

        for _ in range(4):
            await self.request()
        await self.request(expected=429)
        async with self.client.post(
            "/api/private-vault/v2/status",
            json={"protocol": PAIRED_PROTOCOL, "init_data": self.init_data[10]},
            headers=self.headers[10],
        ) as response:
            self.assertEqual(response.status, 200)
