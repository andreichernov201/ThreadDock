"""Small shared contract for the public Instagram route."""

import re
import struct
from pathlib import Path

# Older cores treat this reserved, non-hex value as a revoked cookie profile.
APIFY_PREFIX = "cookies-v1:apify-v1:"
APIFY_SOCKET = Path("/run/egress/apify.sock")
APIFY_BODY_LIMIT = 128 * 1024
APIFY_DAILY_MAX = 20
APIFY_ACTOR_SECONDS = 20
APIFY_REPLY = struct.Struct("!HII")  # HTTP status, cooldown seconds, JSON byte length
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

# Whole cents. Never exceed the verified monthly account cap.
LOCAL_CENTS = 500
LIMITS = struct.Struct("!QQH")


def validate_cycle(start: int, end: int, used: int, now: float) -> None:
    if not (
        all(type(n) is int for n in (start, end, used))
        and 0 < start <= now < end - APIFY_ACTOR_SECONDS - 10
        and end - start <= 32 * 86400
        and 0 <= used <= 500
    ):
        raise ValueError("Invalid billing observation")
