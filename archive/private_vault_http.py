"""Explicitly injected, single-recipient Private Vault HTTP boundary."""

import asyncio
import base64
import json
import re
import secrets
import time
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from aiohttp import web

from archive.private_vault_enrollment import (
    KeyChallenge,
    VaultAccessDenied,
    VaultEnrollment,
    VaultState,
    VerifiedVaultSession,
)
from archive.request_limits import RequestLimits
from archive.sessions import current_owner
from archive.telegram_identity import TelegramEnvironment, TelegramIdentityError, verify_telegram_identity

if TYPE_CHECKING:
    from archive.repository import ArchiveRepository

PROTOCOL = "threaddock.private-vault.enrollment.single.v1"
PREFIX = "/api/private-vault/v1"
MAX_INIT_DATA = 16_384
MAX_BODY = 24 * 1024
MAX_CHALLENGE = 8192
BODY_TIMEOUT = 5
OWNER_BURST = 12


class RecipientKind(StrEnum):
    AGE_PQ = "age-pq-v1"
    HPKE_X25519 = "hpke-x25519-v1"

    def accepts(self, value: object) -> bool:
        pattern = {
            RecipientKind.AGE_PQ: r"age1pq1[023456789acdefghjklmnpqrstuvwxyz]{1952}",
            RecipientKind.HPKE_X25519: r"hpke-x25519-v1:[0-9A-Za-z_-]{43}",
        }[self]
        if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
            return False
        if self is RecipientKind.HPKE_X25519:
            encoded = value.split(":", 1)[1].encode("ascii")
            value_bytes = base64.urlsafe_b64decode(encoded + b"=")
            return base64.urlsafe_b64encode(value_bytes).rstrip(b"=") == encoded
        # The selected sealer also validates the actual key, not just its wire format.
        return True


@dataclass(frozen=True, slots=True)
class PrivateVaultWeb:
    """Trusted wiring for a separate, inactive rehearsal store; never inferred from config."""

    enrollment: VaultEnrollment
    recipient_kind: RecipientKind

    def __post_init__(self) -> None:
        if not isinstance(self.enrollment, VaultEnrollment) or not isinstance(self.recipient_kind, RecipientKind):
            raise ValueError("A single Private Vault recipient kind is required")


class _SessionScopes:
    """Map hashed archive sessions to volatile proof scopes. No old scope is revived."""

    def __init__(self, *, capacity: int = 4096):
        self._capacity = capacity
        self._scopes: dict[str, tuple[str, int]] = {}

    def get(self, token_hash: str, expires_at: int, now: int) -> str:
        if scope := self._scopes.get(token_hash):
            if scope[1] > now:
                return scope[0]
            self.drop(token_hash)
        if len(self._scopes) >= self._capacity:
            self._scopes = {token: item for token, item in self._scopes.items() if item[1] > now}
            if len(self._scopes) >= self._capacity:
                raise web.HTTPTooManyRequests(headers={"Retry-After": "30"})
        proof_scope = secrets.token_hex(32)
        self._scopes[token_hash] = (proof_scope, expires_at)
        return proof_scope

    def drop(self, token_hash: str) -> None:
        self._scopes.pop(token_hash, None)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _not_an_integer(_: str) -> None:
    raise ValueError


async def _read_body(request: web.Request, fields: set[str]) -> dict:
    if request.content_type != "application/json" or request.query_string:
        raise web.HTTPBadRequest()
    if request.content_length is not None and request.content_length > MAX_BODY:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=request.content_length)
    try:
        async with asyncio.timeout(BODY_TIMEOUT):
            data = bytearray()
            async for chunk in request.content.iter_chunked(4096):
                size = len(data) + len(chunk)
                if size > MAX_BODY:
                    raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=size)
                data.extend(chunk)
            body = json.loads(
                data.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_float=_not_an_integer,
                parse_constant=_not_an_integer,
            )
    except TimeoutError:
        raise web.HTTPRequestTimeout() from None
    except (ValueError, RecursionError):
        raise web.HTTPBadRequest() from None
    if not isinstance(body, dict) or set(body) != fields | {"protocol", "init_data"} or body["protocol"] != PROTOCOL:
        raise web.HTTPBadRequest()
    raw = body["init_data"]
    if not isinstance(raw, str) or not 1 <= len(raw) <= MAX_INIT_DATA or not raw.isascii():
        raise web.HTTPBadRequest()
    return body


