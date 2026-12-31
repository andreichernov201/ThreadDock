"""Core opens one connection per attempt. Disconnecting signals cancellation but does not wait for worker cleanup."""

import asyncio
import hashlib
import uuid
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import Asset, MediaBundle, RenderOptions
from services import media_wire as wire
from services.apify_requests import apify_link, post_code
from services.chat_tools import conversion_wire
from services.cookies import remote_profile
from services.links import VideoLink
from services.preview import PREVIEW_BYTES, VIDEO_FORMATS

if TYPE_CHECKING:
    from services.chat_tools.conversion import ConversionRequest
    from services.chat_tools.extra_wire import ExtraRequest, ExtraResult


_deadline = ContextVar("media_deadline", default=None)


@asynccontextmanager
async def media_budget(seconds: float):
    async with asyncio.timeout(seconds) as budget:
        token = _deadline.set(budget.when())
        try:
            yield
        finally:
            _deadline.reset(token)


async def connect(socket: str, attempt: str, profile: str):
    async with asyncio.timeout(wire.IDLE):
        reader, writer = await asyncio.open_unix_connection(socket)
    try:
        await wire.send(writer, attempt, "hello", {"profile": profile})
        _, kind, body = await wire.receive(reader, attempt)
        wire.check(kind == "ready" and body == {"profile": profile})
        return reader, writer
    except BaseException:
        writer.close()
        raise


