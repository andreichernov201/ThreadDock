"""Replace a healthy protected release in place using an independently verified image packet."""

import argparse
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from scripts import isolated_production_apify as apify
from scripts import isolated_production_render as render_node
from scripts import maintenance_snapshot
from scripts.activate_protected_production import COMMIT_LABEL, MODEL_LABEL, _paths, compose_sha256
from scripts.begin_protected_release import BASE, COMMIT, HEX, _directory, _file, _sync, _unique
from scripts.check_web import check_public_app
from scripts.isolated_production_edge import add_egress_ipv6
from scripts.prepare_protected_production import PROJECT, HostPins, prepare_model
from scripts.protected_cutover_fence import WRITES_ALLOWED, locked_cutover
from scripts.release_images import compose_environment
from scripts.resume_protected_release import _authorization
from scripts.vault_candidate_inputs import ACCOUNT_RUNTIME
from scripts.verify_maintenance_receipt import (
    ACCOUNT_VAULT_PREDECESSORS,
    LEGACY_COBALT_ACCOUNT_PREDECESSORS,
    RefreshPins,
    valid_refresh_checkpoint_pin,
    verify_refresh_receipt,
)

# Exact reviewed predecessors. A future storage format requires its own admission.
LEGACY_COBALT_PREDECESSORS = LEGACY_COBALT_ACCOUNT_PREDECESSORS | {"2f99f4fa79a8b1c7b449608da7549879d8faf217"}
REVIEWED_PREDECESSORS = LEGACY_COBALT_PREDECESSORS | ACCOUNT_VAULT_PREDECESSORS
# Separately reviewed persistence-compatible Account Vault runtime files.
# A matching operational/UI hotfix may extend lifecycle hooks, never silently
# admit an unreviewed runtime edit or a different sealed schema.
REVIEWED_ACCOUNT_RUNTIME_SHA256S = frozenset(
    {
        # Reviewed migration/lifecycle runtime from 8a64d4fcc414110a06be810066e9dc2b8ddb4a6f.
        "5d1ca17c6dd99e78342213f3c278bedaa696afbd126f217de15d3fccf10bfec2",
        # File capture reliability; unchanged Vault schema.
        "4ff8836857129c2768d517d96c4dbc04983a4c68d1ef6551a5f26c48011ea1fb",
    }
)

# Every already reviewed Account Vault predecessor uses this exact store.
# This source family is eligible only for the checked additive timeline,
# deferred-media and sealed-thumbnail upgrade. No downgrade is admitted.
LEGACY_ACCOUNT_STORE_SHA256 = "3ca5e06ac09c7d3b5e36d8f6f0ed01313e4c32adef5feaf03a74b3aa9fd0c67d"
ACCOUNT_STORAGE_FILES = (
    "archive/account_privacy.py",
    "archive/import_order.py",
    "archive/import_staging.py",
    "archive/private_thumbnail.py",
    "archive/private_vault.py",
    "archive/private_vault_default.py",
    "archive/private_vault_enrollment.py",
    "archive/private_vault_pairs.py",
    "archive/private_vault_retention.py",
    "archive/vault_migrate.py",
    "archive/vault_runtime.py",
    "scripts/backup.py",
    "scripts/protected_backup.py",
    "scripts/vault_candidate_inputs.py",
    *(f"prototypes/private_vault/{module}.py" for module in sorted(ACCOUNT_RUNTIME)),
)
REVIEWED_ACCOUNT_STORAGE_UPGRADES = frozenset(
    {
        # Additive schema from 940eaf81, exact 0.5.3 inventory verified before/after.
        "f0bcff72a71c4e25ddb263be40376759d59e76ce72be92f8f5061f6973cb5c58",
        # Reply intake and legacy attachment compatibility, verified against existing archives.
        "0b07acd251cf525a035fd56f0935c3128371a7bd9e98121ff84a8e310bdb3f98",
    }
)


def account_storage_digest(release):
    # Include the dependency names as well as their bytes. Keep the approved
    # storage implementation inseparable from its offline verifier.
    fingerprint = hashlib.sha256()
    for name in sorted(ACCOUNT_STORAGE_FILES):
        fingerprint.update(name.encode("ascii") + b"\0")
        fingerprint.update(hashlib.sha256(_file(release / name, 1024**2, private=False)).digest())
    return fingerprint.hexdigest()


