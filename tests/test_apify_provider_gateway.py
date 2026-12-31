"""Synthetic fixed Actor orchestration with actual typed provider parsers."""

import json
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from core.apify_provider import actor_input, actor_spec, provider_request
from core.instagram_apify import APIFY_REPLY, LIMITS
from services.apify_gateway import ApifyGateway, billing
from tests import test_apify_recorded_parser as recorded
from tests import test_apify_social as social
from tests import test_apify_threads as threads
from tests.test_apify import limits
from tests.test_apify_artifact import CANONICAL, KEY, TOKEN, VIDEO, FakeWriter, http, row, stream

RUN = "Run12345678901234"
DATASET = "Dataset1234567890"
STORE = "Store123456789012"


def run_payload(provider, store, **changes):
    return json.dumps(
        {
            "data": {
                "id": RUN,
                "actId": actor_spec(provider).actor_id,
                "defaultKeyValueStoreId": store,
                "defaultDatasetId": DATASET,
                "status": "SUCCEEDED",
                **changes,
            }
        }
    ).encode()


def key_payload(key, size):
    return json.dumps({"data": {"items": [{"key": key, "size": size}], "count": 1, "isTruncated": False}}).encode()


def result(output):
    status, delay, size = APIFY_REPLY.unpack_from(output.data)
    payload = bytes(output.data[APIFY_REPLY.size :])
    assert len(payload) == size
    return status, delay, json.loads(payload) if payload else None


