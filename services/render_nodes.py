"""One job per authenticated stream. Only the public worker may offer a file."""

import asyncio
import json
import logging
import math
import os
import re
import socket
import struct
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from core.errors import MediaError
from services.instagram_share import public_permalink
from services.links import LinkError, normalize_url
from services.quality import MediaInfo, QualityPlan
from services.resources import result_space

HEADER = struct.Struct("!4sIIIIII")
SIZE = struct.Struct("!I")
BLOCK = 65536
MAX_SOURCE = 2_000_000_000
MAX_RENDER_RATE = 50_000_000
logger = logging.getLogger("services.media")
# P-capable TDF1 peers can end with a one-byte failure instead of closing
# silently. Older receivers reject the marker as non-JSON and fall back.
FETCH_FAILURES = {
    b"A": "authentication",
    b"B": "source_blocked",
    b"R": "source_rate_limited",
    b"T": "source_temporary",
    b"U": "unavailable",
    b"H": "source_http",
    b"E": "worker_error",
}


def fetch_failure_marker(code):
    return next((marker for marker, reason in FETCH_FAILURES.items() if reason == code), b"E")


def public_target(link):
    # No share tokens, comments, signed URLs, playlists, stories or credentials.
    try:
        parts = urlsplit(link.url)
        if parts.scheme != "https" or parts.fragment or parts.username is not None or parts.port is not None:
            return None
    except ValueError:
        return None
    if link.platform == "YouTube" and re.fullmatch(
        r"https://(?:www[.])?(?:youtube[.]com/(?:watch[?]v=|shorts/)|youtu[.]be/)[a-zA-Z0-9_-]{11}", link.url
    ):
        return link.url
    if parts.query:
        return None
    if link.platform == "TikTok" and re.fullmatch(
        r"https://www[.]tiktok[.]com/@[a-zA-Z0-9._]+/(video|photo)/[0-9]+/?", link.url
    ):
        return link.url
    if link.platform == "Instagram":
        target = public_permalink(link.url)
        return target.url if target else None
    if link.platform in {"Rutube", "Twitch"}:
        try:
            canonical = normalize_url(link.url)
        except LinkError:
            return None
        # The worker boundary accepts the exact canonical post, not an alias
        # containing a share selector or access token that happens to normalize.
        return link.url if canonical.platform == link.platform and canonical.url == link.url else None
    patterns = {
        "Vimeo": r"https://(?:www[.])?vimeo[.]com/[0-9]+/?",
        "Pinterest": r"https://(?:www[.])?pinterest[.]com/pin/[0-9]+/?",
        "Reddit": r"https://(?:www[.])?reddit[.]com/r/[A-Za-z0-9_]+/comments/[a-z0-9]+(?:/[A-Za-z0-9_]+)?/?",
        "VK": r"https://(?:www[.])?(?:vk[.]com|vkvideo[.]ru)/(?:video|clip)-?[0-9]+_[0-9]+/?",
        "X": r"https://(?:www[.])?(?:x|twitter)[.]com/[a-zA-Z0-9_]{1,15}/status/[0-9]+/?",
    }
    if link.platform in patterns and re.fullmatch(patterns[link.platform], link.url):
        return link.url
    return None


# Idle timeout counts *lack of progress*, not the length of a video.
NODE_IDLE = 8.0
PROBE_AFTER = 60.0
RETRY_AFTER = 12.0


def fetch_class(link, params):
    path = urlsplit(link.url).path
    return (link.platform, "album" if "/photo/" in path or "/p/" in path else "clip", params.get("slideshow", True))


def peer_uid(writer):
    sock = writer.get_extra_info("socket")
    if sock and hasattr(socket, "SO_PEERCRED"):
        # The VPS assigns a separate SSH/bridge account to each physical node.
        return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    return None


@dataclass(frozen=True)
class Sample:
    seconds: float
    when: float


def output_budget(info, plan, limit):
    # The transport ceiling is not the expected amount of scratch or traffic.
    payload = (plan.video_bitrate + plan.audio_bitrate) * info.duration / 8
    return min(limit, max(1, math.ceil(payload * 1.10) + 128 * 1024))


