import time
from contextlib import nullcontext

from aiogram import F, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.filters import Command
from aiogram.types import (
    BusinessMessagesDeleted,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
    Update,
)

from archive.analytics import statistics_for
from archive.exports import FORMATS
from archive.import_staging import author_erasure_pending as stage_erasure_pending
from archive.private_vault_default import permits_legacy
from core import texts as T
from services.application import Application

router = Router()


@router.message(F.chat.type == "private", Command("optout", "optin"))
async def author_policy(message: Message, app: Application):
    if not message.from_user or message.from_user.is_bot:
        return
    excluded = (message.text or "").split()[0].split("@")[0] == "/optout"
    vault = getattr(app.archive, "vault_runtime", None)
    transfer = getattr(vault, "history_transfer", None)
    guard = transfer.erasure_guard(message.from_user.id, excluded) if transfer else nullcontext()
    try:
        async with guard as recorded:
            if vault:
                vault.author_policy(message.from_user.id, excluded)
            owners = app.archive.repository.set_author_optout(message.from_user.id, excluded)
            app.archive.author_policy_changed(message.from_user.id)
            affected = owners | set(recorded or ())
            for owner_id in affected:
                app.archive.invalidate_export(owner_id)
            for owner_id in affected:
                async with app.archive.owner_lock(owner_id):
                    app.archive.cleanup_owner_blobs(owner_id)
    except (ValueError, OSError) as error:
        if str(error) != T.ARCHIVE_REPOSITORY_PRIVATE_ERASURE_PENDING and not stage_erasure_pending(
            app.archive.repository.db
        ):
            raise
        await message.answer(T.text("ARCHIVE_REPOSITORY_PRIVATE_ERASURE_PENDING"))
        return
    if excluded and app.archive.repository.private_erasure_pending():
        request = app.archive._ingress.request_vault_author_erasure if app.archive._ingress else None
        if request is not None:
            try:
                request(message.from_user.id)
            except Exception:
                pass  # The committed exclusion and fence remain pending.
        await message.answer(T.text("ARCHIVE_REPOSITORY_PRIVATE_ERASURE_PENDING"))
        return
    await message.answer(T.text("ARCHIVE_AUTHOR_OPTOUT") if excluded else T.text("ARCHIVE_AUTHOR_OPTIN"))


@router.business_message()
async def archive_message(message: Message, app: Application, event_update: Update):
    await app.archive.capture(message, update_id=event_update.update_id)
    return UNHANDLED


@router.edited_business_message()
async def archive_edit(message: Message, app: Application, event_update: Update):
    await app.archive.capture(message, edited=True, update_id=event_update.update_id)


@router.deleted_business_messages()
async def archive_deleted(event: BusinessMessagesDeleted, app: Application, event_update: Update):
    await app.archive.deleted(event, update_id=event_update.update_id)


