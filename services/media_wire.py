"""IPC v1. Strict JSON control records and bounded binary bodies, no shared filesystem."""

import asyncio
import hashlib
import json
import math
import os
import re
import stat
import struct
import uuid
from dataclasses import asdict
from pathlib import Path

from core.models import Asset, MediaBundle
from core.scheduling import INTERACTIVE_TIMEOUT, MAX_REQUEST_TIMEOUT
from services.image_formats import image_header
from services.links import VideoLink

OFFLINE = "offline-preview-v1"
OFFLINE_CHAT = "offline-chat-tools-v1"
CHAT_OPERATIONS = {"chat_transform", "chat_extra"}
HEADER_LIMIT = 1024 * 1024
CHUNK = 64 * 1024
IDLE = 6
MAX_BUDGET_MS = MAX_REQUEST_TIMEOUT * 1000
EXTENSIONS = {
    "photo": {".jpeg", ".jpg", ".png"},
    "video": {".mp4"},
    "live_photo": {".mp4"},
    "audio": {".m4a"},
    "document": {".gif", ".webp", ".heic", ".heif", ".avif", ".png", ".jpg", ".jpeg", ".bmp", ".tif"},
}
LIMITS = {"max_download_bytes": 2**40, "max_upload_bytes": 2_000_000_000, "max_duration": 10**9, "max_photos": 1000}
ERRORS = frozenset(
    """
apify_public_unverified apify_budget apify_rate_limited apify_invalid_response apify_unavailable apify_uncertain
media_error file_too_large input_file_too_large duration_limit photo_count disk_full processing_timeout worker_unavailable
conversion_failed invalid_output invalid_range round_duration live_unsupported permission_revoked source_rate_limited no_audio timeout
encoder_unavailable format_unavailable gallery_metadata instagram_embed_missing instagram_share_login_required invalid_media invalid_image no_video
photo_metadata photo_metadata_missing incomplete_album source_blocked source_temporary source_http source_not_found extractor_failed authentication download_failed unavailable private restricted unsupported unsupported_url
""".split()
)


def error_code(code: str) -> str:
    # Use an existing wire code so a mixed stand still understands the result.
    if code in {"network", "empty_response"}:
        return "source_temporary"
    return code if code in ERRORS else "media_error"


def operation_timeout(op: str, configured: float) -> float:
    if op == "preview":
        return min(5, configured)
    if op == "resolve":
        return min(INTERACTIVE_TIMEOUT, configured)
    return configured


def check(condition) -> None:
    if not condition:
        raise ValueError("Invalid IPC record")


def fields(data, *keys) -> dict:
    check(type(data) is dict and data.keys() == set(keys))
    return data


def integer(value, maximum: int, minimum: int = 0) -> int:
    check(type(value) is int and minimum <= value <= maximum)
    return value


def number(value, maximum: float) -> float:
    check(type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value))
    return value


def string(value, limit: int) -> str:
    check(type(value) is str and len(value.encode()) <= limit and "\0" not in value)
    return value


def flag(value) -> bool:
    check(type(value) is bool)
    return value


def _unique(items):
    data = dict(items)
    check(len(data) == len(items))
    return data


def _reject(value):
    raise ValueError("Nonfinite number")


def parse_json(data):
    return json.loads(data, object_pairs_hook=_unique, parse_constant=_reject)


