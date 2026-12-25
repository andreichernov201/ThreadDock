"""Current sender and chat permissions across admission and delivery."""

from aiogram.exceptions import TelegramAPIError

from core.models import Destination, Job


async def sender_permitted(bot, database, destination: Destination) -> bool:
    if destination.business_id:
        info = database.connection_info(destination.business_id)
        if not info or not info["enabled"] or not info["can_reply"]:
            return False
        return True
    if destination.chat_id < 0:
        rule = database.preferences("group", destination.chat_id)["senders"]
        if rule == "selected":
            return database.sender_allowed(destination.chat_id, destination.requester_id)
        if rule == "admins":
            try:
                member = await bot.get_chat_member(destination.chat_id, destination.requester_id)
            except TelegramAPIError:
                return False
            return member.status in {"creator", "administrator"}
    return True


def strict_business_owner(settings, owner_id: int) -> bool:
    return settings.chat_tools_enabled and owner_id in settings.chat_tools_owner_ids


def business_requester_permitted(settings, owner_id: int, chat_id: int, sender_id: int, thread_id: int | None) -> bool:
    return not strict_business_owner(settings, owner_id) or (
        chat_id > 0 and thread_id is None and sender_id == owner_id
    )


def confirmed_business_peer(
    message, owner_id: int, chat_id: int, business_id: str, *, current_update: bool = False
) -> bool:
    sender = message.from_user
    return bool(
        sender
        and sender.id == chat_id != owner_id
        and not sender.is_bot
        and message.chat.id == chat_id
        and message.chat.type == "private"
        and message.business_connection_id in {None, business_id}
        and message.message_thread_id is None
        and not message.sender_business_bot
        and not message.sender_chat
        and not message.via_bot
        and not message.is_automatic_forward
        and (current_update or not message.forward_origin)
    )


def business_delivery_permitted(settings, database, destination: Destination) -> bool:
    if not settings.business_enabled or (
        settings.business_chats and destination.chat_id not in settings.business_chats
    ):
        return False
    if not settings.chat_tools_enabled:
        return database.business_can_send(destination.business_id, destination.chat_id)
    connection = database.connection_info(destination.business_id)
    return bool(
        connection
        and business_requester_permitted(
            settings, connection["owner_id"], destination.chat_id, destination.requester_id, destination.thread_id
        )
        and database.business_can_send(destination.business_id, destination.chat_id)
    )


def chat_tool_route_authorized(settings, database, owner_id: int, chat_id: int, business_id: str) -> bool:
    if not settings.chat_tools_enabled or owner_id not in settings.chat_tools_owner_ids or chat_id <= 0:
        return False
    if not business_id:
        return chat_id == owner_id
    connection = database.connection_info(business_id)
    return bool(
        connection
        and connection["owner_id"] == owner_id
        and connection["enabled"]
        and settings.business_enabled
        and (not settings.business_chats or chat_id in settings.business_chats)
    )


def chat_tool_route_permitted(settings, database, destination: Destination) -> bool:
    return (
        destination.thread_id is None
        and chat_tool_route_authorized(
            settings, database, destination.requester_id, destination.chat_id, destination.business_id
        )
        and (not destination.business_id or database.business_can_send(destination.business_id, destination.chat_id))
    )


def job_origin_permitted(settings, database, job: Job) -> bool:
    return not job.from_chat_tool or chat_tool_route_permitted(settings, database, job.destination)
