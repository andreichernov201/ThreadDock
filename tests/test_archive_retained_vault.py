"""Synthetic Business Dispatcher through the exact managed ciphertext read policy."""

import asyncio
import secrets
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from archive.private_vault_attachment_read import AttachmentSelection
from archive.private_vault_enrollment import VaultAccessDenied
from prototypes.private_vault.attachment_read_adapter import SQLiteCiphertextAttachments
from prototypes.private_vault.backup import DATABASE, OBJECTS, backup_stopped
from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
from prototypes.private_vault.hidden_context_sweep import HiddenContextSweeper
from prototypes.private_vault.timeline_read_adapter import SQLiteManagedCiphertextHistory
from prototypes.private_vault.timeline_store import SQLiteCiphertextHistory
from tests import test_archive_paired_media_ingress as ingress
from tests import test_private_vault_paired as pairs
from tests.test_private_vault_enrollment import NOW, session

INITIAL = "Synthetic original kept behind capture history"
EDITED = "Synthetic edited content"


class RetainedVaultFixture(ingress.PairedMediaFixture):
    quota_bytes = 4096
    object_directory = "objects"

    def configure_writer(self):
        super().configure_writer()
        witness_root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.witness = SQLiteErasureWitness(
            witness_root, self.root, lineage=uuid4().hex, authority_key=secrets.token_bytes(32)
        )
        self.witness.bootstrap_stopped(self.private, author_key=self.routing_key)
        with self.witness.fence() as genesis:
            head = genesis.checkpoint
        history = SQLiteCiphertextHistory(self.private, author_key=self.routing_key)
        self.history = SQLiteManagedCiphertextHistory(history, witness=self.witness, expected_erasure=lambda: head)
        self.attachment_reader = SQLiteCiphertextAttachments(
            history, self.files, witness=self.witness, expected_erasure=lambda: head
        )

    def routing(self):
        return replace(
            super().routing(),
            delete_vault=self.write_delete,
            invalidate_vault_author=self.invalidate_author,
            invalidate_vault_connection=self.invalidate_connection,
        )

    async def write_delete(self, item, authorize):
        return await self.adapter.delete(item, authorize)

    def invalidate_author(self, sender_id):
        self.adapter.author_policy_changed(sender_id)

    def invalidate_connection(self, owner_id):
        self.adapter.connection_changed(owner_id)

    async def open_other(self):
        who = session(30, now=NOW - 1)
        proof = self.enrollment.begin_enrollment(who, pairs.keys(2), now=NOW - 1)
        grant = self.enrollment.confirm(
            who, proof.ref.scope.challenge_id, "enroll", self.answer_pair(proof), now=NOW - 1
        )
        self.enrollment.set_capture(
            who, expected_epoch=0, enabled=True, retention_seconds=300, proof_id=grant.challenge_id, now=NOW - 1
        )
        await self.connect(30)

    async def opened(self, owner=20):
        with self.history.view(owner) as view:
            records = await view.read(view.scope(owner), after="", limit=32, now=self.clock)
        return [self.record_sealer.payloads[record.ciphertext][1]["capture"] for record in records]

    def delete_event(self, owner, *ids):
        return {
            "business_connection_id": f"conn-{owner}",
            "chat": {"id": 100 + owner, "type": "private", "first_name": "Fixture chat"},
            "message_ids": list(ids),
        }


