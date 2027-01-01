import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from config import Settings
from core.errors import MediaError
from core.models import CacheScope, RenderOptions
from services.http import HttpResult, PublicHttp
from services.links import LinkError, normalize_url
from services.local_media import LocalMedia
from services.threads import ThreadsSource, resolve_threads_short
from tests.test_http import Response

POST = "https://www.threads.com/@example.name/post/Dg1_example"
ALIAS = "https://www.threads.com/t/Dg1_example"
ALT = "https://www.threads.net/ap/users/17840000000000001/post/18000000000000001/"
PHOTO = "https://scontent.cdninstagram.com/example.jpg?signature=test"
VIDEO = "https://video.fbcdn.net/example.mp4"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


def page(*posts, canonical=POST, alternate="", extras=""):
    scripts = "".join(f'<script type="application/ld+json">{json.dumps(post)}</script>' for post in posts)
    link = f'<link rel="alternate" type="application/activity+json" href="{alternate}">' if alternate else ""
    return f'<html><head><link rel="canonical" href="{canonical}">{link}{scripts}{extras}</head></html>'.encode()


def schema_attachment(kind, url):
    return {"@type": kind, "contentUrl": url}


def schema_post(media, *, url=POST, **extra):
    return {
        "@context": "https://schema.org",
        "@type": "SocialMediaPosting",
        "url": url,
        "sharedContent": media,
        **extra,
    }


def activity_post(attachments, **extra):
    return json.dumps(
        {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "type": "Note",
            "url": POST,
            "id": ALT,
            "to": [PUBLIC],
            "attachment": attachments,
            **extra,
        }
    ).encode()


def guarded_http(*responses):
    client = PublicHttp()
    client.proxy = SimpleNamespace(url="http://guarded-proxy")
    client.session = SimpleNamespace(get=Mock(side_effect=responses))
    return client


class ThreadsLinkTests(unittest.TestCase):
    def test_exact_hosts_and_single_canonical_cache_identity(self):
        for host in ("threads.com", "www.threads.com", "threads.net", "www.threads.net"):
            with self.subTest(host=host):
                link = normalize_url(f"http://{host}/@EXAMPLE.Name/post/Dg1_example/?xmt=opaque#fragment")
                self.assertEqual(link.url, POST)
                self.assertEqual(link.publication_id, "Dg1_example")
                self.assertFalse(link.is_short)
                self.assertEqual(link.cache_key, normalize_url(POST).cache_key)
        self.assertNotEqual(normalize_url(POST.lower()).cache_key, normalize_url(POST).cache_key)

    def test_text_profile_share_search_and_malformed_links_are_not_publications(self):
        for url in (
            "https://www.threads.com/@example.name/",
            "https://www.threads.com/search?q=example",
            "https://www.threads.net/share/example",
            "https://www.threads.com/@example/post/x/replies",
            "https://www.threads.com/@name/post/%2fcode",
            "https://mobile.threads.com/@example/post/example",
            "https://www.threads.com.example.invalid/@example/post/example",
            "https://example@www.threads.com/@example/post/example",
        ):
            with self.subTest(url=url), self.assertRaises(LinkError):
                normalize_url(url)

    def test_short_has_no_publication_identity_before_resolution(self):
        link = normalize_url("https://www.threads.net/t/Dg1_example/?xmt=opaque")
        self.assertEqual(link.url, ALIAS)
        self.assertTrue(link.is_short)
        self.assertEqual(link.publication_id, "")
        self.assertEqual(link.short_target(POST + "?xmt=discard"), normalize_url(POST))
        self.assertIsNone(link.short_target(POST.replace("Dg1", "dg1")))
        self.assertIsNone(link.short_target("http://" + POST.split("://")[1]))
        self.assertIsNone(link.short_target(POST.replace(".com", ".com:443")))


class ThreadsSourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.link = normalize_url(POST)

    async def test_resolver_stops_before_requesting_tracking_or_foreign_targets(self):
        original = normalize_url(ALIAS)
        http = guarded_http(
            Response(status=302, headers={"Location": "https://www.threads.net/t/Dg1_example/"}),
            Response(status=302, headers={"Location": POST + "?xmt=opaque"}),
        )
        self.assertEqual(await resolve_threads_short(http, original), self.link)
        self.assertEqual(
            [call.args[0] for call in http.session.get.call_args_list],
            [ALIAS, "https://www.threads.net/t/Dg1_example/"],
        )
        for target in (
            "https://www.threads.com/accounts/login",
            "https://threads.com/t/Dg1_example?xmt=do-not-follow",
            "https://www.threads.com/@other/post/different",
            "https://www.threads.com.example.invalid/t/Dg1_example",
            "http://www.threads.com/t/Dg1_example",
        ):
            with self.subTest(target=target):
                http = guarded_http(Response(status=302, headers={"Location": target}))
                self.assertEqual(await resolve_threads_short(http, original), original)
                http.session.get.assert_called_once()

    async def test_resolver_preserves_first_party_cooldown(self):
        http = guarded_http(Response(status=429, headers={"Retry-After": "30"}))
        with self.assertRaises(MediaError) as caught:
            await resolve_threads_short(http, normalize_url(ALIAS))
        self.assertEqual((caught.exception.code, caught.exception.retry_after), ("source_rate_limited", 30.0))
        http.session.get.assert_called_once()

    async def test_native_mixed_gallery_keeps_exact_order_and_never_uses_previews(self):
        items = {
            "@list": [
                schema_attachment("VideoObject", VIDEO),
                schema_attachment("ImageObject", PHOTO),
                schema_attachment("VideoObject", VIDEO),
            ]
        }
        body = page(
            schema_post(schema_attachment("ImageObject", VIDEO), url=POST + "other"),
            schema_post(items),
            extras='<meta property="og:image" content="https://wrong.example/preview.jpg">',
        )
        get = AsyncMock(return_value=HttpResult(body, POST, "text/html"))
        entries = await ThreadsSource(SimpleNamespace(get=get), 10).entries(self.link)
        self.assertEqual(
            [(url, item["type"]) for url, item in entries], [(VIDEO, "video"), (PHOTO, "image"), (VIDEO, "video")]
        )
        self.assertFalse(get.await_args.kwargs["allowed"]("https://www.threads.com/accounts/login"))

    async def test_native_does_not_render_partial_unordered_or_protected_albums(self):
        for post, code in (
            (
                schema_post(
                    {
                        "@list": [
                            schema_attachment("ImageObject", PHOTO),
                            schema_attachment("VideoObject", "https://bad.example/x"),
                        ]
                    }
                ),
                "gallery_metadata",
            ),
            (schema_post([schema_attachment("ImageObject", PHOTO)]), "gallery_metadata"),
            (schema_post(schema_attachment("ImageObject", PHOTO), isAccessibleForFree=False), "permission_revoked"),
            (schema_post({"@list": [schema_attachment("ImageObject", PHOTO)] * 3}), "photo_count"),
        ):
            with self.subTest(code=code):
                get = AsyncMock(return_value=HttpResult(page(post), POST, "text/html"))
                with self.assertRaises(MediaError) as caught:
                    await ThreadsSource(SimpleNamespace(get=get), 2).entries(self.link)
                self.assertEqual(caught.exception.code, code)
        get = AsyncMock(
            return_value=HttpResult(page(extras=f'<meta property="og:video" content="{VIDEO}">'), POST, "text/html")
        )
        with self.assertRaises(MediaError) as caught:
            await ThreadsSource(SimpleNamespace(get=get), 2).entries(self.link)
        self.assertEqual(caught.exception.code, "unavailable")

    async def test_native_reads_only_explicit_same_post_public_activitypub(self):
        attachments = [
            {"type": "Image", "url": PHOTO, "mediaType": "image/jpeg"},
            {"type": "Video", "url": {"type": "Link", "href": VIDEO, "mediaType": "video/mp4"}},
        ]
        for body, error in (
            (activity_post(attachments), None),
            (
                activity_post(attachments, to=["https://www.threads.net/ap/users/example/followers/"]),
                "permission_revoked",
            ),
            (activity_post(attachments, url=POST + "other"), "gallery_metadata"),
            (activity_post(attachments, id=ALT.replace("000001/", "000002/")), "gallery_metadata"),
        ):
            with self.subTest(error=error):
                get = AsyncMock(
                    side_effect=[
                        HttpResult(page(alternate=ALT), POST, "text/html"),
                        HttpResult(body, ALT, "application/activity+json"),
                    ]
                )
                source = ThreadsSource(SimpleNamespace(get=get), 3)
                if error:
                    with self.assertRaises(MediaError) as caught:
                        await source.entries(self.link)
                    self.assertEqual(caught.exception.code, error)
                else:
                    entries = await source.entries(self.link)
                    self.assertEqual([url for url, _ in entries], [PHOTO, VIDEO])
                self.assertEqual([call.args[0] for call in get.await_args_list], [POST, ALT])
                allowed = get.await_args.kwargs["allowed"]
                self.assertFalse(allowed(ALT.replace("www.threads.net", "foreign.example")))
                self.assertFalse(allowed(ALT + "?token=private"))

    async def test_cdn_redirect_cannot_leave_meta_hosts(self):
        http = guarded_http(Response(status=302, headers={"Location": "https://fbcdn.net.foreign.example/file"}))
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(MediaError) as caught:
                await ThreadsSource(http, 10).fetch(VIDEO, 100, destination=Path(directory) / "media", budget=None)
            self.assertEqual(caught.exception.code, "unsafe_url")
            self.assertFalse(list(Path(directory).iterdir()))
        http.session.get.assert_called_once()

    async def test_entry_point_selects_native_without_cli_and_preserves_bundle(self):
        get = AsyncMock(
            return_value=HttpResult(page(schema_post(schema_attachment("ImageObject", PHOTO))), POST, "text/html")
        )
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            settings = Settings(token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", data_dir=directory)
            media = LocalMedia(settings, SimpleNamespace(get=get))
            marker = object()
            media.gallery.render_entries = AsyncMock(return_value=marker)
            media.gallery.download = AsyncMock(side_effect=AssertionError("gallery-dl lacks Threads"))
            media.video.download = AsyncMock(side_effect=AssertionError("yt-dlp lacks Threads"))
            bundle = await media.prepare(self.link, directory, RenderOptions(), False, CacheScope("local"))
        self.assertIs(bundle, marker)
        link, _, entries = media.gallery.render_entries.await_args.args
        self.assertEqual((link, entries[0][0]), (self.link, PHOTO))
        self.assertEqual(media.gallery.render_entries.await_args.kwargs["fetch"], media.threads.fetch)
        media.gallery.download.assert_not_awaited()
        media.video.download.assert_not_awaited()
