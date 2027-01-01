"""Synthetic one-result fixtures for documented TrueFetch/AgentX schemas."""

import json
import unittest

from core.apify_provider_record import ProviderResponseError, ProviderVideoRecord
from core.apify_recorded import parse_recorded_video, recorded_publication, recorded_publication_id
from core.instagram_apify import APIFY_BODY_LIMIT

STORE = "Abcdef0123456789Z"
PREFIX = "a" * 64
YT_ID = "AbCdEf_1234"
RU_ID = "abcdef0123456789abcdef0123456789"
VOD_ID = "v1234567890"
CLIP_ID = "SyntheticClip-aBcz123"
CASES = (
    ("youtube", f"https://www.youtube.com/watch?v={YT_ID}", YT_ID),
    ("rutube", f"https://rutube.ru/video/{RU_ID}/", RU_ID),
    ("twitch", "https://www.twitch.tv/videos/1234567890", VOD_ID),
    ("twitch", f"https://clips.twitch.tv/{CLIP_ID}", CLIP_ID),
)


def key(identity):
    return f"video-{PREFIX}-{identity}.mp4"


def row(platform, url, identity):
    return {
        "platform": platform,
        "id": identity,
        "source_url": url,
        "status": "success",
        "media_type": "clip" if platform == "twitch" and "clips.twitch.tv/" in url else "video",
        "live_status": "was_live" if identity == VOD_ID else "not_live",
        "availability": "public",
        "age_limit": 0,
        "file_ext": "mp4",
        "width": 1080,
        "height": 1920,
        "duration": 12.5,
        "file_size": 1024,
        "video": f"https://api.apify.com/v2/key-value-stores/{STORE}/records/{key(identity)}",
    }


def parse(value, platform, url, store_id=STORE):
    return parse_recorded_video(json.dumps(value).encode(), platform, url, store_id=store_id)


