import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from archive.request_limits import RequestLimits
from archive.web import create_web_app
from tests.test_archive import ArchiveFixture


class RequestLimitTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def test_refill_and_memory_bound(self):
        limits = RequestLimits(capacity=2, per_minute=30, max_keys=2)
        with patch("archive.request_limits.time") as clock:
            clock.monotonic.return_value = 10
            self.assertEqual([limits.retry_after(10) for _ in range(3)], [0, 0, 2])
            self.assertEqual(limits.retry_after(20), 0)
            self.assertGreater(limits.retry_after(30), 0)
            clock.monotonic.return_value = 12
            self.assertEqual(limits.retry_after(10), 0)
            clock.monotonic.return_value = 17
            self.assertEqual(limits.retry_after(30), 0)
            self.assertEqual(len(limits.buckets), 2)

    async def test_body_limit_for_fixed_and_chunked_requests(self):
        async def chunks():
            yield b" " * 33000
            yield b" " * 33000

        async with TestClient(TestServer(create_web_app(self.service))) as client:
            for data in (b" " * 66000, chunks()):
                response = await client.post("/api/auth", data=data, headers={"Content-Type": "application/json"})
                self.assertEqual(response.status, 413)
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_shared_owner_limit_does_not_prevent_logout_or_block_other_owner(self):
        def credentials(owner):
            token, csrf = self.repo.create_session(owner, 3600)
            return {"Authorization": "Bearer " + token, "X-CSRF-Token": csrf}

        first, second, other = credentials(10), credentials(10), credentials(20)
        async with TestClient(TestServer(create_web_app(self.service))) as client:
            with patch("archive.request_limits.time") as clock:
                clock.monotonic.return_value = 50
                for index in range(40):
                    response = await client.post("/api/activity", headers=first if index % 2 else second)
                    self.assertEqual(response.status, 200)
                response = await client.post("/api/activity", headers={**first, "X-Forwarded-For": "192.0.2.1"})
                self.assertEqual(response.status, 429)
                self.assertEqual(response.headers["Retry-After"], "1")
                self.assertEqual((await client.post("/api/activity", headers=other)).status, 200)
                self.assertEqual((await client.get("/api/session", headers=first)).status, 200)
                with patch("archive.web.RequestLimits.retry_after", return_value=1):
                    self.assertEqual((await client.get("/api/session", headers=first)).status, 429)
                    self.assertEqual((await client.post("/api/lock", headers=first)).status, 200)
                    self.assertEqual((await client.post("/api/logout", headers=first)).status, 200)
                clock.monotonic.return_value += 1
                self.assertEqual((await client.post("/api/activity", headers=second)).status, 200)
