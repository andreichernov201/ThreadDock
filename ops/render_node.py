"""CachyOS node. SSH is the transport. The decoder sees only one scratch directory."""

import os
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HEADER = struct.Struct("!4sIIIIII")
SIZE = struct.Struct("!I")
BOUNDS = {(640, 360, 24), (854, 480, 24), (1280, 720, 30), (1920, 1080, 60)}
ROOT = "/usr/local/lib/threaddock-public"
GPU = ("nvidia0", "nvidiactl", "nvidia-uvm")


def available(*, encoding=False):
    if os.getloadavg()[0] > max(1, (os.cpu_count() or 1) / 3):
        return False
    usage = subprocess.check_output(
        [
            "/usr/bin/nvidia-smi",
            "-i",
            "0",
            "--query-gpu=utilization.gpu,memory.used,utilization.encoder",
            "--format=csv,noheader,nounits",
        ],
        timeout=2,
        stderr=subprocess.DEVNULL,
    )
    load, memory, encoder = map(int, usage.split(b","))
    return load < (70 if encoding else 35) and memory < 8192 and (encoding or encoder < 10)


def render(directory, bitrate, bounds, limit):
    width, height, fps = bounds
    scale = (
        f"scale=w='min(iw,if(gte(iw,ih),{width},{height}))':"
        f"h='min(ih,if(gte(iw,ih),{height},{width}))':force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr/bin",
        "/usr/bin",
        "--ro-bind",
        "/usr/lib",
        "/usr/lib",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    for gpu in GPU:
        args.extend(["--dev-bind", "/dev/" + gpu, "/dev/" + gpu])
    for module in ("nvidia", "nvidia_uvm"):
        path = "/sys/module/" + module
        args.extend(["--ro-bind", path, path])
    args.extend(
        [
            "--bind",
            str(directory),
            "/work",
            "--chdir",
            "/work",
            "/usr/bin/ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-threads",
            "3",
            "-hwaccel",
            "cuda",
            "-max_pixels",
            "80000000",
            "-protocol_whitelist",
            "file",
            "-f",
            "mov",
            "-i",
            "input.mp4",
            "-map",
            "0:V:0",
            "-map",
            "0:a:0?",
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-vf",
            scale,
            "-fpsmax",
            str(fps),
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p4",
            "-rc",
            "vbr",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            str(bitrate),
            "-maxrate",
            str(bitrate),
            "-bufsize",
            str(2 * bitrate),
            "-c:a",
            "copy",
            "-fs",
            str(limit + 1),
            "-movflags",
            "+faststart",
            "output.mp4",
        ]
    )
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as job:
        try:
            deadline = time.monotonic() + 55 + limit / 1_000_000
            sample = time.monotonic() + 3
            while job.poll() is None:
                if time.monotonic() > deadline:
                    return False
                if time.monotonic() >= sample:
                    if not available(encoding=True):
                        return False
                    sample = time.monotonic() + 3
                time.sleep(0.25)
            return job.returncode == 0
        finally:
            if job.poll() is None:
                job.kill()


def fetch(reader, writer, size):
    # Only the public worker package and dependencies are installed here.
    root = ROOT
    if not 0 < size <= 8192 or not Path(root, "worker/public_node.py").is_file() or not available():
        writer.write(b"-")
        writer.flush()
        return
    writer.write(b"+")
    writer.flush()
    payload = reader.read(size)
    if len(payload) != size:
        return
    with_gateway(lambda gateway: run_public(payload, writer, gateway))


def with_gateway(action):
    root = ROOT
    with tempfile.TemporaryDirectory() as work:
        gateway = Path(work) / "connect.sock"
        # This process receives only hostnames. No code, URLs or options from the peer.
        command = [
            root + "/venv/bin/python",
            "-I",
            "-B",
            "-c",
            "import sys; sys.path.insert(0,sys.argv[1]); from worker.node_gateway import main; main()",
            root,
            str(gateway),
        ]
        with subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ) as relay:
            try:
                for _ in range(150):
                    if relay.poll() is not None:
                        raise RuntimeError("Node gateway unavailable")
                    if gateway.is_socket():
                        return action(gateway)
                    time.sleep(0.02)
                raise TimeoutError("Node gateway timeout")
            finally:
                relay.kill()