WORKERS = ("egress", "media", "preview")
RUNTIME = (*WORKERS, "bot")
DOCKER = maintenance_snapshot.DOCKER
CONTAINER = (
    "[{{json .Id}},{{json .Image}},{{json .Config.Image}},{{json .State}},"
    "{{json .HostConfig.RestartPolicy.Name}},{{json .Config.Labels}},{{json .Mounts}}]"
)


class RefreshInterrupted(RuntimeError):
    """The operator requested controlled cancellation."""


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


def predecessor_mounts(model, previous):
    """Reconstruct only the old Compose digest and pre-write rollback inputs.

    Release 0.5.x included two optional socket mounts. Never apply this
    descriptor to the new model or start a companion service.
    """
    if previous not in LEGACY_COBALT_PREDECESSORS:
        return model
    result = deepcopy(model)
    options = "size=1m,nr_inodes=32,uid=10003,gid=10001,mode=0750,nosuid,nodev,noexec"
    for role, name, target, env, value in (
        ("egress", "cobalt-egress", "/run/egress-cobalt", "ENABLE_COBALT_EGRESS", "1"),
        ("media", "cobalt-api", "/run/cobalt", "MEDIA_COBALT_SOCKET", "/run/cobalt/api.sock"),
    ):
        service = result["services"][role]
        require(name not in result["volumes"] and env not in service.get("environment", {}), "Unexpected old socket")
        require(all(m["target"] != target for m in service["volumes"]), "Duplicate old mount")
        result["volumes"][name] = {
            "name": f"{PROJECT}_{name}",
            "driver": "local",
            "driver_opts": {"type": "tmpfs", "device": "tmpfs", "o": options},
        }
        service.setdefault("environment", {})[env] = value
        service["volumes"].append(
            {
                "type": "volume",
                "source": name,
                "target": target,
                "volume": {},
                **({"read_only": True} if role == "media" else {}),
            }
        )
    return result


def compatible_topology(old, previous, new, candidate):
    before, after = topology(old, previous), topology(new, candidate)
    if "instagram-v6" in after.get("networks", {}) and "instagram-v6" not in before.get("networks", {}):
        if previous.name not in REVIEWED_PREDECESSORS or before["services"]["egress"].get("networks") != {
            "outbound": None
        }:
            return False
        add_egress_ipv6(before)
    if before == after:
        return True
    # The reviewed public worker adds one bounded lane for short requests.
    # All other fields, including compute limits and mounts, must still match.
    media = before["services"]["media"]
    env = media.get("environment", {})
    if (
        previous.name not in REVIEWED_PREDECESSORS
        or media.get("command") != ["--socket", "/run/media/public.sock"]
        or env.get("MEDIA_SLOTS") != "1"
        or env.get("MEDIA_COMPUTE_PROCESSES") != "1"
        or env.get("MEDIA_PUBLIC_PREPARE_SOURCE_MB") != "256"
    ):
        return False
    media["command"].append("--diagnostics")
    env["MEDIA_SLOTS"] = "2"
    return before == after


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
        apify.verify_live_mounts(model, service, mounts)
        render_node.live_mount(model, service, mounts)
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
    digest = check_public_app(origin)
    account = (release / "archive/vault_runtime.py").is_file()
    if account:
        container, _, _, _, _, labels, _ = inspect("bot")
        require(labels.get(COMMIT_LABEL) == release.name, "Unexpected Core release")
        # Bind the public response to the exact module inside the already verified image.
        local = docker("exec", container, "sha256sum", "/opt/vault/client/vault-client.mjs")
        require(
            digest is not None and local == f"{digest}  /opt/vault/client/vault-client.mjs\n".encode(),
            "Public account module differs from the verified release",
        )
    else:
        require(digest is None, "Unexpected account module on predecessor")
    for name in ("style.css",) if account else ("app.js", "playback.js"):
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


