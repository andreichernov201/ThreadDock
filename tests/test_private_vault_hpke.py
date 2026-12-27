import base64
import uuid
from dataclasses import replace
from unittest import TestCase

from archive.private_vault import VaultRecipient, key_fingerprint
from archive.private_vault_enrollment import ChallengeRef


class VaultHpkeTests(TestCase):
    def setUp(self):
        try:
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite
        except ImportError:
            self.skipTest("PyCA with HPKE is not installed")
        from prototypes.private_vault.hpke_sealer import HPKE_MAGIC, KEY_PREFIX, HpkeSealer, HpkeSealError

        self.private_key = X25519PrivateKey.generate()
        encoded = base64.urlsafe_b64encode(self.private_key.public_key().public_bytes_raw()).decode("ascii").rstrip("=")
        self.key = KEY_PREFIX + encoded
        self.recipient = VaultRecipient(17, uuid.uuid4().hex, 1, 1, self.key)
        self.ref = self.recipient.record_ref(uuid.uuid4().hex, 250)
        self.info = self.ref.seal_info(self.recipient.owner_id)
        self.cipher = HpkeSealer()
        self.error = HpkeSealError
        self.magic = HPKE_MAGIC
        self.suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)

    def test_seal_supplies_fresh_envelope_and_pyca_checks_context(self):
        from cryptography.exceptions import InvalidTag

        plaintext = b"synthetic private note"
        one = self.cipher.seal(self.key, plaintext, info=self.info)
        two = self.cipher.seal(self.key, plaintext, info=self.info)
        self.assertNotEqual(one, two)
        self.assertTrue(one.startswith(self.magic))
        self.assertNotIn(plaintext, one)
        sealed = one[len(self.magic) :]
        self.assertEqual(self.suite.decrypt(sealed, self.private_key, info=self.info), plaintext)
        wrong_expiry = replace(self.ref, expires_at=251).seal_info(self.recipient.owner_id)
        wrong_owner = self.ref.seal_info(18)
        proof = ChallengeRef(uuid.uuid4().hex, 17, self.ref.vault_id, "recover", 1, 1, 250).seal_info()
        for changed in (wrong_expiry, wrong_owner, proof):
            with self.assertRaises((InvalidTag, ValueError)):
                self.suite.decrypt(sealed, self.private_key, info=changed)

    def test_recipient_encoding_and_nonempty_context_are_mandatory(self):
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        noncanonical = self.key[:-1] + alphabet[alphabet.index(self.key[-1]) ^ 1]
        for candidate in ("age1pq1synthetic", noncanonical, self.key + "=", self.key + "\n"):
            with self.subTest(candidate=candidate[:15]), self.assertRaises(self.error):
                self.cipher.seal(candidate, b"fixture", info=self.info)
        with self.assertRaises(self.error):
            self.cipher.seal(self.key, b"fixture")
        with self.assertRaises(self.error):
            self.cipher.seal(self.key, b"", info=self.info)
        self.assertEqual(self.ref.recipient_fingerprint, key_fingerprint(self.key))
