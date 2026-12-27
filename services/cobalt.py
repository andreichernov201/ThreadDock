"""Public Instagram posts via an operator-owned Cobalt v11 Unix socket."""

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from core import texts as T
from core.errors import MediaError
from services.cobalt_wire import COBALT_ORIGIN, SHARE_PATH, TUNNEL, post_body
from services.http import DownloadBudget, PublicHttp, response_error
from services.links import PLATFORM_HOSTS, VideoLink

JSON_BYTES = 128 * 1024


class CobaltConnectionUnavailable(MediaError):
    """No connection to the local Cobalt relay was established."""

    def __init__(self):
        super().__init__(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="source_temporary", retryable=True)


class IncompletePicker(MediaError):
    def __init__(self, count: int):
        super().__init__(T.DOWNLOAD_UNAVAILABLE, code="cobalt_invalid_response")
        self.count = count


_METADATA_TIMEOUT = aiohttp.ClientTimeout(total=8, connect=2, sock_read=6)


def public_post(link: VideoLink) -> str | None:
    if link.platform != "Instagram":
        return None
    parts = urlsplit(link.url)
    if parts.scheme != "https" or parts.netloc not in PLATFORM_HOSTS["Instagram"]:
        return None
    if SHARE_PATH.fullmatch(parts.path):
        return "https://www.instagram.com" + parts.path.rstrip("/") + "/"
    match = re.fullmatch(r"/(p|reels?)/([A-Za-z0-9_-]{1,64})/?", parts.path)
    if not match:
        return None
    kind = "p" if match[1] == "p" else "reel"
    return f"https://www.instagram.com/{kind}/{match[2]}/"


def invalid_response() -> MediaError:
    return MediaError(T.DOWNLOAD_UNAVAILABLE, code="cobalt_invalid_response")


def temporary() -> MediaError:
    return MediaError(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="source_temporary", retryable=True)


def tunnel_url(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith(COBALT_ORIGIN)
        or not TUNNEL.fullmatch(value[len(COBALT_ORIGIN) :])
    ):
        raise invalid_response()
    return value


def rate_limited(headers) -> MediaError:
    error = response_error(429, headers)
    if error.retry_after is None:
        error.retry_after = 60.0
    return error


def error_response(code: str, headers) -> MediaError:
    if code in {"error.api.rate_exceeded", "error.api.fetch.rate"}:
        return rate_limited(headers)
    if code in {"error.api.fetch.fail", "error.api.fetch.critical", "error.api.generic"}:
        return temporary()
    if code == "error.api.content.too_long":
        return MediaError(T.SERVICES_MEDIA_NO_VIDEO_OR_DURATION, code="duration_limit")
    if code == "error.api.link.login_required":
        return MediaError(T.DOWNLOAD_INSTAGRAM_DIRECT_LINK, code="instagram_share_login_required")
    if code == "error.api.content.post.private":
        return MediaError(T.DOWNLOAD_UNAVAILABLE, code="private")
    if code == "error.api.content.post.age":
        return MediaError(T.DOWNLOAD_UNAVAILABLE, code="restricted")
    if code.startswith("error.api.auth."):
        return MediaError(T.DOWNLOAD_UNAVAILABLE, code="authentication")
    return MediaError(T.DOWNLOAD_UNAVAILABLE, code="unavailable")


