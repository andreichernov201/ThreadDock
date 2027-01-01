import asyncio
import base64
import hashlib
import json
import os
import struct
import subprocess
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from archive.intake import ArchiveIngressRouting
from archive.private_vault import AGE_MAGIC, HPKE_KEY_PREFIX, HPKE_MAGIC, VaultKeyPair
from archive.private_vault_media import CHUNK_BYTES, CiphertextFile
from archive.private_vault_pairs import PairAnswers, PairedVaultEnrollment
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.intake_adapter import PairedVaultIntake
from tests import test_archive_ingress as ingress
from tests import test_private_vault_paired as paired
from tests.test_private_vault_enrollment import NOW

FILE_ID = "fixture-source-file-never-persist"
FILE_UNIQUE_ID = "fixture-source-unique-never-persist"
FILENAME = "fixture-private-captioned-video.mp4"
BODY = "Fixture attachment caption not stored in clear"
PLAIN = b"fixture-only-fake-bot-file-body"


class FakeBotFileSource:
    def __init__(self):
        self.data = PLAIN
        self.opened = []
        self.closed = 0
        self.after_first = None

    async def stream(self, file_id, *, size):
        self.opened.append((file_id, size))
        try:
            yield self.data[:4]
            if self.after_first is not None:
                await self.after_first()
            for offset in range(4, len(self.data), CHUNK_BYTES):
                yield self.data[offset : offset + CHUNK_BYTES]
        finally:
            self.closed += 1


class FixtureRecordSealer(paired.ProofSealer):
    def seal(self, public_key, plaintext, *, info=b""):
        identity = super().seal(public_key, plaintext, info=info)
        envelope = HPKE_MAGIC + identity.ljust(64, b"\0")
        self.payloads[envelope] = self.payloads.pop(identity)
        return envelope


class FixtureAttachmentSealer(paired.ProofSealer):
    async def seal_stream(self, public_key, chunks, output, *, output_limit, timeout):
        digest = hashlib.sha256()
        async for part in chunks:
            digest.update(part)
        result = AGE_MAGIC + digest.digest()
        output.write(result)
        return CiphertextFile(len(result), hashlib.sha256(result).hexdigest())


class PairedMediaFixture(ingress.ArchiveIngressFixture):
    max_bytes = 256
    quota_bytes = 100
    object_directory = "private-objects"

    def configure_writer(self):
        self.files = CiphertextFiles(self.root / self.object_directory)
        self.source = FakeBotFileSource()
        self.record_sealer, self.attachment_sealer, self.public = self.make_recipients()
        self.enrollment = PairedVaultEnrollment(self.store, self.record_sealer, self.attachment_sealer)

    def make_recipients(self):
        return FixtureRecordSealer(), FixtureAttachmentSealer(), paired.keys(1)

    def build_adapter(self):
        return PairedVaultIntake(
            self.store,
            self.record_sealer,
            self.bindings,
            self.routing_key,
            source=self.source,
            files=self.files,
            attachment_sealer=self.attachment_sealer,
            max_bytes=self.max_bytes,
            quota_bytes=self.quota_bytes,
            clock=lambda: self.clock,
        )

    def routing(self):
        return ArchiveIngressRouting(self.mode.get, self.write, write_vault_media=self.write_media)

    async def write_media(self, item, authorize):
        return await self.adapter.capture_media(item, authorize)

    def answer_pair(self, challenge):
        record = self.record_sealer.payloads[challenge.record_ciphertext][1]
        age = self.attachment_sealer.payloads[challenge.attachment_ciphertext][1]
        return PairAnswers(record["answer"], age["answer"])

    def enroll_owner(self):
        challenge = self.enrollment.begin_enrollment(self.vault_session, self.public, now=NOW - 1)
        receipt = self.enrollment.confirm(
            self.vault_session, challenge.ref.scope.challenge_id, "enroll", self.answer_pair(challenge), now=NOW - 1
        )
        return self.enrollment.set_capture(
            self.vault_session,
            expected_epoch=0,
            enabled=True,
            retention_seconds=300,
            proof_id=receipt.challenge_id,
            now=NOW - 1,
        )

    def video(self, owner=20, *, file_size=len(PLAIN), flags=None, **changes):
        fields = self.message(owner, BODY, **changes)
        fields.pop("text")
        return fields | {
            "caption": BODY,
            "video": {
                "file_id": FILE_ID,
                "file_unique_id": FILE_UNIQUE_ID,
                "width": 192,
                "height": 108,
                "duration": 2,
                "file_size": file_size,
                "file_name": FILENAME,
                "mime_type": "video/mp4",
            }
            | (flags or {}),
        }

    def assert_counts(self, records, attachments):
        for table, count in (("private_vault_records_v2", records), ("private_vault_attachments", attachments)):
            self.assertEqual(self.private.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count)

    def assert_no_trace(self):
        self.assert_no_legacy_vault_writes()
        self.assertEqual(self.app.archive._vault_connections_in_flight, {})
        self.assert_no_plaintext(BODY, FILE_ID, FILE_UNIQUE_ID, FILENAME, PLAIN.decode())
        self.assertEqual(list(self.files.root.glob("*.part")), [])
        for path in self.files.root.iterdir():
            raw = path.read_bytes()
            self.assertTrue(raw.startswith(AGE_MAGIC))
            for marker in (BODY.encode(), FILE_ID.encode(), FILE_UNIQUE_ID.encode(), FILENAME.encode(), PLAIN):
                self.assertNotIn(marker, raw)


