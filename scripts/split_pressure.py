"""Check protected Core responsiveness under worker pressure on GitHub-hosted CI only."""

import argparse
import json
import math
import os
import platform
import re
import secrets
import subprocess
import sys
from contextlib import ExitStack

from scripts import staging_local as local
from scripts.deployment_profiles import PROFILES

MIB = 1024**2
LABEL = "org.threaddock.split-pressure"


def validate(core, media, memory, tenths):
    """Use only the intersection of real worker samples with the active Core window."""
    if (
        core["group"] == media["group"]
        or not 0 <= core["max_commit_gap_ms"] <= 500
        or core["archive_writes"] < 60
        or core["conversions"] < 4
    ):
        raise RuntimeError("Missing isolation or insufficient Core responsiveness")
    samples = [row for row in media["samples"] if core["start"] <= row[0] <= core["end"]]
    if len(samples) < 12:
        raise RuntimeError("Not enough simultaneous load samples")
    seconds = samples[-1][0] - samples[0][0]
    cpu_usec = samples[-1][1] - samples[0][1]
    throttled = samples[-1][2] - samples[0][2]
    minimum = min(row[3] for row in samples)
    if (
        seconds < 4
        or not all(0 < right[0] - left[0] < 1 for left, right in zip(samples, samples[1:]))
        or not math.isfinite(cpu_usec)
        or cpu_usec < seconds * (tenths / 10) * 500_000
        or throttled < 1
        or minimum < memory * MIB // 2
    ):
        raise RuntimeError("Worker pressure not sustained during Core writes")
    return {
        "overlap_seconds": round(seconds, 3),
        "worker_cpu_usec": cpu_usec,
        "worker_throttled_periods": throttled,
        "worker_min_anon_bytes": minimum,
        "worker_peak_bytes": media["peak_bytes"],
        "worker_ballast_bytes": media["ballast_bytes"],
        "core_peak_bytes": core["peak_bytes"],
        **{key: core[key] for key in ("archive_writes", "max_commit_gap_ms", "ingest_p95_ms", "conversions")},
    }


def validate_shared(core, media):
    """Measure process residency in one worker cgroup; never attest delegated child slices."""
    if (
        core["group"] == media["group"]
        or not 0 <= core["max_commit_gap_ms"] <= 500
        or media["peak_bytes"] > 832 * MIB
        or set(core["phases"]) != {"P", "A", "B"}
    ):
        raise RuntimeError("Missing Core isolation, responsiveness or bounded media pool")
    phases = {}
    last = core["start"]
    for phase in ("P", "A", "B"):
        window = core["phases"][phase]
        begin, end = window["start"], window["end"]
        if not (
            last <= begin < end <= core["end"] and end - begin >= 6 and window["jobs"] >= 4 and window["writes"] >= 60
        ):
            raise RuntimeError("Incomplete shared Core workload: " + phase)
        last = end
        rows = [r for r in media["samples"] if r[0] == phase and begin <= r[1] <= end]
        if len(rows) < 12 or not all(0 < right[1] - left[1] < 1 for left, right in zip(rows, rows[1:])):
            raise RuntimeError("Missing simultaneous worker samples: " + phase)
        seconds = rows[-1][1] - rows[0][1]
        usec = rows[-1][2] - rows[0][2]
        throttled = rows[-1][3] - rows[0][3]
        if seconds < 4 or usec < seconds * 400_000 or throttled < 1:
            raise RuntimeError("Missing sustained worker CPU pressure: " + phase)
        roles = {}
        for index, role in enumerate(("public", "authorized"), 5):
            cpu = rows[-1][index][0] - rows[0][index][0]
            resident = [row[index][1] for row in rows]
            if phase == "B":
                # Both submitted, one shared slot: do not infer simultaneous active encodes.
                valid = cpu >= 100_000 and 128 * MIB <= min(resident) <= max(resident) < 416 * MIB
            elif (phase == "P") == (role == "public"):
                valid = cpu >= 100_000 and min(resident) > 416 * MIB and min(row[4] for row in rows) > 416 * MIB
            else:
                valid = 0 <= cpu <= 50_000 and max(resident) < 416 * MIB
            if not valid:
                raise RuntimeError(f"Unverified residency or CPU in {phase}: {role}")
            roles[role] = {"cpu_usec": cpu, "min_anon_bytes": min(resident), "max_anon_bytes": max(resident)}
        phases[phase] = {
            "seconds_observed": round(seconds, 3),
            "jobs": window["jobs"],
            "archive_writes": window["writes"],
            "pool_cpu_usec": usec,
            "throttled_periods": throttled,
            **roles,
        }
    return {
        "scope": "two-processes-one-worker-cgroup",
        "sampled_phases": phases,
        "worker_peak_bytes": media["peak_bytes"],
        "core_peak_bytes": core["peak_bytes"],
        **{key: core[key] for key in ("archive_writes", "max_commit_gap_ms", "ingest_p95_ms", "conversions")},
    }


def checked(*args, **kwargs):
    result = local.docker(*args, **kwargs)
    if result.returncode:
        # Never echo docker's command (payload) or environment on failure.
        raise RuntimeError(f"docker {args[0]} failed: {result.stderr[-1024:].strip()}")
    return result.stdout.strip()


def remove_volume(name, project):
    owner = checked("volume", "inspect", "-f", '{{index .Labels "' + LABEL + '"}}', name)
    if owner != project:
        raise RuntimeError("Will not remove an unverified volume")
    checked("volume", "rm", name)