async def send(writer: asyncio.StreamWriter, attempt: str, kind: str, body: dict) -> None:
    data = json.dumps(
        {"version": 1, "attempt_id": attempt, "type": kind, "body": body},
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    check(len(data) <= HEADER_LIMIT)
    writer.write(struct.pack("!I", len(data)) + data)
    async with asyncio.timeout(IDLE):
        await writer.drain()


async def receive(reader: asyncio.StreamReader, expected: str | None = None):
    async with asyncio.timeout(IDLE):
        size = struct.unpack("!I", await reader.readexactly(4))[0]
        check(0 < size <= HEADER_LIMIT)
        message = parse_json((await reader.readexactly(size)).decode())
    fields(message, "version", "attempt_id", "type", "body")
    integer(message["version"], 1, 1)
    attempt = string(message["attempt_id"], 32)
    check(re.fullmatch("[a-f0-9]{32}", attempt) and (expected is None or attempt == expected))
    check(type(message["body"]) is dict)
    return attempt, string(message["type"], 32), message["body"]


def file_size(path: Path, limit: int) -> int:
    info = path.lstat()
    check(stat.S_ISREG(info.st_mode))
    return integer(info.st_size, limit, 1)


async def send_file(writer, path: Path, size: int, *, private: bool = False):
    digest = hashlib.sha256()
    before = path.lstat()
    check(stat.S_ISREG(before.st_mode) and (not private or before.st_nlink == 1))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        current = os.fstat(stream.fileno())
        check(os.path.samestat(before, current) and current.st_size == size and (not private or current.st_nlink == 1))
        while size:
            part = stream.read(min(size, CHUNK))
            check(part)
            digest.update(part)
            writer.write(part)
            size -= len(part)
            async with asyncio.timeout(IDLE):
                await writer.drain()
        check(not stream.read(1))
    writer.write(digest.digest())
    async with asyncio.timeout(IDLE):
        await writer.drain()


def check_signature(path: Path, header: bytes):
    # The renderer emits only MP4/M4A and JPEG/PNG. Never decode media in Core.
    if path.suffix in EXTENSIONS["document"]:
        image = image_header(header)
        check(image is not None and image[0] == (".jpg" if path.suffix == ".jpeg" else path.suffix))
    else:
        check(len(header) >= 12 and header[4:8] == b"ftyp")


async def receive_file(reader, path: Path, size: int, *, output: bool = False):
    digest = hashlib.sha256()
    with path.open("xb") as stream:
        while size:
            async with asyncio.timeout(IDLE):
                part = await reader.readexactly(min(CHUNK, size))
            digest.update(part)
            if output and stream.tell() == 0:
                check_signature(path, part)
            stream.write(part)
            size -= len(part)
        async with asyncio.timeout(IDLE):
            check(await reader.readexactly(32) == digest.digest())


def audio_labels(asset: Asset) -> dict[str, str]:
    if not (asset.audio_title or asset.audio_performer):
        return {}
    check(asset.kind == "audio")
    return {"audio_title": asset.audio_title, "audio_performer": asset.audio_performer}


def read_audio_labels(raw: dict, kind: str, *base_keys: str) -> dict[str, str]:
    names = ("audio_title", "audio_performer")
    if type(raw) is dict and any(key in raw for key in names):
        fields(raw, *base_keys, *names)
        check(kind == "audio")
        labels = {key: string(raw[key], 256) for key in names}
        check(all(len(value) <= 64 and (not value or value.isprintable()) for value in labels.values()))
        return labels
    fields(raw, *base_keys)
    return {}


def encode_bundle(bundle: MediaBundle, settings) -> tuple[dict, list[Path]]:
    paths = list(dict.fromkeys(asset.path(bundle.directory) for asset in bundle.assets))
    indices = {path.name: index for index, path in enumerate(paths)}

    def encode(asset):
        if not asset:
            return None
        data = {key: value for key, value in asdict(asset).items() if key not in {"audio_title", "audio_performer"}}
        data.update(audio_labels(asset))
        data["filename"] = indices[asset.filename]
        data["photo_filename"] = indices[asset.photo_filename] if asset.photo_filename else None
        return data

    data = {
        "title": bundle.title,
        "comment": bundle.comment,
        "video": encode(bundle.video),
        "audio": encode(bundle.audio),
        "originals": list(map(encode, bundle.originals)),
        "media": list(map(encode, bundle.media)),
        "has_audio": bundle.has_audio,
        "motion_pending": bundle.motion_pending,
        "files": [[path.suffix.lower(), file_size(path, settings.max_upload_bytes)] for path in paths],
    }
    if bundle.story:
        data["story"] = True
    if bundle.slideshow_pending:
        data["slideshow_pending"] = True
    if bundle.platform == "TikTok" and bundle.originals:
        data["motion_unverified"] = bundle.motion_unverified
    if bundle.publication_kinds:
        data["publication_kinds"] = list(bundle.publication_kinds)
    if bundle.publication_ids:
        data["publication_ids"] = list(bundle.publication_ids)
    return data, paths


def decode_bundle(
    data: dict, limits: dict, link: VideoLink, directory: Path
) -> tuple[MediaBundle, list[tuple[Path, int]]]:
    optional = tuple(
        key
        for key in ("story", "slideshow_pending", "publication_kinds", "publication_ids", "motion_unverified")
        if key in data
    )
    fields(
        data,
        "title",
        "comment",
        "video",
        "audio",
        "originals",
        "media",
        "has_audio",
        "motion_pending",
        "files",
        *optional,
    )
    files = data["files"]
    check(type(files) is list and 1 <= len(files) <= 4 * limits["max_photos"] + 2)
    generation = uuid.uuid4().hex
    bodies = []
    for pair in files:
        check(type(pair) is list and len(pair) == 2)
        ext = string(pair[0], 5)
        check(any(ext in formats for formats in EXTENSIONS.values()))
        bodies.append(
            (directory / f"asset-{generation}-{len(bodies):04}{ext}", integer(pair[1], limits["max_upload_bytes"], 1))
        )
    check(sum(size for _, size in bodies) <= limits["max_download_bytes"] * 2)
    used = {}

    def name(index, kind):
        path, _ = bodies[integer(index, len(files) - 1)]
        check(path.suffix in EXTENSIONS[kind] and used.setdefault(index, kind) == kind)
        return path.name

    def asset(raw, allowed):
        kind = string(raw.get("kind") if type(raw) is dict else None, 10)
        labels = read_audio_labels(raw, kind, "kind", "duration", "width", "height", "filename", "photo_filename")
        check(kind in allowed)
        photo = raw["photo_filename"]
        check((kind != "live_photo" or photo is not None) and (photo is None or kind in {"live_photo", "video"}))
        check(integer(raw["width"], 65536) * integer(raw["height"], 65536) <= 80_000_000)
        return Asset(
            name(raw["filename"], kind),
            kind,
            number(raw["duration"], limits["max_duration"] + 1),
            raw["width"],
            raw["height"],
            name(photo, "photo") if photo is not None else "",
            **labels,
        )

    def sequence(raw):
        check(type(raw) is list and len(raw) <= limits["max_photos"])
        return tuple(asset(item, {"photo", "live_photo", "video", "document"}) for item in raw)

    kinds = data.get("publication_kinds", [])
    check(type(kinds) is list and all(kind in ("photo", "video") for kind in kinds))
    identities = data.get("publication_ids", [])
    check(type(identities) is list and (not identities or len(identities) == len(kinds)))
    check(all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", string(value, 64)) for value in identities))
    check(len(set(identities)) == len(identities))
    originals = sequence(data["originals"])
    # Older photo workers did not distinguish unknown movement from a still.
    legacy_unknown = (
        link.platform == "TikTok"
        and bool(originals)
        and all(item.kind in {"photo", "document"} for item in originals)
        and not data["motion_pending"]
    )
    bundle = MediaBundle(
        directory,
        link.url,
        link.platform,
        string(data["title"], 16384),
        asset(data["video"], {"video"}) if data["video"] is not None else None,
        originals,
        asset(data["audio"], {"audio"}) if data["audio"] is not None else None,
        flag(data["has_audio"]),
        sequence(data["media"]),
        flag(data["motion_pending"]),
        string(data["comment"], 32768),
        story=flag(data.get("story", False)),
        slideshow_pending=flag(data.get("slideshow_pending", False)),
        publication_kinds=tuple(kinds),
        publication_ids=tuple(identities),
        motion_unverified=flag(data.get("motion_unverified", legacy_unknown)),
    )
    if kinds:
        check(len(kinds) == len(bundle.items("album")))
        check(
            all(
                (item.kind == "video" if kind == "video" else item.kind in {"photo", "video", "document"})
                for item, kind in zip(bundle.items("album"), kinds, strict=True)
            )
        )
    check(len(used) == len(files) and bundle.items("video"))
    return bundle, bodies
