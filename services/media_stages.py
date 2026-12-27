"""Bounded media stage diagnostics shared by Core and workers."""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)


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
        logger.info(
            "media_stage stage=%s platform=%s outcome=%s elapsed_ms=%d",
            stage,
            platform,
            outcome,
            round((time.monotonic() - started) * 1000),
        )
