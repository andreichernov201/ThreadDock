"""Inline video results backed by the existing media and Telegram caches."""

import asyncio
import logging
import secrets
import time
from contextlib import suppress

from aiogram.exceptions import TelegramAPIError
from aiogram.types import FSInputFile, InlineQueryResultCachedVideo

from core import texts as T
from core.models import RenderOptions
from services.links import LinkError, VideoLink, extract_urls, normalize_url

logger = logging.getLogger(__name__)


def inline_link(query: str) -> VideoLink | None:
    raw = query.strip()
    if not raw or len(raw) > 256 or extract_urls(raw) != [raw]:
        return None
    try:
        link = normalize_url(raw)
    except LinkError:
        return None
    return None if link.is_live else link


class InlineVideos:
    def __init__(self, settings, database, bot, pipeline):
        self.settings, self.database, self.bot, self.pipeline = settings, database, bot, pipeline
        self.pending: dict[str, tuple[int, str, float]] = {}
        self.task: asyncio.Task | None = None
        self.last_attempt: tuple[str, float] = ("", 0)

    def render(self, user_id: int) -> RenderOptions:
        prefs = self.database.preferences("user", user_id)
        return RenderOptions(prefs["photo_seconds"], prefs["live_limit"])

    def result(self, link: VideoLink, render: RenderOptions) -> InlineQueryResultCachedVideo | None:
        key = render.cache_key(link.cache_key)
        bundle = self.database.get_delivery_cache(self.bot.id, key, "video")
        if not bundle:
            return None
        assets = bundle.items("video")
        if len(assets) != 1 or assets[0].kind != "video":
            return None
        file_id = self.database.file_id(self.bot.id, key, assets[0].filename, "video")
        if not file_id:
            return None
        return InlineQueryResultCachedVideo(id=key, video_file_id=file_id, title=T.INLINE_SEND_VIDEO)

    def ticket(self, user_id: int, query: str) -> str:
        now = time.monotonic()
        self.pending = {key: value for key, value in self.pending.items() if value[2] > now}
        for key, (owner, raw, _) in self.pending.items():
            if owner == user_id and raw == query:
                return key
        if len(self.pending) >= 512:
            self.pending.pop(next(iter(self.pending)))
        token = "iv_" + secrets.token_urlsafe(18)
        self.pending[token] = (user_id, query, now + 600)
        return token

    def consume(self, user_id: int, token: str) -> str | None:
        value = self.pending.get(token)
        if not value or value[0] != user_id:
            return None
        self.pending.pop(token)
        return value[1] if value[2] > time.monotonic() else None

    def prepare(self, link: VideoLink, render: RenderOptions) -> bool:
        if not self.settings.inline_cache_chat_id:
            return False
        key = render.cache_key(link.cache_key)
        if self.task and not self.task.done():
            return self.last_attempt[0] == key
        if self.last_attempt[0] == key and time.monotonic() - self.last_attempt[1] < 60:
            return False
        self.last_attempt = (key, time.monotonic())
        self.task = asyncio.create_task(self._prepare(link, render, key), name="inline-video")
        return True

    async def _prepare(self, link: VideoLink, render: RenderOptions, key: str) -> None:
        try:
            async with asyncio.timeout(self.settings.request_timeout):
                # Allow a paste to settle before starting work. Polling remains free.
                await asyncio.sleep(0.5)
                if self.result(link, render):
                    return
                bundle = await self.pipeline.fetch(link.url, render=render)
                assets = bundle.items("video")
                if len(assets) != 1 or assets[0].kind != "video":
                    return
                asset = assets[0]
                if not asset.path(bundle.directory).is_file():
                    bundle = await self.pipeline.fetch(link.url, render=render, force=True)
                    assets = bundle.items("video")
                    if len(assets) != 1 or assets[0].kind != "video":
                        return
                    asset = assets[0]
                with self.pipeline.using(bundle):
                    path = asset.path(bundle.directory)
                    if path.stat().st_size > self.settings.max_upload_bytes:
                        return
                    message = await self.bot.send_video(
                        chat_id=self.settings.inline_cache_chat_id,
                        video=FSInputFile(path),
                        supports_streaming=True,
                    )
                    try:
                        if message.video:
                            self.database.save_file_id(self.bot.id, key, asset.filename, "video", message.video.file_id)
                            self.database.remember_delivery(key, bundle)
                    finally:
                        with suppress(TelegramAPIError):
                            await self.bot.delete_message(
                                chat_id=self.settings.inline_cache_chat_id, message_id=message.message_id
                            )
        except Exception as error:
            logger.warning("inline_prepare_failed type=%s", type(error).__name__)

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
