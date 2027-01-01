"""Authenticated KVS reads for an already admitted, fixed Actor run.

This component is deliberately not a public URL proxy. Only Egress's own
successful Actor POST and its matched run receipt can lead to a file ticket.
"""

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import ssl
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from time import monotonic, time
from urllib.parse import urlencode

from core.apify_artifact import (
    APIFY_FILE_CHUNK,
    APIFY_FILE_DONE,
    APIFY_TICKET,
    APIFY_TICKET_TTL,
    APIFY_VIDEO_MAX_BYTES,
    file_timeout,
)
from core.apify_provider import actor_spec, parse_record, provider_request
from core.instagram_apify import APIFY_BODY_LIMIT, APIFY_REPLY
from services.network import SafeProxy

HOST = "api.apify.com"
ID = re.compile(r"[A-Za-z0-9]{17}")
PUBLICATION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
MAX_TICKETS = 8
MAX_RECENT_RUNS = 2048
MAX_STREAMS = 2
IDLE_SECONDS = 12


def invalid() -> ValueError:
    return ValueError("Apify artifact unavailable")


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise invalid()
    return values


def api_data(payload: bytes) -> dict:
    try:
        if not 0 < len(payload) <= APIFY_BODY_LIMIT:
            raise invalid()
        value = json.loads(payload, object_pairs_hook=_unique)["data"]
        if not isinstance(value, dict):
            raise invalid()
        return value
    except (KeyError, TypeError, RecursionError, UnicodeError, ValueError):
        raise invalid() from None


def token_epoch(token: str) -> bytes:
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", token):
        raise invalid()
    return hashlib.sha256(token.encode("ascii")).digest()


def _run_ids(data: dict, actor_id: str) -> tuple[str, str, str]:
    if data.get("actId") != actor_id:
        raise invalid()
    ids = tuple(data.get(key) for key in ("id", "defaultKeyValueStoreId", "defaultDatasetId"))
    if not all(isinstance(value, str) and ID.fullmatch(value) for value in ids):
        raise invalid()
    return ids


@dataclass(frozen=True)
class RunReceipt:
    # Construct only from the authenticated response to the newly admitted POST.
    run_id: str
    store_id: str
    dataset_id: str
    provider: str
    actor_id: str
    publication_id: str
    cycle: tuple[int, int]
    max_charge_microusd: int
    expires: float
    epoch: bytes = field(repr=False)

    @classmethod
    def started(
        cls,
        payload: bytes,
        *,
        publication_id: str,
        cycle: tuple[int, int],
        max_charge_microusd: int,
        token: str,
        provider: str = "tiktok",
    ):
        data = api_data(payload)
        now = time()
        spec = actor_spec(provider)
        if (
            spec is None
            or not isinstance(publication_id, str)
            or not PUBLICATION_ID.fullmatch(publication_id)
            or not isinstance(cycle, tuple)
            or len(cycle) != 2
            or not all(type(value) is int for value in cycle)
            or not cycle[0] <= now < cycle[1]
            or type(max_charge_microusd) is not int
            or max_charge_microusd != spec.max_charge_microusd
            or data.get("status")
            not in ("READY", "RUNNING", "SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED", "TIMING-OUT", "ABORTING")
        ):
            raise invalid()
        expires = monotonic() + min(APIFY_TICKET_TTL, cycle[1] - now)
        return cls(
            *_run_ids(data, spec.actor_id),
            provider,
            spec.actor_id,
            publication_id,
            cycle,
            max_charge_microusd,
            expires,
            token_epoch(token),
        )

    @property
    def poll_target(self) -> str:
        return f"GET /v2/actor-runs/{self.run_id}"

    def status(self, payload: bytes) -> str:
        data = api_data(payload)
        if monotonic() >= self.expires or _run_ids(data, self.actor_id) != (
            self.run_id,
            self.store_id,
            self.dataset_id,
        ):
            raise invalid()
        status = data.get("status")
        if not isinstance(status, str):
            raise invalid()
        return status

    def completed(self, payload: bytes):
        if self.status(payload) != "SUCCEEDED":
            raise invalid()
        return CompletedRun(self)


@dataclass(frozen=True)
class CompletedRun:
    receipt: RunReceipt

    @property
    def dataset_target(self) -> str:
        # Do not use clean/skipEmpty: multiple or failed results must stay visible.
        query = urlencode({"format": "json", "limit": 5 if self.receipt.provider == "x" else 2})
        return f"GET /v2/datasets/{self.receipt.dataset_id}/items?{query}"

    def select(self, payload: bytes, *, canonical: str):
        # Parse only the exact fixed Actor's output fetched by Egress itself.
        request = provider_request(self.receipt.provider, canonical)
        if (
            request is None
            or request.publication_id != self.receipt.publication_id
            or monotonic() >= self.receipt.expires
        ):
            raise invalid()
        record = parse_record(request, payload, store_id=self.receipt.store_id)
        if record.store_id != self.receipt.store_id or record.publication_id != self.receipt.publication_id:
            raise invalid()
        return SelectedRecord(
            self.receipt,
            record.record_key,
            record.width,
            record.height,
            record.duration,
            getattr(record, "declared_size", getattr(record, "size_bytes", None)),
            getattr(record, "sha256", None),
        )


