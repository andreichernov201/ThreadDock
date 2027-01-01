"""Inline media and guest video backed by the existing downloader caches."""

import asyncio
import logging
import secrets
import time
from contextlib import suppress
from dataclasses import dataclass, replace

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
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
from core.errors import MediaError, QueueFull, media_failure_text
from core.models import Asset, CacheScope, DeliveryMode, RenderOptions
from core.scheduling import INTERACTIVE_TIMEOUT
from services.apify_fallback import accepts_fallback
from services.delivery import send_group, send_single, sent_file_id
from services.inline_media import InlineResult, edit_media, inline_result
from services.links import LinkError, VideoLink, extract_urls, normalize_url
from services.media_ipc import media_budget
from services.reply_queue import ReplyQueue
from storage.replies import MAX_TICKETS, TICKET_TTL, ReplyOutcome, ReplyRequest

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


# Continue to accept choices already issued by previous bot versions.
INLINE_MODES: tuple[DeliveryMode, ...] = ("video", "album", "photos", "audio")


def pending_result_id(link: VideoLink, mode: DeliveryMode = "video") -> str:
    prefix = "pending_" if mode == "video" else f"pending_{mode}_"
    return prefix + link.cache_key[: 64 - len(prefix)]


@dataclass(frozen=True)
class InlineContext:
    scope: CacheScope
    render: RenderOptions
    preferred: DeliveryMode = "video"

    def render_for(self, mode: DeliveryMode) -> RenderOptions:
        return replace(self.render, slideshow=False) if mode in {"photos", "album"} else self.render

    def cache_key(self, base: str, mode: DeliveryMode = "video", *, platform: str = "") -> str:
        return self.scope.key(self.render_for(mode).cache_key(base, platform=platform))


def _send_failure(error: TelegramAPIError | TimeoutError) -> ReplyOutcome:
    return (
        "failed" if isinstance(error, (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter)) else "uncertain"
    )


@dataclass(frozen=True)
class PrepareFailure:
    code: str
    retryable: bool = False


PreparedResult = InlineResult | PrepareFailure | None


