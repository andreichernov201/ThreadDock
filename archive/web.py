"""Same-origin Mini App API. Owner identity is derived only from signed Telegram data."""

import asyncio
import json
import logging
import math
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from aiohttp import web

from archive import ordinary_history
from archive.analytics import statistics_for
from archive.attachment_http import stream_attachment
from archive.auth import AuthenticationError, hash_pin, new_token, token_hash, validate_init_data, verify_pin
from archive.blobs import BlobRef, LocalBlobStore, StreamingBlobStore
from archive.dashboard import dashboard_for
from archive.detail_http import detail_routes
from archive.exports import FORMATS
from archive.http_params import number
from archive.previews import VIDEO_FORMATS
from archive.private_vault_http import PrivateVaultHTTP, PrivateVaultWeb
from archive.private_vault_http_access import PRIVATE_VAULT_HTTP_ACCESS, PrivateVaultHTTPAccess
from archive.private_vault_paired_http import PairedPrivateVaultHTTP, PairedPrivateVaultWeb
from archive.protected import bound_ref
from archive.request_limits import RequestLimits
from archive.sessions import ArchiveLocked, current_owner
from archive.telegram_identity import TELEGRAM_IDENTITY_MAX_AGE, TelegramIdentityError, verify_telegram_identity
from archive.timeline_http import timeline_routes
from archive.timezones import date_bounds
from core import texts as T
from core.errors import MediaError
from services.processes import remove_directory

if TYPE_CHECKING:
    from archive.private_vault_candidate import PrivateVaultCandidateWeb

ASSETS = Path(__file__).parent / "web"
logger = logging.getLogger(__name__)
OPERATION = web.RequestKey("operation_id", str)


def confirm_deletion(body: dict, action: str) -> None:
    if body.get("confirmation") not in (action, T.ARCHIVE_WEB_DELETE_CONFIRMATION):
        raise ValueError(T.ARCHIVE_WEB_DELETE_CONFIRMATION_REQUIRED)


def strict_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    # All API bodies are flat objects. Settings may contain short string lists.
    for value in result.values():
        if isinstance(value, dict) or (
            isinstance(value, list) and (len(value) > 50 or any(not isinstance(item, str) for item in value))
        ):
            raise ValueError
    return result


