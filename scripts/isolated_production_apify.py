"""Fixed Apify wiring for signed protected releases; admission stays host-local."""

import json
import os
import re
import stat
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from core.instagram_apify import APIFY_SOCKET, FREE_CYCLE_CENTS
from scripts.begin_protected_release import _file, _unique
from scripts.isolated_production_auth import check_authorized_roundtrip

PROFILE = Path("ops/compose/release/apify-runtime-v1")
PROFILE_BYTES = b"threaddock-protected-apify-v1\n"
SECRET_DIRECTORY = "apify-egress"
SECRET_MOUNT = "/run/secrets/threaddock-apify"
TOKEN_MOUNT = f"{SECRET_MOUNT}/token"
EGRESS_USER = "10003:10001"
GATEWAY_PATH = str(APIFY_SOCKET.parent)
ROLE_ENV = (
    "APIFY_ENABLED",
    "APIFY_MONTHLY_MAX_CENTS",
    "APIFY_ALLOWED_USER_IDS",
    "MEDIA_APIFY_SOCKET",
    "APIFY_API_TOKEN_FILE",
    "APIFY_API_TOKEN",
)
STAT_STAMP = """
def stamp(info):
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)
"""
TOKEN_PROBE = """
import os
import stat
from pathlib import Path
from services.apify_gateway import read_token

directory = Path({directory})
token = directory / "token"
mounted = directory.stat()
if {live} and os.environ.get("APIFY_API_TOKEN_FILE") != str(token):
    raise SystemExit(1)
if {enabled}:
    info = token.lstat()
    if not (
        stat.S_ISREG(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o400
        and (info.st_uid, info.st_gid, info.st_nlink) == (10003, 10001, 1)
        and 16 <= info.st_size <= 258
        and list(directory.iterdir()) == [token]
    ):
        raise SystemExit(1)
    read_token(str(token))
    if stamp(token.lstat()) != stamp(info):
        raise SystemExit(1)
    observed = stamp(info)
else:
    # No token socket is needed without a Core allowlist. Reject other
    # credentials in this deliberately separate egress mount as well.
    if any(directory.iterdir()):
        raise SystemExit(1)
    observed = (0,) * 5
if stamp(directory.stat()) != stamp(mounted):
    raise SystemExit(1)
print("protected-apify-mount-ok")
print(*stamp(mounted), *observed)
"""

SOCKET_PROBE = (
    "import os,socket; "
    f"assert os.environ.get('MEDIA_APIFY_SOCKET') == {str(APIFY_SOCKET)!r}; "
    "s = socket.socket(socket.AF_UNIX); s.settimeout(2); "
    f"s.connect({str(APIFY_SOCKET)!r}); s.close()"
)


@dataclass(frozen=True)
class RuntimeConfig:
    enabled: bool = False
    core: bytes = b""
    egress: bytes = b""
    monthly_cap_cents: int = FREE_CYCLE_CENTS


# Inspect only the non-secret budget variable, never the container's other environment.
CAP_ENV = "APIFY_MONTHLY_MAX_CENTS"
CAP_FORMAT = (
    '{{range .Config.Env}}{{if eq (index (split . "=") 0) "APIFY_MONTHLY_MAX_CENTS"}}{{println .}}{{end}}{{end}}'
)


def parse_cap(value: bytes) -> int:
    if not re.fullmatch(rb"[0-9]{1,10}", value) or int(value) > 10**9:
        raise ValueError("Invalid Apify monthly cap")
    return int(value)


def live_monthly_cap(docker):
    output = docker("container", "inspect", "--format", CAP_FORMAT, "threaddock-protected-egress-1")
    if not output or re.fullmatch(rb"\n+", output):
        return FREE_CYCLE_CENTS
    match = re.fullmatch(rb"APIFY_MONTHLY_MAX_CENTS=([0-9]{1,10})\n+", output)
    if not match:
        raise ValueError("Unexpected Apify Egress cap")
    return parse_cap(match[1])


def core_config_output(output):
    status, separator, residual = output.partition(b"\n")
    if not separator or status not in (b"protected-apify-config-active", b"protected-dormant-config-ok"):
        raise ValueError("Protected configuration probe failed")
    enabled = status == b"protected-apify-config-active"
    if not residual:
        return enabled, FREE_CYCLE_CENTS
    match = re.fullmatch(rb"apify-monthly-max-cents=([0-9]{1,10})\n", residual)
    if not match:
        raise ValueError("Protected configuration probe failed")
    return enabled, parse_cap(match[1])


def mount_stamp(path: Path) -> bytes:
    info = path.lstat()
    return f"{info.st_dev} {info.st_ino} {info.st_ctime_ns} {info.st_mtime_ns} {info.st_size}\n".encode("ascii")


def token_probe(enabled: bool, *, live: bool = False) -> str:
    return STAT_STAMP + TOKEN_PROBE.format(enabled=enabled, live=live, directory=repr(SECRET_MOUNT))


def token_stamp(output: bytes) -> bytes:
    status, _, stamp = output.partition(b"\n")
    if status != b"protected-apify-mount-ok" or not re.fullmatch(rb"[0-9]+(?: [0-9]+){9}\n", stamp):
        raise ValueError("Apify token and Core opt-in configuration differ")
    return stamp


def profile_directory(release: Path, protected: Path) -> Path | None:
    """Distinguish the old running model from releases with the signed opt-in wiring."""
    profile = release / PROFILE
    try:
        # lstat also detects a broken symlink, which is invalid, not default-off.
        profile.lstat()
    except FileNotFoundError:
        return None
    if _file(profile, len(PROFILE_BYTES), private=False) != PROFILE_BYTES:
        raise ValueError("Invalid authenticated Apify runtime profile")
    return protected / SECRET_DIRECTORY