@router.message(
    F.chat.type == "private", Command("archive", "archive_on", "pause", "mute", "stats", "export", "delete_me")
)
async def archive_command(message: Message, app: Application):
    if not message.from_user or message.from_user.is_bot:
        return
    repository = app.archive.repository
    owner = repository.ensure_owner(message.from_user.id, message.from_user.language_code or "ru")
    arguments = (message.text or "").split()
    command = arguments[0].split("@")[0]
    if vault := getattr(app.archive, "vault_runtime", None):
        state = vault.store.paired_status(owner["owner_id"])
        if command == "/delete_me":
            key = "ARCHIVE_VAULT_ERASE"
        elif command in {"/export", "/stats", "/mute"}:
            key = "ARCHIVE_VAULT_LOCAL"
        elif command == "/pause" and owner["pin_hash"]:
            key = "HANDLERS_ARCHIVE_PIN_REQUIRED"
        elif command == "/pause":
            vault.pause(owner["owner_id"])
            key = "ARCHIVE_VAULT_PAUSED"
        elif not app.archive.config.public_url:
            key = "HANDLERS_ARCHIVE_ARCHIVE_NO_WEB"
        elif state is None or not state.key_pair:
            key = "ARCHIVE_VAULT_SETUP"
        else:
            key = "ARCHIVE_VAULT_ON" if state.capture_enabled else "ARCHIVE_VAULT_PAUSED"
        await message.answer(T.text(key), reply_markup=app.archive.web_button())
        return
    if command in {"/delete_me", "/export"} and not app.archive.legacy_archive_available(owner["owner_id"]):
        await message.answer(T.text("ARCHIVE_REPOSITORY_PRIVATE_LEGACY_ONLY"), reply_markup=app.archive.web_button())
        return
    if owner["pin_hash"] and command != "/archive":
        await message.answer(T.text("HANDLERS_ARCHIVE_PIN_REQUIRED"), reply_markup=app.archive.web_button())
        return
    if command in {"/archive", "/archive_on", "/pause"} and not permits_legacy(repository.db, owner["owner_id"]):
        await message.answer(T.text("ARCHIVE_REPOSITORY_PRIVATE_PENDING"), reply_markup=app.archive.web_button())
        return
    if command == "/archive_on":
        if not owner["enabled"]:
            nonce = app.archive.create_consent_prompt(owner)
            await message.answer(
                T.text("HANDLERS_ARCHIVE_CONSENT_PROMPT"),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=T.text("HANDLERS_ARCHIVE_CONSENT_ENABLE"), callback_data=f"ac:on:{nonce}"
                            ),
                            InlineKeyboardButton(
                                text=T.text("HANDLERS_ARCHIVE_CONSENT_CANCEL"), callback_data=f"ac:cancel:{nonce}"
                            ),
                        ]
                    ]
                ),
            )
            return
        repository.update_owner(owner["owner_id"], {"enabled": True, "paused": False})
        await message.answer(T.text("HANDLERS_ARCHIVE_ARCHIVE_ENABLED"), reply_markup=app.archive.web_button())
    elif command == "/pause":
        repository.update_owner(owner["owner_id"], {"paused": not bool(owner["paused"])})
        await message.answer(
            T.text("HANDLERS_ARCHIVE_ARCHIVE_RESUMED")
            if owner["paused"]
            else T.text("HANDLERS_ARCHIVE_ARCHIVE_PAUSED"),
            reply_markup=app.archive.web_button(),
        )
    elif command == "/mute":
        repository.update_owner(owner["owner_id"], {"notify_enabled": not bool(owner["notify_enabled"])})
        await message.answer(
            T.text("HANDLERS_ARCHIVE_NOTIFICATIONS_ENABLED")
            if not owner["notify_enabled"]
            else T.text("HANDLERS_ARCHIVE_NOTIFICATIONS_DISABLED")
        )
    elif command == "/stats":
        totals = statistics_for(repository, owner["owner_id"])["totals"]
        await message.answer(
            T.text("HANDLERS_ARCHIVE_STATS_SUMMARY").format(
                chats=totals["chats"],
                messages=totals["messages"],
                deleted=totals["deleted"],
                edited=totals["edited"],
                favorites=totals["favorites"],
            ),
            reply_markup=app.archive.web_button(T.text("HANDLERS_ARCHIVE_STATS_BUTTON")),
        )
    elif command == "/export":
        format_name = arguments[1].lower() if len(arguments) > 1 else "json"
        if format_name not in FORMATS:
            await message.answer(T.text("HANDLERS_ARCHIVE_EXPORT_FORMATS"))
            return
        repository.request_export(owner["owner_id"], {"format": format_name}, session_hash=None)
        await message.answer(T.text("HANDLERS_ARCHIVE_EXPORT_QUEUED"))
    elif command == "/delete_me":
        await message.answer(
            T.text("HANDLERS_ARCHIVE_DELETE_INSTRUCTIONS")
            if app.archive.config.public_url
            else T.text("HANDLERS_ARCHIVE_DELETE_NO_WEB"),
            reply_markup=app.archive.web_button(T.text("HANDLERS_ARCHIVE_SETTINGS_BUTTON")),
        )
    else:
        state = (
            T.text("HANDLERS_ARCHIVE_STATE_PAUSED")
            if owner["paused"]
            else T.text("HANDLERS_ARCHIVE_STATE_ENABLED")
            if owner["enabled"]
            else T.text("HANDLERS_ARCHIVE_STATE_DISABLED")
        )
        connected = any(item["enabled"] for item in repository.connections(owner["owner_id"]))
        text = T.text("HANDLERS_ARCHIVE_OVERVIEW").format(
            state=state,
            connection=T.text("HANDLERS_ARCHIVE_CONNECTED") if connected else T.text("HANDLERS_ARCHIVE_NOT_CONNECTED"),
        )
        if not app.archive.config.public_url:
            text += "\n\n" + T.text("HANDLERS_ARCHIVE_ARCHIVE_NO_WEB")
        await message.answer(text, reply_markup=app.archive.web_button())


