"""First-party TikTok player metadata. No hosted downloader or resolver APIs."""

import asyncio
import json
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from core.errors import MediaError
from services.http import PublicHttp, check_https_url

CDN_SUFFIXES = ("tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokv.com", "tiktokv.us", "tiktok.com")
MAX_MOTION_URLS = 5
MOTION_FIELDS = ("videoURL", "video_url", "livePhotoVideo", "live_photo_video", "video", "livePhoto", "live_photo")
ADDRESS_FIELDS = ("playAddr", "play_addr", "videoURL", "video_url", "urlList", "UrlList", "url_list", "url")
NONPUBLIC_FIELDS = ("privateItem", "is_private", "forFriend", "secret", "isProhibited", "takeDown")


@dataclass(frozen=True)
class SlideMotion:
    """No signal, a declared but unavailable clip, or playable candidates for this one slide."""

    urls: tuple[str, ...] = ()
    declared: bool = False
    static: bool = False

    def merge(self, fallback: "SlideMotion") -> "SlideMotion":
        return SlideMotion(
            tuple(dict.fromkeys(self.urls + fallback.urls))[:MAX_MOTION_URLS],
            self.declared or fallback.declared,
            (self.static or fallback.static) and not (self.declared or fallback.declared),
        )


def _addresses(value, depth=0):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (tuple, list)):
        yield from (url for url in value[:MAX_MOTION_URLS] if isinstance(url, str))
    elif isinstance(value, dict) and depth < 3:
        for key in ADDRESS_FIELDS:
            yield from _addresses(value.get(key), depth + 1)


def slide_motion(image) -> SlideMotion:
    if not isinstance(image, dict):
        return SlideMotion()
    candidates = {}
    fields = [image[key] for key in MOTION_FIELDS if image.get(key)]
    for value in fields:
        for url in _addresses(value):
            try:
                candidates[checked_url(url)] = None
            except (ValueError, MediaError):
                continue
            if len(candidates) == MAX_MOTION_URLS:
                return SlideMotion(tuple(candidates), True)
    # An explicit false motion flag is evidence of a still; an omitted field is not.
    static = any(image.get(key) is False for key in (*MOTION_FIELDS, "isLivePhoto", "is_live_photo"))
    declared = bool(fields) or any(image.get(key) is True for key in ("isLivePhoto", "is_live_photo"))
    return SlideMotion(tuple(candidates), declared, static and not declared)


def image_identity(url: str) -> str:
    return unquote(urlsplit(url).path).rsplit("/", 1)[-1].split("~", 1)[0]


def checked_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 8192:
        raise ValueError("Invalid media URL")
    check_https_url(url)
    host = urlsplit(url).hostname or ""
    if not any(host == suffix or host.endswith("." + suffix) for suffix in CDN_SUFFIXES):
        raise ValueError("Not a TikTok media origin")
    return url


def video_candidates(urls) -> tuple[str, ...]:
    result = []
    for url in urls:
        try:
            checked_url(url)
            parts = urlsplit(url)
            query = parse_qs(parts.query)
            if (
                parts.hostname == "www.tiktok.com"
                and parts.path == "/aweme/v1/play/"
                and all(query.get(key) for key in ("video_id", "file_id"))
                and any(query.get(key) for key in ("sign", "signaturev3", "signv3"))
            ):
                # Same signed resource, served by TikTok's mobile playback host.
                result.append(urlunsplit(("https", "api16-normal-useast8.tiktokv.us", parts.path, parts.query, "")))
            result.append(url)
        except (ValueError, TypeError, MediaError):
            continue
    return tuple(
        sorted(
            dict.fromkeys(result),
            key=lambda url: (
                "webapp-prime" in urlsplit(url).hostname,
                urlsplit(url).hostname == "www.tiktok.com",
            ),
        )
    )


def parse_player_item(payload: bytes, identifier: str) -> dict | None:
    try:
        data = json.loads(payload)
        if data.get("status_code") != 0:
            return None
        return next(
            (
                item
                for item in data.get("items", [])
                if isinstance(item, dict) and str(item.get("id_str") or item.get("id")) == identifier
            ),
            None,
        )
    except (ValueError, TypeError, AttributeError):
        return None


async def player_item(http: PublicHttp, identifier: str) -> dict | None:
    if not identifier.isascii() or not identifier.isdigit() or not 10 <= len(identifier) <= 25:
        return None
    try:
        async with asyncio.timeout(8):
            response = await http.get_browser(
                f"https://www.tiktok.com/player/api/v1/items?item_ids={identifier}&aid=1988", 8 * 1024**2
            )
        return parse_player_item(response.body, identifier)
    except (MediaError, TimeoutError):
        return None


def _still_ids(urls) -> set[str]:
    result = set()
    for url in _addresses(urls):
        try:
            if identity := image_identity(checked_url(url)):
                result.add(identity)
        except (ValueError, MediaError):
            continue
    return result


def _player_motion(item: dict | None, images: tuple[tuple[str, ...], ...]) -> tuple[SlideMotion, ...] | None:
    if item is None or any(item.get(key) for key in NONPUBLIC_FIELDS):
        return None
    post = item.get("image_post_info")
    stills = post.get("images") if isinstance(post, dict) else None
    if not isinstance(stills, list) or len(stills) != len(images):
        return None
    result = []
    seen = set()
    for expected, actual in zip(images, stills, strict=True):
        if not isinstance(actual, dict):
            return None
        expected_ids = _still_ids(expected)
        actual_ids = _still_ids(actual.get("display_image"))
        if not expected_ids & actual_ids or seen & (expected_ids | actual_ids):
            # Neither a different still nor an ambiguous duplicate can bind a clip.
            return None
        seen.update(expected_ids | actual_ids)
        result.append(slide_motion(actual))
    # Lack of a motion field is not proof that the mobile post is static.
    return tuple(result) if any(slide.declared or slide.static for slide in result) else None


def parse_live_photos(payload: bytes, identifier: str, images: tuple[tuple[str, ...], ...]):
    return _player_motion(parse_player_item(payload, identifier), images)


async def public_live_photos(http: PublicHttp, identifier: str, images: tuple[tuple[str, ...], ...]):
    return _player_motion(await player_item(http, identifier), images)


async def public_video_urls(http: PublicHttp, identifier: str) -> tuple[str, ...]:
    item = await player_item(http, identifier)
    if item is None or item.get("image_post_info"):
        return ()
    try:
        profiles = item.get("video_info", {}).get("profiles", [])
        profiles = [p for p in profiles if p.get("codec_type") in {"h264", "h265"}]
        profiles.sort(key=lambda p: (p.get("codec_type") == "h264", int(p.get("bitrate") or 0)), reverse=True)
        return tuple(
            dict.fromkeys(
                url
                for profile in profiles
                for url in video_candidates(profile.get("play_addr", {}).get("url_list", []))
            )
        )
    except (ValueError, TypeError, AttributeError):
        return ()
