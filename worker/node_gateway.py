"""One restricted egress socket, outside the per-job network namespace."""

import asyncio
import sys
from contextlib import AsyncExitStack
from pathlib import Path

from services.egress import Gateway, serve_unix


async def serve(path: Path):
    async with AsyncExitStack() as stack:
        await serve_unix(stack, path, Gateway(restricted=True), 512)
        await asyncio.Future()


def main():
    asyncio.run(serve(Path(sys.argv[2])))
