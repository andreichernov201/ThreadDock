"""Loopback HTTP requests against synthetic, owner-scoped archive attachments."""

import asyncio
import unittest
from threading import Event
from unittest.mock import AsyncMock, Mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from archive.attachment_http import stream_attachment
from archive.blobs import BLOCK_BYTES, BlobRef, StreamingBlobStore
from archive.web import create_web_app
from tests.test_archive import ArchiveFixture


class AttachmentHttpTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        token, _ = self.repo.create_session(10, 3600)
        self.headers = {"Authorization": "Bearer " + token}
        self.client = TestClient(TestServer(create_web_app(self.service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def publish(self, data, mime="image/jpeg"):
        message = self.ingest(media=[self.photo(size=len(data), mime_type=mime)], archived=True)
        identifier = self.repo.message(10, message)["media"][0]["id"]
        ref = BlobRef(10, identifier, len(data))
        self.service.blob_store.write_stream(ref, [data])
        self.service._store_archive_file(self.repo.media(10, identifier), self.service.root / ref.relative)
        return ref, f"/api/media/{identifier}/file"

    async def test_full_head_and_ranges(self):
        data = b"A" * BLOCK_BYTES + b"tail"
        ref, path = self.publish(data)
        for method in ("GET", "HEAD"):
            async with self.client.request(method, path, headers=self.headers) as result:
                self.assertEqual(result.status, 200)
                self.assertEqual(result.content_length, ref.size)
                self.assertEqual(result.content_type, "image/jpeg")
                self.assertNotIn("Content-Disposition", result.headers)
                self.assertEqual(result.headers["Cache-Control"], "no-store")
                self.assertEqual(result.headers["X-Content-Type-Options"], "nosniff")
                self.assertTrue(result.headers["X-Operation-Id"])
                self.assertEqual(result.headers["Accept-Ranges"], "bytes")
                self.assertEqual(await result.read(), data if method == "GET" else b"")
            for interval, start, stop in (
                ("65535-65536", 65535, 65537),
                ("-3", ref.size - 3, ref.size),
                ("65536-", 65536, ref.size),
                ("65536-99999", 65536, ref.size),
                ("-99999", 0, ref.size),
            ):
                headers = {**self.headers, "Range": f"bytes={interval}"}
                async with self.client.request(method, path, headers=headers) as result:
                    self.assertEqual(result.status, 206)
                    self.assertEqual(result.content_length, stop - start)
                    self.assertEqual(result.headers["Content-Range"], f"bytes {start}-{stop - 1}/{ref.size}")
                    self.assertEqual(await result.read(), data[start:stop] if method == "GET" else b"")
        for interval in ("65540-", "9-1", "-0", "0-2,4-6"):
            async with self.client.get(path, headers={**self.headers, "Range": f"bytes={interval}"}) as result:
                self.assertEqual(result.status, 416)
                self.assertEqual(result.headers["Content-Range"], f"bytes */{ref.size}")
                self.assertEqual(await result.read(), b"")

    async def test_empty_file_and_download_headers(self):
        _, path = self.publish(b"", "application/pdf")
        async with self.client.get(path, headers=self.headers) as result:
            self.assertEqual(result.status, 200)
            self.assertEqual(result.content_length, 0)
            self.assertEqual(result.content_type, "application/octet-stream")
            self.assertEqual(result.headers["Content-Disposition"], "attachment")
            self.assertEqual(await result.read(), b"")
        async with self.client.get(path, headers={**self.headers, "Range": "bytes=0-"}) as result:
            self.assertEqual(result.status, 416)
            self.assertEqual(result.headers["Content-Range"], "bytes */0")

    async def test_validator_and_if_range(self):
        _, path = self.publish(b"sample")
        async with self.client.head(path, headers=self.headers) as result:
            tag, modified = result.headers["ETag"], result.headers["Last-Modified"]
        for condition, status, expected in (
            ({"If-None-Match": tag}, 304, b""),
            ({"If-Modified-Since": modified}, 304, b""),
            ({"If-Match": '"previous"'}, 412, b""),
            ({"If-Range": modified}, 206, b"am"),
            ({"If-Range": tag}, 206, b"am"),
            ({"If-Range": '"previous"'}, 200, b"sample"),
        ):
            headers = {**self.headers, "Range": "bytes=1-2", **condition}
            async with self.client.get(path, headers=headers) as result:
                self.assertEqual(result.status, status)
                self.assertEqual(await result.read(), expected)

    async def test_legacy_local_filename_and_missing_reader_do_not_mix(self):
        ref, path = self.publish(b"sample")
        missing = Mock(spec=StreamingBlobStore)
        missing.read_range.side_effect = FileNotFoundError
        async with TestClient(TestServer(create_web_app(self.service, attachment_reader=missing))) as other:
            async with other.get(path, headers=self.headers) as result:
                self.assertEqual(result.status, 404)
            target = (self.service.root / ref.relative).with_name("legacy.jpg")
            (self.service.root / ref.relative).rename(target)
            with self.repo.db:
                self.repo.db.execute(
                    "UPDATE archive_media SET local_path=? WHERE id=?", ("blobs/10/legacy.jpg", ref.identifier)
                )
            async with self.client.get(path, headers=self.headers) as result:
                self.assertEqual(await result.read(), b"sample")
            async with other.get(path, headers=self.headers) as result:
                self.assertEqual(result.status, 404)
            missing.read_range.assert_called_once_with(ref, start=0, stop=ref.size)

    async def test_disconnect_stops_reader(self):
        events = []

        def read():
            try:
                yield b"one"
                events.append("advanced")
            finally:
                events.append("closed")

        reader = Mock(spec=StreamingBlobStore)
        reader.read_range.return_value = read()
        request = make_mocked_request("GET", "/")
        response = web.StreamResponse()
        response.write = AsyncMock(side_effect=ConnectionResetError)
        await stream_attachment(request, response, reader, BlobRef(10, "a" * 32, 6), 1, lambda: None)
        self.assertEqual(events, ["closed"])
        self.assertFalse(response.keep_alive)

    async def test_cancel_during_read_closes_after_worker_finishes(self):
        started = asyncio.Event()
        resume, closed = Event(), Event()
        loop = asyncio.get_running_loop()

        def read():
            try:
                loop.call_soon_threadsafe(started.set)
                resume.wait(5)
                yield b"one"
            finally:
                closed.set()

        reader = Mock(spec=StreamingBlobStore)
        reader.read_range.return_value = read()
        request = make_mocked_request("GET", "/")
        response = web.StreamResponse()
        task = asyncio.create_task(
            stream_attachment(request, response, reader, BlobRef(10, "a" * 32, 3), 1, lambda: None)
        )
        try:
            await asyncio.wait_for(started.wait(), 5)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertFalse(closed.is_set())
        finally:
            resume.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())
        self.assertFalse(response.prepared)
