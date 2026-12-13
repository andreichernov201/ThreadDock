"""Private payload for staging_local. All artifacts live in the container's tmpfs."""

import asyncio
import os
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing, suppress
from pathlib import Path

from archive.repository import ArchiveRepository
from config import Settings
from core.errors import MediaError
from core.models import CacheScope, Destination
from scripts.benchmark_archive_ipc import archive_writes, percentile, stop
from scripts.deployment_profiles import PROFILES
from services import media_wire as wire
from services.cookies import private_scope
from services.media_ipc import RemoteMedia, connect
from services.pipeline import MediaPipeline
from storage.database import Database

GROUP = Path("/sys/fs/cgroup")


def budget(profile):
    quota, period = (GROUP / "cpu.max").read_text().split()
    if (
        int(period) <= 0
        or int(quota) != profile.cores * int(period)
        or int((GROUP / "memory.max").read_text()) != profile.ram_mib * 1024**2
        or int((GROUP / "memory.swap.max").read_text()) != 0
        or len(os.sched_getaffinity(0)) < profile.cores
    ):
        raise RuntimeError("Unexpected shared cgroup")
    memory = dict(row.split() for row in (GROUP / "memory.events").read_text().splitlines())
    if int(memory["oom"]) or int(memory["oom_kill"]):
        raise RuntimeError("OOM event")
    return int((GROUP / "memory.peak").read_text())


def fixture(root, nvenc):
    source = root / "synthetic.mp4"
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=3"]
    subprocess.run(
        [
            *ffmpeg,
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-preset",
            "veryfast",
            "-c:a",
            "aac",
            str(source),
        ],
        timeout=20,
        check=True,
    )
    if nvenc:
        subprocess.run(
            [*ffmpeg, "-an", "-frames:v", "24", "-c:v", "h264_nvenc", "-f", "null", "-"], timeout=20, check=True
        )
    return source


async def spawn(root, profile, client):
    offline = client.profile == wire.OFFLINE
    scratch = root / ("preview" if offline else "private" if client.profile else "public")
    scratch.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "PYTHONPATH": str(root),
        "MEDIA_SLOTS": str(profile.slots),
        "MEDIA_COMPUTE_PROCESSES": str(profile.compute),
        "MEDIA_THREADS": str(profile.threads),
        "DOWNLOAD_NETWORK_PROCESSES": str(profile.slots),
    }
    args = [sys.executable, "-B", "-m", "worker", "--socket", client.socket]
    if offline:
        args.append("--offline")
    elif client.profile:
        jar = root / "fixture.empty"
        jar.touch()
        env.update(WORKER_COOKIES_FILE=str(jar), MEDIA_AUTH_PROFILE="fixture")
        args.append("--authorized")
    process = await asyncio.create_subprocess_exec(*args, env=env)
    try:
        async with asyncio.timeout(30):
            while process.returncode is None:
                try:
                    _, writer = await connect(client.socket, uuid.uuid4().hex, client.profile)
                    writer.close()
                    await writer.wait_closed()
                    if Path(f"/proc/{process.pid}/cgroup").read_text() != Path("/proc/self/cgroup").read_text():
                        raise RuntimeError("Worker is outside the expected cgroup")
                    return process
                except (FileNotFoundError, ConnectionRefusedError):
                    await asyncio.sleep(0.05)
            raise RuntimeError("Worker startup failed")
    except BaseException:
        await stop(process)
        raise


async def interrupt(client, scratch, source, shutdown=None):
    """Stop during an ordinary upload, before any FFmpeg process or delivery."""
    attempt = uuid.uuid4().hex
    reader, writer = await connect(client.socket, attempt, client.profile)
    try:
        await wire.send(
            writer,
            attempt,
            "audio",
            {
                "budget_ms": 6000,
                "limits": client.limits,
                "params": {"size": source.stat().st_size},
            },
        )
        while True:
            _, kind, _ = await wire.receive(reader, attempt)
            if kind != "heartbeat":
                break
        if kind != "upload" or not list(scratch.glob("media-*")):
            raise RuntimeError("No active synthetic upload")
        if shutdown:
            await stop(shutdown)
            if shutdown.returncode != 0:
                raise RuntimeError("Worker did not exit gracefully")
    finally:
        writer.transport.abort()
    async with asyncio.timeout(5):
        while list(scratch.glob("media-*")):
            await asyncio.sleep(0.025)


async def exercise(root, profile, source, db):
    settings = Settings(
        token="",
        data_dir=root,
        media_mode="isolated",
        media_socket=str(root / "media.sock"),
        preview_socket=str(root / "preview.sock"),
        media_auth_socket=str(root / "auth.sock"),
        media_auth_profile="fixture",
        cookies_allowed_user_ids=frozenset({20}),
        media_shared_slots=profile.slots,
        min_free_bytes=1,
        max_download_bytes=16 * 1024**2,
    )
    pipeline = MediaPipeline(settings, db, None)
    public = pipeline._remote(CacheScope.user(20))
    private = pipeline._remote(private_scope(settings, Destination(20, 1, 20)))
    preview = RemoteMedia.offline_preview(settings, admission=pipeline.admission)
    repo = ArchiveRepository(db)
    repo.ensure_owner(10)
    repo.update_owner(10, {"enabled": True})
    repo.save_connection("fixture", 10, True, {"can_reply": True})
    elapsed, preview_elapsed, writes, delays, children = [], [], [], [], []

    async def audio(client):
        started = time.monotonic()
        with tempfile.TemporaryDirectory(dir=root) as work:
            asset = await client.extract_audio(source, Path(work))
            if not asset or not asset.path(Path(work)).stat().st_size:
                raise RuntimeError("Missing synthetic output")
        elapsed.append((time.monotonic() - started) * 1000)

    async def render_preview():
        started = time.monotonic()
        if not await preview.preview(source, "video/mp4"):
            raise RuntimeError("Missing WebP preview")
        preview_elapsed.append((time.monotonic() - started) * 1000)

    try:
        for client in (public, private):
            children.append(await spawn(root, profile, client))
        await interrupt(public, root / "public", source)
        await audio(public)
        await interrupt(private, root / "private", source, shutdown=children[-1])
        children.pop()
        try:
            await audio(private)
        except MediaError as fault:
            if fault.code != "worker_unavailable":
                raise
        else:
            raise RuntimeError("Expected failed attempt on stopped worker")
        children.append(await spawn(root, profile, private))
        await audio(private)
        children.append(await spawn(root, profile, preview))
        elapsed.clear()
        writer = asyncio.create_task(archive_writes(repo, writes, delays))
        try:
            async with asyncio.TaskGroup() as jobs:
                for index in range(12):
                    jobs.create_task(audio(private if index % 2 else public))
                    if index % 3 == 0:
                        jobs.create_task(render_preview())
        finally:
            writer.cancel()
            with suppress(asyncio.CancelledError):
                await writer
        if len(writes) < 2 or db.connection.execute("SELECT COUNT(*) FROM archive_messages").fetchone()[0] != len(
            writes
        ):
            raise RuntimeError("Missing archive measurements")
        if db.connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Synthetic archive check failed")
        return {
            "completed": len(elapsed),
            "audio_p95_ms": percentile(elapsed, 0.95),
            "preview_completed": len(preview_elapsed),
            "preview_p95_ms": percentile(preview_elapsed, 0.95),
            "archive_writes": len(writes),
            "ingest_p95_ms": percentile(writes, 0.95),
            "loop_delay_p95_ms": percentile(delays, 0.95),
            "loop_delay_max_ms": round(max(delays), 3),
            "upload_cancelled": True,
            "authorized_stop_and_recovery": True,
        }
    finally:
        await asyncio.gather(*(stop(process) for process in children))
        if any(process.returncode != 0 for process in children):
            raise RuntimeError("Unexpected worker exit")


def run(root, name, nvenc):
    if root != Path("/tmp/stand") or not Path("/.dockerenv").is_file() or os.geteuid() != 10001:
        raise RuntimeError("Use the disposable Docker launcher")
    profile = PROFILES[name]
    budget(profile)
    source = fixture(root, nvenc)

    def cpu_usec():
        return int(dict(row.split() for row in (GROUP / "cpu.stat").read_text().splitlines())["usage_usec"])

    cpu_start = cpu_usec()
    with closing(Database(root / "fixture.sqlite3", root)) as db:
        result = asyncio.run(exercise(root, profile, source, db))
    result.update(
        profile=name,
        nvenc=nvenc,
        shared_peak_bytes=budget(profile),
        cpu_limit=profile.cores,
        ram_mib=profile.ram_mib,
        mixed_cpu_usage_usec=cpu_usec() - cpu_start,
    )
    return result
