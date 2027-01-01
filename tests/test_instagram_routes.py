"""Instagram dispatch with pinned extractor-shaped fixtures and no network."""

import base64
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from core.instagram_links import story_from_url
from services.apify_fallback import accepts_fallback
from services.apify_requests import apify_link
from services.gallery import GalleryAdapter
from services.inline_video import inline_link
from services.links import LinkError, normalize_url
from services.pipeline import MediaPipeline
from services.render_nodes import public_target
from tests.support import DatabaseFixture
from worker.settings import WorkerSettings

HOST = "https://www.instagram.com"
STORY = HOST + "/stories/fixture/123/"
STORY_BASE = HOST + "/stories/fixture/"
HIGHLIGHT = HOST + "/stories/highlights/456/"
SELECTED = HIGHLIGHT + "?story_media_id=123"
SHARE = HOST + "/s/" + base64.b64encode(b"highlight:456").decode().rstrip("=")
PHOTO = "https://fixture.cdninstagram.com/photo.jpg"


class InstagramLinksTests(unittest.TestCase):
    def test_posts_reels_embeds_and_legacy_video_share_identity(self):
        post = HOST + "/p/Example/"
        reel = HOST + "/reel/Example/"
        links = {
            post: post,
            post + "embed/captioned/?utm_source=ignored": post,
            "https://m.instagram.com/fixture/p/Example/": post,
            "https://instagram.com/fixture/reels/Example/?igsh=ignored": reel,
            HOST + "/reel/Example/embed": reel,
            HOST + "/tv/Example/": None,
        }
        keys = set()
        for raw, expected in links.items():
            with self.subTest(raw=raw):
                link = normalize_url(raw)
                keys.add(link.cache_key)
                self.assertEqual(link.publication_id, "Example")
                self.assertEqual(inline_link(raw), link)
                self.assertEqual(apify_link(raw).url if apify_link(raw) else None, expected)
        self.assertEqual(len(keys), 1)
        self.assertEqual(normalize_url(post + "?img_index=2").cache_key, normalize_url(post).cache_key)

    def test_selected_highlight_alias_is_not_the_album_and_keeps_only_selector(self):
        raw = SHARE + "/?story_media_id=123&igsh=ignored&access_key=hidden"
        canonical = normalize_url(SELECTED)
        self.assertEqual(normalize_url(raw), canonical)
        self.assertEqual(inline_link(raw), canonical)
        self.assertEqual(normalize_url(SHARE).url, HIGHLIGHT)
        self.assertNotEqual(canonical.cache_key, normalize_url(HIGHLIGHT).cache_key)
        self.assertNotEqual(canonical.cache_key, normalize_url(HIGHLIGHT + "?story_media_id=124").cache_key)
        self.assertNotEqual(canonical.cache_key, hashlib.sha256(("media-v3:" + SELECTED).encode()).hexdigest())
        self.assertIsNone(apify_link(canonical.url))
        self.assertFalse(accepts_fallback(canonical.url))
        self.assertIsNone(public_target(canonical))

    def test_wrong_encoded_kind_and_ambiguous_selectors_do_not_widen(self):
        for raw in (
            HOST + "/s/" + base64.b64encode(b"story:456").decode(),
            SHARE + "?story_media_id=001",
            SHARE + "?story_media_id=",
            SELECTED + "&story_media_id=456",
            SELECTED + "&story_media_id=123",
            HOST + "/stories/highlights/456/malformed/",
            HOST + "/stories/fixture/123/malformed/",
        ):
            with self.subTest(raw=raw), self.assertRaises(LinkError):
                normalize_url(raw)

    def test_story_link_strips_tracking_without_becoming_a_post(self):
        raw = "https://m.instagram.com/stories/Fixture/123?utm_source=fixture&dmpr=opaque"
        link = normalize_url(raw)
        self.assertEqual(link.url, STORY)
        self.assertEqual(inline_link(raw), link)
        self.assertFalse(link.publication_id)
        self.assertIsNone(apify_link(raw))
        self.assertTrue(accepts_fallback(raw))
        self.assertIsNone(public_target(link))

    def test_typed_short_paths_and_non_publication_paths(self):
        for prefix in ("", "p/", "reel/", "reels/", "tv/"):
            with self.subTest(prefix=prefix):
                url = HOST + f"/share/{prefix}Synthetic1/"
                self.assertTrue(normalize_url(url).is_short)
                self.assertEqual(apify_link(url).url, url)
        for path in ("/fixture/", "/fixture/reels/", "/stories/fixture/", "/reels/audio/123/", "/direct/p/Example/"):
            with self.subTest(path=path):
                self.assertIsNone(apify_link(HOST + path))
                self.assertIsNone(public_target(normalize_url(HOST + path)))

    @unittest.skipUnless(importlib.util.find_spec("gallery_dl"), "gallery-dl is not installed")
    def test_pinned_gallery_extractor_selects_single_highlight_item(self):
        from gallery_dl.extractor.instagram import InstagramStoriesExtractor

        for raw in (STORY, SELECTED, SHARE + "?story_media_id=123"):
            with self.subTest(raw=raw):
                target = story_from_url(normalize_url(raw).url)
                extractor = InstagramStoriesExtractor.from_url(target.gallery_url)
                self.assertEqual(extractor.media_id, "123")
                self.assertEqual(extractor.highlight_id, "highlight:456" if target.highlight_id else None)

    @unittest.skipUnless(importlib.util.find_spec("yt_dlp"), "yt-dlp is not installed")
    def test_pinned_yt_dlp_story_video_identity(self):
        from yt_dlp.extractor.instagram import InstagramStoryIE, _pk_to_id

        for url in (STORY, SELECTED):
            self.assertTrue(InstagramStoryIE.suitable(url))
            target = story_from_url(url)
            self.assertEqual(target.video_shortcode, _pk_to_id(target.media_id))


