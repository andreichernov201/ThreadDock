"""One optional, fixed public-worker socket. No other service sees the bridge."""

import os
import re
import stat
from copy import deepcopy
from pathlib import Path

from scripts.begin_protected_release import _file

SOURCE = Path("/run/threaddock-render-bridge")
TARGET = "/run/render-node"
CONFIG = "render-node-mbps"
COMMAND = ["--socket", "/run/media/public.sock", "--diagnostics"]
MOUNT = {"type": "bind", "source": str(SOURCE), "target": TARGET, "bind": {"create_host_path": False}}


def speed(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", value) or int(value) > 1000:
        raise ValueError("Expected render-node link speed in Mbit/s")
    return int(value)


def configured(protected):
    path = protected / CONFIG
    if not os.path.lexists(path):
        return 0
    return speed(_file(path, 8).decode("ascii").removesuffix("\n"))


def from_running(command):
    if isinstance(command, list) and "--render-mbps" in command:
        if len(command) != len(COMMAND) + 2 or command[:-2] != COMMAND or command[-2] != "--render-mbps":
            raise ValueError("Unexpected running render bridge")
        return speed(command[-1])
    return 0


def runtime_model(base, mbps):
    if not mbps:
        return base
    speed(str(mbps))
    result = deepcopy(base)
    public = result["services"]["media"]
    if (
        public.get("user") != "10002:10001"
        or public.get("network_mode") != "none"
        or public.get("command") != COMMAND
        or not public.get("read_only")
        or result["services"]["bot"]["environment"].get("MEDIA_MODE") != "isolated"
        or any(
            m.get("target") == TARGET or m.get("source") == str(SOURCE)
            for s in result["services"].values()
            for m in s.get("volumes", [])
        )
    ):
        raise ValueError("Expected isolated public worker")
    public["command"] = [*COMMAND, "--render-mbps", str(mbps)]
    public["volumes"].append(dict(MOUNT))
    return result


def check_directory(path=SOURCE):
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode)
        or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (10002, 35062, 0o2750)
    ):
        raise ValueError("Invalid public render bridge directory")


def live_mount(model, service, mounts):
    expected = service == "media" and (MOUNT in model["services"][service].get("volumes", []))
    matches = [m for m in mounts if m.get("Destination") == TARGET or m.get("Source") == str(SOURCE)]
    if not expected and not matches:
        return
    if not (
        expected
        and len(matches) == 1
        and matches[0].get("Type") == "bind"
        and matches[0].get("Source") == str(SOURCE)
        and matches[0].get("Destination") == TARGET
        and matches[0].get("RW") is True
    ):
        raise ValueError("Unexpected render bridge mount")
