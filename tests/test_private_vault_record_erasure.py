"""Selected owner erasure through the explicitly mounted signed Mini App routes."""

import hashlib
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from aiohttp import ClientTimeout
from aiohttp.test_utils import TestClient, TestServer

from archive import telegram_identity as telegram
from archive.private_vault import AGE_MAGIC
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_http_access import PRIVATE_VAULT_HTTP_ACCESS
from archive.private_vault_media import CiphertextFile
from archive.private_vault_owner_erasure_http import ACTION as CLEAR_ACTION
from archive.private_vault_owner_erasure_http import PREFIX as CLEAR_PREFIX
from archive.private_vault_owner_erasure_http import PROTOCOL as CLEAR_PROTOCOL
from archive.private_vault_owner_erasure_http import private_vault_clear_routes
from archive.private_vault_record_erasure_http import (
    ACTION,
    ATTACHMENT_ACTION,
    ATTACHMENT_PREFIX,
    ATTACHMENT_PROTOCOL,
    MAX_SELECTED_RECORDS,
    PREFIX,
    PROTOCOL,
    private_vault_attachment_erasure_routes,
    private_vault_record_erasure_routes,
)
from prototypes.private_vault.attachment_store import CiphertextFiles, StagedAttachment, StoredAttachment
from prototypes.private_vault.backup import DATABASE, VaultBackupError, backup_stopped, restore_paused
from prototypes.private_vault.erasure_authority import ErasureAuthorityError, ErasureIntent, SQLiteErasureWitness
from prototypes.private_vault.owner_erasure_requests import StoppedOwnerErasureRequests
from prototypes.private_vault.timeline_read_adapter import SQLiteManagedCiphertextHistory
from tests.private_vault_read_fixture import CiphertextReadFixture, record_id
from tests.test_private_vault_read_http import FIRST, SECOND, public_recipient


class SelectedVaultErasureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if find_spec("cryptography") is None:
            self.skipTest("cryptography is not installed")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source, witness = self.root / "archive", self.root / "witness"
        for directory in (source, witness):
            directory.mkdir(mode=0o700)
        self.fx = CiphertextReadFixture(source)
        self.addCleanup(self.fx.close)
        self.enterContext(patch.dict(telegram._PUBLIC_KEYS, self.fx.pin, clear=True))
        self.db = self.fx.vault_db
        self.db.execute("PRAGMA journal_mode=WAL")
        self.key, self.lineage = secrets.token_bytes(32), uuid4().hex
        self.witness = SQLiteErasureWitness(witness, source, lineage=self.lineage, authority_key=self.key)
        self.objects = CiphertextFiles(source / "objects")
        self.witness.bootstrap_stopped(self.db, author_key=self.fx.author_key)
        with self.witness.fence() as genesis:
            self.expected = genesis.checkpoint
        self.sessions = {}
        for context, key_char in ((FIRST, "q"), (SECOND, "p")):
            uid = context["owner_id"]
            self.fx.seed(context, public_recipient(), "age1pq1" + key_char * 1952)
            self.sessions[uid] = self.fx.session(uid)
        self.route = uuid4().hex
        self.hidden = self.add_version(1, "Earlier private version", hidden=True)
        self.visible = self.add_version(2, "Edited private version")
        self.keep = self.fx.add(1, record_id(9), "Unrelated private message")
        self.other = self.fx.add(2, self.visible.ref.record_id, "Same record identity in another vault")
        self.redact_file = self.add_attachment(1, self.visible.ref)
        self.keep_file = self.add_attachment(1, self.keep.ref)
        self.other_file = self.add_attachment(2, self.other.ref)
        self.requests = StoppedOwnerErasureRequests(
            self.db, self.objects, self.witness, author_key=self.fx.author_key, expected_erasure=lambda: self.expected
        )
        self.managed = SQLiteManagedCiphertextHistory(
            self.fx.history, witness=self.witness, expected_erasure=lambda: self.expected
        )
        app = self.fx.app(history=self.managed)
        access = app[PRIVATE_VAULT_HTTP_ACCESS]
        app.add_routes(private_vault_record_erasure_routes(access, self.requests))
        app.add_routes(private_vault_attachment_erasure_routes(access, self.requests))
        app.add_routes(private_vault_clear_routes(access, self.requests))
        client = TestClient(TestServer(app), timeout=ClientTimeout(total=10))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        self.client = client

    def add_version(self, identity, message, *, hidden=False):
        sealed = self.fx.add(1, record_id(identity), message, update_id=identity, edited=not hidden)
        with self.db:
            self.db.execute(
                """INSERT INTO private_vault_live_history VALUES (?,?,?,?,?,?,?,?,?,1,?)""",
                (
                    sealed.ref.vault_id,
                    sealed.ref.record_id,
                    self.route,
                    self.fx.now - 100,
                    self.fx.now - 80,
                    self.fx.now + 600,
                    "initial" if hidden else "edit",
                    identity,
                    not hidden,
                    len(sealed.ciphertext),
                ),
            )
        return sealed

    def add_attachment(self, owner, parent):
        pair = self.fx.vault.paired_recipients_for_capture(owner)
        child = pair.attachment.record_ref(uuid4().hex, parent.expires_at)
        # Native age interoperability tests cover sealing; this file is opaque fixture ciphertext.
        payload = AGE_MAGIC + secrets.token_bytes(32)
        attachment = StoredAttachment(
            child, parent.record_id, CiphertextFile(len(payload), hashlib.sha256(payload).hexdigest())
        )
        stage = self.objects.root / f"stage-{uuid4().hex}.part"
        stage.touch(mode=0o600)
        stage.write_bytes(payload)
        self.fx.vault.paired_writes().append_attachment(
            StagedAttachment(attachment, stage), self.objects, now=self.fx.now
        )
        stage.unlink()
        with self.db:
            self.db.execute(
                "INSERT INTO private_vault_ordinary_captures VALUES (?,?)", (child.vault_id, child.record_id)
            )
        return self.objects.path(attachment)

    @staticmethod
    def context(scope=FIRST):
        return {"vault_id": scope["vault_id"], "key_epoch": scope["key_epoch"], "consent_epoch": 1}

    async def post(self, endpoint, *, status=200, owner=1, session=None, clear=False, **body):
        session = session or self.sessions[owner]
        prefix, protocol = (CLEAR_PREFIX, CLEAR_PROTOCOL) if clear else (PREFIX, PROTOCOL)
        body = {"protocol": protocol, "init_data": session["init_data"]} | body
        headers = {"Authorization": f"Bearer {session['token']}", "X-CSRF-Token": session["csrf"]}
        async with self.client.post(f"{prefix}/{endpoint}", headers=headers, json=body) as response:
            result = await response.json()
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            if status >= 400:
                self.assertNotIn("confirmation", result)
                self.assertNotIn("operation_id", result)
            return result

    async def prepare(self, records=None, **options):
        return await self.post(
            "prepare",
            records=[self.visible.ref.record_id] if records is None else records,
            **self.context(),
            **options,
        )

    async def stage(self):
        plan = await self.prepare()
        self.assertEqual((plan["action"], plan["records"], plan["attachments"]), (ACTION, 2, 1))
        accepted = await self.post("confirm", action=ACTION, confirmation=plan["confirmation"], status=202)
        self.assertEqual(accepted["state"], "requested")
        return accepted["operation_id"]

    def snapshot(self, name):
        bundle = self.root / name
        digest = backup_stopped(
            self.db,
            self.objects,
            bundle,
            applied_erasure=self.expected,
            erasure_fence=self.witness.fence,
            author_key=self.fx.author_key,
        )
        return bundle, digest

    def restore(self, snapshot, name):
        target = self.root / name
        restore_paused(
            snapshot[0],
            target,
            trusted_digest=snapshot[1],
            erasure_fence=lambda: self.witness.fence(expected=self.expected),
            author_key=self.fx.author_key,
        )
        return target

    def apply(self, *, witness=None):
        receipt = (witness or self.witness).replay_stopped(
            self.db, self.objects, author_key=self.fx.author_key, now=int(time.time())
        )
        self.expected = receipt.checkpoint
        return receipt

    def current_ids(self, owner=1):
        vault_id = self.fx.vault.paired_status(owner).vault_id
        return {
            row[0]
            for row in self.db.execute("SELECT record_id FROM private_vault_records_v2 WHERE vault_id=?", (vault_id,))
        }

    async def test_standard_app_does_not_mount_selected_erasure(self):
        app = self.fx.app(mounted=False)
        endpoint = f"{PREFIX}/prepare"
        self.assertNotIn(endpoint, {resource.canonical for resource in app.router.resources()})
        client = TestClient(TestServer(app), timeout=ClientTimeout(total=10))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        session = self.sessions[1]
        headers = {"Authorization": f"Bearer {session['token']}", "X-CSRF-Token": session["csrf"]}
        async with client.post(endpoint, headers=headers, json={}) as response:
            self.assertEqual(response.status, 404)

    async def attachment_post(self, endpoint, *, status=200, owner=1, **body):
        session = self.sessions[owner]
        headers = {"Authorization": f"Bearer {session['token']}", "X-CSRF-Token": session["csrf"]}
        payload = {"protocol": ATTACHMENT_PROTOCOL, "init_data": session["init_data"]} | body
        async with self.client.post(f"{ATTACHMENT_PREFIX}/{endpoint}", headers=headers, json=payload) as response:
            self.assertEqual(response.status, status)
            if status < 400:
                return await response.json()

    async def test_selected_attachment_preserves_text_and_other_versions(self):
        identity = self.redact_file.stem.split("-")[1]
        # The existing synthetic add_attachment helper appends outside live ingest;
        # reproduce the exact counters stored by the real live publisher.
        with self.db:
            self.db.execute(
                "UPDATE private_vault_live_history SET objects=2,ciphertext_bytes=ciphertext_bytes+? WHERE record_id=?",
                (self.redact_file.stat().st_size, self.visible.ref.record_id),
            )
        old = self.snapshot("before-media")
        await self.attachment_post(
            "prepare", status=403, owner=2, **self.context(SECOND), attachment_id=identity, remove_empty_record=False
        )
        plan = await self.attachment_post(
            "prepare", **self.context(), attachment_id=identity, remove_empty_record=False
        )
        self.assertEqual((plan["records"], plan["attachments"]), (0, 1))
        await self.post("confirm", status=403, action=ACTION, confirmation=plan["confirmation"])
        await self.attachment_post("confirm", status=202, action=ATTACHMENT_ACTION, confirmation=plan["confirmation"])
        # The HTTP intent was signed against the real clock. Model a slow
        # snapshot/confirmation step without making CI sleep for 20 seconds.
        self.fx.now -= 60
        with self.assertRaisesRegex(ErasureAuthorityError, "erasure time is not current"):
            self.witness.replay_stopped(self.db, self.objects, author_key=self.fx.author_key, now=self.fx.now + 20)
        self.assertTrue(self.redact_file.exists())
        self.apply()
        self.assertEqual(
            self.current_ids(), {self.keep.ref.record_id, self.hidden.ref.record_id, self.visible.ref.record_id}
        )
        self.assertFalse(self.redact_file.exists())
        self.assertTrue(self.keep_file.exists() and self.other_file.exists())
        self.assertEqual(
            self.db.execute(
                "SELECT objects FROM private_vault_live_history WHERE record_id=?", (self.visible.ref.record_id,)
            ).fetchone()[0],
            1,
        )
        with self.managed.view(1) as view:
            self.assertEqual(view.erased_attachments([self.visible.ref.record_id]), [identity])
        with self.managed.view(2) as view:
            self.assertEqual(view.erased_attachments([self.visible.ref.record_id]), [])
        with self.assertRaises(VaultBackupError):
            self.restore(old, "stale-media")
        fresh = self.restore(self.snapshot("after-media"), "restored-media")
        self.assertEqual({p.name for p in (fresh / "objects").iterdir()}, {self.keep_file.name, self.other_file.name})

    async def test_erasure_removes_only_selected_preview_and_never_resumes_stale_retry(self):
        from archive.private_vault import HPKE_MAGIC
        from prototypes.private_vault.deferred_media import RetryQueue
        from prototypes.private_vault.timeline_index import consistent, history_counter_errors

        child = self.redact_file.stem.split("-")[1]
        sibling = self.keep_file.stem.split("-")[1]
        pending = self.add_version(3, "Another change with a pending attachment")
        unrelated_pending = self.fx.add(1, record_id(31), "Different pending attachment")
        queue = RetryQueue(self.fx.vault, self.fx.author_key)
        now = self.fx.now
        payload = HPKE_MAGIC + secrets.token_bytes(128)

        def pending_count(db, parent):
            return db.execute(
                "SELECT COUNT(*) FROM private_vault_media_retries WHERE parent_id=? AND descriptor IS NOT NULL",
                (parent.record_id,),
            ).fetchone()[0]

        def preview(db, identity):
            return db.execute(
                "SELECT ciphertext FROM private_vault_media_thumbs WHERE child_id=?", (identity,)
            ).fetchone()

        with self.db:
            self.db.execute(
                "UPDATE private_vault_live_history SET objects=2,ciphertext_bytes=ciphertext_bytes+? WHERE record_id=?",
                (self.redact_file.stat().st_size + len(payload), self.visible.ref.record_id),
            )
            for identity in (child, sibling):
                self.db.execute(
                    "INSERT INTO private_vault_media_thumbs VALUES(?,?,?)",
                    (self.visible.ref.vault_id, identity, payload),
                )
            for parent in (pending.ref, unrelated_pending.ref):
                job = queue.job(parent, uuid4().hex, now + 600, {"source": "synthetic-ordinary-file"})
                self.db.execute(
                    "INSERT INTO private_vault_media_retries VALUES(?,?,?,?,?,0,?)",
                    (*job.key, now, job.valid_until, job.descriptor),
                )
        self.assertTrue(consistent(self.db))
        self.assertEqual(history_counter_errors(self.db), 0)
        old = self.snapshot("before-exact-media")
        with closing(sqlite3.connect(old[0] / DATABASE)) as offline:
            self.assertEqual(preview(offline, child)[0], payload)
            self.assertEqual(pending_count(offline, pending.ref), 0)
            self.assertEqual(pending_count(offline, unrelated_pending.ref), 0)
        plan = await self.attachment_post("prepare", **self.context(), attachment_id=child, remove_empty_record=False)
        await self.attachment_post("confirm", status=202, action=ATTACHMENT_ACTION, confirmation=plan["confirmation"])
        self.apply()
        self.assertIsNone(preview(self.db, child))
        self.assertEqual(preview(self.db, sibling)[0], payload)
        self.assertEqual(pending_count(self.db, pending.ref), 1)
        self.assertEqual(pending_count(self.db, unrelated_pending.ref), 1)
        self.assertTrue(consistent(self.db))
        self.assertEqual(history_counter_errors(self.db), 0)
        with self.assertRaises(VaultBackupError):
            self.restore(old, "would-resurrect-preview")
        selection = await self.prepare(records=[pending.ref.record_id])
        await self.post("confirm", action=ACTION, confirmation=selection["confirmation"], status=202)
        self.apply()
        self.assertIsNone(queue.lookup(pending.ref))
        self.assertEqual(pending_count(self.db, unrelated_pending.ref), 1)
        self.assertTrue(consistent(self.db))
        self.assertEqual(history_counter_errors(self.db), 0)
        fresh = self.restore(self.snapshot("after-exact-media"), "restored-exact-media")
        with closing(sqlite3.connect(fresh / DATABASE)) as offline:
            self.assertIsNone(preview(offline, child))
            self.assertEqual(preview(offline, sibling)[0], payload)
            self.assertEqual(pending_count(offline, unrelated_pending.ref), 0)
            self.assertFalse(
                offline.execute(
                    "SELECT 1 FROM private_vault_media_retries WHERE parent_id=?", (pending.ref.record_id,)
                ).fetchone()
            )
            self.assertTrue(consistent(offline))

    async def test_empty_parent_removal_does_not_remove_route_history(self):
        identity = self.redact_file.stem.split("-")[1]
        plan = await self.attachment_post("prepare", **self.context(), attachment_id=identity, remove_empty_record=True)
        self.assertEqual((plan["records"], plan["attachments"]), (1, 1))
        await self.attachment_post("confirm", status=202, action=ATTACHMENT_ACTION, confirmation=plan["confirmation"])
        self.apply()
        self.assertEqual(self.current_ids(), {self.keep.ref.record_id, self.hidden.ref.record_id})
        self.assertFalse(self.redact_file.exists())
        self.assertTrue(self.keep_file.exists() and self.other_file.exists())

    async def test_retirement_after_selected_attachment_erasure_remains_restorable(self):
        from prototypes.private_vault.owner_erasure import owner_reset_selection, retirement_receipt

        identity = self.redact_file.stem.split("-")[1]
        plan = await self.attachment_post("prepare", **self.context(), attachment_id=identity, remove_empty_record=True)
        await self.attachment_post("confirm", status=202, action=ATTACHMENT_ACTION, confirmation=plan["confirmation"])
        self.apply()
        plan = await self.post("prepare", clear=True, **self.context())
        await self.post("confirm", clear=True, status=202, action=CLEAR_ACTION, confirmation=plan["confirmation"])
        self.apply()
        current = owner_reset_selection(self.db, 1, self.fx.author_key)
        vault = current.vault_id
        with self.witness.fence(expected=self.expected) as head:
            reset = head.reset_for(vault)
        with self.db:
            self.db.execute(
                "INSERT INTO private_vault_retired VALUES(?,?)",
                (vault, retirement_receipt(reset.selection, self.fx.author_key)),
            )
            self.db.execute("DELETE FROM private_vault_record_exclusions WHERE vault_id=?", (vault,))
            self.db.execute("DELETE FROM private_vaults WHERE vault_id=?", (vault,))
        fresh = self.restore(self.snapshot("retired-media"), "restored-retired")
        self.assertEqual({p.name for p in (fresh / "objects").iterdir()}, {self.other_file.name})

    async def test_confirmation_expands_linked_history_removes_only_selected_files_and_rejects_old_backup(self):
        old = self.snapshot("before")
        # A regular unrelated orphan is out of this request's exact object set.
        orphan = self.objects.root / f"{FIRST['vault_id']}-{uuid4().hex}.age"
        orphan.write_bytes(b"Unrelated synthetic object")
        request = await self.stage()
        self.assertTrue(self.redact_file.exists())
        with self.assertRaises(VaultBackupError):
            self.restore(old, "pending")
        with self.assertRaises(VaultAccessDenied), self.managed.view(1):
            self.fail("A pending erasure must stop reads")
        previous = self.fx.vault.paired_status(1)
        self.assertEqual(self.apply().request_id, request)
        self.assertEqual(self.fx.vault.paired_status(1), previous)
        self.assertEqual(self.current_ids(), {self.keep.ref.record_id})
        self.assertEqual(self.current_ids(2), {self.other.ref.record_id})
        self.assertFalse(self.redact_file.exists())
        self.assertTrue(self.keep_file.exists() and self.other_file.exists() and orphan.exists())
        orphan.unlink()
        with self.assertRaises(VaultBackupError):
            self.restore(old, "stale")
        fresh = self.restore(self.snapshot("after"), "restored")
        with closing(sqlite3.connect(fresh / DATABASE)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM private_vault_record_exclusions").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT sum(capture_enabled) FROM private_vaults").fetchone()[0], 0)
        self.assertEqual(
            {path.name for path in (fresh / "objects").iterdir()}, {self.keep_file.name, self.other_file.name}
        )

    async def test_no_cross_owner_or_hidden_selection_and_no_repurposing_the_confirmation(self):
        foreign = self.fx.add(2, record_id(11), "Different vault")
        await self.prepare([foreign.ref.record_id], status=403)
        await self.prepare([self.hidden.ref.record_id], status=403)
        await self.prepare([self.visible.ref.record_id] * 2, status=400)
        await self.prepare([uuid4().hex for _ in range(MAX_SELECTED_RECORDS + 1)], status=400)
        plan = await self.prepare()
        token = plan["confirmation"]
        await self.post("confirm", owner=2, action=ACTION, confirmation=token, status=403)
        await self.post("confirm", session=self.fx.session(1), action=ACTION, confirmation=token, status=403)
        await self.post("confirm", clear=True, action=CLEAR_ACTION, confirmation=token, status=403)
        await self.post("confirm", action=CLEAR_ACTION, confirmation=token, status=400)
        with self.witness.fence() as head:
            self.assertEqual(head.checkpoint, self.expected)
        self.assertTrue(self.redact_file.exists())

    async def test_selection_growing_before_confirmation_is_not_silently_deleted(self):
        plan = await self.prepare()
        extra = self.add_version(3, "Newer private version")
        await self.post("confirm", action=ACTION, confirmation=plan["confirmation"], status=403)
        self.assertIsNone(self.db.execute("SELECT 1 FROM private_vault_clear_pending").fetchone())
        self.assertIn(extra.ref.record_id, self.current_ids())
        self.assertTrue(self.redact_file.exists())

    async def test_process_exit_after_unlink_resumes_same_intent_and_refuses_a_stale_witness(self):
        old = self.snapshot("before_crash")
        operation = await self.stage()
        code = """
import os, sqlite3, sys
from pathlib import Path
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
class ExitAfterUnlink(CiphertextFiles):
    def selected_stopped(self, vault_id, receipts, *, unlink):
        super().selected_stopped(vault_id, receipts, unlink=unlink)
        if unlink:
            os._exit(73)
root = Path(sys.argv[1])
archive = root / 'archive'
with sqlite3.connect(archive / 'synthetic-vault.sqlite3') as db:
    db.execute('PRAGMA foreign_keys=ON')
    SQLiteErasureWitness(root / 'witness', archive, lineage=sys.argv[2], authority_key=bytes.fromhex(sys.argv[3])) \
        .replay_stopped(db, ExitAfterUnlink(archive / 'objects'),
                        author_key=bytes.fromhex(sys.argv[4]), now=int(sys.argv[5]))
"""
        ran = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                code,
                str(self.root),
                self.lineage,
                self.key.hex(),
                self.fx.author_key.hex(),
                str(int(time.time())),
            ],
            capture_output=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(ran.returncode, 73, ran.stderr.decode())
        self.assertFalse(self.redact_file.exists())
        self.assertEqual(self.current_ids(), {self.keep.ref.record_id})
        restarted = SQLiteErasureWitness(
            self.root / "witness", self.root / "archive", lineage=self.lineage, authority_key=self.key
        )
        with self.assertRaises(ErasureAuthorityError), restarted.fence():
            self.fail("Erasure acknowledgment may not appear before file cleanup and commit")
        with self.assertRaises(VaultBackupError):
            self.restore(old, "old_during_replay")
        self.assertEqual(self.apply(witness=restarted).request_id, operation)
        self.assertIsNone(
            restarted.replay_stopped(self.db, self.objects, author_key=self.fx.author_key, now=int(time.time()))
        )
        self.assertTrue(self.keep_file.exists() and self.other_file.exists())

    async def test_tampered_row_with_current_marker_fails_managed_read_and_backup(self):
        original = tuple(
            self.db.execute(
                "SELECT * FROM private_vault_records_v2 WHERE vault_id=? AND record_id=?",
                (FIRST["vault_id"], self.visible.ref.record_id),
            ).fetchone()
        )
        await self.stage()
        self.apply()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "was erased"), self.db:
            self.db.execute("INSERT INTO private_vault_records_v2 VALUES (?,?,?,?,?,?,?,?)", original)
        # Model a corrupt imported index with its ordinary marker unchanged.
        with self.db:
            self.db.execute(
                "DELETE FROM private_vault_record_exclusions WHERE (vault_id,kind,identity)=(?,'record',?)",
                (FIRST["vault_id"], self.visible.ref.record_id),
            )
            self.db.execute("INSERT INTO private_vault_records_v2 VALUES (?,?,?,?,?,?,?,?)", original)
        with self.assertRaisesRegex(VaultAccessDenied, "erasure"):
            with self.managed.view(1) as view:
                await view.read(view.scope(1), after="", limit=10, now=self.fx.now + 21)
        with self.assertRaisesRegex(VaultBackupError, "record erasure"):
            self.snapshot("corrupt")

    async def test_expiry_runs_separately_and_only_removes_due_records(self):
        # The effective time is based on the immutable sealed receipt, not a settings edit.
        expired = self.visible.ref.expires_at
        self.assertIsNotNone(expired)
        later = self.fx.add(1, record_id(15), "Later retained message", born=self.fx.now + 62, live=True)
        signed = self.witness.sign(ErasureIntent(uuid4().hex, self.expected.sequence, "expiry-through", expired))
        self.witness.apply_stopped(signed, self.db, self.objects, author_key=self.fx.author_key, now=expired)
        self.assertEqual(self.current_ids(), {later.ref.record_id})
        self.assertFalse(self.redact_file.exists())
        self.assertEqual(self.fx.vault.paired_status(1).retention_seconds, 600)
