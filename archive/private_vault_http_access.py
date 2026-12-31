"""Shared, fail-closed HTTP admission for explicitly injected Private Vault protocols."""

import asyncio
import base64
import json
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from aiohttp import web

from archive import ordinary_history
from archive.auth import token_hash
from archive.private_vault_enrollment import VaultAccessDenied, VerifiedVaultSession
from archive.request_limits import RequestLimits
from archive.sessions import current_owner
from archive.telegram_identity import (
    TELEGRAM_IDENTITY_MAX_AGE,
    TelegramEnvironment,
    TelegramIdentityError,
    verify_telegram_identity,
)

if TYPE_CHECKING:
    from archive.repository import ArchiveRepository

MAX_INIT_DATA = 16_384
MAX_BODY = 24 * 1024
MAX_CHALLENGE = 8192
BODY_TIMEOUT = 5
OWNER_BURST = 12
CAPTURE_FIELDS = {"expected_epoch", "enabled", "retention_seconds", "proof_id"}


class _SessionScopes:
    """Map hashed archive sessions to volatile proof scopes. No old scope is revived."""

    def __init__(self, *, capacity: int = 4096):
        self._capacity = capacity
        self._scopes: dict[str, tuple[str, int]] = {}

    def get(self, token_hash: str, expires_at: int, now: int) -> str:
        if scope := self._scopes.get(token_hash):
            if scope[1] > now:
                self._scopes[token_hash] = (scope[0], expires_at)
                return scope[0]
            self.drop(token_hash)
        if len(self._scopes) >= self._capacity:
            self._scopes = {token: item for token, item in self._scopes.items() if item[1] > now}
            if len(self._scopes) >= self._capacity:
                raise web.HTTPTooManyRequests(headers={"Retry-After": "30"})
        proof_scope = secrets.token_hex(32)
        self._scopes[token_hash] = (proof_scope, expires_at)
        return proof_scope

    def matches(self, token_hash: str, proof_scope: str, now: int) -> bool:
        item = self._scopes.get(token_hash)
        return item is not None and item[0] == proof_scope and item[1] > now

    def drop(self, token_hash: str) -> None:
        self._scopes.pop(token_hash, None)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _not_an_integer(_: str) -> None:
    raise ValueError


async def _read_body(request: web.Request, *, protocol: str, fields: set[str]) -> dict:
    from archive.private_thumbnail import FORMAT, PREPARE_PATH

    if protocol == FORMAT and request.path == PREPARE_PATH:
        limit = 48 * 1024  # Bounded sealed preview plus signed Telegram identity.
    else:
        limit = ordinary_history.MAX_BYTES if protocol == ordinary_history.PROTOCOL else MAX_BODY
    if request.content_type != "application/json" or request.query_string:
        raise web.HTTPBadRequest()
    if request.content_length is not None and request.content_length > limit:
        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=request.content_length)
    try:
        async with asyncio.timeout(BODY_TIMEOUT):
            data = bytearray()
            async for chunk in request.content.iter_chunked(4096):
                size = len(data) + len(chunk)
                if size > limit:
                    raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=size)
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
    if not isinstance(body, dict) or set(body) != fields | {"protocol", "init_data"} or body["protocol"] != protocol:
        raise web.HTTPBadRequest()
    raw = body["init_data"]
    if not isinstance(raw, str) or not 1 <= len(raw) <= MAX_INIT_DATA or not raw.isascii():
        raise web.HTTPBadRequest()
    return body


