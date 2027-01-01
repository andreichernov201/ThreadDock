"""Canonical recorded-video inputs for the three fixed public actors."""

import re
from urllib.parse import urlsplit

from core.apify_provider_record import ProviderResponseError, ProviderVideoRecord, parse_provider_record

_YOUTUBE_ID = r"[A-Za-z0-9_-]{11}"
_RUTUBE = re.compile(r"/(video|shorts)/([0-9a-fA-F]{32})/?")
_TWITCH_VOD = re.compile(r"/videos/([1-9][0-9]{0,19})/?")
_TWITCH_CLIP = r"[A-Za-z0-9_-]{1,128}"


def _publication(platform: str, raw: object) -> tuple[str, str] | None:
    if not isinstance(raw, str) or not raw.isascii() or not 1 <= len(raw) <= 512:
        return None
    if any(ord(char) < 33 or ord(char) == 127 for char in raw) or "\\" in raw or "#" in raw:
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme != "https" or parts.fragment or parts.netloc != parts.hostname:
            return None
        host, path = parts.netloc, parts.path
        if platform == "youtube":
            if host in {"www.youtube.com", "youtube.com", "m.youtube.com"}:
                if path == "/watch":
                    match = re.fullmatch(r"v=(" + _YOUTUBE_ID + r")", parts.query)
                else:
                    if "?" in raw:
                        return None
                    match = re.fullmatch(r"/shorts/(" + _YOUTUBE_ID + r")/?", path)
            elif host in {"youtu.be", "www.youtu.be"} and "?" not in raw:
                match = re.fullmatch(r"/(" + _YOUTUBE_ID + r")/?", path)
            else:
                return None
            if match:
                return f"https://www.youtube.com/watch?v={match[1]}", match[1]
        elif platform == "rutube" and "?" not in raw and host in {"rutube.ru", "www.rutube.ru"}:
            if match := _RUTUBE.fullmatch(path):
                identity = match[2].lower()
                return f"https://rutube.ru/{match[1]}/{identity}/", identity
        elif platform == "twitch" and "?" not in raw:
            if host in {"twitch.tv", "www.twitch.tv", "m.twitch.tv"}:
                if match := _TWITCH_VOD.fullmatch(path):
                    return f"https://www.twitch.tv/videos/{match[1]}", "v" + match[1]
                clip = re.fullmatch(r"/[A-Za-z0-9_]{1,64}/clip/(" + _TWITCH_CLIP + r")/?", path)
            elif host == "clips.twitch.tv":
                clip = re.fullmatch(r"/(" + _TWITCH_CLIP + r")/?", path)
            else:
                return None
            if clip and clip[1].lower() not in {"embed", "create"}:
                return f"https://clips.twitch.tv/{clip[1]}", clip[1]
    except (ValueError, TypeError):
        pass
    return None


def recorded_publication(platform: str, raw: object) -> str | None:
    parsed = _publication(platform, raw)
    return parsed[0] if parsed else None


def recorded_publication_id(platform: str, canonical: object) -> str | None:
    parsed = _publication(platform, canonical)
    return parsed[1] if parsed else None


def parse_recorded_video(payload: bytes, platform: str, canonical: str, *, store_id: str) -> ProviderVideoRecord:
    parsed = _publication(platform, canonical)
    if parsed is None:
        raise ProviderResponseError()
    clean, identity = parsed
    media_types = ("video", "clip") if clean.startswith("https://clips.twitch.tv/") else ("video",)

    def publication_matches(raw: object) -> bool:
        other = _publication(platform, raw)
        if not other or other[1] != identity:
            return False
        # The same Rutube ID can use either documented path; Twitch clip and
        # VOD identities inhabit different route families.
        return platform != "twitch" or other[0].startswith("https://clips.twitch.tv/") == clean.startswith(
            "https://clips.twitch.tv/"
        )

    return parse_provider_record(
        payload,
        platform=platform,
        publication_id=identity,
        publication_match=publication_matches,
        store_id=store_id,
        media_types=media_types,
    )
