"""Explicit ciphertext transfer. The browser, not the bot, opens the age stream."""

import asyncio
import base64
import hashlib
import hmac
from collections.abc import AsyncIterator, Callable
from dataclasses import fields

from aiohttp import web

from archive import private_thumbnail
from archive.auth import AuthenticationError
from archive.private_vault import AGE_MAGIC, HPKE_MAGIC, HPKE_OVERHEAD, RecordRef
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
from archive.transfer_budget import transfer_seconds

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
                async with admission, asyncio.timeout(_TRANSFER_SECONDS) as deadline:
                    with reader.prepare(actor.owner_id, selection, now=now) as transfer:
                        permit = transfer.permit
                        if (
                            type(permit) is not AttachmentReadPermit
                            or permit.scope.owner_id != actor.owner_id
                            or permit.selection != selection
                        ):
                            raise VaultAccessDenied("Private attachment permit is outside the request scope")
                        # The full integrity read and the actual transfer share a size-based budget.
                        # A progressing multi-MiB original must not be cut off after a fixed 30s.
                        deadline.reschedule(asyncio.get_running_loop().time() + transfer_seconds(permit.receipt.size))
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
                                async with asyncio.timeout(_TRANSFER_SECONDS):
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

    async def thumbnail(request):
        actor, now, body = await access.authorize(
            request, protocol=private_thumbnail.FORMAT, fields={"parent_ref", "attachment_ref"}
        )
        try:
            selection = AttachmentSelection(_reference(body["parent_ref"]), _reference(body["attachment_ref"]))
        except (ValueError, TypeError):
            raise web.HTTPBadRequest() from None
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        with vault_operation():
            with reader.prepare(actor.owner_id, selection, now=now) as transfer:
                permit = transfer.permit
                if (
                    type(permit) is not AttachmentReadPermit
                    or permit.scope.owner_id != actor.owner_id
                    or permit.selection != selection
                ):
                    raise VaultAccessDenied("Private attachment permit is outside the request scope")
                value = transfer.thumbnail(now=access.recheck(request, actor))
                if value is None:
                    return web.Response(status=204, headers=headers)
                if not (HPKE_OVERHEAD < len(value) <= private_thumbnail.MAX_SEALED and value.startswith(HPKE_MAGIC)):
                    raise VaultAccessDenied("Invalid private thumbnail")
                return web.Response(body=value, content_type="application/octet-stream", headers=headers)

    async def prepare_thumbnail(request):
        actor, now, body = await access.authorize(
            request, protocol=private_thumbnail.FORMAT, fields={"parent_ref", "attachment_ref", "ciphertext"}
        )
        try:
            selection = AttachmentSelection(_reference(body["parent_ref"]), _reference(body["attachment_ref"]))
            raw = body["ciphertext"]
            if not isinstance(raw, str) or len(raw) > 4 * ((private_thumbnail.MAX_SEALED + 2) // 3):
                raise ValueError
            sealed = base64.b64decode(raw, validate=True)
            if not HPKE_OVERHEAD < len(sealed) <= private_thumbnail.MAX_SEALED or not sealed.startswith(HPKE_MAGIC):
                raise ValueError
        except (ValueError, TypeError):
            raise web.HTTPBadRequest() from None
        with vault_operation(), reader.prepare(actor.owner_id, selection, now=now) as transfer:
            permit = transfer.permit
            if (
                type(permit) is not AttachmentReadPermit
                or permit.scope.owner_id != actor.owner_id
                or permit.selection != selection
            ):
                raise VaultAccessDenied("Private thumbnail permit is outside the request scope")
            transfer.publish_thumbnail(sealed, now=access.recheck(request, actor))
        return web.Response(status=204, headers={"Cache-Control": "no-store"})

    routes = [web.post(ATTACHMENT_STREAM_PATH, download), web.post(private_thumbnail.PATH, thumbnail)]
    if access.account_mode:
        routes.append(web.post(private_thumbnail.PREPARE_PATH, prepare_thumbnail))
    return routes
