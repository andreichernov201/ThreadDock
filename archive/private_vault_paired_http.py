"""Explicitly injected HTTP transport for the paired recipient protocol."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass

from aiohttp import web

from archive.private_vault import VaultKeyPair
from archive.private_vault_enrollment import VaultState, VerifiedVaultSession
from archive.private_vault_http_access import (
    CAPTURE_FIELDS,
    PrivateVaultHTTPAccess,
    capture_command,
    challenge_base64,
    vault_operation,
)
from archive.private_vault_pairs import (
    PairAnswers,
    PairChallengePlan,
    PairedVaultEnrollment,
    SealedPairChallenge,
)

PROTOCOL = "threaddock.private-vault.enrollment.paired.v1"
PREFIX = "/api/private-vault/v2"
SEAL_TIMEOUT_SECONDS = 6.0


@dataclass(frozen=True, slots=True)
class PairedPrivateVaultWeb:
    """Trusted rehearsal wiring, never inferred from a single-key store or runtime settings."""

    enrollment: PairedVaultEnrollment
    admit: Callable[[int], None] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.enrollment, PairedVaultEnrollment):
            raise ValueError("A paired Private Vault enrollment service is required")


def _roles(value: object) -> tuple[str, str]:
    if not isinstance(value, dict) or set(value) != {"record", "attachment"}:
        raise web.HTTPBadRequest()
    record, attachment = value["record"], value["attachment"]
    if not isinstance(record, str) or not isinstance(attachment, str):
        raise web.HTTPBadRequest()
    return record, attachment


class PairedPrivateVaultHTTP:
    def __init__(self, wiring: PairedPrivateVaultWeb, access: PrivateVaultHTTPAccess):
        self._enrollment = wiring.enrollment
        self._access = access
        self._seal_task: asyncio.Task[SealedPairChallenge] | None = None

    def routes(self) -> list[web.RouteDef]:
        return [
            web.post(f"{PREFIX}/status", self.status),
            web.post(f"{PREFIX}/enrollment/begin", self.begin_enrollment),
            web.post(f"{PREFIX}/recovery/begin", self.begin_recovery),
            web.post(f"{PREFIX}/proof/confirm", self.confirm),
            web.post(f"{PREFIX}/capture", self.capture),
        ]

    @staticmethod
    def _reply(**payload: object) -> web.Response:
        return web.json_response({"protocol": PROTOCOL, **payload})

    def _state_reply(self, state: VaultState | None) -> web.Response:
        if state is None:
            return self._reply(vault=None)
        pair = state.key_pair
        return self._reply(
            vault={
                "context": {"owner_id": state.owner_id, "vault_id": state.vault_id, "key_epoch": state.key_epoch},
                "recipients": None if pair is None else {"record": pair.record_key, "attachment": pair.attachment_key},
                "consent_epoch": state.consent_epoch,
                "capture_enabled": state.capture_enabled,
                "retention_seconds": state.retention_seconds,
            }
        )

    def _seal_finished(self, task: asyncio.Task[SealedPairChallenge]) -> None:
        if self._seal_task is task:
            self._seal_task = None
        if not task.cancelled():
            # A request that stopped waiting must not produce an unobserved, potentially sensitive exception.
            task.exception()

    async def _begin(
        self, request: web.Request, actor: VerifiedVaultSession, prepare: Callable[[], PairChallengePlan]
    ) -> web.Response:
        # One off-loop seal per app and no queue. Checking and starting it do not yield.
        if self._seal_task is not None:
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "1"})
        with vault_operation():
            plan = prepare()
            task = asyncio.create_task(asyncio.to_thread(self._enrollment.seal_challenge, plan))
            self._seal_task = task
            task.add_done_callback(self._seal_finished)
            try:
                async with asyncio.timeout(SEAL_TIMEOUT_SECONDS):
                    # If the request times out or is cancelled, the busy slot lasts until the worker actually ends.
                    sealed = await asyncio.shield(task)
            except TimeoutError:
                raise web.HTTPServiceUnavailable(headers={"Retry-After": "1"}) from None

            transport = request.transport
            if transport is None or transport.is_closing():
                raise web.HTTPServiceUnavailable()
            now = self._access.recheck(request, actor)
            self._access.admit_owner(actor.owner_id)
            challenge = sealed.challenge
            scope = challenge.ref.scope
            if scope.owner_id != actor.owner_id or scope.expires_at <= now:
                raise web.HTTPUnauthorized()
            ciphertexts = {
                "record": challenge_base64(challenge.record_ciphertext),
                "attachment": challenge_base64(challenge.attachment_ciphertext),
            }
            self._enrollment.publish_challenge(actor, sealed, now=now)
        self._access.recheck(request, actor)
        return self._reply(ref=asdict(challenge.ref), ciphertexts=ciphertexts)

    async def status(self, request: web.Request) -> web.Response:
        actor, now, _ = await self._access.authorize(request, protocol=PROTOCOL, fields=set())
        with vault_operation():
            state = self._enrollment.status(actor, now=now)
        return self._state_reply(state)

    async def begin_enrollment(self, request: web.Request) -> web.Response:
        actor, now, body = await self._access.authorize(request, protocol=PROTOCOL, fields={"recipients"})
        record, attachment = _roles(body["recipients"])
        try:
            keys = VaultKeyPair(record_key=record, attachment_key=attachment)
        except ValueError:
            raise web.HTTPBadRequest() from None
        return await self._begin(request, actor, lambda: self._enrollment.prepare_enrollment(actor, keys, now=now))

    async def begin_recovery(self, request: web.Request) -> web.Response:
        actor, now, _ = await self._access.authorize(request, protocol=PROTOCOL, fields=set())
        return await self._begin(request, actor, lambda: self._enrollment.prepare_recovery(actor, now=now))

    async def confirm(self, request: web.Request) -> web.Response:
        actor, now, body = await self._access.authorize(
            request, protocol=PROTOCOL, fields={"challenge_id", "purpose", "answers"}
        )
        record, attachment = _roles(body["answers"])
        with vault_operation():
            proof = self._enrollment.confirm(
                actor, body["challenge_id"], body["purpose"], PairAnswers(record=record, attachment=attachment), now=now
            )
        return self._reply(proof=asdict(proof))

    async def capture(self, request: web.Request) -> web.Response:
        actor, now, body = await self._access.authorize(request, protocol=PROTOCOL, fields=CAPTURE_FIELDS)
        command = capture_command(body)
        with vault_operation():
            state = self._enrollment.set_capture(actor, **command, now=now)
        return self._state_reply(state)
