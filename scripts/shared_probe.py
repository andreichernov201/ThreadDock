"""Hosted Small-only experiment. Two real worker processes, one bounded cgroup, no real cookies."""

import asyncio
import json
import multiprocessing
import os
import select
import signal
import socket
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

GROUP = Path("/sys/fs/cgroup")
IPC = Path("/run/media")
MIB = 1024**2
ROLES = ("public", "authorized")
# Controlled synthetic anonymous memory, not an estimate of FFmpeg's footprint.
PHASES = {"P": (420, 0), "A": (0, 420), "B": (144, 144)}


def worker(role, pipe):
    """Run the usual worker startup, signal handling, IPC governor and FFmpeg path."""
    from worker.__main__ import main

    private = role == "authorized"
    root = Path("/tmp") / role
    root.mkdir()
    os.environ.update(HOME=str(root), TMPDIR=str(root))
    if private:
        jar = root / "empty"
        jar.touch(exist_ok=False)
        os.environ.update(MEDIA_AUTH_PROFILE="fixture", WORKER_COOKIES_FILE=str(jar))
    args = SimpleNamespace(authorized=private, offline=False, check=False, socket=IPC / (role + ".sock"))

    async def serve():
        resident = None

        def adjust():
            nonlocal resident
            command = pipe.recv_bytes(2)
            size = {b"-": 0, b"+": 420, b"=": 144}[command]
            resident = bytearray(size * MIB)
            resident[::4096] = b"\x01" * (size * 256)
            pipe.send_bytes(command)

        asyncio.get_running_loop().add_reader(pipe.fileno(), adjust)
        await main(args)

    asyncio.run(serve())


def counters(name):
    return {key: int(count) for key, count in (line.split() for line in (GROUP / name).read_text().splitlines())}


def verify(affinity):
    events = counters("memory.events")
    quota, period = map(int, (GROUP / "cpu.max").read_text().split())
    if (
        period <= 0
        or quota * 10 != period * 8
        or int((GROUP / "memory.max").read_text()) != 832 * MIB
        or int((GROUP / "memory.swap.max").read_text()) != 0
        or os.sched_getaffinity(0) != {affinity}
        or events["oom"]
        or events["oom_kill"]
    ):
        raise RuntimeError("Unexpected shared cgroup or OOM")
    return GROUP.stat().st_ino


def usage(child):
    if not child.is_alive():
        raise RuntimeError("Lost worker")
    proc = Path("/proc") / str(child.pid)
    if (proc / "cgroup").read_bytes() != Path("/proc/self/cgroup").read_bytes():
        raise RuntimeError("Worker moved outside the pool")
    # Fields 14 to 17 include the worker and its reaped FFmpeg/ffprobe children.
    fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    cpu_usec = sum(map(int, fields[11:15])) * 1_000_000 // os.sysconf("SC_CLK_TCK")
    anon = next(line for line in (proc / "status").read_text().splitlines() if line.startswith("RssAnon:"))
    if anon.split()[2] != "kB":
        raise RuntimeError("Missing worker RSS units")
    return [cpu_usec, int(anon.split()[1]) * 1024]


def adjust(pipes, sizes):
    def resize(pipe, size):
        command = {0: b"-", 420: b"+", 144: b"="}[size]
        pipe.send_bytes(command)
        if not pipe.poll(4) or pipe.recv_bytes(2) != command:
            raise RuntimeError("Worker did not confirm ballast transition")

    # Always relinquish the previous allocation before charging the next one.
    for pipe in pipes:
        resize(pipe, 0)
    if int((GROUP / "memory.current").read_text()) + (sum(sizes) + 96) * MIB > 832 * MIB:
        raise RuntimeError("Insufficient pool headroom")
    for pipe, size in zip(pipes, sizes, strict=True):
        if size:
            resize(pipe, size)


def stop(child):
    early = not child.is_alive()
    if not early:
        child.terminate()
    child.join(5)
    if early or child.exitcode != 0:
        if child.is_alive():
            child.kill()
            child.join(2)
        raise RuntimeError("Worker did not stop gracefully")


def supervise():
    # The supervisor is single-threaded on the Linux runner. No application
    # state, open key files, database or credentials exist at fork.
    ctx = multiprocessing.get_context("fork")
    children, pipes, samples = [], [], []
    with ExitStack() as stack:
        for role in ROLES:
            parent, remote = ctx.Pipe()
            child = ctx.Process(target=worker, args=(role, remote))
            child.start()
            remote.close()
            stack.callback(parent.close)
            stack.callback(stop, child)
            pipes.append(parent)
            children.append(child)
        server = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        control = IPC / "pressure.sock"
        server.bind(str(control))
        control.chmod(0o660)
        server.listen(1)
        server.settimeout(60)
        client = stack.enter_context(server.accept()[0])
        client.settimeout(5)
        for expected, sizes in PHASES.items():
            if client.recv(1) != expected.encode():
                raise RuntimeError("Invalid pressure phase")
            adjust(pipes, sizes)
            client.sendall(b"+")
            while not select.select([client], [], [], 0.25)[0]:
                stats = counters("cpu.stat")
                samples.append(
                    [
                        expected,
                        time.monotonic(),
                        stats["usage_usec"],
                        stats["nr_throttled"],
                        counters("memory.stat")["anon"],
                        *[usage(child) for child in children],
                    ]
                )
            if client.recv(1) != b"-":
                raise RuntimeError("Incomplete pressure phase")
            client.sendall(b"-")
    return samples


def main():
    role, memory, quota, affinity = sys.argv[1:]
    if (
        (role, memory, quota) != ("worker", "832", "8")
        or os.geteuid() != 10002
        or not Path("/.dockerenv").is_file()
        or [name for _, name in socket.if_nameindex()] != ["lo"]
    ):
        raise RuntimeError("Expected bounded offline Small worker")
    signal.alarm(120)
    os.umask(0o077)
    group = verify(int(affinity))
    samples = supervise()
    if verify(int(affinity)) != group:
        raise RuntimeError("Unexpected group identity")
    print(json.dumps({"group": group, "samples": samples, "peak_bytes": int((GROUP / "memory.peak").read_text())}))


if __name__ == "__main__":
    main()
