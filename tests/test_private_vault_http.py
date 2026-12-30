"""Exercise the dark single-recipient routes and the actual archive HTTP session boundary."""

import asyncio
import base64
import json
import sqlite3
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from aiohttp import ClientTimeout, web
from aiohttp.test_utils import TestClient, TestServer

from archive import private_vault_http as http
from archive import private_vault_http_access as access
from archive import request_limits
from archive import telegram_identity as telegram
from archive.auth import hash_pin, token_hash
from archive.private_vault_enrollment import ChallengeRef, VaultAccessDenied, VaultEnrollment
from archive.web import create_web_app
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from tests.test_archive import ArchiveFixture, signed_data
from tests.test_private_vault_enrollment import FixtureSealer

KEY_1 = "age1pq1" + "q" * 1952
KEY_2 = "age1pq1" + "p" * 1952
FIXTURE_KIND = http.RecipientKind.AGE_PQ
OWNER = 10
OTHER = 20
PROD, TEST = telegram.TelegramEnvironment.PRODUCTION, telegram.TelegramEnvironment.TEST


class LaunchBindingTests(unittest.TestCase):
    def test_activity_is_bound_to_login_session_owner_and_exact_assertion(self):
        vault = access.PrivateVaultHTTPAccess(SimpleNamespace(), bot_id=1, account_mode=True)
        session = {"token_hash": token_hash("fixture"), "owner_id": OWNER}
        deadline = int(time.time()) + 3600
        vault.bind_launch("fixture", OWNER, "signed", deadline)
        self.assertEqual(vault.launch_deadline(session, "signed"), deadline)
        self.assertEqual(vault.launch_deadline(dict(session, token_hash=token_hash("other")), "signed"), 0)
        with self.assertRaises(web.HTTPUnauthorized):
            vault.launch_deadline(dict(session, owner_id=OTHER), "signed")
        with self.assertRaises(web.HTTPUnauthorized):
            vault.launch_deadline(session, "changed")


