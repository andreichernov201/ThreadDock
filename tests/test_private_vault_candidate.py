import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from archive.private_vault_candidate import LICENSES, MANIFEST, MODULE, CandidateAssets, _receipt


class CandidateAssetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.module = b"export const candidate = true;\n"
        self.licenses = b"Synthetic fixture\n"
        self.pin = self.write_candidate(self.module, self.licenses)

    def write_candidate(self, module, licenses):
        (self.directory / MODULE).write_bytes(module)
        (self.directory / LICENSES).write_bytes(licenses)
        data = json.dumps(
            {
                "format": "threaddock.private-vault.browser-candidate.v1",
                "files": {MODULE: _receipt(module), LICENSES: _receipt(licenses)},
            },
        ).encode()
        (self.directory / MANIFEST).write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def test_exact_pinned_receipt_and_source_bytes(self):
        candidate = CandidateAssets.load(self.directory, manifest_sha256=self.pin)
        self.assertEqual(candidate.module, self.module)
        self.assertEqual(candidate.licenses, self.licenses)
        self.assertEqual(candidate.integrity, _receipt(self.module)["integrity"])

    def test_wrong_digest_or_forged_receipt_refused(self):
        with self.assertRaisesRegex(ValueError, "pinned digest"):
            CandidateAssets.load(self.directory, manifest_sha256="0" * 64)
        self.write_candidate(self.module.replace(b"true", b"null"), self.licenses)
        with self.assertRaisesRegex(ValueError, "pinned digest"):
            CandidateAssets.load(self.directory, manifest_sha256=self.pin)

    def test_same_size_module_edit_and_missing_license_refused(self):
        module = self.directory / MODULE
        module.write_bytes(self.module.replace(b"true", b"null"))
        with self.assertRaisesRegex(ValueError, "do not match"):
            CandidateAssets.load(self.directory, manifest_sha256=self.pin)
        module.write_bytes(self.module)
        (self.directory / LICENSES).unlink()
        with self.assertRaises(FileNotFoundError):
            CandidateAssets.load(self.directory, manifest_sha256=self.pin)
