"""Pure admission rules for the paid public-video fallback."""

from core.errors import MediaError
from services.links import LinkError, VideoLink, normalize_url

PROVIDERS = {
    "TikTok": "tiktok",
    "YouTube": "youtube",
    "VK": "vk",
    "Rutube": "rutube",
    "Twitch": "twitch",
    "Pinterest": "pinterest",
    "X": "x",
    "Threads": "threads",
}
FALLBACK_PREFIX = "apify-fallback:"
_FALLBACK_ERRORS = frozenset(
    {
        "unavailable",
        "extractor_failed",
        "format_unavailable",
        "source_temporary",
        "source_blocked",
        "network",
        "empty_response",
        "download_failed",
        "gallery_metadata",
        "no_video",
    }
)


def accepts_fallback(raw: str) -> bool:
    try:
        link = normalize_url(raw)
    except LinkError:
        return False
    if link.platform == "Instagram":
        return fallback_request(link) is not None
    return link.platform in PROVIDERS and not link.is_live


def fallback_request(link: VideoLink):
    from core.apify_provider import provider_request

    provider = "instagramstory" if link.platform == "Instagram" else PROVIDERS.get(link.platform)
    if not provider or link.is_short or link.is_live or link.comment_id:
        return None
    return provider_request(provider, link.url)


def can_fallback(error: MediaError) -> bool:
    # A provider refusal, size limit, privacy/age gate or explicit cooldown is
    # not grounds for making a paid request on another service.
    return error.code in _FALLBACK_ERRORS and error.retry_after is None
