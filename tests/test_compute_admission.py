import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from config import Settings
from core.scheduling import Estimate
from services.media import MediaInfo, MediaTools
from services.processes import ComputeSlots
from services.quality import Strategy

HEAVY = Estimate(duration=3600, transcode=True)
LIGHT = Estimate(duration=1, transcode=True)


class ComputeAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def order(self, items, *, wait=0):
        queue = ComputeSlots(1)
        order = []

        async def submit(index, estimate, timeout):
            async with queue.permit(estimate, timeout):
                order.append(index)

        async with queue.permit(LIGHT, 60):
            pending = [asyncio.create_task(submit(i, *item)) for i, item in enumerate(items)]
            await asyncio.sleep(0)
            for item in queue.waiting:
                item.entered -= wait
        async with asyncio.timeout(2):
            await asyncio.gather(*pending)
        return order

    async def test_short_jobs_pass_at_most_three_times_then_fifo_cooldown(self):
        order = await self.order([(HEAVY, 60), (HEAVY, 60)] + [(LIGHT, 60)] * 6)
        self.assertEqual(order, [2, 3, 4, 0, 1, 5, 6, 7])

    async def test_aged_jobs_and_urgent_deadlines(self):
        self.assertEqual(await self.order([(HEAVY, 60), (LIGHT, 17)], wait=16), [0, 1])
        self.assertEqual(await self.order([(LIGHT, 60), (HEAVY, 4)]), [1, 0])

    async def test_late_short_arrival_waits_for_running_encode_but_passes_queued_heavy(self):
        slots = ComputeSlots(1)
        running = asyncio.Event()
        release = asyncio.Event()
        order = []

        async def render(name, cost):
            async with slots.permit(cost, 60):
                order.append(name)
                if name == "running":
                    running.set()
                    await release.wait()

        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            group.create_task(render("running", HEAVY))
            await running.wait()
            group.create_task(render("heavy", HEAVY))
            await asyncio.sleep(0)
            group.create_task(render("short", LIGHT))
            await asyncio.sleep(0)
            self.assertEqual((order, len(slots.waiting)), (["running"], 2))
            release.set()
        self.assertEqual(order, ["running", "short", "heavy"])
        self.assertEqual((slots.free, slots.waiting), (1, []))

    async def test_cancel_before_and_immediately_after_grant(self):
        queue = ComputeSlots(1)

        async def submit():
            async with queue.permit(HEAVY, 60):
                self.fail("cancelled job started")

        async with queue.permit(LIGHT, 60):
            waiting = asyncio.create_task(submit())
            next_up = asyncio.create_task(submit())
            await asyncio.sleep(0)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
        next_up.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await next_up
        self.assertEqual((queue.free, queue.waiting), (1, []))

    async def test_render_uses_actual_probe_metadata_and_fast_only_for_costly_auto_encode(self):
        tools = MediaTools(Settings(token=""))
        info = MediaInfo(120, 1920, 1080, "vp9", "", frame_rate=60)
        tools.encoder_threads = 1
        with patch.object(tools, "ffmpeg", new_callable=AsyncMock) as render:
            await tools._render_video(Path("in"), Path("out"), Path("."), info, fit=False, fraction=0.9)
        self.assertEqual(
            render.call_args.kwargs["estimate"],
            Estimate(duration=120, pixels=1920 * 1080, fps=60, codec="vp9", transcode=True),
        )
        self.assertIn("superfast", render.call_args.args[0])
        copy = MediaInfo(120, 1920, 1080, "h264", "", "yuv420p", frame_rate=60)
        self.assertIn("copy", tools._transcode_options(copy, False, 0.9, False))
        tools.strategy = Strategy.MAXIMUM
        self.assertIn("medium", tools._transcode_options(info, False, 0.9, False))
