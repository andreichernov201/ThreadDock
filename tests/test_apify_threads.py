"""Synthetic public Threads results; no provider runs or remote files."""

import json
import unittest

from core.apify_social import SocialResponseError
from core.apify_threads import (
    THREADS_ACTOR_ID,
    THREADS_ACTOR_MEMORY_MIB,
    THREADS_ACTOR_SLUG,
    THREADS_MAX_CHARGE_MICROUSD,
    canonical_threads,
    parse_threads_direct,
    threads_actor_input,
    threads_media_kind,
    threads_publication_id,
)
from core.instagram_apify import APIFY_BODY_LIMIT

_POST = "https://www.threads.com/@fixture/post/DTestMedia_"
_CODE = "DTestMedia_"
_PHOTO = "https://scontent-test-1.cdninstagram.com/v/t51.1-15/fixture1_n.jpg?_nc_sid=fixture&oh=photo"
_VIDEO = "https://scontent-test-1.xx.fbcdn.net/o1/v/t2/f2/m367/fixture2.mp4?oh=video&oe=123"
_PHOTO_WEBP = "https://scontent-test-2.cdninstagram.com/v/t51.1-15/fixture3_n.webp?oh=photo3"


def _row(urls=(_PHOTO, _VIDEO, _PHOTO_WEBP), *, media_type="carousel"):
    return {
        "source": "threads",
        "inputUrl": _POST,
        "url": _POST,
        "code": _CODE,
        "status": "ready",
        "mediaType": media_type,
        "mediaCount": len(urls),
        "directUrls": list(urls),
        "downloadUrls": [f"https://rehost.example/fixture{index}" for index in range(len(urls))],
        "thumbnailUrl": "https://rehost.example/poster.jpg",
    }


def _payload(*rows):
    return json.dumps(rows, separators=(",", ":")).encode()


