"""Offline local check. The SSH protocol cannot request this operation."""

import os
import socket
import subprocess
import tempfile
from pathlib import Path


def check():
    from worker.public_node import prepare

    if not callable(prepare) or any(
        Path(path).exists() for path in ("/home", "/root", "/etc/threaddock-node", "/run/user", "/var/lib", "/opt")
    ):
        raise RuntimeError("Unexpected host mount")
    if set(name for _, name in socket.if_nameindex()) - {"lo"}:
        raise RuntimeError("Unexpected network interface")
    if any(key in os.environ for key in ("SSH_AUTH_SOCK", "BOT_TOKEN", "APIFY_API_TOKEN", "COOKIES_FILE")):
        raise RuntimeError("Unexpected environment")
    for host in (b"localhost", b"example.invalid"):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(2)
            sock.connect(os.environ["MEDIA_EGRESS_SOCKET"])
            sock.sendall(host + b"\n")
            if sock.recv(1):
                raise RuntimeError("Unexpected egress permission")
    for name in ("deno", "yt-dlp", "gallery-dl", "ffprobe"):
        subprocess.run(
            [name, "-version" if name == "ffprobe" else "--version"], stdout=subprocess.DEVNULL, check=True, timeout=5
        )
    # Exercise the actual encoder and decode its output, not just ffmpeg -encoders.
    with tempfile.TemporaryDirectory() as work:
        clip = str(Path(work) / "smoke.mp4")
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=160x96:r=12",
                "-frames:v",
                "4",
                "-an",
                "-c:v",
                "h264_nvenc",
                clip,
            ],
            check=True,
            timeout=15,
        )
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", clip, "-f", "null", "-"],
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=10,
        )
    print("Node sandbox and NVENC smoke OK")
