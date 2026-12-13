"""Core creates test data and keys on a private tmpfs. Only the socket directory is shared with the worker."""

import asyncio
import json
import math
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import wave
from contextlib import closing
from pathlib import Path

GROUP = Path("/sys/fs/cgroup")
SOCKET = Path("/run/media/public.sock")
MIB = 1024**2


def counters(name):
    return {key: int(count) for key, count in (line.split() for line in (GROUP / name).read_text().splitlines())}


def verify_limits(memory, cpu_tenths, cpus):
    quota, period = map(int, (GROUP / "cpu.max").read_text().split())
    events = counters("memory.events")
    if (
        period <= 0
        or 10 * quota != cpu_tenths * period
        or int((GROUP / "memory.max").read_text()) != memory * MIB
        or int((GROUP / "memory.swap.max").read_text()) != 0
        or sorted(os.sched_getaffinity(0)) != cpus
        or events["oom"]
        or events["oom_kill"]
    ):
        raise RuntimeError("Unexpected CPU/RAM/swap limits, affinity or OOM")
    return {"group": GROUP.stat().st_ino, "peak_bytes": int((GROUP / "memory.peak").read_text())}


def supervise(memory):
    """Apply bounded pressure only inside the worker cgroup; never aim for OOM."""
    stop = False

    def request_stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, request_stop)
    ballast = bytearray(memory * MIB * 55 // 100)
    ballast[::4096] = b"\x01" * len(range(0, len(ballast), 4096))
    load = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-filter_threads",
        "1",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=960x540:r=24",
        "-an",
        "-c:v",
        "libx264",
        "-threads",
        "3",
        "-preset",
        "veryfast",
        "-f",
        "null",
        "-",
    ]
    samples = []
    worker = subprocess.Popen([sys.executable, "-B", "-m", "worker", "--socket", str(SOCKET)])
    try:
        # Do not charge worker initialization or binary self-checks to the measurement.
        while not SOCKET.is_socket():
            if stop or worker.poll() is not None:
                raise RuntimeError("Worker startup failed")
            time.sleep(0.05)
        encoder = subprocess.Popen(load, stdout=subprocess.DEVNULL)
        try:
            while not stop:
                if worker.poll() is not None or encoder.poll() is not None:
                    raise RuntimeError("Worker or pressure encoder exited prematurely")
                stats = counters("cpu.stat")
                samples.append(
                    [time.monotonic(), stats["usage_usec"], stats["nr_throttled"], counters("memory.stat")["anon"]]
                )
                time.sleep(0.2)
            if worker.poll() is not None or encoder.poll() is not None:
                raise RuntimeError("Lost worker or CPU load")
        finally:
            encoder.terminate()
            encoder.wait(timeout=5)
    finally:
        worker.terminate()
        if worker.wait(timeout=5) != 0:
            raise RuntimeError("Worker shutdown failed")
    return {"samples": samples, "ballast_bytes": len(ballast)}


def protected_fixture(root, scratch):
    """Only fabricate an empty encrypted fixture on a new private no-swap mount."""
    import sqlcipher3

    from archive.repository import ArchiveRepository
    from config import Settings
    from services.secure_storage import pinned_keys
    from storage.database import SCHEMA, Database
    from storage.keys import STORAGE_BINDING

    data, pins = root / "data", root / "pins"
    data.mkdir(mode=0o700)
    (data / "archive").mkdir(mode=0o700)
    pins.mkdir(mode=0o700)
    for identifier in ("database-v1", "attachments-v1"):
        with (pins / f"{identifier}.key").open("xb") as key:
            key.write(secrets.token_bytes(32))
    settings = Settings(
        token="",
        data_dir=data,
        media_mode="isolated",
        storage_mode="sqlcipher",
        storage_expected_generation=1,
        storage_key_directory=pins,
        storage_media_scratch=scratch,
        database_key_version=1,
        attachment_key_version=1,
        media_shared_slots=1,
        min_free_bytes=MIB,
        max_download_bytes=MIB,
    )
    keys = pinned_keys(settings)
    target = data / "threaddock.sqlite3"
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlcipher3.connect(target)) as db:
        db.set_key(keys.cipher.key.hex())
        db.execute("PRAGMA cipher_log_level=NONE")
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript(SCHEMA)
        with db:
            db.execute("INSERT INTO state(key, value) VALUES (?, ?)", (STORAGE_BINDING, keys.binding))
    with closing(Database(target, scratch, cipher=keys)) as db:
        ArchiveRepository(db)
    return settings


def tone(path):
    # This synthetic WAV forces real decoding and AAC encoding (not a remux).
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
        stream.writeframes((b"\x00\x10" * 50 + b"\x00\xf0" * 50) * 882)


async def wait_ready(client):
    from services.media_ipc import connect

    # AF_UNIX bind() can publish the path before listen(), especially with
    # a shared CPU. Retry only connection setup, never a dispatched job.
    while True:
        try:
            _, writer = await connect(client.socket, uuid.uuid4().hex, client.profile)
        except (FileNotFoundError, ConnectionRefusedError):
            await asyncio.sleep(0.05)
            continue
        writer.close()
        await writer.wait_closed()
        return