def volume(stack, name, project, options):
    label = LABEL + "=" + project
    actual = checked(
        "volume",
        "create",
        "--driver=local",
        "--label",
        label,
        "--opt=type=tmpfs",
        "--opt=device=tmpfs",
        f"--opt=o=nosuid,nodev,noexec,noswap,gid=10001,{options}",
        name,
    )
    if actual != name:
        raise RuntimeError("Unexpected temporary volume name")
    stack.callback(remove_volume, name, project)
    if checked("volume", "inspect", "-f", '{{index .Labels "' + LABEL + '"}}', name) != project:
        raise RuntimeError("Temporary volume collision")
    return "type=volume,source=" + name + ",volume-nocopy,target="


def profile_run(profile, affinity, images, *, shared_pool=False):
    if shared_pool and profile != PROFILES["small"]:
        raise RuntimeError("A shared media pool is bounded to Small only")
    limits = profile.limits(authorized=False)
    project = "tdpressure" + secrets.token_hex(12)
    label = LABEL + "=" + project
    source = local.regular(local.ROOT / "scripts/split_probe.py").decode()
    worker_source = local.regular(local.ROOT / "scripts/shared_probe.py").decode() if shared_pool else source
    affinity = ",".join(map(str, affinity))
    with ExitStack() as stack:
        ipc = volume(stack, project + "-ipc", project, "size=1m,uid=10002,mode=0750")
        fixture = volume(stack, project + "-fixture", project, "size=32m,uid=10001,mode=0700")
        scratch = volume(stack, project + "-scratch", project, "size=32m,uid=10001,mode=0700")

        def run(role, memory, tenths, options):
            is_core = role == "core"
            name = project + "-" + role
            stack.callback(local.cleanup, name, label)
            return checked(
                "run",
                "--name",
                name,
                "--label",
                label,
                "--label",
                "com.docker.compose.project=" + project,
                "--pull=never",
                "--init",
                "--no-healthcheck",
                "--read-only",
                "--security-opt=no-new-privileges",
                "--cap-drop=ALL",
                "--network=none",
                "--cgroupns=private",
                "--pids-limit=128",
                "--user=10001:10001" if is_core else "--user=10002:10001",
                "--cpu-shares=2048" if is_core else "--cpu-shares=512",
                f"--cpus={tenths / 10:.1f}",
                "--cpuset-cpus=" + affinity,
                f"--memory={memory}m",
                f"--memory-swap={memory}m",
                "--entrypoint=/opt/venv/bin/python",
                *options,
                images[role],
                "-B",
                "-c",
                source if is_core else worker_source,
                role,
                str(memory),
                str(tenths),
                affinity,
                timeout=100,
            )

        tenths = 8 * profile.cores
        worker = run(
            "worker",
            limits["media"],
            tenths,
            [
                "--detach",
                "--mount",
                ipc + "/run/media",
                "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=96m,mode=1777",
                "--env=MEDIA_THREADS=" + str(profile.threads),
            ],
        )
        if not re.fullmatch("[a-f0-9]{64}", worker):
            raise RuntimeError("Missing worker ID")
        report = json.loads(
            run(
                "core",
                limits["bot"],
                10 * profile.cores,
                [
                    *(["--env=TD_CI_SHARED_POOL=1"] if shared_pool else []),
                    "--mount",
                    ipc + "/run/media,readonly",
                    "--mount",
                    fixture + "/fixture",
                    "--mount",
                    scratch + "/run/td-pressure",
                ],
            )
        )
        if shared_pool:
            checked("wait", worker, timeout=20)
        else:
            checked("stop", "--timeout=14", worker, timeout=20)
        if checked("inspect", "-f", "{{.State.ExitCode}}:{{.State.OOMKilled}}", worker) != "0:false":
            raise RuntimeError("Worker did not stop cleanly")
        samples = json.loads(checked("logs", worker))
        return {
            "cpuset_size": profile.cores,
            "core_limit_mib": limits["bot"],
            "worker_limit_mib": limits["media"],
            "worker_cpu_quota": tenths / 10,
            **(validate_shared(report, samples) if shared_pool else validate(report, samples, limits["media"], tenths)),
        }


def launch(name, *, shared_pool=False):
    if (
        name not in ("small", "medium")
        or (shared_pool and name != "small")
        or os.getenv("GITHUB_ACTIONS") != "true"
        or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"
        or platform.system() != "Linux"
        or os.geteuid() == 0
    ):
        raise RuntimeError("Requires non-root hosted Linux CI and a bounded profile")
    profile = PROFILES[name]
    affinity = sorted(os.sched_getaffinity(0))[: profile.cores]
    if len(affinity) != profile.cores:
        raise RuntimeError("Insufficient CPUs")
    checkout = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=local.ROOT, env=local.ENV, text=True, timeout=10
    ).strip()
    if not re.fullmatch("[0-9a-f]{40}", checkout) or checkout != os.environ["GITHUB_SHA"]:
        raise RuntimeError("Unexpected CI checkout")
    metadata = {
        "run_id": int(os.environ["GITHUB_RUN_ID"]),
        "run_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "checkout_sha": checkout,
        "profile": name,
    }
    images = {}
    for role, tag in (("core", "core-isolated"), ("worker", "media-worker-minimal")):
        image = checked("image", "inspect", "--format={{.Id}}", "threaddock:" + tag)
        local.check_local_image(image, hosted_ci=True)
        images[role] = image
    if images["core"] == images["worker"]:
        raise RuntimeError("Missing separate images")
    return {**metadata, "image_ids": images, **profile_run(profile, affinity, images, shared_pool=shared_pool)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=["small", "medium"], required=True)
    parser.add_argument("--shared-pool", action="store_true", help="Small only: share a cgroup between two workers")
    args = parser.parse_args()
    name = args.profile
    try:
        result = launch(name, shared_pool=args.shared_pool)
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"{name}: {error if isinstance(error, RuntimeError) else type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
