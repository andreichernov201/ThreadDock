"""Resolve a session on every check, including after awaiting a lock."""

import hmac
import time

from aiohttp import web

from archive.auth import token_hash

OPEN_WHEN_LOCKED = {"/api/session", "/api/unlock", "/api/unlock-biometric", "/api/lock", "/api/logout"}


class ArchiveLocked(Exception):
    pass


def current_owner(request: web.Request, repository) -> dict:
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer ") or len(authorization) > 200:
        raise web.HTTPUnauthorized()
    session = repository.session(authorization[7:])
    if session is None:
        raise web.HTTPUnauthorized()
    owner = repository.owner(session["owner_id"])
    if owner is None:
        raise web.HTTPUnauthorized()
    request["session"], request["owner"] = session, owner
    if request.method not in {"GET", "HEAD"}:
        csrf = request.headers.get("X-CSRF-Token", "")
        if not csrf or not hmac.compare_digest(token_hash(csrf), session["csrf_hash"]):
            raise web.HTTPForbidden(reason="Invalid CSRF token")
    if owner["pin_hash"] and session["unlocked_until"] <= time.time() and request.path not in OPEN_WHEN_LOCKED:
        raise ArchiveLocked
    return owner
