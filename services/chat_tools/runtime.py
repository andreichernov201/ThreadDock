"""Owner-authorized Telegram Business commands, isolated from archive capture."""

import asyncio
import logging
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import Message

from core import texts as T
from services.access import confirmed_business_peer
from services.chat_tools import commands
from services.chat_tools.jobs import ToolJobs
from services.chat_tools.models import ChatScope, ChatToolError, ChatToolRequest
from services.chat_tools.state import ChatToolState, Conversation, Modes
from services.chat_tools.transport import COPY_TYPES, ToolTransport, ordinary, source_message

if TYPE_CHECKING:
    from services.application import Application

logger = logging.getLogger(__name__)

_ACTIONS_WITHOUT_ARGUMENTS = frozenset({"status", "stop", "undo", "unmute"})
_CONTROL = frozenset({"echo", "mute", "unmute", "stop"})
TEST_SPACING_SECONDS = 1.25
TEST_CHAT_COOLDOWN_SECONDS = 60
TEST_PROCESS_COOLDOWN_SECONDS = 10
HELP_EXAMPLES = {
    "ascii": "{prefix}ascii --style dots Hello",
    "echo": "{prefix}echo on",
    "mute": "{prefix}mute 30m",
    "random": "{prefix}random 1 100",
    "spam": "{prefix}spam 3 Test",
    "trim": "{prefix}trim 0:05 0:15",
    "frame": "{prefix}frame 0:05",
    "round": "{prefix}round 0:05 0:55",
    "gif": "{prefix}gif 0:05 0:15",
    "speed": "{prefix}speed 1.5",
    "volume": "{prefix}volume 150%",
    "ocr": "{prefix}ocr ru",
    "tts": "{prefix}tts ru: Привет",
    "sound": "{prefix}sound Название",
    "compress": "{prefix}compress 25mb",
    "convert": "{prefix}convert png",
}


