import json
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import FSInputFile, InputMediaPhoto, InputMediaVideo

from core.errors import MediaError
from core.models import Asset, MediaBundle
from services.comments import media_caption
from services.delivery import TelegramDelivery
from services.gallery import GalleryAdapter
from services.processes import ProcessResult
from services.tiktok import PhotoPost, TikTokPhotos, parse_photo_page
from services.tiktok_live import SlideMotion, parse_live_photos, public_live_photos, public_video_urls
from tests.support import DatabaseFixture


class ResolverTests(unittest.IsolatedAsyncioTestCase):
    identifier = "7000000000000000001"
    images = (
        ("https://p.tiktokcdn.com/still-one~original.jpeg",),
        ("https://p.tiktokcdn.com/still-two~original.jpeg",),
    )

    def response(self, **changes):
        data = {
            "id_str": self.identifier,
            "image_post_info": {
                "images": [
                    {"display_image": {"url_list": [self.images[0][0]]}},
                    {
                        "display_image": {"url_list": [self.images[1][0]]},
                        "video": {"url_list": ["https://v.tiktokcdn-us.com/motion.mp4"]},
                    },
                ]
            },
        }
        data.update(changes)
        return json.dumps({"status_code": 0, "items": [data]}).encode()

    def test_keeps_live_photo_in_second_position(self):
        self.assertEqual(
            parse_live_photos(self.response(), self.identifier, self.images),
            (SlideMotion(), SlideMotion(("https://v.tiktokcdn-us.com/motion.mp4",), True)),
        )

    def test_wrong_post_or_still_order_is_rejected(self):
        self.assertIsNone(parse_live_photos(self.response(id_str="7000000000000000002"), self.identifier, self.images))
        self.assertIsNone(parse_live_photos(self.response(), self.identifier, self.images[::-1]))

    def test_media_must_belong_to_tiktok(self):
        for url in (
            "http://v.tiktokcdn.com/clip",
            "https://127.0.0.1/clip",
            "https://tiktokcdn.com.evil.example/clip",
            "https://resolver.example/clip",
            "https://user:secret@v.tiktokcdn.com/clip",
        ):
            body = json.loads(self.response())
            body["items"][0]["image_post_info"]["images"][1]["video"]["url_list"] = [url]
            result = parse_live_photos(json.dumps(body).encode(), self.identifier, self.images)
            self.assertEqual(result, (SlideMotion(), SlideMotion(declared=True)))

    def test_bad_motion_metadata_does_not_discard_a_different_safely_bound_slide(self):
        data = json.loads(self.response())
        stills = data["items"][0]["image_post_info"]["images"]
        stills[0]["live_photo_video"] = {"play_addr": {"url_list": ["https://resolver.example/untrusted"]}}
        result = parse_live_photos(json.dumps(data).encode(), self.identifier, self.images)
        self.assertEqual(
            result,
            (SlideMotion(declared=True), SlideMotion(("https://v.tiktokcdn-us.com/motion.mp4",), True)),
        )

    def test_missing_still_identity_does_not_discard_the_independently_bound_slide(self):
        data = json.loads(self.response())
        stills = data["items"][0]["image_post_info"]["images"]
        stills[0] = {"video": {"url_list": ["https://v.tiktokcdn.com/unbound.mp4"]}}
        self.assertEqual(
            parse_live_photos(json.dumps(data).encode(), self.identifier, self.images),
            (SlideMotion(), SlideMotion(("https://v.tiktokcdn-us.com/motion.mp4",), True)),
        )
        self.assertIsNone(parse_live_photos(json.dumps(data).encode(), self.identifier, (self.images[1],) * 2))
        del stills[1]["display_image"]
        self.assertIsNone(parse_live_photos(json.dumps(data).encode(), self.identifier, self.images))

    def test_private_or_duplicate_still_metadata_cannot_bind_motion(self):
        self.assertIsNone(parse_live_photos(self.response(is_private=True), self.identifier, self.images))
        data = json.loads(self.response())
        stills = data["items"][0]["image_post_info"]["images"]
        stills[1]["display_image"] = stills[0]["display_image"]
        self.assertIsNone(parse_live_photos(json.dumps(data).encode(), self.identifier, (self.images[0],) * 2))

    async def test_lookup_contacts_only_first_party_and_preserves_photos_on_timeout(self):
        http = SimpleNamespace(get_browser=AsyncMock(side_effect=TimeoutError()))
        result = await public_live_photos(http, self.identifier, self.images)
        self.assertIsNone(result.slides)
        self.assertEqual(result.outcome, "unavailable")
        self.assertEqual(
            http.get_browser.call_args.args[0],
            f"https://www.tiktok.com/player/api/v1/items?item_ids={self.identifier}&aid=1988",
        )
        http.get_browser.reset_mock()
        await public_live_photos(http, "invalid/?private=token", self.images)
        http.get_browser.assert_not_awaited()

    async def test_player_40302_is_a_single_unresolved_lookup_not_a_static_result(self):
        payload = json.dumps(
            {"status_code": 40302, "log_pb": {}, "status_msg": "synthetic private source details"}
        ).encode()
        http = SimpleNamespace(get_browser=AsyncMock(return_value=SimpleNamespace(body=payload)))
        with self.assertLogs("services.tiktok_live", level="INFO") as logged:
            result = await public_live_photos(http, self.identifier, self.images)
        self.assertIsNone(result.slides)
        self.assertEqual((result.outcome, result.status), ("provider_status", 40302))
        http.get_browser.assert_awaited_once()
        self.assertIn("status=40302", " ".join(logged.output))
        self.assertNotIn("synthetic private source details", " ".join(logged.output))
        self.assertNotIn(self.identifier, " ".join(logged.output))

    def test_absent_motion_remains_unknown_rather_than_asserting_static(self):
        body = json.loads(self.response())
        del body["items"][0]["image_post_info"]["images"][1]["video"]
        self.assertIsNone(parse_live_photos(json.dumps(body).encode(), self.identifier, self.images))
        self.assertIsNone(parse_live_photos(b"not-json", self.identifier, self.images))

    def test_private_video_page_is_not_eligible_for_public_fallback(self):
        from services.tiktok import parse_video_page

        node = {"id": self.identifier, "privateItem": True, "video": {"playAddr": "https://cdn.example/clip"}}
        self.assertIsNone(
            parse_video_page('<script id="SIGI_STATE">' + json.dumps(node) + "</script>", self.identifier)
        )

    def test_private_photo_state_is_not_eligible_for_lookup(self):
        node = {
            "id": self.identifier,
            "privateItem": True,
            "imagePost": {"images": [{"imageURL": {"urlList": self.images[0]}}]},
        }
        self.assertFalse(
            parse_photo_page('<script id="SIGI_STATE">' + json.dumps(node) + "</script>", self.identifier).is_public
        )

    async def test_player_prefers_h264_and_preserves_signed_resource(self):
        from urllib.parse import urlsplit

        signed = "https://www.tiktok.com/aweme/v1/play/?video_id=clip&file_id=file&sign=unchanged"
        body = {
            "status_code": 0,
            "items": [
                {
                    "id_str": self.identifier,
                    "video_info": {
                        "profiles": [
                            {
                                "codec_type": "h265",
                                "bitrate": 900,
                                "play_addr": {"url_list": ["https://v.tiktokcdn.com/hevc"]},
                            },
                            {"codec_type": "h264", "bitrate": 400, "play_addr": {"url_list": [signed]}},
                        ]
                    },
                }
            ],
        }
        http = SimpleNamespace(get_browser=AsyncMock(return_value=SimpleNamespace(body=json.dumps(body).encode())))
        urls = await public_video_urls(http, self.identifier)
        self.assertEqual(urlsplit(urls[0]).hostname, "api16-normal-useast8.tiktokv.us")
        self.assertEqual(urlsplit(urls[0]).query, urlsplit(signed).query)
        body["items"][0]["id_str"] = "7000000000000000002"
        http.get_browser.return_value.body = json.dumps(body).encode()
        self.assertEqual(await public_video_urls(http, self.identifier), ())


class DirectVideoTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_direct_video_keeps_sound_without_preparing_a_separate_track(self):
        from services.links import normalize_url

        node = {
            "id": "7000000000000000001",
            "video": {"playAddr": ["https://v.tiktokcdn.com/one.mp4"]},
        }
        http = SimpleNamespace(
            get=AsyncMock(
                return_value=SimpleNamespace(
                    url="https://www.tiktok.com/@user/video/7000000000000000001",
                    body=('<script id="SIGI_STATE">' + json.dumps(node) + "</script>").encode(),
                )
            ),
            get_browser=AsyncMock(return_value=SimpleNamespace(body=b'{"status_code":1}')),
        )
        media = SimpleNamespace(
            probe=AsyncMock(return_value=SimpleNamespace(video_codec="h264")),
            compatible_video=AsyncMock(return_value=(Asset("video.mp4", "video", 3, 320, 240), True)),
            extract_audio=AsyncMock(side_effect=AssertionError("Audio must wait for a button click")),
        )
        photos = TikTokPhotos(self.settings, http, media)
        photos._download_candidates = AsyncMock()
        bundle = await photos.download(normalize_url(http.get.return_value.url), self.root)
        self.assertTrue(bundle.has_audio)
        self.assertEqual(bundle.audio_source, bundle.video)
        self.assertIsNone(bundle.audio)
        media.extract_audio.assert_not_awaited()

    async def test_conversion_timeout_never_downloads_and_encodes_each_alternate_again(self):
        from services.links import normalize_url

        node = {
            "id": "7000000000000000001",
            "video": {"playAddr": ["https://v.tiktokcdn.com/one.mp4", "https://v.tiktokcdn.com/two.mp4"]},
        }
        http = SimpleNamespace(
            get=AsyncMock(
                return_value=SimpleNamespace(
                    url="https://www.tiktok.com/@user/video/7000000000000000001",
                    body=('<script id="SIGI_STATE">' + json.dumps(node) + "</script>").encode(),
                )
            ),
            get_browser=AsyncMock(return_value=SimpleNamespace(body=b'{"status_code":1}')),
        )
        media = SimpleNamespace(
            probe=AsyncMock(return_value=SimpleNamespace(video_codec="h264")),
            compatible_video=AsyncMock(side_effect=MediaError("slow encode", code="timeout", retryable=True)),
        )
        photos = TikTokPhotos(self.settings, http, media)
        photos._download_candidates = AsyncMock()
        with self.assertRaises(MediaError):
            await photos.download(normalize_url(http.get.return_value.url), self.root)
        photos._download_candidates.assert_awaited_once()
        media.compatible_video.assert_awaited_once()


class MotionBundleTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_independent_gallery_fallback_also_discovers_live_photos(self):
        from services.links import normalize_url

        identifier = "7000000000000000001"
        urls = ("https://p.tiktokcdn.com/one", "https://p.tiktokcdn.com/two")
        images = [{"imageURL": {"urlList": [url]}} for url in urls]
        payload = json.dumps(
            [
                [
                    3,
                    url,
                    {
                        "id": identifier,
                        "type": "image",
                        "image": image,
                        "imagePost": {"images": images},
                        "num": position,
                    },
                ]
                for position, (url, image) in enumerate(zip(urls, images, strict=True), 1)
            ]
        ).encode()
        proxy = AsyncMock()
        proxy.__aenter__.return_value = SimpleNamespace(url="http://guard")
        expected = self.bundle(photos=2)
        with (
            patch("services.gallery.SafeProxy", return_value=proxy),
            patch("services.gallery.run_process", new_callable=AsyncMock) as process,
            patch("services.gallery.TikTokPhotos.render_post", new_callable=AsyncMock) as render,
        ):
            process.return_value = ProcessResult(0, payload, b"")
            render.return_value = expected
            result = await GalleryAdapter(self.settings, None, None).download(
                normalize_url(f"https://www.tiktok.com/@user/photo/{identifier}"), self.root
            )
        self.assertIs(result, expected)
        post = render.call_args.args[2]
        self.assertEqual(post.identifier, identifier)
        self.assertEqual(len(post.images), 2)
        self.assertTrue(post.is_public)

    async def test_short_link_combines_inline_and_player_clips_without_changing_slide_order(self):
        from services.links import normalize_url

        identifier = ResolverTests.identifier
        short = "https://vt.tiktok.com/Fixture/"
        photo = f"https://www.tiktok.com/@fixture/photo/{identifier}"
        alternate = photo.replace("/photo/", "/video/")
        stills = tuple(f"https://p.tiktokcdn.com/still-{index}~original.jpeg" for index in range(3))
        motion_urls = ("https://v.tiktokcdn.com/player.mp4", "https://v.tiktokcdn.com/inline.mp4")
        images = [{"imageURL": {"urlList": [url]}} for url in stills]
        images[0]["isLivePhoto"] = False
        images[2]["live_photo_video"] = {"play_addr": {"url_list": [motion_urls[1]]}}
        state = (
            b'<script id="SIGI_STATE">'
            + json.dumps({"id": identifier, "imagePost": {"images": images}}).encode()
            + b"</script>"
        )
        player_images = [{"display_image": {"url_list": [url]}} for url in stills]
        player_images[1]["video"] = {"play_addr": {"url_list": [motion_urls[0]]}}
        payload = json.dumps(
            {"status_code": 0, "items": [{"id_str": identifier, "image_post_info": {"images": player_images}}]}
        ).encode()
        directory = self.root / "work" / "mixed"
        directory.mkdir(parents=True)

        async def get(url, limit, *, destination=None):
            if destination is None:
                self.assertIn(url, (short, alternate))
                return SimpleNamespace(url=photo if url == short else alternate, body=b"" if url == short else state)
            self.assertIn(url, stills + motion_urls)
            destination.write_bytes(b"synthetic-photo" if url in stills else url.encode())
            return SimpleNamespace(content_type="image/jpeg" if url in stills else "video/mp4")

        async def compatible(source, directory, **kwargs):
            (directory / "video.mp4").write_bytes(source.read_bytes())
            return Asset("video.mp4", "video", 3, 320, 240), False

        async def slideshow(images, audio, directory, *, motion):
            self.assertIsNone(audio)
            self.assertEqual([path.name for path in images], [f"original-{i:03}.jpg" for i in range(1, 4)])
            self.assertEqual(
                {i: path.read_bytes() for i, path in motion.items()},
                {
                    1: motion_urls[0].encode(),
                    2: motion_urls[1].encode(),
                },
            )
            (directory / "slideshow.mp4").write_bytes(b"synthetic-moving-slideshow")
            return Asset("slideshow.mp4", "video", 9, 320, 240), False

        http = SimpleNamespace(
            get=AsyncMock(side_effect=get),
            get_browser=AsyncMock(return_value=SimpleNamespace(body=payload)),
        )
        media = SimpleNamespace(
            probe=AsyncMock(return_value=SimpleNamespace(video_codec="h264", width=320, height=240, duration=3)),
            photo=AsyncMock(side_effect=lambda path, root, **kwargs: Asset(path.name, "photo")),
            compatible_video=AsyncMock(side_effect=compatible),
            slideshow=AsyncMock(side_effect=slideshow),
            extract_audio=AsyncMock(side_effect=AssertionError("No audio requested by the fixture")),
        )
        bundle = await TikTokPhotos(self.settings, http, media).download(normalize_url(short), directory)
        self.assertFalse(bundle.motion_pending)
        self.assertFalse(bundle.has_audio)
        self.assertEqual([asset.kind for asset in bundle.items("photos")], ["photo", "video", "video"])
        self.assertEqual([asset.kind for asset in bundle.items("video")], ["video"])
        self.assertEqual(
            [asset.photo_filename for asset in bundle.originals], ["", "original-002.jpg", "original-003.jpg"]
        )
        self.assertTrue(bundle.video.filename.startswith("slideshow-"))
        self.assertEqual(
            [call.args[0] for call in http.get.await_args_list],
            [short, alternate, *stills, *motion_urls],
        )
        http.get_browser.assert_awaited_once()
        media.extract_audio.assert_not_awaited()

    async def test_render_uses_motion_and_original_retains_native_pair(self):
        directory = self.root / "cache" / "bundle"
        directory.mkdir(parents=True)

        async def download(urls, target, limit):
            target.write_bytes(b"fixture")
            return "image/jpeg"

        async def compatible(source, directory, **kwargs):
            (directory / "video.mp4").write_bytes(b"clip")
            return Asset("video.mp4", "video", 3.4, 320, 240), True

        async def slideshow(images, audio, directory, **kwargs):
            (directory / "slideshow.mp4").write_bytes(b"moving" if kwargs.get("motion") else b"static")
            return Asset("slideshow.mp4", "video", 6), True

        media = SimpleNamespace(
            probe=AsyncMock(return_value=SimpleNamespace(video_codec="h264", width=320, height=240, duration=3)),
            photo=AsyncMock(side_effect=lambda path, root, **kwargs: Asset(path.name, "photo")),
            compatible_video=AsyncMock(side_effect=compatible),
            extract_audio=AsyncMock(return_value=Asset("audio.m4a", "audio", 16)),
            slideshow=AsyncMock(side_effect=slideshow),
        )
        photos = TikTokPhotos(self.settings, None, media)
        photos._download_candidates = AsyncMock(side_effect=download)
        post = PhotoPost(
            "Post",
            (("https://cdn.example/1",), ("https://cdn.example/2",)),
            ("https://cdn.example/music",),
            (SlideMotion(static=True), SlideMotion(("https://v.tiktokcdn.com/motion",), True)),
        )
        from services.links import normalize_url

        result = await photos._render_post(normalize_url("https://www.tiktok.com/@user/photo/123"), directory, post)
        self.assertEqual(result.video.duration, 6)
        self.assertEqual([item.kind for item in result.originals], ["photo", "live_photo"])
        self.assertEqual(result.originals[1].photo_filename, "original-002.jpg")
        self.assertEqual(list(media.slideshow.call_args.kwargs["motion"]), [1])
        self.assertIn("original-002.jpg", {asset.filename for asset in result.assets})
        self.assertEqual(MediaBundle.deserialize(result.serialize(self.root), self.root), result)
        fallback = self.root / "fallback"
        fallback.mkdir()
        media.compatible_video = AsyncMock(side_effect=MediaError("temporary", code="network", retryable=True))
        degraded = await photos._render_post(normalize_url("https://www.tiktok.com/@user/photo/123"), fallback, post)
        self.assertEqual([a.kind for a in degraded.originals], ["photo", "photo"])
        self.assertTrue(degraded.motion_pending)
        self.assertIsNone(degraded.video)
        self.assertEqual(media.slideshow.await_count, 1)

    async def test_denied_motion_keeps_still_slideshow_and_audio_with_honest_caption(self):
        from services.links import normalize_url

        identifier = ResolverTests.identifier
        urls = ResolverTests.images
        node = {
            "id": identifier,
            "imagePost": {
                "images": [
                    {"imageURL": {"urlList": list(candidates)}, "imageWidth": 90, "imageHeight": 60}
                    for candidates in urls
                ]
            },
            "music": {"playUrl": "https://v.tiktokcdn.com/synthetic-audio"},
        }
        page = '<script id="SIGI_STATE">' + json.dumps(node) + "</script>"
        post = parse_photo_page(page, identifier)
        self.assertEqual(post.motion, (SlideMotion(), SlideMotion()))
        http = SimpleNamespace(
            get_browser=AsyncMock(return_value=SimpleNamespace(body=b'{"status_code":40302,"status_msg":"fixture"}'))
        )

        async def download(urls, target, limit):
            target.write_bytes(b"synthetic")
            return "image/jpeg"

        async def audio(source, directory):
            (directory / "audio.m4a").write_bytes(b"synthetic-audio")
            return Asset("audio.m4a", "audio", 2)

        async def slideshow(images, audio, directory):
            self.assertEqual([path.name for path in images], ["original-001.jpg", "original-002.jpg"])
            self.assertEqual(audio.name, "audio.m4a")
            (directory / "slideshow.mp4").write_bytes(b"synthetic-still-slideshow")
            return Asset("slideshow.mp4", "video", 6), True

        media = SimpleNamespace(
            photo=AsyncMock(side_effect=lambda path, root, **kwargs: Asset(path.name, "photo")),
            compatible_video=AsyncMock(side_effect=AssertionError("No invented Live clip")),
            extract_audio=AsyncMock(side_effect=audio),
            slideshow=AsyncMock(side_effect=slideshow),
        )
        adapter = TikTokPhotos(self.settings, http, media)
        adapter._download_candidates = AsyncMock(side_effect=download)
        link = normalize_url(f"https://www.tiktok.com/@fixture/photo/{identifier}")
        result = await adapter.render_post(link, self.root, post)
        self.assertTrue(result.motion_unverified)
        self.assertFalse(result.motion_pending)
        self.assertTrue(result.has_audio)
        self.assertEqual([a.kind for a in result.originals], ["photo", "photo"])
        self.assertEqual(result.video.duration, 6)
        for mode in ("video", "photos", "album"):
            self.assertIn("TikTok не предоставил данные о движении", media_caption(result, mode))
        self.assertEqual(media_caption(result, "audio"), "")
        http.get_browser.assert_awaited_once()
        media.compatible_video.assert_not_awaited()
        from services import media_wire

        manifest, _ = media_wire.encode_bundle(result, self.settings)
        limits = {
            "max_photos": self.settings.max_photos,
            "max_upload_bytes": self.settings.max_upload_bytes,
            "max_download_bytes": self.settings.max_download_bytes,
            "max_duration": self.settings.max_duration,
        }
        restored, _ = media_wire.decode_bundle(manifest, limits, link, self.root)
        self.assertTrue(restored.motion_unverified)
        self.assertEqual(restored.motion_retry_at, 0)
        # An already installed b860 public node sends the old bundle shape.
        # The new Core accepts it, keeps the slideshow, and does not infer a
        # confirmed still from an absent motion-verification field.
        manifest.pop("motion_unverified")
        legacy, _ = media_wire.decode_bundle(manifest, limits, link, self.root)
        self.assertTrue(legacy.motion_unverified)
        self.assertEqual(legacy.video.duration, result.video.duration)
        manifest["motion_unverified"] = False
        confirmed, _ = media_wire.decode_bundle(manifest, limits, link, self.root)
        self.assertFalse(confirmed.motion_unverified)
        manifest["motion_unverified"] = "false"
        with self.assertRaises(ValueError):
            media_wire.decode_bundle(manifest, limits, link, self.root)

    async def test_explicit_static_skips_lookup_and_known_partial_remains_pending(self):
        from services.links import normalize_url

        identifier = ResolverTests.identifier
        link = normalize_url(f"https://www.tiktok.com/@fixture/photo/{identifier}")
        http = SimpleNamespace(get_browser=AsyncMock(return_value=SimpleNamespace(body=b'{"status_code":40302}')))
        adapter = TikTokPhotos(self.settings, http, None)
        adapter._render_post = AsyncMock()
        all_static = PhotoPost(
            "Fixture",
            ResolverTests.images,
            (),
            (SlideMotion(static=True), SlideMotion(static=True)),
            identifier=identifier,
        )
        await adapter.render_post(link, self.root, all_static)
        actual = adapter._render_post.call_args.args[2]
        self.assertFalse(actual.motion_unverified or actual.motion_pending)
        http.get_browser.assert_not_awaited()
        mixed = replace(all_static, motion=(SlideMotion(("https://v.tiktokcdn.com/clip",), True), SlideMotion()))
        await adapter.render_post(link, self.root, mixed)
        actual = adapter._render_post.call_args.args[2]
        self.assertTrue(actual.motion_pending)
        self.assertFalse(actual.motion_unverified)
        http.get_browser.assert_awaited_once()

    async def test_private_or_disabled_lookup_never_contacts_resolver(self):
        from services.links import normalize_url

        for private, enabled in ((True, True), (False, False)):
            node = {
                "id": "7000000000000000001",
                "privateItem": private,
                "imagePost": {"images": [{"imageURL": {"urlList": ["https://p.tiktokcdn.com/still"]}}]},
            }
            page = '<script id="SIGI_STATE">' + json.dumps(node) + "</script>"
            http = SimpleNamespace(
                get=AsyncMock(
                    return_value=SimpleNamespace(
                        url="https://www.tiktok.com/@user/photo/7000000000000000001", body=page.encode()
                    )
                )
            )
            photos = TikTokPhotos(replace(self.settings, tiktok_live_photos=enabled), http, None)
            photos._render_post = AsyncMock(return_value=None)
            with patch("services.tiktok.public_live_photos", new_callable=AsyncMock) as lookup:
                await photos.download(
                    normalize_url("https://www.tiktok.com/@user/photo/7000000000000000001"), self.root
                )
                lookup.assert_not_awaited()


class MotionDeliveryTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bundle_value = self.bundle(photos=2)
        live = replace(
            self.bundle_value.video, kind="live_photo", photo_filename=self.bundle_value.originals[1].filename
        )
        still = replace(self.bundle_value.originals[0], kind="photo")
        self.bundle_value = replace(self.bundle_value, video=None, originals=(still, live))
        photo = SimpleNamespace(message_id=11, photo=[SimpleNamespace(file_id="still-id")])
        live_message = SimpleNamespace(message_id=12, video=SimpleNamespace(file_id="motion-video-id"))
        self.bot = SimpleNamespace(
            id=123,
            send_media_group=AsyncMock(return_value=[photo, live_message]),
            send_video=AsyncMock(return_value=live_message),
        )
        self.delivery = TelegramDelivery(self.bot, self.database, self.settings)

    async def test_album_motion_is_playable_video_and_survives_disk_eviction(self):
        job = self.job(mode="photos")
        await self.delivery.deliver(job, self.bundle_value)
        media = self.bot.send_media_group.call_args.kwargs["media"]
        self.assertIsInstance(media[0], InputMediaPhoto)
        self.assertIsInstance(media[1], InputMediaVideo)
        self.assertIsInstance(media[1].media, FSInputFile)
        self.assertTrue(media[1].supports_streaming)
        self.database.complete_job(job.id)
        for asset in self.bundle_value.assets:
            asset.path(self.bundle_value.directory).unlink()
        next_job = self.job(mode="photos", message_id=2)
        cached = self.delivery.cached(next_job)
        self.assertIsNotNone(cached)
        await self.delivery.deliver(next_job, cached)
        media = self.bot.send_media_group.call_args.kwargs["media"]
        self.assertEqual(media[1].media, "motion-video-id")

    async def test_legacy_native_ids_cannot_return_a_static_looking_cached_album(self):
        job = self.job(mode="photos")
        still, live = self.bundle_value.originals
        self.database.remember_delivery(job.cache_key, self.bundle_value)
        self.database.save_file_id(123, job.cache_key, still.filename, "photo", "still-id")
        self.database.save_file_id(123, job.cache_key, live.filename, "live_photo", "old-native-id")
        self.database.save_file_id(123, job.cache_key, live.photo_filename, "photo", "old-cover-id")
        self.assertIsNone(self.delivery.cached(job))
        await self.delivery.deliver(job, self.bundle_value)
        self.assertIsInstance(self.bot.send_media_group.call_args.kwargs["media"][1].media, FSInputFile)

    async def test_degraded_result_is_not_reused_through_telegram_file_ids(self):
        job = self.job(mode="photos")
        await self.delivery.deliver(job, replace(self.bundle_value, motion_pending=True))
        self.assertIsNone(self.delivery.cached(job))

    def test_unverified_file_ids_expire_and_old_still_recipe_is_invalidated(self):
        from services.pipeline import MediaPipeline

        url = "https://www.tiktok.com/@fixture/photo/7000000000000000001"
        job = self.job(mode="photos", url=url)
        originals = tuple(replace(a, kind="photo") for a in self.bundle(photos=2).originals)
        now = int(time.time())
        bundle = replace(
            self.bundle_value,
            platform="TikTok",
            source_url=url,
            originals=originals,
            motion_unverified=True,
            motion_retry_at=now + 60,
        )
        self.database.put_cache(job.cache_key, bundle, 600)
        self.database.remember_delivery(job.cache_key, bundle)
        for i, asset in enumerate(originals):
            self.database.save_file_id(
                123, job.cache_key, asset.filename, asset.kind, f"still-{i}", generation=bundle.directory.name
            )
        self.assertIsNotNone(self.database.get_delivery_cache(123, job.cache_key, "photos"))
        self.assertTrue(MediaPipeline._usable_cache(bundle, False))
        with patch("storage.database.time.time", return_value=now + 61):
            self.assertIsNone(self.database.get_delivery_cache(123, job.cache_key, "photos"))
            self.assertFalse(MediaPipeline._usable_cache(bundle, False))
        payload = json.loads(bundle.serialize(self.root))
        payload["album_recipe"] = 1
        payload.pop("motion_unverified")
        payload.pop("motion_retry_at")
        with self.assertRaises(ValueError):
            MediaBundle.deserialize(json.dumps(payload), self.root)

    def test_story_caption_survives_cache_redaction_without_the_source_link(self):
        for route in ("photo", "story", "stories"):
            with self.subTest(route=route):
                bundle = replace(
                    self.bundle_value,
                    source_url=f"https://www.tiktok.com/@fixture/{route}/123",
                    platform="TikTok",
                    motion_pending=True,
                    audio=Asset("audio.m4a", "audio"),
                )
                payload = bundle.serialize(self.root)
                self.assertNotIn("@fixture", payload)
                restored = MediaBundle.deserialize(payload, self.root)
                self.assertEqual(media_caption(bundle, "video"), media_caption(restored, "video"))
                self.assertEqual(bool(media_caption(restored, "video")), route == "photo")

    async def test_pending_slideshow_sends_originals_with_plain_honest_caption(self):
        job = self.job(mode="video")
        audio = Asset("fixture-audio.m4a", "audio")
        audio.path(self.bundle_value.directory).write_bytes(b"fixture")
        bundle = replace(
            self.bundle_value,
            source_url="https://www.tiktok.com/@fixture/photo/7000000000000000001",
            platform="TikTok",
            motion_pending=True,
            audio=audio,
        )
        # No keyboard is sent in this fixture; retain native asset ordering.
        self.delivery.keyboard = lambda *args: None
        await self.delivery.deliver(job, bundle)
        media = self.bot.send_media_group.call_args.kwargs["media"]
        self.assertIsInstance(media[0], InputMediaPhoto)
        self.assertIsInstance(media[1], InputMediaVideo)
        self.assertIn("доступные оригиналы", media[0].caption)
        self.assertIsNone(media[0].parse_mode)
        self.assertIsNone(self.delivery.cached(job))

    async def test_single_live_photo_uses_full_video_in_every_visual_mode(self):
        live = self.bundle_value.originals[1]
        bundle = replace(self.bundle_value, originals=(live,))
        for mode in ("photos", "album", "video"):
            item = bundle.items(mode)[0]
            self.assertEqual(item.kind, "video")
            self.assertEqual(item.duration, live.duration)
            self.assertEqual(item.filename, live.filename)
            self.assertFalse(item.photo_filename)
        self.assertEqual(bundle.originals[0].kind, "live_photo")
        job = self.job(mode="photos")
        await self.delivery.deliver(job, bundle)
        self.bot.send_video.assert_awaited_once()
        self.assertEqual(self.bot.send_video.call_args.kwargs["duration"], int(live.duration))
