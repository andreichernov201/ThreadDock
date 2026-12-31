import asyncio
import errno
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from services.processes import process_limits, remove_directory, run_process, worker_environment
from tests.support import DatabaseFixture


class FakeProcess:
    def __init__(self, stdout=b"output", stderr=b"", delay=0, code=0):
        self.returncode = None
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stdout.feed_eof()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()
        self.delay, self.code = delay, code

    async def wait(self):
        await asyncio.sleep(self.delay)
        self.returncode = self.code
        return self.code


class ProcessTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_output_and_exit_status_are_returned(self):
        process = FakeProcess(stderr=b"diagnostic", code=3)
        with patch("services.processes.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            with patch("services.processes.stop_process", AsyncMock()):
                result = await run_process(["program"], timeout=1)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (3, b"output", b"diagnostic"))

    async def test_timeout_stops_process(self):
        process = FakeProcess(delay=60)
        with patch("services.processes.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            with patch("services.processes.stop_process", AsyncMock()) as stop:
                with self.assertRaisesRegex(MediaError, "время"):
                    await run_process(["program"], timeout=0.01)
                stop.assert_awaited_once_with(process)

    async def test_cancellation_stops_process(self):
        process = FakeProcess(delay=60)
        with patch("services.processes.asyncio.create_subprocess_exec", AsyncMock(return_value=process)) as launch:
            with patch("services.processes.stop_process", AsyncMock()) as stop:
                task = asyncio.create_task(run_process(["program"], timeout=60))
                while not launch.called:
                    await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                stop.assert_awaited_once_with(process)

    async def test_repeated_cancellation_keeps_slot_until_spawn_and_reaping_finish(self):
        spawned, pipes_ready, stopping, reaped = (asyncio.Event() for _ in range(4))
        process = FakeProcess(delay=60)

        async def launch(*args, **kwargs):
            spawned.set()
            await pipes_ready.wait()
            return process

        async def stop(child):
            self.assertIs(child, process)
            stopping.set()
            await reaped.wait()

        with (
            process_limits(network=1, compute=1),
            patch("services.processes.asyncio.create_subprocess_exec", side_effect=launch) as start,
            patch("services.processes.stop_process", side_effect=stop) as cleanup,
        ):
            async with asyncio.timeout(3):
                task = asyncio.create_task(run_process(["fixture"], timeout=10, resource="compute"))
                try:
                    await spawned.wait()
                    task.cancel()
                    await asyncio.sleep(0)
                    task.cancel()
                    pipes_ready.set()
                    await stopping.wait()
                    task.cancel()
                    with self.assertRaises(MediaError) as caught:
                        await run_process(["waiting"], timeout=0.03, resource="compute")
                    self.assertEqual(caught.exception.code, "timeout")
                    self.assertFalse(task.done())
                    self.assertEqual(start.await_count, 1)
                finally:
                    pipes_ready.set()
                    reaped.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                cleanup.assert_awaited_once_with(process)

    async def test_output_limit_stops_noisy_process(self):
        process = FakeProcess(stdout=b"x" * 1024)
        with patch("services.processes.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            with patch("services.processes.stop_process", AsyncMock()):
                with self.assertRaisesRegex(MediaError, "большой ответ"):
                    await run_process(["program"], timeout=1, output_limit=100)

    async def test_output_limit_reaps_real_child_with_full_pipe(self):
        command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * (8 * 1024**2))"]
        async with asyncio.timeout(15):
            with self.assertRaises(MediaError) as raised:
                await run_process(command, timeout=10, output_limit=1024)
        self.assertEqual(raised.exception.code, "output_limit")

    async def test_growing_extractor_output_survives_the_idle_window(self):
        process = FakeProcess(delay=0.65)
        sizes = iter(range(0, 100 * 65536, 65536))
        with (
            patch("services.processes.asyncio.create_subprocess_exec", AsyncMock(return_value=process)),
            patch("services.processes.stop_process", AsyncMock()),
            patch("services.processes.directory_size", side_effect=lambda _: next(sizes)),
        ):
            result = await run_process(
                ["program"], timeout=4, progress_timeout=0.4, watch_directory=self.root, max_disk_bytes=10 * 1024**2
            )
        self.assertEqual(result.returncode, 0)

    async def test_stalled_or_rewritten_output_expires_even_if_the_child_is_alive(self):
        process = FakeProcess(delay=60)
        with (
            patch("services.processes.asyncio.create_subprocess_exec", AsyncMock(return_value=process)),
            patch("services.processes.stop_process", AsyncMock()) as stop,
            patch("services.processes.directory_size", side_effect=lambda _: 128 * 1024),
        ):
            async with asyncio.timeout(2):
                with self.assertRaises(MediaError) as caught:
                    await run_process(
                        ["program"],
                        timeout=4,
                        progress_timeout=0.1,
                        watch_directory=self.root,
                        max_disk_bytes=10 * 1024**2,
                    )
                self.assertEqual(caught.exception.code, "timeout")
                stop.assert_awaited_once_with(process)

    async def test_progress_does_not_extend_the_outer_download_limit(self):
        process = FakeProcess(delay=60)
        sizes = iter(range(0, 100 * 65536, 65536))
        with (
            patch("services.processes.asyncio.create_subprocess_exec", AsyncMock(return_value=process)),
            patch("services.processes.stop_process", AsyncMock()) as stop,
            patch("services.processes.directory_size", side_effect=lambda _: next(sizes)),
        ):
            async with asyncio.timeout(2):
                with self.assertRaises(MediaError) as caught:
                    await run_process(
                        ["program"],
                        timeout=0.3,
                        progress_timeout=1,
                        watch_directory=self.root,
                        max_disk_bytes=10 * 1024**2,
                    )
                self.assertEqual(caught.exception.code, "timeout")
                stop.assert_awaited_once_with(process)

    async def test_disk_limit_stops_unknown_length_download(self):
        process = FakeProcess(delay=60)
        (self.root / "part").write_bytes(b"x" * 1024)
        with patch("services.processes.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            with patch("services.processes.stop_process", AsyncMock()):
                with self.assertRaisesRegex(MediaError, "размер"):
                    await run_process(["program"], timeout=1, watch_directory=self.root, max_disk_bytes=100)

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    async def test_timeout_reaps_child_holding_pipes_after_parent_exit(self):
        command = [
            sys.executable,
            "-c",
            "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])",
        ]
        async with asyncio.timeout(2):
            with self.assertRaises(MediaError) as raised:
                await run_process(command, timeout=0.3)
        self.assertEqual(raised.exception.code, "timeout")

    async def test_compute_and_network_slots_are_independent_and_wait_counts_against_timeout(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def fake_run(command, **options):
            if command[0] == "blocked":
                started.set()
                await release.wait()
            return FakeProcess(code=0)

        with (
            process_limits(network=1, compute=1),
            patch("services.processes._run_process", side_effect=fake_run) as run,
        ):
            active = asyncio.create_task(run_process(["blocked"], timeout=2, resource="network"))
            try:
                await asyncio.wait_for(started.wait(), 1)
                await run_process(["probe"], timeout=1, resource="compute")
                with self.assertRaises(MediaError) as raised:
                    await run_process(["waiting"], timeout=0.02, resource="network")
                self.assertEqual(raised.exception.code, "timeout")
                self.assertEqual(run.await_count, 2)
            finally:
                release.set()
                await active
            await run_process(["next"], timeout=1, resource="network")

    async def test_spawn_pressure_is_retryable_and_releases_a_slot(self):
        for pressure, expected in ((errno.ENOMEM, "worker_unavailable"), (errno.ENOSPC, "disk_full")):
            with (
                self.subTest(pressure=pressure),
                process_limits(network=1, compute=1),
                patch(
                    "services.processes.asyncio.create_subprocess_exec", side_effect=OSError(pressure, "test")
                ) as spawn,
            ):
                # Check errno mapping and permit release, not subsecond scheduling latency.
                for attempt in range(1, 3):
                    with self.assertRaises(MediaError) as raised:
                        await run_process(["program"], timeout=5, resource="compute")
                    self.assertEqual(raised.exception.code, expected)
                    self.assertTrue(raised.exception.retryable)
                    self.assertEqual(spawn.await_count, attempt)

    def test_cleanup_rejects_parent_or_outside_directory(self):
        with self.assertRaises(ValueError):
            remove_directory(self.root, self.root)
        with self.assertRaises(ValueError):
            remove_directory(self.root.parent, self.root)

    def test_worker_does_not_inherit_tokens_or_proxy_bypass(self):
        with patch.dict(os.environ, {"BOT_TOKEN": "secret", "NO_PROXY": "*", "HTTPS_PROXY": "http://other"}):
            environment = worker_environment()
        self.assertNotIn("BOT_TOKEN", environment)
        self.assertNotIn("NO_PROXY", environment)
        self.assertNotIn("HTTPS_PROXY", environment)
        self.assertIn("DENO_DIR", environment)
