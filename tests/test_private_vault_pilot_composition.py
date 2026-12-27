"""Only the explicit synthetic pilot can combine archive ingress with the paired viewer."""

import json
import sqlite3
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4

from archive.intake import ArchiveWriteMode, VaultCaptureDenied
from archive.private_vault_enrollment import VaultAccessDenied
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.backup import DATABASE, VaultBackupError
from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
from prototypes.private_vault.intake_adapter import VaultIntakeBinding
from prototypes.private_vault.pilot_composition import PairedVaultPilot, PilotCohort, PinnedPilotHead
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore

OWNER, LEGACY, CHAT = 20, 10, 112
BINDING = VaultIntakeBinding("pilot-connection", frozenset({CHAT}), 1)


class NoFiles:
    async def stream(self, file_id, *, size):
        raise AssertionError("This test must not open a file")
        yield b""


class PilotCompositionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            from prototypes.private_vault import hpke_sealer  # noqa: F401
        except ImportError:
            self.skipTest("The optional native pilot requires the crypto-lab dependency group")
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        archive, authority, pins = (root / part for part in ("archive", "witness", "operator"))
        for directory in (archive, authority, pins):
            directory.mkdir(mode=0o700)
        self.checkpoint = pins / "latest.json"
        self.checkpoint.touch(mode=0o600)
        self.db = sqlite3.connect(archive / DATABASE)
        self.addCleanup(self.db.close)
        self.db.executescript(EXPERIMENT_SCHEMA)
        self.author_key = b"A" * 32
        self.store = SQLiteVaultStore(self.db, author_key=self.author_key)
        self.store.initialize_author_policy()
        self.witness = SQLiteErasureWitness(authority, archive, lineage=uuid4().hex, authority_key=b"W" * 32)
        self.witness.bootstrap_stopped(self.db, author_key=self.author_key)
        with self.witness.fence() as genesis:
            self.head = genesis.checkpoint
        self.pin(self.head)
        self.files = CiphertextFiles(archive / "objects")

    def pin(self, head):
        self.checkpoint.write_text(json.dumps(asdict(head)), encoding="ascii")

    def compose(self, *, cohort=None):
        return PairedVaultPilot(
            cohort=cohort or PilotCohort({OWNER: BINDING}, legacy=frozenset({LEGACY})),
            database=self.db,
            files=self.files,
            witness=self.witness,
            checkpoint=self.checkpoint,
            author_key=self.author_key,
            routing_key=b"R" * 32,
            age=Path("/not-used"),
            source=NoFiles(),
            max_bytes=1024,
            quota_bytes=2048,
        )

    def test_only_explicit_cohorts_and_no_legacy_upgrade_or_downgrade(self):
        pilot = self.compose()
        self.assertIs(pilot.ingress.mode_for(OWNER), ArchiveWriteMode.VAULT)
        self.assertIs(pilot.ingress.mode_for(LEGACY), ArchiveWriteMode.LEGACY)
        self.assertIsNone(pilot.ingress.mode_for(404))
        self.assertIsNone(pilot.ingress.mode_for(True))
        pilot.pairing.admit(OWNER)
        with self.assertRaises(VaultAccessDenied):
            pilot.pairing.admit(LEGACY)
        self.store.ensure_pair(OWNER)
        changed = self.compose(cohort=PilotCohort({30: BINDING}, legacy=frozenset({OWNER})))
        self.assertIsNone(changed.ingress.mode_for(OWNER))
        with self.assertRaises(ValueError):
            PilotCohort({OWNER: BINDING}, legacy=frozenset({OWNER}))
        with self.assertRaises(ValueError):
            PilotCohort({OWNER: BINDING, LEGACY: BINDING}, legacy=frozenset())

    async def test_stale_witness_denies_http_and_ingress_without_using_another_writer(self):
        pilot = self.compose()
        self.pin(replace(self.head, sequence=self.head.sequence + 1))
        with self.assertRaises(VaultBackupError):
            self.compose()
        with self.assertRaises(VaultAccessDenied):
            pilot.pairing.admit(OWNER)
        with self.assertRaises(VaultCaptureDenied):
            await pilot.ingress.write_vault({}, self.fail)
        self.assertIs(pilot.ingress.mode_for(OWNER), ArchiveWriteMode.VAULT)
        self.assertIsNone(self.store.paired_status(OWNER))

    def test_new_process_does_not_create_or_trust_a_restored_operator_checkpoint(self):
        for parent in (self.witness.root, self.witness.archive_root):
            with self.assertRaises(ValueError):
                PinnedPilotHead(parent / "latest.json", self.witness)
        self.checkpoint.unlink()
        with self.assertRaises(VaultBackupError):
            self.compose()
        self.assertFalse(self.checkpoint.exists())

    def test_wrong_object_directory_cannot_receive_new_ciphertext(self):
        self.files = CiphertextFiles(self.checkpoint.parent / "misplaced-objects")
        with self.assertRaises(VaultBackupError):
            self.compose()
        self.assertEqual(list(self.files.root.iterdir()), [])

    def test_ledger_marker_must_have_been_applied_to_the_local_database(self):
        with self.db:
            self.db.execute("DELETE FROM private_vault_erasure_applied")
        with self.assertRaises(VaultBackupError):
            self.compose()
