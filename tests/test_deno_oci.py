import hashlib
import io
import json
import os
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ops.deno_oci import CONFIG, INDEX, LAYER, MANIFEST, extract_deno


@unittest.skipUnless(os.name == "posix", "Offline Linux Deno staging needs POSIX file descriptor guards")
class DenoOCITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "blobs/sha256").mkdir(parents=True)
        self.destination = self.root / "deno"

    def blob(self, content, media_type):
        payload = content if isinstance(content, bytes) else json.dumps(content).encode()
        digest = hashlib.sha256(payload).hexdigest()
        (self.root / "blobs/sha256" / digest).write_bytes(payload)
        return {"mediaType": media_type, "size": len(payload), "digest": "sha256:" + digest}

    def fixture(self, names=("deno",), *, kind=tarfile.REGTYPE, bad_size=False, arch="amd64"):
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as archive:
            for name in names:
                item = tarfile.TarInfo(name)
                item.type = kind
                if item.isfile():
                    item.size = len(b"synthetic executable")
                    archive.addfile(item, io.BytesIO(b"synthetic executable"))
                else:
                    item.linkname = "/outside"
                    archive.addfile(item)
        layer = self.blob(raw.getvalue(), LAYER)
        config = self.blob({"os": "linux", "architecture": arch}, CONFIG)
        if bad_size:
            layer["size"] += 1
        manifest = self.blob({"schemaVersion": 2, "mediaType": MANIFEST, "config": config, "layers": [layer]}, MANIFEST)
        index = self.blob(
            {
                "schemaVersion": 2,
                "mediaType": INDEX,
                "manifests": [{**manifest, "platform": {"os": "linux", "architecture": "amd64"}}],
            },
            INDEX,
        )
        return index["digest"], (manifest["digest"], config["digest"], layer["digest"])

    def test_exact_pinned_chain_without_network(self):
        digest, _ = self.fixture()
        # An exported layout's index.json is not authoritative.
        (self.root / "index.json").write_text("{}")
        with patch("socket.socket", side_effect=AssertionError("network used")):
            extract_deno(self.root, digest, self.destination)
        self.assertEqual(self.destination.read_bytes(), b"synthetic executable")
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o755)

    def test_each_digest_is_verified(self):
        for position in range(4):
            with self.subTest(position=position):
                digest, children = self.fixture()
                path = self.root / "blobs/sha256" / (digest, *children)[position][7:]
                with path.open("r+b") as blob:
                    first = blob.read(1)
                    blob.seek(0)
                    blob.write(bytes([first[0] ^ 1]))
                with self.assertRaises(ValueError):
                    extract_deno(self.root, digest, self.destination)
                self.assertFalse(self.destination.exists())

    def test_size_and_platform_mismatch(self):
        for options in ({"bad_size": True}, {"arch": "arm64"}):
            with self.subTest(options=options):
                digest, _ = self.fixture(**options)
                with self.assertRaises(ValueError):
                    extract_deno(self.root, digest, self.destination)
                self.assertFalse(self.destination.exists())

    def test_traversal_links_and_duplicate_members_rejected(self):
        for options in (
            {"names": ("../deno",)},
            {"names": ("/deno",)},
            {"kind": tarfile.SYMTYPE},
            {"kind": tarfile.LNKTYPE},
            {"names": ("deno", "deno")},
            {"names": ("deno", "other")},
        ):
            with self.subTest(options=options):
                digest, _ = self.fixture(**options)
                with self.assertRaises(ValueError):
                    extract_deno(self.root, digest, self.destination)
                self.assertFalse(self.destination.exists())

    def test_symlink_blob_is_rejected(self):
        digest, _ = self.fixture()
        index = self.root / "blobs/sha256" / digest[7:]
        moved = index.with_suffix(".copy")
        index.rename(moved)
        index.symlink_to(moved)
        with self.assertRaises(OSError):
            extract_deno(self.root, digest, self.destination)
        self.assertFalse(self.destination.exists())
