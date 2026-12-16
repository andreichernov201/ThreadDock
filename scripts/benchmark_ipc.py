"""Linux-only synthetic IPC benchmark. No Telegram, network, dotenv or production data."""

import argparse
import asyncio
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import Settings  # noqa: E402
from services.media_ipc import RemoteMedia  # noqa: E402

PAGE = os.sysconf("SC_PAGE_SIZE") if sys.platform.startswith("linux") else 0


def tree_rss(pid: int) -> int:
    """Sample RSS across the worker and its children. Shared pages can count twice."""
    root = Path("/proc") / str(pid)
    try:
        resident = int((root / "statm").read_text().split()[1]) * PAGE
        children = (root / "task" / str(pid) / "children").read_text().split()
    except (FileNotFoundError, ProcessLookupError):
        return 0
    return resident + sum(tree_rss(int(child)) for child in children)


async def measure(worker, client, source: Path, operation: str, clients: int, runs: int) -> dict:
    samples = []
    errors = Counter()
    peak = tree_rss(worker.pid)

    async def monitor():
        nonlocal peak
        while True:
            peak = max(peak, tree_rss(worker.pid))
            await asyncio.sleep(0.01)

    async def consume():
        for _ in range(runs):
            started = time.perf_counter()
            try:
                if operation == "preview":
                    if not await client.preview(source, "video/mp4"):
                        raise ValueError
                else:
                    with tempfile.TemporaryDirectory(dir=source.parent) as tmp:
                        asset = await client.extract_audio(source, Path(tmp))
                        if not asset or abs(asset.duration - 6) > 0.2 or not asset.path(Path(tmp)).stat().st_size:
                            raise ValueError
            except Exception as error:
                errors[type(error).__name__] += 1
            else:
                samples.append((time.perf_counter() - started) * 1000)

    watcher = asyncio.create_task(monitor())
    started = time.perf_counter()
    try:
        await asyncio.gather(*(consume() for _ in range(clients)))
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
    elapsed = time.perf_counter() - started
    samples.sort()

    def percentile(p):
        return round(samples[math.ceil(len(samples) * p) - 1], 1) if samples else None

    return {
        "operation": operation,
        "clients": clients,
        "ok": len(samples),
        "errors": dict(errors),
        "p50_ms": percentile(0.50),
        "p95_ms": percentile(0.95),
        "ok_per_second": round(len(samples) / elapsed, 2),
        "peak_worker_tree_rss_mib": round(peak / 1024**2, 1),
    }


async def benchmark(directory: Path, runs: int) -> dict:
    path = directory / "public.sock"
    source = directory / "fixture.mp4"
    env = {"PATH": os.environ["PATH"], "TMPDIR": str(directory), "HOME": str(directory)}
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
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
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "worker", "--socket", str(path), env=env, cwd=ROOT
    )
    try:
        async with asyncio.timeout(60):
            while not path.exists():
                if process.returncode is not None:
                    raise RuntimeError("Worker failed to start")
                await asyncio.sleep(0.05)
        client = RemoteMedia(Settings(token="", data_dir=directory, media_mode="isolated", media_socket=str(path)))
        rows = []
        for operation in ("preview", "audio"):
            warmup = await measure(process, client, source, operation, 1, 1)
            if warmup["errors"] or not warmup["peak_worker_tree_rss_mib"]:
                raise RuntimeError("Warm-up or RSS sampling failed")
            for clients in (1, 2, 3):
                rows.append(await measure(process, client, source, operation, clients, runs))
        return {
            "cpu_affinity_count": len(os.sched_getaffinity(process.pid)),
            "input_bytes": source.stat().st_size,
            "runs_per_client": runs,
            "results": rows,
        }
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except TimeoutError:
                process.kill()
                await process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20, help="Measured calls per client and operation (default 20)")
    parser.add_argument("--all-cpus", action="store_true", help="Keep inherited CPU affinity instead of using one CPU")
    args = parser.parse_args()
    if not PAGE or args.runs < 1:
        parser.error("Requires Linux with procfs and a positive number of runs")
    if not args.all_cpus:
        os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
    with tempfile.TemporaryDirectory() as tmp:
        result = asyncio.run(benchmark(Path(tmp), args.runs))
    print(json.dumps(result, indent=2))
    return int(any(row["errors"] for row in result["results"]))


if __name__ == "__main__":
    sys.exit(main())
