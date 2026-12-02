import unittest
from unittest.mock import Mock

from core.models import Asset, RenderOptions
from services.inline_video import InlineVideos, inline_link


class InlineVideosTests(unittest.TestCase):
    def setUp(self):
        self.settings = Mock(inline_cache_chat_id=0)
        self.database = Mock()
        self.bot = Mock(id=123)
        self.inline = InlineVideos(self.settings, self.database, self.bot, Mock())

    def test_one_supported_link_only(self):
        self.assertIsNotNone(inline_link("https://youtu.be/abcdefghijk"))
        for raw in ("", "hello", "https://example.com/video", "https://www.tiktok.com/@test/live"):
            self.assertIsNone(inline_link(raw))
        self.assertIsNone(inline_link("https://youtu.be/abcdefghijk https://youtu.be/12345678901"))

    def test_ticket_is_user_bound_and_single_use(self):
        raw = "https://youtu.be/abcdefghijk"
        ticket = self.inline.ticket(1, raw)
        self.assertEqual(self.inline.ticket(1, raw), ticket)
        self.assertIsNone(self.inline.consume(2, ticket))
        self.assertEqual(self.inline.consume(1, ticket), raw)
        self.assertIsNone(self.inline.consume(1, ticket))

    def test_cached_single_video(self):
        link = inline_link("https://youtu.be/abcdefghijk")
        self.database.get_delivery_cache.return_value.items.return_value = (Asset("video.mp4", "video"),)
        self.database.file_id.return_value = "telegram-file"
        result = self.inline.result(link, RenderOptions())
        self.assertEqual(result.video_file_id, "telegram-file")
        self.assertEqual(result.id, link.cache_key)
        self.database.get_delivery_cache.return_value.items.return_value = (Asset("photo.jpg", "photo"),)
        self.assertIsNone(self.inline.result(link, RenderOptions()))

    def test_no_staging_without_config(self):
        self.assertFalse(self.inline.prepare(inline_link("https://youtu.be/abcdefghijk"), RenderOptions()))
