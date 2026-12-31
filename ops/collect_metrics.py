"""Publish a local, aggregate ThreadDock snapshot; no listener or archive mount."""

import argparse
import json
import os
import re
import select
import stat
import subprocess
import tempfile
import time
from pathlib import Path

MAX_OUTPUT = 8192
CONTAINER = re.compile(r"[0-9a-f]{64}")
PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
NUMBER = re.compile(r"-?[0-9]{1,19}(?:\.[0-9]{1,9})?")
WORKERS = ("media", "preview", "egress")
DOCKER = ("/usr/bin/docker", "--host", "unix:///var/run/docker.sock")

# Pass only the fixed health CLI schema across the container boundary.
SCALARS = {
    "ready",
    "context_probe_ok",
    "context_percent",
    "apify_remaining_cents",
    "apify_reserved_posts",
    "apify_account_usage_microusd",
    "apify_observed_timestamp_seconds",
    "archive_media_errors_total",
    "vault_pending_media",
    "vault_unavailable_media",
    "heartbeat_age_seconds",
    "oldest_queued_seconds",
    "prepared_total",
    "telegram_hits_total",
    "retried_total",
    "disk_free_bytes",
    "public_spool_free_bytes",
    "api_files_free_bytes",
    "memory_current_bytes",
    "memory_budget_bytes",
    "cpu_psi_percent",
    "io_psi_percent",
    "memory_psi_percent",
    "oom_total",
    "oom_kill_total",
    "usage_usec_total",
    "throttled_usec_total",
    "nr_throttled_total",
}
QUEUES = {
    "jobs": ("queued", "running", "ready", "sending", "failed", "uncertain"),
    "archive_tasks": ("pending", "running", "sending", "failed", "uncertain"),
    "reply_jobs": ("queued", "uploading", "sending", "failed", "uncertain"),
}
CORE_SERIES = frozenset(
    {f"threaddock_{name}" for name in SCALARS}
    | {f'threaddock_jobs{{queue="{queue}",state="{state}"}}' for queue, states in QUEUES.items() for state in states}
    | {f'threaddock_phase_samples{{phase="{phase}"}}' for phase in ("prepare", "deliver")}
    | {
        f'threaddock_phase_seconds{{phase="{phase}",quantile="{quantile}"}}'
        for phase in ("prepare", "deliver")
        for quantile in ("0.5", "0.95", "0.99")
    }
)


VERSION_SERIES = re.compile(r'threaddock_version_info\{version="[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}(?:rc[0-9]{1,3})?"\}')
RELEASE_SERIES = re.compile(r'threaddock_monitor_release_info\{commit="[0-9a-f]{40}"\}')
_DETAIL_STAGES = (
    "worker_queue",
    "classify",
    "instagram_apify",
    "instagram_metadata",
    "tiktok_direct",
    "tiktok_player",
    "gallery",
    "video_extractor",
    "file_download",
    "video_prepare",
    "ffprobe",
    "remux",
    "verify_packets",
    "decode",
    "transcode",
    "network_process",
)
_DETAIL_ROUTES = ("node_fetch", "remote_render")
_DETAIL_REASONS = (
    "ok",
    "busy",
    "disconnected",
    "invalid",
    "budget",
    "slower",
    "timeout",
    "fallback",
    "no_node",
    "cancelled",
)
DETAIL_SERIES = frozenset(
    {
        "threaddock_monitor_pc_idle",
        "threaddock_monitor_pc_active",
        "threaddock_monitor_vault_integrity_verified_timestamp_seconds",
    }
    | {
        f'threaddock_monitor_stage_millis{{stage="{stage}",quantile="{quantile}"}}'
        for stage in _DETAIL_STAGES
        for quantile in ("0.5", "0.95")
    }
    | {
        f'threaddock_monitor_stage_samples{{stage="{stage}",outcome="{outcome}"}}'
        for stage in _DETAIL_STAGES
        for outcome in ("ok", "error")
    }
    | {
        f'threaddock_monitor_pc_routes{{stage="{stage}",reason="{reason}"}}'
        for stage in _DETAIL_ROUTES
        for reason in _DETAIL_REASONS
    }
)


