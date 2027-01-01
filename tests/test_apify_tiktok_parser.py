"""Synthetic actor rows only; no external media, store or provider requests."""

import json
import unittest
from copy import deepcopy

from core.apify_tiktok import TikTokResponseError, TikTokVideoRecord, parse_tiktok_video, tiktok_publication
from core.instagram_apify import APIFY_BODY_LIMIT

ID = "7000000000000000010"
OTHER = "7000000000000000011"
STORE = "Abcdef0123456789Z"
OTHER_STORE = "Abcdef0123456789Y"
CANONICAL = f"https://www.tiktok.com/@fixture/video/{ID}"
KEY = f"video-fixture-2026-{ID}.mp4"
RECORD = f"https://api.apify.com/v2/key-value-stores/{STORE}/records/{KEY}"


def row():
    return {
        "id": ID,
        "webVideoUrl": CANONICAL,
        "submittedVideoUrl": CANONICAL,
        "isSlideshow": False,
        "authorMeta": {"privateAccount": False},
        "videoMeta": {"downloadAddr": RECORD, "width": 1080, "height": 1920, "duration": 12.5, "format": "mp4"},
    }


def parse(value, canonical=CANONICAL, store_id=STORE):
    return parse_tiktok_video(json.dumps(value).encode(), canonical, store_id=store_id)


