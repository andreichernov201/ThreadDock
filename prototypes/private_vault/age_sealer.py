"""Encryption-only adapter for an official age CLI in the offline experiment."""

import asyncio
import hashlib
import math
import os
import re
import subprocess
from collections.abc import AsyncIterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from archive.private_vault import MAX_ENVELOPE_BYTES, MAX_RECORD_BYTES
from archive.private_vault_media import CHUNK_BYTES, CiphertextFile
from services.processes import reap_process

AGE_MAGIC = b"age-encryption.org/v1\n"
PQ_RECIPIENT = re.compile(r"age1pq1[023456789acdefghjklmnpqrstuvwxyz]{1952}")


class SealFailed(RuntimeError):
    pass


async def _feed(stdin: asyncio.StreamWriter, chunks: AsyncIterable[bytes]) -> None:
    try:
        async for part in chunks:
            stdin.write(part)
            await stdin.drain()
    finally:
        stdin.close()


async def _collect(reader: asyncio.StreamReader, output: BinaryIO, limit: int) -> CiphertextFile:
    digest = hashlib.sha256()
    size = 0
    prefix = b""
    while part := await reader.read(CHUNK_BYTES):
        size += len(part)
        if size > limit:
            raise SealFailed("Private attachment exceeds ciphertext allowance")
        if len(prefix) < len(AGE_MAGIC):
            prefix += part[: len(AGE_MAGIC) - len(prefix)]
            if not AGE_MAGIC.startswith(prefix):
                raise SealFailed("Invalid private attachment envelope")
        if output.write(part) != len(part):
            raise SealFailed("Incomplete private attachment ciphertext write")
        digest.update(part)
    if prefix != AGE_MAGIC or size <= len(AGE_MAGIC):
        raise SealFailed("Invalid private attachment envelope")
    return CiphertextFile(size, digest.hexdigest())


@dataclass(frozen=True, slots=True)
class AgeSealer:
    executable: Path

    def _command(self, public_key: str) -> list[str]:
        # A single native recipient only: no shell, path, plugin or fallback recipient.
        if not self.executable.is_absolute() or not PQ_RECIPIENT.fullmatch(public_key):
            raise SealFailed("Invalid private vault encryption configuration")
        return [str(self.executable), "--encrypt", "--recipient", public_key]

    def seal(self, public_key: str, plaintext: bytes, *, info: bytes = b"") -> bytes:
        # The age reader checks the context inside the authenticated plaintext.
        if not isinstance(plaintext, bytes) or len(plaintext) > MAX_RECORD_BYTES:
            raise SealFailed("Invalid private vault encryption input")
        try:
            result = subprocess.run(
                self._command(public_key),
                input=plaintext,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                env={},
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise SealFailed("Private record encryption unavailable") from None
        if (
            result.returncode
            or not result.stdout.startswith(AGE_MAGIC)
            or not len(AGE_MAGIC) < len(result.stdout) <= MAX_ENVELOPE_BYTES
        ):
            raise SealFailed("Private record encryption failed")
        return result.stdout

    async def seal_stream(
        self,
        public_key: str,
        chunks: AsyncIterable[bytes],
        output: BinaryIO,
        *,
        output_limit: int,
        timeout: float,
    ) -> CiphertextFile:
        if not math.isfinite(timeout) or timeout <= 0 or output_limit <= len(AGE_MAGIC):
            raise SealFailed("Invalid private attachment budget")
        flags = (
            {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *self._command(public_key),
                env={},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=CHUNK_BYTES,
                **flags,
            )
        )
        tasks: list[asyncio.Task] = []
        try:
            async with asyncio.timeout(timeout):
                process = await asyncio.shield(launch)
                if process.stdin is None or process.stdout is None:
                    raise SealFailed("Private attachment encryption pipes are missing")
                feed = asyncio.create_task(_feed(process.stdin, chunks))
                collect = asyncio.create_task(_collect(process.stdout, output, output_limit))
                tasks.extend((feed, collect))
                _, receipt = await asyncio.gather(feed, collect)
                if await process.wait():
                    raise SealFailed("Private attachment encryption failed")
                return receipt
        except (OSError, TimeoutError):
            raise SealFailed("Private attachment encryption unavailable") from None
        finally:
            await reap_process(launch, tasks)
