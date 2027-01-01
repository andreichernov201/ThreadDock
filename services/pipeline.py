"""Resolve requests, own cache publication and select the media execution route."""

import asyncio
import errno
import logging
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import CacheScope, MediaBundle, RenderOptions
from core.paths import local_path
from services.apify_fallback import can_fallback, fallback_request
from services.apify_requests import apify_link
from services.cookies import cookie_path
from services.links import VideoLink, normalize_url
from services.media_ipc import RemoteMedia
from services.media_stages import media_stage
from services.ports import MediaCache, MediaExecutor
from services.processes import directory_size, remove_directory
from services.publication_manifest import PublicationManifest
from services.scratch_capacity import ScratchCapacity

if TYPE_CHECKING:
    from services.http import PublicHttp
    from services.local_media import LocalMedia

logger = logging.getLogger(__name__)


class KeyedLocks:
    def __init__(self):
        self._entries: dict[str, tuple[asyncio.Lock, int]] = {}

    @asynccontextmanager
    async def hold(self, key: str):
        lock, users = self._entries.get(key, (asyncio.Lock(), 0))
        self._entries[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            _, users = self._entries[key]
            if users == 1:
                del self._entries[key]
            else:
                self._entries[key] = (lock, users - 1)


class MediaPipeline:
    local: "LocalMedia | None"

    def __init__(
        self,
        settings: Settings,
        database: MediaCache,
        http: "PublicHttp | None",
        *,
        executor: MediaExecutor | None = None,
        media_root: Path | None = None,
    ):
        self.settings, self.database = settings, database
        self._operational_errors = (sqlite3.OperationalError,)
        pinned_root = settings.media_disk_spool or settings.storage_media_scratch
        if pinned_root is not None and media_root != pinned_root:
            raise ValueError("Missing configured media work directory")
        if settings.storage_mode == "sqlcipher":
            import sqlcipher3

            self._operational_errors += (sqlcipher3.OperationalError,)
        self.admission: asyncio.BoundedSemaphore | None = None
        self.scratch = ScratchCapacity(settings.effective_media_min_free_bytes, self.maintain)
        self.local = None
        self.executor: MediaExecutor | None = executor
        if settings.media_mode == "isolated":
            if executor is not None:
                raise ValueError("Isolated mode requires IPC")
            self.admission = (
                asyncio.BoundedSemaphore(settings.media_shared_slots) if settings.media_shared_slots else None
            )
            self.executor = RemoteMedia(settings, admission=self.admission, scratch=self.scratch)
        else:
            # Core does not load extractors when all media work is sent over IPC.
            from services.local_media import LocalMedia

            self.local = LocalMedia(settings, http)
        self.locks = KeyedLocks()
        self._public_posts = {}
        self._instagram_retry_at = 0.0
        self._instagram_probe = asyncio.Lock()
        self.media_root = media_root if media_root is not None else settings.data_dir
        self.leases: dict[Path, int] = {}
        self.work = local_path(self.media_root, "work")
        self.cache = local_path(self.media_root, "cache")
        self.work.mkdir(parents=True, exist_ok=True)
        self.cache.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def _source_request(self, link: VideoLink, *, confirm_probe: bool = True):
        if link.platform != "Instagram":
            yield
            return
        async with AsyncExitStack() as probe:
            deadline = self._instagram_retry_at
            remaining = deadline - time.monotonic()
            if deadline and remaining <= 0:
                # After the pause, let one request check the source before opening the queue.
                await probe.enter_async_context(self._instagram_probe)
                deadline = self._instagram_retry_at
                remaining = deadline - time.monotonic()
                if not deadline:
                    await probe.aclose()
            if remaining > 0:
                raise MediaError(
                    T.SERVICES_HTTP_SOURCE_DENIED,
                    code="source_rate_limited",
                    retryable=True,
                    retry_after=remaining,
                )
            try:
                yield
            except MediaError as error:
                if error.code == "source_rate_limited" or (
                    error.code == "source_http" and error.retry_after is not None
                ):
                    if error.retry_after is None:
                        error.retry_after = 60.0
                    self._instagram_retry_at = max(self._instagram_retry_at, time.monotonic() + error.retry_after)
                raise
            else:
                if confirm_probe and self._instagram_retry_at == deadline:
                    self._instagram_retry_at = 0.0

    def _local(self) -> "LocalMedia":
        if self.local is None:
            raise RuntimeError("Local media adapter is not configured")
        return self.local

    def _check_roots(self) -> None:
        local_path(self.media_root, "work")
        local_path(self.media_root, "cache")

    def clean_work(self) -> None:
        # Called once before workers start; no active jobs can own these directories.
        local_path(self.media_root, "work")
        for directory in self.work.iterdir():
            if directory.is_dir() and not directory.is_symlink():
                remove_directory(directory, local_path(self.media_root, "work"))

    @contextmanager
    def using(self, bundle: MediaBundle):
        self._check_roots()
        local_path(self.cache, bundle.directory.relative_to(self.cache))
        path = bundle.directory.resolve()
        self.leases[path] = self.leases.get(path, 0) + 1
        try:
            yield
        finally:
            self.leases[path] -= 1
            if not self.leases[path]:
                del self.leases[path]

    async def fetch(
        self,
        url: str,
        *,
        scope: CacheScope = CacheScope("local"),
        force: bool = False,
        render: RenderOptions = RenderOptions(),
        audio: bool = False,
        allow_apify_source: bool = False,
        allow_video_fallback: bool = False,
        requester: int = 0,
        source_manifest: PublicationManifest | None = None,
    ) -> MediaBundle:
        cookie_path(self.settings, scope)
        link = normalize_url(url)
        if link.platform != "TikTok" and not render.slideshow:
            render = replace(render, slideshow=True)
        if force or not self.settings.apify_enabled or scope.cookie_profile or not apify_link(url):
            requester = 0
        if scope.apify and (
            self.settings.media_mode != "isolated"
            or scope.kind != "user"
            or not self.settings.apify_enabled
            or scope.cookie_profile
            or apify_link(url) != link
            or link.url != url
        ):
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="permission_revoked")
        if link.is_live:
            raise MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
        cache_key = scope.key(render.cache_key(link.cache_key, platform=link.platform))
        prefer_tiktok_page = link.is_short_tiktok or bool(link.comment_id)
        try:
            async with AsyncExitStack() as locks:
                if link.is_short and not scope.apify:
                    await locks.enter_async_context(self.locks.hold("alias:" + cache_key))
                    alias = self.database.get_cache_alias(cache_key)
                    if alias:
                        cache_key, canonical_url = alias
                        link = normalize_url(canonical_url)
                    elif force or not self._usable_cache(self.database.get_cache(cache_key), audio, render):
                        with media_stage("resolve_share", link.platform):
                            async with self._source_request(link, confirm_probe=False):
                                resolver = self.local if self.local is not None else self._remote(scope)
                                if requester and isinstance(resolver, RemoteMedia):
                                    try:
                                        link = await resolver.resolve(link, apify=True)
                                    except MediaError as error:
                                        if error.retry_after is not None or error.code in {
                                            "source_rate_limited",
                                            "source_http",
                                        }:
                                            raise
                                        requester = 0
                                        logger.info("instagram_fallback reason=share")
                                else:
                                    link = await resolver.resolve(link)
                        if link.is_live:
                            raise MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
                        resolved_key = scope.key(render.cache_key(link.cache_key, platform=link.platform))
                        if resolved_key != cache_key and not link.is_short:
                            self.database.remember_cache_alias(cache_key, resolved_key, link.url, scope=scope)
                            if alias := self.database.get_cache_alias(cache_key):
                                cache_key = alias[0]
                if requester and not link.is_short and apify_link(link.url, shares=False) is None:
                    # An ordinary Instagram share may resolve to an exact Story,
                    # whose eligible typed provider is distinct from the post Actor.
                    allow_video_fallback = allow_video_fallback or fallback_request(link) is not None
                    requester = 0
                await locks.enter_async_context(self.locks.hold(cache_key))
                cookie_path(self.settings, scope)
                result = await self._fetch(
                    link,
                    cache_key,
                    prefer_tiktok_page,
                    scope=scope,
                    force=force,
                    render=render,
                    audio=audio,
                    allow_apify_source=allow_apify_source,
                    allow_video_fallback=allow_video_fallback,
                    requester=requester,
                    source_manifest=source_manifest or PublicationManifest(),
                )
                cookie_path(self.settings, scope)
                return result
        except OSError as error:
            if error.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}:
                raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full", retryable=True) from error
            raise MediaError(T.SERVICES_PIPELINE_SAVE_FAILED, code="storage_error", retryable=True) from error
        except self._operational_errors as error:
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full", retryable=True) from error
            raise

    @staticmethod
    def _usable_cache(cached: MediaBundle | None, audio: bool, render: RenderOptions = RenderOptions()) -> bool:
        if not cached or (not audio and (cached.motion_pending or render.slideshow and cached.slideshow_pending)):
            return False
        if not audio and cached.motion_unverified and cached.motion_retry_at <= time.time():
            return False
        # A file ID may survive local eviction, but deriving audio needs disk.
        available = cached.audio or cached.audio_source
        return (
            not audio
            or available is None
            or available.path(cached.directory).is_file()
            or (cached.audio_source is not None and cached.audio_source.path(cached.directory).is_file())
        )

    def _remote(self, scope: CacheScope) -> RemoteMedia:
        if not isinstance(self.executor, RemoteMedia) or self.local is not None:
            raise RuntimeError("Isolated media transport is not configured")
        if scope.cookie_profile:
            return RemoteMedia(self.settings, scope.cookie_profile, admission=self.admission, scratch=self.scratch)
        return self.executor

    async def _instagram(self, executor, link, directory, render, diagnostic, manifest):
        candidate = apify_link(link.url)
        if not candidate:
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="permission_revoked")

        def reserve(code, start, end, remaining_cents, *measurement):
            if not self.database.reserve_apify_run(
                billing=(start, end, remaining_cents),
                code=code,
                measurement=measurement,
                monthly_cap_cents=self.settings.apify_monthly_max_cents,
            ):
                raise MediaError(T.text("HANDLERS_APIFY_BUDGET"), code="apify_budget")

        try:
            return await executor.prepare(
                candidate, directory, render=render, prefer_tiktok_page=False, reserve=reserve, manifest=manifest
            )
        except MediaError as error:
            if diagnostic or error.retry_after is not None or error.code in {"source_rate_limited", "source_http"}:
                raise
            logger.info("instagram_fallback reason=%s", error.code)
            for path in directory.iterdir():
                path.unlink()
            fallback = await executor.prepare(link, directory, render=render, prefer_tiktok_page=False)
            manifest.check(fallback)
            return fallback

    async def _paid_public(self, executor, link, directory, render, route):
        def reserve(code, start, end, remaining_cents, *measurement):
            if code != route.publication_id or not self.database.reserve_apify_run(
                billing=(start, end, remaining_cents),
                code=code,
                measurement=measurement,
                provider=route.provider,
                max_charge_microusd=route.max_charge_microusd,
                monthly_cap_cents=self.settings.apify_monthly_max_cents,
            ):
                raise MediaError(T.text("HANDLERS_APIFY_BUDGET"), code="apify_budget")

        candidate = normalize_url(route.canonical_url)
        result = await executor.prepare(
            candidate,
            directory,
            render=render,
            prefer_tiktok_page=False,
            provider=route.provider,
            reserve=reserve,
        )
        return replace(result, source_url=link.url)

    @staticmethod
    def _remove_failed_assets(directory, error):
        for path in directory.iterdir():
            if path.is_file() and not path.is_symlink():
                path.unlink()
            else:
                raise error

    async def _public_with_fallback(self, executor, link, directory, render, prefer_tiktok_page, enabled):
        route = fallback_request(link) if enabled else None
        # Instagram Stories share Instagram's Actor-first priority. The worker
        # checks the exact anonymous URL before reserving; no generic auth error
        # is reclassified to force a paid request.
        if route and route.provider == "instagramstory":
            try:
                return await self._paid_public(executor, link, directory, render, route)
            except MediaError as error:
                if error.retry_after is not None or error.code in {
                    "source_rate_limited",
                    "source_http",
                    "apify_story_unavailable",
                }:
                    raise
                self._remove_failed_assets(directory, error)
                logger.info("instagram_story_fallback code=%s", error.code)
                return await executor.prepare(link, directory, render=render, prefer_tiktok_page=prefer_tiktok_page)
        try:
            return await executor.prepare(link, directory, render=render, prefer_tiktok_page=prefer_tiktok_page)
        except MediaError as primary:
            if not route or not can_fallback(primary):
                raise
            self._remove_failed_assets(directory, primary)
            logger.info("apify_fallback platform=%s primary=%s", link.platform, primary.code)
            try:
                return await self._paid_public(executor, link, directory, render, route)
            except MediaError as fallback:
                logger.info("apify_fallback_failed platform=%s code=%s", link.platform, fallback.code)
                # A failed or settled paid attempt never causes another paid call.
                raise primary from fallback

    async def _copy_assets(self, bundle, destination, *, cancelled=None):
        files = [(asset, asset.path(bundle.directory)) for asset in bundle.assets]
        with self.scratch.claim(destination, sum(path.stat().st_size for _, path in files)) as received:
            for asset, path in files:
                with path.open("rb") as src, asset.path(destination).open("xb") as dst:
                    while chunk := src.read(256 * 1024):
                        if cancelled is not None and cancelled():
                            return
                        dst.write(chunk)
                        received(len(chunk))
                        await asyncio.sleep(0)

    async def _public_prepare(self, key, directory, prepare, manifest):
        # Only live, unauthenticated public requests with identical render options
        # can join. Publish separate names and manifests for each audience.
        if key in self._public_posts:
            waiter = asyncio.get_running_loop().create_future()
            shared, waiters = self._public_posts[key]
            shared.share_with(manifest)
            waiters.append((directory, waiter))
            return await waiter
        shared, waiters = self._public_posts[key] = PublicationManifest(), []
        shared.share_with(manifest)

        try:
            result = await prepare(shared)
            shared.check(result)
            for target, future in waiters:
                if future.done():
                    continue
                try:
                    await self._copy_assets(result, target, cancelled=future.done)
                    if future.done():
                        continue
                    future.set_result(replace(result, directory=target))
                except (OSError, MediaError) as error:
                    if not future.done():
                        future.set_exception(error)
            return result
        finally:
            del self._public_posts[key]
            for _, future in waiters:
                if not future.done():
                    future.set_exception(MediaError(T.DOWNLOAD_UNAVAILABLE, code="worker_unavailable", retryable=True))

    async def _fetch(
        self,
        link: VideoLink,
        cache_key: str,
        prefer_tiktok_page: bool,
        *,
        scope: CacheScope,
        force: bool,
        render: RenderOptions,
        audio: bool,
        allow_apify_source: bool,
        allow_video_fallback: bool,
        requester: int,
        source_manifest: PublicationManifest,
    ) -> MediaBundle:
        isolated = self.local is None
        executor = self._remote(scope) if isolated else (None if scope.cookie_profile else self.executor)
        cached = None
        if not force:
            with media_stage("cache_lookup", link.platform):
                cached = self.database.get_cache(cache_key)
            if self._usable_cache(cached, audio, render) and source_manifest.matches(cached):
                logger.info("media_cache hit=disk platform=%s", link.platform)
                return await self._audio(cached, cache_key, executor) if audio else cached
        if scope.apify and (force or not allow_apify_source):
            raise MediaError(T.text("HANDLERS_APIFY_LOST"), code="apify_uncertain")
        comment_link = link if link.comment_id and not isolated else None
        if comment_link:
            link = link.without_comment
        logger.info("media_fetch platform=%s force=%s", link.platform, force)
        # The isolated worker declares the exact output sizes before any file is
        # written. A tiny result need not reserve two maximum-sized source files.
        stage_bytes = (
            min(1024**2, self.settings.max_download_bytes)
            if isinstance(executor, RemoteMedia)
            else self.settings.max_download_bytes * 2
        )
        needed_free = self.settings.effective_media_min_free_bytes + self.scratch.pending + stage_bytes
        if shutil.disk_usage(self.media_root).free < needed_free:
            self.maintain(needed_free=needed_free)
            if shutil.disk_usage(self.media_root).free < needed_free:
                raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full", retryable=True)
        self._check_roots()
        directory = Path(tempfile.mkdtemp(prefix="job-", dir=self.work))
        comment_task = asyncio.create_task(self._local().comments.text(comment_link)) if comment_link else None
        try:
            async with asyncio.timeout(self.settings.download_timeout + self.settings.process_timeout * 2):
                async with self._source_request(link, confirm_probe=not scope.apify):

                    async def prepare(manifest):
                        if scope.apify or requester:
                            if not isinstance(executor, RemoteMedia):
                                raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="permission_revoked")
                            return await self._instagram(
                                executor,
                                link,
                                directory,
                                render,
                                scope.apify,
                                manifest,
                            )
                        if executor is None:
                            return await self._local().prepare(link, directory, render, prefer_tiktok_page, scope)
                        return await self._public_with_fallback(
                            executor,
                            link,
                            directory,
                            render,
                            prefer_tiktok_page,
                            allow_video_fallback
                            and isolated
                            and self.settings.apify_enabled
                            and not force
                            and not audio
                            and not scope.cookie_profile
                            and not scope.apify,
                        )

                    shareable = (
                        isolated
                        and not force
                        and not scope.cookie_profile
                        and not scope.apify
                        and (requester or (link.platform == "TikTok" and link.publication_id and not link.comment_id))
                    )
                    variant = None
                    if (
                        not force
                        and link.platform == "TikTok"
                        and not scope.cookie_profile
                        and not link.comment_id
                        and not comment_link
                    ):
                        alternate_key = scope.key(
                            replace(render, slideshow=not render.slideshow).cache_key(link.cache_key)
                        )
                        prior = cached or self.database.get_cache(alternate_key)
                        if (
                            prior
                            and not prior.motion_pending
                            and prior.originals
                            and (not prior.motion_unverified or prior.motion_retry_at > time.time())
                        ):
                            variant = await self._album_variant(prior, directory, render, executor)
                    if variant is not None:
                        # Reusing a prior generation stays within this authenticated audience.
                        bundle = variant
                    elif shareable and not source_manifest.kinds:
                        bundle = await self._public_prepare(
                            (link.cache_key, render), directory, prepare, source_manifest
                        )
                    else:
                        bundle = await prepare(source_manifest)
                    source_manifest.check(bundle)
                if comment_task:
                    bundle = replace(bundle, source_url=comment_link.url, comment=await comment_task)
                cookie_path(self.settings, scope)
                self._check_roots()
                local_path(self.work, directory.name)
                keep = {asset.filename for asset in bundle.assets}
                for path in directory.iterdir():
                    if path.is_file() and path.name not in keep:
                        path.unlink()
                # Never replace files another chat may currently be sending.
                target = self.cache / (cache_key + "-" + uuid.uuid4().hex[:16])
                directory.replace(target)
                bundle = replace(bundle, directory=target)
                ttl = min(60, self.settings.cache_ttl) if bundle.motion_pending else self.settings.cache_ttl
                if bundle.motion_unverified:
                    now = int(time.time())
                    # Do not retry the same denied lookup for each request or
                    # renew the uncertainty deadline when deriving a variant.
                    retry_at = bundle.motion_retry_at or now + 15 * 60
                    bundle = replace(bundle, motion_retry_at=retry_at)
                    ttl = min(ttl, max(1, retry_at - now))
                try:
                    self.database.put_cache(
                        cache_key,
                        bundle,
                        ttl,
                        scope=scope,
                    )
                except Exception:
                    remove_directory(target, self.cache)
                    raise
                return await self._audio(bundle, cache_key, executor) if audio else bundle
        except TimeoutError as error:
            raise MediaError(T.SERVICES_PIPELINE_TIMEOUT, code="timeout", retryable=True) from error
        finally:
            if comment_task:
                if not comment_task.done():
                    comment_task.cancel()
                await asyncio.gather(comment_task, return_exceptions=True)
            if directory.exists():
                remove_directory(directory, local_path(self.media_root, "work"))

    async def _album_variant(self, prior, directory, render, executor):
        # The cache-key lock is audience-specific; the other variant's files
        # stay leased until its new local generation has been published.
        originals = replace(prior, video=None, media=())
        with self.using(prior):
            source_files = [(a, a.path(prior.directory)) for a in originals.assets]
            if any(not path.is_file() for _, path in source_files):
                return None
            if sum(path.stat().st_size for _, path in source_files) > 2 * self.settings.max_download_bytes:
                return None
            video, has_audio = None, originals.has_audio
            pending = bool(prior.video or prior.slideshow_pending)
            if render.slideshow and pending and not prior.story:
                if originals.audio is None and not any(a.kind in {"video", "live_photo"} for a in originals.originals):
                    # An evicted or previously unavailable soundtrack needs a source fetch.
                    return None
                adapter = self._local().tools if executor is None else executor
                with tempfile.TemporaryDirectory(prefix="slides-", dir=self.work) as tmp:
                    try:
                        with media_stage("cached_slideshow", "TikTok"):
                            output, has_audio = await adapter.slideshow_from_originals(originals, Path(tmp), render)
                        video = replace(output, filename=f"slideshow-{uuid.uuid4().hex}.mp4")
                        output.path(Path(tmp)).replace(video.path(directory))
                        pending = False
                    except (MediaError, TimeoutError) as error:
                        # Keep usable originals. The failed derived rendition is not a cache hit.
                        logger.info("optional_slideshow code=%s", getattr(error, "code", "timeout"))
            await self._copy_assets(originals, directory)
            return replace(originals, directory=directory, video=video, has_audio=has_audio, slideshow_pending=pending)

    async def _audio(self, bundle: MediaBundle, cache_key: str, executor: MediaExecutor | None) -> MediaBundle:
        if bundle.audio and bundle.audio.path(bundle.directory).is_file():
            return bundle
        source = bundle.audio_source
        if source is None:
            raise MediaError(T.DOWNLOAD_NO_AUDIO, code="no_audio")
        self._check_roots()
        directory = Path(tempfile.mkdtemp(prefix="audio-", dir=self.work))
        try:
            # The caller holds the cache-key lock. Publish only a completed track;
            # cancellation cannot leave a partial file in the shared manifest.
            with self.using(bundle), media_stage("audio_extract", bundle.platform):
                async with asyncio.timeout(self.settings.process_timeout):
                    adapter = self._local().tools if executor is None else executor
                    audio = await adapter.extract_audio(source.path(bundle.directory), directory)
                if audio is None:
                    raise MediaError(T.DOWNLOAD_NO_AUDIO, code="no_audio")
                self._check_roots()
                local_path(self.work, directory.name)
                audio.path(directory).replace(audio.path(bundle.directory))
                bundle = replace(bundle, audio=audio)
                self.database.update_cache_bundle(cache_key, bundle)
                return bundle
        finally:
            remove_directory(directory, local_path(self.media_root, "work"))

    def maintain(self, *, needed_free: int = 0) -> None:
        local_path(self.media_root, "cache")
        total = directory_size(self.cache)
        free = shutil.disk_usage(self.media_root).free
        for row in self.database.cache_candidates():
            try:
                candidate = MediaBundle.deserialize(row["bundle"], self.media_root, cache_key=row["key"])
                if candidate.directory in self.leases:
                    continue
            except (ValueError, KeyError, TypeError):
                pass
            if row["expires_at"] > time.time() and total <= self.settings.cache_max_bytes and free >= needed_free:
                continue
            try:
                bundle = MediaBundle.deserialize(row["bundle"], self.media_root, cache_key=row["key"])
                if bundle.directory.parent != self.cache.resolve():
                    raise ValueError("Invalid cache parent")
                size = directory_size(bundle.directory)
                remove_directory(bundle.directory, self.cache)
                total -= size
                free += size
            except (OSError, ValueError, TypeError, KeyError):
                pass
            self.database.delete_cache(row["key"])
        # A crash between an atomic directory rename and SQLite commit can leave an orphan.
        known = self.database.cache_keys() | self.leases.keys()
        for directory in self.cache.iterdir():
            if (
                directory.is_dir()
                and not directory.is_symlink()
                and len(directory.name.split("-")[0]) == 64
                and all(char in "0123456789abcdef-" for char in directory.name)
                and directory.resolve() not in known
            ):
                remove_directory(directory, self.cache)
        self.database.prune_jobs(self.settings.retention_days)
