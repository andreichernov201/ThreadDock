"""Admission and URL boundaries for an explicitly selected external provider."""

import re
from urllib.parse import urlsplit

from config import Settings
from core.instagram_apify import APIFY_PUBLIC_POST
from core.models import Destination
from services.links import PLATFORM_HOSTS, LinkError, VideoLink, normalize_url

_POST = re.compile(r"/(p|reels?)/([A-Za-z0-9_-]{1,64})/?")
_SHARE = re.compile(r"/share/(?:(?:p|reels?)/)?[A-Za-z0-9_-]{1,16}/?")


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
    if parts.hostname not in PLATFORM_HOSTS["Instagram"]:
        return None
    if match := _POST.fullmatch(parts.path):
        kind = "p" if match[1] == "p" else "reel"
        path = f"/{kind}/{match[2]}/"
    elif shares and _SHARE.fullmatch(parts.path):
        path = parts.path.rstrip("/") + "/"
    else:
        return None
    return VideoLink(f"https://www.instagram.com{path}", "Instagram")


def post_code(url: str) -> str:
    match = APIFY_PUBLIC_POST.fullmatch(url)
    return match["code"] if match else ""
