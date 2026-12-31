"""Silent synthetic large-file transport rehearsal; no production bot or archive."""

import argparse
import asyncio
import hashlib
import json
import os
import resource
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import FSInputFile
from aiohttp import web
from dotenv import dotenv_values

from archive.vault_runtime import TelegramFiles
from core.models import Asset
from core.scheduling import upload_timeout
from services.delivery import send_single
from services.local_bot_api import local_api

SIZES = {49: 120, 200: 300, 500: 600}
CHUNK = 1024**2
WIDTH, HEIGHT = 640, 360
MOCK_TOKEN = "123456:fixture-fixture-fixture-fixture"
MOCK_USERNAME = "FixtureLocalApiBot"
MOCK_CHAT = 42


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fixture(path: Path, megabytes: int) -> Asset:
    """Generate silent MP4; a legal free atom supplies an exact transfer size."""
    duration = SIZES[megabytes]
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=gray:s={WIDTH}x{HEIGHT}:r=15",
            "-t",
            str(duration),
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-preset",
            "ultrafast",
            "-movflags",
            "+faststart",
            str(path),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=300,
    )
    remaining = megabytes * 1_000_000 - path.stat().st_size
    if remaining < 8:
        raise ValueError("Synthetic fixture exceeds transfer size")
    with path.open("ab") as output:
        output.write(struct.pack(">I4s", remaining, b"free"))
        remaining -= 8
        zeros = bytes(CHUNK)
        while remaining:
            size = min(remaining, CHUNK)
            output.write(zeros[:size])
            remaining -= size
        output.flush()
        os.fsync(output.fileno())
    return Asset(path.name, "video", duration, WIDTH, HEIGHT)


def private_values(path: Path):
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or path.parent.stat().st_uid != os.geteuid()
        or stat.S_IMODE(path.parent.stat().st_mode) != 0o700
    ):
        raise ValueError("Use a private dedicated test bot configuration")
    return dotenv_values(path, interpolate=False)


def private_config(path: Path):
    values = private_values(path)
    token = values.get("BOT_TOKEN")
    username = values.get("TEST_BOT_USERNAME") or values.get("BOT_EXPECTED_USERNAME")
    if not token or not username:
        raise ValueError("Test bot credentials missing")
    return token, username.removeprefix("@")


async def transfer(bot: Bot, directory: Path, megabytes: int, chat: int) -> dict:
    file = directory / f"synthetic-{megabytes}MB.mp4"
    free = shutil.disk_usage(directory).free
    if free < (megabytes * 2 + 256) * 1_000_000:
        raise ValueError("Insufficient disk space for the fixture and API copy")
    start = time.monotonic()
    asset = await asyncio.to_thread(fixture, file, megabytes)
    generated = time.monotonic() - start
    size = file.stat().st_size
    expected = await asyncio.to_thread(digest, file)
    started = time.monotonic()
    result = await send_single(
        bot,
        asset,
        FSInputFile(file),
        {"chat_id": chat, "request_timeout": upload_timeout(size, 1800)},
    )
    upload_seconds = time.monotonic() - started
    if result.video is None or result.video.file_size != size:
        raise ValueError("Bot API returned a different video size")
    print(f"Accepted {size} bytes; verifying the archive readback", file=sys.stderr, flush=True)
    started = time.monotonic()
    received = hashlib.sha256()
    received_bytes = largest_chunk = 0
    async for block in TelegramFiles(bot).stream(result.video.file_id, size=size):
        received_bytes += len(block)
        largest_chunk = max(largest_chunk, len(block))
        received.update(block)
    read_seconds = time.monotonic() - started
    if received_bytes != size or received.hexdigest() != expected:
        raise ValueError("Incoming video does not match the sent fixture")
    # Linux ru_maxrss is the process lifetime high-water RSS (KiB).
    return {
        "size_bytes": size,
        "duration_seconds": SIZES[megabytes],
        "fixture_seconds": round(generated, 3),
        "send_seconds": round(upload_seconds, 3),
        "read_seconds": round(read_seconds, 3),
        "largest_read_chunk_bytes": largest_chunk,
        "process_peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        "disk_free_before_bytes": free,
        "disk_free_during_bytes": shutil.disk_usage(directory).free,
        "sha256_match": True,
    }