DORMANT_FLAGS = ("ENABLE_CHAT_TOOLS", "ENABLE_PRIVATE_VAULT")
DORMANT_IDS = ("CHAT_TOOLS_OWNER_IDS", "CHAT_TOOLS_TEST_OWNER_IDS", "APIFY_ALLOWED_USER_IDS")
DORMANT_VAULT = ("PRIVATE_VAULT_PROFILE", "PRIVATE_VAULT_PROFILE_SHA256")
# This controller preserves the running Telegram transport. The independently
# tested large-media profile has its own provisioning/cutover contract.
DORMANT_LOCAL_API = (
    "BOT_API_BASE_URL",
    "BOT_API_FILES_DIRECTORY",
    "BOT_API_SERVER_FILES_DIRECTORY",
    "MEDIA_DISK_SPOOL",
)
DORMANT_PROBE = """
import re
from dotenv import dotenv_values
values = dotenv_values('/app/.env', interpolate=False)
flags = ('ENABLE_CHAT_TOOLS', 'ENABLE_PRIVATE_VAULT')
ids = ('CHAT_TOOLS_OWNER_IDS', 'CHAT_TOOLS_TEST_OWNER_IDS')
vault = ('PRIVATE_VAULT_PROFILE', 'PRIVATE_VAULT_PROFILE_SHA256')
local_api = ('BOT_API_BASE_URL', 'BOT_API_FILES_DIRECTORY', 'BOT_API_SERVER_FILES_DIRECTORY', 'MEDIA_DISK_SPOOL')
if any(values.get(key) is not None and values[key].strip().lower() not in ('0', 'false', 'no') for key in flags):
    raise SystemExit(1)
if any((values.get(key) or '').strip() for key in ids):
    raise SystemExit(1)
if any(values.get(key) not in (None, '') for key in vault + local_api):
    raise SystemExit(1)
if any((values.get(key) or '').strip() for key in ('APIFY_API_TOKEN', 'APIFY_API_TOKEN_FILE', 'MEDIA_APIFY_SOCKET')):
    raise SystemExit(1)
budget = values.get('APIFY_MONTHLY_MAX_CENTS')
if budget is not None and not (re.fullmatch(r'[0-9]{1,10}', budget) and int(budget) <= 10**9):
    raise SystemExit(1)
owners_raw = (values.get('APIFY_ALLOWED_USER_IDS') or '').strip()
owners = [value.strip() for value in owners_raw.split(',') if value.strip()]
allowed = globals().get('ALLOW_APIFY', False)
enabled = (values.get('APIFY_ENABLED', 'true' if owners else 'false') or '').strip().lower()
if enabled not in ('true','false','1','0','yes','no'):
    raise SystemExit(1)
automatic = enabled in ('true','1','yes')
if automatic and not allowed:
    raise SystemExit(1)
if owners_raw and not (
    allowed and 1 <= len(owners) <= 64
    and all(re.fullmatch(r'[1-9][0-9]{0,18}', user) and int(user) < 2**63 for user in owners)
    and len(set(owners)) == len(owners)
):
    raise SystemExit(1)
print('protected-apify-config-active' if automatic else 'protected-dormant-config-ok')
if globals().get('REPORT_APIFY_CAP', False) and budget is not None and int(budget) != 500:
    print('apify-monthly-max-cents=' + str(int(budget)))
"""


def require_dormant(model):
    env = model["services"]["bot"].get("environment", {})
    require(
        not any(env.get(key) not in (None, "0", "false", "no") for key in DORMANT_FLAGS)
        and not any(env.get(key) not in (None, "") for key in DORMANT_IDS + DORMANT_VAULT + DORMANT_LOCAL_API),
        "Optional profile activation requires separate verified rollout",
    )


def offline_config_probe(image, user, source, target, script):
    require(not any(ch in str(source) for ch in ',"\r\n'), "Unsupported config bind path")
    return docker(
        "run",
        "--rm",
        "--pull",
        "never",
        "--log-driver",
        "none",
        "--network",
        "none",
        "--read-only",
        "--security-opt",
        "no-new-privileges",
        "--cap-drop",
        "ALL",
        "--pids-limit",
        "32",
        "--memory",
        "128m",
        "--memory-swap",
        "128m",
        "--user",
        user,
        "--ulimit",
        "core=0:0",
        "--mount",
        f"type=bind,source={source},target={target},readonly",
        "--entrypoint",
        "python",
        image,
        "-B",
        "-c",
        script,
        timeout=30,
    )


def runtime_config_probe(allow_apify, *, report_cap=False):
    return f"ALLOW_APIFY = {allow_apify}\nREPORT_APIFY_CAP = {report_cap}\n" + DORMANT_PROBE


