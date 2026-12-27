"""One-CPU resource check; the Vault path is the existing browser acceptance."""

import argparse
import asyncio
import hashlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from socket import AF_INET
from unittest.mock import patch

SOURCE_URL = "https://www.youtube.com/watch?v=fixture0001"
PEER_PORT = "peer-port"
PREPARE_READY = "prepare-ready"
PREPARE_RECEIPT = "prepare-receipt"
AGE_AMD64_ARCHIVE_SHA256 = "63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd"
AGE_ARCHIVE_LIMIT = 24 * 1024**2
RECEIPT = "vault-pilot: "
SAMPLE_SECONDS = 0.05


class NoSourceInternet:
    def __init__(self, *, download_timeout):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass


async def worker_peer(root: Path, source: Path):
    from services.media import MediaTools
    from services.processes import process_limits
    from services.ytdlp import YtDlpAdapter
    from worker.server import Server
    from worker.settings import WorkerSettings

    async def local_input(adapter, link, directory):
        if link.url != SOURCE_URL:
            raise AssertionError("Unexpected pilot media request")
        target = directory / "source.mkv"
        await asyncio.to_thread(shutil.copyfile, source, target)
        return target, "Pilot media fixture"

    convert = MediaTools.compatible_video

    async def timed_convert(tools, *args, **kwargs):
        started = time.monotonic()
        (root / PREPARE_READY).touch(exist_ok=False)
        result = await convert(tools, *args, **kwargs)
        (root / PREPARE_RECEIPT).write_text(json.dumps([started, time.monotonic()]), encoding="ascii")
        return result

    server = Server(WorkerSettings(threads=1))
    stopped = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopped.set)
    with (
        patch("worker.server.PublicHttp", NoSourceInternet),
        patch.object(YtDlpAdapter, "download", local_input),
        patch.object(MediaTools, "compatible_video", timed_convert),
        process_limits(network=1, compute=1),
    ):
        async with await asyncio.start_server(server.handle, host="127.0.0.1", port=0, family=AF_INET) as listener:
            (endpoint,) = listener.sockets
            marker = root / "port.pending"
            marker.write_text(str(endpoint.getsockname()[1]), encoding="ascii")
            marker.replace(root / PEER_PORT)
            try:
                await stopped.wait()
            finally:
                await server.shutdown()


def pilot_transport(root: Path):
    # The cloud runner cannot open Unix sockets. Replace only the stream open
    # in this fixture, leaving the application's actual IPC protocol intact.
    port = int((root / PEER_PORT).read_text(encoding="ascii"))
    if not 0 < port <= 65535:
        raise ValueError("Invalid fixture media port")

    async def open_peer(path):
        if path != str(root / "media.sock"):
            raise AssertionError("Unexpected pilot media endpoint")
        return await asyncio.open_connection("127.0.0.1", port, family=AF_INET)

    return patch("asyncio.open_unix_connection", open_peer)


def verified_age(archive: Path, directory: Path) -> Path:
    with archive.open("rb") as source:
        raw = source.read(AGE_ARCHIVE_LIMIT + 1)
    if len(raw) > AGE_ARCHIVE_LIMIT or hashlib.sha256(raw).hexdigest() != AGE_AMD64_ARCHIVE_SHA256:
        raise ValueError("Expected the published age 1.4.0 Linux x86-64 archive")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as release:
        members = [release.getmember(name) for name in ("age/age", "age/age-keygen")]
        if any(not member.isfile() for member in members):
            raise ValueError("Unexpected executable in age release archive")
        directory.mkdir(mode=0o700)
        try:
            for member in members:
                destination = directory / Path(member.name).name
                with release.extractfile(member) as binary, destination.open("xb") as output:
                    shutil.copyfileobj(binary, output)
                destination.chmod(0o700)
        except BaseException:
            shutil.rmtree(directory)
            raise
    return (directory / "age").resolve()


def generate_video(target: Path):
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1280x720:rate=24:duration=36",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=36",
            "-c:v",
            "mpeg4",
            "-q:v",
            "5",
            "-threads:v",
            "1",
            "-c:a",
            "libmp3lame",
            str(target),
        ],
        check=True,
        timeout=45,
    )


def own_process_tree():
    children = {}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
            # /proc/<pid>/task/.../children is unavailable on some cloud kernels.
            fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            children.setdefault(int(fields[1]), []).append(proc)
    pending, visited = [Path("/proc") / str(os.getpid())], set()
    while pending:
        proc = pending.pop()
        if proc.name in visited:
            continue
        visited.add(proc.name)
        yield proc
        pending.extend(children.get(int(proc.name), ()))


def sample_process_tree() -> tuple[int, set[str]]:
    pages = 0
    roles = set()
    for proc in own_process_tree():
        with suppress(FileNotFoundError, ProcessLookupError):
            pages += int((proc / "statm").read_text().split()[1])
            roles.add((proc / "comm").read_text().strip())
    return pages * os.sysconf("SC_PAGE_SIZE"), roles


