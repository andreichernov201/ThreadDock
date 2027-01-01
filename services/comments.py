"""Selected TikTok comments, fetched only from TikTok through PublicHttp."""

import asyncio
import json
import logging
import re
from urllib.parse import urlencode, urlsplit

from core import texts as T
from core.errors import MediaError
from core.models import DeliveryMode, MediaBundle
from services.http import PublicHttp
from services.links import LinkError, VideoLink

logger = logging.getLogger(__name__)


def selected_comment(payload: bytes, identifier: str, video_id: str) -> str:
    try:
        data = json.loads(payload)
        if data.get("status_code") != 0:
            return ""
        for item in data.get("comments") or ():
            if not isinstance(item, dict) or str(item.get("cid")) != identifier:
                continue
            if item.get("aweme_id") is not None and str(item["aweme_id"]) != video_id:
                continue
            text = item.get("text")
            if isinstance(text, str):
                return "".join(
                    c for c in text if c in "\n\t" or (ord(c) >= 32 and not 0xD800 <= ord(c) <= 0xDFFF)
                ).strip()
    except (ValueError, TypeError, AttributeError):
        pass
    return ""


def _clip_caption(value: str) -> str:
    # Telegram measures offsets in UTF-16; never cut a surrogate pair.
    encoded = value.encode("utf-16-le")
    return value if len(encoded) <= 2048 else encoded[:2046].decode("utf-16-le", errors="ignore") + "…"


def comment_caption(text: str) -> str:
    return _clip_caption(T.DOWNLOAD_COMMENT_CAPTION.format(text=text))


def media_caption(bundle: MediaBundle, mode: DeliveryMode) -> str:
    if mode == "audio":
        return ""
    comment = comment_caption(bundle.comment) if bundle.comment else ""
    if bundle.platform == "TikTok" and bundle.originals and bundle.motion_pending and not bundle.story:
        note = T.text("SERVICES_TIKTOK_SLIDESHOW_ORIGINALS")
        return _clip_caption(f"{note}\n\n{comment}" if comment else note)
    if bundle.platform == "TikTok" and bundle.originals and bundle.motion_unverified and not bundle.story:
        note = T.text("SERVICES_TIKTOK_MOTION_UNVERIFIED")
        return _clip_caption(f"{note}\n\n{comment}" if comment else note)
    if mode == "video" and bundle.slideshow_pending and bundle.video is None and not bundle.story:
        note = T.text("SERVICES_TIKTOK_SLIDESHOW_UNAVAILABLE")
        return _clip_caption(f"{note}\n\n{comment}" if comment else note)
    return comment


class TikTokComments:
    def __init__(self, http: PublicHttp):
        self.http = http

    async def resolve(self, link: VideoLink) -> VideoLink:
        if not link.is_short_tiktok:
            return link

        def accept(url: str) -> bool:
            return link.short_target(url) is not None

        try:
            async with asyncio.timeout(6):
                try:
                    async with asyncio.timeout(2.5):
                        target = await self.http.resolve(link.url, accept)
                    if resolved := link.short_target(target):
                        return resolved
                except (MediaError, LinkError, TimeoutError) as error:
                    if isinstance(error, MediaError) and (
                        error.code == "source_rate_limited" or error.retry_after is not None
                    ):
                        raise
                result = await self.http.get_browser(link.url, 8 * 1024**2, accept=accept)
                if resolved := link.short_target(result.url):
                    return resolved
        except (MediaError, LinkError, TimeoutError) as error:
            if isinstance(error, MediaError) and (error.code == "source_rate_limited" or error.retry_after is not None):
                raise
            logger.info("tiktok_comment_redirect unavailable=true")
        return link

    async def text(self, link: VideoLink) -> str:
        match = re.search(r"/(?:video|photo)/([0-9]+)", urlsplit(link.url).path)
        if not link.comment_id or not match:
            return ""
        query = urlencode(
            {
                "aweme_id": match[1],
                "comment_id": link.comment_id,
                "insert_ids": link.comment_id,
                "focus_state": "true",
                "aid": "1988",
                "count": 20,
                "cursor": 0,
            }
        )
        try:
            async with asyncio.timeout(5):
                result = await self.http.get_browser("https://www.tiktok.com/api/comment/list/?" + query, 2 * 1024**2)
            text = selected_comment(result.body, link.comment_id, match[1])
            if text:
                return text
        except (MediaError, TimeoutError):
            logger.info("tiktok_comment_lookup unavailable=true")
        return ""
