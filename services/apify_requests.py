"""Admission and URL boundaries for an explicitly selected external provider."""

from urllib.parse import urlsplit

from config import Settings
from core.instagram_apify import APIFY_PUBLIC_POST
from core.instagram_links import HOST, SHARE_PATH, post_identity
from core.models import Destination
from services.links import LinkError, VideoLink, normalize_url


def apify_allowed(settings: Settings, destination: Destination) -> bool:
    return (
        settings.media_mode == "isolated"
        and destination.chat_id == destination.requester_id > 0
        and not destination.business_id
        and (settings.apify_enabled or destination.requester_id in settings.apify_allowed_user_ids)
    )


def apify_link(raw: object, *, shares: bool = True) -> VideoLink | None:
    if not isinstance(raw, str):
        return None
    try:
        link = normalize_url(raw)
    except LinkError:
        return None
    if link.platform != "Instagram":
        return None
    parts = urlsplit(link.url)
    if (post := post_identity(parts.path)) and post[0] in {"p", "reel"}:
        path = f"/{post[0]}/{post[1]}/"
    elif shares and SHARE_PATH.fullmatch(parts.path):
        path = parts.path.rstrip("/") + "/"
    else:
        return None
    return VideoLink(f"https://{HOST}{path}", "Instagram")


def post_code(url: str) -> str:
    match = APIFY_PUBLIC_POST.fullmatch(url)
    return match["code"] if match else ""
