"""Verify Telegram Mini App identity without the bot token."""

import base64
import json
import re
import time
from dataclasses import dataclass
from enum import Enum
from urllib.parse import parse_qsl


class TelegramEnvironment(Enum):
    PRODUCTION = "production"
    TEST = "test"


# https://core.telegram.org/bots/webapps#validating-data-for-third-party-use
_PUBLIC_KEYS = {
    TelegramEnvironment.PRODUCTION: bytes.fromhex("e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242d"),
    TelegramEnvironment.TEST: bytes.fromhex("40055058a4ee38156a06562e52eece92a771bcd8346a8c4615cb7376eddf72ec"),
}
_MAX_FIELDS = 32
_MAX_QUERY_BYTES = 16_384
TELEGRAM_IDENTITY_MAX_AGE = 300
_FUTURE_SKEW = 30
_INVALID_QUERY = re.compile(r"[\x00-\x20\x7f]|%(?![0-9a-fA-F]{2})")
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_AUTH_DATE = re.compile(r"[1-9][0-9]{0,11}")
_HASH = re.compile(r"[a-f0-9]{64}")
_SIGNATURE = re.compile(r"[0-9a-zA-Z_-]{86}(?:==)?")


class TelegramIdentityError(ValueError):
    """The provided identity could not be verified."""


@dataclass(frozen=True, slots=True)
class TelegramIdentity:
    bot_id: int
    owner_id: int
    auth_date: int
    environment: TelegramEnvironment


def _invalid() -> TelegramIdentityError:
    return TelegramIdentityError("Invalid Telegram Mini App identity")


def _telegram_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**52


def _query_fields(raw: str) -> dict[str, str]:
    if not isinstance(raw, str) or not 1 <= len(raw) <= _MAX_QUERY_BYTES or not raw.isascii():
        raise _invalid()
    if _INVALID_QUERY.search(raw):
        raise _invalid()
    pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=_MAX_FIELDS)
    fields: dict[str, str] = {}
    for key, value in pairs:
        if key in fields or not _FIELD_NAME.fullmatch(key) or not value or _CONTROL.search(value):
            raise _invalid()
        fields[key] = value
    return fields


def _decode_signature(value: str) -> bytes:
    if not _SIGNATURE.fullmatch(value):
        raise _invalid()
    unpadded = value.rstrip("=")
    signature = base64.b64decode(unpadded + "==", altchars=b"-_", validate=True)
    if len(signature) != 64 or base64.urlsafe_b64encode(signature).rstrip(b"=") != unpadded.encode("ascii"):
        raise _invalid()
    return signature


def _unique_json(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _invalid()
    return result


def _reject_json_constant(_: str) -> None:
    raise _invalid()


def _verify_signature(environment: TelegramEnvironment, message: bytes, signature: bytes) -> None:
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        # The protected Core includes this dependency. Other profiles must not fall back to HMAC.
        raise _invalid() from None
    try:
        Ed25519PublicKey.from_public_bytes(_PUBLIC_KEYS[environment]).verify(signature, message)
    except (InvalidSignature, UnsupportedAlgorithm):
        raise _invalid() from None


def verify_telegram_identity(
    raw: str,
    *,
    bot_id: int,
    environment: TelegramEnvironment = TelegramEnvironment.PRODUCTION,
    now: float | None = None,
) -> TelegramIdentity:
    """Verify raw initData for one configured bot and environment, not a session or consent."""
    timestamp = time.time() if now is None else now
    if not _telegram_id(bot_id) or not isinstance(environment, TelegramEnvironment):
        raise _invalid()
    if type(timestamp) not in (int, float) or not 0 < timestamp < 2**53:
        raise _invalid()

    try:
        fields = _query_fields(raw)
        signature = _decode_signature(fields.pop("signature"))
        # Telegram's signature excludes the legacy HMAC field. It supplies no identity proof here.
        legacy_hash = fields.pop("hash", None)
        if legacy_hash is not None and not _HASH.fullmatch(legacy_hash):
            raise _invalid()
        date_text = fields["auth_date"]
        user_text = fields["user"]
        if not _AUTH_DATE.fullmatch(date_text):
            raise _invalid()
        auth_date = int(date_text)
        if not -_FUTURE_SKEW <= timestamp - auth_date <= TELEGRAM_IDENTITY_MAX_AGE:
            raise _invalid()

        # Telegram signs the decoded field values, not newly serialized JSON.
        signed = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        message = f"{bot_id}:WebAppData\n{signed}".encode()
        _verify_signature(environment, message, signature)

        user = json.loads(user_text, object_pairs_hook=_unique_json, parse_constant=_reject_json_constant)
        if not isinstance(user, dict) or user.get("is_bot", False) is not False:
            raise _invalid()
        owner_id = user["id"]
        if not _telegram_id(owner_id):
            raise _invalid()
    except (ValueError, KeyError, RecursionError):
        raise _invalid() from None

    return TelegramIdentity(bot_id, owner_id, auth_date, environment)
