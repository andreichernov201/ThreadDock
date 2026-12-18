"""Shared media service for every message source. No Telegram imports."""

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
from urllib.parse import urlsplit

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import Asset, CacheScope, MediaBundle, RenderOptions
from core.paths import local_path
from services.cobalt import Cobalt, CobaltConnectionUnavailable, IncompletePicker, public_post
from services.comments import TikTokComments
from services.cookies import cookie_path
from services.gallery import GalleryAdapter
from services.http import PublicHttp
from services.instagram import InstagramEmbed, InstagramGalleryError, video_post_id
from services.links import LinkError, VideoLink, normalize_url
from services.media import MediaTools
from services.media_ipc import RemoteMedia
from services.ports import MediaCache, MediaExecutor
from services.processes import directory_size, remove_directory
from services.tiktok import PhotoModeError, TikTokPhotos
from services.youtube_posts import YouTubePosts
from services.ytdlp import YtDlpAdapter

logger = logging.getLogger(__name__)


def preserve_limits(error: MediaError) -> None:
    # Prohibited or over-limit media and rate limiting must stop fallback.
    if error.retry_after is not None or error.code in {
        "file_too_large",
        "duration_limit",
        "photo_count",
        "disk_full",
        "processing_timeout",
        "worker_unavailable",
        "conversion_failed",
        "invalid_output",
        "live_unsupported",
        "permission_revoked",
        "source_rate_limited",
    }:
        raise error


@contextmanager
def media_stage(stage: str, platform: str):
    started = time.monotonic()
    outcome = "cancelled"
    try:
        yield
    except Exception:
        outcome = "error"
        raise
    else:
        outcome = "ok"
    finally:
        logger.info(
            "media_stage stage=%s platform=%s outcome=%s elapsed_ms=%d",
            stage,
            platform,
            outcome,
            round((time.monotonic() - started) * 1000),
        )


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


