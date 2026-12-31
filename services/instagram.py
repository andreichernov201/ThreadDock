"""Bounded first-party Instagram embed metadata; media still uses PublicHttp."""

import asyncio
import json
import re
import warnings
from http.cookiejar import CookieJar, MozillaCookieJar

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import CacheScope
from services.cookies import cookie_path
from services.http import PublicHttp, check_https_url, response_error
from services.links import VideoLink


class InstagramGalleryError(MediaError):
    """A known photo/carousel post must not degrade into a video-only result."""

    def __init__(self, message, *, count: int | None = None, kinds=(), identities=(), **kwargs):
        super().__init__(message, **kwargs)
        self.count = count
        self.kinds, self.identities = kinds, identities


def video_post_id(url: str) -> str | None:
    from urllib.parse import urlsplit

    match = re.fullmatch(r"/(?:[\w.]+/)?(?:reels?|tv)/([A-Za-z0-9_-]{1,64})/?", urlsplit(url).path)
    return match[1] if match else None


def publication_post_id(url: str) -> str | None:
    from urllib.parse import urlsplit

    match = re.fullmatch(r"/p/([A-Za-z0-9_-]{1,64})/?", urlsplit(url).path)
    return match[1] if match else video_post_id(url)


def embed_post(page: str, expected_id: str) -> dict:
    match = re.search(r'"contextJSON"\s*:\s*', page)
    if match is None:
        raise ValueError
    value, _ = json.JSONDecoder().raw_decode(page[match.end() :])
    data = json.loads(value) if isinstance(value, str) else value
    media = data["gql_data"]["shortcode_media"]
    if not isinstance(media, dict) or media.get("shortcode") != expected_id or media.get("is_private"):
        raise ValueError
    return media


def parse_embed(page: str, expected_id: str, maximum: int) -> list[tuple[str, dict]]:
    """Read the declared post, never a suggested video or its cover image."""
    gallery = False
    count = None
    kinds = identities = ()
    try:
        media = embed_post(page, expected_id)
        sidecar = media.get("edge_sidecar_to_children")
        gallery = sidecar is not None or media.get("is_video") is False
        if sidecar is not None:
            nodes = [entry["node"] for entry in sidecar["edges"]]
            if "count" in sidecar:
                count = sidecar["count"]
                if type(count) is not int or count < 1:
                    count = None
                    raise ValueError
                if count > maximum:
                    raise MediaError(T.SERVICES_TIKTOK_TOO_MANY_PHOTOS, code="photo_count")
                if count != len(nodes):
                    raise ValueError
        else:
            nodes = [media]
        if len(nodes) > maximum:
            raise MediaError(T.SERVICES_TIKTOK_TOO_MANY_PHOTOS, code="photo_count")
        if not nodes:
            raise ValueError
        count = len(nodes)
        if all(type(node.get("is_video")) is bool for node in nodes):
            kinds = tuple("video" if node["is_video"] else "photo" for node in nodes)
        if all(
            isinstance(node.get("shortcode"), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", node["shortcode"])
            for node in nodes
        ):
            identities = tuple(node["shortcode"] for node in nodes)
        entries = []
        seen = set()
        for node in nodes:
            identity = node.get("shortcode") or node.get("id")
            if identity is not None:
                if not isinstance(identity, (str, int)) or identity in seen:
                    raise ValueError
                seen.add(identity)
            # Missing video_url must not silently turn a video into its still cover.
            kind = "video" if node.get("is_video") is True else "image" if node.get("is_video") is False else None
            url = node.get("video_url") if kind == "video" else node.get("display_url") if kind == "image" else None
            if not isinstance(url, str) or not url:
                raise ValueError
            check_https_url(url)
            metadata = {"type": kind, "extension": "mp4" if kind == "video" else "jpg"}
            if isinstance(node.get("shortcode"), str):
                metadata["shortcode"] = node["shortcode"]
            entries.append((url, metadata))
        return entries
    except MediaError as error:
        if gallery:
            raise InstagramGalleryError(
                str(error),
                count=count,
                kinds=kinds,
                identities=identities,
                code=error.code,
                retryable=error.retryable,
                retry_after=error.retry_after,
            ) from error
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        if gallery:
            raise InstagramGalleryError(
                T.DOWNLOAD_UNAVAILABLE, code="instagram_embed_missing", count=count, kinds=kinds, identities=identities
            ) from error
        raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="instagram_embed_missing") from error


class InstagramEmbed:
    def __init__(self, settings: Settings, http: PublicHttp, *, scope: CacheScope | None = None):
        self.scope = scope
        self.settings, self.http = settings, http

    async def entries(self, link: VideoLink) -> list[tuple[str, dict]]:
        identifier = publication_post_id(link.url)
        if link.platform != "Instagram" or identifier is None:
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="instagram_embed_missing")
        page = await self._page(identifier)
        return parse_embed(page, identifier, self.settings.max_photos)

    async def _page(self, identifier: str) -> str:
        try:
            from curl_cffi.requests import AsyncSession, RequestsError
        except ImportError as error:
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="instagram_embed_missing") from error
        jar = CookieJar()
        if original := cookie_path(self.settings, self.scope):
            source = MozillaCookieJar(str(original))
            try:
                # A malformed Netscape row can make the standard library emit a
                # traceback containing the input before it raises LoadError.
                with warnings.catch_warnings():
                    warnings.filterwarnings("ignore", category=UserWarning, module=r"http\.cookiejar$")
                    source.load(ignore_discard=True)
            except (OSError, ValueError):
                raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="authentication") from None
            for cookie in source:
                if cookie.domain.lstrip(".").lower() == "instagram.com" or cookie.domain.lower().endswith(
                    ".instagram.com"
                ):
                    jar.set_cookie(cookie)
        try:
            async with asyncio.timeout(6):
                async with AsyncSession(
                    proxy=self.http.proxy.url, cookies=jar, impersonate="chrome", trust_env=False
                ) as session:
                    # Never follow an authenticated redirect or pass this client to
                    # media downloads. The only request is to this fixed origin.
                    response = await session.get(
                        f"https://www.instagram.com/p/{identifier}/embed/captioned/",
                        headers={"Referer": "https://www.instagram.com/"},
                        timeout=6,
                        allow_redirects=False,
                        stream=True,
                    )
                    try:
                        if response.status_code in {429, 503}:
                            raise response_error(response.status_code, response.headers)
                        if response.status_code != 200:
                            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="instagram_embed_missing")
                        body = bytearray()
                        async for chunk in response.aiter_content():
                            body.extend(chunk)
                            if len(body) > 4 * 1024**2:
                                raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="instagram_embed_missing")
                        return body.decode("utf-8", errors="replace")
                    finally:
                        await response.aclose()
        except (RequestsError, TimeoutError) as error:
            raise MediaError(T.DOWNLOAD_TRY_LATER, code="instagram_embed_missing") from error
