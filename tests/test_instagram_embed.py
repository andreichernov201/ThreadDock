import importlib.util
import json
import unittest
import warnings
from dataclasses import replace
from http.cookiejar import Cookie, MozillaCookieJar
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from services.cookies import local_scope
from services.instagram import InstagramEmbed, InstagramGalleryError, parse_embed, video_post_id
from services.links import normalize_url
from tests.support import DatabaseFixture


def page(media):
    data = {"gql_data": {"shortcode_media": media}}
    return "<script>" + json.dumps({"contextJSON": json.dumps(data)}) + "</script>"


def video():
    return {
        "shortcode": "wanted",
        "is_video": True,
        "video_url": "https://cdninstagram.com/video.mp4",
        "display_url": "https://cdninstagram.com/cover.jpg",
    }


class EmbedParserTests(unittest.TestCase):
    def test_video_is_not_replaced_with_its_cover(self):
        entries = parse_embed(page(video()), "wanted", 100)
        self.assertEqual(entries[0][0], "https://cdninstagram.com/video.mp4")
        self.assertEqual(entries[0][1]["type"], "video")
        incomplete = video()
        del incomplete["video_url"]
        with self.assertRaises(MediaError):
            parse_embed(page(incomplete), "wanted", 100)

    def test_video_rendition_prefers_largest_explicit_safe_version_with_audio(self):
        media = video()
        media["dimensions"] = {"width": 1080, "height": 1920}
        media["has_audio"] = True
        media["video_versions"] = [
            {"url": "https://cdninstagram.com/lower.mp4", "width": 720, "height": 1280},
            {"url": "https://cdninstagram.com/high.mp4", "width": 1080, "height": 1920},
            {"url": "https://cdninstagram.com/silent.mp4", "width": 1440, "height": 2560, "has_audio": False},
            {"url": "https://127.0.0.1/unsafe", "width": 2160, "height": 3840},
        ]
        url, data = parse_embed(page(media), "wanted", 100)[0]
        self.assertEqual(url, "https://cdninstagram.com/high.mp4")
        self.assertEqual((data["width"], data["height"]), (1080, 1920))
        self.assertTrue(data["rendition_explicit"] and data["audio_expected"])
        del media["video_versions"]
        self.assertFalse(parse_embed(page(media), "wanted", 100)[0][1]["rendition_explicit"])

    def test_display_resources_are_ranked_within_the_same_photo(self):
        still = {
            "shortcode": "wanted",
            "is_video": False,
            "display_url": "https://cdninstagram.com/low.jpg",
            "display_resources": [
                {"src": "https://cdninstagram.com/large.jpg", "config_width": 1080, "config_height": 1350},
                {"src": "https://cdninstagram.com/small.jpg", "config_width": 320, "config_height": 400},
            ],
        }
        url, data = parse_embed(page(still), "wanted", 100)[0]
        self.assertEqual(url, "https://cdninstagram.com/large.jpg")
        self.assertEqual(data["type"], "image")

    def test_wrong_post_and_empty_embed_are_rejected(self):
        for html in (page(video()), '<script>{"contextJSON": "null"}</script>', "<html>No post</html>"):
            with self.subTest(html=html), self.assertRaises(MediaError):
                parse_embed(html, "another", 100)

    def test_mixed_carousel_preserves_every_member_and_order(self):
        still = {"is_video": False, "display_url": "https://cdninstagram.com/photo.jpg"}
        media = {"shortcode": "wanted", "edge_sidecar_to_children": {"edges": [{"node": still}, {"node": video()}]}}
        entries = parse_embed(page(media), "wanted", 100)
        self.assertEqual([meta["type"] for _, meta in entries], ["image", "video"])
        del media["edge_sidecar_to_children"]["edges"][1]["node"]["video_url"]
        with self.assertRaises(InstagramGalleryError):
            parse_embed(page(media), "wanted", 100)

    def test_limit_is_not_silent_truncation(self):
        media = {"shortcode": "wanted", "edge_sidecar_to_children": {"edges": [{"node": video()}, {"node": video()}]}}
        with self.assertRaises(MediaError) as caught:
            parse_embed(page(media), "wanted", 1)
        self.assertEqual(caught.exception.code, "photo_count")

    def test_unsafe_media_url_is_rejected(self):
        media = video()
        media["video_url"] = "http://127.0.0.1/private"
        with self.assertRaises(MediaError):
            parse_embed(page(media), "wanted", 100)

    def test_invalid_carousel_url_keeps_the_confirmed_gallery_status(self):
        still = {"is_video": False, "display_url": "http://invalid.example/photo.jpg"}
        media = {"shortcode": "wanted", "edge_sidecar_to_children": {"edges": [{"node": still}, {"node": video()}]}}
        with self.assertRaises(InstagramGalleryError) as caught:
            parse_embed(page(media), "wanted", 100)
        self.assertEqual(caught.exception.code, "unsafe_url")

    def test_only_single_post_video_routes_are_eligible(self):
        for path in ("/reel/wanted/", "/reels/wanted/", "/tv/wanted/", "/author/reel/wanted/"):
            self.assertEqual(video_post_id("https://www.instagram.com" + path), "wanted")
        for path in ("/author/", "/stories/author/123/", "/reel/wanted/other", "/p/wanted/"):
            self.assertIsNone(video_post_id("https://www.instagram.com" + path))