class ThreadsActorTests(unittest.TestCase):
    def test_exact_input_and_fixed_cost(self):
        self.assertEqual(THREADS_ACTOR_ID, "Iuv7xSdrL2YIgpwlH")
        self.assertEqual(THREADS_ACTOR_SLUG, "hipersoft~threads-downloader")
        self.assertEqual(THREADS_ACTOR_MEMORY_MIB, 512)
        self.assertEqual(THREADS_MAX_CHARGE_MICROUSD, 3_050)
        self.assertEqual(canonical_threads("https://threads.net/@Fixture/post/DTestMedia_/"), _POST)
        self.assertEqual(threads_publication_id(_POST), _CODE)
        self.assertEqual(threads_publication_id(_POST.replace(_CODE, "A" * 64)), "A" * 64)
        self.assertEqual(
            threads_actor_input(_POST),
            {"postUrls": [_POST], "maxItems": 1, "proxyConfiguration": {"useApifyProxy": False}},
        )
        for address in ("https://threads.net/@Fixture/post/DTestMedia_/", None):
            with self.subTest(address=address), self.assertRaises(SocialResponseError):
                threads_actor_input(address)

    def test_only_full_first_party_post_addresses(self):
        for url in (
            "https://www.threads.com/@fixture",
            "https://www.threads.com/t/DTestMedia_",
            _POST + "/media",
            _POST + "?igsh=share",
            _POST + "#fragment",
            _POST.replace("www.threads.com", "www.threads.com.evil.example"),
            _POST.replace("www.threads.com", "www.threads.com:443"),
            _POST.replace("www.threads.com", "user@www.threads.com"),
            _POST.replace("DTest", "%44Test"),
            _POST.replace("https:", "http:"),
        ):
            with self.subTest(url=url):
                self.assertIsNone(canonical_threads(url))
                self.assertIsNone(threads_publication_id(url))

    def test_complete_ordered_mixed_carousel_uses_only_direct_media(self):
        result = parse_threads_direct(_payload(_row()), _POST)
        self.assertEqual(result.publication_id, _CODE)
        self.assertEqual(
            [(item.kind, item.url) for item in result.items],
            [("photo", _PHOTO), ("video", _VIDEO), ("photo", _PHOTO_WEBP)],
        )
        self.assertEqual(len({item.media_id for item in result.items}), 3)
        self.assertTrue(all(len(item.media_id) == 64 for item in result.items))
        self.assertTrue(all(item.width is None and item.height is None for item in result.items))

    def test_single_video_and_photo(self):
        for url, media_type, kind in ((_VIDEO, "video", "video"), (_PHOTO, "image", "photo")):
            with self.subTest(media_type=media_type):
                result = parse_threads_direct(_payload(_row((url,), media_type=media_type)), _POST)
                self.assertEqual(len(result.items), 1)
                self.assertEqual((result.items[0].kind, result.items[0].url), (kind, url))
                self.assertEqual(threads_media_kind(url), kind)

    def test_rejects_mismatched_post_and_providers(self):
        for edits in (
            {"code": "other"},
            {"code": None},
            {"inputUrl": _POST.replace("fixture", "other")},
            {"url": _POST.replace(_CODE, "other")},
            {"url": _POST + "?id=other"},
            {"source": "instagram"},
            {"status": "queued"},
        ):
            with self.subTest(edits=edits), self.assertRaisesRegex(SocialResponseError, "^apify_invalid_response$"):
                parse_threads_direct(_payload(_row() | edits), _POST)

    def test_rejects_explicit_access_restrictions(self):
        for edits in (
            {"status": "failed"},
            {"isPrivate": True},
            {"is_public": False},
            {"visibility": "followers"},
            {"ageLimit": 18},
            {"loginRequired": True},
            {"requiresAuth": True},
            {"hasDigitalRightsManagement": True},
            {"hasDRM": True},
            {"author": {"private": True}},
            {"membersOnly": True},
            {"paywalled": True},
        ):
            with self.subTest(edits=edits), self.assertRaisesRegex(SocialResponseError, "^apify_public_unverified$"):
                parse_threads_direct(_payload(_row() | edits), _POST)

    def test_rejects_incomplete_ambiguous_or_malformed_result(self):
        row = _row()
        for payload in (
            _payload(row | {"mediaCount": 4}),
            _payload(row | {"mediaCount": True}),
            _payload(row | {"directUrls": [_PHOTO, None, _PHOTO_WEBP]}),
            _payload(row | {"directUrls": [], "mediaCount": 0}),
            _payload(row | {"directUrls": [_PHOTO, _PHOTO.replace("oh=photo", "oh=other"), _VIDEO]}),
            _payload(row | {"directUrls": [_PHOTO, _PHOTO.replace("scontent-test-1", "scontent-test-2"), _VIDEO]}),
            _payload(_row((_PHOTO,), media_type="video")),
            _payload(_row((_VIDEO,), media_type="image")),
            _payload(_row((_VIDEO,), media_type="carousel")),
            _payload(row | {"mediaType": "audio"}),
            _payload(row, row),
            _payload(),
            b'[{"status":"failed","status":"ready"}]',
            b'[{"status":NaN}]',
            b"[" + b" " * APIFY_BODY_LIMIT + b"]",
        ):
            with (
                self.subTest(payload=payload[:64]),
                self.assertRaisesRegex(SocialResponseError, "^apify_invalid_response$"),
            ):
                parse_threads_direct(payload, _POST)

    def test_rejects_noncdn_nonprogressive_and_ambiguous_media(self):
        for url in (
            _VIDEO.replace(".mp4?", ".m3u8?"),
            _VIDEO.replace(".mp4?", ".mpd?"),
            _VIDEO.replace(".mp4?", ".mp3?"),
            _VIDEO.replace(".mp4?", "%2Emp4?"),
            _VIDEO.replace("fbcdn.net", "fbcdn.net.example"),
            _VIDEO.replace("fbcdn.net", "fbcdn.net:443"),
            _VIDEO.replace("fbcdn.net", "fbcdn.net."),
            _VIDEO.replace("fbcdn.net", "fbcdn.net@127.0.0.1"),
            _VIDEO.replace("/o1/", "/../"),
            _VIDEO + "#fragment",
            _VIDEO.replace("https://", "http://"),
            "https://fbcdn.net/fixture.mp4",
            "https://api.apify.com/v2/key-value-stores/a/records/fixture.mp4",
            "https://rehost.example/video.mp4",
            None,
        ):
            with self.subTest(url=url):
                self.assertIsNone(threads_media_kind(url))
                with self.assertRaisesRegex(SocialResponseError, "^apify_invalid_response$"):
                    parse_threads_direct(_payload(_row((_PHOTO, url))), _POST)
