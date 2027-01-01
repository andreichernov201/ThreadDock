"""Common validation for one provider-owned MP4 in the verified run's store."""

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass

from core.instagram_apify import APIFY_BODY_LIMIT, APIFY_RESTRICTIONS, APIFY_VISIBILITY

STORE_ID = re.compile(r"[A-Za-z0-9]{17}", re.ASCII)
RECORD_ID = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)
RESTRICTED_FLAGS = (
    *APIFY_RESTRICTIONS,
    "privateAccount",
    "privateItem",
    "forFriend",
    "secret",
    "isProhibited",
    "takeDown",
    "is_live",
    "is_upcoming",
    "has_drm",
    "hasDrm",
    "drm",
    "is_drm",
    "digital_rights_management",
    "has_digital_rights_management",
    "digital_rights_management_text",
    "has_audio_mute_requirement",
    "audio_mute_reason",
)


class ProviderResponseError(ValueError):
    """Fixed diagnostic only; never expose actor data or URLs."""

    def __init__(self, code: str = "apify_invalid_response"):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ProviderVideoRecord:
    publication_id: str
    store_id: str
    record_key: str
    width: int | None
    height: int | None
    duration: float | None
    declared_size: int | None = None

    @property
    def record_url(self) -> str:
        # A worker receives a one-use grant, never this upstream URL or token.
        return f"https://api.apify.com/v2/key-value-stores/{self.store_id}/records/{self.record_key}"


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(_):
    raise ValueError


def single_row(payload: bytes) -> dict:
    if not isinstance(payload, bytes) or not 0 < len(payload) <= APIFY_BODY_LIMIT:
        raise ValueError
    rows = json.loads(payload, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(row := rows[0], dict):
        raise ValueError
    return row


def restricted(row: dict) -> bool:
    for key in RESTRICTED_FLAGS:
        value = row.get(key)
        if value is not None and value is not False and value != "":
            return True
    return any(row.get(key) is not None and row[key] is not True for key in APIFY_VISIBILITY)


def dimension(value) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 < value <= 16384:
        raise ValueError
    return value


def duration(value) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError
    return float(value)


def declared_size(value) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError
    return value


def unsigned_record_address(address: object) -> str:
    """Discard the optional documented public KVS signature, never use it.

    This string is still untrusted. Callers must compare the exact store/key
    against the independently authenticated run before constructing a GET.
    """
    if (
        not isinstance(address, str)
        or not address.isascii()
        or not 1 <= len(address) <= 1024
        or any(ord(char) < 33 or ord(char) == 127 for char in address)
        or "#" in address
        or "\\" in address
    ):
        raise ValueError
    base, separator, query = address.partition("?")
    if separator and not re.fullmatch(r"signature=[A-Za-z0-9_-]{1,512}={0,2}", query, flags=re.ASCII):
        raise ValueError
    return base


def checked_record(address, store_id: str, publication_id: str, *, prefix: str = r"[0-9a-f]{64}") -> str:
    """Match the documented video key and exact run store; never follow redirects.

    Only code-defined prefix patterns are accepted by callers, not provider or
    caller-supplied values. The hash prefix is opaque, not a content checksum.
    """
    if not (
        isinstance(address, str)
        and isinstance(store_id, str)
        and STORE_ID.fullmatch(store_id)
        and isinstance(publication_id, str)
        and RECORD_ID.fullmatch(publication_id)
    ):
        raise ValueError
    match = re.fullmatch(
        rf"https://api\.apify\.com/v2/key-value-stores/{store_id}/records/"
        rf"(video-{prefix}-{re.escape(publication_id)}\.mp4)",
        unsigned_record_address(address),
        flags=re.ASCII,
    )
    if not match:
        raise ValueError
    return match[1]


def parse_provider_record(
    payload: bytes,
    *,
    platform: str,
    publication_id: str,
    publication_match: Callable[[object], bool],
    store_id: str,
    media_types: tuple[str, ...] = ("video",),
) -> ProviderVideoRecord:
    """Validate TrueFetch/AgentX's documented shared result schema.

    The caller independently establishes permitted access and the exact
    publication before spending any provider budget. The provider row is
    additional evidence, not an authorization check or a media validator.
    """
    try:
        row = single_row(payload)
        if row.get("status") == "not_found":
            raise ProviderResponseError("apify_public_unverified")
        if (
            row.get("status") != "success"
            or row.get("platform") != platform
            or row.get("id") != publication_id
            or not publication_match(row.get("source_url"))
            or row.get("media_type") not in media_types
        ):
            raise ValueError
        if (
            restricted(row)
            or row.get("availability") != "public"
            or row.get("live_status") not in ("not_live", "was_live")
        ):
            raise ProviderResponseError("apify_public_unverified")
        age = row.get("age_limit")
        if age is not None and (type(age) not in (int, float) or age != 0):
            raise ProviderResponseError("apify_public_unverified")
        if row.get("file_ext") not in (None, "mp4"):
            raise ValueError
        key = checked_record(row.get("video"), store_id, publication_id)
        return ProviderVideoRecord(
            publication_id,
            store_id,
            key,
            dimension(row.get("width")),
            dimension(row.get("height")),
            duration(row.get("duration")),
            declared_size(row.get("file_size")),
        )
    except ProviderResponseError:
        raise
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise ProviderResponseError() from None
