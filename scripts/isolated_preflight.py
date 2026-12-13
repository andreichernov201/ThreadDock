"""Offline diagnosis of the latest protected stage. Never start, pull, restore or approve services."""

import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts import isolated_release as release
from scripts.isolated_release import read, require, sha, unique
from scripts.release_images import compose_environment

FILES = {
    release.MANIFEST,
    release.BUNDLE,
    release.TEMPLATE.name,
    release.OVERLAY.name,
    "go.json",
    "go.sig",
    "image-digests.env",
    "storage-pins.env",
}
# Effective protected candidate only. This is not a shared-media or production budget.
# uid, memory MiB (no extra swap), PID cap, CPU shares
BUDGET = {
    "bot": (10001, 384, 128, 2048),
    "media": (10002, 832, 128, 512),
    "preview": (10002, 192, 48, 256),
    "egress": (10003, 64, 32, 768),
    "backup": (10001, 128, 32, 256),
}
IPC = {
    "bot": {"/run/media": ("public-ipc", True), "/run/preview": ("offline-ipc", True)},
    "media": {"/run/media": ("public-ipc", False), "/run/egress": ("gateway", True)},
    "preview": {"/run/preview": ("offline-ipc", False)},
    "egress": {"/run/egress": ("gateway", False)},
    "backup": {},
}


def topology(model: dict, project: str) -> None:
    require(model["name"] == project and model["networks"].keys() == {"core-outbound", "outbound"})
    for key, network in model["networks"].items():
        require(network["name"] == f"{project}_{key}" and not network.get("external"))
    for name in ("public-ipc", "offline-ipc", "gateway", "protected-scratch"):
        require(model["volumes"][name]["name"] == f"{project}_{name}")
    for name, service in model["services"].items():
        uid, mib, pids, shares = BUDGET[name]
        require(service["user"] == f"{uid}:10001" and service["platform"] == "linux/amd64")
        require(service["init"] is True and service["restart"] == "no")
        require(service["security_opt"] in (["no-new-privileges:true"], ["no-new-privileges=true"]))
        require(service["profiles"] == (["backup"] if name == "backup" else ["isolated"]))
        require(str(service["mem_limit"]) == str(service["memswap_limit"]) == str(mib * 1024**2))
        require(service["pids_limit"] == pids and service["cpu_shares"] == shares)
        require(not any(service.get(k) for k in ("pid", "ipc", "uts", "links", "external_links", "deploy", "env_file")))
        if name in {"bot", "egress"}:
            require(not service.get("network_mode"))
            require(service["networks"].keys() == {"core-outbound" if name == "bot" else "outbound"})
        else:
            require(not service.get("networks") and service["network_mode"] == "none")
        if name != "bot":
            require(not service.get("ports"))
        found = {}
        for mount in service.get("volumes", []):
            target = mount["target"]
            if name == "bot" and target in {release.KEY_DIRECTORY, "/app/.env", "/app/data", release.SCRATCH}:
                if target == "/app/data":
                    require(not mount.get("read_only"))
                continue  # other invariants already checked by check_protected_model
            require(target not in found)
            found[target] = (mount["source"], mount.get("read_only", False))
        require(found == IPC[name])
    core = model["services"]["bot"]
    (port,) = core["ports"]
    require(port["host_ip"] == "127.0.0.1" and str(port["published"]) == "18080")
    require(port["target"] == 8080 and port["protocol"] == "tcp")
    env = core["environment"]
    require(env["MEDIA_MODE"] == "isolated" and env["MEDIA_SHARED_SLOTS"] == "2")
    require(
        env["MEDIA_SOCKET"] == "/run/media/public.sock" and env["MEDIA_PREVIEW_SOCKET"] == "/run/preview/offline.sock"
    )
    for key in (
        "MEDIA_EXTRA_SOCKETS",
        "MEDIA_AUTH_SOCKET",
        "MEDIA_AUTH_PROFILE",
        "COOKIES_FILE",
        "COOKIES_ALLOWED_USER_IDS",
    ):
        require(env[key] == "")


def diagnose(args: argparse.Namespace, work: Path) -> None:
    """Hold the same advisory lock as --stage; do not write into the journal."""
    import fcntl

    state = args.journal
    require(state.is_absolute() and state.resolve(strict=True) == state)
    directory = os.open(state, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
        fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB)
        history = sorted(state.iterdir())
        require(bool(history))
        previous = "initial"
        for index, item in enumerate(history, start=1):
            info = item.lstat()
            require(item.name == f"{index:016d}" and stat.S_ISDIR(info.st_mode))
            require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
            raw = read(item / "go.json")
            record = json.loads(raw, object_pairs_hook=unique)
            require(record["stand"] == args.stand and record["schema"] == release.PROTECTED)
            require(record["predecessor"] == previous)
            previous = sha(raw)
        require(previous == args.go_sha256)
        last = history[-1]
        require({entry.name for entry in last.iterdir()} == FILES)
        for name in FILES:
            (work / name).write_bytes(read(last / name))
        (work / "operator.der").write_bytes(read(args.operator_der, 44))
        require(sha(read(work / "go.json")) == args.go_sha256)
        require(sha(read(work / release.BUNDLE)) == args.bundle_sha256)
        for source in (release.TEMPLATE, release.OVERLAY):
            require(read(work / source.name) == read(source))
        go = release.approval(work, args)
        require(go["action"] == "stage")
        manifest = json.loads(read(work / release.MANIFEST), object_pairs_hook=unique)
        require(manifest.keys() == {"schema", "commit", "profile", "images"} and type(manifest["schema"]) is int)
        pins = compose_environment(manifest, args.commit)
        require(read(work / "image-digests.env") == release.env_bytes(pins))
        require(read(work / "storage-pins.env") == release.env_bytes(release.storage_pins(go)))
        project = "threaddock-" + args.stand
        model = release.check_model(work, pins, manifest["images"], go, project=project)
        topology(model, project)
        release.fresh(go)
    finally:
        os.close(directory)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("journal", type=Path)
    parser.add_argument("--operator-der", required=True, type=Path, help="Trusted Ed25519 public key only")
    for name in (
        "key-sha256",
        "go-sha256",
        "bundle-sha256",
        "commit",
        "prior",
        "stand",
        "volume",
        "database-version",
        "attachment-version",
        "storage-generation",
    ):
        parser.add_argument("--" + name, required=True)
    parser.set_defaults(protected=True)
    args = parser.parse_args()
    try:
        require(sys.platform == "linux")
        with tempfile.TemporaryDirectory() as temp:
            diagnose(args, Path(temp))
        print("Checked staged protected metadata and effective Compose offline. No runtime or deployment approval.")
    except (OSError, ValueError, AttributeError, KeyError, TypeError, subprocess.SubprocessError, RuntimeError):
        print("Protected stage diagnosis failed. No services started.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
