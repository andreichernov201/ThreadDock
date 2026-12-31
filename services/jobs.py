"""Parallel preparation with persistent, ordered delivery per conversation."""

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import ClientConnectorError

from config import Settings
from core import texts as T
from core.errors import MediaError, MissingAsset
from core.logging import log_context
from core.models import Job, RenderOptions
from services.access import job_origin_permitted
from services.apify_fallback import FALLBACK_PREFIX
from services.apify_requests import apify_link
from services.cookies import job_permitted
from services.delivery import TelegramDelivery
from services.links import LinkError, normalize_url
from services.media_failures import classify
from services.media_ipc import media_budget
from services.phase_metrics import KEY, PhaseMetrics
from services.pipeline import KeyedLocks, MediaPipeline
from services.ports import JobQueueStore, JobState
from services.publication_manifest import PublicationManifest, incomplete_album

logger = logging.getLogger(__name__)


class JobQueue:
    def __init__(
        self,
        settings: Settings,
        database: JobQueueStore,
        pipeline: MediaPipeline,
        delivery: TelegramDelivery,
        *,
        prepare_activity: Callable[[Job], AbstractContextManager[None]] | None = None,
    ):
        self.settings, self.database, self.pipeline, self.delivery = settings, database, pipeline, delivery
        self.prepare_activity = prepare_activity or (lambda _: nullcontext())
        self.metrics = PhaseMetrics()
        self.stopping = asyncio.Event()
        self.changed = asyncio.Event()
        self.tasks: list[asyncio.Task] = []
        self.prepared = {}
        self.processing: dict[int, asyncio.Task] = {}
        self.delivery_locks = KeyedLocks()

    def _active_job(self, job_id: int) -> JobState:
        row = self.database.get_job(job_id)
        if row is None:
            raise RuntimeError("Claimed job disappeared")
        return row

    def start(self) -> None:
        self.database.recover()
        self.pipeline.clean_work()
        self.tasks = [
            asyncio.create_task(self._worker(), name=f"download-{index}") for index in range(self.settings.workers)
        ]
        self.tasks.extend(
            asyncio.create_task(self._delivery_worker(), name=f"deliver-{i}") for i in range(self.settings.workers)
        )
        self.tasks.append(asyncio.create_task(self._maintenance(), name="maintenance"))

    async def close(self) -> None:
        self.stopping.set()
        self.wake()
        if not self.tasks:
            return
        _, pending = await asyncio.wait(self.tasks, timeout=self.settings.shutdown_timeout)
        for task in pending:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def stop_chat_tool_downloads(self, requester_id: int, chat_id: int, business_id: str) -> int:
        identifiers = self.database.cancel_chat_tool_downloads(requester_id, chat_id, business_id)
        for identifier in identifiers:
            self.prepared.pop(identifier, None)
            if task := self.processing.get(identifier):
                task.cancel()
        if identifiers:
            self.wake()
        return len(identifiers)

    async def _idle(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stopping.wait(), seconds)
        except TimeoutError:
            pass

    def wake(self) -> None:
        self.changed.set()

    async def _wait_for_work(self, seconds: float = 1) -> None:
        try:
            async with asyncio.timeout(seconds):
                await self.changed.wait()
        except TimeoutError:
            pass

    async def _worker(self) -> None:
        while not self.stopping.is_set():
            self.changed.clear()
            # A small protected tmpfs cannot pin multiple lookahead generations
            # while the oldest item is waiting for a source cooldown.
            parallel = self.settings.storage_mode != "sqlcipher" or self.settings.media_disk_spool is not None
            if not parallel and len(self.prepared) >= self.settings.workers:
                # The send workers already have their next generation. Do not
                # fill protected tmpfs with work waiting for slow Telegram sends.
                await self._wait_for_work()
                continue
            job = self.database.claim(parallel=parallel)
            if job is None:
                await self._wait_for_work(self.database.retry_poll_interval(parallel=parallel))
                continue
            task = asyncio.create_task(self._process(job, prepare_only=True))
            self.processing[job.id] = task
            try:
                await task
            except asyncio.CancelledError:
                row = self.database.get_job(job.id)
                if self.stopping.is_set() or row is None or row["status"] != "cancelled":
                    raise
            finally:
                self.processing.pop(job.id, None)
                self.wake()

    async def _delivery_worker(self) -> None:
        while not self.stopping.is_set():
            self.changed.clear()
            job = self.database.claim_ready()
            if job is None:
                await self._wait_for_work()
                continue
            try:
                await self._deliver_ready(job)
            finally:
                self.wake()

    def _delivery_identity(self, job: Job) -> str:
        # A mirrored route can have a different audience. Compare publication
        # identities only, never use the other side's files or Telegram IDs.
        # Older unscoped aliases are evidence only. A mirror may have different
        # render preferences, so compare the publication before rendering.
        alias = (
            self.database.get_cache_alias(job.cache_key)
            or self.database.get_cache_alias(job.cache_scope.stored_key(job.media_key, legacy=True))
            or self.database.get_cache_alias(job.media_key)
        )
        if alias:
            return normalize_url(alias[1]).cache_key
        return job.publication_digest or normalize_url(job.url).cache_key

    def _complete(self, job: Job, bundle) -> None:
        # Alternative-format buttons may need to fetch again after eviction.
        # With no buttons, only equality evidence for mirrored posts is needed.
        digest = ""
        if TelegramDelivery.keyboard(job, bundle) is None:
            try:
                digest = normalize_url(job.url).cache_key
            except LinkError:
                # A legacy source must not undo an acknowledged delivery.
                pass
        self.database.complete_job(job.id, publication_digest=digest)

    def _has_matching_delivery(self, job: Job) -> bool:
        if job.progress:
            return False
        previous = self.database.related_deliveries(job.id)
        if not previous:
            return False
        identity = self._delivery_identity(job)
        return any(self._delivery_identity(other) == identity for other in previous)

    async def _deliver_ready(self, job: Job) -> None:
        with T.use_language(job.destination.language):
            self.database.pause_request(job.id)
            key = self.database.business_lock(job.id, f"{job.destination.business_id}:{job.destination.chat_id}")
            async with self.delivery_locks.hold(key):
                row = self._active_job(job.id)
                if row["status"] == "cancelled":
                    self.prepared.pop(job.id, None)
                    return
                if not job_permitted(self.settings, job) or not job_origin_permitted(self.settings, self.database, job):
                    self.prepared.pop(job.id, None)
                    self.database.status(job.id, "cancelled", "permission_revoked")
                    return
                try:
                    duplicate = self._has_matching_delivery(job)
                except LinkError:
                    # An obsolete alias cannot establish that this send is safe.
                    self.prepared.pop(job.id, None)
                    self.database.status(job.id, "cancelled", "invalid_delivery_identity")
                    return
                if duplicate:
                    self.prepared.pop(job.id, None)
                    self.database.status(job.id, "cancelled", "duplicate_delivered")
                    return
                if row["error_code"]:
                    await self._notify(
                        job, self._failure_text(row["error_code"], bool(row["retryable"])), retry=bool(row["retryable"])
                    )
                    self.database.status(job.id, "failed", row["error_code"])
                    return
                bundle = (
                    self.prepared.pop(job.id, None)
                    or self.delivery.cached(job)
                    or self.database.get_cache(job.cache_key)
                )
                if bundle is None:
                    self.database.status(job.id, "queued")
                    return
                self.database.status(job.id, "running")
                await self._process(job, bundle=bundle)

    def _failure_text(self, code: str, retryable: bool) -> str:
        if code == "apify_public_unverified":
            return T.text("HANDLERS_APIFY_UNVERIFIED")
        if code == "apify_budget":
            return T.text("HANDLERS_APIFY_BUDGET")
        if code == "apify_rate_limited":
            return T.text("HANDLERS_APIFY_RATE_LIMITED")
        if code == "apify_uncertain":
            return T.text("HANDLERS_APIFY_LOST")
        if code in {"apify_invalid_response", "apify_unavailable"}:
            return T.text("HANDLERS_APIFY_FAILED")
        if code == "no_photos":
            return T.text("DOWNLOAD_NO_PHOTOS")
        if code == "no_audio":
            return T.text("DOWNLOAD_NO_AUDIO")
        if code == "live_unsupported":
            return T.text("DOWNLOAD_LIVE_UNSUPPORTED")
        if code == "request_expired":
            return T.text("DOWNLOAD_TIME_LIMIT").format(seconds=int(self.settings.request_timeout))
        if code == "internal_error":
            return T.text("SERVICES_JOBS_INTERNAL_ERROR")
        if code == "file_too_large":
            return T.text("DOWNLOAD_TOO_LARGE")
        if code == "source_rate_limited":
            return T.text("DOWNLOAD_SOURCE_RATE_LIMITED")
        if code == "instagram_share_login_required":
            return T.text("DOWNLOAD_INSTAGRAM_DIRECT_LINK")
        if retryable:
            return T.text("DOWNLOAD_TRY_LATER")
        if code in {
            "unavailable",
            "authentication",
            "source_blocked",
            "source_http",
            "source_not_found",
            "photo_metadata_missing",
        }:
            return T.text("DOWNLOAD_UNAVAILABLE")
        return T.text("DOWNLOAD_FAILED")

    async def _process(self, job: Job, *, prepare_only: bool = False, bundle=None) -> None:
        with (
            T.use_language(job.destination.language),
            log_context(
                job=job.id,
                business=bool(job.destination.business_id),
                mode=job.mode,
                attempt=job.attempts,
            ),
        ):
            start = time.monotonic()
            try:
                await self._run_job(job, prepare_only=prepare_only, bundle=bundle)
            finally:
                self.metrics.observe(prepare_only, time.monotonic() - start)

    async def _run_job(self, job: Job, *, prepare_only: bool = False, bundle=None) -> None:
        started = time.monotonic()
        stage = "permission"
        try:
            if self._active_job(job.id)["status"] == "cancelled":
                return
            remaining = self.database.request_remaining(job.id, self.settings.request_timeout)
            if remaining <= 0:
                await self._expire(job, defer=prepare_only)
                return
            async with media_budget(remaining):
                if (
                    not job_permitted(self.settings, job)
                    or not job_origin_permitted(self.settings, self.database, job)
                    or not self.delivery.permitted(job.destination)
                ):
                    raise MediaError(T.text("SERVICES_JOBS_CHAT_DISABLED"), code="permission_revoked")
                manifest = self._source_manifest(job)
                bundle = bundle or self.delivery.cached(job)
                if bundle is not None and manifest is not None and not manifest.matches(bundle):
                    bundle = None
                if prepare_only:
                    self.metrics.counts["prepared"] += 1
                    self.metrics.counts["telegram_hits"] += int(bool(bundle))
                    self.metrics.counts["retried"] += int(job.attempts > 1)
                logger.info("download_start cache=%s progress=%s", "telegram" if bundle else "miss", job.progress)
                if bundle is None:
                    stage = "download"
                    bundle = await self._fetch(job, manifest=manifest)
                if self._active_job(job.id)["status"] == "cancelled":
                    return
                if not job_origin_permitted(self.settings, self.database, job):
                    raise MediaError(T.text("SERVICES_JOBS_CHAT_DISABLED"), code="permission_revoked")
                if prepare_only:
                    self.prepared[job.id] = bundle
                    self.database.status(job.id, "ready")
                    return
                try:
                    stage = "delivery"
                    with self.pipeline.using(bundle):
                        await self.delivery.deliver(job, bundle)
                except MissingAsset:
                    row = self._active_job(job.id)
                    if row["business_request_id"] and not row["progress"]:
                        # Rebuild through a preparation worker. Holding the
                        # conversation lock during a refetch would prevent an
                        # already-ready second connection from winning.
                        self.database.delete_cache(job.cache_key)
                        self.database.status(job.id, "queued", "cache_miss")
                        return
                    bundle = await self._fetch(job, force=True, manifest=manifest)
                    row = self._active_job(job.id)
                    with self.pipeline.using(bundle):
                        await self.delivery.deliver(replace(job, progress=row["progress"]), bundle)
                self._complete(job, bundle)
                logger.info("download_done elapsed_ms=%s", round((time.monotonic() - started) * 1000))
                active = self.settings.request_timeout - self.database.request_remaining(
                    job.id, self.settings.request_timeout
                )
                logger.info("media_stage stage=active_request outcome=ok elapsed_ms=%d", round(active * 1000))
        except TimeoutError:
            await self._expire(job, bundle, defer=prepare_only)
        except asyncio.CancelledError:
            row = self._active_job(job.id)
            if row["status"] != "sending":
                self.database.pause_request(job.id)
            status = "uncertain" if row["status"] == "sending" else "ready" if not prepare_only and bundle else "queued"
            self.database.status(job.id, status, None if status == "ready" else "shutdown")
            raise
        except TelegramRetryAfter as error:
            delay = error.retry_after + 1
            if self.database.request_remaining(job.id, self.settings.request_timeout) <= delay:
                # Telegram explicitly rejected this request, so no upload is in flight.
                self.database.status(job.id, "running")
                await self._expire(job, bundle, defer=prepare_only)
            elif job.attempts <= self.settings.retries:
                self.database.status(job.id, "queued", "telegram_rate_limit", delay=delay)
            else:
                self.database.status(job.id, "failed", "telegram_rate_limit")
                self.database.offer_retry(job.id)
                await self._notify(job, T.text("DOWNLOAD_TRY_LATER"), retry=True)
        except (TelegramNetworkError, TelegramServerError) as error:
            cause = error.__cause__
            logger.warning(
                "telegram_transport stage=%s type=%s cause=%s", stage, type(error).__name__, type(cause).__name__
            )
            if isinstance(cause, ClientConnectorError):
                # Connection establishment failed: Telegram has received no HTTP
                # request. Retrying this case cannot duplicate an accepted upload.
                if (
                    job.attempts <= self.settings.retries
                    and self.database.request_remaining(job.id, self.settings.request_timeout) > 2
                ):
                    self.database.status(job.id, "queued", "telegram_connect", delay=2)
                else:
                    self.database.status(job.id, "failed", "telegram_connect")
                    self.database.offer_retry(job.id)
                    await self._notify(job, T.text("DOWNLOAD_TRY_LATER"), retry=True)
            else:
                self.database.status(job.id, "uncertain", "delivery_uncertain")
                await self._notify(job, T.text("SERVICES_JOBS_SEND_UNCERTAIN"))
        except (TelegramForbiddenError, TelegramBadRequest) as error:
            self.database.status(job.id, "failed", "telegram_rejected")
            logger.warning("job=%s Telegram rejected delivery type=%s", job.id, type(error).__name__)
            if not isinstance(error, TelegramForbiddenError):
                await self._notify(job, T.text("SERVICES_JOBS_FILE_REJECTED"))
        except MediaError as error:
            if stage == "download" and job.cache_scope.apify:
                error.retryable = False
            if error.code == "business_standby":
                self.database.status(job.id, "ready")
                return
            if error.code == "permission_revoked":
                self.database.status(job.id, "cancelled", error.code)
                return
            remaining = self.database.request_remaining(job.id, self.settings.request_timeout)
            delay = max(min(30, 2**job.attempts), error.retry_after or 0)
            if error.code == "request_expired" or remaining <= 0 or (error.retryable and remaining <= delay):
                await self._expire(job, bundle, defer=prepare_only)
                return
            will_retry = error.retryable and job.attempts <= self.settings.retries
            if will_retry:
                self.database.status(job.id, "queued", error.code, delay=delay)
            else:
                self.database.status(job.id, "failed", error.code)
                if error.retryable:
                    self.database.offer_retry(job.id)
                message = self._failure_text(error.code, error.retryable)
                if prepare_only:
                    self.database.status(job.id, "ready", error.code)
                else:
                    await self._notify(job, message, retry=error.retryable)
            logger.warning(
                "download_failed stage=%s code=%s retryable=%s platform=%s disposition=%s elapsed_ms=%s",
                stage,
                error.code,
                error.retryable,
                classify(job.url),
                "retry_queued" if will_retry else "failed",
                round((time.monotonic() - started) * 1000),
            )
        except Exception:
            # SafeFormatter drops exception text and preserves code locations.
            row = self._active_job(job.id)
            self.database.status(job.id, "uncertain" if row["status"] == "sending" else "failed", "internal_error")
            logger.exception("download_failed stage=%s code=internal_error", stage)
            if prepare_only:
                self.database.status(job.id, "ready", "internal_error")
            else:
                await self._notify(job, T.text("SERVICES_JOBS_INTERNAL_ERROR"))
        finally:
            for prepared_id in list(self.prepared):
                row = self.database.get_job(prepared_id)
                if row is None or row["status"] == "cancelled":
                    self.prepared.pop(prepared_id, None)
            for processing_id, task in list(self.processing.items()):
                if task is not asyncio.current_task() and not task.done() and not task.cancelling():
                    row = self.database.get_job(processing_id)
                    if row and row["status"] == "cancelled":
                        task.cancel()

    def _source_manifest(self, job: Job) -> PublicationManifest | None:
        row = self._active_job(job.id)
        recorded = row["source_manifest"]
        if not recorded and not (row["request_key"].startswith(("apify:", "instagram:")) and apify_link(job.url)):
            return None

        def persist(kinds, identity):
            if not self.database.bind_source_manifest(job.id, kinds, identity):
                raise incomplete_album()

        return PublicationManifest(
            tuple(recorded.split(",")) if recorded else (), persist, identity=row["source_identity"]
        )

    async def _fetch(self, job: Job, *, force=False, manifest=None):
        options = {"force": True} if force else {}
        if manifest is not None:
            options["source_manifest"] = manifest
        if job.cache_scope.apify:
            options["allow_apify_source"] = (
                not force and job.attempts == 1 and self._active_job(job.id)["request_key"].startswith("apify:")
            )
        elif (
            getattr(self.settings, "apify_enabled", False)
            and not force
            and job.attempts == 1
            and self._active_job(job.id)["request_key"].startswith("instagram:")
        ):
            options["requester"] = job.destination.requester_id
        if (
            getattr(self.settings, "apify_enabled", False)
            and not force
            and job.attempts == 1
            and job.mode != "audio"
            and not job.cache_scope.cookie_profile
            and not job.cache_scope.apify
            and self._active_job(job.id)["request_key"].startswith(FALLBACK_PREFIX)
        ):
            options["allow_video_fallback"] = True
        if job.mode == "audio":
            options["audio"] = True
        if job.render != RenderOptions():
            options["render"] = job.render
        started = time.monotonic()
        outcome = "error"
        try:
            with self.prepare_activity(job):
                bundle = await self.pipeline.fetch(job.url, scope=job.cache_scope, **options)
                if manifest is not None:
                    manifest.check(bundle)
            outcome = "ok"
            return bundle
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            logger.info(
                "media_stage stage=prepare outcome=%s elapsed_ms=%d",
                outcome,
                round((time.monotonic() - started) * 1000),
            )

    async def _expire(self, job: Job, bundle=None, *, defer: bool = False) -> None:
        row = self._active_job(job.id)
        if self.database.delivery_confirmed(job.id):
            # The optional controls may have timed out after all Telegram receipts.
            if bundle is not None:
                self._complete(job, bundle)
            else:
                self.database.complete_job(job.id)
            return
        if row["status"] == "sending":
            # A cancelled upload may already have been accepted by Telegram.
            self.database.status(job.id, "uncertain", "delivery_uncertain")
            await self._notify(job, T.text("SERVICES_JOBS_SEND_UNCERTAIN"))
        else:
            self.database.status(job.id, "failed", "request_expired")
            if not job.cache_scope.apify:
                self.database.offer_retry(job.id)
            if defer:
                self.database.status(job.id, "ready", "request_expired")
            else:
                await self._notify(
                    job,
                    T.text("DOWNLOAD_TIME_LIMIT").format(seconds=int(self.settings.request_timeout)),
                    retry=not job.cache_scope.apify,
                )
        logger.info("download_deadline progress=%s", row["progress"])

    async def _notify(self, job: Job, message: str, *, retry: bool = False) -> None:
        if not job_origin_permitted(self.settings, self.database, job):
            return
        if not self.delivery.permitted(job.destination) or not self.database.business_notify(job.id):
            return
        row = self._active_job(job.id)
        if 0 < row["progress"] < row["delivery_pieces"]:
            message = (
                T.text("SERVICES_JOBS_PARTIAL").format(sent=row["progress"], total=row["delivery_pieces"])
                + " "
                + message
            )
        markup = None
        if retry:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=T.text("SERVICES_JOBS_RETRY"), callback_data=f"r:{job.id}:{job.attempts}"
                        )
                    ]
                ]
            )
        try:
            async with asyncio.timeout(5):
                await self.delivery.text(job.destination, message, markup)
        except (TelegramAPIError, TimeoutError):
            logger.warning("job=%s notification unavailable", job.id)

    async def _maintenance(self) -> None:
        while not self.stopping.is_set():
            if any(task.done() for task in self.tasks if task is not asyncio.current_task()):
                raise RuntimeError("A download worker stopped unexpectedly")
            self.database.set_state("heartbeat", str(time.time()))
            self.database.set_state(KEY, self.metrics.snapshot())
            self.pipeline.maintain()
            await self._idle(10)
