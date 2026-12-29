"""Check the first-start Compose model without touching Docker or enabling writers."""

import re
from copy import deepcopy
from pathlib import Path

PRODUCTION_OVERLAY = "compose.isolated-production.yaml"
CERT_VOLUMES = {"caddy-data": "threaddock_caddy-data", "caddy-config": "threaddock_caddy-config"}
ARCHIVE_INGRESS = "archive-ingress"
EDGE_OUTBOUND = "edge-outbound"


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("Isolated production Compose policy refused")


def add_egress_ipv6(model: dict) -> None:
    network = "instagram-v6"
    require(network not in model["networks"])
    require(model["services"]["egress"]["networks"] == {"outbound": None})
    model["services"]["egress"]["networks"][network] = {}
    model["networks"][network] = {
        "name": f"{model['name']}_{network}",
        "enable_ipv4": False,
        "enable_ipv6": True,
        "driver_opts": {"com.docker.network.bridge.enable_icc": "false"},
        "ipam": {},
    }


def check_production_edge(model: dict, protected: dict, *, domain: str, caddy_sha256: str, caddyfile: Path) -> None:
    """Compare with the already verified protected model rendered for the same project."""
    require(caddyfile.is_file() and not caddyfile.is_symlink())
    require(bool(re.fullmatch(r"[a-f0-9]{64}", caddy_sha256)))
    require(
        len(domain) <= 253
        and bool(
            re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", domain)
        )
    )
    require(set(protected["services"]) == {"bot", "preview", "media", "egress", "backup"})
    require(all(service.get("restart") == "no" for service in protected["services"].values()))

    expected = deepcopy(protected)
    if "instagram-v6" in model["networks"]:
        add_egress_ipv6(expected)
    project = expected["name"]
    # Preserve the entire verified Core, worker and Backup definitions, except for routing.
    bot = expected["services"]["bot"]
    bot.pop("ports", None)
    bot["networks"][ARCHIVE_INGRESS] = {}
    expected["networks"].update(
        {
            ARCHIVE_INGRESS: {"name": f"{project}_{ARCHIVE_INGRESS}", "internal": True, "ipam": {}},
            EDGE_OUTBOUND: {"name": f"{project}_{EDGE_OUTBOUND}", "ipam": {}},
        }
    )
    expected["volumes"].update({role: {"name": name, "external": True} for role, name in CERT_VOLUMES.items()})
    expected["services"]["caddy"] = {
        "profiles": ["isolated"],
        "restart": "no",
        "cap_add": ["NET_BIND_SERVICE"],
        "cap_drop": ["ALL"],
        "command": None,
        "entrypoint": None,
        "environment": {"ARCHIVE_DOMAIN": domain},
        "image": f"docker.io/library/caddy@sha256:{caddy_sha256}",
        "init": True,
        "logging": {"driver": "local", "options": {"max-file": "2", "max-size": "2m"}},
        "mem_limit": str(64 * 1024**2),
        "memswap_limit": str(64 * 1024**2),
        "networks": {ARCHIVE_INGRESS: None, EDGE_OUTBOUND: None},
        "pids_limit": 64,
        "platform": "linux/amd64",
        "pull_policy": "never",
        "read_only": True,
        "security_opt": ["no-new-privileges:true"],
        "volumes": [
            {
                "type": "bind",
                "source": str(caddyfile.absolute()),
                "target": "/etc/caddy/Caddyfile",
                "read_only": True,
                "bind": {"create_host_path": False},
            },
            *(
                {"type": "volume", "source": role, "target": target, "volume": {"nocopy": True}}
                for role, target in (("caddy-data", "/data"), ("caddy-config", "/config"))
            ),
        ],
        "depends_on": {"bot": {"condition": "service_healthy", "required": True}},
        "ports": [
            {"mode": "ingress", "target": port, "published": str(port), "protocol": protocol}
            for port, protocol in ((80, "tcp"), (443, "tcp"), (443, "udp"))
        ],
    }
    # Reordering these declarations is harmless, but changing any pin or adding an
    # authorized worker, credential, port, mount, privilege or restart policy is not.
    candidate = deepcopy(model)
    original = candidate["services"].get("caddy")
    require(isinstance(original, dict))
    for key, sort_key in (("volumes", "target"), ("ports", "protocol")):
        require(isinstance(original.get(key), list))
        original[key].sort(key=lambda entry: (entry[sort_key], entry["target"]))
        expected["services"]["caddy"][key].sort(key=lambda entry: (entry[sort_key], entry["target"]))
    # Compose 2.40 omits this false option; Compose 5 retains it.
    for mount in original["volumes"]:
        if mount["target"] == "/etc/caddy/Caddyfile" and mount.get("bind") == {}:
            mount["bind"] = {"create_host_path": False}
    require(candidate == expected)
