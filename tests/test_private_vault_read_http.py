"""Actual aiohttp session, identity and ciphertext page regression tests."""

import asyncio
import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientTimeout
from aiohttp.test_utils import TestClient, TestServer

from archive import telegram_identity as telegram
from archive.auth import token_hash
from archive.private_vault_read import TIMELINE_FORMAT
from archive.private_vault_read_http import TIMELINE_PATH
from tests.private_vault_read_fixture import CiphertextReadFixture, record_id

FIRST = {"owner_id": 1, "vault_id": "79b07f147695460590114e019b31f4c7", "key_epoch": 1}
SECOND = {"owner_id": 2, "vault_id": "cee948e4ca87438fb396807ec7d33593", "key_epoch": 1}


def public_recipient() -> str:
    from base64 import urlsafe_b64encode

    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    encoded = urlsafe_b64encode(X25519PrivateKey.generate().public_key().public_bytes_raw()).decode().rstrip("=")
    return "hpke-x25519-v1:" + encoded


class CiphertextReadHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if find_spec("cryptography") is None:
            self.skipTest("cryptography is not installed")
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.fx = CiphertextReadFixture(root)
        self.addCleanup(self.fx.close)
        self.enterContext(patch.dict(telegram._PUBLIC_KEYS, self.fx.pin, clear=True))
        self.fx.seed(FIRST, public_recipient(), "age1pq1" + "q" * 1952)
        self.fx.seed(SECOND, public_recipient(), "age1pq1" + "p" * 1952)
        self.first = self.fx.session(FIRST["owner_id"])
        self.second = self.fx.session(SECOND["owner_id"])
        self.client = await self.open_client(self.fx.app())

    async def open_client(self, app):
        client = TestClient(TestServer(app), timeout=ClientTimeout(total=10))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    @staticmethod
    def headers(session):
        return {"Authorization": f"Bearer {session['token']}", "X-CSRF-Token": session["csrf"]}

    async def page(self, *, client=None, context=None, session=None, status=200, **extra):
        client = client or self.client
        context = context or FIRST
        session = session or self.first
        payload = {
            "protocol": TIMELINE_FORMAT,
            "init_data": session["init_data"],
            "vault_id": context["vault_id"],
            "key_epoch": context["key_epoch"],
            "cursor": None,
            "limit": 1,
        } | extra
        async with client.post(TIMELINE_PATH, headers=self.headers(session), json=payload) as response:
            result = await response.json()
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            if status != 200:
                self.assertNotIn("records", result)
            return result

    async def test_default_route_and_unknown_request_fields_are_absent(self):
        normal = await self.open_client(self.fx.app(mounted=False))
        await self.page(client=normal, status=404)
        await self.page(status=400, search="plaintext query")
        await self.page(status=400, owner_id=SECOND["owner_id"])
        await self.page(status=400, limit=33)
        await self.page(status=400, limit=True)
        await self.page(status=401, init_data=self.fx.assertion(FIRST["owner_id"], age=301))
        await self.page(status=401, init_data=self.fx.assertion(SECOND["owner_id"]))
        await self.page(context=SECOND, status=403)
        await self.page(status=403, key_epoch=2)
        async with self.client.get(TIMELINE_PATH, headers=self.headers(self.first)) as response:
            self.assertEqual(response.status, 405)

    async def test_a_single_recipient_vault_does_not_use_paired_read(self):
        owner = {"owner_id": 3, "vault_id": record_id(9), "key_epoch": 1}
        self.fx.seed(owner, public_recipient(), None)
        await self.page(context=owner, session=self.fx.session(3), status=403)
        async with self.client.post(
            "/api/private-vault/v1/timeline/page", headers=self.headers(self.first)
        ) as response:
            self.assertEqual(response.status, 404)

    async def test_page_contains_only_live_ciphertext_from_paused_owner(self):
        self.fx.add(FIRST["owner_id"], record_id(1), "Synthetic retained body")
        self.fx.add(FIRST["owner_id"], record_id(2), "Synthetic expired body", born=self.fx.now - 880)
        self.fx.add(FIRST["owner_id"], record_id(3), "Second retained body")
        self.fx.add(SECOND["owner_id"], record_id(1), "Sibling owner body")
        self.fx.vault_db.execute("UPDATE private_vaults SET capture_enabled=0,consent_epoch=2 WHERE owner_id=?", (1,))
        self.fx.vault_db.commit()

        page = await self.page()
        self.assertEqual(set(page), {"format", "owner_id", "vault_id", "key_epoch", "cursor", "next_cursor", "records"})
        self.assertEqual(page["format"], TIMELINE_FORMAT)
        (row,) = page["records"]
        self.assertEqual(set(row), {"ref", "ciphertext"})
        self.assertEqual(row["ref"]["record_id"], record_id(1))
        self.assertEqual(row["ref"]["consent_epoch"], 1)
        self.assertNotIn("Synthetic retained body", json.dumps(page))
        self.assertNotIn("file_id", json.dumps(page))
        self.assertNotIn("filename", json.dumps(page))
        cursor = page["next_cursor"]
        self.assertRegex(cursor, r"^[A-Za-z0-9_-]{32}$")
        self.assertNotIn(record_id(1), cursor)
        second_page = await self.page(cursor=cursor)
        self.assertEqual(second_page["records"][0]["ref"]["record_id"], record_id(3))
        self.assertIsNone(second_page["next_cursor"])
        self.assertEqual((await self.page(cursor=cursor))["records"], second_page["records"])
        await self.page(cursor=("2" if cursor[0] != "2" else "3") + cursor[1:], status=400)
        await self.page(context=SECOND, session=self.second, cursor=cursor, status=400)
        await self.page(session=self.fx.session(FIRST["owner_id"]), cursor=cursor, status=400)

    async def test_byte_budget_stops_between_records_and_does_not_skip_the_next_one(self):
        for number in range(1, 10):
            self.fx.add(FIRST["owner_id"], record_id(number), "x" * 52_000, update_id=number)
        first = await self.page(limit=32)
        self.assertGreater(len(first["records"]), 0)
        self.assertLess(len(first["records"]), 9)
        self.assertLessEqual(sum(len(row["ciphertext"]) for row in first["records"]), 512 * 1024)
        second = await self.page(limit=32, cursor=first["next_cursor"])
        self.assertEqual(
            [row["ref"]["record_id"] for row in [*first["records"], *second["records"]]],
            [record_id(number) for number in range(1, 10)],
        )
        self.assertIsNone(second["next_cursor"])

    async def test_author_erasure_and_stale_authority_discard_existing_continuations(self):
        self.fx.add(FIRST["owner_id"], record_id(1), "Retained body", author=1001)
        self.fx.add(FIRST["owner_id"], record_id(2), "Erased body", author=1002)
        cursor = (await self.page())["next_cursor"]
        receipt = self.fx.vault.change_author_policy(1002, excluded=True, expected_revision=0, now=self.fx.now)
        self.assertEqual(receipt.removed_records, 1)
        # Keep the independent authority on the previous head until the fixture acknowledges the change.
        await self.page(cursor=cursor, status=403)
        self.fx.authority = self.fx.vault.author_checkpoint()
        await self.page(cursor=cursor, status=400)
        page = await self.page(limit=32)
        self.assertEqual([row["ref"]["record_id"] for row in page["records"]], [record_id(1)])

    async def test_revocation_after_query_cannot_publish_the_old_page(self):
        self.fx.add(FIRST["owner_id"], record_id(1), "Fetched but no longer authorized")
        received, release = asyncio.Event(), asyncio.Event()

        class HeldHistory:
            def scope(_, owner_id):
                return self.fx.history.scope(owner_id)

            async def read(_, scope, **options):
                rows = await self.fx.history.read(scope, **options)
                received.set()
                await release.wait()
                return rows

        client = await self.open_client(self.fx.app(history=HeldHistory()))
        pending = asyncio.create_task(self.page(client=client, status=401))
        try:
            await asyncio.wait_for(received.wait(), 3)
            async with client.post("/api/lock", headers=self.headers(self.first)) as response:
                self.assertEqual(response.status, 200)
        finally:
            release.set()
        await pending
        async with self.client.post(
            "/api/pin", headers=self.headers(self.first), json={"current_pin": "", "new_pin": "123456"}
        ) as response:
            self.assertEqual(response.status, 200)
        async with self.client.post("/api/lock", headers=self.headers(self.first)) as response:
            self.assertEqual(response.status, 200)
        await self.page(status=423)
        self.fx.service.repository.db.execute(
            "UPDATE archive_sessions SET expires_at=0 WHERE token_hash=?", (token_hash(self.first["token"]),)
        )
        self.fx.service.repository.db.commit()
        await self.page(status=401)
