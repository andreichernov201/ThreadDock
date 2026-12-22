"""One fixed RFC 9180 suite for the isolated private vault record rehearsal."""

import base64
import re

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

from archive.private_vault import HPKE_INFO, MAX_RECORD_BYTES

HPKE_MAGIC = b"TDHPKE\x01"
KEY_PREFIX = "hpke-x25519-v1:"
_KEY_RE = re.compile(re.escape(KEY_PREFIX) + r"([a-zA-Z0-9_-]{43})")
_SUITE = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)
_OVERHEAD = KEM.X25519.enc_length() + 16  # AES-GCM authentication tag.


class HpkeSealError(RuntimeError):
    pass


def _recipient(value: str) -> X25519PublicKey:
    match = _KEY_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise HpkeSealError("Invalid private vault HPKE recipient")
    encoded = match.group(1).encode("ascii")
    raw = base64.urlsafe_b64decode(encoded + b"=")
    if len(raw) != 32 or base64.urlsafe_b64encode(raw).rstrip(b"=") != encoded:
        raise HpkeSealError("Invalid private vault HPKE recipient")
    return X25519PublicKey.from_public_bytes(raw)


class HpkeSealer:
    def seal(self, public_key: str, plaintext: bytes, *, info: bytes = b"") -> bytes:
        if not isinstance(plaintext, bytes) or not 0 < len(plaintext) <= MAX_RECORD_BYTES:
            raise HpkeSealError("Invalid private vault HPKE input")
        if not isinstance(info, bytes) or not info.startswith(HPKE_INFO) or not len(HPKE_INFO) < len(info) <= 1024:
            raise HpkeSealError("Private vault HPKE context is required")
        try:
            sealed = _SUITE.encrypt(plaintext, _recipient(public_key), info=info)
        except (ValueError, UnsupportedAlgorithm):
            raise HpkeSealError("Private vault HPKE sealing failed") from None
        if len(sealed) != len(plaintext) + _OVERHEAD:
            raise HpkeSealError("Invalid private vault HPKE output")
        return HPKE_MAGIC + sealed
