"""Owner-bound additive deltas and client-prepared sealed previews."""

import base64
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from archive import private_thumbnail as thumb
from archive import telegram_identity as telegram
from archive.private_vault import HPKE_MAGIC
from archive.private_vault_http_access import PrivateVaultHTTPAccess
from archive.private_vault_read import TIMELINE_FORMAT
from archive.private_vault_read_http import DELTA_FORMAT, DELTA_PATH, TIMELINE_PATH
from prototypes.private_vault.timeline_index import DeltaUnavailable, account_revision, delta_bounds
from tests.private_vault_attachment_fixture import AttachmentReadFixture
from tests.private_vault_read_fixture import record_id
from tests.test_private_vault_read_http import FIRST, SECOND, public_recipient


class AccountIncrementalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = AttachmentReadFixture(Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())
        self.addCleanup(self.fx.close)
        self.enterContext(patch.dict(telegram._PUBLIC_KEYS, self.fx.pin, clear=True))
        self.fx.seed(FIRST, public_recipient(), "age1pq1" + "q" * 1952)
        self.fx.seed(SECOND, public_recipient(), "age1pq1" + "p" * 1952)
        self.sessions = {owner: self.fx.session(owner) for owner in (1, 2)}
        self.fx.reader._thumbnail_quota = 1_000_000

        def access(*args, **kwargs):
            return PrivateVaultHTTPAccess(*args, **(kwargs | {"account_mode": True}))

        with patch("archive.web.PrivateVaultHTTPAccess", side_effect=access):
            app = self.fx.app()
        client = TestClient(TestServer(app))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        self.client = client

    def revision(self, owner=1, mode=None, now=None):
        value = account_revision(self.fx.vault_db, owner, mode, self.fx.now if now is None else now)
        return value["timeline_revision"]

    def post(self, path, protocol, *, owner=1, **body):
        session = self.sessions[owner]
        return self.client.post(
            path,
            json={"protocol": protocol, "init_data": session["init_data"], **body},
            headers={"Authorization": f"Bearer {session['token']}", "X-CSRF-Token": session["csrf"]},
        )

    def delta(self, base, target, *, owner=1, cursor="", limit=1):
        scope = FIRST if owner == 1 else SECOND
        return self.post(
            DELTA_PATH,
            DELTA_FORMAT,
            owner=owner,
            vault_id=scope["vault_id"],
            key_epoch=scope["key_epoch"],
            base_revision=base,
            target_revision=target,
            cursor=cursor,
            limit=limit,
        )

    async def test_old_import_new_edit_and_promotion_are_paged_once_and_isolated(self):
        initial = self.fx.add(1, record_id(10), "Before first change")
        with self.fx.vault_db:
            sent = initial.ref.expires_at - 600
            self.fx.vault_db.execute(
                "INSERT INTO private_vault_live_history VALUES(?,?,?,?,?,?,'initial',1,0,1,?)",
                (
                    initial.ref.vault_id,
                    initial.ref.record_id,
                    record_id(1000),
                    sent,
                    sent,
                    initial.ref.expires_at,
                    len(initial.ciphertext),
                ),
            )

        base = self.revision()
        second = self.revision(2)
        old = self.fx.add(1, record_id(11), "Old imported event", born=self.fx.now - 100)
        p, c = await self.fx.add_attachment(1, 12)
        with self.fx.vault_db:
            self.fx.vault_db.execute(
                "UPDATE private_vault_live_history SET retained=1 WHERE record_id=?", (initial.ref.record_id,)
            )
        self.fx.add(2, record_id(11), "Foreign ciphertext")
        target = self.revision()
        cursor, seen, attachments = "", [], []
        for _ in range(4):
            async with self.delta(base, target, cursor=cursor) as response:
                self.assertEqual(response.status, 200, await response.text())
                data = await response.json()
                self.assertEqual(data["format"], TIMELINE_FORMAT)
                self.assertEqual(
                    (data["base_revision"], data["target_revision"], data["cursor"]), (base, target, cursor)
                )
                seen.extend(row["ref"]["record_id"] for row in data["records"])
                attachments.extend(data["available_attachments"])
                cursor = data["next_cursor"]
            if cursor is None:
                break
        self.assertIsNone(cursor)
        self.assertEqual(set(seen), {initial.ref.record_id, old.ref.record_id, p.record_id})
        self.assertEqual(len(seen), 3)
        self.assertEqual(attachments, [[p.record_id, c.record_id]])
        async with self.delta(base, self.revision(2), owner=2) as response:
            self.assertEqual(response.status, 409)
        # Another owner's valid delta stays scoped to that owner.
        async with self.delta(second, self.revision(2), owner=2) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(len((await response.json())["records"]), 1)
        # A mutation after target selection and physical removal force fresh full scan.
        with self.fx.vault_db:
            self.fx.vault_db.execute(
                "DELETE FROM private_vault_records_v2 WHERE vault_id=? AND record_id=?",
                (old.ref.vault_id, old.ref.record_id),
            )
        async with self.delta(base, target) as response:
            self.assertEqual(response.status, 409)
        async with self.delta(base, self.revision()) as response:
            self.assertEqual(response.status, 409)

    async def test_attachment_preparation_is_sealed_bounded_owner_scoped_and_not_replaced(self):
        parent, child = await self.fx.add_attachment(1, 20)
        blocked_parent, blocked_child = await self.fx.add_attachment(1, 21, ordinary=False)
        # Treat this existing source as an already retained live event. A
        # client-prepared preview must count exactly like an automatic one.
        from prototypes.private_vault.timeline_index import history_counter_errors

        record = self.fx.vault.get(1, parent.record_id, now=self.fx.now)
        source = self.fx.vault.get_attachment(1, child.record_id, now=self.fx.now)
        with self.fx.vault_db:
            sent = parent.expires_at - 600
            self.fx.vault_db.execute(
                "INSERT INTO private_vault_live_history VALUES(?,?,?,?,?,?,'edit',1,1,2,?)",
                (
                    parent.vault_id,
                    parent.record_id,
                    record_id(999),
                    sent,
                    sent,
                    parent.expires_at,
                    len(record.ciphertext) + source.receipt.size,
                ),
            )
        ciphertext = HPKE_MAGIC + b"x" * 100

        def upload(p, c, raw, owner=1):
            return self.post(
                thumb.PREPARE_PATH,
                thumb.FORMAT,
                owner=owner,
                parent_ref=asdict(p),
                attachment_ref=asdict(c),
                ciphertext=base64.b64encode(raw).decode("ascii"),
            )

        with patch.object(self.fx.files, "pinned", side_effect=AssertionError("original accessed for preview")):
            async with upload(parent, child, ciphertext, owner=2) as response:
                self.assertEqual(response.status, 403)
            async with upload(blocked_parent, blocked_child, ciphertext) as response:
                self.assertEqual(response.status, 403)
            async with upload(parent, child, b"x" * 100) as response:
                self.assertEqual(response.status, 400)
            async with upload(parent, child, HPKE_MAGIC + b"x" * thumb.MAX_SEALED) as response:
                self.assertEqual(response.status, 400)
            async with upload(parent, child, ciphertext) as response:
                self.assertEqual(response.status, 204)
            async with upload(parent, child, HPKE_MAGIC + b"y" * 100) as response:
                self.assertEqual(response.status, 204)
            async with self.post(
                thumb.PATH, thumb.FORMAT, parent_ref=asdict(parent), attachment_ref=asdict(child)
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.read(), ciphertext)
        async with self.post(
            TIMELINE_PATH,
            TIMELINE_FORMAT,
            vault_id=FIRST["vault_id"],
            key_epoch=FIRST["key_epoch"],
            cursor=None,
            limit=10,
        ) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["available_attachments"], [[parent.record_id, child.record_id]])
        self.assertEqual(history_counter_errors(self.fx.vault_db), 0)
        self.fx.erase_author(1)
        self.assertEqual(history_counter_errors(self.fx.vault_db), 0)
        async with upload(parent, child, ciphertext) as response:
            self.assertEqual(response.status, 403)
        self.assertIsNone(self.fx.vault_db.execute("SELECT 1 FROM private_vault_media_thumbs").fetchone())

    async def test_delta_expiry_mode_and_untracked_revisions_require_full_scan(self):
        row = self.fx.add(1, record_id(4), "fixture")
        base = self.revision()
        db = self.fx.vault_db
        expiry = row.ref.expires_at
        for mode, now in [(True, self.fx.now), (None, expiry)]:
            target = self.revision(mode=mode, now=now)
            with self.assertRaises(DeltaUnavailable):
                delta_bounds(db, 1, mode, now, base, target, row.ref.vault_id)
        with self.assertRaises(DeltaUnavailable):
            delta_bounds(db, 1, None, self.fx.now, "0" * 64, base, row.ref.vault_id)

    async def test_external_writer_and_rollback_cannot_reuse_a_stale_delta(self):
        row = self.fx.add(1, record_id(45), "fixture")
        db = self.fx.vault_db
        before = self.revision()
        before_rows = db.execute("SELECT COUNT(*) FROM temp.td_delta_rows").fetchone()[0]
        with self.assertRaises(RuntimeError):
            with db:
                db.execute("UPDATE private_vault_page_order SET visible=0 WHERE record_id=?", (row.ref.record_id,))
                with self.assertRaises(DeltaUnavailable):
                    self.revision()
                raise RuntimeError("roll back")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM temp.td_delta_rows").fetchone()[0], before_rows)
        self.assertEqual(self.revision(), before)
        with closing(sqlite3.connect(db.execute("PRAGMA database_list").fetchone()[2])) as other, other:
            other.execute("UPDATE private_vault_page_order SET event_key=-5 WHERE record_id=?", (row.ref.record_id,))
        after = self.revision()
        with self.assertRaises(DeltaUnavailable):
            delta_bounds(db, 1, None, self.fx.now, before, after, row.ref.vault_id)
        # Existing record hidden, then restored: not an additive-only publication.
        with db:
            db.execute("UPDATE private_vault_page_order SET visible=0 WHERE record_id=?", (row.ref.record_id,))
        with self.assertRaises(DeltaUnavailable):
            delta_bounds(db, 1, None, self.fx.now, after, self.revision(), row.ref.vault_id)
        a = self.revision(mode=(None, "old"))
        b = self.revision(mode=(None, "new"))
        with self.assertRaises(DeltaUnavailable):
            delta_bounds(db, 1, (None, "new"), self.fx.now, a, b, row.ref.vault_id)
