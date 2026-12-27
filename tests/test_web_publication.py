import base64
import hashlib
import io
import os
import unittest
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

from archive.config import ArchiveSettings
from scripts.check_web import check_public_app

ORIGIN = "https://archive.example.org"


def public_response(url, timeout):
    if url.endswith("/api/session"):
        raise HTTPError(url, 401, "Unauthorized", {}, None)
    body, mime = {
        "/healthz": (b'{"ok":true}', "application/json"),
        "/": (b'<script src="/assets/app.js">', "text/html"),
        "/assets/app.js": (b'import "./archive-api.js"; // /api/events', "text/javascript"),
        "/assets/archive-api.js": (b"export function createArchiveClient() {}", "application/javascript"),
    }[url.removeprefix(ORIGIN)]
    response = io.BytesIO(body)
    response.url = url
    response.headers = Message()
    response.headers["Content-Type"] = mime
    return response


class PublicationTests(unittest.TestCase):
    def test_domain_alone_configures_the_https_menu_url(self):
        with patch.dict(os.environ, {"ARCHIVE_DOMAIN": "archive.example.org"}, clear=True):
            self.assertEqual(ArchiveSettings.from_environment().public_url, "https://archive.example.org")

    def test_inconsistent_public_url_and_caddy_domain_fail_early(self):
        with patch.dict(
            os.environ,
            {"ARCHIVE_DOMAIN": "archive.example.org", "ARCHIVE_PUBLIC_URL": "https://wrong.example.org"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                ArchiveSettings.from_environment()

    def test_public_check_requires_assets_and_private_api(self):
        with patch("scripts.check_web.urlopen", side_effect=public_response):
            check_public_app(ORIGIN)

    def test_vault_checks_integrity_and_authentication(self):
        def respond(url, timeout):
            if not isinstance(url, str):
                self.assertEqual(url.get_method(), "POST")
                self.assertEqual(url.full_url, ORIGIN + "/api/private-vault/v2/account")
                raise HTTPError(url.full_url, 401, "Unauthorized", {}, None)
            if url.endswith("/healthz"):
                return public_response(url, timeout)
            module = b"module"
            digest = base64.b64encode(hashlib.sha256(module).digest())
            body, mime = {
                "/": (
                    b'<main data-account><script src="/private-vault/assets/vault-client.mjs" integrity="sha256-'
                    + digest
                    + b'">',
                    "text/html",
                ),
                "/private-vault/assets/vault-client.mjs": (module if valid else b"wrong", "text/javascript"),
                "/assets/style.css": (b"body{}", "text/css"),
            }[url.removeprefix(ORIGIN)]
            response = io.BytesIO(body)
            response.url = url
            response.headers = Message()
            response.headers["Content-Type"] = mime
            return response

        with patch("scripts.check_web.urlopen", side_effect=respond):
            valid = True
            check_public_app(ORIGIN)
            valid = False
            with self.assertRaises(ValueError):
                check_public_app(ORIGIN)

    def test_api_module_must_load_as_javascript(self):
        for failure, expected in (
            ("missing", HTTPError),
            ("html", ValueError),
            ("wrong_script", ValueError),
        ):
            with self.subTest(failure=failure):

                def response(url, timeout):
                    if not url.endswith("/assets/archive-api.js"):
                        return public_response(url, timeout)
                    if failure == "missing":
                        raise HTTPError(url, 404, "Not Found", {}, None)
                    result = public_response(url, timeout)
                    if failure == "html":
                        result.headers.replace_header("Content-Type", "text/html")
                    else:
                        result.truncate(0)
                    return result

                with patch("scripts.check_web.urlopen", side_effect=response), self.assertRaises(expected):
                    check_public_app(ORIGIN)

    def test_container_health_without_frontend_is_not_a_successful_publication(self):
        def response(url, timeout):
            result = io.BytesIO(b'{"ok":true}')
            result.url = url
            return result

        with patch("scripts.check_web.urlopen", side_effect=response), self.assertRaises(ValueError):
            check_public_app("https://archive.example.org")

    def test_public_check_rejects_https_downgrade_and_redirected_auth_failure(self):
        def response(url, timeout):
            if url.endswith("/api/session"):
                raise HTTPError("https://elsewhere.example.org/api/session", 401, "Unauthorized", {}, None)
            return public_response(url, timeout)

        for downgrade in (False, True):
            with self.subTest(downgrade=downgrade):

                def checked(url, timeout):
                    result = response(url, timeout)
                    if downgrade:
                        result.url = url.replace("https:", "http:", 1)
                    return result

                with patch("scripts.check_web.urlopen", side_effect=checked), self.assertRaises(ValueError):
                    check_public_app(ORIGIN)
