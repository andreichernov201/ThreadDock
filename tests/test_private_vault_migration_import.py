import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from secrets import token_bytes
from unittest import IsolatedAsyncioTestCase
from uuid import uuid4

from archive.private_vault_enrollment import VaultAccessDenied
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.rehearsal import NOW
from prototypes.private_vault.sqlite_store import SQLiteVaultStore
from tests.test_private_vault_saved_migration import SavedMigrationFixture


class PausedMigrationImportTests(SavedMigrationFixture, IsolatedAsyncioTestCase):
    tied_edits = True
    file_registry = True

    def setUp(self):
        super().setUp()
        from prototypes.private_vault import migration_import
        from prototypes.private_vault.erasure_authority import SQLiteErasureWitness

        self.importer = migration_import
        self.ready = self.root / "paused-vault"
        witness_root = self.root / "erasure-witness"
        witness_root.mkdir(mode=0o700)
        self.witness = SQLiteErasureWitness(
            witness_root, self.registry_root, lineage=uuid4().hex, authority_key=token_bytes(32)
        )
        self.witness.bootstrap_stopped(self.db, author_key=self.author_key)

    async def approval(self):
        saved = await self.run_migration()
        with self.witness.fence() as head:
            return self.importer.ImportApproval(self.ready, saved, head)

    def import_candidate(self, approval, **overrides):
        settings = {
            "approval": approval,
            "cipher": self.cipher,
            "source_blobs": self.blobs,
            "consents": self.grants,
            "registry": self.db,
            "author_key": self.author_key,
            "erasure_fence": self.witness.fence,
            "routing_key": b"m" * 32,
            "clock": lambda: NOW,
        } | overrides
        return self.importer.import_saved_rehearsal(self.source, self.target, self.ready, **settings)

    def assert_no_paused(self):
        self.assertFalse(self.ready.exists())
        self.assertFalse(list(self.root.glob(".vault-import-paused-*")))

    def apply_erasure(self, kind, *, now=NOW, sender=None):
        from prototypes.private_vault.erasure_authority import ErasureIntent

        with self.witness.fence() as before:
            sequence = before.checkpoint.sequence
        author = None if sender is None else AuthorLedger(self.db, self.author_key).exclusion(sender)
        revision = None if sender is None else self.store.author_status(sender).revision
        self.witness.enqueue(self.witness.sign(ErasureIntent(uuid4().hex, sequence, kind, now, author, revision)))
        files = CiphertextFiles(self.registry_root / "objects")
        self.witness.replay_stopped(self.db, files, author_key=self.author_key, now=now)

    async def test_real_store_reads_paused_versions_and_saved_bytes_without_new_live_grant(self):
        approval = await self.approval()
        legacy_before = self.migration.source_fingerprint(self.source)
        bundle_before = self.migration.source_fingerprint(self.target / self.migration.DATABASE)
        receipt = self.import_candidate(approval)
        self.assertEqual((receipt.records, receipt.attachments), (4, 1))
        self.assertEqual(self.migration.source_fingerprint(self.source), legacy_before)
        self.assertEqual(self.migration.source_fingerprint(self.target / self.migration.DATABASE), bundle_before)
        self.assertEqual(self.blob_sha(), self.expected_blob_sha)
        self.assertEqual(self.db.execute("SELECT count(*) FROM private_vault_records_v2").fetchone()[0], 0)
        self.assertTrue(self.store.paired_status(1).capture_enabled)
        self.scan_no_plaintext(self.ready.rglob("*"))
        (copied,) = approval.saved.objects
        with closing(sqlite3.connect(self.ready / self.migration.DATABASE)) as db:
            vault = SQLiteVaultStore(db, author_key=self.author_key)
            with self.witness.fence() as head:
                head.require_applied(db, self.author_key)
            self.assertIsNone(vault.paired_recipients_for_capture(1))
            self.assertIsNone(vault.paired_recipients_for_capture(2))
            self.assertIsNone(vault.get(2, copied.parent_id, now=NOW))
            self.assertIsNone(vault.get_attachment(2, copied.ref.record_id, now=NOW))
            self.assertEqual(db.execute("SELECT count(*) FROM private_vault_challenges").fetchone()[0], 0)
            self.assertEqual(
                db.execute("SELECT count(*) FROM private_vault_records_v2 WHERE author_tag IS NOT NULL").fetchone()[0],
                4,
            )
            self.assertEqual(vault.paired_status(1).consent_epoch, copied.ref.consent_epoch + 1)
            saved = vault.get_attachment(1, copied.ref.record_id, now=NOW)
            self.assertEqual(saved, copied)
            parent = vault.get(1, saved.parent_id, now=NOW)
            top = self.decrypt(1, parent.ciphertext, parent.ref.seal_info(1))["capture"]["payload"]
            self.assertEqual(top["body"], "Final edit at the same second — проверка")
            self.assertEqual(top["legacy_import"]["position_from_latest"], 0)
            self.assertEqual(top["legacy_import"]["media_metadata"][0]["attachment_record_id"], saved.ref.record_id)
            header, size, digest = self.read_media(self.ready / self.migration.OBJECTS / saved.object_name)
            self.assertEqual((size, digest), (self.size, self.plaintext_sha))
            self.assertEqual((header["media"]["protected"], header["media"]["ephemeral"]), (True, True))
            with self.assertRaises(VaultAccessDenied):
                vault.paired_writes().append(parent, now=NOW)
        with self.assertRaises(self.migration.MigrationRefused):
            self.import_candidate(approval)
        self.assertEqual(self.blob_sha(), self.expected_blob_sha)

    async def test_candidate_digest_or_destination_mismatch_refused_without_writes(self):
        approval = await self.approval()
        with self.assertRaisesRegex(self.migration.MigrationRefused, "destination"):
            self.import_candidate(replace(approval, destination=self.root / "other-generation"))
        path = self.target / self.migration.RECEIPT
        before = path.read_bytes()
        path.write_bytes(before + b"\n")
        with self.assertRaisesRegex(self.migration.MigrationRefused, "independent approval"):
            self.import_candidate(approval)
        self.assertEqual(path.read_bytes(), before + b"\n")
        self.assert_no_paused()

    async def test_damaged_saved_ciphertext_cannot_be_indexed_for_the_client(self):
        approval = await self.approval()
        (item,) = approval.saved.objects
        path = self.target / self.migration.OBJECTS / item.object_name
        with path.open("r+b") as stream:
            stream.seek(-1, 2)
            tail = stream.read(1)
            stream.seek(-1, 2)
            stream.write(bytes([tail[0] ^ 1]))
        with self.assertRaises(self.migration.MigrationRefused):
            self.import_candidate(approval)
        self.assert_no_paused()

    async def test_aged_candidate_or_unselected_owner_state_cannot_enter_target(self):
        approval = await self.approval()
        with self.assertRaises(self.migration.MigrationRefused):
            self.import_candidate(approval, clock=lambda: NOW + 31)
        self.store.ensure_pair(3)
        with self.assertRaisesRegex(self.migration.MigrationRefused, "only the selected"):
            self.import_candidate(approval)
        self.assert_no_paused()

    async def test_unknown_legacy_view_is_refused_instead_of_silently_disappearing(self):
        with closing(self.cipher.open_existing(self.source)) as db, db:
            row = db.execute("SELECT id,payload FROM archive_versions WHERE owner_id=1 LIMIT 1").fetchone()
            payload = json.loads(row["payload"])
            payload["temporary_kind"] = "unrecognized"
            db.execute("UPDATE archive_versions SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
        self.snapshot = self.migration.source_fingerprint(self.source)
        self.grants = tuple(replace(grant, source_sha256=self.snapshot) for grant in self.grants)
        with self.assertRaisesRegex(self.migration.MigrationRefused, "Invalid legacy temporary kind"):
            await self.approval()
        self.assert_no_paused()

    async def test_malformed_earlier_media_or_sequence_blocks_whole_import(self):
        with closing(self.cipher.open_existing(self.source, readonly=True)) as db:
            row = db.execute(
                "SELECT id,payload,sequence FROM archive_versions WHERE owner_id=1 ORDER BY changed_at,id LIMIT 1"
            ).fetchone()
        for field, value in (
            ("filename", "😀" * 161),
            ("mime_type", ["text/plain"]),
            ("size", 2**53),
            ("sequence", 2**53),
        ):
            with self.subTest(field=field):
                payload = json.loads(row["payload"])
                sequence = row["sequence"]
                if field == "sequence":
                    sequence = value
                else:
                    payload["media"][0][field] = value
                with closing(self.cipher.open_existing(self.source)) as db, db:
                    db.execute(
                        "UPDATE archive_versions SET payload=?,sequence=? WHERE id=?",
                        (json.dumps(payload), sequence, row["id"]),
                    )
                self.snapshot = self.migration.source_fingerprint(self.source)
                self.grants = tuple(replace(grant, source_sha256=self.snapshot) for grant in self.grants)
                self.target = self.root / f"candidate-{field}"
                if field == "sequence":
                    with self.assertRaisesRegex(self.migration.MigrationRefused, "Invalid legacy version order"):
                        await self.approval()
                    self.assert_no_paused()
                    self.assertEqual(self.migration.source_fingerprint(self.source), self.snapshot)
                    continue
                approval = await self.approval()
                with self.assertRaisesRegex(self.migration.MigrationRefused, "private timeline contract"):
                    self.import_candidate(approval)
                self.assert_no_paused()
                self.assertEqual(self.migration.source_fingerprint(self.source), self.snapshot)

    async def test_refreshed_approval_cannot_repopulate_a_cleared_vault(self):
        from prototypes.private_vault.owner_erasure import owner_reset_selection

        approval = await self.approval()
        files = CiphertextFiles(self.registry_root / "objects")
        selection = owner_reset_selection(self.db, 1, self.author_key)
        self.witness.request_owner_reset(
            self.db,
            files,
            expected=approval.erasure.checkpoint,
            selection=selection,
            owner_id=1,
            request_id=uuid4().hex,
            author_key=self.author_key,
            now=NOW,
        )
        self.witness.replay_stopped(self.db, files, author_key=self.author_key, now=NOW)
        with self.witness.fence() as current:
            fresh = replace(approval, erasure=current)
        with self.assertRaisesRegex(self.importer.MigrationRefused, "cleared vault"):
            self.import_candidate(fresh)
        self.assert_no_paused()

    async def test_stale_erasure_refused_even_when_candidate_and_source_unchanged(self):
        approval = await self.approval()
        self.apply_erasure("expiry-through")
        with self.assertRaisesRegex(self.migration.MigrationRefused, "erasure witness is not current"):
            self.import_candidate(approval)
        self.assert_no_paused()

    async def test_current_author_exclusion_still_refuses_older_source_versions(self):
        approval = await self.approval()
        self.apply_erasure("author-optout", sender=1)
        with self.witness.fence() as newer:
            latest = replace(approval, erasure=newer)
        with self.assertRaises(self.migration.MigrationRefused):
            self.import_candidate(latest)
        self.assert_no_paused()

    async def test_erasure_advanced_after_staging_prevents_publication(self):
        approval = await self.approval()
        visits = 0

        @contextmanager
        def fence():
            nonlocal visits
            visits += 1
            if visits == 2:
                self.apply_erasure("expiry-through")
            with self.witness.fence() as head:
                yield head

        with self.assertRaisesRegex(self.migration.MigrationRefused, "erasure witness is not current"):
            self.import_candidate(approval, erasure_fence=fence)
        self.assert_no_paused()

    async def test_pending_authority_or_false_applied_marker_fail_closed(self):
        from prototypes.private_vault.erasure_authority import ErasureIntent

        approval = await self.approval()
        proper = approval.erasure.applied_mac
        with self.db:
            self.db.execute("UPDATE private_vault_erasure_applied SET intent_mac=?", (b"x" * 32,))
        with self.assertRaises(self.migration.MigrationRefused):
            self.import_candidate(approval)
        with self.db:
            self.db.execute("UPDATE private_vault_erasure_applied SET intent_mac=?", (proper,))
        self.witness.enqueue(self.witness.sign(ErasureIntent(uuid4().hex, 0, "expiry-through", NOW)))
        with self.assertRaises(self.migration.MigrationRefused):
            self.import_candidate(approval)
        self.assert_no_paused()
