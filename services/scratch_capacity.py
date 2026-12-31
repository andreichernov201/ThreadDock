"""Byte admission for the Core work/cache volume. All callers share one event loop."""

import shutil
from contextlib import contextmanager

from core import texts as T
from core.errors import MediaError


class ScratchCapacity:
    def __init__(self, floor, reclaim=None):
        self.floor = floor
        self.reclaim = reclaim
        self.pending = 0

    @contextmanager
    def claim(self, directory, size):
        # The free-space reading includes received bytes. Reserve only the rest.
        needed = self.floor + self.pending + size
        if shutil.disk_usage(directory).free < needed:
            if self.reclaim:
                self.reclaim(needed_free=needed)
            if shutil.disk_usage(directory).free < needed:
                raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full", retryable=True)
        self.pending += size
        remaining = size

        def received(count):
            nonlocal remaining
            if not 0 <= count <= remaining:
                raise ValueError("Invalid received byte count")
            remaining -= count
            self.pending -= count

        try:
            yield received
        finally:
            self.pending -= remaining
