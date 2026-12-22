import base64
import json
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from archive import telegram_identity as identity

BOT_ID = 7_000_000_001
OWNER_ID = 4_294_967_310
NOW = 1_760_000_000
PROD = identity.TelegramEnvironment.PRODUCTION
TEST = identity.TelegramEnvironment.TEST
FIXTURE_USER = '{"first_name":"Élise & Co + 東京", "id":4294967310}'
PLACEHOLDER_SIGNATURE = base64.urlsafe_b64encode(bytes(64)).decode().rstrip("=")


def fields(**overrides) -> dict[str, str]:
    return {"user": FIXTURE_USER, "auth_date": str(NOW), "start_param": "fixture_7"} | overrides


def query(data: dict[str, str]) -> str:
    return urlencode({"signature": PLACEHOLDER_SIGNATURE} | data)


class TelegramIdentityParsingTests(unittest.TestCase):
    def verify(self, raw, *, now=NOW, bot_id=BOT_ID, environment=PROD):
        return identity.verify_telegram_identity(raw, bot_id=bot_id, environment=environment, now=now)

    def test_exact_canonical_bytes_exclude_hash_and_keep_decoded_json(self):
        raw = query({"hash": "a" * 64, **fields(query_id="query 17")})
        with patch.object(identity, "_verify_signature") as verify:
            result = self.verify(raw)
        expected = (
            f"{BOT_ID}:WebAppData\nauth_date={NOW}\nquery_id=query 17\nstart_param=fixture_7\nuser={FIXTURE_USER}"
        ).encode()
        verify.assert_called_once_with(PROD, expected, bytes(64))
        self.assertEqual(result, identity.TelegramIdentity(BOT_ID, OWNER_ID, NOW, PROD))

    def test_rejects_malformed_duplicate_and_excess_query_fields(self):
        valid = query(fields())
        for raw in (
            "",
            "&" + valid,
            valid + "&",
            valid + "&orphan",
            valid + "&empty=",
            valid + "&foo=%XX",
            valid + "&foo=%FF",
            valid + "&foo=%0D",
            valid + "&foo=%0A",
            valid + "&foo=%00",
            valid + "&foo=unescaped space",
            valid + "&foo=東京",
            valid + "&FOO=1",
            valid + "&%75ser=duplicate",
            valid + "&hash=abc",
            valid + "&hash=abc&hash=def",
            valid + "&signature=duplicate",
            valid + "".join(f"&extra{index}=1" for index in range(32)),
            valid + "&extra=" + "a" * 16_384,
        ):
            with self.subTest(raw=raw[:90]), patch.object(identity, "_verify_signature") as verify:
                with self.assertRaisesRegex(identity.TelegramIdentityError, "^Invalid Telegram Mini App identity$"):
                    self.verify(raw)
                verify.assert_not_called()

    def test_no_hmac_fallback_or_noncanonical_signature(self):
        raw_fields = fields(hash="b" * 64)
        for signature in (None, "", "A" * 85, "A" * 87, "A" * 85 + "B", "A" * 85 + "+", "A" * 86 + "="):
            data = raw_fields if signature is None else raw_fields | {"signature": signature}
            with self.subTest(signature=signature), patch.object(identity, "_verify_signature") as verify:
                with self.assertRaises(identity.TelegramIdentityError):
                    self.verify(urlencode(data))
                verify.assert_not_called()

    def test_expired_future_and_noninteger_dates(self):
        for date in (str(NOW - 301), str(NOW + 31), str(NOW) + ".0", "0", "01", "+" + str(NOW)):
            with self.subTest(date=date), patch.object(identity, "_verify_signature") as verify:
                with self.assertRaises(identity.TelegramIdentityError):
                    self.verify(query(fields(auth_date=date)))
                verify.assert_not_called()

        for date in (NOW - 300, NOW + 30):
            with self.subTest(date=date), patch.object(identity, "_verify_signature"):
                self.assertEqual(self.verify(query(fields(auth_date=str(date)))).auth_date, date)

    def test_invalid_identity_is_not_returned_even_from_signed_fields(self):
        for user in (
            "[]",
            "{}",
            '{"id":0}',
            '{"id":-1}',
            '{"id":true}',
            '{"id":"4294967310"}',
            '{"id":4294967310.0}',
            '{"id":4503599627370496}',
            '{"id":4294967310,"id":2}',
            '{"id":4294967310,"is_bot":true}',
            '{"id":4294967310,"first_name":NaN}',
        ):
            with self.subTest(user=user), patch.object(identity, "_verify_signature"):
                with self.assertRaises(identity.TelegramIdentityError):
                    self.verify(query(fields(user=user)))
        with (
            patch.object(identity, "_verify_signature"),
            self.assertRaises(identity.TelegramIdentityError),
        ):
            self.verify(query({"auth_date": str(NOW)}))

    def test_invalid_configuration_or_missing_crypto_fails_closed(self):
        raw = query(fields())
        for bot_id in (0, -1, True, 2**52, str(BOT_ID)):
            with self.subTest(bot_id=bot_id), self.assertRaises(identity.TelegramIdentityError):
                self.verify(raw, bot_id=bot_id)
        for now in (float("inf"), float("nan"), 0, "1760000000"):
            with self.subTest(now=now), self.assertRaises(identity.TelegramIdentityError):
                self.verify(raw, now=now)
        with self.assertRaises(identity.TelegramIdentityError):
            self.verify(raw, environment="test")
        with (
            patch.dict(sys.modules, {"cryptography.hazmat.primitives.asymmetric.ed25519": None}),
            self.assertRaises(identity.TelegramIdentityError),
        ):
            self.verify(raw)

    def test_pins_match_telegram_environments(self):
        self.assertEqual(
            {env.value: key.hex() for env, key in identity._PUBLIC_KEYS.items()},
            {
                "production": "e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242d",
                "test": "40055058a4ee38156a06562e52eece92a771bcd8346a8c4615cb7376eddf72ec",
            },
        )