def verify_runtime_config(model, core_env, directory=None):
    """Retain mount identity privately, never the token or allowlist values."""
    require_dormant(model)
    core_stamp = apify.mount_stamp(core_env) if directory is not None else b""
    output = offline_config_probe(
        model["services"]["bot"]["image"],
        "10001:10001",
        core_env,
        "/app/.env",
        runtime_config_probe(directory is not None, report_cap=True),
    )
    enabled, monthly_cap = apify.core_config_output(output)
    require(not enabled or directory is not None, "Protected configuration probe failed")
    if directory is None:
        return apify.RuntimeConfig()
    require(apify.mount_stamp(core_env) == core_stamp, "Core config changed during preflight")
    apify.check_directory(directory)
    output = offline_config_probe(
        model["services"]["egress"]["image"],
        apify.EGRESS_USER,
        directory,
        apify.SECRET_MOUNT,
        apify.token_probe(enabled),
    )
    return apify.RuntimeConfig(enabled, core_stamp, apify.token_stamp(output), monthly_cap)


def report_apify_socket(enabled):
    if enabled:
        try:
            # Empty connect checks the actual mounted socket from media; no
            # request bytes, public links, token or paid Actor invocation.
            docker("exec", f"{PROJECT}-media-1", "python", "-B", "-c", apify.SOCKET_PROBE, timeout=5)
        except (OSError, ValueError, subprocess.SubprocessError):
            print("protected-refresh-apify-socket-unavailable", flush=True)
        else:
            print("protected-refresh-apify-socket-ready", flush=True)


