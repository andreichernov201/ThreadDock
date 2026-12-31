"""Synthetic run receipts, file framing and worker spools; no external network."""

import asyncio
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from core.apify_artifact import APIFY_FILE_CHUNK, APIFY_FILE_DONE, CLOCKWORKS_TIKTOK_ACTOR, file_timeout
from core.errors import MediaError
from core.instagram_apify import APIFY_REPLY
from services.apify_artifact import ArtifactRelay, ArtifactTickets, RunReceipt, artifact_body
from services.apify_artifact_client import download_ticket
from services.http import DownloadBudget

RUN = "Run12345678901234"
STORE = "Store123456789012"
DATASET = "Dataset1234567890"
OTHER = "Other123456789012"
POST_ID = "7398101551744552225"
CANONICAL = f"https://www.tiktok.com/@fixture/video/{POST_ID}"
KEY = f"video-fixture-20261231-{POST_ID}.mp4"
TOKEN = "fixture_secret_not_a_real_apify_token"
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"synthetic video fixture"


def run_data(**changes):
    return json.dumps(
        {
            "data": {
                "id": RUN,
                "actId": CLOCKWORKS_TIKTOK_ACTOR,
                "defaultKeyValueStoreId": STORE,
                "defaultDatasetId": DATASET,
                "status": "SUCCEEDED",
                **changes,
            }
        }
    ).encode()


def row(**changes):
    return json.dumps(
        [
            {
                "id": POST_ID,
                "webVideoUrl": CANONICAL,
                "isSlideshow": False,
                "videoMeta": {"downloadAddr": f"https://api.apify.com/v2/key-value-stores/{STORE}/records/{KEY}"},
                **changes,
            }
        ]
    ).encode()


def keys(size=len(VIDEO), **changes):
    return json.dumps(
        {
            "data": {
                "count": 1,
                "isTruncated": False,
                "items": [
                    {"key": KEY, "size": size, "recordPublicUrl": "https://untrusted.invalid/?signature=ignored"},
                ],
                **changes,
            }
        }
    ).encode()


def fresh_run(payload=None):
    now = int(time.time())
    return RunReceipt.started(
        payload or run_data(),
        publication_id=POST_ID,
        cycle=(now - 10, now + 600),
        max_charge_microusd=10_000,
        token=TOKEN,
    )


def selected():
    return fresh_run().completed(run_data()).select(row(), canonical=CANONICAL)


def stream(payload):
    reader = asyncio.StreamReader()
    reader.feed_data(payload)
    reader.feed_eof()
    return reader


class FakeWriter:
    def __init__(self):
        self.data = bytearray()
        self.closed = False
        self.tls_host = None

    def write(self, data):
        self.data.extend(data)

    async def drain(self):
        pass

    async def start_tls(self, _context, *, server_hostname, **_options):
        self.tls_host = server_hostname

    def close(self):
        self.closed = True


def http(body=VIDEO, *, status=200, framing=None):
    framing = f"Content-Length: {len(body)}\r\n" if framing is None else framing
    return f"HTTP/1.1 {status} Fixture\r\nContent-Type: video/mp4\r\n{framing}\r\n".encode() + body


