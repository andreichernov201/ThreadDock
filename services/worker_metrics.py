"""A small, rolling public-worker snapshot for the local operator collector."""

import asyncio
import json
import logging
import os
import tempfile
import time
from collections import Counter, defaultdict, deque
from pathlib import Path

SNAPSHOT = Path("/tmp/threaddock-media-metrics.json")
STAGES = frozenset(
    {
        "worker_queue",
        "classify",
        "instagram_apify",
        "instagram_metadata",
        "tiktok_direct",
        "tiktok_player",
        "gallery",
        "video_extractor",
        "file_download",
        "video_prepare",
        "ffprobe",
        "remux",
        "verify_packets",
        "decode",
        "transcode",
        "network_process",
    }
)
ROUTES = {"node_fetch", "remote_render"}
REASONS = {"ok", "busy", "disconnected", "invalid", "budget", "slower", "timeout", "fallback", "no_node", "cancelled"}
WINDOW = 128


class WorkerMetrics(logging.Handler):
    def __init__(self):
        super().__init__()
        self.stages = defaultdict(lambda: deque(maxlen=WINDOW))
        self.routes = deque(maxlen=WINDOW)

    def emit(self, record):
        # Only known stage labels and numbers leave the worker. Source URLs,
        # job IDs, raw exceptions and arbitrary log fields are discarded.
        message = record.getMessage()
        if not message.startswith("media_stage ") or len(message) > 1024:
            return
        fields = dict(piece.split("=", 1) for piece in message.split()[1:] if "=" in piece)
        stage, outcome = fields.get("stage"), fields.get("outcome")
        if stage in ROUTES:
            if outcome in REASONS:
                self.routes.append((stage, outcome))
            return
        elapsed = fields.get("elapsed_ms", "")
        if stage in STAGES and elapsed.isascii() and elapsed.isdecimal() and len(elapsed) <= 8:
            if outcome not in {"cancelled", "canceled"}:
                self.stages[stage].append((int(elapsed), outcome in {"ok", None}))

    def snapshot(self, nodes=None):
        stage_stats = {}
        for stage, samples in self.stages.items():
            ordered = sorted(elapsed for elapsed, _ in samples)
            count = len(ordered)
            stage_stats[stage] = [
                sum(ok for _, ok in samples),
                sum(not ok for _, ok in samples),
                ordered[(50 * count - 1) // 100],
                ordered[(95 * count - 1) // 100],
            ]
        routes = Counter(f"{stage}:{outcome}" for stage, outcome in self.routes)
        result = {"timestamp": int(time.time()), "stages": stage_stats, "routes": routes}
        if nodes is not None:
            result["pc"] = [
                sum(not peer.at_eof() and not stream.is_closing() for peer, stream in nodes.idle),
                getattr(nodes, "active", 0),
            ]
        return result

    async def publish(self, nodes=None):
        while True:
            try:
                fd, name = tempfile.mkstemp(prefix=".threaddock-metrics-", dir=SNAPSHOT.parent)
                try:
                    with os.fdopen(fd, "w", encoding="ascii") as output:
                        with self.lock:
                            json.dump(self.snapshot(nodes), output, separators=(",", ":"))
                    os.replace(name, SNAPSHOT)
                finally:
                    Path(name).unlink(missing_ok=True)
            except OSError:
                # A failed telemetry write cannot stop media work. A stale
                # snapshot is rejected by the host collector.
                pass
            await asyncio.sleep(10)