class PairedMediaIngressTests(PairedMediaFixture):
    async def test_long_voice_and_large_video_stream_once_each(self):
        self.max_bytes = self.quota_bytes = 20_000_000
        self.adapter = self.build_adapter()
        await self.connect(20)
        for index, (kind, size) in enumerate((("voice", 3_120_000), ("video", 20_000_000)), 1):
            self.source.data = b"x" * size
            item = self.video(message_id=index, file_size=size)
            if kind == "voice":
                del item["video"]
                item["voice"] = {
                    "duration": 780,
                    "file_id": FILE_ID,
                    "file_unique_id": FILE_UNIQUE_ID,
                    "file_size": size,
                    "mime_type": "audio/ogg",
                }
            await self.feed(index, "business_message", item)
            await self.feed(index, "business_message", item)
            self.assert_counts(index, index)
            self.assertEqual(self.source.closed, index)
        self.assert_no_trace()

    async def test_whole_update_replay_is_idempotent_and_does_not_open_source_again(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.video())
        self.assert_counts(1, 1)
        self.adapter = self.build_adapter()
        await self.feed(1, "business_message", self.video())
        self.assert_counts(1, 1)
        self.assertEqual(self.source.opened, [(FILE_ID, len(PLAIN))])
        self.assertEqual(self.source.closed, 1)
        self.assert_no_trace()

    async def test_repeat_refuses_same_size_ciphertext_corruption_without_fetching_again(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.video())
        (ciphertext,) = self.files.root.glob("*.age")
        old = ciphertext.read_bytes()
        ciphertext.write_bytes(old[:-1] + bytes((old[-1] ^ 1,)))
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.video())
        self.assertIn("result=failed", "\n".join(logs.output))
        self.assertEqual(len(ciphertext.read_bytes()), len(old))
        self.assertNotEqual(ciphertext.read_bytes(), old)
        self.assertEqual(self.source.opened, [(FILE_ID, len(PLAIN))])
        self.assert_counts(1, 1)
        self.assert_no_trace()

    async def test_repeat_verification_holds_no_database_lock_and_rechecks_consent(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.video())
        checked, resume = asyncio.Event(), Event()
        verify = self.files.verify
        loop = asyncio.get_running_loop()

        def verify_then_wait(attachment):
            verify(attachment)
            loop.call_soon_threadsafe(checked.set)
            if not resume.wait(5):
                raise TimeoutError("Synthetic verification did not resume")

        with patch.object(self.files, "verify", side_effect=verify_then_wait):
            with self.assertLogs("archive.service", level="WARNING") as logs:
                repeat = asyncio.create_task(self.feed(1, "business_message", self.video()))
                try:
                    await asyncio.wait_for(checked.wait(), timeout=3)
                    self.assertFalse(self.private.in_transaction)
                    self.enrollment.set_capture(
                        self.vault_session,
                        expected_epoch=self.enabled.consent_epoch,
                        enabled=False,
                        retention_seconds=None,
                        proof_id=None,
                        now=NOW,
                    )
                finally:
                    resume.set()
                    await repeat
        self.assertIn("result=denied", "\n".join(logs.output))
        self.assertEqual(self.source.opened, [(FILE_ID, len(PLAIN))])
        self.assert_counts(1, 1)
        self.assert_no_trace()

    async def test_missing_writer_protected_ephemeral_replies_album_and_unknown_size_are_not_opened(self):
        await self.connect(20)
        normal = self.app.archive._ingress
        self.app.archive._ingress = replace(normal, write_vault_media=None)
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.video())
            self.app.archive._ingress = normal
            for update, video in enumerate(
                (
                    self.video(has_protected_content=True),
                    self.video(flags={"is_view_once": True}),
                    self.video(flags={"ttl_seconds": 4}),
                    self.video(media_group_id="synthetic-album"),
                    self.video(reply_to_message=self.message(20, "Nested fixture")),
                    self.video(file_size=None),
                    self.video(file_size=257),
                ),
                start=2,
            ):
                await self.feed(update, "business_message", video)
        self.assertEqual(sum("result=unsupported" in line for line in logs.output), 8)
        self.assertEqual(self.source.opened, [])
        self.assert_counts(0, 0)
        self.assert_no_trace()

    async def test_source_error_short_extra_and_timeout_leave_neither_half(self):
        await self.connect(20)

        async def error():
            raise RuntimeError(FILE_ID)

        async def stall():
            await asyncio.Event().wait()

        with self.assertLogs("archive.service", level="WARNING") as logs:
            self.source.after_first = error
            await self.feed(1, "business_message", self.video())
            self.source.after_first = None
            await self.feed(2, "business_message", self.video(file_size=len(PLAIN) + 1))
            await self.feed(3, "business_message", self.video(file_size=len(PLAIN) - 1))
            self.source.after_first = stall
            self.app.archive._ingress = replace(self.app.archive._ingress, media_timeout_seconds=0.1)
            await self.feed(4, "business_message", self.video())
        rendered = "\n".join(logs.output)
        self.assertEqual(rendered.count("result=failed"), 3)
        self.assertIn("result=timeout", rendered)
        self.assertNotIn(FILE_ID, rendered)
        self.assertEqual(self.source.closed, 4)
        self.assert_counts(0, 0)
        self.assert_no_trace()

    async def test_second_stream_does_not_queue_plaintext_while_admission_is_held(self):
        await self.connect(20)
        waiting, release = asyncio.Event(), asyncio.Event()

        async def stall():
            waiting.set()
            await release.wait()

        self.source.after_first = stall
        first = asyncio.create_task(self.feed(1, "business_message", self.video()))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=3)
            with self.assertLogs("archive.service", level="WARNING") as logs:
                await self.feed(2, "business_message", self.video(message_id=22))
            self.assertIn("result=failed", "\n".join(logs.output))
            self.assertEqual(len(self.source.opened), 1)
        finally:
            release.set()
            await first
        self.assert_counts(1, 1)
        self.assert_no_trace()

    async def denied_during_stream(self, action):
        await self.connect(20)
        self.source.after_first = action
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.video())
        self.assertIn("result=denied", "\n".join(logs.output))
        self.assertEqual(self.source.closed, 1)
        self.assert_counts(0, 0)
        self.assert_no_trace()

    async def test_pause_fences_the_attachment_and_parent(self):
        async def pause():
            self.enrollment.set_capture(
                self.vault_session,
                expected_epoch=self.enabled.consent_epoch,
                enabled=False,
                retention_seconds=None,
                proof_id=None,
                now=NOW,
            )

        await self.denied_during_stream(pause)

    async def test_author_exclusion_fences_the_attachment_and_parent(self):
        async def exclude():
            self.store.change_author_policy(120, excluded=True, expected_revision=0, now=NOW)

        await self.denied_during_stream(exclude)

    async def test_connection_disable_then_reenable_invalidates_an_existing_stream(self):
        async def reconnect():
            await self.connect(20, enabled=False)
            await self.connect(20, enabled=True)

        await self.denied_during_stream(reconnect)

    async def test_child_from_wrong_vault_does_not_publish_the_parent(self):
        await self.connect(20)
        stage = self.files.stage

        @asynccontextmanager
        async def move_child(*args, **kwargs):
            async with stage(*args, **kwargs) as result:
                foreign = replace(result.attachment, ref=replace(result.attachment.ref, vault_id=uuid4().hex))
                yield replace(result, attachment=foreign)

        with patch.object(self.files, "stage", side_effect=move_child):
            with self.assertLogs("archive.service", level="WARNING") as logs:
                await self.feed(1, "business_message", self.video())
        self.assertIn("result=failed", "\n".join(logs.output))
        self.assert_counts(0, 0)
        self.assertEqual(list(self.files.root.iterdir()), [])
        self.assert_no_trace()

    async def test_ciphertext_quota_refuses_whole_second_update(self):
        await self.connect(20)
        await self.feed(1, "business_message", self.video())
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(2, "business_message", self.video(message_id=22))
        self.assertIn("result=denied", "\n".join(logs.output))
        self.assertEqual(self.source.closed, 2)
        self.assert_counts(1, 1)
        self.assert_no_trace()

    async def test_uncommitted_ciphertext_is_recoverable_without_legacy_or_duplicate_index(self):
        await self.connect(20)
        original = self.store._insert_attachment

        def fail_after_install(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("Fixture interruption after ciphertext link")

        with patch.object(self.store, "_insert_attachment", side_effect=fail_after_install):
            with self.assertLogs("archive.service", level="WARNING") as logs:
                await self.feed(1, "business_message", self.video())
        self.assertIn("result=failed", "\n".join(logs.output))
        self.assert_counts(0, 0)
        self.assertEqual(len(list(self.files.root.glob("*.age"))), 1)
        self.assert_no_trace()
        await self.feed(1, "business_message", self.video())
        self.assert_counts(1, 1)
        self.assertEqual(self.store.reconcile_attachments_stopped(self.files), 1)
        self.assertEqual(len(list(self.files.root.glob("*.age"))), 1)
        self.assert_no_trace()


class NativePairedMediaIngressTests(PairedMediaFixture):
    max_bytes = 128 * 1024
    quota_bytes = 256 * 1024

    @staticmethod
    def cli(executable, *args, data=b""):
        return subprocess.run(
            [str(executable), *map(str, args)], input=data, capture_output=True, env={}, check=True, timeout=5
        ).stdout

    def make_recipients(self):
        if not (age_path := os.environ.get("VAULT_AGE")):
            self.skipTest("Set VAULT_AGE to official age 1.4 with age-keygen beside it")
        try:
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

            from prototypes.private_vault.age_sealer import AgeSealer
            from prototypes.private_vault.hpke_sealer import HpkeSealer
        except ImportError:
            self.skipTest("PyCA with HPKE is not installed")
        self.suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)
        self.client_record_key = X25519PrivateKey.generate()
        self.age = Path(age_path).resolve(strict=True)
        self.client_attachment_key = self.root / "fixture-client-only.age-key"
        self.cli(self.age.with_name("age-keygen"), "-o", self.client_attachment_key)
        age_key = self.cli(self.age.with_name("age-keygen"), "-y", self.client_attachment_key).decode().strip()
        record_key = (
            base64.urlsafe_b64encode(self.client_record_key.public_key().public_bytes_raw()).decode().rstrip("=")
        )
        return HpkeSealer(), AgeSealer(self.age), VaultKeyPair(HPKE_KEY_PREFIX + record_key, age_key)

    def open_record(self, ciphertext, info):
        self.assertTrue(ciphertext.startswith(HPKE_MAGIC))
        return self.suite.decrypt(ciphertext[len(HPKE_MAGIC) :], self.client_record_key, info=info)

    def open_attachment(self, ciphertext):
        return self.cli(self.age, "-d", "-i", self.client_attachment_key, data=ciphertext)

    def answer_pair(self, challenge):
        record = json.loads(self.open_record(challenge.record_ciphertext, challenge.ref.seal_info("record")))
        age = json.loads(self.open_attachment(challenge.attachment_ciphertext))
        for role, result in (("record", record), ("attachment", age)):
            self.assertEqual(result["role"], role)
            self.assertEqual(result["ref"], asdict(challenge.ref))
        return PairAnswers(record["answer"], age["answer"])

    async def test_dispatcher_seals_parent_and_stream_and_keeps_legacy_route_independent(self):
        for owner in (10, 20):
            await self.connect(owner)
        legacy = self.video(10)
        legacy["caption"] = "Legacy fixture still indexed"
        legacy["video"].update(file_id="legacy-bot-fixture", file_unique_id="legacy-fixture", file_name="legacy.mp4")
        await self.feed(1, "business_message", legacy)
        await self.feed(2, "business_message", self.message(20, "Paired text remains capturable"))
        self.source.data = PLAIN * 2900
        await self.feed(3, "business_message", self.video(file_size=len(self.source.data), message_id=22))
        self.assert_counts(2, 1)
        self.assertEqual(self.source.opened, [(FILE_ID, len(self.source.data))])
        self.assertEqual(self.source.closed, 1)
        self.assertEqual(
            self.database.connection.execute("SELECT body FROM archive_search WHERE owner_id=10").fetchone()[0].strip(),
            "Legacy fixture still indexed legacy.mp4",
        )
        self.assertEqual(
            self.database.connection.execute("SELECT file_id FROM archive_media WHERE owner_id=10").fetchone()[0],
            "legacy-bot-fixture",
        )
        parent_id, child_id = self.private.execute(
            "SELECT parent_id,record_id FROM private_vault_attachments"
        ).fetchone()
        record = self.store.get(20, parent_id, now=NOW)
        child = self.store.get_attachment(20, child_id, now=NOW)
        self.assertIsNone(self.store.get(10, parent_id, now=NOW))
        self.assertIsNone(self.store.get_attachment(10, child_id, now=NOW))
        peers = self.store.paired_recipients_for_capture(20)
        self.assertEqual(record.ref, peers.record.record_ref(parent_id, NOW + 300))
        self.assertEqual(child.ref, peers.attachment.record_ref(child_id, NOW + 300))
        opened = json.loads(self.open_record(record.ciphertext, record.ref.seal_info(20)))
        self.assertEqual(opened["capture"]["payload"]["body"], BODY)
        self.assertEqual(opened["capture"]["payload"]["media"][0]["attachment_id"], child_id)
        self.assertNotIn(FILE_ID, json.dumps(opened))
        self.assertNotIn(FILE_UNIQUE_ID, json.dumps(opened))
        raw = self.open_attachment(b"".join(self.files.ciphertext(child)))
        (size,) = struct.unpack(">I", raw[:4])
        metadata = json.loads(raw[4 : 4 + size])
        self.assertEqual(metadata["ref"], asdict(child.ref))
        self.assertEqual(metadata["media"]["parent_id"], parent_id)
        self.assertFalse(metadata["media"]["protected"])
        self.assertFalse(metadata["media"]["ephemeral"])
        self.assertEqual(raw[4 + size :], self.source.data)
        self.assert_no_trace()
        self.assert_no_plaintext("Paired text remains capturable")


