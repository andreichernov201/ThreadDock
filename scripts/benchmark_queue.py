"""Compare queue latency with synthetic preparation and Telegram delivery."""

import argparse
import asyncio
import json
import math
import statistics
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace


async def benchmark() -> dict:
    from config import Settings
    from core.models import Asset, Destination, MediaBundle
    from services.jobs import JobQueue
    from storage.database import Database

    class MeasuredDatabase(Database):
        claims = 0

        def claim(self, **kwargs):
            self.claims += 1
            return super().claim(**kwargs)

        def claim_ready(self):
            self.claims += 1
            return super().claim_ready()

    with tempfile.TemporaryDirectory(prefix="threaddock-queue-bench-") as directory:
        root = Path(directory)
        database = MeasuredDatabase(root / "benchmark.sqlite3", root)
        bundle = MediaBundle(
            root, "https://youtu.be/synthetic", "YouTube", "Synthetic", Asset("synthetic.mp4", "video")
        )
        prepared, sent = {}, {}
        changed = asyncio.Event()

        async def fetch(url, *, scope=None):
            await asyncio.sleep(0.005)
            return bundle

        async def deliver(job, _bundle):
            database.status(job.id, "sending")
            await asyncio.sleep(0.005)
            database.delivered_piece(job.id, 0, [job.destination.message_id])
            sent[job.destination.message_id] = time.monotonic()
            changed.set()

        queue = JobQueue(
            Settings("synthetic", data_dir=root, workers=2),
            database,
            SimpleNamespace(using=lambda _: nullcontext(), fetch=fetch, maintain=lambda: None, clean_work=lambda: None),
            SimpleNamespace(permitted=lambda _: True, cached=lambda _: None, deliver=deliver),
        )

        def submit(number: int, chat_id: int) -> None:
            prepared[number] = time.monotonic()
            key = str(number)
            database.enqueue(
                [(key, f"https://youtu.be/synthetic-{key}", key)], Destination(chat_id, number, 1), "video", 200
            )
            if wake := getattr(queue, "wake", None):
                wake()

        async def wait_sent(count: int) -> None:
            async with asyncio.timeout(8):
                while len(sent) < count:
                    await changed.wait()
                    changed.clear()

        def measure(first: int, last: int) -> dict:
            samples = sorted(round((sent[i] - prepared[i]) * 1000, 2) for i in range(first, last + 1))
            return {
                "samples": len(samples),
                "median_ms": statistics.median(samples),
                "p95_ms": samples[math.ceil(len(samples) * 0.95) - 1],
            }

        queue.start()
        try:
            await asyncio.sleep(1.2)
            idle_claims = database.claims
            for index in range(1, 25):
                await asyncio.sleep(0.025 + index % 7 * 0.011)
                submit(index, 1)
                await wait_sent(index)
            for index in range(25, 121):
                submit(index, 1 + index % 8)
            await wait_sent(120)
            for offset in range(8):
                ids = [i for i in sent if i >= 25 and i % 8 == offset]
                if ids != sorted(ids):
                    raise AssertionError("Delivery order changed under load")
            checkpoints = database.connection.execute("SELECT count(*) FROM deliveries").fetchone()[0]
            if checkpoints != 120:
                raise AssertionError("Expected exactly one durable checkpoint per request")
            return {"isolated": measure(1, 24), "burst": measure(25, 120), "idle_claims_1_2s": idle_claims}
        finally:
            await queue.close()
            database.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1])
    sys.path.insert(0, str(parser.parse_args().checkout.resolve()))
    print(json.dumps(asyncio.run(benchmark()), indent=2))
