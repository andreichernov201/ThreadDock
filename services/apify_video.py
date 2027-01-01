"""Public media worker preparation from a verified Egress provider result."""

import json
import re
from functools import partial
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from core import texts as T
from core.apify_instagram_story import story_media_url
from core.apify_social import pinterest_image_url
from core.apify_threads import threads_media_kind
from core.errors import MediaError
from core.instagram_apify import APIFY_BODY_LIMIT
from core.instagram_links import story_from_url
from core.models import MediaBundle
from services import media_wire as wire
from services.apify import Apify
from services.apify_fallback import fallback_request
from services.gallery import GalleryAdapter
from services.http import DownloadBudget, PublicHttp, check_https_url, response_error
from services.image_formats import image_format
from services.links import VideoLink, normalize_url
from services.media import MediaTools

_STORY_DENIAL_TRUE = frozenset(
    {
        "is_private",
        "isPrivate",
        "requires_login",
        "requiresLogin",
        "is_age_restricted",
        "ageRestricted",
        "is_close_friends",
        "isCloseFriends",
        "isExpired",
        "expired",
        "accessDenied",
        "is_protected",
        "isProtected",
        "protected",
        "isPaid",
        "is_paywalled",
        "isPaywalled",
        "paywalled",
    }
)
_STORY_DENIAL_FALSE = frozenset({"is_public", "isPublic", "viewer_can_see", "viewerCanSee", "isAccessible"})


def _story_explicit_denial(body, route):
    target = story_from_url(route.canonical_url)
    # Restriction flags on a recommended account are not a denial of the
    # requested Story. Bind a source object to its exact ID/owner, or accept a
    # standalone decision object in the response to this exact public URL.
    for match in re.finditer(r"\{[^{}]{0,4096}\}", body):
        try:
            item = json.loads(match[0])
        except ValueError:
            continue
        if not (
            any(item.get(flag) is True for flag in _STORY_DENIAL_TRUE)
            or any(item.get(flag) is False for flag in _STORY_DENIAL_FALSE)
        ):
            continue
        identities = (item.get(key) for key in ("id", "pk", "media_id", "story_id", "storyId"))
        if any(str(value).split("_", 1)[0] == target.media_id for value in identities):
            return True
        if (
            isinstance(item.get("username"), str)
            and item["username"].lower() == target.owner
            and any(item.get(key) is True for key in ("is_private", "isPrivate"))
        ):
            return True
        if (
            set(item) <= _STORY_DENIAL_TRUE | _STORY_DENIAL_FALSE | {"status", "error", "message"}
            and re.search(r"<script\b[^>]*>\s*$", body[max(0, match.start() - 256) : match.start()], re.I)
            and re.match(r"\s*</script", body[match.end() : match.end() + 256], re.I)
        ):
            return True
    return False


class _StoryPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data


async def verify_story_candidate(http, route):
    # A neutral anonymous HTML shell at the exact Story URL does not prove
    # access. The public-only Actor must subsequently affirm this exact row.
    # Explicit refusal or a login redirect never triggers a paid call.
    async with http.session.get(
        route.canonical_url,
        proxy=http.proxy.url,
        allow_redirects=False,
        auto_decompress=False,
        headers={"Accept-Encoding": "identity", "Accept": "text/html"},
        timeout=aiohttp.ClientTimeout(total=7, connect=3, sock_read=4),
    ) as response:
        if response.status >= 400:
            raise response_error(response.status, response.headers)
        if (
            response.status != 200
            or str(response.url) != route.canonical_url
            or response.content_type != "text/html"
            or response.headers.get("Content-Encoding", "identity").lower() != "identity"
        ):
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="apify_public_unverified")
        page = await PublicHttp._read(response, route.canonical_url, 4 * 1024**2, None, None)
    body = unescape(page.body.decode("utf-8", errors="replace")).replace('\\"', '"')
    parser = _StoryPage()
    parser.feed(body)
    if re.search(
        r"\b(log ?in|sign ?in|challenge|not available|unavailable|expired)\b", parser.title, re.I
    ) or _story_explicit_denial(body, route):
        raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="apify_public_unverified")


async def verify_candidate(http, route) -> None:
    if route.provider == "instagramstory":
        try:
            await verify_story_candidate(http, route)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="apify_public_unverified") from None
        return
    if route.provider != "tiktok":
        return
    # TikTok serves photo posts under /video too. Require the exact public
    # first-party video state rather than treating a slideshow as one clip.
    from services.tiktok import parse_video_page

    response = await http.get(route.canonical_url, 8 * 1024**2)
    target = fallback_request(normalize_url(response.url))
    if (
        target is None
        or target.provider != route.provider
        or target.publication_id != route.publication_id
        or not parse_video_page(response.body.decode("utf-8", errors="replace"), route.publication_id)
    ):
        raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="apify_public_unverified")


