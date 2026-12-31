"""Check or reload the active protected release's Apify settings without building or replacing containers."""

import argparse
import os
import subprocess
import time
from pathlib import Path

from scripts import isolated_production_apify as apify
from scripts import refresh_protected_release as refresh


def wait_same_runtime(release, model, images, volume, expected):
    deadline = time.monotonic() + 150
    while True:
        try:
            observed = refresh.running(release, model, images, volume)
        except (ValueError, KeyError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)
        else:
            refresh.require(observed == expected, "Container identities changed during Apify reload")
            return


def reload(*, apply):
    protected = refresh.BASE / "shared/protected"
    current = refresh.BASE / "current"
    with refresh.locked_cutover(refresh.BASE) as fence:
        release = current.resolve(strict=True)
        refresh.require(
            release == Path(__file__).resolve().parents[1]
            and release.parent == refresh.BASE / "releases"
            and refresh.COMMIT.fullmatch(release.name),
            "Use the tool shipped with the active authenticated release",
        )
        refresh._directory(protected)
        refresh.require(not os.path.lexists(protected / "refresh-inflight.json"), "A protected refresh is in progress")
        record = fence._read()
        refresh.require(record is not None and record[0] == refresh.WRITES_ALLOWED, "Protected cutover is not complete")
        volume = record[1].candidate_volume
        directory = apify.profile_directory(release, protected)
        refresh.require(directory is not None, "This running release has no configured Apify topology")
        host, auth, _, _ = refresh.host_runtime(protected, volume)
        document, digests, _ = refresh.manifest(release)
        base = refresh.prepare_model(release, digests, host, authorized=auth)
        refresh._paths(base, release)
        live_cap = apify.live_monthly_cap(refresh.docker)
        model = apify.runtime_model(base, directory, monthly_cap_cents=live_cap)
        images = refresh.image_ids(set(document["images"].values()))
        observed = refresh.running(release, model, images, volume)
        config = refresh.verify_runtime_config(base, host.core_env, directory)
        refresh.require(config.monthly_cap_cents == live_cap, "A changed monthly cap requires a protected refresh")
        state = "enabled" if config.enabled else "disabled"
        print(f"protected-apify-preflight-{state}", flush=True)
        if not apply:
            return

        # No compose up, pull, volume change or release-pointer write. Core
        # keeps its container, exact image and normal graceful-stop behavior.
        for service, grace in (("egress", "10"), ("bot", "45")):
            refresh.require(current.resolve(strict=True) == release, "Active release changed during Apify reload")
            expected = observed[refresh.RUNTIME.index(service)]
            refresh.require(refresh.inspect(service)[0] == expected, "Unexpected container before restart")
            refresh.docker("container", "restart", "--time", grace, expected, timeout=int(grace) + 30)
            wait_same_runtime(release, model, images, volume, observed)
            if service == "egress":
                output = refresh.docker(
                    "exec", expected, "python", "-B", "-c", apify.token_probe(config.enabled, live=True), timeout=5
                )
                refresh.require(apify.token_stamp(output) == config.egress, "Egress token mount changed during reload")
                if config.enabled:
                    refresh.docker(
                        "exec", f"{refresh.PROJECT}-media-1", "python", "-B", "-c", apify.SOCKET_PROBE, timeout=5
                    )
                refresh.require(apify.mount_stamp(host.core_env) == config.core, "Core config changed during reload")
            else:
                script = (
                    refresh.runtime_config_probe(True)
                    + apify.STAT_STAMP
                    + """
import os
if any(key in os.environ for key in ("APIFY_ENABLED", "APIFY_MONTHLY_MAX_CENTS", "APIFY_ALLOWED_USER_IDS", "APIFY_API_TOKEN", "APIFY_API_TOKEN_FILE")):
    raise SystemExit(1)
print(*stamp(os.stat('/app/.env')))
"""
                )
                output = refresh.docker("exec", expected, "python", "-B", "-c", script, timeout=10)
                status, _, stamp = output.partition(b"\n")
                wanted = b"protected-apify-config-active" if config.enabled else b"protected-dormant-config-ok"
                refresh.require(
                    status == wanted and stamp == config.core, "Core is not using the checked configuration"
                )
        print(f"protected-apify-reloaded-{state}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Restart only the same egress and Core containers")
    args = parser.parse_args()
    try:
        reload(apply=args.apply)
    except ValueError as error:
        parser.exit(1, f"Protected Apify configuration refused: {error}\n")
    except (OSError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Protected Apify reload could not complete ({type(error).__name__}). Check host state.\n")


if __name__ == "__main__":
    main()
