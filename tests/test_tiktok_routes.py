import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from core.models import Asset, CacheScope, RenderOptions
from services.apify_fallback import fallback_request
from services.comments import TikTokComments
from services.gallery import gallery_target, parse_gallery
from services.inline_video import inline_link
from services.links import LinkError, normalize_url
from services.local_media import LocalMedia
from services.processes import ProcessResult
from services.tiktok import TikTokPhotos
from services.ytdlp import IDENTITY_MARKER, YtDlpAdapter
from tests.support import DatabaseFixture

ID = "7000000000000000001"
POST = f"https://www.tiktok.com/@fixture/video/{ID}"
OWNERLESS = f"https://www.tiktok.com/@/video/{ID}"
ALIASES = (
    f"https://www.tiktok.com/video/{ID}",
    f"https://www.tiktok.com/share/video/{ID}/",
    f"https://www.tiktokv.com/share/video/{ID}/",
    f"https://m.tiktok.com/v/{ID}.html",
    f"https://www.tiktok.com/embed/{ID}",
    f"https://www.tiktok.com/embed/v2/{ID}/",
    f"https://www.tiktok.com/player/v1/{ID}?autoplay=1",
    f"https://www.tiktok.com/static/profile-video?id={ID}&hide_author=1",
)


class TikTokRouteTests(unittest.TestCase):
    def test_mobile_legacy_and_player_links_share_the_same_post_and_inline_identity(self):
        for url in (*ALIASES, POST.replace("www.", "m."), POST.replace("www.", "")):
            with self.subTest(url=url):
                link = normalize_url(url)
                self.assertEqual(link.url, OWNERLESS if url in ALIASES else POST)
                self.assertEqual(link.tiktok_kind, "video")
                self.assertEqual(link.publication_id, ID)
                self.assertEqual(link.cache_key, normalize_url(POST).cache_key)
                self.assertEqual(inline_link(url), link)

    def test_photo_and_story_are_distinct_from_video_delivery(self):
        photo = normalize_url(f"https://m.tiktok.com/share/photo/{ID}?utm_source=fixture&share_comment_id=7")
        self.assertEqual(photo.url, f"https://www.tiktok.com/@/photo/{ID}?share_comment_id=7")
        self.assertEqual(photo.tiktok_kind, "photo")
        self.assertEqual(photo.without_comment.cache_key, normalize_url(POST).cache_key)
        self.assertIsNone(fallback_request(photo))
        keys = set()
        for spelling in ("story", "stories"):
            story = normalize_url(f"https://m.tiktok.com/@fixture/{spelling}/{ID}/")
            self.assertEqual(story.tiktok_kind, "story")
            self.assertEqual(gallery_target(story), ("https://www.tiktok.com/@fixture/stories", ID))
            self.assertEqual(inline_link(story.url), story)
            self.assertNotEqual(story.cache_key, normalize_url(POST).cache_key)
            self.assertIsNone(fallback_request(story))
            keys.add(story.cache_key)
        self.assertEqual(len(keys), 1)
        self.assertEqual(fallback_request(normalize_url(POST)).publication_id, ID)

    def test_nonpublication_paths_do_not_enter_a_generic_downloader(self):
        for url in (
            "https://www.tiktok.com/@fixture",
            "https://www.tiktok.com/@fixture/stories",
            "https://www.tiktok.com/@fixture/collection/any-123",
            "https://www.tiktok.com/tag/fixture",
            "https://www.tiktok.com/music/fixture-123",
            "https://www.tiktok.com/player/v1?playlistId=123",
            f"https://www.tiktok.com/static/profile-video?id={ID}&id=123",
            f"https://www.tiktok.com/embed/v2/{ID}/another",
            "https://vt.tiktok.com/fixture/another",
            "https://m.tiktok.com/t/",
            f"https://www.tiktokv.com.invalid/share/video/{ID}",
        ):
            with self.subTest(url=url), self.assertRaises(LinkError):
                normalize_url(url)
        self.assertIsNone(inline_link("https://m.tiktok.com/share/live/123/"))

    def test_gallery_matches_id_positions_and_full_photo_manifest(self):
        urls = ["https://p.tiktokcdn.com/example-1.jpg", "https://p.tiktokcdn.com/example-2.jpg"]
        images = [{"imageURL": {"urlList": [url]}} for url in urls]
        rows = [
            [3, url, {"id": ID, "type": "image", "num": index, "imagePost": {"images": images}}]
            for index, url in enumerate(urls, 1)
        ]

        def parse(items):
            return parse_gallery(json.dumps(items).encode(), 10, tiktok_id=ID)

        self.assertEqual([url for url, _ in parse(rows)], urls)
        wrong = [3, urls[0], {**rows[0][2], "id": "900"}]
        for invalid in (rows[:1], rows[::-1], [rows[0], rows[0]], [wrong, rows[1]]):
            with self.subTest(invalid=invalid), self.assertRaises(MediaError) as caught:
                parse(invalid)
            self.assertEqual(caught.exception.code, "gallery_metadata")


class TikTokRoutePreparationTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_short_variants_resolve_the_same_item_and_preserve_explicit_comment(self):
        for url in (
            "https://vm.tiktok.com/Fixture/?comment_id=7",
            "https://vt.tiktok.com/Fixture?comment_id=7",
            "https://www.tiktok.com/t/Fixture/?comment_id=7",
            "https://m.tiktok.com/t/Fixture/?comment_id=7",
        ):
            with self.subTest(url=url):
                http = SimpleNamespace(
                    resolve=AsyncMock(return_value=f"https://www.tiktok.com/share/video/{ID}?comment_id=9"),
                    get_browser=AsyncMock(),
                )
                resolved = await TikTokComments(http).resolve(normalize_url(url))
                self.assertEqual(resolved.url, OWNERLESS + "?comment_id=7")
                http.get_browser.assert_not_awaited()

    async def test_alias_uses_the_same_primary_and_secondary_as_direct_video(self):
        media = LocalMedia(self.settings, None)
        media.photos.download = AsyncMock(return_value=None)
        media.tools.compatible_video = AsyncMock(return_value=(Asset("prepared.mp4", "video"), False))
        expected_link = normalize_url(OWNERLESS)

        async def extract(link, directory):
            self.assertEqual(link, expected_link)
            source = directory / "source.mp4"
            source.write_bytes(b"synthetic-video")
            return source, "Fixture"

        media.video.download = AsyncMock(side_effect=extract)
        for index, url in enumerate(ALIASES):
            with self.subTest(url=url):
                directory = self.root / str(index)
                directory.mkdir()
                bundle = await media.prepare(normalize_url(url), directory, RenderOptions(), True, CacheScope("local"))
                self.assertEqual((bundle.source_url, bundle.video.filename), (OWNERLESS, "prepared.mp4"))
                media.photos.download.assert_awaited_with(expected_link, directory)
                media.video.download.assert_awaited_with(expected_link, directory)

    async def test_wrong_tiktok_metadata_redirect_never_downloads_a_candidate(self):
        http = SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(url=POST.replace(ID, "900"), body=b"unrelated")),
        )
        media = SimpleNamespace(probe=AsyncMock())
        with self.assertRaises(MediaError) as caught:
            await TikTokPhotos(self.settings, http, media).download(normalize_url(ALIASES[-1]), self.root)
        self.assertEqual(caught.exception.code, "source_not_found")
        http.get.assert_awaited_once()
        media.probe.assert_not_awaited()

    async def test_video_fallback_requires_the_same_post_result(self):
        link = normalize_url(ALIASES[0])
        path = self.root / "source-001.mp4"
        path.write_bytes(b"synthetic-video")
        with (
            patch("services.ytdlp.SafeProxy") as proxy,
            patch("services.ytdlp.run_process", new_callable=AsyncMock) as process,
        ):
            proxy.return_value.__aenter__.return_value = SimpleNamespace(url="http://guard")
            process.return_value = ProcessResult(0, f'{IDENTITY_MARKER}"{ID}"'.encode(), b"")
            result, _ = await YtDlpAdapter(self.settings).download(link, self.root)
            self.assertEqual(result, path)
            command = process.await_args.args[0]
            self.assertIn(f"id = '{ID}'", command[command.index("--match-filter") + 1])
            process.return_value = ProcessResult(0, f'{IDENTITY_MARKER}"900"'.encode(), b"")
            with self.assertRaises(MediaError) as caught:
                await YtDlpAdapter(self.settings).download(link, self.root)
            self.assertEqual(caught.exception.code, "incomplete_album")
