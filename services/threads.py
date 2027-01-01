"""Anonymous Threads permalink resolution and explicitly published attachments."""

from __future__ import annotations

import asyncio
import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from core import texts as T
from core.errors import MediaError
from services.links import THREADS_SHORT, VideoLink, threads_permalink, threads_url_parts

_METADATA_LIMIT = 1024**2
_AP_TYPES = {"application/activity+json", "application/ld+json"}
_AP_CONTEXT = "https://www.w3.org/ns/activitystreams"
_AP_ACCEPT = f'application/activity+json, application/ld+json; profile="{_AP_CONTEXT}", text/html;q=0.8'
_AP_POST = re.compile(r"/ap/users/[A-Za-z0-9._]{1,30}/post/[0-9]{1,24}/?")
_CDN_SUFFIXES = {"cdninstagram.com", "fbcdn.net"}
_IMAGE_FORMATS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/avif": "avif"}
_VIDEO_FORMATS = {"video/mp4": "mp4", "video/webm": "webm"}


def _unavailable() -> MediaError:
    return MediaError(T.SERVICES_YTDLP_UNAVAILABLE, code="unavailable")


def _metadata_error() -> MediaError:
    return MediaError(T.SERVICES_YTDLP_DOWNLOAD_FAILED, code="gallery_metadata")


def _not_public() -> MediaError:
    return MediaError(T.DOWNLOAD_UNAVAILABLE, code="permission_revoked")


async def resolve_threads_short(http, link: VideoLink) -> VideoLink:
    short = THREADS_SHORT.fullmatch(urlsplit(link.url).path)
    if not short or threads_url_parts(link.url) is None:
        return link

    def allowed(url: str) -> bool:
        if link.short_target(url):
            return True
        parts = threads_url_parts(url)
        if parts is None:
            return False
        return parts.path.rstrip("/") == f"/t/{short[1]}" and bool(THREADS_SHORT.fullmatch(parts.path))

    try:
        # The permalink is recognized at the redirect boundary, before its
        # tracking query could be sent back to Threads or any other service.
        async with asyncio.timeout(3):
            target = await http.resolve(link.url, lambda url: link.short_target(url) is not None, allowed=allowed)
        return link.short_target(target) or link
    except MediaError as error:
        if error.code == "source_rate_limited" or error.retry_after is not None:
            raise
    except TimeoutError:
        pass
    return link


def threads_cdn(url: str) -> bool:
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 8192
        or "\\" in url
        or any(char.isspace() or ord(char) < 33 or ord(char) == 127 for char in url)
    ):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (
            parts.scheme == "https"
            and parts.netloc.lower() == host
            and not parts.fragment
            and bool(parts.path.strip("/"))
            and any(host == suffix or host.endswith("." + suffix) for suffix in _CDN_SUFFIXES)
        )
    except ValueError:
        return False


