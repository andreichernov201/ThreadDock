"""Explicit registration for the authorized ciphertext page; no default route."""

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING

from aiohttp import web

from archive import ordinary_history
from archive.private_vault import KEY_FINGERPRINT, OPAQUE_ID, positive_integer
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_http_access import vault_operation
from archive.private_vault_read import (
    ACCOUNT_PAGE_RECORDS,
    PAGE_RECORDS,
    TIMELINE_FORMAT,
    InvalidReadCursor,
    PairedHpkeReadScope,
    ReadCursors,
    VaultCiphertextHistory,
    VaultCiphertextViews,
    page_records,
)

if TYPE_CHECKING:
    from archive.private_vault_http_access import PrivateVaultHTTPAccess

TIMELINE_PATH = "/api/private-vault/v2/timeline/page"
DELTA_PATH = "/api/private-vault/v2/timeline/delta"
DELTA_FORMAT = "threaddock.private-vault.timeline-delta.v1"


def private_vault_timeline_routes(
    access: "PrivateVaultHTTPAccess", history: VaultCiphertextHistory
) -> list[web.RouteDef]:
    return _timeline_routes(access, lambda _owner: nullcontext(history))


def private_vault_managed_timeline_routes(
    access: "PrivateVaultHTTPAccess", views: VaultCiphertextViews
) -> list[web.RouteDef]:
    """Explicit managed mount, with the same wire format and admission as the old fixture."""
    return _timeline_routes(access, views.view)


