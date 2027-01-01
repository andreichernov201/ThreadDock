"""Resolve opaque Instagram share links to an ordinary first-party permalink."""

import asyncio
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import aiohttp

from core.errors import MediaError
from core.instagram_links import HOST, SHARE_PATH, WEB_HOSTS, post_identity, story_target
from services.links import VideoLink, normalize_url

_TRACKING = {"igsh", "igshid", "fbclid", "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"}
_TERMINAL_OPAQUE = {"avpt", "bqrl"}
_METADATA_LIMIT = 1024**2


def first_party_parts(url: str, *, tracking=False, terminal_redirect=False, story_selector=False):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.hostname not in WEB_HOSTS
            or parts.netloc.lower() != parts.hostname
            or parts.fragment
            or any(ord(char) < 33 for char in url)
        ):
            return None
        if parts.query:
            pairs = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=16)
            keys = [key for key, _ in pairs]
            # These opaque redirect values are not tracking keys. Recognize
            # one exclusively on a terminal candidate, then discard it before
            # an independent clean first-party request. Never follow the value.
            allowed = _TRACKING
            if terminal_redirect:
                allowed = allowed | _TERMINAL_OPAQUE
            if story_selector:
                allowed = allowed | {"story_media_id"}
            if (
                not tracking
                or not keys
                or any(key not in allowed for key in keys)
                or sum(key in _TERMINAL_OPAQUE for key in keys) > 1
                or keys.count("story_media_id") > 1
            ):
                return None
        return parts
    except (ValueError, TypeError):
        return None


def public_permalink(url: str, *, tracking=False, legacy=False) -> VideoLink | None:
    parts = first_party_parts(url, tracking=tracking)
    if parts is None or SHARE_PATH.fullmatch(parts.path) or not (post := post_identity(parts.path)):
        return None
    if post[0] == "tv" and not legacy:
        return None
    return VideoLink(f"https://{HOST}/{post[0]}/{post[1]}/", "Instagram")


def _redirect_permalink(url: str) -> tuple[VideoLink, str | None] | None:
    if target := public_permalink(url, tracking=True, legacy=True):
        return target, None
    parts = first_party_parts(url, tracking=True, story_selector=True)
    if parts is not None and (story := story_target(parts.path)):
        selected = [value for key, value in parse_qsl(parts.query, keep_blank_values=True) if key == "story_media_id"]
        if not selected or (story.highlight_id and selected[0] and story_target(parts.path, selected[0])):
            # This exact first-party location goes to native extractors only.
            return normalize_url(url), None
    parts = first_party_parts(url, tracking=True, terminal_redirect=True)
    if parts is None:
        return None
    opaque = [key for key, _ in parse_qsl(parts.query, keep_blank_values=True) if key in _TERMINAL_OPAQUE]
    if len(opaque) != 1:
        return None
    target = public_permalink(urlunsplit(parts._replace(query="")))
    return (target, opaque[0]) if target else None


class _HeadPermalinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_head = False
        self.closed = False
        self.invalid = False
        self.canonical = []
        self.open_graph = []
        self.images = []
        self.video = False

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
        if tag == "meta":
            prop = (values.get("property") or "").lower()
            content = values.get("content")
            if prop == "og:url":
                self.open_graph.append(content)
            elif prop == "og:image":
                self.images.append(content)
            elif (prop.startswith("og:video") and content) or (
                prop == "og:type" and "video" in (content or "").lower()
            ):
                self.video = True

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


async def _public_post_html(http, target: VideoLink) -> bytes | None:
    """Clean HTML establishes the exact publication identity, not an album manifest."""
    from services.apify import PUBLIC_TIMEOUT, check_public_status
    from services.http import PublicHttp

    async with http.session.get(
        target.url,
        proxy=http.proxy.url,
        allow_redirects=False,
        auto_decompress=False,
        headers={"Accept-Encoding": "identity", "User-Agent": aiohttp.http.SERVER_SOFTWARE},
        timeout=PUBLIC_TIMEOUT,
    ) as response:
        check_public_status(response)
        if (
            response.status != 200
            or str(response.url) != target.url
            or response.content_type != "text/html"
            or response.headers.get("Content-Encoding", "identity").lower() != "identity"
            or (response.content_length is not None and response.content_length > _METADATA_LIMIT)
        ):
            return None
        result = await PublicHttp._read(response, target.url, _METADATA_LIMIT, None, None)
    if metadata_permalink(result.body) != target or metadata_denied(result.body.decode("utf-8", errors="replace")):
        return None
    return result.body


def metadata_denied(page: str) -> bool:
    page = unescape(page).replace('\\"', '"')
    return bool(
        re.search(
            r"<title\b[^>]*>[^<]*(?:log[ -]?in|sign[ -]?in|challenge|not available|unavailable|expired)", page, re.I
        )
        or re.search(
            r'"(?:is_private|isPrivate|private|requires_login|requiresLogin|is_unavailable|isUnavailable|'
            r'is_protected|isProtected|is_paid|isPaid|age_restricted|ageRestricted|is_age_restricted)"\s*:\s*true',
            page,
            re.I,
        )
        or re.search(r'"(?:is_public|isPublic|is_embeddable|isEmbeddable)"\s*:\s*false', page, re.I)
    )


async def _prove_post_identity(http, target: VideoLink) -> VideoLink | None:
    return target if await _public_post_html(http, target) else None


async def public_image_shell(http, target: VideoLink) -> bool:
    """An exact anonymous post with an OG image; it does not prove a single image."""
    from services.apify import media_url

    body = await _public_post_html(http, target)
    if body is None:
        return False
    parser = _HeadPermalinks()
    parser.feed(body.decode("utf-8", errors="replace"))
    parser.close()
    if parser.invalid or not parser.closed or parser.video or len(parser.images) != 1:
        return False
    try:
        media_url(parser.images[0])
    except MediaError:
        return False
    return True


def _throttled(error: MediaError) -> bool:
    return error.code == "source_rate_limited" or error.retry_after is not None


async def resolve_instagram_share(
    http, settings, link: VideoLink, *, browser_only=False, redirect_url=None
) -> VideoLink:
    original = first_party_parts(link.url)
    if link.platform != "Instagram" or original is None or not SHARE_PATH.fullmatch(original.path):
        return link

    def accept(url):
        return _redirect_permalink(url) is not None

    def allowed(url):
        # The opaque token stays at Instagram. Do not follow login/challenge,
        # foreign redirects, a different share token or signed URLs.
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
        target, opaque = candidate
        if opaque == "bqrl":
            # This proves the clean native route only. Paid prepare still
            # requires an independent complete embed manifest before LIMITS2
            # or reservation; a neutral HTML shell never admits the Actor.
            return await _prove_post_identity(http, target) or link
        return (await prove_public(target) or link) if opaque else target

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
    except (aiohttp.ClientError, TimeoutError, ValueError, TypeError):
        pass
    return link
