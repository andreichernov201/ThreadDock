"""Gallery extraction in an isolated CLI; every media download uses PublicHttp.

gallery-dl is a separately distributed GPL-2.0 dependency. No upstream code is
copied into this MIT project and no user configuration is loaded. TikTok's
optional public motion discovery is shared with the direct page adapter.
"""

import asyncio
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.instagram_links import story_from_url
from core.models import Asset, CacheScope, MediaBundle
from services.cookies import cookie_path
from services.http import DownloadBudget, PublicHttp
from services.image_formats import image_format
from services.links import TIKTOK_HOST, VideoLink
from services.media import MediaTools
from services.network import SafeProxy
from services.processes import directory_size, run_process
from services.tiktok import PhotoPost, TikTokPhotos, tiktok_media_target
from services.tiktok_live import NONPUBLIC_FIELDS, slide_motion
from services.ytdlp import source_error

logger = logging.getLogger(__name__)


class FetchEntry(Protocol):
    async def __call__(self, url: str, limit: int, *, destination: Path, budget: DownloadBudget): ...


def gallery_target(link: VideoLink) -> tuple[str, str]:
    """Translate individual TikTok Story URLs without returning unrelated stories."""
    if link.tiktok_kind == "story":
        owner = urlsplit(link.url).path.split("/", 2)[1]
        return f"https://{TIKTOK_HOST}/{owner}/stories", link.publication_id
    return link.url, ""


def _is_audio(metadata: dict) -> bool:
    return (
        metadata.get("type") == "audio"
        or bool(metadata.get("audio_url"))
        or str(metadata.get("extension", "")).lower() in {"mp3", "m4a", "aac", "ogg", "opus", "wav"}
    )


def parse_gallery(
    payload: bytes, maximum: int, story_id: str = "", *, expected_count: int | None = None, tiktok_id: str = ""
) -> list[tuple[str, dict]]:
    try:
        messages = json.loads(payload)
        if not isinstance(messages, list):
            raise ValueError
        items = []
        visual_count = audio_count = 0
        for message in messages:
            if not isinstance(message, list) or not message:
                raise ValueError
            if message[0] == -1:
                detail = message[-1]
                raise source_error(str(detail).encode())
            if message[0] != 3:
                continue
            _, url, metadata = message
            if not isinstance(url, str) or not isinstance(metadata, dict):
                raise ValueError
            if story_id and str(metadata.get("id")) != story_id:
                continue
            if tiktok_id and str(metadata.get("id")) != tiktok_id:
                raise ValueError
            # Every download message is a position, not a unique URL.
            items.append((url, metadata))
            if _is_audio(metadata):
                audio_count += 1
            else:
                visual_count += 1
            if visual_count > maximum or audio_count > maximum:
                raise MediaError(T.SERVICES_TIKTOK_TOO_MANY_PHOTOS, code="photo_count")
        # gallery-dl provides num/count for Instagram carousels. Never accept
        # a partial or out-of-order result when those fields are present.
        groups = {}
        for _, meta in items:
            count, number = meta.get("count"), meta.get("num")
            identity = meta.get("post_shortcode") or meta.get("post_id") or meta.get("shortcode") or meta.get("id")
            if meta.get("category") == "instagram" and type(count) is int and count > 1:
                if not isinstance(identity, (str, int)) or type(number) is not int:
                    raise ValueError
                expected, positions, total = groups.setdefault(identity, (count, [], 0))
                if expected != count:
                    raise ValueError
                if not _is_audio(meta):
                    positions.append(number)
                groups[identity] = expected, positions, total + 1
        for count, positions, total in groups.values():
            # gallery-dl's count includes optional soundtrack entries. They
            # are metadata only for Instagram, not extra visual positions.
            if positions != list(range(1, len(positions) + 1)):
                raise ValueError
            if expected_count is not None and len(positions) != expected_count:
                raise ValueError
            if expected_count is None and total != count:
                raise ValueError
        if not visual_count:
            raise MediaError(T.SERVICES_YTDLP_UNAVAILABLE, code="unavailable")
        if tiktok_id:
            _check_tiktok_gallery(items)
        return items
    except (ValueError, TypeError, KeyError) as error:
        raise MediaError(T.SERVICES_YTDLP_DOWNLOAD_FAILED, code="gallery_metadata") from error


