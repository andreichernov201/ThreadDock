"""Verify a separately approved isolated image set. Stage files only, never start services."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from scripts.release_images import compose_environment, verify_isolated

COMPOSE_DIRECTORY = Path("ops/compose/release")
TEMPLATE = Path(__file__).resolve().parents[1] / COMPOSE_DIRECTORY / "compose.isolated-candidate.yaml"
OVERLAY = TEMPLATE.with_name("compose.isolated-protected.yaml")
BASE = "threaddock.isolated-go.v1"
PROTECTED = "threaddock.isolated-go.v2"
KEY_DIRECTORY = "/run/threaddock-keys"
SCRATCH = "/run/threaddock-media"
SCRATCH_VOLUME_OPTIONS = {
    "type": "tmpfs",
    "device": "tmpfs",
    "o": "size=192m,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec,noswap",
}
ROLES = {"bot": "core", "media": "minimal_worker", "preview": "minimal_worker", "egress": "gateway", "backup": "backup"}
GATES = {"ci", "review", "image_scan", "isolation", "offsite", "restore", "rollback"}
GO_FIELDS = {
    "schema",
    "scope",
    "decision",
    "stand",
    "commit",
    "action",
    "predecessor",
    "issued_at",
    "expires_at",
    "manifest_sha256",
    "compose_sha256",
    "evidence",
    "snapshot_sha256",
    "restored_sha256",
    "snapshot_generation",
    "snapshot_time",
    "restore_seconds",
}
PROTECTED_FIELDS = {
    "overlay_sha256",
    "protected_volume",
    "database_key_version",
    "attachment_key_version",
    "storage_generation",
}
HASH = re.compile("[0-9a-f]{64}")
MANIFEST = "release-images.json"
BUNDLE = "release-images.sigstore.json"


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("Isolated release rejected")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(path: Path, limit: int = 1024**2) -> bytes:
    require(stat.S_ISREG(path.lstat().st_mode))
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(0 < len(data) <= limit)
    return data


def unique(items: list) -> dict:
    obj = dict(items)
    require(len(items) == len(obj))
    return obj


def check_profile(work: Path, args: argparse.Namespace, go: dict) -> None:
    """Choose the profile and all pins out of band, not from the untrusted packet."""
    if not args.protected:
        require(go.keys() == GO_FIELDS and go["schema"] == BASE)
        require(
            all(
                v is None
                for v in (args.volume, args.database_version, args.attachment_version, args.storage_generation)
            )
        )
        return
    require(go.keys() == GO_FIELDS | PROTECTED_FIELDS and go["schema"] == PROTECTED)
    require(go["overlay_sha256"] == sha(read(work / OVERLAY.name)))
    require(go["protected_volume"] == args.volume)
    require(re.fullmatch(rf"threaddock-{re.escape(args.stand)}-protected(?:_[a-z0-9]{{1,16}})?", args.volume))
    for field, expected, bits in (
        ("database_key_version", args.database_version, 32),
        ("attachment_key_version", args.attachment_version, 32),
        ("storage_generation", args.storage_generation, 63),
    ):
        value = go[field]
        require(type(value) is int and 0 < value < 2**bits and str(value) == expected)
    require(go["snapshot_generation"] < 2**63)


def approval(work: Path, args: argparse.Namespace) -> dict:
    """Authenticate the exact decision bytes against a separately provisioned Ed25519 pin."""
    key = read(work / "operator.der", 44)
    require(len(key) == 44 and key.startswith(bytes.fromhex("302a300506032b6570032100")))
    require(sha(key) == args.key_sha256)
    require(len(read(work / "go.sig", 64)) == 64)
    subprocess.run(
        [
            "openssl",
            "pkeyutl",
            "-verify",
            "-rawin",
            "-pubin",
            "-keyform",
            "DER",
            "-inkey",
            "operator.der",
            "-in",
            "go.json",
            "-sigfile",
            "go.sig",
        ],
        cwd=work,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
    )
    go = json.loads(read(work / "go.json"), object_pairs_hook=unique)
    require(go["scope"] == "isolated-stand" and go["decision"] == "GO" and go["action"] in ("stage", "rollback"))
    require(re.fullmatch(r"stand-[a-z0-9][a-z0-9-]{0,39}", args.stand) and go["stand"] == args.stand)
    require(go["commit"] == args.commit and re.fullmatch("[0-9a-f]{40}", args.commit))
    require(go["predecessor"] == args.prior and (args.prior == "initial" or HASH.fullmatch(args.prior)))
    require(go["action"] != "rollback" or args.prior != "initial")
    require(go["manifest_sha256"] == sha(read(work / MANIFEST)))
    require(go["compose_sha256"] == sha(read(work / TEMPLATE.name)))
    require(go["evidence"].keys() == GATES)
    for check in go["evidence"].values():
        require(check.keys() == {"result", "sha256"} and check["result"] == "PASS" and HASH.fullmatch(check["sha256"]))
    require(HASH.fullmatch(go["snapshot_sha256"]) and go["snapshot_sha256"] == go["restored_sha256"])
    for field in ("snapshot_generation", "issued_at", "expires_at", "snapshot_time", "restore_seconds"):
        require(type(go[field]) is int and go[field] > 0)
    check_profile(work, args, go)
    require(go["restore_seconds"] <= 4 * 3600 and go["snapshot_time"] + go["restore_seconds"] <= go["issued_at"])
    require(go["expires_at"] - go["issued_at"] <= 3600)
    fresh(go)
    return go


def fresh(go: dict) -> None:
    now = int(time.time())
    require(go["issued_at"] <= now < go["expires_at"] and now - go["snapshot_time"] <= 86400)


def storage_pins(go: dict) -> dict[str, str]:
    return {
        "ISOLATED_PROTECTED_VOLUME": go["protected_volume"],
        "DATABASE_KEY_VERSION": str(go["database_key_version"]),
        "ATTACHMENT_KEY_VERSION": str(go["attachment_key_version"]),
        "STORAGE_EXPECTED_GENERATION": str(go["storage_generation"]),
    }


def check_protected_model(model: dict, env: dict[str, str]) -> None:
    """Inspect merged Compose output; a signed overlay alone cannot prove effective isolation."""
    services = model["services"]
    core = services["bot"]
    volumes = model["volumes"]
    require(volumes["candidate-data"]["external"] is True)
    require(volumes["candidate-data"]["name"] == env["ISOLATED_PROTECTED_VOLUME"])
    ipc = {"public-ipc", "offline-ipc", "gateway"}
    require(volumes.keys() == ipc | {"candidate-data", "protected-scratch"})
    scratch = volumes["protected-scratch"]
    require(scratch["driver"] == "local" and not scratch.get("external"))
    require(scratch["name"] and all(scratch["name"] != volumes[name]["name"] for name in ipc | {"candidate-data"}))
    require(scratch["driver_opts"] == SCRATCH_VOLUME_OPTIONS)
    for name in ipc:
        volume = volumes[name]
        require(volume["driver"] == "local" and volume["driver_opts"]["type"] == "tmpfs" and not volume.get("external"))
        require(volume["name"] != env["ISOLATED_PROTECTED_VOLUME"])
    require(core["user"] == "10001:10001")
    require(core["environment"]["DATA_DIR"] == "/app/data" and core["environment"]["STORAGE_MODE"] == "sqlcipher")
    require(core["environment"]["STORAGE_KEY_DIRECTORY"] == KEY_DIRECTORY)
    require(core["environment"]["STORAGE_MEDIA_SCRATCH"] == SCRATCH)
    require(not any(entry.partition(":")[0] == SCRATCH for entry in core.get("tmpfs", [])))
    versions = {"DATABASE_KEY_VERSION", "ATTACHMENT_KEY_VERSION", "STORAGE_EXPECTED_GENERATION"}
    require(all(core["environment"][key] == env[key] for key in versions))
    mounts = {v["target"]: v for v in core["volumes"]}
    require(len(mounts) == len(core["volumes"]))
    for target, source in ((KEY_DIRECTORY, "ISOLATED_KEY_DIRECTORY"), ("/app/.env", "ISOLATED_CORE_ENV_FILE")):
        mount = mounts[target]
        require(mount["type"] == "bind" and mount["source"] == env[source] and mount["read_only"] is True)
        require(mount["bind"].get("create_host_path", False) is False)
    scratch_mount = mounts[SCRATCH]
    require(scratch_mount["type"] == "volume" and scratch_mount["source"] == "protected-scratch")
    require(scratch_mount["volume"]["nocopy"] is True and not scratch_mount.get("read_only"))
    data = mounts["/app/data"]
    require(data["type"] == "volume" and data["source"] == "candidate-data" and data["volume"]["nocopy"] is True)
    for name, service in services.items():
        require(not any(service.get(key) for key in ("volumes_from", "secrets", "configs", "devices", "cap_add")))
        if name != "bot":
            require(
                not (versions | {"STORAGE_KEY_DIRECTORY", "STORAGE_MODE"}).intersection(service.get("environment", {}))
            )
        for mount in service.get("volumes", []):
            if name == "bot" and mount["target"] in {KEY_DIRECTORY, "/app/.env", "/app/data", SCRATCH}:
                continue
            require(mount["type"] == "volume" and mount["source"] in ipc)
    backup = services["backup"]
    require(not backup.get("volumes") and backup["command"] == [])
    require(
        backup["entrypoint"]
        == [
            "python",
            "-B",
            "-c",
            "raise SystemExit('Protected storage requires the separately verified offline backup path')",
        ]
    )


def check_model(
    work: Path, pins: dict[str, str], images: dict[str, str], go: dict, *, project: str | None = None
) -> dict:
    # Config only: no Docker socket, shell overrides, checkout .env or real credential paths.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(work),
        "DOCKER_HOST": "unix://" + str(work / "absent.sock"),
        "COMPOSE_DISABLE_ENV_FILE": "1",
        "ISOLATED_CORE_ENV_FILE": str(work / "core-placeholder"),
        "BACKUP_RECIPIENTS_PATH": str(work / "recipients-placeholder"),
        **pins,
    }
    files = ["-f", TEMPLATE.name]
    if go["schema"] == PROTECTED:
        files.extend(["-f", OVERLAY.name])
        env.update(storage_pins(go), ISOLATED_KEY_DIRECTORY=str(work / "keys-placeholder"))
    output = subprocess.check_output(
        [
            "docker",
            "compose",
            "--env-file",
            os.devnull,
            *(["-p", project] if project else []),
            *files,
            "--profile",
            "isolated",
            "--profile",
            "backup",
            "config",
            "--format",
            "json",
        ],
        cwd=work,
        env=env,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    model = json.loads(output, object_pairs_hook=unique)
    services = model["services"]
    require(services.keys() == ROLES.keys())
    for name, role in ROLES.items():
        service = services[name]
        require(service["image"] == images[role] and "build" not in service and service["pull_policy"] == "never")
        require(service["read_only"] is True and service["cap_drop"] == ["ALL"] and not service.get("privileged"))
        if name in {"backup", "preview", "media"}:
            require(service["network_mode"] == "none")
    if go["schema"] == PROTECTED:
        check_protected_model(model, env)
    else:
        require(all(v["read_only"] for v in services["backup"]["volumes"]))
    return model


def env_bytes(pins: dict[str, str]) -> bytes:
    return "".join(f"{key}={value}\n" for key, value in pins.items()).encode("ascii")


def check_storage_progress(previous: dict, current: dict) -> None:
    # A new snapshot is not a storage migration. Rolling back an image must never rewind data pins.
    require(current["storage_generation"] >= previous["storage_generation"])
    for key in ("database_key_version", "attachment_key_version"):
        require(current[key] >= previous[key])
    if current["storage_generation"] == previous["storage_generation"]:
        require(storage_pins(current) == storage_pins(previous))


def publish(work: Path, state: Path, go: dict) -> None:
    """Advance a private single-writer journal, never mutate an earlier generation or application data."""
    import fcntl

    require(state.is_absolute() and state.resolve(strict=True) == state)
    directory = os.open(state, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        history = sorted(state.iterdir())
        previous = "initial"
        generation = 0
        snapshots = set()
        manifests = {}
        last = None
        for index, item in enumerate(history, start=1):
            require(item.name == f"{index:016d}" and stat.S_ISDIR(item.lstat().st_mode))
            old = read(item / "go.json")
            record = json.loads(old, object_pairs_hook=unique)
            require(record["schema"] == go["schema"])
            require(record["stand"] == go["stand"] and record["predecessor"] == previous)
            manifest = read(item / MANIFEST)
            require(record["manifest_sha256"] == sha(manifest))
            require(record["snapshot_generation"] > generation)
            generation = record["snapshot_generation"]
            snapshots.add(record["snapshot_sha256"])
            require(record["compose_sha256"] == sha(read(item / TEMPLATE.name)))
            if go["schema"] == PROTECTED:
                require(record["overlay_sha256"] == sha(read(item / OVERLAY.name)))
                pins = compose_environment(json.loads(manifest, object_pairs_hook=unique), record["commit"])
                require(read(item / "image-digests.env") == env_bytes(pins))
                require(read(item / "storage-pins.env") == env_bytes(storage_pins(record)))
                if last is not None:
                    check_storage_progress(last, record)
            manifests[record["manifest_sha256"]] = (record["compose_sha256"], record.get("overlay_sha256"))
            last = record
            previous = sha(old)
        require(previous == go["predecessor"] and go["snapshot_generation"] > generation)
        require(go["snapshot_sha256"] not in snapshots)
        require((go["manifest_sha256"] in manifests) == (go["action"] == "rollback"))
        if go["action"] == "rollback":
            require(manifests[go["manifest_sha256"]] == (go["compose_sha256"], go.get("overlay_sha256")))
        if last is not None:
            if go["schema"] == PROTECTED:
                check_storage_progress(last, go)
            require(last["manifest_sha256"] != go["manifest_sha256"] and go["snapshot_time"] >= last["snapshot_time"])
        target = state / f"{len(history) + 1:016d}"
        pending = Path(tempfile.mkdtemp(prefix=".pending-", dir=state))
        try:
            files = [MANIFEST, BUNDLE, TEMPLATE.name, "go.json", "go.sig", "image-digests.env"]
            if go["schema"] == PROTECTED:
                files.extend([OVERLAY.name, "storage-pins.env"])
            for name in files:
                with (pending / name).open("xb") as stream:
                    stream.write(read(work / name))
                    stream.flush()
                    os.fsync(stream.fileno())
            child = os.open(pending, os.O_DIRECTORY)
            try:
                os.fsync(child)
            finally:
                os.close(child)
            fresh(go)
            os.rename(pending, target)
            os.fsync(directory)
        finally:
            if pending.exists():
                shutil.rmtree(pending)
    finally:
        os.close(directory)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("packet", type=Path, help="Signed manifest, bundle, go.json, go.sig and operator.der")
    parser.add_argument("--commit", required=True, help="Independently accepted full SHA")
    parser.add_argument("--stand", required=True, help="Dedicated test stand identifier")
    parser.add_argument("--key-sha256", required=True, help="Independently provisioned Ed25519 public key pin")
    parser.add_argument("--prior", required=True, help="Trusted last go.json SHA-256, or initial")
    parser.add_argument("--protected", action="store_true", help="Require a protected stand decision and overlay")
    parser.add_argument("--volume", help="Dedicated migrated stand volume, required with --protected")
    parser.add_argument("--database-version", help="Accepted database key version")
    parser.add_argument("--attachment-version", help="Accepted attachment key version")
    parser.add_argument("--storage-generation", help="Trusted storage generation, independent of snapshot generation")
    parser.add_argument("--stage", type=Path, help="Explicitly prepare verified files in a private stand journal")
    args = parser.parse_args()
    try:
        require(sys.platform == "linux")
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            for name in (MANIFEST, BUNDLE, "go.json", "go.sig", "operator.der"):
                (work / name).write_bytes(read(args.packet / name))
            (work / TEMPLATE.name).write_bytes(read(TEMPLATE))
            if args.protected:
                (work / OVERLAY.name).write_bytes(read(OVERLAY))
            go = approval(work, args)
            model = json.loads(read(work / MANIFEST), object_pairs_hook=unique)
            require(model.keys() == {"schema", "commit", "profile", "images"} and type(model["schema"]) is int)
            pins = verify_isolated(work / MANIFEST, work / BUNDLE, args.commit)
            check_model(work, pins, model["images"], go)
            fresh(go)
            if args.stage:
                (work / "image-digests.env").write_bytes(env_bytes(pins))
                if args.protected:
                    (work / "storage-pins.env").write_bytes(env_bytes(storage_pins(go)))
                publish(work, args.stage, go)
            print(
                "STAGED" if args.stage else "VERIFIED",
                "protected" if args.protected else "base",
                "stand only; no services started. GO SHA-256:",
                sha(read(work / "go.json")),
            )
    except (OSError, ValueError, AttributeError, KeyError, TypeError, subprocess.SubprocessError, RuntimeError):
        print("Isolated release not confirmed. Inspect the journal before any retry.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
