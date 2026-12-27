"""Idempotent Bot API configuration; never changes account connection permissions."""

from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    MenuButtonDefault,
    MenuButtonWebApp,
    WebAppInfo,
)

from core import texts as T


async def localize_update(handler, event, data):
    user, chat = data.get("event_from_user"), data.get("event_chat")
    private = bool(
        user
        and chat
        and chat.type == "private"
        and chat.id == user.id
        and not event.business_message
        and not event.edited_business_message
        and not event.guest_message
    )
    with T.use_language(data["app"].telegram_language(user, private=private)):
        return await handler(event, data)


def verify_bot_username(expected: str, actual: str | None) -> None:
    if expected and (actual or "").casefold() != expected.casefold():
        raise RuntimeError("Bot token does not match the configured test username")


async def configure_telegram(bot, archive_config):
    private = [
        ("start", "SERVICES_TELEGRAM_SETUP_COMMAND_START"),
        ("settings", "PREF_COMMAND"),
        ("archive", "SERVICES_TELEGRAM_SETUP_COMMAND_ARCHIVE"),
        ("status", "SERVICES_TELEGRAM_SETUP_COMMAND_STATUS"),
        ("help", "SERVICES_TELEGRAM_SETUP_COMMAND_HELP"),
    ]
    groups = [
        ("enable", "SERVICES_TELEGRAM_SETUP_COMMAND_ENABLE"),
        ("disable", "SERVICES_TELEGRAM_SETUP_COMMAND_DISABLE"),
        ("settings", "PREF_COMMAND"),
        ("allow", "PREF_ALLOW_COMMAND"),
        ("deny", "PREF_DENY_COMMAND"),
        ("photos", "GROUP_MODE_COMMAND_PHOTOS"),
        ("slideshow", "GROUP_MODE_COMMAND_SLIDESHOW"),
        ("status", "SERVICES_TELEGRAM_SETUP_COMMAND_MY_TASKS"),
        ("help", "SERVICES_TELEGRAM_SETUP_COMMAND_HELP"),
    ]
    for language_code in ("", "ru", "en"):
        for scope, commands in (
            (BotCommandScopeAllPrivateChats(), private),
            (BotCommandScopeAllGroupChats(), groups),
        ):
            await bot.set_my_commands(
                [BotCommand(command=key, description=T.text(value, language_code)) for key, value in commands],
                scope=scope,
                language_code=language_code,
            )
        await bot.set_my_description(
            T.text("SERVICES_TELEGRAM_SETUP_DESCRIPTION", language_code), language_code=language_code
        )
        await bot.set_my_short_description(
            T.text("SERVICES_TELEGRAM_SETUP_SHORT_DESCRIPTION", language_code), language_code=language_code
        )
    menu_button = (
        MenuButtonWebApp(text="ThreadDock", web_app=WebAppInfo(url=archive_config.public_url + "/"))
        if archive_config.public_url
        else MenuButtonDefault()
    )
    await bot.set_chat_menu_button(menu_button=menu_button)
