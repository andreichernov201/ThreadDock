"""Cancellable subprocesses with bounded output and process-tree termination."""

import asyncio
import errno
import logging
import os
import signal
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from core import image_policy
from core import texts as T
from core.errors import MediaError
from core.scheduling import Candidate, Estimate

logger = logging.getLogger(__name__)
Resource = Literal["network", "compute"]

DISK_ERRORS = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
RESOURCE_ERRORS = DISK_ERRORS | {errno.ENOMEM, errno.EAGAIN, errno.EMFILE, errno.ENFILE}


@dataclass
class _Waiting:
    position: int
    entered: float
    timeout: float
    estimate: Estimate
    ready: asyncio.Future[None]
    bypasses: int = 0


class ComputeSlots:
    """Single-loop, non-preemptive admission. Never hold a slot during cooldown."""

    def __init__(self, count: int):
        self.free = count
        self.waiting: list[_Waiting] = []
        self.sequence = 0
        self.fifo_until = 0.0

    def _dispatch(self):
        now = time.monotonic()
        self.waiting = [w for w in self.waiting if not w.ready.cancelled()]
        while self.free and self.waiting:
            head = self.waiting[0]
            index = 0
            if head.bypasses >= 3:
                # After a burst let the oldest jobs through before allowing overtaking again.
                self.fifo_until = now + 1
            elif now >= self.fifo_until:
                candidates = [
                    Candidate(w.position, now - w.entered, w.estimate, w.timeout - (now - w.entered))
                    for w in self.waiting[:4]
                ]
                index = min(range(len(candidates)), key=lambda i: candidates[i].rank())
            for older in self.waiting[:index]:
                older.bypasses += 1
            self.free -= 1
            self.waiting.pop(index).ready.set_result(None)

    @asynccontextmanager
    async def permit(self, estimate: Estimate, timeout: float):
        self.sequence += 1
        ready = asyncio.get_running_loop().create_future()
        self.waiting.append(_Waiting(self.sequence, time.monotonic(), timeout, estimate, ready))
        self._dispatch()
        try:
            await ready
            yield
        finally:
            # Cancellation between grant and wake-up must also return the permit.
            if not ready.cancelled():
                self.free += 1
            self._dispatch()


@dataclass
class _Slots:
    network: asyncio.Semaphore
    compute: ComputeSlots
    light: asyncio.Semaphore | None


_slots: ContextVar[_Slots | None] = ContextVar("process_slots", default=None)


@contextmanager
def process_limits(*, network: int, compute: int, overlap=False):
    token = _slots.set(
        _Slots(asyncio.Semaphore(network), ComputeSlots(compute), asyncio.Semaphore(1) if overlap else None)
    )
    try:
        yield
    finally:
        _slots.reset(token)


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes


def worker_environment() -> dict[str, str]:
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SSL_CERT_FILE"}
    environment = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    environment.update(DENO_NO_UPDATE_CHECK="1", DENO_NO_PROMPT="1", PYTHONUTF8="1")
    environment["DENO_DIR"] = os.getenv("DENO_DIR", str(Path(tempfile.gettempdir()) / "threaddock-deno"))
    return environment


def directory_size(directory: Path) -> int:
    total = 0
    for path in directory.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except FileNotFoundError:
            continue  # yt-dlp may rename a .part file during this scan.
    return total


def remove_directory(directory: Path, parent: Path) -> None:
    import shutil

    parent = parent.resolve()
    target = directory.resolve()
    if directory.is_symlink() or target == parent or not target.is_relative_to(parent):
        raise ValueError("Refusing to remove a directory outside its parent")
    if target.exists():
        shutil.rmtree(target)


