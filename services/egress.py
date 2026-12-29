"""Bounded CONNECT transport for networkless media containers."""

import argparse
import asyncio
import os
import re
import sys
from contextlib import AsyncExitStack, suppress
from pathlib import Path

from core.instagram_apify import APIFY_SOCKET
from services.apify_gateway import ApifyGateway, read_token
from services.cobalt_wire import (
    COBALT_EGRESS_SOCKET,
    COBALT_HOST,
    COBALT_PORT,
    COBALT_PROXY_PORT,
    COBALT_RELAY_SOCKET,
    COBALT_SOCKET,
    relay_request,
    request_target,
)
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


def cobalt_host(host: str) -> bool:
    # V11 contacts Instagram for metadata and these Meta-owned CDNs for bodies.
    lowered = host.lower()
    labels = lowered.split(".")
    return (
        len(host) <= 253
        and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        and (
            lowered in {"www.instagram.com", "i.instagram.com", "instagram.com"}
            or lowered.endswith((".cdninstagram.com", ".fbcdn.net"))
        )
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
    def __init__(self, *, restricted: bool = False, cobalt: bool = False):
        self.allow_host = cobalt_host if cobalt else authorized_host if restricted else None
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
                remote, upstream = await SafeProxy.connect_public(host, 443)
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


class CobaltGateway:
    """One bounded request to an operator-owned service, never a generic proxy."""

    def __init__(self):
        self.active = 0

    async def handle(self, reader, writer):
        if self.active >= 8:
            writer.close()
            return
        self.active += 1
        upstream = None
        pumps = []
        try:
            async with asyncio.timeout(3):
                header = await reader.readuntil(b"\r\n\r\n")
                _, _, size = request_target(header)
                request = relay_request(header, await reader.readexactly(size))
                remote, upstream = await asyncio.open_connection(COBALT_HOST, COBALT_PORT)
                upstream.write(request)
                await upstream.drain()
            async with asyncio.timeout(600):
                pumps = [
                    asyncio.create_task(SafeProxy._relay(remote, writer)),
                    asyncio.create_task(reader.read(1)),
                ]
                done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                for finished in done:
                    finished.result()
        except (
            OSError,
            ValueError,
            TimeoutError,
            RecursionError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            pass
        finally:
            writer.close()
            if upstream:
                upstream.close()
            self.active -= 1
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)


class CobaltConnect:
    """Loopback-only HTTPS tunnel in the Cobalt-only no-network namespace."""

    def __init__(self):
        self.active = 0

    async def handle(self, reader, writer):
        if self.active >= 8:
            writer.close()
            return
        self.active += 1
        upstream = None
        pumps = []
        allowed = False
        try:
            async with asyncio.timeout(10):
                header = await reader.readuntil(b"\r\n\r\n")
                line = header.partition(b"\r\n")[0]
                match = re.fullmatch(rb"CONNECT ([A-Za-z0-9.-]{1,253}):443 HTTP/1\.[01]", line)
                if not match or not cobalt_host(match[1].decode("ascii")):
                    return
                remote, upstream = await asyncio.open_unix_connection(str(COBALT_EGRESS_SOCKET))
                upstream.write(match[1] + b"\n")
                await upstream.drain()
                if await remote.readexactly(1) != b"+":
                    return
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                allowed = True
            async with asyncio.timeout(300):
                pumps = [
                    asyncio.create_task(SafeProxy._relay(source, destination))
                    for source, destination in ((reader, upstream), (remote, writer))
                ]
                await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            if not allowed and not writer.is_closing():
                with suppress(OSError):
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            writer.close()
            if upstream:
                upstream.close()
            for pump in pumps:
                pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            self.active -= 1


async def serve_unix(stack, path: Path, handler, limit: int):
    if path.is_socket():
        path.unlink()
    server = await asyncio.start_unix_server(handler.handle, path=str(path), limit=limit, backlog=24)
    await stack.enter_async_context(server)
    path.chmod(0o660)


async def relay():
    async with AsyncExitStack() as stack:
        await serve_unix(stack, COBALT_RELAY_SOCKET, CobaltGateway(), 8192)
        proxy = await asyncio.start_server(
            CobaltConnect().handle, COBALT_HOST, COBALT_PROXY_PORT, limit=8192, backlog=8
        )
        await stack.enter_async_context(proxy)
        await asyncio.Future()


async def main():
    paths = [SOCKET]
    if os.getenv("ENABLE_AUTH_GATEWAY") == "1":
        paths.append(AUTH_SOCKET)
    if os.getenv("ENABLE_COBALT_GATEWAY") == "1":
        paths.append(COBALT_SOCKET)
    if os.getenv("ENABLE_COBALT_EGRESS") == "1":
        paths.append(COBALT_EGRESS_SOCKET)
    async with AsyncExitStack() as stack:
        for path in paths:
            handler = (
                CobaltGateway()
                if path == COBALT_SOCKET
                else Gateway(restricted=path == AUTH_SOCKET, cobalt=path == COBALT_EGRESS_SOCKET)
            )
            await serve_unix(stack, path, handler, 8192 if path == COBALT_SOCKET else 512)
        if token_file := os.getenv("APIFY_API_TOKEN_FILE"):
            try:
                await serve_unix(stack, APIFY_SOCKET, ApifyGateway(read_token(token_file), token_file=token_file), 512)
            except (OSError, ValueError):
                print("Apify relay unavailable; existing egress is unchanged.", file=sys.stderr)
        await asyncio.Future()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--cobalt-relay", action="store_true")
    asyncio.run(relay() if parser.parse_args().cobalt_relay else main())
