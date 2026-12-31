"""One fixed paid Actor call through the existing egress container."""

import asyncio
import json
import math
import os
import re
import ssl
import stat
from contextlib import suppress
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal, DecimalException
from email.utils import parsedate_to_datetime
from time import monotonic, time
from urllib.parse import urlencode

from core.instagram_apify import (
    APIFY_ACTOR_SECONDS,
    APIFY_BODY_LIMIT,
    APIFY_PUBLIC_POST,
    APIFY_REPLY,
    APIFY_RESTRICTIONS,
    APIFY_VISIBILITY,
    FREE_CYCLE_CENTS,
    LIMITS,
    RUN_CENTS,
    USAGE,
    validate_cycle,
)
from services.network import SafeProxy

APIFY_HTTP_SECONDS = APIFY_ACTOR_SECONDS + 4
MAX_CLIENTS = 8
HOST = "api.apify.com"
ACTOR = "/v2/actors/apify~instagram-scraper/run-sync-get-dataset-items"
FIELDS = ",".join(
    ("shortCode", "type", "url", "displayUrl", "videoUrl", "childPosts", *APIFY_RESTRICTIONS, *APIFY_VISIBILITY)
)
RESULTS = {
    "maxItems": 1,
    "maxTotalChargeUsd": f"{RUN_CENTS / 100:.2f}",
    "timeout": APIFY_ACTOR_SECONDS,
    "restartOnError": "false",
    "forcePermissionLevel": "LIMITED_PERMISSIONS",
    "limit": 1,
    "fields": FIELDS,
}


def read_token(path: str) -> str:
    try:
        if not os.path.isabs(path):
            raise ValueError
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if path == "/run/secrets/threaddock-apify/token" and (
                info.st_uid != 10003
                or info.st_gid != 10001
                or stat.S_IMODE(info.st_mode) != 0o400
                or info.st_nlink != 1
            ):
                raise ValueError
            if not stat.S_ISREG(info.st_mode):
                raise ValueError
            value = stream.read(513).strip()
        if not re.fullmatch(rb"[A-Za-z0-9_-]{16,256}", value):
            raise ValueError
        return value.decode("ascii")
    except (OSError, ValueError):
        raise ValueError("Invalid Apify token file") from None


def retry_seconds(value: str) -> int:
    try:
        if re.fullmatch(r"[0-9]{1,10}", value):
            seconds = int(value)
        else:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                return 60
            seconds = math.ceil((date.astimezone(UTC) - datetime.now(UTC)).total_seconds())
        # Preserve positive long upstream cooldowns; the wire uses uint32.
        return min(2**32 - 1, max(1, seconds))
    except (ValueError, TypeError, OverflowError):
        return 60


async def actor_body(reader, headers: dict[str, str]) -> bytes:
    length = headers.get("content-length")
    transfer = headers.get("transfer-encoding")
    if length is not None:
        if transfer or not re.fullmatch(r"[0-9]{1,7}", length) or not 0 < int(length) <= APIFY_BODY_LIMIT:
            raise ValueError
        return await reader.readexactly(int(length))
    body = bytearray()
    if transfer is None:
        while chunk := await reader.read(8192):
            body.extend(chunk)
            if len(body) > APIFY_BODY_LIMIT:
                raise ValueError
    elif transfer.lower() == "chunked":
        for _ in range(1024):
            line = await reader.readuntil(b"\r\n")
            size = line[:-2].partition(b";")[0]
            if len(line) > 1024 or not re.fullmatch(rb"[0-9a-fA-F]{1,7}", size):
                raise ValueError
            count = int(size, 16)
            if not count:
                if await reader.readexactly(2) != b"\r\n":  # No trailers are used.
                    raise ValueError
                break
            if len(body) + count > APIFY_BODY_LIMIT:
                raise ValueError
            body.extend(await reader.readexactly(count))
            if await reader.readexactly(2) != b"\r\n":
                raise ValueError
        else:
            raise ValueError
    else:
        raise ValueError
    if not body:
        raise ValueError
    return bytes(body)


async def actor_response(reader) -> tuple[int, int, bytes]:
    raw = await reader.readuntil(b"\r\n\r\n")
    if len(raw) > 16 * 1024:
        raise ValueError
    status_line, *lines = raw[:-4].decode("iso-8859-1").split("\r\n")
    if not (match := re.fullmatch(r"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?", status_line)):
        raise ValueError
    headers = {}
    framing = {"transfer-encoding", "content-length", "content-type", "content-encoding", "retry-after"}
    for line in lines:
        key, comma, value = line.partition(":")
        if not comma or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise ValueError
        key = key.lower()
        if key in framing:
            if key in headers:
                raise ValueError
            headers[key] = value.strip()
    status = int(match[1])
    if status == 429:
        return status, retry_seconds(headers.get("retry-after", "")), b""
    if status not in {200, 201}:
        return status, 0, b""  # In particular don't consume or follow redirects.
    if (
        headers.get("content-encoding", "identity").lower() != "identity"
        or headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json"
    ):
        raise ValueError
    return 200, 0, await actor_body(reader, headers)


