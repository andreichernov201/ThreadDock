"""Bounded integer query parameters used by the archive HTTP handlers."""

from aiohttp import web

from core import texts as T


def number(request: web.Request, key: str, default: int = 0, maximum: int = 10**16) -> int:
    try:
        value = int(request.query.get(key, default))
        if not 0 <= value <= maximum:
            raise ValueError
        return value
    except (TypeError, ValueError) as error:
        raise ValueError(T.ARCHIVE_WEB_INVALID_QUERY) from error
