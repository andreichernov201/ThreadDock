"""Fixed Apify contracts for one verified X, Pinterest or VK publication.

Provider schemas (not evidence of access or media completeness on their own):
https://apify.com/maximedupre/twitter-media-scraper
https://apify.com/silentflow/pinterest-scraper-ppr
https://apify.com/hexagone-data/vk-video-scraper
"""

import json
import math
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal
from urllib.parse import SplitResult, urlsplit

from core.apify_provider_record import unsigned_record_address
from core.instagram_apify import APIFY_BODY_LIMIT, APIFY_RESTRICTIONS, APIFY_VISIBILITY


@dataclass(frozen=True)
class SocialActor:
    actor_id: str
    actor_slug: str
    max_charge_microusd: int
    mode: Literal["direct", "kvs"]


SOCIAL_ACTORS = MappingProxyType(
    {
        "x": SocialActor("dvr57lWLZ9YlFVct4", "maximedupre~twitter-media-scraper", 10_000, "direct"),
        "pinterest": SocialActor("EwIy6hmAIkV86xJUC", "silentflow~pinterest-scraper-ppr", 10_000, "direct"),
        "vk": SocialActor("VGN747JjrqIIs55qv", "hexagone-data~vk-video-scraper", 25_000, "kvs"),
    }
)