class TransferBudgetTests(PairedMediaFixture):
    async def test_stalled_read_restarts_before_publish_and_never_joins_partial_bytes(self):
        self.adapter._timeout = 0.1
        await self.connect(20)

        async def stall_once():
            self.source.after_first = None
            await asyncio.Event().wait()

        self.source.after_first = stall_once
        await self.feed(1, "business_message", self.video())
        await self.feed(1, "business_message", self.video())
        self.assert_counts(1, 1)
        self.assertEqual(self.source.closed, 2)
        self.assert_no_trace()

    async def test_live_voice_exceeding_old_fixed_deadline(self):
        self.max_bytes = self.quota_bytes = 4 << 20
        self.adapter = self.build_adapter()
        self.adapter._timeout = 0.15
        await self.connect(20)
        size = 3 * 1024 * 1024

        async def progress(file_id, *, size):
            self.assertEqual(file_id, FILE_ID)
            for _ in range(size // CHUNK_BYTES):
                await asyncio.sleep(0.01)
                yield bytes(CHUNK_BYTES)

        item = self.video(message_id=3, file_size=size)
        del item["video"]
        item["voice"] = {
            "duration": 780,
            "file_id": FILE_ID,
            "file_unique_id": FILE_UNIQUE_ID,
            "file_size": size,
            "mime_type": "audio/ogg",
        }
        with patch.object(self.source, "stream", progress):
            await self.feed(1, "business_message", item)
            await self.feed(1, "business_message", item)
        self.assert_counts(1, 1)
        self.assert_no_trace()
