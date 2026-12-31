"""Worker-side bounded, atomic receipt of an Egress video ticket."""

import asyncio
import hashlib
import re
import tempfile
from pathlib import Path

from core import texts as T
from core.apify_artifact import APIFY_FILE_CHUNK, APIFY_FILE_DONE, APIFY_TICKET, file_timeout
from core.errors import MediaError
from core.instagram_apify import APIFY_REPLY, APIFY_SOCKET
from services.http import DownloadBudget


async def download_ticket(
    ticket: str,
    size: int,
    *,
    destination: Path,
    budget: DownloadBudget,
    limit: int,
    socket: Path = APIFY_SOCKET,
    expected_sha256: str | None = None,
) -> None:
    writer = temporary = None
    reserved = 0
    committed = False
    try:
        deadline = file_timeout(size)
        if (
            not APIFY_TICKET.fullmatch(ticket)
            or size > min(limit, budget.remaining)
            or (expected_sha256 is not None and not re.fullmatch(r"[a-f0-9]{64}", expected_sha256))
        ):
            raise ValueError
        digest = hashlib.sha256() if expected_sha256 else None
        async with asyncio.timeout(deadline):
            async with asyncio.timeout(30):
                reader, writer = await asyncio.open_unix_connection(str(socket))
                writer.write(f"FILE {ticket}\n".encode("ascii"))
                await writer.drain()
                status, delay, length = APIFY_REPLY.unpack(await reader.readexactly(APIFY_REPLY.size))
            if status == 429:
                raise MediaError(
                    T.text("DOWNLOAD_UNAVAILABLE"), code="apify_rate_limited", retryable=True, retry_after=delay
                )
            if status != 200 or size != length:
                raise ValueError
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".apify-", delete=False) as output:
                temporary = Path(output.name)
                remaining = size
                while remaining:
                    async with asyncio.timeout(12):
                        block = await reader.readexactly(min(APIFY_FILE_CHUNK, remaining))
                    if remaining == size and block[4:8] != b"ftyp":
                        raise ValueError
                    budget.reserve(len(block))
                    reserved += len(block)
                    output.write(block)
                    if digest is not None:
                        digest.update(block)
                    remaining -= len(block)
                async with asyncio.timeout(12):
                    if await reader.readexactly(len(APIFY_FILE_DONE)) != APIFY_FILE_DONE or await reader.read(1):
                        raise ValueError
            if digest is not None and digest.hexdigest() != expected_sha256:
                raise ValueError
            temporary.replace(destination)
            committed = True
    except (OSError, ValueError, TypeError, TimeoutError, asyncio.IncompleteReadError):
        raise MediaError(T.text("DOWNLOAD_UNAVAILABLE"), code="apify_invalid_response") from None
    finally:
        if writer is not None:
            writer.close()
        if not committed:
            budget.remaining += reserved
        if temporary is not None:
            temporary.unlink(missing_ok=True)
