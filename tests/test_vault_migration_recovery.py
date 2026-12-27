"""Owner-scoped import failpoints. No Telegram requests or live archive."""

from contextlib import closing
from unittest import IsolatedAsyncioTestCase

from archive.private_vault import RecordRef
from prototypes.private_vault.erasure_authority import ErasureAuthorityError
from prototypes.private_vault.rehearsal import NOW
from tests import test_vault_runtime
from tests.test_private_vault_saved_migration import SavedMigrationFixture


class ImportRecoveryTests(SavedMigrationFixture, IsolatedAsyncioTestCase):
    runtime = test_vault_runtime.RuntimeTests.runtime

    def setUp(self):
        super().setUp()
        self.target_runtime = self.runtime()
        self.store = self.target_runtime.store
        self.enrollment = self.target_runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "current.age-key"
        self.enroll(1)
        self.target_runtime.pause(1)

    async def transfer(self, plan=None, *, verify=False, clock=lambda: NOW):
        from archive.vault_migrate import migrate

        with closing(self.cipher.open_existing(self.source, readonly=True)) as src:
            return await migrate(
                src,
                self.blobs,
                self.target_runtime,
                self.age,
                1,
                (plan or {}).get("recipient"),
                approve_source=(plan or {}).get("source"),
                verify=verify,
                clock=clock,
            )

    def assert_unpublished(self):
        for table in ("private_vault_records_v2", "private_vault_attachments", "private_vault_imports"):
            self.assertIsNone(self.target_runtime.db.execute(f"SELECT 1 FROM {table}").fetchone())
        self.assertEqual(list(self.target_runtime.files.root.iterdir()), [])

    async def test_precommit_failure_retries_without_duplicating_or_recreating_deleted_history(self):
        plan = await self.transfer()
        db = self.target_runtime.db
        db.execute("""CREATE TEMP TRIGGER fail_import BEFORE INSERT ON private_vault_imports
                      BEGIN SELECT RAISE(ABORT,'synthetic interruption'); END""")
        with self.assertRaises(ErasureAuthorityError):
            await self.transfer(plan)
        self.assert_unpublished()
        db.close()
        self.target_runtime = self.runtime()
        self.assertTrue((await self.transfer(plan))["published"])
        self.target_runtime.db.close()
        self.target_runtime = self.runtime()
        self.assertTrue((await self.transfer(verify=True))["verified"])
        db = self.target_runtime.db
        with db:
            db.execute("DELETE FROM private_vault_records_v2")
        with self.assertRaises(ValueError):
            await self.transfer(verify=True)
        with self.assertRaises(ValueError):
            await self.transfer(plan)
        self.assertEqual(self.migration.source_fingerprint(self.source), self.snapshot)

    async def test_deadline_before_commit_and_changed_projection_both_abort(self):
        plan = await self.transfer()
        times = iter((NOW, NOW + 30))
        with self.assertRaisesRegex(ValueError, "Retention elapsed"):
            await self.transfer(plan, clock=lambda: next(times))
        self.assert_unpublished()
        with closing(self.cipher.open_existing(self.source)) as src, src:
            src.execute("UPDATE archive_messages SET reply_to=123 WHERE owner_id=1")
            src.execute("INSERT INTO archive_message_aliases SELECT 9001,1,id FROM archive_messages WHERE owner_id=1")
            src.execute("INSERT INTO archive_chat_aliases SELECT 9002,1,chat_id FROM archive_messages WHERE owner_id=1")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            await self.transfer(plan)
        self.assert_unpublished()
        revised = await self.transfer()
        self.assertNotEqual(plan["source"], revised["source"])
        await self.transfer(revised)
        self.assertTrue((await self.transfer(verify=True))["verified"])
        seen = []
        for row in self.target_runtime.db.execute("SELECT * FROM private_vault_records_v2"):
            ref = RecordRef(*row[:6])
            self.assertEqual(ref.expires_at, NOW + 30)
            data = self.decrypt(1, row[6], ref.seal_info(1))["capture"]["payload"]["legacy_import"]
            self.assertEqual(data["reply_to"], 123)
            if not data["position_from_latest"]:
                seen.append((data["chat_aliases"], data["message_aliases"]))
                self.assertEqual(len(data["events"]), revised["inventory"]["retained"]["events"])
        self.assertEqual(seen, [([9002], [9001])])
        with self.target_runtime.db as db:
            db.execute("UPDATE private_vault_records_v2 SET ciphertext=zeroblob(length(ciphertext))")
        with self.assertRaisesRegex(ValueError, "verification failed"):
            await self.transfer(verify=True)

    async def test_pending_account_erasure_blocks_legacy_import(self):
        plan = await self.transfer()
        with closing(self.cipher.open_existing(self.source)) as src, src:
            src.execute("INSERT INTO state(key,value) VALUES ('privacy_erase/1','pending')")
        with self.assertRaisesRegex(ValueError, "removal is pending"):
            await self.transfer(plan)
        self.assert_unpublished()

    async def test_upgrade_an_existing_vault_and_reject_wrong_owner_alias(self):
        # Simulate the runtime immediately preceding the import-receipt table.
        self.target_runtime.db.execute("DROP TABLE private_vault_imports")
        self.target_runtime.db.close()
        self.target_runtime = self.runtime()
        self.assert_unpublished()
        with closing(self.cipher.open_existing(self.source)) as src, src:
            src.execute("INSERT INTO archive_message_aliases SELECT 9001,2,id FROM archive_messages WHERE owner_id=1")
        with self.assertRaisesRegex(ValueError, "cross-owner"):
            await self.transfer()
        self.assert_unpublished()
