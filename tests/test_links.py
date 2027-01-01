import unittest
from dataclasses import dataclass

from services.links import LinkError, extract_urls, normalize_url


@dataclass
class Entity:
    type: str
    offset: int
    length: int
    url: str | None = None


class ExtractUrlsTests(unittest.TestCase):
    def test_surrounding_text_order_and_duplicates(self):
        text = "Первое https://youtu.be/abc, второе https://vk.com/video-1_2! https://youtu.be/abc"
        self.assertEqual(extract_urls(text), ["https://youtu.be/abc", "https://vk.com/video-1_2"])

    def test_no_urls(self):
        self.assertEqual(extract_urls("Привет!"), [])

    def test_www_without_scheme(self):
        self.assertEqual(extract_urls("www.youtube.com/watch?v=abc"), ["www.youtube.com/watch?v=abc"])

    def test_balanced_parentheses(self):
        self.assertEqual(extract_urls("(https://vimeo.com/test_(one))."), ["https://vimeo.com/test_(one)"])

    def test_telegram_utf16_offsets_after_emoji(self):
        url = "https://youtu.be/abc"
        self.assertEqual(extract_urls("🔥 " + url, [Entity("url", 3, len(url))]), [url])

    def test_hidden_link_takes_precedence_over_visible_url(self):
        text = "https://x.com/user/status/1"
        target = "https://youtu.be/abc"
        self.assertEqual(extract_urls(text, [Entity("text_link", 0, len(text), target)]), [target])

    def test_hidden_and_plain_urls_keep_message_order(self):
        text = "ролик https://vk.com/video-1_2"
        self.assertEqual(
            extract_urls(text, [Entity("text_link", 0, 5, "https://youtu.be/abc")]),
            ["https://youtu.be/abc", "https://vk.com/video-1_2"],
        )

    def test_broken_entity_is_ignored(self):
        self.assertEqual(extract_urls("🔥", [Entity("url", 1, 1)]), [])