class PrivateVaultHTTP:
    def __init__(self, wiring: PrivateVaultWeb, repository: "ArchiveRepository", *, bot_id: int):
        if type(bot_id) is not int or not 0 < bot_id < 2**52:
            raise ValueError("A trusted Telegram bot ID is required")
        self._repository = repository
        self._bot_id = bot_id
        self._enrollment = wiring.enrollment
        self._recipient_kind = wiring.recipient_kind
        self._all_requests = RequestLimits(capacity=30, per_minute=90, max_keys=1)
        self._owner_requests = RequestLimits(capacity=OWNER_BURST, per_minute=12)
        self._scopes = _SessionScopes()

    def revoke(self, token_hash: str) -> None:
        self._scopes.drop(token_hash)

    def routes(self) -> list[web.RouteDef]:
        return [
            web.post(f"{PREFIX}/status", self.status),
            web.post(f"{PREFIX}/enrollment/begin", self.begin_enrollment),
            web.post(f"{PREFIX}/recovery/begin", self.begin_recovery),
            web.post(f"{PREFIX}/proof/confirm", self.confirm),
            web.post(f"{PREFIX}/capture", self.capture),
        ]

    async def _authorize(self, request: web.Request, fields: set[str]) -> tuple[VerifiedVaultSession, int, dict]:
        initial = current_owner(request, self._repository)
        owner_id = initial["owner_id"]
        delay = self._all_requests.retry_after(0) or self._owner_requests.retry_after(owner_id)
        if delay:
            raise web.HTTPTooManyRequests(headers={"Retry-After": str(delay)})
        body = await _read_body(request, fields)
        owner = current_owner(request, self._repository)
        if owner["owner_id"] != owner_id:
            raise web.HTTPUnauthorized()
        try:
            identity = verify_telegram_identity(
                body.pop("init_data"), bot_id=self._bot_id, environment=TelegramEnvironment.PRODUCTION
            )
        except TelegramIdentityError:
            raise web.HTTPUnauthorized() from None
        if (
            identity.owner_id != owner_id
            or identity.bot_id != self._bot_id
            or identity.environment is not TelegramEnvironment.PRODUCTION
        ):
            raise web.HTTPUnauthorized()
        owner = current_owner(request, self._repository)
        if owner["owner_id"] != owner_id:
            raise web.HTTPUnauthorized()
        now = int(time.time())
        session = request["session"]
        expires_at = int(session["expires_at"])
        if owner["pin_hash"]:
            expires_at = min(expires_at, int(session["unlocked_until"]))
        if expires_at <= now:
            raise web.HTTPUnauthorized()
        scope = self._scopes.get(session["token_hash"], int(session["expires_at"]), now)
        return VerifiedVaultSession(owner_id, scope, expires_at), now, body

    def _reply(self, **payload: object) -> web.Response:
        return web.json_response({"protocol": PROTOCOL, "recipient_kind": self._recipient_kind.value, **payload})

    def _current(self, actor: VerifiedVaultSession, now: int) -> VaultState | None:
        try:
            state = self._enrollment.status(actor, now=now)
        except VaultAccessDenied:
            raise web.HTTPForbidden() from None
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
        actor, now, _ = await self._authorize(request, set())
        return self._state_reply(self._current(actor, now))

    async def begin_enrollment(self, request: web.Request) -> web.Response:
        actor, now, body = await self._authorize(request, {"recipient"})
        if not self._recipient_kind.accepts(body["recipient"]):
            raise web.HTTPBadRequest()
        try:
            challenge = self._enrollment.begin_enrollment(actor, body["recipient"], now=now)
        except VaultAccessDenied:
            raise web.HTTPForbidden() from None
        return self._challenge_reply(request, challenge)

    async def begin_recovery(self, request: web.Request) -> web.Response:
        actor, now, _ = await self._authorize(request, set())
        self._current(actor, now)
        try:
            challenge = self._enrollment.begin_recovery(actor, now=now)
        except VaultAccessDenied:
            raise web.HTTPForbidden() from None
        return self._challenge_reply(request, challenge)

    def _challenge_reply(self, request: web.Request, challenge: KeyChallenge) -> web.Response:
        owner = current_owner(request, self._repository)
        if owner["owner_id"] != challenge.ref.owner_id or challenge.ref.expires_at <= time.time():
            raise web.HTTPUnauthorized()
        if not isinstance(challenge.ciphertext, bytes) or not 1 <= len(challenge.ciphertext) <= MAX_CHALLENGE:
            raise web.HTTPServiceUnavailable()
        return self._reply(ref=asdict(challenge.ref), ciphertext=base64.b64encode(challenge.ciphertext).decode("ascii"))

    async def confirm(self, request: web.Request) -> web.Response:
        actor, now, body = await self._authorize(request, {"challenge_id", "purpose", "answer"})
        self._current(actor, now)
        try:
            proof = self._enrollment.confirm(actor, body["challenge_id"], body["purpose"], body["answer"], now=now)
        except VaultAccessDenied:
            raise web.HTTPForbidden() from None
        return self._reply(proof=asdict(proof))

    async def capture(self, request: web.Request) -> web.Response:
        actor, now, body = await self._authorize(
            request, {"expected_epoch", "enabled", "retention_seconds", "proof_id"}
        )
        enabled, proof_id, retention = body["enabled"], body["proof_id"], body["retention_seconds"]
        if type(enabled) is not bool or (not enabled and (proof_id is not None or retention is not None)):
            raise web.HTTPBadRequest()
        self._current(actor, now)
        try:
            state = self._enrollment.set_capture(
                actor,
                expected_epoch=body["expected_epoch"],
                enabled=enabled,
                retention_seconds=retention,
                proof_id=proof_id,
                now=now,
            )
        except VaultAccessDenied:
            raise web.HTTPForbidden() from None
        return self._state_reply(state)
