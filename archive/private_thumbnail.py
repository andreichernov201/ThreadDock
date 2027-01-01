"""Small Telegram-supplied JPEG previews. Core never decodes an original image."""

import asyncio
import base64
import json
from contextlib import aclosing

from archive.private_vault import HPKE_MAGIC, HPKE_OVERHEAD, seal_info
from archive.protected import finish_io

FORMAT = "threaddock.private-thumbnail.v1"
PATH = "/api/private-vault/v2/attachments/thumbnail"
PREPARE_PATH = PATH + "/prepare"
MAX_JPEG = 10 * 1024
MAX_SEALED = 16 * 1024
MAX_SIDE = 320


def candidate(message, parts):
    """Only Telegram's distinct low-resolution rendition, not a document URL or the original."""
    photo = message.photo or (message.live_photo.photo if message.live_photo else ()) or ()
    options = list(photo)
    for name in ("video", "video_note", "document", "animation", "sticker", "audio", "live_photo"):
        thumb = getattr(getattr(message, name, None), "thumbnail", None)
        if thumb:
            options.append(thumb)
    originals = {part.get("file_id") for part in parts}
    usable = [
        p
        for p in options
        if p.file_id not in originals
        and isinstance(p.file_id, str)
        and 1 <= len(p.file_id) <= 512
        and 0 < (p.file_size or 0) <= MAX_JPEG
        and 0 < p.width <= MAX_SIDE
        and 0 < p.height <= MAX_SIDE
    ]
    if usable:
        best = max(usable, key=lambda p: p.width * p.height)
        return {"file_id": best.file_id, "size": best.file_size}


def small_jpeg(data):
    """Accept a bounded single-scan JPEG. Strip application metadata without loading an image decoder."""
    if len(data) > MAX_JPEG or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    pos = 2
    kept = bytearray(data[:2])
    frame = False
    while pos + 4 <= len(data):
        if data[pos] != 255:
            return None
        marker = data[pos + 1]
        size = int.from_bytes(data[pos + 2 : pos + 4], "big")
        end = pos + 2 + size
        if size < 2 or end > len(data):
            return None
        if marker == 0xC0:  # single-scan baseline
            if size < 8 or frame or data[pos + 4] != 8:
                return None
            height, width = (
                int.from_bytes(data[pos + 5 : pos + 7], "big"),
                int.from_bytes(data[pos + 7 : pos + 9], "big"),
            )
            if not (0 < height <= MAX_SIDE and 0 < width <= MAX_SIDE):
                return None
            frame = True
        if marker == 0xDA:
            # A baseline scan may contain byte stuffing and restart markers; EOI must be last.
            if size < 6 or end >= len(data) - 2:
                return None
            scan = data[end:-2]
            index = scan.find(b"\xff")
            while index >= 0:
                if index + 1 >= len(scan) or scan[index + 1] not in {0, *range(0xD0, 0xD8)}:
                    return None
                index = scan.find(b"\xff", index + 2)
            return bytes(kept) + data[pos:] if frame else None
        if 0xE0 <= marker <= 0xEF or marker == 0xFE:
            pass  # Strip pre-scan application data and comments.
        elif marker in {0xC0, 0xC4, 0xDB, 0xDD}:
            kept.extend(data[pos:end])
        else:
            return None
        pos = end
    return None


def info(owner, parent, child):
    return seal_info(
        FORMAT,
        (
            owner,
            parent.vault_id,
            parent.record_id,
            child,
            parent.key_epoch,
            parent.consent_epoch,
            parent.recipient_fingerprint,
            parent.expires_at,
        ),
    )


async def seal_preview(source, variant, check, sealer, owner, parent, child, public_key):
    # The original transfer does not await this optional request. No disk or media subprocess.
    try:
        async with asyncio.timeout(2):
            check()
            data = bytearray()
            async with aclosing(source.stream(variant["file_id"], size=variant["size"])) as stream:
                async for part in stream:
                    check()
                    if not part or len(data) + len(part) > variant["size"]:
                        return None
                    data.extend(part)
            if len(data) != variant["size"] or not (jpeg := small_jpeg(bytes(data))):
                return None
            plain = json.dumps(
                dict(format=FORMAT, mime="image/jpeg", data=base64.b64encode(jpeg).decode("ascii")),
                separators=(",", ":"),
            ).encode()
            sealed = await finish_io(sealer.seal, public_key, plain, info=info(owner, parent, child))
            check()
            return sealed if HPKE_OVERHEAD < len(sealed) <= MAX_SEALED and sealed.startswith(HPKE_MAGIC) else None
    except Exception:
        return None
