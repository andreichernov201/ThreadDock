import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.egress import Gateway
from services.network import SafeProxy


@unittest.skipUnless(os.name == "posix", "Unix sockets")
class EgressTest(unittest.IsolatedAsyncioTestCase):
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
