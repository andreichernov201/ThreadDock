"""Small bounded windows for the single Core event loop. No dynamic labels."""

import json
import math
from collections import deque

PHASES = ("prepare", "deliver")
QUANTILES = (0.50, 0.95, 0.99)
COUNTERS = ("prepared", "telegram_hits", "retried")
KEY = "queue_metrics_v1"


class PhaseMetrics:
    def __init__(self):
        self.samples = {phase: deque(maxlen=256) for phase in PHASES}
        self.counts = dict.fromkeys(COUNTERS, 0)

    def observe(self, preparing: bool, elapsed: float):
        self.samples["prepare" if preparing else "deliver"].append(elapsed)

    def snapshot(self):
        values = self.counts.copy()
        for phase, window in self.samples.items():
            ordered = sorted(window)
            values[phase + "_samples"] = len(ordered)
            if ordered:
                for q in QUANTILES:
                    values[f"{phase}_{q}"] = ordered[math.ceil(q * len(ordered)) - 1]
        return json.dumps(values, allow_nan=False)


def render(payload):
    try:
        values = json.loads(payload)
    except (TypeError, ValueError, RecursionError):
        return
    if not isinstance(values, dict):
        return
    for name in COUNTERS:
        value = values.get(name)
        if type(value) is int and 0 <= value < 2**63:
            yield f"threaddock_{name}_total {value}"
    for phase in PHASES:
        count = values.get(phase + "_samples")
        if type(count) is int and 0 < count <= 256:
            yield f'threaddock_phase_samples{{phase="{phase}"}} {count}'
            for q in QUANTILES:
                value = values.get(f"{phase}_{q}")
                if type(value) in (float, int) and 0 <= value < 1e9:
                    yield f'threaddock_phase_seconds{{phase="{phase}",quantile="{q}"}} {value:.6f}'
