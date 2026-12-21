"""Ephemeral Telegram status, separate from media delivery and its receipts."""

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from aiogram import Bot
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from core.models import Asset, DeliveryMode, Destination

logger = logging.getLogger(__name__)
# Telegram retains an action for at most five seconds.
REFRESH_SECONDS = 4.0
REQUEST_TIMEOUT = 2


def prepare_action(mode: DeliveryMode) -> ChatAction:
    if mode == "audio":
        return ChatAction.UPLOAD_DOCUMENT
    if mode in {"photos", "album"}:
        return ChatAction.UPLOAD_PHOTO
    return ChatAction.UPLOAD_VIDEO


def upload_action(items: tuple[Asset, ...]) -> ChatAction:
    if any(item.kind in {"video", "live_photo"} for item in items):
        return ChatAction.UPLOAD_VIDEO
    if all(item.kind == "photo" for item in items):
        return ChatAction.UPLOAD_PHOTO
    # Bot API has no general music-upload action; upload_voice means a voice note.
    return ChatAction.UPLOAD_DOCUMENT


@dataclass
class _Route:
    requests: dict[object, tuple[bool, ChatAction]] = field(default_factory=dict)
    task: asyncio.Task | None = None


class ChatActivity:
    def __init__(self, bot: Bot, permitted: Callable[[Destination], bool]):
        self.bot = bot
        self.permitted = permitted
        self._routes: dict[tuple[int, int | None, str], _Route] = {}
        self._tasks: set[asyncio.Task] = set()
        self._retry_at = 0.0

    @contextmanager
    def hold(
        self, destination: Destination, action: ChatAction, *, uploading: bool = False, enabled: bool = True
    ) -> Iterator[None]:
        send = getattr(self.bot, "send_chat_action", None)
        if not enabled or not callable(send):
            yield
            return
        key = (destination.chat_id, destination.thread_id, destination.business_id)
        scope = self._routes.setdefault(key, _Route())
        lease = object()
        scope.requests[lease] = (uploading, action)
        if scope.task is None:
            scope.task = asyncio.create_task(self._refresh(destination, scope, send))
            self._tasks.add(scope.task)
            scope.task.add_done_callback(self._tasks.discard)
        try:
            yield
        finally:
            del scope.requests[lease]
            if not scope.requests:
                del self._routes[key]
                # Cancel an in-flight action without waiting in the media send path.
                scope.task.cancel()

    async def _refresh(self, destination: Destination, scope: _Route, send) -> None:
        clock = asyncio.get_running_loop().time
        while scope.requests:
            if (wait := self._retry_at - clock()) > 0:
                await asyncio.sleep(wait)
                continue
            next_tick = clock() + REFRESH_SECONDS
            try:
                if not self.permitted(destination):
                    return
                _, action = max(scope.requests.values(), key=lambda request: request[0])
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    await send(
                        chat_id=destination.chat_id,
                        message_thread_id=destination.thread_id,
                        business_connection_id=destination.business_id or None,
                        action=action,
                        request_timeout=REQUEST_TIMEOUT,
                    )
            except TelegramRetryAfter as error:
                # A non-essential API call must not compete with media sends under flood control.
                self._retry_at = max(self._retry_at, clock() + max(REFRESH_SECONDS, error.retry_after))
            except (TelegramBadRequest, TelegramForbiddenError):
                return
            except Exception as error:
                # Status failures cannot change the delivery checkpoint or cancel the job.
                logger.debug("chat_activity_unavailable type=%s", type(error).__name__)
            await asyncio.sleep(max(0, next_tick - clock()))
