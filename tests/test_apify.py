"""One deliberate comparison, synthetic source/actor/CDN and no external network."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from aiogram import Bot, Dispatcher
from aiogram.types import Message, Update

from core.errors import MediaError
from core.instagram_apify import APIFY_BODY_LIMIT, APIFY_REPLY, APIFY_SOCKET
from core.models import Asset, CacheScope, Destination, MediaBundle, RenderOptions
from handlers import chat_tools, commands, links
from services.apify import Apify, PublicImageCandidate, PublicItem, first_party_items, parse_entries, parse_shell_image
from services.apify_gateway import ACTOR, HOST, MAX_CLIENTS, ApifyGateway, actor_response, billing
from services.apify_requests import apify_link
from services.application import Application
from services.cookies import media_permitted
from services.http import DeclaredSizeExceeded
from services.resources import Pressure
from storage.database import Database
from tests.support import DatabaseFixture
from tests.test_handlers import incoming
from worker.server import Server
from worker.settings import WorkerSettings, load_worker

CODE = "CdSynthetic"
POST = f"https://www.instagram.com/p/{CODE}/"
REEL = f"https://www.instagram.com/reel/{CODE}/"
SHARE = "https://www.instagram.com/share/ZZZsynthetic/"
EMBED = POST + "embed/captioned/"
CDN_VIDEO = "https://unit-test.cdninstagram.com/video.mp4?fake-signature=1"
CDN_PHOTO = "https://unit-test.fbcdn.net/sample.jpg"
TOKEN = "fixture_apify_not_a_real_secret"


def embed(media: dict) -> bytes:
    return ('"contextJSON":' + json.dumps({"gql_data": {"shortcode_media": media}})).encode()


def photo_row(code: str, url: str) -> dict:
    return {"type": "Image", "shortCode": code, "displayUrl": url, "url": POST}


def video_row(code: str, url: str) -> dict:
    return {"type": "Video", "shortCode": code, "videoUrl": url, "url": POST, "childPosts": []}


def shell_photo_row():
    # Sanitized result shape from a logged-out metadata-only Actor run.
    return {**photo_row(CODE, CDN_PHOTO), "childPosts": [], "images": []}


def shell_photo_page(*, extra="", canonical=POST):
    landing = _Response(
        200,
        "text/html",
        (
            f'<html><head><link rel="canonical" href="{canonical}">'
            f'<meta property="og:url" content="{canonical}">'
            f'<meta property="og:image" content="{CDN_PHOTO}">{extra}</head><body></body></html>'
        ).encode(),
    )
    landing.url = POST
    return landing


def limits(cost=0, cap=5):
    now = int(time.time())

    def stamp(t):
        return datetime.fromtimestamp(t, UTC).isoformat()

    return json.dumps(
        {
            "data": {
                "monthlyUsageCycle": {
                    "startAt": stamp(now // 86400 * 86400),
                    "endAt": stamp(now // 86400 * 86400 + 172800),
                },
                "limits": {"maxMonthlyUsageUsd": cap},
                "current": {"monthlyUsageUsd": cost},
            }
        }
    ).encode()


def legacy_observed_ledger(start, end):
    import hashlib

    posts = {hashlib.sha256(f"{start}:post:older{i}".encode()).hexdigest(): 1 for i in range(3)}
    return {"start": start, "end": end, "posts": posts, "remaining_cents": 971}


def stream(*items: bytes) -> asyncio.StreamReader:
    result = asyncio.StreamReader()
    for item in items:
        result.feed_data(item)
    result.feed_eof()
    return result


class _Response:
    def __init__(self, status, content_type="", body=b"", headers=None):
        self.status, self.content_type, self.headers = status, content_type, headers or {}
        self.content_length = len(body)
        self.content = SimpleNamespace(iter_chunked=lambda amount: self._chunks(body, amount))

    @staticmethod
    async def _chunks(body, amount):
        for start in range(0, len(body), amount):
            yield body[start : start + amount]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class ApifyPolicyTests(DatabaseFixture, unittest.TestCase):
    def test_strips_tracking_and_rejects_non_public_path_types(self):
        self.assertEqual(apify_link(REEL + "?igsh=hidden&access_key=hidden#test").url, REEL)
        self.assertEqual(apify_link(SHARE + "?tracking=hidden").url, SHARE)
        self.assertIsNone(apify_link(SHARE, shares=False))
        for url in (
            "https://instagram.com.evil.example/reel/Code/",
            "https://fake@instagram.com/reel/Code/",
            "https://instagram.com/owner/stories/123/",
            "https://instagram.com/owner/",
            "https://instagram.com/reel/a%0d/",
        ):
            with self.subTest(url=url):
                self.assertIsNone(apify_link(url))

    def test_album_matches_exact_order_and_never_uses_cover_for_video(self):
        expected = (PublicItem("child1", "Image"), PublicItem("child2", "Video"))
        link = apify_link(POST)
        first = photo_row("child1", CDN_PHOTO)
        second = video_row("child2", CDN_VIDEO)
        parent = {"shortCode": CODE, "url": POST, "type": "Sidecar", "childPosts": [first, second]}
        self.assertEqual(
            [url for url, _ in parse_entries(json.dumps([parent]).encode(), link, expected)], [CDN_PHOTO, CDN_VIDEO]
        )
        variants = [
            {**parent, "shortCode": "Wrong"},
            {**parent, "url": POST.replace("instagram.com", "example.com")},
            {**parent, "url": {"href": POST}},
            {**parent, "childPosts": [second, first]},
            {**parent, "childPosts": [first]},
            {**parent, "childPosts": [first, {**second, "displayUrl": CDN_PHOTO, "videoUrl": ""}]},
            {**parent, "childPosts": [first, {**second, "videoUrl": "https://cdninstagram.com.example.org/video.mp4"}]},
            {**parent, "childPosts": [first, {**second, "videoUrl": "https://127.0.0.1/video.mp4"}]},
            {**parent, "isPrivate": True},
            {**parent, "error": "Login required"},
            {**parent, "requires_login": True},
            {**parent, "isPublic": False},
        ]
        for item in variants:
            with self.subTest(item=item), self.assertRaises(MediaError):
                parse_entries(json.dumps([item]).encode(), link, expected)

        duplicate = b'[{"isPrivate":true,"isPrivate":false,' + json.dumps(parent).encode()[1:] + b"]"
        with self.assertRaises(MediaError):
            parse_entries(duplicate, link, expected)

    def test_public_shell_actor_accepts_only_explicit_exact_single_image(self):
        row = shell_photo_row()
        link = apify_link(POST)
        candidate = PublicImageCandidate(CODE)
        self.assertEqual(
            parse_shell_image(json.dumps([row]).encode(), link, candidate),
            [(CDN_PHOTO, {"type": "image", "extension": "jpg", "shortcode": CODE})],
        )
        for fields in (
            {"type": "Sidecar", "childPosts": [photo_row("other", CDN_PHOTO)]},
            {"type": "Sidecar"},
            {"type": "Video"},
            {"type": "Image", "videoUrl": CDN_VIDEO},
            {"type": "Image", "videoDuration": 1},
            {"type": "Image", "audioUrl": CDN_VIDEO},
            {"isVideo": True},
            {"is_video": True},
            {"isVideo": 0},
            {"isCarousel": True},
            {"is_carousel": True},
            {"videoUrl": []},
            {"carouselMedia": []},
            {"mediaType": "video"},
            {"media_type": 8},
            {"media_type": True},
            {"images": [CDN_PHOTO]},
            {"childPosts": [photo_row("other", CDN_PHOTO)]},
            {"childPosts": None},
            {"childCount": 2},
            {"carouselMediaCount": 1},
            {"carousel_media_count": True},
            {"mediaCount": 2},
            {"edge_sidecar_to_children": {"edges": []}},
            {"productType": "carousel"},
            {"url": POST.replace(CODE, "Wrong")},
            {"url": POST.replace("/p/", "/reel/")},
            {"url": POST + "?bqrl=opaque"},
            {"shortCode": "Wrong"},
            {"displayUrl": "https://cdninstagram.com.example.org/cover.jpg"},
            {"displayUrl": "https://127.0.0.1/cover.jpg"},
            {"displayUrl": None},
            {"isPrivate": True},
            {"requires_login": True},
            {"isPaid": True},
            {"isPublic": False},
            {"owner": {"is_private": True}},
            {"owner": "unexpected"},
        ):
            with self.subTest(fields=fields), self.assertRaises(MediaError):
                parse_shell_image(json.dumps([{**row, **fields}]).encode(), link, candidate)
        for missing in ("childPosts", "images", "type", "shortCode", "url", "displayUrl"):
            with self.subTest(missing=missing), self.assertRaises(MediaError):
                parse_shell_image(
                    json.dumps([{k: v for k, v in row.items() if k != missing}]).encode(), link, candidate
                )
        for payload in (json.dumps([row, row]).encode(), b"[]", b'[{"type":"Image","type":"Sidecar"}]'):
            with self.assertRaises(MediaError):
                parse_shell_image(payload, link, candidate)
        with self.assertRaises(MediaError):
            parse_shell_image(json.dumps([row]).encode(), apify_link(REEL), candidate)

    def test_public_embed_does_not_require_filename_but_rejects_private_or_partial(self):
        media = {"shortcode": CODE, "is_video": True, "owner": {"is_private": False}}
        self.assertEqual(first_party_items(embed(media).decode(), CODE, 10), (PublicItem(CODE, "Video"),))
        for item in (
            {**media, "is_private": True},
            {**media, "owner": {"is_private": True}},
            {**media, "is_paid": True},
            {**media, "is_embeddable": False},
            {**media, "edge_sidecar_to_children": {"count": 2, "edges": [{"node": media}]}},
        ):
            with self.subTest(item=item), self.assertRaises(MediaError):
                first_party_items(embed(item).decode(), CODE, 10)

    def test_verified_carousel_carries_audio_and_only_explicit_same_child_quality(self):
        higher = CDN_VIDEO.replace("video.mp4", "better.mp4")
        expected = first_party_items(
            embed(
                {
                    "shortcode": CODE,
                    "edge_sidecar_to_children": {
                        "edges": [
                            {"node": {"shortcode": "still", "is_video": False}},
                            {
                                "node": {
                                    "shortcode": "motion",
                                    "is_video": True,
                                    "has_audio": True,
                                    "video_versions": [
                                        {"url": higher, "width": 1080, "height": 1920},
                                        {"url": "https://foreign.invalid/video.mp4", "width": 2160, "height": 3840},
                                    ],
                                }
                            },
                        ],
                    },
                }
            ).decode(),
            CODE,
            10,
        )
        self.assertEqual(expected[1], PublicItem("motion", "Video", True, (higher, 1080 * 1920)))
        motion = {**video_row("motion", CDN_VIDEO), "dimensionsWidth": 640, "dimensionsHeight": 1136}
        row = {"shortCode": CODE, "url": POST, "type": "Sidecar", "childPosts": [photo_row("still", CDN_PHOTO), motion]}
        entries = parse_entries(json.dumps([row]).encode(), apify_link(POST), expected)
        self.assertNotIn("audio_expected", entries[0][1])
        self.assertTrue(entries[1][1]["audio_expected"])
        self.assertEqual(entries[1][1]["preferred_video_url"], higher)
        for width, height in ((1080, 1920), (None, None), ("640", "1136")):
            motion.update(dimensionsWidth=width, dimensionsHeight=height)
            entries = parse_entries(json.dumps([row]).encode(), apify_link(POST), expected)
            self.assertNotIn("preferred_video_url", entries[1][1])

    def test_atomic_same_post_and_cycle_reset(self):
        now = int(time.time())
        observation = (now - 10, now + 600, 499)
        gate = threading.Barrier(2)

        def run(user):
            db = Database(self.root / self.database_name, self.root)
            try:
                gate.wait(timeout=5)
                return db.reserve_apify_run(billing=observation, code=CODE)
            finally:
                db.close()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(run, [7, 8])), 1)
        reserve = self.database.reserve_apify_run
        self.assertFalse(reserve(billing=(*observation[:2], 0), code="new"))
        with patch("storage.database.time.time", return_value=now + 620):
            self.assertTrue(reserve(billing=(now + 601, now + 900, 1), code="new"))
            with self.assertRaises(ValueError):
                reserve(billing=observation, code="old")

    def test_free_cycle_reservations_survive_restart_and_lagging_account_balance(self):
        now = int(time.time())
        cycle = (now - 10, now + 500, 56)
        for i in range(55):
            self.assertTrue(self.database.reserve_apify_run(billing=cycle, code=str(i)))
        other = Database(self.root / self.database_name, self.root)
        self.addCleanup(other.close)
        self.assertFalse(other.reserve_apify_run(billing=cycle, code="54"))
        self.assertTrue(other.reserve_apify_run(billing=cycle, code="55"))
        saved = other.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()
        self.assertEqual(json.loads(saved[0])["remaining_cents"], 56)
        self.assertEqual(json.loads(saved[0])["available_cents"], 0)
        self.assertFalse(other.reserve_apify_run(billing=(*cycle[:2], 500), code="56"))
        from core.instagram_apify import LIMITS

        self.assertEqual(LIMITS.unpack(billing(limits(0, 60)))[2], 500)
        self.assertEqual(LIMITS.unpack(billing(limits(4.999, 5)))[2], 0)

    def test_migrate_observed_account_balance_from_053_above_local_cap(self):
        now = int(time.time())
        start, end = now - 10, now + 600
        previous = legacy_observed_ledger(start, end)
        self.database.set_state("apify-cycle-v2", json.dumps(previous))
        reserve = self.database.reserve_apify_run
        cycle = (start, end, 470)
        with (
            patch("storage.database.time.time", return_value=now),
            self.assertLogs("storage.apify_budget", "INFO") as log,
        ):
            self.assertTrue(reserve(billing=cycle, code=CODE, measurement=(296_632, now)))
            self.assertFalse(reserve(billing=cycle, code=CODE, measurement=(296_632, now)))
        self.assertEqual(log.output, ["INFO:storage.apify_budget:apify_budget outcome=duplicate"])
        ledger = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual((ledger["start"], ledger["end"]), (start, end))
        self.assertEqual(
            (ledger["available_cents"], ledger["available_microusd"], ledger["monthly_cap_cents"]),
            (469, 4_690_000, 500),
        )
        self.assertEqual((ledger["remaining_cents"], ledger["account_usage_peak_microusd"]), (470, 296_632))
        self.assertEqual(len(ledger["posts"]), 4)
        self.assertEqual({key: ledger["posts"][key] for key in previous["posts"]}, previous["posts"])
        # With another observation, neither the old reserves nor the previous
        # account charge is subtracted twice; no existing credit is restored.
        with patch("storage.database.time.time", return_value=now + 1):
            self.assertTrue(reserve(billing=cycle, code="next", measurement=(300_000, now + 1)))
        after = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual((after["available_cents"], len(after["posts"])), (468, 5))

    def test_observed_ledger_migration_respects_new_cap_and_saved_hashes(self):
        now = int(time.time())
        start, end = now - 10, now + 600
        previous = legacy_observed_ledger(start, end)
        self.database.set_state("apify-cycle-v2", json.dumps(previous))
        reserve = self.database.reserve_apify_run
        with patch("storage.database.time.time", return_value=now):
            self.assertTrue(
                reserve(billing=(start, end, 970), code=CODE, measurement=(296_632, now), monthly_cap_cents=1000)
            )
            self.assertTrue(
                reserve(billing=(start, end, 470), code="lower", measurement=(296_632, now), monthly_cap_cents=500)
            )
            self.assertTrue(
                reserve(
                    billing=(start, end, 970), code="raise-again", measurement=(296_632, now), monthly_cap_cents=1000
                )
            )
        ledger = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual((ledger["available_cents"], ledger["monthly_cap_cents"]), (967, 1000))
        self.assertEqual(len(ledger["posts"]), 6)
        self.assertEqual({key: ledger["posts"][key] for key in previous["posts"]}, previous["posts"])

    def test_observed_ledger_migration_is_atomic_and_never_grants_duplicate(self):
        now = int(time.time())
        start, end = now - 10, now + 600
        previous = legacy_observed_ledger(start, end)
        self.database.set_state("apify-cycle-v2", json.dumps(previous))
        gate = threading.Barrier(2)

        def run(_):
            db = Database(self.root / self.database_name, self.root)
            try:
                gate.wait(timeout=5)
                return db.reserve_apify_run(billing=(start, end, 470), code=CODE, measurement=(296_632, now))
            finally:
                db.close()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(run, range(2))), 1)
        ledger = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual((ledger["available_cents"], len(ledger["posts"])), (469, 4))
        self.assertEqual({key: ledger["posts"][key] for key in previous["posts"]}, previous["posts"])

    def test_only_exact_observed_ledger_can_migrate_larger_provider_balance(self):
        now = int(time.time())
        start, end = now - 10, now + 600
        previous = legacy_observed_ledger(start, end)
        for extra in (
            {"available_cents": 971},
            {"available_microusd": 9_710_000},
            {"monthly_cap_cents": 500},
            {"available_cents": 971, "monthly_cap_cents": 500},
            {"observed_at": now},
            {"remaining_cents": True},
            {"remaining_cents": -1},
            {"unknown": True},
        ):
            with self.subTest(extra=extra):
                state = json.dumps({**previous, **extra})
                self.database.set_state("apify-cycle-v2", state)
                with self.assertLogs("storage.apify_budget", "INFO") as log:
                    self.assertFalse(self.database.reserve_apify_run(billing=(start, end, 470), code=CODE))
                self.assertEqual(log.output, ["INFO:storage.apify_budget:apify_budget outcome=invalid_ledger"])
                self.assertEqual(
                    self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[
                        0
                    ],
                    state,
                )
        self.database.set_state("apify-cycle-v2", json.dumps(previous))
        with self.assertLogs("storage.apify_budget", "INFO") as log:
            self.assertFalse(self.database.reserve_apify_run(billing=(start, end, 0), code=CODE))
        self.assertEqual(log.output, ["INFO:storage.apify_budget:apify_budget outcome=insufficient_credit"])
        ledger = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual((ledger["available_cents"], ledger["posts"]), (0, previous["posts"]))

    def test_observed_account_usage_updates_even_if_the_actor_is_not_run(self):
        from core.instagram_apify import LIMITS, USAGE

        payload = billing(limits(4.999, 5), with_usage=True)
        cycle = LIMITS.unpack_from(payload)
        usage = USAGE.unpack_from(payload, LIMITS.size)
        self.assertEqual(usage[0], 4_999_000)
        self.assertEqual(cycle[2], 0)
        self.assertFalse(self.database.reserve_apify_run(billing=cycle, code=CODE, measurement=usage))
        ledger = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual(ledger["account_usage_microusd"], 4_999_000)
        self.assertEqual(ledger["observed_at"], usage[1])
        self.assertEqual(ledger["posts"], {})
        self.assertFalse(self.database.reserve_apify_run(billing=(*cycle[:2], 20), code=CODE))
        with self.assertRaises(ValueError):
            self.database.reserve_apify_run(billing=cycle, code=CODE, measurement=(1, int(time.time()) + 600))

    def test_shared_provider_reservations_preserve_old_instagram_identity(self):
        import hashlib

        now = int(time.time())
        cycle = (now - 10, now + 600, 500)
        post = hashlib.sha256(f"{cycle[0]}:post:{CODE}".encode()).hexdigest()
        self.database.set_state(
            "apify-cycle-v2",
            json.dumps(
                {
                    "start": cycle[0],
                    "end": cycle[1],
                    "posts": {post: 1},
                    "remaining_cents": 500,
                    "available_cents": 499,
                }
            ),
        )
        reserve = self.database.reserve_apify_run
        self.assertFalse(reserve(billing=cycle, code=CODE))
        self.assertTrue(reserve(billing=cycle, code=CODE, provider="tiktok", max_charge_cents=3))
        self.assertFalse(reserve(billing=cycle, code=CODE, provider="tiktok", max_charge_cents=4))
        self.assertTrue(reserve(billing=cycle, code=CODE, provider="rutube", max_charge_cents=495))
        self.assertFalse(reserve(billing=cycle, code="new", provider="instagram", max_charge_cents=2))
        self.assertTrue(reserve(billing=cycle, code="new", provider="instagram"))
        other = Database(self.root / self.database_name, self.root)
        self.addCleanup(other.close)
        self.assertFalse(other.reserve_apify_run(billing=cycle, code="new", provider="tiktok"))
        ledger = json.loads(
            other.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual(sum(ledger["posts"].values()), 500)
        self.assertEqual(ledger["available_cents"], 0)
        self.assertEqual(ledger["posts"][post], 1)
        self.assertNotIn(CODE, json.dumps(ledger))

    def test_threads_has_distinct_publication_identity_but_shares_the_account_cap(self):
        import hashlib

        now = int(time.time())
        start, end = now - 10, now + 600
        cycle = (start, end, 3)
        reserve = self.database.reserve_apify_run
        self.assertTrue(reserve(billing=cycle, code=CODE))
        self.assertTrue(reserve(billing=cycle, code=CODE, provider="threads", max_charge_cents=2))
        self.assertFalse(reserve(billing=cycle, code=CODE, provider="threads"))
        self.assertFalse(reserve(billing=cycle, code="new", provider="pinterest"))
        state = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        legacy_key = hashlib.sha256(f"{start}:post:{CODE}".encode()).hexdigest()
        threads_key = hashlib.sha256(f"{start}:post:threads:{CODE}".encode()).hexdigest()
        self.assertEqual(state["posts"], {legacy_key: 1, threads_key: 2})
        self.assertEqual(state["available_microusd"], 0)
        self.assertNotIn(CODE, json.dumps(state))

    def test_old_053_spent_ledger_does_not_create_new_credit(self):
        import hashlib

        now = int(time.time())
        start, end = now - 10, now + 600
        post = hashlib.sha256(f"{start}:post:{CODE}".encode()).hexdigest()
        self.database.set_state(
            "apify-cycle-v2", json.dumps({"start": start, "end": end, "spent": 497, "posts": {post: 1}, "users": {}})
        )
        reserve = self.database.reserve_apify_run
        cycle = (start, end, 500)
        self.assertFalse(reserve(billing=cycle, code=CODE))
        self.assertTrue(reserve(billing=cycle, code=CODE, provider="tiktok", max_charge_cents=2))
        self.assertFalse(reserve(billing=cycle, code=CODE, provider="rutube", max_charge_cents=2))
        self.assertTrue(reserve(billing=cycle, code=CODE, provider="rutube"))
        state = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual((state["spent"], state["available_cents"]), (500, 0))
        self.assertFalse(reserve(billing=cycle, code="other"))
        # A non-overlapping real billing cycle is the only reset.
        with patch("storage.database.time.time", return_value=end + 20):
            self.assertTrue(reserve(billing=(end, end + 600, 500), code=CODE, provider="tiktok"))

    def test_migrated_legacy_ledger_can_use_explicit_higher_cap_without_reopening_twice(self):
        now = int(time.time())
        start, end = now - 10, now + 600
        self.database.set_state(
            "apify-cycle-v2", json.dumps({"start": start, "end": end, "spent": 499, "posts": {}, "users": {}})
        )
        reserve = self.database.reserve_apify_run
        cycle = (start, end, 1000)
        self.assertTrue(
            reserve(billing=cycle, code="one", provider="tiktok", max_charge_microusd=4300, monthly_cap_cents=1000)
        )
        self.assertTrue(
            reserve(billing=cycle, code="two", provider="tiktok", max_charge_microusd=4300, monthly_cap_cents=1000)
        )
        state = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual(state["available_microusd"], 5_001_400)
        # Simulate the legacy version reserving a further whole cent.
        state["spent"] += 1
        self.database.set_state("apify-cycle-v2", json.dumps(state))
        self.assertTrue(
            reserve(billing=cycle, code="three", provider="tiktok", max_charge_microusd=4300, monthly_cap_cents=1000)
        )
        state = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual(state["available_microusd"], 4_987_100)

    def test_concurrent_providers_share_last_reservation(self):
        now = int(time.time())
        cycle = (now - 10, now + 600, 5)
        gate = threading.Barrier(2)

        def run(provider):
            db = Database(self.root / self.database_name, self.root)
            try:
                gate.wait(timeout=5)
                return db.reserve_apify_run(billing=cycle, code=CODE, provider=provider, max_charge_cents=3)
            finally:
                db.close()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(run, ["tiktok", "rutube"])), 1)
        self.assertFalse(self.database.reserve_apify_run(billing=cycle, code="other", max_charge_cents=3))
        self.assertTrue(self.database.reserve_apify_run(billing=cycle, code="other", max_charge_cents=2))

    def test_configured_cap_and_microusd_reservation_do_not_round_each_run(self):
        now = int(time.time())
        start, end = now - 10, now + 600
        reserve = self.database.reserve_apify_run
        cycle = (start, end, 1000)
        # Exact .0043 USD cap: 2000 attempts reserve 8.60 USD, not 20 USD.
        for i in range(2000):
            self.assertTrue(
                reserve(billing=cycle, provider="tiktok", code=str(i), max_charge_microusd=4300, monthly_cap_cents=1000)
            )
        state = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual(sum(state["charges_microusd"].values()), 8_600_000)
        self.assertEqual(state["available_microusd"], 1_400_000)
        self.assertFalse(
            reserve(billing=cycle, provider="tiktok", code="0", max_charge_microusd=4300, monthly_cap_cents=1000)
        )
        self.assertFalse(
            reserve(billing=cycle, provider="x", code="future", max_charge_microusd=4300, monthly_cap_cents=500)
        )
        self.assertTrue(
            reserve(
                billing=(start, end, 2000),
                provider="x",
                code="future",
                max_charge_microusd=4300,
                monthly_cap_cents=2000,
            )
        )

    def test_cap_increase_cannot_reopen_credit_above_observed_account_usage(self):
        now = int(time.time())
        start, end = now - 10, now + 600
        reserve = self.database.reserve_apify_run
        self.assertFalse(reserve(billing=(start, end, 0), code="old", measurement=(8_000_000, now)))
        self.assertFalse(
            reserve(
                billing=(start, end, 1000),
                code="large",
                measurement=(1_000_000, now),
                max_charge_cents=201,
                monthly_cap_cents=1000,
            )
        )
        self.assertTrue(
            reserve(
                billing=(start, end, 1000),
                code="small",
                measurement=(1_000_000, now),
                max_charge_cents=200,
                monthly_cap_cents=1000,
            )
        )
        self.assertFalse(reserve(billing=(start, end, 1000), code="next", monthly_cap_cents=1000))
        self.assertFalse(reserve(billing=(start, end, 1000), code="off", monthly_cap_cents=0))
        ledger = json.loads(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
        )
        self.assertEqual(ledger["account_usage_peak_microusd"], 8_000_000)
        self.assertEqual(ledger["available_microusd"], 0)

    def test_invalid_budget_state_and_mismatched_account_observation_fail_closed(self):
        now = int(time.time())
        cycle = (now - 10, now + 600, 500)
        reserve = self.database.reserve_apify_run
        for provider, cost, code in [
            ("unknown", 1, CODE),
            ("tiktok", True, CODE),
            ("rutube", 0, CODE),
            ("rutube", 501, CODE),
            ("tiktok", 1, "https://example.invalid"),
            ("instagram", 1, ""),
        ]:
            self.assertFalse(reserve(billing=cycle, code=code, provider=provider, max_charge_cents=cost))
        self.assertFalse(reserve(billing=cycle, code=CODE, provider="tiktok", measurement=(4_999_000, now)))
        self.assertFalse(reserve(billing=cycle, code="fresh", provider="rutube"))
        corrupt = json.dumps({"start": cycle[0], "end": cycle[1], "posts": {"x": -4}, "available_cents": 500})
        self.database.set_state("apify-cycle-v2", corrupt)
        self.assertFalse(reserve(billing=cycle, code=CODE, provider="rutube"))
        self.assertEqual(
            self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0],
            corrupt,
        )

    def test_persisted_manifest_rejects_reordered_children_of_the_same_kind(self):
        from core.instagram_apify import child_fingerprint
        from services.publication_manifest import PublicationManifest

        expected = ("photo", "photo")
        wanted = child_fingerprint(("first", "second"))
        manifest = PublicationManifest(expected, identity=wanted)
        for ids, accepted in [(("first", "second"), True), (("second", "first"), False)]:
            result = SimpleNamespace(publication_kinds=expected, publication_ids=ids)
            self.assertEqual(manifest.matches(result), accepted)
        with self.assertRaises(MediaError):
            manifest.observe(expected, child_fingerprint(("second", "first")))

    def test_disabled_default_and_recheck_scopes(self):
        settings = replace(
            self.settings,
            media_mode="isolated",
            media_socket=str(self.root / "media.sock"),
            preview_socket=str(self.root / "preview.sock"),
        )
        enabled = replace(settings, apify_allowed_user_ids=frozenset({10}))
        uid = Destination(10, 1, 10)
        key = CacheScope("user", 10, apify=True).media_key("example")
        # The previous release understood only "cookies-v1:<sha256>:".
        legacy_prefix, legacy_profile, _ = key.split(":", 2)
        self.assertEqual(legacy_prefix, "cookies-v1")
        self.assertNotRegex(legacy_profile, r"^[0-9a-f]{64}$")
        self.assertFalse(media_permitted(settings, uid, key))
        self.assertTrue(media_permitted(enabled, uid, key))
        self.assertFalse(media_permitted(enabled, replace(uid, business_id="connection"), key))
        self.assertFalse(media_permitted(enabled, replace(uid, chat_id=-1), key))
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(load_worker(False).apify_enabled)
        with patch.dict(
            os.environ, {"MEDIA_APIFY_SOCKET": str(APIFY_SOCKET), "MEDIA_EGRESS_SOCKET": "/some.sock"}, clear=True
        ):
            self.assertTrue(load_worker(False).apify_enabled)
            with self.assertRaises(ValueError):
                load_worker(True)
        with patch.dict(os.environ, {"APIFY_API_TOKEN_FILE": "/forbidden"}, clear=True), self.assertRaises(ValueError):
            load_worker(False)


class ApifyGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_http_201_chunked_and_content_length(self):
        base = b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
        self.assertEqual(await actor_response(stream(base + b"Content-Length: 2\r\n\r\n[]")), (200, 0, b"[]"))
        chunked = b"Transfer-Encoding: chunked\r\n\r\n1\r\n[\r\n1\r\n]\r\n0\r\n\r\n"
        self.assertEqual(await actor_response(stream(base + chunked)), (200, 0, b"[]"))
        for bad in (
            b"Content-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n[]",
            b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n[]",
            b"Content-Length: " + str(APIFY_BODY_LIMIT + 1).encode() + b"\r\n\r\n[]",
            b"Content-Encoding: gzip\r\nContent-Length: 2\r\n\r\n[]",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await actor_response(stream(base + bad))
        self.assertEqual(
            await actor_response(stream(b"HTTP/1.1 302 Found\r\nLocation: https://example.com/\r\n\r\n")), (302, 0, b"")
        )
        self.assertEqual(
            await actor_response(stream(b"HTTP/1.1 429 Rate\r\nRetry-After: 500\r\n\r\n")), (429, 500, b"")
        )

    async def test_gateway_only_sends_one_fixed_authorized_post(self):
        upstream = stream(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[]")
        writer = Mock(drain=AsyncMock(), start_tls=AsyncMock())
        gateway = ApifyGateway(TOKEN)
        with patch(
            "services.apify_gateway.SafeProxy.connect_public", new=AsyncMock(return_value=(upstream, writer))
        ) as connect:
            self.assertEqual(await gateway._run_actor(REEL, "reel"), (200, 0, b"[]"))
        connect.assert_awaited_once_with(HOST, 443)
        self.assertEqual(writer.start_tls.await_args.kwargs["server_hostname"], HOST)
        wire = writer.write.call_args.args[0]
        headers, body = wire.split(b"\r\n\r\n", 1)
        self.assertIn(f"Authorization: Bearer {TOKEN}".encode(), headers)
        target = urlsplit(headers.splitlines()[0].split()[1].decode())
        self.assertEqual(target.path, ACTOR)
        params = parse_qs(target.query)
        self.assertEqual(params["maxTotalChargeUsd"], ["0.01"])
        self.assertEqual(params["restartOnError"], ["false"])
        self.assertEqual(params["timeout"], ["20"])
        self.assertIn("dimensionsWidth", params["fields"][0].split(","))
        self.assertIn("dimensionsHeight", params["fields"][0].split(","))
        self.assertIn("images", params["fields"][0].split(","))
        self.assertIn("owner", params["fields"][0].split(","))
        self.assertIn("childPostsCount", params["fields"][0].split(","))
        self.assertNotIn(TOKEN, target.query)
        self.assertEqual(json.loads(body), {"directUrls": [REEL], "resultsType": "reels", "resultsLimit": 1})
        gateway._checked = (time.monotonic(), billing(limits()))
        gate_output = Mock(drain=AsyncMock())
        with patch.object(gateway, "_run_actor", new=AsyncMock(return_value=(429, 120, b""))) as actor:
            await gateway.handle(stream(SHARE.encode() + b"\n"), gate_output)
            actor.assert_not_awaited()
            await gateway.handle(stream(REEL.encode() + b"\n"), gate_output)
            await gateway.handle(stream(REEL.encode() + b"\n"), gate_output)
            actor.assert_awaited_once_with(REEL, "reel")

    async def test_relay_caps_accepted_clients(self):
        gateway = ApifyGateway(TOKEN)
        release = asyncio.Event()

        async def hold():
            await release.wait()
            return b""

        with patch.object(gateway, "_run_actor", new=AsyncMock()) as actor:
            clients = [
                asyncio.create_task(gateway.handle(SimpleNamespace(readline=hold), Mock())) for _ in range(MAX_CLIENTS)
            ]
            try:
                await asyncio.sleep(0)
                output = Mock()
                await gateway.handle(stream(REEL.encode() + b"\n"), output)
                output.close.assert_called_once()
                actor.assert_not_awaited()
            finally:
                release.set()
                await asyncio.gather(*clients)

    async def test_disconnect_keeps_single_active_run(self):
        gateway = ApifyGateway(TOKEN)
        gateway._checked = (100, billing(limits()))
        started, release = asyncio.Event(), asyncio.Event()

        async def hold(*_):
            started.set()
            await release.wait()
            return 502, 0, b""

        with (
            patch.object(gateway, "_run_actor", new=AsyncMock(side_effect=hold)) as actor,
            patch("services.apify_gateway.monotonic", new=Mock(return_value=100)) as clock,
        ):
            first = asyncio.create_task(gateway.handle(stream(REEL.encode() + b"\n"), Mock(drain=AsyncMock())))
            try:
                await started.wait()
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                clock.return_value = 110
                output = Mock(drain=AsyncMock())
                await gateway.handle(stream(REEL.encode() + b"\n"), output)
                self.assertEqual(APIFY_REPLY.unpack(output.write.call_args.args[0]), (503, 0, 0))
            finally:
                release.set()
                await gateway._active
            clock.return_value = 115
            await gateway.handle(stream(REEL.encode() + b"\n"), Mock(drain=AsyncMock()))
            actor.assert_awaited_once()

    async def test_actor_deadline_closes_trickling_response(self):
        upstream = asyncio.StreamReader()
        upstream.feed_data(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[")
        writer = Mock(drain=AsyncMock(), start_tls=AsyncMock())
        gateway = ApifyGateway(TOKEN)
        with (
            patch("services.apify_gateway.APIFY_HTTP_SECONDS", 0.01),
            patch(
                "services.apify_gateway.SafeProxy.connect_public",
                new=AsyncMock(return_value=(upstream, writer)),
            ),
        ):
            self.assertEqual(await asyncio.wait_for(gateway._run_actor(REEL, "reel"), timeout=0.25), (502, 0, b""))
        writer.close.assert_called_once()


class ApifyQualityTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_reuses_same_actor_mp4_on_preferred_header_limit_and_requires_known_sound(self):
        higher = CDN_VIDEO.replace("video.mp4", "better.mp4")
        canonical = apify_link(REEL)
        verified = canonical, (PublicItem(CODE, "Video", True, (higher, 1080 * 1920)),)
        row = {**video_row(CODE, CDN_VIDEO), "dimensionsWidth": 640, "dimensionsHeight": 1136}
        provider = Apify(None, WorkerSettings())
        tools = SimpleNamespace(
            probe=AsyncMock(return_value=SimpleNamespace(video_codec="h264", duration=1, audio_codec="")),
            compatible_video=AsyncMock(),
        )

        async def download(url, limit, *, destination, budget):
            if url == higher:
                raise DeclaredSizeExceeded()
            self.assertEqual(url, CDN_VIDEO)
            destination.write_bytes(b"synthetic carrier")

        with (
            patch.object(provider, "exchange", AsyncMock(return_value=json.dumps([row]).encode())) as actor,
            patch.object(provider, "download", AsyncMock(side_effect=download)) as fetch,
            patch("services.apify.MediaTools", return_value=tools),
            self.assertRaises(MediaError) as caught,
        ):
            await provider.prepare(canonical, self.root, RenderOptions(), verified)
        self.assertEqual(caught.exception.code, "invalid_media")
        self.assertEqual([call.args[0] for call in fetch.await_args_list], [higher, CDN_VIDEO])
        actor.assert_awaited_once_with(REEL)
        tools.compatible_video.assert_not_awaited()

    async def test_same_url_is_not_redownloaded_and_cannot_drop_required_sound(self):
        canonical = apify_link(POST)
        verified = canonical, (PublicItem("one", "Video"), PublicItem("two", "Video", True))
        row = {
            "shortCode": CODE,
            "url": POST,
            "type": "Sidecar",
            "childPosts": [video_row("one", CDN_VIDEO), video_row("two", CDN_VIDEO)],
        }
        provider = Apify(None, WorkerSettings())

        async def convert(source, directory, *, info):
            destination = directory / "converted.mp4"
            destination.write_bytes(source.read_bytes())
            return Asset(destination.name, "video", 1, 320, 240), False

        tools = SimpleNamespace(
            probe=AsyncMock(return_value=SimpleNamespace(video_codec="h264", duration=1, audio_codec="")),
            compatible_video=AsyncMock(side_effect=convert),
        )

        async def download(url, limit, *, destination, budget):
            destination.write_bytes(b"synthetic carrier")

        with (
            patch.object(provider, "exchange", AsyncMock(return_value=json.dumps([row]).encode())),
            patch.object(provider, "download", AsyncMock(side_effect=download)) as fetch,
            patch("services.apify.MediaTools", return_value=tools),
            self.assertRaises(MediaError) as caught,
        ):
            await provider.prepare(canonical, self.root, RenderOptions(), verified)
        self.assertEqual(caught.exception.code, "invalid_media")
        fetch.assert_awaited_once()
        tools.compatible_video.assert_awaited_once()


@unittest.skipUnless(os.name == "posix", "Unix transports")
class ApifyFlowTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.upstream = AsyncMock()
        self.gateway = ApifyGateway(TOKEN)
        self.enterContext(patch.object(self.gateway, "_run_actor", self.upstream))
        self.limits = self.enterContext(
            patch.object(self.gateway, "_http", new=AsyncMock(return_value=(200, 0, limits())))
        )
        self.server = Server(WorkerSettings(apify_enabled=True, threads=1))
        self.path = self.root / "media.sock"
        self.tasks = []
        self.addAsyncCleanup(self._close)
        self.enterContext(patch("services.resources.sample", return_value=Pressure(free=256 * 1024**2)))
        self.enterContext(
            patch.object(asyncio.get_running_loop(), "create_unix_connection", side_effect=self._socket_pair)
        )
        self.responses = {}
        self.http = SimpleNamespace(
            proxy=SimpleNamespace(url="fixture-proxy"),
            file_timeout=9,
            session=SimpleNamespace(get=self._get),
        )
        self.enterContext(patch("worker.server.PublicHttp.__aenter__", new=AsyncMock(return_value=self.http)))
        self.enterContext(patch("worker.server.PublicHttp.__aexit__", new=AsyncMock(return_value=None)))
        self.settings = replace(
            self.settings,
            media_mode="isolated",
            media_socket=str(self.path),
            preview_socket=str(self.root / "preview.sock"),
            apify_enabled=True,
            chat_tools_enabled=True,
            chat_tools_owner_ids=frozenset({20}),
        )
        self.bot = Bot(self.settings.token)
        self.addAsyncCleanup(self.bot.session.close)
        self.send_video = self.enterContext(
            patch.object(
                self.bot,
                "send_video",
                new=AsyncMock(
                    return_value=SimpleNamespace(message_id=55, video=SimpleNamespace(file_id="fixture-video"))
                ),
            )
        )
        self.send_message = self.enterContext(patch.object(self.bot, "send_message", new=AsyncMock()))
        self.answer = self.enterContext(patch.object(Message, "answer", new=AsyncMock()))
        self.app = Application(self.settings, self.database, self.bot, None)
        self.addAsyncCleanup(self.app.chat_tools.close)
        self.dispatcher = Dispatcher(app=self.app)
        self.dispatcher.include_routers(deepcopy(commands.router), deepcopy(chat_tools.router), deepcopy(links.router))

    async def _close(self):
        await self.server.shutdown()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _socket_pair(self, factory, path, *args, **kwargs):
        handler = {str(self.path): self.server.handle, str(APIFY_SOCKET): self.gateway.handle}[path]
        client, peer = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=peer)
        self.tasks.append(asyncio.create_task(handler(reader, writer)))
        return await asyncio.get_running_loop().create_connection(factory, sock=client)

    def _get(self, url, **options):
        self.calls.append((url, options))
        return self.responses[url]

    async def submit(self, text, *, sender=20, chat_id=20, message_id=1, **overrides):
        message = incoming(text, sender=sender, chat_id=chat_id).model_copy(
            update={"message_id": message_id, **overrides}
        )
        await self.dispatcher.feed_update(self.bot, Update(update_id=message_id, message=message))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
    async def test_share_delivers_real_video_and_cache_without_repeating_actor(self):
        out = self.root / "media.mp4"
        await asyncio.to_thread(
            subprocess.run,
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=64x64:d=0.5",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                str(out),
            ],
            check=True,
            timeout=10,
            capture_output=True,
        )
        self.responses = {
            SHARE: _Response(302, headers={"Location": REEL + "?igsh=discard"}),
            EMBED: _Response(200, "text/html", embed({"shortcode": CODE, "is_video": True})),
            CDN_VIDEO: _Response(200, "video/mp4", out.read_bytes()),
        }
        self.upstream.return_value = (200, 0, json.dumps([video_row(CODE, CDN_VIDEO)]).encode())
        await self.submit(f"{SHARE}?igsh=private-marker")
        job = self.database.claim()
        self.assertEqual(apify_link(job.url).url, SHARE)
        self.assertFalse(job.cache_scope.apify)
        await self.app.queue._process(job)
        self.assertEqual(self.database.get_job(job.id)["status"], "done")
        self.send_video.assert_awaited_once()
        self.upstream.assert_awaited_once_with(REEL, "reel")
        self.assertEqual([url for url, _ in self.calls], [SHARE, EMBED, CDN_VIDEO])
        for _, options in self.calls[:2]:
            self.assertIn("aiohttp/", options["headers"]["User-Agent"])
        for _, options in self.calls:
            self.assertFalse(options["allow_redirects"])
            self.assertNotIn("Authorization", options["headers"])
            self.assertNotIn("Cookie", options["headers"])
        await self.submit(REEL, message_id=2)
        same = self.database.claim()
        await self.app.queue._process(same)
        self.assertEqual(self.database.get_job(same.id)["status"], "done")
        self.upstream.assert_awaited_once()
        self.limits.assert_awaited_once()

    async def test_generic_public_video_fallback_runs_only_after_primary_and_reserves(self):
        url = "https://www.youtube.com/shorts/AbCdEfGhIj0"
        canonical = "https://www.youtube.com/watch?v=AbCdEfGhIj0"
        calls = []

        async def primary(link, directory, *args, **kwargs):
            calls.append(("primary", link.url))
            raise MediaError("synthetic source failure", code="extractor_failed")

        async def provider(http, settings, link, route, directory, render):
            calls.append(("provider", route.canonical_url))
            # The worker may start the Actor only after Core's persisted reservation.
            ledger = json.loads(
                self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
            )
            self.assertEqual(len(ledger["posts"]), 1)
            self.assertEqual(
                sum(ledger["charges_microusd"].get(key, cents * 10_000) for key, cents in ledger["posts"].items()),
                route.max_charge_microusd,
            )
            (directory / "video.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom" + b"fixture-only")
            return MediaBundle(
                directory,
                link.url,
                link.platform,
                "Fixture",
                Asset("video.mp4", "video", 1, 320, 240),
                publication_kinds=("video",),
            )

        with (
            patch("worker.server.LocalMedia.prepare", new=AsyncMock(side_effect=primary)),
            patch("worker.server.prepare_video", new=AsyncMock(side_effect=provider)),
        ):
            await self.submit(url)
            job = self.database.claim()
            self.assertTrue(self.database.get_job(job.id)["request_key"].startswith("apify-fallback:"))
            await self.app.queue._process(job)
            self.assertEqual(self.database.get_job(job.id)["status"], "done")
            self.assertEqual(calls, [("primary", url), ("provider", canonical)])
            self.send_video.assert_awaited_once()
            self.assertFalse(job.cache_scope.apify)
            self.upstream.assert_not_awaited()  # No Instagram Actor call.
            # A subsequent request reuses the ordinary audience cache.
            await self.submit(url, message_id=2)
            await self.app.queue._process(self.database.claim())
            self.assertEqual(len(calls), 2)

    async def test_concurrent_public_group_and_business_share_work_only(self):
        pipeline = self.app.pipeline

        async def prepare(link, directory, **options):
            await asyncio.sleep(0)
            (directory / "photo.jpg").write_bytes(b"synthetic")
            return MediaBundle(directory, link.url, "Instagram", "", None, (Asset("photo.jpg", "photo"),))

        with patch.object(pipeline.executor, "prepare", side_effect=prepare) as source:
            a, b = await asyncio.gather(
                pipeline.fetch(POST, scope=CacheScope("group", -9), requester=7),
                pipeline.fetch(POST, scope=CacheScope("business", 8, "business"), requester=8),
            )
        source.assert_awaited_once()
        self.assertIsNotNone(source.await_args.kwargs["reserve"])
        self.assertNotEqual(a.directory, b.directory)
        self.assertFalse((a.directory / "photo.jpg").samefile(b.directory / "photo.jpg"))
        self.assertEqual((b.directory / "photo.jpg").read_bytes(), b"synthetic")

    async def test_live_rotation_requires_fresh_check(self):
        path = self.root / "token"
        path.write_text(TOKEN)
        self.gateway._file = str(path)
        await self.gateway.handle(stream(b"LIMITS\n"), Mock(drain=AsyncMock()))
        self.limits.assert_awaited_once_with("GET /v2/users/me/limits", b"")
        replacement = self.root / "replacement"
        replacement.write_text(TOKEN + "2")
        replacement.replace(path)
        await self.gateway.handle(stream(REEL.encode() + b"\n"), Mock(drain=AsyncMock()))
        self.upstream.assert_not_awaited()
        await self.gateway.handle(stream(b"LIMITS\n"), Mock(drain=AsyncMock()))
        self.assertTrue(self.gateway._token == TOKEN + "2")
        self.upstream.return_value = (200, 0, b"[]")
        await self.gateway.handle(stream(REEL.encode() + b"\n"), Mock(drain=AsyncMock()))
        self.upstream.assert_awaited_once()

    async def test_chat_tools_and_apify_use_separate_routes(self):
        from datetime import datetime, timedelta

        await self.submit(".random 7 7", date=datetime.now().astimezone() + timedelta(seconds=1))
        async with asyncio.timeout(2):
            while not self.send_message.await_count:
                await asyncio.sleep(0.01)
        self.assertEqual(self.send_message.await_args.kwargs["text"], "7")
        self.assertIsNone(self.database.claim())
        await self.submit(REEL, message_id=2)
        self.assertFalse(self.database.claim().cache_scope.apify)
        self.upstream.assert_not_awaited()

    async def fallback(self, url=REEL, **options):
        await self.submit(url, **options)
        job = self.database.claim()
        with patch("worker.server.LocalMedia.prepare", new=AsyncMock(side_effect=MediaError("fixture"))) as normal:
            await self.app.queue._process(job)
        normal.assert_awaited_once()
        return job

    async def test_new_user_ordinary_link_and_billing_fallback(self):
        self.responses[EMBED] = _Response(200, "text/html", embed({"shortcode": CODE, "is_video": True}))
        self.upstream.return_value = (402, 0, b"")
        await self.fallback(sender=300, chat_id=300)
        self.upstream.assert_awaited_once_with(REEL, "reel")

    async def test_bqrl_public_identity_without_manifest_uses_clean_native_route_unpaid(self):
        landing = _Response(
            200,
            "text/html",
            (
                f'<html><head><link rel="canonical" href="{POST}"><meta property="og:url" '
                f'content="{POST}"></head><body></body></html>'
            ).encode(),
        )
        landing.url = POST
        self.responses = {
            SHARE: _Response(302, headers={"Location": POST + "?bqrl=opaque"}),
            POST: landing,
            EMBED: _Response(200, "text/html", b'"contextJSON":null'),
        }
        await self.submit(SHARE)
        job = self.database.claim()
        with patch("worker.server.LocalMedia.prepare", new=AsyncMock(side_effect=MediaError("fixture"))) as normal:
            await self.app.queue._process(job)
        normal.assert_awaited_once()
        self.assertEqual(normal.await_args.args[0].url, POST)
        self.assertEqual([url for url, _ in self.calls], [SHARE, POST, EMBED, POST])
        self.limits.assert_not_awaited()
        self.upstream.assert_not_awaited()
        self.send_video.assert_not_awaited()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
    async def test_public_shell_photo_reserves_once_and_records_exact_late_manifest_before_delivery(self):
        from core.instagram_apify import LIMITS, child_fingerprint

        # Reproduce the 0.5.3 ledger that previously prevented this route
        # from reaching its Actor despite sufficient current account credit.
        observed_limits = limits(0.2966325156, 10)
        start, end, remaining = LIMITS.unpack(billing(observed_limits))
        self.assertEqual(remaining, 470)
        previous = legacy_observed_ledger(start, end)
        self.database.set_state("apify-cycle-v2", json.dumps(previous))
        self.limits.return_value = (200, 0, observed_limits)

        out = self.root / "single.jpg"
        await asyncio.to_thread(
            subprocess.run,
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=64x64",
                "-frames:v",
                "1",
                "-threads",
                "1",
                str(out),
            ],
            check=True,
            timeout=10,
            capture_output=True,
        )
        self.responses = {
            SHARE: _Response(302, headers={"Location": POST + "?bqrl=opaque"}),
            POST: shell_photo_page(),
            EMBED: _Response(200, "text/html", b'"contextJSON":null'),
            CDN_PHOTO: _Response(200, "image/jpeg", out.read_bytes()),
        }
        await self.submit(SHARE)
        job = self.database.claim()

        def observe_cdn(url, **options):
            if url == CDN_PHOTO:
                stored = self.database.get_job(job.id)
                self.assertEqual(stored["source_manifest"], "photo")
                self.assertEqual(stored["source_identity"], child_fingerprint((CODE,)))
            return self._get(url, **options)

        with (
            patch.object(self.http.session, "get", side_effect=observe_cdn),
            patch.object(self.database, "reserve_apify_run", wraps=self.database.reserve_apify_run) as reserve,
            patch.object(
                self.bot,
                "send_photo",
                new=AsyncMock(
                    return_value=SimpleNamespace(message_id=55, photo=[SimpleNamespace(file_id="fixture-photo")])
                ),
            ) as send_photo,
        ):

            async def actor(url, kind):
                reserve.assert_called_once()
                self.assertEqual(reserve.call_args.kwargs["code"], CODE)
                self.assertEqual((url, kind), (POST, "p"))
                self.assertFalse(self.database.get_job(job.id)["source_manifest"])
                ledger = json.loads(
                    self.database.connection.execute("SELECT value FROM state WHERE key='apify-cycle-v2'").fetchone()[0]
                )
                self.assertEqual((ledger["available_cents"], len(ledger["posts"])), (469, 4))
                self.assertEqual({key: ledger["posts"][key] for key in previous["posts"]}, previous["posts"])
                return 200, 0, json.dumps([shell_photo_row()]).encode()

            self.upstream.side_effect = actor
            await self.app.queue._process(job)
            row = self.database.get_job(job.id)
            self.assertEqual(row["status"], "done")
            self.assertEqual(row["source_manifest"], "photo")
            self.assertEqual(row["source_identity"], child_fingerprint((CODE,)))
            send_photo.assert_awaited_once()
        self.limits.assert_awaited_once()
        self.upstream.assert_awaited_once_with(POST, "p")
        self.send_video.assert_not_awaited()
        self.assertEqual([url for url, _ in self.calls], [SHARE, POST, EMBED, POST, CDN_PHOTO])
        for _, options in self.calls:
            self.assertFalse(options["allow_redirects"])
            self.assertNotIn("Cookie", options["headers"])
            self.assertNotIn("Authorization", options["headers"])

    async def test_shell_photo_cannot_admit_video_or_album_and_never_fetches_cover(self):
        self.responses = {POST: shell_photo_page(), EMBED: _Response(200, "text/html", b'"contextJSON":null')}
        self.upstream.return_value = (200, 0, json.dumps([{**shell_photo_row(), "type": "Sidecar"}]).encode())
        job = await self.fallback(POST)
        self.upstream.assert_awaited_once_with(POST, "p")
        self.limits.assert_awaited_once()
        self.assertEqual([url for url, _ in self.calls], [EMBED, POST])
        self.assertFalse(self.database.get_job(job.id)["source_manifest"])
        self.assertNotEqual(self.database.get_job(job.id)["status"], "done")
        self.send_video.assert_not_awaited()

    async def test_shell_photo_respects_budget_and_definitive_source_denial(self):
        for embed_response in (
            _Response(403),
            _Response(302, headers={"Location": "/accounts/login/"}),
            _Response(200, "text/html", b'"contextJSON":null,"requires_login":true'),
            _Response(200, "text/html", b'"contextJSON":null,"is_private":true'),
            _Response(200, "text/html", b'"contextJSON":null,"private":true'),
            _Response(200, "text/html", b'"contextJSON":null,"is_age_restricted":true'),
            _Response(200, "text/html", b'"contextJSON":null,"contextJSON":null'),
            _Response(200, "text/html", embed({"shortcode": CODE, "is_video": True, "is_private": True})),
        ):
            self.responses = {EMBED: embed_response}
            with self.assertRaises(MediaError):
                await Apify(self.http, WorkerSettings()).verify_public(apify_link(POST), allow_image_shell=True)
        for landing in (
            shell_photo_page(canonical=POST.replace(CODE, "Wrong")),
            shell_photo_page(extra='<meta property="og:video" content="https://unit-test.cdninstagram.com/video.mp4">'),
            shell_photo_page(extra="<title>Log in</title>"),
            shell_photo_page(extra='<script>{"is_private":true}</script>'),
            shell_photo_page(extra='<script>{"private":true}</script>'),
            shell_photo_page(extra='<script>{"is_age_restricted":true}</script>'),
        ):
            self.responses = {EMBED: _Response(200, "text/html", b'"contextJSON":null'), POST: landing}
            with self.assertRaises(MediaError):
                await Apify(self.http, WorkerSettings()).verify_public(apify_link(POST), allow_image_shell=True)
        self.responses = {POST: shell_photo_page(), EMBED: _Response(200, "text/html", b'"contextJSON":null')}
        self.limits.return_value = (200, 0, limits(5))
        await self.fallback(POST)
        self.limits.assert_awaited_once()
        self.upstream.assert_not_awaited()

    async def test_login_redirect_stops_before_actor(self):
        self.responses[SHARE] = _Response(302, headers={"Location": "/accounts/login/?opaque=1"})
        await self.fallback(SHARE)
        self.limits.assert_not_awaited()
        self.upstream.assert_not_awaited()

    async def test_private_and_protected_never_reach_actor(self):
        await self.fallback(has_protected_content=True)
        self.assertFalse(self.calls)
        self.upstream.assert_not_awaited()

    async def test_exhausted_budget_never_caches_partial_fallback(self):
        edges = [
            {"node": {"shortcode": code, "is_video": video}} for code, video in [("First", False), ("Second", True)]
        ]
        self.responses[EMBED] = _Response(
            200, "text/html", embed({"shortcode": CODE, "edge_sidecar_to_children": {"count": 2, "edges": edges}})
        )
        self.limits.return_value = (200, 0, limits(5))
        await self.submit(POST)
        job = self.database.claim()

        async def partial(_media, link, directory, *args, **kwargs):
            (directory / "one.jpg").write_bytes(b"\xff\xd8\xff" + bytes(64))
            return MediaBundle(directory, link.url, "Instagram", "", None, (Asset("one.jpg", "photo"),))

        with patch("worker.server.LocalMedia.prepare", new=partial):
            await self.app.queue._process(job)
        row = self.database.get_job(job.id)
        from core.instagram_apify import child_fingerprint

        self.assertEqual(row["source_manifest"], "photo,video")
        self.assertEqual(row["source_identity"], child_fingerprint(("First", "Second")))
        self.assertEqual(row["status"], "queued")
        # A retry cannot charge the actor, but it must still enforce the source
        # evidence, even when preparation switches to the ordinary worker.
        with self.database.connection as db:
            db.execute("UPDATE jobs SET available_at=0 WHERE id=?", (job.id,))
        retry = self.database.claim()
        with patch("worker.server.LocalMedia.prepare", new=partial):
            await self.app.queue._process(retry)
        self.send_video.assert_not_awaited()
        self.assertEqual(self.database.get_job(job.id)["progress"], 0)
        self.limits.assert_awaited_once()
        self.assertNotEqual(self.database.get_job(job.id)["status"], "done")
        self.assertIsNone(self.database.get_cache(job.cache_key))
        self.upstream.assert_not_awaited()

    async def test_failed_limits_or_exhaustion_fall_back(self):
        self.responses[EMBED] = _Response(200, "text/html", embed({"shortcode": CODE, "is_video": True}))
        self.limits.return_value = (200, 0, limits(5))
        await self.fallback()
        self.limits.assert_awaited_once()
        self.upstream.assert_not_awaited()

    async def test_rate_limit_stays_unpaid(self):
        self.responses[EMBED] = _Response(429, headers={"Retry-After": "120"})
        await self.submit(REEL)
        job = self.database.claim()
        with patch("worker.server.LocalMedia.prepare", new=AsyncMock()) as normal:
            await self.app.queue._process(job)
        normal.assert_not_awaited()
        self.assertEqual(self.database.get_job(job.id)["status"], "queued")
        self.upstream.assert_not_awaited()

    async def test_actor_timeout_is_not_replayed(self):
        self.responses[EMBED] = _Response(200, "text/html", embed({"shortcode": CODE, "is_video": True}))
        self.upstream.return_value = (502, 0, b"")
        await self.fallback()
        self.gateway._uncertain_until = 0
        await self.fallback(sender=30, chat_id=30, message_id=2)
        self.upstream.assert_awaited_once()

    async def test_meta_cdn_rate_limit_is_not_an_apify_error(self):
        self.responses[CDN_VIDEO] = _Response(429, headers={"Retry-After": "120"})
        with self.assertRaises(MediaError) as caught:
            await Apify(self.http, self.settings).download(
                CDN_VIDEO, 1000, destination=self.root / "bad.mp4", budget=SimpleNamespace(remaining=1000)
            )
        error = caught.exception
        self.assertEqual((error.code, error.retryable, error.retry_after), ("source_rate_limited", True, 120))
        self.assertFalse((self.root / "bad.mp4").exists())
        self.assertEqual([url for url, _ in self.calls], [CDN_VIDEO])

    async def test_unexpected_content_and_actor_billing_failure_are_terminal(self):
        self.responses[EMBED] = _Response(200, "text/html", embed({"shortcode": CODE, "is_video": True}))
        self.upstream.return_value = (402, 0, b"")
        await self.fallback()
        self.upstream.assert_awaited_once()
        self.send_video.assert_not_awaited()
        self.responses[CDN_VIDEO] = _Response(302, headers={"Location": "https://127.0.0.1/"})
        with self.assertRaises(MediaError):
            await Apify(self.http, self.settings).download(
                CDN_VIDEO, 1000, destination=self.root / "bad.mp4", budget=SimpleNamespace(remaining=1000)
            )
        self.assertFalse((self.root / "bad.mp4").exists())
        self.assertEqual(self.calls[-1][0], CDN_VIDEO)
