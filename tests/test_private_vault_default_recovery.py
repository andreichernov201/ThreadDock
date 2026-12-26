"""Synthetic regression tests for the default Vault's rebuilt integration boundary."""

import os
import sqlite3
import sys
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import Message

from archive import telegram_identity
from archive.intake import ArchiveWriteMode, VaultCaptureDenied, VaultCaptureResult
from archive.private_vault_default import AUTHOR_RECONCILIATION, COHORT, VAULT_STARTED, initialize, permits_legacy
from archive.private_vault_enrollment import VaultAccessDenied, VerifiedVaultSession
from archive.private_vault_scope import PrivateScopeReview
from archive.private_vault_source import TelegramVaultSource
from archive.repository import ArchiveRepository
from prototypes.private_vault.intake_adapter import VaultIntakeBinding
from services.application import Application
from tests import test_private_vault_paired_http as pair_fixture
from tests.support import DatabaseFixture
from tests.test_private_vault_paired_http import KEYS, OTHER, OWNER, PairedHttpFixture


class DefaultArchiveTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        repo = ArchiveRepository(self.database)
        repo.ensure_owner(10)
        repo.update_owner(10, {"enabled": True})
        repo.ensure_owner(20)  # Authentication alone is not consent.
        self.bot = Bot(self.settings.token)
        self.bot.get_business_connection = AsyncMock(side_effect=AssertionError("Unexpected Telegram call in fixture"))
        self.addAsyncCleanup(self.bot.session.close)
        self.app = Application(self.settings, self.database, self.bot, None, private_archive_default=True)
        self.repo = self.app.archive.repository
        for owner in (10, 20):
            self.database.save_connection(f"private-{owner}", owner, True, True)
        self.repo.save_connection("private-10", 10, True, {"can_reply": True})

    def message(self, owner, number, **fields):
        return Message(
            message_id=number,
            chat={"id": owner + 100, "type": "private"},
            from_user={"id": owner + 100, "is_bot": False, "first_name": "Fixture"},
            date=int(time.time()),
            business_connection_id=f"private-{owner}",
            **fields,
        )

    async def test_default_no_plaintext_for_new_owner_and_restart_preserves_legacy(self):
        self.assertIs(self.app.archive._ingress_mode(10), ArchiveWriteMode.LEGACY)
        self.assertIs(self.app.archive._ingress_mode(20), ArchiveWriteMode.VAULT)
        with self.assertRaises(ValueError):
            self.repo.update_owner(20, {"enabled": True, "paused": False})
        self.assertTrue(self.repo.public_owner(20)["private_archive_pending"])
        self.assertIs(
            await self.app.archive.capture(self.message(20, 1, text="fixture private"), update_id=1),
            VaultCaptureResult.DENIED,
        )
        await self.app.archive.capture(self.message(10, 2, text="fixture legacy"), update_id=2)
        self.assertEqual(
            self.repo.db.execute("SELECT count(*) FROM archive_messages WHERE owner_id=20").fetchone()[0], 0
        )
        self.assertEqual(
            self.repo.db.execute("SELECT count(*) FROM archive_messages WHERE owner_id=10").fetchone()[0], 1
        )
        self.repo.ensure_owner(30)
        self.assertEqual(initialize(self.repo.db), frozenset({10}))
        self.assertFalse(permits_legacy(self.repo.db, 30))

    async def test_missing_corrupt_or_changed_routing_policy_never_reopens_legacy(self):
        for value in (None, "not-json", "[10,20]"):
            with self.repo.db:
                self.repo.db.execute("DELETE FROM state WHERE key=?", (COHORT,))
                if value is not None:
                    self.repo.db.execute("INSERT INTO state(key,value) VALUES (?,?)", (COHORT, value))
            self.assertIsNone(self.app.archive._ingress_mode(20))
            with self.assertRaises(RuntimeError):
                initialize(self.repo.db)
            self.assertIs(
                await self.app.archive.capture(self.message(20, 1, text="fixture"), update_id=1),
                VaultCaptureResult.DENIED,
            )
            self.assertEqual(
                self.repo.db.execute("SELECT count(*) FROM archive_messages WHERE owner_id=20").fetchone()[0], 0
            )
        with self.repo.db:
            self.repo.db.execute("DELETE FROM state WHERE key=?", (COHORT,))
        self.assertFalse(permits_legacy(self.repo.db, 20))
        with self.assertRaises(RuntimeError):
            initialize(self.repo.db)
        self.database.set_state(VAULT_STARTED, "prepared")
        self.assertFalse(permits_legacy(self.repo.db, 20))
        with self.assertRaises(RuntimeError):
            initialize(self.repo.db)

    async def test_restricted_and_unverified_telegram_shapes_never_reach_writer(self):
        writer = AsyncMock(return_value=VaultCaptureResult.STORED)
        self.app.archive._ingress = replace(self.app.archive._ingress, write_vault=writer, write_vault_media=writer)
        origin = {
            "type": "user",
            "date": int(time.time()),
            "sender_user": {"id": 999, "is_bot": False, "first_name": "Fixture"},
        }
        video = {
            "file_id": "fixture-file",
            "file_unique_id": "fixture-unique",
            "width": 16,
            "height": 16,
            "duration": 1,
            "file_size": 10,
        }
        rejected = [
            {"text": "ordinary", "is_disappearing": True},
            {"text": "ordinary", "ephemeral_message_id": 42},
            {"text": "ordinary", "forward_origin": origin},
            {"text": "ordinary", "forward_sender_name": "Fixture"},
            {"text": "ordinary", "forward_date": int(time.time())},
            {"text": "ordinary", "forward_signature": "Fixture"},
            {"text": "ordinary", "has_protected_content": True},
            {"text": "ordinary", "external_reply": {"origin": origin}},
            {"video": {**video, "is_disappearing": True}},
            {"video": {**video, "ephemeral_message_id": 42}},
            {"video": {**video, "has_protected_content": True}},
            {"video": {**video, "ttl_seconds": 1}},
        ]
        for number, fields in enumerate(rejected, 1):
            self.assertIs(
                await self.app.archive.capture(self.message(20, number, **fields), update_id=number),
                VaultCaptureResult.UNSUPPORTED,
            )
        writer.assert_not_awaited()
        self.assertIs(
            await self.app.archive.capture(self.message(20, 99, text="allowed", paid_star_count=1), update_id=99),
            VaultCaptureResult.STORED,
        )
        writer.assert_awaited_once()

    def test_author_exclusion_atomic_and_fence_cannot_be_cancelled_by_optin(self):
        self.database.set_state(VAULT_STARTED, "prepared")
        self.repo.db.execute("""CREATE TEMP TRIGGER fail_private_fence BEFORE INSERT ON state
            WHEN NEW.key='private-vault-author-reconciliation-v1'
            BEGIN SELECT RAISE(ABORT, 'fixture commit failure'); END""")
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                self.repo.set_author_optout(44, True)
            self.assertFalse(self.repo.author_excluded(44))
            self.assertFalse(self.repo.private_erasure_pending())
        finally:
            self.repo.db.execute("DROP TRIGGER fail_private_fence")
        self.repo.set_author_optout(44, True)
        # Simulated crash immediately after commit: both author identity and reconciliation fence are durable.
        reopened = ArchiveRepository(self.database)
        self.assertTrue(reopened.author_excluded(44))
        self.assertIsNotNone(
            reopened.db.execute("SELECT value FROM state WHERE key=?", (AUTHOR_RECONCILIATION,)).fetchone()
        )
        with self.assertRaises(ValueError):
            reopened.set_author_optout(44, False)
        self.assertTrue(reopened.author_excluded(44))


class ScopeReviewTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.repo = ArchiveRepository(self.database)
        initialize(self.repo.db)
        self.now = int(time.time())
        self.database.save_connection("scope", 20, True, True)
        for chat in (120, 121):
            self.database.touch_business_chat("scope", chat, self.now)
        self.actor = VerifiedVaultSession(20, "a" * 64, self.now + 240)
        self.second = VerifiedVaultSession(20, "b" * 64, self.now + 240)
        self.other = VerifiedVaultSession(30, "c" * 64, self.now + 240)
        self.state = None
        self.store = SimpleNamespace(paired_status=lambda owner: self.state if owner == 20 else None)
        self.binding = VaultIntakeBinding("scope", frozenset({120}), None)
        self.scope = self.review(self.binding)
        self.item = {"owner_id": 20, "connection_id": "scope", "source_chat_id": 120}

    def review(self, binding):
        return PrivateScopeReview(self.repo, {20: binding}, b"R" * 32, self.store)

    def paired(self, epoch, enabled, retention):
        self.state = SimpleNamespace(
            owner_id=20,
            vault_id="d" * 32,
            key_epoch=1,
            key_pair=object(),
            consent_epoch=epoch,
            capture_enabled=enabled,
            retention_seconds=retention,
        )

    def confirm(self, scope, actor, purpose, epoch=None, retention=None):
        reviewed = scope.review(actor, now=self.now)
        scope.confirm(
            actor, **reviewed, purpose=purpose, expected_epoch=epoch, retention_seconds=retention, now=self.now
        )

    def test_exact_owner_scope_review_and_same_session(self):
        self.assertEqual(self.scope.review(self.actor, now=self.now)["chat_ids"], [120])
        self.assertIsNone(self.scope.review(self.other, now=self.now))
        self.assertIsNone(
            self.review(VaultIntakeBinding("scope", frozenset({120, 122}), None)).review(self.actor, now=self.now)
        )
        with self.assertRaises(VaultAccessDenied):
            self.scope.require_enrollment(self.actor, now=self.now)
        self.confirm(self.scope, self.actor, "enrollment")
        self.scope.require_enrollment(self.actor, now=self.now)
        with self.assertRaises(VaultAccessDenied):
            self.scope.require_enrollment(self.second, now=self.now)

    def test_review_cannot_follow_replaced_key_generation(self):
        self.paired(0, False, None)
        self.confirm(self.scope, self.actor, "capture", 0, 3600)
        self.state.key_epoch = 2
        with self.assertRaises(VaultAccessDenied):
            self.scope.capture_grant(self.actor, expected_epoch=0, retention_seconds=3600, now=self.now)
        self.state.key_epoch = 1
        grant = self.scope.capture_grant(self.actor, expected_epoch=0, retention_seconds=3600, now=self.now)
        self.paired(1, True, 3600)
        self.state.vault_id = "e" * 32
        with self.assertRaises(VaultAccessDenied):
            self.scope.record_capture(self.actor, grant, self.state, now=self.now)
        self.assertFalse(self.scope.capture_approved(20))

    def test_crash_scope_expansion_and_reconnection_never_inherit_old_consent(self):
        self.paired(0, False, None)
        self.confirm(self.scope, self.actor, "capture", 0, 3600)
        grant = self.scope.capture_grant(self.actor, expected_epoch=0, retention_seconds=3600, now=self.now)
        self.paired(1, True, 3600)
        with self.assertRaises(VaultCaptureDenied):
            self.scope.require_capture(self.item)
        self.scope.record_capture(self.actor, grant, self.state, now=self.now)
        self.review(self.binding).require_capture(self.item)
        expanded = self.review(VaultIntakeBinding("scope", frozenset({120, 121}), None))
        with self.assertRaises(VaultCaptureDenied):
            expanded.require_capture({**self.item, "source_chat_id": 121})
        self.assertFalse(expanded.capture_approved(20))
        self.paired(2, False, 3600)
        self.confirm(expanded, self.actor, "capture", 2, 3600)
        grant = expanded.capture_grant(self.actor, expected_epoch=2, retention_seconds=3600, now=self.now)
        self.paired(3, True, 3600)
        expanded.record_capture(self.actor, grant, self.state, now=self.now)
        expanded.require_capture({**self.item, "source_chat_id": 121})
        self.assertFalse(self.scope.capture_approved(20))
        self.database.save_connection("scope", 20, False, False)
        self.database.save_connection("scope", 20, True, True)
        self.assertFalse(expanded.capture_approved(20))
        self.database.save_connection("scope", 30, True, True)
        self.assertFalse(self.repo.db.execute("SELECT 1 FROM business_chats WHERE connection_id='scope'").fetchone())
        self.assertIsNone(self.scope.review(self.actor, now=self.now))


