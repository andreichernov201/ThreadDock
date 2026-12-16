"""Expose only two volatile sockets to the optional public Cobalt project."""

from copy import deepcopy

from scripts.isolated_release import require
from services.cobalt_wire import COBALT_EGRESS_SOCKET, COBALT_RELAY_SOCKET

SOCKET_OPTIONS = "size=1m,nr_inodes=32,uid=10003,gid=10001,mode=0750,nosuid,nodev,noexec"


def cobalt_sockets(model: dict) -> dict:
    require(model["name"] == "threaddock-protected")
    result = deepcopy(model)
    for role, name, target, env, value, read_only in (
        ("egress", "cobalt-egress", str(COBALT_EGRESS_SOCKET.parent), "ENABLE_COBALT_EGRESS", "1", False),
        ("media", "cobalt-api", str(COBALT_RELAY_SOCKET.parent), "MEDIA_COBALT_SOCKET", str(COBALT_RELAY_SOCKET), True),
    ):
        service = result["services"][role]
        require(name not in result["volumes"])
        require(env not in service.get("environment", {}))
        require(all(mount["target"] != target for mount in service["volumes"]))
        result["volumes"][name] = {
            "name": f"threaddock-protected_{name}",
            "driver": "local",
            "driver_opts": {"type": "tmpfs", "device": "tmpfs", "o": SOCKET_OPTIONS},
        }
        service.setdefault("environment", {})[env] = value
        service["volumes"].append(
            {
                "type": "volume",
                "source": name,
                "target": target,
                "volume": {},
                **({"read_only": True} if read_only else {}),
            }
        )
    # No dependency on Cobalt in the core writer project.
    return result