class RetainedVaultDispatcherTests(RetainedVaultFixture):
    async def test_initial_and_metadata_only_stay_hidden_then_edit_promotes_only_one_owner(self):
        for owner in (10, 20):
            await self.connect(owner)
        await self.open_other()
        for owner in (10, 20, 30):
            await self.feed(1, "business_message", self.message(owner, INITIAL, message_id=77))
        self.assertEqual(await self.opened(), [])
        self.assertEqual(await self.opened(30), [])
        self.assertEqual(self.app.archive.repository.events(10)["items"], [])
        self.clock = NOW + 1
        await self.feed(2, "edited_business_message", self.message(20, INITIAL, edit_date=self.clock, message_id=77))
        self.assertEqual(await self.opened(), [])
        self.clock = NOW + 2
        with self.assertLogs("archive.service", level="WARNING") as wrong_author:
            await self.feed(
                3,
                "edited_business_message",
                self.message(
                    20,
                    EDITED,
                    edit_date=self.clock,
                    message_id=77,
                    **{"from": {"id": 121, "first_name": "Different fixture sender", "is_bot": False}},
                ),
            )
        self.assertIn("result=unresolved", "\n".join(wrong_author.output))
        self.assertEqual(await self.opened(), [])
        self.clock = NOW + 3
        for owner in (10, 20):
            update = self.message(owner, EDITED, edit_date=self.clock, message_id=77)
            await self.feed(4, "edited_business_message", update)
            await self.feed(4, "edited_business_message", update)
        records = await self.opened()
        self.assertEqual({row["payload"]["body"] for row in records}, {INITIAL, EDITED})
        self.assertEqual(sum(row["edited_update"] for row in records), 1)
        self.assertEqual(await self.opened(30), [])
        self.assertEqual([row["kind"] for row in self.app.archive.repository.events(10)["items"]], ["edited"])
        self.assert_no_legacy_vault_writes()
        # The same synthetic bodies occur in the separate legacy owner's DB; check the Vault bytes only here.
        self.assertTrue(
            all(marker not in self.private_path.read_bytes() for marker in (INITIAL.encode(), EDITED.encode()))
        )

    async def test_retained_edit_keeps_author_evidence_without_extending_hidden_original(self):
        day = 86400
        # The enrolled owner chose ten-day retention before these updates arrived.
        with self.private:
            self.private.execute("UPDATE private_vaults SET retention_seconds=? WHERE owner_id=20", (10 * day,))
        await self.connect(20)
        await self.feed(1001, "business_message", self.message(20, INITIAL))
        await self.feed(1002, "business_message", self.message(20, "Unchanged hidden original", message_id=22))
        self.clock = NOW + 1
        await self.feed(1003, "edited_business_message", self.message(20, EDITED, edit_date=self.clock))
        deadlines = dict(
            self.private.execute(
                """SELECT h.kind,o.proof_until FROM private_vault_page_order o JOIN private_vault_live_history h USING(vault_id,record_id) WHERE proof IS NOT NULL"""
            )
        )
        self.assertEqual(deadlines, {"edit": NOW + 10 * day, "initial": NOW + 3 * day})
        self.clock = NOW + 4 * day
        self.adapter = self.build_adapter()
        with self.assertLogs("archive.service", level="WARNING") as outside:
            await self.feed(1004, "deleted_business_messages", self.delete_event(20, 22))
        self.assertIn("result=unresolved", "\n".join(outside.output))
        # A late change with verified original author is retained, even after restart.
        await self.feed(1005, "edited_business_message", self.message(20, "Fourth day", edit_date=self.clock))
        self.clock = NOW + 5 * day
        await self.feed(1006, "deleted_business_messages", self.delete_event(20, 21))
        actual = sorted(await self.opened(), key=lambda row: row["update_id"])
        self.assertEqual([row["update_id"] for row in actual], [1001, 1003, 1005, 1006])
        self.assertTrue(actual[-1]["deleted_update"])
        self.assertTrue(all(row["sender_id"] == 120 for row in actual))
        self.clock = NOW + 10 * day
        self.assertEqual(await self.opened(), [])

    async def test_later_dated_edit_can_follow_weekly_telegram_sequence_reset(self):
        with self.private:
            self.private.execute("UPDATE private_vaults SET retention_seconds=NULL WHERE owner_id=20")
        await self.connect(20)
        await self.feed(1001, "business_message", self.message(20, INITIAL))
        self.clock = NOW + 2
        await self.feed(1002, "edited_business_message", self.message(20, EDITED, edit_date=self.clock))
        self.clock = NOW + 8 * 86400
        # Deletes do not include an authenticated event timestamp. Never infer one
        # from a later receipt; a lower update ID alone is insufficient evidence.
        with self.assertLogs("archive.service", level="WARNING") as unknown:
            await self.feed(1, "deleted_business_messages", self.delete_event(20, 21))
        self.assertIn("result=unresolved", "\n".join(unknown.output))
        await self.feed(2, "edited_business_message", self.message(20, "Week two", edit_date=self.clock))
        await self.feed(3, "deleted_business_messages", self.delete_event(20, 21))
        self.assertEqual(sorted(row["update_id"] for row in await self.opened()), [2, 3, 1001, 1002])

    async def test_same_second_edits_follow_verified_update_ids_not_receipt_ids(self):
        await self.connect(20)
        await self.feed(1001, "business_message", self.message(20, INITIAL))
        self.clock = NOW + 1
        first = self.message(20, EDITED, edit_date=self.clock)
        latest = self.message(20, "Synthetic second edit", edit_date=self.clock)
        await self.feed(1003, "edited_business_message", first)
        await self.feed(1005, "edited_business_message", latest)
        await self.feed(1005, "edited_business_message", latest)
        await self.feed(1007, "edited_business_message", latest)  # newer, unchanged
        saved = self.private.execute(
            "SELECT position,kind,changed_at FROM private_vault_live_history ORDER BY position"
        ).fetchall()
        self.assertEqual(
            [tuple(row) for row in saved],
            [
                (1, "initial", NOW),
                (2, "edit", self.clock),
                (3, "edit", self.clock),
            ],
        )
        with self.assertLogs("archive.service", level="WARNING") as stale:
            for update_id in (1004, 1006, 1007):
                await self.feed(
                    update_id, "edited_business_message", self.message(20, "Stale edit", edit_date=self.clock)
                )
            await self.feed(1006, "deleted_business_messages", self.delete_event(20, 21))
        self.assertEqual(sum("result=unresolved" in line for line in stale.output), 4)
        captures = sorted(await self.opened(), key=lambda row: row["update_id"])
        self.assertEqual(
            [(row["update_id"], row["payload"]["body"]) for row in captures],
            [(1001, INITIAL), (1003, EDITED), (1005, "Synthetic second edit")],
        )
        self.assert_counts(3, 0)
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(INITIAL, EDITED, "Synthetic second edit", "Stale edit")

        self.adapter = self.build_adapter()
        await self.feed(1008, "edited_business_message", self.message(20, "New edit", edit_date=self.clock))
        self.assert_counts(4, 0)

    async def test_unchanged_newer_edit_invalidates_pending_older_same_second(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.message(20, INITIAL))
        waiting, proceed = asyncio.Event(), asyncio.Event()
        prepare = self.adapter._prepare

        async def hold(plan, item):
            if item["update_id"] == 2:
                waiting.set()
                await proceed.wait()
            return await prepare(plan, item)

        self.clock = NOW + 1
        with patch.object(self.adapter, "_prepare", side_effect=hold):
            with self.assertLogs("archive.service", level="WARNING") as logs:
                delayed = asyncio.create_task(
                    self.feed(2, "edited_business_message", self.message(20, EDITED, edit_date=self.clock))
                )
                try:
                    await asyncio.wait_for(waiting.wait(), 3)
                    await self.feed(3, "edited_business_message", self.message(20, INITIAL, edit_date=self.clock))
                finally:
                    proceed.set()
                    await delayed
        self.assertIn("result=denied operation=edit", "\n".join(logs.output))
        self.assertEqual(await self.opened(), [])
        self.assert_counts(1, 0)
        await self.feed(4, "edited_business_message", self.message(20, EDITED, edit_date=self.clock))
        self.assertEqual(len(await self.opened()), 2)
        self.assert_no_legacy_vault_writes()

    async def test_known_deletion_promotes_history_once_unseen_is_unresolved(self):
        await self.connect(20)
        await self.open_other()
        for owner in (20, 30):
            await self.feed(
                1,
                "business_message",
                self.message(
                    owner,
                    INITIAL,
                    message_id=77,
                    **{"from": {"id": owner, "first_name": "Fixture sender", "is_bot": False}},
                ),
            )
        self.assertEqual(await self.opened(), [])
        self.clock = NOW + 2
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(2, "deleted_business_messages", self.delete_event(20, 77, 77, 99))
        await self.feed(3, "deleted_business_messages", self.delete_event(20, 77))
        records = await self.opened()
        self.assertEqual(len(records), 2)
        (deleted,) = [row for row in records if row.get("deleted_update")]
        self.assertEqual((deleted["sender_id"], deleted["outgoing"], deleted["telegram_id"]), (20, True, 77))
        self.assertEqual(deleted["payload"]["body"], "")
        self.assertIn("result=unresolved operation=delete", "\n".join(logs.output))
        self.assertEqual(await self.opened(30), [])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(INITIAL)

    async def test_first_explicit_edit_discloses_missing_original(self):
        await self.connect(20)
        self.clock = NOW + 1
        await self.feed(1, "edited_business_message", self.message(20, EDITED, edit_date=self.clock))
        (record,) = await self.opened()
        self.assertTrue(record["edited_update"])
        self.assertTrue(record["original_missing"])
        self.assert_no_plaintext(EDITED)

    async def test_restart_recovers_proof_but_reconnect_or_author_optout_revokes_it(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.message(20, INITIAL))
        self.adapter = self.build_adapter()
        self.clock = NOW + 1
        await self.feed(2, "edited_business_message", self.message(20, EDITED, edit_date=self.clock))
        await self.feed(3, "deleted_business_messages", self.delete_event(20, 21))
        self.assertEqual(len(await self.opened()), 3)
        await self.feed(4, "business_message", self.message(20, INITIAL, message_id=22))
        await self.connect(20, enabled=False)
        await self.connect(20, enabled=True)
        with self.assertLogs("archive.service", level="WARNING") as after_reconnect:
            await self.feed(5, "deleted_business_messages", self.delete_event(20, 22))
        self.assertIn("result=unresolved", "\n".join(after_reconnect.output))

        await self.feed(6, "business_message", self.message(20, INITIAL, message_id=23))
        for excluded in (True, False):
            self.app.archive.repository.set_author_optout(120, excluded)
            self.app.archive.author_policy_changed(120)
            with self.assertLogs("archive.service", level="WARNING") as after_policy:
                await self.feed(7, "deleted_business_messages", self.delete_event(20, 23))
            self.assertIn("result=unresolved", "\n".join(after_policy.output))
        self.assertEqual(len(await self.opened()), 3)
        self.assert_counts(5, 0)
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(INITIAL, EDITED)

    async def test_hidden_media_lookup_and_metadata_only_edit_do_not_open_or_promote(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.video())
        parent_id, child_id = self.private.execute(
            "SELECT parent_id,record_id FROM private_vault_attachments"
        ).fetchone()
        parent = self.store.get(20, parent_id, now=NOW)
        child = self.store.get_attachment(20, child_id, now=NOW)
        selection = AttachmentSelection(parent.ref, child.ref)
        with self.assertRaises(VaultAccessDenied):
            with self.attachment_reader.prepare(20, selection, now=NOW):
                self.fail("Unretained ordinary file must not be disclosed")
        self.clock = NOW + 1
        metadata_only = self.video(edit_date=self.clock)
        metadata_only["video"]["file_id"] = "synthetic-rotated-token"
        await self.feed(2, "edited_business_message", metadata_only)
        self.assertEqual(len(self.source.opened), 1)
        self.assertEqual(await self.opened(), [])
        changed = self.video(edit_date=self.clock) | {"caption": EDITED}

        async def fail_stream():
            raise OSError("Synthetic replacement stream stopped")

        self.source.after_first = fail_stream
        with self.assertLogs("archive.service", level="WARNING") as failure:
            await self.feed(3, "edited_business_message", changed)
        self.assertIn("result=failed", "\n".join(failure.output))
        self.assertEqual(await self.opened(), [])
        self.source.after_first = None
        await self.feed(3, "edited_business_message", changed)
        self.assertEqual(len(await self.opened()), 2)
        with self.attachment_reader.prepare(20, selection, now=self.clock) as allowed:
            self.assertEqual(allowed.permit.selection, selection)
        self.clock = NOW + 3
        await self.feed(4, "deleted_business_messages", self.delete_event(20, 21))
        self.assertEqual(len(await self.opened()), 3)
        self.assert_counts(3, 2)
        self.assert_no_trace()
        self.assert_no_plaintext(EDITED)

    async def test_delete_uses_unchanged_anchor_even_if_edit_publishes_during_seal(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.message(20, INITIAL))
        waiting, proceed = asyncio.Event(), asyncio.Event()
        prepare = self.adapter._prepare

        async def hold(plan, item):
            if item.get("deleted_update"):
                waiting.set()
                await proceed.wait()
            return await prepare(plan, item)

        self.clock = NOW + 1
        with patch.object(self.adapter, "_prepare", side_effect=hold):
            with self.assertLogs("archive.service", level="WARNING") as logs:
                deletion = asyncio.create_task(self.feed(2, "deleted_business_messages", self.delete_event(20, 21)))
                try:
                    await asyncio.wait_for(waiting.wait(), 3)
                    await self.feed(3, "edited_business_message", self.message(20, EDITED, edit_date=self.clock))
                finally:
                    proceed.set()
                    await deletion
        self.assertIn("result=denied operation=delete", "\n".join(logs.output))
        self.assertFalse(any(row.get("deleted_update") for row in await self.opened()))
        self.assert_counts(2, 0)

    async def test_stopped_backup_excludes_hidden_context_and_expiry_reaps_ciphertext(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.video())
        snapshot = self.root / "stopped-backup"
        with self.witness.fence() as expected:
            head = expected.checkpoint
        digest = backup_stopped(
            self.private,
            self.files,
            snapshot,
            applied_erasure=head,
            erasure_fence=self.witness.fence,
            author_key=self.routing_key,
        )
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        with closing(sqlite3.connect(snapshot / DATABASE)) as copied:
            self.assertEqual(copied.execute("SELECT count(*) FROM private_vault_records_v2").fetchone()[0], 0)
            self.assertEqual(copied.execute("SELECT count(*) FROM private_vault_live_history").fetchone()[0], 0)
        self.assertEqual(list((snapshot / OBJECTS).iterdir()), [])
        self.assert_counts(1, 1)
        with self.assertRaises(VaultAccessDenied):
            self.store.purge_expired(now=NOW + 300)
        self.assert_counts(1, 1)
        self.clock = NOW + 300
        sweeper = HiddenContextSweeper(
            self.store,
            self.files,
            owner_id=20,
            vault_id=self.store.paired_status(20).vault_id,
            clock=lambda: self.clock,
        )
        result = await sweeper.sweep_once()
        self.assertEqual((result.expired_records, result.removed_objects), (1, 1))
        self.assert_counts(0, 0)
        self.assert_no_trace()