@dataclass(frozen=True)
class SelectedRecord:
    receipt: RunReceipt
    key: str
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    declared_size: int | None = None
    sha256: str | None = None

    def __post_init__(self):
        # Keep the HTTP target safe even if a future internal caller forgets
        # to enter through CompletedRun.select.
        if (
            not ID.fullmatch(self.receipt.store_id)
            or not PUBLICATION_ID.fullmatch(self.receipt.publication_id)
            or not isinstance(self.key, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,210}\.mp4", self.key)
            or ".." in self.key
            or (self.sha256 is not None and not re.fullmatch(r"[a-f0-9]{64}", self.sha256))
        ):
            raise invalid()

    @property
    def keys_target(self) -> str:
        return f"GET /v2/key-value-stores/{self.receipt.store_id}/keys?" + urlencode({"prefix": self.key, "limit": 2})

    @property
    def file_target(self) -> str:
        return f"GET /v2/key-value-stores/{self.receipt.store_id}/records/{self.key}"

    def exact_size(self, payload: bytes, maximum: int) -> int:
        data = api_data(payload)
        items = data.get("items")
        if (
            type(maximum) is not int
            or not 12 <= maximum <= APIFY_VIDEO_MAX_BYTES
            or data.get("isTruncated") is not False
            or type(data.get("count")) is not int
            or data["count"] != 1
            or not isinstance(items, list)
            or len(items) != 1
            or not isinstance(items[0], dict)
            or items[0].get("key") != self.key
        ):
            raise invalid()
        size = items[0].get("size")
        if (
            type(size) is not int
            or not 12 <= size <= maximum
            or (self.declared_size is not None and size != self.declared_size)
        ):
            raise invalid()
        return size


@dataclass(frozen=True)
class Offer:
    ticket: str = field(repr=False)
    size: int


@dataclass(frozen=True)
class Grant:
    record: SelectedRecord
    size: int


class ArtifactTickets:
    """One read per fresh paid run. The worker sees only an expiring nonce."""

    def __init__(self):
        self._grants: dict[str, Grant] = {}
        self._issued: dict[str, float] = {}

    def _expire(self):
        now = monotonic()
        self._grants = {key: grant for key, grant in self._grants.items() if grant.record.receipt.expires > now}
        self._issued = {key: end for key, end in self._issued.items() if end > now}

    def issue(self, record: SelectedRecord, payload: bytes, *, maximum: int) -> Offer:
        self._expire()
        receipt = record.receipt
        if (
            len(self._grants) >= MAX_TICKETS
            or len(self._issued) >= MAX_RECENT_RUNS
            or receipt.run_id in self._issued
            or monotonic() >= receipt.expires
            or time() >= receipt.cycle[1]
        ):
            raise invalid()
        size = record.exact_size(payload, maximum)
        ticket = secrets.token_hex(24)
        self._grants[ticket] = Grant(record, size)
        self._issued[receipt.run_id] = receipt.expires
        return Offer(ticket, size)

    def claim(self, ticket: str, token: str) -> Grant:
        self._expire()
        if not isinstance(ticket, str) or not APIFY_TICKET.fullmatch(ticket):
            raise invalid()
        grant = self._grants.pop(ticket, None)
        if (
            grant is None
            or time() >= grant.record.receipt.cycle[1]
            or not hmac.compare_digest(grant.record.receipt.epoch, token_epoch(token))
        ):
            raise invalid()
        return grant


async def response_head(reader) -> tuple[int, dict[str, str]]:
    async with asyncio.timeout(IDLE_SECONDS):
        raw = await reader.readuntil(b"\r\n\r\n")
    if len(raw) > 16 * 1024:
        raise invalid()
    status_line, *lines = raw[:-4].decode("iso-8859-1").split("\r\n")
    match = re.fullmatch(r"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?", status_line)
    if not match:
        raise invalid()
    headers = {}
    fields = {"content-type", "content-length", "content-encoding", "transfer-encoding", "retry-after"}
    for line in lines:
        key, colon, value = line.partition(":")
        if not colon or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise invalid()
        key = key.lower()
        if key in fields:
            if key in headers:
                raise invalid()
            headers[key] = value.strip()
    return int(match[1]), headers


async def _exact(reader, amount: int) -> bytes:
    async with asyncio.timeout(IDLE_SECONDS):
        return await reader.readexactly(amount)