class InlineVideos:
    def __init__(self, settings, database, bot, pipeline):
        self.settings, self.database, self.bot, self.pipeline = settings, database, bot, pipeline
        self.pending: dict[str, tuple[int, str, DeliveryMode, float]] = {}
        self.task: asyncio.Task[PreparedResult] | None = None
        self.last_attempt: tuple[tuple[str, DeliveryMode, bool] | None, float] = (None, 0)
        self.guest_tasks: dict[str, asyncio.Task] = {}
        self.inline_tasks: dict[str, asyncio.Task] = {}
        self.replies = ReplyQueue()
        self._started = False
        self._closing = False

    @property
    def _reply_timeout(self) -> float:
        # Inline edits and guest answers must not hold up the user's next reply.
        return min(INTERACTIVE_TIMEOUT, self.settings.request_timeout)

    def context(self, user_id: int) -> InlineContext:
        prefs = self.database.preferences("user", user_id)
        return InlineContext(
            CacheScope.user(user_id),
            RenderOptions(prefs["photo_seconds"], prefs["live_limit"]),
            "album" if prefs.get("mode") == "photos" else "video",
        )

    @staticmethod
    def _supported(assets: tuple[Asset, ...], video_only: bool) -> bool:
        return bool(assets) and (not video_only or (len(assets) == 1 and assets[0].kind == "video"))

    def result(
        self, link: VideoLink, context: InlineContext, mode: DeliveryMode = "video", *, video_only: bool = False
    ) -> InlineResult | None:
        keys = [context.cache_key(link.cache_key, mode, platform=link.platform)]
        if mode in {"album", "photos"}:
            keys.append(context.cache_key(link.cache_key, "video", platform=link.platform))
        for key in dict.fromkeys(keys):
            bundle = self.database.get_delivery_cache(self.bot.id, key, mode)
            if not bundle:
                continue
            assets = bundle.items(mode)
            if not self._supported(assets, video_only):
                continue
            files = [
                (
                    asset,
                    self.database.file_id(
                        self.bot.id, key, asset.filename, asset.kind, generation=bundle.directory.name
                    ),
                )
                for asset in assets
            ]
            if all(file_id for _, file_id in files):
                return inline_result(key, bundle, mode, files)
        return None

    def start(self) -> None:
        """Restore pending preparation once, after the application binds this volume to its bot."""
        if self._started or self._closing:
            return
        self._started = True
        for job_id, request, keyboard_attempted in self.database.recover_replies():
            if request.kind == "inline" and not self.settings.inline_cache_chat_id:
                self.database.finish_reply(job_id, "failed")
                continue
            self._schedule(job_id, request, keyboard_attempted)

    async def submit_guest(self, query_id: str, user_id: int, link: VideoLink | None, *, language: str = "ru") -> None:
        await self._submit(
            ReplyRequest(
                "guest",
                query_id,
                user_id,
                link.url if link else None,
                "video",
                language,
                time.time() + self._reply_timeout,
            )
        )

    async def submit_inline(
        self, message_id: str, user_id: int, link: VideoLink, mode: DeliveryMode = "video", *, language: str = "ru"
    ) -> None:
        await self._submit(
            ReplyRequest(
                "inline",
                message_id,
                user_id,
                link.url,
                mode,
                language,
                time.time() + self._reply_timeout,
            )
        )

    async def _submit(self, request: ReplyRequest) -> None:
        if self._closing:
            return
        self.start()
        try:
            job_id = self.database.enqueue_reply(
                request, self.settings.queue_capacity, self.settings.queue_user_capacity
            )
        except QueueFull:
            if request.kind == "guest":
                await self._answer_guest(request.target, T.text("CORE_ERRORS_QUEUE_FULL", request.language))
            else:
                await self._edit_inline(request.target, T.text("CORE_ERRORS_QUEUE_FULL", request.language))
            return
        if job_id is not None:
            self._schedule(job_id, request, False)

    def _schedule(self, job_id: int, request: ReplyRequest, keyboard_attempted: bool) -> None:
        turn = self.replies.reserve(request.requester_id)
        remaining = min(self._reply_timeout, request.expires_at - time.time())
        deadline = asyncio.get_running_loop().time() + max(0, remaining)
        tasks = self.guest_tasks if request.kind == "guest" else self.inline_tasks
        with T.use_language(request.language):
            task = asyncio.create_task(
                self._run_reply(job_id, request, deadline, turn, keyboard_attempted), name=f"{request.kind}-reply"
            )
        self.replies.track(tasks, request.target, turn, task)

    async def _run_reply(
        self, job_id: int, request: ReplyRequest, deadline: float, turn: asyncio.Future[None], keyboard_attempted: bool
    ) -> None:
        try:
            await turn
            guest = request.kind == "guest"
            link = video_link(request.url) if request.url else None
            if link is None and (request.url or not guest):
                self.database.finish_reply(job_id, "failed")
                return
            if not guest and not keyboard_attempted:
                self.database.mark_reply_keyboard(job_id)
                await self._remove_inline_keyboard(request.target)
            if link is None:
                result = T.text("GUEST_VIDEO_LINK_REQUIRED")
            else:
                result = await self._reply_result(
                    link,
                    request.requester_id,
                    deadline,
                    request.mode,
                    video_only=guest,
                    reply_id=job_id,
                )
            self.database.mark_reply_io(job_id, "sending")
            if guest:
                outcome = await self._answer_guest(request.target, result, deadline=deadline)
            else:
                outcome = await self._edit_inline(
                    request.target, result, deadline=deadline, regular=(request.requester_id, link.url, request.mode)
                )
        except asyncio.CancelledError:
            self.database.interrupt_reply(job_id)
            raise
        except Exception as error:
            logger.warning("reply_failed kind=%s type=%s", request.kind, type(error).__name__)
            self.database.interrupt_reply(job_id, fail_pending=True)
            return
        self.database.finish_reply(job_id, outcome)

    async def _remove_inline_keyboard(self, message_id: str) -> None:
        # Telegram supplies the editable message ID only if the result has a keyboard.
        try:
            await self.bot.edit_message_reply_markup(inline_message_id=message_id, request_timeout=3)
        except TelegramAPIError as error:
            logger.warning("inline_keyboard_remove_failed type=%s", type(error).__name__)

    def _timeout_message(self) -> str:
        return T.text("DOWNLOAD_TIME_LIMIT").format(seconds=int(self._reply_timeout))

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
    ) -> ReplyOutcome:
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            result = self._timeout_message()
        try:
            if isinstance(result, str):
                await self._edit_status(message_id, result, regular)
                return "done"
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
                return "done"
        except (TelegramAPIError, TimeoutError) as error:
            logger.warning("inline_edit_failed type=%s", type(error).__name__)
            return _send_failure(error)
        else:
            logger.info("inline_media_delivered type=%s", result.type)
            return "done"

    async def _reply_result(
        self,
        link: VideoLink,
        user_id: int,
        deadline: float,
        mode: DeliveryMode = "video",
        *,
        video_only=False,
        reply_id: int | None = None,
    ) -> InlineResult | str:
        try:
            async with asyncio.timeout_at(deadline):
                result = await self._prepared_result(
                    link, self.context(user_id), mode, video_only=video_only, deadline=deadline, reply_id=reply_id
                )
        except TimeoutError:
            return self._timeout_message()
        if isinstance(result, PrepareFailure):
            if video_only:
                return T.text("GUEST_VIDEO_UNAVAILABLE")
            return media_failure_text(result.code, result.retryable, request_timeout=self._reply_timeout)
        return result or T.text("GUEST_VIDEO_UNAVAILABLE" if video_only else "INLINE_REGULAR_REQUIRED")

    async def _prepared_result(
        self,
        link: VideoLink,
        context: InlineContext,
        mode: DeliveryMode = "video",
        *,
        video_only: bool = False,
        deadline: float | None = None,
        reply_id: int | None = None,
    ) -> PreparedResult:
        key = (context.cache_key(link.cache_key, mode, platform=link.platform), mode, video_only)
        result = self.result(link, context, mode, video_only=video_only)
        while result is None and self.task is not None and not self.task.done():
            active_key = self.last_attempt[0]
            prepared = await asyncio.shield(self.task)
            result = self.result(link, context, mode, video_only=video_only)
            if active_key == key:
                return (result or prepared) if isinstance(prepared, PrepareFailure) else (prepared or result)
        if result is None and self._failed_recently(key):
            return self.task.result()
        if result is None and self.prepare(
            link, context, mode, video_only=video_only, deadline=deadline, reply_id=reply_id
        ):
            prepared = await self.task if reply_id is not None else await asyncio.shield(self.task)
            if prepared is not None and not isinstance(prepared, PrepareFailure):
                return prepared
            return self.result(link, context, mode, video_only=video_only) or prepared
        return result

    async def _answer_guest(
        self, query_id: str, result: InlineQueryResultCachedVideo | str, *, deadline: float | None = None
    ) -> ReplyOutcome:
        if not self.database.claim_guest_reply(query_id):
            return "uncertain"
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
            return _send_failure(error)
        else:
            logger.info("guest_reply_sent type=%s", result.type)
            return "done"

    def ticket(self, user_id: int, query: str, mode: DeliveryMode = "video") -> str:
        now = time.monotonic()
        self.pending = {key: value for key, value in self.pending.items() if value[3] > now}
        for key, (owner, raw, saved_mode, _) in self.pending.items():
            if (owner, raw, saved_mode) == (user_id, query, mode) and self.lookup_ticket(user_id, key):
                return key
        if len(self.pending) >= MAX_TICKETS:
            self.pending.pop(next(iter(self.pending)))
        token = "iv_" + secrets.token_urlsafe(18)
        self.database.save_ticket(token, user_id, normalize_url(query).url, mode)
        self.pending[token] = (user_id, query, mode, now + TICKET_TTL)
        return token

    def lookup_ticket(self, user_id: int, token: str) -> tuple[str, DeliveryMode] | None:
        ticket = self.database.find_ticket(user_id, token)
        if ticket and token in self.pending:
            return self.pending[token][1], ticket[1]
        return ticket

    def forget_ticket(self, token: str) -> None:
        """Discard the original query once SQLite has committed admission."""
        self.pending.pop(token, None)

    def consume(self, user_id: int, token: str) -> tuple[str, DeliveryMode] | None:
        ticket = self.database.find_ticket(user_id, token, consume=True)
        if ticket and (cached := self.pending.pop(token, None)):
            return cached[1], ticket[1]
        return ticket

    def _failed_recently(self, identity) -> bool:
        return bool(
            self.task
            and self.task.done()
            and not self.task.cancelled()
            and self.last_attempt[0] == identity
            and time.monotonic() - self.last_attempt[1] < 60
            and (self.task.result() is None or isinstance(self.task.result(), PrepareFailure))
        )

    def prepare(
        self,
        link: VideoLink,
        context: InlineContext,
        mode: DeliveryMode = "video",
        *,
        video_only: bool = False,
        deadline: float | None = None,
        reply_id: int | None = None,
    ) -> bool:
        if not self.settings.inline_cache_chat_id:
            return False
        key = context.cache_key(link.cache_key, mode, platform=link.platform)
        identity = (key, mode, video_only)
        if self.task and not self.task.done():
            return self.last_attempt[0] == identity
        if self._failed_recently(identity):
            return False
        self.last_attempt = (identity, time.monotonic())
        self.task = asyncio.create_task(
            self._prepare(link, context, key, mode, video_only=video_only, deadline=deadline, reply_id=reply_id),
            name="inline-media",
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
        reply_id: int | None = None,
    ) -> PreparedResult:
        try:
            if deadline is None:
                deadline = asyncio.get_running_loop().time() + self._reply_timeout
            if asyncio.get_running_loop().time() >= deadline:
                return None
            async with media_budget(deadline - asyncio.get_running_loop().time()):
                if cached := self.result(link, context, mode, video_only=video_only):
                    return cached
                bundle = await self.pipeline.fetch(
                    link.url,
                    scope=context.scope,
                    render=context.render_for(mode),
                    audio=mode == "audio",
                    **(
                        {"allow_video_fallback": True}
                        if getattr(self.settings, "apify_enabled", False)
                        and mode != "audio"
                        and accepts_fallback(link.url)
                        else {}
                    ),
                    **(
                        {"requester": context.scope.subject}
                        if getattr(self.settings, "apify_enabled", False) and link.platform == "Instagram"
                        else {}
                    ),
                )
                assets = bundle.items(mode)
                if not self._supported(assets, video_only):
                    return None
                files = self._file_ids(key, bundle, assets)
                if any(not file_id and not asset.path(bundle.directory).is_file() for asset, file_id in files):
                    bundle = await self.pipeline.fetch(
                        link.url,
                        scope=context.scope,
                        render=context.render_for(mode),
                        audio=mode == "audio",
                        force=True,
                    )
                    assets = bundle.items(mode)
                    if not self._supported(assets, video_only):
                        return None
                    files = self._file_ids(key, bundle, assets)
                with self.pipeline.using(bundle):
                    missing = [(asset, asset.path(bundle.directory)) for asset, file_id in files if not file_id]
                    if any(not path.is_file() for _, path in missing):
                        return PrepareFailure("cache_miss", retryable=True)
                    if any(path.stat().st_size > self.settings.max_upload_bytes for _, path in missing):
                        return PrepareFailure("file_too_large")
                    uploaded = {}
                    if missing and reply_id is not None:
                        self.database.mark_reply_io(reply_id, "uploading")
                    if all(asset.kind in {"photo", "video"} for asset, _ in missing):
                        for offset in range(0, len(missing), 10):
                            uploaded.update(await self._upload(missing[offset : offset + 10], bundle.title))
                    else:
                        for item in missing:
                            uploaded.update(await self._upload([item], bundle.title))
                    ready = [(asset, file_id or uploaded.get(asset)) for asset, file_id in files]
                    if not all(file_id for _, file_id in ready):
                        return PrepareFailure("internal_error")
                    if not bundle.motion_pending and not (bundle.slideshow_pending and mode == "video"):
                        for asset, file_id in uploaded.items():
                            self.database.save_file_id(
                                self.bot.id, key, asset.filename, asset.kind, file_id, generation=bundle.directory.name
                            )
                        self.database.remember_delivery(key, bundle)
                    return inline_result(key, bundle, mode, ready)
        except MediaError as error:
            logger.warning("inline_prepare_failed code=%s retryable=%s", error.code, error.retryable)
            return PrepareFailure(error.code, error.retryable)
        except TelegramBadRequest as error:
            logger.warning("inline_prepare_failed type=%s", type(error).__name__)
            return None  # The Telegram file upload was rejected; offer regular delivery.
        except Exception as error:
            logger.warning("inline_prepare_failed type=%s", type(error).__name__)
            return PrepareFailure("internal_error")

    def _file_ids(self, key, bundle, assets):
        return [
            (
                asset,
                None
                if bundle.motion_pending
                else self.database.file_id(
                    self.bot.id, key, asset.filename, asset.kind, generation=bundle.directory.name
                ),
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
        self._closing = True
        replies = (*self.guest_tasks.values(), *self.inline_tasks.values())
        for task in replies:
            task.cancel()
        await asyncio.gather(*replies, return_exceptions=True)
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