class PrivateVaultHTTPAccess:
    """One limit and proof-scope authority for the application's private routes."""

    def __init__(
        self,
        repository: "ArchiveRepository",
        *,
        bot_id: int,
        account_mode: bool = False,
        admit: Callable[[int], None] | None = None,
        recheck: Callable[[int], None] | None = None,
    ):
        if type(bot_id) is not int or not 0 < bot_id < 2**52:
            raise ValueError("A trusted Telegram bot ID is required")
        self.account_mode = account_mode
        self.ordinary = ordinary_history.OrdinaryHistory(repository) if account_mode else None
        # A stats refresh verifies both ends of a revision and a tab switch can
        # concurrently verify the feed. Keep this cheap owner-scoped check responsive.
        self._activity_requests = RequestLimits(capacity=8, per_minute=24)
        self._cache_requests = RequestLimits(capacity=12, per_minute=24)
        self._repository = repository
        self._bot_id = bot_id
        self._admit = admit
        self._recheck = recheck
        self._all_requests = RequestLimits(capacity=30, per_minute=90, max_keys=1)
        self._owner_requests = RequestLimits(capacity=OWNER_BURST, per_minute=12)
        # Preview misses must not consume the feed, playback or unlock budget.
        self._preview_global = RequestLimits(capacity=24, per_minute=120, max_keys=1)
        self._preview_owner = RequestLimits(capacity=8, per_minute=60)
        self._view_requests = RequestLimits(capacity=16, per_minute=30) if account_mode else None
        self._account_requests = RequestLimits(capacity=6, per_minute=12)
        self._settings_requests = RequestLimits(capacity=8, per_minute=12) if account_mode else None
        self._history_status_requests = RequestLimits(capacity=4, per_minute=12) if account_mode else None
        self._scopes = _SessionScopes()
        self._launches: dict[str, tuple[int, str, int]] = {}

    def bind_launch(self, token: str, owner: int, assertion: str, deadline: int) -> None:
        # Only populated after both Telegram checks at login. A process restart
        # loses the extension, never the underlying archive.
        if len(self._launches) >= 4096:
            now = time.time()
            self._launches = {k: v for k, v in self._launches.items() if v[2] > now}
        if len(self._launches) < 4096:
            self._launches[token_hash(token)] = owner, token_hash(assertion), deadline

    def launch_deadline(self, session: dict, assertion: str) -> int:
        launch = self._launches.get(session["token_hash"])
        if not launch or not self.account_mode:
            return 0
        owner, digest, deadline = launch
        if owner != session["owner_id"] or not secrets.compare_digest(digest, token_hash(assertion)):
            raise web.HTTPUnauthorized()
        return deadline

    def admit_owner(self, owner_id: int) -> None:
        if self._admit is not None:
            with vault_operation():
                self._admit(owner_id)

    def revoke(self, token_hash: str) -> None:
        self._scopes.drop(token_hash)

    async def authorize(
        self, request: web.Request, *, protocol: str, fields: set[str]
    ) -> tuple[VerifiedVaultSession, int, dict]:
        initial = current_owner(request, self._repository)
        owner_id = initial["owner_id"]
        limits = self._account_requests if protocol == "threaddock.account.v1" else self._owner_requests
        if (
            self._settings_requests
            and protocol == "threaddock.account.actions.v1"
            and request.path == "/api/private-vault/v2/actions"
        ):
            limits = self._settings_requests
        if self._view_requests and protocol in {
            "threaddock.private-vault.timeline-page.v1",
            "threaddock.private-vault.timeline-delta.v1",
            "threaddock.private-vault.attachment-stream.v1",
        }:
            limits = self._view_requests
        if self.account_mode and protocol == "threaddock.account.activity.v1":
            limits = self._activity_requests
        if self.ordinary and protocol == ordinary_history.PROTOCOL:
            limits = self._cache_requests
        if (
            self._history_status_requests
            and request.path == "/api/private-vault/v2/history-transfer/status"
            and protocol == "threaddock.private-vault.history-transfer.v1"
            and not fields
        ):
            limits = self._history_status_requests
        if protocol == "threaddock.private-thumbnail.v1":
            delay = self._preview_global.retry_after(0) or self._preview_owner.retry_after(owner_id)
        else:
            delay = self._all_requests.retry_after(0) or limits.retry_after(owner_id)
        if delay:
            raise web.HTTPTooManyRequests(headers={"Retry-After": str(delay)})
        body = await _read_body(request, protocol=protocol, fields=fields)
        owner = current_owner(request, self._repository)
        if owner["owner_id"] != owner_id:
            raise web.HTTPUnauthorized()
        assertion = body.pop("init_data")
        deadline = self.launch_deadline(request["session"], assertion)
        request["launch_deadline"] = deadline
        if not deadline:
            try:
                identity = verify_telegram_identity(
                    assertion, bot_id=self._bot_id, environment=TelegramEnvironment.PRODUCTION
                )
            except TelegramIdentityError:
                raise web.HTTPUnauthorized() from None
            if (
                identity.owner_id != owner_id
                or identity.bot_id != self._bot_id
                or identity.environment is not TelegramEnvironment.PRODUCTION
            ):
                raise web.HTTPUnauthorized()
            deadline = identity.auth_date + TELEGRAM_IDENTITY_MAX_AGE
        owner = current_owner(request, self._repository)
        if owner["owner_id"] != owner_id:
            raise web.HTTPUnauthorized()
        now = int(time.time())
        session = request["session"]
        expires_at = min(int(session["expires_at"]), deadline)
        if owner["pin_hash"]:
            expires_at = min(expires_at, int(session["unlocked_until"]))
        if expires_at <= now:
            raise web.HTTPUnauthorized()
        self.admit_owner(owner_id)
        scope = self._scopes.get(session["token_hash"], int(session["expires_at"]), now)
        return VerifiedVaultSession(owner_id, scope, expires_at), now, body

    def ordinary_mode(self, owner_id):
        from archive import account_actions

        return account_actions.timeline_mode(self._repository.db, owner_id)

    def recheck(self, request: web.Request, actor: VerifiedVaultSession) -> int:
        owner = current_owner(request, self._repository)
        now = int(time.time())
        if (
            owner["owner_id"] != actor.owner_id
            or actor.expires_at <= now
            or not self._scopes.matches(request["session"]["token_hash"], actor.session_hash, now)
        ):
            raise web.HTTPUnauthorized()
        if self._recheck is not None:
            with vault_operation():
                self._recheck(actor.owner_id)
        return now


PRIVATE_VAULT_HTTP_ACCESS = web.AppKey("private_vault_http_access", PrivateVaultHTTPAccess)


@contextmanager
def vault_operation() -> Iterator[None]:
    """Use the same public error in every vault protocol for a denied state or proof."""
    try:
        yield
    except VaultAccessDenied:
        raise web.HTTPForbidden() from None


def challenge_base64(ciphertext: bytes) -> str:
    if not isinstance(ciphertext, bytes) or not 1 <= len(ciphertext) <= MAX_CHALLENGE:
        raise web.HTTPServiceUnavailable()
    return base64.b64encode(ciphertext).decode("ascii")


def capture_command(body: dict) -> dict:
    enabled, proof_id, retention = body["enabled"], body["proof_id"], body["retention_seconds"]
    if type(enabled) is not bool or (not enabled and (proof_id is not None or retention is not None)):
        raise web.HTTPBadRequest()
    return {field: body[field] for field in CAPTURE_FIELDS}
