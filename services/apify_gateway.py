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

from core.apify_artifact import APIFY_VIDEO_MAX_BYTES
from core.apify_provider import (
    VIDEO_ACTOR_SECONDS,
    VIDEO_EXCHANGE_SECONDS,
    actor_input,
    actor_spec,
    parse_direct,
    provider_request,
)
from core.instagram_apify import (
    APIFY_ACTOR_SECONDS,
    APIFY_BODY_LIMIT,
    APIFY_PUBLIC_POST,
    APIFY_REPLY,
    APIFY_RESTRICTIONS,
    APIFY_STORY_UNAVAILABLE,
    APIFY_VISIBILITY,
    FREE_CYCLE_CENTS,
    LIMITS,
    RUN_CENTS,
    USAGE,
    validate_cycle,
)
from services.apify_artifact import ArtifactRelay, ArtifactTickets, RunReceipt
from services.network import SafeProxy

APIFY_HTTP_SECONDS = APIFY_ACTOR_SECONDS + 4
MAX_CLIENTS = 8
HOST = "api.apify.com"
ACTOR = "/v2/actors/apify~instagram-scraper/run-sync-get-dataset-items"
FIELDS = ",".join(
    (
        "shortCode",
        "type",
        "url",
        "displayUrl",
        "videoUrl",
        "dimensionsWidth",
        "dimensionsHeight",
        "childPosts",
        "images",
        "owner",
        "childPostsCount",
        "childCount",
        "sidecarCount",
        "carouselMediaCount",
        "carousel_media_count",
        "mediaCount",
        "carouselMedia",
        "carousel_media",
        "edge_sidecar_to_children",
        "productType",
        "media_type",
        "mediaType",
        "isVideo",
        "is_video",
        "isCarousel",
        "is_carousel",
        "videoDuration",
        "audioUrl",
        *APIFY_RESTRICTIONS,
        *APIFY_VISIBILITY,
    )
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


def billing(payload: bytes, *, with_usage=False, monthly_cap_cents=FREE_CYCLE_CENTS) -> bytes:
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
    if type(monthly_cap_cents) is not int or not 0 <= monthly_cap_cents <= 10**9:
        raise ValueError
    cap = min(cap, Decimal(monthly_cap_cents) / 100)
    remaining = int((max(Decimal(0), cap - cost) * 100).to_integral_value(rounding=ROUND_FLOOR))
    observed_at = int(time())
    validate_cycle(start, end, remaining, observed_at)
    balance = LIMITS.pack(start, end, remaining)
    if not with_usage:
        return balance
    if cost >= Decimal(2**64) / 1_000_000:
        raise ValueError
    return balance + USAGE.pack(int(cost * 1_000_000), observed_at)


class SpendWindow:
    """Independent in-memory exposure gate; Core keeps the durable ledger."""

    def __init__(self, cap_cents: int):
        if type(cap_cents) is not int or not 0 <= cap_cents <= 10**9:
            raise ValueError("Invalid Apify monthly cap")
        self.cap = cap_cents * 10_000
        self.cycle: tuple[int, int] | None = None
        self.usage_peak = 0
        self.available = 0

    def observe(self, cycle: tuple[int, int, int], usage: int) -> None:
        start, end, remaining = cycle
        if self.cycle != (start, end):
            if self.cycle is not None and start < self.cycle[1]:
                raise ValueError("Invalid Apify billing cycle")
            self.cycle = (start, end)
            self.usage_peak = 0
            self.available = self.cap
        self.usage_peak = max(self.usage_peak, usage)
        self.available = min(self.available, remaining * 10_000, max(0, self.cap - self.usage_peak))

    def reserve(self, cycle: tuple[int, int, int], charge: int) -> bool:
        # A legacy fresh LIMITS gate includes the provider's conservative
        # remaining cents even when no separate usage measurement is available.
        if self.cycle is None:
            self.observe(cycle, 0)
        if self.cycle != cycle[:2] or type(charge) is not int or not 0 < charge <= self.available:
            return False
        self.available -= charge
        return True


class ApifyGateway:
    """An attacker in the worker gets no secret and cannot change the API target."""

    def __init__(self, token: str, *, token_file: str = "", monthly_cap_cents: int = FREE_CYCLE_CENTS):
        self._file = token_file
        self._monthly_cap_cents = monthly_cap_cents
        self._spend = SpendWindow(monthly_cap_cents)
        self._tickets = ArtifactTickets()
        self._artifacts = ArtifactRelay(self._tickets)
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
        self._checked = None
        try:
            if self._file:
                self._token = read_token(self._file)
            async with asyncio.timeout(4):
                status, delay, payload = await self._http("GET /v2/users/me/limits", b"")
            if status != 200:
                return status, delay, b""
            observed = billing(payload, with_usage=True, monthly_cap_cents=self._monthly_cap_cents)
            balance = observed[: LIMITS.size]
            cycle = LIMITS.unpack(balance)
            usage, _ = USAGE.unpack_from(observed, LIMITS.size)
            self._spend.observe(cycle, usage)
            if not cycle[2]:
                return (200, 0, observed) if with_usage else (402, 0, b"")
            # Keep the actual observation on the wire. Core applies its own
            # durable reservations; don't present local exposure as real cost.
            self._checked = (monotonic(), balance)
            return 200, 0, observed if with_usage else balance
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

    async def _run_provider(self, request, cycle) -> tuple[int, int, bytes]:
        """One fixed paid Actor, exact run receipt, then bounded output retrieval."""
        spec = actor_spec(request.provider)
        if spec is None:
            return 400, 0, b""
        start, end, remaining = cycle
        if remaining * 10_000 < spec.max_charge_microusd or time() >= end - VIDEO_ACTOR_SECONDS - 10:
            return 402, 0, b""
        options = {
            # X returns one row per ordered attachment of the one post.
            "maxItems": 4 if request.provider == "x" else 1,
            "maxTotalChargeUsd": f"{Decimal(spec.event_cap_microusd or spec.max_charge_microusd) / 1_000_000:.6f}",
            "timeout": VIDEO_ACTOR_SECONDS,
            "waitForFinish": 15,
            "restartOnError": "false",
            "forcePermissionLevel": "LIMITED_PERMISSIONS",
        }
        if spec.memory_mib is not None:
            options["memory"] = spec.memory_mib
        if spec.build is not None:
            options["build"] = spec.build
        post_pending = False
        accepted_deadline = None
        terminal = False
        try:
            body = json.dumps(actor_input(request), separators=(",", ":")).encode("ascii")
            async with asyncio.timeout(VIDEO_EXCHANGE_SECONDS - 5):
                target = f"POST /v2/actors/{spec.actor_id}/runs?{urlencode(options)}"
                post_pending = True
                status, delay, payload = await self._http(target, body)
                post_pending = False
                if status != 200:
                    if status == 502:
                        self._uncertain_until = max(self._uncertain_until, monotonic() + VIDEO_ACTOR_SECONDS)
                    return status, delay, b""
                # Even a malformed accepted run response may have started paid
                # work. Keep admission fenced until an exact terminal receipt.
                accepted_deadline = monotonic() + VIDEO_ACTOR_SECONDS
                receipt = RunReceipt.started(
                    payload,
                    provider=request.provider,
                    publication_id=request.publication_id,
                    cycle=(start, end),
                    max_charge_microusd=spec.max_charge_microusd,
                    token=self._token,
                )
                while receipt.status(payload) in ("READY", "RUNNING"):
                    await asyncio.sleep(0.5)
                    status, delay, payload = await self._http(receipt.poll_target + "?waitForFinish=15", b"")
                    if status != 200:
                        return status, delay, b""
                run_status = receipt.status(payload)
                terminal = run_status in ("SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED")
                if not terminal:
                    return 502, 0, b""
                if run_status != "SUCCEEDED":
                    return 422, 0, b""
                completed = receipt.completed(payload)
                status, delay, payload = await self._http(completed.dataset_target, b"")
                if status != 200:
                    return status, delay, b""
                if spec.mode == "direct":
                    if request.provider == "instagramstory":
                        from core.apify_instagram_story import StoryUnavailable, verify_story_status

                        state, delay, status_payload = await self._http(
                            f"GET /v2/key-value-stores/{completed.receipt.store_id}/records/INPUT_STATUS", b""
                        )
                        if state != 200:
                            return state, delay, b""
                        try:
                            verify_story_status(status_payload, request.canonical_url)
                            result = parse_direct(request, payload)
                        except StoryUnavailable:
                            return APIFY_STORY_UNAVAILABLE, 0, b""
                    else:
                        result = parse_direct(request, payload)
                    if result.publication_id != request.publication_id:
                        raise ValueError
                    entries = [
                        [
                            item.url,
                            {
                                "type": "video" if item.kind == "video" else "image",
                                "extension": "mp4" if item.kind == "video" else "jpg",
                                "shortcode": item.media_id,
                            },
                        ]
                        for item in result.items
                    ]
                    if not entries:
                        raise ValueError
                    safe = {"publication_id": result.publication_id, "entries": entries}
                elif spec.mode == "kvs":
                    record = completed.select(payload, canonical=request.canonical_url)
                    status, delay, keys = await self._http(record.keys_target, b"")
                    if status != 200:
                        return status, delay, b""
                    maximum = 100 * 1024**2 if request.provider == "vk" else APIFY_VIDEO_MAX_BYTES
                    offer = self._tickets.issue(record, keys, maximum=maximum)
                    safe = {
                        "publication_id": request.publication_id,
                        "ticket": offer.ticket,
                        "size": offer.size,
                        "width": record.width,
                        "height": record.height,
                        "duration": record.duration,
                    }
                    if record.sha256 is not None:
                        safe["sha256"] = record.sha256
                else:
                    raise ValueError
                encoded = json.dumps(safe, separators=(",", ":")).encode("ascii")
                if not 0 < len(encoded) <= APIFY_BODY_LIMIT:
                    raise ValueError
                return 200, 0, encoded
        except TimeoutError:
            return 502, 0, b""  # An accepted run can still be settling.
        except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
            return 422, 0, b""
        finally:
            if post_pending:
                self._uncertain_until = max(self._uncertain_until, monotonic() + VIDEO_ACTOR_SECONDS)
            elif accepted_deadline is not None and not terminal:
                self._uncertain_until = max(self._uncertain_until, accepted_deadline)

    async def _invoke_provider(self, request, cycle):
        status, delay, result = await self._run_provider(request, cycle)
        if status == 429:
            self._retry_at = max(self._retry_at, monotonic() + delay)
        return status, delay, result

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
                if re.fullmatch(r"FILE [a-f0-9]{48}", url):
                    file_command = True
                    match, request = None, None
                else:
                    file_command = False
                    match = APIFY_PUBLIC_POST.fullmatch(url)
                    typed = re.fullmatch(r"RUN ([a-z]+) (https://[^\x00-\x20]{1,400})", url)
                    request = provider_request(typed[1], typed[2]) if typed else None
                    if typed and (request is None or request.canonical_url != typed[2]):
                        return
                    if not match and request is None and url not in {"LIMITS", "LIMITS2"}:
                        return
            if file_command:
                # Already-paid output retrieval must not consume a new billing
                # admission or be blocked by the remaining monthly run balance.
                token = read_token(self._file) if self._file else self._token
                await self._artifacts.serve(url, writer, token=token)
                return
            now = monotonic()
            if now < self._retry_at:
                result = (429, 0, b"")
            elif now < self._uncertain_until or (self._active is not None and not self._active.done()):
                result = (503, 0, b"")
            else:
                if not match and request is None:
                    self._checked = None
                    self._active = asyncio.create_task(self._limits(with_usage=url == "LIMITS2"))
                else:
                    checked, self._checked = self._checked, None
                    if not checked or now - checked[0] > 8:
                        raise ValueError
                    cycle = LIMITS.unpack(checked[1])
                    validate_cycle(*cycle, time())
                    if self._file and read_token(self._file) != self._token:
                        raise ValueError
                    charge = request.max_charge_microusd if request is not None else RUN_CENTS * 10_000
                    if (
                        cycle[2] * 10_000 < charge
                        or (request is not None and time() >= cycle[1] - VIDEO_ACTOR_SECONDS - 10)
                        or not self._spend.reserve(cycle, charge)
                    ):
                        result = (402, 0, b"")
                        self._active = None
                    elif request is not None:
                        self._active = asyncio.create_task(self._invoke_provider(request, cycle))
                    else:
                        self._active = asyncio.create_task(self._invoke(url, match["kind"]))
                # Reserve before creating the task, with no refund on failure.
                # Closing the request cannot release admission or allow a
                # second POST while the first is still unsettled.
                if self._active is not None:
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