_HOSTS = {
    "x": {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"},
    "pinterest": {"pinterest.com", "www.pinterest.com", "pinterest.ru", "www.pinterest.ru"},
    "vk": {"vk.com", "www.vk.com", "m.vk.com", "vkvideo.ru", "www.vkvideo.ru", "m.vkvideo.ru"},
}
_X_PATH = re.compile(r"/([A-Za-z0-9_]{1,15})/status/([1-9][0-9]{0,24})/?", re.ASCII)
_PIN_PATH = re.compile(r"/pin/(?:[A-Za-z0-9_-]+--)?([1-9][0-9]{0,24})/?", re.ASCII)
_VK_PATH = re.compile(r"/(video|clip)(-?[1-9][0-9]{0,19}_[1-9][0-9]{0,19})/?", re.ASCII)
_ID = re.compile(r"[1-9][0-9]{0,24}", re.ASCII)
_STORE_ID = re.compile(r"[A-Za-z0-9]{17}", re.ASCII)
_RECORD_KEY = re.compile(r"[A-Za-z0-9_-]{1,180}\.mp4", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
# VK Actor's documented file ceiling is 100 MB (the worker's local limit also applies).
_VK_MAX_BYTES = 100 * 1024 * 1024
# Exact source-hosted MP4 and photo paths, not arbitrary URLs on an allowed host.
_X_PHOTO = re.compile(r"/media/[A-Za-z0-9_-]+(?:\.(?:jpg|jpeg|png|webp))?", re.ASCII)
_X_VIDEO = re.compile(
    r"/(?:amplify_video|ext_tw_video)/([1-9][0-9]{0,24})/vid/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.mp4",
    re.ASCII,
)
_X_GIF = re.compile(r"/tweet_video/[A-Za-z0-9_-]+\.mp4", re.ASCII)
_PIN_VIDEO = re.compile(r"/videos/(?:[A-Za-z0-9_-]+/)+[A-Za-z0-9_-]+\.mp4", re.ASCII)
_PIN_IMAGE = re.compile(
    r"/(?:originals|[1-9][0-9]{1,3}x)/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{12,64}\.(?:jpg|jpeg|png|webp|gif)",
    re.ASCII,
)
_RESTRICTED_FLAGS = (
    *APIFY_RESTRICTIONS,
    "protected",
    "privateAccount",
    "private_account",
    "privateItem",
    "requiresAuth",
    "requires_auth",
    "isDRM",
    "is_drm",
    "hasDRM",
    "hasDrm",
    "has_drm",
    "drm",
    "digital_rights_management",
    "isLive",
    "is_live",
    "isUpcoming",
    "is_upcoming",
    "isAgeRestricted",
    "isUnavailable",
    "is_deleted",
    "isDeleted",
    "isBlocked",
    "is_blocked",
    "geoRestricted",
    "geo_restricted",
    "restriction",
)
# Provider fields referring to the publication's source account, not arbitrary
# nested recommendations, captions, links or unrelated public profiles.
_ACCOUNT_FIELDS = ("author", "authorMeta", "pinner", "owner", "account", "profile", "nativeCreator")
_PUBLIC_STATE_FIELDS = ("availability", "visibility", "privacy")
_LIVE_STATE_FIELDS = ("liveStatus", "live_status")
_NON_PUBLIC_STATES = {
    "private",
    "protected",
    "unavailable",
    "deleted",
    "restricted",
    "needs_auth",
    "blocked",
    "login_required",
}


class SocialResponseError(ValueError):
    """Fixed diagnostic only; never output actor rows or signed media URLs."""

    def __init__(self, code: str = "apify_invalid_response"):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SocialMediaItem:
    kind: Literal["photo", "video"]
    url: str
    media_id: str
    width: int | None
    height: int | None


@dataclass(frozen=True)
class SocialDirect:
    publication_id: str
    items: tuple[SocialMediaItem, ...]


@dataclass(frozen=True)
class VKRecord:
    publication_id: str
    store_id: str
    record_key: str
    width: int | None
    height: int | None
    duration: float | None
    size_bytes: int
    sha256: str


def _https_parts(raw: object, limit: int, *, query: bool = False) -> SplitResult | None:
    if not isinstance(raw, str) or not raw.isascii() or not 1 <= len(raw) <= limit:
        return None
    if any(ord(char) < 33 or ord(char) == 127 for char in raw) or "\\" in raw or "#" in raw:
        return None
    if not query and "?" in raw:
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme != "https" or parts.username is not None or parts.password is not None:
            return None
        if parts.netloc != parts.hostname or parts.fragment or (not query and parts.query):
            return None
        return parts
    except ValueError:
        return None


def canonical_social(provider: str, raw: object) -> str | None:
    """Only a single ordinary publication; upstream must resolve short links and selectors."""
    parts = _https_parts(raw, 512)
    if parts is None or parts.hostname not in _HOSTS.get(provider, ()):
        return None
    if provider == "x" and (match := _X_PATH.fullmatch(parts.path)):
        return f"https://x.com/{match[1].lower()}/status/{match[2]}"
    if provider == "pinterest" and (match := _PIN_PATH.fullmatch(parts.path)):
        return f"https://www.pinterest.com/pin/{match[1]}/"
    if provider == "vk" and (match := _VK_PATH.fullmatch(parts.path)):
        return f"https://vkvideo.ru/{match[1]}{match[2]}"
    return None


def social_publication_id(provider: str, canonical: object) -> str | None:
    normalized = canonical_social(provider, canonical)
    if normalized is None:
        return None
    path = urlsplit(normalized).path
    if provider == "vk":
        match = _VK_PATH.fullmatch(path)
        return match[2] if match else None
    return path.strip("/").rsplit("/", 1)[-1]


def social_actor_input(provider: str, canonical: str) -> dict:
    target = canonical_social(provider, canonical)
    if target is None:
        raise SocialResponseError()
    if provider == "x":
        return {
            "target": "tweets",
            "tweetTargets": [target],
            "replyScope": "none",
            "mediaTypes": ["image", "video", "gif"],
            "maxItems": 4,
        }
    if provider == "pinterest":
        return {
            "startUrls": [target],
            "maxItems": 1,
            "includeDetails": True,
            "includeComments": False,
            "includeRelatedPins": False,
        }
    return {
        "videoUrls": [social_publication_id(provider, target)],
        "maxItemsPerInput": 1,
        "maxItems": 1,
        "saveVideoFiles": True,
        "savedFileQuality": "1080",
        "maxSavedFiles": 1,
        "monitorMode": "off",
        "proxyConfiguration": {"useApifyProxy": False},
    }


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(_):
    raise ValueError


def _rows(payload: bytes, limit: int) -> list[dict]:
    if not isinstance(payload, bytes) or not 0 < len(payload) <= APIFY_BODY_LIMIT:
        raise ValueError
    rows = json.loads(payload, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
    if not isinstance(rows, list) or not 1 <= len(rows) <= limit or any(not isinstance(row, dict) for row in rows):
        raise ValueError
    return rows


def _restricted(row: dict, *, still_image: bool = False) -> bool:
    if any((value := row.get(key)) is not None and value is not False and value != "" for key in _RESTRICTED_FLAGS):
        return True
    if any(row.get(key) is not None and row[key] is not True for key in (*APIFY_VISIBILITY, "canPlay", "can_play")):
        return True
    # "isPlayable" describes a video rendition, not access to a still Pin.
    if not still_image and row.get("isPlayable") is not None and row["isPlayable"] is not True:
        return True
    if any(key in row and row[key] != "public" for key in _PUBLIC_STATE_FIELDS):
        return True
    if any(row.get(key) not in (None, "not_live", "was_live") for key in _LIVE_STATE_FIELDS):
        return True
    for key in ("ageLimit", "age_limit"):
        value = row.get(key)
        if value is not None and (type(value) not in (int, float) or value != 0):
            return True
    status = row.get("status")
    return isinstance(status, str) and status.lower() in _NON_PUBLIC_STATES


def _require_public(row: dict, *, still_image: bool = False) -> None:
    # X may report protection on the author, VK in its author record and
    # Pinterest on the pinner/board owner. A positive row cannot override
    # an explicit negative availability or access-control signal there.
    candidates = []
    for key in _ACCOUNT_FIELDS:
        account = row.get(key)
        if isinstance(account, dict):
            candidates.append(account)
    board = row.get("board")
    if isinstance(board, dict):
        candidates.append(board)
        if isinstance(board.get("owner"), dict):
            candidates.append(board["owner"])
    if _restricted(row, still_image=still_image) or any(_restricted(candidate) for candidate in candidates):
        raise SocialResponseError("apify_public_unverified")


def _dimension(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 < value <= 16384:
        raise ValueError
    return value


def _duration(value: object) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError
    return float(value)


def _exact_publication(provider: str, raw: object, expected_id: str) -> bool:
    return social_publication_id(provider, raw) == expected_id


def _x_mp4(raw: object, media_id: str, *, gif: bool) -> bool:
    parts = _https_parts(raw, 4096, query=True)
    if parts is None or parts.hostname != "video.twimg.com":
        return False
    if match := _X_VIDEO.fullmatch(parts.path):
        return match[1] == media_id
    return gif and bool(_X_GIF.fullmatch(parts.path))


def _x_video(row: dict, media_id: str, *, gif: bool) -> str:
    candidates = []
    url = row.get("mediaUrl")
    if row.get("contentType") in (None, "video/mp4") and _x_mp4(url, media_id, gif=gif):
        candidates.append((0, url))
    variants = row.get("videoVariants")
    if variants is not None:
        if not isinstance(variants, list) or len(variants) > 24 or any(not isinstance(v, dict) for v in variants):
            raise ValueError
        for variant in variants:
            if variant.get("contentType") != "video/mp4":
                continue
            bitrate = variant.get("bitrate")
            if bitrate is None:
                bitrate = 0
            if type(bitrate) is not int or not 0 <= bitrate <= 100_000_000:
                raise ValueError
            url = variant.get("url")
            if _x_mp4(url, media_id, gif=gif):
                candidates.append((bitrate, url))
    if not candidates:
        raise ValueError
    # Highest source-hosted, same-media, progressive rendition. No HLS fetch.
    return max(candidates, key=lambda item: item[0])[1]


def _parse_x(rows: list[dict], expected_id: str) -> SocialDirect:
    ordered = {}
    seen_ids = set()
    seen_urls = set()
    for row in rows:
        _require_public(row)
        if row.get("tweetId") != expected_id or not _exact_publication("x", row.get("tweetUrl"), expected_id):
            raise ValueError
        if row.get("targetType") != "tweet" or not _exact_publication("x", row.get("target"), expected_id):
            raise ValueError
        index, count, media_id = row.get("mediaIndex"), row.get("attachmentCount"), row.get("mediaId")
        if (
            type(index) is not int
            or type(count) is not int
            or count != len(rows)
            or not 1 <= index <= count
            or index in ordered
            or not isinstance(media_id, str)
            or not _ID.fullmatch(media_id)
            or media_id in seen_ids
        ):
            raise ValueError
        media_type = row.get("mediaType")
        width, height = _dimension(row.get("width")), _dimension(row.get("height"))
        if media_type == "image":
            kind = "photo"
            url = row.get("mediaUrl")
            parts = _https_parts(url, 4096, query=True)
            if (
                parts is None
                or parts.hostname != "pbs.twimg.com"
                or not _X_PHOTO.fullmatch(parts.path)
                or row.get("contentType") not in (None, "image/jpeg", "image/png", "image/webp")
            ):
                raise ValueError
        elif media_type in ("video", "gif"):
            kind = "video"
            url = _x_video(row, media_id, gif=media_type == "gif")
            # Dimensions on the row may describe a different selected variant.
            width = height = None
        else:
            raise ValueError
        if url in seen_urls:
            raise ValueError
        seen_ids.add(media_id)
        seen_urls.add(url)
        ordered[index] = SocialMediaItem(kind, url, media_id, width, height)
    return SocialDirect(expected_id, tuple(ordered[index] for index in range(1, len(rows) + 1)))


def pinterest_image_url(raw: object) -> bool:
    """Only direct image variants on the Pinterest media CDN."""
    parts = _https_parts(raw, 4096)
    return bool(parts and parts.hostname == "i.pinimg.com" and _PIN_IMAGE.fullmatch(parts.path))


def _unmarked_single_pin(row: dict, expected_id: str) -> bool:
    # The Actor omits both carousel flags on some detailed still Pins. Their
    # absence alone is not evidence that the publication has only one image.
    if (
        "isStoryPin" in row
        or "isCarousel" in row
        or row.get("isVideo") is not False
        or row.get("source") != "pin_detail"
        or row.get("detailsFetched") is not True
        or row.get("sourceUrls") != [f"https://www.pinterest.com/pin/{expected_id}/"]
        or _dimension(row.get("width")) is None
        or _dimension(row.get("height")) is None
    ):
        return False
    duration = row.get("videoDuration")
    if duration is not None and (type(duration) not in (int, float) or duration != 0):
        return False
    for key in ("slides", "carouselData", "carouselItems", "storyData", "pages", "mediaItems", "videos", "videoUrls"):
        if row.get(key) not in (None, {}, []):
            return False
    for key in ("mediaCount", "itemCount", "slideCount", "pageCount"):
        count = row.get(key)
        if count is not None and (type(count) is not int or count not in (0, 1)):
            return False
    images = row.get("imageUrls")
    if not isinstance(images, dict):
        return False
    original = images.get("original")
    if not pinterest_image_url(original) or row.get("imageUrl") != original:
        return False
    path = urlsplit(original).path
    if not path.startswith("/originals/") or path.endswith(".gif"):
        return False
    # Every rendition must identify the same original, not another carousel item.
    for key, image in images.items():
        if (
            not re.fullmatch(r"(?:original|thumbnail|[1-9][0-9]{1,3}x)", key)
            or not pinterest_image_url(image)
            or urlsplit(image).path.split("/", 2)[2] != path.split("/", 2)[2]
        ):
            return False
    return True


def _parse_pin(row: dict, expected_id: str) -> SocialDirect:
    is_video = row.get("isVideo")
    _require_public(row, still_image=is_video is False)
    if (
        row.get("type") != "pin"
        or row.get("id") != expected_id
        or not _exact_publication("pinterest", row.get("url"), expected_id)
    ):
        raise ValueError
    if type(is_video) is not bool:
        raise ValueError
    if row.get("isStoryPin") is not False or row.get("isCarousel") is not False:
        if not _unmarked_single_pin(row, expected_id):
            raise ValueError
    if row.get("storyPinData") not in (None, {}, []):
        raise ValueError
    if row.get("carouselCount") is not None and (
        type(row["carouselCount"]) is not int or row["carouselCount"] not in (0, 1)
    ):
        raise ValueError
    if row.get("canonicalUrl") and not _exact_publication("pinterest", row["canonicalUrl"], expected_id):
        raise ValueError
    url = row.get("videoUrl")
    if not is_video:
        playable = row.get("isPlayable")
        if url not in (None, "") or (playable is not None and playable is not False):
            raise ValueError
        images = row.get("imageUrls")
        if images is not None and not isinstance(images, dict):
            raise ValueError
        original = (images or {}).get("original")
        for image in (original, row.get("imageUrl")):
            if pinterest_image_url(image):
                return SocialDirect(expected_id, (SocialMediaItem("photo", image, expected_id, None, None),))
        raise ValueError
    if row.get("isPlayable") is not True:
        raise ValueError
    parts = _https_parts(url, 4096, query=True)
    if (
        parts is None
        or parts.hostname not in ("v1.pinimg.com", "v.pinimg.com", "i.pinimg.com")
        or not _PIN_VIDEO.fullmatch(parts.path)
    ):
        raise ValueError
    _duration(row.get("videoDuration"))
    # The Actor documents width/height as image dimensions; never label them
    # as video dimensions. The local probe checks actual downloaded media.
    return SocialDirect(expected_id, (SocialMediaItem("video", url, expected_id, None, None),))


def parse_social_direct(payload: bytes, provider: str, canonical: str) -> SocialDirect:
    try:
        expected_id = social_publication_id(provider, canonical)
        if expected_id is None:
            raise ValueError
        if provider == "x":
            return _parse_x(_rows(payload, 4), expected_id)
        if provider == "pinterest":
            return _parse_pin(_rows(payload, 1)[0], expected_id)
        raise ValueError
    except SocialResponseError:
        raise
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise SocialResponseError() from None


def _vk_share_matches_or_opaque(value: object, expected_id: str) -> bool:
    # The Actor documents shareUrl as an optional short alias. It is not
    # needed to verify the post: row.url and videoId already do that. Never
    # resolve, log or forward a short alias. Reject contradictory full IDs.
    if value is None:
        return True
    if (identity := social_publication_id("vk", value)) is not None:
        return identity == expected_id
    parts = _https_parts(value, 512)
    if parts is None:
        return False
    if parts.hostname in {"vk.cc", "www.vk.cc"}:
        return bool(re.fullmatch(r"/[A-Za-z0-9_-]{1,128}/?", parts.path))
    return parts.hostname in _HOSTS["vk"] and bool(re.fullmatch(r"/(?:share|s)/[A-Za-z0-9_-]{1,128}/?", parts.path))


def parse_vk_record(payload: bytes, canonical: str, *, store_id: str) -> VKRecord:
    """Only the exact successful recorded VK file in its own run's store."""
    try:
        expected_id = social_publication_id("vk", canonical)
        if expected_id is None or not isinstance(store_id, str) or not _STORE_ID.fullmatch(store_id):
            raise ValueError
        row = _rows(payload, 1)[0]
        _require_public(row)
        owner_id = row.get("ownerId")
        if row.get("videoId") != expected_id or type(owner_id) is not int or str(owner_id) != expected_id.split("_")[0]:
            raise ValueError
        if not _exact_publication("vk", row.get("url"), expected_id):
            raise ValueError
        if not _vk_share_matches_or_opaque(row.get("shareUrl"), expected_id):
            raise ValueError
        if row.get("canPlay") is not True or row.get("restriction") is not None:
            raise SocialResponseError("apify_public_unverified")
        if row.get("type") not in ("video", "clip") or row.get("liveStatus") is not None or row.get("externalUrl"):
            raise ValueError
        saved = row.get("savedFile")
        if row.get("savedFileStatus") != "saved" or not isinstance(saved, dict):
            raise ValueError
        key, size, digest = saved.get("key"), saved.get("sizeBytes"), saved.get("sha256")
        if not isinstance(key, str) or not _RECORD_KEY.fullmatch(key):
            raise ValueError
        # No trust in an arbitrary returned URL; require that it identifies
        # exactly the key of the default store from the authenticated run.
        expected_url = f"https://api.apify.com/v2/key-value-stores/{store_id}/records/{key}"
        if unsigned_record_address(saved.get("url")) != expected_url:
            raise ValueError
        if (
            type(size) is not int
            or not 0 < size <= _VK_MAX_BYTES
            or not isinstance(digest, str)
            or not _SHA256.fullmatch(digest)
        ):
            raise ValueError
        quality = saved.get("quality")
        if type(quality) not in (int, str) or str(quality) not in ("144", "240", "360", "480", "720", "1080"):
            raise ValueError
        _dimension(row.get("width"))
        _dimension(row.get("height"))
        # Row dimensions describe the source, not necessarily the rendition
        # selected under the Actor's 100 MB cap. Probe file after SHA check.
        return VKRecord(expected_id, store_id, key, None, None, _duration(row.get("duration")), size, digest)
    except SocialResponseError:
        raise
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise SocialResponseError() from None