def billing(payload: bytes, *, with_usage=False) -> bytes:
    data = json.loads(payload, parse_float=Decimal, parse_int=Decimal)["data"]
    cycle = data["monthlyUsageCycle"]

    def timestamp(name):
        instant = datetime.fromisoformat(cycle[name])
        if instant.tzinfo is None:
            raise ValueError
        return int(instant.timestamp())

    start, end = timestamp("startAt"), timestamp("endAt")
    cap = data["limits"]["maxMonthlyUsageUsd"]
    cost = data["current"]["monthlyUsageUsd"]
    if not (
        isinstance(cap, Decimal)
        and isinstance(cost, Decimal)
        and cap.is_finite()
        and cost.is_finite()
        and cap >= 0
        and cost >= 0
    ):
        raise ValueError
    cap = min(cap, Decimal(FREE_CYCLE_CENTS) / 100)
    remaining = int((max(Decimal(0), cap - cost) * 100).to_integral_value(rounding=ROUND_FLOOR))
    observed_at = int(time())
    validate_cycle(start, end, remaining, observed_at)
    balance = LIMITS.pack(start, end, remaining)
    if not with_usage:
        return balance
    if cost >= Decimal(2**64) / 1_000_000:
        raise ValueError
    return balance + USAGE.pack(int(cost * 1_000_000), observed_at)


class ApifyGateway:
    """An attacker in the worker gets no secret and cannot change the API target."""

    def __init__(self, token: str, *, token_file: str = ""):
        self._file = token_file
        self._checked = None
        self._token = token
        self._clients = 0
        self._active: asyncio.Task | None = None
        self._retry_at = 0.0
        self._uncertain_until = 0.0

    async def _run_actor(self, url: str, kind: str) -> tuple[int, int, bytes]:
        body = json.dumps(
            {"directUrls": [url], "resultsType": "reels" if kind == "reel" else "posts", "resultsLimit": 1},
            separators=(",", ":"),
        ).encode("ascii")
        return await self._http(f"POST {ACTOR}?{urlencode(RESULTS)}", body)

    async def _limits(self, *, with_usage=False):
        try:
            if self._file:
                self._token = read_token(self._file)
            async with asyncio.timeout(4):
                status, delay, payload = await self._http("GET /v2/users/me/limits", b"")
            if status != 200:
                return status, delay, b""
            observed = billing(payload, with_usage=with_usage)
            if not LIMITS.unpack_from(observed)[2]:
                self._checked = None  # The zero balance may be reported; no POST is authorized.
                return (200, 0, observed) if with_usage else (402, 0, b"")
            self._checked = (monotonic(), observed[: LIMITS.size])
            return 200, 0, observed
        except (ValueError, KeyError, TypeError, DecimalException, OverflowError, TimeoutError, RecursionError):
            return 503, 0, b""

    async def _http(self, target, body):
        writer = None
        try:
            async with asyncio.timeout(APIFY_HTTP_SECONDS):
                reader, writer = await SafeProxy.connect_public(HOST, 443)
                await writer.start_tls(ssl.create_default_context(), server_hostname=HOST, ssl_handshake_timeout=4)
                request = (
                    f"{target} HTTP/1.1\r\n"
                    f"Host: {HOST}\r\nAuthorization: Bearer {self._token}\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Content-Type: application/json\r\nAccept: application/json\r\n"
                    "Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
                writer.write(request + body)
                await writer.drain()
                return await actor_response(reader)
        except (OSError, ValueError, TimeoutError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
            return 502, 0, b""
        finally:
            if writer is not None:
                writer.close()

    async def _invoke(self, url: str, kind: str) -> tuple[int, int, bytes]:
        status, delay, body = await self._run_actor(url, kind)
        if status == 429:
            self._retry_at = max(self._retry_at, monotonic() + delay)
        elif status == 502:
            # Apify could have accepted a request whose connection was lost.
            self._uncertain_until = monotonic() + APIFY_ACTOR_SECONDS
        return status, delay, body

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._clients >= MAX_CLIENTS:
            writer.close()
            return
        self._clients += 1
        try:
            async with asyncio.timeout(2):
                line = await reader.readline()
                if not line.endswith(b"\n"):
                    return
                url = line[:-1].decode("ascii")
                match = APIFY_PUBLIC_POST.fullmatch(url)
                if not match and url not in {"LIMITS", "LIMITS2"}:
                    return
            now = monotonic()
            if now < self._retry_at:
                result = (429, 0, b"")
            elif now < self._uncertain_until or (self._active is not None and not self._active.done()):
                result = (503, 0, b"")
            else:
                if not match:
                    self._checked = None
                    self._active = asyncio.create_task(self._limits(with_usage=url == "LIMITS2"))
                else:
                    checked, self._checked = self._checked, None
                    if not checked or now - checked[0] > 8:
                        raise ValueError
                    validate_cycle(*LIMITS.unpack(checked[1]), time())
                    if self._file and read_token(self._file) != self._token:
                        raise ValueError
                    self._active = asyncio.create_task(self._invoke(url, match["kind"]))
                # Closing the worker request must not release admission or
                # permit a second POST while the first is still unsettled.
                result = await asyncio.shield(self._active)
            status, delay, body = result
            async with asyncio.timeout(3):
                writer.write(APIFY_REPLY.pack(status, delay, len(body)) + body)
                await writer.drain()
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            self._clients -= 1
            with suppress(OSError):
                writer.close()
