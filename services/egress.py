"""Bounded CONNECT transport for networkless media containers."""

import argparse
import asyncio
import os
import re
import sys
from contextlib import AsyncExitStack
from pathlib import Path

from core.instagram_apify import APIFY_SOCKET
from services.apify_gateway import ApifyGateway, read_token
from services.network import SafeProxy

SOCKET = Path("/run/egress/connect.sock")


AUTH_SOCKET = Path("/run/egress-auth/connect.sock")
# Suffixes are matched on DNS label boundaries. Shared hosting roots are excluded.
AUTH_DOMAINS = frozenset(
    """
instagram.com cdninstagram.com fbcdn.net
youtube.com youtu.be youtube-nocookie.com googlevideo.com ytimg.com ggpht.com youtubei.googleapis.com
tiktok.com tiktokcdn.com tiktokcdn-us.com tiktokcdn-eu.com tiktokv.com tiktokv.us byteoversea.com ibytedtos.com
vk.com vkvideo.ru vkuser.net userapi.com vk-cdn.net vkuseraudio.net vk-cdn.com
x.com twitter.com twimg.com
vimeo.com vimeocdn.com vod-adaptive-ak.vimeocdn.com
reddit.com redd.it redditmedia.com redditstatic.com
pinterest.com pinterest.ru pin.it pinimg.com
""".split()
)


def authorized_host(host: str) -> bool:
    if host.lower() == "yt3.googleusercontent.com":
        return True
    labels = host.lower().split(".")
    return (
        len(host) <= 253
        and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        and any(".".join(labels[i:]) in AUTH_DOMAINS for i in range(len(labels) - 1))
    )


class Gateway:
    def __init__(self, *, restricted: bool = False, connector=None):
        self.connector = connector
        self.allow_host = authorized_host if restricted else None
        self.active = 0

    async def handle(self, reader, writer):
        if self.active >= (8 if self.allow_host else 16):
            writer.close()
            return
        self.active += 1
        upstream = None
        pumps = []
        try:
            async with asyncio.timeout(10):
                line = await reader.readline()
                if not re.fullmatch(rb"[A-Za-z0-9.:_-]{1,253}\n", line):
                    return
                host = line[:-1].decode("ascii")
                if self.allow_host and not self.allow_host(host):
                    return
                remote, upstream = await (self.connector or SafeProxy.connect_public)(host, 443)
                writer.write(b"+")
                await writer.drain()
            async with asyncio.timeout(300):
                pumps = [
                    asyncio.create_task(SafeProxy._relay(src, dst))
                    for src, dst in ((reader, upstream), (remote, writer))
                ]
                await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, ValueError, TimeoutError, OverflowError):
            pass
        finally:
            writer.close()
            if upstream:
                upstream.close()
            self.active -= 1
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)


async def serve_unix(stack, path: Path, handler, limit: int):
    if path.is_socket():
        path.unlink()
    server = await asyncio.start_unix_server(handler.handle, path=str(path), limit=limit, backlog=24)
    await stack.enter_async_context(server)
    path.chmod(0o660)


async def main():
    paths = [SOCKET]
    if os.getenv("ENABLE_AUTH_GATEWAY") == "1":
        paths.append(AUTH_SOCKET)
    async with AsyncExitStack() as stack:
        for path in paths:
            await serve_unix(stack, path, Gateway(restricted=path == AUTH_SOCKET), 512)
        if token_file := os.getenv("APIFY_API_TOKEN_FILE"):
            try:
                await serve_unix(stack, APIFY_SOCKET, ApifyGateway(read_token(token_file), token_file=token_file), 512)
            except (OSError, ValueError):
                print("Apify relay unavailable; existing egress is unchanged.", file=sys.stderr)
        await asyncio.Future()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.parse_args()
    asyncio.run(main())
