"""Replace a healthy protected release in place using an independently verified image packet."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from scripts import maintenance_snapshot
from scripts.activate_protected_production import COMMIT_LABEL, MODEL_LABEL, compose_sha256
from scripts.begin_protected_release import BASE, COMMIT, HEX, _directory, _file, _sync, _unique
from scripts.check_web import check_public_app
from scripts.prepare_protected_production import PROJECT, HostPins, prepare_model
from scripts.protected_cutover_fence import WRITES_ALLOWED, locked_cutover
from scripts.release_images import compose_environment
from scripts.resume_protected_release import _authorization

WORKERS = ("egress", "media", "preview")
RUNTIME = (*WORKERS, "bot")
DOCKER = maintenance_snapshot.DOCKER
CONTAINER = (
    "[{{json .Id}},{{json .Image}},{{json .Config.Image}},{{json .State}},"
    "{{json .HostConfig.RestartPolicy.Name}},{{json .Config.Labels}},{{json .Mounts}}]"
)


class PointerRecoveryError(RuntimeError):
    """The runtime and release pointer need an operator check before a retry."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def docker(*args, data=None, timeout=30):
    return maintenance_snapshot._local_run(
        [*DOCKER, *args], input=data, capture_output=True, check=True, timeout=timeout
    ).stdout


def inspect(service):
    return json.loads(docker("container", "inspect", "--format", CONTAINER, f"{PROJECT}-{service}-1"))


def manifest(release):
    raw = _file(release / "release-images.json", 16384, private=False)
    document = json.loads(raw, object_pairs_hook=_unique)
    return document, compose_environment(document, release.name), hashlib.sha256(raw).hexdigest()


def image_ids(references):
    result = {}
    for reference in references:
        image, repo_digests = json.loads(
            docker("image", "inspect", "--format", "[{{json .Id}},{{json .RepoDigests}}]", reference)
        )
        require(
            reference in repo_digests or reference.removeprefix("docker.io/library/") in repo_digests,
            "A verified image digest is unavailable locally",
        )
        result[reference] = image
    return result


def topology(model, release):
    comparable = deepcopy(model)
    if "x-worker" in comparable:
        require(
            comparable["x-worker"].pop("image") == model["services"]["media"]["image"],
            "Unexpected worker template image",
        )
    for service in comparable["services"].values():
        del service["image"]
    for mount in comparable["services"]["caddy"]["volumes"]:
        if mount["target"] == "/etc/caddy/Caddyfile":
            require(mount["source"] == str(release / "Caddyfile"), "Unexpected Caddy configuration source")
            mount["source"] = "Caddyfile"
    return comparable


def running(release, model, images, volume, restart_policy="unless-stopped"):
    ids = []
    for service in RUNTIME:
        container, image, reference, state, restart, labels, mounts = inspect(service)
        expected = model["services"][service]["image"]
        require(reference == expected and image == images[expected], f"Image mismatch for {service}")
        require(
            labels.get(COMMIT_LABEL) == release.name and labels.get(MODEL_LABEL) == compose_sha256(model),
            f"Release labels differ for {service}",
        )
        require(
            state["Running"] and state["Health"]["Status"] == "healthy" and restart == restart_policy,
            f"Unhealthy or unfenced restart policy for {service}",
        )
        if service == "bot":
            data = [mount for mount in mounts if mount["Destination"] == "/app/data"]
            require(
                len(data) == 1 and (data[0]["Type"], data[0].get("Name"), data[0]["RW"]) == ("volume", volume, True),
                "Core is not using the active protected data volume",
            )
        ids.append(container)
    return ids


def start(release, model, restart_policy):
    labeled = deepcopy(model)
    for service in RUNTIME:
        labeled["services"][service].setdefault("labels", {}).update(
            {COMMIT_LABEL: release.name, MODEL_LABEL: compose_sha256(model)}
        )
        labeled["services"][service]["restart"] = restart_policy
    payload = json.dumps(labeled).encode()
    for services in (WORKERS, ("bot",)):
        docker(
            "compose",
            "--project-directory",
            str(release),
            "--env-file",
            os.devnull,
            "-p",
            PROJECT,
            "-f",
            "-",
            "--profile",
            "isolated",
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--wait",
            "--wait-timeout",
            "150",
            *services,
            data=payload,
            timeout=180,
        )


