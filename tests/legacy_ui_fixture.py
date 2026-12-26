"""Serve the inactive archive app for browser tests without Telegram or live data."""

import asyncio
import json
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from aiohttp.test_utils import TestServer

from archive.config import ArchiveSettings
from archive.service import ArchiveService
from archive.web import create_web_app
from config import Settings
from storage.database import Database


async def serve(root: Path):
    with closing(Database(root / "archive.sqlite3", root)) as database:
        settings = Settings(token="synthetic-ui-fixture", data_dir=root)
        archive = ArchiveService(settings, database, None, config=ArchiveSettings())
        async with TestServer(create_web_app(archive), host="127.0.0.1") as server:
            print(json.dumps({"origin": str(server.make_url("/").origin())}), flush=True)
            if await asyncio.to_thread(sys.stdin.buffer.read, 1):
                raise ValueError("The legacy browser fixture accepts no commands")


if __name__ == "__main__":
    if json.loads(sys.stdin.buffer.readline(64)) != {}:
        raise ValueError("Invalid legacy browser fixture setup")
    with tempfile.TemporaryDirectory(prefix="threaddock-legacy-ui-") as temporary:
        asyncio.run(serve(Path(temporary).resolve()))
