from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from core import texts as T
from core.errors import MediaError
from core.models import CacheScope, RenderOptions
from services.apify_requests import apify_allowed, apify_link
from services.application import Application

router = Router()


@router.message(Command("help"))
async def help_command(message: Message) -> None:
    await message.answer(T.text("HANDLERS_COMMANDS_HELP"))


@router.message(F.chat.type == "private", Command("apify"))
async def apify_command(message: Message, command: CommandObject, app: Application) -> None:
    if (
        message.business_connection_id
        or message.forward_origin
        or message.sender_business_bot
        or message.has_protected_content
        or not message.text
    ):
        return
    destination = await app.destination(message)
    if destination is None:
        return
    if not apify_allowed(app.settings, destination):
        await message.answer(T.text("HANDLERS_APIFY_DISABLED"))
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or parts[0] != "public" or not (link := apify_link(parts[1])):
        await message.answer(T.text("HANDLERS_APIFY_HELP"))
        return
    if not app.accepting:
        await message.answer(T.text("SERVICES_APPLICATION_RESTARTING"))
        return
    prefs = app.database.preferences("user", destination.requester_id)
    render = RenderOptions(prefs["photo_seconds"], prefs["live_limit"])
    scope = CacheScope("user", destination.requester_id, apify=True)
    key = f"apify:{destination.requester_id}:{destination.message_id}"
    try:
        count = app.database.enqueue(
            [(key, link.url, scope.media_key(render.cache_key(link.cache_key)))],
            destination,
            "album" if prefs["mode"] == "photos" else "video",
            app.settings.queue_capacity,
            render,
            user_capacity=app.settings.queue_user_capacity,
        )
    except MediaError as error:
        await message.answer(str(error))
        return
    if count:
        app.queue.wake()
        await message.answer(T.text("HANDLERS_APIFY_QUEUED"))


@router.message(Command("enable", "disable"))
async def group_switch(message: Message, app: Application) -> None:
    if message.chat.type not in {"group", "supergroup"} or not message.from_user:
        await message.answer(T.text("HANDLERS_COMMANDS_GROUP_ONLY"))
        return
    member = await app.bot.get_chat_member(message.chat.id, message.from_user.id)
    if member.status not in {"creator", "administrator"}:
        await message.answer(T.text("HANDLERS_COMMANDS_GROUP_ADMIN_ONLY"))
        return
    enabled = (message.text or "").split()[0].split("@")[0] == "/enable"
    app.database.set_group(message.chat.id, enabled)
    await message.answer(
        T.text("HANDLERS_COMMANDS_GROUP_ENABLED") if enabled else T.text("HANDLERS_COMMANDS_GROUP_DISABLED")
    )


@router.message(Command("status"))
async def status_command(message: Message, app: Application) -> None:
    if not message.from_user:
        return
    counts = app.database.user_counts(message.from_user.id, message.chat.id)
    names = {
        "queued": T.text("HANDLERS_COMMANDS_STATUS_PENDING"),
        "running": T.text("HANDLERS_COMMANDS_STATUS_RUNNING"),
        "ready": T.text("HANDLERS_COMMANDS_STATUS_PENDING"),
        "sending": T.text("HANDLERS_COMMANDS_STATUS_SENDING"),
        "done": T.text("HANDLERS_COMMANDS_STATUS_DONE"),
        "failed": T.text("HANDLERS_COMMANDS_STATUS_FAILED"),
        "uncertain": T.text("HANDLERS_COMMANDS_STATUS_UNCERTAIN"),
    }
    lines = [f"{label}: {counts[status]}" for status, label in names.items() if counts.get(status)]
    await message.answer("\n".join(lines) if lines else T.text("HANDLERS_COMMANDS_NO_JOBS"))


@router.message(Command("photos", "slideshow"))
async def group_photo_mode(message: Message, app: Application) -> None:
    if message.chat.type not in {"group", "supergroup"} or not message.from_user:
        await message.answer(T.text("HANDLERS_COMMANDS_GROUP_ONLY"))
        return
    member = await app.bot.get_chat_member(message.chat.id, message.from_user.id)
    if member.status not in {"creator", "administrator"}:
        await message.answer(T.text("HANDLERS_COMMANDS_GROUP_ADMIN_ONLY"))
        return
    photos = (message.text or "").split()[0].split("@")[0] == "/photos"
    app.database.set_group_photo_mode(message.chat.id, "photos" if photos else "slideshow")
    await message.answer(T.text("GROUP_MODE_PHOTOS") if photos else T.text("GROUP_MODE_SLIDESHOW"))
