"""Synthetic Linux/age tests for the separate, offline Backup Image CLI."""

import fcntl
import hashlib
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from prototypes.crypto_lab import backup_image as drill
from prototypes.crypto_lab import migration_rehearsal as migration
from scripts import maintenance_snapshot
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
        selector = self.pointer.read_bytes()
        with tempfile.TemporaryDirectory(dir="/dev/shm") as output:
            dest = Path(output) / "run"
            recovery = check.copy()
            del recovery[recovery.index("--scratch") : recovery.index("--scratch") + 2]
            report = json.loads(drill.cli("restore-quarantine", archive, dest, *recovery[1:]))
            self.assertEqual(report["status"], "quarantined")
            self.assertEqual(report["tree_sha256"], source_hash)
            self.assertEqual(report["snapshot_sha256"], receipt["snapshot_sha256"])
            candidate = dest / "quarantined"
            self.assertEqual(migration.fingerprint(candidate), source_hash)
            self.assertEqual(self.pointer.read_bytes(), selector)
            with drill.closing(keys.open_existing(candidate / backup.DATABASE, readonly=True)) as db:
                self.assertEqual(migration.receipts(db), self.legacy_rows)
                result = db.execute(
                    "SELECT owner_id FROM archive_search WHERE archive_search MATCH ?", (migration.SEARCH,)
                )
                self.assertEqual([row[0] for row in result], [10, 10])
            store = drill.EncryptedBlobs(candidate / "archive", keys.attachment_version, keys.attachment_key)
            for ref, content in self.parts.items():
                self.assertEqual(b"".join(store.read_range(ref)), content)
            self.assertEqual(self.pointer.read_bytes(), selector)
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