def finite_number(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError
    return value


async def body_json(request, repository) -> dict:
    try:
        async with asyncio.timeout(10):
            if request.content_type != "application/json":
                raise ValueError
            body = json.loads(
                (await request.read()).decode("utf-8"),
                object_pairs_hook=strict_object,
                parse_constant=finite_number,
                parse_float=finite_number,
            )
        if not isinstance(body, dict):
            raise ValueError
        # A session may expire, lock or be revoked while the body is arriving.
        if request.path != "/api/auth":
            current_owner(request, repository)
        return body
    except TimeoutError as error:
        raise web.HTTPRequestTimeout() from error
    except (ValueError, TypeError, RecursionError) as error:
        raise ValueError(T.ARCHIVE_WEB_JSON_OBJECT_REQUIRED) from error


VALIDATION_MESSAGES = {
    T.ARCHIVE_AUTH_PIN_LENGTH: "pin_length",
    T.ARCHIVE_REPOSITORY_INVALID_TIMEZONE: "timezone_invalid",
    T.ARCHIVE_REPOSITORY_PRIVATE_LEGACY_ONLY: "private_archive_legacy_only",
    T.ARCHIVE_WEB_INVALID_QUERY: "invalid_query",
    T.ARCHIVE_WEB_JSON_OBJECT_REQUIRED: "invalid_body",
    T.ARCHIVE_WEB_DELETE_CONFIRMATION_REQUIRED: "confirmation_required",
    T.ARCHIVE_WEB_ARCHIVE_CONSENT_REQUIRED: "consent_required",
    T.ARCHIVE_WEB_EXPORT_FORMAT_REQUIRED: "export_format",
    T.ARCHIVE_WEB_SEND_RETRY_CHECK_CHAT: "retry_confirmation",
    T.ARCHIVE_WEB_SEND_RETRY_STALE: "retry_stale",
    T.ARCHIVE_SERVICE_VAULT_NOT_PRIVATE: "vault_not_private",
    T.ARCHIVE_SERVICE_VAULT_REQUIREMENTS: "vault_requirements",
    T.ARCHIVE_WEB_VAULT_ID_REQUIRED: "invalid_details",
}
SAFE_VALIDATION = {
    *VALIDATION_MESSAGES,
    *(value for key, value in vars(T).items() if key.startswith("ARCHIVE_REPOSITORY_") and isinstance(value, str)),
    T.ARCHIVE_WEB_BOOLEAN_REQUIRED,
    T.ARCHIVE_WEB_EXCLUDE_REQUIRES_CONFIRMATION,
    T.ARCHIVE_WEB_INVALID_DEVICE_ID,
    T.ARCHIVE_WEB_INVALID_DEVICE_KEY,
    T.ARCHIVE_WEB_PIN_REQUIRED,
}
HTTP_MESSAGES = {
    401: T.ARCHIVE_WEB_REOPEN_TELEGRAM,
    403: T.ARCHIVE_WEB_FORBIDDEN,
    429: T.ARCHIVE_WEB_TOO_MANY_ATTEMPTS,
}


def api_problem(request, status, code, message_key, fallback, *, headers=None, operation_id=None):
    owner = request.get("owner")
    requested = request.headers.get("Accept-Language", "").split(",", 1)[0].split(";", 1)[0].strip()
    english = T.normalize_language(owner["language"] if owner else requested) == "en"
    error = (
        T.ARCHIVE_API_ERRORS_EN.get(message_key, T.ARCHIVE_API_ERRORS_EN["invalid_request"]) if english else fallback
    )
    payload = {"error": error, "code": code, "message_key": message_key}
    if operation_id:
        payload["operation_id"] = operation_id
    return web.json_response(payload, status=status, headers=headers)


def create_web_app(
    service,
    *,
    attachment_reader: StreamingBlobStore | None = None,
    private_vault: PrivateVaultWeb | None = None,
    paired_vault: PairedPrivateVaultWeb | None = None,
    vault_candidate: "PrivateVaultCandidateWeb | None" = None,
) -> web.Application:
    if vault_candidate is not None and paired_vault is None:
        raise ValueError("The Vault candidate needs paired enrollment")
    repository, config = service.repository, service.config
    vault_access = (
        PrivateVaultHTTPAccess(
            repository,
            bot_id=service.bot.id,
            account_mode=getattr(service, "vault_runtime", None) is not None,
            admit=paired_vault.admit if paired_vault else None,
            recheck=paired_vault.recheck if paired_vault else None,
        )
        if private_vault is not None or paired_vault is not None
        else None
    )

    def require_legacy_archive(owner_id):
        if not service.legacy_archive_available(owner_id):
            raise ValueError(T.ARCHIVE_REPOSITORY_PRIVATE_LEGACY_ONLY)

    def revoke_vault_proofs(request):
        if vault_access is not None:
            if vault_access.ordinary and request.get("owner"):
                vault_access.ordinary.clear(request["owner"]["owner_id"])
            vault_access.revoke(request["session"]["token_hash"])

    # Never infer an identity from client-controlled forwarding headers.
    ingress = RequestLimits(capacity=300, per_minute=1800, max_keys=1)
    authentication = RequestLimits(capacity=60, per_minute=120, max_keys=1)
    reads = RequestLimits(capacity=120, per_minute=600)
    writes = RequestLimits(capacity=40, per_minute=120)
    auth_attempts: dict[int, tuple[float, int]] = {}

    def admit(limits, key=0):
        if delay := limits.retry_after(key):
            raise web.HTTPTooManyRequests(headers={"Retry-After": str(delay)})

    @web.middleware
    async def boundary(request, handler):
        operation = uuid.uuid4().hex
        request[OPERATION] = operation
        try:
            if getattr(service, "vault_runtime", None) is not None:
                if (
                    request.path.startswith("/api/")
                    and request.path not in {"/api/auth", "/api/unlock", "/api/lock", "/api/logout"}
                    and not request.path.startswith("/api/private-vault/v2/")
                ):
                    raise web.HTTPNotFound()
                if request.path == "/private-vault" and request.method in {"GET", "HEAD"}:
                    if request.query_string:
                        raise web.HTTPNotFound()
                    response = vault_candidate.index(account=True)
                    response_headers(request, response)
                    return response
                if request.path.startswith("/assets/") and request.path.endswith(".js"):
                    raise web.HTTPNotFound()
            if request.path.startswith("/api/"):
                if request.path not in {"/api/lock", "/api/logout"}:
                    admit(ingress)
                if request.path == "/api/auth":
                    admit(authentication)
                if "Content-Encoding" in request.headers:
                    raise web.HTTPUnsupportedMediaType()
                if any(
                    len(request.headers.getall(name, [])) > 1
                    for name in ("Origin", "Authorization", "X-CSRF-Token", "Content-Type")
                ):
                    raise web.HTTPBadRequest()
                maximum = ordinary_history.MAX_BYTES if request.path == ordinary_history.PATH else 65536
                if request.content_length and request.content_length > maximum:
                    raise web.HTTPRequestEntityTooLarge(max_size=maximum, actual_size=request.content_length)
            origin = request.headers.get("Origin")
            if request.path.startswith("/api/") and origin:
                allowed = (
                    {config.public_url}
                    if config.public_url
                    else {f"http://127.0.0.1:{config.port}", f"http://localhost:{config.port}"}
                )
                if origin not in allowed:
                    raise web.HTTPForbidden(reason="Unexpected origin")
            if request.path.startswith("/api/") and request.path != "/api/auth":
                owner = current_owner(request, repository)
                if request.path not in {"/api/lock", "/api/logout"}:
                    admit(reads if request.method in {"GET", "HEAD"} else writes, owner["owner_id"])
            identifier = request.match_info.get("id", "")
            if identifier and "/api/media/" not in request.path and (len(identifier) > 19 or int(identifier) >= 2**63):
                raise ValueError(T.ARCHIVE_WEB_INVALID_QUERY)
            response = await handler(request)
        except ArchiveLocked:
            response = api_problem(request, 423, "locked", "locked", T.ARCHIVE_WEB_ARCHIVE_LOCKED)
        except AuthenticationError as error:
            fallback = (
                T.ARCHIVE_AUTH_OPEN_FROM_TELEGRAM
                if str(error) == T.ARCHIVE_AUTH_OPEN_FROM_TELEGRAM
                else T.ARCHIVE_AUTH_INVALID_TELEGRAM_SESSION
            )
            response = api_problem(request, 401, "authentication", "authentication", fallback)
        except LookupError:
            response = api_problem(request, 404, "not_found", "not_found", T.ARCHIVE_WEB_OBJECT_NOT_FOUND)
        except MediaError as error:
            response = api_problem(
                request,
                400,
                error.code,
                error.code,
                {
                    "remote_media": T.ARCHIVE_WEB_REMOTE_MEDIA,
                    "protected_media": T.ARCHIVE_WEB_PROTECTED_MEDIA,
                    "ephemeral_copy_missing": T.ARCHIVE_WEB_EPHEMERAL_COPY_MISSING,
                }.get(error.code, T.ARCHIVE_WEB_REQUEST_FAILED),
            )
        except ValueError as error:
            message = str(error)
            response = api_problem(
                request,
                400,
                "invalid_request",
                VALIDATION_MESSAGES.get(message, "invalid_request"),
                message if message in SAFE_VALIDATION else T.ARCHIVE_WEB_REQUEST_FAILED,
            )
        except web.HTTPException as error:
            message_key = str(error.status)
            if error.status == 403 and error.reason == "Invalid archive PIN":
                message_key = "pin_incorrect"
            elif error.status == 403 and error.reason == "Invalid biometric credential":
                message_key = "biometric_invalid"
            response = api_problem(
                request,
                error.status,
                str(error.status),
                message_key,
                HTTP_MESSAGES.get(error.status, T.ARCHIVE_WEB_REQUEST_FAILED),
                headers={key: error.headers[key] for key in ("Retry-After", "Allow") if key in error.headers},
            )
        except Exception as error:
            resource = request.match_info.route.resource
            route = resource.canonical if resource else "unmatched"
            code = type(error).__name__
            logger.error("archive_http operation=%s method=%s route=%s code=%s", operation, request.method, route, code)
            try:
                repository.record_error(f"http:{code}")
            except Exception:
                logger.error("archive_http operation=%s state=diagnostic_write_failed", operation)
            response = api_problem(
                request, 500, "internal", "internal", T.ARCHIVE_WEB_INTERNAL_ERROR, operation_id=operation
            )
        if not response.prepared:
            response_headers(request, response)
        return response

    def response_headers(request, response):
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; style-src-attr 'unsafe-inline'; img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org",
        )
        response.headers.update(
            {
                "X-Operation-Id": request[OPERATION],
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            }
        )

    app = web.Application(middlewares=[boundary], client_max_size=65536, handler_args={"auto_decompress": False})
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(request):
        if getattr(service, "vault_runtime", None) is not None:
            return vault_candidate.index(account=True)
        return web.FileResponse(ASSETS / "index.html")

    @routes.get("/assets/{name}")
    async def asset(request):
        name = request.match_info["name"]
        if name not in {
            "app.js",
            "archive-api.js",
            "playback.js",
            "videojs-10.9.0.js",
            "style.css",
            "texts.js",
            "statistics.js",
            "icon.svg",
            "inline-video.png",
            "onest-cyrillic.woff2",
            "onest-latin.woff2",
        }:
            raise web.HTTPNotFound()
        return web.FileResponse(ASSETS / name, headers={"Cache-Control": "public, max-age=0, must-revalidate"})

    @routes.get("/healthz")
    async def health(request):
        return web.json_response({"ok": True})

    @routes.post("/api/auth")
    async def authenticate(request):
        body = await body_json(request, repository)
        user = validate_init_data(body.get("init_data", ""), service.settings.token, max_age=config.init_data_ttl)
        ttl = config.session_ttl
        if runtime is not None:
            # Login always requires fresh initData. Only authenticated activity can renew it.
            try:
                identity = verify_telegram_identity(body["init_data"], bot_id=service.bot.id)
            except TelegramIdentityError:
                raise web.HTTPUnauthorized() from None
            ttl = min(ttl, identity.auth_date + TELEGRAM_IDENTITY_MAX_AGE - time.time())
            if identity.owner_id != user["id"] or ttl <= 0:
                raise web.HTTPUnauthorized()
        key, now = user["id"], time.monotonic()
        since, count = auth_attempts.get(key, (now, 0))
        if now - since >= 60:
            since, count = now, 0
        if count >= 30:
            raise web.HTTPTooManyRequests(headers={"Retry-After": str(max(1, 60 - int(now - since)))})
        if key not in auth_attempts and len(auth_attempts) >= 4096:
            for old_key, (at, _) in list(auth_attempts.items()):
                if now - at >= 60:
                    del auth_attempts[old_key]
            if len(auth_attempts) >= 4096:
                raise web.HTTPTooManyRequests(headers={"Retry-After": "1"})
        auth_attempts[key] = (since, count + 1)
        owner = repository.ensure_owner(user["id"], user.get("language_code", "ru"))
        token, csrf = repository.create_session(user["id"], ttl)
        result = {
            "token": token,
            "csrf": csrf,
            "locked": bool(owner["pin_hash"]),
            "has_pin": bool(owner["pin_hash"]),
            "language": owner["language"],
            "user": {"id": user["id"], "first_name": user.get("first_name", "")},
        }
        if runtime is not None:
            result["language"] = T.normalize_language(user.get("language_code") or owner["language"])
            result["auto_lock"] = owner["auto_lock"]
            vault_access.bind_launch(token, user["id"], body["init_data"], int(time.time() + config.session_ttl))
        elif body.get("include_session") is True:
            result["session"] = session_payload(owner, result["locked"])
        return web.json_response(result)

    def session_payload(owner, locked):
        result = {
            "locked": locked,
            "has_pin": bool(owner["pin_hash"]),
            "language": owner["language"],
            "auto_lock": owner["auto_lock"],
        }
        if not locked:
            public_owner = repository.public_owner(owner["owner_id"])
            if public_owner.get("private_archive_pending") and paired_vault is not None and vault_candidate is not None:
                try:
                    vault_access.admit_owner(owner["owner_id"])
                except web.HTTPException:
                    pass
                else:
                    public_owner["private_archive_entry"] = True
            result.update(
                owner=public_owner,
                connections=repository.connections(owner["owner_id"]),
                bot_username=getattr(service, "bot_username", ""),
                operator=owner["owner_id"] in config.operators,
                deletion=repository.deletion_status(owner["owner_id"]),
            )
        return result

    @routes.get("/api/session")
    async def session_info(request):
        owner, session = request["owner"], request["session"]
        locked = bool(owner["pin_hash"] and session["unlocked_until"] <= time.time())
        return web.json_response(session_payload(owner, locked))

    # One API process. Serialize verification and resets per owner, never across body reads.
    credential_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def credential_lock(request) -> asyncio.Lock:
        return credential_locks.setdefault(request["owner"]["owner_id"], asyncio.Lock())

    def reserve_attempt(owner_id):
        if not repository.reserve_unlock_attempt(owner_id):
            raise web.HTTPTooManyRequests()

    def finish_unlock(request, owner):
        now = time.time()
        with repository.db:
            # Reopening a previously auto-locked session must not revive an old export.
            if owner["pin_hash"] and request["session"]["unlocked_until"] <= now:
                repository.db.execute(
                    "DELETE FROM archive_export_grants WHERE owner_id=? AND session_hash=?",
                    (owner["owner_id"], request["session"]["token_hash"]),
                )
            repository.db.execute("DELETE FROM archive_unlock_limits WHERE owner_id=?", (owner["owner_id"],))
            repository.db.execute(
                "UPDATE archive_sessions SET unlocked_until=? WHERE token_hash=? AND owner_id=?",
                (time.time() + owner["auto_lock"], request["session"]["token_hash"], owner["owner_id"]),
            )
        revoke_vault_proofs(request)

    async def check_pin(request, pin):
        owner = current_owner(request, repository)
        if owner["pin_hash"]:
            reserve_attempt(owner["owner_id"])
            valid = await asyncio.to_thread(verify_pin, pin, owner["pin_hash"], owner["pin_salt"])
            owner = current_owner(request, repository)
            if not valid:
                raise web.HTTPForbidden(reason="Invalid archive PIN")
        return owner

    @routes.post("/api/unlock")
    async def unlock(request):
        body = await body_json(request, repository)
        async with credential_lock(request):
            owner = await check_pin(request, body.get("pin", ""))
            finish_unlock(request, owner)
        return web.json_response({"ok": True})

    @routes.post("/api/unlock-biometric")
    async def unlock_biometric(request):
        body = await body_json(request, repository)
        credential = body.get("token", "")
        if not isinstance(credential, str) or len(credential) > 200:
            raise ValueError(T.ARCHIVE_WEB_INVALID_DEVICE_KEY)
        async with credential_lock(request):
            owner = current_owner(request, repository)
            reserve_attempt(owner["owner_id"])
            valid = repository.db.execute(
                "SELECT 1 FROM archive_biometrics WHERE owner_id=? AND device_id=? AND token_hash=?",
                (owner["owner_id"], str(body.get("device_id", ""))[:128], token_hash(credential)),
            ).fetchone()
            if not valid:
                raise web.HTTPForbidden(reason="Invalid biometric credential")
            finish_unlock(request, owner)
        return web.json_response({"ok": True})

    @routes.post("/api/lock")
    async def lock(request):
        async with credential_lock(request):
            with repository.db:
                repository.db.execute(
                    "UPDATE archive_sessions SET unlocked_until=0 WHERE token_hash=?",
                    (request["session"]["token_hash"],),
                )
            revoke_vault_proofs(request)
        return web.json_response({"ok": True})

    @routes.post("/api/activity")
    async def activity(request):
        with repository.db:
            repository.db.execute(
                "UPDATE archive_sessions SET unlocked_until=? WHERE token_hash=?",
                (time.time() + request["owner"]["auto_lock"], request["session"]["token_hash"]),
            )
        return web.json_response({"ok": True})

    @routes.post("/api/logout")
    async def logout(request):
        with repository.db:
            repository.db.execute(
                "DELETE FROM archive_sessions WHERE token_hash=?", (request["session"]["token_hash"],)
            )
        revoke_vault_proofs(request)
        return web.json_response({"ok": True})

    @routes.post("/api/pin")
    async def pin(request):
        return await update_pin(request, await body_json(request, repository))

    async def update_pin(request, body, actor=None):
        async with credential_lock(request):
            if actor is not None:
                vault_access.recheck(request, actor)
            checked = await check_pin(request, body.get("current_pin", ""))
            if checked["pin_hash"]:
                # An incorrect *new* PIN format is not a failed credential check.
                with repository.db:
                    repository.db.execute("DELETE FROM archive_unlock_limits WHERE owner_id=?", (checked["owner_id"],))
            new_pin = body.get("new_pin")
            if not isinstance(new_pin, str):
                raise ValueError(T.ARCHIVE_AUTH_PIN_LENGTH)
            encoded, salt = await asyncio.to_thread(hash_pin, new_pin) if new_pin else (None, None)
            if actor is not None:
                vault_access.recheck(request, actor)
            owner, session = current_owner(request, repository), request["session"]
            with repository.db:
                repository.db.execute(
                    "UPDATE archive_owners SET pin_hash=?,pin_salt=? WHERE owner_id=?",
                    (encoded, salt, owner["owner_id"]),
                )
                repository.db.execute(
                    "DELETE FROM archive_sessions WHERE owner_id=? AND token_hash<>?",
                    (owner["owner_id"], session["token_hash"]),
                )
                repository.db.execute("DELETE FROM archive_biometrics WHERE owner_id=?", (owner["owner_id"],))
                repository.db.execute(
                    "UPDATE archive_sessions SET unlocked_until=? WHERE token_hash=?",
                    (time.time() + owner["auto_lock"], session["token_hash"]),
                )
            revoke_vault_proofs(request)
        return web.json_response({"ok": True})

    @routes.post("/api/biometric")
    async def biometric(request):
        body = await body_json(request, repository)
        async with credential_lock(request):
            owner = current_owner(request, repository)
            if not owner["pin_hash"]:
                raise ValueError(T.ARCHIVE_WEB_PIN_REQUIRED)
            device = body.get("device_id", "")
            if not isinstance(device, str) or not 1 <= len(device) <= 128:
                raise ValueError(T.ARCHIVE_WEB_INVALID_DEVICE_ID)
            token = new_token()
            with repository.db:
                repository.db.execute(
                    "INSERT OR REPLACE INTO archive_biometrics VALUES (?,?,?)",
                    (owner["owner_id"], device, token_hash(token)),
                )
        return web.json_response({"token": token})

    @routes.get("/api/chats")
    async def chats(request):
        owner_id = request["owner"]["owner_id"]
        lookup = repository.chat_options if request.query.get("summary") == "1" else repository.chats
        response = {"items": lookup(owner_id, query=request.query.get("q", ""))}
        if "chat" in request.query:
            selected = repository.chat(owner_id, number(request, "chat"))
            response["selected_chat"] = selected["id"] if selected else 0
        return web.json_response(response)

    @routes.post("/api/events/{id:[0-9]+}/delete")
    async def delete_event(request):
        body = await body_json(request, repository)
        confirm_deletion(body, "delete_event")
        owner = request["owner"]["owner_id"]
        async with service.owner_lock(owner):
            current_owner(request, repository)
            repository.purge_event(owner, int(request.match_info["id"]))
            service.cleanup_owner_blobs(owner)
        return web.json_response({"ok": True, **repository.deletion_status(owner)})

    @routes.post("/api/messages/{id:[0-9]+}/favorite")
    async def favorite(request):
        body = await body_json(request, repository)
        if type(body.get("value")) is not bool:
            raise ValueError(T.ARCHIVE_WEB_BOOLEAN_REQUIRED)
        owner, identifier = request["owner"]["owner_id"], int(request.match_info["id"])
        if not repository.retained(owner, identifier):
            raise LookupError()
        repository.favorite(owner, identifier, body["value"])
        return web.json_response({"ok": True})

    @routes.post("/api/messages/{id:[0-9]+}/delete")
    async def delete_message(request):
        body = await body_json(request, repository)
        confirm_deletion(body, "delete_message")
        owner = request["owner"]["owner_id"]
        async with service.owner_lock(owner):
            current_owner(request, repository)
            identifier = int(request.match_info["id"])
            if not repository.retained(owner, identifier):
                raise LookupError()
            repository.purge_message(owner, identifier)
            service.cleanup_owner_blobs(owner)
        return web.json_response({"ok": True, **repository.deletion_status(owner)})

    @routes.patch("/api/chats/{id:[0-9]+}")
    async def chat_settings(request):
        body = await body_json(request, repository)
        if body.get("excluded"):
            raise ValueError(T.ARCHIVE_WEB_EXCLUDE_REQUIRES_CONFIRMATION)
        return web.json_response(
            repository.update_chat(request["owner"]["owner_id"], int(request.match_info["id"]), body)
        )

    @routes.post("/api/chats/{id:[0-9]+}/delete")
    async def delete_chat(request):
        body = await body_json(request, repository)
        confirm_deletion(body, "delete_chat_history")
        days, exclude = body.get("days", 0), body.get("exclude", False)
        if type(days) is not int or days not in {0, 1, 3} or type(exclude) is not bool:
            raise ValueError(T.ARCHIVE_WEB_INVALID_QUERY)
        owner, chat_id = request["owner"]["owner_id"], int(request.match_info["id"])
        async with service.owner_lock(owner):
            current_owner(request, repository)
            repository.purge_chat(
                owner,
                chat_id,
                since=time.time() - days * 86400 if days else 0,
                exclude=exclude,
            )
            service.cleanup_owner_blobs(owner)
        return web.json_response({"ok": True, **repository.deletion_status(owner)})

    def archive_media(request):
        media = repository.media(request["owner"]["owner_id"], request.match_info["id"])
        if media is None:
            raise LookupError()
        return media

    def local_media_file(media):
        path = service.blob_store.path(media["owner_id"], media["local_path"])
        if not path.is_file():
            raise LookupError()
        return path

    @routes.get("/api/media/{id:[a-f0-9]{32}}/file")
    async def media_file(request):
        media = archive_media(request)
        if not media["local_path"]:
            key, fallback = (
                ("protected_media", T.ARCHIVE_WEB_PROTECTED_MEDIA)
                if media["protected"]
                else ("remote_media", T.ARCHIVE_WEB_REMOTE_MEDIA)
            )
            return api_problem(request, 409, key, key, fallback)
        safe_mime = (
            media["mime_type"]
            if media["mime_type"]
            in {
                "image/jpeg",
                "image/png",
                "image/webp",
                "image/gif",
                "image/avif",
                "video/mp4",
                "video/webm",
                "audio/ogg",
                "audio/mpeg",
                "audio/mp4",
            }
            else "application/octet-stream"
        )
        headers = {"Content-Type": safe_mime}
        if safe_mime == "application/octet-stream":
            headers["Content-Disposition"] = "attachment"
        ref = BlobRef(media["owner_id"], media["id"], media["size"])
        if media["local_path"] != ref.relative:
            # Only known local storage may still have pre-port filenames. Never retry a stream as a file.
            store = service.blob_store
            if attachment_reader is not None or type(store) is not LocalBlobStore or store.root != service.root:
                raise LookupError()
            path = local_media_file(media)
            if re.fullmatch(r"[a-f0-9]{32}", path.name):
                raise LookupError()
            # FileResponse may select precompressed siblings automatically.
            for suffix in (".gz", ".br"):
                sibling = path.with_name(path.name + suffix)
                if sibling.is_symlink() or sibling.exists():
                    raise LookupError()
            return web.FileResponse(path, headers=headers)

        def recheck():
            current_owner(request, repository)
            current = archive_media(request)
            if current["local_path"] != ref.relative or current["size"] != ref.size:
                raise LookupError()

        response = web.StreamResponse(headers=headers)
        response_headers(request, response)
        reader = service.blob_store if attachment_reader is None else attachment_reader
        return await stream_attachment(request, response, reader, ref, int(media["created_at"]), recheck)

    @routes.get("/api/media/{id:[a-f0-9]{32}}/preview", allow_head=False)
    async def media_preview(request):
        media = archive_media(request)
        if media["mime_type"] not in VIDEO_FORMATS or not media["local_path"]:
            raise LookupError()

        def authorize():
            current_owner(request, repository)
            current = archive_media(request)
            if current["local_path"] != media["local_path"] or current["size"] != media["size"]:
                raise LookupError()

        if service.protected:
            ref = bound_ref(media)
            path = service.protected.encrypted_path(ref)
            if not path.is_file():
                raise LookupError()
            preview = await service.previews.get(
                path, media["mime_type"], materialize=lambda: service.scratch.preview(service.protected, ref, authorize)
            )
        else:
            preview = await service.previews.get(local_media_file(media), media["mime_type"])
        # Both decryption and rendering may yield while an owner deletes or locks the session.
        authorize()
        if preview is None:
            return web.Response(status=204)
        return web.Response(body=preview, content_type="image/webp")

    @routes.post("/api/media/{id:[a-f0-9]{32}}/delete")
    async def delete_media(request):
        body = await body_json(request, repository)
        if body != {"confirmation": "delete_media"}:
            raise ValueError(T.ARCHIVE_WEB_DELETE_CONFIRMATION_REQUIRED)
        owner = request["owner"]["owner_id"]
        async with service.owner_lock(owner):
            current_owner(request, repository)
            media, events_removed = repository.purge_media(owner, request.match_info["id"])
            service.cleanup_deleted_media(owner, media)
        return web.json_response({"ok": True, "events_removed": events_removed})

    @routes.post("/api/media/{id:[a-f0-9]{32}}/send")
    async def send_media(request):
        return queue_media_send(request)

    @routes.post("/api/media/{id:[a-f0-9]{32}}/send/confirm")
    async def confirm_media_send(request):
        body = await body_json(request, repository)
        previous, created_at = body.get("task_id"), body.get("created_at")
        if (
            body.get("checked_chat") is not True
            or type(previous) is not int
            or not 0 < previous <= 10**16
            or type(created_at) not in {int, float}
            or not 0 < created_at < 10**11
        ):
            raise ValueError(T.ARCHIVE_WEB_SEND_RETRY_CHECK_CHAT)
        return queue_media_send(request, (previous, created_at))

    def queue_media_send(request, confirmed_retry=None):
        owner, identifier = request["owner"]["owner_id"], request.match_info["id"]
        media = repository.media(owner, identifier)
        if media is None:
            raise LookupError()
        service.check_media_send(media)
        job = repository.request_media(owner, identifier, retry=False, confirmed_retry=confirmed_retry)
        if not job:
            raise web.HTTPTooManyRequests(headers={"Retry-After": "60"})
        return web.json_response({"task_id": job, "status": repository.task(owner, job)["status"]}, status=202)

    @routes.post("/api/media/{id:[a-f0-9]{32}}/retry")
    async def retry_media(request):
        owner, identifier = request["owner"]["owner_id"], request.match_info["id"]
        media = repository.media(owner, identifier)
        if media is None:
            raise LookupError()
        job = repository.request_media(owner, identifier, retry=True)
        if not job:
            raise web.HTTPTooManyRequests(headers={"Retry-After": "60"})
        return web.json_response({"task_id": job}, status=202)

    @routes.get("/api/stats")
    async def stats(request):
        options = {"days": number(request, "days", 30, 3660), "chat_id": number(request, "chat")}
        owner = request["owner"]
        try:
            if "group" in request.query:
                if "start" in request.query or "end" in request.query:
                    raise ValueError
                dates = (
                    (request.query["date_start"], request.query["date_end"])
                    if ("date_start" in request.query or "date_end" in request.query)
                    else None
                )
                return web.json_response(
                    dashboard_for(repository, owner, dates=dates, group=request.query["group"], **options)
                )
            if "date_start" in request.query or "date_end" in request.query:
                options["start"], options["end"] = date_bounds(
                    owner, request.query["date_start"], request.query["date_end"]
                )
            elif "start" in request.query or "end" in request.query:
                options.update(start=float(request.query["start"]), end=float(request.query["end"]))
        except (KeyError, ValueError, OverflowError) as error:
            raise ValueError(T.ARCHIVE_WEB_INVALID_QUERY) from error
        return web.json_response(statistics_for(repository, request["owner"]["owner_id"], **options))

    @routes.post("/api/stats/delete")
    async def delete_stats(request):
        body = await body_json(request, repository)
        confirm_deletion(body, "reset_statistics")
        owner = request["owner"]["owner_id"]
        require_legacy_archive(owner)
        repository.reset_statistics(owner)
        return web.json_response({"ok": True})

    @routes.post("/api/history/delete")
    async def clear_history(request):
        body = await body_json(request, repository)
        confirm_deletion(body, "clear_history")
        owner = request["owner"]["owner_id"]
        async with service.owner_lock(owner):
            current_owner(request, repository)
            require_legacy_archive(owner)
            repository.clear_history(owner)
            service.cleanup_owner_blobs(owner)
        return web.json_response({"ok": True, **repository.deletion_status(owner)})

    @routes.patch("/api/settings")
    async def settings(request):
        body = await body_json(request, repository)
        if body.get("enabled") and not request["owner"]["enabled"]:
            if body.pop("consent", "") != "archive-permitted-chats":
                raise ValueError(T.ARCHIVE_WEB_ARCHIVE_CONSENT_REQUIRED)
        else:
            body.pop("consent", None)
        return web.json_response(repository.update_owner(request["owner"]["owner_id"], body))

    @routes.post("/api/export")
    async def export(request):
        body = await body_json(request, repository)
        format_name, chat_id = body.get("format", "json"), body.get("chat_id", 0)
        if (
            not isinstance(format_name, str)
            or format_name not in FORMATS
            or type(chat_id) is not int
            or not 0 <= chat_id < 2**63
        ):
            raise ValueError(T.ARCHIVE_WEB_EXPORT_FORMAT_REQUIRED)
        owner = request["owner"]["owner_id"]
        require_legacy_archive(owner)
        if chat_id and not repository.chat(owner, chat_id):
            raise LookupError()
        task_id = repository.request_export(
            owner, {"format": format_name, "chat_id": chat_id}, session_hash=request["session"]["token_hash"]
        )
        return web.json_response({"task_id": task_id}, status=202)

    @routes.get("/api/tasks/{id:[0-9]+}")
    async def task(request):
        row = repository.task(request["owner"]["owner_id"], int(request.match_info["id"]))
        if row is None:
            raise LookupError()
        return web.json_response(row)

    @routes.post("/api/vault")
    async def vault(request):
        body = await body_json(request, repository)
        if type(body.get("chat_id")) is not int or not -(2**63) <= body["chat_id"] < 0:
            raise ValueError(T.ARCHIVE_WEB_VAULT_ID_REQUIRED)
        async with service.owner_lock(request["owner"]["owner_id"]):
            owner = current_owner(request, repository)
            await service.bind_vault(
                owner["owner_id"], body["chat_id"], reauthorize=lambda: current_owner(request, repository)
            )
        return web.json_response({"ok": True})

    @routes.post("/api/vault/request")
    async def vault_request(request):
        return web.json_response(
            {"task_id": repository.enqueue(request["owner"]["owner_id"], "vault_prompt", {})}, status=202
        )

    @routes.post("/api/delete-me")
    async def delete_me(request):
        body = await body_json(request, repository)
        confirm_deletion(body, "delete_archive")
        owner = request["owner"]["owner_id"]
        async with service.owner_lock(owner):
            current_owner(request, repository)
            require_legacy_archive(owner)
            repository.update_owner(owner, {"enabled": False})
            repository.purge_owner(owner)
            service.cleanup_owner_blobs(owner)
            for root in (service.exports, service.uploads):
                path = root / str(owner)
                if path.exists():
                    remove_directory(path, root)
        return web.json_response({"ok": True, **repository.deletion_status(owner)})

    @routes.get("/api/operator")
    async def operator(request):
        if request["owner"]["owner_id"] not in config.operators:
            raise web.HTTPForbidden()
        now = time.time()
        return web.json_response(
            {
                "owners": repository.db.execute("SELECT count(*) FROM archive_owners").fetchone()[0],
                "messages": repository.db.execute("SELECT count(*) FROM archive_messages").fetchone()[0],
                "tasks": [
                    dict(row)
                    for row in repository.db.execute(
                        """SELECT kind,status,count(*) AS count,max(attempts) AS max_attempts,
                        max(0,cast(?-min(created_at) AS INTEGER)) AS oldest_seconds
                        FROM archive_tasks GROUP BY kind,status ORDER BY kind,status""",
                        (now,),
                    )
                ],
                "media": [
                    dict(row)
                    for row in repository.db.execute(
                        """SELECT status,count(*) AS count,sum(CASE WHEN local_path IS NULL THEN 0 ELSE size END) AS bytes
                        FROM archive_media GROUP BY status"""
                    )
                ],
                "vault_cleanup": [
                    dict(row)
                    for row in repository.db.execute(
                        "SELECT state,count(*) AS count FROM archive_vault_copies WHERE state!='live' GROUP BY state"
                    )
                ],
                "errors": [
                    dict(row)
                    for row in repository.db.execute(
                        "SELECT code,count,last_at FROM archive_errors ORDER BY last_at DESC LIMIT 30"
                    )
                ],
            }
        )

    runtime = getattr(service, "vault_runtime", None)
    if runtime is not None:
        if vault_access is None or vault_candidate is None:
            raise RuntimeError("Private Vault routes missing")

        from archive.private_vault_owner_erasure_http import private_vault_clear_routes

        app.add_routes(private_vault_clear_routes(vault_access, runtime.clear))
        from archive.private_vault_record_erasure_http import private_vault_attachment_erasure_routes

        app.add_routes(private_vault_attachment_erasure_routes(vault_access, runtime.clear))
        from archive.account_actions import routes as action_routes
        from archive.account_privacy import privacy_routes

        app.add_routes(privacy_routes(vault_access, runtime))
        app.add_routes(action_routes(vault_access, service))
        from archive.private_vault_transfer import transfer_status_routes

        app.add_routes(transfer_status_routes(vault_access, runtime))

        @routes.post("/api/private-vault/v2/preferences")
        async def account_preferences(request):
            actor, _, body = await vault_access.authorize(
                request, protocol="threaddock.account.preferences.v1", fields={"auto_lock"}
            )
            seconds = body["auto_lock"]
            if type(seconds) is not int or not 30 <= seconds <= 3600:
                raise web.HTTPBadRequest()
            vault_access.recheck(request, actor)
            # Never extend an unlocked session, including on another device.
            with repository.db:
                repository.db.execute(
                    "UPDATE archive_owners SET auto_lock=? WHERE owner_id=?", (seconds, actor.owner_id)
                )
                repository.db.execute(
                    "UPDATE archive_sessions SET unlocked_until=min(unlocked_until,?) WHERE owner_id=?",
                    (time.time() + seconds, actor.owner_id),
                )
            return web.json_response({"ok": True})

        @routes.post("/api/private-vault/v2/pin")
        async def account_pin(request):
            actor, _, body = await vault_access.authorize(
                request, protocol="threaddock.account.pin.v1", fields={"current_pin", "new_pin"}
            )
            return await update_pin(request, body, actor)

        @routes.post("/api/private-vault/v2/activity")
        async def account_activity(request):
            actor, _, _ = await vault_access.authorize(request, protocol="threaddock.account.activity.v1", fields=set())
            now = vault_access.recheck(request, actor)
            session = request["session"]
            owner = request["owner"]
            deadline = session["expires_at"]
            if request["launch_deadline"]:
                deadline = min(request["launch_deadline"], now + TELEGRAM_IDENTITY_MAX_AGE)
            with repository.db:
                repository.db.execute(
                    "UPDATE archive_sessions SET unlocked_until=?,expires_at=? WHERE token_hash=? AND owner_id=?",
                    (min(deadline, now + owner["auto_lock"]), deadline, session["token_hash"], actor.owner_id),
                )
            from archive import account_actions
            from prototypes.private_vault.timeline_index import account_revision

            options = account_actions._get(repository.db, account_actions.SETTINGS + str(actor.owner_id)) or {}
            return web.json_response(
                {"expires": int(deadline), **account_revision(runtime.db, actor.owner_id, options.get("ordinary"), now)}
            )

        @routes.post("/api/private-vault/v2/account")
        async def account(request):
            actor, _, _ = await vault_access.authorize(request, protocol="threaddock.account.v1", fields=set())
            return web.json_response({"owner": actor.owner_id, "wrap": runtime.account_wrap(actor.owner_id)})

    app.add_routes(routes)
    app.add_routes(timeline_routes(repository.timeline))
    app.add_routes(detail_routes(repository.detail))
    if vault_access is not None:
        if vault_access.ordinary:
            service.history_cache = vault_access.ordinary
        app[PRIVATE_VAULT_HTTP_ACCESS] = vault_access
        if private_vault is not None:
            app.add_routes(PrivateVaultHTTP(private_vault, vault_access).routes())
        if paired_vault is not None:
            app.add_routes(PairedPrivateVaultHTTP(paired_vault, vault_access).routes())
            if vault_candidate is not None:
                app.add_routes(vault_candidate.routes(vault_access))
    return app


async def start_web_server(service):
    vault = service.vault_runtime
    app = vault.stack.web_app(service, assets=vault.assets)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, service.config.host, service.config.port).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner
