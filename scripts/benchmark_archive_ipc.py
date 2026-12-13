"""Synthetic Linux IPC and concurrent SQLite write benchmark. No live sources or Telegram."""

import argparse
import asyncio
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from archive.repository import ArchiveRepository
from config import Settings
from scripts.benchmark_ipc import ROOT, measure
from services.media_ipc import RemoteMedia
from storage.database import Database


def percentile(values, p):
    return round(sorted(values)[math.ceil(len(values) * p) - 1], 3)


async def archive_writes(repo, times, delays):
    due = time.perf_counter()
    while True:
        started = time.perf_counter()
        delays.append((started - due) * 1000)
        at = time.time()
        record = repo.ingest(
            owner_id=10,
            connection_id="fixture",
            source_chat_id=30,
            title="Fixture",
            username="",
            telegram_id=len(times) + 1,
            sent_at=at,
            changed_at=at,
            outgoing=False,
            sender_id=30,
            media_group=None,
            payload={
                "body": "synthetic " * 25,
                "media": [],
                "protected": False,
                "reply_to": None,
                "ephemeral": False,
                "temporary_kind": None,
            },
        )
        if not record:
            raise RuntimeError("Missing synthetic record")
        times.append((time.perf_counter() - started) * 1000)
        due = max(due + 0.05, time.perf_counter())
        await asyncio.sleep(due - time.perf_counter())


async def stop(process):
    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()


async def run(directory, runs, slots, compute, threads):
    ipc = directory / "public.sock"
    worker_temp = directory / "scratch"
    worker_temp.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "TMPDIR": str(worker_temp),
        "HOME": str(worker_temp),
        "MEDIA_SLOTS": str(slots),
        "MEDIA_COMPUTE_PROCESSES": str(compute),
        "MEDIA_THREADS": str(threads),
    }
    source = directory / "fixture.mp4"
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1"]
    subprocess.run(
        [
            *ffmpeg,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=1280x720:r=30:d=6",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=6",
            "-threads",
            "1",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(source),
        ],
        env=env,
        check=True,
        timeout=90,
    )
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "worker", "--socket", str(ipc), env=env, cwd=ROOT
    )
    try:
        async with asyncio.timeout(60):
            while not ipc.exists():
                if worker.returncode is not None:
                    raise RuntimeError("No worker")
                await asyncio.sleep(0.05)
        client = RemoteMedia(Settings(token="", data_dir=directory, media_mode="isolated", media_socket=str(ipc)))
        for operation in ("preview", "audio"):
            trial = await measure(worker, client, source, operation, 1, 1)
            if trial["errors"]:
                raise RuntimeError("Warm-up failed")
        with closing(Database(directory / "archive.sqlite3", directory)) as db:
            repo = ArchiveRepository(db)
            repo.ensure_owner(10)
            repo.update_owner(10, {"enabled": True})
            repo.save_connection("fixture", 10, True, {"can_reply": True})
            load = await asyncio.create_subprocess_exec(
                *ffmpeg,
                "-stream_loop",
                "-1",
                "-i",
                str(source),
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-threads:v",
                str(threads),
                "-f",
                "null",
                "-",
                env=env,
            )
            times, delays, rows = [], [], []
            try:
                await asyncio.sleep(0.2)
                writer = asyncio.create_task(archive_writes(repo, times, delays))
                try:
                    for clients in (1, 2, 3):
                        for operation in ("preview", "audio"):
                            row = await measure(worker, client, source, operation, clients, runs)
                            rows.append(row)
                            if load.returncode is not None:
                                raise RuntimeError("Synthetic load stopped prematurely")
                finally:
                    writer.cancel()
                    try:
                        await writer
                    except asyncio.CancelledError:
                        pass
            finally:
                await stop(load)
            if db.connection.execute("SELECT COUNT(*) FROM archive_messages").fetchone()[0] != len(times):
                raise RuntimeError("Archive count mismatch")
            if db.connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Archive integrity check failed")
            return {
                "cpus": len(os.sched_getaffinity(worker.pid)),
                "slots": slots,
                "compute": compute,
                "threads": threads,
                "archive_writes": len(times),
                "ingest_p95_ms": percentile(times, 0.95),
                "ingest_p99_ms": percentile(times, 0.99),
                "loop_delay_p95_ms": percentile(delays, 0.95),
                "loop_delay_p99_ms": percentile(delays, 0.99),
                "results": rows,
            }
    finally:
        await stop(worker)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=10)
    args = parser.parse_args()
    cpus = sorted(os.sched_getaffinity(0))
    if args.runs < 1 or len(cpus) < 8:
        parser.error("Requires eight Linux logical CPUs and positive runs")
    profiles = []
    try:
        for count, slots, compute, threads in ((1, 1, 1, 1), (2, 2, 1, 2), (8, 4, 2, 4)):
            os.sched_setaffinity(0, cpus[:count])
            with tempfile.TemporaryDirectory() as root:
                profiles.append(asyncio.run(run(Path(root), args.runs, slots, compute, threads)))
    finally:
        os.sched_setaffinity(0, cpus)
    print(json.dumps(profiles, indent=2))
    return int(any(row["errors"] for profile in profiles for row in profile["results"]))


if __name__ == "__main__":
    sys.exit(main())
