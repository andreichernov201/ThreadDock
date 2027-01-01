"""Synthetic independent relay exposure across fixed paid Actors."""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from core.instagram_apify import APIFY_REPLY, LIMITS, USAGE
from services.apify_gateway import ApifyGateway, SpendWindow
from tests import test_apify_recorded_parser as recorded
from tests import test_apify_social as social
from tests.test_apify import REEL, TOKEN, limits
from tests.test_apify_artifact import CANONICAL, FakeWriter, stream


def response(output):
    status, delay, size = APIFY_REPLY.unpack_from(output.data)
    payload = bytes(output.data[APIFY_REPLY.size :])
    assert len(payload) == size
    return status, delay, payload


async def command(gateway, line):
    output = FakeWriter()
    await gateway.handle(stream((line + "\n").encode()), output)
    return response(output)


class SpendWindowTests(unittest.TestCase):
    def test_exact_available_never_grows_from_lagged_or_lower_usage(self):
        window = SpendWindow(50)
        cycle = (100, 200, 50)
        window.observe(cycle, 0)
        self.assertTrue(window.reserve(cycle, 25_000))
        self.assertEqual(window.available, 475_000)
        window.observe(cycle, 0)
        self.assertTrue(window.reserve(cycle, 200_000))
        self.assertEqual(window.available, 275_000)
        window.observe((100, 200, 20), 300_000)
        self.assertEqual(window.available, 200_000)
        window.observe(cycle, 0)
        self.assertEqual(window.usage_peak, 300_000)
        self.assertEqual(window.available, 200_000)
        self.assertFalse(window.reserve(cycle, 360_000))

    def test_only_new_nonoverlapping_cycle_resets_exposure(self):
        window = SpendWindow(5)
        cycle = (100, 200, 5)
        window.observe(cycle, 0)
        self.assertTrue(window.reserve(cycle, 50_000))
        for invalid in ((100, 201, 5), (99, 199, 5), (150, 250, 5)):
            with self.assertRaises(ValueError):
                window.observe(invalid, 0)
        self.assertEqual(window.available, 0)
        window.observe((200, 300, 5), 10_000)
        self.assertEqual(window.available, 40_000)
        self.assertEqual(window.usage_peak, 10_000)


class GatewayExposureTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_caps_and_uncertain_run_never_refund(self):
        gateway = ApifyGateway(TOKEN, monthly_cap_cents=25)
        observation = AsyncMock(return_value=(200, 0, limits(cost=0, cap=5)))
        instagram = AsyncMock(return_value=(502, 0, b""))
        provider = AsyncMock(return_value=(200, 0, b"{}"))
        with (
            patch.object(gateway, "_http", observation),
            patch.object(gateway, "_run_actor", instagram),
            patch.object(gateway, "_run_provider", provider),
        ):
            status, _, first = await command(gateway, "LIMITS2")
            self.assertEqual(status, 200)
            self.assertEqual(LIMITS.unpack_from(first)[2], 25)
            self.assertEqual(USAGE.unpack_from(first, LIMITS.size)[0], 0)
            self.assertEqual((await command(gateway, REEL))[0], 502)
            self.assertEqual(gateway._spend.available, 240_000)
            # Simulate the uncertain-run waiting window passing; a delayed
            # billing API still sees none of the reserved charge.
            gateway._uncertain_until = 0
            for name, url, expected_available in (
                ("youtube", recorded.CASES[0][1], 40_000),
                ("vk", social._VK, 15_000),
                ("tiktok", CANONICAL, 5_000),
            ):
                status, _, fresh = await command(gateway, "LIMITS2")
                self.assertEqual(status, 200)
                self.assertEqual(LIMITS.unpack_from(fresh)[2], 25)  # Actual observation, not synthetic spend.
                self.assertEqual((await command(gateway, f"RUN {name} {url}"))[0], 200)
                self.assertEqual(gateway._spend.available, expected_available)
            self.assertEqual((await command(gateway, "LIMITS"))[0], 200)
            self.assertEqual((await command(gateway, f"RUN x {social._X}"))[0], 402)
            self.assertEqual(gateway._spend.available, 5_000)
            self.assertEqual(provider.await_count, 3)
            instagram.assert_awaited_once_with(REEL, "reel")

    async def test_concurrent_two_providers_consume_only_one_fresh_gate(self):
        gateway = ApifyGateway(TOKEN, monthly_cap_cents=40)
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(*_):
            entered.set()
            await release.wait()
            return 200, 0, b"{}"

        provider = AsyncMock(side_effect=hold)
        with (
            patch.object(gateway, "_http", new=AsyncMock(return_value=(200, 0, limits(cost=0, cap=5)))),
            patch.object(gateway, "_run_provider", provider),
        ):
            self.assertEqual((await command(gateway, "LIMITS2"))[0], 200)
            first = asyncio.create_task(command(gateway, f"RUN youtube {recorded.CASES[0][1]}"))
            try:
                await entered.wait()
                self.assertEqual(gateway._spend.available, 200_000)
                self.assertEqual((await command(gateway, f"RUN twitch {recorded.CASES[2][1]}"))[0], 503)
                self.assertEqual(gateway._spend.available, 200_000)
            finally:
                release.set()
                self.assertEqual((await first)[0], 200)
            self.assertEqual((await command(gateway, "LIMITS2"))[0], 200)
            self.assertEqual((await command(gateway, f"RUN twitch {recorded.CASES[2][1]}"))[0], 402)
            provider.assert_awaited_once()
            self.assertEqual(gateway._spend.available, 200_000)


class AcceptedRunFenceTests(unittest.IsolatedAsyncioTestCase):
    async def case(self, responses, expected_status, *, uncertain, cooldown=False):
        from core.apify_provider import provider_request

        now = int(time.time())
        gateway = ApifyGateway(TOKEN)
        request = provider_request("tiktok", CANONICAL)
        before = time.monotonic()
        with patch.object(gateway, "_http", AsyncMock(side_effect=responses)):
            result = await gateway._invoke_provider(request, (now - 10, now + 600, 500))
        self.assertEqual(result[0], expected_status)
        self.assertEqual(gateway._uncertain_until > before, uncertain)
        self.assertEqual(gateway._retry_at > before, cooldown)
        return gateway

    async def test_poll_failure_fences_accepted_run_until_timeout(self):
        from tests.test_apify_provider_gateway import STORE, run_payload

        start = (200, 0, run_payload("tiktok", STORE, status="RUNNING"))
        await self.case([start, (503, 0, b"")], 503, uncertain=True)
        await self.case([start, (429, 30, b"")], 429, uncertain=True, cooldown=True)
        await self.case([start, (200, 0, b"{}")], 422, uncertain=True)
        await self.case([(200, 0, b"{}")], 422, uncertain=True)

    async def test_exact_terminal_receipt_releases_fence_even_bad_dataset(self):
        from tests.test_apify_provider_gateway import STORE, run_payload

        terminal = (200, 0, run_payload("tiktok", STORE))
        await self.case([terminal, (502, 0, b"")], 502, uncertain=False)
        await self.case([terminal, (200, 0, b"[]")], 422, uncertain=False)
        await self.case([(200, 0, run_payload("tiktok", STORE, status="FAILED"))], 422, uncertain=False)
        await self.case([(502, 0, b"")], 502, uncertain=True)
