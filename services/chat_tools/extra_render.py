"""Bounded Pillow decode and quote drawing, executed only in a local media process."""

import argparse
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from services.chat_tools.extra_wire import ExtraRequest

_IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")
_MAX_PIXELS = 16_000_000
_STICKER_SIZE = 512
_FONT_DIRECTORIES = (
    Path("/usr/share/fonts/truetype/dejavu"),
    Path("/usr/share/fonts/TTF"),
    Path("/usr/local/share/fonts"),
    Path("/opt/homebrew/share/fonts"),
    Path("/System/Library/Fonts/Supplemental"),
)


def _image(path: Path) -> Image.Image:
    with Image.open(path, formats=_IMAGE_FORMATS) as source:
        if source.width * source.height > _MAX_PIXELS or getattr(source, "n_frames", 1) != 1:
            raise ValueError("Unsupported image dimensions or frames")
        return ImageOps.exif_transpose(source)


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for directory in _FONT_DIRECTORIES:
        for name in ("DejaVuSans-Bold.ttf", "Arial Bold.ttf") if bold else ("DejaVuSans.ttf", "Arial.ttf"):
            if (path := directory / name).is_file():
                return ImageFont.truetype(path, size)
    raise FileNotFoundError("Missing quote font")


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.expandtabs(2).split():
            if line and font.getlength(f"{line} {word}") > width:
                lines.append(line)
                line = ""
            if not line and font.getlength(word) > width:
                # A long URL/word must fit without overlapping other content.
                for character in word:
                    if line and font.getlength(line + character) > width:
                        lines.append(line)
                        line = ""
                    line += character
            else:
                line = f"{line} {word}" if line else word
        lines.append(line)
    return lines


def _ellipsize(value: str, font: ImageFont.FreeTypeFont, width: int) -> str:
    value = " ".join(value.split())
    if font.getlength(value) <= width:
        return value
    while value and font.getlength(value + "…") > width:
        value = value[:-1]
    return value.rstrip() + "…"


def _avatar(card: Image.Image, draw: ImageDraw.ImageDraw, path: Path | None, author: str) -> None:
    side = 60
    xy = (28, 29)
    if path:
        try:
            with _image(path) as source:
                picture = ImageOps.fit(source.convert("RGB"), (side, side), Image.Resampling.LANCZOS)
            mask = Image.new("L", picture.size)
            ImageDraw.Draw(mask).ellipse((0, 0, side - 1, side - 1), fill=255)
            card.paste(picture, xy, mask)
            return
        except (ValueError, OSError, Image.DecompressionBombError):
            pass  # An unavailable or unsupported avatar is not a failed quote.
    draw.ellipse((xy[0], xy[1], xy[0] + side, xy[1] + side), fill="#263e69")
    initials = "".join(word[0].upper() for word in author.split()[:2])
    draw.text((xy[0] + side / 2, xy[1] + side / 2), initials, fill="#f1f5ff", font=_font(23, True), anchor="mm")


def _quote(request: ExtraRequest, avatar: Path | None) -> Image.Image:
    for size in (31, 28, 25, 22, 19, 17):
        font = _font(size)
        line_height = sum(font.getmetrics()) + 4
        lines = _wrap(request.text, font, 424)
        if len(lines) * line_height <= 372:
            break
    else:
        raise ValueError("Quote does not fit")
    height = max(165, 116 + len(lines) * line_height + 22)
    card = Image.new("RGBA", (_STICKER_SIZE, height))
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((8, 8, 503, height - 9), radius=34, fill="#141c30", outline="#415983", width=2)
    _avatar(card, draw, avatar, request.author)
    name_font = _font(27, True)
    draw.text((104, 49), _ellipsize(request.author, name_font, 352), font=name_font, fill="#a7c7ff", anchor="lm")
    draw.line((28, 102, 481, 102), fill="#344766", width=2)
    for index, line in enumerate(lines):
        draw.text((35, 122 + index * line_height), line, font=font, fill="#f5f7ff", anchor="lt")
    return card


def _save_sticker(image: Image.Image, target: Path, limit: int) -> None:
    for quality in (90, 75, 58, 42):
        image.save(target, format="WEBP", quality=quality, method=5)
        if 0 < target.stat().st_size <= limit:
            return
    target.unlink(missing_ok=True)
    raise ValueError("Sticker does not fit")


def render(request: ExtraRequest, source: Path | None, directory: Path) -> None:
    request.check_source(source is not None)
    if request.operation == "quote":
        with _quote(request, source) as card:
            _save_sticker(card, request.path(directory), request.max_bytes)
    elif request.operation == "sticker_photo" and source is not None:
        with _image(source) as image:
            # A narrow transparent border keeps the entire photo and meets
            # Telegram's sticker geometry even for an opaque JPEG.
            margin = 4
            width, height = image.size
            ratio = (_STICKER_SIZE - 2 * margin) / max(width, height)
            dimensions = (max(1, round(width * ratio)), max(1, round(height * ratio)))
            with (
                image.convert("RGBA").resize(dimensions, Image.Resampling.LANCZOS) as photo,
                Image.new("RGBA", (dimensions[0] + 2 * margin, dimensions[1] + 2 * margin)) as sticker,
            ):
                sticker.alpha_composite(photo, (margin, margin))
                _save_sticker(sticker, request.path(directory), request.max_bytes)
    elif request.operation == "ocr" and source is not None:
        with _image(source) as image:
            image.thumbnail((3600, 3600), Image.Resampling.LANCZOS)
            # The recognizer sees a simple checked grayscale image, not the original container.
            with ImageOps.grayscale(image) as normalized:
                normalized.save(directory / "ocr-input.pgm", format="PPM")
    else:
        raise ValueError("Not an image operation")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("request", type=Path)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    try:
        with args.request.open("rb") as stream:
            request = ExtraRequest.decode(json.loads(stream.read(8192)))
        render(request, args.source, args.request.parent)
    except FileNotFoundError:
        return 2
    except (ValueError, OSError, Image.DecompressionBombError):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
