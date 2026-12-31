"""Wire contract for a single authorized Apify video artifact."""

import math
import re

CLOCKWORKS_TIKTOK_ACTOR = "S5h7zRLfKFEr8pdj7"  # clockworks/tiktok-video-scraper
APIFY_VIDEO_MAX_BYTES = 2_000_000_000
APIFY_FILE_CHUNK = 64 * 1024
APIFY_FILE_DONE = b"TDAPIFY1\0"  # Written only after complete upstream framing.
APIFY_TICKET = re.compile(r"[a-f0-9]{48}")
APIFY_TICKET_TTL = 300


def file_timeout(size: int) -> int:
    if type(size) is not int or not 12 <= size <= APIFY_VIDEO_MAX_BYTES:
        raise ValueError("Invalid Apify artifact size")
    return min(1800, max(60, 20 + math.ceil(size / (256 * 1024))))