async def artifact_body(reader, headers: dict[str, str], size: int):
    """Strictly framed binary body with known independently listed byte count."""
    if headers.get("content-encoding", "identity").lower() != "identity" or headers.get("content-type", "").partition(
        ";"
    )[0].strip().lower() not in {"video/mp4", "application/mp4", "application/octet-stream"}:
        raise invalid()
    length, transfer = headers.get("content-length"), headers.get("transfer-encoding")
    if length is not None:
        if transfer or not re.fullmatch(r"[0-9]{1,10}", length) or int(length) != size:
            raise invalid()
        remaining = size
        while remaining:
            block = await _exact(reader, min(APIFY_FILE_CHUNK, remaining))
            remaining -= len(block)
            yield block
    elif transfer is not None and transfer.lower() == "chunked":
        remaining = size
        while True:
            async with asyncio.timeout(IDLE_SECONDS):
                line = await reader.readuntil(b"\r\n")
            if not re.fullmatch(rb"[0-9a-fA-F]{1,8}\r\n", line):
                raise invalid()
            count = int(line[:-2], 16)
            if not count:
                if remaining or await _exact(reader, 2) != b"\r\n":
                    raise invalid()
                break
            if count > remaining:
                raise invalid()
            remaining -= count
            while count:
                block = await _exact(reader, min(APIFY_FILE_CHUNK, count))
                count -= len(block)
                yield block
            if await _exact(reader, 2) != b"\r\n":
                raise invalid()
    else:
        raise invalid()
    async with asyncio.timeout(IDLE_SECONDS):
        if await reader.read(1):
            raise invalid()


class ArtifactRelay:
    """Future FILE command handler; never accepts worker-supplied URLs or IDs."""

    def __init__(self, tickets: ArtifactTickets, *, connector=None):
        self.tickets = tickets
        self.connector = connector or SafeProxy.connect_public
        self.active = 0

    async def serve(self, command: str, writer, *, token: str):
        upstream = None
        started = False
        active = False

        async def reply(status: int, delay: int = 0, size: int = 0):
            writer.write(APIFY_REPLY.pack(status, delay, size))
            async with asyncio.timeout(3):
                await writer.drain()

        try:
            match = re.fullmatch(r"FILE ([a-f0-9]{48})", command)
            if not match:
                return
            if self.active >= MAX_STREAMS:
                await reply(503)
                return
            try:
                grant = self.tickets.claim(match[1], token)
            except ValueError:
                await reply(404)
                return
            self.active += 1
            active = True
            async with asyncio.timeout(file_timeout(grant.size)):
                async with asyncio.timeout(8):
                    reader, upstream = await self.connector(HOST, 443)
                    await upstream.start_tls(
                        ssl.create_default_context(), server_hostname=HOST, ssl_handshake_timeout=4
                    )
                request = (
                    f"{grant.record.file_target} HTTP/1.1\r\nHost: {HOST}\r\n"
                    f"Authorization: Bearer {token}\r\nAccept: video/mp4, application/octet-stream\r\n"
                    "Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
                upstream.write(request)
                async with asyncio.timeout(3):
                    await upstream.drain()
                status, headers = await response_head(reader)
                if status != 200:
                    # No URL/redirect body is ever consumed. Reuse existing
                    # gateway cooldown parsing without a module import cycle.
                    from services.apify_gateway import retry_seconds

                    delay = retry_seconds(headers.get("retry-after", "")) if status == 429 else 0
                    await reply(status if status in {401, 403, 404, 429} else 502, delay)
                    return
                async with aclosing(artifact_body(reader, headers, grant.size)) as stream:
                    prefix = bytearray()
                    async for block in stream:
                        if not started:
                            needed = 12 - len(prefix)
                            prefix.extend(block[:needed])
                            if len(prefix) < 12:
                                continue
                            if prefix[4:8] != b"ftyp":
                                raise invalid()
                            await reply(200, size=grant.size)
                            started = True
                            writer.write(prefix)
                            if remainder := block[needed:]:
                                writer.write(remainder)
                        else:
                            writer.write(block)
                        async with asyncio.timeout(IDLE_SECONDS):
                            await writer.drain()
                    if not started:
                        raise invalid()
                # A truncated/overlong upstream response can never masquerade
                # as complete after the worker has received the advertised bytes.
                writer.write(APIFY_FILE_DONE)
                async with asyncio.timeout(3):
                    await writer.drain()
        except (OSError, ValueError, TimeoutError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
            if not started:
                with suppress(OSError, TimeoutError):
                    await reply(502)
        finally:
            if active:
                self.active -= 1
            with suppress(OSError):
                if upstream is not None:
                    upstream.close()
            with suppress(OSError):
                writer.close()