def public_check(origin, release):
    check_public_app(origin)
    for name in ("app.js", "playback.js"):
        url = f"{origin}/assets/{name}"
        expected = (release / "archive/web" / name).read_bytes()
        with urlopen(url, timeout=15) as response:
            require(
                response.url == url and response.read(len(expected) + 1) == expected,
                f"Public asset differs from the release: {name}",
            )


def wait_for_public_app(origin, release):
    deadline = time.monotonic() + 75
    while True:
        try:
            public_check(origin, release)
            return
        except (URLError, TimeoutError, ValueError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)


def restore_current(current, previous_link, previous_target, candidate_target):
    """Restore the known pointer before replacing the verified candidate runtime."""
    try:
        actual = os.readlink(current)
        if actual == previous_target:
            return None
        if actual != candidate_target:
            raise PointerRecoveryError("Unexpected current link; left the candidate runtime in place")
        try:
            os.replace(previous_link, current)
        except OSError:
            # Reconcile the observed state even if the rename reported failure.
            if os.readlink(current) != previous_target:
                raise
        if os.readlink(current) != previous_target:
            raise PointerRecoveryError("Current link was not restored; left the candidate runtime in place")
    except OSError as error:
        raise PointerRecoveryError(
            "Could not restore or verify current; left the candidate runtime in place"
        ) from error
    try:
        _sync(current.parent)
    except OSError as error:
        # The pointer is visibly back on the previous release. Run the matching
        # images, but do not claim a durable rollback when we cannot sync it.
        return error
    return None