class LocalMedia:
    """Local extraction only. No cache, delivery, Telegram session or database."""

    def __init__(self, settings, http: PublicHttp, *, cobalt: Cobalt | None = None):
        self.settings, self.http = settings, http
        self.cobalt = cobalt
        self.tools = MediaTools(settings)
        self.video = YtDlpAdapter(settings)
        self.photos = TikTokPhotos(settings, http, self.tools)
        self.gallery = GalleryAdapter(settings, http, self.tools)
        self.instagram = InstagramEmbed(settings, http)
        self.comments = TikTokComments(http)
        self.youtube_posts = YouTubePosts(http, settings.max_photos)

    async def _resolve_short(self, link: VideoLink, *, prefer_cobalt: bool = True) -> VideoLink:
        if prefer_cobalt and self.cobalt is not None and link.is_short and public_post(link):
            # Leave native Instagram share links to Cobalt; do not make a second upstream request.
            return link
        if link.is_short_tiktok:
            return await self.comments.resolve(link)
        try:
            async with asyncio.timeout(4):
                target = await self.http.resolve(link.url, lambda url: link.short_target(url) is not None)
            return link.short_target(target) or link
        except (MediaError, LinkError, TimeoutError) as error:
            if isinstance(error, MediaError):
                preserve_limits(error)
            return link

    async def _prepare_local(
        self, link: VideoLink, directory: Path, render: RenderOptions, prefer_tiktok_page: bool, scope: CacheScope
    ) -> MediaBundle:
        settings = self.settings
        tools, photos, gallery = self.tools, self.photos, self.gallery
        if render != RenderOptions():
            settings = replace(
                self.settings, slideshow_seconds=render.photo_seconds, live_photo_limit=render.live_limit
            )
            tools = MediaTools(settings)
            photos = TikTokPhotos(settings, self.photos.http, tools)
        if render != RenderOptions() or scope.cookie_profile:
            gallery = GalleryAdapter(settings, self.http, tools, scope=scope)
        # Never mutate shared adapters. Concurrent public jobs keep a public context.
        video_adapter, instagram = self.video, self.instagram
        if scope.cookie_profile:
            video_adapter = YtDlpAdapter(self.settings, scope=scope)
            instagram = InstagramEmbed(self.settings, self.http, scope=scope)
        instagram_video = link.platform == "Instagram" and video_post_id(link.url) is not None
        gallery_attempted = False
        photo_attempted = False
        tiktok_photo = link.platform == "TikTok" and "/photo/" in urlsplit(link.url).path
        bundle = None
        photo_error = None
        instagram_gallery = False
        cobalt_count = 0
        if link.youtube_post_id:
            with media_stage("youtube_post", link.platform):
                entries = await self.youtube_posts.entries(link)
                return await gallery.render_entries(link, directory, entries)
        if self.cobalt is not None and not scope.cookie_profile and (post := public_post(link)):
            trial = directory / "cobalt"
            trial.mkdir()
            published = False
            try:
                with media_stage("instagram_cobalt", link.platform):
                    async with self.cobalt as cobalt:
                        entries = await cobalt.entries(post, settings.max_photos)
                        cobalt_count = len(entries) if len(entries) > 1 else 0
                        result = await gallery.render_entries(link, trial, entries, fetch=cobalt.download)
                published = True
                return result
            except CobaltConnectionUnavailable:
                if link.is_short:
                    link = await self._resolve_short(link, prefer_cobalt=False)
                    if link.is_live:
                        raise MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
                    instagram_video = video_post_id(link.url) is not None
                logger.info("media_stage stage=instagram_cobalt_fallback code=source_temporary")
            except MediaError as error:
                # A concurrent album tunnel may have reported 429 before another failed.
                preserve_limits(self.cobalt.cooldown or error)
                if link.is_short or error.code in {
                    "authentication",
                    "instagram_share_login_required",
                    "private",
                    "restricted",
                }:
                    # For a share URL Cobalt already tried the redirect. Don't repeat it elsewhere.
                    raise
                if isinstance(error, IncompletePicker):
                    cobalt_count = error.count
                instagram_gallery = cobalt_count > 1
                logger.info("media_stage stage=instagram_cobalt_fallback code=%s", error.code)
            finally:
                if not published:
                    remove_directory(trial, directory)
        if instagram_video and not instagram_gallery:
            try:
                with media_stage("instagram_metadata", link.platform):
                    entries = await instagram.entries(link)
                instagram_gallery = len(entries) > 1 or any(info.get("type") == "image" for _, info in entries)
                bundle = await gallery.render_entries(link, directory, entries)
            except MediaError as error:
                preserve_limits(error)
                instagram_gallery = instagram_gallery or isinstance(error, InstagramGalleryError)
                logger.info("instagram_embed_failed code=%s", error.code)
        if link.platform == "TikTok" and (prefer_tiktok_page or "/video/" not in link.url):
            photo_attempted = True
            try:
                with media_stage("tiktok_direct", link.platform):
                    bundle = await photos.download(link, directory)
            except MediaError as error:
                preserve_limits(error)
                photo_error = error
                logger.info("tiktok_photo_probe_failed code=%s", error.code)
        if bundle is None and link.platform in {"Instagram", "Reddit", "Pinterest", "TikTok", "X"}:
            # Reels and ordinary TikTok videos use the video extractor
            # first. Gallery discovery can otherwise consume the whole
            # request budget before an authenticated video is attempted.
            prefer_gallery = (
                (
                    link.platform != "TikTok"
                    and not link.url.startswith("https://v.redd.it/")
                    and (not instagram_video or instagram_gallery)
                )
                or tiktok_photo
                or isinstance(photo_error, PhotoModeError)
                or "/stor" in link.url
            )
            if prefer_gallery:
                gallery_attempted = True
                try:
                    with media_stage("gallery", link.platform):
                        bundle = await gallery.download(link, directory)
                        if cobalt_count > 1 and len(bundle.media or bundle.originals) != cobalt_count:
                            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="unavailable")
                except MediaError as error:
                    preserve_limits(error)
                    logger.info("gallery_probe_failed platform=%s code=%s", link.platform, error.code)
                    if isinstance(photo_error, PhotoModeError):
                        raise photo_error from error
                    if instagram_gallery or tiktok_photo:
                        raise
                    photo_error = photo_error or error
        if bundle is None:
            try:
                with media_stage("video_extractor", link.platform):
                    source, title = await video_adapter.download(link, directory)
            except MediaError as video_error:
                preserve_limits(video_error)
                if not photo_attempted and link.platform == "TikTok" and "/video/" in link.url:
                    # TikTok sometimes serves photo posts at a /video/ route.
                    # Only check after video extraction failed.
                    try:
                        with media_stage("tiktok_direct", link.platform):
                            bundle = await photos.download(link, directory)
                    except MediaError as error:
                        preserve_limits(error)
                        photo_error = error
                        logger.info("tiktok_photo_fallback_failed code=%s", error.code)
                if bundle is None:
                    if not gallery_attempted and link.platform in {"TikTok", "X", "Instagram", "Reddit", "Pinterest"}:
                        try:
                            with media_stage("gallery", link.platform):
                                bundle = await gallery.download(link, directory)
                        except MediaError as error:
                            preserve_limits(error)
                            logger.info("gallery_fallback_failed code=%s", error.code)
                if bundle is None:
                    if photo_error and video_error.code == "extractor_failed":
                        raise photo_error from video_error
                    raise
            if bundle is None:
                with media_stage("video_prepare", link.platform):
                    if isinstance(source, list):
                        media = []
                        for index, item in enumerate(source):
                            asset, _ = await tools.compatible_video(item, directory)
                            target = directory / f"media-{index:03}.mp4"
                            asset.path(directory).replace(target)
                            media.append(Asset(target.name, "video", asset.duration, asset.width, asset.height))
                        bundle = MediaBundle(directory, link.url, link.platform, title, None, media=tuple(media))
                    else:
                        video, has_audio = await tools.compatible_video(source, directory)
                        bundle = MediaBundle(directory, link.url, link.platform, title, video, has_audio=has_audio)
        return bundle