async def download_direct(http, provider, url, limit, *, destination, budget):
    """Fetch only the selected source-hosted byte stream, never redirects."""
    check_https_url(url)
    host = urlsplit(url).hostname
    is_video = destination.suffix == ".mp4"
    valid_hosts = (
        ({"video.twimg.com"} if is_video else {"pbs.twimg.com"})
        if provider == "x"
        else ({"v1.pinimg.com", "v.pinimg.com", "i.pinimg.com"} if provider == "pinterest" and is_video else set())
    )
    threads_cdn = provider == "threads" and threads_media_kind(url) == ("video" if is_video else "photo")
    pin_photo = provider == "pinterest" and not is_video and pinterest_image_url(url)
    story_cdn = provider == "instagramstory" and story_media_url(url)
    if host not in valid_hosts and not threads_cdn and not pin_photo and not story_cdn:
        raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="apify_invalid_response")
    try:
        async with http.session.get(
            url,
            proxy=http.proxy.url,
            allow_redirects=False,
            auto_decompress=False,
            headers={"Accept-Encoding": "identity"},
            timeout=http.file_timeout,
        ) as response:
            if response.status >= 400:
                raise response_error(response.status, response.headers)
            types = {"video/mp4", "application/mp4"} if is_video else {"image/jpeg", "image/png", "image/webp"}
            if pin_photo:
                types.add("image/gif")
            if (
                response.status != 200
                or response.content_type not in types | {"application/octet-stream"}
                or response.headers.get("Content-Encoding", "identity").lower() != "identity"
            ):
                raise ValueError
            if response.content_length is not None and response.content_length > min(limit, budget.remaining):
                raise MediaError(T.SERVICES_HTTP_SOURCE_TOO_LARGE, code="file_too_large")
            await PublicHttp._read(response, "", limit, destination, budget)
        if is_video:
            with destination.open("rb") as source:
                valid = source.read(12)[4:8] == b"ftyp"
        else:
            valid = image_format(destination) is not None
        if not valid:
            raise ValueError
    except (aiohttp.ClientError, OSError, ValueError, TimeoutError) as error:
        raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="apify_invalid_response") from error


async def prepare_video(http, settings, link: VideoLink, route, directory: Path, render) -> MediaBundle:
    from core.apify_provider import VIDEO_EXCHANGE_SECONDS
    from services.apify_artifact_client import download_ticket

    # The egress relay owns the credential and validates the Actor result.
    # This worker receives only a bounded ticket or typed direct HTTP entries.
    payload = await Apify.exchange(
        f"RUN {route.provider} {route.canonical_url}", seconds=min(settings.request_timeout, VIDEO_EXCHANGE_SECONDS)
    )
    try:
        if len(payload) > APIFY_BODY_LIMIT:
            raise ValueError
        data = wire.parse_json(payload)
        wire.check(data["publication_id"] == route.publication_id)
        tools = MediaTools(settings)
        tools.public_original = True
        tools.render_nodes = getattr(settings, "render_nodes", None)
        if "ticket" in data:
            wire.check(set(data) <= {"publication_id", "ticket", "size", "sha256", "width", "height", "duration"})
            ticket = wire.string(data["ticket"], 48)
            wire.check(re.fullmatch(r"[a-f0-9]{48}", ticket))
            size = wire.integer(data["size"], settings.max_download_bytes, 1)
            digest = data.get("sha256")
            if digest is not None:
                wire.check(re.fullmatch(r"[a-f0-9]{64}", wire.string(digest, 64)))
            source = directory / "apify-source.mp4"
            await download_ticket(
                ticket,
                size,
                destination=source,
                budget=DownloadBudget(settings.max_download_bytes),
                limit=settings.max_download_bytes,
                expected_sha256=digest,
            )
            info = await tools.probe(source)
            wire.check(info.video_codec and info.duration > 0)
            duration = data.get("duration")
            if duration is not None:
                # Refuse truncated recordings, not a few milliseconds of mux padding.
                expected = wire.number(duration, settings.max_duration)
                wire.check(expected > 0 and abs(info.duration - expected) <= max(1.0, min(5.0, expected * 0.02)))
            video, has_audio = await tools.compatible_video(source, directory, info=info)
            return MediaBundle(
                directory,
                link.url,
                link.platform,
                link.platform,
                video,
                has_audio=has_audio,
                publication_kinds=("video",),
            )
        wire.fields(data, "publication_id", "entries")
        entries = data["entries"]
        wire.check(type(entries) is list and 0 < len(entries) <= settings.max_photos)
        # The relay validated each source-specific CDN. This worker still uses
        # the guarded public proxy and normal file/type/size/album checks.
        checked = []
        for entry in entries:
            wire.check(type(entry) is list and len(entry) == 2)
            url, metadata = entry
            wire.check(type(url) is str and type(metadata) is dict and metadata.get("type") in {"video", "image"})
            wire.check(
                not metadata.get("audio_url") and metadata.get("extension") in {"mp4", "jpg", "png", "gif", "webp"}
            )
            checked.append((url, metadata))
        bundle = await GalleryAdapter(settings, http, tools, slideshow=render.slideshow).render_entries(
            link, directory, checked, fetch=partial(download_direct, http, route.provider)
        )
        wire.check(
            bundle.publication_kinds == tuple("video" if meta["type"] == "video" else "photo" for _, meta in checked)
        )
        return bundle
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError) as error:
        raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="apify_invalid_response") from error
