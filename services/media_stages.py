"""Bounded media stage diagnostics shared by Core and workers."""

import logging
import time
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)
_PROVIDERS = {"instagram_apify", "instagram_cobalt", "instagram_metadata", "gallery", "video_extractor"}
_recent = defaultdict(lambda: deque(maxlen=128))


def provider_stats(stage, elapsed, outcome):
    samples = _recent[stage]
    samples.append((elapsed, outcome == "ok"))
    ordered = sorted(ms for ms, _ in samples)
    count = len(ordered)
    rate = sum(ok for _, ok in samples) / count
    return f"samples={count} success_rate={rate:.3f} p50_ms={ordered[(50 * count - 1) // 100]} p95_ms={ordered[(95 * count - 1) // 100]}"


@contextmanager
def media_stage(stage: str, platform: str) -> Iterator[None]:
    started = time.monotonic()
    outcome = "cancelled"
    try:
        yield
    except Exception:
        outcome = "error"
        raise
    else:
        outcome = "ok"
    finally:
        elapsed = round((time.monotonic() - started) * 1000)
        stats = ""
        if platform == "Instagram" and stage in _PROVIDERS and outcome != "cancelled":
            stats = " " + provider_stats(stage, elapsed, outcome)
        logger.info(
            "media_stage stage=%s platform=%s outcome=%s elapsed_ms=%d%s",
            stage,
            platform,
            outcome,
            elapsed,
            stats,
        )
