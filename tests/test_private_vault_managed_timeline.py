"""Loopback managed reads with a physically separate synthetic erasure witness."""

import asyncio
import json
import secrets
import tempfile
import unittest
from contextlib import contextmanager
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from aiohttp import ClientTimeout
from aiohttp.test_utils import TestClient, TestServer

from archive import telegram_identity as telegram
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_http_access import PRIVATE_VAULT_HTTP_ACCESS
from archive.private_vault_paired_http import PairedPrivateVaultWeb
from archive.private_vault_read import TIMELINE_FORMAT
from archive.private_vault_read_http import TIMELINE_PATH, private_vault_managed_timeline_routes
from archive.web import create_web_app
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.erasure_authority import ErasureIntent, SQLiteErasureWitness
from prototypes.private_vault.timeline_read_adapter import SQLiteManagedCiphertextHistory
from tests.private_vault_read_fixture import CiphertextReadFixture, record_id
from tests.test_private_vault_read_http import FIRST, SECOND, public_recipient


class ManagedCiphertextTimelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if find_spec("cryptography") is None:
            self.skipTest("cryptography is not installed")
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source, witness = root / "archive", root / "journal"
        for directory in (source, witness):
            directory.mkdir(mode=0o700)
        self.fx = CiphertextReadFixture(source)
        self.addCleanup(self.fx.close)
        self.enterContext(patch.dict(telegram._PUBLIC_KEYS, self.fx.pin, clear=True))
        self.witness = SQLiteErasureWitness(witness, source, lineage=uuid4().hex, authority_key=secrets.token_bytes(32))
        self.witness.bootstrap_stopped(self.fx.vault_db, author_key=self.fx.author_key)
        self.objects = CiphertextFiles(source / "objects")
        with self.witness.fence() as genesis:
            self.expected = genesis.checkpoint
        self.managed = SQLiteManagedCiphertextHistory(
            self.fx.history, witness=self.witness, expected_erasure=lambda: self.expected
        )
        self.fx.seed(FIRST, public_recipient(), "age1pq1" + "q" * 1952)
        self.fx.seed(SECOND, public_recipient(), "age1pq1" + "p" * 1952)
        self.sessions = {scope["owner_id"]: self.fx.session(scope["owner_id"]) for scope in (FIRST, SECOND)}
        self.client = await self.open_client(self.app())

    def app(self, views=None):
        app = create_web_app(self.fx.service, paired_vault=PairedPrivateVaultWeb(self.fx.enrollment))
        app.add_routes(private_vault_managed_timeline_routes(app[PRIVATE_VAULT_HTTP_ACCESS], views or self.managed))
        return app

    async def open_client(self, app):
        client = TestClient(TestServer(app), timeout=ClientTimeout(total=10))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    async def page(self, *, status=200, client=None, context=None, **extra):
        client, context = client or self.client, context or FIRST
        session = self.sessions[context["owner_id"]]
        headers = {"Authorization": f"Bearer {session['token']}", "X-CSRF-Token": session["csrf"]}
        payload = {
            "protocol": TIMELINE_FORMAT,
            "init_data": session["init_data"],
            "vault_id": context["vault_id"],
            "key_epoch": context["key_epoch"],
            "cursor": None,
            "limit": 1,
        } | extra
        async with client.post(TIMELINE_PATH, headers=headers, json=payload) as response:
            result = await response.json()
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            if status != 200:
                self.assertNotIn("records", result)
            return result

    def intent(self, *, cutoff=None, sender=None):
        if sender is None:
            return ErasureIntent(
                uuid4().hex, self.expected.sequence, "expiry-through", self.fx.now if cutoff is None else cutoff
            )
        authors = AuthorLedger(self.fx.vault_db, self.fx.author_key)
        return ErasureIntent(
            uuid4().hex, self.expected.sequence, "author-optout", self.fx.now, authors.exclusion(sender), 0
        )

    def apply(self, intent):
        return self.witness.apply_stopped(
            self.witness.sign(intent), self.fx.vault_db, self.objects, author_key=self.fx.author_key, now=self.fx.now
        ).checkpoint

    def row(self, ref):
        return tuple(
            self.fx.vault_db.execute(
                "SELECT * FROM private_vault_records_v2 WHERE (vault_id,record_id)=(?,?)", (ref.vault_id, ref.record_id)
            ).fetchone()
        )

    def reintroduce(self, row):
        with self.fx.vault_db:
            self.fx.vault_db.execute("INSERT INTO private_vault_records_v2 VALUES (?,?,?,?,?,?,?,?)", row)

    async def test_true_http_uses_one_verified_chain_and_never_uses_legacy_fallback(self):
        self.fx.add(FIRST["owner_id"], record_id(1), "Synthetic retained ciphertext")
        with patch.object(self.witness, "_load", wraps=self.witness._load) as verify:
            result = await self.page()
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(
            set(result), {"format", "owner_id", "vault_id", "key_epoch", "cursor", "next_cursor", "records"}
        )
        self.assertEqual(result["records"][0]["ref"]["record_id"], record_id(1))
        self.assertNotIn("Synthetic retained ciphertext", json.dumps(result))
        self.assertNotIn("witness", json.dumps(result))
        await self.page(client=await self.open_client(self.fx.app()), status=403)
        await self.page(client=await self.open_client(self.fx.app(mounted=False)), status=404)

    async def test_expiry_only_checkpoint_invalidates_cursor_and_stale_external_pin(self):
        for number in (1, 2):
            self.fx.add(FIRST["owner_id"], record_id(number), f"Synthetic retained record {number}")
        cursor = (await self.page())["next_cursor"]
        self.assertIsNotNone(cursor)
        with self.witness.fence() as before:
            previous_author = before.author_checkpoint
        new = self.apply(self.intent(cutoff=self.fx.now - 10))
        with self.witness.fence(expected=new) as after:
            self.assertEqual(after.author_checkpoint, previous_author)
        await self.page(cursor=cursor, status=403)
        self.expected = new
        await self.page(cursor=cursor, status=400)
        self.assertEqual(len((await self.page(limit=32))["records"]), 2)

    async def test_same_marker_erased_lookahead_is_denied_without_affecting_other_owner(self):
        self.fx.add(FIRST["owner_id"], record_id(1), "Retained body", author=1001)
        removed = self.fx.add(FIRST["owner_id"], record_id(2), "Erased body", author=1002)
        self.fx.add(SECOND["owner_id"], record_id(1), "Other account body", author=2001)
        resurrected = self.row(removed.ref)
        self.expected = self.apply(self.intent(sender=1002))
        self.assertEqual(len((await self.page())["records"]), 1)
        self.reintroduce(resurrected)
        await self.page(status=403)  # Even though the erased row was only the continuation lookahead.
        self.assertEqual(len((await self.page(context=SECOND))["records"]), 1)

    async def test_witness_expiry_survives_reader_clock_rollback(self):
        removed = self.fx.add(FIRST["owner_id"], record_id(1), "Expired ciphertext", born=self.fx.now - 620)
        resurrected = self.row(removed.ref)
        self.expected = self.apply(self.intent(cutoff=self.fx.now - 10))
        self.assertIsNone(
            self.fx.vault_db.execute(
                "SELECT 1 FROM private_vault_records_v2 WHERE record_id=?", (removed.ref.record_id,)
            ).fetchone()
        )
        self.reintroduce(resurrected)
        with self.managed.view(FIRST["owner_id"]) as view:
            scope = view.scope(FIRST["owner_id"])
            with self.assertRaisesRegex(VaultAccessDenied, "witnessed erasure policy"):
                await view.read(scope, after="", limit=1, now=removed.ref.expires_at - 1)

    async def test_erasure_between_query_and_response_aborts_without_leaking_ciphertext(self):
        self.fx.add(FIRST["owner_id"], record_id(1), "Fetched before an erasure")
        fetched, continue_ = asyncio.Event(), asyncio.Event()

        class DeferredViews:
            @contextmanager
            def view(_, owner):
                with self.managed.view(owner) as inner:

                    class HeldPage:
                        scope = inner.scope

                        async def read(_, scope, **options):
                            rows = await inner.read(scope, **options)
                            fetched.set()
                            await continue_.wait()
                            return rows

                    yield HeldPage()

        client = await self.open_client(self.app(DeferredViews()))
        pending = asyncio.create_task(self.page(client=client, status=403))
        try:
            await asyncio.wait_for(fetched.wait(), timeout=3)
            # If the page held a witness lock across the await, this could not commit.
            self.assertIsNone(self.witness.enqueue(self.witness.sign(self.intent())))
        finally:
            continue_.set()
        await pending
