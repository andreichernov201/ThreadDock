"""Verify distinct rehearsal image evidence and an isolated disposable model, never deploy it."""

import argparse
import hashlib
import json
import re
import stat
from copy import deepcopy
from pathlib import Path

from archive.private_vault import OPAQUE_ID
from scripts.release_images import REGISTRY, _verify_blob, _verify_image, compose_environment
from scripts.vault_candidate_inputs import AGE_SHA256, ROOT, require

ROLE = REGISTRY + "/core-vault-candidate"
SCHEMA = "threaddock.isolated-vault-core-candidate.v1"
PROJECT = "threaddock-vault-test"
VOLUME = PROJECT + "-data"
PROFILE = "/run/threaddock-vault/profile.json"
BASE_BINDS = (
    ("core.env", "/app/.env"),
    ("core-keys", "/run/threaddock-keys"),
)
MOUNTS = (
    ("archive", "/var/lib/threaddock-vault/archive", False),
    ("witness", "/var/lib/threaddock-vault/witness", False),
    ("checkpoint", "/run/threaddock-vault/checkpoint", True),
    ("profile.json", PROFILE, True),
    ("keys/author.key", "/run/threaddock-vault/keys/author.key", True),
    ("keys/routing.key", "/run/threaddock-vault/keys/routing.key", True),
    ("keys/authority.key", "/run/threaddock-vault/keys/authority.key", True),
)
MIB = 1024**2


def pin(value):
    require(isinstance(value, str) and bool(re.fullmatch(r"[a-f0-9]{64}", value)), "Expected complete SHA256")
    return value


def manifest(base, commit, image, client_sha256):
    model = json.loads(base)
    compose_environment(model, commit)
    require(bool(re.fullmatch(re.escape(ROLE) + r"@sha256:[a-f0-9]{64}", image)), "Incorrect candidate reference")
    require(bool(re.fullmatch(r"[a-f0-9]{40}", commit)), "Expected complete commit")
    return {
        "schema": SCHEMA,
        "purpose": "rehearsal-only",
        "commit": commit,
        "base_manifest_sha256": hashlib.sha256(base).hexdigest(),
        "image": image,
        "age_sha256": AGE_SHA256,
        "client_manifest_sha256": pin(client_sha256),
    }


def verify(base, base_bundle, candidate, candidate_bundle, commit):
    base_raw, candidate_raw = base.read_bytes(), candidate.read_bytes()
    _verify_blob(base_raw, base_bundle.read_bytes())
    _verify_blob(candidate_raw, candidate_bundle.read_bytes())
    model = json.loads(candidate_raw)
    require(
        model == manifest(base_raw, commit, model["image"], model["client_manifest_sha256"]),
        "Incorrect Vault companion manifest",
    )
    for image in json.loads(base_raw)["images"].values():
        _verify_image(image, commit)
    _verify_image(model["image"], commit)
    return model


def check_overlay(base, model, image_digest, profile_digest, root):
    root = Path(root)
    require(root.is_absolute() and root.name.startswith(PROJECT + "-"), "Use a dedicated disposable root")
    require(
        ".." not in root.parts
        and not root.is_relative_to("/opt/threaddock")
        and not root.is_relative_to("/var/lib/docker"),
        "Unsafe rehearsal root",
    )
    require(base["name"] == model["name"] == PROJECT, "Use only the disposable rehearsal project")
    require(
        base["volumes"]["candidate-data"] == {"name": VOLUME, "external": True},
        "Use only the disposable candidate volume",
    )
    require(set(base["services"]) == {"bot", "media", "egress", "preview", "backup"}, "Unexpected base service set")
    require(base["services"]["bot"]["environment"]["MEDIA_MODE"] == "isolated", "Expected isolated Core")
    require(base["services"]["bot"]["environment"]["STORAGE_MODE"] == "sqlcipher", "Expected protected Core")
    # A disposable volume name is insufficient: never inherit production Core
    # credentials or host key mounts even from an otherwise valid base model.
    expected_base_binds = {
        target: {
            "type": "bind",
            "source": str(root / relative),
            "target": target,
            "read_only": True,
            "bind": {"create_host_path": False},
        }
        for relative, target in BASE_BINDS
    }
    observed_base_binds = {}
    for service_name, service in base["services"].items():
        for mount in service.get("volumes", []):
            if mount.get("type") != "bind":
                continue
            target = mount.get("target")
            require(service_name == "bot" and target not in observed_base_binds, "Unexpected base host bind")
            observed_base_binds[target] = mount
    require(observed_base_binds == expected_base_binds, "Base must use the exact disposable Core env and keys")
    checked = deepcopy(model)
    bot = checked["services"]["bot"]
    require(bot["image"] == ROLE + "@sha256:" + pin(image_digest), "Unexpected Vault image")
    require(bot["environment"].pop("PRIVATE_VAULT_PROFILE") == PROFILE, "Unexpected private profile location")
    require(
        bot["environment"].pop("PRIVATE_VAULT_PROFILE_SHA256") == pin(profile_digest), "Unexpected private profile pin"
    )
    bot["image"] = base["services"]["bot"]["image"]
    for relative, target, readonly in MOUNTS:
        found = [mount for mount in bot["volumes"] if mount.get("target") == target]
        require(len(found) == 1, "Missing or duplicate candidate mount")
        value = dict(found[0])
        read_only = value.pop("read_only", False)
        require(
            read_only is readonly
            and value
            == {"type": "bind", "source": str(root / relative), "target": target, "bind": {"create_host_path": False}},
            "Unexpected candidate mount",
        )
        bot["volumes"].remove(found[0])
    require(checked == base, "Vault overlay changed other runtime settings")