def update_attempt(marker, record):
    """Durable state must precede every possible writer transition."""
    fd, temporary = tempfile.mkstemp(prefix=".refresh-", dir=marker.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(json.dumps(record, sort_keys=True).encode() + b"\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, marker)
        _sync(marker.parent)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def wait_for_offsite(receipt_dir, pins, seconds):
    """Only a fresh independently signed ciphertext restore report admits writes."""
    deadline = time.monotonic() + seconds
    while True:
        if all((receipt_dir / name).is_file() for name in ("receipt.json", "receipt.sig", "operator.der")):
            _directory(receipt_dir)
            return verify_refresh_receipt(
                _file(receipt_dir / "receipt.json", 8192),
                _file(receipt_dir / "receipt.sig", 64),
                _file(receipt_dir / "operator.der", 44),
                pins,
                now=int(time.time()),
            )
        if time.monotonic() >= deadline:
            raise ValueError("Fresh independently verified offsite snapshot not received")
        time.sleep(2)


def stop_writer(volume):
    # Fence even an already stopped candidate: it may have a persistent
    # restart policy and come back on daemon restart. No other volume holder
    # is ever stopped or modified by this controller.
    inventory = ("ps", "--all", "--no-trunc", "--quiet", "--filter", f"volume={volume}")
    holders = docker(*inventory).decode().splitlines()
    if holders:
        bot, _, _, state, _, _, _ = inspect("bot")
        require(holders == [bot], "Unexpected holder; no automatic recovery")
        docker("container", "update", "--restart", "no", bot)
        if state["Status"] in ("running", "restarting", "paused"):
            docker("container", "stop", "--time", "45", bot, timeout=65)
        observed, _, _, state, restart, _, _ = inspect("bot")
        require(
            observed == bot and restart == "no" and state["Status"] in ("created", "exited"),
            "Protected writer fence was not established",
        )
    require(not docker("ps", "--quiet", "--filter", f"volume={volume}").strip(), "Protected writer remains active")


def resume_original(release, model, images, volume, expected_bot, origin):
    """Resume the still-present original container after a proven pre-write abort.

    Never recreate it with Compose: interruption after recreation would lose
    the container identity required to prove a later pre-write recovery safe.
    Public workers were never replaced before candidate admission.
    """
    bot, image, reference, state, _, labels, mounts = inspect("bot")
    expected = model["services"]["bot"]["image"]
    require(
        expected_bot == bot
        and image == images[expected]
        and reference == expected
        and labels.get(COMMIT_LABEL) == release.name
        and labels.get(MODEL_LABEL) == compose_sha256(model),
        "Original protected Core identity was not preserved",
    )
    data = [mount for mount in mounts if mount["Destination"] == "/app/data"]
    require(
        len(data) == 1 and (data[0]["Type"], data[0].get("Name"), data[0]["RW"]) == ("volume", volume, True),
        "Original protected data mount differs",
    )
    all_holders = docker("ps", "--all", "--no-trunc", "--quiet", "--filter", f"volume={volume}").decode().splitlines()
    require(
        all_holders == [bot] and state["Status"] in ("running", "exited"),
        "Unexpected original Core or protected holder",
    )
    docker("container", "update", "--restart", "unless-stopped", bot)
    observed, _, _, state, restart, _, _ = inspect("bot")
    require(observed == bot and restart == "unless-stopped", "Original Core restart policy was not restored")
    if state["Status"] == "exited":
        docker("container", "start", bot, timeout=30)
    else:
        require(state["Status"] == "running", "Original Core state changed before resume")
    deadline = time.monotonic() + 150
    while True:
        try:
            ids = running(release, model, images, volume)
            require(ids[-1] == bot, "Original Core was replaced during resume")
            break
        except (ValueError, KeyError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)
    wait_for_public_app(origin, release)


def host_runtime(protected, volume):
    policy = json.loads(_file(protected / "runtime-policy.json", 8192), object_pairs_hook=_unique)
    recipients = BASE / "shared/backup-age/recipients.txt"
    public_recipients = _file(recipients, 8192, private=False)
    origin = _file(BASE / "shared/web-origin", 1024, private=False).decode("ascii").strip()
    require(origin.startswith("https://"), "Expected the established HTTPS origin")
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
    return host, auth, origin, public_recipients


def require_reviewed_upgrade(previous, candidate):
    require(previous.name in REVIEWED_PREDECESSORS, "No verified compatibility for the active predecessor")
    require(
        Path(__file__).resolve().parents[1] == candidate,
        "Controller must run from the exact authenticated candidate checkout",
    )


def refresh_status(before, after, packet_hash):
    # Read only trusted local marker, selector and minimal Docker state. No
    # inspection of configuration values, tokens, database or user content.
    current = BASE / "current"
    protected = BASE / "shared/protected"
    marker = protected / "refresh-inflight.json"
    with locked_cutover(BASE):
        _directory(protected)
        if not os.path.lexists(marker):
            print("protected-refresh-no-inflight")
            return
        attempt = json.loads(_file(marker, 8192), object_pairs_hook=_unique)
        require(
            (attempt.get("previous"), attempt.get("candidate"), attempt.get("manifest_sha256"))
            == (before, after, packet_hash),
            "Different refresh attempt is in progress",
        )
        phase = attempt.get("phase")
        require(
            phase in ("prewrite", "awaiting-offsite", "candidate-writes-possible", "completed"), "Unknown refresh phase"
        )
        try:
            bot, _, _, state, restart, labels, _ = inspect("bot")
            observed = {
                "release": labels.get(COMMIT_LABEL),
                "state": state.get("Status"),
                "restart": restart,
                "original_container": bot == attempt.get("old_bot"),
            }
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            observed = {"state": "unknown"}
        pointer = current.resolve(strict=True).name
        require(pointer in (before, after), "Unexpected release pointer")
        print(
            json.dumps(
                {
                    "phase": phase,
                    "current": pointer,
                    "core": observed,
                    "writer_fenced_at_last_attempt": attempt.get("writer_fenced")
                    if type(attempt.get("writer_fenced")) is bool
                    else None,
                    "recovery": "prewrite-abort-eligible-for-verification"
                    if phase in ("prewrite", "awaiting-offsite")
                    else "forward-only",
                },
                sort_keys=True,
            )
        )


def require_vault_checkpoint_pin(previous, checkpoint_sha256):
    require(
        valid_refresh_checkpoint_pin(previous, checkpoint_sha256),
        "Account Vault refresh requires its independently held current checkpoint digest",
    )


def require_account_vault_compatibility(previous, candidate):
    path = Path("archive/vault_runtime.py")
    old, new = (_file(release / path, 1024**2, private=False) for release in (previous, candidate))
    store_path = Path("prototypes/private_vault/sqlite_store.py")
    old_store, new_store = (_file(release / store_path, 1024**2, private=False) for release in (previous, candidate))
    if old_store != new_store:
        require(
            previous.name in ACCOUNT_VAULT_PREDECESSORS
            and hashlib.sha256(old_store).hexdigest() == LEGACY_ACCOUNT_STORE_SHA256
            and account_storage_digest(candidate) in REVIEWED_ACCOUNT_STORAGE_UPGRADES,
            "Account Vault storage schema differs; review compatibility first",
        )
        return

    require(
        old == new or hashlib.sha256(new).hexdigest() in REVIEWED_ACCOUNT_RUNTIME_SHA256S,
        "Account Vault runtime differs from the reviewed implementations; review compatibility first",
    )
    # Once the additive tables move into separate modules, an unchanged store
    # file alone cannot prove storage compatibility. A later exact predecessor
    # also needs an unchanged or specifically reviewed dependency closure.
    if (
        previous.name in ACCOUNT_VAULT_PREDECESSORS
        and hashlib.sha256(old_store).hexdigest() != LEGACY_ACCOUNT_STORE_SHA256
    ):
        pinned = account_storage_digest(candidate)
        require(
            pinned in REVIEWED_ACCOUNT_STORAGE_UPGRADES or pinned == account_storage_digest(previous),
            "Account Vault storage dependencies changed; review compatibility first",
        )


def refresh(
    before, after, packet_hash, *, apply, offsite_timeout=1200, abort_before_write=False, vault_checkpoint_sha256=None
):
    releases = BASE / "releases"
    previous, candidate = releases / before, releases / after
    current = BASE / "current"
    require_reviewed_upgrade(previous, candidate)
    if not abort_before_write:
        require_vault_checkpoint_pin(before, vault_checkpoint_sha256)
    if before in ACCOUNT_VAULT_PREDECESSORS and not abort_before_write:
        require_account_vault_compatibility(previous, candidate)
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
        forward = json.loads(
            _file(candidate / "release-refresh-from.json", 8192, private=False), object_pairs_hook=_unique
        )
        require(
            forward
            == {
                "schema": "threaddock-protected-forward-v1",
                "previous": before,
                "candidate": after,
                "manifest_sha256": packet_hash,
            },
            "Missing authenticated forward ancestry from the exact active release",
        )
        protected = BASE / "shared/protected"
        _directory(protected)
        marker = protected / "refresh-inflight.json"
        if not abort_before_write:
            require(
                not os.path.lexists(marker),
                "Previous refresh unresolved; inspect its durable write barrier before action",
            )
        else:
            require(os.path.lexists(marker), "No unresolved refresh exists")
        host, auth, origin, public_recipients = host_runtime(protected, volume)
        maintenance = json.loads(_file(protected / "maintenance-policy.json", 8192), object_pairs_hook=_unique)
        require(maintenance["candidate_volume"] == volume, "Protected volume differs from host policy")
        require(HEX.fullmatch(maintenance["operator_key_sha256"]), "Missing pinned independent operator key")
        require(
            hashlib.sha256(public_recipients).hexdigest() == maintenance["recipient_sha256"],
            "Public age recipients differ from host policy",
        )
        old = prepare_model(previous, old_digests, host, authorized=auth)
        new_base = prepare_model(candidate, new_digests, host, authorized=auth)
        _paths(old, previous)
        _paths(new_base, candidate)
        require(
            set(old["services"]) == set(new_base["services"]) == {*RUNTIME, "caddy", "backup"},
            "Refresh requires the supported public-worker layout",
        )
        require(compatible_topology(old, previous, new_base, candidate), "Runtime topology differs")
        require_dormant(new_base)
        old = predecessor_mounts(old, before)
        old_apify_directory = apify.profile_directory(previous, protected)
        old_cap = apify.FREE_CYCLE_CENTS
        if old_apify_directory is not None and (previous / "storage/apify_budget.py").is_file():
            old_cap = apify.live_monthly_cap(docker)
        old = apify.runtime_model(old, old_apify_directory, monthly_cap_cents=old_cap)
        apify_directory = None if abort_before_write else apify.profile_directory(candidate, protected)
        new = apify.runtime_model(new_base, apify_directory)
        # Match the live predecessor first; opt-in may be enabled or disabled for
        # this refresh. Existing image/model labels still authenticate the old model.
        old_speed = 0
        if (previous / "scripts/isolated_production_render.py").is_file():
            runtime_command = json.loads(
                docker("container", "inspect", "--format", "{{json .Config.Cmd}}", f"{PROJECT}-media-1")
            )
            old_speed = render_node.from_running(runtime_command)
        new_speed = 0 if abort_before_write else render_node.configured(protected)
        if old_speed or new_speed:
            render_node.check_directory()
            old = render_node.runtime_model(old, old_speed)
            new = render_node.runtime_model(new, new_speed)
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
        if abort_before_write:
            previous_attempt = json.loads(_file(marker, 8192), object_pairs_hook=_unique)
            require(
                previous_attempt.get("schema") == "threaddock-protected-refresh-attempt-v1"
                and previous_attempt.get("phase") in ("prewrite", "awaiting-offsite")
                and (
                    previous_attempt.get("previous"),
                    previous_attempt.get("candidate"),
                    previous_attempt.get("manifest_sha256"),
                    previous_attempt.get("volume"),
                )
                == (before, after, packet_hash, volume),
                "Durable pre-write recovery is not proven",
            )
            resume_original(previous, old, images, volume, previous_attempt["old_bot"], origin)
            marker.unlink()
            _sync(marker.parent)
            print("protected-refresh-aborted-before-writes", flush=True)
            return
        ids = running(previous, old, images, volume)
        bot = ids[-1]
        holders = docker("ps", "--no-trunc", "--quiet", "--filter", f"volume={volume}").decode().splitlines()
        require(holders == [bot], "Unexpected live holder of the protected volume")
        public_check(origin, previous)
        runtime_config = apify.RuntimeConfig()
        if apify_directory is not None:
            runtime_config = verify_runtime_config(new_base, host.core_env, apify_directory)
            if runtime_config.monthly_cap_cents != apify.FREE_CYCLE_CENTS:
                new = apify.runtime_model(new_base, apify_directory, monthly_cap_cents=runtime_config.monthly_cap_cents)
                if new_speed:
                    new = render_node.runtime_model(new, new_speed)
        if apify_directory is not None or new_speed:
            apify.validate_roundtrip(candidate, new, docker)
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

        nonce = secrets.token_hex(32)
        backup = BASE / "backups/protected" / f"refresh-{before[:7]}-to-{after[:7]}-{nonce[:16]}.tar.age"
        receipt_dir = protected / f"refresh-receipt-{nonce}"
        record = {
            "schema": "threaddock-protected-refresh-attempt-v1",
            "previous": before,
            "candidate": after,
            "manifest_sha256": packet_hash,
            "nonce": nonce,
            "volume": volume,
            "old_bot": bot,
            "phase": "prewrite",
            "snapshot": backup.name,
        }
        if vault_checkpoint_sha256 is not None:
            record["vault_checkpoint_sha256"] = vault_checkpoint_sha256
        update_attempt(marker, record)
        candidate_target = str(candidate.relative_to(BASE))
        with tempfile.TemporaryDirectory(dir=BASE, ignore_cleanup_errors=True) as scratch:
            candidate_link = Path(scratch) / "candidate"
            candidate_link.symlink_to(candidate_target)
            phase = "stop old Core"
            writes_possible = False
            try:
                docker("container", "update", "--restart", "no", bot)
                docker("container", "stop", "--time", "45", bot, timeout=65)
                phase = "dormant candidate configuration preflight"
                require(quiescent(), "Old Core did not stop cleanly")
                require(
                    verify_runtime_config(new_base, host.core_env, apify_directory) == runtime_config,
                    "Apify settings or mounts changed during maintenance",
                )
                require(quiescent(), "Old Core state changed during configuration verification")
                phase = "snapshot protected volume"
                digest = maintenance_snapshot.snapshot(
                    volume=volume,
                    verified_backup_image=new_packet["images"]["backup"],
                    recipients=public_recipients,
                    recipient_sha256=maintenance["recipient_sha256"],
                    destination=backup,
                    prove_quiescence=quiescent,
                    account_vault=before in ACCOUNT_VAULT_PREDECESSORS,
                )
                captured = int(time.time())
                record.update(snapshot_sha256=digest, snapshot_created_at=captured, phase="awaiting-offsite")
                update_attempt(marker, record)
                print(f"protected-snapshot-saved {backup.name} {digest} {nonce} {captured}", flush=True)
                phase = "offsite proof"
                pins = RefreshPins(
                    before,
                    after,
                    packet_hash,
                    nonce,
                    digest,
                    captured,
                    host.generation,
                    host.database_version,
                    host.attachment_version,
                    maintenance["operator_key_sha256"],
                    vault_checkpoint_sha256=vault_checkpoint_sha256,
                )
                receipt_hash = wait_for_offsite(receipt_dir, pins, offsite_timeout)
                require(quiescent(), "Old Core state changed during offsite verification")
                require(
                    not docker("ps", "--quiet", "--filter", f"volume={volume}").strip(),
                    "Unexpected writer after offsite verification",
                )
                phase = "dormant candidate configuration"
                require(
                    verify_runtime_config(new_base, host.core_env, apify_directory) == runtime_config,
                    "Apify settings or mounts changed during maintenance",
                )
                require(quiescent(), "Old Core state changed during configuration verification")
                phase = "candidate write admission"
                # Conservative barrier: a failed Compose start may nevertheless have
                # executed initialization, accepted an update, or issued a Telegram send.
                writes_possible = True
                record.update(phase="candidate-writes-possible", receipt_sha256=receipt_hash)
                update_attempt(marker, record)
                phase = "start candidate and verify public Mini App"
                start(candidate, new, "no")
                verified = running(candidate, new, images, volume, "no")
                require(inspect("caddy")[0] == caddy[0], "Caddy unexpectedly changed")
                wait_for_public_app(origin, candidate)
                require(
                    running(candidate, new, images, volume, "no") == verified, "Candidate changed during acceptance"
                )
                phase = "publish current"
                os.replace(candidate_link, current)
                _sync(BASE)
                phase = "enable candidate restart"
                docker("container", "update", "--restart", "unless-stopped", *verified)
                require(running(candidate, new, images, volume) == verified, "Candidate restart policy did not persist")
                record.update(phase="completed")
                update_attempt(marker, record)
                marker.unlink()
                _sync(marker.parent)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
                print(f"protected-refresh-failed during {phase} ({type(error).__name__})", flush=True)
                if writes_possible:
                    fenced = False
                    try:
                        stop_writer(volume)
                        fenced = True
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
                        pass
                    try:
                        record.update(phase="candidate-writes-possible", writer_fenced=fenced)
                        update_attempt(marker, record)
                    except (OSError, ValueError, RuntimeError):
                        raise PointerRecoveryError(
                            "Candidate writes may exist and recovery marker update is uncertain; recover forward only"
                        ) from error
                    detail = "writer fenced" if fenced else "writer fence NOT proven"
                    raise PointerRecoveryError(
                        f"Candidate writes may exist; {detail}; reconcile and recover forward only"
                    ) from error
                require(current.resolve(strict=True) == previous, "Prior release pointer changed")
                resume_original(previous, old, images, volume, bot, origin)
                marker.unlink()
                _sync(marker.parent)
                print("protected-refresh-reverted-to-prior-images-before-writes", flush=True)
                raise
        print(f"protected-refresh-active {candidate.name}", flush=True)
        report_apify_socket(runtime_config.enabled)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous")
    parser.add_argument("candidate")
    parser.add_argument("verified_manifest_sha256")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument(
        "--status", action="store_true", help="Inspect only the durable refresh state and candidate/old Core health"
    )
    mode.add_argument(
        "--abort-before-write", action="store_true", help="Recover old runtime only if durable admission never occurred"
    )
    parser.add_argument(
        "--offsite-timeout",
        type=int,
        default=1200,
        help="Time to await freshly signed offsite restore receipt (60–1500 seconds)",
    )
    parser.add_argument("--vault-checkpoint-sha256", help="Digest of the independently held current Vault checkpoint")
    args = parser.parse_args()
    require(
        COMMIT.fullmatch(args.previous)
        and COMMIT.fullmatch(args.candidate)
        and args.previous != args.candidate
        and HEX.fullmatch(args.verified_manifest_sha256)
        and 60 <= args.offsite_timeout <= 1500
        and (not (args.status or args.abort_before_write) or args.vault_checkpoint_sha256 is None),
        "Invalid release pins",
    )

    def interrupted(*_):
        raise RefreshInterrupted("Refresh interrupted")

    try:
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGINT, interrupted)
        if args.status:
            refresh_status(args.previous, args.candidate, args.verified_manifest_sha256)
            return
        refresh(
            args.previous,
            args.candidate,
            args.verified_manifest_sha256,
            apply=args.apply,
            offsite_timeout=args.offsite_timeout,
            abort_before_write=args.abort_before_write,
            vault_checkpoint_sha256=args.vault_checkpoint_sha256,
        )
    except ValueError as error:
        parser.exit(1, f"Protected refresh refused: {error}\n")
    except PointerRecoveryError as error:
        parser.exit(1, f"Protected refresh needs manual recovery: {error}. Verify host state before retrying.\n")
    except (OSError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Protected refresh could not complete ({type(error).__name__}). Check host state.\n")


if __name__ == "__main__":
    sys.exit(main())
