"""Small shared contract for the public Instagram route."""

import hashlib
import re
import struct
from pathlib import Path

# Older cores treat this reserved, non-hex value as a revoked cookie profile.
APIFY_PREFIX = "cookies-v1:apify-v1:"
APIFY_SOCKET = Path("/run/egress/apify.sock")
APIFY_BODY_LIMIT = 128 * 1024
APIFY_ACTOR_SECONDS = 20
FREE_CYCLE_CENTS = 500
RUN_CENTS = 1
APIFY_REPLY = struct.Struct("!HII")  # Status, cooldown seconds, JSON byte length
APIFY_STORY_UNAVAILABLE = 1001  # Verified negative Story INPUT_STATUS, not an upstream HTTP error.
APIFY_PUBLIC_POST = re.compile(r"https://www\.instagram\.com/(?P<kind>p|reel)/(?P<code>[A-Za-z0-9_-]{1,64})/")
APIFY_RESTRICTIONS = (
    "isPrivate",
    "is_private",
    "private",
    "ageRestricted",
    "age_restricted",
    "is_age_restricted",
    "requiresLogin",
    "requires_login",
    "isPaid",
    "is_paid",
    "isProtected",
    "is_protected",
    "isUnavailable",
    "is_unavailable",
    "error",
    "errorDescription",
)
APIFY_VISIBILITY = ("isEmbeddable", "is_embeddable", "isPublic", "is_public")

LIMITS = struct.Struct("!QQQ")
USAGE = struct.Struct("!QQ")  # Account-wide microdollars, observation time (UTC seconds).


def child_fingerprint(ids: tuple[str, ...]) -> str:
    """Encode only order and identity. The durable job does not need child shortcodes."""
    return hashlib.sha256("\0".join(ids).encode("ascii")).hexdigest() if ids else ""


def validate_cycle(start: int, end: int, remaining: int, now: float) -> None:
    if not (
        all(type(n) is int for n in (start, end, remaining))
        and 0 < start <= now < end - APIFY_ACTOR_SECONDS - 10
        and end - start <= 32 * 86400
        and 0 <= remaining < 2**64
    ):
        raise ValueError("Invalid billing observation")
