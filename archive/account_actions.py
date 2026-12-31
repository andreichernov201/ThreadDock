"""Owner-approved Telegram actions for newly committed Account Vault records."""

import asyncio
import html
import json
import logging
import re
import secrets
import time
from contextlib import contextmanager
from contextvars import ContextVar

from aiohttp import web

from archive.content import keyword_matches
from archive.private_vault_enrollment import VaultAccessDenied
from core import texts as T

PROTOCOL = "threaddock.account.actions.v1"
PREFIX = "/api/private-vault/v2/actions"
SETTINGS = "privacy_actions/"
TOPIC = "privacy_topic/"
COPY = "privacy_copy/"
_LOG = logging.getLogger(__name__)
_NOTICES = {
    "notify_enabled",
    "notify_deletes",
    "notify_edits",
    "notify_keywords",
    "hide_content",
    "quiet_start",
    "quiet_end",
    "timezone_name",
}
_WORDS = {"keywords", "exclusions", "whole_words"}
_RECEIPTS = ContextVar("vault_action_receipts", default=None)


@contextmanager
def observe_commit():
    # Keep the association local to this update. Do not retain the capture or
    # run network operations inside the write transaction / erasure fence.
    records = []
    token = _RECEIPTS.set(records)
    try:
        yield records
    finally:
        _RECEIPTS.reset(token)


def committed(ref, sender, previous=None):
    if (records := _RECEIPTS.get()) is not None:
        records.append((ref, sender, previous))


