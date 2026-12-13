"""One authenticated attachment response, independent of the store's physical format."""

import asyncio
from collections.abc import Callable, Iterator

from aiohttp import web

from archive.blobs import BLOCK_BYTES, BlobRef, StreamingBlobStore


def _selection(request: web.Request, response: web.StreamResponse, ref: BlobRef, created: int) -> tuple[int, int]:
    # The representation is the immutable logical attachment, not its backing file.
    tag = f"{ref.identifier}-{ref.revision:x}-{ref.size:x}"
    response.etag = tag
    response.last_modified = created
    response.headers["Accept-Ranges"] = "bytes"
    if request.if_match is not None:
        if not any(not item.is_weak and item.value in {"*", tag} for item in request.if_match):
            response.set_status(412)
    elif request.if_unmodified_since and created > request.if_unmodified_since.timestamp():
        response.set_status(412)
    if response.status == 412:
        return 0, 0
    if request.if_none_match is not None:
        if any(item.value in {"*", tag} for item in request.if_none_match):
            response.set_status(304)
    elif request.if_modified_since and created <= request.if_modified_since.timestamp():
        response.set_status(304)
    if response.status == 304:
        return 0, 0

    if_range = request.headers.get("If-Range")
    if "Range" not in request.headers or (
        if_range is not None
        and if_range != response.headers["ETag"]
        and (not request.if_range or created > request.if_range.timestamp())
    ):
        return 0, ref.size
    try:
        interval = request.http_range
        start, stop, _ = interval.indices(ref.size)
        if start >= stop or (interval.start == 0 and request.headers["Range"].lower().startswith("bytes=-")):
            raise ValueError
    except ValueError:
        response.set_status(416)
        response.headers["Content-Range"] = f"bytes */{ref.size}"
        return 0, 0
    response.set_status(206)
    response.headers["Content-Range"] = f"bytes {start}-{stop - 1}/{ref.size}"
    return start, stop


async def _next(chunks: Iterator[bytes]) -> bytes | None:
    # Do not close a generator while its blocking read is still running in a thread.
    task = asyncio.create_task(asyncio.to_thread(next, chunks, None))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def stream_attachment(
    request: web.Request,
    response: web.StreamResponse,
    store: StreamingBlobStore,
    ref: BlobRef,
    created: int,
    recheck: Callable[[], None],
) -> web.StreamResponse:
    start, stop = _selection(request, response, ref, created)
    response.content_length = stop - start
    # Even HEAD and empty responses verify that the expected object is present.
    if request.method == "HEAD":
        stop = start
    chunks = None
    try:
        chunks = store.read_range(ref, start=start, stop=stop)
        while True:
            block = await _next(chunks)
            recheck()
            if block is None:
                if start != stop:
                    raise ValueError("Incomplete attachment")
            elif not isinstance(block, bytes) or not 0 < len(block) <= min(BLOCK_BYTES, stop - start):
                raise ValueError("Invalid attachment block")
            if not response.prepared:
                await response.prepare(request)
            if block is None:
                break
            await response.write(block)
            start += len(block)
            if start == stop:
                break
        await response.write_eof()
    except Exception as error:
        if not response.prepared:
            if isinstance(error, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
                raise LookupError from None
            raise
        # The headers are committed. Never append an error body or fall back to another source.
        response.force_close()
        if request.transport is not None:
            request.transport.abort()
    finally:
        if close := getattr(chunks, "close", None):
            close()
    return response