def worker_samples(output: str, now: int) -> dict[str, int]:
    document = json.loads(output)
    if not isinstance(document, dict) or set(document) - {"timestamp", "stages", "routes", "pc"}:
        raise ValueError("Invalid media metrics snapshot")
    timestamp = document["timestamp"]
    if type(timestamp) is not int or not 0 <= now - timestamp <= 45:
        return {}

    def bounded_list(values, limits):
        return (
            isinstance(values, list)
            and len(values) == len(limits)
            and all(type(value) is int and 0 <= value <= limit for value, limit in zip(values, limits, strict=True))
        )

    samples = {}
    stages, routes = document["stages"], document["routes"]
    if not isinstance(stages, dict) or not isinstance(routes, dict):
        raise ValueError("Invalid media metrics snapshot")
    for stage, values in stages.items():
        if stage not in _DETAIL_STAGES or not bounded_list(values, (128, 128, 99_999_999, 99_999_999)):
            raise ValueError("Invalid media stage")
        ok, error, p50, p95 = values
        if not 0 < ok + error <= 128 or p50 > p95:
            raise ValueError("Invalid media stage sample")
        for outcome, count in (("ok", ok), ("error", error)):
            samples[f'threaddock_monitor_stage_samples{{stage="{stage}",outcome="{outcome}"}}'] = count
        for quantile, milliseconds in (("0.5", p50), ("0.95", p95)):
            samples[f'threaddock_monitor_stage_millis{{stage="{stage}",quantile="{quantile}"}}'] = milliseconds
    route_total = 0
    for key, count in routes.items():
        stage, _, reason = key.partition(":")
        if (
            stage not in _DETAIL_ROUTES
            or reason not in _DETAIL_REASONS
            or type(count) is not int
            or not 1 <= count <= 128
        ):
            raise ValueError("Invalid media route")
        route_total += count
        samples[f'threaddock_monitor_pc_routes{{stage="{stage}",reason="{reason}"}}'] = count
    if route_total > 128:
        raise ValueError("Invalid media route total")
    if "pc" in document:
        if not bounded_list(document["pc"], (8, 16)):
            raise ValueError("Invalid PC bridge count")
        samples["threaddock_monitor_pc_idle"], samples["threaddock_monitor_pc_active"] = document["pc"]
    return samples


def docker(*args: str) -> tuple[int, str]:
    """Bound time and output even if a container prints unexpected content."""
    deadline = time.monotonic() + 5
    with subprocess.Popen(
        (*DOCKER, *args),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    ) as process:
        assert process.stdout is not None
        output = bytearray()
        try:
            while True:
                ready, _, _ = select.select([process.stdout], [], [], max(0, deadline - time.monotonic()))
                if not ready:
                    raise TimeoutError
                block = os.read(process.stdout.fileno(), MAX_OUTPUT + 1 - len(output))
                if not block:
                    break
                output.extend(block)
                if len(output) > MAX_OUTPUT:
                    raise ValueError("Docker output too large")
            return process.wait(timeout=max(0, deadline - time.monotonic())), output.decode("ascii")
        finally:
            if process.poll() is None:
                process.kill()


def health_samples(status: int, output: str) -> dict[str, str]:
    accepted = {}
    seen_version = False
    for line in output.splitlines():
        series, _, value = line.partition(" ")
        if VERSION_SERIES.fullmatch(series):
            if seen_version or value != "1":
                raise ValueError("Invalid version metric")
            seen_version = True
        elif series not in CORE_SERIES:
            continue
        if series in accepted or not NUMBER.fullmatch(value):
            raise ValueError("Invalid health output")
        accepted[series] = value
    if status not in (0, 1) or accepted.get("threaddock_ready") != str(1 - status):
        raise ValueError("Missing or inconsistent readiness")
    return accepted


def project_services(project: str) -> dict[str, list[str]]:
    status, output = docker(
        "ps",
        "--no-trunc",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--format",
        '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.oneoff"}}',
    )
    if status:
        raise ValueError("Cannot list containers")
    services = {name: [] for name in ("bot", *WORKERS)}
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or not CONTAINER.fullmatch(fields[0]):
            raise ValueError("Invalid container list")
        ident, service, oneoff = fields
        if service in services and oneoff.lower() != "true":
            services[service].append(ident)
    return services


