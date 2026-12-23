"""Both recipient proofs must cross the actual HTTP boundary in the same scope."""

import asyncio
import base64
import json
import os
import subprocess
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from aiohttp import ClientSession, ClientTimeout
from aiohttp.test_utils import TestClient, TestServer

from archive import private_vault_http as single
from archive import private_vault_http_access as access
from archive import private_vault_paired_http as paired
from archive import request_limits, telegram_identity
from archive.auth import hash_pin
from archive.private_vault import key_fingerprint
from archive.private_vault_enrollment import ChallengeRef
from archive.private_vault_pairs import PAIR_FORMAT, PairChallengeRef, PairedVaultEnrollment
from archive.web import create_web_app
from tests import test_private_vault_http as v1
from tests.test_private_vault_enrollment import FixtureSealer

OWNER, OTHER = v1.OWNER, v1.OTHER
PROD, TEST = telegram_identity.TelegramEnvironment.PRODUCTION, telegram_identity.TelegramEnvironment.TEST


def recipient(raw: bytes) -> str:
    return "hpke-x25519-v1:" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


KEYS = {"record": recipient(bytes(range(32))), "attachment": v1.KEY_1}
OTHER_KEYS = {"record": recipient(bytes(range(32, 64))), "attachment": v1.KEY_2}


