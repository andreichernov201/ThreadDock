"""Hidden capture budgets and expiry through the candidate Business Dispatcher."""

import asyncio
import errno
import sqlite3
from contextlib import closing
from unittest.mock import patch

from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_retention import HiddenContextBudget
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.backup import VaultBackupError, backup_stopped
from prototypes.private_vault.hidden_context_sweep import HiddenContextSweeper
from prototypes.private_vault.sqlite_store import SQLiteVaultStore
from tests import test_archive_retained_vault as retained
from tests.test_private_vault_enrollment import NOW


class HiddenContextTests(retained.RetainedVaultFixture):
    def set_budget(self, *, owner_objects=16, all_objects=32, owner_bytes=1 << 20, all_bytes=2 << 20):
        self.hidden_budget = HiddenContextBudget(owner_objects, owner_bytes, all_objects, all_bytes)
        self.store = SQLiteVaultStore(self.private, author_key=self.routing_key, hidden_budget=self.hidden_budget)
        self.adapter = self.build_adapter()

    @property
    def vault_id(self):
        return self.store.paired_status(20).vault_id

    def sweeper(self, *, limit=16, owner_id=20, store=None):
        return HiddenContextSweeper(
            store or self.store,
            self.files,
            owner_id=owner_id,
            vault_id=self.vault_id,
            batch_size=limit,
            clock=lambda: self.clock,
        )

    def hidden(self, owner):
        return self.private.execute(
            """SELECT count(*) FROM private_vault_live_history h JOIN private_vaults v USING (vault_id)
               WHERE v.owner_id=? AND h.retained=0""",
            (owner,),
        ).fetchone()[0]

    def pending(self):
        return self.private.execute("SELECT count(*) FROM private_vault_hidden_cleanup").fetchone()[0]

    async def send_new(self, identifier, owner=20):
        await self.feed(
            identifier,
            "business_message",
            self.message(owner, retained.INITIAL, message_id=identifier, date=self.clock),
        )

    async def test_per_owner_and_global_counts_preserve_replay_and_promotion(self):
        self.set_budget(owner_objects=2, all_objects=3)
        await self.connect(20)
        await self.open_other()
        await self.send_new(11)
        await self.send_new(12)
        await self.send_new(12)  # unchanged receipt uses no new space
        with self.assertLogs("archive.service", level="WARNING") as owner_cap:
            await self.send_new(13)
        self.assertIn("result=quota operation=message", "\n".join(owner_cap.output))
        self.assertEqual(self.hidden(20), 2)
        await self.send_new(14, 30)
        with self.assertLogs("archive.service", level="WARNING") as global_cap:
            await self.send_new(15, 30)
        self.assertIn("result=quota operation=message", "\n".join(global_cap.output))
        self.assertEqual((self.hidden(20), self.hidden(30)), (2, 1))
        self.clock = NOW + 1
        await self.feed(
            16, "edited_business_message", self.message(20, retained.EDITED, message_id=11, edit_date=self.clock)
        )
        await self.send_new(17, 30)
        self.assertEqual((self.hidden(20), self.hidden(30)), (1, 2))
        self.assertEqual(len(await self.opened(20)), 2)
        self.assertEqual(await self.opened(30), [])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(retained.INITIAL, retained.EDITED)

    async def test_text_charges_ciphertext_bytes_and_refuses_each_byte_cap(self):
        await self.connect(20)
        await self.open_other()
        await self.send_new(11)
        size = self.private.execute(
            """SELECT h.ciphertext_bytes,length(r.ciphertext) FROM private_vault_live_history h
               JOIN private_vault_records_v2 r USING (vault_id,record_id)"""
        ).fetchone()
        self.assertEqual(size[0], size[1])
        self.set_budget(owner_bytes=size[0], all_bytes=4 * size[0])
        with self.assertLogs("archive.service", level="WARNING") as owner_cap:
            await self.send_new(12)
        self.assertIn("result=quota", "\n".join(owner_cap.output))
        self.set_budget(owner_bytes=size[0], all_bytes=size[0])
        with self.assertLogs("archive.service", level="WARNING") as global_cap:
            await self.send_new(13, 30)
        self.assertIn("result=quota", "\n".join(global_cap.output))
        self.assert_counts(1, 0)
        self.assert_no_legacy_vault_writes()

    async def test_media_preflight_and_atomic_final_check_with_two_owners(self):
        self.set_budget(owner_bytes=1024, all_bytes=2048)
        await self.connect(20)
        await self.open_other()
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(11, "business_message", self.video())
        self.assertIn("result=quota", "\n".join(logs.output))
        self.assertEqual(self.source.opened, [])
        self.assert_no_trace()

        self.set_budget(owner_objects=2, all_objects=2)
        waiting, proceed = asyncio.Event(), asyncio.Event()

        async def hold():
            waiting.set()
            await proceed.wait()

        self.source.after_first = hold
        with self.assertLogs("archive.service", level="WARNING") as logs:
            incoming = asyncio.create_task(self.feed(12, "business_message", self.video()))
            try:
                await asyncio.wait_for(waiting.wait(), 3)
                # The media preflight succeeded, but this owner uses the last available global slot.
                await self.send_new(13, 30)
            finally:
                proceed.set()
                await incoming
        self.assertIn("result=quota", "\n".join(logs.output))
        self.assertEqual((self.hidden(20), self.hidden(30)), (0, 1))
        self.assert_counts(1, 0)
        self.assertEqual(list(self.files.root.iterdir()), [])
        self.assert_no_trace()
        self.assert_no_legacy_vault_writes()

    async def test_full_disk_does_not_publish_or_fall_back(self):
        await self.connect(20)
        with patch("prototypes.private_vault.attachment_store.os.fsync", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertLogs("archive.service", level="WARNING") as media_full:
                await self.feed(1, "business_message", self.video())
        self.assertIn("result=quota", "\n".join(media_full.output))
        db_error = sqlite3.OperationalError("synthetic SQLITE_FULL")
        db_error.sqlite_errorcode = sqlite3.SQLITE_FULL
        with patch.object(self.store, "_insert_record", side_effect=db_error):
            with self.assertLogs("archive.service", level="WARNING") as db_full:
                await self.send_new(2)
        self.assertIn("result=quota", "\n".join(db_full.output))
        self.assert_counts(0, 0)
        self.assertEqual(list(self.files.root.iterdir()), [])
        self.assert_no_trace()
        self.assert_no_legacy_vault_writes()

    async def test_periodic_scope_is_bounded_and_never_touches_visible_history(self):
        await self.connect(20)
        await self.open_other()
        for identifier, owner in ((11, 20), (12, 20), (13, 30)):
            await self.send_new(identifier, owner)
        self.clock = NOW + 60
        await self.send_new(14)
        self.clock += 1
        await self.feed(
            15,
            "edited_business_message",
            self.message(20, retained.EDITED, message_id=14, date=NOW + 60, edit_date=self.clock),
        )
        self.assertEqual(len(await self.opened()), 2)
        self.clock = NOW + 300
        with self.assertRaises(VaultAccessDenied):
            await self.sweeper(owner_id=30).sweep_once()
        worker = self.sweeper(limit=1)
        self.assertEqual((await worker.sweep_once()).expired_records, 1)
        self.assertEqual((self.hidden(20), self.hidden(30)), (1, 1))

        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop, interval=0.01))
        try:
            async with asyncio.timeout(3):
                while self.hidden(20):
                    await asyncio.sleep(0.01)
        finally:
            stop.set()
            await task
        self.assertEqual((self.hidden(20), self.hidden(30)), (0, 1))
        self.assertEqual(len(await self.opened()), 2)
        self.assert_counts(3, 0)

    async def test_paused_owner_can_expire_old_context_but_wrong_object_root_is_refused(self):
        await self.connect(20)
        await self.send_new(11)
        self.clock = NOW + 300
        self.enrollment.set_capture(
            self.vault_session, expected_epoch=1, enabled=False, retention_seconds=None, proof_id=None, now=self.clock
        )
        other_files = CiphertextFiles(self.root / "other-objects")
        wrong = HiddenContextSweeper(
            self.store, other_files, owner_id=20, vault_id=self.vault_id, clock=lambda: self.clock
        )
        with self.assertRaises(VaultAccessDenied):
            await wrong.sweep_once()
        self.assertEqual(self.hidden(20), 1)
        self.assertEqual((await self.sweeper().sweep_once()).expired_records, 1)
        with self.assertLogs("archive.service", level="WARNING") as paused:
            await self.send_new(12)
        self.assertIn("result=denied", "\n".join(paused.output))
        self.assert_counts(0, 0)
        self.assert_no_legacy_vault_writes()

    async def test_unsafe_journals_do_not_remove_hidden_index_or_object(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.video())
        self.clock = NOW + 300
        for journal, synchronous in (("off", 2), ("memory", 2), ("wal", 1)):
            with self.subTest(journal=journal, synchronous=synchronous):
                self.assertEqual(self.private.execute(f"PRAGMA journal_mode={journal}").fetchone()[0], journal)
                self.private.execute(f"PRAGMA synchronous={synchronous}")
                with self.assertRaisesRegex(VaultAccessDenied, "requires durable SQLite writes"):
                    await self.sweeper().sweep_once()
                self.assert_counts(1, 1)
                self.assertEqual(self.pending(), 0)
                self.assertEqual(len(list(self.files.root.iterdir())), 1)
        self.private.execute("PRAGMA synchronous=FULL")
        result = await self.sweeper().sweep_once()
        self.assertEqual((result.expired_records, result.removed_objects), (1, 1))

    async def test_source_directory_is_synced_before_unlink(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.video())
        self.clock = NOW + 300
        with patch(
            "prototypes.private_vault.hidden_context_sweep.sync_directory",
            side_effect=OSError("Synthetic source-directory sync interrupted"),
        ) as sync:
            with self.assertRaises(OSError):
                await self.sweeper().sweep_once()
        sync.assert_called_once_with(self.private_path.parent)
        self.assert_counts(0, 0)
        self.assertEqual(self.pending(), 1)
        self.assertEqual(len(list(self.files.root.iterdir())), 1)
        retried = await self.sweeper().sweep_once()
        self.assertEqual((retried.expired_records, retried.removed_objects, self.pending()), (0, 1, 0))

    async def test_inconsistent_pending_receipt_cannot_unlink_a_visible_attachment(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.video())
        self.clock = NOW + 1
        await self.feed(2, "deleted_business_messages", self.delete_event(20, 21))
        self.assertEqual(len(await self.opened()), 2)
        (record_id, size) = self.private.execute(
            "SELECT record_id,ciphertext_size FROM private_vault_attachments"
        ).fetchone()
        with self.private:
            self.private.execute(
                "INSERT INTO private_vault_hidden_cleanup VALUES (?,?,?)", (self.vault_id, record_id, size)
            )
        with self.assertRaisesRegex(VaultAccessDenied, "still has a live index"):
            await self.sweeper().sweep_once()
        self.assertEqual(len(await self.opened()), 2)
        self.assert_counts(2, 1)
        self.assertEqual(len(list(self.files.root.iterdir())), 1)
        self.assertEqual(self.pending(), 1)

    async def test_file_expiry_resumes_after_unlink_without_releasing_quota_early(self):
        self.set_budget(owner_objects=2, all_objects=2)
        await self.connect(20)
        await self.feed(10, "business_message", self.video())
        self.assert_counts(1, 1)
        row = self.private.execute(
            """SELECT h.objects,h.ciphertext_bytes,length(r.ciphertext)+a.ciphertext_size
               FROM private_vault_live_history h JOIN private_vault_records_v2 r USING (vault_id,record_id)
               JOIN private_vault_attachments a ON a.vault_id=h.vault_id AND a.parent_id=h.record_id"""
        ).fetchone()
        self.assertEqual(tuple(row), (2, row[2], row[2]))
        self.clock = NOW + 300
        remove = self.files.remove_expired_hidden

        def lose_receipt(objects):
            remove(objects)
            raise OSError("Synthetic failure after durable unlink")

        with patch.object(self.files, "remove_expired_hidden", side_effect=lose_receipt):
            with self.assertRaises(OSError):
                await self.sweeper().sweep_once()
        self.assert_counts(0, 0)
        self.assertEqual(self.pending(), 1)
        self.assertEqual(list(self.files.root.iterdir()), [])
        with self.witness.fence() as current:
            expected = current.checkpoint
        with self.assertRaisesRegex(VaultBackupError, "unfinished hidden attachment expiry"):
            backup_stopped(
                self.private,
                self.files,
                self.root / "expiry-backup",
                applied_erasure=expected,
                erasure_fence=self.witness.fence,
                author_key=self.routing_key,
            )
        replacement = self.video(date=self.clock, message_id=90)
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(11, "business_message", replacement)
        self.assertIn("result=quota", "\n".join(logs.output))
        self.assertEqual(len(self.source.opened), 1)
        with closing(sqlite3.connect(self.private_path)) as db:
            reopened = SQLiteVaultStore(db, author_key=self.routing_key, hidden_budget=self.hidden_budget)
            outcome = await self.sweeper(store=reopened).sweep_once()
        self.assertEqual((outcome.expired_records, outcome.removed_objects, self.pending()), (0, 0, 0))
        backup_stopped(
            self.private,
            self.files,
            self.root / "expiry-backup",
            applied_erasure=expected,
            erasure_fence=self.witness.fence,
            author_key=self.routing_key,
        )
        await self.feed(12, "business_message", replacement)
        self.assertEqual(len(self.source.opened), 2)
        self.assert_counts(1, 1)
        self.assert_no_trace()
