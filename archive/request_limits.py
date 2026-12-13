"""Bounded, process-local admission for the single Mini App server."""

import math
import time
from collections import OrderedDict
from dataclasses import dataclass


@dataclass
class Budget:
    available: float
    updated: float


class RequestLimits:
    def __init__(self, *, capacity: int, per_minute: int, max_keys: int = 4096):
        self.capacity = capacity
        self.rate = per_minute / 60
        self.max_keys = max_keys
        self.buckets: OrderedDict[int, Budget] = OrderedDict()

    def retry_after(self, key: int) -> int:
        now = time.monotonic()
        bucket = self.buckets.get(key)
        if bucket is None:
            if len(self.buckets) >= self.max_keys:
                oldest = next(iter(self.buckets.values()))
                # Never allow a stream of new identities to evict live limits.
                if now - oldest.updated < self.capacity / self.rate:
                    return 1
                self.buckets.popitem(last=False)
            bucket = self.buckets[key] = Budget(self.capacity, now)
        self.buckets.move_to_end(key)
        bucket.available = min(self.capacity, bucket.available + (now - bucket.updated) * self.rate)
        bucket.updated = now
        if bucket.available < 1:
            return math.ceil((1 - bucket.available) / self.rate)
        bucket.available -= 1
        return 0
