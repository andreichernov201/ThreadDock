import base64
import hashlib
import json
import os
import secrets
import sqlite3
import struct
import subprocess
import tempfile
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from uuid import uuid4

from archive.intake import captured_messages
from archive.private_vault import (
    AGE_MAGIC,
    HPKE_KEY_PREFIX,
    HPKE_MAGIC,
    PrivateVaultWriter,
    SealedRecord,
    VaultKeyPair,
    key_fingerprint,
)
from archive.private_vault_enrollment import CHALLENGE_TTL, VaultAccessDenied, VaultEnrollment
from archive.private_vault_media import Attachment, CiphertextFile
from archive.private_vault_pairs import PAIR_FORMAT, PairAnswers, PairedVaultEnrollment
from prototypes.private_vault.attachment_store import CiphertextFiles, StagedAttachment, StoredAttachment
from prototypes.private_vault.backup import (
    DATABASE,
    OBJECTS,
    VaultBackupError,
    backup_stopped,
    restore_paused,
)
from prototypes.private_vault.rehearsal import NOW, FixtureAuthorWitness, actor, fixture
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore


def keys(seed: int) -> VaultKeyPair:
    public = base64.urlsafe_b64encode(bytes([seed]) * 32).rstrip(b"=").decode()
    return VaultKeyPair(HPKE_KEY_PREFIX + public, "age1pq1" + chr(ord("q") + seed - 1) * 1952)


class ProofSealer:
    """Synthetic proof-channel double. The native integration test uses real recipients."""

    def __init__(self):
        self.payloads = {}

    def seal(self, public_key, plaintext, *, info=b""):
        ciphertext = uuid4().bytes
        self.payloads[ciphertext] = (public_key, json.loads(plaintext), info)
        return ciphertext


class PrivateVaultPairedTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.path = self.root / "fixture.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(EXPERIMENT_SCHEMA)
        self.author_key = secrets.token_bytes(32)
        self.store = SQLiteVaultStore(self.db)
        self.files = CiphertextFiles(self.root / "objects")
        self.record_sealer, self.attachment_sealer = ProofSealer(), ProofSealer()
        self.single = VaultEnrollment(self.store, self.record_sealer)
        self.pair = PairedVaultEnrollment(self.store, self.record_sealer, self.attachment_sealer)
        self.principal = actor(1, "original")
        self.public = keys(1)

    def proof(self, challenge):
        answers = {}
        for role, ciphertext, sealer in (
            ("record", challenge.record_ciphertext, self.record_sealer),
            ("attachment", challenge.attachment_ciphertext, self.attachment_sealer),
        ):
            public, clear, info = sealer.payloads[ciphertext]
            self.assertEqual(clear["format"], PAIR_FORMAT)
            self.assertEqual(clear["role"], role)
            self.assertEqual(clear["ref"]["scope"]["challenge_id"], challenge.ref.scope.challenge_id)
            self.assertEqual(info, challenge.ref.seal_info(role))
            fingerprint = getattr(challenge.ref, f"{role}_fingerprint")
            self.assertEqual(key_fingerprint(public), fingerprint)
            answers[role] = clear["answer"]
        return PairAnswers(**answers)

    def enable(self, who, proof, epoch, *, now=NOW):
        return self.pair.set_capture(
            who, expected_epoch=epoch, enabled=True, retention_seconds=90, proof_id=proof.challenge_id, now=now
        )

    def enroll(self, who=None, public=None):
        who = who or self.principal
        challenge = self.pair.begin_enrollment(who, public or self.public, now=NOW)
        proof = self.pair.confirm(who, challenge.ref.scope.challenge_id, "enroll", self.proof(challenge), now=NOW)
        return proof

    def parent(self, owner=1):
        peers = self.store.paired_recipients_for_capture(owner)
        record = SealedRecord(peers.record.record_ref(uuid4().hex, NOW + 80), HPKE_MAGIC + b"\0" * 50)
        self.store.paired_writes().append(record, now=NOW)
        return peers, record

    def stage(self, ref, parent, *, prefix=AGE_MAGIC):
        payload = prefix + hashlib.sha256(ref.record_id.encode()).digest()
        path = self.files.root / f"stage-{uuid4().hex}.part"
        path.touch(mode=0o600)
        path.write_bytes(payload)
        self.addCleanup(path.unlink, missing_ok=True)
        return StagedAttachment(
            StoredAttachment(ref, parent, CiphertextFile(len(payload), hashlib.sha256(payload).hexdigest())), path
        )

    def test_recipient_roles_have_explicit_canonical_encodings(self):
        for record, attachment in (
            (self.public.attachment_key, self.public.record_key),
            (self.public.record_key + "=", self.public.attachment_key),
            (self.public.record_key, self.public.attachment_key.upper()),
            (self.public.record_key, "age1classic"),
        ):
            with self.assertRaises(ValueError):
                VaultKeyPair(record, attachment)
        raw = bytes([1]) * 31 + bytes([129])
        alias = HPKE_KEY_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")
        with self.assertRaises(ValueError):
            VaultKeyPair(alias, self.public.attachment_key)

    def test_off_loop_candidate_cannot_be_submitted_under_another_scope_or_after_expiry(self):
        plan = self.pair.prepare_enrollment(self.principal, self.public, now=NOW)
        sealed = self.pair.seal_challenge(plan)
        with self.assertRaises(VaultAccessDenied):
            self.pair.publish_challenge(actor(1, "another"), sealed, now=NOW)
        with self.assertRaises(VaultAccessDenied):
            self.pair.publish_challenge(self.principal, sealed, now=plan.ref.scope.expires_at)
        self.assertEqual(self.db.execute("SELECT count(*) FROM private_vault_challenges").fetchone()[0], 0)
        self.assertEqual(self.pair.publish_challenge(self.principal, sealed, now=NOW), sealed.challenge)

    def test_pair_confirmation_is_atomic_role_bound_and_idempotent(self):
        challenge = self.pair.begin_enrollment(self.principal, self.public, now=NOW)
        grace = self.pair.begin_enrollment(actor(1, "another"), keys(2), now=NOW)
        challenge_id = challenge.ref.scope.challenge_id
        answers = self.proof(challenge)
        swapped = PairAnswers(answers.attachment, answers.record)
        for who, purpose, submitted in (
            (actor(2, "wrong-owner"), "enroll", answers),
            (actor(1, "another"), "enroll", answers),
            (self.principal, "recover", answers),
            (self.principal, "enroll", PairAnswers(answers.record, "")),
            (self.principal, "enroll", PairAnswers("", answers.attachment)),
            (self.principal, "enroll", PairAnswers(answers.record, self.proof(grace).attachment)),
            (self.principal, "enroll", swapped),
            (self.principal, "enroll", answers.record),
        ):
            with self.subTest(purpose=purpose, owner=who.owner_id), self.assertRaises(VaultAccessDenied):
                self.pair.confirm(who, challenge_id, purpose, submitted, now=NOW)
            self.assertIsNone(self.store.paired_status(1).key_pair)
        with self.assertRaises(VaultAccessDenied):
            self.single.confirm(self.principal, challenge_id, "enroll", answers.record, now=NOW)

        proof = self.pair.confirm(self.principal, challenge_id, "enroll", answers, now=NOW)
        self.assertEqual(self.pair.confirm(self.principal, challenge_id, "enroll", answers, now=NOW), proof)
        self.assertEqual(self.pair.status(self.principal, now=NOW).key_pair, self.public)
        self.assertIsNone(self.store.paired_recipients_for_capture(1))
        with self.assertRaises(VaultAccessDenied):
            self.pair.confirm(actor(1, "another"), grace.ref.scope.challenge_id, "enroll", self.proof(grace), now=NOW)
        self.assertEqual(self.enable(self.principal, proof, 0).consent_epoch, 1)
        with self.assertRaises(VaultAccessDenied):
            self.pair.confirm(self.principal, challenge_id, "enroll", answers, now=NOW)
        for path in self.root.glob("fixture.sqlite3*"):
            data = path.read_bytes()
            self.assertNotIn(answers.record.encode(), data)
            self.assertNotIn(answers.attachment.encode(), data)

    def test_bound_single_cannot_upgrade_and_bound_pair_cannot_use_single_service(self):
        opened = self.single.begin_enrollment(self.principal, self.public.record_key, now=NOW)
        one = self.record_sealer.payloads[opened.ciphertext][1]["answer"]
        proof = self.single.confirm(self.principal, opened.ref.challenge_id, "enroll", one, now=NOW)
        with self.assertRaises(VaultAccessDenied):
            self.pair.begin_enrollment(self.principal, self.public, now=NOW)
        with self.assertRaises(VaultAccessDenied):
            self.pair.begin_recovery(self.principal, now=NOW)
        with self.assertRaises(VaultAccessDenied):
            self.enable(self.principal, proof, 0)
        single_state = self.single.set_capture(
            self.principal, expected_epoch=0, enabled=True, retention_seconds=None, proof_id=proof.challenge_id, now=NOW
        )
        self.assertIsNone(single_state.key_pair)
        single_ref = self.store.recipient_for_capture(1).record_ref(uuid4().hex, None)
        with self.assertRaises(VaultAccessDenied):
            self.store.paired_writes().append(SealedRecord(single_ref, HPKE_MAGIC + b"x" * 50), now=NOW)

        second = actor(2, "pair")
        proof = self.enroll(second, keys(2))
        with self.assertRaises(VaultAccessDenied):
            self.single.begin_recovery(second, now=NOW)
        with self.assertRaises(VaultAccessDenied):
            self.single.set_capture(
                second, expected_epoch=0, enabled=True, retention_seconds=None, proof_id=proof.challenge_id, now=NOW
            )
        self.assertEqual(self.enable(second, proof, 0).key_pair, keys(2))
        self.assertIsNone(self.store.recipient_for_capture(2))

    def test_expiry_reissue_and_other_account_recipient_reuse_are_denied(self):
        earlier = self.pair.begin_enrollment(self.principal, self.public, now=NOW)
        current = self.pair.begin_enrollment(self.principal, self.public, now=NOW + 1)
        for item, moment in ((earlier, NOW + 2), (current, NOW + 1 + CHALLENGE_TTL)):
            with self.assertRaises(VaultAccessDenied):
                self.pair.confirm(self.principal, item.ref.scope.challenge_id, "enroll", self.proof(item), now=moment)
        self.enroll()
        for candidate in (self.public, VaultKeyPair(keys(2).record_key, self.public.attachment_key)):
            with self.assertRaises(VaultAccessDenied):
                self.enroll(actor(2, "second"), candidate)
        self.assertIsNone(self.store.paired_status(2).key_pair)

        who = actor(3, "single")
        pending = self.single.begin_enrollment(who, self.public.attachment_key, now=NOW)
        with self.assertRaises(VaultAccessDenied):
            self.single.confirm(
                who,
                pending.ref.challenge_id,
                "enroll",
                self.record_sealer.payloads[pending.ciphertext][1]["answer"],
                now=NOW,
            )

    def test_pause_between_proof_or_seal_and_commit_fences_both_slots(self):
        proof = self.enroll()
        enabled = self.enable(self.principal, proof, 0)
        peers, parent = self.parent()
        prepared = SealedRecord(peers.record.record_ref(uuid4().hex, NOW + 70), parent.ciphertext)
        child = self.stage(peers.attachment.record_ref(uuid4().hex, NOW + 70), parent.ref.record_id)
        old_recovery = self.pair.begin_recovery(self.principal, now=NOW)
        with closing(sqlite3.connect(self.path)) as second:
            paused = PairedVaultEnrollment(
                SQLiteVaultStore(second), self.record_sealer, self.attachment_sealer
            ).set_capture(
                self.principal,
                expected_epoch=enabled.consent_epoch,
                enabled=False,
                retention_seconds=None,
                proof_id=None,
                now=NOW + 1,
            )
        with self.assertRaises(VaultAccessDenied):
            self.pair.confirm(
                self.principal, old_recovery.ref.scope.challenge_id, "recover", self.proof(old_recovery), now=NOW + 1
            )
        principal = actor(1, "reopened")
        challenge = self.pair.begin_recovery(principal, now=NOW + 2)
        receipt = self.pair.confirm(
            principal, challenge.ref.scope.challenge_id, "recover", self.proof(challenge), now=NOW + 2
        )
        resumed = self.enable(principal, receipt, paused.consent_epoch, now=NOW + 2)
        self.assertGreater(resumed.consent_epoch, enabled.consent_epoch)
        self.assertEqual(resumed.key_pair, self.public)
        port = self.store.paired_writes()
        with self.assertRaises(VaultAccessDenied):
            port.append(prepared, now=NOW + 2)
        with self.assertRaises(VaultAccessDenied):
            port.append_attachment(child, self.files, now=NOW + 2)
        new_peers = self.store.paired_recipients_for_capture(1)
        new_child = self.stage(new_peers.attachment.record_ref(uuid4().hex, NOW + 70), parent.ref.record_id)
        with self.assertRaises(VaultAccessDenied):
            port.append_attachment(new_child, self.files, now=NOW + 2)

    def test_two_slot_writes_check_roles_owner_parent_and_deadline(self):
        self.enable(self.principal, self.enroll(), 0)
        second = actor(2, "other")
        self.enable(second, self.enroll(second, keys(2)), 0)
        peers, parent = self.parent()
        _, foreign = self.parent(2)
        port = self.store.paired_writes()
        with self.assertRaises(VaultAccessDenied):
            self.store.append(parent, now=NOW)
        with self.assertRaises(VaultAccessDenied):
            port.append(SealedRecord(peers.record.record_ref(uuid4().hex, NOW + 90), AGE_MAGIC + b"x" * 50), now=NOW)
        with self.assertRaises(VaultAccessDenied):
            port.append(SealedRecord(peers.attachment.record_ref(uuid4().hex, NOW + 80), parent.ciphertext), now=NOW)
        good = self.stage(peers.attachment.record_ref(uuid4().hex, NOW + 70), parent.ref.record_id)
        wrong_role = self.stage(peers.record.record_ref(uuid4().hex, NOW + 70), parent.ref.record_id)
        wrong_parent = self.stage(peers.attachment.record_ref(uuid4().hex, NOW + 70), foreign.ref.record_id)
        overlong = self.stage(peers.attachment.record_ref(uuid4().hex, NOW + 81), parent.ref.record_id)
        invalid_format = self.stage(
            peers.attachment.record_ref(uuid4().hex, NOW + 70), parent.ref.record_id, prefix=b"wrong"
        )
        with self.assertRaises(VaultAccessDenied):
            self.store.append_attachment(good, self.files, now=NOW)
        for candidate in (wrong_role, wrong_parent, overlong, invalid_format):
            with self.assertRaises(ValueError):
                port.append_attachment(candidate, self.files, now=NOW)
            self.assertIsNone(self.store.get_attachment(1, candidate.attachment.ref.record_id, now=NOW))
        self.assertTrue(port.append_attachment(good, self.files, now=NOW))
        self.assertFalse(port.append_attachment(good, self.files, now=NOW))
        self.assertIsNone(self.store.get_attachment(2, good.attachment.ref.record_id, now=NOW))

    async def test_real_hpke_and_age_pair_commit_restore_and_decrypt(self):
        if not (age_path := os.environ.get("VAULT_AGE")):
            self.skipTest("Set VAULT_AGE to official age 1.4 with age-keygen beside it")
        try:
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

            from prototypes.private_vault.age_sealer import AgeSealer
            from prototypes.private_vault.hpke_sealer import HpkeSealer
        except ImportError:
            self.skipTest("PyCA with HPKE is not installed")
        age = Path(age_path).resolve(strict=True)
        client_record_key = X25519PrivateKey.generate()
        age_identity = self.root / "client-only.age-key"

        # This temporary key file belongs to the synthetic decrypting client, never to the vault or snapshot.
        def cli(executable, *args, data=b""):
            return subprocess.run(
                [str(executable), *map(str, args)],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={},
                check=True,
                timeout=5,
            ).stdout

        cli(age.with_name("age-keygen"), "-o", age_identity)
        age_public = cli(age.with_name("age-keygen"), "-y", age_identity).decode().strip()
        hpke_public = base64.urlsafe_b64encode(client_record_key.public_key().public_bytes_raw()).decode().rstrip("=")
        public = VaultKeyPair(HPKE_KEY_PREFIX + hpke_public, age_public)
        self.store = SQLiteVaultStore(self.db, author_key=self.author_key)
        native = PairedVaultEnrollment(self.store, HpkeSealer(), AgeSealer(age))
        challenge = native.begin_enrollment(self.principal, public, now=NOW)
        suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)

        def open_hpke(envelope, info):
            return suite.decrypt(envelope[len(HPKE_MAGIC) :], client_record_key, info=info)

        def proof_answer(clear, role):
            self.assertEqual(clear["format"], PAIR_FORMAT)
            self.assertEqual(clear["role"], role)
            self.assertEqual(clear["ref"], asdict(challenge.ref))
            return clear["answer"]

        answers = PairAnswers(
            proof_answer(
                json.loads(open_hpke(challenge.record_ciphertext, challenge.ref.seal_info("record"))), "record"
            ),
            proof_answer(
                json.loads(cli(age, "-d", "-i", age_identity, data=challenge.attachment_ciphertext)), "attachment"
            ),
        )
        self.store.initialize_author_policy()
        proof = native.confirm(self.principal, challenge.ref.scope.challenge_id, "enroll", answers, now=NOW)
        self.enable(self.principal, proof, 0)
        peers = self.store.paired_recipients_for_capture(1)
        parent_ref = peers.record.record_ref(uuid4().hex, NOW + 91)
        (capture,) = captured_messages(
            fixture(1, sent_at=NOW + 1), owner_id=1, edited=False, update_id=1, author_excluded=lambda _: False
        )
        writer = PrivateVaultWriter(HpkeSealer(), self.store.paired_writes())
        record = writer.prepare(peers.record, parent_ref, capture, now=NOW + 1)
        self.assertTrue(writer.publish(record, now=NOW + 1, author=self.store.prepare_author(parent_ref, 1, NOW + 1)))
        plain = b"synthetic attachment stream" * 4096
        media = Attachment(1, parent_ref.record_id, "synthetic.txt", "text/plain", len(plain), protected=True)
        child_ref = peers.attachment.record_ref(uuid4().hex, NOW + 71)

        async def chunks():
            for offset in range(0, len(plain), 16384):
                yield plain[offset : offset + 16384]

        async with self.files.stage(
            peers.attachment, child_ref, media, chunks(), AgeSealer(age), now=NOW + 1, max_bytes=len(plain), timeout=5
        ) as staged:
            self.assertTrue(self.store.paired_writes().append_attachment(staged, self.files, now=NOW + 1))
        # Verify the same inventory after restore; it must never accept the HPKE fingerprint on the child.
        witness = FixtureAuthorWitness(self.root / "independent-author.sqlite3")
        checkpoint = witness.record(self.store.author_checkpoint())
        author_key = self.author_key
        bundle, copy = self.root / "snapshot", self.root / "copy"
        digest = backup_stopped(
            self.db,
            self.files,
            bundle,
            applied_erasure=checkpoint,
            erasure_fence=witness.fence,
            author_key=author_key,
        )
        restore_paused(bundle, copy, trusted_digest=digest, erasure_fence=witness.fence, author_key=author_key)
        with closing(sqlite3.connect(copy / DATABASE)) as db:
            restored = SQLiteVaultStore(db, author_key=author_key)
            self.assertIsNone(restored.paired_recipients_for_capture(1))
            self.assertEqual(db.execute("SELECT count(*) FROM private_vault_challenges").fetchone()[0], 0)
            self.assertEqual(restored.paired_status(1).key_pair, public)
            self.assertIsNone(restored.get(2, parent_ref.record_id, now=NOW + 2))
            saved = restored.get(1, parent_ref.record_id, now=NOW + 2)
            result = json.loads(open_hpke(saved.ciphertext, parent_ref.seal_info(1)))
            self.assertEqual(result["capture"]["payload"]["body"], capture["payload"]["body"])
            child = restored.get_attachment(1, child_ref.record_id, now=NOW + 2)
            contents = cli(age, "-d", "-i", age_identity, data=(copy / OBJECTS / child.object_name).read_bytes())
            length = struct.unpack(">I", contents[:4])[0]
            header = json.loads(contents[4 : 4 + length])
            self.assertEqual(header["media"]["parent_id"], parent_ref.record_id)
            self.assertTrue(header["media"]["protected"])
            self.assertEqual(contents[4 + length :], plain)
        with self.db:
            self.db.execute(
                "UPDATE private_vault_attachments SET recipient_fingerprint=?", (parent_ref.recipient_fingerprint,)
            )
        refused = self.root / "wrong-slot"
        with self.assertRaises(VaultBackupError):
            backup_stopped(
                self.db,
                self.files,
                refused,
                applied_erasure=checkpoint,
                erasure_fence=witness.fence,
                author_key=author_key,
            )
        self.assertFalse(refused.exists())
