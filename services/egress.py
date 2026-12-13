"""Bounded CONNECT transport for networkless media containers."""

import asyncio
import re
from pathlib import Path

from services.network import SafeProxy

SOCKET = Path("/run/egress/connect.sock")


class Gateway:
    def __init__(self):
        self.active = 0

    async def handle(self, reader, writer):
        if self.active >= 24:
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
                remote, upstream = await SafeProxy.connect_public(line[:-1].decode("ascii"), 443)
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


async def main():
    if SOCKET.is_socket():
        SOCKET.unlink()
    server = await asyncio.start_unix_server(Gateway().handle, path=str(SOCKET), limit=512, backlog=24)
    SOCKET.chmod(0o660)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
