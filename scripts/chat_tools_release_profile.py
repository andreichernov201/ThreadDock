"""Check an opt-in Compose overlay and its memory floor; never start services."""

import argparse
import json
import re
from copy import deepcopy
from pathlib import Path

from scripts.release_images import CHAT_TOOLS_ROLE, ISOLATED_CI_PLAN, REGISTRY

WORKER = "chat-tools-worker"
IPC = "chat-tools-ipc"
SCRATCH = "chat-tools-scratch"
SOCKET_DIR = "/run/chat-tools"
SOCKET = SOCKET_DIR + "/offline.sock"
MIB = 1024**2
HOST_RESERVE_MIB = 256
CAPPED_WORKER_MIB = 256
COMMAND = ["--socket", SOCKET, "--offline", "--chat-tools"]
VOLUME_OPTIONS = {
    IPC: "size=1m,nr_inodes=32,uid=10002,gid=10001,mode=0750,nosuid,nodev,noexec,noswap",
    SCRATCH: "size=136m,uid=10002,gid=10001,mode=0700,nosuid,nodev,noexec,noswap",
}
EXPECTED_ENV = {
    "MEDIA_THREADS": "1",
    "MEDIA_SLOTS": "1",
    "MEDIA_COMPUTE_PROCESSES": "1",
    "MAX_DOWNLOAD_MB": "64",
    "MAX_UPLOAD_MB": "49",
}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _bytes(value: int | str) -> int:
    require(
        type(value) is int or (isinstance(value, str) and value.isascii() and value.isdecimal()),
        "Expected normalized Compose memory limit in bytes",
    )
    result = int(value)
    require(result > 0, "Container memory limit must be positive")
    return result


def _mount(source: str, target: str, *, read_only: bool = False) -> dict:
    item = {"type": "volume", "source": source, "target": target, "volume": {"nocopy": True}}
    if read_only:
        item["read_only"] = True
    return item


def check_overlay(base: dict, model: dict, digest: str, *, ci: bool = False) -> None:
    """Compare with the already-validated base; allow only one offline worker and its two volumes."""
    require(bool(re.fullmatch(r"[a-f0-9]{64}", digest)), "Missing verified Chat Tools digest")
    require(base["services"]["bot"]["environment"]["MEDIA_MODE"] == "isolated", "Expected isolated base")
    slots = base["services"]["bot"]["environment"].get("MEDIA_SHARED_SLOTS", "")
    require(slots in {str(n) for n in range(1, 17)}, "Chat Tools requires bounded Core media admission")
    require(
        WORKER not in base["services"] and not VOLUME_OPTIONS.keys() & base["volumes"].keys(),
        "Chat Tools overlay is already present",
    )
    invalid = deepcopy(model)
    worker = invalid["services"].pop(WORKER)
    expected_image = REGISTRY + ISOLATED_CI_PLAN[CHAT_TOOLS_ROLE][3] + "@sha256:" + digest
    if ci:
        expected_image = "threaddock:chat-tools-worker"
    expected_worker = {
        "profiles": ["isolated"],
        "image": expected_image,
        "platform": "linux/amd64",
        "pull_policy": "never",
        "restart": "no",
        "command": COMMAND,
        "network_mode": "none",
        "user": "10002:10001",
        "init": True,
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "cpu_shares": 256,
        "pids_limit": 64,
        "logging": {"driver": "none"},
        "environment": EXPECTED_ENV,
        "volumes": [_mount(IPC, SOCKET_DIR), _mount(SCRATCH, "/tmp")],
        "healthcheck": {
            "test": ["CMD", "python", "-m", "worker", *COMMAND, "--check"],
            "interval": "20s",
            "timeout": "8s",
            "retries": 3,
        },
        "mem_limit": CAPPED_WORKER_MIB * MIB,
        "memswap_limit": CAPPED_WORKER_MIB * MIB,
    }
    # Compose v5 represents an inherited image ENTRYPOINT as null. Only this
    # exact default is equivalent to omission; empty/explicit overrides fail.
    if worker.get("entrypoint") is None:
        worker.pop("entrypoint", None)
    for key in ("mem_limit", "memswap_limit"):
        worker[key] = _bytes(worker[key])
    for mount in worker.get("volumes", []):
        if mount.get("read_only") is False:
            del mount["read_only"]
    require(worker == expected_worker, "Unexpected Chat Tools worker image, isolation or limits")
    existing_names = {volume["name"] for volume in base["volumes"].values()}
    for name, options in VOLUME_OPTIONS.items():
        volume = invalid["volumes"].pop(name)
        expected = f"{base['name']}_{name}"
        require(expected not in existing_names, "Chat Tools volume collides with the existing stack")
        require(
            volume
            == {"name": expected, "driver": "local", "driver_opts": {"type": "tmpfs", "device": "tmpfs", "o": options}},
            "Chat Tools volume is not a private bounded tmpfs",
        )
    bot = invalid["services"]["bot"]
    require(bot["environment"].pop("MEDIA_CHAT_TOOLS_SOCKET") == SOCKET, "Unexpected Chat Tools socket")
    dependency = bot["depends_on"].pop(WORKER)
    require(
        dependency
        in (
            {"condition": "service_healthy", "required": True},
            {"condition": "service_healthy", "required": True, "restart": False},
        ),
        "Chat Tools requires the offline worker health gate",
    )
    matches = [mount for mount in bot["volumes"] if mount.get("target") == SOCKET_DIR]
    require(
        matches == [_mount(IPC, SOCKET_DIR, read_only=True)], "Core must mount only the read-only Chat Tools socket"
    )
    bot["volumes"].remove(matches[0])
    require(invalid == base, "Chat Tools overlay changes the existing protected model")


def check_memory(model: dict, host_mib: int, external_mib: int) -> int:
    """Require room for independent cgroup maxima and OS reserve; offline Backup is excluded."""
    require(
        type(host_mib) is int and host_mib > 0 and type(external_mib) is int and external_mib >= 0,
        "Expected host RAM and verified external limits in MiB",
    )
    total = (external_mib + HOST_RESERVE_MIB) * MIB
    for name, service in model["services"].items():
        if name == "backup":
            require(service.get("profiles") == ["backup"], "Backup must stay offline")
            continue
        memory = _bytes(service["mem_limit"])
        require(memory == _bytes(service["memswap_limit"]), "Require no per-container swap")
        total += memory
    minimum = (total + MIB - 1) // MIB
    require(host_mib >= minimum, f"Chat Tools profile requires at least {minimum} MiB including reserve")
    return minimum


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("base", type=Path, help="Preverified normalized base Compose JSON")
    parser.add_argument("model", type=Path, help="Normalized base plus Chat Tools Compose JSON")
    parser.add_argument("--digest", required=True, help="Pin from independent release-chat-tools verification")
    parser.add_argument("--host-mib", required=True, type=int, help="Measured host MemTotal, not advertised RAM")
    parser.add_argument("--external-mib", required=True, type=int, help="Aggregate caps outside this Compose project")
    args = parser.parse_args()
    try:
        base = json.loads(args.base.read_bytes())
        model = json.loads(args.model.read_bytes())
        check_overlay(base, model, args.digest)
        minimum = check_memory(model, args.host_mib, args.external_mib)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(str(error))
    print(f"Chat Tools overlay verified, static memory floor {minimum} MiB; no services started.")


if __name__ == "__main__":
    main()
