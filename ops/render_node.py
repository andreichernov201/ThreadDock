"""CachyOS node. SSH is the transport. The decoder sees only one scratch directory."""

import os
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HEADER = struct.Struct("!4sIIIIII")
SIZE = struct.Struct("!I")
BOUNDS = {(640, 360, 24), (854, 480, 24), (1280, 720, 30), (1920, 1080, 60), (2560, 1440, 60), (3840, 2160, 60)}
MAX_RENDER_RATE = 50_000_000
ROOT = "/usr/local/lib/threaddock-node/current/public"
GPU = ("nvidia0", "nvidiactl", "nvidia-uvm")


def available(*, encoding=False):
    if os.getloadavg()[0] > max(1, (os.cpu_count() or 1) / 3):
        return False
    try:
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
    except (OSError, ValueError, subprocess.SubprocessError):
        diagnostic("load_probe", "error")
        return False
    return load < (70 if encoding else 35) and memory < 8192 and (encoding or encoder < 10)


class RenderBusy(Exception):
    """An accepted task yielded to a busy PC."""


def diagnostic(stage, outcome):
    print(f"node_stage stage={stage} outcome={outcome}", file=sys.stderr, flush=True)


def decline(writer):
    # A one-byte framed refusal after the P acknowledgement. Older VPS clients
    # reject it as an undersized result; newer clients distinguish busy from error.
    writer.write(SIZE.pack(1) + b"-")
    writer.flush()


def readable_output(directory):
    # The sandbox can write names under /work. Never follow one into the host.
    directory_fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open("output.mp4", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    output = os.fdopen(fd, "rb")
    current = os.fstat(fd)
    if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
        output.close()
        raise ValueError("Invalid render output")
    return output


def progress_mark(writer):
    writer.write(SIZE.pack(0))
    writer.flush()


def monitor_peer(peer):
    monitor = select.poll()
    monitor.register(peer.fileno(), select.POLLERR | select.POLLHUP)
    return lambda: bool(monitor.poll(0))


def render(directory, bitrate, bounds, limit, *, cancelled, progress):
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
        "--size",
        str(16 * 1024**2),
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
    diagnostic("render", "started")
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as job:
        try:
            deadline = time.monotonic() + 55 + limit / 1_000_000
            sample = time.monotonic() + 3
            previous = 0
            while job.poll() is None:
                if cancelled():
                    diagnostic("render", "disconnected")
                    return False
                if time.monotonic() > deadline:
                    diagnostic("render", "timeout")
                    return False
                if time.monotonic() >= sample:
                    if not available(encoding=True):
                        raise RenderBusy
                    try:
                        info = (directory / "output.mp4").lstat()
                    except FileNotFoundError:
                        info = None
                    if info and stat.S_ISREG(info.st_mode) and info.st_size > previous:
                        progress()
                        previous = info.st_size
                    sample = time.monotonic() + 3
                time.sleep(0.25)
            if job.returncode:
                diagnostic("render", "process_error")
                return False
            diagnostic("render", "ok")
            return True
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
    writer.write(b"P")  # Progress-capable TDF1 receiver.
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


def public_command(gateway, scratch=None):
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
        # Bind the job directory on the service's size-limited tmpfs.
        "--bind",
        str(scratch or gateway.parent / "job"),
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
            "import sys; sys.path.insert(0,'/usr/local/lib/threaddock-node/current/public'); from worker.public_node import main; main()",
        ]
    )
    return args


def run_public(payload, writer, gateway):
    directory = gateway.parent / "job"
    directory.mkdir(mode=0o700)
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


def serve(reader, writer, *, header=None):
    if header is None:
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
        or not 80000 <= rate <= MAX_RENDER_RATE
        or (w, h, fps) not in BOUNDS
    ):
        diagnostic("render_admission", "invalid")
        writer.write(b"-")
        writer.flush()
        return
    if not available():
        diagnostic("render_admission", "busy")
        writer.write(b"-")
        writer.flush()
        return
    with tempfile.TemporaryDirectory() as work:
        directory = Path(work)
        if shutil.disk_usage(work).free < size + limit + 64 * 1024**2:
            writer.write(b"-")
            writer.flush()
            return
        writer.write(b"P")
        writer.flush()
        diagnostic("render_admission", "accepted")
        with (directory / "input.mp4").open("xb") as source:
            while size:
                part = reader.read(min(size, 65536))
                if not part:
                    diagnostic("render_input", "disconnected")
                    return
                source.write(part)
                size -= len(part)
        with (directory / "input.mp4").open("rb") as media:
            if media.read(8)[4:] != b"ftyp":
                diagnostic("render_input", "invalid")
                return
        try:
            # Admission already happened before transferring the source. Keep
            # the existing in-flight load ceiling, not the idle threshold.
            if not available(encoding=True):
                raise RenderBusy
            if not render(
                directory,
                rate,
                (w, h, fps),
                limit,
                cancelled=monitor_peer(writer),
                progress=lambda: progress_mark(writer),
            ):
                return
        except RenderBusy:
            diagnostic("render", "busy")
            decline(writer)
            return
        with readable_output(directory) as result:
            length = os.fstat(result.fileno()).st_size
            if 0 < length <= limit and result.read(8)[4:] == b"ftyp":
                result.seek(0)
                writer.write(SIZE.pack(length))
                while length:
                    data = result.read(min(length, 65536))
                    if not data:
                        return
                    writer.write(data)
                    length -= len(data)
                writer.flush()


def check_sandbox(gateway):
    (gateway.parent / "job").mkdir(mode=0o700)
    command = public_command(gateway)
    command[-1] = """import sys
sys.path.insert(0,"/usr/local/lib/threaddock-node/current/public")
from worker.node_check import check
check()
"""
    subprocess.run(command, stdin=subprocess.DEVNULL, check=True, timeout=30)


class TimedReader:
    """A bridge may wait idle indefinitely; each accepted job must keep sending bytes."""

    def __init__(self, stream, idle=8):
        self.fd = stream.fileno()
        self.idle = idle
        self.monitor = select.poll()
        self.monitor.register(self.fd, select.POLLIN | select.POLLHUP | select.POLLERR)

    def read(self, size):
        result = bytearray()
        while len(result) < size:
            if not self.monitor.poll(round(self.idle * 1000)):
                raise TimeoutError("Input stopped")
            part = os.read(self.fd, size - len(result))
            if not part:
                break
            result.extend(part)
        return bytes(result)


def connect_once(command):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as ssh:
        try:
            first = ssh.stdout.read(1)
            if not first:
                return False
            reader = TimedReader(ssh.stdout)
            header = first + reader.read(HEADER.size - 1)
            if len(header) != HEADER.size:
                return False
            # A buffered writer may short-write to the pipe; use its write-all interface.
            import io

            writer = io.BufferedWriter(ssh.stdin)
            try:
                serve(reader, writer, header=header)
            finally:
                writer.close()
            return True
        finally:
            signal.alarm(0)
            ssh.stdin.close()
            try:
                ssh.wait(timeout=2)
            except subprocess.TimeoutExpired:
                ssh.kill()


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
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    delay = 1
    while True:
        try:
            handled = connect_once(command)
        except (BrokenPipeError, OSError, EOFError, ValueError):
            handled = False
        if handled:
            delay = 1
        else:
            time.sleep(delay)
            delay = min(30, 2 * delay)