def check_mount_custody(root):
    """Private synthetic fixtures only; inspect modes and layout, never read keys or database bytes."""
    root = Path(root)
    require(
        root.is_absolute() and root.resolve(strict=True) == root and root.name.startswith(PROJECT + "-"),
        "Noncanonical rehearsal root",
    )
    require(
        not root.is_relative_to("/opt/threaddock") and not root.is_relative_to("/var/lib/docker"),
        "Unsafe rehearsal root",
    )
    for relative in ("", "archive", "witness", "checkpoint", "keys", "core-keys"):
        metadata = (root / relative).lstat()
        require(
            stat.S_ISDIR(metadata.st_mode) and stat.S_IMODE(metadata.st_mode) == 0o700 and metadata.st_uid == 10001,
            "Rehearsal directory must be UID10001/0700",
        )
    core_env = (root / "core.env").lstat()
    require(
        stat.S_ISREG(core_env.st_mode)
        and stat.S_IMODE(core_env.st_mode) == 0o400
        and core_env.st_uid == 10001
        and core_env.st_nlink == 1,
        "Synthetic Core env must be UID10001/0400",
    )
    files = ("checkpoint/head.json", "profile.json", "keys/author.key", "keys/routing.key", "keys/authority.key")
    for relative in files:
        metadata = (root / relative).lstat()
        require(
            stat.S_ISREG(metadata.st_mode)
            and stat.S_IMODE(metadata.st_mode) == 0o600
            and metadata.st_uid == 10001
            and metadata.st_nlink == 1,
            "Rehearsal file must be UID10001/0600",
        )
        if relative.startswith("keys/"):
            require(metadata.st_size == 32, "Only fixed-size routing metadata keys are admitted")
    require(
        set(p.name for p in (root / "keys").iterdir()) == {"author.key", "routing.key", "authority.key"},
        "Unexpected key files",
    )


def check_memory(model, host_mib, external_mib):
    require(
        type(host_mib) is int and host_mib > 0 and type(external_mib) is int and external_mib >= 0,
        "Invalid memory budget",
    )
    total = (external_mib + 256) * MIB
    for name, service in model["services"].items():
        if name == "backup":
            require(service.get("profiles") == ["backup"], "Backup must stay offline")
            continue
        cap = int(service["mem_limit"])
        require(0 < cap == int(service["memswap_limit"]), "Require bounded no-swap cgroups")
        total += cap
    floor = (total + MIB - 1) // MIB
    require(host_mib >= floor, f"Vault rehearsal static capacity floor: {floor} MiB")
    return floor


def validate_profile(model, client_sha256):
    """Check only public configuration, never read keys or access archive rows."""
    expected_paths = {
        "archive_root": MOUNTS[0][1],
        "witness_root": MOUNTS[1][1],
        "checkpoint": MOUNTS[2][1] + "/head.json",
        "author_key": MOUNTS[4][1],
        "routing_key": MOUNTS[5][1],
        "witness_key": MOUNTS[6][1],
        "age": str(ROOT / "bin/age"),
        "candidate_dir": str(ROOT / "client"),
        "age_sha256": AGE_SHA256,
        "candidate_sha256": pin(client_sha256),
    }
    require(
        set(model) == set(expected_paths) | {"lineage", "bindings", "max_bytes", "quota_bytes"},
        "Unexpected private profile fields",
    )
    for key, value in expected_paths.items():
        require(model[key] == value, "Unexpected private profile path or pin")
    require(
        isinstance(model["lineage"], str) and bool(OPAQUE_ID.fullmatch(model["lineage"])),
        "Expected independent fresh lineage",
    )
    require(
        type(model["max_bytes"]) is int
        and 0 < model["max_bytes"] <= 20 * MIB
        and type(model["quota_bytes"]) is int
        and model["max_bytes"] <= model["quota_bytes"] <= 512 * MIB,
        "Bound the synthetic quota",
    )
    bindings = model["bindings"]
    require(isinstance(bindings, list) and 1 <= len(bindings) <= 16, "Select explicit synthetic cohort")
    owners, connections = set(), set()
    for item in bindings:
        require(
            isinstance(item, dict) and set(item) == {"owner_id", "connection_id", "chat_ids"}, "Invalid synthetic scope"
        )
        owner, connection, chats = item["owner_id"], item["connection_id"], item["chat_ids"]
        require(type(owner) is int and 0 < owner < 2**52 and owner not in owners, "Invalid owner scope")
        require(
            isinstance(connection, str) and 1 <= len(connection) <= 256 and connection not in connections,
            "Invalid connection scope",
        )
        require(
            isinstance(chats, list)
            and 1 <= len(chats) <= 32
            and all(type(chat) is int and 0 < chat < 2**52 for chat in chats)
            and len(chats) == len(set(chats)),
            "Invalid chat scope",
        )
        owners.add(owner)
        connections.add(connection)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("base", type=Path)
    parser.add_argument("model", type=Path)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--profile-digest", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--host-mib", type=int, required=True)
    parser.add_argument("--external-mib", type=int, required=True)
    args = parser.parse_args()
    base, model = (json.loads(path.read_bytes()) for path in (args.base, args.model))
    check_overlay(base, model, args.digest, args.profile_digest, args.root)
    print(
        f"Synthetic Vault model only: static floor {check_memory(model, args.host_mib, args.external_mib)} MiB. No containers started."
    )


if __name__ == "__main__":
    main()
