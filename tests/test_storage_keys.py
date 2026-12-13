import io
import os
import secrets
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from health import main
from storage.keys import FileKeyProvider


@unittest.skipUnless(sys.platform == "linux", "Linux file-backed keys")
class FileKeyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = root / "volume"
        self.data.mkdir()
        self.keys = root / "keys"
        self.keys.mkdir(mode=0o700)
        self.provider = FileKeyProvider(self.keys, self.data)
        self.key = secrets.token_bytes(32)
        self.path = self.keys / "database-v7.key"
        self.path.write_bytes(self.key)
        self.path.chmod(0o400)

    def test_explicit_version_only_no_key_material_in_representation(self):
        cipher = self.provider.database(7)
        self.assertTrue(cipher.key == self.key)
        self.assertNotIn(self.key.hex(), repr(cipher))
        self.assertNotIn(repr(self.key), repr(cipher))
        with self.assertRaises(FileNotFoundError):
            self.provider.database(8)
        for invalid in (0, -1, 2**32, True, "7"):
            with self.assertRaises(ValueError):
                self.provider.database(invalid)
        with patch("storage.keys.sys.platform", "other"), self.assertRaises(ValueError):
            self.provider.database(7)

    def test_only_exact_private_regular_file_under_private_directory(self):
        self.keys.chmod(0o755)
        with self.assertRaises(ValueError):
            self.provider.database(7)
        self.keys.chmod(0o700)
        self.path.chmod(0o640)
        with self.assertRaises(ValueError):
            self.provider.database(7)
        self.path.chmod(0o600)
        for data in (b"", self.key[:-1], self.key + b"\n", self.key.hex().encode()):
            self.path.write_bytes(data)
            with self.assertRaises(ValueError):
                self.provider.database(7)
        self.path.unlink()
        os.mkfifo(self.path, 0o600)
        with self.assertRaises(ValueError):
            self.provider.database(7)

    def test_no_aliases_or_overlapping_volume(self):
        alias = self.keys.parent / "alias"
        alias.symlink_to(self.keys.parent, target_is_directory=True)
        for directory in (Path("keys"), self.keys / ".." / "keys", alias / "keys", self.data):
            with self.assertRaises((ValueError, OSError)):
                FileKeyProvider(directory, self.data).database(7)
        with self.assertRaises(ValueError):
            FileKeyProvider(self.keys, self.keys.parent).database(7)
        other = self.keys / "other"
        other.hardlink_to(self.path)
        with self.assertRaises(ValueError):
            self.provider.database(7)
        self.path.unlink()
        self.path.symlink_to(other)
        with self.assertRaises(OSError):
            self.provider.database(7)

    def test_missing_native_driver_cannot_reach_the_plaintext_probe(self):
        argv = ["health.py", "--metrics", "--storage-mode", "sqlcipher", "--key-directory", str(self.keys)]
        for extra in ([], ["--key-version", "7"]):
            with (
                patch.object(sys, "argv", argv + extra),
                patch.dict(sys.modules, {"sqlcipher3": None}),
                patch("health.load_settings", return_value=SimpleNamespace(data_dir=self.data)),
                patch("health.inspect") as probe,
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(main(), 1)
                self.assertEqual(output.getvalue(), "threaddock_ready 0\n")
                probe.assert_not_called()
