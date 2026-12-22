"""Encryption-only adapter for an official age CLI in the offline experiment."""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from archive.private_vault import MAX_ENVELOPE_BYTES, MAX_RECORD_BYTES

AGE_MAGIC = b"age-encryption.org/v1\n"
PQ_RECIPIENT = re.compile(r"age1pq1[023456789acdefghjklmnpqrstuvwxyz]{1952}")


class SealFailed(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AgeSealer:
    executable: Path

    def seal(self, public_key: str, plaintext: bytes) -> bytes:
        # A single native recipient only: no shell, path, plugin or fallback recipient.
        if not self.executable.is_absolute() or not PQ_RECIPIENT.fullmatch(public_key):
            raise SealFailed("Invalid private vault encryption configuration")
        if not isinstance(plaintext, bytes) or len(plaintext) > MAX_RECORD_BYTES:
            raise SealFailed("Invalid private vault encryption input")
        try:
            result = subprocess.run(
                [str(self.executable), "--encrypt", "--recipient", public_key],
                input=plaintext,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                env={},
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise SealFailed("Private record encryption unavailable") from None
        if (
            result.returncode
            or not result.stdout.startswith(AGE_MAGIC)
            or not len(AGE_MAGIC) < len(result.stdout) <= MAX_ENVELOPE_BYTES
        ):
            raise SealFailed("Private record encryption failed")
        return result.stdout
