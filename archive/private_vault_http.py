"""Explicitly injected, single-recipient Private Vault HTTP boundary."""

from dataclasses import asdict, dataclass
from enum import StrEnum

from aiohttp import web

from archive.private_vault import PQ_RECIPIENT, hpke_public_bytes
from archive.private_vault_enrollment import (
    KeyChallenge,
    VaultEnrollment,
    VaultState,
    VerifiedVaultSession,
)
from archive.private_vault_http_access import (
    CAPTURE_FIELDS,
    PrivateVaultHTTPAccess,
    capture_command,
    challenge_base64,
    vault_operation,
)

PROTOCOL = "threaddock.private-vault.enrollment.single.v1"
PREFIX = "/api/private-vault/v1"


class RecipientKind(StrEnum):
    AGE_PQ = "age-pq-v1"
    HPKE_X25519 = "hpke-x25519-v1"

    def accepts(self, value: object) -> bool:
        if not isinstance(value, str):
            return False
        if self is RecipientKind.AGE_PQ:
            return PQ_RECIPIENT.fullmatch(value) is not None
        try:
            hpke_public_bytes(value)
        except ValueError:
            return False
        return True


@dataclass(frozen=True, slots=True)
class PrivateVaultWeb:
    """Trusted wiring for a separate, inactive rehearsal store; never inferred from config."""

    enrollment: VaultEnrollment
    recipient_kind: RecipientKind

    def __post_init__(self) -> None:
        if not isinstance(self.enrollment, VaultEnrollment) or not isinstance(self.recipient_kind, RecipientKind):
            raise ValueError("A single Private Vault recipient kind is required")


class PrivateVaultHTTP:
    def __init__(self, wiring: PrivateVaultWeb, access: PrivateVaultHTTPAccess):
        self._enrollment = wiring.enrollment
        self._recipient_kind = wiring.recipient_kind
        self._access = access

    def routes(self) -> list[web.RouteDef]:
        return [
            web.post(f"{PREFIX}/status", self.status),
            web.post(f"{PREFIX}/enrollment/begin", self.begin_enrollment),
            web.post(f"{PREFIX}/recovery/begin", self.begin_recovery),
            web.post(f"{PREFIX}/proof/confirm", self.confirm),
            web.post(f"{PREFIX}/capture", self.capture),
        ]

    def _reply(self, **payload: object) -> web.Response:
        return web.json_response({"protocol": PROTOCOL, "recipient_kind": self._recipient_kind.value, **payload})

    def _current(self, actor: VerifiedVaultSession, now: int) -> VaultState | None:
        with vault_operation():
            state = self._enrollment.status(actor, now=now)
        if state is not None and state.public_key is not None and not self._recipient_kind.accepts(state.public_key):
            raise web.HTTPForbidden()
        return state

    def _state_reply(self, state: VaultState | None) -> web.Response:
        return self._reply(
            vault=None
            if state is None
            else {
                "owner_id": state.owner_id,
                "vault_id": state.vault_id,
                "key_epoch": state.key_epoch,
                "consent_epoch": state.consent_epoch,
                "recipient": state.public_key,
                "capture_enabled": state.capture_enabled,
                "retention_seconds": state.retention_seconds,
            }
        )

    async def status(self, request: web.Request) -> web.Response:
        actor, now, _ = await self._access.authorize(request, protocol=PROTOCOL, fields=set())
        return self._state_reply(self._current(actor, now))

    async def begin_enrollment(self, request: web.Request) -> web.Response:
        actor, now, body = await self._access.authorize(request, protocol=PROTOCOL, fields={"recipient"})
        if not self._recipient_kind.accepts(body["recipient"]):
            raise web.HTTPBadRequest()
        with vault_operation():
            challenge = self._enrollment.begin_enrollment(actor, body["recipient"], now=now)
        return self._challenge_reply(request, actor, challenge)

    async def begin_recovery(self, request: web.Request) -> web.Response:
        actor, now, _ = await self._access.authorize(request, protocol=PROTOCOL, fields=set())
        self._current(actor, now)
        with vault_operation():
            challenge = self._enrollment.begin_recovery(actor, now=now)
        return self._challenge_reply(request, actor, challenge)

    def _challenge_reply(
        self, request: web.Request, actor: VerifiedVaultSession, challenge: KeyChallenge
    ) -> web.Response:
        now = self._access.recheck(request, actor)
        if challenge.ref.owner_id != actor.owner_id or challenge.ref.expires_at <= now:
            raise web.HTTPUnauthorized()
        return self._reply(ref=asdict(challenge.ref), ciphertext=challenge_base64(challenge.ciphertext))

    async def confirm(self, request: web.Request) -> web.Response:
        actor, now, body = await self._access.authorize(
            request, protocol=PROTOCOL, fields={"challenge_id", "purpose", "answer"}
        )
        self._current(actor, now)
        with vault_operation():
            proof = self._enrollment.confirm(actor, body["challenge_id"], body["purpose"], body["answer"], now=now)
        return self._reply(proof=asdict(proof))

    async def capture(self, request: web.Request) -> web.Response:
        actor, now, body = await self._access.authorize(request, protocol=PROTOCOL, fields=CAPTURE_FIELDS)
        command = capture_command(body)
        self._current(actor, now)
        with vault_operation():
            state = self._enrollment.set_capture(actor, **command, now=now)
        return self._state_reply(state)
