"""Private, bounded working space for path-only consumers of encrypted attachments."""

import asyncio
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import aclosing, asynccontextmanager, contextmanager
from pathlib import Path

from aiogram.types import FSInputFile, InputFile

from archive.blobs import BLOCK_BYTES, BlobRef, StreamingBlobStore

SCRATCH_BYTES = 64 * 1024**2
EXPORT_BYTES = 40 * 1024**2


async def finish_io[T](fn: Callable[..., T], *args, on_cancel: Callable[[], None] | None = None, **kwargs) -> T:
    """Never close a descriptor or workspace until the blocking job has finished."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if cancelled is None and on_cancel is not None:
                on_cancel()
            cancelled = error
        except Exception:
            break
    if cancelled is not None:
        if not task.cancelled():
            task.exception()
        raise cancelled
    return task.result()


def bound_ref(media: dict) -> BlobRef:
    ref = BlobRef(media["owner_id"], media["id"], media["size"])
    if media["local_path"] != ref.relative:
        raise LookupError("Missing canonical attachment")
    return ref


class Scratch:
    """One budget per archive service, shared by requests, prefetch and exports."""

    def __init__(self, root: Path):
        from archive.encrypted_blobs import verify_tmpfs

        verify_tmpfs(root)
        self.root = root
        self.reserved = 0

    @contextmanager
    def reserve(self, size: int) -> Iterator[None]:
        if not 0 <= size <= SCRATCH_BYTES - self.reserved or size > shutil.disk_usage(self.root).free:
            raise OSError("Archive scratch capacity unavailable")
        self.reserved += size
        try:
            yield
        finally:
            self.reserved -= size

    @contextmanager
    def directory(self, size: int) -> Iterator[Path]:
        with self.reserve(size), tempfile.TemporaryDirectory(dir=self.root, prefix="td-private-") as directory:
            yield Path(directory)

    @asynccontextmanager
    async def preview(
        self, reader: StreamingBlobStore, ref: BlobRef, authorize: Callable[[], None]
    ) -> AsyncIterator[Path]:
        with self.directory(ref.size) as folder:
            target = folder / "video"

            def decrypt():
                with target.open("xb") as file:
                    for part in reader.read_range(ref):
                        if not part or len(part) > min(BLOCK_BYTES, ref.size - file.tell()):
                            raise ValueError("Invalid archive block")
                        file.write(part)
                    if file.tell() != ref.size:
                        raise ValueError("Incomplete attachment")

            await finish_io(decrypt)
            authorize()
            yield target


class AttachmentInput(InputFile):
    """Supply Telegram only the authorized plaintext stream, never the physical file."""

    def __init__(self, name: str, reader: StreamingBlobStore, ref: BlobRef, authorize: Callable[[], None]):
        super().__init__(filename=name, chunk_size=BLOCK_BYTES)
        self.reader, self.ref, self.authorize = reader, ref, authorize

    async def read(self, bot):
        stream = self.reader.read_range(self.ref)
        try:
            while (chunk := await finish_io(next, stream, None)) is not None:
                self.authorize()
                yield chunk
        finally:
            if close := getattr(stream, "close", None):
                close()


class ExportInputFile(FSInputFile):
    """Stop revealing the private bundle if its owner grant is revoked mid-upload."""

    def __init__(self, path: Path, authorize: Callable[[], None]):
        super().__init__(path)
        self.authorize = authorize

    async def read(self, bot):
        self.authorize()
        async with aclosing(super().read(bot)) as chunks:
            async for chunk in chunks:
                self.authorize()
                yield chunk
