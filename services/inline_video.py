"""Inline video results backed by the existing media and Telegram caches."""

import asyncio
import logging
import secrets
import time
from contextlib import suppress

from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    FSInputFile,
    InlineQueryResultArticle,
    InlineQueryResultCachedVideo,
    InputMediaVideo,
    InputTextMessageContent,
)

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


def pending_result_id(link: VideoLink) -> str:
    return "pending_" + link.cache_key[:56]


class InlineVideos:
    def __init__(self, settings, database, bot, pipeline):
        self.settings, self.database, self.bot, self.pipeline = settings, database, bot, pipeline
        self.pending: dict[str, tuple[int, str, float]] = {}
        self.task: asyncio.Task[InlineQueryResultCachedVideo | None] | None = None
        self.last_attempt: tuple[str, float] = ("", 0)
        self.guest_tasks: dict[str, asyncio.Task] = {}
        self.inline_tasks: dict[str, asyncio.Task] = {}
        self.reply_lock = asyncio.Lock()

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
        return InlineQueryResultCachedVideo(id=key, video_file_id=file_id, title=T.text("INLINE_SEND_VIDEO"))

    async def submit_guest(self, query_id: str, user_id: int, link: VideoLink | None) -> None:
        if query_id in self.guest_tasks:
            return
        if self._queue_full():
            await self._answer_guest(query_id, T.text("CORE_ERRORS_QUEUE_FULL"))
            return
        deadline = asyncio.get_running_loop().time() + self.settings.request_timeout
        task = asyncio.create_task(self._guest_video(query_id, user_id, link, deadline), name="guest-video")
        self.guest_tasks[query_id] = task

    async def _guest_video(self, query_id: str, user_id: int, link: VideoLink | None, deadline: float) -> None:
        try:
            async with self.reply_lock:
                if link is None:
                    await self._answer_guest(query_id, T.text("GUEST_VIDEO_LINK_REQUIRED"))
                    return
                result = await self._reply_result(link, user_id, deadline, T.text("GUEST_VIDEO_UNAVAILABLE"))
                await self._answer_guest(query_id, result, deadline=deadline)
        except Exception as error:
            logger.warning("guest_video_failed type=%s", type(error).__name__)
        finally:
            self.guest_tasks.pop(query_id, None)

    async def submit_inline(self, message_id: str, user_id: int, link: VideoLink) -> None:
        if message_id in self.inline_tasks:
            return
        if self._queue_full():
            await self._edit_inline(message_id, T.text("CORE_ERRORS_QUEUE_FULL"))
            return
        deadline = asyncio.get_running_loop().time() + self.settings.request_timeout
        task = asyncio.create_task(
            self._finish_inline(message_id, user_id, link, deadline), name="selected-inline-video"
        )
        self.inline_tasks[message_id] = task

    def _queue_full(self) -> bool:
        return len(self.guest_tasks) + len(self.inline_tasks) >= self.settings.queue_capacity

    async def _finish_inline(self, message_id: str, user_id: int, link: VideoLink, deadline: float) -> None:
        try:
            await self._remove_inline_keyboard(message_id)
            async with self.reply_lock:
                result = await self._reply_result(link, user_id, deadline, T.text("INLINE_VIDEO_UNAVAILABLE"))
                await self._edit_inline(message_id, result, deadline=deadline)
        except Exception as error:
            logger.warning("inline_delivery_failed type=%s", type(error).__name__)
        finally:
            self.inline_tasks.pop(message_id, None)

    async def _remove_inline_keyboard(self, message_id: str) -> None:
        # Telegram supplies the editable message ID only if the result has a keyboard.
        try:
            await self.bot.edit_message_reply_markup(inline_message_id=message_id, request_timeout=3)
        except TelegramAPIError as error:
            logger.warning("inline_keyboard_remove_failed type=%s", type(error).__name__)

    def _timeout_message(self) -> str:
        return T.text("DOWNLOAD_TIME_LIMIT").format(seconds=int(self.settings.request_timeout))

    async def _edit_inline(
        self, message_id: str, result: InlineQueryResultCachedVideo | str, *, deadline: float | None = None
    ) -> None:
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            result = self._timeout_message()
        try:
            if isinstance(result, str):
                await self.bot.edit_message_text(inline_message_id=message_id, text=result, request_timeout=8)
                return
            media = InputMediaVideo(media=result.video_file_id, supports_streaming=True)
            async with asyncio.timeout_at(deadline):
                await self.bot.edit_message_media(inline_message_id=message_id, media=media, request_timeout=8)
        except (TelegramAPIError, TimeoutError) as error:
            logger.warning("inline_edit_failed type=%s", type(error).__name__)
        else:
            logger.info("inline_video_delivered")

    async def _reply_result(
        self, link: VideoLink, user_id: int, deadline: float, unavailable: str
    ) -> InlineQueryResultCachedVideo | str:
        try:
            async with asyncio.timeout_at(deadline):
                result = await self._prepared_result(link, self.render(user_id), deadline=deadline)
        except TimeoutError:
            return self._timeout_message()
        return result.model_copy(update={"title": T.text("INLINE_SEND_VIDEO")}) if result else unavailable

    async def _prepared_result(
        self, link: VideoLink, render: RenderOptions, *, deadline: float | None = None
    ) -> InlineQueryResultCachedVideo | None:
        key = render.cache_key(link.cache_key)
        result = self.result(link, render)
        while result is None and self.task is not None and not self.task.done():
            active_key = self.last_attempt[0]
            prepared = await asyncio.shield(self.task)
            result = self.result(link, render)
            if active_key == key:
                return prepared or result
        if result is None and self.prepare(link, render, deadline=deadline):
            prepared = await asyncio.shield(self.task)
            return prepared or self.result(link, render)
        return result

    async def _answer_guest(
        self, query_id: str, result: InlineQueryResultCachedVideo | str, *, deadline: float | None = None
    ) -> None:
        if not self.database.claim_guest_reply(query_id):
            return
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            result = self._timeout_message()
        if isinstance(result, str):
            result = InlineQueryResultArticle(
                id="guest-video-status",
                title=result,
                input_message_content=InputTextMessageContent(message_text=result),
            )
            deadline = None
        try:
            async with asyncio.timeout_at(deadline):
                await self.bot.answer_guest_query(guest_query_id=query_id, result=result, request_timeout=8)
        except (TelegramAPIError, TimeoutError) as error:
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

    def prepare(self, link: VideoLink, render: RenderOptions, *, deadline: float | None = None) -> bool:
        if not self.settings.inline_cache_chat_id:
            return False
        key = render.cache_key(link.cache_key)
        if self.task and not self.task.done():
            return self.last_attempt[0] == key
        if (
            self.task
            and not self.task.cancelled()
            and self.last_attempt[0] == key
            and time.monotonic() - self.last_attempt[1] < 60
            and self.task.result() is None
        ):
            return False
        self.last_attempt = (key, time.monotonic())
        self.task = asyncio.create_task(self._prepare(link, render, key, deadline=deadline), name="inline-video")
        return True

    async def _prepare(
        self, link: VideoLink, render: RenderOptions, key: str, *, deadline: float | None = None
    ) -> InlineQueryResultCachedVideo | None:
        try:
            if deadline is None:
                deadline = asyncio.get_running_loop().time() + self.settings.request_timeout
            if asyncio.get_running_loop().time() >= deadline:
                return None
            async with asyncio.timeout_at(deadline):
                if cached := self.result(link, render):
                    return cached
                bundle = await self.pipeline.fetch(link.url, render=render)
                assets = bundle.items("video")
                if len(assets) != 1 or assets[0].kind != "video":
                    return None
                asset = assets[0]
                if not asset.path(bundle.directory).is_file():
                    bundle = await self.pipeline.fetch(link.url, render=render, force=True)
                    assets = bundle.items("video")
                    if len(assets) != 1 or assets[0].kind != "video":
                        return None
                    asset = assets[0]
                with self.pipeline.using(bundle):
                    path = asset.path(bundle.directory)
                    if path.stat().st_size > self.settings.max_upload_bytes:
                        return None
                    message = await self.bot.send_video(
                        chat_id=self.settings.inline_cache_chat_id,
                        video=FSInputFile(path),
                        supports_streaming=True,
                    )
                    try:
                        if not message.video:
                            return None
                        file_id = message.video.file_id
                        if not bundle.motion_pending:
                            self.database.save_file_id(self.bot.id, key, asset.filename, "video", file_id)
                            self.database.remember_delivery(key, bundle)
                        return InlineQueryResultCachedVideo(
                            id=key, video_file_id=file_id, title=T.text("INLINE_SEND_VIDEO")
                        )
                    finally:
                        with suppress(TelegramAPIError):
                            await self.bot.delete_message(
                                chat_id=self.settings.inline_cache_chat_id, message_id=message.message_id
                            )
        except Exception as error:
            logger.warning("inline_prepare_failed type=%s", type(error).__name__)
            return None

    async def close(self) -> None:
        replies = (*self.guest_tasks.values(), *self.inline_tasks.values())
        for task in replies:
            task.cancel()
        await asyncio.gather(*replies, return_exceptions=True)
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
