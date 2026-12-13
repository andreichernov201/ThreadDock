"""Synthetic Linux/age tests for the separate, offline Backup Image CLI."""

import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from prototypes.crypto_lab import backup_image as drill
from prototypes.crypto_lab import migration_rehearsal as migration
from scripts import protected_backup as backup
from storage.keys import KeyID


class MigratedVault(migration.OfflineTransition):
    """Run the entire migration and pre-write rollback drill, adding a snapshot before selection."""

    def _migrate(self, stage, keys, scratch):
        super()._migrate(stage, keys, scratch)
        base = stage.parent
        source_hash = migration.fingerprint(stage)
        auth, offline = base / "auth", base / "offline"
        for root in (auth, offline):
            root.mkdir(mode=0o700)
        key = os.urandom(32)
        drill.write_key(auth, KeyID("backup", 5), key)
        drill.write_key(offline, KeyID("backup", 5), key)
        drill.write_key(offline, drill.DB_KEY, keys.cipher.key)
        drill.write_key(offline, drill.BLOB_KEY, keys.attachment_key)
        identity, recipients = base / "identity", base / "recipients"
        drill.generate_classic_fixture_identity(identity)
        drill.age(["age-keygen", "-y", "-o", recipients, identity])
        args = drill.arguments(base)
        args[args.index("--backup-version") + 1] = "5"
        payload = drill.cli("inventory", stage, *args)
        self.assertEqual(json.loads(payload)["tree_sha256"], source_hash)
        signer = Ed25519PrivateKey.generate()
        pins = [
            "--tree-sha256",
            source_hash,
            "--public-key",
            signer.public_key().public_bytes_raw().hex(),
            "--signature",
            signer.sign(payload).hex(),
        ]
        archive = base / "copy.tar.age"
        writer = [stage, archive, *args, *pins, "--key-directory", auth]
        for name, value in (
            ("--database-version", "4"),
            ("--storage-generation", "8"),
            ("--public-key", Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()),
            ("--tree-sha256", "0" * 64),
            ("--backup-version", "3"),
            ("--signature", "00" * 64),
        ):
            wrong = writer.copy()
            wrong[wrong.index(name) + 1] = value
            drill.cli("snapshot", *wrong, fail=True)
            self.assertFalse(archive.exists())
        receipt = json.loads(drill.cli("snapshot", *writer))
        check = [
            archive,
            *args,
            *pins,
            "--identity",
            identity,
            "--scratch",
            scratch,
            "--key-directory",
            offline,
            "--sha256",
            receipt["snapshot_sha256"],
            "--mac",
            receipt["mac"],
        ]
        self.assertEqual(
            json.loads(drill.cli("verify", *check)),
            {
                "storage_generation": migration.GENERATION,
                "snapshot_generation": drill.GENERATION,
                "restored_sha256": receipt["snapshot_sha256"],
            },
        )
        prior = archive.read_bytes()
        damaged = base / "truncated.tar.age"
        damaged.write_bytes(prior[:-1])
        drill.cli("verify", damaged, *check[1:], fail=True)
        # A fresh signature alone does not upgrade the authenticated Core generation.
        other_args = args.copy()
        other_args[other_args.index("--generation") + 1] = str(drill.GENERATION + 1)
        other_args[other_args.index("--storage-generation") + 1] = str(migration.GENERATION + 1)
        wrong = drill.cli("inventory", stage, *other_args)
        other_pins = [*pins[:-1], signer.sign(wrong).hex()]
        other = base / "wrong-storage.tar.age"
        packet = json.loads(drill.cli("snapshot", stage, other, *other_args, *other_pins, "--key-directory", auth))
        drill.cli(
            "verify",
            other,
            *other_args,
            *other_pins,
            "--identity",
            identity,
            "--scratch",
            scratch,
            "--key-directory",
            offline,
            "--sha256",
            packet["snapshot_sha256"],
            "--mac",
            packet["mac"],
            fail=True,
        )
        self.assertEqual(archive.read_bytes(), prior)
        self.assertFalse(list(scratch.iterdir()))
        self.assertEqual(migration.fingerprint(stage), source_hash)


class StrictTests(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.addCleanup(tree.cleanup)
        self.shared, self.private = Path(tree.name) / "shared", Path(tree.name) / "private"
        drill.prepare(self.shared, self.private)
        self.root = self.shared / "source"

    def test_inventory_and_stream_are_both_checked(self):
        files = backup.inventory(self.root)
        for extra in ("threaddock.sqlite3-wal", "threaddock.sqlite3-shm", "threaddock.sqlite3-journal", "config.ini"):
            path = self.root / extra
            path.touch()
            with self.assertRaises(ValueError):
                backup.inventory(self.root)
            path.unlink()
        (self.root / "archive/cache").mkdir()
        with self.assertRaises(ValueError):
            backup.inventory(self.root)
        (self.root / "archive/cache").rmdir()
        blob = self.root / drill.BLOB
        data = blob.read_bytes()
        blob.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaises(ValueError):
            backup.pack(self.root, files, io.BytesIO())
        # Even a new authorized signature over these ciphertext bytes is insufficient.
        # The last block's AEAD tag must be checked, not just its length and header.
        for folder in (self.shared, self.private):
            (folder / "pins").unlink()
        drill.seal(self.shared, self.private)
        frame = drill.snapshot(self.shared)
        path = self.private / "trial.tar.age"
        path.write_bytes(frame[32:])
        scratch = self.private / "scratch"
        scratch.mkdir(mode=0o700)
        pins = json.loads((self.private / "pins").read_bytes())
        drill.cli(
            "verify",
            path,
            *drill.arguments(self.shared),
            *pins,
            "--identity",
            self.private / "identity",
            "--key-directory",
            self.private / "keys",
            "--scratch",
            scratch,
            "--mac",
            frame[:32].hex(),
            "--sha256",
            hashlib.sha256(frame[32:]).hexdigest(),
            fail=True,
        )
        self.assertFalse(list(scratch.iterdir()))

    def test_reject_incomplete_or_extra_archive_data(self):
        stream = io.BytesIO()
        backup.pack(self.root, backup.inventory(self.root), stream)
        for data in (stream.getvalue()[:-1], stream.getvalue() + b"!", backup.header("unknown", 1)):
            with tempfile.TemporaryDirectory(dir=self.private) as trial, self.assertRaises(ValueError):
                backup.unpack(io.BytesIO(data), Path(trial))

    def test_writer_refuses_mounted_core_keys(self):
        destination = self.private / "copy.tar.age"
        pins = json.loads((self.private / "pins").read_bytes())
        drill.cli(
            "snapshot",
            self.root,
            destination,
            *drill.arguments(self.shared),
            *pins,
            "--key-directory",
            self.private / "keys",
            fail=True,
        )
        self.assertFalse(destination.exists())