def stage(name, platform, outcome, start, *, reason=None):
    logger.info(
        "media_stage stage=%s platform=%s outcome=%s elapsed_ms=%d%s",
        name,
        platform,
        outcome,
        round((time.monotonic() - start) * 1000),
        f" reason={reason}" if reason else "",
    )


async def frame_size(reader, progress):
    while True:
        async with asyncio.timeout(NODE_IDLE):
            (length,) = SIZE.unpack(await reader.readexactly(SIZE.size))
        if length or not progress:
            return length


async def ack(reader, writer, header, timeout):
    async with asyncio.timeout(timeout):
        writer.write(header)
        await writer.drain()
        return await reader.readexactly(1)


async def verify_assets(bundle, settings, limits):
    # This runs in the isolated public worker, never Core. Read stream headers,
    # not every packet or frame, and probe each distinct delivered file once.
    from services import media_wire as wire
    from services.media import MediaTools

    tools = MediaTools(settings)
    checked = {}
    for asset in bundle.assets:
        path = asset.path(bundle.directory)
        if asset.kind == "document":
            # Byte-signature/format and length were checked by receive_file.
            continue
        if path not in checked:
            checked[path] = await tools.probe(path)
        info = checked[path]
        if asset.kind == "photo":
            wire.check(info.video_codec in {"mjpeg", "png"} and not info.audio_codec)
        elif asset.kind == "audio":
            wire.check(not info.video_codec and bool(info.audio_codec))
        else:
            wire.check(info.copy_video and info.copy_audio and info.stream_count == 1 + bool(info.audio_codec))
        if asset.kind != "audio":
            wire.check(0 < info.width * info.height <= 80_000_000)
            wire.check(not asset.width or asset.width == info.width)
            wire.check(not asset.height or asset.height == info.height)
        if asset.kind != "photo":
            wire.check(0 < info.duration <= limits["max_duration"] + 1)
            wire.check(not asset.duration or abs(asset.duration - info.duration) <= 1)