class ChatTools:
    def __init__(
        self,
        app: "Application",
        *,
        adapters: tuple | None = None,
        wall: Callable[[], float] = time.time,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.app, self.wall, self.clock = app, wall, clock
        self.settings = app.settings
        self.prefix = self.settings.chat_tools_prefix
        self.state = ChatToolState(int(wall()))
        self.jobs = ToolJobs(self.settings.queue_capacity, self.settings.queue_user_capacity)
        self.transport = ToolTransport(app)
        self.extras = None
        if adapters is None:
            from services.chat_tools.extras import ExtraCommands
            from services.chat_tools.media import MediaCommands

            self.extras = ExtraCommands(app)
            adapters = (MediaCommands(app), self.extras)
        self._adapters = {}
        for adapter in adapters:
            for name in adapter.names:
                if name in commands.NAMES or name in self._adapters or not commands.NAME.fullmatch(name):
                    raise ValueError("Invalid or duplicate chat tool name")
                self._adapters[name] = adapter
        self.names = commands.NAMES | self._adapters.keys()
        self._telegram_after = 0.0
        self._test_series_after = 0.0

    def _localized(self, key: str, **values) -> str:
        return T.text(key).format(prefix=self.prefix, **values)

    @staticmethod
    def _sender(message: Message):
        sender = message.from_user
        if (
            not sender
            or sender.is_bot
            or message.sender_business_bot
            or message.sender_chat
            or message.is_automatic_forward
            or getattr(message, "is_from_offline", False)
            or message.via_bot
            or message.chat.type != "private"
            or message.message_thread_id is not None
            or message.edit_date is not None
        ):
            return None
        return sender

    def _scope(self, message: Message, sender_id: int) -> ChatScope | None:
        connection_id = message.business_connection_id
        if not connection_id:
            return ChatScope(sender_id, message.chat.id) if sender_id == message.chat.id else None
        if not self.settings.business_enabled or (
            self.settings.business_chats and message.chat.id not in self.settings.business_chats
        ):
            return None
        info = self.app.database.connection_info(connection_id)
        if not info or not info["enabled"]:
            return None
        return ChatScope(info["owner_id"], message.chat.id, connection_id)

    def _test_chat(self, scope: ChatScope) -> bool:
        return (
            not scope.connection_id
            and scope.chat_id == scope.owner_id
            and scope.owner_id in self.app.settings.chat_tools_test_owner_ids
        )

    def _refresh_incoming(self, scope: ChatScope, message: Message, source: Message | None) -> None:
        # A reply can prove a recent incoming message even if this process
        # didn't receive the original. Never extend the window with an owner
        # command, forwarded copy, external reply, or another participant.
        if (
            scope.connection_id
            and source is not None
            and source is message.reply_to_message
            and confirmed_business_peer(source, scope.owner_id, scope.chat_id, scope.connection_id)
            and 0 <= self.wall() - source.date.timestamp() < 86400
        ):
            self.app.database.touch_business_chat(scope.connection_id, scope.chat_id, source.date.timestamp())

    def connection_changed(self, identifier: str) -> None:
        for scope in tuple(self.state.conversations):
            if scope.connection_id == identifier:
                self.state.conversations.pop(scope)
                self.jobs.stop(scope)

    async def close(self) -> None:
        self.state.conversations.clear()
        await self.jobs.close()

    def handle(self, message: Message) -> bool:
        """Return whether this update should skip the ordinary downloader."""
        if not self.app.accepting or not self.settings.chat_tools_enabled:
            return False
        command = commands.parse(message.text or message.caption or "", self.prefix)
        test_command = bool(command and command.name in {"echo", "spam"})
        sender = self._sender(message)
        if sender is None:
            return test_command
        scope = self._scope(message, sender.id)
        if scope is None or not self.transport.authorized(scope):
            return test_command
        if test_command and not self._test_chat(scope):
            # Do not let a test command create even an error message or a
            # generic link download in a conversation with another person.
            return True
        now = self.clock()
        state = self.state.find(scope)
        recognized = bool(command and command.name in self.names)
        if recognized and (sender.id != scope.owner_id or message.forward_origin or not ordinary(message)):
            return True

        echo = bool(
            not recognized
            and state
            and state.modes.echo
            and not state.timed_mute(now)
            and self._test_chat(scope)
            and message.content_type in COPY_TYPES
            and ordinary(message)
            and not message.forward_origin
            and not (message.text or message.caption or "").startswith(("/", self.prefix))
        )
        if not recognized and not echo:
            # Muting suppresses only automatic replies in this chat, never
            # archive capture or explicit Chat Tools requests.
            return bool(state and state.timed_mute(now))
        if not self.state.claim(scope, message.message_id, message.date.timestamp(), self.wall(), now):
            return True
        state = self.state.open(scope, now)
        if state is None:
            return True
        source, restricted = source_message(message)
        if recognized:
            self._refresh_incoming(scope, message, source)
        name = command.name if recognized else "echo"
        args = command.arguments if recognized else ""
        destination = self.transport.destination(message, scope)
        reply = None
        control_error = None
        # Apply authorized controls before the next update enters the router.
        # Only the acknowledgement is asynchronous.
        if not echo and name in _CONTROL and (destination is not None or name == "stop"):
            try:
                reply = self._control(scope, state, name, args, now)
            except ChatToolError as error:
                control_error = error
        if destination is None:
            return True
        generation = state.generation
        echo_generation = state.echo_generation

        def can_send() -> bool:
            return (
                self.clock() >= self._telegram_after
                and self.state.find(scope) is state
                and state.generation == generation
                and (not echo or state.echo_generation == echo_generation)
                and self.transport.permitted(scope)
            )

        request = ChatToolRequest(name, args, message, source, destination, can_send)
        if echo:
            if now < state.echo_after:
                return True
            state.echo_after = now + TEST_SPACING_SECONDS
        fair = echo or name == "spam" or (name in self._adapters and name != "download")
        deadline = now + (self.settings.request_timeout if fair else min(self.settings.request_timeout, 20))

        async def expired():
            if not echo:
                with T.use_language(destination.language):
                    await self._report(request, "CHAT_TOOLS_TIMEOUT")

        async def run():
            with T.use_language(destination.language):
                if not request.can_send():
                    return
                remaining = deadline - self.clock()
                if remaining <= 0:
                    await expired()
                    return
                try:
                    async with asyncio.timeout(remaining):
                        if control_error is not None:
                            raise control_error
                        if reply is not None:
                            await self._report(request, reply[0], **reply[1])
                        else:
                            await self._execute(scope, state, request, echo=echo, restricted=restricted)
                except ChatToolError as error:
                    await self._report(request, error.key, **error.params)
                except TelegramRetryAfter as error:
                    self._telegram_after = max(self._telegram_after, self.clock() + error.retry_after)
                except (TimeoutError, TelegramNetworkError, TelegramServerError):
                    if not echo:
                        await self._report(request, "CHAT_TOOLS_UNCONFIRMED")
                except TelegramAPIError:
                    if not echo:
                        await self._report(request, "CHAT_TOOLS_TELEGRAM_REJECTED")
                except Exception as error:
                    logger.warning("chat_tool_failed tool=%s type=%s", name, type(error).__name__)
                    if not echo:
                        await self._report(request, "CHAT_TOOLS_FAILED")

        if not self.jobs.submit(scope, run, fair=fair, timeout=max(0.01, deadline - now), expired=expired) and not echo:

            async def busy():
                with T.use_language(destination.language):
                    await self._report(request, "CHAT_TOOLS_BUSY")

            self.jobs.submit(scope, busy, fair=False, timeout=5, expired=expired)
        return True

    async def _report(self, request: ChatToolRequest, key: str, **values) -> None:
        try:
            async with asyncio.timeout(5):
                await self.transport.text(request, self._localized(key, **values))
        except TelegramRetryAfter as error:
            self._telegram_after = max(self._telegram_after, self.clock() + error.retry_after)
        except (TimeoutError, TelegramAPIError):
            pass
        except Exception as error:
            logger.warning("chat_tool_notice_failed type=%s", type(error).__name__)

    def _control(self, scope: ChatScope, state: Conversation, name: str, args: str, now: float) -> tuple[str, dict]:
        if name in _ACTIONS_WITHOUT_ARGUMENTS and args:
            raise ChatToolError("CHAT_TOOLS_NO_ARGUMENTS", command=name)
        if name == "stop":
            state.generation += 1
            state.set_modes(Modes(muted_until=state.modes.muted_until))
            local = self.jobs.stop(scope)
            downloads = self.app.queue.stop_chat_tool_downloads(scope.owner_id, scope.chat_id, scope.connection_id)
            return "CHAT_TOOLS_STOPPED", {"count": local + downloads}
        if name == "mute":
            seconds = commands.mute_seconds(args)
            state.change(Modes(state.modes.echo, now + seconds), now)
            return "CHAT_TOOLS_MUTED", {"seconds": seconds}
        if name == "unmute":
            state.change(Modes(state.modes.echo), now)
            return "CHAT_TOOLS_UNMUTED", {}
        if not self._test_chat(scope):
            raise ChatToolError("CHAT_TOOLS_TEST_CHAT")
        if args.lower() not in {"", "on", "off"}:
            raise ChatToolError("CHAT_TOOLS_ECHO_USAGE")
        enabled = not state.modes.echo if not args else args.lower() == "on"
        state.change(Modes(enabled, state.modes.muted_until), now)
        return ("CHAT_TOOLS_ECHO_ON" if enabled else "CHAT_TOOLS_ECHO_OFF"), {}

    async def _execute(
        self,
        scope: ChatScope,
        state: Conversation,
        request: ChatToolRequest,
        *,
        echo: bool,
        restricted: bool,
    ) -> None:
        name, args = request.name, request.arguments
        now = self.clock()
        if name in _ACTIONS_WITHOUT_ARGUMENTS and args:
            raise ChatToolError("CHAT_TOOLS_NO_ARGUMENTS", command=name)
        if restricted and (name in self._adapters or name == "ascii" or name == "spam"):
            raise ChatToolError("CHAT_TOOLS_SOURCE_RESTRICTED")
        if echo:
            if state.modes.echo and not state.timed_mute(now):
                state.remember(await self.transport.copy_test_message(request, request.message), self.clock())
        elif name == "help":
            await self._help(request)
        elif name == "status":
            waiting, active = self.jobs.counts(scope)
            download_waiting, download_active = self.app.database.chat_tool_download_counts(
                scope.owner_id, scope.chat_id, scope.connection_id
            )
            await self._report(
                request,
                "CHAT_TOOLS_STATUS",
                echo=T.text("CHAT_TOOLS_ON" if state.modes.echo else "CHAT_TOOLS_OFF"),
                muted=math.ceil(max(0, state.modes.muted_until - now)),
                waiting=waiting + download_waiting,
                active=active + download_active,
            )
        elif name == "undo":
            await self._undo(state, request, now)
        elif name == "spam":
            if not self._test_chat(scope):
                raise ChatToolError("CHAT_TOOLS_TEST_CHAT")
            await self._test_series(state, request, now)
        elif name == "random":
            state.remember(await self.transport.text(request, str(commands.random_number(args))), self.clock())
        elif name == "ascii":
            source = request.source
            reply = source.text or source.caption or "" if source is not None else ""
            content = commands.ascii_art(args, reply)
            state.remember(await self.transport.text(request, f"<pre>{content}</pre>", formatted=True), self.clock())
        else:
            identifiers = await self._adapters[name].run(request)
            if identifiers:
                state.remember(identifiers, self.clock())

    async def _help(self, request: ChatToolRequest) -> None:
        name = request.arguments.lower().removeprefix(self.prefix)
        if name and name not in self.names:
            raise ChatToolError("CHAT_TOOLS_HELP_UNKNOWN")
        if name:
            example = HELP_EXAMPLES.get(name, "{prefix}" + name).format(prefix=self.prefix)
            await self._report(request, "CHAT_TOOLS_HELP_EXAMPLE", example=example)
        else:
            catalog = " · ".join(f"{self.prefix}{name}" for name in sorted(self._adapters))
            await self._report(request, "CHAT_TOOLS_HELP", commands=catalog)

    async def _undo(self, state: Conversation, request: ChatToolRequest, now: float) -> None:
        last = state.take_undo(now)
        if last is None:
            raise ChatToolError("CHAT_TOOLS_UNDO_EMPTY")
        if last.modes is not None:
            state.set_modes(last.modes)
        elif not await self.transport.delete_own(request, last.message_ids):
            raise ChatToolError("CHAT_TOOLS_TELEGRAM_REJECTED")
        await self._report(request, "CHAT_TOOLS_UNDONE")

    async def _test_series(self, state: Conversation, request: ChatToolRequest, now: float) -> None:
        count, text = commands.spam_arguments(request.arguments)
        if not text and request.source is None:
            raise ChatToolError("CHAT_TOOLS_SPAM_USAGE")
        if state.timed_mute(now):
            raise ChatToolError("CHAT_TOOLS_TEST_MUTED")
        available_at = max(state.spam_after, self._test_series_after)
        if available_at > now:
            raise ChatToolError("CHAT_TOOLS_SPAM_WAIT", seconds=math.ceil(available_at - now))
        state.spam_after = now + TEST_CHAT_COOLDOWN_SECONDS
        self._test_series_after = now + TEST_PROCESS_COOLDOWN_SECONDS
        sent = ()
        for index in range(count):
            if index:
                await asyncio.sleep(TEST_SPACING_SECONDS)
            if not request.can_send() or state.timed_mute(self.clock()):
                break
            piece = (
                await self.transport.text(request, text)
                if text
                else await self.transport.copy_test_message(request, request.source)
            )
            if not piece:
                break
            sent += piece
            state.remember(sent, self.clock())
