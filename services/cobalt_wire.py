"""Private Cobalt v11 endpoint contract shared by the public worker and egress."""

import json
import re
from pathlib import Path

COBALT_HOST, COBALT_PORT = "127.0.0.1", 9000
COBALT_ORIGIN = f"http://{COBALT_HOST}:{COBALT_PORT}"
# The older disposable stage and the networkless profile use distinct mounts.
COBALT_SOCKET = Path("/run/egress/cobalt.sock")
COBALT_RELAY_SOCKET = Path("/run/cobalt/api.sock")
COBALT_EGRESS_SOCKET = Path("/run/egress-cobalt/connect.sock")
COBALT_PROXY_PORT = 9001
POST_BYTES = 512
SHARE_PATH = re.compile(r"/share/(?:p/|reel/)?[A-Za-z0-9_-]{1,16}/?")
PUBLIC_POST = re.compile(
    r"https://www\.instagram\.com/(?:(?:p|reel)/[A-Za-z0-9_-]{1,64}|share/(?:p/|reel/)?[A-Za-z0-9_-]{1,16})/"
)
TUNNEL = re.compile(
    r"/tunnel\?id=[A-Za-z0-9_-]{21}&exp=[0-9]{13}"
    r"&sig=[A-Za-z0-9_-]{43}&sec=[A-Za-z0-9_-]{43}&iv=[A-Za-z0-9_-]{22}"
)


def post_body(url: str) -> dict:
    if not isinstance(url, str) or not PUBLIC_POST.fullmatch(url):
        raise ValueError("Invalid public Instagram post")
    return {"url": url, "alwaysProxy": True, "localProcessing": "disabled"}


def relay_request(header: bytes, body: bytes) -> bytes:
    # Generate the complete outgoing request; never forward client headers.
    method, path, length = request_target(header)
    if len(body) != length:
        raise ValueError("Invalid Cobalt request body length")
    result = f"{method} {path} HTTP/1.1\r\nHost: {COBALT_HOST}:{COBALT_PORT}\r\nConnection: close\r\n"
    if method == "POST":
        data = json.loads(body)
        if not isinstance(data, dict) or data != post_body(data.get("url")) or data["alwaysProxy"] is not True:
            raise ValueError("Invalid Cobalt request")
        body = json.dumps(post_body(data["url"]), separators=(",", ":")).encode("ascii")
        result += f"Accept: application/json\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    return (result + "\r\n").encode("ascii") + body


def request_target(header: bytes) -> tuple[str, str, int]:
    line, *headers = header[:-4].decode("ascii").split("\r\n")
    method, path, version = line.split(" ")
    if version != "HTTP/1.1":
        raise ValueError("Unsupported Cobalt protocol")
    lengths = []
    for line in headers:
        key, value = line.split(":", 1)
        if key.strip().lower() == "transfer-encoding":
            raise ValueError("Unsupported Cobalt framing")
        if key.strip().lower() == "content-length":
            lengths.append(value.strip())
    if method == "POST" and path == "/" and len(lengths) == 1 and re.fullmatch(r"[0-9]{1,3}", lengths[0]):
        length = int(lengths[0])
        if 0 < length <= POST_BYTES:
            return method, path, length
    if method == "GET" and not lengths and TUNNEL.fullmatch(path):
        return method, path, 0
    raise ValueError("Unsupported Cobalt request")
