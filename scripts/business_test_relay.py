"""Isolated, opt-in Business API test relay.

Run with a separate test bot, not the production ThreadDock token.
This tool does not archive Business content or retrieve disappearing media.
Only status notifications and explicitly submitted ordinary test copies
from the designated peer's private chat with the test bot are delivered.

Environment: TEST_BOT_TOKEN, TEST_OWNER_ID, TEST_PEER_ID.
Run: uv run python scripts/business_test_relay.py --consent
Offline: python scripts/business_test_relay.py --self-test
"""

import argparse
import asyncio
import os
from types import SimpleNamespace

MEDIA_FIELDS = ("photo", "video", "video_note", "voice")


def media_kind(message):
    return next((name for name in MEDIA_FIELDS if getattr(message, name, None)), None)


def valid_pair(owner, peer):
    return owner > 0 and peer > 0 and owner != peer


def business_allowed(connection, chat, owner, peer):
    return (
        valid_pair(owner, peer)
        and connection.is_enabled
        and connection.user.id == owner
        and chat.type == "private"
        and chat.id == peer
    )


def ordinary_copy_allowed(command, owner, peer):
    source = command.reply_to_message
    sender = command.from_user
    if not valid_pair(owner, peer) or not source or not sender:
        return False
    source_sender = source.from_user
    return bool(
        command.chat.type == "private"
        and command.chat.id == peer
        and sender.id == peer
        and not sender.is_bot
        and source.chat.id == peer
        and source_sender
        and source_sender.id == peer
        and not source_sender.is_bot
        and not source.business_connection_id
        and not source.forward_origin
        and not source.has_protected_content
        and not getattr(source, "ephemeral_message_id", None)
        and media_kind(source)
    )


def self_test():
    owner, peer = 10, 20
    chat = SimpleNamespace(type="private", id=peer)
    user = SimpleNamespace(id=peer, is_bot=False)
    connection = SimpleNamespace(is_enabled=True, user=SimpleNamespace(id=owner))
    source = SimpleNamespace(
        chat=chat, from_user=user, photo=[object()], business_connection_id=None,
        forward_origin=None, has_protected_content=False,
    )
    command = SimpleNamespace(chat=chat, from_user=user, reply_to_message=source)
    assert valid_pair(owner, peer)
    assert not valid_pair(owner, owner)
    assert business_allowed(connection, chat, owner, peer)
    assert not business_allowed(connection, chat, owner, 30)
    connection.is_enabled = False
    assert not business_allowed(connection, chat, owner, peer)
    assert ordinary_copy_allowed(command, owner, peer)
    source.has_protected_content = True
    assert not ordinary_copy_allowed(command, owner, peer)
    source.has_protected_content = False
    source.business_connection_id = "business"
    assert not ordinary_copy_allowed(command, owner, peer)
    source.business_connection_id = None
    source.forward_origin = object()
    assert not ordinary_copy_allowed(command, owner, peer)
    source.forward_origin = None
    command.from_user = SimpleNamespace(id=30, is_bot=False)
    assert not ordinary_copy_allowed(command, owner, peer)
    print("Offline self-test passed")


async def run():
    from aiogram import Bot, Dispatcher, Router
    from aiogram.exceptions import TelegramAPIError
    from aiogram.filters import Command

    token = os.environ.get("TEST_BOT_TOKEN", "").strip()
    owner = int(os.environ.get("TEST_OWNER_ID", "0"))
    peer = int(os.environ.get("TEST_PEER_ID", "0"))
    if not token or not valid_pair(owner, peer):
        raise SystemExit("Set TEST_BOT_TOKEN and two distinct positive test account IDs.")
    if token == os.environ.get("BOT_TOKEN", "").strip():
        raise SystemExit("Do not use the production bot token.")

    router = Router()
    dp = Dispatcher()
    dp.include_router(router)

    async def notify(bot, text):
        try:
            await bot.send_message(owner, text, protect_content=True)
        except TelegramAPIError as exc:
            print("Status delivery failed:", type(exc).__name__)

    async def check(bot, identifier, chat):
        if not identifier or chat.type != "private" or chat.id != peer:
            return False
        try:
            connection = await bot.get_business_connection(identifier)
        except TelegramAPIError as exc:
            print("Connection verification failed:", type(exc).__name__)
            return False
        return business_allowed(connection, chat, owner, peer)

    async def report(message, bot, kind):
        if not await check(bot, message.business_connection_id, message.chat):
            return
        if not message.from_user or message.from_user.id not in (owner, peer):
            return
        if message.sender_business_bot:
            return
        # No text, captions, file identifiers, or raw update objects are retained.
        # Reply presence is only a schema observation, not a way to retrieve media.
        reply_present = message.reply_to_message is not None
        category = media_kind(message) or "other"
        await notify(bot, f"Business test: {kind}; type={category}; reply={reply_present}")

    @router.business_message()
    async def on_message(message, bot):
        await report(message, bot, "new")

    @router.edited_business_message()
    async def on_edit(message, bot):
        await report(message, bot, "edited")

    @router.deleted_business_messages()
    async def on_deleted(event, bot):
        if await check(bot, event.business_connection_id, event.chat):
            await notify(bot, f"Business test: deleted; count={len(event.message_ids)}")

    @router.message(Command("start"))
    async def start(message):
        if message.chat.type != "private" or message.chat.id not in (owner, peer):
            return
        if message.chat.id == owner:
            await message.answer("Test notifications enabled for the designated pair.")
        else:
            await message.answer(
                "To explicitly share an ordinary test file, send your own file here "
                "and reply to it with /testcopy. Business messages are not copied."
            )

    @router.message(Command("testcopy"))
    async def testcopy(message, bot):
        if message.chat.type != "private" or message.chat.id != peer:
            return
        if not ordinary_copy_allowed(message, owner, peer):
            await message.answer("Reply to your own ordinary test photo, video, video note or voice.")
            return
        try:
            await bot.copy_message(
                chat_id=owner,
                from_chat_id=peer,
                message_id=message.reply_to_message.message_id,
                protect_content=True,
            )
        except TelegramAPIError as exc:
            print("Ordinary copy rejected:", type(exc).__name__)
            await message.answer("Copy rejected by Telegram. No fallback attempted.")
            return
        await message.answer("Ordinary test copy sent.")

    async with Bot(token=token) as bot:
        webhook = await bot.get_webhook_info()
        if webhook.url:
            raise SystemExit("Use a separate test bot with no active webhook.")
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            handle_as_tasks=False,
            close_bot_session=False,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--consent", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    if not args.consent:
        parser.error("--consent requires both test account holders to have agreed.")
    asyncio.run(run())


if __name__ == "__main__":
    main()
