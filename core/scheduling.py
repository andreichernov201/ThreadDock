"""Pure scheduling estimates. Hints never confer access or change delivery order."""

import math
from dataclasses import dataclass

# One hard cap across preparation, retry delays and Telegram sends.
DEFAULT_REQUEST_TIMEOUT = 600
MAX_REQUEST_TIMEOUT = 1800
INTERACTIVE_TIMEOUT = 60


def upload_timeout(size: int, remaining: float) -> int:
    # Preserve the normal transport window for small uploads and file_ids.
    # Large multipart requests get 20 s plus 1 s per 256 KiB. aiogram treats
    # zero as unlimited; the enclosing request timer keeps sub-second precision.
    estimate = max(INTERACTIVE_TIMEOUT, 20 + math.ceil(size / (256 * 1024)))
    return max(1, min(estimate, int(remaining)))


@dataclass(frozen=True)
class Estimate:
    cached: bool = False
    duration: float = 0
    pixels: int = 1280 * 720
    fps: float = 30
    codec: str = ""
    size: int = 0
    bandwidth: float = 2_000_000
    items: int = 1
    transcode: bool = False
    interactive: bool = False

    @property
    def cost(self) -> float:
        if self.cached:
            return 0
        transfer = self.size / max(1, self.bandwidth)
        decode = 2 if self.codec in {"vp9", "av1", "hevc"} else 1
        compute = self.duration * self.pixels * self.fps * decode / (1280 * 720 * 30)
        return transfer + self.items + (compute if self.transcode else self.duration / 300)

    @property
    def category(self) -> str:
        if self.cached:
            return "interactive"
        if self.cost >= 30:
            return "heavy"
        return "interactive" if self.interactive else "standard"


@dataclass(frozen=True)
class Candidate:
    identifier: int
    age: float
    estimate: Estimate
    remaining: float | None = None

    def rank(self) -> tuple[int, float, int]:
        # Aged work wins even over repeated urgent or zero-cost arrivals.
        if self.age >= 15:
            return (0, -self.age, self.identifier)
        urgent = self.remaining is not None and self.remaining <= 5
        cost = self.estimate.cost * (0.5 if self.estimate.interactive else 1)
        return (1 if urgent else 2, cost - self.age / 4, self.identifier)
