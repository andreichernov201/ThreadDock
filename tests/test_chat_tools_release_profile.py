import copy
import unittest

from scripts.chat_tools_release_profile import (
    COMMAND,
    IPC,
    MIB,
    SCRATCH,
    SOCKET,
    SOCKET_DIR,
    WORKER,
    check_memory,
    check_overlay,
)
from scripts.release_images import REGISTRY

DIGEST = "a" * 64


def model_fixture() -> tuple[dict, dict]:
    base = {
        "name": "fixture",
        "services": {
            name: {"mem_limit": str(cap * MIB), "memswap_limit": str(cap * MIB)}
            for name, cap in [("bot", 384), ("media", 832), ("preview", 192), ("egress", 64), ("caddy", 64)]
        },
        "volumes": {"candidate-data": {"name": "protected", "external": True}},
    }
    base["services"]["backup"] = {"profiles": ["backup"]}
    base["services"]["bot"].update(
        environment={"MEDIA_MODE": "isolated", "MEDIA_SHARED_SLOTS": "2", "STORAGE_MODE": "sqlcipher"},
        depends_on={},
        volumes=[{"type": "volume", "source": "candidate-data", "target": "/app/data", "volume": {"nocopy": True}}],
    )
    expanded = copy.deepcopy(base)
    bot = expanded["services"]["bot"]
    bot["environment"]["MEDIA_CHAT_TOOLS_SOCKET"] = SOCKET
    bot["depends_on"][WORKER] = {"condition": "service_healthy", "required": True}
    bot["volumes"].append(
        {"type": "volume", "source": IPC, "target": SOCKET_DIR, "read_only": True, "volume": {"nocopy": True}}
    )
    expanded["services"][WORKER] = {
        "profiles": ["isolated"],
        "image": f"{REGISTRY}/chat-tools-worker@sha256:{DIGEST}",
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
        "mem_limit": str(256 * MIB),
        "memswap_limit": str(256 * MIB),
        "environment": {
            "MEDIA_THREADS": "1",
            "MEDIA_SLOTS": "1",
            "MEDIA_COMPUTE_PROCESSES": "1",
            "MAX_DOWNLOAD_MB": "64",
            "MAX_UPLOAD_MB": "49",
        },
        "volumes": [
            {"type": "volume", "source": IPC, "target": SOCKET_DIR, "volume": {"nocopy": True}},
            {"type": "volume", "source": SCRATCH, "target": "/tmp", "volume": {"nocopy": True}},
        ],
        "healthcheck": {
            "test": ["CMD", "python", "-m", "worker", *COMMAND, "--check"],
            "interval": "20s",
            "timeout": "8s",
            "retries": 3,
        },
    }
    for name, opts in (
        (IPC, "size=1m,nr_inodes=32,uid=10002,gid=10001,mode=0750,nosuid,nodev,noexec,noswap"),
        (SCRATCH, "size=136m,uid=10002,gid=10001,mode=0700,nosuid,nodev,noexec,noswap"),
    ):
        expanded["volumes"][name] = {
            "name": f"fixture_{name}",
            "driver": "local",
            "driver_opts": {"type": "tmpfs", "device": "tmpfs", "o": opts},
        }
    return base, expanded


class ChatToolsReleaseProfileTests(unittest.TestCase):
    def test_only_exact_optional_worker_and_mounts_are_admitted(self):
        base, expanded = model_fixture()
        check_overlay(base, expanded, DIGEST)
        self.assertNotIn(WORKER, base["services"])
        self.assertEqual(expanded["services"][WORKER]["mem_limit"], str(256 * MIB))
        for key, value in {
            "network_mode": "host",
            "privileged": True,
            "image": "threaddock:chat-tools-worker",
            "environment": {"BOT_TOKEN": "fixture"},
            "mem_limit": 257 * MIB,
            "memswap_limit": 257 * MIB,
            "volumes": [{"source": "candidate-data", "target": "/db", "type": "volume"}],
        }.items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                bad = copy.deepcopy(expanded)
                bad["services"][WORKER][key] = value
                check_overlay(base, bad, DIGEST)
        expanded["services"][WORKER]["entrypoint"] = None  # Compose v5 inherited default
        check_overlay(base, expanded, DIGEST)
        for entrypoint in ([], "", ["python"], ["/bin/sh"]):
            with self.subTest(entrypoint=entrypoint), self.assertRaises(ValueError):
                bad = copy.deepcopy(expanded)
                bad["services"][WORKER]["entrypoint"] = entrypoint
                check_overlay(base, bad, DIGEST)
        expanded["services"][WORKER]["image"] = "threaddock:chat-tools-worker"
        check_overlay(base, expanded, DIGEST, ci=True)

    def test_switching_storage_or_reducing_other_caps_is_not_admitted(self):
        base, expanded = model_fixture()
        for change in (
            lambda model: model["volumes"]["candidate-data"].update(name="other-data"),
            lambda model: model["services"]["media"].update(mem_limit=str(576 * MIB)),
            lambda model: model["services"]["bot"]["environment"].update(MEDIA_SHARED_SLOTS="0"),
            lambda model: model["services"]["bot"]["volumes"][-1].update(read_only=False),
            lambda model: model["volumes"][SCRATCH]["driver_opts"].update(o="size=4g"),
        ):
            with self.assertRaises(ValueError):
                bad = copy.deepcopy(expanded)
                change(bad)
                check_overlay(base, bad, DIGEST)

    def test_live_sized_host_rejects_independent_worker_and_external_caps(self):
        _, expanded = model_fixture()
        for host in (1962, 2048, 2303):
            with self.subTest(host=host), self.assertRaisesRegex(ValueError, "at least 2304 MiB"):
                check_memory(expanded, host, 256)
        self.assertEqual(check_memory(expanded, 2304, 256), 2304)
        expanded["services"][WORKER]["memswap_limit"] = str(4096 * MIB)
        with self.assertRaisesRegex(ValueError, "no per-container swap"):
            check_memory(expanded, 4096, 256)
