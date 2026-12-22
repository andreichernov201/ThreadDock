"""Map authenticated archive GET requests to detail and metadata reads."""

from aiohttp import web

from archive.detail import DetailReader
from archive.http_params import number


def detail_routes(reader: DetailReader) -> web.RouteTableDef:
    routes = web.RouteTableDef()

    @routes.get("/api/messages/{id:[0-9]+}")
    async def message(request: web.Request) -> web.Response:
        return web.json_response(reader.retained_message(request["owner"]["owner_id"], int(request.match_info["id"])))

    @routes.get("/api/chats/{id:[0-9]+}/messages")
    async def messages(request: web.Request) -> web.Response:
        return web.json_response(
            reader.messages(
                request["owner"]["owner_id"],
                int(request.match_info["id"]),
                cursor=number(request, "cursor"),
                mode=request.query.get("mode", "all"),
            )
        )

    @routes.get("/api/gallery")
    async def gallery(request: web.Request) -> web.Response:
        return web.json_response(
            reader.gallery(
                request["owner"]["owner_id"], chat_id=number(request, "chat"), cursor=number(request, "cursor")
            )
        )

    return routes