class HttpFixture(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.vault_path = self.root / "vault-fixture.sqlite3"
        self.vault_db = sqlite3.connect(self.vault_path, timeout=1)
        self.addCleanup(self.vault_db.close)
        self.vault_db.execute("PRAGMA journal_mode=WAL")
        self.vault_db.executescript(EXPERIMENT_SCHEMA)
        self.store = SQLiteVaultStore(self.vault_db, author_key=b"a" * 32)
        self.store.initialize_author_policy()
        self.sealer = FixtureSealer()
        self.enrollment = VaultEnrollment(self.store, self.sealer)
        self.wiring = http.PrivateVaultWeb(self.enrollment, FIXTURE_KIND)
        self.client = await self.make_client(self.wiring)
        self.first = await self.login(OWNER)
        self.other = await self.login(OTHER)

    async def make_client(self, private_vault):
        client = TestClient(
            TestServer(create_web_app(self.service, private_vault=private_vault)), timeout=ClientTimeout(total=10)
        )
        self.addAsyncCleanup(client.close)
        async with asyncio.timeout(5):
            await client.start_server()
        return client

    async def login(self, owner):
        async with self.client.post(
            "/api/auth", json={"init_data": signed_data(self.settings.token, owner)}
        ) as response:
            self.assertEqual(response.status, 200)
            body = await response.json()
        return {"Authorization": f"Bearer {body['token']}", "X-CSRF-Token": body["csrf"]}

    def init_data(self, owner=OWNER):
        return f"synthetic-proof-for-{owner}"

    def request_body(self, *, owner, raw=None, **fields):
        return {"init_data": self.init_data(owner) if raw is None else raw, "protocol": http.PROTOCOL} | fields

    async def request(self, route, *, owner=OWNER, headers=None, raw=None, status=200, client=None, **fields):
        client = self.client if client is None else client
        if headers is None:
            headers = self.first if owner == OWNER else self.other
        body = self.request_body(owner=owner, raw=raw, **fields)
        async with client.post(f"{http.PREFIX}/{route}", headers=headers, json=body) as response:
            self.assertEqual(response.status, status, route)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return await response.json()

    async def plain_post(self, path, headers=None, status=200, **body):
        async with self.client.post(path, headers=self.first if headers is None else headers, json=body) as response:
            self.assertEqual(response.status, status, path)
            return await response.json()

    async def begin(self, purpose, *, owner=OWNER, headers=None, recipient=KEY_1):
        fields = {"recipient": recipient} if purpose == "enrollment" else {}
        return await self.request(f"{purpose}/begin", owner=owner, headers=headers, **fields)

    def answer_fields(self, challenge):
        ref = challenge["ref"]
        answer = self.sealer.payloads[base64.b64decode(challenge["ciphertext"])]["answer"]
        self.assertNotIn(answer, json.dumps(challenge))
        return {"challenge_id": ref["challenge_id"], "purpose": ref["purpose"], "answer": answer}

    @staticmethod
    def consent(epoch, proof_id=None, *, enabled=True, retention=60):
        return {
            "expected_epoch": epoch,
            "enabled": enabled,
            "retention_seconds": retention,
            "proof_id": proof_id,
        }

    def assert_not_persisted(self, *markers):
        for db in (self.repo.db, self.vault_db):
            dump = "\n".join(db.iterdump())
            for marker in markers:
                self.assertNotIn(marker, dump)
        for path in self.root.glob("*.sqlite3*"):
            if path.is_file():
                raw = path.read_bytes()
                for marker in markers:
                    self.assertNotIn(marker.encode(), raw)


class StatefulPrivateVaultTests(HttpFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        def synthetic(raw, *, bot_id, environment):
            match = {self.init_data(OWNER): OWNER, self.init_data(OTHER): OTHER}
            if raw not in match or environment is not PROD:
                raise telegram.TelegramIdentityError("Synthetic assertion not accepted")
            return telegram.TelegramIdentity(bot_id, match[raw], int(time.time()), environment)

        self.verify = self.enterContext(patch.object(access, "verify_telegram_identity", side_effect=synthetic))

    async def test_not_mounted_without_injection_or_get(self):
        normal = await self.make_client(None)
        self.assertNotIn(access.PRIVATE_VAULT_HTTP_ACCESS, normal.server.app)
        self.assertIsInstance(self.client.server.app[access.PRIVATE_VAULT_HTTP_ACCESS], access.PrivateVaultHTTPAccess)
        for path in ("status", "enrollment/begin", "recovery/begin", "proof/confirm", "capture"):
            await self.request(path, client=normal, status=404)
        async with self.client.get(f"{http.PREFIX}/status", headers=self.first) as response:
            self.assertEqual(response.status, 405)
        self.verify.assert_not_called()
        self.assertIsNone(self.store.status(OWNER))
        self.assertFalse(
            any(route.resource.canonical.startswith(http.PREFIX) for route in normal.server.app.router.routes())
        )

    async def test_enrollment_matches_owner_session_and_purpose_without_enabling_capture(self):
        replacement = await self.login(OWNER)
        self.assertIsNone((await self.request("status"))["vault"])
        self.assertIsNone(self.store.status(OWNER))
        challenge = await self.begin("enrollment")
        self.assertEqual(challenge["recipient_kind"], FIXTURE_KIND.value)
        self.assertEqual(challenge["ref"]["owner_id"], OWNER)
        fields = self.answer_fields(challenge)
        consent = self.consent(0, fields["challenge_id"])
        await self.request("capture", status=403, **consent)
        await self.request("proof/confirm", owner=OTHER, status=403, **fields)
        await self.request("proof/confirm", headers=replacement, status=403, **fields)
        await self.request("proof/confirm", status=403, **(fields | {"purpose": "recover"}))
        await self.request("proof/confirm", status=403, **(fields | {"answer": "A" * 43}))
        proof = (await self.request("proof/confirm", **fields))["proof"]
        self.assertEqual((await self.request("proof/confirm", **fields))["proof"], proof)
        self.assertEqual(proof["vault_id"], challenge["ref"]["vault_id"])
        self.assertEqual(proof["key_epoch"], 1)
        self.assertEqual(self.store.status(OWNER).public_key, KEY_1)
        self.assertIsNone(self.store.recipient_for_capture(OWNER))
        await self.request("enrollment/begin", status=403, recipient=KEY_2)
        self.assertIsNone((await self.request("status", owner=OTHER))["vault"])
        self.assertIsNone(self.store.status(OTHER))
        self.assert_not_persisted(fields["answer"], self.init_data(), self.first["Authorization"][7:])

    async def test_recovery_on_second_session_and_consent_are_separate_for_each_owner(self):
        legacy_profile = self.repo.owner(OWNER)
        enrollment = self.answer_fields(await self.begin("enrollment"))
        await self.request("proof/confirm", **enrollment)
        second = await self.login(OWNER)
        recovery = self.answer_fields(await self.begin("recovery", headers=second))
        self.assertEqual(recovery["purpose"], "recover")
        await self.request("proof/confirm", status=403, **recovery)
        proof = (await self.request("proof/confirm", headers=second, **recovery))["proof"]
        self.assertIsNone(self.store.recipient_for_capture(OWNER))
        enabled = (await self.request("capture", headers=second, **self.consent(0, proof["challenge_id"])))["vault"]
        self.assertTrue(enabled["capture_enabled"])
        self.assertEqual(enabled["consent_epoch"], 1)
        self.assertEqual(enabled["retention_seconds"], 60)
        self.assertEqual(self.repo.owner(OWNER), legacy_profile)
        self.assertEqual(self.repo.db.execute("SELECT count(*) FROM archive_tasks").fetchone()[0], 0)
        self.assertEqual(self.store.status(OWNER).public_key, KEY_1)
        await self.request("proof/confirm", headers=second, status=403, **recovery)
        stopped = (await self.request("capture", **self.consent(1, enabled=False, retention=None)))["vault"]
        self.assertFalse(stopped["capture_enabled"])
        self.assertEqual(stopped["consent_epoch"], 2)
        await self.request("capture", headers=second, status=403, **self.consent(2, proof["challenge_id"]))
        other_fields = self.answer_fields(await self.begin("enrollment", owner=OTHER, recipient=KEY_2))
        await self.request("proof/confirm", owner=OTHER, **other_fields)
        state = (await self.request("status", owner=OTHER))["vault"]
        self.assertNotEqual(state["vault_id"], stopped["vault_id"])
        self.assertEqual(state["owner_id"], OTHER)
        self.assertEqual(state["recipient"], KEY_2)
        self.assertFalse(state["capture_enabled"])
        self.assert_not_persisted(recovery["answer"], other_fields["answer"], self.init_data(OTHER))

    async def test_pin_unlock_changes_proof_scope_but_activity_does_not(self):
        encoded, salt = hash_pin("493817")
        with self.repo.db:
            self.repo.db.execute(
                "UPDATE archive_owners SET pin_hash=?,pin_salt=? WHERE owner_id=?", (encoded, salt, OWNER)
            )
        await self.plain_post("/api/lock")
        await self.request("status", status=423)
        self.verify.assert_not_called()
        await self.plain_post("/api/unlock", status=403, pin="111111")
        await self.plain_post("/api/unlock", pin="493817")
        obsolete = self.answer_fields(await self.begin("enrollment"))
        await self.plain_post("/api/lock")
        await self.request("proof/confirm", status=423, **obsolete)
        await self.plain_post("/api/unlock", pin="493817")
        await self.request("proof/confirm", status=403, **obsolete)
        current = self.answer_fields(await self.begin("enrollment"))
        await self.plain_post("/api/activity")
        await self.request("proof/confirm", **current)
        self.assertEqual(self.store.status(OWNER).public_key, KEY_1)

    async def test_logout_expired_session_and_app_restart_refuse_pending_proof(self):
        start = self.answer_fields(await self.begin("enrollment"))
        next_app = await self.make_client(self.wiring)
        await self.request("proof/confirm", client=next_app, status=403, **start)
        with patch.object(access._SessionScopes, "drop", autospec=True) as drop:
            await self.plain_post("/api/logout")
        self.assertEqual(drop.call_args.args[1], token_hash(self.first["Authorization"][7:]))
        await self.request("proof/confirm", status=401, **start)
        replacement = await self.login(OWNER)
        await self.request("proof/confirm", headers=replacement, status=403, **start)
        bearer = replacement["Authorization"][7:]
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_sessions SET expires_at=1 WHERE token_hash=?", (token_hash(bearer),))
        await self.request("enrollment/begin", headers=replacement, status=401, recipient=KEY_1)
        self.assertIsNone(self.store.status(OWNER).public_key)

    async def test_rechecks_current_session_after_body_arrives(self):
        started, resume = asyncio.Event(), asyncio.Event()
        read_body = access._read_body

        async def hold(request, *, protocol, fields):
            body = await read_body(request, protocol=protocol, fields=fields)
            started.set()
            await resume.wait()
            return body

        with patch.object(access, "_read_body", side_effect=hold):
            pending = asyncio.create_task(self.request("enrollment/begin", status=401, recipient=KEY_1))
            try:
                await asyncio.wait_for(started.wait(), timeout=3)
                await self.plain_post("/api/logout")
            finally:
                resume.set()
                await pending
        self.verify.assert_not_called()
        self.assertIsNone(self.store.status(OWNER))

    async def test_does_not_return_challenge_if_session_is_revoked_during_sealing(self):
        scope = token_hash(self.first["Authorization"][7:])
        seal = self.sealer.seal

        def revoke_during_seal(*args, **kwargs):
            ciphertext = seal(*args, **kwargs)
            with self.repo.db:
                self.repo.db.execute("DELETE FROM archive_sessions WHERE token_hash=?", (scope,))
            return ciphertext

        with patch.object(self.sealer, "seal", side_effect=revoke_during_seal):
            denied = await self.request("enrollment/begin", status=401, recipient=KEY_1)
        self.assertNotIn("ciphertext", denied)
        self.assertIsNone(self.store.status(OWNER).public_key)
        self.assertIsNone(self.store.recipient_for_capture(OWNER))

    async def test_does_not_return_challenge_after_proof_scope_is_rotated(self):
        scope = token_hash(self.first["Authorization"][7:])
        gate = self.client.server.app[access.PRIVATE_VAULT_HTTP_ACCESS]
        seal = self.sealer.seal

        def rotate_during_seal(*args, **kwargs):
            ciphertext = seal(*args, **kwargs)
            gate.revoke(scope)
            return ciphertext

        with patch.object(self.sealer, "seal", side_effect=rotate_during_seal):
            denied = await self.request("enrollment/begin", status=401, recipient=KEY_1)
        self.assertNotIn("ciphertext", denied)
        self.assertIsNotNone(self.repo.session(self.first["Authorization"][7:]))
        self.assertIsNone(self.store.status(OWNER).public_key)

    async def test_limits_and_protocol_reject_before_crypto_or_persistence(self):
        wrong_csrf = self.first | {"X-CSRF-Token": "wrong"}
        await self.request("status", headers=wrong_csrf, status=403)
        await self.request(
            "enrollment/begin", status=400, protocol="threaddock.private-vault.enrollment.paired.v1", recipient=KEY_1
        )
        private = "AGE-SECRET-KEY-PQ-1-MUST-NOT-BE-STORED"
        recovery_code = "SYNTHETIC-SENSITIVE-RECOVERY-CODE"
        await self.request("enrollment/begin", status=400, recipient=KEY_1, recovery_code=recovery_code)
        await self.request("status", status=400, raw="a" * (access.MAX_INIT_DATA + 1))

        async def chunks():
            for _ in range(7):
                yield b"a" * 4096

        for data, expected in (
            (b"a" * (access.MAX_BODY + 1), 413),
            (chunks(), 413),
            (json.dumps(self.request_body(owner=OWNER))[:-1] + ',"protocol":"duplicate"}', 400),
        ):
            async with self.client.post(
                f"{http.PREFIX}/status", data=data, headers=self.first | {"Content-Type": "application/json"}
            ) as response:
                self.assertEqual(response.status, expected)
        self.verify.assert_not_called()
        await self.request("enrollment/begin", status=400, recipient=private)
        self.assertFalse(self.sealer.payloads)
        self.assertIsNone(self.store.status(OWNER))
        self.assert_not_persisted(private, recovery_code, self.init_data())

    async def test_rate_limit_is_per_owner_and_applied_before_signature_validation(self):
        started_at = time.monotonic()
        with patch.object(request_limits, "time", SimpleNamespace(monotonic=lambda: started_at)):
            for _ in range(access.OWNER_BURST):
                await self.request("status")
            async with self.client.post(
                f"{http.PREFIX}/status", headers=self.first, json=self.request_body(owner=OWNER)
            ) as response:
                self.assertEqual(response.status, 429)
                self.assertGreater(int(response.headers["Retry-After"]), 0)
            self.assertEqual(self.verify.call_count, access.OWNER_BURST)
            await self.request("status", owner=OTHER)
        self.assertFalse(self.sealer.payloads)

    async def test_expired_key_challenge_does_not_bind_or_enable(self):
        fields = self.answer_fields(await self.begin("enrollment"))
        with self.vault_db:
            self.vault_db.execute(
                "UPDATE private_vault_challenges SET expires_at=1 WHERE challenge_id=?", (fields["challenge_id"],)
            )
        await self.request("proof/confirm", status=403, **fields)
        await self.request("capture", status=403, **self.consent(0, fields["challenge_id"]))
        self.assertIsNone(self.store.status(OWNER).public_key)
        self.assertFalse(self.store.status(OWNER).capture_enabled)

    async def test_fault_responses_and_logs_do_not_include_proof_or_assertion(self):
        raw = self.init_data()
        secret = "Synthetic-sensitive-data-only-inside-fixture-exception"
        with (
            patch.object(self.enrollment, "begin_enrollment", side_effect=RuntimeError(f"{secret} {raw}")),
            self.assertLogs("archive.web", level="ERROR") as captured,
        ):
            result = await self.request("enrollment/begin", status=500, recipient=KEY_1, raw=raw)
        visible = json.dumps(result) + "\n".join(captured.output)
        self.assertNotIn(secret, visible)
        self.assertNotIn(raw, visible)
        self.assert_not_persisted(secret, raw)
        self.assertIsNone(self.store.status(OWNER))

    async def test_type_denial_does_not_open_other_store_modes(self):
        with patch.object(self.store, "status", side_effect=VaultAccessDenied("Fixture store scope not available")):
            for path in ("status", "recovery/begin"):
                response = await self.request(path, status=403)
                self.assertNotIn("vault", response)
            await self.request("capture", status=403, **self.consent(0, enabled=False, retention=None))
        self.assertFalse(self.sealer.payloads)
        self.assertIsNone(self.store.status(OWNER))

    async def test_other_single_codec_never_recovers_or_reuses_current_bound_key(self):
        fields = self.answer_fields(await self.begin("enrollment"))
        await self.request("proof/confirm", **fields)
        hpke = await self.make_client(http.PrivateVaultWeb(self.enrollment, http.RecipientKind.HPKE_X25519))
        await self.request("status", client=hpke, status=403)
        await self.request("recovery/begin", client=hpke, status=403)
        await self.request("enrollment/begin", client=hpke, status=400, recipient=KEY_1)
        self.assertEqual(self.store.status(OWNER).public_key, KEY_1)
        self.assertFalse(self.store.status(OWNER).capture_enabled)


class SignedPrivateVaultTests(HttpFixture):
    async def asyncSetUp(self):
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        except ImportError:
            self.skipTest("cryptography is not installed")
        self.keys = {env: Ed25519PrivateKey.generate() for env in telegram.TelegramEnvironment}
        pins = {env: key.public_key().public_bytes_raw() for env, key in self.keys.items()}
        self.enterContext(patch.dict(telegram._PUBLIC_KEYS, pins, clear=True))
        await super().asyncSetUp()

    def init_data(self, owner=OWNER, *, env=PROD, date=None, bot_id=None):
        fields = {
            "user": json.dumps({"id": owner, "first_name": "Private fixture"}),
            "auth_date": str(int(time.time()) if date is None else date),
            "query_id": "synthetic-web-fixture",
        }
        check = f"{self.bot.id if bot_id is None else bot_id}:WebAppData\n" + "\n".join(
            f"{key}={value}" for key, value in sorted(fields.items())
        )
        signature = base64.urlsafe_b64encode(self.keys[env].sign(check.encode())).decode().rstrip("=")
        return urlencode({"signature": signature} | fields)

    async def test_real_ed25519_matches_session_owner_and_never_uses_legacy_hmac(self):
        valid = self.init_data()
        now = int(time.time())
        for raw in (
            signed_data(self.settings.token, OWNER),
            self.init_data(OTHER),
            self.init_data(env=TEST),
            self.init_data(bot_id=self.bot.id + 1),
            self.init_data(date=now - 301),
            self.init_data(date=now + 60),
            valid.replace("synthetic-web-fixture", "changed-fixture"),
        ):
            with self.subTest(case=raw[:12]):
                await self.request("enrollment/begin", status=401, raw=raw, recipient=KEY_1)
        self.assertIsNone(self.store.status(OWNER))
        self.assertIsNone(self.store.status(OTHER))
        challenge = await self.request("enrollment/begin", raw=valid, recipient=KEY_1)
        proof = await self.request("proof/confirm", raw=valid, **self.answer_fields(challenge))
        self.assertEqual(proof["proof"]["owner_id"], OWNER)
        self.assertFalse(self.store.status(OWNER).capture_enabled)
        self.assert_not_persisted(valid, self.answer_fields(challenge)["answer"])

    async def test_challenge_cannot_outlive_signed_init_data(self):
        date = int(time.time()) - 270
        challenge = await self.request("enrollment/begin", raw=self.init_data(date=date), recipient=KEY_1)
        self.assertEqual(challenge["ref"]["expires_at"], date + telegram.TELEGRAM_IDENTITY_MAX_AGE)

    async def test_real_hpke_single_recipient_challenge_is_opened_only_by_its_client(self):
        try:
            from cryptography.exceptions import InvalidTag
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite
        except ImportError:
            self.skipTest("PyCA with HPKE is not installed")
        from prototypes.private_vault.hpke_sealer import HPKE_MAGIC, KEY_PREFIX, HpkeSealer

        device_key = X25519PrivateKey.generate()
        wrong_device = X25519PrivateKey.generate()
        encoded = base64.urlsafe_b64encode(device_key.public_key().public_bytes_raw()).decode("ascii").rstrip("=")
        recipient = KEY_PREFIX + encoded
        alternate = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        noncanonical = recipient[:-1] + alternate[alternate.index(recipient[-1]) ^ 1]
        client = await self.make_client(
            http.PrivateVaultWeb(VaultEnrollment(self.store, HpkeSealer()), http.RecipientKind.HPKE_X25519)
        )
        await self.request("enrollment/begin", client=client, recipient=noncanonical, status=400)
        self.assertIsNone(self.store.status(OWNER))
        challenge = await self.request("enrollment/begin", client=client, recipient=recipient)
        ref = ChallengeRef(**challenge["ref"])
        self.assertEqual((ref.owner_id, ref.purpose, ref.key_epoch), (OWNER, "enroll", 0))
        self.assertEqual(challenge["recipient_kind"], "hpke-x25519-v1")
        ciphertext = base64.b64decode(challenge["ciphertext"], validate=True)
        self.assertTrue(ciphertext.startswith(HPKE_MAGIC))
        sealed = ciphertext[len(HPKE_MAGIC) :]
        suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)
        with self.assertRaises((InvalidTag, ValueError)):
            suite.decrypt(sealed, wrong_device, info=ref.seal_info())
        with self.assertRaises((InvalidTag, ValueError)):
            suite.decrypt(sealed, device_key, info=replace(ref, purpose="recover").seal_info())
        private_payload = json.loads(suite.decrypt(sealed, device_key, info=ref.seal_info()))
        self.assertEqual(private_payload["ref"], challenge["ref"])
        answer = private_payload["answer"]
        proof = await self.request(
            "proof/confirm", client=client, challenge_id=ref.challenge_id, purpose="enroll", answer=answer
        )
        self.assertEqual(proof["proof"]["key_epoch"], 1)
        self.assertEqual(self.store.status(OWNER).public_key, recipient)
        self.assertIsNone(self.store.recipient_for_capture(OWNER))
        self.assert_not_persisted(answer)


class VolatileScopeTests(unittest.TestCase):
    def test_scopes_are_bounded_and_do_not_evict_or_revive_live_sessions(self):
        scopes = access._SessionScopes(capacity=1)
        first = scopes.get("first-test-session-digest", 10, 1)
        self.assertEqual(scopes.get("first-test-session-digest", 10, 9), first)
        with self.assertRaises(http.web.HTTPTooManyRequests):
            scopes.get("other-test-session-digest", 20, 9)
        second = scopes.get("other-test-session-digest", 20, 10)
        self.assertNotEqual(second, first)
        scopes.drop("other-test-session-digest")
        self.assertNotEqual(scopes.get("other-test-session-digest", 20, 11), second)
