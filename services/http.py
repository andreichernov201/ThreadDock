"""Bounded public HTTPS requests. Redirects pass the same SSRF guard as yt-dlp."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp

from core import texts as T
from core.errors import MediaError
from services.network import SafeProxy

logger = logging.getLogger(__name__)
REDIRECT_STATUS = {301, 302, 303, 307, 308}
TRANSIENT_STATUS = {500, 502, 503, 504}
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"


class DeclaredSizeExceeded(MediaError):
    """The response was rejected from its headers, before reading any file data."""

    def __init__(self):
        super().__init__(T.SERVICES_HTTP_SOURCE_TOO_LARGE, code="file_too_large")


@dataclass(frozen=True)
class HttpResult:
    body: bytes
    url: str
    content_type: str


@dataclass
class DownloadBudget:
    remaining: int

    def reserve(self, size: int) -> None:
        if size > self.remaining:
            raise MediaError(T.SERVICES_HTTP_SOURCE_TOO_LARGE, code="file_too_large")
        self.remaining -= size


def check_https_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.port not in {None, 443}
            or "\\" in url
            or any(ord(char) < 33 for char in url)
        ):
            raise ValueError
    except ValueError as error:
        raise MediaError(T.SERVICES_HTTP_UNSAFE_MEDIA_URL, code="unsafe_url") from error


def response_error(status: int, headers: Mapping[str, str]) -> MediaError:
    retry_after = None
    if status in {429, 503} and (value := headers.get("Retry-After")):
        try:
            retry_after = float(int(value)) if value.isascii() and value.isdecimal() else None
            if retry_after is None:
                date = parsedate_to_datetime(value)
                retry_after = (date.astimezone(UTC) - datetime.now(UTC)).total_seconds() if date.tzinfo else None
        except (ValueError, TypeError, OverflowError):
            pass
    return MediaError(
        T.SERVICES_HTTP_SOURCE_DENIED,
        code="source_rate_limited" if status == 429 else "source_http",
        retryable=status == 429 or status in TRANSIENT_STATUS,
        retry_after=max(0.0, retry_after) if retry_after is not None else None,
    )


def transfer_window(received: int, total: int | None, elapsed: float) -> float:
    """Grace for small bursts, then budget from the observed byte rate."""
    if received <= 0 or elapsed <= 0 or not total or received >= total:
        return 16.0
    return max(12.0, 5 + 2 * (total - received) * elapsed / received)


class PublicHttp:
    def __init__(self, *, download_timeout: float = 300):
        self.file_timeout = aiohttp.ClientTimeout(total=download_timeout, connect=8, sock_read=8)

    async def __aenter__(self) -> PublicHttp:
        self.proxy = await SafeProxy().__aenter__()
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=60, connect=8, sock_read=8),
            trust_env=False,
            headers={"User-Agent": USER_AGENT},
            cookie_jar=aiohttp.DummyCookieJar(),
            connector=aiohttp.TCPConnector(limit=16, limit_per_host=6),
        )
        return self

    async def __aexit__(self, *args) -> None:
        await self.session.close()
        await self.proxy.__aexit__(*args)

    async def get_browser(
        self,
        url: str,
        limit: int,
        *,
        accept: Callable[[str], bool] | None = None,
        allowed: Callable[[str], bool] | None = None,
        terminal_html: bool = False,
    ) -> HttpResult:
        """Bounded browser-compatible TLS for public metadata behind bot protection.

        The proxy and explicit redirect checks remain mandatory. This client has
        no operator cookies, browser profile, environment proxies or persistent jar.
        """
        try:
            from curl_cffi.requests import AsyncSession, RequestsError
        except ImportError:
            if terminal_html:
                raise MediaError(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="network", retryable=True) from None
            if accept is not None:
                target = (
                    await self.resolve(url, accept, allowed=allowed)
                    if allowed is not None
                    else await self.resolve(url, accept)
                )
                return HttpResult(b"", target, "")
            if allowed is not None:
                raise MediaError(T.SERVICES_HTTP_UNSAFE_MEDIA_URL, code="unsafe_url")
            return await self.get(url, limit)
        try:
            async with AsyncSession(proxy=self.proxy.url, impersonate="chrome", trust_env=False) as session:
                for _ in range(8):
                    check_https_url(url)
                    if allowed is not None and not allowed(url):
                        raise MediaError(T.SERVICES_HTTP_UNSAFE_MEDIA_URL, code="unsafe_url")
                    if accept is not None and accept(url):
                        return HttpResult(b"", url, "")
                    response = await session.get(url, timeout=8, allow_redirects=False, stream=True)
                    try:
                        if response.status_code in REDIRECT_STATUS:
                            location = response.headers.get("Location")
                            if not location:
                                break
                            url = urljoin(url, location)
                            continue
                        if response.status_code >= 400:
                            raise response_error(response.status_code, response.headers)
                        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                        if accept is not None and not (terminal_html and content_type == "text/html"):
                            return HttpResult(b"", url, content_type)
                        body = bytearray()
                        async for chunk in response.aiter_content():
                            body.extend(chunk)
                            if len(body) > limit:
                                raise MediaError(T.SERVICES_HTTP_SOURCE_TOO_LARGE, code="file_too_large")
                        if not body:
                            raise MediaError(T.SERVICES_HTTP_EMPTY_FILE, code="empty_response", retryable=True)
                        return HttpResult(bytes(body), url, content_type)
                    finally:
                        await response.aclose()
            raise MediaError(T.SERVICES_HTTP_TOO_MANY_REDIRECTS, code="redirect_limit")
        except (RequestsError, TimeoutError) as error:
            raise MediaError(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="network", retryable=True) from error

    async def resolve(
        self, url: str, accept: Callable[[str], bool], *, allowed: Callable[[str], bool] | None = None
    ) -> str:
        """Resolve a publication without reading the landing page."""
        try:
            for _ in range(8):
                check_https_url(url)
                if allowed is not None and not allowed(url):
                    raise MediaError(T.SERVICES_HTTP_UNSAFE_MEDIA_URL, code="unsafe_url")
                if accept(url):
                    return url
                async with self.session.get(url, proxy=self.proxy.url, allow_redirects=False) as response:
                    if response.status not in REDIRECT_STATUS:
                        if response.status >= 400:
                            raise response_error(response.status, response.headers)
                        return url
                    if not (location := response.headers.get("Location")):
                        break
                    url = urljoin(url, location)
            raise MediaError(T.SERVICES_HTTP_TOO_MANY_REDIRECTS, code="redirect_limit")
        except (aiohttp.ClientError, TimeoutError) as error:
            raise MediaError(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="network", retryable=True) from error

    async def get(
        self,
        url: str,
        limit: int,
        *,
        destination: Path | None = None,
        budget: DownloadBudget | None = None,
        allowed: Callable[[str], bool] | None = None,
        accept: str | None = None,
    ) -> HttpResult:
        started = time.monotonic()
        outcome = "cancelled"
        try:
            for attempt in range(2):
                try:
                    async with asyncio.timeout(self.file_timeout.total if destination is not None else None):
                        result = await self._get(url, limit, destination, budget, allowed=allowed, accept=accept)
                except MediaError as error:
                    if (
                        attempt
                        or not error.retryable
                        or error.code == "source_rate_limited"
                        or error.retry_after is not None
                        or time.monotonic() - started >= 3
                    ):
                        outcome = error.code
                        raise
                    await asyncio.sleep(0.2)
                else:
                    outcome = "ok"
                    return result
        except TimeoutError as error:
            outcome = "network"
            raise MediaError(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="network", retryable=True) from error
        except OSError:
            outcome = "storage_error"
            raise
        finally:
            logger.info(
                "media_stage stage=%s outcome=%s elapsed_ms=%d",
                "file_download" if destination is not None else "metadata_http",
                outcome,
                round((time.monotonic() - started) * 1000),
            )

    async def _get(
        self,
        url: str,
        limit: int,
        destination: Path | None,
        budget: DownloadBudget | None,
        *,
        allowed: Callable[[str], bool] | None,
        accept: str | None,
    ) -> HttpResult:
        options = {"timeout": self.file_timeout} if destination is not None else {}
        if accept is not None:
            options["headers"] = {"Accept": accept}
        try:
            for _ in range(8):
                check_https_url(url)
                if allowed is not None and not allowed(url):
                    raise MediaError(T.SERVICES_HTTP_UNSAFE_MEDIA_URL, code="unsafe_url")
                async with self.session.get(url, proxy=self.proxy.url, allow_redirects=False, **options) as response:
                    if response.status in REDIRECT_STATUS:
                        if not (location := response.headers.get("Location")):
                            break
                        url = urljoin(url, location)
                        continue
                    if response.status >= 400:
                        raise response_error(response.status, response.headers)
                    if response.content_length is not None and response.content_length > limit:
                        raise DeclaredSizeExceeded()
                    return await self._read(response, url, limit, destination, budget)
            raise MediaError(T.SERVICES_HTTP_TOO_MANY_REDIRECTS, code="redirect_limit")
        except (aiohttp.ClientError, TimeoutError) as error:
            raise MediaError(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="network", retryable=True) from error

    @staticmethod
    async def _read(
        response: aiohttp.ClientResponse, url: str, limit: int, destination: Path | None, budget: DownloadBudget | None
    ) -> HttpResult:
        body = bytearray()
        size = reserved = 0
        temporary = None
        committed = False
        try:
            output = (
                tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".download-", delete=False)
                if destination is not None
                else nullcontext()
            )
            loop = asyncio.get_running_loop()
            start = loop.time()
            measured = 0
            async with asyncio.timeout(16 if destination is not None else None) as progress:
                with output as file:
                    if file is not None:
                        temporary = Path(file.name)
                    async for chunk in response.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > limit:
                            raise MediaError(T.SERVICES_HTTP_SOURCE_TOO_LARGE, code="file_too_large")
                        if budget is not None:
                            budget.reserve(len(chunk))
                            reserved += len(chunk)
                        if file is None:
                            body.extend(chunk)
                        else:
                            file.write(chunk)
                            if size - measured >= 16384:
                                now = loop.time()
                                measured = size
                                progress.reschedule(now + transfer_window(size, response.content_length, now - start))
            if size == 0:
                raise MediaError(T.SERVICES_HTTP_EMPTY_FILE, code="empty_response", retryable=True)
            if temporary is not None:
                temporary.replace(destination)
            committed = True
            return HttpResult(bytes(body), url, response.content_type)
        finally:
            if not committed and budget is not None:
                budget.remaining += reserved
            if temporary is not None:
                temporary.unlink(missing_ok=True)