class ReceiptTests(unittest.TestCase):
    def test_pins_fresh_actor_run_dataset_and_store(self):
        receipt = fresh_run(run_data(status="RUNNING"))
        self.assertEqual(receipt.poll_target, f"GET /v2/actor-runs/{RUN}")
        self.assertEqual(receipt.max_charge_microusd, 10_000)
        for variant in (
            run_data(id=OTHER),
            run_data(defaultKeyValueStoreId=OTHER),
            run_data(defaultDatasetId=OTHER),
            run_data(actId=OTHER),
            run_data(status="FAILED"),
            run_data(status="RUNNING"),
        ):
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                receipt.completed(variant)
        with self.assertRaises(ValueError):
            fresh_run(run_data(actId=OTHER))
        completed = receipt.completed(run_data())
        self.assertTrue(completed.dataset_target.startswith(f"GET /v2/datasets/{DATASET}/items?"))
        self.assertIn("limit=2", completed.dataset_target)
        self.assertNotIn("clean=", completed.dataset_target)
        for variant in (
            row(videoMeta={"downloadAddr": f"https://api.apify.com/v2/key-value-stores/{OTHER}/records/{KEY}"}),
            row(webVideoUrl=CANONICAL.replace(POST_ID, "1234567890123456789")),
            row(isSlideshow=True),
            row(authorMeta={"privateAccount": True}),
            row(videoMeta={"downloadAddr": f"https://api.apify.com/v2/key-value-stores/{STORE}/records/{KEY}?token=x"}),
        ):
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                completed.select(variant, canonical=CANONICAL)
        record = completed.select(row(), canonical=CANONICAL)
        self.assertEqual(record.file_target, f"GET /v2/key-value-stores/{STORE}/records/{KEY}")
        self.assertEqual(record.keys_target, f"GET /v2/key-value-stores/{STORE}/keys?prefix={KEY}&limit=2")
        self.assertNotIn(TOKEN, record.file_target)

    def test_record_size_from_exact_key_metadata_not_actor_url(self):
        record = selected()
        self.assertEqual(record.exact_size(keys(), 1000), len(VIDEO))
        for variant in (
            keys(0),
            keys(1001),
            keys(True),
            keys(count=True),
            keys(isTruncated=True),
            keys(items=[{"key": "wrong", "size": len(VIDEO)}]),
            keys(items=[{"key": KEY, "size": 1}, {"key": KEY + "extra", "size": 100}]),
        ):
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                record.exact_size(variant, 1000)
        self.assertGreater(file_timeout(500_000_000), 60)

    def test_one_use_expiry_rotation_and_no_duplicate_run(self):
        tickets = ArtifactTickets()
        record = selected()
        offer = tickets.issue(record, keys(), maximum=1000)
        self.assertEqual(tickets.claim(offer.ticket, TOKEN).record, record)
        with self.assertRaises(ValueError):
            tickets.claim(offer.ticket, TOKEN)
        with self.assertRaises(ValueError):
            tickets.issue(record, keys(), maximum=1000)
        tickets = ArtifactTickets()
        offer = tickets.issue(record, keys(), maximum=1000)
        with self.assertRaises(ValueError):
            tickets.claim(offer.ticket, "different_fixture_secret_token")
        tickets = ArtifactTickets()
        offer = tickets.issue(record, keys(), maximum=1000)
        with patch("services.apify_artifact.monotonic", return_value=record.receipt.expires + 1):
            with self.assertRaises(ValueError):
                tickets.claim(offer.ticket, TOKEN)


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def send(self, upstream_response):
        tickets = ArtifactTickets()
        offer = tickets.issue(selected(), keys(), maximum=1000)
        upstream, output = FakeWriter(), FakeWriter()
        connector = AsyncMock(return_value=(stream(upstream_response), upstream))
        relay = ArtifactRelay(tickets, connector=connector)
        await relay.serve(f"FILE {offer.ticket}", output, token=TOKEN)
        self.assertEqual(relay.active, 0)
        self.assertTrue(upstream.closed and output.closed)
        connector.assert_awaited_once_with("api.apify.com", 443)
        self.assertEqual(upstream.tls_host, "api.apify.com")
        request = bytes(upstream.data)
        self.assertEqual(request.split(b"\r\n")[0], f"GET /v2/key-value-stores/{STORE}/records/{KEY} HTTP/1.1".encode())
        self.assertIn(f"Authorization: Bearer {TOKEN}\r\n".encode(), request)
        self.assertNotIn(TOKEN.encode(), output.data)
        return bytes(output.data)

    async def test_exact_content_length_and_chunked(self):
        output = await self.send(http())
        self.assertEqual(output, APIFY_REPLY.pack(200, 0, len(VIDEO)) + VIDEO + APIFY_FILE_DONE)
        chunked = b"4\r\n" + VIDEO[:4] + b"\r\n" + f"{len(VIDEO) - 4:x}\r\n".encode() + VIDEO[4:] + b"\r\n0\r\n\r\n"
        output = await self.send(http(chunked, framing="Transfer-Encoding: chunked\r\n"))
        self.assertEqual(output, APIFY_REPLY.pack(200, 0, len(VIDEO)) + VIDEO + APIFY_FILE_DONE)

    async def test_rejects_redirects_bad_framing_and_excess(self):
        variants = (
            http(status=302, framing="Location: https://untrusted.invalid/a\r\n"),
            http(framing="Content-Encoding: gzip\r\nContent-Length: 40\r\n"),
            http(framing="Content-Length: 9999\r\n"),
            http(framing=f"Content-Length: {len(VIDEO)}\r\nTransfer-Encoding: chunked\r\n"),
            http(VIDEO[:-2], framing=f"Content-Length: {len(VIDEO)}\r\n"),
            http(VIDEO + b"x", framing=f"Content-Length: {len(VIDEO)}\r\n"),
            http(b"x" * len(VIDEO)),
            http(b"0\r\n\r\n", framing="Transfer-Encoding: chunked\r\n"),
        )
        for variant in variants:
            with self.subTest(variant=variant):
                output = await self.send(variant)
                self.assertFalse(output.endswith(APIFY_FILE_DONE))

    async def test_large_body_blocks_do_not_scale_with_file(self):
        size = 2 * APIFY_FILE_CHUNK + 25
        total = count = 0
        async for block in artifact_body(
            stream(b"x" * size), {"content-type": "video/mp4", "content-length": str(size)}, size
        ):
            total += len(block)
            count += 1
            self.assertLessEqual(len(block), APIFY_FILE_CHUNK)
        self.assertEqual(total, size)
        self.assertEqual(count, 3)

    async def test_unknown_ticket_no_network(self):
        connector = AsyncMock()
        relay = ArtifactRelay(ArtifactTickets(), connector=connector)
        output = FakeWriter()
        await relay.serve("FILE " + "a" * 48, output, token=TOKEN)
        connector.assert_not_awaited()
        self.assertEqual(output.data, APIFY_REPLY.pack(404, 0, 0))
        output = FakeWriter()
        await relay.serve("FILE https://api.apify.com/v2/users/me", output, token=TOKEN)
        connector.assert_not_awaited()
        self.assertEqual(output.data, b"")


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, payload, *, expected_ok, expected_sha256=None):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)
            destination = path / "video.mp4"
            destination.write_bytes(b"previous")
            socket = path / "apify.sock"
            ticket = "a" * 48
            output = FakeWriter()
            connector = AsyncMock(return_value=(stream(payload), output))
            budget = DownloadBudget(1000)
            with patch("services.apify_artifact_client.asyncio.open_unix_connection", connector, create=True):
                if expected_ok:
                    await download_ticket(
                        ticket,
                        len(VIDEO),
                        destination=destination,
                        budget=budget,
                        limit=1000,
                        socket=socket,
                        expected_sha256=expected_sha256,
                    )
                    self.assertEqual(destination.read_bytes(), VIDEO)
                    self.assertEqual(budget.remaining, 1000 - len(VIDEO))
                else:
                    with self.assertRaises(MediaError):
                        await download_ticket(
                            ticket,
                            len(VIDEO),
                            destination=destination,
                            budget=budget,
                            limit=1000,
                            socket=socket,
                            expected_sha256=expected_sha256,
                        )
                    self.assertEqual(destination.read_bytes(), b"previous")
                    self.assertEqual(budget.remaining, 1000)
                self.assertEqual(output.data, f"FILE {ticket}\n".encode())
                self.assertEqual(list(path.glob(".apify-*")), [])
                connector.assert_awaited_once_with(str(socket))

    async def test_atomic_verified_spool(self):
        await self.exercise(APIFY_REPLY.pack(200, 0, len(VIDEO)) + VIDEO + APIFY_FILE_DONE, expected_ok=True)

    async def test_expected_vk_digest_is_checked_before_publication(self):
        payload = APIFY_REPLY.pack(200, 0, len(VIDEO)) + VIDEO + APIFY_FILE_DONE
        await self.exercise(payload, expected_ok=True, expected_sha256=hashlib.sha256(VIDEO).hexdigest())
        await self.exercise(payload, expected_ok=False, expected_sha256="0" * 64)

    async def test_missing_trailer_or_wrong_bytes_never_publish(self):
        head = APIFY_REPLY.pack(200, 0, len(VIDEO))
        for data in (VIDEO[:-1], VIDEO, VIDEO + APIFY_FILE_DONE + b"x", b"x" * len(VIDEO) + APIFY_FILE_DONE):
            await self.exercise(head + data, expected_ok=False)