class MediaPipeline(LocalMedia):
    def __init__(
        self,
        settings: Settings,
        database: MediaCache,
        http: PublicHttp | None,
        *,
        executor: MediaExecutor | None = None,
        media_root: Path | None = None,
    ):
        self.settings, self.database, self.http = settings, database, http
        self._operational_errors = (sqlite3.OperationalError,)
        if settings.storage_mode == "sqlcipher":
            import sqlcipher3

            if media_root is None or media_root != settings.storage_media_scratch:
                raise ValueError("Missing protected media scratch")
            self._operational_errors += (sqlcipher3.OperationalError,)
        self.admission: asyncio.BoundedSemaphore | None = None
        if settings.media_mode == "isolated":
            if executor is not None:
                raise ValueError("Isolated mode requires IPC")
            self.admission = (
                asyncio.BoundedSemaphore(settings.media_shared_slots) if settings.media_shared_slots else None
            )
            self.executor = RemoteMedia(settings, admission=self.admission)
        else:
            super().__init__(settings, http)
            self.executor = executor
        self.locks = KeyedLocks()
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
                if error.code == "source_rate_limited":
                    if error.retry_after is None:
                        error.retry_after = 60.0
                    self._instagram_retry_at = max(self._instagram_retry_at, time.monotonic() + error.retry_after)
                raise
            else:
                if confirm_probe and self._instagram_retry_at == deadline:
                    self._instagram_retry_at = 0.0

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
    ) -> MediaBundle:
        cookie_path(self.settings, scope)
        link = normalize_url(url)
        if link.is_live:
            raise MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
        cache_key = scope.key(render.cache_key(link.cache_key))
        prefer_tiktok_page = link.is_short_tiktok or bool(link.comment_id)
        try:
            async with AsyncExitStack() as locks:
                if link.is_short:
                    await locks.enter_async_context(self.locks.hold("alias:" + cache_key))
                    alias = self.database.get_cache_alias(cache_key)
                    if alias:
                        cache_key, canonical_url = alias
                        link = normalize_url(canonical_url)
                    elif force or not self._usable_cache(self.database.get_cache(cache_key), audio):
                        with media_stage("resolve_share", link.platform):
                            async with self._source_request(link, confirm_probe=False):
                                if self.settings.media_mode == "isolated":
                                    link = await self._remote(scope).resolve(link)
                                else:
                                    link = await self._resolve_short(link)
                        if link.is_live:
                            raise MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
                        resolved_key = scope.key(render.cache_key(link.cache_key))
                        if resolved_key != cache_key and not link.is_short:
                            self.database.remember_cache_alias(cache_key, resolved_key, link.url)
                            if alias := self.database.get_cache_alias(cache_key):
                                cache_key = alias[0]
                await locks.enter_async_context(self.locks.hold(cache_key))
                cookie_path(self.settings, scope)
                result = await self._fetch(
                    link, cache_key, prefer_tiktok_page, scope=scope, force=force, render=render, audio=audio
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
    def _usable_cache(cached: MediaBundle | None, audio: bool) -> bool:
        if not cached or (cached.motion_pending and not audio):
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
        if scope.cookie_profile:
            return RemoteMedia(self.settings, scope.cookie_profile, admission=self.admission)
        return self.executor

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
    ) -> MediaBundle:
        isolated = self.settings.media_mode == "isolated"
        executor = self._remote(scope) if isolated else (None if scope.cookie_profile else self.executor)
        if not force:
            with media_stage("cache_lookup", link.platform):
                cached = self.database.get_cache(cache_key)
            if self._usable_cache(cached, audio):
                logger.info("media_cache hit=disk platform=%s", link.platform)
                return await self._audio(cached, cache_key, executor) if audio else cached
        comment_link = link if link.comment_id and not isolated else None
        if comment_link:
            link = link.without_comment
        logger.info("media_fetch platform=%s force=%s", link.platform, force)
        needed_free = self.settings.effective_media_min_free_bytes + self.settings.max_download_bytes * 2
        if shutil.disk_usage(self.media_root).free < needed_free:
            self.maintain(needed_free=needed_free)
            if shutil.disk_usage(self.media_root).free < needed_free:
                raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full", retryable=True)
        self._check_roots()
        directory = Path(tempfile.mkdtemp(prefix="job-", dir=self.work))
        comment_task = asyncio.create_task(self.comments.text(comment_link)) if comment_link else None
        try:
            async with asyncio.timeout(self.settings.download_timeout + self.settings.process_timeout * 2):
                async with self._source_request(link):
                    if executor is None:
                        bundle = await self._prepare_local(link, directory, render, prefer_tiktok_page, scope)
                    else:
                        bundle = await executor.prepare(
                            link, directory, render=render, prefer_tiktok_page=prefer_tiktok_page
                        )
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
                try:
                    self.database.put_cache(
                        cache_key,
                        bundle,
                        min(60, self.settings.cache_ttl) if bundle.motion_pending else self.settings.cache_ttl,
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
                    adapter = self.tools if executor is None else executor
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
