"""Verify installed package provenance and exercised OCR under the real worker environment."""

import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, features

from services.processes import worker_environment


def run(*args, **kwargs):
    return subprocess.check_output(args, text=True, timeout=30, **kwargs)


def main():
    root = Path("/usr/share/threaddock-tesseract")
    subprocess.run(["sha256sum", "--strict", "--check", root / "binaries.sha256"], cwd="/", check=True)
    subprocess.run(["sha256sum", "--strict", "--check", "SHA256SUMS"], cwd=root / "source", check=True)
    version = run("dpkg-query", "-W", "-f=${source:Package} ${source:Version}", "threaddock-tesseract")
    if version != "tesseract 5.5.4-1":
        raise SystemExit("Unexpected OCR source metadata")
    dependencies = run("ldd", shutil.which("tesseract") or "tesseract")
    if any(name in dependencies for name in ("not found", "libarchive", "libcurl", "libxml2", "libmbed")):
        raise SystemExit("Unexpected OCR dependency")
    env = worker_environment()
    if "TESSDATA_PREFIX" in env:
        raise SystemExit("OCR must not depend on inherited language paths")
    if not run("tesseract", "--version", env=env).startswith("tesseract 5.5.4"):
        raise SystemExit("Unexpected OCR executable")
    if not {"eng", "rus", "osd"} <= set(run("tesseract", "--list-langs", env=env).splitlines()):
        raise SystemExit("Missing OCR language models")
    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / "fixture.pgm"
        image = Image.new("L", (600, 110), color=255)
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 48)
        ImageDraw.Draw(image).text((20, 20), "THREADDOCK", font=font, fill=0)
        image.save(source)
        text = run("tesseract", str(source), "stdout", "-l", "eng+rus", "--psm", "7", "quiet", env=env)
        if text.strip() != "THREADDOCK":
            raise SystemExit("OCR did not read the generated fixture")
    run("espeak-ng", "--version", env=env)
    if not features.check("webp"):
        raise SystemExit("WebP unavailable")


if __name__ == "__main__":
    main()
