import asyncio
import hashlib
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from archive.intake import captured_messages
from archive.private_vault import PrivateVaultWriter
from archive.private_vault_enrollment import VaultAccessDenied, VaultEnrollment
from archive.private_vault_media import Attachment, CiphertextFile
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.rehearsal import NOW, actor, fixture
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, RecordConflict, SQLiteVaultStore


class FixtureSealer:
    """Observe streaming boundaries without installing age for standard Python tests."""

    def __init__(self):
        self.counter = 0

    def seal(self, public_key, plaintext, *, info=b""):
        return b"fixture-record"

    async def seal_stream(self, public_key, chunks, output, *, output_limit, timeout):
        self.counter += 1
        output.write(b"fixture-stage")
        async for _ in chunks:
            pass
        ciphertext = f"synthetic ciphertext {self.counter}".encode()
        output.write(ciphertext)
        whole = b"fixture-stage" + ciphertext
        return CiphertextFile(len(whole), hashlib.sha256(whole).hexdigest())


class PrivateMediaStoreTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.database = self.root / "fixture.sqlite3"
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        self.db.executescript(EXPERIMENT_SCHEMA)
        self.store = SQLiteVaultStore(self.db)
        self.files = CiphertextFiles(self.root / "media")
        self.sealer = FixtureSealer()
        self.owner = actor(1, "fixture")
        self.store.ensure(1)
        # Seed an authorized grant for storage tests. Enrollment itself is covered
        # by test_private_vault_enrollment and the age/Typage rehearsal.
        with self.db:
            self.db.execute(
                """UPDATE private_vaults SET public_key='fixture-recipient',key_epoch=1,consent_epoch=1,
                   capture_enabled=1,retention_seconds=120 WHERE owner_id=1"""
            )
        self.recipient = self.store.recipient_for_capture(1)
        parent_ref = self.recipient.record_ref(uuid.uuid4().hex, NOW + 100)
        (capture,) = captured_messages(
            fixture(1), owner_id=1, edited=False, update_id=1, author_excluded=lambda _: False
        )
        writer = PrivateVaultWriter(self.sealer, self.store)
        writer.publish(writer.prepare(self.recipient, parent_ref, capture, now=NOW), now=NOW)
        self.media = Attachment(1, parent_ref.record_id, "fixture.txt", "text/plain", 10)

    async def input(self):
        yield b"01234"
        yield b"56789"

    def stage(self, *, source=None, ref=None, media=None):
        return self.files.stage(
            self.recipient,
            ref if ref is not None else self.recipient.record_ref(uuid.uuid4().hex, NOW + 60),
            media if media is not None else self.media,
            self.input() if source is None else source,
            self.sealer,
            now=NOW,
            max_bytes=1024,
            timeout=10,
        )

    async def test_publish_is_owner_scoped_immutable_and_idempotent(self):
        async with self.stage() as staged:
            self.assertTrue(self.store.append_attachment(staged, self.files, now=NOW))
            self.assertFalse(self.store.append_attachment(staged, self.files, now=NOW))
            saved = staged.attachment
        async with self.stage(ref=saved.ref) as conflicting:
            with self.assertRaises(RecordConflict):
                self.store.append_attachment(conflicting, self.files, now=NOW)
        self.assertEqual(self.store.get_attachment(1, saved.ref.record_id, now=NOW), saved)
        self.assertIsNone(self.store.get_attachment(2, saved.ref.record_id, now=NOW))
        self.files.verify(saved)
        self.assertEqual(list(self.files.root.iterdir()), [self.files.path(saved)])

    async def test_retry_rejects_same_length_corruption_in_the_indexed_file(self):
        async with self.stage() as staged:
            self.store.append_attachment(staged, self.files, now=NOW)
            path = self.files.path(staged.attachment)
            path.write_bytes(b"X" * staged.attachment.receipt.size)
            with self.assertRaisesRegex(ValueError, "ciphertext digest"):
                self.store.append_attachment(staged, self.files, now=NOW)

    async def test_pause_between_seal_and_publication_discards_staging(self):
        async with self.stage() as staged:
            with closing(sqlite3.connect(self.database)) as db:
                service = VaultEnrollment(SQLiteVaultStore(db), self.sealer)
                service.set_capture(
                    self.owner, expected_epoch=1, enabled=False, retention_seconds=None, proof_id=None, now=NOW
                )
            with self.assertRaises(VaultAccessDenied):
                self.store.append_attachment(staged, self.files, now=NOW)
            self.assertIsNone(self.store.get_attachment(1, staged.attachment.ref.record_id, now=NOW))
        self.assertEqual(list(self.files.root.iterdir()), [])

    async def test_incomplete_oversize_and_cancelled_input_leave_no_files(self):
        async def short():
            yield b"short"

        async def oversized():
            yield b"too much fixture data"

        for source in (short, oversized):
            with self.assertRaises(ValueError):
                async with self.stage(source=source()):
                    self.fail("Incomplete attachment reached publication")
        waiting, closed = asyncio.Event(), asyncio.Event()

        async def blocked():
            try:
                yield b"short"
                waiting.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        async def process():
            async with self.stage(source=blocked()):
                self.fail("Cancelled attachment reached publication")

        task = asyncio.create_task(process())
        await asyncio.wait_for(waiting.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())
        self.assertEqual(list(self.files.root.iterdir()), [])

    async def test_parent_must_be_owned_and_cannot_expire_before_attachment(self):
        unrelated = Attachment(1, uuid.uuid4().hex, "fixture.txt", "text/plain", 10)
        exceeds_parent = self.recipient.record_ref(uuid.uuid4().hex, NOW + 101)
        for stage in (self.stage(media=unrelated), self.stage(ref=exceeds_parent)):
            async with stage as staged:
                with self.assertRaises(VaultAccessDenied):
                    self.store.append_attachment(staged, self.files, now=NOW)
        self.assertEqual(list(self.files.root.iterdir()), [])

    async def test_reconciliation_reaps_only_unindexed_ciphertext_and_expired_objects(self):
        async with self.stage() as staged:
            self.store.append_attachment(staged, self.files, now=NOW)
            saved = staged.attachment
        async with self.stage() as staged:
            self.files.install(staged)  # Simulate the filesystem commit before the SQLite commit.
            orphan = self.files.path(staged.attachment)
        part = self.files.root / f"stage-{uuid.uuid4().hex}.part"
        part.write_bytes(b"synthetic abandoned ciphertext")
        unrelated = self.files.root / "retain.txt"
        unrelated.write_bytes(b"unmanaged fixture")
        self.assertTrue(orphan.exists())
        self.assertEqual(self.store.reconcile_attachments_stopped(self.files), 2)
        self.assertEqual(set(self.files.root.iterdir()), {unrelated, self.files.path(saved)})
        self.assertIsNone(self.store.get_attachment(1, saved.ref.record_id, now=NOW + 60))
        self.store.purge_expired(now=NOW + 60)
        self.assertEqual(self.store.reconcile_attachments_stopped(self.files), 1)
        self.assertEqual(list(self.files.root.iterdir()), [unrelated])

    async def test_reconciliation_stops_before_removal_if_a_referenced_file_is_corrupt(self):
        async with self.stage() as staged:
            self.store.append_attachment(staged, self.files, now=NOW)
            saved = staged.attachment
        orphan = self.files.root / f"stage-{uuid.uuid4().hex}.part"
        orphan.write_bytes(b"synthetic abandoned ciphertext")
        path = self.files.path(saved)
        path.write_bytes(b"X" * saved.receipt.size)
        with self.assertRaises(ValueError):
            self.store.reconcile_attachments_stopped(self.files)
        self.assertTrue(orphan.exists())