def _unique_pairs(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _json(value: str | bytes):
    return json.loads(value, object_pairs_hook=_unique_pairs)


def _standard_type(value, kind: str) -> bool:
    return value in (kind, f"https://schema.org/{kind}", f"http://schema.org/{kind}")


def _schema_posts(value):
    """Support inline Schema.org context and top-level graph, without fetching linked contexts."""
    if not isinstance(value, dict) or value.get("@context") not in ("https://schema.org", "http://schema.org"):
        return ()
    graph = value.get("@graph")
    return graph if isinstance(graph, list) else (value,)


class _Head(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inside = False
        self.closed = False
        self.json_ld: list[str] = []
        self._script: str | None = None
        self.canonicals: list[str | None] = []
        self.alternates: list[str | None] = []

    def handle_starttag(self, tag, attrs):
        if tag == "head" and not self.closed:
            self.inside = True
        if not self.inside:
            return
        values = dict(attrs)
        if tag == "script" and len(values) == len(attrs) and values.get("type") == "application/ld+json":
            self._script = ""
        if tag != "link" or len(values) != len(attrs):
            return
        rel = (values.get("rel") or "").lower().split()
        if "canonical" in rel:
            self.canonicals.append(values.get("href"))
        if "alternate" in rel and (values.get("type") or "").split(";", 1)[0].strip().lower() in _AP_TYPES:
            self.alternates.append(values.get("href"))

    def handle_data(self, data):
        if self._script is not None:
            self._script += data

    def handle_endtag(self, tag):
        if tag == "script" and self._script is not None:
            self.json_ld.append(self._script)
            self._script = None
        if tag == "head" and self.inside:
            self.closed = True
            self.inside = False


def _ap_path(url: str) -> str:
    parts = threads_url_parts(url)
    return parts.path.rstrip("/") if parts and _AP_POST.fullmatch(parts.path) else ""


def _source_entry(url, kind, mime, title, *, require_mime=False):
    if not threads_cdn(url):
        raise _metadata_error()
    if mime is None and not require_mime:
        mime = "image/jpeg" if kind == "image" else "video/mp4"
    formats = _IMAGE_FORMATS if kind == "image" else _VIDEO_FORMATS
    if not isinstance(mime, str) or not (extension := formats.get(mime)):
        raise _metadata_error()
    return url, {"type": kind, "extension": extension, "title": title}


def _album(value, maximum: int) -> list:
    if isinstance(value, dict) and set(value) == {"@list"}:
        value = value["@list"]
        if not isinstance(value, list):
            raise _metadata_error()
    elif isinstance(value, dict):
        value = [value]
    else:
        # Plain JSON-LD arrays are unordered, so do not claim they're albums.
        raise _metadata_error()
    _check_count(value, maximum)
    return value


def _check_count(items: list, maximum: int) -> None:
    if not items:
        raise _unavailable()
    if len(items) > maximum:
        raise MediaError(T.SERVICES_TIKTOK_TOO_MANY_PHOTOS, code="photo_count")


def _schema_entries(post: dict, maximum: int) -> list[tuple[str, dict]]:
    if post.get("isAccessibleForFree") is False:
        raise _not_public()
    media = post.get("sharedContent")
    if media is None:
        raise _unavailable()
    title = post.get("headline")
    title = title[:500] if isinstance(title, str) else "Threads"
    result = []
    for item in _album(media, maximum):
        if not isinstance(item, dict):
            raise _metadata_error()
        if item.get("isAccessibleForFree") is False:
            raise _not_public()
        kind = next(
            (
                kind
                for name, kind in (("ImageObject", "image"), ("VideoObject", "video"))
                if _standard_type(item.get("@type"), name)
            ),
            None,
        )
        if kind is None:
            raise _metadata_error()
        result.append(_source_entry(item.get("contentUrl"), kind, item.get("encodingFormat"), title))
    return result


def _ap_entries(body: bytes, link: VideoLink, maximum: int, expected_path: str = "") -> list[tuple[str, dict]]:
    note = _json(body)
    if not isinstance(note, dict):
        raise _metadata_error()
    context = note.get("@context")
    if context != _AP_CONTEXT and not (
        isinstance(context, list) and context and context[0] == _AP_CONTEXT and all(isinstance(v, str) for v in context)
    ):
        raise _metadata_error()
    path = _ap_path(note.get("id"))
    if note.get("type") != "Note" or not path or (expected_path and path != expected_path):
        raise _metadata_error()
    if threads_permalink(note.get("url")) != link:
        raise _metadata_error()
    audience = note.get("to")
    if audience != f"{_AP_CONTEXT}#Public" and not (isinstance(audience, list) and f"{_AP_CONTEXT}#Public" in audience):
        raise _not_public()
    media = note.get("attachment", [])
    if isinstance(media, dict):
        media = [media]
    if not isinstance(media, list):
        raise _metadata_error()
    _check_count(media, maximum)
    result = []
    for item in media:
        if not isinstance(item, dict) or item.get("type") not in ("Image", "Video", "Document"):
            raise _metadata_error()
        value = item.get("url")
        mime = item.get("mediaType")
        if isinstance(value, dict) and value.get("type") == "Link":
            mime = value.get("mediaType", mime)
            value = value.get("href")
        if not isinstance(mime, str) or "/" not in mime:
            raise _metadata_error()
        kind = mime.split("/", 1)[0]
        if kind not in ("image", "video") or item["type"] not in (kind.title(), "Document"):
            raise _metadata_error()
        result.append(_source_entry(value, kind, mime, "Threads", require_mime=True))
    return result


def _html_metadata(body: bytes, link: VideoLink, maximum: int) -> tuple[list[tuple[str, dict]], str]:
    head = _Head()
    head.feed(body.decode("utf-8", errors="replace"))
    head.close()
    if not head.closed:
        raise _unavailable()
    if head.canonicals and [threads_permalink(url) for url in head.canonicals] != [link]:
        raise _not_public()
    matches = [
        post
        for data in head.json_ld
        for post in _schema_posts(_json(data))
        if isinstance(post, dict)
        and _standard_type(post.get("@type"), "SocialMediaPosting")
        and threads_permalink(post.get("url")) == link
    ]
    if len(matches) > 1:
        raise _metadata_error()
    if matches:
        return _schema_entries(matches[0], maximum), ""
    # No guessing of ActivityPub IDs, account traversal or external oEmbed.
    if len(head.alternates) == 1 and _ap_path(head.alternates[0]):
        return [], head.alternates[0]
    raise _unavailable()


class ThreadsSource:
    def __init__(self, http, maximum: int):
        self.http = http
        self.maximum = maximum

    async def entries(self, link: VideoLink) -> list[tuple[str, dict]]:
        if not self.http or not link.publication_id or threads_permalink(link.url) != link:
            raise _unavailable()

        def permalink(url):
            return threads_permalink(url) == link

        try:
            async with asyncio.timeout(5):
                result = await self.http.get(link.url, _METADATA_LIMIT, allowed=permalink, accept=_AP_ACCEPT)
                if result.content_type in _AP_TYPES:
                    return _ap_entries(result.body, link, self.maximum)
                if result.content_type != "text/html":
                    raise _unavailable()
                entries, alternate = _html_metadata(result.body, link, self.maximum)
                if not alternate:
                    return entries
                path = _ap_path(alternate)
                result = await self.http.get(
                    alternate, _METADATA_LIMIT, allowed=lambda url: _ap_path(url) == path, accept=_AP_ACCEPT
                )
                if result.content_type not in _AP_TYPES:
                    raise _unavailable()
                return _ap_entries(result.body, link, self.maximum, expected_path=path)
        except (ValueError, RecursionError) as error:
            raise _metadata_error() from error
        except TimeoutError as error:
            raise MediaError(T.SERVICES_HTTP_SOURCE_UNAVAILABLE, code="network", retryable=True) from error
        except MediaError as error:
            if error.code == "file_too_large":
                raise _unavailable() from error
            raise

    async def fetch(self, url, limit, *, destination, budget):
        return await self.http.get(url, limit, destination=destination, budget=budget, allowed=threads_cdn)