@unittest.skipUnless(importlib.util.find_spec("curl_cffi"), "curl_cffi media extra is not installed")
class EmbedHttpTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def response(self, body=b"", status=200):
        async def chunks():
            yield body

        return SimpleNamespace(
            status_code=status, headers={"Location": "https://other.example/"}, aiter_content=chunks, aclose=AsyncMock()
        )

    def context(self, response):
        context = AsyncMock()
        session = SimpleNamespace(get=AsyncMock(return_value=response))
        context.__aenter__.return_value = session
        return context, session

    async def test_malformed_jar_does_not_emit_parser_details(self):
        path = self.root / "synthetic"
        marker = "SYNTHETIC_INVALID_EXPIRY"
        row = ["example.invalid", "FALSE", "/", "FALSE", marker, "unused", ""]
        path.write_text("# Netscape HTTP Cookie File\n" + "\t".join(row) + "\n")
        settings = replace(self.settings, cookies_file=path)
        embed = InstagramEmbed(settings, None, scope=local_scope(settings, use_cookies=True))
        with warnings.catch_warnings(record=True) as captured, self.assertRaises(MediaError) as caught:
            warnings.simplefilter("always")
            await embed.entries(normalize_url("https://www.instagram.com/reel/wanted/"))
        self.assertEqual(caught.exception.code, "authentication")
        self.assertNotIn(marker, str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertEqual(len(captured), 0)

    async def test_public_embed_does_not_open_configured_cookie_jar(self):
        settings = replace(self.settings, cookies_file=self.root / "unused")
        embed = InstagramEmbed(settings, SimpleNamespace(proxy=SimpleNamespace(url="http://guard")))
        context, _ = self.context(self.response(page(video()).encode()))
        with (
            patch("services.instagram.MozillaCookieJar") as jar,
            patch("curl_cffi.requests.AsyncSession", return_value=context),
        ):
            await embed.entries(normalize_url("https://www.instagram.com/reel/wanted/"))
        jar.assert_not_called()

    async def test_only_instagram_cookies_reach_fixed_origin_and_original_is_unchanged(self):
        path = self.root / "session.txt"
        jar = MozillaCookieJar(str(path))
        for domain, name in (
            (".instagram.com", "sessionid"),
            (".other.example", "unrelated"),
            (".evilinstagram.com", "wrong"),
        ):
            jar.set_cookie(
                Cookie(0, name, "fixture", None, False, domain, True, True, "/", True, True, None, True, None, None, {})
            )
        jar.save(ignore_discard=True)
        original = path.read_bytes()
        response = self.response(page(video()).encode())
        context, session = self.context(response)
        settings = replace(self.settings, cookies_file=path)
        embed = InstagramEmbed(
            settings,
            SimpleNamespace(proxy=SimpleNamespace(url="http://guard")),
            scope=local_scope(settings, use_cookies=True),
        )
        with patch("curl_cffi.requests.AsyncSession", return_value=context) as factory:
            entries = await embed.entries(normalize_url("https://www.instagram.com/reel/wanted/"))
        self.assertEqual([cookie.name for cookie in factory.call_args.kwargs["cookies"]], ["sessionid"])
        self.assertEqual(factory.call_args.kwargs["proxy"], "http://guard")
        self.assertFalse(factory.call_args.kwargs["trust_env"])
        self.assertEqual(session.get.call_args.args[0], "https://www.instagram.com/p/wanted/embed/captioned/")
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        self.assertEqual(len(entries), 1)
        response.aclose.assert_awaited_once()
        self.assertEqual(path.read_bytes(), original)

    async def test_redirects_and_oversized_responses_are_closed_without_following(self):
        for response in (self.response(status=302), self.response(b"x" * (4 * 1024**2 + 1))):
            context, session = self.context(response)
            embed = InstagramEmbed(self.settings, SimpleNamespace(proxy=SimpleNamespace(url="http://guard")))
            with patch("curl_cffi.requests.AsyncSession", return_value=context), self.assertRaises(MediaError):
                await embed.entries(normalize_url("https://www.instagram.com/reel/wanted/"))
            session.get.assert_awaited_once()
            response.aclose.assert_awaited_once()
