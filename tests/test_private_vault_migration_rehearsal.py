import base64
import json
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from secrets import token_bytes
from unittest import TestCase
from unittest.mock import patch

from archive.private_vault import RecordRef
from archive.private_vault_enrollment import VaultEnrollment
from prototypes.private_vault.rehearsal import NOW, actor
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore


class MigrationRehearsalTests(TestCase):
    def setUp(self):
        try:
            import sqlcipher3  # noqa: F401
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite
        except ImportError:
            self.skipTest("SQLCipher or PyCA with HPKE is not installed")
        from prototypes.private_vault.hpke_sealer import HPKE_MAGIC, KEY_PREFIX, HpkeSealer
        from prototypes.private_vault.migration_fixture import UNRETAINED, UNSELECTED, held_consents, protected_source
        from prototypes.private_vault.migration_rehearsal import migrate_rehearsal, source_fingerprint
        from prototypes.private_vault.migration_source import MigrationRefused

        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.source = self.root / "source.sqlite3"
        self.cipher = protected_source(self.source)
        self.snapshot = source_fingerprint(self.source)
        self.fingerprint = source_fingerprint
        self.migrate = migrate_rehearsal
        self.refusal = MigrationRefused
        self.unselected = UNSELECTED
        self.unretained = UNRETAINED
        self.suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)
        self.magic = HPKE_MAGIC
        self.sealer = HpkeSealer()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(EXPERIMENT_SCHEMA)
        self.store = SQLiteVaultStore(self.db)
        self.enrollment = VaultEnrollment(self.store, self.sealer)
        self.keys = {}
        for owner in (1, 2):
            key = X25519PrivateKey.generate()
            self.keys[owner] = key
            public = KEY_PREFIX + base64.urlsafe_b64encode(key.public_key().public_bytes_raw()).decode("ascii").rstrip(
                "="
            )
            session = actor(owner, "original")
            challenge = self.enrollment.begin_enrollment(session, public, now=NOW)
            payload = self.decrypt(owner, challenge.ciphertext, challenge.ref.seal_info())
            proof = self.enrollment.confirm(session, challenge.ref.challenge_id, "enroll", payload["answer"], now=NOW)
            self.enrollment.set_capture(
                session,
                expected_epoch=0,
                enabled=True,
                retention_seconds=60 if owner == 1 else None,
                proof_id=proof.challenge_id,
                now=NOW,
            )
        self.consents = held_consents(self.store, self.snapshot)
        self.target = self.root / "candidate.sqlite3"
        self.assertFalse(self.source.read_bytes().startswith(b"SQLite format 3\x00"))
        with closing(self.cipher.open_existing(self.source, readonly=True)) as source:
            self.assertTrue(source.execute("PRAGMA cipher_version").fetchone()[0])
            self.assertEqual(source.execute("PRAGMA query_only").fetchone()[0], 1)

    def decrypt(self, owner, ciphertext, info):
        self.assertTrue(ciphertext.startswith(self.magic))
        return json.loads(self.suite.decrypt(ciphertext[len(self.magic) :], self.keys[owner], info=info))

    def run_migration(self, **overrides):
        settings = {
            "cipher": self.cipher,
            "source_sha256": self.snapshot,
            "consents": self.consents,
            "enrollment": self.store,
            "routing_key": b"m" * 32,
            "clock": lambda: NOW,
        }
        return self.migrate(self.source, overrides.pop("destination", self.target), **(settings | overrides))

    def records(self, owner, file=None):
        with closing(sqlite3.connect(file or self.target)) as staged:
            rows = staged.execute(
                "SELECT vault_id,record_id,key_epoch,consent_epoch,recipient_fingerprint,expires_at,ciphertext FROM migration_records WHERE vault_id=? ORDER BY record_id",
                (self.consents[owner - 1].recipient.vault_id,),
            ).fetchall()
        return [(RecordRef(*row[:6]), row[6]) for row in rows]

    def test_owner_client_keeps_versions_and_dispositions_in_ciphertext_only(self):
        from cryptography.exceptions import InvalidTag

        receipt = self.run_migration()
        self.assertEqual(self.fingerprint(self.source), self.snapshot)
        self.assertEqual(
            [(i.counts.messages, i.counts.versions, i.counts.media_metadata) for i in receipt.scopes],
            [(1, 2, 1), (1, 1, 0)],
        )
        projected = []
        for ref, ciphertext in self.records(1):
            self.assertEqual(ref.expires_at, NOW + 30)
            with self.assertRaises((InvalidTag, ValueError)):
                self.decrypt(2, ciphertext, ref.seal_info(1))
            projected.append(self.decrypt(1, ciphertext, ref.seal_info(1))["capture"]["payload"])
        self.assertEqual(len(projected), 2)
        latest = next(item for item in projected if item["legacy_import"]["position_from_latest"] == 0)
        self.assertEqual(latest["body"], "Updated synthetic archive version — проверка")
        self.assertEqual({item["legacy_import"]["message"] for item in projected}, {latest["legacy_import"]["message"]})
        self.assertEqual({item["legacy_import"]["version"] for item in projected}, {1, 2})
        self.assertTrue(all(item["protected"] and item["ephemeral"] for item in projected))
        self.assertTrue(latest["legacy_import"]["deleted_at"])
        self.assertEqual(
            {event["kind"] for event in latest["legacy_import"]["events"]}, {"new", "edited", "view_once", "deleted"}
        )
        (media,) = latest["legacy_import"]["media_metadata"]
        self.assertEqual(
            (media["protected"], media["ephemeral"], media["copied_bytes"], media["status"]),
            (True, True, False, "protected"),
        )
        kept = self.records(2)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0][0].expires_at, NOW - 30 + 30 * 86400)
        self.assertEqual(
            self.decrypt(2, kept[0][1], kept[0][0].seal_info(2))["capture"]["payload"]["body"],
            "Confidential fixture 2 — проверка",
        )
        excluded = receipt.scopes[1].excluded_unretained
        self.assertEqual((excluded.messages, excluded.versions, excluded.events, excluded.media_metadata), (1, 1, 1, 1))
        with closing(self.cipher.open_existing(self.source, readonly=True)) as source:
            self.assertTrue(
                source.execute(
                    "SELECT 1 FROM archive_messages WHERE owner_id=2 AND body=?", (self.unretained,)
                ).fetchone()
            )
        raw = self.target.read_bytes()
        for marker in (
            self.unselected,
            self.unretained,
            latest["body"],
            media["file_id"],
            media["unique_id"],
            "fixture_handle_1",
        ):
            self.assertNotIn(marker.encode(), raw)
        self.assertFalse(any(self.root.glob("candidate.sqlite3-*")))
        with closing(sqlite3.connect(self.target)) as staged:
            self.assertEqual(staged.execute("SELECT count(*) FROM migration_records").fetchone()[0], 3)
            self.assertIsNone(
                staged.execute("SELECT name FROM sqlite_schema WHERE name='private_vault_records_v2'").fetchone()
            )
            self.assertNotIn("owner_id", staged.execute("SELECT payload FROM migration_receipt").fetchone()[0])

    def test_favorite_and_not_yet_expired_source_retention_are_preserved(self):
        with closing(self.cipher.open_existing(self.source)) as source, source:
            source.execute("UPDATE archive_messages SET favorite=1 WHERE owner_id=2")
        actual = self.fingerprint(self.source)
        grants = tuple(replace(grant, source_sha256=actual) for grant in self.consents)
        self.run_migration(source_sha256=actual, consents=grants)
        ref, ciphertext = self.records(2)[0]
        self.assertIsNone(ref.expires_at)
        self.assertTrue(
            self.decrypt(2, ciphertext, ref.seal_info(2))["capture"]["payload"]["legacy_import"]["favorite"]
        )

    def test_existing_destination_or_incomplete_envelope_never_publishes(self):
        self.target.write_bytes(b"existing fixture artifact")
        with self.assertRaises(self.refusal):
            self.run_migration()
        self.assertEqual(self.target.read_bytes(), b"existing fixture artifact")
        prefix = self.magic

        class Incomplete:
            @staticmethod
            def seal(public_key, plaintext, *, info=b""):
                return prefix + b"too short"

        rejected = self.root / "rejected.sqlite3"
        with self.assertRaisesRegex(self.refusal, "Invalid staging envelope"):
            self.run_migration(destination=rejected, sealer=Incomplete())
        self.assertFalse(rejected.exists())
        with patch("prototypes.private_vault.migration_rehearsal.sync_directory", side_effect=OSError):
            with self.assertRaises(self.refusal):
                self.run_migration(destination=rejected)
        self.assertFalse(rejected.exists())
        self.assertEqual(self.target.read_bytes(), b"existing fixture artifact")

    def test_exact_snapshot_repeats_ids_without_reusing_ciphertext(self):
        self.run_migration()
        second = self.root / "second.sqlite3"
        self.run_migration(destination=second)
        self.assertEqual([ref for ref, _ in self.records(1)], [ref for ref, _ in self.records(1, second)])
        self.assertNotEqual(
            [sealed for _, sealed in self.records(1)], [sealed for _, sealed in self.records(1, second)]
        )

    def test_missing_consent_stale_consent_and_wrong_source_are_refused(self):
        for options in (
            {"consents": ()},
            {"source_sha256": "0" * 64},
            {"consents": (replace(self.consents[0], actor=actor(3, "original")),)},
        ):
            with self.subTest(options=tuple(options)), self.assertRaises(self.refusal):
                self.run_migration(**options)
            self.assertFalse(self.target.exists())
        self.enrollment.set_capture(
            actor(1, "original"), expected_epoch=1, enabled=False, retention_seconds=None, proof_id=None, now=NOW
        )
        with self.assertRaises(self.refusal):
            self.run_migration()
        self.assertFalse(self.target.exists())

    def test_missing_reference_or_saved_bytes_refuses_the_entire_candidate(self):
        with closing(self.cipher.open_existing(self.source)) as source, source:
            source.execute("UPDATE archive_media SET local_path='synthetic/copy',status='ready'")
        actual = self.fingerprint(self.source)
        grants = tuple(replace(grant, source_sha256=actual) for grant in self.consents)
        with self.assertRaisesRegex(self.refusal, "unsupported attachment copies"):
            self.run_migration(source_sha256=actual, consents=grants)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.fingerprint(self.source), actual)

    def test_interrupt_and_changed_source_never_publish_or_modify_source(self):
        sealed, checked = self.sealer, 0
        root = self.root

        class Interrupted:
            @staticmethod
            def seal(public_key, plaintext, *, info=b""):
                nonlocal checked
                checked += 1
                if checked == 2:
                    stage_files = list(root.glob(".vault-migration-*/sealed.sqlite3*"))
                    if not stage_files or any(b"fixture-file-token-1" in path.read_bytes() for path in stage_files):
                        raise AssertionError("Missing stage or found plaintext in staging/WAL")
                    raise KeyboardInterrupt
                return sealed.seal(public_key, plaintext, info=info)

        with self.assertRaises(KeyboardInterrupt):
            self.run_migration(sealer=Interrupted())
        self.assertEqual(checked, 2)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.root.glob(".vault-migration-*")), [])
        with patch(
            "prototypes.private_vault.migration_rehearsal.source_fingerprint", side_effect=[self.snapshot, "1" * 64]
        ):
            with self.assertRaisesRegex(self.refusal, "source changed"):
                self.run_migration()
        self.assertFalse(self.target.exists())
        self.assertEqual(self.fingerprint(self.source), self.snapshot)

    def test_revocation_after_sealing_started_prevents_candidate_publication(self):
        sealed, enrollment, used = self.sealer, self.enrollment, False

        class Revoke:
            @staticmethod
            def seal(public_key, plaintext, *, info=b""):
                nonlocal used
                ciphertext = sealed.seal(public_key, plaintext, info=info)
                if not used:
                    used = True
                    enrollment.set_capture(
                        actor(1, "original"),
                        expected_epoch=1,
                        enabled=False,
                        retention_seconds=None,
                        proof_id=None,
                        now=NOW,
                    )
                return ciphertext

        with self.assertRaisesRegex(self.refusal, "approved owner"):
            self.run_migration(sealer=Revoke())
        self.assertTrue(used)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.fingerprint(self.source), self.snapshot)

    def test_wrong_sqlcipher_key_and_uncheckpointed_source_stop_without_publish(self):
        from storage.cipher import SqlCipher

        with self.assertRaises(self.refusal):
            self.run_migration(cipher=SqlCipher(token_bytes(32)))
        self.assertFalse(self.target.exists())
        sidecar = self.source.with_suffix(".sqlite3-wal")
        sidecar.write_bytes(b"synthetic unfinished source sidecar")
        with self.assertRaisesRegex(self.refusal, "sidecars"):
            self.run_migration()
        self.assertTrue(sidecar.exists())
        self.assertFalse(self.target.exists())

    def test_mixed_owner_relationship_on_unretained_source_still_refuses(self):
        with closing(self.cipher.open_existing(self.source)) as source, source:
            source.execute(
                "UPDATE archive_events SET owner_id=3,kind='deleted' WHERE message_id=(SELECT id FROM archive_messages WHERE telegram_id=902 AND owner_id=2)"
            )
        actual = self.fingerprint(self.source)
        grants = tuple(replace(grant, source_sha256=actual) for grant in self.consents)
        with self.assertRaisesRegex(self.refusal, "relationships"):
            self.run_migration(source_sha256=actual, consents=grants)
        self.assertFalse(self.target.exists())

    def test_hidden_source_owner_link_and_expired_candidate_are_rejected(self):
        with self.assertRaisesRegex(self.refusal, "expired before"):
            self.run_migration(clock=lambda: NOW if not list(self.root.glob(".vault-migration-*")) else NOW + 30)
        self.assertFalse(self.target.exists())
        with closing(self.cipher.open_existing(self.source)) as source, source:
            source.execute("UPDATE archive_versions SET owner_id=3 WHERE id=1")
        actual = self.fingerprint(self.source)
        grants = tuple(replace(grant, source_sha256=actual) for grant in self.consents)
        with self.assertRaisesRegex(self.refusal, "relationships"):
            self.run_migration(source_sha256=actual, consents=grants)
        self.assertFalse(self.target.exists())
