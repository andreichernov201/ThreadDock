"""Each Unix socket connection serves at most one media request. Core tracks delivery to Telegram."""

import asyncio
import hashlib
import logging
import shutil
import tempfile
import time
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

from config import PUBLIC_PREPARE_SOURCE_MAX_BYTES
from core import texts as T
from core.errors import MediaError
from core.instagram_apify import child_fingerprint
from core.models import MediaBundle, RenderOptions
from services import media_wire as wire
from services.apify import Apify, PublicImageCandidate, PublicItem
from services.apify_fallback import fallback_request
from services.apify_video import prepare_video, verify_candidate
from services.cookies import local_scope
from services.http import PublicHttp
from services.links import VideoLink, normalize_url
from services.local_media import LocalMedia
from services.media import MediaTools
from services.media_stages import media_stage
from services.preview import PREVIEW_BYTES, VIDEO_FORMATS, preview_command
from services.processes import run_process
from services.resources import Governor, SourceScratch, source_permit
from worker.settings import WorkerSettings


def require_chat_worker(settings: WorkerSettings) -> None:
    if settings.profile != wire.OFFLINE_CHAT:
        raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="worker_unavailable")


async def send_manifest(writer, attempt, items):
    await wire.send(
        writer,
        attempt,
        "manifest",
        {
            "kinds": [item.kind for item in items],
            "identity": child_fingerprint(tuple(item.shortcode for item in items)),
        },
    )


async def execute(
    settings: WorkerSettings,
    op: str,
    params: dict,
    directory: Path,
    *,
    verified=None,
    apify_entries=None,
    source_lock=None,
    return_limit=None,
    album=None,
):
    if op in wire.CHAT_OPERATIONS:
        require_chat_worker(settings)
        if op == "chat_transform":
            from services.chat_tools import conversion_wire
            from services.chat_tools.media_processor import ChatMediaProcessor

            request = conversion_wire.decode_request(params)
            result = await ChatMediaProcessor(settings).process(request, directory / "input", directory)
            return conversion_wire.encode_result(result, settings.max_upload_bytes)
        from services.chat_tools import extra_wire
        from services.chat_tools.extras_processor import process_extra

        request = extra_wire.decode_request(params)
        result = await process_extra(
            settings, request, directory / "input" if request.needs_source else None, directory
        )
        return extra_wire.encode_result(request, result, directory, settings.max_upload_bytes)
    if op == "preview":
        result = await run_process(
            preview_command(settings.ffmpeg, directory / "input", params["mime"]),
            timeout=4,
            output_limit=PREVIEW_BYTES,
            resource="compute",
        )
        data = result.stdout if not result.returncode else b""
        return {"size": len(data)}, data
    if op == "slideshow":
        wire.check(not settings.profile and album is not None)
        render = RenderOptions(wire.integer(params["photo_seconds"], 10), wire.integer(params["live_limit"], 10))
        video, sound = await MediaTools(settings).slideshow_from_originals(album, directory, render)
        return wire.encode_bundle(MediaBundle(directory, "", "TikTok", "", video, has_audio=sound), settings)
    if op == "audio":
        asset = await MediaTools(settings).extract_audio(directory / "input", directory)
        if not asset:
            raise MediaError(T.DOWNLOAD_NO_AUDIO, code="no_audio")
        path = asset.path(directory)
        return {
            "size": wire.file_size(path, settings.max_upload_bytes),
            "duration": asset.duration,
            **wire.audio_labels(asset),
        }, [path]
    wire.check(op in {"prepare", "resolve"})
    link = normalize_url(wire.string(params.get("url"), 8192))
    wire.check(not link.is_live)
    async with PublicHttp(download_timeout=settings.download_timeout) as http:
        media = LocalMedia(settings, http)
        if op == "resolve":
            wire.check(link.is_short)
            if "apify" in params:
                wire.fields(params, "url", "apify")
                wire.check(wire.flag(params["apify"]) and settings.apify_enabled and not settings.profile)
                return {"url": (await Apify(http, settings).resolve_share(link)).url}, []
            wire.fields(params, "url")
            return {"url": (await media.resolve(link)).url}, []
        keys = ("url", "photo_seconds", "live_limit", "prefer_tiktok_page")
        options = {}
        if "slideshow" in params:
            keys += ("slideshow",)
            options["slideshow"] = wire.flag(params["slideshow"])
        if "apify_provider" in params:
            wire.fields(params, *keys, "apify_provider")
            route = fallback_request(link)
            wire.check(
                settings.apify_enabled
                and not settings.profile
                and route is not None
                and route == verified
                and route.provider == params["apify_provider"]
                and route.canonical_url == link.url
                and not wire.flag(params["prefer_tiktok_page"])
            )
            render = RenderOptions(
                wire.integer(params["photo_seconds"], 10), wire.integer(params["live_limit"], 10), **options
            )
            async with source_permit(source_lock):
                return wire.encode_bundle(await prepare_video(http, settings, link, route, directory, render), settings)
        if "apify" in params:
            wire.fields(params, *keys, "apify")
            wire.check(wire.flag(params["apify"]) and settings.apify_enabled and not settings.profile)
            render = RenderOptions(
                wire.integer(params["photo_seconds"], 10), wire.integer(params["live_limit"], 10), **options
            )
            wire.check(not wire.flag(params["prefer_tiktok_page"]))
            wire.check(verified is not None)
            async with source_permit(source_lock):
                return wire.encode_bundle(
                    await Apify(http, settings).prepare(
                        link, directory, render, verified, prepared_entries=apify_entries
                    ),
                    settings,
                )
        wire.fields(params, *keys)
        render = RenderOptions(
            wire.integer(params["photo_seconds"], 10), wire.integer(params["live_limit"], 10), **options
        )
        prefer = wire.flag(params["prefer_tiktok_page"])
        scope = local_scope(settings, use_cookies=bool(settings.profile))
        comment = asyncio.create_task(media.comments.text(link)) if link.comment_id else None
        try:
            nodes = settings.render_nodes if not settings.profile and not comment else None
            bundle = (
                await nodes.fetch(link, directory, settings, params, source_lock=source_lock, return_limit=return_limit)
                if nodes
                else None
            )
            if bundle is None:
                from services.render_nodes import fetch_class

                local_start = time.monotonic()
                async with source_permit(source_lock):
                    bundle = await media.prepare(
                        link.without_comment if comment else link, directory, render, prefer, scope
                    )
                    if nodes:
                        nodes.observe(fetch_class(link, params), False, time.monotonic() - local_start)
            if comment:
                bundle = replace(bundle, comment=await comment)
        finally:
            if comment:
                comment.cancel()
                await asyncio.gather(comment, return_exceptions=True)
        return wire.encode_bundle(bundle, settings)


