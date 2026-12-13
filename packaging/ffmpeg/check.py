"""Fail closed on unexpected media capabilities, dependencies or provenance."""

import shutil
import subprocess
from pathlib import Path


def run(*args: str) -> str:
    return subprocess.check_output(args, text=True, timeout=30)


def require(ok: bool, message: str) -> None:
    if not ok:
        raise SystemExit(message)


def binaries() -> None:
    for binary in ("ffmpeg", "ffprobe"):
        version = run(binary, "-version")
        require(version.startswith(f"{binary} version 7.1.6-0+deb13u1-threaddock1 "), version)
        protocols = run(binary, "-hide_banner", "-protocols")
        names = {line.strip() for line in protocols.splitlines() if line.startswith(" ")}
        require(names == {"file", "pipe", "crypto"}, protocols)
        libraries = run("ldd", shutil.which(binary) or binary)
        for forbidden in ("not found", "libxml2", "libmbed", "librist"):
            require(forbidden not in libraries, libraries)
    for option, required in {
        "-encoders": {"libx264", "h264_nvenc", "aac", "libwebp", "mjpeg", "png", "libvpx-vp9", "libopus"},
        "-decoders": {"h264", "hevc", "vp9", "libdav1d", "aac", "opus", "webp", "png", "mjpeg"},
        "-filters": {"scale", "zscale", "tonemap", "fps", "pad", "setsar", "format"},
    }.items():
        table = run("ffmpeg", "-hide_banner", option)
        available = {line.split()[1] for line in table.splitlines() if len(line.split()) >= 2}
        require(required <= available, f"{option} missing {required - available}")


def packages() -> None:
    records = run("dpkg-query", "-W", "-f=${db:Status-Status} ${Package} ${source:Package} ${source:Version}\\n")
    installed = [line.split() for line in records.splitlines() if line.startswith("installed ")]
    require(["installed", "threaddock-ffmpeg", "ffmpeg", "7:7.1.6-0+deb13u1"] in installed, "Missing source metadata")
    for _, name, source, _ in installed:
        require(source not in {"libxml2", "librist", "mbedtls"}, f"Unexpected {name} from {source}")
    doc = Path("/usr/share/doc/threaddock-ffmpeg")
    subprocess.run(["sha256sum", "--check", doc / "binaries.sha256"], cwd="/", check=True)
    subprocess.run(["sha256sum", "--check", "SHA256SUMS"], cwd=doc / "source", check=True)


if __name__ == "__main__":
    packages()
    binaries()