def check_directory(path: Path) -> None:
    """Check only mount metadata; deploy need not have access to the token directory."""
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path or any(ch in str(path) for ch in ',"$\r\n'):
            raise ValueError("Unsafe Apify secret directory path")
        info = path.lstat()
    except OSError:
        raise ValueError("Apify secret directory is missing") from None
    if not (
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and (info.st_uid, info.st_gid) == (10003, 10001)
    ):
        raise ValueError("Apify directory must be 0700 and owned by the egress UID/GID")


def gateway_mount(service: dict, *, read_only: bool) -> bool:
    mounts = [mount for mount in service["volumes"] if mount["target"] == GATEWAY_PATH]
    return (
        len(mounts) == 1
        and mounts[0]["type"] == "volume"
        and mounts[0]["source"] == "gateway"
        and mounts[0].get("read_only", False) is read_only
    )


def runtime_model(base: dict, directory: Path | None, *, monthly_cap_cents: int = FREE_CYCLE_CENTS) -> dict:
    """Apply only scoped non-secret settings and one read-only egress directory bind."""
    if directory is None:
        return base
    result = deepcopy(base)
    services = result["services"]
    if result["name"] != "threaddock-protected" or set(services) != {
        "bot",
        "preview",
        "media",
        "egress",
        "caddy",
        "backup",
    }:
        raise ValueError("Apify requires the protected public-worker layout")
    egress, media = services["egress"], services["media"]
    if (
        services["bot"]["environment"]["MEDIA_MODE"] != "isolated"
        or egress["user"] != EGRESS_USER
        or media["network_mode"] != "none"
        or media["environment"]["MEDIA_EGRESS_SOCKET"] != f"{GATEWAY_PATH}/connect.sock"
        or not gateway_mount(egress, read_only=False)
        or not gateway_mount(media, read_only=True)
        or any(key in service.get("environment", {}) for service in services.values() for key in ROLE_ENV)
        or any(
            mount.get("source") == str(directory) or mount["target"] == SECRET_MOUNT
            for service in services.values()
            for mount in service.get("volumes", [])
        )
    ):
        raise ValueError("Unexpected Apify socket or credential boundary")
    media["environment"]["MEDIA_APIFY_SOCKET"] = str(APIFY_SOCKET)
    egress.setdefault("environment", {})["APIFY_API_TOKEN_FILE"] = TOKEN_MOUNT
    if type(monthly_cap_cents) is not int or not 0 <= monthly_cap_cents <= 10**9:
        raise ValueError("Invalid Apify monthly cap")
    # Omit the historic default so existing release labels still match.
    if monthly_cap_cents != FREE_CYCLE_CENTS:
        egress["environment"][CAP_ENV] = str(monthly_cap_cents)
    egress["volumes"].append(
        {
            "type": "bind",
            "source": str(directory),
            "target": SECRET_MOUNT,
            "read_only": True,
            "bind": {"create_host_path": False},
        }
    )
    return result


def verify_live_mounts(model: dict, role: str, mounts: list[dict]) -> None:
    services = model["services"]
    expected = next((mount for mount in services["egress"].get("volumes", []) if mount["target"] == SECRET_MOUNT), None)
    if expected is None:
        return
    secret = [
        mount for mount in mounts if mount.get("Source") == expected["source"] or mount["Destination"] == SECRET_MOUNT
    ]
    match role:
        case "egress":
            if len(secret) != 1 or (
                secret[0]["Type"],
                secret[0]["Source"],
                secret[0]["Destination"],
                secret[0]["RW"],
            ) != ("bind", expected["source"], SECRET_MOUNT, False):
                raise ValueError("Unexpected live egress Apify bind")
        case _:
            if secret:
                raise ValueError("Unexpected Apify secret mount outside egress")
    if role in {"media", "egress"}:
        gateway = [mount for mount in mounts if mount["Destination"] == GATEWAY_PATH]
        if len(gateway) != 1 or (gateway[0]["Type"], gateway[0].get("Name"), gateway[0]["RW"]) != (
            "volume",
            model["volumes"]["gateway"]["name"],
            role == "egress",
        ):
            raise ValueError("Unexpected live Apify socket mount")
    if role == "bot":
        expected_core = next(mount for mount in services["bot"]["volumes"] if mount["target"] == "/app/.env")
        conf = [mount for mount in mounts if mount["Destination"] == "/app/.env"]
        if len(conf) != 1 or (conf[0]["Type"], conf[0]["Source"], conf[0]["RW"]) != (
            "bind",
            expected_core["source"],
            False,
        ):
            raise ValueError("Unexpected live Core configuration bind")


def validate_roundtrip(release: Path, model: dict, docker) -> None:
    raw = docker(
        "compose",
        "--project-directory",
        str(release),
        "--env-file",
        os.devnull,
        "-p",
        model["name"],
        "-f",
        "-",
        "--profile",
        "isolated",
        "--profile",
        "backup",
        "config",
        "--format",
        "json",
        data=json.dumps(model).encode(),
    )
    observed = json.loads(raw, object_pairs_hook=_unique)
    for mount in observed.get("services", {}).get("egress", {}).get("volumes", []):
        # Older Compose omits this false option on a long-syntax bind.
        if mount.get("target") == SECRET_MOUNT and mount.get("bind") == {}:
            mount["bind"] = {"create_host_path": False}
    from scripts.isolated_production_render import TARGET

    for mount in observed.get("services", {}).get("media", {}).get("volumes", []):
        if mount.get("target") == TARGET and mount.get("bind") == {}:
            mount["bind"] = {"create_host_path": False}
    check_authorized_roundtrip(observed, model)
