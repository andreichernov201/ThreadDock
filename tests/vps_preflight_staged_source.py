import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts import preflight_staged_source as host
from scripts.release_images import PLANS, REGISTRY


@unittest.skipUnless(sys.platform == "linux", "Host extraction requires Linux atomic no-replace rename")
class PreflightTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.staging = self.root / "staged-protected"
        self.staging.mkdir(mode=0o700)
        (self.root / "releases").mkdir()
        mod = patch.object(host, "BASE", self.root)
        mod.start()
        self.addCleanup(mod.stop)

    def packet(self, source, sha):
        destination = self.staging / sha
        destination.mkdir(mode=0o700)
        manifest = {
            "schema": 1,
            "commit": sha,
            "profile": "isolated",
            "images": {role: f"{REGISTRY}{entry[3]}@sha256:" + "e" * 64 for role, entry in PLANS["isolated"].items()},
        }
        paths = {
            "source.tar.gz": source,
            "release-images.json": json.dumps(manifest).encode(),
            "release-images.sigstore.json": b"synthetic bundle, verified by mock upstream",
        }
        for name, value in paths.items():
            dest = destination / name
            dest.write_bytes(value)
            dest.chmod(0o400)
        destination.chmod(0o500)
        self.addCleanup(destination.chmod, 0o700)
        return host.PacketPins(sha, *(hashlib.sha256(value).hexdigest() for value in paths.values()))

    def source(self, sha, *, name="fixture", kind=tarfile.REGTYPE):
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": sha}) as tf:
            entry = tarfile.TarInfo(name)
            entry.type = kind
            if kind == tarfile.REGTYPE:
                entry.size = 3
                tf.addfile(entry, io.BytesIO(b"abc"))
            else:
                entry.linkname = "/outside"
                tf.addfile(entry)
        return content.getvalue()

    @unittest.skipUnless(shutil.which("git"), "Git archive fixture needs Git")
    def test_extracts_exact_git_checkout_and_refuses_overwrite(self):
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo)

        git("init", "-q")
        (repo / "subdirectory").mkdir()
        file = repo / "subdirectory" / "fixture"
        file.write_text("committed")
        file.chmod(0o755)
        git("add", "subdirectory/fixture")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        sha = git("rev-parse", "HEAD").decode().strip()
        pins = self.packet(git("archive", "--format=tar.gz", sha), sha)
        path = host.preflight(pins)
        self.assertEqual((path / "subdirectory" / "fixture").read_text(), "committed")
        self.assertEqual((path / "subdirectory" / "fixture").stat().st_mode & 0o777, 0o755)
        with self.assertRaises(FileExistsError):
            host.preflight(pins)

    def test_traversal_and_link_members_are_rejected(self):
        for index, (name, kind) in enumerate(
            (
                ("../escape", tarfile.REGTYPE),
                ("/absolute", tarfile.REGTYPE),
                ("symlink", tarfile.SYMTYPE),
                ("hardlink", tarfile.LNKTYPE),
                ("fifo", tarfile.FIFOTYPE),
            )
        ):
            sha = f"{index:040x}"
            with self.subTest(name=name):
                pins = self.packet(self.source(sha, name=name, kind=kind), sha)
                with self.assertRaises(ValueError):
                    host.preflight(pins)
                self.assertFalse((self.root / "releases" / sha).exists())

    def test_rejects_mismatched_pin_and_archive_commit(self):
        sha = "a" * 40
        pins = self.packet(self.source("b" * 40), sha)
        for pin in (pins, replace(pins, bundle_sha256="b" * 64)):
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                host.preflight(pin)

    def test_rejects_hardlinked_packet_file(self):
        sha = "a" * 40
        pins = self.packet(self.source(sha), sha)
        os.link(self.staging / sha / "source.tar.gz", self.root / "hardlink")
        with self.assertRaises(ValueError):
            host.preflight(pins)

    def test_atomic_publish_will_not_replace_empty_directory(self):
        src, dst = (self.root / name for name in ("src", "dst"))
        src.mkdir()
        dst.mkdir()
        with self.assertRaises(FileExistsError):
            host._publish(src, dst)
        self.assertTrue(src.exists())

    def test_forward_evidence_cannot_be_supplied_by_source_archive(self):
        sha = "d" * 40
        forged = self.packet(self.source(sha, name="release-refresh-from.json"), sha)
        with self.assertRaises(ValueError):
            host.preflight(forged)
        self.assertFalse((self.root / "releases" / sha).exists())
