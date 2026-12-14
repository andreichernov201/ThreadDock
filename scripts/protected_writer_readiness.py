"""Read-only Docker observations for a protected cutover before candidate creation."""

import json
import os
import re
import subprocess
from pathlib import PurePosixPath

FULL_ID = re.compile(r"[0-9a-f]{64}")
VOLUME_NAME = re.compile(r"threaddock[-_][a-z0-9][a-z0-9_.-]{0,80}")
DOCKER_SOCKET = "/var/run/docker.sock"
CONTAINER_FIELDS = (
    ".Id",
    ".Image",
    '.Config.Labels "com.docker.compose.project"',
    '.Config.Labels "com.docker.compose.service"',
    ".State.Status",
    ".State.Running",
    ".State.Restarting",
    ".State.Pid",
    ".HostConfig.RestartPolicy",
    ".HostConfig.Privileged",
    ".HostConfig.PidMode",
    ".Mounts",
)
VOLUME_FIELDS = (".Name", ".Driver", ".Scope", ".Options", ".Mountpoint")


def _template(fields: tuple[str, ...]) -> str:
    fields = tuple(f"(index {field})" if " " in field else field for field in fields)
    return "[" + ",".join("{{json " + field + "}}" for field in fields) + "]"


def _docker(*args: str) -> str:
    try:
        # Force the local daemon and no inherited Docker context/configuration.
        result = subprocess.run(
            ["docker", "--host", "unix://" + DOCKER_SOCKET, *args],
            env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return result.stdout
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise ValueError("Docker readiness observation failed") from None


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    _require(path.is_absolute() and ".." not in path.parts and str(path) == value, "Unclear Docker mount path")
    return path


def _volume(name: str, root: PurePosixPath) -> PurePosixPath:
    found, driver, scope, options, mountpoint = json.loads(
        _docker("volume", "inspect", "--format", _template(VOLUME_FIELDS), name)
    )
    _require(
        found == name and driver == "local" and scope == "local" and options in (None, {}), "Unexpected volume driver"
    )
    path = _path(mountpoint)
    _require(path == root / "volumes" / name / "_data", "Unexpected volume mountpoint")
    return path


def _ids() -> set[str]:
    ids = _docker("container", "ls", "--all", "--quiet", "--no-trunc").splitlines()
    _require(
        len(ids) == len(set(ids)) and all(FULL_ID.fullmatch(item) for item in ids), "Unclear Docker container inventory"
    )
    return set(ids)


def _overlap(first: PurePosixPath, second: PurePosixPath) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _touches(mount: dict, name: str, path: PurePosixPath) -> bool:
    kind = mount["Type"]
    if kind == "volume" and mount.get("Name") == name:
        return True
    if kind in {"bind", "volume"}:
        return _overlap(_path(mount["Source"]), path)
    # tmpfs has no host directory. Unknown handling cannot prove independence.
    _require(kind == "tmpfs", "Unknown Docker mount type")
    return False


def verify_cutover_readiness(
    *,
    old_container_id: str,
    old_image_id: str,
    source_volume: str,
    candidate_volume: str,
    candidate_created: bool = True,
) -> None:
    """Require a stopped legacy writer and no container referencing the new volume.

    Inputs are independent deployment pins, not inferred from a selected container.
    The caller holds the maintenance lock. This does not exclude host/non-Docker
    writers or prove that a subsequently deleted container never used the volume.
    """
    _require(bool(FULL_ID.fullmatch(old_container_id)), "Invalid prior container pin")
    _require(
        old_image_id.startswith("sha256:") and bool(FULL_ID.fullmatch(old_image_id[7:])), "Invalid prior image pin"
    )
    _require(
        source_volume == "threaddock_threaddock-data"
        and source_volume != candidate_volume
        and bool(VOLUME_NAME.fullmatch(candidate_volume)),
        "Expected distinct legacy and protected volume pins",
    )
    root = _path(json.loads(_docker("info", "--format", "{{json .DockerRootDir}}")))
    source = _volume(source_volume, root)
    if candidate_created:
        candidate = _volume(candidate_volume, root)
    else:
        _require(
            candidate_volume not in _docker("volume", "ls", "--quiet").splitlines(),
            "Reserved candidate volume already exists",
        )
        candidate = root / "volumes" / candidate_volume / "_data"
    ids = _ids()
    _require(old_container_id in ids, "Prior writer missing")
    for item in sorted(ids):
        container, image, project, service, status, running, restarting, pid, restart, privileged, pid_mode, mounts = (
            json.loads(_docker("container", "inspect", "--format", _template(CONTAINER_FIELDS), item))
        )
        _require(container == item and isinstance(mounts, list), "Docker container identity changed")
        _require(type(running) is bool and type(restarting) is bool and type(pid) is int, "Unclear container state")
        idle = status in {"created", "exited"} and running is False and restarting is False and pid == 0
        _require(not (not idle and (privileged or pid_mode == "host")), "Unrestricted live container")
        _require(not any(_touches(mount, candidate_volume, candidate) for mount in mounts), "Candidate volume in use")
        writers = [mount for mount in mounts if _touches(mount, source_volume, source)]
        _require(idle or not writers, "Legacy volume in use")
        _require(item == old_container_id or not writers, "Other container holds the legacy volume")
        if item == old_container_id:
            _require(
                image == old_image_id
                and (project, service) == ("threaddock", "bot")
                and not privileged
                and pid_mode != "host"
                and status == "exited"
                and idle
                and restart == {"Name": "no", "MaximumRetryCount": 0},
                "Prior writer is not stopped and fenced",
            )
            _require(len(writers) == 1, "Wrong prior writer storage")
            mount = writers[0]
            _require(
                all(
                    other is mount
                    or (
                        other["Type"] == "bind"
                        and other["Destination"] == "/run/secrets/cookies.txt"
                        and other["RW"] is False
                    )
                    or (other["Type"] == "tmpfs" and other["Destination"] == "/tmp")
                    for other in mounts
                ),
                "Unexpected prior writer mount",
            )
            _require(
                mount["Type"] == "volume"
                and mount.get("Name") == source_volume
                and mount["Source"] == str(source)
                and mount["Destination"] == "/app/data"
                and mount["RW"] is True,
                "Wrong prior writer storage",
            )
    _require(ids == _ids(), "Docker container inventory changed during readiness check")