class ProviderGatewayTests(unittest.IsolatedAsyncioTestCase):
    def gate(self, gateway, remaining=500):
        now = int(time.time())
        gateway._checked = (time.monotonic(), LIMITS.pack(now - 10, now + 600, remaining))

    async def route(self, provider, canonical, dataset, store, *, key=None, size=0, running=False):
        request = provider_request(provider, canonical)
        self.assertIsNotNone(request)
        gateway = ApifyGateway(TOKEN)
        self.gate(gateway)
        calls = []

        async def upstream(target, body):
            calls.append(target)
            if target.startswith("POST "):
                url = urlsplit(target.split(" ", 1)[1])
                self.assertEqual(url.path, f"/v2/actors/{actor_spec(provider).actor_id}/runs")
                query = parse_qs(url.query)
                self.assertEqual(query["maxItems"], ["4" if provider == "x" else "1"])
                spec = actor_spec(provider)
                self.assertEqual(
                    float(query["maxTotalChargeUsd"][0]) * 1_000_000,
                    spec.event_cap_microusd or request.max_charge_microusd,
                )
                if spec.memory_mib is not None:
                    self.assertEqual(query["memory"], [str(spec.memory_mib)])
                else:
                    self.assertNotIn("memory", query)
                self.assertEqual(query["forcePermissionLevel"], ["LIMITED_PERMISSIONS"])
                self.assertEqual(query["restartOnError"], ["false"])
                self.assertEqual(json.loads(body), actor_input(request))
                return 200, 0, run_payload(provider, store, status="RUNNING" if running else "SUCCEEDED")
            if target == f"GET /v2/actor-runs/{RUN}?waitForFinish=15":
                return 200, 0, run_payload(provider, store)
            if target.startswith(f"GET /v2/datasets/{DATASET}/items?"):
                self.assertIn("limit=5" if provider == "x" else "limit=2", target)
                self.assertNotIn("clean=", target)
                return 200, 0, dataset
            if key is not None and target == f"GET /v2/key-value-stores/{store}/keys?prefix={key}&limit=2":
                return 200, 0, key_payload(key, size)
            raise AssertionError("Unexpected Apify target")

        output = FakeWriter()
        with patch.object(gateway, "_http", new=AsyncMock(side_effect=upstream)):
            await gateway.handle(stream(f"RUN {provider} {canonical}\n".encode()), output)
        self.assertEqual(sum(call.startswith("POST ") for call in calls), 1)
        status, _, value = result(output)
        self.assertEqual(status, 200)
        self.assertEqual(value["publication_id"], request.publication_id)
        self.assertNotIn(TOKEN.encode(), output.data)
        self.assertNotIn(store.encode(), output.data)
        if key is not None:
            self.assertEqual(value["size"], size)
            self.assertEqual(len(value["ticket"]), 48)
            self.assertNotIn(key.encode(), output.data)
        return gateway, value

    async def test_clockworks_tiktok_paid_post_then_one_authenticated_file(self):
        gateway, value = await self.route("tiktok", CANONICAL, row(), STORE, key=KEY, size=len(VIDEO), running=True)
        upstream, output = FakeWriter(), FakeWriter()
        gateway._artifacts.connector = AsyncMock(return_value=(stream(http()), upstream))
        # No fresh LIMITS request: FILE retrieves the already paid run.
        await gateway.handle(stream(f"FILE {value['ticket']}\n".encode()), output)
        self.assertEqual(bytes(output.data), APIFY_REPLY.pack(200, 0, len(VIDEO)) + VIDEO + b"TDAPIFY1\0")
        self.assertIn(f"GET /v2/key-value-stores/{STORE}/records/{KEY}".encode(), upstream.data)
        second = FakeWriter()
        await gateway.handle(stream(f"FILE {value['ticket']}\n".encode()), second)
        self.assertEqual(result(second)[0], 404)
        gateway._artifacts.connector.assert_awaited_once_with("api.apify.com", 443)

    async def test_recorded_providers_exact_receipts(self):
        for provider, url, identity in recorded.CASES:
            with self.subTest(provider=provider, identity=identity):
                await self.route(
                    provider,
                    url,
                    json.dumps([recorded.row(provider, url, identity)]).encode(),
                    recorded.STORE,
                    key=recorded.key(identity),
                    size=1024,
                )

    async def test_vk_hash_and_direct_social_results(self):
        record_name = social._KEY
        _, value = await self.route(
            "vk", social._VK, social._payload([social._vk()]), social._STORE, key=record_name, size=1234567
        )
        self.assertEqual(value["sha256"], social._DIGEST)
        _, value = await self.route(
            "x", social._X, social._payload([social._x_video(2, 2), social._x_image(1, 2)]), STORE
        )
        self.assertEqual([entry[1]["type"] for entry in value["entries"]], ["image", "video"])
        self.assertIn("high.mp4", value["entries"][1][0])
        _, value = await self.route("pinterest", social._PIN, social._payload([social._pin()]), STORE)
        self.assertEqual(value["entries"][0][1]["type"], "video")
        pin = social._photo_pin()
        _, value = await self.route("pinterest", social._PIN, social._payload([pin]), STORE)
        self.assertEqual(value["publication_id"], social._PIN_ID)
        self.assertEqual(value["entries"][0][0], pin["imageUrls"]["original"])
        self.assertEqual(value["entries"][0][1]["type"], "image")

    async def test_threads_exact_ordered_result_and_fixed_memory(self):
        _, value = await self.route("threads", threads._POST, threads._payload(threads._row()), STORE)
        self.assertEqual(value["publication_id"], threads._CODE)
        self.assertEqual(
            [entry[0] for entry in value["entries"]], [threads._PHOTO, threads._VIDEO, threads._PHOTO_WEBP]
        )
        self.assertEqual([entry[1]["type"] for entry in value["entries"]], ["image", "video", "image"])

    async def test_unchecked_noncanonical_and_insufficient_budget_never_post(self):
        gateway = ApifyGateway(TOKEN)
        upstream = AsyncMock()
        with patch.object(gateway, "_http", upstream):
            await gateway.handle(stream(f"RUN tiktok {CANONICAL}\n".encode()), FakeWriter())
            self.gate(gateway)
            await gateway.handle(stream(f"RUN tiktok {CANONICAL}?tracking=x\n".encode()), FakeWriter())
            self.gate(gateway, remaining=1)
            output = FakeWriter()
            await gateway.handle(stream(f"RUN youtube {recorded.CASES[0][1]}\n".encode()), output)
            self.assertEqual(result(output)[0], 402)
            upstream.assert_not_awaited()

    async def test_wrong_store_or_run_never_gets_ticket(self):
        for bad in (
            run_payload("tiktok", STORE, actId="WrongActor1234567"),
            run_payload("tiktok", STORE, status="FAILED"),
        ):
            gateway = ApifyGateway(TOKEN)
            self.gate(gateway)
            output = FakeWriter()
            upstream = AsyncMock(return_value=(200, 0, bad))
            with patch.object(gateway, "_http", upstream):
                await gateway.handle(stream(f"RUN tiktok {CANONICAL}\n".encode()), output)
            self.assertEqual(result(output)[0], 422)
            upstream.assert_awaited_once()

    def test_merchant_and_operator_cap_both_apply(self):
        self.assertEqual(LIMITS.unpack(billing(limits(1, 60), monthly_cap_cents=150))[2], 50)
        self.assertEqual(LIMITS.unpack(billing(limits(0, 5), monthly_cap_cents=1000))[2], 500)
        self.assertEqual(LIMITS.unpack(billing(limits(0, 5), monthly_cap_cents=0))[2], 0)
