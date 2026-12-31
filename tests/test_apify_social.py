"""Synthetic provider replies; no real media, credentials or actor calls."""

import json
import unittest
from dataclasses import asdict

from core.apify_social import (
    SOCIAL_ACTORS,
    SocialResponseError,
    canonical_social,
    parse_social_direct,
    parse_vk_record,
    social_actor_input,
    social_publication_id,
)
from core.instagram_apify import APIFY_BODY_LIMIT

_X = "https://x.com/fixture/status/1234567890123456789"
_PIN = "https://www.pinterest.com/pin/123456789012345678/"
_VK = "https://vkvideo.ru/video-123456_456789"
_STORE = "Abcdefgh123456789"
_X_ID = "1234567890123456789"
_PIN_ID = "123456789012345678"
_VK_ID = "-123456_456789"
_KEY = "video_-123456_456789_720.mp4"
_DIGEST = "ab" * 32


def _payload(rows):
    return json.dumps(rows).encode()


def _x_image(index=1, count=1, media_id="123456789001"):
    return {
        "target": _X,
        "targetType": "tweet",
        "tweetId": _X_ID,
        "tweetUrl": _X,
        "mediaType": "image",
        "mediaIndex": index,
        "attachmentCount": count,
        "mediaId": media_id,
        "mediaUrl": f"https://pbs.twimg.com/media/photo_{media_id}?format=jpg&name=orig",
        "width": 1200,
        "height": 800,
        "contentType": "image/jpeg",
    }


def _x_video(index=1, count=1, media_id="123456789002"):
    base = f"https://video.twimg.com/ext_tw_video/{media_id}/vid/avc1/"
    return {
        **_x_image(index, count, media_id),
        "mediaType": "video",
        "mediaUrl": base + "640x360/low.mp4?tag=1",
        "contentType": "video/mp4",
        "durationMs": 8000,
        "videoVariants": [
            {"url": base + "1920x1080/high.mp4?tag=1", "bitrate": 4000000, "contentType": "video/mp4"},
            {"url": base + "640x360/low.mp4?tag=1", "bitrate": 400000, "contentType": "video/mp4"},
            {"url": "https://video.twimg.com/fixture.m3u8", "contentType": "application/x-mpegURL"},
        ],
    }


def _pin():
    return {
        "type": "pin",
        "id": _PIN_ID,
        "url": _PIN,
        "isVideo": True,
        "isPlayable": True,
        "videoUrl": "https://v1.pinimg.com/videos/mc/720p/aa/bb/cc/fixture.mp4",
        "videoDuration": 6.3,
        "isStoryPin": False,
        "isCarousel": False,
        "carouselCount": 0,
        "width": 1080,
        "height": 1920,
        "imageUrl": "https://i.pinimg.com/originals/cover.jpg",
    }


def _photo_pin():
    base = "https://i.pinimg.com"
    image = "ab/cd/ef/abcdef123456.jpg"
    return {
        "type": "pin",
        "id": _PIN_ID,
        "url": _PIN,
        "isVideo": False,
        "videoUrl": "",
        "isStoryPin": False,
        "isCarousel": False,
        "width": 1920,
        "height": 2560,
        "imageUrl": f"{base}/736x/{image}",
        "imageUrls": {"original": f"{base}/originals/{image}", "736x": f"{base}/736x/{image}"},
    }


def _detail_photo_pin():
    # Recorded pin_detail response shape, with the original ID and CDN path
    # replaced by fixture values. The Actor omitted both carousel flags.
    base = "https://i.pinimg.com"
    image = "ab/cd/ef/0123456789abcdef0123456789abcdef.jpg"
    return {
        "type": "pin",
        "id": _PIN_ID,
        "url": _PIN,
        "isVideo": False,
        "source": "pin_detail",
        "detailsFetched": True,
        "sourceUrls": [_PIN],
        "width": 1963,
        "height": 2902,
        "imageUrl": f"{base}/originals/{image}",
        "imageUrls": {
            name: f"{base}/{size}/{image}"
            for name, size in (
                ("170x", "236x"),
                ("236x", "236x"),
                ("474x", "474x"),
                ("564x", "564x"),
                ("736x", "736x"),
                ("original", "originals"),
                ("thumbnail", "236x"),
            )
        },
    }


