import hashlib
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from scripts import sign_maintenance_receipt as signer
from scripts.sign_maintenance_receipt import sign_receipt
from scripts.verify_maintenance_receipt import ReceiptPins, verify_maintenance_receipt
from storage.v2_schema import TABLES

SQL = {
    "archive_chats": "CREATE TABLE archive_chats(id INTEGER PRIMARY KEY,owner_id INTEGER);",
    "archive_messages": "CREATE TABLE archive_messages(id INTEGER PRIMARY KEY,chat_id INTEGER,owner_id INTEGER);",
    "archive_versions": "CREATE TABLE archive_versions(id INTEGER PRIMARY KEY,message_id INTEGER,owner_id INTEGER);",
    "archive_media": "CREATE TABLE archive_media(id TEXT PRIMARY KEY,owner_id INTEGER,message_id INTEGER,local_path TEXT,size INTEGER);",
    "archive_media_cache": "CREATE TABLE archive_media_cache(media_id TEXT,size INTEGER,pinned INTEGER);",
    "archive_search": "CREATE VIRTUAL TABLE archive_search USING fts5(owner_id UNINDEXED,message_id UNINDEXED,body);",
    "state": "CREATE TABLE state(key TEXT,value TEXT);",
    "deliveries": "CREATE TABLE deliveries(job_id INTEGER,piece INTEGER,message_ids TEXT);",
    "jobs": "CREATE TABLE jobs(id INTEGER PRIMARY KEY,status TEXT);",
}


