"""Read-only Small profile cgroup observations. Never start, reconfigure or load a service."""

import argparse
import json
import re
import time
from pathlib import Path

from scripts import deployment_profiles as profiles

MIB = profiles.MIB
WORKERS = ("media", "media-auth")
CAPS = {"root": 1536, "core": 384, "pool": 832, "bot": 384, "media": 624, "media-auth": 624}


def groups(ids: dict[str, str]) -> dict[str, Path]:
    if len(set(ids.values())) != 3 or not all(re.fullmatch("[0-9a-f]{64}", name) for name in ids.values()):
        raise ValueError("Require three distinct full container IDs")
    root = profiles.CGROUP
    paths = {"root": root, "core": root / "threaddock-core.slice", "pool": root / "threaddock-media.slice"}
    for role in ("bot", *WORKERS):
        parent = paths["core" if role == "bot" else "pool"]
        paths[role] = parent / f"docker-{ids[role]}.scope"
    return paths


def fields(path: Path) -> dict[str, int]:
    return {key: int(value) for key, value in (line.split() for line in path.read_text(encoding="ascii").splitlines())}


def sample(paths: dict[str, Path]) -> dict:
    profiles.check_shared_slices(profiles.PROFILES["small"])
    for parent, roles in (("core", ("bot",)), ("pool", WORKERS)):
        if {path for path in paths[parent].iterdir() if path.is_dir()} != {paths[role] for role in roles}:
            raise ValueError("Unexpected slice membership")
    current, cpu, anon, events, identity = {}, {}, {}, {}, {}
    for role, path in paths.items():
        identity[role] = path.stat().st_ino
        if fields(path / "cgroup.events")["populated"] != 1:
            raise ValueError("Empty group")
        current[role] = int((path / "memory.current").read_text())
        maximum = int((path / "memory.max").read_text())
        if maximum != CAPS[role] * MIB or not 0 <= current[role] <= maximum:
            raise ValueError("Unexpected memory budget or overage")
        counts = fields(path / "memory.events")
        events[role] = (counts["oom"], counts["oom_kill"])
        if role in ("bot", *WORKERS):
            cpu[role] = fields(path / "cpu.stat")["usage_usec"]
            if int((path / "memory.swap.max").read_text()) != 0:
                raise ValueError("Unexpected swap allowance")
        if role in WORKERS:
            anon[role] = fields(path / "memory.stat")["anon"]
    return dict(identity=identity, current=current, events=events, cpu=cpu, anon=anon)


def observe(paths: dict[str, Path], seconds: int) -> dict:
    previous = sample(paths)
    peaks = previous["current"].copy()
    anon_peaks = previous["anon"].copy()
    streak = dict.fromkeys((*WORKERS, "overlap"), 0)
    longest = streak.copy()
    bot_cpu = 0
    for _ in range(seconds * 4):
        time.sleep(0.25)
        now = sample(paths)
        if previous["identity"] != now["identity"] or previous["events"] != now["events"]:
            raise ValueError("Group changed or OOM event")
        usage = {role: value - previous["cpu"][role] for role, value in now["cpu"].items()}
        if min(usage.values()) < 0:
            raise ValueError("CPU counter reset")
        for role, value in now["current"].items():
            peaks[role] = max(peaks[role], value)
        for busy, quiet in (WORKERS, WORKERS[::-1]):
            anon_peaks[busy] = max(anon_peaks[busy], now["anon"][busy])
            borrowed = (
                now["current"][busy] > 416 * MIB
                and now["anon"][busy] > 416 * MIB
                and usage[busy] >= 10000
                and usage[quiet] <= 2500
                and now["current"][quiet] < 416 * MIB
            )
            streak[busy] = streak[busy] + 1 if borrowed else 0
        overlap = all(usage[worker] >= 10000 for worker in WORKERS)
        streak["overlap"] = streak["overlap"] + 1 if overlap else 0
        if overlap:
            bot_cpu += usage["bot"]
        for key in streak:
            longest[key] = max(longest[key], streak[key])
        previous = now
    return {
        "sampled_peak_bytes": peaks,
        "sampled_anon_peak_bytes": anon_peaks,
        "longest_consecutive_intervals": longest,
        "bot_cpu_usec_during_overlap": bot_cpu,
        "new_oom_events": 0,
        "all_signals_observed": min(longest.values()) >= 3 and bot_cpu > 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for role in ("bot", *WORKERS):
        parser.add_argument("--" + role, required=True)
    parser.add_argument("--seconds", type=int, default=60)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 300:
        parser.error("Observation must be between 1 and 300 seconds")
    try:
        paths = groups({"bot": args.bot, "media": args.media, "media-auth": args.media_auth})
        report = observe(paths, args.seconds)
    except (OSError, KeyError, ValueError):
        parser.exit(2, "Invalid or changed Small hierarchy, budget, counters or OOM event; observation rejected.\n")
    print(json.dumps(report, sort_keys=True))
    return 0 if report["all_signals_observed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
