"""Authenticated run-owned KVS paths, never provider-shared auth URLs."""

import json
import unittest
from dataclasses import asdict

from core.apify_provider_record import ProviderResponseError
from core.apify_recorded import parse_recorded_video
from core.apify_social import SocialResponseError, parse_vk_record
from core.apify_tiktok import parse_tiktok_video
from tests import test_apify_recorded_parser as recorded
from tests import test_apify_social as social
from tests import test_apify_tiktok_parser as tiktok

SIGNATURE = "fixtureSignature123_-"


class SignedRecordTests(unittest.TestCase):
    def test_documented_record_signature_discarded_in_all_kvs_types(self):
        for platform, source, post_id in recorded.CASES:
            item = recorded.row(platform, source, post_id)
            expected = parse_recorded_video(json.dumps([item]).encode(), platform, source, store_id=recorded.STORE)
            item["video"] += "?signature=" + SIGNATURE
            result = parse_recorded_video(json.dumps([item]).encode(), platform, source, store_id=recorded.STORE)
            with self.subTest(platform=platform):
                self.assertEqual(result, expected)
                self.assertNotIn(SIGNATURE, repr(result))
                self.assertNotIn("?", result.record_url)
        clip = tiktok.row()
        expected = tiktok.parse([clip])
        clip["videoMeta"]["downloadAddr"] += "?signature=" + SIGNATURE
        result = parse_tiktok_video(json.dumps([clip]).encode(), tiktok.CANONICAL, store_id=tiktok.STORE)
        self.assertEqual(result, expected)
        self.assertNotIn(SIGNATURE, repr(result))
        self.assertNotIn("?", result.record_url)
        vk = social._vk()
        expected = parse_vk_record(social._payload([vk]), social._VK, store_id=social._STORE)
        vk["savedFile"]["url"] += "?signature=" + SIGNATURE
        result = parse_vk_record(social._payload([vk]), social._VK, store_id=social._STORE)
        self.assertEqual(result, expected)
        self.assertNotIn(SIGNATURE, repr(asdict(result)))

    def test_signed_url_not_authorization_or_arbitrary_query(self):
        bad_suffixes = (
            "?signature=",
            "?signature=x&signature=y",
            "?signature=x&token=y",
            "?signature=x#fragment",
            "?signature=%0a",
            "?signature=x/y",
            "?signature=" + "a" * 513,
            "?token=x",
            "?",
            "?signature=x\n",
        )
        for suffix in bad_suffixes:
            with self.subTest(suffix=suffix[:40]):
                platform, source, post_id = recorded.CASES[0]
                item = recorded.row(platform, source, post_id)
                item["video"] += suffix
                with self.assertRaises(ProviderResponseError):
                    parse_recorded_video(json.dumps([item]).encode(), platform, source, store_id=recorded.STORE)
                clip = tiktok.row()
                clip["videoMeta"]["downloadAddr"] += suffix
                with self.assertRaises(ProviderResponseError):
                    parse_tiktok_video(json.dumps([clip]).encode(), tiktok.CANONICAL, store_id=tiktok.STORE)
                vk = social._vk()
                vk["savedFile"]["url"] += suffix
                with self.assertRaises(SocialResponseError):
                    parse_vk_record(social._payload([vk]), social._VK, store_id=social._STORE)

    def test_signature_never_permits_another_store_or_record(self):
        platform, source, post_id = recorded.CASES[0]
        for field in ("store", "key", "host"):
            item = recorded.row(platform, source, post_id)
            replacement = {
                "store": (recorded.STORE, "Abcdef0123456789Y"),
                "key": (post_id + ".mp4", "DifferentID.mp4"),
                "host": ("api.apify.com", "api.apify.com.example.org"),
            }[field]
            item["video"] = item["video"].replace(*replacement) + "?signature=" + SIGNATURE
            with self.subTest(field=field), self.assertRaises(ProviderResponseError):
                parse_recorded_video(json.dumps([item]).encode(), platform, source, store_id=recorded.STORE)
        vk = social._vk()
        vk["savedFile"]["url"] = (
            vk["savedFile"]["url"].replace(social._KEY, "unrelated.mp4") + "?signature=" + SIGNATURE
        )
        with self.assertRaises(SocialResponseError):
            parse_vk_record(social._payload([vk]), social._VK, store_id=social._STORE)

    def test_vk_auxiliary_short_alias_not_required_or_retained(self):
        expected = parse_vk_record(social._payload([social._vk()]), social._VK, store_id=social._STORE)
        for share in (
            None,
            "https://vk.cc/FixtureSlug",
            "https://vkvideo.ru/share/FixtureSlug",
            "https://m.vk.com/s/FixtureSlug",
        ):
            item = social._vk() | {"shareUrl": share}
            actual = parse_vk_record(social._payload([item]), social._VK, store_id=social._STORE)
            self.assertEqual(actual, expected)
            self.assertNotIn("FixtureSlug", repr(actual))
        for share in (
            "https://vkvideo.ru/video-99_999",
            "https://vkvideo.ru/clip-99_999",
            "https://vk.cc/FixtureSlug?token=x",
            "https://vk.cc/FixtureSlug#fragment",
            "https://fake@vk.cc/FixtureSlug",
            "https://evil.example/FixtureSlug",
            "https://vkvideo.ru/live/FixtureSlug",
        ):
            with self.subTest(share=share), self.assertRaises(SocialResponseError):
                parse_vk_record(
                    social._payload([social._vk() | {"shareUrl": share}]), social._VK, store_id=social._STORE
                )
        mismatch = social._vk() | {"url": "https://vkvideo.ru/video-99_999", "shareUrl": "https://vk.cc/FixtureSlug"}
        with self.assertRaises(SocialResponseError):
            parse_vk_record(social._payload([mismatch]), social._VK, store_id=social._STORE)


if __name__ == "__main__":
    unittest.main()