class RemoteMedia:
    def __init__(self, settings: Settings, profile: str = "", *, admission: asyncio.BoundedSemaphore | None = None):
        if profile and (not settings.media_auth_socket or profile != remote_profile(settings.media_auth_profile)):
            raise MediaError(T.text("SERVICES_DELIVERY_PERMISSION_REVOKED"), code="permission_revoked")
        self.socket = settings.media_auth_socket if profile else settings.media_socket
        self.sockets = (self.socket,) if profile else (self.socket, *settings.extra_media_sockets)
        self.cursors = {}
        self.profile = profile
        self.limits = {key: getattr(settings, key) for key in wire.LIMITS}
        self.public_prepare_source_bytes = settings.public_prepare_source_bytes
        self.timeout = settings.request_timeout
        self.admission = admission

    async def _connect(self, attempt: str, op: str = "prepare"):
        # Only fail over before dispatch. Invalid handshakes fail closed.
        # A short-link resolve followed by prepare must not send every
        # expensive job to the same member of a two-node pool.
        start = self.cursors.get(op, 0)
        self.cursors[op] = (start + 1) % len(self.sockets)
        for offset in range(len(self.sockets)):
            path = self.sockets[(start + offset) % len(self.sockets)]
            try:
                async with asyncio.timeout(0.5 if offset + 1 < len(self.sockets) else wire.IDLE):
                    return await connect(path, attempt, self.profile)
            except (ConnectionRefusedError, FileNotFoundError, TimeoutError):
                if offset + 1 == len(self.sockets):
                    raise
        raise ConnectionError

    @classmethod
    def offline_preview(cls, settings: Settings, *, admission: asyncio.BoundedSemaphore | None = None):
        client = cls(settings, admission=admission)
        client.profile = wire.OFFLINE
        client.socket = settings.preview_socket
        client.sockets = (client.socket,)
        return client

    @classmethod
    def offline_chat_tools(cls, settings: Settings, *, admission: asyncio.BoundedSemaphore | None = None):
        client = cls(settings, admission=admission)
        client.profile = wire.OFFLINE_CHAT
        client.socket = settings.chat_tools_socket
        client.sockets = (client.socket,)
        return client

    @asynccontextmanager
    async def _request(self, op: str, request: dict, source: Path | None = None, *, reserve=None, manifest=None):
        if (self.profile == wire.OFFLINE and op != "preview") or (
            (self.profile == wire.OFFLINE_CHAT) != (op in wire.CHAT_OPERATIONS)
        ):
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="permission_revoked")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wire.operation_timeout(op, self.timeout)
        if _deadline.get() is not None:
            deadline = min(deadline, _deadline.get())
        attempt = uuid.uuid4().hex
        try:
            # Charge Core admission to this attempt, before opening any worker socket.
            # Only the IPC lease is counted; a cancelled process can still be unwinding.
            async with asyncio.timeout_at(deadline), self.admission or nullcontext():
                if loop.time() >= deadline:
                    raise TimeoutError
                if request.get("apify") is True:
                    wire.check(not self.profile and op in {"prepare", "resolve"})
                    # Keep the optional paid route on its configured main worker.
                    reader, writer = await connect(self.socket, attempt, self.profile)
                else:
                    reader, writer = await self._connect(attempt, op)
                try:
                    if source:
                        request["size"] = wire.file_size(source, self.limits["max_download_bytes"])
                    remaining = int((deadline - loop.time()) * 1000)
                    if remaining <= 0:
                        raise TimeoutError
                    await wire.send(
                        writer, attempt, op, {"budget_ms": remaining, "limits": self.limits, "params": request}
                    )
                    pending = source
                    while True:
                        _, kind, body = await wire.receive(reader, attempt)
                        if kind == "heartbeat":
                            wire.fields(body)
                            continue
                        if kind == "manifest":
                            wire.fields(body, "kinds")
                            kinds = body["kinds"]
                            wire.check(reserve is not None and manifest is not None and not manifest)
                            wire.check(type(kinds) is list and 0 < len(kinds) <= self.limits["max_photos"])
                            wire.check(all(k in ("Image", "Video") for k in kinds))
                            manifest.extend("video" if k == "Video" else "photo" for k in kinds)
                            continue
                        if kind == "reserve":
                            wire.check(reserve is not None and request.get("apify") is True)
                            wire.fields(body, "url", "start", "end", "remaining_cents")
                            url = wire.string(body["url"], 256)
                            canonical = apify_link(url, shares=False)
                            original = request["url"]
                            wire.check(
                                canonical and canonical.url == url and (original == url or "/share/" in original)
                            )
                            reserve(post_code(url), body["start"], body["end"], body["remaining_cents"])
                            reserve = None
                            await wire.send(writer, attempt, "reserved", {})
                            continue
                        if kind == "upload":
                            wire.fields(body)
                            wire.check(pending is not None)
                            await wire.send_file(
                                writer,
                                pending,
                                request["size"],
                                private=op in {"preview", "chat_transform", "chat_extra"},
                            )
                            pending = None
                            continue
                        if kind == "error":
                            wire.fields(body, "code", "retryable", "retry_after")
                            code = wire.string(body["code"], 32)
                            wire.check(code in wire.ERRORS)
                            delay = body["retry_after"]
                            # A legitimate rate limit can exceed a day. Do not retry sooner.
                            maximum = float("inf") if code == "source_rate_limited" else 86400
                            raise MediaError(
                                T.DOWNLOAD_UNAVAILABLE,
                                code=code,
                                retryable=wire.flag(body["retryable"]),
                                retry_after=wire.number(delay, maximum) if delay is not None else None,
                            )
                        wire.check(kind == "result" and pending is None and reserve is None)
                        yield reader, body
                        async with asyncio.timeout(wire.IDLE):
                            wire.check(not await reader.read(1))
                        wire.check(loop.time() < deadline)
                        return
                finally:
                    # Discard queued bytes so cancellation does not flush a pending upload.
                    writer.transport.abort()
        except (TimeoutError, ConnectionError, FileNotFoundError, asyncio.IncompleteReadError) as exc:
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="worker_unavailable", retryable=True) from exc
        except (ValueError, TypeError, RecursionError, OverflowError) as exc:
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="invalid_output") from exc

    async def resolve(self, link: VideoLink, *, apify=False) -> VideoLink:
        params = {"url": link.url}
        if apify:
            params["apify"] = True
        async with self._request("resolve", params) as (_, body):
            wire.fields(body, "url")
            url = wire.string(body["url"], 8192)
            target = link if link.url == url else link.short_target(url)
            wire.check(target is not None)
            return target

    async def prepare(
        self,
        link: VideoLink,
        directory: Path,
        *,
        render: RenderOptions,
        prefer_tiktok_page: bool,
        reserve=None,
        manifest=None,
    ) -> MediaBundle:
        params = {
            "url": link.url,
            "photo_seconds": render.photo_seconds,
            "live_limit": render.live_limit,
            "prefer_tiktok_page": prefer_tiktok_page,
        }
        if reserve is not None:
            params["apify"] = True
        if not self.profile and self.public_prepare_source_bytes > self.limits["max_download_bytes"]:
            params["source_limit_bytes"] = self.public_prepare_source_bytes
        async with self._request(
            "prepare", params, **({"reserve": reserve, "manifest": manifest} if reserve else {})
        ) as (reader, body):
            bundle, files = wire.decode_bundle(body, self.limits, link, directory)
            for path, size in files:
                await wire.receive_file(reader, path, size, output=True)
            return bundle

    async def extract_audio(self, source: Path, directory: Path) -> Asset | None:
        async with self._request("audio", {}, source) as (reader, body):
            labels = wire.read_audio_labels(body, "audio", "size", "duration")
            size = wire.integer(body["size"], self.limits["max_upload_bytes"], 1)
            audio = Asset(
                f"audio-{uuid.uuid4().hex}.m4a",
                "audio",
                wire.number(body["duration"], self.limits["max_duration"] + 1),
                **labels,
            )
            await wire.receive_file(reader, audio.path(directory), size, output=True)
            return audio

    async def preview(self, source: Path, mime_type: str) -> bytes:
        wire.check(self.profile in {"", wire.OFFLINE} and mime_type in VIDEO_FORMATS)
        async with self._request("preview", {"mime": mime_type}, source) as (reader, body):
            wire.fields(body, "size")
            size = wire.integer(body["size"], PREVIEW_BYTES)
            async with asyncio.timeout(wire.IDLE):
                data = await reader.readexactly(size)
                wire.check(await reader.readexactly(32) == hashlib.sha256(data).digest())
            wire.check(not data or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))
            return data

    async def chat_transform(
        self, request: "ConversionRequest", source: Path, directory: Path
    ) -> conversion_wire.ConversionResult:
        wire.check(self.profile == wire.OFFLINE_CHAT)
        source_size = wire.file_size(source, self.limits["max_download_bytes"])
        async with self._request("chat_transform", conversion_wire.encode_request(request), source) as (reader, body):
            result = conversion_wire.decode_result(
                body, directory, self.limits["max_upload_bytes"], request, source_size
            )
            if result.path is not None:
                await wire.receive_file(reader, result.path, result.details.size)
                conversion_wire.check_file(result)
        return result

    async def extra(self, request: "ExtraRequest", directory: Path, source: Path | None = None) -> "ExtraResult":
        from services.chat_tools import extra_wire

        wire.check(self.profile == wire.OFFLINE_CHAT and request.needs_source == (source is not None))
        async with self._request("chat_extra", extra_wire.encode_request(request), source) as (reader, body):
            result = extra_wire.decode_result(request, body, directory, self.limits["max_upload_bytes"])
            if result.path is not None:
                await wire.receive_file(reader, result.path, result.size)
                extra_wire.validate_file(request, result)
        return result
