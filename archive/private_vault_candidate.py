"""Serve a checked candidate bundle only on an explicitly composed Mini App."""

import base64
import hashlib
import json
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web

from archive.private_vault_attachment_http import private_vault_attachment_routes
from archive.private_vault_attachment_read import VaultAttachmentCiphertext
from archive.private_vault_http_access import PrivateVaultHTTPAccess
from archive.private_vault_read import VaultCiphertextViews
from archive.private_vault_read_http import private_vault_managed_timeline_routes

PAGE_PATH = "/private-vault"
ASSET_PATH = f"{PAGE_PATH}/assets"
MODULE = "vault-client.mjs"
MANIFEST = "manifest.json"
LICENSES = "licenses.txt"
_FORMAT = "threaddock.private-vault.browser-candidate.v1"
_PAGE = Path(__file__).parent / "web" / "private-vault.html"
_INTEGRITY_MARKER = "__VAULT_CLIENT_SRI__"


def _read(path: Path, limit: int) -> bytes:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Candidate artifacts must be regular files")
    with path.open("rb") as source:
        payload = source.read(limit + 1)
    if not 0 < len(payload) <= limit:
        raise ValueError("Invalid candidate artifact size")
    return payload


def _receipt(payload: bytes) -> dict:
    digest = hashlib.sha256(payload).digest()
    return {
        "bytes": len(payload),
        "sha256": digest.hex(),
        "integrity": "sha256-" + base64.b64encode(digest).decode("ascii"),
    }


@dataclass(frozen=True, slots=True)
class CandidateAssets:
    manifest: bytes
    module: bytes
    licenses: bytes
    integrity: str

    @classmethod
    def load(cls, directory: Path, *, manifest_sha256: str) -> "CandidateAssets":
        if not re.fullmatch(r"[a-f0-9]{64}", manifest_sha256):
            raise ValueError("Pin the complete candidate manifest digest before mounting")
        manifest = _read(directory / MANIFEST, 64 * 1024)
        if _receipt(manifest)["sha256"] != manifest_sha256:
            raise ValueError("Candidate manifest does not match the pinned digest")
        value = json.loads(manifest)
        files = value.get("files") if isinstance(value, dict) else None
        if not isinstance(files, dict) or set(files) != {MODULE, LICENSES} or value.get("format") != _FORMAT:
            raise ValueError("Unknown candidate manifest format")
        module = _read(directory / MODULE, 2 * 1024 * 1024)
        licenses = _read(directory / LICENSES, 512 * 1024)
        receipt = _receipt(module)
        if files[MODULE] != receipt or files[LICENSES] != _receipt(licenses):
            raise ValueError("Candidate artifacts do not match the receipt")
        return cls(manifest=manifest, module=module, licenses=licenses, integrity=receipt["integrity"])


@dataclass(frozen=True, slots=True)
class PrivateVaultCandidateWeb:
    assets: CandidateAssets
    views: VaultCiphertextViews
    attachments: VaultAttachmentCiphertext

    def index(self, *, account=False) -> web.Response:
        assets = self.assets
        template = _PAGE.read_text(encoding="utf-8")
        if template.count(_INTEGRITY_MARKER) != 1:
            raise ValueError("Candidate page is missing its module integrity tag")
        page = template.replace(_INTEGRITY_MARKER, assets.integrity)
        if account:
            page = page.replace("data-private-vault-candidate", "data-private-vault-candidate data-account")
        csp = (
            f"default-src 'none'; script-src '{assets.integrity}'; "
            "style-src 'self'; font-src 'self'; img-src 'self' blob:; media-src blob:; "
            "connect-src 'self'; worker-src 'none'; object-src 'none'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
        )
        return web.Response(text=page, content_type="text/html", headers={"Content-Security-Policy": csp})

    def routes(self, access: PrivateVaultHTTPAccess) -> list[web.RouteDef]:
        assets = self.assets
        files = {
            MODULE: (assets.module, "text/javascript"),
            MANIFEST: (assets.manifest, "application/json"),
            LICENSES: (assets.licenses, "text/plain"),
        }

        async def index(request: web.Request) -> web.Response:
            if request.query_string:
                raise web.HTTPNotFound()
            return self.index()

        async def asset(request: web.Request) -> web.Response:
            entry = files.get(request.match_info["name"])
            if entry is None or request.query_string:
                raise web.HTTPNotFound()
            body, content_type = entry
            return web.Response(body=body, content_type=content_type)

        return [
            web.get(PAGE_PATH, index),
            web.get(f"{ASSET_PATH}/{{name}}", asset),
            *private_vault_managed_timeline_routes(access, self.views),
            *private_vault_attachment_routes(access, self.attachments),
        ]
