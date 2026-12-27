"""Verify the public Mini App separately from the bot/container health check."""

import base64
import hashlib
import json
import os
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

JAVASCRIPT_TYPES = {"text/javascript", "application/javascript"}


def check_public_app(origin: str) -> str | None:
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.path not in {"", "/"}:
        raise ValueError("Set ARCHIVE_DOMAIN or an HTTPS ARCHIVE_PUBLIC_URL")
    origin = origin.rstrip("/")

    def read(path, content_types=None):
        expected = origin + path
        with urlopen(expected, timeout=15) as response:
            if response.url != expected:
                raise ValueError("Mini App returned a different HTTPS URL")
            if content_types and response.headers.get_content_type() not in content_types:
                raise ValueError(f"Unexpected content type for Mini App asset {path}")
            return response.read(2 * 1024 * 1024)

    if json.loads(read("/healthz")).get("ok") is not True:
        raise ValueError("Public archive health check failed")
    page = read("/")
    if b"data-account" in page:
        path = "/private-vault/assets/vault-client.mjs"
        entry = read(path, JAVASCRIPT_TYPES)
        digest = base64.b64encode(hashlib.sha256(entry).digest())
        if path.encode() not in page or b'integrity="sha256-' + digest + b'"' not in page:
            raise ValueError("Invalid Vault module integrity")
        read("/assets/style.css", {"text/css"})
        url = origin + "/api/private-vault/v2/account"
        try:
            with urlopen(Request(url, data=b"{}", headers={"Content-Type": "application/json"}), timeout=15):
                raise ValueError("Vault accessible without authentication")
        except HTTPError as error:
            with error:
                if error.code != 401 or error.url != url:
                    raise ValueError("Vault authentication check failed") from error
        return hashlib.sha256(entry).hexdigest()
    if b"/assets/app.js" not in page:
        raise ValueError("Mini App HTML is unavailable")
    entry = read("/assets/app.js", JAVASCRIPT_TYPES)
    if b"/api/events" not in entry or b'"./archive-api.js"' not in entry:
        raise ValueError("Mini App JavaScript is unavailable")
    if b"export function createArchiveClient" not in read("/assets/archive-api.js", JAVASCRIPT_TYPES):
        raise ValueError("Mini App API module is unavailable")
    try:
        read("/api/session")
    except HTTPError as error:
        with error:
            if error.code != 401 or error.url != origin + "/api/session":
                raise ValueError("Archive authentication check failed") from error
    else:
        raise ValueError("Archive API is accessible without authentication")


def main() -> int:
    domain = os.getenv("ARCHIVE_DOMAIN", "").strip()
    origin = os.getenv("ARCHIVE_PUBLIC_URL", "").strip() or (f"https://{domain}" if domain else "")
    try:
        check_public_app(origin)
    except Exception as error:
        print(f"Public Mini App check failed ({type(error).__name__}). Check HTTPS, DNS and Caddy.", file=sys.stderr)
        return 1
    print("Public Mini App: HTTPS, HTML, JavaScript and API authentication are available.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
