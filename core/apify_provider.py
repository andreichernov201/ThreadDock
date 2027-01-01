"""Fixed Apify video Actor registry shared by admission and Egress."""

from dataclasses import dataclass

from core.apify_artifact import CLOCKWORKS_TIKTOK_ACTOR
from core.apify_tiktok import tiktok_publication

VIDEO_ACTOR_SECONDS = 120
VIDEO_EXCHANGE_SECONDS = VIDEO_ACTOR_SECONDS + 45


@dataclass(frozen=True)
class ActorSpec:
    actor_id: str
    actor_slug: str
    max_charge_microusd: int
    mode: str
    event_cap_microusd: int | None = None
    memory_mib: int | None = None
    build: str | None = None


@dataclass(frozen=True)
class ProviderRequest:
    provider: str
    publication_id: str
    canonical_url: str
    max_charge_microusd: int


_RECORDED = {
    "youtube": ActorSpec("bamrx68ppJrF5TyOv", "truefetch~youtube-video-downloader", 200_000, "kvs", 160_000, 1024),
    "rutube": ActorSpec("m1BCrWyXz03wr7bVs", "truefetch~rutube-video-downloader", 180_000, "kvs", 140_000, 1024),
    "twitch": ActorSpec("rvDjqbn8PL97q85eU", "agentx~twitch-vod-downloader", 360_000, "kvs", 310_000, 1024),
}
_TIKTOK = ActorSpec(CLOCKWORKS_TIKTOK_ACTOR, "clockworks~tiktok-video-scraper", 10_000, "kvs")


def actor_spec(provider: str) -> ActorSpec | None:
    if provider == "tiktok":
        return _TIKTOK
    if provider in _RECORDED:
        return _RECORDED[provider]
    if provider == "instagramstory":
        from core.apify_instagram_story import (
            STORY_ACTOR_BUILD,
            STORY_ACTOR_ID,
            STORY_ACTOR_MEMORY_MIB,
            STORY_ACTOR_SLUG,
            STORY_MAX_CHARGE_MICROUSD,
        )

        return ActorSpec(
            STORY_ACTOR_ID,
            STORY_ACTOR_SLUG,
            STORY_MAX_CHARGE_MICROUSD,
            "direct",
            memory_mib=STORY_ACTOR_MEMORY_MIB,
            build=STORY_ACTOR_BUILD,
        )
    if provider == "threads":
        from core.apify_threads import (
            THREADS_ACTOR_ID,
            THREADS_ACTOR_MEMORY_MIB,
            THREADS_ACTOR_SLUG,
            THREADS_MAX_CHARGE_MICROUSD,
        )

        return ActorSpec(
            THREADS_ACTOR_ID,
            THREADS_ACTOR_SLUG,
            THREADS_MAX_CHARGE_MICROUSD,
            "direct",
            memory_mib=THREADS_ACTOR_MEMORY_MIB,
        )
    if provider in {"x", "pinterest", "vk"}:
        from core.apify_social import SOCIAL_ACTORS

        actor = SOCIAL_ACTORS[provider]
        return ActorSpec(actor.actor_id, actor.actor_slug, actor.max_charge_microusd, actor.mode)
    return None


def provider_request(provider: str, raw: str) -> ProviderRequest | None:
    """Normalize only the documented single-publication route for this Actor."""
    spec = actor_spec(provider)
    if spec is None:
        return None
    if provider == "tiktok":
        canonical = tiktok_publication(raw)
        publication_id = canonical.rsplit("/", 1)[-1] if canonical else None
    elif provider == "instagramstory":
        from core.apify_instagram_story import canonical_story, story_publication_id

        canonical = canonical_story(raw)
        publication_id = story_publication_id(canonical) if canonical else None
    elif provider == "threads":
        from core.apify_threads import canonical_threads, threads_publication_id

        canonical = canonical_threads(raw)
        publication_id = threads_publication_id(canonical) if canonical else None
    elif provider in _RECORDED:
        from core.apify_recorded import recorded_publication, recorded_publication_id

        canonical = recorded_publication(provider, raw)
        publication_id = recorded_publication_id(provider, canonical) if canonical else None
    else:
        from core.apify_social import canonical_social, social_publication_id

        canonical = canonical_social(provider, raw)
        publication_id = social_publication_id(provider, canonical) if canonical else None
    if not canonical or not publication_id:
        return None
    return ProviderRequest(provider, publication_id, canonical, spec.max_charge_microusd)


def actor_input(request: ProviderRequest) -> dict:
    if request != provider_request(request.provider, request.canonical_url):
        raise ValueError("Invalid Apify publication")
    provider, canonical = request.provider, request.canonical_url
    if provider == "tiktok":
        return {
            "postURLs": [canonical],
            "scrapeRelatedVideos": False,
            "resultsPerPage": 1,
            "shouldDownloadVideos": True,
            "shouldDownloadCovers": False,
            "shouldDownloadSlideshowImages": False,
            "downloadSubtitlesOptions": "NEVER_DOWNLOAD_SUBTITLES",
        }
    if provider == "instagramstory":
        from core.apify_instagram_story import story_actor_input

        return story_actor_input(canonical)
    if provider == "threads":
        from core.apify_threads import threads_actor_input

        return threads_actor_input(canonical)
    if provider in _RECORDED:
        data = {"video_url": canonical, "video_quality": "high"}
        if provider == "youtube":
            data["max_comments"] = 0
        return data
    from core.apify_social import social_actor_input

    return social_actor_input(provider, canonical)


def parse_record(request: ProviderRequest, payload: bytes, *, store_id: str):
    if request.provider == "tiktok":
        from core.apify_tiktok import parse_tiktok_video

        return parse_tiktok_video(payload, request.canonical_url, store_id=store_id)
    if request.provider in _RECORDED:
        from core.apify_recorded import parse_recorded_video

        return parse_recorded_video(payload, request.provider, request.canonical_url, store_id=store_id)
    if request.provider == "vk":
        from core.apify_social import parse_vk_record

        return parse_vk_record(payload, request.canonical_url, store_id=store_id)
    raise ValueError("Invalid Apify video provider")


def parse_direct(request: ProviderRequest, payload: bytes):
    if request.provider == "instagramstory":
        from core.apify_instagram_story import parse_story_direct

        return parse_story_direct(payload, request.canonical_url)
    if request.provider == "threads":
        from core.apify_threads import parse_threads_direct

        return parse_threads_direct(payload, request.canonical_url)
    if request.provider not in {"x", "pinterest"}:
        raise ValueError("Invalid Apify direct provider")
    from core.apify_social import parse_social_direct

    return parse_social_direct(payload, request.provider, request.canonical_url)