def public_command(gateway):
    root = ROOT
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr/bin",
        "/usr/bin",
        "--ro-bind",
        "/usr/lib",
        "/usr/lib",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        root,
        root,
        "--ro-bind",
        str(gateway),
        "/run/egress/connect.sock",
        "--setenv",
        "MEDIA_EGRESS_SOCKET",
        "/run/egress/connect.sock",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "PATH",
        root + "/venv/bin:/usr/bin",
        "--chdir",
        "/tmp",
    ]
    for path in (
        "/etc/ca-certificates/extracted",
        "/etc/ssl/certs",
        "/sys/module/nvidia",
        "/sys/module/nvidia_uvm",
    ):
        if Path(path).exists():
            args.extend(["--ro-bind", path, path])
    for gpu in GPU:
        args.extend(["--dev-bind", "/dev/" + gpu, "/dev/" + gpu])
    args.extend(
        [
            root + "/venv/bin/python",
            "-I",
            "-B",
            "-c",
            "import sys; sys.path.insert(0,'/usr/local/lib/threaddock-public'); from worker.public_node import main; main()",
        ]
    )
    return args


def run_public(payload, writer, gateway):
    with subprocess.Popen(
        public_command(gateway), stdin=subprocess.PIPE, stdout=writer, stderr=subprocess.DEVNULL
    ) as job:
        try:
            job.stdin.write(payload)
            job.stdin.close()
            deadline = time.monotonic() + 1800
            monitor = select.poll()
            monitor.register(writer.fileno(), select.POLLERR | select.POLLHUP)
            while job.poll() is None:
                if monitor.poll(0) or time.monotonic() >= deadline:
                    return
                try:
                    job.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    if not available(encoding=True):
                        return
        finally:
            if job.poll() is None:
                job.kill()


def serve(reader, writer):
    header = reader.read(HEADER.size)
    if len(header) != HEADER.size:
        return
    magic, size, limit, rate, w, h, fps = HEADER.unpack(header)
    if __name__ == "__main__":
        signal.alarm(1800)
    if magic == b"TDF1" and not any((limit, rate, w, h, fps)):
        return fetch(reader, writer, size)
    if (
        magic != b"TDR1"
        or not 0 < size <= 2_000_000_000
        or not 0 < limit <= 2_000_000_000
        or not 80000 <= rate <= 12_000_000
        or (w, h, fps) not in BOUNDS
        or not available()
    ):
        writer.write(b"-")
        writer.flush()
        return
    with tempfile.TemporaryDirectory() as work:
        directory = Path(work)
        if shutil.disk_usage(work).free < size + limit + 64 * 1024**2:
            return
        writer.write(b"+")
        writer.flush()
        with (directory / "input.mp4").open("xb") as source:
            while size:
                part = reader.read(min(size, 65536))
                if not part:
                    return
                source.write(part)
                size -= len(part)
        with (directory / "input.mp4").open("rb") as media:
            if media.read(8)[4:] != b"ftyp":
                return
        if not available() or not render(directory, rate, (w, h, fps), limit):
            return
        with (directory / "output.mp4").open("rb") as result:
            length = os.fstat(result.fileno()).st_size
            if 0 < length <= limit:
                writer.write(SIZE.pack(length))
                shutil.copyfileobj(result, writer, 65536)
                writer.flush()


def check_sandbox(gateway):
    command = public_command(gateway)
    command[-1] = """import sys
sys.path.insert(0,"/usr/local/lib/threaddock-public")
from worker.node_check import check
check()
"""
    subprocess.run(command, stdin=subprocess.DEVNULL, check=True, timeout=30)


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        with_gateway(check_sandbox)
        raise SystemExit(0)
    if sys.argv[1:] != ["--connect"]:
        raise SystemExit(2)
    command = [
        "/usr/bin/ssh",
        "-T",
        "-F",
        "/etc/threaddock-node/ssh_config",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "PermitLocalCommand=no",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ForwardX11=no",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "ServerAliveInterval=20",
        "-o",
        "ServerAliveCountMax=2",
        "render",
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as ssh:
        try:
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            serve(ssh.stdout, ssh.stdin)
        finally:
            ssh.stdin.close()
            try:
                ssh.wait(timeout=5)
            except subprocess.TimeoutExpired:
                ssh.kill()