class SealedWorkingCopy(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.addCleanup(tree.cleanup)
        base = Path(tree.name)
        self.shared, self.private, self.offline = base / "shared", base / "private", base / "stopped"
        self.offline.mkdir(mode=0o700)
        drill.prepare(self.shared, self.private)
        drill.stopped_fixture(self.shared, self.private, self.offline)
        self.source = self.offline / "source"
        self.keys = self.offline / "core-keys"
        self.cache = self.source / "archive/cache/10" / drill.REF.identifier
        self.output = base / "candidate"
        self.args = SimpleNamespace(
            source=self.source,
            destination=self.output,
            stopped=True,
            key_directory=self.keys,
            storage_generation=drill.STORAGE_GENERATION,
            database_version=drill.VERSION,
            attachment_version=drill.VERSION,
        )

    def seal(self):
        # The real, positive read-only mount check is run separately in check-backup-image.sh.
        with patch.object(backup.os, "statvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
            return backup.seal(self.args)

    def refresh_args(self, name="refresh"):
        snapshot = self.shared / f"{name}.tar.age"
        root = self.source.parent.parent / "scratch"
        root.mkdir(mode=0o700, exist_ok=True)
        action = (
            maintenance_snapshot.VAULT_ENCRYPT
            if (self.source / "private-vault").exists()
            else maintenance_snapshot.ENCRYPT
        )
        # Exercise the exact shell pipeline used by the Backup image, with the
        # two container mount paths replaced by disposable synthetic inputs.
        action = action.replace("/source", shlex.quote(str(self.source))).replace(
            "/recipients.txt", shlex.quote(str(self.shared / "recipients"))
        )
        with snapshot.open("xb") as out:
            subprocess.run(["bash", "-e", "-o", "pipefail", "-c", action], stdout=out, check=True, timeout=15)
        snapshot.chmod(0o400)
        return SimpleNamespace(
            source=snapshot,
            identity=self.private / "identity",
            recipients=self.shared / "recipients",
            key_directory=self.keys,
            scratch=root,
            sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest(),
            recipient_sha256=hashlib.sha256((self.shared / "recipients").read_bytes()).hexdigest(),
            storage_generation=drill.STORAGE_GENERATION,
            database_version=drill.VERSION,
            attachment_version=drill.VERSION,
            current_checkpoint=None,
        )

    def test_verify_raw_refresh_stream_against_independent_digest_and_generation(self):
        args = self.refresh_args()
        root, snapshot = args.scratch, args.source
        with (
            patch.object(backup.shutil, "disk_usage", return_value=SimpleNamespace(free=0)),
            patch.object(backup.tempfile, "TemporaryFile") as encrypted_temp,
            self.assertRaises(ValueError),
        ):
            backup.verify_refresh(args)
        encrypted_temp.assert_not_called()
        self.assertFalse(list(root.iterdir()))
        # Space can also disappear after extraction. The full copy is never
        # attempted in that case, and the isolated work is removed.
        with (
            patch.object(
                backup.shutil,
                "disk_usage",
                side_effect=[SimpleNamespace(free=2**40), SimpleNamespace(free=2**40), SimpleNamespace(free=0)],
            ),
            patch.object(backup, "_prepare_copy") as prepare,
            self.assertRaises(ValueError),
        ):
            backup.verify_refresh(args)
        prepare.assert_not_called()
        self.assertFalse(list(root.iterdir()))
        report = backup.verify_refresh(args)
        self.assertEqual(report["snapshot_sha256"], args.sha256)
        self.assertEqual(report["promoted"], 1)
        self.assertFalse(list(root.iterdir()))
        for field, value in (("sha256", "0" * 64), ("recipient_sha256", "0" * 64), ("storage_generation", 8)):
            with (
                self.subTest(field=field),
                patch.object(args, field, value),
                self.assertRaises((ValueError, RuntimeError)),
            ):
                backup.verify_refresh(args)
            self.assertFalse(list(root.iterdir()))
        corrupted = self.shared / "truncated.tar.age"
        corrupted.write_bytes(snapshot.read_bytes()[:-1])
        corrupted.chmod(0o400)
        with (
            patch.object(args, "source", corrupted),
            patch.object(args, "sha256", hashlib.sha256(corrupted.read_bytes()).hexdigest()),
        ):
            with self.assertRaises((ValueError, RuntimeError, EOFError)):
                backup.verify_refresh(args)
        self.assertFalse(list(root.iterdir()))
        self.assertEqual(hashlib.sha256(snapshot.read_bytes()).hexdigest(), args.sha256)

    def test_raw_account_vault_requires_current_witness_and_rejects_erasure_rollback(self):
        from archive.config import ArchiveSettings
        from archive.import_order import source_identity, source_key
        from archive.private_vault import SealedRecord
        from archive.private_vault_media import CiphertextFile
        from archive.vault_runtime import VaultRuntime
        from prototypes.private_vault.attachment_store import StagedAttachment, StoredAttachment
        from prototypes.private_vault.erasure_authority import ErasureAuthorityError

        asset = self.source.parent / "assets"
        asset.mkdir()
        (asset / "manifest.sha256").write_text("0" * 64)
        age = Path(shutil.which("age")).resolve()
        core_keys = drill.core_keys(self.keys, self.source)
        with closing(core_keys.open_existing(self.source / backup.DATABASE)) as core:
            # The generic Backup fixture intentionally has only the tables the
            # offline copy needs. Reopening an Account Vault with imported history
            # additionally needs the real source identity/clock fields.
            with core:
                core.execute("""CREATE TABLE archive_versions(
                    id INTEGER PRIMARY KEY, message_id TEXT, owner_id INTEGER, changed_at REAL)""")
                core.execute("INSERT INTO archive_versions VALUES(1,'message',10,1)")
                core.execute("ALTER TABLE archive_events ADD COLUMN id INTEGER")
                core.execute("ALTER TABLE archive_events ADD COLUMN version_id INTEGER")
                core.execute("ALTER TABLE archive_events ADD COLUMN occurred_at REAL")
                core.execute("UPDATE archive_events SET id=2,version_id=1,occurred_at=2")
            service = SimpleNamespace(
                settings=SimpleNamespace(data_dir=self.source),
                bot=SimpleNamespace(id=11),
                config=ArchiveSettings(),
                database=SimpleNamespace(connection=core),
                repository=SimpleNamespace(db=core),
            )
            with patch("archive.vault_runtime.CandidateAssets.load", return_value=None):
                runtime = VaultRuntime(service, age=age, assets=asset)
            with closing(runtime.db) as db:
                # A fixture-produced first account and new recorded item coexist with legacy data.
                vault, author = runtime.store.ensure_pair(10).vault_id, 23
                public = (self.shared / "recipients").read_text().strip()
                with db:
                    db.execute(
                        "UPDATE private_vaults SET public_key=?,key_epoch=1,consent_epoch=1,capture_enabled=1, "
                        "retention_seconds=300 WHERE vault_id=?",
                        (public, vault),
                    )
                recipient = runtime.store.recipient_for_capture(10)
                ref = recipient.record_ref(uuid4().hex, 301)
                capture = drill.age(["age", "-r", public], b"synthetic new post-cutover record")
                runtime.store.append(
                    SealedRecord(ref, capture), now=1, author=runtime.store.prepare_author(ref, author, 1)
                )
                imported_ref = recipient.record_ref(
                    source_identity(source_key(runtime.author_key, vault), "record", 1), 301
                )
                imported = drill.age(["age", "-r", public], b"synthetic imported legacy version")
                runtime.store.append(
                    SealedRecord(imported_ref, imported),
                    now=1,
                    author=runtime.store.prepare_author(imported_ref, author, 1),
                )
                ciphertext = drill.age(["age", "-r", public], b"synthetic new post-cutover attachment")
                attachment = StoredAttachment(
                    recipient.record_ref(uuid4().hex, 301),
                    ref.record_id,
                    CiphertextFile(len(ciphertext), hashlib.sha256(ciphertext).hexdigest()),
                )
                staged = runtime.files.root / f"stage-{uuid4().hex}.part"
                staged.touch(mode=0o600)
                staged.write_bytes(ciphertext)
                runtime.store.append_attachment(StagedAttachment(attachment, staged), runtime.files, now=1)
                staged.unlink()
                with db:
                    db.execute("INSERT INTO private_vault_imports VALUES(?,?,?)", (vault, b"a" * 32, b"b" * 32))
        checkpoint = self.private / "current.json"
        checkpoint.write_bytes(runtime.checkpoint.read_bytes())
        checkpoint.chmod(0o600)
        old = self.refresh_args("with-account")
        with self.assertRaises(ValueError):
            backup.verify_refresh(old)
        old.current_checkpoint = checkpoint
        report = backup.verify_refresh(old)
        self.assertEqual(report["schema"], backup.VAULT_REFRESH_REPORT)
        self.assertEqual(report["vault_checkpoint_sha256"], hashlib.sha256(checkpoint.read_bytes()).hexdigest())
        self.assertEqual(report["promoted"], 1)
        self.assertEqual(runtime.files.path(attachment).read_bytes(), ciphertext)

        # The offline copy takes history from the same raw Core generation, but
        # authority from a separate checkpoint. A newer erasure invalidates the old backup.
        live = self.source / "private-vault"
        with (
            closing(core_keys.open_existing(self.source / backup.DATABASE)) as core,
            patch("archive.vault_runtime.CandidateAssets.load", return_value=None),
        ):
            service.database.connection = core
            service.repository.db = core
            latest = VaultRuntime(service, age=age, assets=asset)
            with closing(latest.db):
                self.assertEqual(latest.account_wrap(10), runtime.account_wrap(10))
                clocks = dict(
                    latest.db.execute(
                        "SELECT record_id,event_key FROM private_vault_page_order WHERE vault_id=?", (vault,)
                    )
                )
                self.assertEqual(clocks[imported_ref.record_id], -2)
                self.assertEqual(clocks[ref.record_id], 0)  # No invented date for an unmatched record.
                latest.author_policy(author, True)
        checkpoint.write_bytes(latest.checkpoint.read_bytes())
        with self.assertRaises(ValueError):
            backup.verify_refresh(old)
        self.assertFalse(latest.files.path(attachment).exists())
        current = self.refresh_args("after-erasure")
        current.current_checkpoint = checkpoint
        self.assertEqual(backup.verify_refresh(current)["schema"], backup.VAULT_REFRESH_REPORT)
        with closing(core_keys.open_existing(self.source / backup.DATABASE)) as core, core:
            core.execute("INSERT INTO state VALUES ('privacy_history_erasure_pending/23','fixture')")
        pending = self.refresh_args("pending-history-erasure")
        pending.current_checkpoint = checkpoint
        with self.assertRaises(ValueError):
            backup.verify_refresh(pending)
        with closing(core_keys.open_existing(self.source / backup.DATABASE)) as core, core:
            core.execute("DELETE FROM state WHERE key='privacy_history_erasure_pending/23'")

        # Recompute the ciphertext digest after altering the authenticated witness.
        # Valid age and SQLite structure cannot replace valid erasure evidence.
        with closing(sqlite3.connect(live / "witness/erasure.sqlite3")) as witness, witness:
            witness.execute("UPDATE events SET mac=zeroblob(32) WHERE number=0")
        damaged = self.refresh_args("damaged-witness")
        damaged.current_checkpoint = checkpoint
        with self.assertRaises(ErasureAuthorityError):
            backup.verify_refresh(damaged)
        self.assertFalse(list(old.scratch.iterdir()))

    def test_refresh_tar_rejects_noncanonical_entries_and_never_extracts_diagnostics(self):
        def stream(extra):
            target = io.BytesIO()
            with tarfile.open(fileobj=target, mode="w", format=tarfile.GNU_FORMAT) as frame:
                for name, kind, value in (
                    (".", tarfile.DIRTYPE, b""),
                    ("./threaddock.sqlite3", tarfile.REGTYPE, b"ciphertext"),
                    *extra,
                ):
                    entry = tarfile.TarInfo(name)
                    entry.type = kind
                    entry.size = len(value)
                    frame.addfile(entry, io.BytesIO(value))
            return io.BytesIO(target.getvalue())

        for name, kind, value in (
            ("./../bad", tarfile.REGTYPE, b"bad"),
            ("./unexpected", tarfile.REGTYPE, b"bad"),
            ("./threaddock.sqlite3-wal", tarfile.REGTYPE, b"bad"),
            ("./threaddock.sqlite3", tarfile.REGTYPE, b"duplicate"),
            ("./archive", tarfile.SYMTYPE, b""),
            ("././@LongLink", tarfile.GNUTYPE_LONGNAME, b"./private-vault/archive/objects/untrusted"),
            ("./archive", tarfile.XHDTYPE, b"path=private-vault/archive/objects/untrusted"),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory(dir=self.source.parent) as output:
                with self.assertRaises((ValueError, tarfile.TarError)):
                    backup.unpack_refresh(stream(((name, kind, value),)), Path(output))
        with tempfile.TemporaryDirectory(dir=self.source.parent) as output:
            root = Path(output)
            result = backup.unpack_refresh(
                stream((("./logs", tarfile.DIRTYPE, b""), ("./logs/app.log", tarfile.REGTYPE, b"not extracted"))), root
            )
            self.assertEqual(set(result), {"threaddock.sqlite3"})
            self.assertFalse((root / "logs/app.log").exists())

    def test_require_stopped_readonly_unlocked_input_and_nonoverlapping_roles(self):
        drill.cli("seal", *drill.seal_arguments(self.offline, self.output), fail=True)
        with patch.object(self.args, "stopped", False), self.assertRaises(ValueError):
            self.seal()
        for unsafe in (self.source / "trial", self.keys / "trial"):
            with patch.object(self.args, "destination", unsafe), self.assertRaises(ValueError):
                self.seal()
        with patch.object(self.args, "key_directory", self.private / "keys"), self.assertRaises(ValueError):
            self.seal()
        with (self.source / "app.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.seal()
        self.assertFalse(self.output.exists())

    def test_pinned_copy_roundtrip_with_receipts_and_no_overwrite(self):
        previous = self.cache.read_bytes()
        database = (self.source / backup.DATABASE).read_bytes()
        report = self.seal()
        root = self.output / "sealed"
        self.assertEqual(self.cache.read_bytes(), previous)
        self.assertEqual((self.source / backup.DATABASE).read_bytes(), database)
        self.assertEqual((root / drill.BLOB).read_bytes(), previous)
        self.assertEqual(report["promoted"], 1)
        self.assertEqual(set(backup.inventory(root)), {backup.DATABASE, drill.BLOB})
        self.assertEqual(report["tree_sha256"], backup.fingerprint(backup.inventory(root)))
        with self.assertRaises(FileExistsError):
            self.seal()
        # Run the existing age + signature + restore pipeline on this new generation alone.
        drill.seal(self.shared, self.private, source=root)
        frame = drill.snapshot(self.shared, source=root)
        drill.verify(self.shared, self.private, frame, source=root)

    def test_post_rename_and_unpinned_cache(self):
        self.cache.rename(self.source / drill.BLOB)
        core = drill.core_keys(self.keys, self.source)
        with drill.closing(core.open_existing(self.source / backup.DATABASE)) as db:
            ref = drill.BlobRef(10, "b" * 32, len(drill.CONTENT))
            db.execute("INSERT INTO archive_media VALUES(10,?,1,NULL,'message','staged')", (ref.identifier,))
            db.execute("INSERT INTO archive_media_cache VALUES(?,?,0)", (ref.identifier, ref.size))
            db.commit()
        store = drill.EncryptedBlobs(self.source / "archive", drill.VERSION, core.attachment_key)
        store.write_stream(ref, [drill.CONTENT])
        cached = store.encrypted_path(ref, cached=True)
        store.encrypted_path(ref).rename(cached)
        self.assertEqual(self.seal()["promoted"], 1)
        self.assertTrue(cached.exists())
        root = self.output / "sealed"
        self.assertEqual(set(backup.inventory(root)), {backup.DATABASE, drill.BLOB})
        with drill.closing(core.open_existing(root / backup.DATABASE)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM archive_media_cache").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM archive_media WHERE status='staged'").fetchone()[0], 1)

    def test_reject_sidecars_nested_mount_unknown_file_and_extra_ciphertext(self):
        for name in (backup.DATABASE + "-wal", backup.DATABASE + "-journal", backup.DATABASE + "-shm", "unknown"):
            extra = self.source / name
            extra.touch()
            with self.assertRaises(ValueError):
                self.seal()
            extra.unlink()
        with patch.object(backup, "_mount", side_effect=lambda path: 2 if path == self.cache else 1):
            with self.assertRaises(ValueError):
                self.seal()
        self.assertFalse(self.output.exists())
        (self.source / drill.BLOB).write_bytes(self.cache.read_bytes())
        with self.assertRaises(ValueError):
            self.seal()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_reject_metadata_change_or_wrong_generation(self):
        original = backup._prepare_copy

        def changed(*args):
            result = original(*args)
            info = self.cache.stat()
            os.utime(self.cache, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
            return result

        with patch.object(backup, "_prepare_copy", changed), self.assertRaises(ValueError):
            self.seal()
        self.assertEqual(list(self.output.iterdir()), [])
        self.args.destination = self.output.with_name("wrong-generation")
        self.args.storage_generation += 1
        with self.assertRaises(ValueError):
            self.seal()
        self.assertEqual(list(self.args.destination.iterdir()), [])

    def test_permanent_requires_retained_event_for_same_message_and_owner(self):
        blob = self.source / drill.BLOB
        self.cache.rename(blob)
        previous = blob.read_bytes()
        database = self.source / backup.DATABASE
        core = drill.core_keys(self.keys, self.source)
        with drill.closing(core.open_existing(database)) as db, db:
            db.execute("DELETE FROM archive_media_cache")
            db.execute(
                "UPDATE archive_media SET local_path=?,size=?,status='ready'", (drill.REF.relative, drill.REF.size)
            )
            db.execute("DELETE FROM archive_events")
            db.executemany(
                "INSERT INTO archive_events VALUES(?,?,?)",
                [
                    (10, "message", "profile"),
                    (10, "message", "unknown"),
                    (20, "message", "deleted"),
                    (10, "different", "edited"),
                ],
            )
        before = database.read_bytes()
        with self.assertRaises(ValueError):
            self.seal()
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(blob.read_bytes(), previous)

        with drill.closing(core.open_existing(database)) as db, db:
            db.execute("INSERT INTO archive_events VALUES(10,'message','edited')")
        before = database.read_bytes()
        self.args.destination = self.output.with_name("retained")
        self.assertEqual(self.seal()["promoted"], 0)
        sealed = self.args.destination / "sealed"
        self.assertEqual((sealed / drill.BLOB).read_bytes(), previous)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(blob.read_bytes(), previous)
        drill.verify_contents(sealed, self.keys)

    def test_reject_unretained_pins_and_bad_final_block(self):
        core = drill.core_keys(self.keys, self.source)
        with drill.closing(core.open_existing(self.source / backup.DATABASE)) as db:
            db.execute("DELETE FROM archive_events")
            db.commit()
        with self.assertRaises(ValueError):
            self.seal()
        self.assertEqual(list(self.output.iterdir()), [])
        with drill.closing(core.open_existing(self.source / backup.DATABASE)) as db:
            db.execute("INSERT INTO archive_events VALUES(10,'message','deleted')")
            db.commit()
        self.args.destination = self.output.with_name("bad-final-block")
        data = self.cache.read_bytes()
        self.cache.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaises(backup.InvalidTag):
            self.seal()
        self.assertEqual(list(self.args.destination.iterdir()), [])


class StrictTests(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.addCleanup(tree.cleanup)
        self.shared, self.private = Path(tree.name) / "shared", Path(tree.name) / "private"
        drill.prepare(self.shared, self.private)
        self.root = self.shared / "source"

    def recovery(self):
        frame = drill.snapshot(self.shared)
        source = self.private / "input.tar.age"
        source.write_bytes(frame[32:])
        source.chmod(0o400)
        output = self.private.with_name("output")
        output.mkdir(mode=0o700)
        return [
            source,
            output / "trial",
            *drill.arguments(self.shared),
            *json.loads((self.private / "pins").read_bytes()),
            "--identity",
            self.private / "identity",
            "--key-directory",
            self.private / "keys",
            "--mac",
            frame[:32].hex(),
            "--sha256",
            hashlib.sha256(frame[32:]).hexdigest(),
        ]

    def test_quarantine_preserves_two_owner_bindings_without_activation(self):
        core = drill.core_keys(self.private / "keys", self.root)
        store = drill.EncryptedBlobs(self.root / "archive", drill.VERSION, core.attachment_key)
        other = drill.BlobRef(20, "d" * 32, len(drill.CONTENT))
        payload = drill.CONTENT[::-1]
        store.write_stream(other, [payload])
        with drill.closing(core.open_existing(self.root / backup.DATABASE)) as db, db:
            db.execute("INSERT INTO archive_messages VALUES('other',20)")
            db.execute("INSERT INTO archive_events VALUES(20,'other','edited')")
            db.execute("INSERT INTO archive_search VALUES(20,'secondsyntheticowner')")
            db.execute(
                "INSERT INTO archive_media VALUES(?,?,?,?,'other','ready')",
                (other.owner_id, other.identifier, other.size, other.relative),
            )
        drill.seal(self.shared, self.private, extra_blob="archive/" + other.relative)
        args = self.recovery()
        stamp = backup._stamp(args[0])
        report = json.loads(drill.cli("restore-quarantine", *args))
        self.assertEqual(backup._stamp(args[0]), stamp)
        self.assertEqual(report["status"], "quarantined")
        root = args[1] / "quarantined"
        self.assertEqual(backup.inventory(root), backup.inventory(self.root))
        self.assertEqual(backup.fingerprint(backup.inventory(root)), report["tree_sha256"])
        restored = drill.EncryptedBlobs(root / "archive", drill.VERSION, core.attachment_key)
        with drill.closing(core.open_existing(root / backup.DATABASE, readonly=True)) as db:
            self.assertEqual(restored.verify_existing(db), 2)
            for ref, content, query in (
                (drill.REF, drill.CONTENT, drill.MARKER.decode()),
                (other, payload, "secondsyntheticowner"),
            ):
                owners = db.execute("SELECT owner_id FROM archive_search WHERE archive_search MATCH ?", (query,))
                self.assertEqual([row[0] for row in owners], [ref.owner_id])
                self.assertEqual(b"".join(restored.read_range(ref)), content)
                wrong_owner = other.owner_id if ref == drill.REF else drill.REF.owner_id
                invalid = drill.BlobRef(wrong_owner, ref.identifier, ref.size)
                with self.assertRaises(FileNotFoundError):
                    list(restored.read_range(invalid))

    def test_legacy_signed_unretained_media_verify_only(self):
        core = drill.core_keys(self.private / "keys", self.root)
        with drill.closing(core.open_existing(self.root / backup.DATABASE)) as db, db:
            db.execute("UPDATE archive_events SET owner_id=20")
        drill.seal(self.shared, self.private)
        args = self.recovery()
        source, dest = args[:2]
        before = source.read_bytes()
        # A historical signed snapshot still verifies. It is not a publishable recovery.
        drill.cli("verify", source, *args[2:], "--scratch", dest.parent)
        drill.cli("restore-quarantine", *args, fail=True)
        self.assertFalse(list(dest.parent.iterdir()))
        self.assertEqual(source.read_bytes(), before)

    def test_quarantine_rejects_bad_evidence_unsafe_paths_aliases_and_excess_keys(self):
        args = self.recovery()
        source, dest = args[:2]
        before = backup._stamp(source)
        link = self.private / "alias.tar.age"
        link.symlink_to(source)
        alias = dest.parent.with_name("alias")
        alias.symlink_to(dest.parent)
        duplicate = self.private / "multiple"
        duplicate.write_bytes((self.private / "identity").read_bytes() * 2)
        duplicate.chmod(0o400)
        for index, value in (
            (0, link),
            (0, self.private / ".." / self.private.name / source.name),
            (1, alias / "trial"),
            (1, self.root / "trial"),
            (1, self.private / "keys" / "trial"),
            ("--identity", duplicate),
            ("--signature", "00" * 64),
            ("--sha256", "0" * 64),
            ("--tree-sha256", "1" * 64),
        ):
            wrong = args.copy()
            wrong[index if isinstance(index, int) else args.index(index) + 1] = value
            drill.cli("restore-quarantine", *wrong, fail=True)
        self.assertEqual(backup._stamp(source), before)
        self.assertEqual(backup.fingerprint(backup.inventory(self.root)), args[args.index("--tree-sha256") + 1])
        extra = self.private / "keys" / "unexpected"
        extra.touch()
        drill.cli("restore-quarantine", *args, fail=True)
        extra.unlink()
        os.link(source, self.private / "hardlink")
        drill.cli("restore-quarantine", *args, fail=True)
        self.assertFalse(list(dest.parent.iterdir()))

    def test_quarantine_refuses_file_change_sync_failure_or_late_collision(self):
        args = self.recovery()
        source, dest = args[:2]
        before = source.read_bytes()
        with backup._pinned(source, backup.MAX_BYTES) as stream:
            self.assertEqual(stream.read(), before)
        with self.assertRaises(ValueError), backup._pinned(source, backup.MAX_BYTES):
            os.link(source, self.private / "second")
        (self.private / "second").unlink()
        original = backup.check_contents

        def damaged(root, *values, **kwargs):
            original(root, *values, **kwargs)
            with (root / drill.BLOB).open("ab") as file:
                file.write(b"x")

        def collision(work, target):
            target.mkdir(mode=0o700)
            publish(work, target)

        publish = backup._publish_once
        sync = backup.sync_directory
        self.addCleanup(os.umask, os.umask(0o077))

        def sync_failure(directory):
            if directory == dest.parent:
                raise OSError("synthetic post-rename sync failure")
            sync(directory)

        # No successful receipt, even if the final fsync fails after rename.
        for change, outcome in (
            (patch.object(backup, "check_contents", damaged), "absent"),
            (patch.object(backup.os, "fsync", side_effect=OSError("synthetic fsync failure")), "absent"),
            (patch.object(backup, "_publish_once", collision), "reserved"),
            (patch.object(backup, "sync_directory", sync_failure), "quarantined"),
        ):
            with (
                change,
                patch.object(backup.sys, "argv", ["vault", "restore-quarantine", *map(str, args)]),
                patch.object(backup.sys, "stdout", io.StringIO()) as stdout,
                patch.object(backup.sys, "stderr", io.StringIO()),
                self.assertRaises(SystemExit) as result,
            ):
                backup.main()
            self.assertEqual(result.exception.code, 1)
            self.assertFalse(stdout.getvalue())
            if outcome == "quarantined":
                self.assertEqual(backup.inventory(dest / "quarantined"), backup.inventory(self.root))
                continue
            if outcome == "reserved":
                self.assertEqual(list(dest.iterdir()), [])
                dest.rmdir()
            self.assertEqual(list(dest.parent.iterdir()), [])
        self.assertEqual(source.read_bytes(), before)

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
        args = self.recovery()
        source, dest = args[:2]
        drill.cli("verify", source, *args[2:], "--scratch", dest.parent, fail=True)
        drill.cli("restore-quarantine", *args, fail=True)
        self.assertFalse(list(dest.parent.iterdir()))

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