class RecordedActorParserTests(unittest.TestCase):
    def test_exact_recorded_id_and_store(self):
        for platform, url, identity in CASES:
            with self.subTest(platform=platform, identity=identity):
                self.assertEqual(recorded_publication(platform, url), url)
                self.assertEqual(recorded_publication_id(platform, url), identity)
                self.assertEqual(
                    parse([row(platform, url, identity)], platform, url),
                    ProviderVideoRecord(identity, STORE, key(identity), 1080, 1920, 12.5, 1024),
                )

    def test_ordinary_aliases_only(self):
        for platform, alias, expected in (
            ("youtube", f"https://youtu.be/{YT_ID}", CASES[0][1]),
            ("youtube", f"https://www.youtube.com/shorts/{YT_ID}/", CASES[0][1]),
            ("rutube", f"https://www.rutube.ru/shorts/{RU_ID.upper()}/", f"https://rutube.ru/shorts/{RU_ID}/"),
            ("twitch", f"https://www.twitch.tv/fixture/clip/{CLIP_ID}/", CASES[3][1]),
        ):
            with self.subTest(platform=platform, alias=alias):
                self.assertEqual(recorded_publication(platform, alias), expected)
        for platform, bad in (
            ("youtube", f"https://music.youtube.com/watch?v={YT_ID}"),
            ("youtube", f"https://www.youtube.com/live/{YT_ID}"),
            ("youtube", f"https://www.youtube.com/watch?v={YT_ID}&list=playlist"),
            ("youtube", f"https://www.youtube.com/watch?v={YT_ID}&v={YT_ID}"),
            ("youtube", f"https://youtu.be/{YT_ID}?t=10"),
            ("rutube", f"https://rutube.ru/video/{RU_ID}/?p=token"),
            ("rutube", f"https://rutube.ru/play/embed/{RU_ID}/"),
            ("rutube", f"https://rutube.ru/live/{RU_ID}/"),
            ("twitch", "https://www.twitch.tv/fixture"),
            ("twitch", "https://www.twitch.tv/videos/1234567890?t=2m"),
            ("twitch", f"https://clips.twitch.tv/{CLIP_ID}?token=secret"),
            ("twitch", "https://clips.twitch.tv/abc%2Fdef"),
            ("twitch", "https://clips.twitch.tv/embed"),
            ("twitch", "https://clips.twitch.tv/create"),
            ("twitch", "https://www.twitch.tv:443/videos/1234567890"),
            ("youtube", f"https://fake@www.youtube.com/watch?v={YT_ID}"),
            ("rutube", f"https://rutube.ru.example/video/{RU_ID}/"),
            ("rutube", f"https://rutube.ru/video/{RU_ID}/?"),
            ("youtube", "\n" + CASES[0][1]),
            ("other", CASES[0][1]),
        ):
            with self.subTest(platform=platform, bad=bad):
                self.assertIsNone(recorded_publication(platform, bad))

    def test_source_identity_mismatches(self):
        for platform, url, identity in CASES:
            for changed in (
                {"id": "other"},
                {"platform": "other"},
                {"source_url": CASES[0][1] if platform != "youtube" else CASES[1][1]},
                {"source_url": "https://127.0.0.1/"},
                {"status": "error"},
                {"media_type": "audio"},
            ):
                with self.subTest(platform=platform, changed=changed), self.assertRaises(ProviderResponseError):
                    parse([row(platform, url, identity) | changed], platform, url)

    def test_live_and_denied_or_protected_records_never_granted(self):
        for platform, url, identity in CASES:
            for changed in (
                {"status": "not_found"},
                {"availability": "private"},
                {"availability": "unlisted"},
                {"availability": None},
                {"live_status": "is_live"},
                {"live_status": "is_upcoming"},
                {"live_status": "post_live"},
                {"live_status": None},
                {"age_limit": 18},
                {"age_limit": True},
                {"isPrivate": True},
                {"requiresLogin": True},
                {"has_drm": True},
                {"digital_rights_management": True},
                {"has_digital_rights_management": True},
                {"digital_rights_management_text": "DRM"},
                {"is_live": True},
                {"is_upcoming": True},
                {"has_audio_mute_requirement": True},
                {"is_embeddable": False},
            ):
                with self.subTest(platform=platform, changed=changed), self.assertRaises(ProviderResponseError) as err:
                    parse([row(platform, url, identity) | changed], platform, url)
                self.assertEqual(err.exception.code, "apify_public_unverified")

    def test_only_exact_kvs_mp4_record_from_this_run(self):
        for platform, url, identity in CASES:
            item = row(platform, url, identity)
            addr = item["video"]
            for bad in (
                addr.replace(STORE, "Abcdef0123456789Y"),
                addr.replace(identity + ".mp4", "other.mp4"),
                addr.replace(PREFIX, "not-documented-hash"),
                addr.replace("api.apify.com", "api.apify.com.evil"),
                addr.replace("api.apify.com", "x@api.apify.com"),
                addr.replace("/records/", "/records/../records/"),
                addr + "?token=hidden",
                addr + "#frag",
                addr.replace(".mp4", ".mp3"),
                "https://cdn.example/video.mp4",
                None,
            ):
                with self.subTest(platform=platform, bad_type=type(bad)), self.assertRaises(ProviderResponseError):
                    parse([item | {"video": bad}], platform, url)
            with self.assertRaises(ProviderResponseError):
                parse([item], platform, url, store_id="Abcdef0123456789Y")

    def test_size_duration_and_codec_metadata(self):
        platform, url, identity = CASES[0]
        item = row(platform, url, identity)
        for changed in (
            {"file_ext": "mp3"},
            {"width": 0},
            {"height": True},
            {"width": "1080"},
            {"duration": -1},
            {"duration": float("inf")},
            {"duration": float("nan")},
            {"file_size": True},
            {"file_size": 0},
            {"file_size": 2**63},
        ):
            with self.subTest(changed=changed), self.assertRaises(ProviderResponseError):
                parse([item | changed], platform, url)
        value = item | {"width": None, "height": None, "duration": None, "file_size": None}
        self.assertEqual(
            parse([value], platform, url), ProviderVideoRecord(identity, STORE, key(identity), None, None, None)
        )

    def test_no_other_data_reaches_caller_and_no_extra_rows(self):
        platform, url, identity = CASES[0]
        item = row(platform, url, identity)
        extended = item | {
            "audio_artist": "fixture",
            "media_url": "https://invalid.example/audio.mp3",
            "comments": "https://invalid.example/private.json",
            "subtitles": ["en"],
        }
        self.assertEqual(parse([extended], platform, url), parse([item], platform, url))
        for bad in ([], [item, item], item, [None]):
            with self.subTest(kind=type(bad)), self.assertRaises(ProviderResponseError):
                parse(bad, platform, url)
        duplicate = b'[{"id":"other",' + json.dumps([item]).encode()[2:]
        for payload in (duplicate, b"[]" + b" " * APIFY_BODY_LIMIT, b"[NaN]", b"broken json"):
            with self.subTest(size=len(payload)), self.assertRaises(ProviderResponseError):
                parse_recorded_video(payload, platform, url, store_id=STORE)


if __name__ == "__main__":
    unittest.main()
