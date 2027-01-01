"""TikTok public media, with optional discovery of Live Photo motion clips."""

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import Asset, MediaBundle
from services.http import DeclaredSizeExceeded, PublicHttp
from services.links import LinkError, VideoLink, normalize_url
from services.media import MediaTools
from services.media_stages import media_stage
from services.processes import directory_size
from services.resources import source_complete
from services.tiktok_live import (
    NONPUBLIC_FIELDS,
    SlideMotion,
    public_live_photos,
    public_video_urls,
    slide_motion,
    video_candidates,
)

logger = logging.getLogger(__name__)


def tiktok_media_target(link: VideoLink, url: str) -> VideoLink:
    """Bind a metadata or share response to one first-party publication."""
    try:
        target = normalize_url(url)
    except LinkError:
        raise MediaError(T.SERVICES_YTDLP_UNAVAILABLE, code="source_not_found") from None
    if target.is_live and target.platform == "TikTok":
        raise MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
    if (
        target.platform != "TikTok"
        or not target.publication_id
        or (link.publication_id and target.publication_id != link.publication_id)
    ):
        raise MediaError(T.SERVICES_YTDLP_UNAVAILABLE, code="source_not_found")
    return target


def _content_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()[:16]


class PhotoModeError(MediaError):
    """The page is a confirmed photo post; do not fall back to a video extractor."""


@dataclass(frozen=True)
class PhotoPost:
    title: str
    images: tuple[tuple[str, ...], ...]
    music: tuple[str, ...]
    motion: tuple[SlideMotion, ...] = ()
    story: bool = False
    identifier: str = ""
    is_public: bool = True
    motion_pending: bool = False
    motion_unverified: bool = False


class _PageState(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.current: list[str] = []
        self.documents: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("id") in {
            "__UNIVERSAL_DATA_FOR_REHYDRATION__",
            "SIGI_STATE",
            "sigi-persisted-data",
        }:
            self.active = True
            self.current = []

    def handle_data(self, data):
        if self.active:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.active:
            self.documents.append("".join(self.current))
            self.active = False


def _urls(value) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, dict):
        return _urls(value.get("urlList") or value.get("UrlList") or value.get("url_list") or value.get("url") or [])
    if isinstance(value, list):
        return tuple(item for item in value if isinstance(item, str))
    return ()


def _rendition_rank(variant, limit=49_000_000):
    address = variant.get("PlayAddr")

    def positive(value):
        return value if type(value) is int and value > 0 else 0

    width = positive(address.get("Width")) if isinstance(address, dict) else 0
    height = positive(address.get("Height")) if isinstance(address, dict) else 0
    pixels = (width or positive(variant.get("Width"))) * (height or positive(variant.get("Height")))
    fps = positive(variant.get("FPS"))
    size = positive(address.get("DataSize")) if isinstance(address, dict) else 0
    size = size or positive(variant.get("DataSize"))
    bitrate = positive(variant.get("Bitrate"))
    codec = variant.get("CodecType")
    compatible = isinstance(codec, str) and codec.lower() in {"h264", "avc1"}
    # Unknown size is neither confirmed to fit nor confirmed to exceed the limit.
    return (pixels, fps, bool(pixels and fps and compatible), 2 if 0 < size <= limit else 1 if not size else 0, bitrate)