async def shared_phases(audio, public, private, written):
    reader, writer = await asyncio.open_unix_connection("/run/media/pressure.sock")

    async def command(code, expected):
        writer.write(code)
        await writer.drain()
        if await reader.readexactly(1) != expected:
            raise RuntimeError("Missing pressure transition acknowledgement")

    phases = {}
    try:
        for code, clients in (("P", [public]), ("A", [private]), ("B", [public, private])):
            await command(code.encode(), b"+")
            before = len(written)
            start = time.monotonic()
            count = 0
            while time.monotonic() - start < 6:
                # The actual shared admission slot stays in force even in the paired phase.
                async with asyncio.TaskGroup() as jobs:
                    for current in clients:
                        jobs.create_task(audio(current))
                count += len(clients)
            phases[code] = {"start": start, "end": time.monotonic(), "jobs": count, "writes": len(written) - before}
            await command(b"-", b"-")
    finally:
        writer.close()
        await writer.wait_closed()
    return phases


async def exercise(repo, client, work, private=None):
    source = work / "synthetic.wav"
    tone(source)
    repo.ensure_owner(10)
    repo.update_owner(10, {"enabled": True})
    repo.save_connection("fixture", 10, True, {"can_reply": True})

    async def audio(current):
        with tempfile.TemporaryDirectory(dir=work) as directory:
            result = await current.extract_audio(source, Path(directory))
            if result is None or result.duration <= 0 or result.path(Path(directory)).stat().st_size <= 12:
                raise RuntimeError("Failed synthetic IPC conversion")

    async with asyncio.timeout(45):
        await wait_ready(client)
        await audio(client)
        if private is not None:
            await wait_ready(private)
            await audio(private)
    times, written = [], []
    began = time.monotonic()

    async def ingest():
        while True:
            started = time.monotonic()
            now = time.time()
            row = repo.ingest(
                owner_id=10,
                connection_id="fixture",
                source_chat_id=30,
                title="Fixture",
                username="",
                telegram_id=len(times) + 1,
                sent_at=now,
                changed_at=now,
                outgoing=False,
                sender_id=30,
                media_group=None,
                payload={
                    "body": "synthetic",
                    "media": [],
                    "protected": False,
                    "reply_to": None,
                    "ephemeral": False,
                    "temporary_kind": None,
                },
            )
            if not row:
                raise RuntimeError("Missing synthetic ingest")
            written.append(time.monotonic())
            times.append((written[-1] - started) * 1000)
            await asyncio.sleep(0.05)

    jobs = 0
    phases = {}
    async with asyncio.timeout(30), asyncio.TaskGroup() as group:
        writer = group.create_task(ingest())
        try:
            if private is not None:
                phases = await shared_phases(audio, client, private, written)
                jobs = sum(phase["jobs"] for phase in phases.values())
            else:
                while time.monotonic() - began < 6:
                    await audio(client)
                    jobs += 1
        finally:
            writer.cancel()
    end = time.monotonic()
    if jobs < 4 or len(written) < 60:
        raise RuntimeError("Insufficient mixed workload")
    commits = [began, *written, end]
    return {
        "start": began,
        "end": end,
        "conversions": jobs,
        "phases": phases,
        "archive_writes": len(written),
        "max_commit_gap_ms": round(1000 * max(b - a for a, b in zip(commits, commits[1:])), 3),
        "ingest_p95_ms": round(sorted(times)[math.ceil(len(times) * 0.95) - 1], 3),
    }


def core(shared=False):
    from archive.repository import ArchiveRepository
    from core.image_policy import ISOLATED_CORE
    from services.media_scratch import require_media_scratch
    from services.pipeline import MediaPipeline
    from services.secure_storage import RuntimeStorage

    if not ISOLATED_CORE:
        raise RuntimeError("Wrong Core image")
    root = require_media_scratch(Path("/fixture"), Path("/app/data"))
    settings = protected_fixture(root, Path("/run/td-pressure"))
    if shared:
        from dataclasses import replace

        settings = replace(
            settings,
            media_auth_socket="/run/media/authorized.sock",
            media_auth_profile="fixture",
            cookies_allowed_user_ids=frozenset({20}),
        )
    storage = RuntimeStorage.prepare(settings)
    with closing(storage.open_database(settings)) as db:
        pipeline = MediaPipeline(settings, db, None, media_root=storage.media_root)
        private = None
        if shared:
            from core.models import Destination
            from services.cookies import private_scope

            private = pipeline._remote(private_scope(settings, Destination(20, 1, 20)))
            if not private.profile or private.admission is None or private.admission is not pipeline.executor.admission:
                raise RuntimeError("Missing authorized IPC or shared admission")
        result = asyncio.run(exercise(ArchiveRepository(db), pipeline.executor, pipeline.work, private))
    # Reopen through the actual generation-bound preflight, not a plaintext fallback.
    reopened = RuntimeStorage.prepare(settings)
    with closing(reopened.open_database(settings)) as db:
        if (
            db.connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or db.connection.execute("SELECT COUNT(*) FROM archive_messages").fetchone()[0] != result["archive_writes"]
            or db.connection.execute("PRAGMA foreign_key_check").fetchone() is not None
        ):
            raise RuntimeError("Archive verification failed after reopening")
    return result


def main():
    role, memory, cpu_tenths, affinity = sys.argv[1:]
    uid = {"core": 10001, "worker": 10002}[role]
    if (
        os.geteuid() != uid
        or not Path("/.dockerenv").is_file()
        or [name for _, name in socket.if_nameindex()] != ["lo"]
    ):
        raise RuntimeError("Expected unprivileged offline container")
    signal.alarm(120)
    os.umask(0o077)
    limits = int(memory), int(cpu_tenths), list(map(int, affinity.split(",")))
    verify_limits(*limits)
    result = core(os.getenv("TD_CI_SHARED_POOL") == "1") if role == "core" else supervise(int(memory))
    print(json.dumps({**result, **verify_limits(*limits)}))


if __name__ == "__main__":
    main()