class ScopedHTTPTests(PairedHttpFixture):
    init_data = pair_fixture.SignedPairedHTTPTests.init_data

    async def asyncSetUp(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        self.keys = {env: Ed25519PrivateKey.generate() for env in telegram_identity.TelegramEnvironment}
        pins = {env: key.public_key().public_bytes_raw() for env, key in self.keys.items()}
        self.enterContext(patch.dict(telegram_identity._PUBLIC_KEYS, pins, clear=True))
        await super().asyncSetUp()

    async def test_signed_review_is_mandatory_for_enrollment_and_consent(self):
        self.repo.update_owner(OWNER, {"enabled": False})
        self.repo.update_owner(OTHER, {"enabled": False})
        initialize(self.repo.db)
        self.database.save_connection("scope-owner", OWNER, True, True)
        self.database.touch_business_chat("scope-owner", 120, int(time.time()))
        scope = PrivateScopeReview(
            self.repo, {OWNER: VaultIntakeBinding("scope-owner", frozenset({120}), None)}, b"R" * 32, self.store
        )
        self.client = await self.pair_client(replace(self.pair_wiring, scope_review=scope), include_single=False)
        reviewed = (await self.pair_request("status"))["scope"]
        self.assertEqual(reviewed["chat_ids"], [120])
        self.assertIsNone((await self.pair_request("status", owner=OTHER))["scope"])
        await self.pair_request("enrollment/begin", recipients=KEYS, status=403)
        await self.pair_request(
            "scope/confirm", **reviewed, purpose="enrollment", expected_epoch=None, retention_seconds=None
        )
        second = await self.login(OWNER)
        await self.pair_request("enrollment/begin", headers=second, recipients=KEYS, status=403)
        challenge = await self.start_pair()
        proof = (await self.pair_request("proof/confirm", **self.pair_fields(challenge)))["proof"]
        grant = self.consent(0, proof["challenge_id"], retention=3600)
        await self.pair_request("capture", **grant, status=403)
        await self.pair_request(
            "scope/confirm", **reviewed, purpose="capture", expected_epoch=0, retention_seconds=3600
        )
        result = await self.pair_request("capture", **grant)
        self.assertTrue(result["scope_capture_approved"])
        self.assertTrue(scope.capture_approved(OWNER))


class SourceTests(unittest.TestCase):
    def test_custom_nonlocal_api_is_not_hosted_telegram(self):
        api = TelegramAPIServer.from_base("https://example.invalid", is_local=False)
        with self.assertRaises(ValueError):
            TelegramVaultSource(SimpleNamespace(session=SimpleNamespace(api=api)))


class PreparedRuntimeTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import hashlib
        import json
        import tempfile
        from dataclasses import asdict
        from pathlib import Path
        from uuid import uuid4

        from archive.private_vault_candidate import LICENSES, MANIFEST, MODULE, _receipt
        from prototypes.private_vault.attachment_store import CiphertextFiles
        from prototypes.private_vault.backup import DATABASE
        from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
        from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore

        super().setUp()
        self.repo = ArchiveRepository(self.database)
        self.repo.ensure_owner(10)
        self.repo.update_owner(10, {"enabled": True})
        self.bot = Bot(self.settings.token)
        self.bot.get_file = AsyncMock(side_effect=AssertionError("Unexpected Telegram source request"))
        self.addAsyncCleanup(self.bot.session.close)
        self.app = Application(self.settings, self.database, self.bot, None, private_archive_default=True)
        # Profile-admission fixture only; SQLCipher+isolated container acceptance is independent.
        self.app.archive.protected = object()
        self.app.archive.settings = replace(
            self.settings,
            media_mode="isolated",
            media_socket=str(self.root / "media.sock"),
            preview_socket=str(self.root / "preview.sock"),
        )
        if os.name != "posix":
            # Rejection must occur even before the runtime resolves a profile.
            self.profile = self.root / "missing-profile.json"
            return
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        archive, authority, pins, candidate = [root / name for name in ("archive", "witness", "pins", "candidate")]
        for path in (archive, authority, pins, candidate):
            path.mkdir(mode=0o700)
        self.path = archive / DATABASE
        self.path.touch(mode=0o600)
        db = sqlite3.connect(self.path)
        db.executescript(EXPERIMENT_SCHEMA)
        author, routing, witness_key = b"A" * 32, b"R" * 32, b"W" * 32
        store = SQLiteVaultStore(db, author_key=author)
        store.initialize_author_policy()
        self.files = CiphertextFiles(archive / "objects")
        self.witness = SQLiteErasureWitness(authority, archive, lineage=uuid4().hex, authority_key=witness_key)
        self.witness.bootstrap_stopped(db, author_key=author)
        self.checkpoint = pins / "latest.json"
        self.checkpoint.touch(mode=0o600)
        with self.witness.fence() as genesis:
            self.checkpoint.write_text(json.dumps(asdict(genesis.checkpoint)), encoding="ascii")
        db.close()
        for name, value in (("author", author), ("routing", routing), ("witness", witness_key)):
            path = pins / name
            path.touch(mode=0o600)
            path.write_bytes(value)
        module, licenses = b"export const fixture=true;\n", b"Synthetic fixture\n"
        (candidate / MODULE).write_bytes(module)
        (candidate / LICENSES).write_bytes(licenses)
        manifest = json.dumps(
            {
                "format": "threaddock.private-vault.browser-candidate.v1",
                "files": {MODULE: _receipt(module), LICENSES: _receipt(licenses)},
            }
        ).encode()
        (candidate / MANIFEST).write_bytes(manifest)
        # The executable is only pinned in this admission test, never invoked.
        age = Path(sys.executable).resolve()
        self.profile = pins / "profile.json"
        self.profile.touch(mode=0o600)
        self.value = {
            "archive_root": str(archive),
            "witness_root": str(authority),
            "checkpoint": str(self.checkpoint),
            "lineage": self.witness.lineage,
            "author_key": str(pins / "author"),
            "routing_key": str(pins / "routing"),
            "witness_key": str(pins / "witness"),
            "age": str(age),
            "age_sha256": hashlib.sha256(age.read_bytes()).hexdigest(),
            "candidate_dir": str(candidate),
            "candidate_sha256": hashlib.sha256(manifest).hexdigest(),
            "bindings": [{"owner_id": 20, "connection_id": "scope-20", "chat_ids": [120]}],
            "max_bytes": 1024,
            "quota_bytes": 2048,
        }
        self.author_key = author

    def pin(self):
        import hashlib
        import json

        raw = json.dumps(self.value).encode()
        self.profile.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def prepare(self):
        from archive.private_vault_runtime import prepare_runtime

        digest = self.pin() if os.name == "posix" else "0" * 64
        return prepare_runtime(self.app.archive, profile_path=str(self.profile), profile_sha256=digest)

    async def test_prepared_profile_admits_only_bound_owner_no_capture_before_scope(self):
        self.database.save_connection("scope-20", 20, True, True)
        self.database.touch_business_chat("scope-20", 120, int(time.time()))
        if os.name != "posix":
            # The protected isolated image runs on Linux. Native hosts without
            # POSIX ownership checks must not activate this profile.
            ingress = self.app.archive._ingress
            with self.assertRaisesRegex(ValueError, "requires POSIX file modes and ownership"):
                self.prepare()
            self.assertIs(self.app.archive._ingress, ingress)
            self.assertIs(self.app.archive._ingress_mode(10), ArchiveWriteMode.LEGACY)
            self.assertIs(self.app.archive._ingress_mode(20), ArchiveWriteMode.VAULT)
            self.assertIsNone(self.repo.db.execute("SELECT value FROM state WHERE key=?", (VAULT_STARTED,)).fetchone())
            self.bot.get_file.assert_not_awaited()
            return
        runtime = self.prepare()
        self.addCleanup(runtime.close)
        self.assertIs(self.app.archive._ingress_mode(10), ArchiveWriteMode.LEGACY)
        self.assertIs(self.app.archive._ingress_mode(20), ArchiveWriteMode.VAULT)
        self.assertIs(self.app.archive._ingress_mode(30), ArchiveWriteMode.VAULT)
        runtime.pairing.admit(20)
        with self.assertRaises(VaultAccessDenied):
            runtime.pairing.admit(30)
        self.assertFalse(runtime.pairing.scope_review.capture_approved(20))
        self.repo.set_author_optout(120, True)
        with self.assertRaises(VaultAccessDenied):
            runtime.pairing.recheck(20)
        self.assertTrue(self.repo.private_erasure_pending())
        self.bot.get_file.assert_not_awaited()

    def test_pending_author_not_cleared_by_unrelated_witness_or_hardlinked_store(self):
        from archive.private_vault_runtime import reconcile_author_exclusions_stopped
        from prototypes.private_vault.backup import VaultBackupError

        self.database.set_state(VAULT_STARTED, "prepared")
        self.repo.set_author_optout(120, True)
        if os.name != "posix":
            with self.assertRaisesRegex(ValueError, "requires POSIX file modes and ownership"):
                reconcile_author_exclusions_stopped(self.repo, None, None, None, None)
            self.assertTrue(self.repo.private_erasure_pending())
            return
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        try:
            with self.assertRaisesRegex(VaultBackupError, "Independent author reconciliation is incomplete"):
                reconcile_author_exclusions_stopped(self.repo, db, self.author_key, self.witness, self.checkpoint)
        finally:
            db.close()
        self.assertTrue(self.repo.private_erasure_pending())
        alias = self.path.with_name("alias.sqlite")
        os.link(self.path, alias)
        try:
            with self.assertRaisesRegex(ValueError, "ciphertext database"):
                self.prepare()
        finally:
            alias.unlink()
