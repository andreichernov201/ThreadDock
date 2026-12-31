"""One public Threads post from the fixed Hipersoft Apify Actor.

Schema: https://apify.com/hipersoft/threads-downloader
Pricing: https://apify.com/hipersoft/threads-downloader/pricing
"""

import re
from hashlib import sha256
from typing import Literal
from urllib.parse import SplitResult

from core.apify_provider_record import single_row
from core.apify_social import SocialDirect, SocialMediaItem, SocialResponseError, _https_parts, _require_public

THREADS_ACTOR_ID = "Iuv7xSdrL2YIgpwlH"
THREADS_ACTOR_SLUG = "hipersoft~threads-downloader"
# One result at Free pricing plus one start event at 512 MiB. Platform costs included.
THREADS_MAX_CHARGE_MICROUSD = 3_050
THREADS_ACTOR_MEMORY_MIB = 512

_POST_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
_POST_PATH = re.compile(r"/@([A-Za-z0-9._]{1,30})/post/([A-Za-z0-9_-]{1,64})/?", re.ASCII)
_CDN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:cdninstagram\.com|fbcdn\.net)", re.ASCII)
_MEDIA_PATH = re.compile(r"/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(mp4|jpe?g|png|webp)", re.ASCII)
_MAX_ATTACHMENTS = 100
_RESTRICTIONS = (
    "accessDenied",
    "access_denied",
    "ageGate",
    "age_gate",
    "hasDigitalRightsManagement",
    "has_digital_rights_management",
    "isGeoRestricted",
    "is_geo_restricted",
    "loginRequired",
    "login_required",
    "membersOnly",
    "members_only",
    "paywalled",
    "isPaywalled",
    "is_paywalled",
)


def canonical_threads(raw: object) -> str | None:
    parts = _https_parts(raw, 512)
    if parts is None or parts.hostname not in _POST_HOSTS:
        return None
    match = _POST_PATH.fullmatch(parts.path)
    if match is None:
        return None
    return f"https://www.threads.com/@{match[1].lower()}/post/{match[2]}"


def threads_publication_id(raw: object) -> str | None:
    canonical = canonical_threads(raw)
    return canonical.rsplit("/", 1)[-1] if canonical else None


def threads_actor_input(canonical: str) -> dict:
    if not isinstance(canonical, str) or canonical_threads(canonical) != canonical:
        raise SocialResponseError()
    return {"postUrls": [canonical], "maxItems": 1, "proxyConfiguration": {"useApifyProxy": False}}


def _cdn_media(raw: object) -> tuple[SplitResult, Literal["photo", "video"]] | None:
    parts = _https_parts(raw, 4096, query=True)
    if parts is None or not _CDN.fullmatch(parts.hostname or ""):
        return None
    match = _MEDIA_PATH.fullmatch(parts.path)
    if not match or any(segment in {".", ".."} for segment in parts.path.split("/")):
        return None
    return parts, "video" if match[1] == "mp4" else "photo"


def threads_media_kind(raw: object) -> Literal["photo", "video"] | None:
    """Check a Threads CDN URL again immediately before the worker fetches it."""
    media = _cdn_media(raw)
    return media[1] if media else None


def parse_threads_direct(payload: bytes, canonical: str) -> SocialDirect:
    """Return all signed, source-hosted URLs in slide order, or reject the row."""
    try:
        if not isinstance(canonical, str) or canonical_threads(canonical) != canonical:
            raise ValueError
        expected_id = threads_publication_id(canonical)
        row = single_row(payload)
        _require_public(row)
        if row.get("status") == "failed" or any(
            (value := row.get(key)) is not None and value is not False and value != "" for key in _RESTRICTIONS
        ):
            raise SocialResponseError("apify_public_unverified")
        if (
            expected_id is None
            or row.get("status") != "ready"
            or row.get("source") != "threads"
            or row.get("code") != expected_id
            or canonical_threads(row.get("inputUrl")) != canonical
            or canonical_threads(row.get("url")) != canonical
        ):
            raise ValueError
        media_type, count, urls = row.get("mediaType"), row.get("mediaCount"), row.get("directUrls")
        if (
            media_type not in ("image", "video", "carousel")
            or type(count) is not int
            or not 1 <= count <= _MAX_ATTACHMENTS
            or (media_type == "carousel") != (count > 1)
            or not isinstance(urls, list)
            or len(urls) != count
        ):
            raise ValueError
        items = []
        paths = set()
        for index, url in enumerate(urls, 1):
            media = _cdn_media(url)
            if not isinstance(url, str) or media is None:
                raise ValueError
            parts, kind = media
            # A different signature or a different Meta edge is not another slide.
            if parts.path in paths or (media_type != "carousel" and (media_type == "video") != (kind == "video")):
                raise ValueError
            paths.add(parts.path)
            slot_id = sha256(f"{expected_id}/{index}".encode("ascii")).hexdigest()
            items.append(SocialMediaItem(kind, url, slot_id, None, None))
        return SocialDirect(expected_id, tuple(items))
    except SocialResponseError:
        raise
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise SocialResponseError() from None
