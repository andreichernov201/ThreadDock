"""Small image container signature checks shared by source adapters and IPC."""

import os
from pathlib import Path


# The header identifies a format, not a fully decoded/validated image.
def image_header(header: bytes) -> tuple[str, bool] | None:
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg", False
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", False
    if header.startswith(b"BM") and len(header) >= 26:
        return ".bmp", False
    if header.startswith((b"II*\x00", b"MM\x00*")):
        return ".tif", False
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", False
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return ".webp", header[12:16] == b"VP8X" and len(header) > 20 and bool(header[20] & 2)
    if header[4:8] == b"ftyp":
        size = int.from_bytes(header[:4], "big")
        if 16 <= size <= len(header) and size % 4 == 0:
            brands = {header[8:12], *(header[n : n + 4] for n in range(16, size, 4))}
            if brands & {b"avif", b"avis"}:
                return ".avif", b"avis" in brands
            if brands & {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"}:
                extension = ".heic" if brands & {b"heic", b"heix", b"hevc", b"hevx"} else ".heif"
                return extension, bool(brands & {b"hevc", b"hevx", b"msf1"})
    return None


def _gif_motion(file) -> bool:
    """Count only image descriptors, not marker bytes inside compressed data."""
    file.seek(6)
    screen = file.read(7)
    if len(screen) != 7:
        return False
    if screen[4] & 128:
        file.seek(3 * (2 << (screen[4] & 7)), os.SEEK_CUR)
    frames = 0
    blocks = 0
    while blocks < 1_000_000:
        marker = file.read(1)
        if marker == b"\x2c":
            descriptor = file.read(9)
            if len(descriptor) != 9:
                break
            frames += 1
            if frames == 2:
                return True
            if descriptor[8] & 128:
                file.seek(3 * (2 << (descriptor[8] & 7)), os.SEEK_CUR)
            file.read(1)  # LZW minimum code size
        elif marker == b"\x21":
            file.read(1)  # extension label
        else:
            break
        while blocks < 1_000_000:
            size = file.read(1)
            if not size or size == b"\x00":
                break
            file.seek(size[0], os.SEEK_CUR)
            blocks += 1
        blocks += 1
    return False


def image_format(path: Path) -> tuple[str, bool] | None:
    with path.open("rb") as file:
        image = image_header(file.read(4096))
        if image and image[0] == ".gif":
            return ".gif", _gif_motion(file)
        if image and image[0] == ".png":
            file.seek(8)
            # acTL precedes IDAT in an APNG. Skip chunks without loading them.
            for _ in range(256):
                chunk = file.read(8)
                if len(chunk) != 8:
                    break
                size, kind = int.from_bytes(chunk[:4], "big"), chunk[4:]
                if kind in {b"IDAT", b"IEND"}:
                    break
                if kind == b"acTL" and size == 8:
                    return ".png", True
                file.seek(size + 4, os.SEEK_CUR)
        return image


def complete_image_container(path: Path, extension: str) -> bool:
    """Reject truncated recognized documents without claiming decoder support."""
    size = path.stat().st_size
    with path.open("rb") as file:
        if extension == ".webp":
            header = file.read(12)
            return size >= 20 and int.from_bytes(header[4:8], "little") + 8 == size
        if extension in {".gif", ".png"}:
            ending = b"\x3b" if extension == ".gif" else bytes.fromhex("0000000049454e44ae426082")
            if size < len(ending):
                return False
            file.seek(-len(ending), os.SEEK_END)
            return file.read() == ending
        if extension in {".heic", ".heif", ".avif"}:
            kinds = set()
            offset = 0
            for _ in range(1024):
                if offset == size:
                    return b"ftyp" in kinds and b"meta" in kinds
                file.seek(offset)
                header = file.read(8)
                if len(header) != 8:
                    return False
                length = int.from_bytes(header[:4], "big")
                prefix = 8
                if length == 1:
                    large = file.read(8)
                    if len(large) != 8:
                        return False
                    length, prefix = int.from_bytes(large, "big"), 16
                elif length == 0:
                    length = size - offset
                if not prefix <= length <= size - offset:
                    return False
                kinds.add(header[4:8])
                offset += length
            return False
        return True  # decoded still formats can fall back to their original bytes
