"""Grant operator cookies only to a direct private request or an explicit local CLI invocation."""

import hashlib
import json
import stat
from dataclasses import replace
from pathlib import Path

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import CacheScope, Destination, Job
from services.apify_requests import apify_allowed


def remote_profile(epoch: str) -> str:
    return hashlib.sha256(("ipc-v1:" + epoch).encode()).hexdigest() if epoch else ""


def _profile(settings: Settings) -> str:
    if settings.media_mode == "isolated":
        return remote_profile(settings.media_auth_profile)
    path = settings.cookies_file
    if not path:
        return ""
    try:
        info = path.stat()
    except OSError:
        return ""
    if not stat.S_ISREG(info.st_mode):
        return ""
    # Invalidate on normal replacement/rotation without reading secret bytes.
    metadata = [str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return hashlib.sha256(json.dumps(metadata).encode()).hexdigest()


def private_scope(settings: Settings, destination: Destination) -> CacheScope:
    d = destination
    scope = CacheScope.route(d.chat_id, d.requester_id, d.business_id)
    if scope.kind == "user" and d.chat_id == d.requester_id and d.requester_id in settings.cookies_allowed_user_ids:
        return replace(scope, cookie_profile=_profile(settings))
    return scope


def local_scope(settings: Settings, *, use_cookies: bool = False) -> CacheScope:
    if not use_cookies:
        return CacheScope("local")
    profile = _profile(settings)
    if not profile:
        raise MediaError(T.SERVICES_RUNTIME_COOKIE_FILE_MISSING, code="authentication")
    return CacheScope("local", cookie_profile=profile)


def job_permitted(settings: Settings, job: Job) -> bool:
    # Ignore new grants on existing public jobs. Never silently downgrade a
    # privileged result on revocation, even if its bytes are already prepared.
    return media_permitted(settings, job.destination, job.media_key)


def media_permitted(settings: Settings, destination: Destination, media_key: str) -> bool:
    d = destination
    scope = CacheScope.route(d.chat_id, d.requester_id, d.business_id).for_job(media_key)
    if scope.apify:
        return apify_allowed(settings, destination)
    return not scope.cookie_profile or scope == private_scope(settings, destination)


def cookie_path(settings: Settings, scope: CacheScope | None) -> Path | None:
    """Return a cookie path only for a matching profile and an authorized user or local scope."""
    if not scope or not scope.cookie_profile:
        return None
    if (
        scope.kind == "local"
        or (scope.kind == "user" and not scope.business_id and scope.subject in settings.cookies_allowed_user_ids)
    ) and scope.cookie_profile == _profile(settings):
        return settings.cookies_file
    raise MediaError(T.text("SERVICES_DELIVERY_PERMISSION_REVOKED"), code="permission_revoked")
