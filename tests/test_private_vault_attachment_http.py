"""Real loopback HTTP, pinned ciphertext and revocation without a production fixture."""

import asyncio
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import asdict
from importlib.util import find_spec
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from aiohttp import ClientPayloadError, ClientTimeout
from aiohttp.test_utils import TestClient, TestServer

from archive import telegram_identity as telegram
from archive.private_vault import AGE_MAGIC
from archive.private_vault_attachment_read import ATTACHMENT_STREAM_FORMAT, ATTACHMENT_STREAM_PATH
from prototypes.private_vault.erasure_authority import ErasureIntent
from tests.private_vault_attachment_fixture import MEDIA_FILENAME, AttachmentReadFixture
from tests.test_private_vault_read_http import FIRST, SECOND, public_recipient


class CiphertextAttachmentHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        if find_spec("cryptography") is None:
            self.skipTest("PyCA with HPKE is not installed")
        self.fx = AttachmentReadFixture(root)
        self.addCleanup(self.fx.close)
        self.enterContext(patch.dict(telegram._PUBLIC_KEYS, self.fx.pin, clear=True))
        self.fx.seed(FIRST, public_recipient(), "age1pq1" + "q" * 1952)
        self.fx.seed(SECOND, public_recipient(), "age1pq1" + "p" * 1952)
        self.first, self.second = self.fx.session(1), self.fx.session(2)
        self.parent, self.child = await self.fx.add_attachment(1)
        self.client = await self.open_client(self.fx.app())

    async def open_client(self, app):
        client = TestClient(TestServer(app), timeout=ClientTimeout(total=10))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    @staticmethod
    def headers(session):
        return {"Authorization": f"Bearer {session['token']}", "X-CSRF-Token": session["csrf"]}

    def request(self, *, client=None, session=None, headers=None, **extra):
        client = client or self.client
        session = session or self.first
        data = {
            "protocol": ATTACHMENT_STREAM_FORMAT,
            "init_data": session["init_data"],
            "parent_ref": asdict(self.parent),
            "attachment_ref": asdict(self.child),
        } | extra
        return client.post(ATTACHMENT_STREAM_PATH, json=data, headers=self.headers(session) | (headers or {}))

    async def refused(self, status, **request):
        async with self.request(**request) as response:
            self.assertEqual(response.status, status)
            self.assertNotEqual(response.content_type, "application/octet-stream")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertNotIn(MEDIA_FILENAME.encode(), await response.read())

    def saved(self):
        return self.fx.vault.get_attachment(1, self.child.record_id, now=self.fx.now)

    async def test_prepared_thumbnail_shares_attachment_read_permit_without_reading_original(self):
        from archive import private_thumbnail as thumb
        from archive.private_vault import HPKE_MAGIC

        def request(session):
            data = dict(
                protocol=thumb.FORMAT,
                init_data=session["init_data"],
                parent_ref=asdict(self.parent),
                attachment_ref=asdict(self.child),
            )
            return self.client.post(thumb.PATH, json=data, headers=self.headers(session))

        with patch.object(self.fx.files, "pinned", side_effect=AssertionError("full file accessed")):
            async with request(self.first) as response:
                self.assertEqual(response.status, 204)
            sealed = HPKE_MAGIC + b"x" * 100
            with self.fx.vault_db:
                self.fx.vault_db.execute(
                    "INSERT INTO private_vault_media_thumbs VALUES(?,?,?)",
                    (self.parent.vault_id, self.child.record_id, sealed),
                )
            async with request(self.first) as response:
                self.assertEqual((response.status, response.content_length), (200, len(sealed)))
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(await response.read(), sealed)
            async with request(self.second) as response:
                self.assertEqual(response.status, 403)
                self.assertNotIn(sealed, await response.read())

    async def test_exact_authorized_file_is_ciphertext_only_and_not_enabled_by_default(self):
        normal = await self.open_client(self.fx.app(mounted=False))
        await self.refused(404, client=normal)
        async with self.client.get(ATTACHMENT_STREAM_PATH, headers=self.headers(self.first)) as response:
            self.assertEqual(response.status, 405)
        with patch.object(self.fx.witness, "_load", wraps=self.fx.witness._load) as full_chain:
            body = await self.receive_exact_file()
            self.assertEqual(full_chain.call_count, 1)
        self.assertTrue(body.startswith(AGE_MAGIC))
        self.assertEqual(body, self.fx.files.path(self.saved()).read_bytes())
        self.assertNotIn(MEDIA_FILENAME.encode(), body)

    async def receive_exact_file(self):
        async with self.request() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.content_type, "application/octet-stream")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.content_length, self.saved().receipt.size)
            self.assertNotIn("Content-Disposition", response.headers)
            self.assertNotIn("Accept-Ranges", response.headers)
            self.assertNotIn("ETag", response.headers)
            return await response.read()

    async def test_wrong_owner_parent_slot_epoch_fingerprint_and_range_are_denied(self):
        await self.refused(403, session=self.second)
        await self.refused(401, init_data=self.second["init_data"])
        await self.refused(403, headers={"X-CSRF-Token": "synthetic-wrong-csrf"})
        await self.refused(400, headers={"Range": "bytes=0-63"})
        await self.refused(400, headers={"If-None-Match": "*"})
        await self.refused(400, path="private-objects/not-an-object.age")
        await self.refused(400, parent_ref=asdict(self.parent) | {"key_epoch": 2})
        other_parent, other_child = await self.fx.add_attachment(1, 2)
        await self.refused(403, parent_ref=asdict(other_parent))
        await self.refused(403, attachment_ref=asdict(other_child))
        await self.refused(403, attachment_ref=asdict(self.child) | {"recipient_fingerprint": "f" * 64})

    async def test_unmarked_expired_missing_and_corrupt_files_send_no_ciphertext(self):
        old_parent, old_child = await self.fx.add_attachment(1, 2, ordinary=False)
        expired_parent, expired_child = await self.fx.add_attachment(1, 3, born=self.fx.now - 700)
        for parent, child in ((old_parent, old_child), (expired_parent, expired_child)):
            await self.refused(403, parent_ref=asdict(parent), attachment_ref=asdict(child))
        path = self.fx.files.path(self.saved())
        old = path.read_bytes()
        path.write_bytes(old[:-1] + bytes((old[-1] ^ 1,)))
        await self.refused(403)
        path.unlink()
        await self.refused(403)

    async def test_managed_erasure_removes_the_marker_and_stale_witness_refuses(self):
        self.fx.erase_author(1)
        await self.refused(403)
        self.assertEqual(
            self.fx.vault_db.execute("SELECT count(*) FROM private_vault_ordinary_captures").fetchone()[0], 0
        )
        parent, child = await self.fx.add_attachment(2)
        self.fx.vault.change_author_policy(1, excluded=False, expected_revision=1, now=self.fx.now)
        self.fx.authority = self.fx.vault.author_checkpoint()
        await self.refused(403, session=self.second, parent_ref=asdict(parent), attachment_ref=asdict(child))

    async def test_matching_marker_cannot_resurrect_a_witnessed_author_attachment(self):
        db = self.fx.vault_db
        parent = tuple(db.execute("SELECT * FROM private_vault_records_v2").fetchone())
        child = tuple(db.execute("SELECT * FROM private_vault_attachments").fetchone())
        marker = tuple(db.execute("SELECT * FROM private_vault_ordinary_captures").fetchone())
        file = self.fx.files.path(self.saved())
        ciphertext = file.read_bytes()
        self.fx.erase_author(1)
        self.assertFalse(file.exists())
        with db:
            db.execute("INSERT INTO private_vault_records_v2 VALUES (?,?,?,?,?,?,?,?)", parent)
            db.execute("INSERT INTO private_vault_attachments VALUES (?,?,?,?,?,?,?,?,?)", child)
            db.execute("INSERT INTO private_vault_ordinary_captures VALUES (?,?)", marker)
        with file.open("xb") as stream:
            stream.write(ciphertext)
        with self.fx.witness.fence() as expected:
            expected.require_marker(db)
        self.assertIsNotNone(self.saved())
        await self.refused(403)

    async def test_unapplied_or_pending_independent_witness_refuses_even_unchanged_files(self):
        with self.fx.vault_db:
            self.fx.vault_db.execute("UPDATE private_vault_erasure_applied SET sequence=1")
        await self.refused(403)
        with self.fx.vault_db:
            self.fx.vault_db.execute("UPDATE private_vault_erasure_applied SET sequence=0")
        intent = ErasureIntent(uuid4().hex, 0, "expiry-through", self.fx.now - 30)
        self.fx.witness.enqueue(self.fx.witness.sign(intent))
        await self.refused(403)
        receipt = self.fx.witness.replay_stopped(
            self.fx.vault_db, self.fx.files, author_key=self.fx.author_key, now=self.fx.now
        )
        await self.refused(403)  # A newer witness is not automatically accepted as the caller's pinned checkpoint.
        self.fx.erasure_checkpoint = receipt.checkpoint
        async with self.request() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.read(), self.fx.files.path(self.saved()).read_bytes())

    async def held_transfer(self, *, action):
        entered, closed, resume = asyncio.Event(), asyncio.Event(), Event()
        pinned = self.fx.files.pinned
        loop = asyncio.get_running_loop()

        @contextmanager
        def hold_attachment(attachment):
            try:
                with pinned(attachment) as upstream:

                    class HeldCursor:
                        transfer = False

                        def read(self, size):
                            block = upstream.read(size)
                            if self.transfer:
                                loop.call_soon_threadsafe(entered.set)
                                if not resume.wait(5):
                                    raise TimeoutError("Fixture transfer did not resume")
                            return block

                        def rewind(self):
                            upstream.rewind()
                            self.transfer = True

                    yield HeldCursor()
            finally:
                closed.set()

        self.enterContext(patch.object(self.fx.files, "pinned", side_effect=hold_attachment))
        client = self.client
        response = await self.request(client=client)
        try:
            self.assertEqual(response.status, 200)
            await asyncio.wait_for(entered.wait(), 3)
            self.assertFalse(self.fx.vault_db.in_transaction)
            if action == "disconnect":
                response.close()
            elif action == "logout":
                async with client.post("/api/logout", headers=self.headers(self.first)) as revoked:
                    self.assertEqual(revoked.status, 200)
            else:
                # A pending independent erasure changes the read grant even before the archive changes.
                intent = ErasureIntent(uuid4().hex, 0, "expiry-through", self.fx.now - 30)
                self.fx.witness.enqueue(self.fx.witness.sign(intent))
        finally:
            resume.set()
        if action != "disconnect":
            with self.assertRaises((ClientPayloadError, ConnectionError)):
                await response.read()
        await asyncio.wait_for(closed.wait(), 3)

    async def test_logout_between_preverification_and_bytes_aborts_instead_of_serving_old_grant(self):
        await self.held_transfer(action="logout")

    async def test_client_disconnect_closes_the_pinned_object(self):
        await self.held_transfer(action="disconnect")

    async def test_pending_erasure_during_the_body_revokes_the_pin_before_output(self):
        await self.held_transfer(action="erase")
