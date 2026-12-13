"""Inline media and guest video backed by the existing downloader caches."""

import asyncio
import logging
import secrets
import time
from contextlib import suppress
from dataclasses import dataclass

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultCachedVideo,
    InputRichMessage,
    InputTextMessageContent,
)

from core import texts as T
from core.models import Asset, CacheScope, DeliveryMode, RenderOptions
from services.delivery import send_group, send_single, sent_file_id
from services.inline_media import InlineResult, edit_media, inline_result
from services.links import LinkError, VideoLink, extract_urls, normalize_url
from services.reply_queue import ReplyQueue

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


INLINE_MODES: tuple[DeliveryMode, ...] = ("video", "album", "photos", "audio")


def pending_result_id(link: VideoLink, mode: DeliveryMode = "video") -> str:
    prefix = "pending_" if mode == "video" else f"pending_{mode}_"
    return prefix + link.cache_key[: 64 - len(prefix)]


@dataclass(frozen=True)
class InlineContext:
    scope: CacheScope
    render: RenderOptions

    def cache_key(self, base: str) -> str:
        return self.scope.key(self.render.cache_key(base))


class InlineVideos:
    def __init__(self, settings, database, bot, pipeline):
        self.settings, self.database, self.bot, self.pipeline = settings, database, bot, pipeline
        self.pending: dict[str, tuple[int, str, DeliveryMode, float]] = {}
        self.task: asyncio.Task[InlineResult | None] | None = None
        self.last_attempt: tuple[tuple[str, DeliveryMode, bool] | None, float] = (None, 0)
        self.guest_tasks: dict[str, asyncio.Task] = {}
        self.inline_tasks: dict[str, asyncio.Task] = {}
        self.replies = ReplyQueue(database, settings)

    def context(self, user_id: int) -> InlineContext:
        prefs = self.database.preferences("user", user_id)
        return InlineContext(CacheScope.user(user_id), RenderOptions(prefs["photo_seconds"], prefs["live_limit"]))

    def modes(self, link: VideoLink, context: InlineContext) -> list[DeliveryMode]:
        bundle = self.database.get_cache(context.cache_key(link.cache_key))
        if bundle is None:
            return list(INLINE_MODES)
        modes: list[DeliveryMode] = ["video"]
        seen = {bundle.items("video")}
        for mode in ("album", "photos"):
            items = bundle.items(mode)
            if items and items not in seen:
                modes.append(mode)
                seen.add(items)
        if bundle.audio or bundle.audio_source:
            modes.append("audio")
        return modes

    @staticmethod
    def _supported(assets: tuple[Asset, ...], video_only: bool) -> bool:
        return bool(assets) and (not video_only or (len(assets) == 1 and assets[0].kind == "video"))

    def result(
        self, link: VideoLink, context: InlineContext, mode: DeliveryMode = "video", *, video_only: bool = False
    ) -> InlineResult | None:
        key = context.cache_key(link.cache_key)
        bundle = self.database.get_delivery_cache(self.bot.id, key, mode)
        if not bundle:
            return None
        assets = bundle.items(mode)
        if not self._supported(assets, video_only):
            return None
        files = []
        for asset in assets:
            file_id = self.database.file_id(self.bot.id, key, asset.filename, asset.kind)
            if not file_id:
                return None
            files.append((asset, file_id))
        return inline_result(key, bundle, mode, files)

    async def submit_guest(self, query_id: str, user_id: int, link: VideoLink | None) -> None:
        if query_id in self.guest_tasks:
            return
        if (turn := self.replies.reserve(user_id)) is None:
            await self._answer_guest(query_id, T.text("CORE_ERRORS_QUEUE_FULL"))
            return
        deadline = asyncio.get_running_loop().time() + self.settings.request_timeout
        task = asyncio.create_task(self._guest_video(query_id, user_id, link, deadline, turn), name="guest-video")
        self.replies.track(self.guest_tasks, query_id, turn, task)

    async def _guest_video(
        self, query_id: str, user_id: int, link: VideoLink | None, deadline: float, turn: asyncio.Future[None]
    ) -> None:
        try:
            await turn
            if link is None:
                await self._answer_guest(query_id, T.text("GUEST_VIDEO_LINK_REQUIRED"))
                return
            result = await self._reply_result(link, user_id, deadline, video_only=True)
            await self._answer_guest(query_id, result, deadline=deadline)
        except Exception as error:
            logger.warning("guest_video_failed type=%s", type(error).__name__)

    async def submit_inline(self, message_id: str, user_id: int, link: VideoLink, mode: DeliveryMode = "video") -> None:
        if message_id in self.inline_tasks:
            return
        if (turn := self.replies.reserve(user_id)) is None:
            await self._edit_inline(message_id, T.text("CORE_ERRORS_QUEUE_FULL"))
            return
        deadline = asyncio.get_running_loop().time() + self.settings.request_timeout
        task = asyncio.create_task(
            self._finish_inline(message_id, user_id, link, mode, deadline, turn), name="selected-inline-media"
        )
        self.replies.track(self.inline_tasks, message_id, turn, task)

    async def _finish_inline(
        self,
        message_id: str,
        user_id: int,
        link: VideoLink,
        mode: DeliveryMode,
        deadline: float,
        turn: asyncio.Future[None],
    ) -> None:
        try:
            await self._remove_inline_keyboard(message_id)
            await turn
            result = await self._reply_result(link, user_id, deadline, mode)
            await self._edit_inline(message_id, result, deadline=deadline, regular=(user_id, link.url, mode))
        except Exception as error:
            logger.warning("inline_delivery_failed type=%s", type(error).__name__)

    async def _remove_inline_keyboard(self, message_id: str) -> None:
        # Telegram supplies the editable message ID only if the result has a keyboard.
        try:
            await self.bot.edit_message_reply_markup(inline_message_id=message_id, request_timeout=3)
        except TelegramAPIError as error:
            logger.warning("inline_keyboard_remove_failed type=%s", type(error).__name__)

    def _timeout_message(self) -> str:
        return T.text("DOWNLOAD_TIME_LIMIT").format(seconds=int(self.settings.request_timeout))

    async def _edit_status(self, message_id: str, text: str, regular: tuple[int, str, DeliveryMode] | None) -> None:
        markup = None
        if regular is not None:
            try:
                username = (await self.bot.me()).username
            except TelegramAPIError:
                username = None
            if username:
                token = self.ticket(*regular)
                markup = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=T.text("INLINE_OPEN_BOT"), url=f"https://t.me/{username}?start={token}"
                            )
                        ]
                    ]
                )
        await self.bot.edit_message_text(
            inline_message_id=message_id, text=text, reply_markup=markup, request_timeout=8
        )

    async def _edit_inline(
        self,
        message_id: str,
        result: InlineResult | str,
        *,
        deadline: float | None = None,
        regular: tuple[int, str, DeliveryMode] | None = None,
    ) -> None:
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            result = self._timeout_message()
        try:
            if isinstance(result, str):
                await self._edit_status(message_id, result, regular)
                return
            media = edit_media(result)
            try:
                async with asyncio.timeout_at(deadline):
                    if isinstance(media, InputRichMessage):
                        await self.bot.edit_message_text(
                            inline_message_id=message_id, rich_message=media, request_timeout=8
                        )
                    else:
                        await self.bot.edit_message_media(inline_message_id=message_id, media=media, request_timeout=8)
            except TelegramBadRequest:
                if regular is None:
                    raise
                await self._edit_status(message_id, T.text("INLINE_REGULAR_REQUIRED"), regular)
                return
        except (TelegramAPIError, TimeoutError) as error:
            logger.warning("inline_edit_failed type=%s", type(error).__name__)
        else:
            logger.info("inline_media_delivered type=%s", result.type)

    async def _reply_result(
        self, link: VideoLink, user_id: int, deadline: float, mode: DeliveryMode = "video", *, video_only=False
    ) -> InlineResult | str:
        try:
            async with asyncio.timeout_at(deadline):
                result = await self._prepared_result(
                    link, self.context(user_id), mode, video_only=video_only, deadline=deadline
                )
        except TimeoutError:
            return self._timeout_message()
        return result or T.text("GUEST_VIDEO_UNAVAILABLE" if video_only else "INLINE_REGULAR_REQUIRED")

    async def _prepared_result(
        self,
        link: VideoLink,
        context: InlineContext,
        mode: DeliveryMode = "video",
        *,
        video_only: bool = False,
        deadline: float | None = None,
    ) -> InlineResult | None:
        key = (context.cache_key(link.cache_key), mode, video_only)
        result = self.result(link, context, mode, video_only=video_only)
        while result is None and self.task is not None and not self.task.done():
            active_key = self.last_attempt[0]
            prepared = await asyncio.shield(self.task)
            result = self.result(link, context, mode, video_only=video_only)
            if active_key == key:
                return prepared or result
        if result is None and self.prepare(link, context, mode, video_only=video_only, deadline=deadline):
            prepared = await asyncio.shield(self.task)
            return prepared or self.result(link, context, mode, video_only=video_only)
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

    def ticket(self, user_id: int, query: str, mode: DeliveryMode = "video") -> str:
        now = time.monotonic()
        self.pending = {key: value for key, value in self.pending.items() if value[3] > now}
        for key, (owner, raw, saved_mode, _) in self.pending.items():
            if (owner, raw, saved_mode) == (user_id, query, mode):
                return key
        if len(self.pending) >= 512:
            self.pending.pop(next(iter(self.pending)))
        token = "iv_" + secrets.token_urlsafe(18)
        self.pending[token] = (user_id, query, mode, now + 600)
        return token

    def lookup_ticket(self, user_id: int, token: str) -> tuple[str, DeliveryMode] | None:
        value = self.pending.get(token)
        if not value or value[0] != user_id or value[3] <= time.monotonic():
            return None
        return value[1], value[2]

    def consume(self, user_id: int, token: str) -> tuple[str, DeliveryMode] | None:
        ticket = self.lookup_ticket(user_id, token)
        if ticket:
            self.pending.pop(token)
        return ticket

    def prepare(
        self,
        link: VideoLink,
        context: InlineContext,
        mode: DeliveryMode = "video",
        *,
        video_only: bool = False,
        deadline: float | None = None,
    ) -> bool:
        if not self.settings.inline_cache_chat_id:
            return False
        key = context.cache_key(link.cache_key)
        identity = (key, mode, video_only)
        if self.task and not self.task.done():
            return self.last_attempt[0] == identity
        if (
            self.task
            and not self.task.cancelled()
            and self.last_attempt[0] == identity
            and time.monotonic() - self.last_attempt[1] < 60
            and self.task.result() is None
        ):
            return False
        self.last_attempt = (identity, time.monotonic())
        self.task = asyncio.create_task(
            self._prepare(link, context, key, mode, video_only=video_only, deadline=deadline), name="inline-media"
        )
        return True

    async def _prepare(
        self,
        link: VideoLink,
        context: InlineContext,
        key: str,
        mode: DeliveryMode,
        *,
        video_only: bool = False,
        deadline: float | None = None,
    ) -> InlineResult | None:
        try:
            if deadline is None:
                deadline = asyncio.get_running_loop().time() + self.settings.request_timeout
            if asyncio.get_running_loop().time() >= deadline:
                return None
            async with asyncio.timeout_at(deadline):
                if cached := self.result(link, context, mode, video_only=video_only):
                    return cached
                bundle = await self.pipeline.fetch(
                    link.url, scope=context.scope, render=context.render, audio=mode == "audio"
                )
                assets = bundle.items(mode)
                if not self._supported(assets, video_only):
                    return None
                files = self._file_ids(key, bundle, assets)
                if any(not file_id and not asset.path(bundle.directory).is_file() for asset, file_id in files):
                    bundle = await self.pipeline.fetch(
                        link.url, scope=context.scope, render=context.render, audio=mode == "audio", force=True
                    )
                    assets = bundle.items(mode)
                    if not self._supported(assets, video_only):
                        return None
                    files = self._file_ids(key, bundle, assets)
                with self.pipeline.using(bundle):
                    missing = [(asset, asset.path(bundle.directory)) for asset, file_id in files if not file_id]
                    if any(
                        not path.is_file() or path.stat().st_size > self.settings.max_upload_bytes
                        for _, path in missing
                    ):
                        return None
                    uploaded = {}
                    if all(asset.kind in {"photo", "video"} for asset, _ in missing):
                        for offset in range(0, len(missing), 10):
                            uploaded.update(await self._upload(missing[offset : offset + 10], bundle.title))
                    else:
                        for item in missing:
                            uploaded.update(await self._upload([item], bundle.title))
                    ready = [(asset, file_id or uploaded.get(asset)) for asset, file_id in files]
                    if not all(file_id for _, file_id in ready):
                        return None
                    if not bundle.motion_pending:
                        for asset, file_id in uploaded.items():
                            self.database.save_file_id(self.bot.id, key, asset.filename, asset.kind, file_id)
                        self.database.remember_delivery(key, bundle)
                    return inline_result(key, bundle, mode, ready)
        except Exception as error:
            logger.warning("inline_prepare_failed type=%s", type(error).__name__)
            return None

    def _file_ids(self, key, bundle, assets):
        return [
            (
                asset,
                None if bundle.motion_pending else self.database.file_id(self.bot.id, key, asset.filename, asset.kind),
            )
            for asset in assets
        ]

    async def _upload(self, missing, title: str) -> dict[Asset, str]:
        options = {"chat_id": self.settings.inline_cache_chat_id, "disable_notification": True}
        assets, paths = zip(*missing, strict=True)
        inputs = [FSInputFile(path) for path in paths]
        if len(assets) == 1:
            messages = [await send_single(self.bot, assets[0], inputs[0], options, title=title)]
        else:
            messages = await send_group(self.bot, assets, inputs, options)
        try:
            return {
                asset: file_id
                for asset, message in zip(assets, messages, strict=True)
                if (file_id := sent_file_id(message, asset))
            }
        finally:
            with suppress(TelegramAPIError):
                if len(messages) == 1:
                    await self.bot.delete_message(chat_id=options["chat_id"], message_id=messages[0].message_id)
                else:
                    await self.bot.delete_messages(
                        chat_id=options["chat_id"], message_ids=[message.message_id for message in messages]
                    )

    async def close(self) -> None:
        replies = (*self.guest_tasks.values(), *self.inline_tasks.values())
        for task in replies:
            task.cancel()
        await asyncio.gather(*replies, return_exceptions=True)
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
