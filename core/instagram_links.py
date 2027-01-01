"""Instagram URL identities shared by ingress and media adapters."""

import base64
import binascii
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

HOST = "www.instagram.com"
WEB_HOSTS = {HOST, "instagram.com", "m.instagram.com"}
SHARE_PATH = re.compile(r"/share/(?:(?:p|reels?|tv)/)?[A-Za-z0-9_-]{1,64}/?")
_POST = re.compile(
    r"/(?:(?P<owner>[A-Za-z0-9._]{1,30})/)?(?P<kind>p|reels?|tv)/(?P<code>[A-Za-z0-9_-]{1,64})"
    r"(?P<embed>/embed(?:/captioned)?)?/?"
)
_RESERVED = {
    "accounts",
    "api",
    "challenge",
    "direct",
    "explore",
    "graphql",
    "live",
    "login",
    "oauth",
    "p",
    "reel",
    "reels",
    "s",
    "share",
    "stories",
    "story",
    "tv",
}
_NUMBER = r"[1-9][0-9]{0,24}"
_STORY = re.compile(rf"/stories/([A-Za-z0-9._]{{1,30}})/({_NUMBER})/?")
_HIGHLIGHT_SHARE = re.compile(r"/s/([A-Za-z0-9_-]{1,64}={0,2})/?")
_SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def post_identity(path: str, *, embed: bool = False) -> tuple[str, str] | None:
    match = _POST.fullmatch(path)
    if not match or (match["embed"] and not embed) or (match["owner"] or "").lower() in _RESERVED:
        return None
    return ("reel" if match["kind"] == "reels" else match["kind"], match["code"])


@dataclass(frozen=True)
class StoryTarget:
    owner: str
    highlight_id: str
    media_id: str

    @property
    def path(self) -> str:
        return (
            f"/stories/highlights/{self.highlight_id}/"
            if self.highlight_id
            else f"/stories/{self.owner}/{self.media_id}/"
        )

    @property
    def gallery_url(self) -> str:
        if self.highlight_id and self.media_id:
            # gallery-dl's /s/ extractor selects the item before the album limit.
            share = base64.b64encode(f"highlight:{self.highlight_id}".encode("ascii")).decode("ascii")
            return f"https://{HOST}/s/{share}?story_media_id={self.media_id}"
        return f"https://{HOST}{self.path}"

    @property
    def video_shortcode(self) -> str:
        # yt-dlp reports the selected numeric media ID in shortcode form.
        number, chunks = int(self.media_id or "0"), []
        while number:
            number, index = divmod(number, 64)
            chunks.append(_SHORTCODE_ALPHABET[index])
        return "".join(reversed(chunks))

    def matches_gallery(self, entry: dict) -> bool:
        raw = entry.get("post_url")
        if not isinstance(raw, str):
            return False
        expected = f"/stories/highlights/{self.highlight_id}/" if self.highlight_id else f"/stories/{self.owner}/"
        if raw.lower() != f"https://{HOST}{expected}":
            return False
        if entry.get("type") != ("highlight" if self.highlight_id else "story"):
            return False
        media_id = str(entry.get("media_id", ""))
        return bool(re.fullmatch(_NUMBER, media_id) and (not self.media_id or media_id == self.media_id))


def story_target(path: str, selected: str = "") -> StoryTarget | None:
    if match := _STORY.fullmatch(path):
        owner, media_id = match[1].lower(), match[2]
        if owner == "highlights":
            return StoryTarget("", media_id, selected) if not selected or re.fullmatch(_NUMBER, selected) else None
        return None if owner in _RESERVED or owner == "me" else StoryTarget(owner, "", media_id)
    if match := _HIGHLIGHT_SHARE.fullmatch(path):
        token = match[1].rstrip("=")
        try:
            raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        except (ValueError, binascii.Error):
            return None
        if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != token:
            return None
        text = raw.decode("ascii", errors="replace")
        if (identifier := re.fullmatch(rf"highlight:({_NUMBER})", text)) and (
            not selected or re.fullmatch(_NUMBER, selected)
        ):
            return StoryTarget("", identifier[1], selected)
    return None


def story_from_url(url: str) -> StoryTarget | None:
    parts = urlsplit(url)
    return story_target(parts.path, parse_qs(parts.query).get("story_media_id", [""])[0])
