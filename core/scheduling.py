"""Pure scheduling estimates. Hints never confer access or change delivery order."""

from dataclasses import dataclass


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