def _publication(html, expected_id, limit=49_000_000):
    clip = None
    parser = _PageState()
    parser.feed(html)
    for document in parser.documents:
        try:
            stack = [json.loads(document)]
        except ValueError:
            continue
        visited = 0
        while stack and visited < 50000:
            node = stack.pop()
            visited += 1
            if isinstance(node, dict):
                identifier = str(node.get("id") or node.get("aweme_id") or "")
                image_post = node.get("imagePost") or node.get("image_post_info") or {}
                images = image_post.get("images", []) if isinstance(image_post, dict) else []
                if images and (expected_id is None or identifier == expected_id):
                    if not isinstance(images, list) or not all(isinstance(image, dict) for image in images):
                        raise MediaError(T.SERVICES_TIKTOK_INVALID_PHOTO_DATA, code="photo_metadata")
                    candidates = tuple(_urls(image.get("imageURL") or image.get("display_image")) for image in images)
                    if any(not item for item in candidates):
                        raise MediaError(T.SERVICES_TIKTOK_INCOMPLETE_PHOTO_DATA, code="photo_metadata")
                    music = node.get("music") or {}
                    if not isinstance(music, dict):
                        music = {}
                    return PhotoPost(
                        str(node.get("desc") or "TikTok Photo Mode")[:500],
                        candidates,
                        _urls(music.get("playUrl") or music.get("play_url")),
                        tuple(slide_motion(image) for image in images),
                        bool(node.get("story") or node.get("is_story")),
                        identifier,
                        not any(node.get(key) for key in NONPUBLIC_FIELDS),
                    )
                video = node.get("video")
                if (
                    identifier
                    and (expected_id is None or identifier == expected_id)
                    and isinstance(video, dict)
                    and clip is None
                    and not image_post
                    and not any(node.get(key) for key in NONPUBLIC_FIELDS)
                ):
                    urls = []
                    variants = video.get("bitrateInfo") or []
                    if isinstance(variants, list):
                        variants = [v for v in variants if isinstance(v, dict)]
                        for variant in sorted(variants, key=lambda row: _rendition_rank(row, limit), reverse=True):
                            address = variant.get("PlayAddr") or {}
                            key = str(address.get("UrlKey", "")) if isinstance(address, dict) else ""
                            if "dash" not in str(variant.get("Format", "")).lower() and "bytevc2" not in key:
                                # TikTok's VVC variants are not decodable by standard
                                # FFmpeg; hvc1-only endpoints can omit original audio.
                                urls.extend(url for url in _urls(address) if "/media-video-hvc1/" not in url)
                    urls.extend(_urls(video.get("playAddr")))
                    urls.extend(_urls(video.get("PlayAddrStruct")))
                    if urls:
                        clip = str(node.get("desc") or "TikTok")[:500], tuple(dict.fromkeys(urls))
                stack.extend(reversed(list(node.values())))
            elif isinstance(node, list):
                stack.extend(reversed(node))
    return clip


def parse_photo_page(html: str, expected_id: str | None = None) -> PhotoPost | None:
    result = _publication(html, expected_id)
    return result if isinstance(result, PhotoPost) else None


def parse_video_page(html: str, expected_id: str | None = None) -> tuple[str, tuple[str, ...]] | None:
    result = _publication(html, expected_id)
    return result if isinstance(result, tuple) else None


async def _sources(http, identifier, urls):
    # Try the highest ranked direct alternatives before another metadata
    # provider call. The direct page usually already has multiple CDN addresses.
    direct = video_candidates(urls)
    tried = direct[:3]
    for url in tried:
        yield url
    extra = ()
    if identifier and len(identifier) >= 10:
        with media_stage("tiktok_player", "TikTok"):
            extra = await public_video_urls(http, identifier)
    ordered = dict.fromkeys((*extra, *direct[3:]))
    for url in tried:
        ordered.pop(url, None)
    for url in list(ordered)[: 5 - len(tried)]:
        yield url