class TelegramIdentitySignatureTests(unittest.TestCase):
    def setUp(self):
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        except ImportError:
            self.skipTest("cryptography is not installed")
        self.keys = {env: Ed25519PrivateKey.generate() for env in identity.TelegramEnvironment}
        pins = {env: key.public_key().public_bytes_raw() for env, key in self.keys.items()}
        self.enterContext(patch.dict(identity._PUBLIC_KEYS, pins, clear=True))

    def signed(self, data, environment=PROD, padded=False):
        check = f"{BOT_ID}:WebAppData\n" + "\n".join(f"{k}={data[k]}" for k in sorted(data))
        signature = base64.urlsafe_b64encode(self.keys[environment].sign(check.encode())).decode()
        # The legacy hash is not part of Telegram's third-party signature.
        return urlencode({"signature": signature if padded else signature.rstrip("="), "hash": "c" * 64} | data)

    def verify(self, raw, *, bot_id=BOT_ID, environment=PROD):
        return identity.verify_telegram_identity(raw, bot_id=bot_id, environment=environment, now=NOW)

    def test_signature_accepts_canonical_padded_and_unpadded_syntax(self):
        for padded in (False, True):
            with self.subTest(padded=padded):
                raw = self.signed(fields(query_id="q + space"), padded=padded)
                self.assertEqual(self.verify(raw).owner_id, OWNER_ID)
                # Equivalent URL encoding and pair order do not change signed field values.
                reordered = "&".join(reversed(raw.split("&"))).replace("+", "%20")
                self.assertEqual(self.verify(reordered).owner_id, OWNER_ID)

    def test_signature_requires_exact_bot_and_environment(self):
        production = self.signed(fields())
        testing = self.signed(fields(), TEST)
        self.assertEqual(self.verify(testing, environment=TEST).environment, TEST)
        for raw, bot_id, environment in (
            (production, BOT_ID + 1, PROD),
            (production, BOT_ID, TEST),
            (testing, BOT_ID, PROD),
        ):
            with (
                self.subTest(bot_id=bot_id, environment=environment),
                self.assertRaises(identity.TelegramIdentityError),
            ):
                self.verify(raw, bot_id=bot_id, environment=environment)

    def test_signature_refuses_changed_fields(self):
        raw = self.signed(fields())
        other_user = urlencode({"user": json.dumps({"id": OWNER_ID + 1})})
        modified = "&".join(other_user if pair.startswith("user=") else pair for pair in raw.split("&"))
        for candidate in (modified, raw.replace("fixture_7", "fixture_8"), raw + "&extra=1"):
            with self.subTest(candidate=candidate), self.assertRaises(identity.TelegramIdentityError):
                self.verify(candidate)
        self.assertEqual(self.verify(raw.replace("c" * 64, "d" * 64)).owner_id, OWNER_ID)


if __name__ == "__main__":
    unittest.main()