def refresh(before, after, packet_hash, *, apply):
    releases = BASE / "releases"
    previous, candidate = releases / before, releases / after
    current = BASE / "current"
    with locked_cutover(BASE) as fence:
        require(current.resolve(strict=True) == previous, "Active release changed")
        record = fence._read()
        require(record is not None and record[0] == WRITES_ALLOWED, "Protected cutover is not complete")
        volume = record[1].candidate_volume
        for release in (previous, candidate):
            _directory(release, private=False)
        old_packet, old_digests, _ = manifest(previous)
        new_packet, new_digests, actual_hash = manifest(candidate)
        require(actual_hash == packet_hash, "Staged manifest does not match the verified packet")
        protected = BASE / "shared/protected"
        policy = json.loads(_file(protected / "runtime-policy.json", 8192), object_pairs_hook=_unique)
        recipients = BASE / "shared/backup-age/recipients.txt"
        public_recipients = _file(recipients, 8192, private=False)
        origin = _file(BASE / "shared/web-origin", 1024, private=False).decode("ascii").strip()
        require(origin.startswith("https://"), "Expected the established HTTPS origin")
        maintenance = json.loads(_file(protected / "maintenance-policy.json", 8192), object_pairs_hook=_unique)
        require(maintenance["candidate_volume"] == volume, "Protected volume differs from host policy")
        require(
            hashlib.sha256(public_recipients).hexdigest() == maintenance["recipient_sha256"],
            "Public age recipients differ from host policy",
        )
        auth, _ = _authorization(policy["authorized"], protected)
        host = HostPins(
            volume,
            policy["storage_generation"],
            policy["database_version"],
            policy["attachment_version"],
            protected / "core.env",
            protected / "keys",
            recipients,
            origin[8:],
            policy["caddy_sha256"],
        )
        old = prepare_model(previous, old_digests, host, authorized=auth)
        new = prepare_model(candidate, new_digests, host, authorized=auth)
        require(
            set(old["services"]) == set(new["services"]) == {*RUNTIME, "caddy", "backup"},
            "Refresh requires the supported public-worker layout",
        )
        require(topology(old, previous) == topology(new, candidate), "Runtime topology differs")
        caddy = inspect("caddy")
        caddy_ref = old["services"]["caddy"]["image"]
        images = image_ids({*old_packet["images"].values(), *new_packet["images"].values(), caddy_ref})
        require(caddy[1] == images[caddy_ref] and caddy[3]["Running"], "Caddy identity differs")
        configs = [m for m in caddy[6] if m["Destination"] == "/etc/caddy/Caddyfile"]
        require(len(configs) == 1 and not configs[0]["RW"], "Unexpected live Caddy configuration mount")
        require(
            Path(configs[0]["Source"]).read_bytes() == (candidate / "Caddyfile").read_bytes(),
            "Caddy configuration is changing",
        )
        ids = running(previous, old, images, volume)
        bot = ids[-1]
        holders = docker("ps", "--no-trunc", "--quiet", "--filter", f"volume={volume}").decode().splitlines()
        require(holders == [bot], "Unexpected live holder of the protected volume")
        public_check(origin, previous)
        print("protected-refresh-preflight-ok", flush=True)
        if not apply:
            return

        def quiescent():
            container, _, _, state, restart, _, _ = inspect("bot")
            return (
                container == bot
                and restart == "no"
                and state["Status"] == "exited"
                and state["ExitCode"] == 0
                and not state["OOMKilled"]
                and not state["Error"]
            )

        backup = BASE / "backups/protected" / f"refresh-{before[:7]}-to-{after[:7]}-{time.time_ns()}.tar.age"
        # Prepare both links on the same filesystem before stopping the writer.
        previous_target = os.readlink(current)
        candidate_target = str(candidate.relative_to(BASE))
        with tempfile.TemporaryDirectory(dir=BASE, ignore_cleanup_errors=True) as scratch:
            previous_link = Path(scratch) / "previous"
            candidate_link = Path(scratch) / "candidate"
            previous_link.symlink_to(previous_target)
            candidate_link.symlink_to(candidate_target)
            phase = "stop old Core"
            try:
                docker("container", "update", "--restart", "no", bot)
                docker("container", "stop", "--time", "45", bot, timeout=65)
                phase = "snapshot protected volume"
                digest = maintenance_snapshot.snapshot(
                    volume=volume,
                    verified_backup_image=new_packet["images"]["backup"],
                    recipients=public_recipients,
                    recipient_sha256=maintenance["recipient_sha256"],
                    destination=backup,
                    prove_quiescence=quiescent,
                )
                print(f"protected-snapshot-saved {backup.name} {digest}", flush=True)
                phase = "start candidate and verify public Mini App"
                start(candidate, new, "no")
                verified = running(candidate, new, images, volume, "no")
                require(inspect("caddy")[0] == caddy[0], "Caddy unexpectedly changed")
                wait_for_public_app(origin, candidate)
                require(
                    running(candidate, new, images, volume, "no") == verified, "Candidate changed during acceptance"
                )
                docker("container", "update", "--restart", "unless-stopped", *verified)
                require(running(candidate, new, images, volume) == verified, "Candidate restart policy did not persist")
                phase = "publish current"
                os.replace(candidate_link, current)
                _sync(BASE)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"protected-refresh-failed during {phase} ({type(error).__name__})", flush=True)
                pointer_sync_error = (
                    restore_current(current, previous_link, previous_target, candidate_target)
                    if phase == "publish current"
                    else None
                )
                writers = docker("ps", "--no-trunc", "--quiet", "--filter", f"volume={volume}").decode().splitlines()
                if writers:
                    require(writers == [inspect("bot")[0]], "Unexpected writer during rollback")
                    docker("container", "update", "--restart", "no", *writers)
                    docker("container", "stop", "--time", "45", *writers, timeout=65)
                start(previous, old, "unless-stopped")
                running(previous, old, images, volume)
                wait_for_public_app(origin, previous)
                if pointer_sync_error is not None:
                    raise PointerRecoveryError(
                        "Previous runtime and current link restored, but the link could not be synced"
                    ) from pointer_sync_error
                print("protected-refresh-reverted-to-prior-images", flush=True)
                raise
        print(f"protected-refresh-active {candidate.name}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous")
    parser.add_argument("candidate")
    parser.add_argument("verified_manifest_sha256")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    require(
        COMMIT.fullmatch(args.previous)
        and COMMIT.fullmatch(args.candidate)
        and args.previous != args.candidate
        and HEX.fullmatch(args.verified_manifest_sha256),
        "Invalid release pins",
    )
    try:
        refresh(args.previous, args.candidate, args.verified_manifest_sha256, apply=args.apply)
    except ValueError as error:
        parser.exit(1, f"Protected refresh refused: {error}\n")
    except PointerRecoveryError as error:
        parser.exit(1, f"Protected refresh needs manual recovery: {error}. Verify host state before retrying.\n")
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Protected refresh could not complete ({type(error).__name__}). Check host state.\n")


if __name__ == "__main__":
    sys.exit(main())