def gallery_item(*, post_url=STORY_BASE, kind="story", media_id="123", **fields):
    # gallery-dl 1.32.22 emits the album's post_url and the numeric item's media_id.
    return {
        "category": "instagram",
        "type": kind,
        "post_url": post_url,
        "media_id": media_id,
        "extension": "jpg",
        **fields,
    }


class InstagramGalleryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.gallery = GalleryAdapter(WorkerSettings(), None, None)
        self.gallery.render_entries = AsyncMock(return_value="rendered")
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def download(self, source, *metadata, check_url=None, stderr=b""):
        output = json.dumps([[3, PHOTO, item] for item in metadata]).encode()
        with patch(
            "services.gallery.run_process",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    returncode=0,
                    stdout=output,
                    stderr=stderr,
                )
            ),
        ) as child:
            result = await self.gallery.download(normalize_url(source), self.directory)
        if check_url:
            self.assertEqual(child.await_args.args[0][-1], check_url)
        return result

    async def test_exact_story_and_selected_highlight_enter_existing_renderer(self):
        self.assertEqual(await self.download(STORY, gallery_item(), check_url=STORY), "rendered")
        selected = gallery_item(kind="highlight", post_url=HIGHLIGHT)
        audio = gallery_item(kind="highlight", post_url=HIGHLIGHT, audio_url="fixture", extension="mp3")
        encoded = base64.b64encode(b"highlight:456").decode("ascii")
        self.assertEqual(
            await self.download(SELECTED, selected, audio, check_url=HOST + f"/s/{encoded}?story_media_id=123"),
            "rendered",
        )
        self.assertEqual(self.gallery.render_entries.await_args.args[2], [(PHOTO, selected)])

    async def test_whole_highlight_must_begin_at_first_position(self):
        item = gallery_item(kind="highlight", post_url=HIGHLIGHT, num=2, count=1)
        with self.assertRaises(MediaError) as caught:
            await self.download(HIGHLIGHT, item)
        self.assertEqual(caught.exception.code, "incomplete_album")
        self.gallery.render_entries.assert_not_awaited()
        self.assertEqual(
            await self.download(HIGHLIGHT, {**item, "num": 1}),
            "rendered",
        )

    async def test_highlight_with_missing_media_is_not_rendered_as_complete(self):
        item = gallery_item(kind="highlight", post_url=HIGHLIGHT)
        with self.assertRaises(MediaError) as caught:
            await self.download(HIGHLIGHT, item, stderr=b"[instagram][warning] Missing media in post 456")
        self.assertEqual(caught.exception.code, "incomplete_album")
        self.gallery.render_entries.assert_not_awaited()

    async def test_never_renders_other_story_or_widens_highlight_selection(self):
        off_target = [
            (STORY, [gallery_item(media_id="999")]),
            (STORY, [gallery_item(post_url=HOST + "/stories/other/")]),
            (STORY, [gallery_item(), gallery_item()]),
            (SELECTED, [gallery_item(kind="highlight", post_url=HIGHLIGHT, media_id="999")]),
            (SELECTED, [gallery_item(kind="highlight", post_url=HOST + "/stories/highlights/789/")]),
        ]
        for source, items in off_target:
            with self.subTest(source=source, items=items), self.assertRaises(MediaError) as caught:
                await self.download(source, *items)
            self.assertEqual(caught.exception.code, "incomplete_album")
        self.gallery.render_entries.assert_not_awaited()


class InstagramStoryPipelineTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_native_fallback_only_for_one_exact_media_id(self):
        pipeline = MediaPipeline(self.settings, self.database, None)
        local = pipeline.local
        local.gallery.download = AsyncMock(side_effect=MediaError("Unavailable", code="unavailable"))
        local.video.download = AsyncMock(side_effect=MediaError("Login needed", code="authentication"))
        for url in (STORY, SELECTED):
            with self.subTest(url=url), self.assertRaises(MediaError) as caught:
                await pipeline.fetch(url)
            self.assertEqual(caught.exception.code, "authentication")
            self.assertEqual(local.video.download.await_args.kwargs, {"expected_id": "B7"})
        local.video.download.reset_mock()
        with self.assertRaises(MediaError) as caught:
            await pipeline.fetch(HIGHLIGHT)
        self.assertEqual(caught.exception.code, "unavailable")
        local.video.download.assert_not_awaited()
