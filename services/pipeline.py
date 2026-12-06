"""Shared media service for every message source. No Telegram imports."""

import asyncio
import logging
import shutil
import tempfile
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import MediaBundle, RenderOptions
from services.comments import TikTokComments
from services.gallery import GalleryAdapter
from services.http import PublicHttp
from services.instagram import InstagramEmbed, InstagramGalleryError, video_post_id
from services.links import normalize_url
from services.media import MediaTools
from services.processes import directory_size, remove_directory
from services.tiktok import PhotoModeError, TikTokPhotos
from services.youtube_posts import YouTubePosts
from services.ytdlp import YtDlpAdapter
from storage.database import Database

logger = logging.getLogger(__name__)


def preserve_limits(error: MediaError) -> None:
    # Re-running another extractor cannot make an over-limit asset admissible.
    if error.code in {
        "file_too_large",
        "duration_limit",
        "photo_count",
        "disk_full",
        "processing_timeout",
        "conversion_failed",
        "invalid_output",
        "live_unsupported",
    }:
        raise error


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
    def __init__(self, settings: Settings, database: Database, http: PublicHttp):
        self.settings, self.database = settings, database
        self.tools = MediaTools(settings)
        self.video = YtDlpAdapter(settings)
        self.photos = TikTokPhotos(settings, http, self.tools)
        self.gallery = GalleryAdapter(settings, http, self.tools)
        self.instagram = InstagramEmbed(settings, http)
        self.comments = TikTokComments(http)
        self.youtube_posts = YouTubePosts(http, settings.max_photos)
        self.locks = KeyedLocks()
        self.leases: dict[Path, int] = {}
        self.work = settings.data_dir / "work"
        self.cache = settings.data_dir / "cache"
        self.work.mkdir(parents=True, exist_ok=True)
        self.cache.mkdir(parents=True, exist_ok=True)

    def clean_work(self) -> None:
        # Called once before workers start; no active jobs can own these directories.
        for directory in self.work.iterdir():
            if directory.is_dir() and not directory.is_symlink():
                remove_directory(directory, self.work)

    @contextmanager
    def using(self, bundle: MediaBundle):
        path = bundle.directory.resolve()
        self.leases[path] = self.leases.get(path, 0) + 1
        try:
            yield
        finally:
            self.leases[path] -= 1
            if not self.leases[path]:
                del self.leases[path]

    async def fetch(
        self, url: str, *, force: bool = False, render: RenderOptions = RenderOptions(), audio: bool = False
    ) -> MediaBundle:
        link = normalize_url(url)
        if link.is_live:
            raise MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
        instagram_video = link.platform == "Instagram" and video_post_id(link.url) is not None
        cache_key = render.cache_key(link.cache_key)
        prefer_tiktok_page = link.is_short_tiktok or bool(link.comment_id)
        tools, photos, gallery = self.tools, self.photos, self.gallery
        if render != RenderOptions():
            settings = replace(
                self.settings, slideshow_seconds=render.photo_seconds, live_photo_limit=render.live_limit
            )
            tools = MediaTools(settings)
            photos = TikTokPhotos(settings, self.photos.http, tools)
            gallery = GalleryAdapter(settings, self.gallery.http, tools)
        async with self.locks.hold(cache_key):
            cached = self.database.get_cache(cache_key)
            if cached and (not cached.motion_pending or audio) and not force:
                # Missing local files can still be sent through Telegram's cache,
                # but extracting a new track needs a local source.
                available = cached.audio or cached.audio_source
                if (
                    not audio
                    or available is None
                    or available.path(cached.directory).is_file()
                    or (cached.audio_source and cached.audio_source.path(cached.directory).is_file())
                ):
                    logger.info("media_cache hit=disk platform=%s", link.platform)
                    return await self._audio(cached, cache_key) if audio else cached
            # Keep the incoming request's key through redirects. Active jobs and
            # ready deliveries protect this exact cache entry from maintenance.
            if link.is_short_tiktok:
                link = await self.comments.resolve(link)
            if link.is_live:
                raise MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
            comment_link = link if link.comment_id else None
            if comment_link:
                link = link.without_comment
            logger.info("media_fetch platform=%s force=%s", link.platform, force)
            if (
                shutil.disk_usage(self.settings.data_dir).free
                < self.settings.min_free_bytes + self.settings.max_download_bytes * 2
            ):
                self.maintain(needed_free=self.settings.min_free_bytes + self.settings.max_download_bytes * 2)
                if (
                    shutil.disk_usage(self.settings.data_dir).free
                    < self.settings.min_free_bytes + self.settings.max_download_bytes * 2
                ):
                    raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full", retryable=True)
            directory = Path(tempfile.mkdtemp(prefix="job-", dir=self.work))
            comment_task = asyncio.create_task(self.comments.text(comment_link)) if comment_link else None
            try:
                async with asyncio.timeout(self.settings.download_timeout + self.settings.process_timeout * 2):
                    bundle = None
                    photo_error = None
                    instagram_gallery = False
                    if link.youtube_post_id:
                        entries = await self.youtube_posts.entries(link)
                        bundle = await gallery.render_entries(link, directory, entries)
                    if instagram_video:
                        try:
                            entries = await self.instagram.entries(link)
                            instagram_gallery = len(entries) > 1 or any(
                                info.get("type") == "image" for _, info in entries
                            )
                            bundle = await gallery.render_entries(link, directory, entries)
                        except MediaError as error:
                            preserve_limits(error)
                            instagram_gallery = instagram_gallery or isinstance(error, InstagramGalleryError)
                            logger.info("instagram_embed_failed code=%s", error.code)
                    if link.platform == "TikTok" and (prefer_tiktok_page or "/video/" not in link.url):
                        try:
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
                            (link.platform != "TikTok" and (not instagram_video or instagram_gallery))
                            or isinstance(photo_error, PhotoModeError)
                            or "/stor" in link.url
                        )
                        if prefer_gallery:
                            try:
                                bundle = await gallery.download(link, directory)
                            except MediaError as error:
                                preserve_limits(error)
                                logger.info("gallery_probe_failed platform=%s code=%s", link.platform, error.code)
                                if isinstance(photo_error, PhotoModeError):
                                    raise photo_error from error
                                if instagram_gallery:
                                    raise
                                photo_error = photo_error or error
                    if bundle is None:
                        try:
                            source, title = await self.video.download(link, directory)
                        except MediaError as video_error:
                            preserve_limits(video_error)
                            if link.platform == "TikTok" and "/video/" in link.url:
                                # TikTok sometimes serves photo posts at a /video/ route.
                                # Only check after video extraction failed.
                                try:
                                    bundle = await photos.download(link, directory)
                                except MediaError as error:
                                    preserve_limits(error)
                                    photo_error = error
                                    logger.info("tiktok_photo_fallback_failed code=%s", error.code)
                            if bundle is None:
                                if link.platform in {"TikTok", "X"} or instagram_video:
                                    try:
                                        bundle = await gallery.download(link, directory)
                                    except MediaError as error:
                                        preserve_limits(error)
                                        logger.info("gallery_fallback_failed code=%s", error.code)
                            if bundle is None:
                                if photo_error and video_error.code == "extractor_failed":
                                    raise photo_error from video_error
                                raise
                        if bundle is None:
                            if isinstance(source, list):
                                from core.models import Asset

                                media = []
                                for index, item in enumerate(source):
                                    asset, _ = await tools.compatible_video(item, directory)
                                    target = directory / f"media-{index:03}.mp4"
                                    asset.path(directory).replace(target)
                                    media.append(Asset(target.name, "video", asset.duration, asset.width, asset.height))
                                bundle = MediaBundle(
                                    directory, link.url, link.platform, title, None, media=tuple(media)
                                )
                        if bundle is None:
                            video, has_audio = await tools.compatible_video(source, directory)
                            bundle = MediaBundle(directory, link.url, link.platform, title, video, has_audio=has_audio)
                    if comment_task:
                        bundle = replace(bundle, source_url=comment_link.url, comment=await comment_task)
                    keep = {asset.filename for asset in bundle.assets}
                    for path in directory.iterdir():
                        if path.is_file() and path.name not in keep:
                            path.unlink()
                    # Never replace files another chat may currently be sending.
                    target = self.cache / (cache_key + "-" + uuid.uuid4().hex[:16])
                    directory.replace(target)
                    bundle = replace(bundle, directory=target)
                    self.database.put_cache(
                        cache_key,
                        bundle,
                        min(60, self.settings.cache_ttl) if bundle.motion_pending else self.settings.cache_ttl,
                    )
                    return await self._audio(bundle, cache_key) if audio else bundle
            except TimeoutError as error:
                raise MediaError(T.SERVICES_PIPELINE_TIMEOUT, code="timeout", retryable=True) from error
            except OSError as error:
                raise MediaError(T.SERVICES_PIPELINE_SAVE_FAILED, code="storage_error", retryable=True) from error
            finally:
                if comment_task:
                    if not comment_task.done():
                        comment_task.cancel()
                    await asyncio.gather(comment_task, return_exceptions=True)
                if directory.exists():
                    remove_directory(directory, self.work)

    async def _audio(self, bundle: MediaBundle, cache_key: str) -> MediaBundle:
        if bundle.audio and bundle.audio.path(bundle.directory).is_file():
            return bundle
        source = bundle.audio_source
        if source is None:
            raise MediaError(T.DOWNLOAD_NO_AUDIO, code="no_audio")
        directory = Path(tempfile.mkdtemp(prefix="audio-", dir=self.work))
        try:
            # The caller holds the cache-key lock. Publish only a completed track;
            # cancellation cannot leave a partial file in the shared manifest.
            with self.using(bundle):
                async with asyncio.timeout(self.settings.process_timeout):
                    audio = await self.tools.extract_audio(source.path(bundle.directory), directory)
                if audio is None:
                    raise MediaError(T.DOWNLOAD_NO_AUDIO, code="no_audio")
                audio.path(directory).replace(audio.path(bundle.directory))
                bundle = replace(bundle, audio=audio)
                self.database.update_cache_bundle(cache_key, bundle)
                return bundle
        finally:
            remove_directory(directory, self.work)

    def maintain(self, *, needed_free: int = 0) -> None:
        total = directory_size(self.cache)
        free = shutil.disk_usage(self.settings.data_dir).free
        for row in self.database.cache_candidates():
            try:
                candidate = MediaBundle.deserialize(row["bundle"], self.settings.data_dir)
                if candidate.directory in self.leases:
                    continue
            except (ValueError, KeyError, TypeError):
                pass
            if row["expires_at"] > time.time() and total <= self.settings.cache_max_bytes and free >= needed_free:
                continue
            try:
                bundle = MediaBundle.deserialize(row["bundle"], self.settings.data_dir)
                if bundle.directory.parent != self.cache.resolve():
                    raise ValueError("Invalid cache parent")
                size = directory_size(bundle.directory)
                remove_directory(bundle.directory, self.cache)
                total -= size
                free += size
            except (OSError, ValueError):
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
