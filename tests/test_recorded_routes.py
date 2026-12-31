import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from config import Settings
from core.models import Asset, CacheScope, RenderOptions
from services.links import normalize_url
from services.local_media import LocalMedia


class RecordedRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_rutube_and_twitch_recordings_use_the_local_video_extractor_first(self):
        identity = "abcdef0123456789abcdef0123456789"
        urls = (
            f"https://rutube.ru/video/{identity}/",
            f"https://rutube.ru/shorts/{identity}/",
            "https://www.twitch.tv/videos/123456789",
            "https://clips.twitch.tv/SyntheticClip-Ab_12",
        )
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            settings = Settings(token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", data_dir=root)
            media = LocalMedia(settings, None)

            async def extract(link, directory):
                source = directory / "source.mp4"
                source.write_bytes(b"synthetic-source")
                return source, "Synthetic recording"

            async def prepare(source, directory):
                self.assertEqual(source.read_bytes(), b"synthetic-source")
                (directory / "video.mp4").write_bytes(b"synthetic-output")
                return Asset("video.mp4", "video", 1, 320, 240), True

            media.video.download = AsyncMock(side_effect=extract)
            media.tools.compatible_video = AsyncMock(side_effect=prepare)
            media.gallery.download = AsyncMock(
                side_effect=AssertionError("Recorded video does not need gallery discovery")
            )
            media.photos.download = AsyncMock(side_effect=AssertionError("Not a TikTok photo post"))
            for index, url in enumerate(urls):
                with self.subTest(url=url):
                    link = normalize_url(url)
                    directory = root / str(index)
                    directory.mkdir()
                    bundle = await media.prepare(link, directory, RenderOptions(), False, CacheScope("local"))
                    self.assertEqual((bundle.platform, bundle.source_url), (link.platform, link.url))
                    self.assertEqual(bundle.video.path(directory).read_bytes(), b"synthetic-output")
                    media.video.download.assert_awaited_with(link, directory)
            self.assertEqual(media.video.download.await_count, len(urls))
            media.gallery.download.assert_not_awaited()
            media.photos.download.assert_not_awaited()