def _timeline_routes(
    access: "PrivateVaultHTTPAccess",
    open_view: Callable[[int], AbstractContextManager[VaultCiphertextHistory]],
) -> list[web.RouteDef]:
    cursors = ReadCursors()

    async def page(request: web.Request) -> web.Response:
        actor, now, body = await access.authorize(
            request, protocol=TIMELINE_FORMAT, fields={"vault_id", "key_epoch", "cursor", "limit"}
        )
        vault_id, key_epoch = body["vault_id"], body["key_epoch"]
        cursor, limit = body["cursor"], body["limit"]
        if not isinstance(vault_id, str) or not OPAQUE_ID.fullmatch(vault_id) or not positive_integer(key_epoch):
            raise web.HTTPBadRequest()
        maximum = ACCOUNT_PAGE_RECORDS if access.account_mode else PAGE_RECORDS
        if type(limit) is not int or not 1 <= limit <= maximum:
            raise web.HTTPBadRequest()
        try:
            with vault_operation(), open_view(actor.owner_id) as history:
                scope = history.scope(actor.owner_id)
                if type(scope) is not PairedHpkeReadScope or (scope.owner_id, scope.vault_id, scope.key_epoch) != (
                    actor.owner_id,
                    vault_id,
                    key_epoch,
                ):
                    raise VaultAccessDenied("Unsupported private timeline scope")
                after = cursors.after(cursor, actor, scope, now=now)
                rows = await history.read(scope, after=after, limit=limit, now=now)
                now = access.recheck(request, actor)
                if scope != history.scope(actor.owner_id):
                    raise VaultAccessDenied("Private timeline view has changed")
                records, continuation = page_records(rows, scope, after=after, limit=limit, now=now)
                next_cursor = cursors.issue(continuation, actor, scope, now=now) if continuation is not None else None
                available = (
                    history.available_attachments(scope, [row["ref"]["record_id"] for row in records], now=now)
                    if access.account_mode and hasattr(history, "available_attachments")
                    else None
                )
                erased = (
                    history.erased_attachments([row["ref"]["record_id"] for row in records])
                    if access.account_mode and hasattr(history, "erased_attachments")
                    else []
                )
        except InvalidReadCursor:
            raise web.HTTPBadRequest() from None
        return web.json_response(
            {
                "format": TIMELINE_FORMAT,
                "owner_id": scope.owner_id,
                "vault_id": scope.vault_id,
                "key_epoch": scope.key_epoch,
                "cursor": cursor,
                "next_cursor": next_cursor,
                "records": records,
                **({"erased_attachments": erased} if erased else {}),
                **({"available_attachments": available} if available is not None else {}),
                **(
                    access.ordinary.page(actor, scope, records, now)
                    if access.ordinary and request.headers.get("X-ThreadDock-Cache") == "v1"
                    else {}
                ),
            },
            headers={"Cache-Control": "no-store"},
        )

    routes = [web.post(TIMELINE_PATH, page)]
    if access.ordinary:
        delta_cursors = ReadCursors()

        async def delta(request):
            from prototypes.private_vault.timeline_index import DeltaUnavailable

            actor, now, body = await access.authorize(
                request,
                protocol=DELTA_FORMAT,
                fields={"vault_id", "key_epoch", "base_revision", "target_revision", "cursor", "limit"},
            )
            base, target, cursor, limit = (body[k] for k in ("base_revision", "target_revision", "cursor", "limit"))
            if (
                not all(isinstance(v, str) and KEY_FINGERPRINT.fullmatch(v) for v in (base, target))
                or type(limit) is not int
                or not 1 <= limit <= ACCOUNT_PAGE_RECORDS
                or not isinstance(cursor, str)
            ):
                raise web.HTTPBadRequest()
            try:
                with vault_operation(), open_view(actor.owner_id) as history:
                    scope = history.scope(actor.owner_id)
                    if (scope.owner_id, scope.vault_id, scope.key_epoch) != (
                        actor.owner_id,
                        body["vault_id"],
                        body["key_epoch"],
                    ):
                        raise VaultAccessDenied("Wrong private timeline scope")
                    if not hasattr(history, "delta"):
                        raise DeltaUnavailable()
                    mode = access.ordinary_mode(actor.owner_id)
                    bounds = history.delta_bounds(scope, mode, base, target, now=now)
                    binding = base + target
                    after = delta_cursors.after(cursor or None, actor, scope, now=now)
                    if after and not after.startswith(binding):
                        raise InvalidReadCursor()
                    after = after[len(binding) :]
                    rows = history.delta(scope, bounds, after=after, limit=limit, now=now)
                    now = access.recheck(request, actor)
                    if history.scope(actor.owner_id) != scope:
                        raise VaultAccessDenied("Private timeline scope changed")
                    # Re-evaluate the exact revision, including expiry crossed during a page.
                    history.delta_bounds(scope, access.ordinary_mode(actor.owner_id), base, target, now=now)
                    records, continuation = page_records(rows, scope, after=after, limit=limit, now=now)
                    next_cursor = (
                        delta_cursors.issue(binding + continuation, actor, scope, now=now) if continuation else None
                    )
                    erased = history.erased_attachments([row["ref"]["record_id"] for row in records])
                    available = history.available_attachments(
                        scope, [row["ref"]["record_id"] for row in records], now=now
                    )
            except (DeltaUnavailable, InvalidReadCursor):
                raise web.HTTPConflict() from None
            return web.json_response(
                {
                    "format": TIMELINE_FORMAT,
                    "owner_id": scope.owner_id,
                    "vault_id": scope.vault_id,
                    "key_epoch": scope.key_epoch,
                    "cursor": cursor,
                    "next_cursor": next_cursor,
                    "records": records,
                    "base_revision": base,
                    "target_revision": target,
                    "available_attachments": available,
                    **({"erased_attachments": erased} if erased else {}),
                    **(
                        access.ordinary.page(actor, scope, records, now)
                        if request.headers.get("X-ThreadDock-Cache") == "v1"
                        else {}
                    ),
                },
                headers={"Cache-Control": "no-store"},
            )

        routes.append(web.post(DELTA_PATH, delta))

        async def cache(request):
            actor, _, body = await access.authorize(
                request, protocol=ordinary_history.PROTOCOL, fields={"ticket", "rows"}
            )
            with vault_operation(), open_view(actor.owner_id) as history:
                scope = history.scope(actor.owner_id)
                now = access.recheck(request, actor)
                if scope.owner_id != actor.owner_id:
                    raise VaultAccessDenied("Wrong cache owner")
                access.ordinary.accept(actor, scope, body, now)
            return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})

        routes.append(web.post(ordinary_history.PATH, cache))
    return routes
