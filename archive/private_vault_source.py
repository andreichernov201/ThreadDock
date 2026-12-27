"""Bounded hosted Telegram file source for already authorized ordinary Vault media."""

import re
from collections.abc import AsyncGenerator

import aiohttp
from aiogram.client.telegram import PRODUCTION

from archive.intake import VaultCaptureDenied
from archive.private_vault_media import CHUNK_BYTES

_FILE_PATH = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+")
_FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,512}")


class TelegramVaultSource:
    def __init__(self, bot):
        api = bot.session.api
        if api.is_local or (api.base, api.file) != (PRODUCTION.base, PRODUCTION.file):
            raise ValueError("Private Vault file source needs hosted Telegram API")
        self._bot = bot

    async def stream(self, file_id: str, *, size: int) -> AsyncGenerator[bytes, None]:
        if not _FILE_ID.fullmatch(file_id) or type(size) is not int or size <= 0:
            raise VaultCaptureDenied("Invalid private file selection")
        try:
            selected = await self._bot.get_file(file_id)
            path = selected.file_path
            if (
                selected.file_size != size
                or not isinstance(path, str)
                or not _FILE_PATH.fullmatch(path)
                or path.split("/")[-1] in {".", ".."}
            ):
                raise VaultCaptureDenied("Private file reference unavailable")
            url = PRODUCTION.file_url(self._bot.token, path)
            remaining = size
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=25), trust_env=False, auto_decompress=False
            ) as session:
                async with session.get(url, allow_redirects=False) as reply:
                    if (
                        reply.status != 200
                        or reply.headers.get("Content-Encoding", "identity") != "identity"
                        or reply.content_length != size
                    ):
                        raise VaultCaptureDenied("Private file size unavailable")
                    async for block in reply.content.iter_chunked(CHUNK_BYTES):
                        remaining -= len(block)
                        if remaining < 0:
                            raise VaultCaptureDenied("Private file size changed")
                        yield bytes(block)
            if remaining:
                raise VaultCaptureDenied("Private file incomplete")
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
            raise VaultCaptureDenied("Private file unavailable") from None
