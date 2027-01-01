from core import texts as T


class MediaError(Exception):
    """Callers must supply a display-safe message without upstream URLs or credentials."""

    def __init__(
        self, message: str, *, code: str = "media_error", retryable: bool = False, retry_after: float | None = None
    ):
        """retry_after is a minimum source cooldown in seconds when supplied."""
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


class MissingAsset(MediaError):
    def __init__(self):
        super().__init__(T.text("CORE_ERRORS_CACHE_MISSING"), code="cache_miss")


class InvalidInlineTicket(MediaError):
    def __init__(self):
        super().__init__(T.text("INLINE_EXPIRED"), code="invalid_inline_ticket")


class QueueFull(MediaError):
    def __init__(self):
        super().__init__(T.text("CORE_ERRORS_QUEUE_FULL"), code="queue_full")


def media_failure_text(code: str, retryable: bool, *, request_timeout: float) -> str:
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
        return T.text("DOWNLOAD_TIME_LIMIT").format(seconds=int(request_timeout))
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
