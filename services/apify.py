"""Public Instagram extraction using verified Apify metadata."""

import asyncio
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp

from core import texts as T
from core.errors import MediaError
from core.instagram_apify import (
    APIFY_ACTOR_SECONDS,
    APIFY_BODY_LIMIT,
    APIFY_REPLY,
    APIFY_RESTRICTIONS,
    APIFY_SOCKET,
    APIFY_STORY_UNAVAILABLE,
    APIFY_VISIBILITY,
    LIMITS,
    USAGE,
)
from core.instagram_links import story_from_url
from core.models import MediaBundle, RenderOptions
from services.apify_requests import apify_link, post_code
from services.gallery import GalleryAdapter
from services.http import (
    REDIRECT_STATUS,
    DeclaredSizeExceeded,
    DownloadBudget,
    PublicHttp,
    check_https_url,
    response_error,
)
from services.image_formats import image_format
from services.instagram import best_rendition, embed_post
from services.instagram_share import resolve_instagram_share
from services.links import VideoLink
from services.media import MediaTools
from services.media_stages import media_stage

PUBLIC_TIMEOUT = aiohttp.ClientTimeout(total=7, connect=3, sock_read=4)
PUBLIC_METADATA_LIMIT = 4 * 1024**2


def failure(code: str = "apify_unavailable") -> MediaError:
    return MediaError(T.text("DOWNLOAD_UNAVAILABLE"), code=code)


def restricted(item: dict) -> bool:
    return any(item.get(flag) not in (None, False, "") for flag in APIFY_RESTRICTIONS) or any(
        item.get(flag) is False for flag in APIFY_VISIBILITY
    )


@dataclass(frozen=True)
class PublicItem:
    shortcode: str
    kind: str
    audio_expected: bool = False
    preferred_video: tuple[str, int] | None = None


def first_party_items(page: str, expected: str, maximum: int) -> tuple[PublicItem, ...]:
    """Anonymous embed proves ordinary access even if a media URL is absent."""
    try:
        post = embed_post(page, expected)
        owner = post.get("owner", {})
        if restricted(post) or not isinstance(owner, dict) or restricted(owner):
            raise ValueError
        sidecar = post.get("edge_sidecar_to_children")
        nodes = [edge["node"] for edge in sidecar["edges"]] if sidecar is not None else [post]
        if sidecar is not None and "count" in sidecar and sidecar["count"] != len(nodes):
            raise ValueError
        if len(nodes) > maximum:
            raise MediaError(T.text("SERVICES_TIKTOK_TOO_MANY_PHOTOS"), code="photo_count")
        items = []
        for node in nodes:
            if restricted(node) or type(node.get("is_video")) is not bool:
                raise ValueError
            code = node.get("shortcode")
            if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code):
                raise ValueError
            video = node["is_video"]
            preferred = None
            if video:
                url, (width, height), explicit = best_rendition(node, video=True)
                if explicit and url:
                    try:
                        preferred = media_url(url), width * height
                    except MediaError:
                        pass  # The public proof does not depend on a media URL.
            items.append(
                PublicItem(code, "Video" if video else "Image", video and node.get("has_audio") is True, preferred)
            )
        if not items or len({item.shortcode for item in items}) != len(items):
            raise ValueError
        return tuple(items)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise failure("apify_public_unverified") from None


def media_url(value: object) -> str:
    if not isinstance(value, str) or not value.isascii() or not 1 <= len(value) <= 8192:
        raise failure("apify_invalid_response")
    try:
        check_https_url(value)
        url = urlsplit(value)
        host = url.hostname or ""
        if (
            url.netloc != host
            or url.fragment
            or len(host) > 253
            or not host.endswith((".cdninstagram.com", ".fbcdn.net"))
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split("."))
        ):
            raise ValueError
    except (MediaError, ValueError):
        raise failure("apify_invalid_response") from None
    return value


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def parse_entries(payload: bytes, canonical: VideoLink, expected: tuple[PublicItem, ...]) -> list[tuple[str, dict]]:
    """No profiles, ambiguous matches, partial albums, covers or standalone music."""
    try:
        records = json.loads(payload, object_pairs_hook=unique_fields)
        if not isinstance(records, list) or len(records) != 1 or not isinstance(post := records[0], dict):
            raise ValueError
        identity = post_code(canonical.url)
        permalink = apify_link(post["url"], shares=False)
        if (
            restricted(post)
            or post.get("shortCode") != identity
            or not permalink
            or post_code(permalink.url) != identity
        ):
            raise ValueError
        children = post.get("childPosts", [])
        if not isinstance(children, list):
            raise ValueError
        if post.get("type") == "Sidecar":
            nodes = children
        elif not children:
            nodes = [post]
        else:
            raise ValueError
        if len(nodes) != len(expected):
            raise ValueError
        entries = []
        for node, verified in zip(nodes, expected, strict=True):
            code, kind = verified.shortcode, verified.kind
            if (
                not isinstance(node, dict)
                or restricted(node)
                or (node.get("shortCode"), node.get("type")) != (code, kind)
            ):
                raise ValueError
            video = kind == "Video"
            url = media_url(node.get("videoUrl") if video else node.get("displayUrl"))
            meta = {"type": "video" if video else "image", "extension": "mp4" if video else "jpg", "shortcode": code}
            if video and verified.audio_expected:
                meta["audio_expected"] = True
            if video and verified.preferred_video:
                preferred, pixels = verified.preferred_video
                width, height = node.get("dimensionsWidth"), node.get("dimensionsHeight")
                if (
                    preferred != url
                    and type(width) is int
                    and type(height) is int
                    and 0 < width <= 16384
                    and 0 < height <= 16384
                    and width * height < pixels
                ):
                    meta["preferred_video_url"] = preferred
            entries.append((url, meta))
        if not entries:
            raise ValueError
        return entries
    except (ValueError, KeyError, TypeError, RecursionError):
        raise failure("apify_invalid_response") from None


def reject_source_throttle(response) -> None:
    if response.status in {429, 503}:
        error = response_error(response.status, response.headers)
        raise error


def check_public_status(response) -> None:
    reject_source_throttle(response)
    if response.status in {401, 403}:
        raise failure("apify_public_unverified")


class Apify:
    def __init__(self, http: PublicHttp, settings):
        self.http, self.settings = http, settings

    async def resolve_share(self, link: VideoLink) -> VideoLink:
        candidate = apify_link(link.url)
        if candidate is None or link.platform != "Instagram":
            raise failure("apify_public_unverified")
        options = {
            "proxy": self.http.proxy.url,
            "allow_redirects": False,
            "auto_decompress": False,
            "headers": {"Accept-Encoding": "identity", "User-Agent": aiohttp.http.SERVER_SOFTWARE},
            "timeout": PUBLIC_TIMEOUT,
        }
        try:
            if candidate.is_short:
                # The opaque token goes to Instagram only. No redirect is
                # followed unless it names an ordinary Instagram post.
                async with self.http.session.get(candidate.url, **options) as response:
                    check_public_status(response)
                    status = response.status
                    location = response.headers.get("Location", "")
                    html_landing = response.content_type == "text/html"
                if status in REDIRECT_STATUS and location:
                    target = await resolve_instagram_share(
                        self.http, self.settings, candidate, redirect_url=urljoin(candidate.url, location)
                    )
                elif status == 200 and html_landing:
                    # An ordinary HTTP200 share landing can redirect with a
                    # browser TLS client. Reuse the same guarded resolver,
                    # without repeating the completed plain request.
                    target = await resolve_instagram_share(self.http, self.settings, candidate, browser_only=True)
                else:
                    raise failure("apify_public_unverified")
                # Native-only destinations can be resolved without admitting a paid run.
                if target.is_short or (
                    apify_link(target.url, shares=False) != target
                    and not target.url.startswith("https://www.instagram.com/tv/")
                    and story_from_url(target.url) is None
                ):
                    raise failure("apify_public_unverified")
                candidate = target
            return candidate
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise failure("apify_public_unverified") from None

    async def verify_public(self, link: VideoLink) -> tuple[VideoLink, tuple[PublicItem, ...]]:
        candidate = await self.resolve_share(link)
        options = {
            "proxy": self.http.proxy.url,
            "allow_redirects": False,
            "auto_decompress": False,
            "headers": {"Accept-Encoding": "identity", "User-Agent": aiohttp.http.SERVER_SOFTWARE},
            "timeout": PUBLIC_TIMEOUT,
        }
        try:
            code = post_code(candidate.url)
            if not code:
                raise failure("apify_public_unverified")
            url = f"https://www.instagram.com/p/{code}/embed/captioned/"
            async with self.http.session.get(url, **options) as response:
                check_public_status(response)
                if (
                    response.status != 200
                    or response.content_type != "text/html"
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or (response.content_length is not None and response.content_length > PUBLIC_METADATA_LIMIT)
                ):
                    raise failure("apify_public_unverified")
                result = await PublicHttp._read(response, "", PUBLIC_METADATA_LIMIT, None, None)
            expected = first_party_items(result.body.decode("utf-8", errors="replace"), code, self.settings.max_photos)
            if "/reel/" in candidate.url and (
                len(expected) != 1 or (expected[0].shortcode, expected[0].kind) != (code, "Video")
            ):
                raise failure("apify_public_unverified")
            return candidate, expected
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise failure("apify_public_unverified") from None

    async def entries(self, canonical: VideoLink, expected: tuple[PublicItem, ...]) -> list[tuple[str, dict]]:
        if not post_code(canonical.url):
            raise failure("apify_public_unverified")
        return parse_entries(await self.exchange(canonical.url), canonical, expected)

    @staticmethod
    async def exchange(command: str, *, seconds: float = APIFY_ACTOR_SECONDS + 8) -> bytes:
        writer = None
        try:
            async with asyncio.timeout(seconds):
                reader, writer = await asyncio.open_unix_connection(str(APIFY_SOCKET))
                writer.write(command.encode("ascii") + b"\n")
                await writer.drain()
                status, _, size = APIFY_REPLY.unpack(await reader.readexactly(APIFY_REPLY.size))
                if status == 429:
                    raise failure("apify_rate_limited")
                if status == 402:
                    raise failure("apify_budget")
                if status == APIFY_STORY_UNAVAILABLE and command.startswith("RUN instagramstory "):
                    raise failure("apify_story_unavailable")
                if status != 200:
                    raise failure()
                if not 0 < size <= APIFY_BODY_LIMIT:
                    raise failure("apify_invalid_response")
                payload = await reader.readexactly(size)
                if await reader.read(1):
                    raise failure("apify_invalid_response")
            return payload
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            raise failure() from None
        finally:
            if writer is not None:
                writer.close()

    async def download(self, url: str, limit: int, *, destination: Path, budget: DownloadBudget) -> None:
        try:
            async with self.http.session.get(
                media_url(url),
                proxy=self.http.proxy.url,
                allow_redirects=False,
                auto_decompress=False,
                headers={"Accept-Encoding": "identity"},
                timeout=self.http.file_timeout,
            ) as response:
                reject_source_throttle(response)
                video = destination.suffix == ".mp4"
                types = (
                    {"video/mp4", "application/mp4"}
                    if video
                    else {
                        "image/jpeg",
                        "image/png",
                        "image/webp",
                        "image/avif",
                        "image/heif",
                        "image/heic",
                        "image/gif",
                    }
                )
                if (
                    response.status != 200
                    or response.content_type not in types | {"application/octet-stream"}
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                ):
                    raise failure("apify_invalid_response")
                if response.content_length is not None and response.content_length > min(limit, budget.remaining):
                    raise DeclaredSizeExceeded()
                await PublicHttp._read(response, "", limit, destination, budget)
            with destination.open("rb") as stream:
                header = stream.read(12)
            if video:
                valid = len(header) >= 12 and header[4:8] == b"ftyp"
            else:
                valid = image_format(destination) is not None
            if not valid:
                raise failure("apify_invalid_response")
        except (aiohttp.ClientError, TimeoutError):
            raise failure() from None

    async def download_preferred(self, preferred, url, limit, *, destination, budget):
        if preferred:
            try:
                await self.download(preferred, limit, destination=destination, budget=budget)
                return
            except MediaError as error:
                if error.retry_after is not None or (
                    not isinstance(error, DeclaredSizeExceeded)
                    and error.code not in {"apify_invalid_response", "apify_unavailable", "empty_response"}
                ):
                    raise
                # Still the same verified child and the same Actor run.
                destination.unlink(missing_ok=True)
        await self.download(url, limit, destination=destination, budget=budget)

    async def limits(self):
        async with asyncio.timeout(5):
            try:
                payload = await self.exchange("LIMITS2")
            except MediaError as exc:
                if exc.code != "apify_unavailable":
                    raise
                # A pre-upgrade relay closes unknown commands without an Actor call.
                payload = await self.exchange("LIMITS")
        if len(payload) == LIMITS.size + USAGE.size:
            return (*LIMITS.unpack_from(payload), *USAGE.unpack_from(payload, LIMITS.size))
        if len(payload) != LIMITS.size:
            raise failure()
        return LIMITS.unpack(payload)

    async def prepare(self, link: VideoLink, directory: Path, render: RenderOptions, verified) -> MediaBundle:
        with media_stage("instagram_apify", "Instagram"):
            canonical, expected = verified
            with media_stage("instagram_apify_actor", "Instagram"):
                entries = await self.entries(canonical, expected)
            settings = replace(
                self.settings, slideshow_seconds=render.photo_seconds, live_photo_limit=render.live_limit
            )
            # Only verified public posts enter this branch. Other tools, including
            # archive previews, authenticated downloads and uploads, get no node.
            tools = MediaTools(settings)
            tools.public_original = True
            tools.render_nodes = getattr(settings, "render_nodes", None)
            gallery = GalleryAdapter(settings, self.http, tools, slideshow=render.slideshow)
            preferred = {}
            for url, metadata in entries:
                variant = metadata.get("preferred_video_url")
                # A repeated source URL must not take another child's rendition.
                previous = preferred.setdefault(url, variant)
                if previous != variant:
                    preferred[url] = None

            async def fetch(url, limit, *, destination, budget):
                await self.download_preferred(preferred[url], url, limit, destination=destination, budget=budget)

            return await gallery.render_entries(link, directory, entries, fetch=fetch)