def scratch_usage(root: Path) -> int:
    total = 0
    # Chromium produces transient sockets and symlinks. Count only regular files
    # in the private scratch, without following profile links.
    for file in root.rglob("*"):
        with suppress(FileNotFoundError):
            meta = file.lstat()
            if stat.S_ISREG(meta.st_mode):
                total += meta.st_size
    return total


@contextmanager
def child(command, *, environment, output):
    process = subprocess.Popen(
        command, start_new_session=True, env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=output
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)


def wait_for_peer(root: Path, process):
    deadline = time.monotonic() + 10
    while not (root / PEER_PORT).is_file():
        if process.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError("Private pilot media peer did not start")
        time.sleep(SAMPLE_SECONDS)


def measure(process, worker, scratch: Path):
    started = time.monotonic()
    peak_rss = peak_disk = 0
    observed = set()
    while process.poll() is None:
        if worker.poll() is not None:
            raise RuntimeError("Private pilot media peer stopped early")
        if time.monotonic() - started > 150:
            raise RuntimeError("Private pilot browser acceptance timed out")
        rss, roles = sample_process_tree()
        observed |= roles
        peak_rss = max(peak_rss, rss)
        peak_disk = max(peak_disk, scratch_usage(scratch))
        time.sleep(SAMPLE_SECONDS)
    return {
        "affinity_cpus": len(os.sched_getaffinity(0)),
        "sample_interval_ms": int(SAMPLE_SECONDS * 1000),
        "process_tree_peak_sampled_rss_bytes": peak_rss,
        "scratch_peak_sampled_file_bytes": peak_disk,
        "observed_ffmpeg": "ffmpeg" in observed,
        "observed_age": "age" in observed,
        "wall_seconds": round(time.monotonic() - started, 3),
    }


def pilot(args, lab: Path):
    scratch = lab / "tmp"
    scratch.mkdir(mode=0o700)
    video = lab / "input.mkv"
    age = verified_age(args.age_archive, lab / "age-bin")
    generate_video(video)
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(lab),
        "TMPDIR": str(scratch),
        "XDG_CACHE_HOME": str(scratch / "xdg-cache"),
        "XDG_CONFIG_HOME": str(scratch / "xdg-config"),
        "VAULT_AGE": str(age),
        "VAULT_PYTHON": sys.executable,
        "VAULT_CANDIDATE_DIR": str(args.candidate_dir),
        "VAULT_CANDIDATE_SHA256": args.candidate_sha256,
        "VAULT_PILOT_PEER": str(lab),
        "VAULT_ACCEPTANCE_AUDIO_SECONDS": "94",
    }
    for name in ("VAULT_CHROMIUM", "NODE_PATH"):
        if value := os.environ.get(name):
            environment[name] = value
    worker_command = [
        sys.executable,
        "-B",
        "-m",
        "tests.private_vault_pilot",
        "--media-peer",
        str(lab),
        str(video),
    ]
    browser_command = ["node", "--test", "tests/private_vault_owner_acceptance_browser.cjs"]
    with (lab / "worker.log").open("w+") as worker_log, (lab / "browser.log").open("w+") as browser_log:
        try:
            with child(worker_command, environment=environment, output=worker_log) as worker:
                wait_for_peer(lab, worker)
                with child(browser_command, environment=environment, output=browser_log) as browser:
                    result = measure(browser, worker, scratch)
                    if browser.returncode != 0:
                        raise RuntimeError("Private pilot browser acceptance failed")
        finally:
            browser_log.seek(0)
            details = browser_log.read()
            print(details, end="")
            worker_log.seek(0)
            if errors := worker_log.read():
                print(errors, end="", file=sys.stderr)
    (traffic,) = [json.loads(line.split(RECEIPT, 1)[1]) for line in details.splitlines() if RECEIPT in line]
    if not result["observed_ffmpeg"]:
        raise RuntimeError("No FFmpeg process sampled during the contention run")
    return result | traffic | {"input_video_bytes": video.stat().st_size}


def main():
    if sys.argv[1:2] == ["--extract-age"]:
        archive, directory = map(Path, sys.argv[2:])
        print(verified_age(archive, directory))
        return
    if sys.argv[1:2] == ["--media-peer"]:
        root, source = map(Path, sys.argv[2:])
        asyncio.run(worker_peer(root, source))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--age-archive", type=lambda value: Path(value).resolve(strict=True), required=True)
    parser.add_argument("--candidate-dir", type=lambda value: Path(value).resolve(strict=True), required=True)
    parser.add_argument("--candidate-sha256", required=True)
    args = parser.parse_args()
    if sys.platform != "linux" or os.uname().machine != "x86_64" or len(os.sched_getaffinity(0)) != 1:
        parser.error("Use Linux x86-64 with taskset and exactly one allowed CPU")
    with (args.candidate_dir / "manifest.json").open("rb") as manifest:
        if hashlib.file_digest(manifest, "sha256").hexdigest() != args.candidate_sha256:
            parser.error("Candidate manifest does not match the reviewed pin")
    with tempfile.TemporaryDirectory(prefix="td-pilot-", dir="/tmp") as work:
        print(json.dumps(pilot(args, Path(work)), sort_keys=True))


if __name__ == "__main__":
    main()