def _vk():
    return {
        "videoId": _VK_ID,
        "ownerId": -123456,
        "url": _VK,
        "shareUrl": _VK,
        "type": "video",
        "liveStatus": None,
        "externalUrl": None,
        "canPlay": True,
        "restriction": None,
        "duration": 15,
        "width": 1920,
        "height": 1080,
        "savedFileStatus": "saved",
        "savedFile": {
            "key": _KEY,
            "url": f"https://api.apify.com/v2/key-value-stores/{_STORE}/records/{_KEY}",
            "quality": "720",
            "sizeBytes": 1234567,
            "sha256": _DIGEST,
        },
    }


class SocialContractTests(unittest.TestCase):
    def test_fixed_actor_specs_and_exact_inputs(self):
        expected = {
            "x": ("dvr57lWLZ9YlFVct4", 10000, "direct"),
            "pinterest": ("EwIy6hmAIkV86xJUC", 10000, "direct"),
            "vk": ("VGN747JjrqIIs55qv", 25000, "kvs"),
        }
        self.assertEqual({k: (v.actor_id, v.max_charge_microusd, v.mode) for k, v in SOCIAL_ACTORS.items()}, expected)
        self.assertEqual(
            social_actor_input("x", _X),
            {
                "target": "tweets",
                "tweetTargets": [_X],
                "replyScope": "none",
                "mediaTypes": ["image", "video", "gif"],
                "maxItems": 4,
            },
        )
        self.assertEqual(
            social_actor_input("pinterest", _PIN),
            {
                "startUrls": [_PIN],
                "maxItems": 1,
                "includeDetails": True,
                "includeComments": False,
                "includeRelatedPins": False,
            },
        )
        vk = social_actor_input("vk", _VK)
        self.assertEqual(vk["videoUrls"], [_VK_ID])
        self.assertEqual((vk["maxItems"], vk["maxItemsPerInput"], vk["maxSavedFiles"]), (1, 1, 1))
        self.assertTrue(vk["saveVideoFiles"])
        self.assertEqual(vk["savedFileQuality"], "1080")
        self.assertEqual(vk["proxyConfiguration"], {"useApifyProxy": False})

    def test_canonical_publication_and_id(self):
        for provider, raw, target, uid in (
            ("x", _X.replace("x.com/fixture", "twitter.com/Fixture") + "/", _X, _X_ID),
            ("pinterest", _PIN.replace("www.pinterest.com/pin/", "pinterest.ru/pin/a-thing--"), _PIN, _PIN_ID),
            ("vk", _VK.replace("vkvideo.ru", "m.vk.com"), _VK, _VK_ID),
            ("vk", _VK.replace("video-", "clip-"), _VK.replace("video-", "clip-"), _VK_ID),
        ):
            with self.subTest(provider=provider, raw=raw):
                self.assertEqual(canonical_social(provider, raw), target)
                self.assertEqual(social_publication_id(provider, raw), uid)

    def test_reject_selectors_short_private_or_opaque_urls(self):
        for provider, raw in (
            ("x", _X + "?secret=do-not-export"),
            ("x", _X + "/photo/2"),
            ("x", _X + "#x"),
            ("x", _X.replace("x.com", "x.com.example")),
            ("x", _X.replace("x.com", "wrong@x.com")),
            ("x", _X.replace("https", "http")),
            ("x", _X.replace("x.com", "x.com:443")),
            ("x", "https://x.com/fixture"),
            ("x", _X + "\n"),
            ("x", _X.replace("/status", "\\status")),
            ("pinterest", "https://pin.it/token"),
            ("pinterest", _PIN + "?foo=bar"),
            ("pinterest", "https://pinterest.com/a/board"),
            ("vk", _VK + "?access_key=secret"),
            ("vk", "https://vkvideo.ru/playlist/-1_2"),
            ("vk", "https://vkvideo.ru/video_ext.php?oid=-1&id=2"),
        ):
            with self.subTest(provider=provider, raw=raw):
                self.assertIsNone(canonical_social(provider, raw))
                with self.assertRaises(SocialResponseError):
                    social_actor_input(provider, raw)

    def test_x_preserves_order_and_highest_matching_rendition(self):
        img, vid = _x_image(1, 2), _x_video(2, 2)
        # Higher-bitrate unrelated media must not replace the exact child.
        vid["videoVariants"].append(
            {
                "url": "https://video.twimg.com/ext_tw_video/123/vid/avc1/fake.mp4",
                "bitrate": 80000000,
                "contentType": "video/mp4",
            }
        )
        result = parse_social_direct(_payload([vid, img]), "x", _X)
        self.assertEqual(result.publication_id, _X_ID)
        self.assertEqual(
            [(i.kind, i.media_id) for i in result.items], [("photo", img["mediaId"]), ("video", vid["mediaId"])]
        )
        self.assertEqual(result.items[1].url, vid["videoVariants"][0]["url"])
        self.assertEqual(result.items[1].width, None)
        self.assertEqual(result.items[0].height, 800)
        self.assertEqual(set(asdict(result)), {"publication_id", "items"})
        self.assertEqual(set(asdict(result.items[0])), {"kind", "url", "media_id", "width", "height"})

    def test_x_gif_keeps_motion(self):
        gif = _x_video()
        gif.update(mediaType="gif", mediaUrl="https://video.twimg.com/tweet_video/fixture.mp4", videoVariants=[])
        result = parse_social_direct(_payload([gif]), "x", _X)
        self.assertEqual(result.items[0].kind, "video")
        self.assertEqual(result.items[0].url, gif["mediaUrl"])

    def test_x_reject_wrong_or_partial_album(self):
        variants = [
            {"attachmentCount": 2},
            {"attachmentCount": None},
            {"mediaIndex": 0},
            {"mediaIndex": True},
            {"mediaId": None},
            {"mediaId": "not-an-id"},
            {"tweetId": "999"},
            {"targetType": "profile"},
            {"tweetUrl": _X.replace(_X_ID, "999")},
            {"target": _X.replace(_X_ID, "999")},
            {"isPrivate": True},
            {"isProtected": True},
            {"ageRestricted": True},
            {"mediaType": "unknown"},
            {"mediaUrl": "https://evil.example/media/fixture.jpg"},
            {"mediaUrl": "https://pbs.twimg.com/profile_images/fixture.jpg"},
            {"mediaUrl": "https://pbs.twimg.com@evil.example/media/fixture.jpg"},
            {"width": True},
        ]
        for patch in variants:
            with self.subTest(patch=patch):
                with self.assertRaises(SocialResponseError):
                    parse_social_direct(_payload([{**_x_image(), **patch}]), "x", _X)
        for rows in (
            [_x_image(1, 2), _x_video(1, 2)],
            [_x_image(1, 2), _x_image(2, 2)],
            [_x_image(1, 2), {**_x_image(2, 2, "999"), "mediaUrl": _x_image()["mediaUrl"]}],
            [_x_image(1, 2), _x_video(2, 1)],
        ):
            with self.subTest(rows=len(rows)):
                with self.assertRaises(SocialResponseError):
                    parse_social_direct(_payload(rows), "x", _X)

    def test_x_video_requires_same_media_progressive(self):
        for url in (
            "https://video.twimg.com/ext_tw_video/999/vid/avc1/fixture.mp4",
            "https://video.twimg.com/tweet_video/fixture.mp4",
            "https://video.twimg.com/fixture.m3u8",
            "https://evil.example/fixture.mp4",
            "https://video.twimg.com/../fixture.mp4",
        ):
            with self.subTest(url=url):
                with self.assertRaises(SocialResponseError):
                    parse_social_direct(_payload([{**_x_video(), "mediaUrl": url, "videoVariants": []}]), "x", _X)

    def test_pinterest_direct_mp4_only(self):
        result = parse_social_direct(_payload([_pin()]), "pinterest", _PIN)
        self.assertEqual(result.publication_id, _PIN_ID)
        self.assertEqual(result.items[0].url, _pin()["videoUrl"])
        self.assertEqual(result.items[0].kind, "video")
        self.assertIsNone(result.items[0].width)
        for patch in (
            {"id": "999"},
            {"url": _PIN.replace(_PIN_ID, "999")},
            {"isStoryPin": True},
            {"isStoryPin": None},
            {"isCarousel": True},
            {"carouselCount": 2},
            {"isVideo": False},
            {"isPlayable": False},
            {"storyPinData": {"pages": [1]}},
            {"isPublic": False},
            {"videoUrl": "https://v1.pinimg.com/videos/fixture.m3u8"},
            {"videoUrl": "https://v1.pinimg.com.evil.example/videos/foo/fixture.mp4"},
        ):
            with self.subTest(patch=patch):
                with self.assertRaises(SocialResponseError):
                    parse_social_direct(_payload([{**_pin(), **patch}]), "pinterest", _PIN)

    def test_pinterest_photo_uses_original_before_largest_available(self):
        row = _photo_pin()
        result = parse_social_direct(_payload([row]), "pinterest", _PIN)
        self.assertEqual(result.publication_id, _PIN_ID)
        self.assertEqual(
            [(item.kind, item.media_id, item.url) for item in result.items],
            [("photo", _PIN_ID, row["imageUrls"]["original"])],
        )
        row.pop("imageUrls")
        row["isPlayable"] = False
        result = parse_social_direct(_payload([row]), "pinterest", _PIN)
        self.assertEqual(result.items[0].url, row["imageUrl"])

    def test_pinterest_unmarked_detail_photo_uses_exact_original(self):
        row = _detail_photo_pin()
        result = parse_social_direct(_payload([row]), "pinterest", _PIN)
        self.assertEqual(result.publication_id, _PIN_ID)
        self.assertEqual(
            [(item.kind, item.media_id, item.url) for item in result.items],
            [("photo", _PIN_ID, row["imageUrl"])],
        )

    def test_pinterest_unmarked_detail_photo_rejects_ambiguous_evidence(self):
        row = _detail_photo_pin()
        original = row["imageUrl"]
        resized = row["imageUrls"]["736x"]
        patches = (
            {"isVideo": None},
            {"isVideo": 0},
            {"isVideo": True},
            {"isStoryPin": False},
            {"isCarousel": False},
            {"isStoryPin": None, "isCarousel": None},
            {"isStoryPin": True},
            {"isCarousel": True},
            {"source": "search"},
            {"detailsFetched": False},
            {"detailsFetched": 1},
            {"sourceUrls": []},
            {"sourceUrls": [_PIN, _PIN]},
            {"sourceUrls": [_PIN.replace(_PIN_ID, "999")]},
            {"id": "999"},
            {"url": _PIN.replace(_PIN_ID, "999")},
            {"canonicalUrl": _PIN.replace(_PIN_ID, "999")},
            {"width": None},
            {"width": True},
            {"height": 0},
            {"height": 16385},
            {"imageUrl": resized},
            {"imageUrl": resized, "imageUrls": {"736x": resized}},
            {"imageUrl": resized, "imageUrls": {"original": resized}},
            {"imageUrls": {**row["imageUrls"], "736x": resized.replace("0123456789", "abcdef1234")}},
            {"imageUrls": {**row["imageUrls"], "736x": resized.replace("i.pinimg.com", "media.example")}},
            {"imageUrls": {"original": original, "slides": [resized]}},
            {"imageUrl": original.replace(".jpg", ".gif"), "imageUrls": {"original": original.replace(".jpg", ".gif")}},
            {"videoUrl": "https://v1.pinimg.com/videos/mc/720p/aa/bb/cc/fixture.mp4"},
            {"videoDuration": 6.3},
            {"videoDuration": True},
            {"isPlayable": True},
            {"storyPinData": {"pages": [1]}},
            {"carouselCount": 2},
            {"carouselCount": True},
            {"slides": [{"imageUrl": resized}]},
            {"slideCount": 2},
            {"carouselData": {"images": [resized]}},
            {"carouselItems": [resized]},
            {"mediaCount": 2},
            {"videoUrls": ["https://v1.pinimg.com/example.mp4"]},
            {"board": {"owner": {"isPrivate": True}}},
        )
        for patch in patches:
            with self.subTest(patch=patch):
                with self.assertRaises(SocialResponseError):
                    parse_social_direct(_payload([{**row, **patch}]), "pinterest", _PIN)
        for key in ("isVideo", "source", "detailsFetched", "sourceUrls", "width", "height", "imageUrl", "imageUrls"):
            with self.subTest(missing=key):
                with self.assertRaises(SocialResponseError):
                    parse_social_direct(_payload([{k: v for k, v in row.items() if k != key}]), "pinterest", _PIN)
        with self.assertRaises(SocialResponseError):
            parse_social_direct(_payload([row, row]), "pinterest", _PIN)

    def test_pinterest_photo_never_substitutes_a_cover_or_follows_foreign_media(self):
        still, video = _photo_pin(), _pin()
        cover = still["imageUrl"]
        for row in (
            {**video, "videoUrl": "", "imageUrl": cover},
            {**still, "isVideo": None},
            {**still, "isPlayable": True},
            {**still, "isStoryPin": True},
            {**still, "isCarousel": True},
            {**still, "carouselCount": 2},
            {**still, "storyPinData": {"pages": [{}]}},
            {**still, "board": {"owner": {"isPrivate": True}}},
            {**still, "imageUrls": {}, "imageUrl": cover.replace("i.pinimg.com", "i.pinimg.com.invalid")},
            {**still, "imageUrls": {}, "imageUrl": cover + "?arbitrary=selector"},
            {**still, "imageUrls": {}, "imageUrl": cover.replace("736x", "profiles")},
        ):
            with self.subTest(row=row):
                with self.assertRaises(SocialResponseError):
                    parse_social_direct(_payload([row]), "pinterest", _PIN)

    def test_vk_record_exact_store_key_size_sha(self):
        result = parse_vk_record(_payload([_vk()]), _VK, store_id=_STORE)
        self.assertEqual((result.publication_id, result.store_id, result.record_key), (_VK_ID, _STORE, _KEY))
        self.assertEqual((result.size_bytes, result.sha256, result.duration), (1234567, _DIGEST, 15.0))
        self.assertIsNone(result.width)
        self.assertIsNone(result.height)
        clip = _VK.replace("video-", "clip-")
        row = {**_vk(), "type": "clip", "url": clip, "shareUrl": clip}
        self.assertEqual(parse_vk_record(_payload([row]), clip, store_id=_STORE).publication_id, _VK_ID)

    def test_vk_reject_live_wrong_id_partial_restricted_and_external(self):
        for patch in (
            {"videoId": "-1_2"},
            {"ownerId": 123456},
            {"url": "https://vkvideo.ru/video-1_2"},
            {"shareUrl": "https://vkvideo.ru/video-1_2"},
            {"type": "live"},
            {"liveStatus": "started"},
            {"canPlay": False},
            {"restriction": "login"},
            {"externalUrl": "https://example.com/v"},
            {"savedFileStatus": "not_enough_time"},
            {"savedFileStatus": "too_large"},
            {"savedFile": None},
        ):
            with self.subTest(patch=patch):
                with self.assertRaises(SocialResponseError):
                    parse_vk_record(_payload([{**_vk(), **patch}]), _VK, store_id=_STORE)

    def test_vk_hash_and_size_mandatory_and_kvs_url_exact(self):
        for patch in (
            {"sizeBytes": None},
            {"sizeBytes": True},
            {"sizeBytes": 0},
            {"sizeBytes": 101 * 1024**2},
            {"sha256": None},
            {"sha256": "foo"},
            {"key": "../other.mp4"},
            {"key": "INPUT"},
            {"quality": "not-a-quality"},
            {"url": "https://evil.example/fixture.mp4"},
            {"url": _vk()["savedFile"]["url"].replace(_STORE, "Zbcdefgh123456789")},
            {"url": _vk()["savedFile"]["url"] + "?token=secret"},
        ):
            with self.subTest(patch=patch):
                row = _vk()
                row["savedFile"].update(patch)
                with self.assertRaises(SocialResponseError):
                    parse_vk_record(_payload([row]), _VK, store_id=_STORE)
        with self.assertRaises(SocialResponseError):
            parse_vk_record(_payload([_vk()]), _VK, store_id="invalid")

    def test_json_duplicate_nonfinite_or_excessive_body_rejected(self):
        original = _payload([_pin()])
        for data in (
            original.replace(b'"isPlayable": true', b'"isPlayable": false, "isPlayable": true'),
            original.replace(b"6.3", b"NaN"),
            b" " * (APIFY_BODY_LIMIT + 1),
            b"{}",
            b"[]",
            b"\xff",
            _payload([_pin(), _pin()]),
        ):
            with self.subTest(data_bytes=len(data)):
                with self.assertRaises(SocialResponseError) as err:
                    parse_social_direct(data, "pinterest", _PIN)
                self.assertEqual(str(err.exception), "apify_invalid_response")

    def test_explicit_restrictions_on_source_record_and_accounts(self):
        cases = (
            ("x", _X, _x_image, None),
            ("pinterest", _PIN, _pin, None),
            ("vk", _VK, _vk, _STORE),
        )
        patches = (
            {"availability": "private"},
            {"availability": None},
            {"visibility": "unlisted"},
            {"age_limit": 18},
            {"ageLimit": True},
            {"geoRestricted": True},
            {"live_status": "is_live"},
            {"has_drm": True},
            {"status": "unavailable"},
            {"author": {"protected": True}},
            {"authorMeta": {"privateAccount": True}},
            {"owner": {"privacy": "private"}},
            {"account": {"requiresAuth": True}},
            {"profile": {"isUnavailable": True}},
            {"pinner": {"isPublic": False}},
            {"nativeCreator": {"ageRestricted": True}},
            {"board": {"owner": {"isPrivate": True}}},
        )
        for provider, target, make_row, store_id in cases:
            for patch in patches:
                with self.subTest(provider=provider, patch=patch):
                    row = {**make_row(), **patch}
                    with self.assertRaises(SocialResponseError) as err:
                        if store_id:
                            parse_vk_record(_payload([row]), target, store_id=store_id)
                        else:
                            parse_social_direct(_payload([row]), provider, target)
                    self.assertEqual(err.exception.code, "apify_public_unverified")

    def test_public_account_state_does_not_break_normal_rows(self):
        neutral = {
            "availability": "public",
            "visibility": "public",
            "age_limit": 0,
            "has_drm": False,
            "is_live": False,
            "profile": None,
            "author": {"protected": False},
            "board": {"owner": {"isPublic": True}},
        }
        # Ordinary public records without optional metadata are covered by the
        # existing fixtures; explicit neutral state must also be accepted.
        self.assertEqual(parse_social_direct(_payload([{**_x_image(), **neutral}]), "x", _X).publication_id, _X_ID)
        self.assertEqual(
            parse_social_direct(_payload([{**_pin(), **neutral}]), "pinterest", _PIN).publication_id, _PIN_ID
        )
        self.assertEqual(parse_vk_record(_payload([{**_vk(), **neutral}]), _VK, store_id=_STORE).publication_id, _VK_ID)