class RenderNodes:
    """One operation per SSH bridge. Slow or busy nodes never own a retry."""

    def __init__(self, mbps: int, *, clock=time.monotonic, max_fetches=1):
        if not 1 <= mbps <= 1000:
            raise ValueError("Invalid measured transfer speed")
        self.mbps = mbps
        self.clock = clock
        self.max_fetches = max_fetches
        self.active_fetches = 0
        self.active = 0  # Accepted PC jobs; waiting SSH bridges are counted separately.
        self.idle = deque()
        self.timings = {}
        self.retry_at = {}
        self.seen = {}

    def observe(self, route, remote, elapsed, peer=None):
        key = (route, remote, peer)
        old = self.timings.get(key)
        now = self.clock()
        weight = 0.7 if old and now - old.when < PROBE_AFTER else 0
        self.timings[key] = Sample((old.seconds if old else 0) * weight + elapsed * (1 - weight), now)

    def preferred(self, route, peer):
        now = self.clock()
        if now < self.retry_at.get((route, peer), 0):
            return False
        local = self.timings.get((route, False, None))
        remote = self.timings.get((route, True, peer))
        return not (
            local and remote and now - min(local.when, remote.when) < PROBE_AFTER and remote.seconds >= local.seconds
        )

    async def fetch(self, link, directory, settings, params, *, source_lock=None, return_limit=None):
        if self.active_fetches >= self.max_fetches:
            stage("node_fetch", link.platform, "busy", time.monotonic(), reason="capacity")
            return None
        self.active_fetches += 1
        try:
            return await self._fetch(link, directory, settings, params, source_lock, return_limit)
        finally:
            self.active_fetches -= 1

    async def _fetch(self, link, directory, settings, params, source_lock, return_limit):
        from services import media_wire as wire

        started = time.monotonic()
        if settings.profile or settings.cookies_file:
            stage("node_fetch", link.platform, "fallback", started, reason="authorized")
            return None
        target = public_target(link)
        if not target:
            stage("node_fetch", link.platform, "fallback", started, reason="noncanonical")
            return None
        if not self.idle:
            stage("node_fetch", link.platform, "no_node", started)
            return None
        keys = {"url", "photo_seconds", "live_limit", "prefer_tiktok_page"}
        if params.keys() not in (keys, keys | {"slideshow"}) or params["url"] != link.url:
            stage("node_fetch", link.platform, "fallback", started, reason="parameters")
            return None
        limits = {key: getattr(settings, key) for key in wire.LIMITS}
        payload = json.dumps({"params": {**params, "url": target}, "limits": limits}, allow_nan=False).encode()
        if len(payload) > 8192:
            return None
        route = fetch_class(link, params)
        retrying = set()
        # Snapshot the offers at entry; reconnects are for subsequent jobs.
        for _ in range(len(self.idle)):
            if not self.idle:
                break
            reader, writer = self.idle.popleft()
            if reader.at_eof() or writer.is_closing():
                writer.close()
                continue
            peer = peer_uid(writer)
            if peer not in retrying and not self.preferred(route, peer):
                self.idle.append((reader, writer))
                continue
            started = time.monotonic()
            paths = []
            outcome = "disconnected"
            reason = None
            accepted = False
            try:
                async with asyncio.timeout(settings.request_timeout):
                    reply = await ack(reader, writer, HEADER.pack(b"TDF1", len(payload), 0, 0, 0, 0, 0), 0.6)
                    if reply not in (b"+", b"P"):
                        outcome = "busy"
                        continue
                    accepted = True
                    self.active += 1
                    writer.write(payload)
                    async with asyncio.timeout(NODE_IDLE):
                        await writer.drain()
                    length = await frame_size(reader, reply == b"P")
                    wire.check(0 < length <= wire.HEADER_LIMIT)
                    async with asyncio.timeout(NODE_IDLE):
                        raw = await reader.readexactly(length)
                    if reply == b"P" and length == 1:
                        reason = FETCH_FAILURES.get(raw)
                        if reason is not None:
                            # A source-side failure is not a broken connection.
                            # Leave the authoritative local public path intact.
                            outcome = "fallback"
                            return None
                        outcome = "invalid"
                        continue
                    body = wire.parse_json(raw)
                    output_limits = limits
                    if return_limit is not None:
                        # A large source allowance does not enlarge Core's retained
                        # bundle. Reject oversize manifests before reading any body.
                        output_limits = {
                            **limits,
                            "max_download_bytes": min(return_limit, limits["max_download_bytes"]),
                        }
                    bundle, paths = wire.decode_bundle(body, output_limits, link, directory)
                    wire.check(not bundle.comment and not bundle.motion_pending)
                    # No local scratch permit while the PC is fetching or encoding.
                    # Reserve the exact returned size; small replies can coexist
                    # with a local source without oversubscribing its tmpfs.
                    async with result_space(source_lock, directory, sum(size for _, size in paths)) as fits:
                        if not fits:
                            outcome = "budget"
                            continue
                        for path, size in paths:
                            await wire.receive_file(reader, path, size, output=True)
                    await verify_assets(bundle, settings, limits)
                    paths = []
                    self.observe(route, True, time.monotonic() - started, peer)
                    outcome = "ok"
                    self.retry_at.pop((route, peer), None)
                    return bundle
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except TimeoutError:
                outcome = "timeout"
            except (OSError, EOFError):
                outcome = "disconnected"
            except (MediaError, ValueError, TypeError, RecursionError):
                outcome = "invalid"
            finally:
                stage("node_fetch", link.platform, outcome, started, reason=reason)
                if accepted:
                    self.active -= 1
                if accepted and outcome in {"timeout", "disconnected", "invalid"}:
                    self.retry_at[route, peer] = self.clock() + RETRY_AFTER
                    retrying.add(peer)
                writer.close()
                for path, _ in paths:
                    path.unlink(missing_ok=True)
        return None

    def close(self):
        while self.idle:
            self.idle.popleft()[1].close()

    def accept(self, reader, writer):
        for other, stream in tuple(self.idle):
            if other.at_eof() or stream.is_closing():
                self.idle.remove((other, stream))
                stream.close()
        if len(self.idle) >= 8:
            writer.close()
            return
        peer = peer_uid(writer)
        now = self.clock()
        if peer in self.seen and now - self.seen[peer] >= PROBE_AFTER:
            self.timings = {key: val for key, val in self.timings.items() if not (key[1] and key[2] == peer)}
        self.seen[peer] = now
        self.idle.append((reader, writer))

    async def render(self, source: Path, target: Path, info: MediaInfo, plan: QualityPlan, limit: int) -> bool:
        # TDR1's audio contract is stream copy. Use the local encoder or TDF1 for
        # jobs which need audio transcode rather than quietly overriding the plan.
        started = time.monotonic()
        if not self.idle:
            stage("remote_render", "media", "no_node", started)
            return False
        if plan.copy_video or info.hdr or (info.audio_codec and not plan.copy_audio):
            reason = "video_copy" if plan.copy_video else "hdr" if info.hdr else "audio_conversion"
            stage("remote_render", "media", "fallback", started, reason=reason)
            return False
        if not 80000 <= plan.video_bitrate <= MAX_RENDER_RATE or not 1 <= limit <= MAX_SOURCE:
            stage("remote_render", "media", "budget", started, reason="plan_limits")
            return False
        size = source.stat().st_size
        budget = output_budget(info, plan, limit)
        transfer = (size + budget) * 8 / (self.mbps * 1_000_000)
        work = info.duration * info.width * info.height * (info.frame_rate or 30) / (1280 * 720 * 30)
        if not 0 < size <= MAX_SOURCE:
            stage("remote_render", "media", "budget", started, reason="source_size")
            return False
        if transfer + 0.35 + work / 18 >= work / 4:
            stage("remote_render", "media", "slower", started, reason="transfer_estimate")
            return False
        route = ("render", plan.bounds)
        retrying = set()
        with source.open("rb") as stream:
            if stream.read(8)[4:] != b"ftyp":
                stage("remote_render", "media", "fallback", started, reason="source_format")
                return False
            for _ in range(len(self.idle)):
                if not self.idle:
                    break
                stream.seek(0)
                reader, writer = self.idle.popleft()
                if reader.at_eof() or writer.is_closing():
                    writer.close()
                    continue
                peer = peer_uid(writer)
                if peer not in retrying and self.clock() < self.retry_at.get((route, peer), 0):
                    self.idle.append((reader, writer))
                    continue
                started = time.monotonic()
                temporary = None
                outcome = "disconnected"
                accepted = False
                try:
                    async with asyncio.timeout(transfer * 2 + work / 6 + 8):
                        reply = await ack(
                            reader, writer, HEADER.pack(b"TDR1", size, budget, plan.video_bitrate, *plan.bounds), 0.4
                        )
                        if reply not in (b"+", b"P"):
                            outcome = "busy"
                            continue
                        accepted = True
                        self.active += 1
                        while chunk := stream.read(BLOCK):
                            writer.write(chunk)
                            async with asyncio.timeout(NODE_IDLE):
                                await writer.drain()
                        length = await frame_size(reader, reply == b"P")
                        if reply == b"P" and length == 1:
                            async with asyncio.timeout(NODE_IDLE):
                                outcome = "busy" if await reader.readexactly(1) == b"-" else "invalid"
                            continue
                        if not 12 <= length <= budget:
                            outcome = "invalid"
                            continue
                        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".node-", delete=False) as output:
                            temporary = Path(output.name)
                            async with asyncio.timeout(NODE_IDLE):
                                head = await reader.readexactly(12)
                            if head[4:8] != b"ftyp":
                                outcome = "invalid"
                                continue
                            output.write(head)
                            length -= len(head)
                            while length:
                                async with asyncio.timeout(NODE_IDLE):
                                    part = await reader.readexactly(min(BLOCK, length))
                                output.write(part)
                                length -= len(part)
                        os.replace(temporary, target)
                        self.retry_at.pop((route, peer), None)
                        outcome = "ok"
                        return True
                except asyncio.CancelledError:
                    outcome = "cancelled"
                    raise
                except TimeoutError:
                    outcome = "timeout"
                except (OSError, EOFError):
                    outcome = "disconnected"
                finally:
                    if accepted:
                        self.active -= 1
                    if accepted and outcome in {"timeout", "disconnected", "invalid"}:
                        self.retry_at[route, peer] = self.clock() + RETRY_AFTER
                        retrying.add(peer)
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
                    stage("remote_render", "media", outcome, started)
                    writer.close()
        return False
