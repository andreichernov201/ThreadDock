"""Typed Clockworks video response. No network, credentials or media handling."""

import re
from urllib.parse import urlsplit

from core.apify_provider_record import (
    STORE_ID,
    ProviderResponseError,
    ProviderVideoRecord,
    checked_record,
    dimension,
    duration,
    restricted,
    single_row,
)

TikTokResponseError = ProviderResponseError
TikTokVideoRecord = ProviderVideoRecord

# The anonymous first-party check must already have established an ordinary
# video, not a photo post at a /video/ URL. A provider response is not proof of
# public access or permission to save content.
_VIDEO = re.compile(r"/@([A-Za-z0-9_.]{1,64})/video/([0-9]{10,25})/?", re.ASCII)
_HOSTS = {"www.tiktok.com", "tiktok.com", "m.tiktok.com"}
_RESTRICTED_ERRORS = {"POST_NOT_FOUND_OR_PRIVATE", "POST_GEO_RESTRICTED", "POST_SENSITIVE"}


def tiktok_publication(raw: str) -> str | None:
    """Canonical full video URL; reject every selector and non-video route."""
    if not isinstance(raw, str) or not raw.isascii() or not 1 <= len(raw) <= 256:
        return None
    if any(ord(char) < 33 or ord(char) == 127 for char in raw) or "\\" in raw or "?" in raw or "#" in raw:
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme != "https" or parts.netloc not in _HOSTS or parts.query or parts.fragment:
            return None
        match = _VIDEO.fullmatch(parts.path)
        if match:
            return f"https://www.tiktok.com/@{match[1]}/video/{match[2]}"
    except ValueError:
        pass
    return None


def parse_tiktok_video(payload: bytes, canonical: str, *, store_id: str) -> TikTokVideoRecord:
    """Validate a single documented Clockworks MP4 result for this run/store.

    The output schema makes dimensions, duration, isSlideshow and id optional;
    the required clean webVideoUrl and store record key must agree with the
    independently verified source ID. A returned positive slideshow/restriction
    signal always rejects the record. Actual media is checked separately.
    """
    try:
        target = tiktok_publication(canonical)
        if target is None or not isinstance(store_id, str) or not STORE_ID.fullmatch(store_id):
            raise ValueError
        expected_id = target.rsplit("/", 1)[-1]
        row = single_row(payload)
        error = row.get("errorCode")
        if isinstance(error, str) and error in _RESTRICTED_ERRORS:
            raise TikTokResponseError("apify_public_unverified")
        if error is not None or restricted(row):
            raise ValueError
        owner = row.get("authorMeta")
        if owner is not None and (not isinstance(owner, dict) or restricted(owner)):
            raise ValueError
        slideshow = row.get("isSlideshow")
        if slideshow is not None and slideshow is not False:
            raise ValueError
        if row.get("slideshowImageLinks") not in (None, []) or row.get("originalVideoDetail") is not None:
            raise ValueError
        publication = tiktok_publication(row.get("webVideoUrl"))
        if publication is None or publication.rsplit("/", 1)[-1] != expected_id:
            raise ValueError
        if row.get("id") is not None and row["id"] != expected_id:
            raise ValueError
        if row.get("submittedVideoUrl") is not None:
            submitted = tiktok_publication(row["submittedVideoUrl"])
            if submitted is None or submitted.rsplit("/", 1)[-1] != expected_id:
                raise ValueError
        meta = row.get("videoMeta")
        if not isinstance(meta, dict) or restricted(meta):
            raise ValueError
        if meta.get("format") not in (None, "mp4"):
            raise ValueError
        key = checked_record(meta.get("downloadAddr"), store_id, expected_id, prefix=r"[A-Za-z0-9_-]{1,128}")
        return TikTokVideoRecord(
            expected_id,
            store_id,
            key,
            dimension(meta.get("width")),
            dimension(meta.get("height")),
            duration(meta.get("duration")),
        )
    except TikTokResponseError:
        raise
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise TikTokResponseError() from None
