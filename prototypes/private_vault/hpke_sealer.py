"""One fixed RFC 9180 suite for the isolated private vault record rehearsal."""

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

from archive.private_vault import HPKE_INFO, HPKE_KEY_PREFIX, HPKE_MAGIC, MAX_RECORD_BYTES, hpke_public_bytes

KEY_PREFIX = HPKE_KEY_PREFIX
_SUITE = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)
_OVERHEAD = KEM.X25519.enc_length() + 16  # AES-GCM authentication tag.


class HpkeSealError(RuntimeError):
    pass


class HpkeSealer:
    def seal(self, public_key: str, plaintext: bytes, *, info: bytes = b"") -> bytes:
        if not isinstance(plaintext, bytes) or not 0 < len(plaintext) <= MAX_RECORD_BYTES:
            raise HpkeSealError("Invalid private vault HPKE input")
        if not isinstance(info, bytes) or not info.startswith(HPKE_INFO) or not len(HPKE_INFO) < len(info) <= 1024:
            raise HpkeSealError("Private vault HPKE context is required")
        try:
            sealed = _SUITE.encrypt(
                plaintext, X25519PublicKey.from_public_bytes(hpke_public_bytes(public_key)), info=info
            )
        except (ValueError, UnsupportedAlgorithm):
            raise HpkeSealError("Private vault HPKE sealing failed") from None
        if len(sealed) != len(plaintext) + _OVERHEAD:
            raise HpkeSealError("Invalid private vault HPKE output")
        return HPKE_MAGIC + sealed
