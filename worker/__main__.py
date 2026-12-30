"""Unix-socket media worker and active health check."""

import argparse
import asyncio
import logging
import os
import signal
import socket
import uuid
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path

from core.logging import SafeFormatter
from services.media_ipc import connect
from services.media_wire import OFFLINE, OFFLINE_CHAT
from services.processes import process_limits
from services.runtime import validate_tools
from worker.settings import load_worker


def enable_media_diagnostics() -> None:
    # Report only the media stages we own; never turn on third-party debug logs.
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter("%(asctime)s | %(message)s"))
    handler.addFilter(lambda record: record.getMessage().startswith("media_stage "))
    for name in (
        "services.media_stages",
        "services.local_media",
        "services.media",
        "services.http",
        "services.processes",
    ):
        logger = logging.getLogger(name)
        logger.handlers[:] = [handler]
        logger.setLevel(logging.INFO)
        logger.propagate = False


def bind(path: Path):
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("Unsafe socket path")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        if path.exists():
            if not path.is_socket() or path.stat().st_uid != os.geteuid():
                raise ValueError("Unsafe socket path")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise ValueError("Socket in use")
        sock.bind(str(path))
        path.chmod(0o660)
        return sock
    except BaseException:
        sock.close()
        raise


async def main(args, *, diagnostics=False):
    settings = load_worker(args.authorized)
    chat_tools = getattr(args, "chat_tools", False)
    if chat_tools and not args.offline:
        raise ValueError("Chat tools require the offline profile")
    if args.offline:
        if args.authorized or os.getenv("MEDIA_EGRESS_SOCKET") or settings.apify_enabled:
            raise ValueError("Invalid offline profile")
        settings = replace(settings, profile=OFFLINE_CHAT if chat_tools else OFFLINE)
    if args.check:
        _, writer = await connect(str(args.socket), uuid.uuid4().hex, settings.profile)
        writer.close()
        await writer.wait_closed()
        return
    from worker.server import Server

    if diagnostics and not args.offline and not args.authorized:
        enable_media_diagnostics()
    if not args.offline:
        validate_tools(settings)
    else:
        import shutil

        if not shutil.which(settings.ffmpeg) or (chat_tools and not shutil.which(settings.ffprobe)):
            raise ValueError("Missing FFmpeg")
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    os.umask(0o077)
    async with AsyncExitStack() as stack:
        if speed := getattr(args, "render_mbps", 0):
            if args.offline or args.authorized or settings.profile or not settings.apify_enabled:
                raise ValueError("Nodes require the isolated public source profile")
            from services.render_nodes import RenderNodes

            nodes = RenderNodes(speed)
            bridge = stack.enter_context(bind(args.socket.with_name("render.sock")))
            await stack.enter_async_context(await asyncio.start_unix_server(nodes.accept, sock=bridge))
            stack.callback(nodes.close)
            settings = replace(settings, render_nodes=nodes)
        worker = Server(settings)
        stack.enter_context(
            process_limits(
                network=settings.network_processes,
                compute=settings.compute_processes,
                overlap=settings.slots == 2
                and settings.compute_processes == 1
                and settings.public_prepare_source_bytes > settings.max_download_bytes
                and not settings.profile,
            )
        )
        sock = stack.enter_context(bind(args.socket))
        server = await asyncio.start_unix_server(worker.handle, sock=sock)
        try:
            await stop.wait()
        finally:
            server.close()
            await worker.shutdown()
            await server.wait_closed()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--authorized", action="store_true")
    parser.add_argument(
        "--chat-tools", action="store_true", help="Enable chat conversion on a networkless offline worker"
    )
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--render-mbps", type=int, default=0)
    parser.add_argument("--diagnostics", action="store_true", help="Log public media stages without source links")
    try:
        args = parser.parse_args()
        asyncio.run(main(args, diagnostics=args.diagnostics))
    except Exception:
        raise SystemExit("Media worker startup or health check failed") from None