class TikTokPhotos:
    def __init__(self, settings: Settings, http: PublicHttp, media: MediaTools, *, slideshow: bool = True):
        self.settings, self.http, self.media = settings, http, media
        self.slideshow = slideshow

    async def _download_candidates(self, urls: tuple[str, ...], target: Path, limit: int) -> str:
        last_error = None
        for url in urls[:5]:
            try:
                # CDN addresses sometimes use an HTTP spelling but also support HTTPS.
                if url.startswith("http://"):
                    url = "https://" + url[7:]
                async with asyncio.timeout(self.settings.download_timeout):
                    return (await self.http.get(url, limit, destination=target)).content_type
            except MediaError as error:
                if error.retry_after is not None or error.code in {"file_too_large", "source_rate_limited"}:
                    raise
                last_error = error
        raise last_error or MediaError(T.SERVICES_TIKTOK_MEDIA_URL_MISSING, code="photo_metadata")

    async def _verified_candidates(self, urls, target, limit, validate):
        """One bounded window for a position's CDN alternatives, not each encoding."""
        last_error = None
        try:
            async with asyncio.timeout(self.settings.download_timeout):
                for url in urls[:5]:
                    try:
                        content_type = await self._download_candidates((url,), target, limit)
                        return await validate(target, content_type)
                    except MediaError as error:
                        if error.retry_after is not None or error.code == "source_rate_limited":
                            raise
                        if error.code not in {
                            "invalid_media",
                            "invalid_image",
                            "file_too_large",
                            "no_video",
                            "network",
                            "empty_response",
                            "source_http",
                            "source_temporary",
                            "unavailable",
                        }:
                            # A local encoder failure or exhausted disk is not a CDN miss.
                            raise
                        last_error = error
                        logger.info("tiktok_media_candidate_failed code=%s", error.code)
                    finally:
                        target.unlink(missing_ok=True)
        except TimeoutError as error:
            raise MediaError(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="source_temporary", retryable=True) from error
        raise last_error or MediaError(T.SERVICES_TIKTOK_MEDIA_URL_MISSING, code="photo_metadata")

    async def _photo_candidate(self, target: Path, content_type: str, directory: Path) -> Asset:
        extension = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
            "image/avif": ".avif",
            "image/heic": ".heic",
            "image/heif": ".heif",
            "image/gif": ".gif",
        }.get(content_type, ".img")
        source = target.with_suffix(extension)
        if source != target:
            target.replace(source)
        try:
            asset = await self.media.photo(source, directory)
        except BaseException:
            source.unlink(missing_ok=True)
            raise
        if source.name != asset.filename:
            source.unlink(missing_ok=True)
        # The candidate helper removes the download name; a valid image with an
        # unknown MIME type must be normalized or renamed to a real extension.
        if asset.filename == target.name:
            canonical = directory / (target.stem + "-original.jpg")
            target.replace(canonical)
            asset = replace(asset, filename=canonical.name)
        return asset

    async def _motion_candidate(self, source: Path, content_type: str, directory: Path, index: int):
        info = await self.media.probe(source)
        if not info.video_codec or info.video_codec in {"mjpeg", "png", "webp", "gif", "apng"} or info.duration <= 0:
            raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media")
        motion, sound = await self.media.compatible_video(source, directory, info=info)
        digest = await asyncio.to_thread(_content_digest, motion.path(directory))
        target = directory / f"motion-{index:03}-{digest}.mp4"
        motion.path(directory).replace(target)
        return replace(motion, filename=target.name), sound

    async def download(self, link: VideoLink, directory: Path) -> MediaBundle | None:
        response = await self.http.get(link.url, 8 * 1024**2)
        target = tiktok_media_target(link, response.url)
        identifier = target.publication_id
        confirmed_photo = link.tiktok_kind == "photo" or target.tiktok_kind == "photo"
        try:
            with media_stage("classify", "TikTok"):
                item = _publication(
                    response.body.decode("utf-8", errors="replace"),
                    identifier,
                    getattr(self.settings, "max_upload_bytes", 49_000_000),
                )
                post = item if isinstance(item, PhotoPost) else None
            if post is None and target.tiktok_kind == "photo":
                # The public photo route can omit itemStruct while the canonical
                # video spelling exposes the same public post's complete state.
                canonical = target.url.replace("/photo/", "/video/", 1)
                alternate = await self.http.get(canonical, 8 * 1024**2)
                tiktok_media_target(target, alternate.url)
                post = parse_photo_page(alternate.body.decode("utf-8", errors="replace"), identifier)
        except MediaError as error:
            raise PhotoModeError(
                str(error), code=error.code, retryable=error.retryable, retry_after=error.retry_after
            ) from error
        logger.info(
            "tiktok_photo_probe route=%s metadata=%s bytes=%s",
            "photo" if confirmed_photo else target.tiktok_kind,
            "found" if post is not None else "missing",
            len(response.body),
        )
        if post is None:
            if confirmed_photo:
                raise PhotoModeError(T.SERVICES_TIKTOK_PHOTO_METADATA_UNAVAILABLE, code="photo_metadata_missing")
            if not isinstance(item, tuple):
                return None
            title, urls = item
            source = directory / "tiktok-source.mp4"
            last_error = None
            try:
                # Candidate URLs are already resolved. Share one download
                # window across them, including probes and rejected responses.
                async with asyncio.timeout(self.settings.download_timeout):
                    async for url in _sources(self.http, identifier, urls):
                        try:
                            await self._download_candidates((url,), source, self.settings.max_download_bytes)
                            info = await self.media.probe(source)
                            if not info.video_codec:
                                raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media")
                            break
                        except DeclaredSizeExceeded as error:
                            # No body read: try another rendition of this same public post.
                            # A streamed overflow still stops the entire request below.
                            last_error = error
                            logger.info("tiktok_video_candidate_skipped reason=content_length")
                        except MediaError as error:
                            if error.retry_after is not None or error.code in {
                                "file_too_large",
                                "duration_limit",
                                "source_rate_limited",
                            }:
                                raise
                            if not isinstance(last_error, DeclaredSizeExceeded):
                                last_error = error
                            logger.info("tiktok_video_candidate_failed code=%s", error.code)
                    else:
                        raise last_error or MediaError(T.SERVICES_YTDLP_DOWNLOAD_FAILED, code="no_video")
            except TimeoutError as error:
                raise MediaError(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="source_temporary", retryable=True) from error
            # Once a valid video is downloaded, conversion failures must not
            # restart downloads/transcodes of every alternate URL of that file.
            source_complete(directory, self.settings)
            asset, has_audio = await self.media.compatible_video(source, directory, info=info)
            return MediaBundle(
                directory,
                link.url,
                link.platform,
                title,
                asset,
                has_audio=has_audio,
                story="story" in (link.tiktok_kind, target.tiktok_kind),
            )
        return await self.render_post(link, directory, replace(post, story=post.story or target.tiktok_kind == "story"))

    async def render_post(self, link: VideoLink, directory: Path, post: PhotoPost) -> MediaBundle:
        try:
            if len(post.images) > self.settings.max_photos:
                raise MediaError(T.SERVICES_TIKTOK_TOO_MANY_PHOTOS, code="photo_count")
            motion = post.motion or (SlideMotion(),) * len(post.images)
            attempted = False
            if (
                self.settings.tiktok_live_photos
                and post.is_public
                and post.identifier
                and any(not slide.urls and not slide.static for slide in motion)
            ):
                attempted = True
                lookup = await public_live_photos(self.http, post.identifier, post.images)
                if lookup.slides is not None:
                    motion = tuple(slide.merge(fallback) for slide, fallback in zip(motion, lookup.slides, strict=True))
            # A partially described carousel cannot establish the remaining
            # positions as static, even when a secondary lookup is disabled.
            # A failed public lookup with no known moving slides still leaves
            # motion unverified. Keep the requested still slideshow available,
            # but distinguish it from a fully described publication.
            known_motion = any(slide.declared or slide.urls for slide in motion)
            unknown = any(not slide.declared and not slide.urls and not slide.static for slide in motion)
            pending = known_motion and unknown
            post = replace(
                post,
                motion=motion,
                motion_pending=pending or post.motion_pending,
                motion_unverified=post.motion_unverified or (attempted and unknown and not known_motion),
            )
            return await self._render_post(link, directory, post)
        except MediaError as error:
            raise PhotoModeError(
                str(error), code=error.code, retryable=error.retryable, retry_after=error.retry_after
            ) from error

    async def _render_post(self, link: VideoLink, directory: Path, post: PhotoPost) -> MediaBundle:
        if len(post.images) > self.settings.max_photos:
            raise MediaError(T.SERVICES_TIKTOK_TOO_MANY_PHOTOS, code="photo_count")
        images: list[Path] = []
        still_assets = []
        rendered = {}
        for index, urls in enumerate(post.images):
            if urls in rendered:
                photo = rendered[urls]
                still_assets.append(photo)
                images.append(photo.path(directory))
                continue
            original = directory / f"original-{index + 1:03}.img"

            async def validate(target, content_type):
                return await self._photo_candidate(target, content_type, directory)

            photo = await self._verified_candidates(
                urls, original, min(30 * 1024**2, self.settings.max_upload_bytes), validate
            )
            rendered[urls] = photo
            still_assets.append(photo)
            images.append(photo.path(directory))
            if directory_size(directory) > self.settings.max_download_bytes:
                raise MediaError(T.SERVICES_TIKTOK_PHOTO_POST_TOO_LARGE, code="file_too_large")
        music = None
        audio_asset = None
        if post.music:
            try:
                async with asyncio.timeout(min(30, self.settings.process_timeout)):
                    music = directory / "music.bin"
                    await self._download_candidates(
                        post.music, music, min(self.settings.max_download_bytes, self.settings.max_upload_bytes)
                    )
                    audio_asset = await self.media.extract_audio(music, directory)
                    music = audio_asset.path(directory) if audio_asset else None
            except (MediaError, TimeoutError) as error:
                logger.info("optional_photo_music code=%s", getattr(error, "code", "timeout"))
                music = None
        if directory_size(directory) > self.settings.max_download_bytes:
            raise MediaError(T.SERVICES_TIKTOK_PHOTO_POST_TOO_LARGE, code="file_too_large")
        originals = []
        motion_paths = {}
        incomplete = False
        original_audio = False
        motion_throttled = False
        for index, (image, asset) in enumerate(zip(images, still_assets, strict=True)):
            slide = post.motion[index] if index < len(post.motion) else SlideMotion()
            if asset.kind == "video":
                motion_paths[index] = image
            if slide.urls and not motion_throttled:
                source = directory / f"live-{index:03}.mp4"
                try:
                    remaining = self.settings.max_download_bytes - directory_size(directory)
                    if remaining <= 0:
                        raise MediaError(T.SERVICES_TIKTOK_PHOTO_POST_TOO_LARGE, code="file_too_large")

                    async def validate(target, content_type):
                        return await self._motion_candidate(target, content_type, directory, index)

                    motion, sound = await self._verified_candidates(slide.urls, source, remaining, validate)
                    target = motion.path(directory)
                    native = asset.kind == "photo" and motion.duration <= 10 and target.stat().st_size <= 10_000_000
                    asset = replace(
                        motion,
                        kind="live_photo" if native else "video",
                        photo_filename=image.name if asset.kind == "photo" else "",
                    )
                    motion_paths[index] = target
                    original_audio = original_audio or sound
                except (MediaError, TimeoutError) as error:
                    incomplete = True
                    if isinstance(error, MediaError) and (
                        error.retry_after is not None or error.code == "source_rate_limited"
                    ):
                        motion_throttled = True
                    logger.info("optional_tiktok_motion code=%s", getattr(error, "code", "timeout"))
                finally:
                    source.unlink(missing_ok=True)
            elif slide.declared or slide.urls:
                incomplete = True
            originals.append(asset)
        video, has_audio = None, original_audio
        if incomplete:
            logger.info("tiktok_photo_motion incomplete=true playable=%s slides=%s", len(motion_paths), len(images))
        slideshow = bool(post.music or (motion_paths and len(images) > 1))
        story = post.story or link.tiktok_kind == "story"
        slideshow_pending = slideshow and not story
        if (
            slideshow_pending
            and self.slideshow
            and not post.motion_pending
            and not incomplete
            and (music or motion_paths)
            and all(asset.kind != "document" for asset in still_assets)
        ):
            try:
                if motion_paths:
                    video, has_audio = await self.media.slideshow(images, music, directory, motion=motion_paths)
                else:
                    video, has_audio = await self.media.slideshow(images, music, directory)
                # file_id is keyed by asset name. A recovered moving slideshow
                # must never reuse a previous degraded/static upload's file_id.
                digest = await asyncio.to_thread(_content_digest, video.path(directory))
                target = directory / f"slideshow-{digest}.mp4"
                video.path(directory).replace(target)
                video = replace(video, filename=target.name)
                slideshow_pending = False
            except (MediaError, TimeoutError) as error:
                logger.info("optional_slideshow code=%s", getattr(error, "code", "timeout"))
        return MediaBundle(
            directory,
            link.url,
            link.platform,
            post.title,
            video,
            tuple(originals),
            audio_asset,
            has_audio,
            motion_pending=post.motion_pending or incomplete,
            motion_unverified=post.motion_unverified,
            story=story,
            slideshow_pending=slideshow_pending,
        )