def _check_tiktok_gallery(items: list[tuple[str, dict]]) -> None:
    visual = [(url, metadata) for url, metadata in items if not _is_audio(metadata)]
    if not any(metadata.get("type") == "image" for _, metadata in visual):
        if len(visual) != 1 or visual[0][1].get("type") != "video":
            raise ValueError
        return
    # gallery-dl's image rows carry their original imagePost and 1-based position.
    # A CLI result that stops before the last image still exits successfully.
    post = visual[0][1].get("imagePost")
    images = post.get("images") if isinstance(post, dict) else None
    if not isinstance(images, list) or len(images) != len(visual):
        raise ValueError
    for position, ((url, metadata), image) in enumerate(zip(visual, images, strict=True), 1):
        if metadata.get("type") != "image" or type(metadata.get("num")) is not int or metadata["num"] != position:
            raise ValueError
        address = image.get("imageURL") if isinstance(image, dict) else None
        urls = address.get("urlList") if isinstance(address, dict) else None
        if not isinstance(urls, list) or not urls or url != urls[0]:
            raise ValueError


class GalleryAdapter:
    def __init__(
        self,
        settings: Settings,
        http: PublicHttp,
        tools: MediaTools,
        *,
        scope: CacheScope | None = None,
        slideshow: bool = True,
    ):
        self.scope = scope
        self.slideshow = slideshow
        self.settings, self.http, self.tools = settings, http, tools

    async def download(self, link: VideoLink, directory: Path, *, expected_count: int | None = None) -> MediaBundle:
        if link.is_short_tiktok:
            response = await self.http.get(link.url, 8 * 1024**2)
            link = tiktok_media_target(link, response.url)
        target, story_id = gallery_target(link)
        instagram_story = story_from_url(link.url) if link.platform == "Instagram" else None
        if instagram_story:
            target = instagram_story.gallery_url
        async with SafeProxy() as proxy:
            command = [
                self.settings.gallerydl,
                "--config-ignore",
                "--no-input",
                "--no-colors",
                "--no-postprocessors",
                "--resolve-json",
                "--proxy",
                proxy.url,
                "--retries",
                "0",
                "--http-timeout",
                "8",
                "--range",
                f"1-{2 * self.settings.max_photos + 1}",
                "-o",
                "cache.file=null",
                "-o",
                "extractor.netrc=false",
                "-o",
                "extractor.sleep-request=0",
                "-o",
                "extractor.tiktok.audio=true",
            ]
            if link.platform == "Instagram":
                # Ask for the soundtrack entry metadata so the extractor's
                # count is meaningful, and request direct video URLs rather
                # than unresolved ytdl: DASH markers. No soundtrack bytes are
                # fetched by the ordinary Instagram album path below.
                command += ["-o", "extractor.instagram.audio=merged", "-o", "extractor.instagram.videos=merged"]
            if original := cookie_path(self.settings, self.scope):
                cookies = directory / "gallery-cookies.txt"
                shutil.copyfile(original, cookies)
                command += ["--cookies", str(cookies)]
            result = await run_process(
                command + ["--", target],
                timeout=min(self.settings.download_timeout, self.settings.extractor_timeout),
                resource="network",
                cwd=directory,
                output_limit=16 * 1024**2,
            )
        if result.returncode:
            raise source_error(result.stderr)
        if instagram_story and b"Missing media in post" in result.stderr:
            # gallery-dl can skip a missing slide and still exit successfully.
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="incomplete_album")
        entries = parse_gallery(
            result.stdout,
            self.settings.max_photos,
            story_id,
            expected_count=expected_count,
            tiktok_id=link.publication_id if link.platform == "TikTok" else "",
        )
        if instagram_story:
            if not instagram_story.media_id:
                counts = [item.get("count") for _, item in entries]
                positions = [item.get("num") for _, item in entries if not _is_audio(item)]
                correct_count = all(type(count) is int and count == len(entries) for count in counts)
                correct_order = positions == list(range(1, len(positions) + 1))
                if not correct_count or not correct_order:
                    raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="incomplete_album")
            entries = [(url, item) for url, item in entries if not _is_audio(item)]
            ids = {str(item.get("media_id", "")) for _, item in entries}
            if (
                len(ids) != len(entries)
                or (instagram_story.media_id and len(entries) != 1)
                or not all(instagram_story.matches_gallery(item) for _, item in entries)
            ):
                raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="incomplete_album")
        return await self.render_entries(link, directory, entries)

    async def _download_entry(
        self, url: str, directory: Path, index: int, metadata: dict, budget: DownloadBudget, fetch: FetchEntry | None
    ):
        extension = str(metadata.get("extension", "")).lower()
        is_music = _is_audio(metadata)
        suffix = extension if extension.isalnum() and len(extension) < 8 else "bin"
        source = directory / f"gallery-{index:03}.{suffix}"
        if fetch is None and url.startswith("http://"):
            url = "https://" + url[7:]
        try:
            await (fetch or self.http.get)(url, self.settings.max_download_bytes, destination=source, budget=budget)
        except (MediaError, TimeoutError) as error:
            if not is_music:
                raise
            logger.info("optional_gallery_audio code=%s", getattr(error, "code", "timeout"))
            return None
        return source, extension, is_music, metadata

    async def render_entries(
        self, link: VideoLink, directory: Path, entries: list[tuple[str, dict]], *, fetch: FetchEntry | None = None
    ) -> MediaBundle:
        if link.platform == "Instagram":
            entries = [(url, metadata) for url, metadata in entries if not metadata.get("audio_url")]
        # The same motion discovery/rendering must run when the independent
        # extractor succeeds after the direct page failed.
        image_entries = [(url, metadata) for url, metadata in entries if metadata.get("type") == "image"]
        ids = {str(metadata.get("id") or "") for _, metadata in entries}
        if (
            link.platform == "TikTok"
            and image_entries
            and len(ids) == 1
            and all(metadata.get("type") in {"image", "audio"} for _, metadata in entries)
        ):
            metadata = image_entries[0][1]
            post = PhotoPost(
                str(metadata.get("title") or metadata.get("desc") or "TikTok")[:500],
                tuple((url,) for url, _ in image_entries),
                tuple(url for url, info in entries if info.get("type") == "audio"),
                tuple(slide_motion(info.get("image")) for _, info in image_entries),
                bool(metadata.get("story") or metadata.get("is_story")),
                next(iter(ids)),
                not any(metadata.get(key) for key in NONPUBLIC_FIELDS),
            )
            return await TikTokPhotos(self.settings, self.http, self.tools, slideshow=self.slideshow).render_post(
                link, directory, post
            )
        assets: list[Asset] = []
        kinds = []
        identities = []
        rendered = {}
        audio = None
        has_audio = False
        title = link.platform
        budget = DownloadBudget(self.settings.max_download_bytes * 3)
        for offset in range(0, len(entries), 3):
            downloads = {}
            for index, (url, metadata) in enumerate(entries[offset : offset + 3], offset):
                key = (url, str(metadata.get("type")), str(metadata.get("extension")), bool(metadata.get("video_url")))
                if key not in rendered and key not in downloads:
                    downloads[key] = asyncio.create_task(
                        self._download_entry(url, directory, index, metadata, budget, fetch)
                    )
            try:
                for index, (url, metadata) in enumerate(entries[offset : offset + 3], offset):
                    key = (
                        url,
                        str(metadata.get("type")),
                        str(metadata.get("extension")),
                        bool(metadata.get("video_url")),
                    )
                    identifier = metadata.get("shortcode")
                    identity = (
                        identifier
                        if isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identifier)
                        else ""
                    )
                    if key in rendered:
                        asset, kind, sound = rendered[key]
                        if metadata.get("audio_expected") and not sound:
                            raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media")
                        if asset is not None:
                            assets.append(asset)
                            kinds.append(kind)
                            identities.append(identity)
                            has_audio = has_audio or sound
                        continue
                    entry = await downloads[key]
                    if entry is None:
                        rendered[key] = None, "", False
                        continue
                    source, extension, is_music, metadata = entry
                    try:
                        sound = False
                        if is_music:
                            audio = await self.tools.extract_audio(source, directory)
                            rendered[key] = None, "", False
                            continue
                        image = image_format(source)
                        declared_video = metadata.get("type") == "video" or bool(metadata.get("video_url"))
                        declared_image = metadata.get("type") == "image"
                        if declared_video and image:
                            raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media")
                        if image or declared_image:
                            asset = await self.tools.photo(source, directory)
                            kind = "photo"
                        else:
                            info = await self.tools.probe(source)
                            if (
                                not info.video_codec
                                or info.duration <= 0
                                or (metadata.get("audio_expected") and not info.audio_codec)
                            ):
                                raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media")
                            asset, sound = await self.tools.compatible_video(source, directory, info=info)
                            output = directory / f"media-{index:03}.mp4"
                            asset.path(directory).replace(output)
                            asset = Asset(output.name, "video", asset.duration, asset.width, asset.height)
                            kind = "video"
                        has_audio = has_audio or sound
                        assets.append(asset)
                        kinds.append(kind)
                        identities.append(identity)
                        rendered[key] = asset, kind, sound
                        title = str(metadata.get("title") or metadata.get("description") or title)[:500]
                    except (MediaError, TimeoutError) as error:
                        if not is_music:
                            raise
                        logger.info("optional_gallery_audio code=%s", getattr(error, "code", "timeout"))
                    if directory_size(directory) > self.settings.max_download_bytes * 3:
                        raise MediaError(T.SERVICES_PROCESSES_DOWNLOAD_TOO_LARGE, code="file_too_large")
            finally:
                for download in downloads.values():
                    download.cancel()
                await asyncio.gather(*downloads.values(), return_exceptions=True)
        if not assets:
            raise MediaError(T.SERVICES_YTDLP_UNAVAILABLE, code="unavailable")
        story = link.tiktok_kind == "story" or any(
            metadata.get("story") or metadata.get("is_story") for _, metadata in entries
        )
        photos = tuple(asset for asset, kind in zip(assets, kinds, strict=True) if kind == "photo")
        publication_kinds = tuple(kinds)
        publication_ids = tuple(identities) if link.platform == "Instagram" and all(identities) else ()
        if publication_ids and len(set(publication_ids)) != len(publication_ids):
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="incomplete_album", retryable=True)
        if len(photos) == len(assets):
            video, has_audio = None, False
            # Only TikTok Photo Mode requests soundtrack-based slideshows. Other
            # source albums stay in order as originals, including animations.
            pending = bool(link.platform == "TikTok" and audio and not story)
            if pending and self.slideshow and all(asset.kind == "photo" for asset in photos):
                try:
                    video, has_audio = await self.tools.slideshow(
                        [asset.path(directory) for asset in photos], audio.path(directory), directory
                    )
                    pending = False
                except (MediaError, TimeoutError) as error:
                    logger.info("optional_gallery_slideshow code=%s", getattr(error, "code", "timeout"))
            return MediaBundle(
                directory,
                link.url,
                link.platform,
                title,
                video,
                photos,
                audio,
                has_audio,
                story=story,
                slideshow_pending=pending,
                publication_kinds=publication_kinds,
                publication_ids=publication_ids,
            )
        return MediaBundle(
            directory,
            link.url,
            link.platform,
            title,
            None,
            photos,
            audio,
            has_audio,
            media=tuple(assets),
            story=story,
            publication_kinds=publication_kinds,
            publication_ids=publication_ids,
        )
