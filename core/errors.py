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
