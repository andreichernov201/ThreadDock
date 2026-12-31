import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.egress import Gateway, authorized_host
from services.links import PLATFORM_HOSTS
from services.network import SafeProxy


@unittest.skipUnless(os.name == "posix", "Unix sockets")
class EgressTest(unittest.IsolatedAsyncioTestCase):
    def test_platform_names_and_cdn_boundaries(self):
        for names in PLATFORM_HOSTS.values():
            for name in names:
                self.assertTrue(authorized_host(name))
        for name in (
            "api16-normal-useast8.tiktokv.us",
            "yt3.googleusercontent.com",
            "scontent.cdninstagram.com",
            "i.ytimg.com",
            "rr1.googlevideo.com",
            "video.twimg.com",
            "rutube.ru",
            "salam-2.rutube.ru",
            "pic.rutubelist.ru",
            "clips.twitch.tv",
            "usher.ttvnw.net",
            "static-cdn.jtvnw.net",
            "threads.com",
            "www.threads.com",
            "threads.net",
            "www.threads.net",
        ):
            self.assertTrue(authorized_host(name))
        for name in (
            "notinstagram.com",
            "other.googleusercontent.com",
            "instagram.com.invalid",
            "a..x.com",
            "a.x.com.",
            "::1",
            "127.0.0.1",
            "example.org",
            "rutube.ru.invalid",
            "ttvnw.net.invalid",
            "notjtvnw.net",
            "cloudfront.net",
            "threads.com.invalid",
            "notthreads.net",
            "api.threads.net",
            "unknown.threads.com",
        ):
            self.assertFalse(authorized_host(name))

    async def test_restricted_denies_unknown_before_dns(self):
        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root) / "auth")
            with (
                patch.dict(os.environ, MEDIA_EGRESS_SOCKET=path),
                patch.object(SafeProxy, "connect_public") as upstream,
            ):
                server = await asyncio.start_unix_server(Gateway(restricted=True).handle, path=path)
                async with server:
                    with self.assertRaises((ValueError, OSError)):
                        await SafeProxy()._connect("example.org", 443)
                upstream.assert_not_called()

    async def test_no_tcp_fallback_and_private_targets_closed(self):
        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root) / "gateway")
            with patch.dict(os.environ, MEDIA_EGRESS_SOCKET=path), patch("asyncio.open_connection") as tcp:
                proxy = SafeProxy()
                with self.assertRaises(OSError):
                    await proxy._connect("example.org", 443)
                server = await asyncio.start_unix_server(Gateway().handle, path=path, limit=512)
                async with server:
                    for host, port in (("127.0.0.1", 443), ("::1", 443), ("example.org", 80), ("bad\nname", 443)):
                        with self.assertRaises((ValueError, OSError)):
                            await proxy._connect(host, port)
                tcp.assert_not_called()
