"""Each worker limits concurrent jobs based on cgroup v2 pressure and free space in its temporary directory."""

import asyncio
import shutil
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Pressure:
    free: int
    memory: int = 0
    maximum: int = 0
    cpu: float = 0
    io: float = 0
    ram: float = 0
    reclaimable: int = 0

    @property
    def fraction(self):
        return max(0, self.memory - self.reclaimable) / self.maximum if self.maximum else 0


def read(root: Path, name: str) -> str:
    try:
        return (root / name).read_text(encoding="ascii").strip()
    except OSError:
        return ""


def sample(directory: Path, root: Path = Path("/sys/fs/cgroup")) -> Pressure:
    def psi(resource):
        for line in read(root, resource + ".pressure").splitlines():
            if line.startswith("some "):
                for pair in line.split():
                    if pair.startswith("avg10="):
                        return float(pair.split("=")[1])
        return 0

    limits = [int(value) for name in ("memory.high", "memory.max") if (value := read(root, name)).isdigit()]
    stats = {
        k: int(v) for line in read(root, "memory.stat").splitlines() for k, _, v in [line.partition(" ")] if v.isdigit()
    }
    reclaimable = min(stats.get("inactive_file", 0), max(0, stats.get("file", 0) - stats.get("shmem", 0)))
    return Pressure(
        shutil.disk_usage(directory).free,
        int(read(root, "memory.current") or 0),
        min(limits, default=0),
        psi("cpu"),
        psi("io"),
        psi("memory"),
        reclaimable,
    )


def metrics(directory: Path, root: Path = Path("/sys/fs/cgroup")) -> list[str]:
    state = sample(directory, root)
    values = {
        "disk_free_bytes": state.free,
        "memory_current_bytes": state.memory,
        "memory_budget_bytes": state.maximum,
        "cpu_psi_percent": state.cpu,
        "io_psi_percent": state.io,
        "memory_psi_percent": state.ram,
    }
    for name in ("memory.events", "cpu.stat"):
        for line in read(root, name).splitlines():
            key, _, value = line.partition(" ")
            if key in {"oom", "oom_kill", "usage_usec", "throttled_usec", "nr_throttled"} and value.isdigit():
                values[key + "_total"] = int(value)
    return [f"threaddock_{key} {value}" for key, value in values.items()]


# Large progressive inputs share one tmpfs. Release the download permit
# early only once the remaining output bounds fit alongside the next job.
_source_release = ContextVar("source_release", default=None)


class SourceScratch(asyncio.Lock):
    """Serialize large sources, but let a known-size result use spare space."""

    def __init__(self, directory: Path, local_bytes: int):
        super().__init__()
        self.directory = directory
        self.local_bytes = local_bytes
        self.reserved = 0
        self.changed = asyncio.Event()

    def fits(self, need):
        return shutil.disk_usage(self.directory).free >= need + self.reserved + 16 * 1024**2

    async def wait_change(self):
        self.changed.clear()
        await self.changed.wait()

    async def acquire(self):
        await super().acquire()
        try:
            # Existing local extractors still check actual file sizes/free space.
            # Do not let a new source consume a remote result already admitted.
            while self.reserved and not self.fits(self.local_bytes):
                await self.wait_change()
        except BaseException:
            self.release()
            raise
        return True

    def release(self):
        super().release()
        self.changed.set()

    @asynccontextmanager
    async def result(self, size):
        while self.locked() and not self.fits(size + self.local_bytes):
            await self.wait_change()
        if not self.fits(size):
            yield False
            return
        self.reserved += size
        try:
            yield True
        finally:
            self.reserved -= size
            self.changed.set()


@asynccontextmanager
async def result_space(lock, directory, size):
    if isinstance(lock, SourceScratch):
        async with lock.result(size) as admitted:
            yield admitted
    else:
        async with source_permit(lock):
            yield shutil.disk_usage(directory).free >= size + 16 * 1024**2


@asynccontextmanager
async def source_permit(lock):
    if lock is None:
        yield
        return
    await lock.acquire()
    held = True

    def release():
        nonlocal held
        if held:
            held = False
            lock.release()

    token = _source_release.set(release)
    try:
        yield
    finally:
        _source_release.reset(token)
        release()


def source_complete(directory, settings):
    release = _source_release.get()
    if release is None:
        return
    state = sample(directory)
    needed = settings.max_download_bytes + 2 * settings.max_upload_bytes + 16 * 1024**2
    if state.free >= needed and state.fraction < 0.6 and state.ram < 2 and state.io < 10:
        release()


class Governor:
    def __init__(self, slots: int):
        self.slots = slots
        self.limit = slots
        self.active = 0
        self.resume = 0.0

    def update(self, state: Pressure, now: float) -> int:
        if state.free < 16 * 1024**2 or state.fraction >= 0.96 or state.ram >= 25:
            self.limit = 0
            self.resume = now + 2
        elif self.limit == 0 and now < self.resume:
            return 0
        elif state.fraction >= 0.82 or state.cpu >= 60 or state.io >= 20 or state.ram >= 5:
            self.limit = 1
            self.resume = now + 5
        elif now >= self.resume and state.fraction < 0.75 and state.cpu < 40 and state.io < 10 and state.ram < 2:
            self.limit = min(self.slots, self.limit + 1)
            self.resume = now + 2
        elif self.limit == 0 and now >= self.resume:
            self.limit = 1
        return self.limit

    @asynccontextmanager
    async def admit(self, directory: Path):
        # The enclosing IPC deadline bounds waiting. Sampling and reservation
        # are synchronous on the single event loop. Running work is never evicted.
        while self.active >= self.update(sample(directory), time.monotonic()):
            await asyncio.sleep(0.25)
        self.active += 1
        try:
            yield self.limit
        finally:
            self.active -= 1