def parse_entries(data: object, max_items: int, headers) -> list[tuple[str, dict]]:
    if not isinstance(data, dict):
        raise invalid_response()
    status = data.get("status")
    if status == "error":
        item = data.get("error")
        code = item.get("code") if isinstance(item, dict) else None
        if not isinstance(code, str):
            raise invalid_response()
        context = item.get("context")
        if code == "error.api.fetch.rate" and "Retry-After" not in headers and isinstance(context, dict):
            value = context.get("retryAfter")
            if isinstance(value, str) and re.fullmatch(r"[ -~]{1,128}", value):
                headers = {"Retry-After": value}
        raise error_response(code, headers)
    if status == "tunnel":
        filename = data.get("filename")
        extension = filename.rpartition(".")[2].lower() if isinstance(filename, str) else ""
        kind = {"mp4": "video", "jpg": "image", "jpeg": "image", "png": "image", "webp": "image"}.get(extension)
        if kind is None:
            raise invalid_response()
        return [(tunnel_url(data.get("url")), {"type": kind, "extension": extension})]
    if status == "picker":
        items = data.get("picker")
        if not isinstance(items, list) or not items:
            raise invalid_response()
        if len(items) > max_items:
            raise MediaError(T.SERVICES_TIKTOK_TOO_MANY_PHOTOS, code="photo_count")
        entries = []
        for item in items:
            kind = item.get("type") if isinstance(item, dict) else None
            if kind not in ("photo", "video"):
                raise IncompletePicker(len(items))
            media = {"type": "image", "extension": "jpg"} if kind == "photo" else {"type": "video", "extension": "mp4"}
            try:
                entries.append((tunnel_url(item.get("url")), media))
            except MediaError:
                raise IncompletePicker(len(items)) from None
        return entries
    # In particular, never accept redirect or local-processing responses.
    raise invalid_response()


class Cobalt:
    def __init__(self, path: Path, download_timeout: int):
        self.path = path
        self.cooldown: MediaError | None = None
        self.file_timeout = aiohttp.ClientTimeout(total=download_timeout, connect=2, sock_read=8)

    async def __aenter__(self):
        self.cooldown = None
        self.session = aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=str(self.path), limit=3, force_close=True),
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
            auto_decompress=False,
            headers={"Accept-Encoding": "identity"},
        )
        return self

    async def __aexit__(self, *args):
        await self.session.close()

    def _check_status(self, status: int, headers) -> None:
        if status == 429:
            self.cooldown = rate_limited(headers)
            raise self.cooldown
        if status == 503 and "Retry-After" in headers:
            raise response_error(status, headers)
        if status in {401, 403}:
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="authentication")
        if status in {408, 425} or 500 <= status <= 599:
            raise temporary()
        if 300 <= status <= 399:
            raise invalid_response()

    async def entries(self, url: str, max_items: int) -> list[tuple[str, dict]]:
        try:
            async with self.session.post(
                COBALT_ORIGIN + "/",
                json=post_body(url),
                headers={"Accept": "application/json"},
                allow_redirects=False,
                timeout=_METADATA_TIMEOUT,
            ) as response:
                self._check_status(response.status, response.headers)
                if response.status not in {200, 400} or response.content_type != "application/json":
                    raise invalid_response()
                if response.content_length is not None and response.content_length > JSON_BYTES:
                    raise invalid_response()
                try:
                    raw = await PublicHttp._read(response, "", JSON_BYTES, None, None)
                    data = json.loads(raw.body)
                except (MediaError, ValueError, RecursionError):
                    raise invalid_response() from None
                if response.status == 400 and (not isinstance(data, dict) or data.get("status") != "error"):
                    raise invalid_response()
                return parse_entries(data, max_items, response.headers)
        except aiohttp.ClientConnectorError:
            raise CobaltConnectionUnavailable() from None
        except (aiohttp.ClientError, TimeoutError):
            raise temporary() from None

    async def download(self, url: str, limit: int, *, destination: Path, budget: DownloadBudget) -> None:
        if self.cooldown is not None:
            raise self.cooldown
        try:
            async with self.session.get(tunnel_url(url), allow_redirects=False, timeout=self.file_timeout) as response:
                self._check_status(response.status, response.headers)
                content = response.content_type
                is_video = destination.suffix == ".mp4"
                if response.status != 200 or not (
                    content == "application/octet-stream"
                    or (is_video and content == "application/mp4")
                    or content.startswith("video/" if is_video else "image/")
                ):
                    raise invalid_response()
                if response.content_length is not None and response.content_length > min(limit, budget.remaining):
                    raise MediaError(T.SERVICES_HTTP_SOURCE_TOO_LARGE, code="file_too_large")
                await PublicHttp._read(response, "", limit, destination, budget)
        except (aiohttp.ClientError, TimeoutError):
            raise temporary() from None
