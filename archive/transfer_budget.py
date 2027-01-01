"""Time budget for reading and sealing a declared Telegram attachment."""

import math

MIN_TRANSFER_RATE = 64 * 1024
MAX_TRANSFER_SECONDS = 30 * 60


def transfer_seconds(size: int, idle: float = 30.0) -> float:
    # Idle limits time without a byte. A slow but advancing stream gets more
    # time in proportion to its bytes, not its playback duration.
    return min(MAX_TRANSFER_SECONDS, idle + max(size, 0) / MIN_TRANSFER_RATE)


def download_timeout(size: int) -> int:
    return math.ceil(transfer_seconds(size))