async def stop_process(process: asyncio.subprocess.Process) -> None:
    # Process.wait() can wait for pipe closure as well as the child. A reader
    # that exceeded its output limit may have paused its full pipe indefinitely.
    for reader in (process.stdout, process.stderr):
        transport = getattr(reader, "_transport", None)
        if transport is not None:
            transport.close()
    if os.name == "nt":
        if process.returncode is not None:
            return
        taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32/taskkill.exe"
        killer = await asyncio.create_subprocess_exec(
            str(taskkill),
            "/PID",
            str(process.pid),
            "/T",
            "/F",
            env=worker_environment(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            await asyncio.wait_for(killer.wait(), timeout=5)
        except TimeoutError:
            killer.kill()
            await killer.wait()
    else:
        # The group can outlive its leader and hold the stdout/stderr pipes open.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


async def _read_bounded(reader: asyncio.StreamReader, limit: int) -> bytes:
    output = bytearray()
    while chunk := await reader.read(65536):
        output.extend(chunk)
        if len(output) > limit:
            raise MediaError(T.SERVICES_PROCESSES_RESPONSE_TOO_LARGE, code="output_limit")
    return bytes(output)


async def reap_process(launch: asyncio.Task, tasks: list[asyncio.Task]) -> None:
    async def finish():
        # A child may exist before create_subprocess_exec finishes preparing pipes.
        try:
            process = await launch
        except OSError:
            return  # The launching task already reports the spawn failure.
        try:
            await stop_process(process)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # A disconnect, worker timeout and shutdown can all cancel the same request.
    # Keep the process permit until cleanup completes, including repeated cancels.
    cleanup = asyncio.create_task(finish())
    cancelled = None
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError as error:
            cancelled = error
    cleanup.result()
    if cancelled is not None:
        raise cancelled


async def _run_process(
    command: list[str],
    *,
    cwd: Path | None,
    output_limit: int,
    watch_directory: Path | None,
    max_disk_bytes: int | None,
    progress_timeout: float | None,
) -> ProcessResult:
    high_water = 0
    poll = 0.2
    if progress_timeout is not None:
        if not watch_directory or not max_disk_bytes:
            raise ValueError("A progress timeout requires a bounded output directory")
        high_water = directory_size(watch_directory)
        last_progress = asyncio.get_running_loop().time()
        poll = min(poll, progress_timeout / 4)
    flags = (
        {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    launch = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            env=worker_environment(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **flags,
        )
    )
    tasks = []
    try:
        process = await asyncio.shield(launch)
        tasks = [
            asyncio.create_task(_read_bounded(process.stdout, output_limit)),
            asyncio.create_task(_read_bounded(process.stderr, output_limit)),
            asyncio.create_task(process.wait()),
        ]
        if watch_directory and max_disk_bytes:
            async with asyncio.timeout(progress_timeout) as idle:
                while not all(task.done() for task in tasks):
                    for task in tasks:
                        if task.done() and not task.cancelled() and task.exception():
                            raise task.exception()
                    size = directory_size(watch_directory)
                    if size > max_disk_bytes:
                        raise MediaError(T.SERVICES_PROCESSES_DOWNLOAD_TOO_LARGE, code="file_too_large")
                    # Reuse the disk guard. A rename, a rewrite or a heartbeat is
                    # not progress. Never move the outer download/request timers.
                    if progress_timeout is not None and size - high_water >= 16384:
                        now = asyncio.get_running_loop().time()
                        # A slow but advancing transfer gets a wider idle window
                        # than a stalled fast mirror. The outer deadline still wins.
                        seconds_per_block = (now - last_progress) * 16384 / (size - high_water)
                        window = min(progress_timeout, max(8, 4 * seconds_per_block))
                        high_water = size
                        last_progress = now
                        idle.reschedule(now + window)
                    await asyncio.wait(tasks, timeout=poll, return_when=asyncio.FIRST_EXCEPTION)
        stdout, stderr, returncode = await asyncio.gather(*tasks)
        if watch_directory and max_disk_bytes and directory_size(watch_directory) > max_disk_bytes:
            raise MediaError(T.SERVICES_PROCESSES_DOWNLOAD_TOO_LARGE, code="file_too_large")
        return ProcessResult(returncode, stdout, stderr)
    finally:
        await reap_process(launch, tasks)


async def run_process(
    command: list[str],
    *,
    timeout: float,
    cwd: Path | None = None,
    output_limit: int = 8 * 1024**2,
    watch_directory: Path | None = None,
    max_disk_bytes: int | None = None,
    progress_timeout: float | None = None,
    resource: Resource | None = None,
    estimate: Estimate = Estimate(),
) -> ProcessResult:
    if image_policy.ISOLATED_CORE:
        raise MediaError(T.SERVICES_PROCESSES_RESOURCE_UNAVAILABLE, code="worker_unavailable")
    slots = _slots.get()
    permit = nullcontext()
    if slots and resource == "compute":
        if slots.light and estimate.interactive:
            permit = slots.light
        else:
            permit = slots.compute.permit(estimate, timeout)
    elif slots and resource == "network":
        permit = slots.network
    started = time.monotonic()
    acquired = None
    outcome = "error"
    try:
        async with asyncio.timeout(timeout), permit:
            acquired = time.monotonic()
            result = await _run_process(
                command,
                cwd=cwd,
                output_limit=output_limit,
                watch_directory=watch_directory,
                max_disk_bytes=max_disk_bytes,
                progress_timeout=progress_timeout,
            )
        outcome = "nonzero" if result.returncode else "ok"
        return result
    except TimeoutError as error:
        outcome = "timeout"
        raise MediaError(T.SERVICES_PROCESSES_TIMEOUT, code="timeout", retryable=True) from error
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except OSError as error:
        if error.errno in RESOURCE_ERRORS:
            outcome = "resource_limit"
            code = "disk_full" if error.errno in DISK_ERRORS else "worker_unavailable"
            raise MediaError(T.SERVICES_PROCESSES_RESOURCE_UNAVAILABLE, code=code, retryable=True) from error
        raise
    finally:
        if resource:
            finished = time.monotonic()
            logger.info(
                "media_stage stage=%s_process outcome=%s wait_ms=%d elapsed_ms=%d",
                resource,
                outcome,
                round(((acquired or finished) - started) * 1000),
                round((finished - started) * 1000),
            )
