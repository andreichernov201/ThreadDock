"""Authenticated account controls shared by the Telegram archive and downloader."""

import secrets

from aiohttp import web

from archive.account_actions import forget_settings
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_http_access import vault_operation
from archive.private_vault_owner_erasure_http import ClearVaultContext
from prototypes.private_vault.owner_erasure import owner_reset_selection, retirement_receipt
from services.processes import remove_directory
from storage.downloader_privacy import JOBS, erase_downloads

PROTOCOL = "threaddock.privacy.v1"
PREFIX = "/api/private-vault/v2/privacy"
PENDING = "privacy_erase/"
HISTORY_TRANSFER = "privacy_history_transfer/"


def exclusions(service, owner, chat=None, exclude=None):
    db = service.repository.db
    if chat is not None:
        if type(chat) is not int or not 0 < chat < 2**52 or type(exclude) is not bool:
            raise web.HTTPBadRequest()
        with db:
            db.execute("UPDATE archive_chats SET excluded=? WHERE owner_id=? AND telegram_id=?", (exclude, owner, chat))
            if exclude:
                db.execute(
                    """INSERT OR IGNORE INTO archive_chats(owner_id,connection_id,telegram_id,title,excluded)
                    VALUES(?,'',?,'',1)""",
                    (owner, chat),
                )
            else:
                db.execute(
                    "DELETE FROM archive_chats WHERE owner_id=? AND connection_id='' AND telegram_id=?", (owner, chat)
                )
        for event in service._vault_connections_in_flight.get(owner, ()):
            event.set()
        service._ingress.invalidate_vault_connection(owner)
    return [
        r[0]
        for r in db.execute(
            "SELECT DISTINCT telegram_id FROM archive_chats WHERE owner_id=? AND excluded=1 ORDER BY telegram_id",
            (owner,),
        )
    ]


def require_idle(runtime, owner):
    try:
        if guard := getattr(runtime, "assert_no_history_stages", None):
            guard()
    except VaultAccessDenied:
        raise web.HTTPConflict() from None
    db = runtime.service.repository.db
    params = {"id": owner}
    if (
        runtime.service._vault_connections_in_flight
        or db.execute(f"SELECT 1 FROM jobs WHERE {JOBS} AND status IN ('running','ready','sending')", params).fetchone()
        or db.execute(
            "SELECT 1 FROM reply_jobs WHERE requester_id=? AND status IN ('queued','sending','uploading')", (owner,)
        ).fetchone()
    ):
        raise web.HTTPConflict()


def finish_erasure(runtime, owner):
    """Repeatable after a crash. Never recreate the user or drop an existing opt-out."""
    if guard := getattr(runtime, "assert_no_history_stages", None):
        guard()
    service = runtime.service
    db = service.repository.db
    sealed = runtime.db
    row = sealed.execute(
        "SELECT vault_id,key_epoch,capture_enabled FROM private_vaults WHERE owner_id=?", (owner,)
    ).fetchone()
    if row:
        vault, epoch, enabled = row
        if enabled or sealed.execute("SELECT 1 FROM private_vault_records_v2 WHERE vault_id=?", (vault,)).fetchone():
            raise VaultAccessDenied("Erasure has not completed")
        with sealed:
            if epoch:
                with runtime.witness.fence(expected=runtime.head()) as head:
                    reset = head.reset_for(vault)
                current = owner_reset_selection(sealed, owner, runtime.author_key)
                if not reset or reset.selection.next_epoch != current.consent_epoch:
                    raise VaultAccessDenied("Missing owner reset")
                sealed.execute(
                    "INSERT INTO private_vault_retired VALUES(?,?)",
                    (vault, retirement_receipt(reset.selection, runtime.author_key)),
                )
            sealed.execute("DELETE FROM private_vault_challenges WHERE owner_id=?", (owner,))
            sealed.execute("DELETE FROM private_vault_record_exclusions WHERE vault_id=?", (vault,))
            sealed.execute("DELETE FROM private_vaults WHERE owner_id=?", (owner,))

    with db:
        forget_settings(db, owner)
        erase_downloads(db, owner, service.database.data_root)
        db.execute("DELETE FROM archive_search WHERE owner_id=?", (owner,))
        db.execute("DELETE FROM archive_owners WHERE owner_id=?", (owner,))
    service.cleanup_owner_blobs(owner)
    for root in (service.exports, service.uploads):
        path = root / str(owner)
        if path.exists():
            remove_directory(path, root)
    with db:
        db.execute("DELETE FROM state WHERE key IN (?,?)", (PENDING + str(owner), HISTORY_TRANSFER + str(owner)))


def recover_erasures(runtime):
    db = runtime.service.repository.db
    for (key,) in db.execute("SELECT key FROM state WHERE key GLOB 'privacy_erase/*'").fetchall():
        finish_erasure(runtime, int(key.removeprefix(PENDING)))


def privacy_routes(access, runtime):
    plans = {}
    service = runtime.service

    async def chats(request):
        actor, _, body = await access.authorize(request, protocol=PROTOCOL, fields={"chat", "exclude"})
        access.recheck(request, actor)
        if body["chat"] is None and body["exclude"] is not None:
            raise web.HTTPBadRequest()
        return web.json_response({"chats": exclusions(service, actor.owner_id, body["chat"], body["exclude"])})

    async def prepare(request):
        actor, now, _ = await access.authorize(request, protocol=PROTOCOL, fields=set())
        require_idle(runtime, actor.owner_id)
        for token in list(plans):
            if plans[token][1] <= now:
                del plans[token]
        row = runtime.db.execute(
            "SELECT vault_id,key_epoch,consent_epoch FROM private_vaults WHERE owner_id=?", (actor.owner_id,)
        ).fetchone()
        challenge = None
        if row and row[1]:
            with vault_operation():
                challenge = runtime.clear.prepare(actor, ClearVaultContext(*row), now=now).confirmation
        token = secrets.token_hex(24)
        plans[token] = (actor.session_hash, min(now + 60, actor.expires_at), actor.owner_id, row, challenge)
        return web.json_response({"confirmation": token})

    async def confirm(request):
        actor, _, body = await access.authorize(request, protocol=PROTOCOL, fields={"confirmation", "action"})
        owner = actor.owner_id
        token = body["confirmation"]
        if not isinstance(token, str) or body["action"] != "delete-account":
            raise web.HTTPBadRequest()
        async with service.owner_lock(owner):
            now = access.recheck(request, actor)
            plan = plans.get(token)
            if not plan or plan[0] != actor.session_hash or plan[1] <= now or plan[2] != owner:
                raise web.HTTPForbidden()
            if request.transport is None or request.transport.is_closing():
                raise web.HTTPServiceUnavailable()
            require_idle(runtime, owner)
            row = runtime.db.execute(
                "SELECT vault_id,key_epoch,consent_epoch FROM private_vaults WHERE owner_id=?", (owner,)
            ).fetchone()
            if row != plan[3]:
                raise web.HTTPConflict()
            del plans[token]
            if access.ordinary:
                access.ordinary.clear(owner)
            with vault_operation():
                if plan[4]:
                    runtime.clear.confirm(actor, plan[4], now=now)
                else:
                    runtime.erase("expiry-through")
                db = service.repository.db
                with db:
                    db.execute("INSERT INTO state VALUES(?, '1')", (PENDING + str(owner),))
                finish_erasure(runtime, owner)
        return web.json_response({"deleted": True})

    return [
        web.post(PREFIX + "/chats", chats),
        web.post(PREFIX + "/prepare", prepare),
        web.post(PREFIX + "/confirm", confirm),
    ]
