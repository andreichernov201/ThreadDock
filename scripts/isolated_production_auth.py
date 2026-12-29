"""Add the explicitly approved authorized worker to a verified protected Compose model."""

import re
import stat
from copy import deepcopy
from pathlib import Path

from scripts.isolated_production_edge import check_production_edge, require

COOKIES = "/run/secrets/cookies.txt"
AUTH_SOCKET = "/run/media-auth/authorized.sock"
AUTH_GATEWAY = "/run/egress-auth"


def check_cookie_file(path: Path) -> None:
    """Check mount metadata only; never open or copy cookie contents."""
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise ValueError("Unsafe authorized worker cookie path")
        info = path.lstat()
    except OSError:
        raise ValueError("Authorized worker cookie file unavailable") from None
    if not (
        stat.S_ISREG(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o400
        and (info.st_uid, info.st_gid, info.st_nlink) == (10002, 10001, 1)
        and info.st_size > 0
    ):
        raise ValueError("Invalid authorized worker cookie metadata")


def authorized_model(
    model: dict,
    protected: dict,
    *,
    domain: str,
    caddy_sha256: str,
    caddyfile: Path,
    cookies: Path,
    epoch: str,
    owners: frozenset[int],
) -> dict:
    """The caller must explicitly approve authorization and verify image provenance first."""
    check_production_edge(model, protected, domain=domain, caddy_sha256=caddy_sha256, caddyfile=caddyfile)
    require(bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", epoch)))
    require(bool(owners) and all(type(owner) is int and 0 < owner < 2**63 for owner in owners))
    require(not any(ch in str(cookies) for ch in "$\r\n"))
    check_cookie_file(cookies)

    result = deepcopy(model)
    project = result["name"]
    services = result["services"]
    gateway, core, public = (services[role] for role in ("egress", "bot", "media"))
    require(str(cookies) not in {mount["source"] for mount in core["volumes"]})
    core["environment"].update(
        {
            "MEDIA_AUTH_SOCKET": AUTH_SOCKET,
            "MEDIA_AUTH_PROFILE": epoch,
            "COOKIES_ALLOWED_USER_IDS": ",".join(str(owner) for owner in sorted(owners)),
            # One request across both download workers on the small VPS.
            "MEDIA_SHARED_SLOTS": "1",
        }
    )

    def volume(source: str, target: str, *, read_only: bool = False) -> dict:
        return {
            "type": "volume",
            "source": source,
            "target": target,
            "volume": {},
            **({"read_only": True} if read_only else {}),
        }

    def ipc_volume(name: str, uid: int) -> dict:
        return {
            "name": f"{project}_{name}",
            "driver": "local",
            "driver_opts": {
                "type": "tmpfs",
                "device": "tmpfs",
                "o": f"size=1m,nr_inodes=32,uid={uid},gid=10001,mode=0750,nosuid,nodev,noexec",
            },
        }

    result["volumes"].update(
        {"authorized-ipc": ipc_volume("authorized-ipc", 10002), "auth-gateway": ipc_volume("auth-gateway", 10003)}
    )
    core["volumes"].append(volume("authorized-ipc", "/run/media-auth", read_only=True))
    core["depends_on"]["media-auth"] = {"condition": "service_healthy", "required": True}
    gateway.setdefault("environment", {})["ENABLE_AUTH_GATEWAY"] = "1"
    gateway["volumes"].append(volume("auth-gateway", AUTH_GATEWAY))
    gateway["healthcheck"]["test"] = [
        "CMD",
        "python",
        "-B",
        "-c",
        "import socket; [socket.socket(socket.AF_UNIX).connect('/run/'+p+'/connect.sock') "
        "for p in ('egress','egress-auth')]",
    ]
    # The pair shares the existing 832 MiB envelope; this is a limit, not a workload result.
    require(int(public["mem_limit"]) == int(public["memswap_limit"]) == 832 * 1024**2)
    public["mem_limit"] = public["memswap_limit"] = str(416 * 1024**2)
    public["environment"]["MEDIA_SLOTS"] = "1"
    worker = deepcopy(public)
    worker["command"] = ["--socket", AUTH_SOCKET, "--authorized"]
    worker["healthcheck"]["test"] = ["CMD", "python", "-m", "worker", *worker["command"], "--check"]
    worker["environment"].update(
        {
            "MEDIA_AUTH_PROFILE": epoch,
            "WORKER_COOKIES_FILE": COOKIES,
        }
    )
    # The authorized socket is mounted at the same restricted gateway location
    # expected by the worker, never alongside the unrestricted public socket.
    worker["volumes"] = [
        volume("auth-gateway", "/run/egress", read_only=True),
        volume("authorized-ipc", "/run/media-auth"),
        {
            "type": "bind",
            "source": str(cookies),
            "target": COOKIES,
            "read_only": True,
            "bind": {"create_host_path": False},
        },
    ]
    services["media-auth"] = worker
    return result


def check_authorized_roundtrip(rendered: dict, expected: dict) -> None:
    """Reject changes after rendering the generated model with a clean environment."""
    result = deepcopy(rendered)
    mounts = result.get("services", {}).get("media-auth", {}).get("volumes", [])
    for mount in mounts:
        # Compose 2.40 omits this false option; Compose 5 retains it.
        if mount.get("target") == COOKIES and mount.get("bind") == {}:
            mount["bind"] = {"create_host_path": False}
    require(result == expected)
