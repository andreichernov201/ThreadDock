"""One active, public Instagram Story through the fixed SilentFlow Actor.

Contract: https://apify.com/silentflow/instagram-story-scraper
"""

import re
from datetime import datetime
from time import time
from urllib.parse import urlsplit

from core.apify_provider_record import single_row
from core.apify_social import SocialDirect, SocialMediaItem, SocialResponseError, _https_parts, _require_public
from core.instagram_links import HOST, story_target

STORY_ACTOR_ID = "JKVy5Y2JdZp3cJx9V"
STORY_ACTOR_SLUG = "silentflow~instagram-story-scraper"
STORY_ACTOR_BUILD = "1.0.11"
STORY_MAX_CHARGE_MICROUSD = 10_000
STORY_ACTOR_MEMORY_MIB = 256
CDN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:cdninstagram\.com|fbcdn\.net)", re.ASCII)


def canonical_story(raw: object) -> str | None:
    parts = _https_parts(raw, 512)
    if parts is None or parts.hostname != HOST:
        return None
    story = story_target(parts.path)
    if story is None or story.highlight_id or not story.media_id:
        return None
    return f"https://{HOST}{story.path}"


def story_publication_id(canonical: str) -> str:
    story = story_target(urlsplit(canonical).path)
    return story.media_id if story and not story.highlight_id else ""


def story_actor_input(canonical: str) -> dict:
    if canonical_story(canonical) != canonical:
        raise SocialResponseError()
    return {
        "startUrls": [{"url": canonical}],
        "usernames": [],
        "highlightIds": [],
        "contentType": "stories",
        "maxItems": 1,
        "downloadMedia": False,
        "debugMode": False,
    }


def story_media_url(raw: object) -> bool:
    parts = _https_parts(raw, 8192, query=True)
    return bool(
        parts and CDN.fullmatch(parts.hostname or "") and all(part not in {".", ".."} for part in parts.path.split("/"))
    )


def _utc(value: object) -> float:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value
    ):
        raise ValueError
    return datetime.fromisoformat(value).timestamp()


class StoryUnavailable(SocialResponseError):
    """The exact public-only lookup explicitly refused the Story."""


def _require_story_public(row):
    try:
        _require_public(row)
    except SocialResponseError as error:
        if error.code == "apify_public_unverified":
            raise StoryUnavailable("apify_story_unavailable") from None
        raise
    positives = (
        "closeFriends",
        "isCloseFriends",
        "is_close_friends",
        "isExpired",
        "expired",
        "accessDenied",
        "access_denied",
        "loginRequired",
        "isPaywalled",
        "isProtected",
        "is_protected",
        "protected",
        "paywalled",
        "is_paywalled",
    )
    negatives = ("viewer_can_see", "viewerCanSee", "isAccessible")
    if any(row.get(flag) is True for flag in positives) or any(row.get(flag) is False for flag in negatives):
        raise StoryUnavailable("apify_story_unavailable")
    if any(row.get(flag) not in (None, False, "") for flag in positives):
        raise ValueError


def parse_story_direct(payload: bytes, canonical: str, *, now=None) -> SocialDirect:
    now = time() if now is None else now
    try:
        if canonical_story(canonical) != canonical:
            raise ValueError
        target = story_target(urlsplit(canonical).path)
        row = single_row(payload)
        owner_id = row.get("userId")
        if (
            row.get("type") != "story"
            or canonical_story(row.get("url")) != canonical
            or not isinstance(row.get("input"), str)
            or not isinstance(row.get("username"), str)
            or row["username"].lower() != target.owner
            or not isinstance(owner_id, str)
            or not re.fullmatch(r"[1-9][0-9]{0,24}", owner_id)
            or row.get("id") != target.media_id + "_" + owner_id
            or row.get("highlightId") is not None
            or row.get("downloadUrl") is not None
        ):
            raise ValueError
        _require_story_public(row)
        posted, expires, scraped = (_utc(row.get(key)) for key in ("takenAt", "expiringAt", "scrapedAt"))
        if not (posted <= scraped <= now + 120 and now - scraped <= 600 and now < expires <= posted + 24 * 3600 + 300):
            raise ValueError
        if row.get("mediaType") == "video":
            kind, url = "video", row.get("videoUrl")
        elif row.get("mediaType") == "image" and row.get("videoUrl") is None:
            kind, url = "photo", row.get("imageUrl")
        else:
            raise ValueError
        if not story_media_url(url):
            raise ValueError
        return SocialDirect(target.media_id, (SocialMediaItem(kind, url, target.media_id, None, None),))
    except StoryUnavailable:
        raise
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise SocialResponseError() from None


def verify_story_status(payload: bytes, canonical: str) -> None:
    # INPUT_STATUS is fetched from the same authenticated run as the dataset.
    # Require the exact positive input record, not another account or a partial result.
    try:
        row = single_row(payload)
        target = story_target(urlsplit(canonical).path)
        if canonical_story(canonical) != canonical or row.get("input") != canonical:
            raise ValueError
        if row.get("status") in {"private", "expired", "not_found", "no_content"}:
            raise StoryUnavailable("apify_story_unavailable")
        if (
            row.get("type") != "story"
            or not isinstance(row.get("username"), str)
            or row["username"].lower() != target.owner
            or row.get("status") != "ok"
            or type(row.get("itemsSaved")) is not int
            or row["itemsSaved"] != 1
        ):
            raise ValueError
        _require_story_public(row)
    except StoryUnavailable:
        raise
    except (ValueError, TypeError, KeyError, RecursionError):
        raise SocialResponseError("apify_public_unverified") from None