def _get(db, key):
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _put(db, key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO state(key,value) VALUES(?,?)", (key, json.dumps(value)))


def timeline_mode(db, owner):
    options = _get(db, SETTINGS + str(owner)) or {}
    mode = options.get("ordinary")
    return (mode, options["mode_epoch"]) if "mode_epoch" in options else mode


def forget_settings(db, owner):
    db.execute("DELETE FROM state WHERE key=? OR key GLOB ?", (SETTINGS + str(owner), f"{TOPIC}{owner}/*"))


def settings(service, owner):
    repo = service.repository
    options = _get(repo.db, SETTINGS + str(owner)) or {}
    source = repo.owner(owner)
    result = {key: source[key] for key in _NOTICES | _WORDS}
    for key in _NOTICES | _WORDS:
        if key.startswith("notify_") or key in {"whole_words", "hide_content"}:
            result[key] = bool(result[key])
    if not options.get("notices"):
        result["hide_content"] = True
    result.update(
        notify_comparison=options.get("notify_comparison", True),
        ordinary=bool(options.get("ordinary")),
        read_mode=source["read_mode"] if options.get("read") else "none",
        selected=options.get("selected", []),
        group=options.get("group"),
    )
    return result


async def private_group(bot, owner, group):
    chat = await bot.get_chat(group)
    person = await bot.get_chat_member(group, owner)
    member = await bot.get_chat_member(group, bot.id)
    if (
        chat.id != group
        or chat.type != "supergroup"
        or not chat.is_forum
        or chat.username
        or getattr(chat, "active_usernames", None)
        or person.status not in {"creator", "administrator"}
        or member.status != "administrator"
        or not member.can_manage_topics
        or await bot.get_chat_member_count(group) != 2
    ):
        raise ValueError("Invalid group")


async def select_group(service, owner, request_id, group):
    """Accept the Telegram picker once, within the originating unlocked session."""
    async with service.owner_lock(owner):
        prompt = service.group_prompts.get(owner)
        if not prompt or prompt[0] != request_id:
            return False
        _, expires, token_hash = service.group_prompts.pop(owner)
        db = service.repository.db

        def valid():
            now = time.time()
            return (
                now < expires
                and not service.repository.private_erasure_pending()
                and db.execute(
                    "SELECT 1 FROM archive_sessions WHERE owner_id=? AND token_hash=? AND expires_at>? AND unlocked_until>?",
                    (owner, token_hash, now, now),
                ).fetchone()
                is not None
            )

        if not valid():
            return False
        async with asyncio.timeout(10):
            await private_group(service.bot, owner, group)
        if not valid():
            return False
        key = SETTINGS + str(owner)
        options = _get(db, key) or {}
        _put(db, key, options | {"group": group})
        return True


def routes(access, service):
    async def preferences(request):
        actor, _, body = await access.authorize(request, protocol=PROTOCOL, fields={"section", "values"})
        owner, section, values = actor.owner_id, body["section"], body["values"]
        if not isinstance(values, dict) or not isinstance(section, str):
            raise web.HTTPBadRequest()
        repo = service.repository
        async with service.owner_lock(owner):
            access.recheck(request, actor)
            options = _get(repo.db, SETTINGS + str(owner)) or {}
            changes = {}
            if section == "load" and not values:
                return web.json_response(settings(service, owner))
            if section == "picker" and not values:
                prompts = service.group_prompts
                if len(prompts) >= 1024:
                    prompts.pop(next(iter(prompts)))
                nonce = secrets.randbelow(2**30) + 2**30
                prompts[owner] = (nonce, min(time.time() + 300, actor.expires_at), request["session"]["token_hash"])
                try:
                    async with asyncio.timeout(10):
                        await service._vault_prompt(None, repo.owner(owner), request_id=nonce)
                except Exception:
                    prompts.pop(owner, None)
                    raise web.HTTPBadGateway() from None
                access.recheck(request, actor)
                return web.json_response({"ok": True})
            if section == "history-mode" and values.keys() == {"mode", "confirmation"}:
                options["mode_epoch"] = secrets.token_hex(16)
                if (
                    values["mode"] == "ordinary"
                    and isinstance(values["confirmation"], str)
                    and re.fullmatch(r"[a-f0-9]{64}", values["confirmation"])
                ):
                    options["ordinary"] = values["confirmation"]
                elif values == {"mode": "vault", "confirmation": None}:
                    options.pop("ordinary", None)
                else:
                    raise web.HTTPBadRequest()
                access.ordinary.clear(owner)
            elif section == "read" and values.keys() == {"read_mode", "selected"}:
                selected = values["selected"]
                if (
                    values["read_mode"] not in ("all", "none", "selected")
                    or not isinstance(selected, list)
                    or len(selected) > 256
                    or any(type(chat) is not int or not 0 < chat < 2**52 for chat in selected)
                ):
                    raise web.HTTPBadRequest()
                changes = {"read_mode": values["read_mode"]}
                options.update(read=True, selected=sorted(set(selected)))
            elif section == "notices" and values.keys() in (_NOTICES, _NOTICES | {"notify_comparison"}):
                if "notify_comparison" in values:
                    comparison = values.pop("notify_comparison")
                    if type(comparison) is not bool:
                        raise web.HTTPBadRequest()
                    options["notify_comparison"] = comparison
                if not isinstance(values["timezone_name"], str) or len(values["timezone_name"]) > 128:
                    raise web.HTTPBadRequest()
                changes = values
                options["notices"] = True
            elif section == "words" and values.keys() == _WORDS:
                changes = values
            elif section == "group" and values.keys() == {"group"}:
                group = values["group"]
                if group is not None:
                    if type(group) is not int or not -(2**52) < group < 0:
                        raise web.HTTPBadRequest()
                    try:
                        async with asyncio.timeout(10):
                            await private_group(service.bot, owner, group)
                    except Exception:
                        raise web.HTTPBadRequest() from None
                service.group_prompts.pop(owner, None)
                options["group"] = group
            else:
                raise web.HTTPBadRequest()
            access.recheck(request, actor)
            if changes:
                try:
                    repo.update_owner(owner, changes)
                except ValueError:
                    raise web.HTTPBadRequest() from None
            _put(repo.db, SETTINGS + str(owner), options)
            if section == "notices" and access.ordinary is not None:
                access.ordinary.clear_previews(owner)
            return web.json_response(settings(service, owner))

    return [web.post(PREFIX, preferences)]


def _exists(runtime, vault, record):
    now = int(time.time())
    return (
        runtime.db.execute(
            """SELECT 1 FROM private_vault_records_v2 r JOIN private_vault_live_history h
        USING(vault_id,record_id) WHERE vault_id=? AND record_id=? AND (expires_at IS NULL OR expires_at>?)
        AND (retained=1 OR context_until>?)""",
            (vault, record, now, now),
        ).fetchone()
        is not None
    )


async def cleanup_copies(service):
    db = service.repository.db
    cursor = ""
    while not service.stopping.is_set():
        try:
            rows = db.execute(
                "SELECT key,value FROM state WHERE key GLOB ? AND key>? ORDER BY key LIMIT 64", (COPY + "*", cursor)
            ).fetchall()
            for key, raw in rows:
                cursor = key
                vault, record, group, message = json.loads(raw)
                if _exists(service.vault_runtime, vault, record):
                    continue
                try:
                    async with asyncio.timeout(8):
                        await service.bot.delete_message(group, message)
                except Exception:
                    _LOG.warning("vault_action code=cleanup_unconfirmed")
                    continue
                with db:
                    db.execute("DELETE FROM state WHERE key=? AND value=?", (key, raw))
            if len(rows) < 64:
                cursor = ""
        except Exception:
            _LOG.warning("vault_action code=cleanup_unavailable")
        await service._idle(1 if cursor else 15)


async def _copy(service, check, owner, chat, group, item):
    db = service.repository.db
    key = f"{TOPIC}{owner}/{group}/{chat}"
    async with service.owner_lock(owner):
        check()
        await private_group(service.bot, owner, group)
        check()
        topic = _get(db, key)
        if topic is None:
            # Unknown topic creation must not result in a duplicate after restart.
            _put(db, key, "pending")
            created = await service.bot.create_forum_topic(group, name=item["title"][:128] or str(chat))
            topic = created.message_thread_id
            if type(topic) is not int or topic <= 0:
                return
            _put(db, key, topic)
        if type(topic) is not int:
            return
        await private_group(service.bot, owner, group)
        check()
        for part in item["payload"]["media"]:
            if part["kind"] == "live_photo":
                continue
            check()
            sent = await service._send_file(group, part | {"local_path": None}, topic_id=topic)
            yield group, sent.message_id


async def deliver(service, records, item, authorize):
    """No replay after uncertainty. Only a fresh, accepted commit supplies a receipt."""
    if len(records) != 1 or service.vault_runtime is None:
        return
    try:
        await _deliver(service, records[0], item, authorize)
    except Exception:
        # Capture is already committed. Never report it as failed or emit payloads.
        _LOG.warning("vault_action code=delivery_unconfirmed")


async def _deliver(service, receipt, item, authorize):
    from archive.intake import CapturedDeletion
    from archive.service import quiet_delay

    ref, sender, *prior = receipt
    previous = prior[0] if prior else None
    deletion = isinstance(item, CapturedDeletion)
    owner, chat, connection = (
        (item.owner_id, item.source_chat_id, item.connection_id)
        if deletion
        else (item["owner_id"], item["source_chat_id"], item["connection_id"])
    )
    db = service.repository.db
    runtime = service.vault_runtime
    options = settings(service, owner)

    def check():
        authorize(sender)
        current = runtime.store.paired_status(owner)
        if (
            service.stopping.is_set()
            or not current
            or not current.capture_enabled
            or (current.vault_id, current.key_epoch, current.consent_epoch)
            != (ref.vault_id, ref.key_epoch, ref.consent_epoch)
            or not _exists(runtime, ref.vault_id, ref.record_id)
            or options != settings(service, owner)
            or db.execute(
                "SELECT 1 FROM archive_chats WHERE owner_id=? AND telegram_id=? AND excluded=1", (owner, chat)
            ).fetchone()
        ):
            raise VaultAccessDenied("Delivery no longer authorized")
        with runtime.witness.fence(expected=runtime.head()) as head:
            head.require_applied(runtime.db, runtime.author_key)

    profile = service.repository.owner(owner)
    muted = db.execute(
        "SELECT 1 FROM archive_chats WHERE owner_id=? AND telegram_id=? AND muted=1", (owner, chat)
    ).fetchone()
    payload = {} if deletion else item["payload"]
    incoming = not deletion and not item["outgoing"]
    words = (
        keyword_matches(payload["body"], options["keywords"], options["exclusions"], options["whole_words"])
        if incoming
        else []
    )
    notices = []
    if deletion and options["notify_deletes"]:
        notices.append("ARCHIVE_SERVICE_MESSAGE_DELETED")
    if not deletion and item["edited_update"] and options["notify_edits"]:
        notices.append("ARCHIVE_SERVICE_MESSAGE_EDITED")
    if words and options["notify_keywords"]:
        notices.append("ARCHIVE_SERVICE_KEYWORD_MATCH")
    if payload.get("ephemeral") or payload.get("protected"):
        notices.append(
            "ARCHIVE_SERVICE_EPHEMERAL" if payload.get("ephemeral") else "ARCHIVE_SERVICE_PROTECTED_ATTACHMENT"
        )

    before = None
    if options["ordinary"] and options["notify_enabled"] and options["notify_edits"] and options["notify_comparison"]:
        cache = getattr(service, "history_cache", None)
        if cache is not None and not options["hide_content"] and not deletion:
            check()
            before = cache.observe_edit(owner, ref, previous, payload["body"], int(time.time()))

    async def perform(action):
        try:
            async with asyncio.timeout(12):
                await action()
        except Exception:
            _LOG.warning("vault_action code=action_unconfirmed")

    def track(group, message):
        _put(db, f"{COPY}{group}/{message}", [ref.vault_id, ref.record_id, group, message])

    async def notify():
        check()
        title = item.title if deletion else item["title"]
        labels = " · ".join(T.text(key, profile["language"]) for key in notices)
        text = T.text("ARCHIVE_SERVICE_NOTIFICATION_HEADER", profile["language"]).format(
            title=html.escape(labels), chat=html.escape(title)
        )
        if not options["hide_content"] and not deletion:
            current = html.escape(payload["body"][:500])
            if item["edited_update"] and options["notify_comparison"]:
                missing = T.text("ARCHIVE_SERVICE_PREVIOUS_MISSING", profile["language"])
                current = T.text("ARCHIVE_SERVICE_EDIT_COMPARISON", profile["language"]).format(
                    before=html.escape(before) if before is not None else html.escape(missing),
                    after=current or T.text("ARCHIVE_SERVICE_EMPTY_PREVIEW", profile["language"]),
                )
            text += "\n\n" + current
        sent = await service.bot.send_message(
            owner,
            text,
            parse_mode="HTML",
            reply_markup=service.web_button(T.text("ARCHIVE_SERVICE_OPEN_ARCHIVE", profile["language"])),
            protect_content=True,
        )
        track(owner, sent.message_id)

    async def read():
        check()
        business = await service.bot.get_business_connection(connection)
        if (
            business.id == connection
            and business.user.id == owner
            and business.is_enabled
            and business.rights
            and business.rights.can_read_messages
        ):
            check()
            await service.bot.read_business_message(
                business_connection_id=connection, chat_id=chat, message_id=item["telegram_id"]
            )

    async def copy():
        async for group, message in _copy(service, check, owner, chat, options["group"], item):
            track(group, message)

    if options["notify_enabled"] and notices and not muted and not quiet_delay(profile):
        await perform(notify)
    if (
        incoming
        and not item["edited_update"]
        and (options["read_mode"] == "all" or (options["read_mode"] == "selected" and chat in options["selected"]))
    ):
        await perform(read)
    if (
        options["group"]
        and payload.get("media")
        and not item["edited_update"]
        and not payload["protected"]
        and not payload["ephemeral"]
    ):
        await perform(copy)
