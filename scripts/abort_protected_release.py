"""Owner-local, pre-write abort: resume only the pinned legacy containers."""

import argparse
import json
import subprocess
import time
from pathlib import Path

from scripts.begin_protected_release import BASE, _file, _unique, load_session
from scripts.finish_protected_release import (
    CERTIFICATES,
    DISABLED,
    LegacyCaddy,
    _caddy_state,
)
from scripts.host_maintenance import SOURCE, _assert_current, _docker, _legacy_state
from scripts.prepare_protected_production import PROJECT
from scripts.protected_cutover_fence import CutoverPins, FenceRefused, locked_cutover
from scripts.protected_writer_readiness import verify_cutover_readiness

RESTART_POLICIES = ("always", "unless-stopped")


def _runtime_caddy(base: Path) -> LegacyCaddy:
    record = json.loads(_file(base / "shared" / "protected" / "runtime-policy.json", 8192), object_pairs_hook=_unique)
    if record.get("schema") != "threaddock-protected-runtime-v1":
        raise ValueError("Untrusted legacy edge policy")
    return LegacyCaddy(record["caddy_container_id"], record["caddy_image_id"])


def _require_no_candidate() -> None:
    if _docker(
        "container",
        "ls",
        "--all",
        "--quiet",
        "--no-trunc",
        "--filter",
        f"label=com.docker.compose.project={PROJECT}",
    ).strip():
        raise FenceRefused("Protected project has or had a container; refusing legacy startup")


def _legacy_health(container_id: str) -> None:
    end = time.monotonic() + 45
    while True:
        state = json.loads(
            _docker(
                "container",
                "inspect",
                "--format",
                "{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}}",
                container_id,
            )
        )
        if state == "healthy":
            return
        if state != "starting" or time.monotonic() >= end:
            raise FenceRefused("Legacy bot health is not confirmed")
        time.sleep(1)


def abort_before_writes(
    base: Path,
    commit: str,
    *,
    bot_restart: str,
    caddy_restart: str,
) -> None:
    if bot_restart not in RESTART_POLICIES or caddy_restart not in RESTART_POLICIES:
        raise ValueError("Require the independently recorded legacy restart policies")
    with locked_cutover(base) as fence:
        session = load_session(base, commit)
        policy = session.policy
        pins = CutoverPins(commit, SOURCE, policy.candidate_volume, session.snapshot_sha256)
        legacy = policy.legacy()
        caddy = _runtime_caddy(base)
        previous = base / "releases" / legacy.commit
        caddy_policy = {"Name": caddy_restart, "MaximumRetryCount": 0}

        def verify_and_resume(expected: CutoverPins) -> bool:
            if expected != pins:
                return False
            _assert_current(legacy)
            _require_no_candidate()
            verify_cutover_readiness(
                old_container_id=legacy.container_id,
                old_image_id=legacy.image_id,
                source_volume=expected.source_volume,
                candidate_volume=expected.candidate_volume,
                candidate_created=False,
            )
            if _legacy_state(legacy) != ("no", "exited", 0, False, ""):
                raise FenceRefused("Legacy bot has no proven clean stopped state")
            for volume in CERTIFICATES.values():
                if _docker(
                    "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"volume={volume}"
                ).splitlines() != [caddy.container_id.encode()]:
                    raise FenceRefused("Certificate volume has another holder")
            running, original = _caddy_state(caddy, previous)
            if original != (caddy_policy if running else DISABLED):
                raise FenceRefused("Legacy Caddy restart policy is not pinned")
            _require_no_candidate()
            attempted: list[str] = []
            try:
                if not running:
                    attempted.append(caddy.container_id)
                    _docker("container", "start", caddy.container_id, timeout=30)
                    if _caddy_state(caddy, previous) != (True, DISABLED):
                        raise FenceRefused("Pinned Caddy did not start")
                attempted.append(legacy.container_id)
                _docker("container", "start", legacy.container_id, timeout=30)
                if _legacy_state(legacy)[:2] != ("no", "running"):
                    raise FenceRefused("Pinned legacy bot did not start")
                _legacy_health(legacy.container_id)
                _require_no_candidate()
                _assert_current(legacy)
                if not running:
                    _docker("container", "update", "--restart", caddy_restart, caddy.container_id)
                _docker("container", "update", "--restart", bot_restart, legacy.container_id)
                if _legacy_state(legacy)[:2] != (bot_restart, "running"):
                    raise FenceRefused("Legacy bot restart policy not confirmed")
                if _caddy_state(caddy, previous) != (True, caddy_policy):
                    raise FenceRefused("Legacy Caddy restart policy not confirmed")
            except BaseException:
                # The durable marker still prevents another legitimate deploy. A timed-out
                # start is treated as possibly successful. Never stop an already-live Caddy.
                for container_id in reversed(attempted):
                    try:
                        _docker("container", "update", "--restart", "no", container_id)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        pass
                    try:
                        _docker("container", "stop", "--time", "45", container_id, timeout=65)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        pass
                raise
            return True

        # The callback is never invoked after write admission. Remove the fence
        # only after the pinned legacy services are back and policy was confirmed.
        fence.abort_before_writes(pins, verify_and_resume)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit", help="Exact in-progress maintenance commit")
    parser.add_argument("--bot-restart", required=True, choices=RESTART_POLICIES)
    parser.add_argument("--caddy-restart", required=True, choices=RESTART_POLICIES)
    args = parser.parse_args()
    try:
        abort_before_writes(BASE, args.commit, bot_restart=args.bot_restart, caddy_restart=args.caddy_restart)
    except (OSError, ValueError, TypeError, KeyError, FenceRefused, subprocess.SubprocessError):
        parser.exit(
            1, "Pre-write abort refused or interrupted. Inspect the fence and pinned legacy containers locally.\n"
        )
    print("legacy-protected-abort-complete")


if __name__ == "__main__":
    main()
