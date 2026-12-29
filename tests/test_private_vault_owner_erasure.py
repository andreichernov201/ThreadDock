"""Authenticated whole-vault erasure, stopped replay and cross-owner isolation."""

import asyncio
import hashlib
import json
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
from archive.private_vault_enrollment import VaultAccessDenied, VerifiedVaultSession
from archive.private_vault_http_access import PRIVATE_VAULT_HTTP_ACCESS
from archive.private_vault_media import CiphertextFile
from archive.private_vault_owner_erasure_http import ACTION, PREFIX, PROTOCOL, private_vault_clear_routes
from archive.private_vault_paired_http import PairedPrivateVaultWeb
from archive.private_vault_pairs import PairAnswers, PairedVaultEnrollment
from archive.web import create_web_app
from prototypes.private_vault.attachment_store import CiphertextFiles, StagedAttachment, StoredAttachment
from prototypes.private_vault.backup import DATABASE, VaultBackupError, backup_stopped, restore_paused
from prototypes.private_vault.erasure_authority import ErasureAuthorityError, SQLiteErasureWitness
from prototypes.private_vault.owner_erasure import require_hidden_cleanup_drained
from prototypes.private_vault.owner_erasure_requests import StoppedOwnerErasureRequests
from prototypes.private_vault.timeline_read_adapter import SQLiteManagedCiphertextHistory
from tests.private_vault_read_fixture import CiphertextReadFixture, record_id
from tests.test_private_vault_paired import ProofSealer
from tests.test_private_vault_read_http import FIRST, SECOND, public_recipient


