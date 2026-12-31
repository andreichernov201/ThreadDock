"""Optional two-step interface for erasing selected saved private records."""

from dataclasses import dataclass
from typing import Protocol

from aiohttp import web

from archive.private_vault import MAX_SELECTED_RECORDS, OPAQUE_ID
from archive.private_vault_enrollment import VerifiedVaultSession
from archive.private_vault_http_access import PrivateVaultHTTPAccess, vault_operation
from archive.private_vault_owner_erasure_http import ClearVaultContext

PROTOCOL = "threaddock.private-vault.erase-selected-records.v1"
PREFIX = "/api/private-vault/v2/erase-selected-records"
ACTION = "erase-selected-saved-records"


def selected_record_ids(values: object) -> tuple[str, ...]:
    if (
        not isinstance(values, list)
        or not 1 <= len(values) <= MAX_SELECTED_RECORDS
        or not all(isinstance(value, str) and OPAQUE_ID.fullmatch(value) for value in values)
        or len(set(values)) != len(values)
    ):
        raise ValueError("Invalid private erasure selection")
    return tuple(sorted(values))


@dataclass(frozen=True, slots=True, repr=False)
class RecordErasureConfirmation:
    confirmation: str
    expires_at: int
    records: int
    attachments: int


class RecordErasureRequests(Protocol):
    def prepare_records(
        self, actor: VerifiedVaultSession, context: ClearVaultContext, records: tuple[str, ...], *, now: int
    ) -> RecordErasureConfirmation: ...

    def confirm_records(self, actor: VerifiedVaultSession, confirmation: str, *, now: int) -> str: ...


def private_vault_record_erasure_routes(
    access: PrivateVaultHTTPAccess, requests: RecordErasureRequests
) -> list[web.RouteDef]:
    def reply(*, status: int = 200, **body: object) -> web.Response:
        return web.json_response({"protocol": PROTOCOL, **body}, status=status, headers={"Cache-Control": "no-store"})

    async def prepare(request: web.Request) -> web.Response:
        actor, _, body = await access.authorize(
            request, protocol=PROTOCOL, fields={"vault_id", "key_epoch", "consent_epoch", "records"}
        )
        try:
            context = ClearVaultContext(body["vault_id"], body["key_epoch"], body["consent_epoch"])
            records = selected_record_ids(body["records"])
        except (TypeError, ValueError):
            raise web.HTTPBadRequest() from None
        now = access.recheck(request, actor)
        with vault_operation():
            challenge = requests.prepare_records(actor, context, records, now=now)
        return reply(
            confirmation=challenge.confirmation,
            expires_at=challenge.expires_at,
            action=ACTION,
            records=challenge.records,
            attachments=challenge.attachments,
        )

    async def confirm(request: web.Request) -> web.Response:
        actor, _, body = await access.authorize(request, protocol=PROTOCOL, fields={"action", "confirmation"})
        confirmation = body["confirmation"]
        if body["action"] != ACTION or not isinstance(confirmation, str) or not OPAQUE_ID.fullmatch(confirmation):
            raise web.HTTPBadRequest()
        if request.transport is None or request.transport.is_closing():
            raise web.HTTPServiceUnavailable()
        now = access.recheck(request, actor)
        with vault_operation():
            operation_id = requests.confirm_records(actor, confirmation, now=now)
        return reply(status=202, state="requested", operation_id=operation_id)

    return [web.post(f"{PREFIX}/prepare", prepare), web.post(f"{PREFIX}/confirm", confirm)]


ATTACHMENT_PROTOCOL = "threaddock.private-vault.erase-attachment.v1"
ATTACHMENT_PREFIX = "/api/private-vault/v2/erase-attachment"
ATTACHMENT_ACTION = "erase-selected-attachment"


def private_vault_attachment_erasure_routes(access: PrivateVaultHTTPAccess, requests) -> list[web.RouteDef]:
    def reply(*, status: int = 200, **body: object) -> web.Response:
        return web.json_response(
            {"protocol": ATTACHMENT_PROTOCOL, **body}, status=status, headers={"Cache-Control": "no-store"}
        )

    async def prepare(request):
        actor, _, body = await access.authorize(
            request,
            protocol=ATTACHMENT_PROTOCOL,
            fields={"vault_id", "key_epoch", "consent_epoch", "attachment_id", "remove_empty_record"},
        )
        try:
            context = ClearVaultContext(body["vault_id"], body["key_epoch"], body["consent_epoch"])
            ident, empty = body["attachment_id"], body["remove_empty_record"]
            if not isinstance(ident, str) or not OPAQUE_ID.fullmatch(ident) or type(empty) is not bool:
                raise ValueError
        except (TypeError, ValueError):
            raise web.HTTPBadRequest() from None
        now = access.recheck(request, actor)
        with vault_operation():
            challenge = requests.prepare_attachment(actor, context, ident, remove_empty_record=empty, now=now)
        return reply(
            confirmation=challenge.confirmation,
            expires_at=challenge.expires_at,
            action=ATTACHMENT_ACTION,
            records=challenge.records,
            attachments=challenge.attachments,
        )

    async def confirm(request):
        actor, _, body = await access.authorize(
            request, protocol=ATTACHMENT_PROTOCOL, fields={"action", "confirmation"}
        )
        token = body["confirmation"]
        if body["action"] != ATTACHMENT_ACTION or not isinstance(token, str) or not OPAQUE_ID.fullmatch(token):
            raise web.HTTPBadRequest()
        if request.transport is None or request.transport.is_closing():
            raise web.HTTPServiceUnavailable()
        now = access.recheck(request, actor)
        with vault_operation():
            operation = requests.confirm_attachment(actor, token, now=now)
        return reply(status=202, state="requested", operation_id=operation)

    return [web.post(f"{ATTACHMENT_PREFIX}/prepare", prepare), web.post(f"{ATTACHMENT_PREFIX}/confirm", confirm)]