class TikTokActorParserTests(unittest.TestCase):
    def test_exact_record_and_optional_provider_metadata(self):
        value = row()
        result = parse([value])
        self.assertEqual(result, TikTokVideoRecord(ID, STORE, KEY, 1080, 1920, 12.5))
        self.assertEqual(result.record_url, RECORD)
        # README's compact example omits id, dimensions and slideshow flag.
        compact = {"webVideoUrl": CANONICAL, "videoMeta": {"downloadAddr": RECORD}}
        self.assertEqual(parse([compact]), TikTokVideoRecord(ID, STORE, KEY, None, None, None))
        self.assertEqual(parse([value], canonical=CANONICAL + "/").publication_id, ID)

    def test_canonical_publication_only(self):
        self.assertEqual(tiktok_publication(CANONICAL), CANONICAL)
        self.assertEqual(tiktok_publication(CANONICAL.replace("www.", "m.") + "/"), CANONICAL)
        for url in (
            CANONICAL.replace("/video/", "/photo/"),
            CANONICAL.replace("/video/", "/story/"),
            "https://vt.tiktok.com/SyntheticShare/",
            "https://www.tiktok.com/@fixture/live",
            "https://www.tiktok.com/@fixture/",
            CANONICAL + "?comment_id=1",
            CANONICAL + "?",
            CANONICAL + "#",
            CANONICAL.replace("https://", "http://"),
            CANONICAL.replace("www.tiktok.com", "www.tiktok.com.example"),
            CANONICAL.replace("www.tiktok.com", "fake@www.tiktok.com"),
            CANONICAL.replace("www.tiktok.com", "www.tiktok.com:443"),
            CANONICAL.replace("@fixture", "@fixture%2fother"),
            "\n" + CANONICAL,
            ID,
            None,
        ):
            with self.subTest(url=url):
                self.assertIsNone(tiktok_publication(url))
                with self.assertRaises(TikTokResponseError):
                    parse([row()], canonical=url)

    def test_identity_conflicts_and_unrelated_rows(self):
        for changed in (
            {"id": OTHER},
            {"id": int(ID)},
            {"webVideoUrl": CANONICAL.replace(ID, OTHER)},
            {"webVideoUrl": CANONICAL.replace("/video/", "/photo/")},
            {"webVideoUrl": CANONICAL + "?tracking=1"},
            {"submittedVideoUrl": CANONICAL.replace(ID, OTHER)},
            {"originalVideoDetail": {}},
            {"originalVideoDetail": {"id": ID}},
            {"webVideoUrl": None},
        ):
            with self.subTest(changed=changed), self.assertRaises(TikTokResponseError):
                parse([row() | changed])
        for bad in ([], [row(), row()], row(), [None], [1]):
            with self.subTest(invalid_type=type(bad)), self.assertRaises(TikTokResponseError):
                parse(bad)

    def test_denial_private_and_photo_signals(self):
        for changed in (
            {"isSlideshow": True},
            {"isSlideshow": 0},
            {"isSlideshow": "false"},
            {"slideshowImageLinks": [{"downloadLink": RECORD}]},
            {"privateItem": True},
            {"isPrivate": True},
            {"isPublic": False},
            {"isPublic": "true"},
            {"requiresLogin": True},
            {"forFriend": True},
            {"isPaid": True},
            {"ageRestricted": True},
            {"authorMeta": {"privateAccount": True}},
            {"authorMeta": {"isPrivate": True}},
            {"authorMeta": []},
            {"error": "private"},
            {"errorCode": "INVALID_INPUT"},
            {"errorCode": "INVALID_URLS"},
        ):
            with self.subTest(changed=changed), self.assertRaises(TikTokResponseError):
                parse([row() | changed])
        for code in ("POST_NOT_FOUND_OR_PRIVATE", "POST_GEO_RESTRICTED", "POST_SENSITIVE"):
            with self.subTest(code=code), self.assertRaises(TikTokResponseError) as err:
                parse([{"url": CANONICAL, "errorCode": code, "error": "upstream text"}])
            self.assertEqual(err.exception.code, "apify_public_unverified")

    def test_only_exact_run_owned_mp4_record(self):
        for address in (
            RECORD.replace(STORE, OTHER_STORE),
            RECORD.replace(ID, OTHER),
            RECORD.replace("https://", "http://"),
            RECORD.replace("api.apify.com", "api.apify.com.evil.example"),
            RECORD.replace("api.apify.com", "fake@api.apify.com"),
            RECORD.replace("api.apify.com", "api.apify.com:443"),
            RECORD + "?token=hidden",
            RECORD + "#fragment",
            RECORD.replace("/records/", "/records/../records/"),
            RECORD.replace("video-fixture", "video-%2Ffixture"),
            RECORD.replace(".mp4", ".mp3"),
            RECORD.replace(".mp4", ".jpg"),
            RECORD.replace("video-fixture", "subtitle-fixture"),
            "https://v19-webapp.tiktok.com/video.mp4",
            "https://127.0.0.1/video.mp4",
            None,
        ):
            candidate = row()
            candidate["videoMeta"]["downloadAddr"] = address
            with self.subTest(address_type=type(address)), self.assertRaises(TikTokResponseError):
                parse([candidate])
        with self.assertRaises(TikTokResponseError):
            parse([row()], store_id=OTHER_STORE)
        with self.assertRaises(TikTokResponseError):
            parse([row()], store_id=None)

    def test_invalid_technical_metadata_and_restricted_fields(self):
        for changed in (
            {"format": "mp3"},
            {"width": 0},
            {"width": True},
            {"width": "1080"},
            {"height": 16385},
            {"height": -1},
            {"duration": 0},
            {"duration": -1},
            {"duration": True},
            {"duration": "12.5"},
            {"duration": float("nan")},
            {"duration": float("inf")},
            {"requiresLogin": True},
        ):
            candidate = row()
            candidate["videoMeta"].update(changed)
            with self.subTest(changed=changed), self.assertRaises(TikTokResponseError):
                parse([candidate])

    def test_no_subtitle_music_cover_or_other_provider_fields_are_exposed(self):
        candidate = deepcopy(row())
        candidate["musicMeta"] = {"playUrl": "https://invalid.example/protected.mp3"}
        candidate["videoMeta"]["subtitleLinks"] = [{"downloadLink": "https://invalid.example/s.vtt"}]
        candidate["videoMeta"]["coverUrl"] = "https://invalid.example/cover.jpg"
        candidate["mediaUrls"] = ["https://invalid.example/video.mp4"]
        self.assertEqual(parse([candidate]), parse([row()]))

    def test_duplicate_fields_and_malformed_or_oversized_json(self):
        text = json.dumps([row()]).encode()
        duplicate = b'[{"id":"other",' + text[2:]
        for payload in (b"", b"not-json", b"[]" + b" " * APIFY_BODY_LIMIT, duplicate, b"[NaN]", b"\xff", text[:-1]):
            with self.subTest(length=len(payload)), self.assertRaises(TikTokResponseError):
                parse_tiktok_video(payload, CANONICAL, store_id=STORE)


if __name__ == "__main__":
    unittest.main()