def worker_healthy(ids: list[str]) -> bool:
    if len(ids) != 1:
        return False
    try:
        # Never inspect the environment, mounts or arguments.
        return docker(
            "container", "inspect", "--format", "{{if .State.Health}}{{.State.Health.Status}}{{end}}", ids[0]
        ) == (
            0,
            "healthy\n",
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def timestamp_receipt(path: Path, now: int) -> int:
    """Only trust a local root/operator-owned, immutable-to-others time receipt."""
    try:
        # O_NONBLOCK also stops a misconfigured FIFO from holding up the probe.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                return 0
            raw = handle.read(32)
        if re.fullmatch(rb"[1-9][0-9]{0,11}\n?", raw):
            epoch = int(raw)
            if epoch <= now:
                return epoch
    except OSError:
        pass
    return 0


def host_memory() -> dict[str, int]:
    try:
        content = Path("/proc/meminfo").read_text(encoding="ascii")
    except (OSError, ValueError):
        return {}
    values = {}
    for field in ("MemAvailable", "MemTotal"):
        match = re.search(rf"^{field}:\s+([0-9]+) kB$", content, re.MULTILINE)
        if match:
            values[field] = int(match[1]) * 1024
    return {
        f"threaddock_monitor_host_memory_{name}_bytes": values[field]
        for name, field in (("available", "MemAvailable"), ("total", "MemTotal"))
        if field in values
    }


def worker_load(ids: list[str], root: Path = Path("/sys/fs/cgroup")) -> dict[str, int | str]:
    if len(ids) != 1 or not CONTAINER.fullmatch(ids[0]):
        return {}
    for directory in (root / "system.slice" / f"docker-{ids[0]}.scope", root / "docker" / ids[0]):
        try:
            memory = int((directory / "memory.current").read_text(encoding="ascii"))
            pressure = (directory / "cpu.pressure").read_text(encoding="ascii")
        except (OSError, ValueError):
            continue
        if match := re.match(r"some avg10=([0-9]+[.][0-9]+) ", pressure):
            return {"memory_bytes": memory, "cpu_psi_percent": match[1]}
    return {}


def collect(
    project: str, workers: tuple[str, ...], receipts: Path | None, now: int, *, details: bool = False
) -> dict[str, str | int]:
    samples: dict[str, str | int] = {
        "threaddock_monitor_collected_timestamp_seconds": now,
        "threaddock_monitor_probe_ok": 0,
        "threaddock_ready": 0,
    }
    samples.update(host_memory())
    if receipts is not None:
        for name in ("backup_snapshot", "restore_verified"):
            samples[f"threaddock_monitor_{name}_timestamp_seconds"] = timestamp_receipt(receipts / name, now)
        integrity = timestamp_receipt(receipts / "vault_integrity_verified", now)
        if integrity:
            samples["threaddock_monitor_vault_integrity_verified_timestamp_seconds"] = integrity
    if workers:
        samples["threaddock_monitor_workers_ready"] = 0
    try:
        services = project_services(project)
    except (OSError, ValueError, subprocess.SubprocessError):
        return samples
    if workers:
        healthy = {name: worker_healthy(services[name]) for name in workers}
        samples["threaddock_monitor_workers_ready"] = int(all(healthy.values()))
        for name, ready in healthy.items():
            prefix = f"threaddock_monitor_{name}_"
            samples[prefix + "ready"] = int(ready)
            for key, value in worker_load(services[name]).items():
                samples[prefix + key] = value
    if len(services["bot"]) == 1:
        try:
            samples.update(
                health_samples(
                    *docker("exec", "--workdir", "/app", services["bot"][0], "python", "-B", "health.py", "--metrics")
                )
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return samples
        samples["threaddock_monitor_probe_ok"] = 1
        if details:
            try:
                status, output = docker(
                    "container",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "org.threaddock.cutover.commit"}}',
                    services["bot"][0],
                )
                commit = output.strip()
                if status == 0 and re.fullmatch(r"[a-f0-9]{40}", commit):
                    samples[f'threaddock_monitor_release_info{{commit="{commit}"}}'] = 1
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
    if details and len(services["media"]) == 1:
        try:
            status, output = docker("exec", services["media"][0], "cat", "/tmp/threaddock-media-metrics.json")
            if status == 0:
                samples.update(worker_samples(output, now))
        except (OSError, KeyError, ValueError, RecursionError, subprocess.SubprocessError):
            pass
    return samples


def write_snapshot(path: Path, samples: dict[str, str | int]) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".threaddock-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as output:
            for series, value in sorted(samples.items()):
                output.write(f"{series} {value}\n")
            os.fchmod(output.fileno(), 0o640)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", default="threaddock")
    parser.add_argument("--worker", action="append", choices=WORKERS, default=[])
    parser.add_argument("--receipts", type=Path)
    parser.add_argument("--details", action="store_true", help="Include the running release and public media stages")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not PROJECT.fullmatch(args.project) or not args.output.is_absolute() or args.output.suffix != ".prom":
        parser.error("Use a Compose project name and an absolute .prom output path")
    if args.receipts is not None and not args.receipts.is_absolute():
        parser.error("Use an absolute receipt directory")
    try:
        write_snapshot(
            args.output,
            collect(
                args.project, tuple(dict.fromkeys(args.worker)), args.receipts, int(time.time()), details=args.details
            ),
        )
    except OSError:
        parser.exit(1, "Cannot write the metrics snapshot.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
