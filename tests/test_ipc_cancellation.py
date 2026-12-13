"""Interrupt a real AAC encode over a Unix socket, then reuse the same single-slot worker."""

import asyncio
import os
import re
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from config import Settings
from core.errors import MediaError
from services.media_ipc import RemoteMedia, media_budget
from services.processes import process_limits
from worker.server import Server
from worker.settings import WorkerSettings

DEADLINE = 3
DURATION = 12


@unittest.skipUnless(
    sys.platform == "linux" and shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires Linux and FFmpeg/ffprobe"
)
class IpcCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_during_encode(self):
        await self.exercise("disconnect")

    async def test_worker_deadline_with_client_still_connected(self):
        await self.exercise("worker")

    async def test_core_budget_during_encode(self):
        await self.exercise("core")

    async def exercise(self, reason):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source = root / "tone.wav"
        with wave.open(str(source), "wb") as stream:
            stream.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
            stream.writeframes((b"\x00\x10" * 50 + b"\x00\xf0" * 50) * (441 * DURATION))

        settings = Settings(token="", data_dir=root, media_mode="isolated", media_socket=str(root / "media.sock"))
        admission = asyncio.BoundedSemaphore(1)
        client = RemoteMedia(settings, admission=admission)
        worker = Server(WorkerSettings(request_timeout=DEADLINE if reason == "worker" else 60, threads=1))
        self.enterContext(process_limits(network=1, compute=1))
        listener = await asyncio.start_unix_server(worker.handle, path=client.socket)
        self.addAsyncCleanup(listener.wait_closed)
        self.addAsyncCleanup(worker.shutdown)
        self.addCleanup(listener.close)

        async def convert():
            if reason == "core":
                async with media_budget(DEADLINE):
                    return await client.extract_audio(source, root)
            return await client.extract_audio(source, root)

        progress = root / "progress"
        encoders = []
        spawn = asyncio.create_subprocess_exec

        async def observe(program, *args, **kwargs):
            if program != worker.settings.ffmpeg:
                return await spawn(program, *args, **kwargs)
            # Pace only the interrupted encode. A tiny WAV would otherwise finish before we can observe it.
            child = await spawn(program, "-re", "-progress", str(progress), "-stats_period", "0.1", *args, **kwargs)
            encoders.append((child, kwargs["cwd"]))
            return child

        with patch.object(asyncio, "create_subprocess_exec", observe):
            started = asyncio.get_running_loop().time()
            request = asyncio.create_task(convert())
            try:
                async with asyncio.timeout(7):
                    while not progress.exists() or not re.search(r"^out_time_us=[1-9]", progress.read_text(), re.M):
                        self.assertFalse(request.done(), "IPC ended before FFmpeg encoded audio")
                        await asyncio.sleep(0.02)

                    [(child, directory)] = encoders
                    self.assertIsNone(child.returncode)
                    self.assertEqual(os.getpgid(child.pid), child.pid)
                    self.assertTrue(admission.locked())
                    self.assertTrue(worker.slot.locked())
                    self.assertEqual(worker.governor.active, 1)
                    self.assertEqual(len(worker.active), 1)
                    [handler] = worker.clients
                    if reason == "disconnect":
                        request.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await request
                    else:
                        await self.check_deadline(request, reason, started)
                    self.assertFalse(admission.locked())
                    await self.check_reaped(worker, handler, child)
                    self.assertEqual(len(encoders), 1)
                    self.assertFalse(directory.exists())
                    self.assertFalse(list(root.glob("*.m4a")))
            finally:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                for process, _ in encoders:
                    if process.returncode is None:
                        process.kill()
                        await asyncio.wait_for(process.wait(), 2)

        async with asyncio.timeout(5):
            result = await client.extract_audio(source, root)
        self.assertGreater(result.path(root).stat().st_size, 12)
        self.assertAlmostEqual(result.duration, DURATION, places=1)
        self.assertFalse(admission.locked())

    async def check_deadline(self, request, reason, started):
        # The worker may close just before Core's timer fires. A worker-only
        # deadline must reach a still-connected client as a transport failure.
        expected = (MediaError, TimeoutError) if reason == "core" else MediaError
        with self.assertRaises(expected) as caught:
            await request
        if isinstance(caught.exception, MediaError):
            self.assertEqual(caught.exception.code, "worker_unavailable")
        self.assertGreaterEqual(asyncio.get_running_loop().time() - started, DEADLINE - 0.1)

    async def check_reaped(self, worker, handler, child):
        # Returning the Core lease alone does not prove that the worker reaped its process.
        _, pending = await asyncio.wait([handler], timeout=2)
        self.assertFalse(pending, "Worker did not finish cleanup")
        handler.result()
        self.assertIsNotNone(child.returncode)
        self.assertLess(child.returncode, 0)
        with self.assertRaises(ProcessLookupError):
            os.killpg(child.pid, 0)
        with self.assertRaises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
        self.assertFalse(worker.active or worker.clients or worker.slot.locked())
        self.assertEqual(worker.governor.active, 0)
