"""First protected production startup, under the irreversible cutover admission."""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path

from scripts.isolated_production_auth import check_cookie_file
from scripts.protected_cutover_fence import CutoverPins
from scripts.protected_first_start import OffsiteProof, authorize_first_start
from scripts.protected_writer_readiness import DOCKER_SOCKET, FULL_ID, _template

PROJECT = "threaddock-protected"
COMMIT_LABEL = "org.threaddock.cutover.commit"
MODEL_LABEL = "org.threaddock.cutover.compose-sha256"
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
ROLES = {"bot": "core", "preview": "minimal_worker", "media": "minimal_worker", "egress": "gateway", "backup": "backup"}
CERTIFICATES = ("threaddock_caddy-config", "threaddock_caddy-data")
CONTAINER_FORMAT = (
    _template(
        (
            ".Id",
            ".Image",
            ".Config.Image",
            f'.Config.Labels "{PROJECT_LABEL}"',
            f'.Config.Labels "{SERVICE_LABEL}"',
            f'.Config.Labels "{COMMIT_LABEL}"',
            f'.Config.Labels "{MODEL_LABEL}"',
            ".State.Status",
            ".HostConfig.RestartPolicy",
        )
    )[:-1]
    + ",{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}}]"
)


class ActivationRefused(RuntimeError):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ActivationRefused(message)


