"""Inline video results backed by the existing media and Telegram caches."""

import asyncio
import logging
import secrets
import time
from contextlib import suppress

from aiogram.exceptions import TelegramAPIError
from aiogram.types import FSInputFile, InlineQueryResultArticle, InlineQueryResultCachedVideo, InputTextMessageContent

from core import texts as T
from core.models import RenderOptions
from services.links import LinkError, VideoLink, extract_urls, normalize_url

logger = logging.getLogger(__name__)


def inline_link(query: str) -> VideoLink | None:
    raw = query.strip()
    if not raw or len(raw) > 256 or extract_urls(raw) != [raw]:
        return None
    return video_link(raw)


def video_link(url: str) -> VideoLink | None:
    try:
        link = normalize_url(url)
    except LinkError:
        return None
    return None if link.is_live else link


class InlineVideos:
    def __init__(self, settings, database, bot, pipeline):
        self.settings, self.database, self.bot, self.pipeline = settings, database, bot, pipeline
        self.pending: dict[str, tuple[int, str, float]] = {}
        self.task: asyncio.Task | None = None
        self.last_attempt: tuple[str, float] = ("", 0)
        self.guest_tasks: dict[str, asyncio.Task] = {}
        self.guest_lock = asyncio.Lock()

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

    async def submit_guest(self, query_id: str, user_id: int, link: VideoLink | None) -> None:
        if query_id in self.guest_tasks:
            return
        if len(self.guest_tasks) >= self.settings.queue_capacity:
            await self._answer_guest(query_id, T.CORE_ERRORS_QUEUE_FULL)
            return
        deadline = asyncio.get_running_loop().time() + self.settings.request_timeout
        task = asyncio.create_task(self._guest_video(query_id, user_id, link, deadline), name="guest-video")
        self.guest_tasks[query_id] = task

    async def _guest_video(self, query_id: str, user_id: int, link: VideoLink | None, deadline: float) -> None:
        try:
            async with self.guest_lock:
                if link is None:
                    await self._answer_guest(query_id, T.GUEST_VIDEO_LINK_REQUIRED)
                    return
                try:
                    async with asyncio.timeout_at(deadline):
                        result = await self._guest_result(link, self.render(user_id))
                except TimeoutError:
                    await self._answer_guest(query_id, T.DOWNLOAD_TIME_LIMIT)
                    return
                await self._answer_guest(query_id, result or T.GUEST_VIDEO_UNAVAILABLE)
        except Exception as error:
            logger.warning("guest_video_failed type=%s", type(error).__name__)
        finally:
            self.guest_tasks.pop(query_id, None)

    async def _guest_result(self, link: VideoLink, render: RenderOptions) -> InlineQueryResultCachedVideo | None:
        key = render.cache_key(link.cache_key)
        result = self.result(link, render)
        while result is None and self.task is not None and not self.task.done():
            active_key = self.last_attempt[0]
            await asyncio.shield(self.task)
            result = self.result(link, render)
            if active_key == key:
                return result
        if result is None and self.prepare(link, render):
            await asyncio.shield(self.task)
            result = self.result(link, render)
        return result

    async def _answer_guest(self, query_id: str, result: InlineQueryResultCachedVideo | str) -> None:
        if not self.database.claim_guest_reply(query_id):
            return
        if isinstance(result, str):
            result = InlineQueryResultArticle(
                id="guest-video-status",
                title=result,
                input_message_content=InputTextMessageContent(message_text=result),
            )
        try:
            await self.bot.answer_guest_query(guest_query_id=query_id, result=result, request_timeout=8)
        except TelegramAPIError as error:
            logger.warning("guest_reply_failed type=%s", type(error).__name__)
        else:
            logger.info("guest_reply_sent type=%s", result.type)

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
        guests = tuple(self.guest_tasks.values())
        for task in guests:
            task.cancel()
        await asyncio.gather(*guests, return_exceptions=True)
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