@unittest.skipUnless(
    os.name == "posix" and all(shutil.which(x) for x in ("age", "age-keygen", "openssl")),
    "Local recovery fixtures need age, age-keygen and OpenSSL",
)
class SignTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "source"
        self.data.mkdir()
        self.identity = self.root / "age-key"
        self.command("age-keygen", "-o", str(self.identity))
        self.recipient = self.command("age-keygen", "-y", str(self.identity)).decode().strip()
        self.signer = self.root / "signer"
        self.command("openssl", "genpkey", "-algorithm", "ED25519", "-out", str(self.signer))
        self.signer.chmod(0o600)
        public = self.command("openssl", "pkey", "-in", str(self.signer), "-pubout", "-outform", "DER")
        self.operator_pin = hashlib.sha256(public).hexdigest()
        self.created = int(time.time()) - 1
        self.id = "d" * 32
        self.blob = self.data / "archive" / "blobs" / "1" / self.id
        self.blob.parent.mkdir(parents=True)
        self.blob.write_bytes(b"fixture")
        with closing(sqlite3.connect(self.data / "threaddock.sqlite3")) as db:
            db.executescript(
                "PRAGMA user_version=2;"
                + "".join(SQL.get(name, f'CREATE TABLE "{name}"(id INTEGER PRIMARY KEY);') for name in sorted(TABLES))
            )
            db.execute("INSERT INTO archive_chats VALUES(1,1)")
            db.execute("INSERT INTO archive_messages VALUES(1,1,1)")
            db.execute("INSERT INTO archive_versions VALUES(1,1,1)")
            db.execute("INSERT INTO archive_search(rowid,owner_id,message_id,body) VALUES(1,1,1,'fixture')")
            db.execute("INSERT INTO archive_media VALUES(?,1,1,?,7)", (self.id, f"blobs/1/{self.id}"))
            db.commit()
        self.snapshot = self.root / "snapshot.tar.age"
        self.destination = self.root / "receipt"

    def command(self, *args):
        return subprocess.run(
            args, cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15
        ).stdout

    def seal(self):
        tar = self.root / "source.tar"
        with tarfile.open(tar, "w") as archive:
            archive.add(self.data, arcname=".")
        self.command("age", "-r", self.recipient, "-o", str(self.snapshot), str(tar))
        self.snapshot.chmod(0o600)
        return hashlib.sha256(self.snapshot.read_bytes()).hexdigest()

    def sign(self, digest, **overrides):
        args = {
            "snapshot": self.snapshot,
            "identity": self.identity,
            "signer": self.signer,
            "work": self.root,
            "destination": self.destination,
            "commit": "a" * 40,
            "manifest_sha256": "b" * 64,
            "snapshot_sha256": digest,
            "maintenance_nonce": "c" * 64,
            "operator_key_sha256": self.operator_pin,
            "snapshot_created_at": self.created,
        }
        sign_receipt(**(args | overrides))

    def test_exact_restore_produces_receipt_the_host_verifies(self):
        for generation, variants in (
            ("a" * 64, ("audio.m4a", "gallery-004.jpeg")),
            ("b" * 64 + "-" + "c" * 16, ("video.mp4", "original-1000-photo.jpg", "motion-003-" + "d" * 16 + ".mp4")),
        ):
            cache = self.data / "cache" / generation
            cache.mkdir(parents=True)
            for leaf in variants:
                (cache / leaf).write_bytes(b"fixture disposable media")
        digest = self.seal()
        actual_verify = signer._verify_tree

        def verify(root, files):
            self.assertFalse(any((root / "cache").iterdir()))
            return actual_verify(root, files)

        with patch.object(signer, "_verify_tree", side_effect=verify) as verify_tree:
            self.sign(digest)
        verify_tree.assert_called_once()
        self.assertEqual(hashlib.sha256(self.snapshot.read_bytes()).hexdigest(), digest)
        self.assertIn(b"cache/", self.command("tar", "-tf", str(self.root / "source.tar")))
        raw = (self.destination / "receipt.json").read_bytes()
        expected = hashlib.sha256()
        for path in (self.blob, self.data / "threaddock.sqlite3"):
            expected.update(
                path.relative_to(self.data).as_posix().encode("ascii")
                + b"\0"
                + hashlib.sha256(path.read_bytes()).digest()
            )
        pins = ReceiptPins("a" * 40, "b" * 64, digest, "c" * 64, self.operator_pin, self.created, expected.hexdigest())
        self.assertEqual(
            verify_maintenance_receipt(
                raw,
                (self.destination / "receipt.sig").read_bytes(),
                (self.destination / "operator.der").read_bytes(),
                pins,
                now=int(time.time()),
            ),
            hashlib.sha256(raw).hexdigest(),
        )
        self.assertFalse(list(self.root.glob("threaddock-maintenance-receipt.*")))
        self.assertNotIn(b"fixture", raw)

    def test_unknown_download_cache_entry_does_not_sign(self):
        cache = self.data / "cache" / ("a" * 64 + "-" + "b" * 16)
        cache.mkdir(parents=True)
        (cache / "unknown.txt").write_bytes(b"unexpected fixture")
        with self.assertRaisesRegex(ValueError, "Unexpected legacy snapshot entry"):
            self.sign(self.seal())
        self.assertFalse(self.destination.exists())

    def test_link_masquerading_as_download_cache_does_not_sign(self):
        cache = self.data / "cache" / ("a" * 64 + "-" + "b" * 16)
        cache.mkdir(parents=True)
        (cache / "video.mp4").symlink_to(self.blob)
        with self.assertRaisesRegex(ValueError, "Unexpected legacy snapshot entry"):
            self.sign(self.seal())
        self.assertFalse(self.destination.exists())

    def test_missing_attachment_does_not_sign(self):
        self.blob.unlink()
        with self.assertRaises(ValueError):
            self.sign(self.seal())
        self.assertFalse(self.destination.exists())

    def test_wrong_hash_and_wrong_signing_pin_do_not_sign(self):
        digest = self.seal()
        with self.assertRaises(ValueError):
            self.sign("e" * 64)
        with self.assertRaises(ValueError):
            self.sign(digest, operator_key_sha256="e" * 64)
        self.assertFalse(self.destination.exists())

    def test_final_ciphertext_tamper_fails_even_if_digest_is_pinned(self):
        self.seal()
        tampered = bytearray(self.snapshot.read_bytes())
        tampered[-1] ^= 1
        self.snapshot.write_bytes(tampered)
        with self.assertRaises((ValueError, tarfile.TarError)):
            self.sign(hashlib.sha256(tampered).hexdigest())
        self.assertFalse(self.destination.exists())

    def test_unknown_legacy_schema_does_not_certify(self):
        with closing(sqlite3.connect(self.data / "threaddock.sqlite3")) as db:
            db.execute("CREATE TABLE unexpected(id)")
        with self.assertRaises(ValueError):
            self.sign(self.seal())
        self.assertFalse(self.destination.exists())