class MockApi:
    """Loopback fake of the upload and local getFile contract, not Telegram."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.last = None
        from aiogram.types import BotFullInfo

        self.user = {"id": 123456, "is_bot": True, "first_name": "Fixture", "username": MOCK_USERNAME}
        self.user.update(
            {
                name: False
                for name, field in BotFullInfo.model_fields.items()
                if field.is_required() and field.annotation is bool and name != "is_bot"
            }
        )

    async def get_me(self, _request):
        return web.json_response({"ok": True, "result": self.user})

    async def send_video(self, request):
        reader = await request.multipart()
        path = self.directory / "fixture.mp4"
        fields = {}
        while part := await reader.next():
            if part.filename:
                with path.open("wb") as file:
                    while data := await part.read_chunk(size=256 * 1024):
                        file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
            else:
                fields[part.name] = await part.text()
        self.last = {
            "file_id": "fixture",
            "file_unique_id": "fixture",
            "width": WIDTH,
            "height": HEIGHT,
            "duration": int(fields["duration"]),
            "file_size": path.stat().st_size,
        }
        return web.json_response(
            {
                "ok": True,
                "result": {
                    "message_id": 1,
                    "date": int(time.time()),
                    "chat": {"id": MOCK_CHAT, "type": "private", "first_name": "Fixture"},
                    "video": self.last,
                },
            }
        )

    async def get_file(self, _request):
        return web.json_response(
            {
                "ok": True,
                "result": {
                    "file_id": "fixture",
                    "file_unique_id": "fixture",
                    "file_size": self.last["file_size"],
                    "file_path": "/api/fixture.mp4",
                },
            }
        )


async def exercise(token, username, base, directory, api_files, server_files, chat, sizes, *, mock=False):
    # The caller selects an independently verified test bot. No polling, no
    # cloud logOut, and no retry of an uncertain send in this utility.
    async with Bot(token, session=AiohttpSession(api=local_api(base, api_files, server_files))) as bot:
        actual = await bot.get_me()
        if actual.username != username:
            raise ValueError("Test bot username differs")
        if not mock:
            target = await bot.get_chat(chat)
            if target.type != "private" or target.id != chat:
                raise ValueError("Test chat is not the selected private chat")
        for size in sizes:
            with tempfile.TemporaryDirectory(dir=directory, prefix="td-media-check-") as work:
                row = await transfer(bot, Path(work), size, chat)
            print(json.dumps({"transport": "loopback mock" if mock else "Local Bot API", **row}), flush=True)


async def main(args):
    with tempfile.TemporaryDirectory(dir=args.work, prefix="td-api-check-") as work:
        directory = Path(work)
        if args.config is not None:
            base = urlsplit(args.api)
            if (
                base.scheme != "http"
                or base.hostname not in {"127.0.0.1", "::1", "localhost"}
                or base.username is not None
                or base.password is not None
                or base.query
                or base.fragment
                or base.path not in ("", "/")
            ):
                raise ValueError("The live smoke helper requires a private loopback Local Bot API endpoint")
            token, username = private_config(args.config)
            if args.chat_id is None:
                args.chat_id = int(private_values(args.config.parent / "peer.env")["TEST_CHAT_ID"])
            if args.chat_id <= 0 or args.api_files is None:
                raise ValueError("Select the authorized private test chat and mounted Local Bot API files")
            await exercise(
                token, username, args.api, directory, args.api_files, args.server_files, args.chat_id, args.sizes
            )
            return
        cache = directory / "remote"
        cache.mkdir()
        mock = MockApi(cache)
        app = web.Application(client_max_size=600 * 1_000_000)
        for method, handler in (("getMe", mock.get_me), ("getFile", mock.get_file), ("sendVideo", mock.send_video)):
            app.router.add_post("/bot" + MOCK_TOKEN + "/" + method, handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = runner.addresses[0][1]
            await exercise(
                MOCK_TOKEN,
                MOCK_USERNAME,
                f"http://127.0.0.1:{port}",
                directory,
                cache,
                Path("/api"),
                MOCK_CHAT,
                args.sizes,
                mock=True,
            )
        finally:
            await runner.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--work", type=Path, required=True, help="Dedicated disk-backed test directory")
    parser.add_argument("--sizes", type=int, nargs="+", choices=tuple(SIZES), default=list(SIZES))
    parser.add_argument("--config", type=Path, help="Dedicated test bot env; omit for synthetic loopback")
    parser.add_argument("--chat-id", type=int)
    parser.add_argument("--api", default="http://127.0.0.1:18081")
    parser.add_argument("--api-files", type=Path)
    parser.add_argument("--server-files", type=Path)
    args = parser.parse_args()
    try:
        if not args.work.is_absolute() or args.work.resolve(strict=True) != args.work:
            raise ValueError("Use a canonical test directory")
        asyncio.run(main(args))
    except Exception as error:
        # Never emit a Bot API exception that might contain credentials or a file path.
        parser.exit(1, f"Large-media rehearsal failed ({type(error).__name__})\n")
