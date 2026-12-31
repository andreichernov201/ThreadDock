"""Source selection and local rendering. No cache index or application state."""

import asyncio
import logging
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from core import texts as T
from core.errors import MediaError
from core.models import Asset, CacheScope, MediaBundle, RenderOptions
from services.comments import TikTokComments
from services.gallery import GalleryAdapter
from services.http import PublicHttp
from services.instagram import InstagramEmbed, InstagramGalleryError, publication_post_id, video_post_id
from services.links import LinkError, VideoLink
from services.media import MediaTools
from services.media_stages import media_stage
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


class LocalMedia:
    """Local extraction only. No cache, delivery, Telegram session or database."""

    def __init__(self, settings, http: PublicHttp):
        self.settings, self.http = settings, http
        self.tools = MediaTools(settings)
        self.video = YtDlpAdapter(settings)
        self.photos = TikTokPhotos(settings, http, self.tools)
        self.gallery = GalleryAdapter(settings, http, self.tools)
        self.instagram = InstagramEmbed(settings, http)
        self.comments = TikTokComments(http)
        self.youtube_posts = YouTubePosts(http, settings.max_photos)

    async def resolve(self, link: VideoLink) -> VideoLink:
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

    async def prepare(
        self, link: VideoLink, directory: Path, render: RenderOptions, prefer_tiktok_page: bool, scope: CacheScope
    ) -> MediaBundle:
        settings = self.settings
        tools, photos, gallery = self.tools, self.photos, self.gallery
        if render != RenderOptions():
            settings = replace(
                self.settings, slideshow_seconds=render.photo_seconds, live_photo_limit=render.live_limit
            )
            tools = MediaTools(settings)
            photos = TikTokPhotos(settings, self.photos.http, tools, slideshow=render.slideshow)
        if (
            not scope.cookie_profile
            and getattr(settings, "profile", None) == ""
            and link.platform in {"TikTok", "YouTube", "Instagram"}
        ):
            tools = MediaTools(settings)
            tools.public_original = True
            tools.render_nodes = getattr(settings, "render_nodes", None)
            photos = TikTokPhotos(settings, self.photos.http, tools, slideshow=render.slideshow)
        if tools is not self.tools or scope.cookie_profile:
            gallery = GalleryAdapter(settings, self.http, tools, scope=scope, slideshow=render.slideshow)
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
        expected_count = None
        expected_kinds = expected_ids = ()
        if link.youtube_post_id:
            with media_stage("youtube_post", link.platform):
                entries = await self.youtube_posts.entries(link)
                return await gallery.render_entries(link, directory, entries)
        if link.platform == "Instagram" and publication_post_id(link.url) is not None:
            try:
                with media_stage("instagram_metadata", link.platform):
                    entries = await instagram.entries(link)
                instagram_gallery = len(entries) > 1 or any(info.get("type") == "image" for _, info in entries)
                expected_count = len(entries)
                expected_kinds = tuple("photo" if info.get("type") == "image" else "video" for _, info in entries)
                if all(info.get("shortcode") for _, info in entries):
                    expected_ids = tuple(info["shortcode"] for _, info in entries)
                bundle = await gallery.render_entries(link, directory, entries)
            except MediaError as error:
                preserve_limits(error)
                instagram_gallery = instagram_gallery or isinstance(error, InstagramGalleryError)
                if isinstance(error, InstagramGalleryError) and error.count is not None:
                    expected_count = error.count
                    expected_kinds, expected_ids = error.kinds, error.identities
                logger.info("instagram_embed_failed code=%s", error.code)
        if link.platform == "TikTok" and (
            prefer_tiktok_page
            or "/video/" not in link.url
            or (not scope.cookie_profile and self.http is not None and len(link.publication_id) >= 10)
        ):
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
                        bundle = await gallery.download(
                            link,
                            directory,
                            **({"expected_count": expected_count} if expected_count is not None else {}),
                        )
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
        if expected_count is not None:
            kinds = bundle.publication_kinds or tuple(item.kind for item in bundle.items("album"))
            if (
                len(kinds) != expected_count
                or (expected_kinds and kinds != expected_kinds)
                or (expected_ids and bundle.publication_ids != expected_ids)
            ):
                raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="incomplete_album", retryable=True)
        return bundle
