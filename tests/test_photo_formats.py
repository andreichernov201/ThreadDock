"""Synthetic format, carousel and Live Photo regressions against real FFmpeg."""

import json
import shutil
import subprocess
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from core.models import Asset, MediaBundle, RenderOptions
from services import media_wire
from services.apify import PublicItem, parse_entries
from services.comments import media_caption
from services.gallery import GalleryAdapter, parse_gallery
from services.instagram import InstagramGalleryError, parse_embed
from services.links import normalize_url
from services.media import MediaTools
from services.tiktok import PhotoPost, TikTokPhotos, _rendition_rank
from services.tiktok_live import SlideMotion
from tests.support import DatabaseFixture
from tests.test_media_integration import local_process


class MetadataTests(unittest.TestCase):
    def test_gallery_keeps_repeated_url_positions(self):
        entries = [("one", "a"), ("two", "b"), ("one", "c"), ("three", "d")]
        payload = json.dumps([[3, url, {"media_id": key}] for url, key in entries]).encode()
        self.assertEqual([(url, meta["media_id"]) for url, meta in parse_gallery(payload, 4)], entries)

    def test_gallery_rejects_missing_instagram_position(self):
        items = [[3, str(n), {"category": "instagram", "post_id": 1, "num": n, "count": 3}] for n in (1, 3)]
        with self.assertRaises(MediaError):
            parse_gallery(json.dumps(items).encode(), 4)

    def test_gallery_music_metadata_does_not_count_as_missing_visual(self):
        base = {"category": "instagram", "post_id": 1, "count": 3}
        messages = [[3, str(n), {**base, "num": n}] for n in (1, 2)]
        messages.append([3, "optional", {**base, "num": 3, "audio_url": "https://example.com/audio"}])
        self.assertEqual(len(parse_gallery(json.dumps(messages).encode(), 2)), 3)

    def test_embed_rejects_declared_count_mismatch(self):
        node = {"is_video": False, "display_url": "https://example.com/image.jpg"}
        post = {"shortcode": "x", "edge_sidecar_to_children": {"count": 3, "edges": [{"node": node}] * 2}}
        page = json.dumps({"contextJSON": {"gql_data": {"shortcode_media": post}}})
        with self.assertRaises(InstagramGalleryError):
            parse_embed(page, "x", 4)

    def test_apify_distinct_children_can_share_same_file(self):
        url = "https://www.instagram.com/p/fixture/"
        cdn = "https://cdn.cdninstagram.com/photo.jpg"
        children = [{"shortCode": code, "type": "Image", "displayUrl": cdn} for code in ("one", "two")]
        post = [{"shortCode": "fixture", "url": url, "type": "Sidecar", "childPosts": children}]
        entries = parse_entries(
            json.dumps(post).encode(), normalize_url(url), (PublicItem("one", "Image"), PublicItem("two", "Image"))
        )
        self.assertEqual([(source, meta["shortcode"]) for source, meta in entries], [(cdn, "one"), (cdn, "two")])

    def test_rendition_fit_beats_unknown_or_known_oversize_at_equal_quality(self):
        def variant(size, codec="h264"):
            return {
                "CodecType": codec,
                "FPS": 30,
                "Bitrate": 100,
                "PlayAddr": {"Width": 1920, "Height": 1080, "DataSize": size},
            }

        self.assertGreater(_rendition_rank(variant(37_000_000)), _rendition_rank(variant(None)))
        self.assertGreater(_rendition_rank(variant(None)), _rendition_rank(variant(60_000_000)))
        _rendition_rank(variant(37_000_000, []))

    def test_originals_cache_key_ignores_slideshow_timing(self):
        self.assertEqual(RenderOptions(2, 5, False).cache_key("x"), RenderOptions(5, 0, False).cache_key("x"))
        self.assertNotEqual(RenderOptions(slideshow=False).cache_key("x"), RenderOptions().cache_key("x"))


class MotionDecisionTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_partial_motion_does_not_assert_unknown_positions_static(self):
        adapter = TikTokPhotos(replace(self.settings, tiktok_live_photos=False), None, None)
        link = normalize_url("https://tiktok.com/@fixture/photo/123")
        adapter._render_post = AsyncMock()
        photos = (("one",), ("two",), ("three",))
        await adapter.render_post(
            link,
            self.root,
            PhotoPost("p", photos, (), (SlideMotion(static=True), SlideMotion(("clip",), True), SlideMotion())),
        )
        self.assertTrue(adapter._render_post.call_args.args[2].motion_pending)
        await adapter.render_post(link, self.root, PhotoPost("p", photos, (), (SlideMotion(),) * 3))
        self.assertFalse(adapter._render_post.call_args.args[2].motion_pending)

    async def test_source_retry_after_does_not_try_another_cdn(self):
        adapter = TikTokPhotos(self.settings, None, None)
        adapter._download_candidates = AsyncMock(
            side_effect=MediaError("cooldown", code="source_rate_limited", retry_after=10)
        )
        validate = AsyncMock()
        with self.assertRaises(MediaError):
            await adapter._verified_candidates(("one", "two"), self.root / "file.jpg", 100, validate)
        adapter._download_candidates.assert_awaited_once()
        validate.assert_not_awaited()


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg not installed")
class RealPhotos(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.settings = replace(self.settings, max_download_bytes=64 * 1024**2)
        self.tools = MediaTools(self.settings)
        self.addCleanup(patch.stopall)
        patch("services.media.run_process", side_effect=local_process).start()

    def generate(self, name, *args):
        path = self.root / name
        subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args, str(path)],
            check=True,
            timeout=30,
            capture_output=True,
        )
        return path

    def still(self, name, size="90x60", *args):
        return self.generate(name, "-f", "lavfi", "-i", f"color=red:s={size}", "-frames:v", "1", *args)

    def clip(self, name, duration="1.2"):
        return self.generate(
            name,
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s=160x120:r=15:d={duration}",
            "-f",
            "lavfi",
            "-i",
            f"sine=f=440:d={duration}",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
        )

    async def test_preserve_jpeg_and_png_reduce_webp_and_avif(self):
        for name in ("photo.jpg", "photo.png", "photo.webp", "photo.avif"):
            with self.subTest(name=name):
                try:
                    source = self.still(name)
                except subprocess.CalledProcessError:
                    if name.endswith(".avif"):
                        continue  # Some FFmpeg builds lack an AVIF encoder.
                    raise
                original = source.read_bytes()
                asset = await self.tools.photo(source, self.root)
                self.assertEqual((asset.kind, asset.width, asset.height), ("photo", 90, 60))
                if name.endswith((".jpg", ".png")):
                    self.assertEqual(original, asset.path(self.root).read_bytes())

    async def test_panorama_and_small_upload_budget(self):
        source = self.still("wide.jpg", "4010x110")
        asset = await self.tools.photo(source, self.root)
        self.assertLessEqual(asset.width, 4010)
        self.assertLessEqual(asset.width, 20 * asset.height)
        source = self.generate(
            "noise.png", "-f", "lavfi", "-i", "nullsrc=s=2048x2048,noise=alls=100:allf=u", "-frames:v", "1"
        )
        tools = MediaTools(replace(self.settings, max_upload_bytes=100_000))
        asset = await tools.photo(source, self.root)
        self.assertEqual(asset.kind, "photo")
        self.assertLessEqual(asset.path(self.root).stat().st_size, 100_000)

    async def test_preserve_transparency_on_webp(self):
        source = self.generate(
            "alpha.webp", "-f", "lavfi", "-i", "color=red@0.25:s=90x60,format=rgba", "-frames:v", "1"
        )
        asset = await self.tools.photo(source, self.root)
        self.assertTrue(asset.filename.endswith(".png"))
        info = await self.tools.probe(asset.path(self.root))
        self.assertEqual((info.width, info.height), (90, 60))
        self.assertIn(info.pixel_format, {"rgba", "bgra", "ya8"})

    async def test_animated_gif_and_apng_are_not_flattened(self):
        for extension, extra in (("gif", ()), ("png", ("-f", "apng"))):
            source = self.generate(f"motion.{extension}", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=5:d=1", *extra)
            asset = await self.tools.photo(source, self.root)
            self.assertIn(asset.kind, {"video", "document"})
            if asset.kind == "video":
                self.assertGreater((await self.tools.probe(asset.path(self.root))).frame_count, 1)
            else:
                self.assertEqual(asset.path(self.root).read_bytes(), source.read_bytes())

    async def test_tiktok_corrupt_or_overlimit_first_candidate_uses_next(self):
        source = self.still("source.jpg")
        photo = source.read_bytes()
        seen = []

        async def get(url, limit, *, destination):
            seen.append(url)
            if url == "big":
                raise MediaError("too large", code="file_too_large")
            destination.write_bytes(b"not an image" if url == "wrong" else photo)
            return SimpleNamespace(content_type="image/jpeg")

        adapter = TikTokPhotos(self.settings, SimpleNamespace(get=get), self.tools)
        bundle = await adapter._render_post(
            normalize_url("https://tiktok.com/@fixture/photo/123"),
            self.root,
            PhotoPost("Photo", (("wrong", "big", "valid"),), ()),
        )
        self.assertEqual(seen, ["wrong", "big", "valid"])
        self.assertEqual(bundle.originals[0].path(self.root).read_bytes(), photo)
        self.assertFalse(bundle.motion_pending)

    async def test_live_audio_and_poster_preserved_without_slideshow(self):
        source = self.still("source.jpg")
        clip = self.clip("clip.mp4", "11")
        seen = []

        async def get(url, limit, *, destination):
            seen.append(url)
            destination.write_bytes(b"bad video" if url == "bad" else (clip if url == "clip" else source).read_bytes())
            return SimpleNamespace(content_type="image/jpeg" if url == "image" else "video/mp4")

        self.tools.slideshow = AsyncMock(side_effect=AssertionError("album should not render"))
        adapter = TikTokPhotos(self.settings, SimpleNamespace(get=get), self.tools, slideshow=False)
        bundle = await adapter._render_post(
            normalize_url("https://tiktok.com/@fixture/photo/123"),
            self.root,
            PhotoPost("Photo", (("image",),), (), (SlideMotion(("bad", "clip"), True),)),
        )
        self.assertEqual(seen, ["image", "bad", "clip"])
        self.assertEqual(bundle.originals[0].kind, "video")
        self.assertTrue(bundle.originals[0].photo_filename)
        self.assertTrue(bundle.has_audio)
        self.assertEqual(bundle.audio_source, bundle.originals[0])
        self.tools.slideshow.assert_not_awaited()

    async def test_gallery_repeated_download_once_keeps_order_and_kind(self):
        image = self.still("still.jpg").read_bytes()
        video = self.clip("source.mp4").read_bytes()
        calls = []

        async def get(url, limit, *, destination, budget):
            calls.append(url)
            destination.write_bytes(image if url == "photo" else video)

        entries = [
            ("photo", {"type": "image", "extension": "jpg"}),
            ("video", {"type": "video", "extension": "mp4"}),
            ("photo", {"type": "image", "extension": "jpg"}),
        ]
        bundle = await GalleryAdapter(self.settings, SimpleNamespace(get=get), self.tools).render_entries(
            normalize_url("https://instagram.com/p/fixture"), self.root, entries
        )
        self.assertEqual(calls, ["photo", "video"])
        self.assertEqual([asset.kind for asset in bundle.media], ["photo", "video", "photo"])
        self.assertEqual(bundle.media[0], bundle.media[2])
        self.assertEqual(bundle.publication_kinds, ("photo", "video", "photo"))

    async def test_motion_slideshow_retains_live_own_audio(self):
        still = self.still("still.jpg")
        clip = self.clip("clip.mp4")
        asset, sound = await self.tools.slideshow([still, still], None, self.root, motion={1: clip})
        info = await self.tools.probe(asset.path(self.root))
        self.assertTrue(sound)
        self.assertEqual(info.audio_codec, "aac")
        self.assertAlmostEqual(info.duration, 4, delta=0.15)

    async def test_story_and_pending_flags_round_trip_ipc(self):
        file = self.still("still.jpg")
        b = MediaBundle(
            self.root,
            "https://tiktok.com/@fixture/photo/123",
            "TikTok",
            "Fixture",
            None,
            (Asset(file.name, "photo"),),
            story=True,
            slideshow_pending=True,
            publication_kinds=("photo",),
            publication_ids=("fixture",),
        )
        data, _ = media_wire.encode_bundle(b, self.settings)
        decoded, _ = media_wire.decode_bundle(
            data,
            {
                "max_photos": 100,
                "max_upload_bytes": 49_000_000,
                "max_download_bytes": 64 * 1024**2,
                "max_duration": 100,
            },
            normalize_url(b.source_url),
            self.root,
        )
        self.assertTrue(decoded.story and decoded.slideshow_pending)
        self.assertEqual(decoded.publication_kinds, b.publication_kinds)
        self.assertEqual(decoded.publication_ids, b.publication_ids)
        self.assertEqual(media_caption(decoded, "video"), "")
        self.assertTrue(media_caption(replace(decoded, story=False, motion_pending=True), "album"))