async def _heartbeat(reader, writer, attempt, streaming):
    while True:
        await asyncio.sleep(1)
        if streaming.is_set():
            await asyncio.Future()
        if reader.at_eof() or writer.is_closing():
            raise ConnectionError
        await wire.send(writer, attempt, "heartbeat", {})


async def _watch_disconnect(reader):
    # After the upload, any additional bytes or EOF are cancellation.
    await reader.read(1)
    raise ConnectionError


async def _race(operation, watchdog):
    job = asyncio.create_task(operation)
    guard = asyncio.create_task(watchdog)
    try:
        await asyncio.wait([job, guard], return_when=asyncio.FIRST_COMPLETED)
        if guard.done():
            guard.result()
        return job.result()
    finally:
        job.cancel()
        guard.cancel()
        await asyncio.gather(job, guard, return_exceptions=True)


class Server:
    def __init__(self, settings: WorkerSettings):
        self.settings = settings
        self.slot = asyncio.Semaphore(settings.slots)
        self.apify_slot = asyncio.Lock()
        self.governor = Governor(settings.slots)
        self.large_source = (
            SourceScratch(
                Path(tempfile.gettempdir()), settings.public_prepare_source_bytes + 2 * settings.max_upload_bytes
            )
            if settings.public_prepare_source_bytes > settings.max_download_bytes and settings.slots > 1
            else None
        )
        self.active = set()
        self.clients = set()

    async def handle(self, reader, writer):
        if len(self.clients) >= 32:
            writer.close()
            return
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            attempt, kind, hello = await wire.receive(reader)
            wire.check(kind == "hello" and hello == {"profile": self.settings.profile})
            await wire.send(writer, attempt, "ready", hello)
            _, op, request = await wire.receive(reader, attempt)
            wire.check(self.settings.profile != wire.OFFLINE or op == "preview")
            wire.check((self.settings.profile == wire.OFFLINE_CHAT) == (op in wire.CHAT_OPERATIONS))
            wire.check(attempt not in self.active)
            self.active.add(attempt)
            try:
                await self._run(reader, writer, attempt, op, request)
            finally:
                self.active.remove(attempt)
        except Exception:
            # Protocol errors, broken pipes, untrusted exception text: fail closed.
            pass
        finally:
            writer.close()
            self.clients.discard(task)

    async def shutdown(self):
        tasks = list(self.clients)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, reader, writer, attempt, op, request):
        wire.fields(request, "budget_ms", "limits", "params")
        remaining = wire.integer(request["budget_ms"], wire.MAX_BUDGET_MS, 1) / 1000
        timeout = min(wire.operation_timeout(op, self.settings.request_timeout), remaining)
        limits = wire.fields(request["limits"], *wire.LIMITS)
        params = request["params"]
        wire.check(type(params) is dict)
        source_limit = 0
        if "source_limit_bytes" in params:
            wire.check(op == "prepare" and not self.settings.profile)
            params = params.copy()
            source_limit = min(
                self.settings.public_prepare_source_bytes,
                wire.integer(params.pop("source_limit_bytes"), PUBLIC_PREPARE_SOURCE_MAX_BYTES, 1),
            )
        settings = replace(
            self.settings,
            public_prepare_source_bytes=source_limit,
            **{
                key: min(getattr(self.settings, key), wire.integer(limits[key], maximum, 1))
                for key, maximum in wire.LIMITS.items()
            },
        )
        async with asyncio.timeout(timeout):
            try:
                streaming = asyncio.Event()
                await _race(
                    self._lease(reader, writer, attempt, settings, op, params, streaming),
                    _heartbeat(reader, writer, attempt, streaming),
                )
            except MediaError as error:
                await wire.send(
                    writer,
                    attempt,
                    "error",
                    {
                        "code": wire.error_code(error.code),
                        "retryable": error.retryable,
                        "retry_after": error.retry_after,
                    },
                )

    async def _lease(self, reader, writer, attempt, settings, op, params, streaming):
        queued = time.monotonic()
        temp = settings.disk_spool or Path(tempfile.gettempdir())
        paid = op == "prepare" and ("apify" in params or "apify_provider" in params)
        # Observe the account only after owning the single paid route and source
        # scratch permit; the Egress freshness window must cover the actual POST.
        async with (
            self.apify_slot if paid else nullcontext(),
            self.slot,
            source_permit(self.large_source if paid or op not in {"prepare", "resolve"} else None),
            self.governor.admit(temp) as limit,
        ):
            logging.getLogger("services.media_stages").info(
                "media_stage stage=worker_queue elapsed_ms=%d", round((time.monotonic() - queued) * 1000)
            )
            if limit < settings.slots:
                settings = replace(settings, threads=1)
            if settings.disk_spool is not None and op != "resolve":
                needed = settings.max_download_bytes + 2 * settings.max_upload_bytes + 16 * 1024**2
                if shutil.disk_usage(temp).free < needed:
                    raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full", retryable=True)
            with tempfile.TemporaryDirectory(prefix="media-", dir=temp) as tmp:
                directory = Path(tmp)
                needs_source = op in {"audio", "preview"}
                if op in wire.CHAT_OPERATIONS:
                    require_chat_worker(settings)
                    params = params.copy()
                    size = params.pop("size", None)
                    if op == "chat_transform":
                        from services.chat_tools import conversion_wire

                        conversion_wire.decode_request(params)
                        needs_source = True
                    else:
                        from services.chat_tools import extra_wire

                        needs_source = extra_wire.decode_request(params).needs_source
                    wire.check(needs_source == (size is not None))
                else:
                    size = params.get("size")
                album = None
                if op == "slideshow":
                    wire.check(not settings.profile)
                    wire.fields(params, "album", "photo_seconds", "live_limit")
                    album, files = wire.decode_bundle(
                        params["album"],
                        {name: getattr(settings, name) for name in wire.LIMITS},
                        VideoLink("", "TikTok"),
                        directory,
                    )
                    wire.check(
                        not album.video
                        and not album.media
                        and album.originals
                        and not album.story
                        and not album.motion_pending
                    )
                    if shutil.disk_usage(directory).free < sum(size for _, size in files) + settings.max_upload_bytes:
                        raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full")
                    await wire.send(writer, attempt, "upload_album", {})
                    for path, size in files:
                        await wire.receive_file(reader, path, size, output=True)
                if needs_source:
                    if op == "preview":
                        wire.fields(params, "size", "mime")
                        wire.check(settings.profile in {"", wire.OFFLINE} and params["mime"] in VIDEO_FORMATS)
                    elif op == "audio":
                        wire.fields(params, "size")
                    if op in wire.CHAT_OPERATIONS:
                        size = wire.integer(size, wire.LIMITS["max_download_bytes"], 1)
                        if size > settings.max_download_bytes:
                            raise MediaError(T.SERVICES_PROCESSES_DOWNLOAD_TOO_LARGE, code="input_file_too_large")
                    else:
                        size = wire.integer(size, settings.max_download_bytes, 1)
                    if shutil.disk_usage(directory).free < size + 16 * 1024**2:
                        raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full")
                    await wire.send(writer, attempt, "upload", {})
                    await wire.receive_file(reader, directory / "input", size)
                # Only public extraction can use the larger source allowance. The
                # normal IPC upload, body and retained-bundle limits still apply.
                extraction = settings
                if op == "prepare" and settings.public_prepare_source_bytes > settings.max_download_bytes:
                    extraction = replace(settings, max_download_bytes=settings.public_prepare_source_bytes)
                options = (
                    {"source_lock": self.large_source} if op == "prepare" and self.large_source and not paid else {}
                )
                if album is not None:
                    options["album"] = album
                if (
                    op == "prepare"
                    and extraction.render_nodes
                    and extraction.max_download_bytes != settings.max_download_bytes
                ):
                    options["return_limit"] = settings.max_download_bytes
                if op == "prepare" and "apify_provider" in params:
                    wire.check(settings.apify_enabled and not settings.profile and "apify" not in params)
                    link = normalize_url(wire.string(params.get("url"), 8192))
                    route = fallback_request(link)
                    wire.check(
                        route is not None
                        and route.canonical_url == link.url
                        and route.provider == params["apify_provider"]
                    )
                    async with PublicHttp(download_timeout=settings.download_timeout) as http:
                        await _race(verify_candidate(http, route), _watch_disconnect(reader))
                        start, end, remaining_cents, *usage = await _race(
                            Apify(http, settings).limits(), _watch_disconnect(reader)
                        )
                    # Generic paid routes require a fresh measured account observation.
                    wire.check(len(usage) == 2)
                    await wire.send(
                        writer,
                        attempt,
                        "reserve",
                        {
                            "provider": route.provider,
                            "url": route.canonical_url,
                            "publication_id": route.publication_id,
                            "start": start,
                            "end": end,
                            "remaining_cents": remaining_cents,
                            "account_usage_microusd": usage[0],
                            "observed_at": usage[1],
                        },
                    )
                    _, kind, decision = await wire.receive(reader, attempt)
                    wire.check(kind == "reserved" and decision == {})
                    options["verified"] = route
                if op == "prepare" and "apify" in params:
                    wire.check(wire.flag(params["apify"]) and settings.apify_enabled and not settings.profile)
                    link = normalize_url(wire.string(params.get("url"), 8192))
                    async with PublicHttp(download_timeout=settings.download_timeout) as http:
                        provider = Apify(http, settings)
                        verified = await _race(
                            provider.verify_public(link, allow_image_shell=True), _watch_disconnect(reader)
                        )
                        image_shell = isinstance(verified[1], PublicImageCandidate)
                        if not image_shell:
                            await send_manifest(writer, attempt, verified[1])
                        start, end, remaining_cents, *usage = await _race(provider.limits(), _watch_disconnect(reader))
                    measured = dict(zip(("account_usage_microusd", "observed_at"), usage, strict=True)) if usage else {}
                    await wire.send(
                        writer,
                        attempt,
                        "reserve",
                        {
                            "url": verified[0].url,
                            "start": start,
                            "end": end,
                            "remaining_cents": remaining_cents,
                            **({"image_shell": True} if image_shell else {}),
                            **measured,
                        },
                    )
                    _, kind, decision = await wire.receive(reader, attempt)
                    wire.check(kind == "reserved" and decision == {})
                    if image_shell:
                        # One reserved metadata lookup. A shell alone cannot
                        # declare a manifest; the exact single Image must be
                        # confirmed before fetching even its CDN URL.
                        canonical, candidate = verified
                        with media_stage("instagram_apify_actor", "Instagram"):
                            entries = await _race(
                                Apify(None, settings).entries(canonical, candidate), _watch_disconnect(reader)
                            )
                        items = (PublicItem(candidate.shortcode, "Image"),)
                        await send_manifest(writer, attempt, items)
                        _, kind, decision = await wire.receive(reader, attempt)
                        wire.check(kind == "manifest_accepted" and decision == {})
                        verified = canonical, items
                        options["apify_entries"] = entries
                    options["verified"] = verified
                body, files = await _race(
                    execute(extraction, op, params, directory, **options), _watch_disconnect(reader)
                )
                if op == "prepare" and sum(size for _, size in body["files"]) > settings.max_download_bytes * 2:
                    raise MediaError(T.SERVICES_PROCESSES_DOWNLOAD_TOO_LARGE, code="file_too_large")
                streaming.set()
                await wire.send(writer, attempt, "result", body)
                if op == "preview":
                    writer.write(files + hashlib.sha256(files).digest())
                    await writer.drain()
                elif op == "audio":
                    await wire.send_file(writer, files[0], body["size"])
                elif op in wire.CHAT_OPERATIONS and files:
                    size = body["details"]["size"] if op == "chat_transform" else body["size"]
                    await wire.send_file(writer, files[0], size, private=True)
                elif op in {"prepare", "slideshow"}:
                    for path, (_, size) in zip(files, body["files"], strict=True):
                        await wire.send_file(writer, path, size)
