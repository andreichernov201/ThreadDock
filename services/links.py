"""Извлечение ссылок и проверка поддерживаемых платформ. Без сетевых запросов."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import SplitResult, parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from core import texts as T
from core.instagram_links import HOST as INSTAGRAM_HOST
from core.instagram_links import SHARE_PATH as INSTAGRAM_SHARE_PATH
from core.instagram_links import WEB_HOSTS as INSTAGRAM_WEB_HOSTS
from core.instagram_links import post_identity, story_target

THREADS_HOST = "www.threads.com"
THREADS_POST = re.compile(r"/@([A-Za-z0-9._]{1,30})/post/([A-Za-z0-9_-]{1,64})/?")
THREADS_SHORT = re.compile(r"/t/([A-Za-z0-9_-]{1,64})/?")
TIKTOK_HOST = "www.tiktok.com"
_TIKTOK_MAIN_HOSTS = {TIKTOK_HOST, "tiktok.com", "m.tiktok.com"}
_TIKTOK_SHORT_HOSTS = {"vt.tiktok.com", "vm.tiktok.com"}
_TIKTOK_MIRROR = "www.tiktokv.com"
_TIKTOK_ID = r"[0-9]{1,25}"
_TIKTOK_POST = re.compile(
    rf"/(?:@(?P<owner>[A-Za-z0-9._-]{{0,128}})/)?(?P<kind>video|photo|story|stories)/(?P<id>{_TIKTOK_ID})/?"
)
_TIKTOK_SHARE = re.compile(rf"/share/(video|photo)/({_TIKTOK_ID})/?")
_TIKTOK_VIDEO_ALIAS = re.compile(rf"/(?:v/({_TIKTOK_ID})(?:\.html)?|(?:embed(?:/v2)?|player/v1)/({_TIKTOK_ID}))/?")
_TIKTOK_LIVE = re.compile(r"/(?:@[\w.-]+/live|share/live/\d+|live)(?:/.*)?", re.ASCII)


def _tiktok_short(host: str | None, path: str) -> bool:
    token = r"[A-Za-z0-9_-]{1,128}/?"
    return bool(
        (host in _TIKTOK_SHORT_HOSTS and re.fullmatch("/" + token, path))
        or (host in _TIKTOK_MAIN_HOSTS and re.fullmatch("/t/" + token, path))
    )


class LinkError(ValueError):
    """The link cannot be used for a download."""

    def __init__(self, key: str):
        self.key = key
        super().__init__(T.text(key))


class UrlEntity(Protocol):
    type: str
    offset: int
    length: int
    url: str | None


@dataclass(frozen=True)
class VideoLink:
    url: str
    platform: str

    @property
    def youtube_post_id(self) -> str:
        if self.platform != "YouTube":
            return ""
        match = re.fullmatch(r"/post/([A-Za-z0-9_-]{10,128})/?", urlsplit(self.url).path)
        return match[1] if match else ""

    @property
    def is_short_tiktok(self) -> bool:
        parts = urlsplit(self.url)
        return self.platform == "TikTok" and _tiktok_short(parts.hostname, parts.path)

    @property
    def is_short(self) -> bool:
        if self.is_short_tiktok:
            return True
        parts = urlsplit(self.url)
        if self.platform == "Instagram":
            return INSTAGRAM_SHARE_PATH.fullmatch(parts.path) is not None
        if self.platform == "Threads":
            return bool(THREADS_SHORT.fullmatch(parts.path))
        if self.platform == "Reddit":
            return parts.hostname == "redd.it" or bool(re.fullmatch(r"/r/[^/]+/s/[\w-]+/?", parts.path, re.ASCII))
        return self.platform == "Pinterest" and parts.hostname == "pin.it"

    @property
    def publication_id(self) -> str:
        parts = urlsplit(self.url)
        path = parts.path
        if self.platform == "Threads":
            match = THREADS_POST.fullmatch(path)
            return match[2] if match else ""
        if self.platform == "Instagram":
            post = post_identity(path)
            return post[1] if post else ""
        if self.platform == "TikTok":
            match = _TIKTOK_POST.fullmatch(path)
            return match["id"] if match else ""
        pattern = {
            "Reddit": r"/(?:r/[^/]+/)?comments/([a-z0-9]+)(?:/[^/]+)?/?",
            "Pinterest": r"/pin/(?:[^/]+--)?([0-9]+)/?",
            "Rutube": r"/(?:video|shorts)/([0-9a-f]{32})/",
            "Twitch": (
                r"/([A-Za-z0-9_-]{1,128})" if parts.hostname == "clips.twitch.tv" else r"/videos/([1-9][0-9]{0,19})"
            ),
        }.get(self.platform)
        match = re.fullmatch(pattern, path, re.ASCII) if pattern else None
        return match[1] if match else ""

    @property
    def tiktok_kind(self) -> str:
        if self.platform == "TikTok" and (match := _TIKTOK_POST.fullmatch(urlsplit(self.url).path)):
            return "story" if match["kind"] == "stories" else match["kind"]
        return ""

    def short_target(self, url: str) -> VideoLink | None:
        if self.platform == "Threads":
            alias = THREADS_SHORT.fullmatch(urlsplit(self.url).path)
            target = threads_permalink(url, allow_query=True)
            return target if alias and target and alias[1] == target.publication_id else None
        target = normalize_url(url)
        if target.platform != self.platform:
            raise LinkError("SERVICES_LINKS_UNSUPPORTED_SITE")
        if self.platform == "Instagram" and story_target(urlsplit(target.url).path):
            return target  # The exact Highlight item selector is part of the target identity.
        if target.is_short or not (target.publication_id or target.is_live):
            return None
        # Only publication identifiers and the selected comment survive alias resolution.
        # Unrelated query values from an upstream redirect need not be stored or reused.
        comment = self.comment_id or target.comment_id
        query = urlencode({"comment_id": comment}) if comment else ""
        return VideoLink(urlunsplit(urlsplit(target.url)._replace(query=query)), self.platform)

    @property
    def comment_id(self) -> str:
        if self.platform != "TikTok":
            return ""
        query = parse_qs(urlsplit(self.url).query)
        for key in ("share_comment_id", "comment_id"):
            value = query.get(key, [""])[0]
            if re.fullmatch(r"[0-9]{1,25}", value):
                return value
        return ""

    @property
    def without_comment(self) -> VideoLink:
        parts = urlsplit(self.url)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k not in {"share_comment_id", "comment_id"}]
        return VideoLink(urlunsplit(parts._replace(query=urlencode(query))), self.platform)

    @property
    def is_live(self) -> bool:
        path = urlsplit(self.url).path
        if self.platform == "TikTok":
            return bool(_TIKTOK_LIVE.fullmatch(path))
        if self.platform == "Instagram":
            return bool(re.fullmatch(r"/(?:[\w.]+/)?live(?:/.*)?", path))
        return False

    @property
    def cache_key(self) -> str:
        # Versioned: incompatible rendering changes can safely invalidate old media.
        identity = self.url
        parts = urlsplit(self.url)
        if self.platform == "YouTube":
            video_id = parse_qs(parts.query).get("v", [""])[0]
            short = re.fullmatch(r"/(?:shorts|live)/([\w-]+)/?", parts.path, re.ASCII)
            if self.youtube_post_id:
                identity = "youtube:post:" + self.youtube_post_id
            elif video_id or short:
                identity = "youtube:" + (video_id or short[1])
        if self.platform == "TikTok" and (publication := self.publication_id):
            prefix = "tiktok:story" if self.tiktok_kind == "story" else "tiktok"
            identity = f"{prefix}:{publication}"
        if self.platform in {"Instagram", "Reddit", "Pinterest"} and (publication := self.publication_id):
            identity = f"{self.platform.lower()}:{publication}"
            if self.platform == "Pinterest":
                # Preserve the existing key for the standard publication URL.
                identity = f"https://www.pinterest.com/pin/{publication}/"
        if self.platform == "X":
            match = re.search(r"/status/(\d+)", parts.path)
            if match:
                identity = f"x:{match[1]}"
        if self.comment_id:
            identity += ":comment:" + self.comment_id
        # Earlier short-link manifests omitted the selected comment. Do not
        # reuse their captionless Telegram file_id delivery manifests.
        version = "media-v6:" if self.is_short_tiktok else "media-v5:" if self.platform == "TikTok" else "media-v3:"
        if self.platform == "Instagram" and story_target(parts.path):
            # Old Highlight URLs could silently lose the requested item selector.
            version = "media-v4:"
        return hashlib.sha256((version + identity).encode()).hexdigest()


# Только точные имена: youtube.com.evil.example и произвольные поддомены запрещены.
PLATFORM_HOSTS = {
    "TikTok": _TIKTOK_MAIN_HOSTS | _TIKTOK_SHORT_HOSTS | {_TIKTOK_MIRROR},
    "Instagram": INSTAGRAM_WEB_HOSTS,
    "Threads": {"threads.com", THREADS_HOST, "threads.net", "www.threads.net"},
    "YouTube": {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"},
    "VK": {"vk.com", "www.vk.com", "m.vk.com", "vkvideo.ru", "www.vkvideo.ru", "m.vkvideo.ru"},
    "X": {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"},
    "Vimeo": {"vimeo.com", "www.vimeo.com"},
    "Reddit": {"reddit.com", "www.reddit.com", "old.reddit.com", "m.reddit.com", "redd.it", "v.redd.it"},
    "Pinterest": {"pinterest.com", "www.pinterest.com", "pinterest.ru", "www.pinterest.ru", "pin.it"},
    "Rutube": {"rutube.ru", "www.rutube.ru"},
    "Twitch": {"twitch.tv", "www.twitch.tv", "m.twitch.tv", "clips.twitch.tv"},
}
_URL_PATTERN = re.compile(r"\b(?:https?://|www\.)[^\s<>\"'«»]+", re.IGNORECASE)
# Only selectors used by supported routes may reach the queue, a worker, or
# an upstream extractor. CDN URLs returned by extractors are not publication
# links and do not pass through this filter.
_QUERY_KEYS = {
    "YouTube": {"v", "lb", "t", "start", "end", "clip"},
    "TikTok": {"share_comment_id", "comment_id"},
    "Instagram": {"img_index"},
    "VK": {"z", "w", "oid", "id", "hash", "hd", "list", "access_key", "video", "clip"},
    "Vimeo": {"h"},
}


def threads_url_parts(url: str, *, allow_query: bool = False) -> SplitResult | None:
    """Check first-party URLs from a redirect or anonymous publication document."""
    if (
        not isinstance(url, str)
        or len(url) > 8192
        or "\\" in url
        or any(char.isspace() or ord(char) < 33 or ord(char) == 127 for char in url)
    ):
        return None
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.hostname not in PLATFORM_HOSTS["Threads"]
            or parts.netloc.lower() != parts.hostname
            or parts.fragment
            or (not allow_query and parts.query)
        ):
            return None
        return parts
    except ValueError:
        return None


def threads_permalink(url: str, *, allow_query: bool = False) -> VideoLink | None:
    parts = threads_url_parts(url, allow_query=allow_query)
    if parts is None or not (post := THREADS_POST.fullmatch(parts.path)):
        return None
    return VideoLink(f"https://{THREADS_HOST}/@{post[1].lower()}/post/{post[2]}", "Threads")


def _publication_query(platform: str, query: str) -> list[tuple[str, str]]:
    allowed = _QUERY_KEYS.get(platform, ())
    selected = {}
    for key, value in parse_qsl(query):
        if key not in allowed or key in selected:
            continue
        if platform in {"TikTok", "Instagram"} and not re.fullmatch(r"[0-9]{1,25}", value):
            continue
        if platform == "YouTube" and not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
            continue
        selected[key] = value
    return list(selected.items())


def _tiktok_route(host: str, parts: SplitResult) -> tuple[str, str]:
    path = parts.path
    if _tiktok_short(host, path):
        return (TIKTOK_HOST if host in _TIKTOK_MAIN_HOSTS else host), path
    if host in _TIKTOK_MAIN_HOSTS and _TIKTOK_LIVE.fullmatch(path):
        return host, path  # Preserve explicit live-stream refusal at the entry point.
    if host in _TIKTOK_MAIN_HOSTS and (post := _TIKTOK_POST.fullmatch(path)):
        kind, owner = post["kind"], post["owner"] or ""
        if kind in {"story", "stories"} and not owner:
            raise LinkError("SERVICES_LINKS_PUBLICATION_REQUIRED")
        return TIKTOK_HOST, f"/@{owner}/{kind}/{post['id']}"
    if host not in _TIKTOK_SHORT_HOSTS and (share := _TIKTOK_SHARE.fullmatch(path)):
        return TIKTOK_HOST, f"/@/{share[1]}/{share[2]}"
    if host in _TIKTOK_MAIN_HOSTS:
        if alias := _TIKTOK_VIDEO_ALIAS.fullmatch(path):
            return TIKTOK_HOST, f"/@/video/{alias[1] or alias[2]}"
        if path.rstrip("/") == "/static/profile-video":
            ids = parse_qs(parts.query, keep_blank_values=True).get("id", ())
            if len(ids) == 1 and re.fullmatch(_TIKTOK_ID, ids[0]):
                return TIKTOK_HOST, f"/@/video/{ids[0]}"
    raise LinkError("SERVICES_LINKS_PUBLICATION_REQUIRED")


def _trim_punctuation(url: str) -> str:
    url = url.rstrip(".,!?;:")
    for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
        while url.endswith(closing) and url.count(closing) > url.count(opening):
            url = url[:-1].rstrip(".,!?;:")
    return url


def extract_urls(text: str, entities: Sequence[UrlEntity] = ()) -> list[str]:
    """Возвращает ссылки, в том числе скрытые, без повторов и в порядке появления.

    Telegram задаёт позиции в кодовых единицах UTF-16.
    """
    encoded = text.encode("utf-16-le")
    found: list[tuple[int, str]] = []
    covered: list[tuple[int, int]] = []
    for entity in entities:
        if entity.type not in {"url", "text_link"}:
            continue
        start, end = entity.offset, entity.offset + entity.length
        if start < 0 or end <= start or end * 2 > len(encoded):
            continue
        try:
            visible_url = encoded[start * 2 : end * 2].decode("utf-16-le")
        except UnicodeDecodeError:
            continue
        url = entity.url if entity.type == "text_link" else visible_url
        if url:
            found.append((start, url))
            covered.append((start, end))

    for match in _URL_PATTERN.finditer(text):
        start = len(text[: match.start()].encode("utf-16-le")) // 2
        end = start + len(match.group().encode("utf-16-le")) // 2
        if not any(start < right and end > left for left, right in covered):
            found.append((start, _trim_punctuation(match.group())))

    return list(dict.fromkeys(url for _, url in sorted(found, key=lambda item: item[0])))


def normalize_url(raw_url: str) -> VideoLink:
    """Разрешает известные платформы; DNS и адрес назначения проверяются при соединении."""
    url = raw_url.strip()
    if not url or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        raise LinkError("SERVICES_LINKS_INVALID_CHARACTERS")
    if "\\" in url or len(url) > 8192 or re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|7f)", url, re.IGNORECASE):
        raise LinkError("SERVICES_LINKS_INVALID_URL")
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError as error:
        raise LinkError("SERVICES_LINKS_INVALID_HOST") from error
    if parts.scheme.lower() not in {"http", "https"}:
        raise LinkError("SERVICES_LINKS_WEB_URL_REQUIRED")
    if parts.username is not None or parts.password is not None or port not in {None, 443}:
        raise LinkError("SERVICES_LINKS_CREDENTIALS_OR_PORT")
    platform = next((name for name, hosts in PLATFORM_HOSTS.items() if host in hosts), None)
    if platform is None:
        raise LinkError("SERVICES_LINKS_UNSUPPORTED_SITE")
    if not parts.path.strip("/"):
        raise LinkError("SERVICES_LINKS_PUBLICATION_REQUIRED")
    if platform == "YouTube" and parts.path.rstrip("/") == "/playlist":
        raise LinkError("SERVICES_LINKS_PLAYLIST_UNSUPPORTED")
    query = _publication_query(platform, parts.query)
    if host in {"youtu.be", "www.youtu.be"}:
        video_id = parts.path.strip("/")
        if not re.fullmatch(r"[\w-]+", video_id, flags=re.ASCII):
            raise LinkError("SERVICES_LINKS_INVALID_YOUTUBE_SHORT_URL")
        host, path = "www.youtube.com", "/watch"
        query = [("v", video_id)] + [(key, value) for key, value in query if key != "v"]
    else:
        path = parts.path
    if platform == "TikTok":
        host, path = _tiktok_route(host, parts)
    if platform == "YouTube":
        if host in {"youtube.com", "m.youtube.com", "music.youtube.com"}:
            host = "www.youtube.com"
        query = [(key, value) for key, value in query if key not in {"list", "index"}]
        post = re.fullmatch(r"/post/([A-Za-z0-9_-]{10,128})/?", path)
        legacy = next((value for key, value in query if key == "lb"), "")
        if not post and re.fullmatch(r"/(?:@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)/(?:community|posts)/?", path):
            if re.fullmatch(r"[A-Za-z0-9_-]{10,128}", legacy):
                path = "/post/" + legacy
                post = re.fullmatch(r"/post/([A-Za-z0-9_-]{10,128})", path)
        if post:
            host, path, query = "www.youtube.com", "/post/" + post[1], []
        elif path.startswith("/post/"):
            raise LinkError("SERVICES_LINKS_INVALID_URL")
    if platform == "Instagram":
        if post := post_identity(path, embed=True):
            host = INSTAGRAM_HOST
            canonical = f"/{post[0]}/{post[1]}"
            if path not in {canonical, canonical + "/"}:
                path = canonical + "/"
        elif story := story_target(path):
            selectors = parse_qs(parts.query, keep_blank_values=True).get("story_media_id", [])
            if story.highlight_id and selectors:
                if len(selectors) != 1 or not selectors[0] or (story := story_target(path, selectors[0])) is None:
                    raise LinkError("SERVICES_LINKS_PUBLICATION_REQUIRED")
            host, path = INSTAGRAM_HOST, story.path
            query = [("story_media_id", story.media_id)] if story.highlight_id and story.media_id else []
        elif INSTAGRAM_SHARE_PATH.fullmatch(path):
            host = INSTAGRAM_HOST
        elif path.startswith(("/s/", "/stories/highlights/")) or re.match(r"/stories/[^/]+/[^/]", path):
            raise LinkError("SERVICES_LINKS_PUBLICATION_REQUIRED")
    if platform == "Threads":
        if post := THREADS_POST.fullmatch(path):
            path = f"/@{post[1].lower()}/post/{post[2]}"
        elif short := THREADS_SHORT.fullmatch(path):
            path = "/t/" + short[1]
        else:
            raise LinkError("SERVICES_LINKS_PUBLICATION_REQUIRED")
        host, query = THREADS_HOST, []
    if platform == "Rutube":
        recording = re.fullmatch(r"/(video|shorts)/([0-9a-fA-F]{32})/?", path)
        if not recording:
            raise LinkError("SERVICES_LINKS_PUBLICATION_REQUIRED")
        host, path, query = "rutube.ru", f"/{recording[1]}/{recording[2].lower()}/", []
    if platform == "Twitch":
        # Only archived VODs and standalone clips. A channel can be live and
        # does not identify a single recorded publication.
        vod = re.fullmatch(r"/videos/([1-9][0-9]{0,19})/?", path) if host != "clips.twitch.tv" else None
        clip = re.fullmatch(
            r"/([A-Za-z0-9_-]{1,128})/?"
            if host == "clips.twitch.tv"
            else r"/[A-Za-z0-9_]{1,64}/clip/([A-Za-z0-9_-]{1,128})/?",
            path,
        )
        if vod:
            host, path = "www.twitch.tv", f"/videos/{vod[1]}"
        elif clip and clip[1].lower() not in {"embed", "create"}:
            host, path = "clips.twitch.tv", f"/{clip[1]}"
        else:
            raise LinkError("SERVICES_LINKS_PUBLICATION_REQUIRED")
        query = []
    # Пользовательские HTTP-ссылки повышаем до HTTPS. Фрагмент серверу не нужен.
    return VideoLink(urlunsplit(("https", host, path, urlencode(query), "")), platform)
