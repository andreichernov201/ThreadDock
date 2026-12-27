"""Telegram-specific admission and same-chat delivery for Chat Tools."""

from typing import TYPE_CHECKING

from aiogram.types import LinkPreviewOptions, Message, ReplyParameters

from core.messages import has_media, is_disappearing
from core.models import Destination
from services.access import chat_tool_route_authorized
from services.chat_tools.models import ChatScope, ChatToolError, ChatToolRequest

if TYPE_CHECKING:
    from services.application import Application

COPY_TYPES = frozenset({"animation", "audio", "document", "photo", "sticker", "text", "video", "video_note", "voice"})


def ordinary(message: Message) -> bool:
    return not (
        message.has_protected_content
        or message.paid_media
        or getattr(message, "paid_star_count", 0)
        or getattr(message, "ephemeral_message_id", None)
        or getattr(message, "receiver_user", None)
        or is_disappearing(message)
    )


def source_message(message: Message) -> tuple[Message | None, bool]:
    """Accept an attachment or the ordinary, verified same-thread reply."""
    source = message if has_media(message) else message.reply_to_message
    if source is None:
        return None, bool(message.external_reply)
    if (
        source.message_id <= 0
        or source.chat.id != message.chat.id
        or source.chat.type != "private"
        or source.message_thread_id != message.message_thread_id
        or source.business_connection_id not in {None, message.business_connection_id}
        or message.external_reply
        or source.sender_chat
        or source.via_bot
        or getattr(source, "is_from_offline", False)
        or not ordinary(source)
    ):
        return None, True
    return source, False


class ToolTransport:
    def __init__(self, app: "Application"):
        self.app = app

    def authorized(self, scope: ChatScope) -> bool:
        return self.app.accepting and chat_tool_route_authorized(
            self.app.settings, self.app.database, scope.owner_id, scope.chat_id, scope.connection_id
        )

    def permitted(self, scope: ChatScope) -> bool:
        return self.authorized(scope) and (
            not scope.connection_id or self.app.database.business_can_send(scope.connection_id, scope.chat_id)
        )

    def destination(self, message: Message, scope: ChatScope) -> Destination | None:
        if not self.permitted(scope):
            return None
        return Destination(
            scope.chat_id,
            message.message_id,
            scope.owner_id,
            message.message_thread_id,
            business_id=scope.connection_id,
            sent_at=int(message.date.timestamp()),
            language=self.app.telegram_language(message.from_user, private=not scope.connection_id),
        )

    @staticmethod
    def _reply(request: ChatToolRequest) -> dict:
        return {
            "chat_id": request.destination.chat_id,
            "message_thread_id": request.destination.thread_id,
            "reply_parameters": ReplyParameters(message_id=request.destination.message_id),
        }

    async def text(self, request: ChatToolRequest, content: str, *, formatted: bool = False) -> tuple[int, ...]:
        if not request.can_send():
            return ()
        result = await self.app.bot.send_message(
            **self._reply(request),
            business_connection_id=request.destination.business_id or None,
            text=content,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            parse_mode="HTML" if formatted else None,
        )
        return (result.message_id,)

    async def copy_test_message(self, request: ChatToolRequest, source: Message) -> tuple[int, ...]:
        route = request.destination
        if (
            route.business_id
            or route.requester_id != route.chat_id
            or route.requester_id not in self.app.settings.chat_tools_test_owner_ids
            or source.chat.id != route.chat_id
            or source.business_connection_id
            or not source.from_user
            or source.from_user.id != route.requester_id
            or source.from_user.is_bot
            or source.content_type not in COPY_TYPES
            or source.external_reply
            or source.sender_chat
            or source.via_bot
            or getattr(source, "is_from_offline", False)
            or not ordinary(source)
        ):
            raise ChatToolError("CHAT_TOOLS_TEST_SOURCE")
        if not request.can_send():
            return ()
        result = await self.app.bot.copy_message(
            **self._reply(request), from_chat_id=route.chat_id, message_id=source.message_id
        )
        return (result.message_id,)

    async def delete_own(self, request: ChatToolRequest, identifiers: tuple[int, ...]) -> bool:
        if not request.can_send():
            return False
        destination = request.destination
        if not destination.business_id:
            return await self.app.bot.delete_messages(chat_id=destination.chat_id, message_ids=list(identifiers))
        connection = await self.app.bot.get_business_connection(destination.business_id)
        if (
            connection.id != destination.business_id
            or connection.user.id != destination.requester_id
            or not connection.is_enabled
            or not connection.rights
            or not connection.rights.can_delete_sent_messages
        ):
            raise ChatToolError("CHAT_TOOLS_UNDO_RIGHT")
        if not request.can_send():
            return False
        return await self.app.bot.delete_business_messages(
            business_connection_id=destination.business_id, message_ids=list(identifiers)
        )
