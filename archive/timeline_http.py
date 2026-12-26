"""Map archive GET parameters to owner-scoped timeline reads."""

from aiohttp import web

from archive.http_params import number
from archive.timeline import SearchQuery, TimelineQuery, TimelineReader
from archive.timezones import date_bounds
from core import texts as T


def timeline_routes(reader: TimelineReader) -> web.RouteTableDef:
    routes = web.RouteTableDef()

    @routes.get("/api/events")
    async def events(request: web.Request) -> web.Response:
        owner = request["owner"]
        period = None
        try:
            before = float(request.query["before"]) if "before" in request.query else None
            if before is not None and not 0 <= before <= 10**11:
                raise ValueError
            if "date_start" in request.query or "date_end" in request.query:
                period = date_bounds(owner, request.query["date_start"], request.query["date_end"])
                if period[0] >= period[1]:
                    raise ValueError
        except (KeyError, ValueError, OverflowError) as error:
            raise ValueError(T.ARCHIVE_WEB_INVALID_QUERY) from error
        query = TimelineQuery(
            cursor=number(request, "cursor"),
            before=before,
            kind=request.query.get("kind", "all"),
            chat_id=number(request, "chat"),
            compact=request.query.get("compact") == "1",
            include_counts=request.query.get("counts") != "0",
            period=period,
            text=request.query.get("q", ""),
        )
        return web.json_response(reader.events(owner["owner_id"], query))

    @routes.get("/api/search")
    async def search(request: web.Request) -> web.Response:
        query = SearchQuery(
            request.query.get("q", ""),
            chat_id=number(request, "chat"),
            cursor=number(request, "cursor"),
            mode=request.query.get("kind", "all"),
        )
        return web.json_response(reader.search(request["owner"]["owner_id"], query))

    return routes
