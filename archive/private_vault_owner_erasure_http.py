"""Explicit, two-step admission for clearing a paired Vault; never an active default route."""

from dataclasses import dataclass
from typing import Protocol

from aiohttp import web

from archive.private_vault import OPAQUE_ID, positive_integer
from archive.private_vault_enrollment import VerifiedVaultSession
from archive.private_vault_http_access import PrivateVaultHTTPAccess, vault_operation

PROTOCOL = "threaddock.private-vault.clear-entire-vault.v1"
PREFIX = "/api/private-vault/v2/clear-entire-vault"
ACTION = "erase-all-saved-data-and-pause"


@dataclass(frozen=True, slots=True)
class ClearVaultContext:
    vault_id: str
    key_epoch: int
    consent_epoch: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.vault_id, str)
            or not OPAQUE_ID.fullmatch(self.vault_id)
            or not positive_integer(self.key_epoch)
            or type(self.consent_epoch) is not int
            or not 0 <= self.consent_epoch < 2**53 - 1
        ):
            raise ValueError("Invalid whole-vault erasure selection")


@dataclass(frozen=True, slots=True, repr=False)
class ClearVaultConfirmation:
    confirmation: str
    expires_at: int


class ClearVaultRequests(Protocol):
    def prepare(
        self, actor: VerifiedVaultSession, context: ClearVaultContext, *, now: int
    ) -> ClearVaultConfirmation: ...

    def confirm(self, actor: VerifiedVaultSession, confirmation: str, *, now: int) -> str: ...


def private_vault_clear_routes(access: PrivateVaultHTTPAccess, requests: ClearVaultRequests) -> list[web.RouteDef]:
    def reply(*, status: int = 200, **body: object) -> web.Response:
        return web.json_response({"protocol": PROTOCOL, **body}, status=status, headers={"Cache-Control": "no-store"})

    async def prepare(request: web.Request) -> web.Response:
        actor, _, body = await access.authorize(
            request, protocol=PROTOCOL, fields={"vault_id", "key_epoch", "consent_epoch"}
        )
        try:
            context = ClearVaultContext(body["vault_id"], body["key_epoch"], body["consent_epoch"])
        except (TypeError, ValueError):
            raise web.HTTPBadRequest() from None
        now = access.recheck(request, actor)
        with vault_operation():
            challenge = requests.prepare(actor, context, now=now)
        return reply(
            confirmation=challenge.confirmation,
            expires_at=challenge.expires_at,
            action=ACTION,
            vault_id=context.vault_id,
            key_epoch=context.key_epoch,
            consent_epoch=context.consent_epoch,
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
            operation_id = requests.confirm(actor, confirmation, now=now)
            if access.ordinary:
                access.ordinary.clear(actor.owner_id)
        return reply(status=202, state="requested", operation_id=operation_id)

    return [web.post(f"{PREFIX}/prepare", prepare), web.post(f"{PREFIX}/confirm", confirm)]