class NormalizeUrlTests(unittest.TestCase):
    def test_live_routes_are_distinct_from_recordings_and_live_photos(self):
        for url in [
            "https://www.tiktok.com/@user/live",
            "https://m.tiktok.com/share/live/123/",
            "https://www.instagram.com/user/live/123/",
            "https://www.instagram.com/live/123/",
        ]:
            with self.subTest(url=url):
                self.assertTrue(normalize_url(url).is_live)
        for url in [
            "https://youtube.com/live/abc",
            "https://www.instagram.com/tv/abc/",
            "https://www.tiktok.com/@live/video/123",
            "https://www.tiktok.com/@user/photo/123",
        ]:
            with self.subTest(url=url):
                self.assertFalse(normalize_url(url).is_live)

    def test_youtube_publication_identity_ignores_timestamps_and_url_shape(self):
        variants = [
            "https://youtu.be/abc?t=10",
            "https://www.youtube.com/watch?v=abc",
            "https://youtube.com/shorts/abc",
        ]
        self.assertEqual(len({normalize_url(url).cache_key for url in variants}), 1)

    def test_tiktok_video_and_photo_routes_share_post_identity(self):
        self.assertEqual(
            normalize_url("https://www.tiktok.com/@one/video/123").cache_key,
            normalize_url("https://www.tiktok.com/@two/photo/123?share=1").cache_key,
        )

    def test_supported_share_routes_resolve_to_publication_identity(self):
        routes = [
            (
                "https://pin.it/short",
                "https://www.pinterest.ru/pin/plant--123/?ref=9",
                "https://www.pinterest.com/pin/123/",
            ),
            (
                "https://redd.it/example",
                "https://www.reddit.com/r/example/comments/abc/title/?share=9",
                "https://old.reddit.com/comments/abc/",
            ),
            (
                "https://www.instagram.com/share/reel/example",
                "https://www.instagram.com/user/reels/abc/",
                "https://www.instagram.com/p/abc/",
            ),
        ]
        for short, redirect, canonical in routes:
            with self.subTest(short=short):
                link = normalize_url(short)
                self.assertTrue(link.is_short)
                target = link.short_target(redirect)
                self.assertFalse(target.is_short)
                self.assertEqual(target.cache_key, normalize_url(canonical).cache_key)
                self.assertNotIn("?", target.url)

    def test_youtube_short_url_and_tracking(self):
        link = normalize_url(" http://youtu.be/abc?si=tracking&t=10&utm_source=test#fragment ")
        self.assertEqual(link.url, "https://www.youtube.com/watch?v=abc&t=10")
        self.assertEqual(link.platform, "YouTube")

    def test_playlist_parameter_removed_from_single_video(self):
        self.assertEqual(
            normalize_url("https://m.youtube.com/watch?v=abc&list=123&index=2").url,
            "https://www.youtube.com/watch?v=abc",
        )

    def test_platforms(self):
        cases = {
            "https://vm.tiktok.com/example/": "TikTok",
            "https://www.instagram.com/reel/abc/": "Instagram",
            "https://youtube.com/shorts/abc": "YouTube",
            "https://vkvideo.ru/video-1_2": "VK",
            "https://twitter.com/user/status/1": "X",
            "vimeo.com/123": "Vimeo",
            "https://www.reddit.com/r/test/comments/abc/test/": "Reddit",
            "https://redd.it/abc": "Reddit",
            "https://v.redd.it/abc": "Reddit",
            "https://www.pinterest.com/pin/123/": "Pinterest",
            "https://pin.it/abc": "Pinterest",
        }
        for url, platform in cases.items():
            with self.subTest(url=url):
                self.assertEqual(normalize_url(url).platform, platform)

    def test_recorded_rutube_and_twitch_links_are_canonical_without_access_parameters(self):
        identity = "abcdef0123456789abcdef0123456789"
        cases = (
            (
                f"http://www.rutube.ru/video/{identity.upper()}?token=fake#fragment",
                "Rutube",
                f"https://rutube.ru/video/{identity}/",
                identity,
            ),
            (
                f"https://rutube.ru/shorts/{identity}/?utm_source=sample",
                "Rutube",
                f"https://rutube.ru/shorts/{identity}/",
                identity,
            ),
            (
                "https://m.twitch.tv/videos/123456789?t=5m&token=fake#fragment",
                "Twitch",
                "https://www.twitch.tv/videos/123456789",
                "123456789",
            ),
            (
                "https://www.twitch.tv/sample_user/clip/SyntheticClip-Ab_12?tt_content=sample",
                "Twitch",
                "https://clips.twitch.tv/SyntheticClip-Ab_12",
                "SyntheticClip-Ab_12",
            ),
            (
                "https://clips.twitch.tv/SyntheticClip-Ab_12/",
                "Twitch",
                "https://clips.twitch.tv/SyntheticClip-Ab_12",
                "SyntheticClip-Ab_12",
            ),
        )
        for raw, platform, canonical, publication in cases:
            with self.subTest(raw=raw):
                link = normalize_url(raw)
                self.assertEqual((link.platform, link.url, link.publication_id), (platform, canonical, publication))
                self.assertFalse(link.is_short)
                self.assertFalse(link.is_live)
                self.assertEqual(link.cache_key, normalize_url(canonical).cache_key)

    def test_recorded_routes_reject_channels_livestreams_playlists_and_nonpublication_paths(self):
        identity = "abcdef0123456789abcdef0123456789"
        cases = (
            "https://rutube.ru/channel/1234/",
            "https://rutube.ru/live/1234/",
            "https://rutube.ru/playlist/1234/",
            "https://rutube.ru/video/not-a-publication/",
            f"https://rutube.ru/video/{identity}/more",
            f"https://rutube.ru.invalid/video/{identity}/",
            "https://www.twitch.tv/sample_user",
            "https://www.twitch.tv/sample_user/live",
            "https://www.twitch.tv/sample_user/videos",
            "https://www.twitch.tv/collections/Example",
            "https://www.twitch.tv/videos/0",
            "https://www.twitch.tv/videos/0001",
            "https://www.twitch.tv/videos/123456789012345678901",
            "https://www.twitch.tv/videos/123/more",
            "https://clips.twitch.tv/embed?clip=SyntheticClip",
            "https://clips.twitch.tv/Create",
            "https://www.twitch.tv/sample_user/clip/embed",
            "https://www.twitch.tv/sample_user/clip/SyntheticClip/more",
            "https://clips.twitch.tv/" + "a" * 129,
            "https://clips.twitch.tv.invalid/SyntheticClip",
            "https://clips.twitch.tv/Synthetic%2FClip",
            "https://name:password@www.twitch.tv/videos/123",
            "https://www.twitch.tv:444/videos/123",
        )
        for url in cases:
            with self.subTest(url=url), self.assertRaises(LinkError):
                normalize_url(url)

    def test_unsafe_and_unsupported_urls_are_rejected(self):
        cases = [
            "file:///etc/passwd",
            "ftp://youtube.com/video",
            "javascript:alert(1)",
            "https://127.0.0.1/video",
            "https://[::1]/video",
            "https://2130706433/video",
            "https://youtube.com.evil.example/video",
            "https://evil-youtube.com/video",
            "https://user:password@youtube.com/watch?v=1",
            "https://youtube.com:444/video",
            "https://youtube.com:0/video",
            "https://youtube.com:bad/video",
            "https://youtube.com\\@evil.example/video",
            "https://youtube.com./video",
            "https://youtube.com/%0d%0a",
            "https://youtube.com/\nwatch?v=1",
            "https://youtube.com/playlist?list=abc",
            "https://youtube.com",
            "",
        ]
        for url in cases:
            with self.subTest(url=url), self.assertRaises(LinkError):
                normalize_url(url)


if __name__ == "__main__":
    unittest.main()
