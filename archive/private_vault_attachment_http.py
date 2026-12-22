"""Explicit ciphertext transfer. The browser, not the bot, opens the age stream."""

import asyncio
import hashlib
import hmac
from collections.abc import AsyncIterator, Callable
from dataclasses import fields

from aiohttp import web

from archive.auth import AuthenticationError
from archive.private_vault import AGE_MAGIC, RecordRef
from archive.private_vault_attachment_read import (
    ATTACHMENT_STREAM_FORMAT,
    ATTACHMENT_STREAM_PATH,
    AttachmentReadPermit,
    AttachmentSelection,
    CiphertextFileCursor,
    VaultAttachmentCiphertext,
)
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_http_access import PrivateVaultHTTPAccess, vault_operation
from archive.private_vault_media import CHUNK_BYTES
from archive.protected import finish_io
from archive.sessions import ArchiveLocked

_REF_FIELDS = frozenset(field.name for field in fields(RecordRef))
_PARTIAL_HEADERS = {"Range", "If-Range", "If-Match", "If-None-Match", "If-Modified-Since", "If-Unmodified-Since"}
_TRANSFER_SECONDS = 30


def _reference(value: object) -> RecordRef:
    if not isinstance(value, dict) or set(value) != _REF_FIELDS:
        raise ValueError("Invalid sealed object reference")
    return RecordRef(**value)


async def _verified_blocks(
    cursor: CiphertextFileCursor, size: int, sha256: str, recheck: Callable[[], None]
) -> AsyncIterator[bytes]:
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        count = min(CHUNK_BYTES, remaining)
        block = await finish_io(cursor.read, count)
        recheck()
        if type(block) is not bytes or len(block) != count or (remaining == size and not block.startswith(AGE_MAGIC)):
            raise ValueError("Invalid private attachment ciphertext")
        digest.update(block)
        remaining -= count
        if not remaining and not hmac.compare_digest(digest.hexdigest(), sha256):
            raise ValueError("Private attachment ciphertext digest changed")
        yield block


def _abort(request: web.Request, response: web.StreamResponse) -> None:
    response.force_close()
    if request.transport is not None:
        request.transport.abort()


def private_vault_attachment_routes(
    access: PrivateVaultHTTPAccess, reader: VaultAttachmentCiphertext
) -> list[web.RouteDef]:
    admission = asyncio.BoundedSemaphore(1)

    async def download(request: web.Request) -> web.StreamResponse:
        actor, now, body = await access.authorize(
            request, protocol=ATTACHMENT_STREAM_FORMAT, fields={"parent_ref", "attachment_ref"}
        )
        try:
            if any(name in request.headers for name in _PARTIAL_HEADERS):
                raise ValueError("Private transfers are complete objects only")
            selection = AttachmentSelection(_reference(body["parent_ref"]), _reference(body["attachment_ref"]))
        except (ValueError, TypeError):
            raise web.HTTPBadRequest() from None
        if admission.locked():
            raise web.HTTPTooManyRequests(headers={"Retry-After": "2"})

        response = web.StreamResponse(
            headers={
                "Content-Type": "application/octet-stream",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            }
        )
        with vault_operation():
            try:
                async with admission, asyncio.timeout(_TRANSFER_SECONDS):
                    with reader.prepare(actor.owner_id, selection, now=now) as transfer:
                        permit = transfer.permit
                        if (
                            type(permit) is not AttachmentReadPermit
                            or permit.scope.owner_id != actor.owner_id
                            or permit.selection != selection
                        ):
                            raise VaultAccessDenied("Private attachment permit is outside the request scope")
                        response.content_length = permit.receipt.size

                        def recheck() -> None:
                            if request.transport is None or request.transport.is_closing():
                                raise ConnectionResetError()
                            transfer.recheck(now=access.recheck(request, actor))

                        with transfer.open() as source:
                            # Verify the full immutable file before committing response headers.
                            async for _ in _verified_blocks(
                                source, permit.receipt.size, permit.receipt.sha256, recheck
                            ):
                                pass
                            await finish_io(source.rewind)
                            recheck()
                            await response.prepare(request)
                            async for block in _verified_blocks(
                                source, permit.receipt.size, permit.receipt.sha256, recheck
                            ):
                                await response.write(block)
                            await response.write_eof()
            except asyncio.CancelledError:
                if response.prepared:
                    _abort(request, response)
                raise
            except Exception as error:
                if response.prepared:
                    _abort(request, response)
                elif isinstance(error, (ArchiveLocked, AuthenticationError, web.HTTPException)):
                    raise
                else:
                    raise VaultAccessDenied("Private attachment is not available") from None
        return response

    return [web.post(ATTACHMENT_STREAM_PATH, download)]