class PairedHttpFixture(v1.HttpFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.single_client = self.client
        self.record_sealer = FixtureSealer()
        self.attachment_sealer = FixtureSealer()
        self.pair_enrollment = PairedVaultEnrollment(self.store, self.record_sealer, self.attachment_sealer)
        self.pair_wiring = paired.PairedPrivateVaultWeb(self.pair_enrollment)
        self.client = await self.pair_client(self.pair_wiring)

    async def pair_client(self, pair_wiring, *, include_single=True):
        client = TestClient(
            TestServer(
                create_web_app(
                    self.service, private_vault=self.wiring if include_single else None, paired_vault=pair_wiring
                )
            ),
            timeout=ClientTimeout(total=10),
        )
        self.addAsyncCleanup(client.close)
        async with asyncio.timeout(5):
            await client.start_server()
        return client

    def init_data(self, owner=OWNER):
        return f"synthetic-paired-identity-{owner}"

    async def pair_request(self, path, *, owner=OWNER, headers=None, raw=None, status=200, client=None, **fields):
        client = self.client if client is None else client
        if headers is None:
            headers = self.first if owner == OWNER else self.other
        body = {"init_data": self.init_data(owner) if raw is None else raw, "protocol": paired.PROTOCOL} | fields
        async with client.post(f"{paired.PREFIX}/{path}", headers=headers, json=body) as response:
            self.assertEqual(response.status, status, path)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return await response.json()

    async def start_pair(self, *, keys=KEYS, owner=OWNER, headers=None):
        challenge = await self.pair_request("enrollment/begin", owner=owner, headers=headers, recipients=keys)
        self.assertEqual(challenge["protocol"], paired.PROTOCOL)
        self.assertEqual(challenge["ref"]["scope"]["owner_id"], owner)
        self.assertEqual(challenge["ref"]["record_fingerprint"], key_fingerprint(keys["record"]))
        self.assertEqual(challenge["ref"]["attachment_fingerprint"], key_fingerprint(keys["attachment"]))
        return challenge

    def pair_fields(self, challenge):
        answers = {}
        for role, sealer in (("record", self.record_sealer), ("attachment", self.attachment_sealer)):
            payload = sealer.payloads[base64.b64decode(challenge["ciphertexts"][role], validate=True)]
            self.assertEqual(payload["format"], PAIR_FORMAT)
            self.assertEqual(payload["role"], role)
            self.assertEqual(payload["ref"], challenge["ref"])
            self.assertNotIn(payload["answer"], json.dumps(challenge))
            answers[role] = payload["answer"]
        ref = challenge["ref"]["scope"]
        return {"challenge_id": ref["challenge_id"], "purpose": ref["purpose"], "answers": answers}

    def assert_unbound(self, owner=OWNER):
        state = self.store.paired_status(owner)
        if state is not None:
            self.assertIsNone(state.public_key)
            self.assertIsNone(state.key_pair)
            self.assertFalse(state.capture_enabled)
        self.assertIsNone(self.store.paired_recipients_for_capture(owner))


class PairedHTTPTests(PairedHttpFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        def synthetic(raw, *, bot_id, environment):
            owner = {self.init_data(OWNER): OWNER, self.init_data(OTHER): OTHER}.get(raw)
            if owner is None or environment is not PROD:
                raise telegram_identity.TelegramIdentityError("Synthetic assertion not accepted")
            return telegram_identity.TelegramIdentity(bot_id, owner, int(time.time()), environment)

        self.verify = self.enterContext(patch.object(access, "verify_telegram_identity", side_effect=synthetic))

    async def test_no_default_route_and_wrong_protocol_has_no_fallback(self):
        no_vault = await self.make_client(None)
        self.assertNotIn(access.PRIVATE_VAULT_HTTP_ACCESS, no_vault.server.app)
        await self.pair_request("status", status=404, client=no_vault)
        await self.pair_request("enrollment/begin", status=404, client=self.single_client, recipients=KEYS)
        await self.pair_request("status", status=400, protocol=single.PROTOCOL)
        await self.request("status", status=400, protocol=paired.PROTOCOL)
        self.verify.assert_not_called()
        self.assertIsNone(self.store.paired_status(OWNER))
        only_pair = await self.pair_client(self.pair_wiring, include_single=False)
        await self.request("status", status=404, client=only_pair)
        self.assertIsNone((await self.pair_request("status", client=only_pair))["vault"])

    async def test_both_answers_must_match_owner_session_purpose_and_role(self):
        second = await self.login(OWNER)
        challenge = await self.start_pair()
        fields = self.pair_fields(challenge)
        answers = fields["answers"]
        self.assertNotEqual(answers["record"], answers["attachment"])
        self.assert_unbound()
        await self.pair_request("capture", status=403, **self.consent(0, fields["challenge_id"]))
        await self.pair_request("proof/confirm", status=400, **(fields | {"answers": {"record": answers["record"]}}))
        await self.pair_request("proof/confirm", status=403, **(fields | {"purpose": "recover"}))
        await self.pair_request("proof/confirm", status=403, owner=OTHER, **fields)
        await self.pair_request("proof/confirm", status=403, headers=second, **fields)
        await self.pair_request(
            "proof/confirm",
            status=403,
            **(fields | {"answers": {"record": answers["attachment"], "attachment": answers["record"]}}),
        )
        await self.pair_request(
            "proof/confirm",
            status=403,
            **(fields | {"answers": {"record": answers["record"], "attachment": answers["record"]}}),
        )
        self.assert_unbound()
        receipt = (await self.pair_request("proof/confirm", **fields))["proof"]
        self.assertEqual((await self.pair_request("proof/confirm", **fields))["proof"], receipt)
        self.assertEqual(receipt["key_epoch"], 1)
        state = (await self.pair_request("status"))["vault"]
        self.assertEqual(state["recipients"], KEYS)
        self.assertFalse(state["capture_enabled"])
        enabled = (await self.pair_request("capture", **self.consent(0, receipt["challenge_id"])))["vault"]
        self.assertTrue(enabled["capture_enabled"])
        self.assertEqual(enabled["consent_epoch"], 1)
        await self.pair_request("proof/confirm", status=403, **fields)
        self.assert_not_persisted(*answers.values(), self.init_data(), self.first["Authorization"][7:])

    async def test_v1_cannot_operate_on_pair_and_v2_cannot_operate_on_single(self):
        fields = self.pair_fields(await self.start_pair())
        await self.pair_request("proof/confirm", **fields)
        await self.request("status", status=403)
        await self.request("recovery/begin", status=403)
        await self.request("enrollment/begin", recipient=v1.KEY_2, status=403)
        await self.request("capture", status=403, **self.consent(0, fields["challenge_id"]))
        self.assertFalse(self.store.paired_status(OWNER).capture_enabled)
        old = self.answer_fields(await self.begin("enrollment", owner=OTHER, recipient=v1.KEY_2))
        await self.request("proof/confirm", owner=OTHER, **old)
        await self.pair_request("status", status=403, owner=OTHER)
        await self.pair_request("enrollment/begin", status=403, owner=OTHER, recipients=OTHER_KEYS)
        await self.pair_request("recovery/begin", status=403, owner=OTHER)
        await self.pair_request("capture", status=403, owner=OTHER, **self.consent(0, old["challenge_id"]))
        self.assertEqual(self.store.status(OTHER).public_key, v1.KEY_2)
        self.assertFalse(self.store.status(OTHER).capture_enabled)

    async def test_second_device_recovery_does_not_replace_keys_or_restore_consent(self):
        fields = self.pair_fields(await self.start_pair())
        await self.pair_request("proof/confirm", **fields)
        await self.pair_request("capture", **self.consent(0, fields["challenge_id"]))
        second = await self.login(OWNER)
        stale = self.pair_fields(await self.pair_request("recovery/begin", headers=second))
        stopped = (await self.pair_request("capture", **self.consent(1, enabled=False, retention=None)))["vault"]
        self.assertFalse(stopped["capture_enabled"])
        await self.pair_request("proof/confirm", status=403, headers=second, **stale)
        current = self.pair_fields(await self.pair_request("recovery/begin", headers=second))
        await self.pair_request("proof/confirm", status=403, **current)
        await self.pair_request("proof/confirm", headers=second, **current)
        after = (await self.pair_request("status"))["vault"]
        self.assertEqual(after, stopped)
        self.assertEqual(after["recipients"], KEYS)
        self.assertEqual(after["context"]["key_epoch"], 1)
        self.assertEqual(after["consent_epoch"], 2)

    async def test_csrf_pin_and_logout_revoke_in_flight_proof(self):
        encoded, salt = hash_pin("493817")
        with self.repo.db:
            self.repo.db.execute(
                "UPDATE archive_owners SET pin_hash=?,pin_salt=? WHERE owner_id=?", (encoded, salt, OWNER)
            )
        await self.plain_post("/api/lock")
        await self.pair_request("enrollment/begin", recipients=KEYS, status=423)
        self.verify.assert_not_called()
        await self.plain_post("/api/unlock", pin="493817")
        wrong_csrf = self.first | {"X-CSRF-Token": "wrong"}
        await self.pair_request("enrollment/begin", headers=wrong_csrf, recipients=KEYS, status=403)
        self.verify.assert_not_called()
        outdated = self.pair_fields(await self.start_pair())
        await self.plain_post("/api/lock")
        await self.plain_post("/api/unlock", pin="493817")
        await self.pair_request("proof/confirm", status=403, **outdated)
        pending = self.pair_fields(await self.start_pair())
        await self.plain_post("/api/logout")
        await self.pair_request("proof/confirm", status=401, **pending)
        replacement = await self.login(OWNER)
        await self.plain_post("/api/unlock", headers=replacement, pin="493817")
        await self.pair_request("proof/confirm", headers=replacement, status=403, **pending)
        self.assert_unbound()

    async def test_limits_for_single_and_pair_are_one_budget_for_each_owner(self):
        started_at = time.monotonic()
        with patch.object(request_limits, "time", SimpleNamespace(monotonic=lambda: started_at)):
            for i in range(access.OWNER_BURST):
                if i % 2:
                    await self.request("status")
                else:
                    await self.pair_request("status")
            await self.pair_request("status", status=429)
            await self.request("status", status=429)
            self.assertEqual(self.verify.call_count, access.OWNER_BURST)
            await self.pair_request("status", owner=OTHER)
        self.assert_unbound()

    async def test_failure_sealing_second_slot_leaves_no_pair_or_challenge(self):
        raw = self.init_data()
        marker = "synthetic-private-exception-detail"
        with (
            patch.object(self.attachment_sealer, "seal", side_effect=RuntimeError(f"{raw}:{marker}")),
            self.assertLogs("archive.web", level="ERROR") as captured,
        ):
            response = await self.pair_request("enrollment/begin", recipients=KEYS, raw=raw, status=500)
        visible = json.dumps(response) + "\n".join(captured.output)
        self.assertNotIn(raw, visible)
        self.assertNotIn(marker, visible)
        self.assertNotIn("ciphertexts", response)
        self.assertEqual(len(self.record_sealer.payloads), 1)
        self.assertEqual(
            self.vault_db.execute(
                "SELECT count(*) FROM private_vault_challenges WHERE attachment_public_key IS NOT NULL"
            ).fetchone()[0],
            0,
        )
        self.assert_unbound()
        self.assert_not_persisted(raw, marker)

    @asynccontextmanager
    async def hold_attachment_seal(self):
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        seal = self.attachment_sealer.seal

        def hold(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError("Synthetic seal was not released")
            return seal(*args, **kwargs)

        with patch.object(self.attachment_sealer, "seal", side_effect=hold) as tracked:
            try:
                yield entered, release, tracked
            finally:
                release.set()

    def assert_no_pending_pair(self):
        self.assertEqual(
            self.vault_db.execute(
                "SELECT count(*) FROM private_vault_challenges WHERE attachment_public_key IS NOT NULL"
            ).fetchone()[0],
            0,
        )

    async def test_slow_seal_does_not_block_loop_and_logout_returns_neither_ciphertext(self):
        async with self.hold_attachment_seal() as (entered, release, _):
            pending = asyncio.create_task(self.pair_request("enrollment/begin", recipients=KEYS, status=401))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                async with asyncio.timeout(1):
                    async with self.client.get("/healthz") as health:
                        self.assertEqual(health.status, 200)
                    await self.plain_post("/api/logout")
                self.assert_no_pending_pair()
            finally:
                release.set()
                response = await pending
        self.assertNotIn("ciphertexts", response)
        self.assert_no_pending_pair()
        self.assert_unbound()

    async def test_already_disconnected_peer_does_not_get_a_late_challenge(self):
        request_seen, handler_done = asyncio.Future(), asyncio.Event()
        original = paired.PairedPrivateVaultHTTP._begin

        async def watch(handler, request, *args):
            request_seen.set_result(request)
            try:
                return await original(handler, request, *args)
            finally:
                handler_done.set()

        with patch.object(paired.PairedPrivateVaultHTTP, "_begin", new=watch):
            async with self.hold_attachment_seal() as (entered, release, _):
                async with ClientSession(timeout=ClientTimeout(total=10)) as client:
                    sending = asyncio.create_task(
                        client.post(
                            self.client.make_url(f"{paired.PREFIX}/enrollment/begin"),
                            headers=self.first,
                            json={"protocol": paired.PROTOCOL, "init_data": self.init_data(), "recipients": KEYS},
                        )
                    )
                    try:
                        await asyncio.wait_for(entered.wait(), 3)
                    finally:
                        sending.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await sending
                request = await request_seen
                try:
                    async with asyncio.timeout(2):
                        while request.transport is not None and not request.transport.is_closing():
                            await asyncio.sleep(0.005)
                finally:
                    release.set()
                await asyncio.wait_for(handler_done.wait(), 3)
        self.assert_no_pending_pair()
        self.assert_unbound()

    async def test_pause_fences_crypto_that_started_under_old_consent_epoch(self):
        async with self.hold_attachment_seal() as (entered, release, _):
            pending = asyncio.create_task(self.pair_request("enrollment/begin", recipients=KEYS, status=403))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                stopped = (await self.pair_request("capture", **self.consent(0, enabled=False, retention=None)))[
                    "vault"
                ]
                self.assertEqual(stopped["consent_epoch"], 1)
                self.assert_no_pending_pair()
            finally:
                release.set()
                response = await pending
        self.assertNotIn("ciphertexts", response)
        self.assert_no_pending_pair()
        self.assert_unbound()

    async def test_timeout_keeps_the_worker_slot_until_completion_and_never_publishes_late(self):
        handler = next(
            route.handler.__self__
            for route in self.client.server.app.router.routes()
            if route.resource.canonical == f"{paired.PREFIX}/enrollment/begin"
        )
        async with self.hold_attachment_seal() as (entered, release, tracked):
            try:
                with patch.object(paired, "SEAL_TIMEOUT_SECONDS", 0.25):
                    first = await self.pair_request("enrollment/begin", recipients=KEYS, status=503)
                    self.assertTrue(entered.is_set())
                    worker = handler._seal_task
                    self.assertIsNotNone(worker)
                    self.assertFalse(worker.done())
                    second = await self.pair_request("enrollment/begin", recipients=KEYS, status=503)
                self.assertNotIn("ciphertexts", first)
                self.assertNotIn("ciphertexts", second)
                tracked.assert_called_once()
                self.assert_no_pending_pair()
            finally:
                release.set()
            await asyncio.wait_for(asyncio.shield(worker), 3)
        self.assertIsNone(handler._seal_task)
        self.assert_no_pending_pair()
        await self.start_pair()

    async def test_nested_credentials_are_rejected_and_neither_key_can_fill_the_other_slot(self):
        private = "AGE-SECRET-KEY-PQ-1-SYNTHETIC"
        recovery = "SYNTHETIC-NOT-A-WIRE-RECOVERY-CODE"
        await self.pair_request("enrollment/begin", recipients={"record": KEYS["record"]}, status=400)
        await self.pair_request(
            "enrollment/begin", recipients={"record": KEYS["attachment"], "attachment": KEYS["record"]}, status=400
        )
        await self.pair_request(
            "enrollment/begin", recipients={"record": KEYS["record"], "attachment": private}, status=400
        )
        await self.pair_request("enrollment/begin", recipients=KEYS, recovery_code=recovery, status=400)
        await self.pair_request("enrollment/begin", recipients=KEYS | {"identity": private}, status=400)
        self.assertFalse(self.record_sealer.payloads)
        self.assertFalse(self.attachment_sealer.payloads)
        self.assertIsNone(self.store.paired_status(OWNER))
        self.assert_not_persisted(private, recovery)


class SignedPairedHTTPTests(PairedHttpFixture):
    async def asyncSetUp(self):
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        except ImportError:
            self.skipTest("cryptography is not installed")
        self.keys = {env: Ed25519PrivateKey.generate() for env in telegram_identity.TelegramEnvironment}
        pins = {env: key.public_key().public_bytes_raw() for env, key in self.keys.items()}
        self.enterContext(patch.dict(telegram_identity._PUBLIC_KEYS, pins, clear=True))
        await super().asyncSetUp()

    def init_data(self, owner=OWNER, *, env=PROD, date=None):
        fields = {
            "user": json.dumps({"id": owner, "first_name": "Paired fixture"}),
            "auth_date": str(int(time.time()) if date is None else date),
            "query_id": "synthetic-paired-fixture",
        }
        message = f"{self.bot.id}:WebAppData\n" + "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        signature = base64.urlsafe_b64encode(self.keys[env].sign(message.encode())).decode().rstrip("=")
        return urlencode({"signature": signature} | fields)

    async def test_pilot_rejects_a_valid_signed_unselected_owner_before_pairing(self):
        def selected(owner):
            if owner != OWNER:
                raise access.VaultAccessDenied("Outside the synthetic cohort")

        client = await self.pair_client(
            paired.PairedPrivateVaultWeb(self.pair_enrollment, selected), include_single=False
        )
        await self.pair_request("status", client=client)
        await self.pair_request("status", owner=OTHER, client=client, status=403)
        await self.pair_request("enrollment/begin", owner=OTHER, client=client, recipients=OTHER_KEYS, status=403)
        self.assertIsNone(self.store.paired_status(OTHER))

    async def test_pilot_rechecks_admission_before_publishing_a_sealed_challenge(self):
        calls = []

        def stopped_before_publish(owner):
            calls.append(owner)
            if len(calls) == 2:
                raise access.VaultAccessDenied("The pilot checkpoint changed")

        client = await self.pair_client(
            paired.PairedPrivateVaultWeb(self.pair_enrollment, stopped_before_publish), include_single=False
        )
        result = await self.pair_request("enrollment/begin", client=client, recipients=KEYS, status=403)
        self.assertNotIn("ciphertexts", result)
        self.assertEqual(calls, [OWNER, OWNER])
        self.assert_unbound()

    async def test_real_signatures_allow_each_owner_only_their_own_key_pair(self):
        for raw in (
            v1.signed_data(self.settings.token, OWNER),
            self.init_data(OTHER),
            self.init_data(env=TEST),
            self.init_data(date=int(time.time()) - 301),
        ):
            await self.pair_request("enrollment/begin", recipients=KEYS, raw=raw, status=401)
        for owner, keys in ((OWNER, KEYS), (OTHER, OTHER_KEYS)):
            fields = self.pair_fields(await self.start_pair(owner=owner, keys=keys))
            await self.pair_request("proof/confirm", owner=owner, **fields)
            state = (await self.pair_request("status", owner=owner))["vault"]
            self.assertEqual(state["context"]["owner_id"], owner)
            self.assertEqual(state["recipients"], keys)
            self.assertFalse(state["capture_enabled"])
            self.assert_not_persisted(self.init_data(owner), *fields["answers"].values())

    async def test_native_hpke_and_official_age_prove_both_roles_over_http(self):
        if not (age_path := os.getenv("VAULT_AGE")) or not Path("/proc/self/fd").is_dir():
            self.skipTest("Set VAULT_AGE to official age 1.4 for the local native client rehearsal")
        try:
            from cryptography.exceptions import InvalidTag
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite
        except ImportError:
            self.skipTest("PyCA with HPKE is not installed")
        from prototypes.private_vault.age_sealer import AgeSealer
        from prototypes.private_vault.hpke_sealer import HPKE_MAGIC, HpkeSealer

        executable = Path(age_path).resolve()
        generated = subprocess.run(
            [executable.with_name("age-keygen")], capture_output=True, check=False, env={}, timeout=5
        )
        self.assertEqual(generated.returncode, 0, "Could not generate the synthetic age identity")
        age_recipient = next(
            line.removeprefix(b"# public key: ").decode("ascii")
            for line in generated.stdout.splitlines()
            if line.startswith(b"# public key: age1pq1")
        )
        device = X25519PrivateKey.generate()
        keys = {"record": recipient(device.public_key().public_bytes_raw()), "attachment": age_recipient}
        native = await self.pair_client(
            paired.PairedPrivateVaultWeb(PairedVaultEnrollment(self.store, HpkeSealer(), AgeSealer(executable)))
        )
        challenge = await self.pair_request("enrollment/begin", client=native, recipients=keys)
        wire = challenge["ref"]
        ref = PairChallengeRef(
            ChallengeRef(**wire["scope"]), wire["record_fingerprint"], wire["attachment_fingerprint"]
        )
        self.assertEqual((ref.scope.owner_id, ref.scope.purpose), (OWNER, "enroll"))
        self.assertEqual(
            (ref.record_fingerprint, ref.attachment_fingerprint), tuple(map(key_fingerprint, keys.values()))
        )
        record = base64.b64decode(challenge["ciphertexts"]["record"], validate=True)
        attachment = base64.b64decode(challenge["ciphertexts"]["attachment"], validate=True)
        self.assertTrue(record.startswith(HPKE_MAGIC))
        suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)
        with self.assertRaises((InvalidTag, ValueError)):
            suite.decrypt(record[len(HPKE_MAGIC) :], device, info=ref.seal_info("attachment"))
        record_proof = json.loads(suite.decrypt(record[len(HPKE_MAGIC) :], device, info=ref.seal_info("record")))
        with _identity_pipe(generated.stdout) as identity_fd:
            opened = subprocess.run(
                [executable, "--decrypt", "--identity", f"/proc/self/fd/{identity_fd}"],
                input=attachment,
                capture_output=True,
                pass_fds=(identity_fd,),
                check=False,
                env={},
                timeout=5,
            )
        self.assertEqual(opened.returncode, 0, "Could not open the synthetic age proof")
        attachment_proof = json.loads(opened.stdout)
        answers = {}
        for role, payload in (("record", record_proof), ("attachment", attachment_proof)):
            self.assertEqual((payload["format"], payload["ref"], payload["role"]), (PAIR_FORMAT, wire, role))
            answers[role] = payload["answer"]
        fields = {"challenge_id": ref.scope.challenge_id, "purpose": ref.scope.purpose, "answers": answers}
        await self.pair_request("proof/confirm", client=native, **fields)
        state = (await self.pair_request("status", client=native))["vault"]
        self.assertEqual(state["recipients"], keys)
        self.assertFalse(state["capture_enabled"])
        self.assert_not_persisted(*answers.values())


@contextmanager
def _identity_pipe(identity):
    if not 0 < len(identity) <= 4096:
        raise ValueError("Invalid synthetic age identity length")
    reader, writer = os.pipe()
    try:
        try:
            if os.write(writer, identity) != len(identity):
                raise OSError("Incomplete synthetic age identity pipe")
        finally:
            os.close(writer)
        yield reader
    finally:
        os.close(reader)