def compose_sha256(model: dict) -> str:
    """Hash the already checked, normalized config; not a substitute for checking it."""
    return hashlib.sha256(
        json.dumps(model, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _run(args: list[str], *, cwd: Path, timeout: int, data: bytes | None = None, read: bool = True) -> bytes:
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            env={"PATH": os.environ["PATH"], "LC_ALL": "C", "COMPOSE_DISABLE_ENV_FILE": "1"},
            input=data,
            check=True,
            timeout=timeout,
            stdout=subprocess.PIPE if read else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise ActivationRefused("Protected activation command failed") from None


def _ids(output: bytes) -> list[str]:
    try:
        found = output.decode("ascii").splitlines()
    except UnicodeError:
        raise ActivationRefused("Unexpected Docker inventory") from None
    _require(
        len(found) == len(set(found)) and all(FULL_ID.fullmatch(item) for item in found), "Unexpected Docker inventory"
    )
    return found


def _image_ref(reference: str) -> str:
    # Docker's official-image RepoDigests sometimes omit the default namespace.
    for prefix in ("caddy@", "library/caddy@", "index.docker.io/library/caddy@"):
        if reference.startswith(prefix):
            return "docker.io/library/caddy@" + reference.split("@", 1)[1]
    return reference


def _private(path: Path, *, directory: bool, owner: int, mode: int) -> None:
    try:
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        info = path.lstat()
        good = (
            path.resolve(strict=True) == path
            and expected(info.st_mode)
            and info.st_uid == owner
            and stat.S_IMODE(info.st_mode) == mode
            and (directory or info.st_nlink == 1 and info.st_size > 0)
        )
    except OSError:
        good = False
    _require(good, "Protected runtime mount metadata changed")


def _paths(model: dict, release_dir: Path) -> None:
    core = {mount["target"]: mount for mount in model["services"]["bot"]["volumes"]}
    _private(Path(core["/app/.env"]["source"]), directory=False, owner=10001, mode=0o400)
    _private(Path(core["/run/threaddock-keys"]["source"]), directory=True, owner=10001, mode=0o700)
    mounts = {mount["target"]: mount for mount in model["services"]["caddy"]["volumes"]}
    caddyfile = release_dir / "Caddyfile"
    _require(mounts["/etc/caddy/Caddyfile"]["source"] == str(caddyfile), "Wrong protected HTTPS configuration path")
    _require(
        caddyfile.is_file() and caddyfile.resolve(strict=True) == caddyfile, "Protected HTTPS configuration missing"
    )
    if "media-auth" in model["services"]:
        worker = {mount["target"]: mount for mount in model["services"]["media-auth"]["volumes"]}
        try:
            check_cookie_file(Path(worker["/run/secrets/cookies.txt"]["source"]))
        except ValueError:
            raise ActivationRefused("Authorized worker mount metadata changed") from None


def activate_protected(
    model: dict,
    base: Path,
    release_dir: Path,
    pins: CutoverPins,
    offsite: OffsiteProof,
    *,
    verified_model_sha256: str,
    verified_images: Mapping[str, str],
    caddy_image: str,
    archive_domain: str,
    old_container_id: str,
    old_image_id: str,
    verify_migration: Callable[[CutoverPins], bool],
    switch_ingress: Callable[[CutoverPins], None] | None = None,
    publish_current: Callable[[CutoverPins], None] | None = None,
) -> str:
    """Start only from independently pinned input, and keep the fence on any error.

    The caller obtains the model hash from the trusted clean-env config check,
    the application images from manifest verification, and the Caddy digest and
    existing hostname from separate trusted production evidence.
    """
    _require(
        release_dir.resolve(strict=True) == release_dir == base / "releases" / pins.commit,
        "Release directory does not match the admitted commit",
    )
    _require(compose_sha256(model) == verified_model_sha256, "Protected Compose verification does not match")
    _require(model["name"] == PROJECT, "Unexpected protected Docker project")
    _require(model["volumes"]["candidate-data"]["name"] == pins.candidate_volume, "Wrong protected data volume")
    _require(
        all(volume["name"] != pins.source_volume for volume in model["volumes"].values()),
        "Legacy data is not a protected runtime mount",
    )
    _require(verified_images.keys() == set(ROLES.values()), "Missing verified release image roles")
    _require(
        bool(re.fullmatch(r"docker\.io/library/caddy@sha256:[a-f0-9]{64}", caddy_image)),
        "Missing separate Caddy digest pin",
    )
    references = {service: verified_images[role] for service, role in ROLES.items()} | {"caddy": caddy_image}
    if "media-auth" in model["services"]:
        references["media-auth"] = verified_images["minimal_worker"]
    _require(model["services"].keys() == references.keys(), "Unexpected protected runtime services")
    _require(
        model["services"]["caddy"]["environment"] == {"ARCHIVE_DOMAIN": archive_domain}
        and bool(re.fullmatch(r"[a-z0-9.-]{1,253}", archive_domain)),
        "Unexpected public HTTPS origin",
    )
    for name, reference in references.items():
        service = model["services"][name]
        _require(
            "build" not in service
            and service["restart"] == "no"
            and service["pull_policy"] == "never"
            and service["image"] == reference
            and re.search(r"@sha256:[a-f0-9]{64}$", reference) is not None,
            "Protected first-start image or restart policy changed",
        )

    def docker(*args: str, **kwargs) -> bytes:
        return _run(["docker", "--host", "unix://" + DOCKER_SOCKET, *args], cwd=release_dir, **kwargs)

    def members(*filters: str) -> list[str]:
        return _ids(docker("container", "ls", "--all", "--quiet", "--no-trunc", *filters, timeout=15))

    def inspect(container: str, template: str) -> list:
        return json.loads(docker("container", "inspect", "--format", template, container, timeout=15))

    def project_members() -> list[str]:
        return members("--filter", f"label={PROJECT_LABEL}={PROJECT}")

    image_ids = {}

    def prepare(expected: CutoverPins) -> bool:
        if expected != pins or verify_migration(expected) is not True:
            return False
        _require(compose_sha256(model) == verified_model_sha256, "Protected model changed at the cutover")
        _paths(model, release_dir)
        _require(not project_members(), "Protected Docker project already exists")
        for reference in set(references.values()):
            image, digests = json.loads(
                docker("image", "inspect", "--format", _template((".Id", ".RepoDigests")), reference, timeout=15)
            )
            _require(
                image.startswith("sha256:")
                and bool(FULL_ID.fullmatch(image[7:]))
                and reference in tuple(map(_image_ref, digests or [])),
                "Pinned release image not present locally",
            )
            image_ids[reference] = image
        return True

    def verify_ingress(expected: CutoverPins) -> None:
        if switch_ingress is not None:
            switch_ingress(expected)
        for volume in CERTIFICATES:
            for holder in members("--filter", f"volume={volume}"):
                status, restart = inspect(holder, _template((".State.Status", ".HostConfig.RestartPolicy")))
                _require(
                    status == "exited" and restart == {"Name": "no", "MaximumRetryCount": 0},
                    "Existing HTTPS service is not stopped and fenced",
                )

    runtime = set(references) - {"backup"}
    first = deepcopy(model)
    for service in first["services"].values():
        service.setdefault("labels", {}).update({COMMIT_LABEL: pins.commit, MODEL_LABEL: verified_model_sha256})
    payload = json.dumps(first, separators=(",", ":")).encode()

    def identity(container_id: str) -> tuple[str, str, str | None, dict]:
        uid, image, reference, project, service, commit, checksum, state, restart, health = inspect(
            container_id, CONTAINER_FORMAT
        )
        _require(
            uid == container_id
            and project == PROJECT
            and service in runtime
            and commit == pins.commit
            and checksum == verified_model_sha256
            and _image_ref(reference) == references[service]
            and image == image_ids[references[service]],
            "Protected container identity mismatch",
        )
        return service, state, health, restart

    def observe(policy: str) -> dict[str, str]:
        observed = {}
        for container_id in project_members():
            service, state, health, restart = identity(container_id)
            _require(
                service not in observed
                and state == "running"
                and (service == "caddy" or health == "healthy")
                and restart == {"Name": policy, "MaximumRetryCount": 0},
                "Protected container health or restart policy not confirmed",
            )
            observed[service] = container_id
        _require(observed.keys() == runtime, "Protected container inventory incomplete")
        return observed

    def stop_candidate() -> bool:
        try:
            inventory = project_members()
        except (ActivationRefused, KeyError, TypeError, ValueError):
            return False
        confirmed = True
        to_stop = []
        to_fence = []
        for container_id in inventory:
            try:
                _, state, _, restart = identity(container_id)
                if restart != {"Name": "no", "MaximumRetryCount": 0}:
                    to_fence.append(container_id)
                if state not in {"created", "exited"}:
                    to_stop.append(container_id)
            except (ActivationRefused, KeyError, TypeError, ValueError):
                confirmed = False
        if to_fence:
            try:
                docker("container", "update", "--restart", "no", *to_fence, timeout=30, read=False)
            except ActivationRefused:
                confirmed = False
        if to_stop:
            try:
                docker("container", "stop", "--time", "45", *to_stop, timeout=65, read=False)
            except ActivationRefused:
                confirmed = False
        try:
            after = project_members()
            return (
                bool(inventory)
                and confirmed
                and set(after) == set(inventory)
                and all(
                    state in {"created", "exited"} and restart == {"Name": "no", "MaximumRetryCount": 0}
                    for _, state, _, restart in map(identity, after)
                )
            )
        except (ActivationRefused, KeyError, TypeError, ValueError):
            return False

    with authorize_first_start(
        base,
        pins,
        offsite,
        old_container_id=old_container_id,
        old_image_id=old_image_id,
        verify_migration=prepare,
        before_admission=verify_ingress,
    ) as receipt_sha256:
        started = False
        try:
            docker(
                "compose",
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
                "--no-build",
                "--pull",
                "never",
                "--wait",
                "--wait-timeout",
                "180",
                *sorted(runtime),
                timeout=200,
                data=payload,
                read=False,
            )
            started = True
            running = observe("no")
            _run(
                [
                    sys.executable,
                    "-c",
                    "import sys; from scripts.check_web import check_public_app; check_public_app(sys.argv[1])",
                    "https://" + archive_domain,
                ],
                cwd=release_dir,
                timeout=65,
                read=False,
            )
            _require(observe("no") == running, "Protected container identity changed after HTTPS check")
            ordered = [running[name] for name in sorted(runtime - {"bot"})] + [running["bot"]]
            docker("container", "update", "--restart", "unless-stopped", *ordered, timeout=30, read=False)
            _require(observe("unless-stopped") == running, "Protected restart verification failed")
        except (ActivationRefused, KeyError, TypeError, ValueError):
            stopped = stop_candidate()
            step = "startup completed, but acceptance failed" if started else "startup did not complete"
            result = "candidate stopped" if stopped else "candidate shutdown not confirmed"
            raise ActivationRefused(f"Protected {step}; {result}. Legacy remains fenced.") from None
        if publish_current is not None:
            try:
                publish_current(pins)
            except (OSError, RuntimeError, ValueError):
                raise ActivationRefused(
                    "Protected writer is healthy; current release metadata could not be confirmed. Legacy remains fenced."
                ) from None
        return receipt_sha256