class OwnerVaultErasureTests(unittest.IsolatedAsyncioTestCase):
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
        self.fx.vault_db.execute("PRAGMA journal_mode=WAL")
        self.db = self.fx.vault_db
        self.witness_key, self.lineage = secrets.token_bytes(32), uuid4().hex
        self.witness = SQLiteErasureWitness(witness, source, lineage=self.lineage, authority_key=self.witness_key)
        self.objects = CiphertextFiles(source / "objects")
        self.witness.bootstrap_stopped(self.db, author_key=self.fx.author_key)
        with self.witness.fence() as genesis:
            self.expected = genesis.checkpoint
        self.sessions = {}
        self.paths = {}
        for context, key_char in ((FIRST, "q"), (SECOND, "p")):
            owner = context["owner_id"]
            self.fx.seed(context, public_recipient(), "age1pq1" + key_char * 1952)
            self.sessions[owner] = self.fx.session(owner)
            parent = self.fx.add(owner, record_id(1), "Synthetic retained ciphertext")
            self.paths[owner] = self.save_attachment(owner, parent.ref)
            hidden = self.fx.add(owner, record_id(2), "Synthetic hidden context")
            with self.db:
                self.db.execute(
                    """INSERT INTO private_vault_live_history
                       VALUES (?,?,?,?,?,?,'initial',1,0,1,?)""",
                    (
                        hidden.ref.vault_id,
                        hidden.ref.record_id,
                        uuid4().hex,
                        self.fx.now - 90,
                        self.fx.now - 90,
                        self.fx.now + 600,
                        len(hidden.ciphertext),
                    ),
                )
        self.requests = StoppedOwnerErasureRequests(
            self.db, self.objects, self.witness, author_key=self.fx.author_key, expected_erasure=lambda: self.expected
        )
        self.managed = SQLiteManagedCiphertextHistory(
            self.fx.history, witness=self.witness, expected_erasure=lambda: self.expected
        )
        app = create_web_app(self.fx.service, paired_vault=PairedPrivateVaultWeb(self.fx.enrollment))
        app.add_routes(private_vault_clear_routes(app[PRIVATE_VAULT_HTTP_ACCESS], self.requests))
        self.client = await self.open_client(app)

    async def open_client(self, app):
        client = TestClient(TestServer(app), timeout=ClientTimeout(total=10))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    def save_attachment(self, owner, parent):
        pair = self.fx.vault.paired_recipients_for_capture(owner)
        child = pair.attachment.record_ref(uuid4().hex, parent.expires_at)
        # Crypto interoperability has its own native tests; this is opaque fixture ciphertext.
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
    def headers(session):
        return {"Authorization": f"Bearer {session['token']}", "X-CSRF-Token": session["csrf"]}

    async def post(self, endpoint, *, owner=1, session=None, status=200, client=None, headers=None, **body):
        session = session or self.sessions[owner]
        body = {"protocol": PROTOCOL, "init_data": session["init_data"]} | body
        async with (client or self.client).post(
            f"{PREFIX}/{endpoint}", headers=headers or self.headers(session), json=body
        ) as response:
            result = await response.json()
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            if status >= 400:
                self.assertNotIn("confirmation", result)
                self.assertNotIn("operation_id", result)
            return result

    @staticmethod
    def context(scope=FIRST, consent_epoch=1):
        return {"vault_id": scope["vault_id"], "key_epoch": scope["key_epoch"], "consent_epoch": consent_epoch}

    async def stage(self):
        confirmation = await self.post("prepare", **self.context())
        self.assertEqual(confirmation["action"], ACTION)
        return await self.post("confirm", action=ACTION, confirmation=confirmation["confirmation"], status=202)

    def saved(self, name):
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
        bundle, digest = snapshot
        target = self.root / name
        restore_paused(
            bundle,
            target,
            trusted_digest=digest,
            erasure_fence=lambda: self.witness.fence(expected=self.expected),
            author_key=self.fx.author_key,
        )
        return target

    def apply(self, *, witness=None):
        # HTTP confirmation uses wall time, which can pass the synthetic replay time on slow runners.
        replay_at = max(self.fx.now + 20, int(time.time()))
        receipt = (witness or self.witness).replay_stopped(
            self.db, self.objects, author_key=self.fx.author_key, now=replay_at
        )
        self.expected = receipt.checkpoint
        return receipt

    def snapshot_owner(self, context):
        owner, vault = context["owner_id"], context["vault_id"]
        return (
            self.fx.vault.paired_status(owner),
            [
                tuple(row)
                for row in self.db.execute(
                    "SELECT * FROM private_vault_records_v2 WHERE vault_id=? ORDER BY record_id", (vault,)
                )
            ],
            self.paths[owner].read_bytes(),
        )

    def assert_cleared(self):
        state = self.fx.vault.paired_status(FIRST["owner_id"])
        self.assertFalse(state.capture_enabled)
        self.assertEqual((state.key_epoch, state.consent_epoch, state.retention_seconds), (1, 2, 600))
        for table in (
            "private_vault_records_v2",
            "private_vault_attachments",
            "private_vault_live_history",
            "private_vault_ordinary_captures",
            "private_vault_challenges",
        ):
            self.assertIsNone(
                self.db.execute(f"SELECT 1 FROM {table} WHERE vault_id=?", (FIRST["vault_id"],)).fetchone(), table
            )

    def pair_fixture(self):
        return PairedVaultEnrollment(self.fx.vault, ProofSealer(), ProofSealer())

    async def test_only_own_entire_vault_clears_and_old_backup_cannot_restore(self):
        sibling = self.snapshot_owner(SECOND)
        owner_keys = self.fx.vault.paired_status(1).key_pair
        old = self.saved("before")
        proofs = self.pair_fixture()
        actor = VerifiedVaultSession(1, "a" * 64, self.fx.now + 120)
        proofs.begin_recovery(actor, now=self.fx.now)
        planned = await self.post("prepare", **self.context())
        self.assertTrue(self.paths[1].exists())
        with self.witness.fence() as unchanged:
            self.assertEqual(unchanged.checkpoint, self.expected)
        accepted = await self.post("confirm", action=ACTION, confirmation=planned["confirmation"], status=202)
        self.assertEqual(accepted["state"], "requested")
        self.assertEqual(
            await self.post("confirm", action=ACTION, confirmation=planned["confirmation"], status=202), accepted
        )
        self.assertEqual(self.fx.vault.paired_status(1).consent_epoch, 1)
        self.assertTrue(self.paths[1].exists())
        with self.assertRaises(VaultAccessDenied), self.managed.view(1):
            self.fail("An incomplete owner erasure must block managed reads")
        with self.assertRaisesRegex(VaultBackupError, "pending"):
            self.restore(old, "pending")

        receipt = self.apply()
        self.assertEqual(receipt.request_id, accepted["operation_id"])
        self.assert_cleared()
        self.assertEqual(self.fx.vault.paired_status(1).key_pair, owner_keys)
        self.assertEqual(self.snapshot_owner(SECOND), sibling)
        self.assertFalse(self.paths[1].exists())
        with self.assertRaises(VaultBackupError):
            self.restore(old, "stale")
        restored = self.restore(self.saved("after"), "restored")
        with closing(sqlite3.connect(restored / DATABASE)) as db:
            self.assertEqual(
                [
                    tuple(row)
                    for row in db.execute("SELECT owner_id,capture_enabled FROM private_vaults ORDER BY owner_id")
                ],
                [(1, 0), (2, 0)],
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM private_vault_records_v2 WHERE vault_id=?", (FIRST["vault_id"],)
                ).fetchone()[0],
                0,
            )
            self.assertEqual({path.name for path in (restored / "objects").iterdir()}, {self.paths[2].name})

        # A fresh two-key confirmation can admit new data without reviving the old generation.
        resumed_at = self.fx.now + 30
        pair, proof = self.recovery_proof(actor, now=resumed_at)
        pair.set_capture(
            actor, expected_epoch=2, enabled=True, retention_seconds=600, proof_id=proof.challenge_id, now=resumed_at
        )
        fresh = self.fx.add(1, record_id(9), "New synthetic capture", live=True, born=resumed_at + 1)
        with self.managed.view(1) as view:
            rows = await view.read(view.scope(1), after="", limit=1, now=resumed_at + 2)
        self.assertEqual([row.ref for row in rows], [fresh.ref])

    async def test_base_cannot_bypass_owner_confirmation_session_or_generation(self):
        await self.post("confirm", action=ACTION, confirmation=uuid4().hex, status=403)
        await self.post("prepare", **self.context(SECOND), status=403)
        await self.post("prepare", **self.context(), owner_id=1, status=400)
        await self.post("prepare", **self.context(), init_data=self.fx.assertion(2), status=401)
        planned = await self.post("prepare", **self.context())
        token = planned["confirmation"]
        await self.post("confirm", owner=2, action=ACTION, confirmation=token, status=403)
        await self.post("confirm", session=self.fx.session(1), action=ACTION, confirmation=token, status=403)
        await self.post("confirm", action="retention", confirmation=token, status=400)
        await self.post(
            "confirm",
            action=ACTION,
            confirmation=token,
            headers={"Authorization": self.headers(self.sessions[1])["Authorization"]},
            status=403,
        )
        async with self.client.post("/api/lock", headers=self.headers(self.sessions[1])) as response:
            self.assertEqual(response.status, 200)
        await self.post("confirm", action=ACTION, confirmation=token, status=403)
        with self.witness.fence() as head:
            self.assertEqual(head.checkpoint.sequence, 0)
        self.assertTrue(self.paths[1].exists())

    async def test_pending_clear_freezes_consent_proofs_and_writes_only_for_its_vault(self):
        await self.stage()
        actor = VerifiedVaultSession(1, "a" * 64, self.fx.now + 120)
        fixture = self.pair_fixture()
        with self.assertRaisesRegex(VaultAccessDenied, "frozen for owner erasure"):
            fixture.set_capture(
                actor, expected_epoch=1, enabled=False, retention_seconds=None, proof_id=None, now=self.fx.now + 1
            )
        with self.assertRaisesRegex(VaultAccessDenied, "frozen for owner erasure"):
            fixture.begin_recovery(actor, now=self.fx.now)
        with self.assertRaisesRegex(VaultAccessDenied, "frozen for owner erasure"):
            self.fx.add(1, record_id(9), "Cannot capture during owner clear")
        kept = self.fx.add(2, record_id(9), "The neighbor may still keep new data")
        self.assertEqual(self.fx.vault.paired_status(1).consent_epoch, 1)
        self.apply()
        self.assert_cleared()
        self.assertEqual(self.fx.vault.get(2, kept.ref.record_id, now=self.fx.now), kept)

    async def test_reservation_survives_source_commit_before_witness_can_commit(self):
        prepared = await self.post("prepare", **self.context())
        with patch.object(self.witness, "_enqueue", side_effect=ErasureAuthorityError("simulated blocked journal")):
            await self.post("confirm", action=ACTION, confirmation=prepared["confirmation"], status=403)
        self.assertTrue(self.paths[1].exists())
        self.assertEqual(self.fx.vault.paired_status(1).consent_epoch, 1)
        with self.witness.fence() as head:
            self.assertEqual(head.checkpoint.sequence, 0)
        with self.assertRaisesRegex(VaultAccessDenied, "frozen for owner erasure"):
            self.fx.add(1, record_id(9), "Cannot pass durable source-only fence")
        with self.assertRaisesRegex(VaultBackupError, "reservation"):
            self.saved("incomplete-reservation")
        with self.managed.view(2) as sibling:
            self.assertEqual(sibling.scope(2).owner_id, 2)
        with self.assertRaises(VaultAccessDenied), self.managed.view(1):
            self.fail("A durable source reservation also blocks managed reads of its vault")
        self.apply()
        self.assert_cleared()

    async def test_committed_receipt_releases_reservation_on_retry_without_new_erasure(self):
        await self.stage()
        with (
            patch.object(self.witness, "_release_owner_reservation", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self.apply()
        with self.witness.fence() as already:
            self.assertEqual(already.checkpoint.sequence, 1)
        self.assert_cleared()
        actor = VerifiedVaultSession(1, "a" * 64, self.fx.now + 120)
        with self.assertRaisesRegex(VaultAccessDenied, "frozen for owner erasure"):
            self.pair_fixture().begin_recovery(actor, now=self.fx.now + 21)
        receipt = self.apply()
        self.assertEqual(receipt.checkpoint, already.checkpoint)
        self.assertIsNotNone(self.pair_fixture().begin_recovery(actor, now=self.fx.now + 21))

    async def test_existing_hidden_cleanup_blocks_reserving_another_operation(self):
        with self.db:
            self.db.execute(
                "INSERT INTO private_vault_hidden_cleanup VALUES (?,?,?)", (SECOND["vault_id"], uuid4().hex, 128)
            )
        with self.assertRaisesRegex(VaultAccessDenied, "Finish hidden ciphertext cleanup"):
            require_hidden_cleanup_drained(self.db)
        await self.post("prepare", **self.context(), status=403)
        self.assertIsNone(self.db.execute("SELECT 1 FROM private_vault_clear_pending").fetchone())
        with self.witness.fence() as unmodified:
            self.assertEqual(unmodified.checkpoint.sequence, 0)
        self.assertTrue(self.paths[1].exists())

    async def test_normal_web_app_has_no_whole_vault_route(self):
        client = await self.open_client(self.fx.app())
        await self.post("prepare", **self.context(), client=client, status=404)

    async def test_reintroduced_old_generation_with_current_marker_cannot_be_read_or_backed_up(self):
        row = tuple(
            self.db.execute(
                "SELECT * FROM private_vault_records_v2 WHERE vault_id=? AND record_id=?",
                (FIRST["vault_id"], record_id(1)),
            ).fetchone()
        )
        await self.stage()
        self.apply()
        with self.db:
            self.db.execute("INSERT INTO private_vault_records_v2 VALUES (?,?,?,?,?,?,?,?)", row)
        with self.managed.view(1) as view:
            with self.assertRaisesRegex(VaultAccessDenied, "witnessed erasure policy"):
                await view.read(view.scope(1), after="", limit=1, now=self.fx.now)
        with self.assertRaisesRegex(VaultBackupError, "cleared vault generation"):
            self.saved("same-marker-reintroduced")
        with self.managed.view(2) as view:
            self.assertEqual(len(await view.read(view.scope(2), after="", limit=1, now=self.fx.now)), 1)

    async def test_recovered_intent_is_durable_before_real_post_commit_process_exit(self):
        old = self.saved("before-recovered-clear")
        prepared = await self.post("prepare", **self.context())
        with patch.object(self.witness, "_enqueue", side_effect=ErasureAuthorityError("simulated journal outage")):
            await self.post("confirm", action=ACTION, confirmation=prepared["confirmation"], status=403)
        request_id = self.db.execute("SELECT request_id FROM private_vault_clear_pending").fetchone()[0]
        self.assertTrue(self.paths[1].exists())
        config = {
            "source": str(self.fx.vault_db.execute("PRAGMA database_list").fetchone()[2]),
            "witness": str(self.witness.root),
            "lineage": self.lineage,
            "author": self.fx.author_key.hex(),
            "authority": self.witness_key.hex(),
            "now": self.fx.now + 10,
        }
        code = """
import json, os, sqlite3, sys
from pathlib import Path
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
class ProcessExit(CiphertextFiles):
    def reconcile_stopped(self, attachments, *, vault_id=None):
        os._exit(73)
config = json.load(sys.stdin)
path = Path(config["source"])
db = sqlite3.connect(path)
db.execute("PRAGMA foreign_keys=ON")
witness = SQLiteErasureWitness(Path(config["witness"]), path.parent,
                               lineage=config["lineage"], authority_key=bytes.fromhex(config["authority"]))
witness.replay_stopped(db, ProcessExit(path.parent / "objects"),
                       author_key=bytes.fromhex(config["author"]), now=config["now"])
"""
        child = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-B", "-c", code],
            input=json.dumps(config),
            text=True,
            capture_output=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(child.returncode, 73, child.stderr)
        self.assert_cleared()
        self.assertTrue(self.paths[1].exists())
        with self.assertRaisesRegex(ErasureAuthorityError, "pending"), self.witness.fence():
            self.fail("Unreconciled ciphertext cannot be acknowledged")
        with self.assertRaisesRegex(VaultBackupError, "pending"):
            self.restore(old, "old-source-without-reservation")
        restarted = SQLiteErasureWitness(
            self.witness.root, self.witness.archive_root, lineage=self.lineage, authority_key=self.witness_key
        )
        receipt = self.apply(witness=restarted)
        self.assertEqual(receipt.request_id, request_id)
        self.assertFalse(self.paths[1].exists())
        self.assertTrue(self.paths[2].exists())
        self.assertIsNone(
            restarted.replay_stopped(self.db, self.objects, author_key=self.fx.author_key, now=self.fx.now + 20)
        )

    async def test_scoped_cleanup_keeps_other_vault_orphan_and_waits_for_unassigned_stage(self):
        other = self.objects.root / f"{SECOND['vault_id']}-{uuid4().hex}.age"
        other.write_bytes(b"synthetic ciphertext from a different owner")
        await self.stage()
        stage = self.objects.root / f"stage-{uuid4().hex}.part"
        stage.write_bytes(b"unassigned ciphertext staging fixture")
        with self.assertRaisesRegex(ValueError, "unassigned staged attachment"):
            self.apply()
        self.assertEqual(self.fx.vault.paired_status(1).consent_epoch, 1)
        self.assertTrue(stage.exists())
        self.assertTrue(self.paths[1].exists())
        self.assertTrue(other.exists())
        stage.unlink()  # A separate stopped maintenance operation resolved the unknown stage.
        self.apply()
        self.assert_cleared()
        self.assertTrue(other.exists())
        self.assertFalse(self.paths[1].exists())
        self.assertTrue(self.paths[2].exists())

    def recovery_proof(self, actor, *, now):
        record, attachment = ProofSealer(), ProofSealer()
        pair = PairedVaultEnrollment(self.fx.vault, record, attachment)
        challenge = pair.begin_recovery(actor, now=now)
        proof = pair.confirm(
            actor,
            challenge.ref.scope.challenge_id,
            "recover",
            PairAnswers(
                record.payloads[challenge.record_ciphertext][1]["answer"],
                attachment.payloads[challenge.attachment_ciphertext][1]["answer"],
            ),
            now=now,
        )
        return pair, proof

    async def test_shorter_future_retention_is_separate_and_keeps_old_ciphertext(self):
        before = self.snapshot_owner(FIRST)
        legacy_file = self.paths[1]
        actor = VerifiedVaultSession(1, "a" * 64, self.fx.now + 120)
        pair, proof = self.recovery_proof(actor, now=self.fx.now)
        changed = pair.set_capture(
            actor, expected_epoch=1, enabled=True, retention_seconds=300, proof_id=proof.challenge_id, now=self.fx.now
        )
        self.assertEqual((changed.retention_seconds, changed.consent_epoch), (300, 2))
        self.assertEqual(self.snapshot_owner(FIRST)[1:], before[1:])
        fresh = self.fx.add(1, record_id(3), "New synthetic capture", live=True, born=self.fx.now + 1)
        self.assertEqual(fresh.ref.expires_at, self.fx.now + 301)
        self.assertEqual(fresh.ref.consent_epoch, 2)
        self.assertTrue(legacy_file.exists())
        with self.witness.fence() as head:
            self.assertEqual(head.checkpoint.sequence, 0)