@router.callback_query(F.data.startswith("ac:"))
async def archive_consent(query: CallbackQuery, app: Application):
    if getattr(app.archive, "vault_runtime", None):
        await query.answer(T.text("HANDLERS_ARCHIVE_CONSENT_EXPIRED"), show_alert=True)
        return
    user = query.from_user
    if (
        user.is_bot
        or not isinstance(query.message, Message)
        or query.message.chat.type != "private"
        or query.message.chat.id != user.id
    ):
        await query.answer(T.text("HANDLERS_ARCHIVE_PRIVATE_ARCHIVE_REQUIRED"), show_alert=True)
        return
    _, _, choice = (query.data or "").partition(":")
    action, _, nonce = choice.partition(":")
    owner = app.archive.repository.owner(user.id)
    if owner and owner["pin_hash"]:
        await query.answer(T.text("HANDLERS_ARCHIVE_UNLOCK_REQUIRED"), show_alert=True)
        return
    if action not in {"on", "cancel"} or not owner or not app.archive.consume_consent_prompt(owner, nonce):
        await query.answer(T.text("HANDLERS_ARCHIVE_CONSENT_EXPIRED"), show_alert=True)
        return
    if action == "on" and not permits_legacy(app.archive.repository.db, user.id):
        await query.answer(T.text("ARCHIVE_REPOSITORY_PRIVATE_PENDING"), show_alert=True)
        return
    if action == "on" and not owner["enabled"]:
        app.archive.repository.update_owner(user.id, {"enabled": True, "paused": False})
    await query.answer()
    await query.message.edit_text(
        T.text("HANDLERS_ARCHIVE_ARCHIVE_ENABLED") if action == "on" else T.text("HANDLERS_ARCHIVE_CONSENT_CANCELLED"),
        reply_markup=app.archive.web_button() if action == "on" else None,
    )


@router.message(F.chat.type == "private", F.chat_shared)
async def vault_selected(message: Message, app: Application):
    if getattr(app.archive, "vault_runtime", None):
        from archive.account_actions import select_group

        if not message.from_user or message.chat.id != message.from_user.id:
            return UNHANDLED
        shared = message.chat_shared
        try:
            bound = await select_group(app.archive, message.from_user.id, shared.request_id, shared.chat_id)
        except Exception:
            bound = False
        key = "ARCHIVE_GROUP_LINKED" if bound else "ARCHIVE_GROUP_RETRY"
        await message.answer(T.text(key), reply_markup=ReplyKeyboardRemove())
        return
    if not message.from_user or message.chat_shared.request_id != 8142:
        return UNHANDLED
    app.archive.repository.ensure_owner(message.from_user.id)
    pending = app.archive.repository.db.execute(
        "SELECT expires_at FROM archive_vault_requests WHERE owner_id=?", (message.from_user.id,)
    ).fetchone()
    if not pending or pending[0] < time.time():
        await message.answer(T.text("HANDLERS_ARCHIVE_VAULT_REQUEST_REQUIRED"), reply_markup=ReplyKeyboardRemove())
        return
    try:
        async with app.archive.owner_lock(message.from_user.id):
            await app.archive.bind_vault(message.from_user.id, message.chat_shared.chat_id)
            with app.archive.repository.db:
                app.archive.repository.db.execute(
                    "DELETE FROM archive_vault_requests WHERE owner_id=?", (message.from_user.id,)
                )
    except ValueError as error:
        await message.answer(str(error), reply_markup=ReplyKeyboardRemove())
        return
    await message.answer(T.text("HANDLERS_ARCHIVE_VAULT_BOUND"), reply_markup=ReplyKeyboardRemove())


@router.callback_query(F.data.startswith("a:"))
async def archive_action(query: CallbackQuery, app: Application):
    if not isinstance(query.message, Message) or query.message.chat.id != query.from_user.id:
        await query.answer(T.text("HANDLERS_ARCHIVE_PRIVATE_ARCHIVE_REQUIRED"), show_alert=True)
        return
    if getattr(app.archive, "vault_runtime", None):
        await query.answer(T.text("ARCHIVE_VAULT_LOCAL"), show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await query.answer(T.text("HANDLERS_ARCHIVE_INVALID_BUTTON"))
        return
    owner, identifier = query.from_user.id, int(parts[2])
    repository = app.archive.repository
    profile = repository.owner(owner)
    if profile and profile["pin_hash"]:
        await query.answer(T.text("HANDLERS_ARCHIVE_UNLOCK_REQUIRED"), show_alert=True)
        return
    try:
        if parts[1] == "fav":
            record = repository.message(owner, identifier)
            if not record:
                raise LookupError()
            repository.favorite(owner, identifier, not bool(record["favorite"]))
            await query.answer(
                T.text("HANDLERS_ARCHIVE_FAVORITE_REMOVED")
                if record["favorite"]
                else T.text("HANDLERS_ARCHIVE_FAVORITE_ADDED")
            )
        elif parts[1] == "mute":
            chat = repository.chat(owner, identifier)
            if not chat:
                raise LookupError()
            repository.update_chat(owner, identifier, {"muted": not bool(chat["muted"])})
            await query.answer(
                T.text("HANDLERS_ARCHIVE_CHAT_UNMUTED") if chat["muted"] else T.text("HANDLERS_ARCHIVE_CHAT_MUTED")
            )
        else:
            await query.answer(T.text("HANDLERS_ARCHIVE_INVALID_BUTTON"))
    except LookupError:
        await query.answer(T.text("HANDLERS_ARCHIVE_RECORD_MISSING"), show_alert=True)
