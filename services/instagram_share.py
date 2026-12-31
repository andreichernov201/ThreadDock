"""Resolve opaque Instagram share links to an ordinary first-party permalink."""

import asyncio
import re
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from core.errors import MediaError
from services.links import PLATFORM_HOSTS, VideoLink

_HOSTS = PLATFORM_HOSTS["Instagram"]
_POST = re.compile(r"/(?:(?P<owner>[A-Za-z0-9._]+)/)?(?P<kind>p|reels?)/(?P<code>[A-Za-z0-9_-]{1,64})/?")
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
    "share",
    "stories",
    "story",
    "tv",
}
_SHARE = re.compile(r"/share/(?:(?:p|reels?)/)?[A-Za-z0-9_-]{1,64}/?")
_TRACKING = {"igsh", "igshid", "fbclid", "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"}
_METADATA_LIMIT = 1024**2


def first_party_parts(url: str, *, tracking=False, terminal_redirect=False):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.hostname not in _HOSTS
            or parts.netloc.lower() != parts.hostname
            or parts.fragment
            or any(ord(char) < 33 for char in url)
        ):
            return None
        if parts.query:
            pairs = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=16)
            keys = [key for key, _ in pairs]
            # avpt is opaque, not a tracking key. Recognize it exclusively on
            # terminal redirect candidates, where it is discarded before an
            # independent anonymous public proof. Never follow it.
            allowed = _TRACKING | {"avpt"} if terminal_redirect else _TRACKING
            if not tracking or not keys or any(key not in allowed for key in keys) or keys.count("avpt") > 1:
                return None
        return parts
    except (ValueError, TypeError):
        return None


def public_permalink(url: str, *, tracking=False) -> VideoLink | None:
    parts = first_party_parts(url, tracking=tracking)
    if parts is None or _SHARE.fullmatch(parts.path) or not (match := _POST.fullmatch(parts.path)):
        return None
    if match["owner"] and match["owner"].lower() in _RESERVED:
        return None
    kind = "p" if match["kind"] == "p" else "reel"
    return VideoLink(f"https://www.instagram.com/{kind}/{match['code']}/", "Instagram")


def _redirect_permalink(url: str) -> tuple[VideoLink, bool] | None:
    if target := public_permalink(url, tracking=True):
        return target, False
    parts = first_party_parts(url, tracking=True, terminal_redirect=True)
    if parts is None or not any(key == "avpt" for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
        return None
    target = public_permalink(urlunsplit(parts._replace(query="")))
    return (target, True) if target else None


class _HeadPermalinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_head = False
        self.closed = False
        self.invalid = False
        self.canonical = []
        self.open_graph = []

    def handle_starttag(self, tag, attrs):
        if tag == "head" and not self.closed:
            self.in_head = True
        if not self.in_head or self.closed:
            return
        values = dict(attrs)
        if tag in {"link", "meta"} and len(values) != len(attrs):
            self.invalid = True
            return
        if tag == "link" and "canonical" in (values.get("rel") or "").lower().split():
            self.canonical.append(values.get("href"))
        if tag == "meta" and (values.get("property") or "").lower() == "og:url":
            self.open_graph.append(values.get("content"))

    def handle_endtag(self, tag):
        if tag == "head" and self.in_head:
            self.closed = True
            self.in_head = False


def metadata_permalink(body: bytes) -> VideoLink | None:
    # Only the page-level canonical and Open Graph URLs may identify the item.
    # Never use a suggested post, a random shortcode or a link in body content.
    if not body or len(body) > _METADATA_LIMIT:
        return None
    parser = _HeadPermalinks()
    try:
        parser.feed(body.decode("utf-8", errors="replace"))
        parser.close()
        if parser.invalid or not parser.closed or len(parser.canonical) != 1 or len(parser.open_graph) != 1:
            return None
        canonical = public_permalink(parser.canonical[0], tracking=True)
        og = public_permalink(parser.open_graph[0], tracking=True)
        return canonical if canonical is not None and canonical == og else None
    except (ValueError, TypeError, RecursionError):
        return None


def _throttled(error: MediaError) -> bool:
    return error.code == "source_rate_limited" or error.retry_after is not None


async def resolve_instagram_share(
    http, settings, link: VideoLink, *, browser_only=False, redirect_url=None
) -> VideoLink:
    original = first_party_parts(link.url)
    if link.platform != "Instagram" or original is None or not _SHARE.fullmatch(original.path):
        return link

    def accept(url):
        return _redirect_permalink(url) is not None

    def allowed(url):
        # The opaque token stays at Instagram. Do not follow login/challenge,
        # foreign redirects, stories, a different share token or signed URLs.
        if accept(url):
            return True
        parts = first_party_parts(url, tracking=True)
        return parts is not None and parts.path.rstrip("/") == original.path.rstrip("/")

    async def prove_public(target):
        # The clean URL alone must work anonymously. Never pass an opaque
        # redirect value to the embed endpoint, provider or remote node.
        from services.apify import Apify

        try:
            verified, _ = await Apify(http, settings).verify_public(target)
            return verified if verified == target else None
        except MediaError as error:
            if _throttled(error):
                raise
            return None

    async def redirect_result(candidate):
        target, requires_proof = candidate
        return (await prove_public(target) or link) if requires_proof else target

    try:
        async with asyncio.timeout(6):
            if redirect_url is not None:
                # The caller already received this first-party redirect. Do
                # not follow an opaque token or try a login redirect again.
                candidate = _redirect_permalink(redirect_url)
                return await redirect_result(candidate) if candidate else link
            if not browser_only:
                try:
                    async with asyncio.timeout(1.5):
                        result = await http.resolve(link.url, accept, allowed=allowed)
                    if candidate := _redirect_permalink(result):
                        return await redirect_result(candidate)
                except MediaError as error:
                    if _throttled(error):
                        raise
                    if error.code in {"unsafe_url", "source_http"}:
                        return link
                except TimeoutError:
                    pass
            # Anonymous browser-compatible metadata only; no cookies, provider
            # call, audio/video body download or repeated login/rate-limit probe.
            result = await http.get_browser(
                link.url, _METADATA_LIMIT, accept=accept, allowed=allowed, terminal_html=True
            )
            if candidate := _redirect_permalink(result.url):
                return await redirect_result(candidate)
            if result.content_type == "text/html" and allowed(result.url):
                if target := metadata_permalink(result.body):
                    return await prove_public(target) or link
    except MediaError as error:
        if _throttled(error):
            raise
    except (TimeoutError, ValueError, TypeError):
        pass
    return link
