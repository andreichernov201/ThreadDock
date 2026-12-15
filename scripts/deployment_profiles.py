"""Generate an isolated Compose model without reading operator environment files."""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = "ghcr.io/andreichernov201/threaddock"
IMAGES = {
    "bot": REGISTRY,
    "media": REGISTRY + "/media-worker",
    "egress": REGISTRY + "/egress",
    "caddy": "docker.io/library/caddy",
}
SCRATCH = Path("/srv/threaddock-scratch")
CGROUP = Path("/sys/fs/cgroup/threaddock.slice")
MIB = 1024**2


@dataclass(frozen=True)
class Profile:
    cores: int
    ram_mib: int
    slots: int
    compute: int
    threads: int
    scratch_mib: int
    input_mib: int = 500
    output_mb: int = 49
    duration: int = 7200

    def limits(self, authorized: bool) -> dict[str, int]:
        if any(type(n) is not int or n <= 0 for n in vars(self).values()):
            raise ValueError("Positive integer limits required")
        if not (self.compute <= self.slots <= 16 and self.threads <= 16 and self.compute * self.threads <= self.cores):
            raise ValueError("Invalid process budget")
        if self.ram_mib < 2048 or self.output_mb > 2000 or self.duration > 10**9 or self.input_mib > 2**20:
            raise ValueError("Invalid memory or media budget")
        if self.scratch_mib < self.slots * (3 * self.input_mib + 2 * self.output_mb) + 256:
            raise ValueError("Scratch space too small")
        budget = self.ram_mib * 3 // 4
        core = min(1536, self.ram_mib * 3 // 16)
        gateway = min(256, self.ram_mib // 32)
        worker = (budget - core - 2 * gateway - 192) // (2 if authorized else 1)
        if worker < 160 + 256 * self.slots:
            raise ValueError("Insufficient worker memory")
        return {
            "preview": 192,
            "bot": core,
            "egress": gateway,
            "caddy": gateway,
            "media": worker,
            **({"media-auth": worker} if authorized else {}),
        }


PROFILES = {
    "small": Profile(1, 2048, 1, 1, 1, 2048),
    "medium": Profile(2, 4096, 2, 1, 2, 4096),
    "nas": Profile(8, 16384, 4, 2, 4, 8192),
}


def compose_model(authorized: bool) -> dict:
    """Resolve merges via Compose on copied templates with synthetic interpolation values."""
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        args = ["docker", "compose", "-p", "tdfixture", "--profile", "web"]
        files = [Path("compose.production.yaml"), Path("ops/compose/compose.isolated.yaml")]
        if authorized:
            files.append(Path("ops/compose/compose.authorized.yaml"))
        for name in files:
            shutil.copyfile(ROOT / name, directory / name.name)
            args.extend(["-f", name.name])
        (directory / ".env").touch()
        env = {
            "PATH": os.environ["PATH"],
            "THREDDOCK_IMAGE": "example.invalid/fixture",
            "MEDIA_AUTH_PROFILE": "fixture",
            "COOKIES_ALLOWED_USER_IDS": "1",
            "WORKER_COOKIE_PATH": "/fixture",
        }
        config = subprocess.run(
            [*args, "config", "--format", "json", "--no-path-resolution", "--no-env-resolution"],
            env=env,
            cwd=directory,
            capture_output=True,
            check=True,
            timeout=30,
        )
        model = json.loads(config.stdout)
        model.pop("name", None)
        for group in ("volumes", "networks"):
            for resource in model.get(group, {}).values():
                resource.pop("name", None)
        return model


def configure(model: dict, profile: Profile, digests: dict[str, str], authorized: bool) -> dict:
    if set(digests) != set(IMAGES) or not all(re.fullmatch("sha256:[a-f0-9]{64}", v) for v in digests.values()):
        raise ValueError("Provide immutable image digests")
    services = model["services"]
    limits = profile.limits(authorized)
    if set(services) != set(limits):
        raise ValueError("Unexpected services")
    shared = {
        "MEDIA_SLOTS": profile.slots,
        "MEDIA_COMPUTE_PROCESSES": profile.compute,
        "MEDIA_THREADS": profile.threads,
        "DOWNLOAD_NETWORK_PROCESSES": profile.slots,
        "MAX_DOWNLOAD_MB": profile.input_mib,
        "MAX_UPLOAD_MB": profile.output_mb,
        "MAX_DURATION_SECONDS": profile.duration,
    }
    gateway = services["egress"]
    expected_mounts = {"/run/egress": "gateway"}
    if authorized:
        expected_mounts["/run/egress-auth"] = "auth-gateway"
    mounts = gateway.get("volumes", [])
    if (
        len(mounts) != len(expected_mounts)
        or any(v.get("type") != "volume" or expected_mounts.get(v["target"]) != v["source"] for v in mounts)
        or (gateway.get("environment", {}).get("ENABLE_AUTH_GATEWAY") == "1") != authorized
    ):
        raise ValueError("Invalid gateway separation")
    for name, service in services.items():
        role = "media" if name in {"preview", "media-auth"} else name
        service.pop("build", None)
        service.pop("cpus", None)
        service.update(
            image=IMAGES[role] + "@" + digests[role],
            cpu_shares={"bot": 2048, "egress": 768, "media": 512, "caddy": 768}[role],
            mem_limit=f"{limits[name]}m",
            memswap_limit=f"{limits[name]}m",
            pids_limit=96 + 32 * profile.slots if role == "media" else 128,
        )
        if name == "preview":
            if (
                service.get("network_mode") != "none"
                or not service.get("read_only")
                or service.get("cap_drop") != ["ALL"]
                or not service.get("tmpfs")
                or service.get("privileged")
                or any(v.get("type") != "volume" for v in service["volumes"])
                or "env_file" in service
                or service.get("environment") != {"MAX_DOWNLOAD_MB": "64"}
                or [(v["source"], v["target"]) for v in service["volumes"]] != [("offline-ipc", "/run/preview")]
            ):
                raise ValueError("Unsafe preview template")
            service.update(cpu_shares=256, pids_limit=48)
            continue
        if name == "bot":
            service.update(mem_reservation=f"{limits[name] * 2 // 3}m", env_file=[".env"])
            service["environment"]["DOWNLOAD_WORKERS"] = str(max(2, profile.slots))
            if authorized:
                service["environment"]["COOKIES_ALLOWED_USER_IDS"] = (
                    "${COOKIES_ALLOWED_USER_IDS:?Specify trusted owners}"
                )
        if name == "caddy":
            service["environment"]["ARCHIVE_DOMAIN"] = "${ARCHIVE_DOMAIN:-}"
        if role in {"media", "bot"}:
            service["environment"].update({key: str(value) for key, value in shared.items()})
            if authorized and name != "media":
                service["environment"]["MEDIA_AUTH_PROFILE"] = "${MEDIA_AUTH_PROFILE:?Specify credential epoch}"
        if role == "media":
            if service.get("network_mode") != "none" or "env_file" in service or not service["read_only"]:
                raise ValueError("Unsafe worker template")
            expected = {"/run/egress": "gateway"}
            if name == "media-auth":
                expected["/run/egress"] = "auth-gateway"
                expected["/run/media-auth"] = "authorized-ipc"
                expected["/run/secrets/cookies.txt"] = "/fixture"
            else:
                expected["/run/media"] = "public-ipc"
            if len(service["volumes"]) != len(expected) or any(
                expected.get(v["target"]) != v["source"]
                or (v["target"] in {"/run/egress", "/run/secrets/cookies.txt"} and not v.get("read_only"))
                for v in service["volumes"]
            ):
                raise ValueError("Unexpected worker mounts")
            service.pop("tmpfs", None)
            if name == "media-auth":
                cookie = next(v for v in service["volumes"] if v["target"] == "/run/secrets/cookies.txt")
                cookie["bind"] = {"create_host_path": False}
                cookie["source"] = "${WORKER_COOKIE_PATH:?Specify dedicated cookie file}"
            service["volumes"].append(
                {
                    "type": "bind",
                    "source": str(SCRATCH / name / "jobs"),
                    "target": "/tmp",
                    "bind": {"create_host_path": False},
                }
            )
    return model


def check_scratch(name: str, capacity_mib: int) -> None:
    mount = SCRATCH / name
    jobs = mount / "jobs"
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not any(row.split()[4] == str(mount) and row.split(" - ")[1].split()[0] in {"ext4", "xfs"} for row in mounts):
        raise ValueError("Require a dedicated ext4 or XFS filesystem")
    info = jobs.lstat()
    fs = os.statvfs(jobs)
    flags = os.ST_NOSUID | os.ST_NOEXEC | os.ST_NODEV
    capacity = capacity_mib * 1024**2
    if not (
        jobs.resolve(strict=True) == jobs
        and mount.is_mount()
        and jobs.stat().st_dev == mount.stat().st_dev
        and fs.f_flag & flags == flags
        and fs.f_blocks * fs.f_frsize <= capacity
        and fs.f_bavail * fs.f_frsize >= capacity * 9 // 10
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == 10002
        and stat.S_IMODE(info.st_mode) == 0o700
    ):
        raise ValueError("Require a bounded private worker filesystem")


def check_shared_slices(profile: Profile) -> None:
    """Check prepared cgroup v2 limits before allowing overlapping worker caps."""
    limits = profile.limits(True)
    total = profile.ram_mib * 3 // 4
    pool = limits["media"] + limits["media-auth"]
    low = limits["bot"] * 2 // 3
    expected = {
        CGROUP: {"memory.low": low * MIB, "memory.high": (total * 11 // 12) * MIB, "memory.max": total * MIB},
        CGROUP / "threaddock-core.slice": {
            "memory.low": low * MIB,
            "memory.max": limits["bot"] * MIB,
            "cpu.weight": 200,
        },
        CGROUP / "threaddock-media.slice": {
            "memory.high": (pool * 7 // 8) * MIB,
            "memory.max": pool * MIB,
            "cpu.weight": 100,
        },
    }
    for directory, settings in expected.items():
        controllers = (directory / "cgroup.subtree_control").read_text(encoding="ascii").split()
        if not {"cpu", "memory", "pids"}.issubset(controllers):
            raise ValueError(f"{directory}: require cpu, memory and pids child controllers")
        for key, value in settings.items():
            path = directory / key
            if path.read_text(encoding="ascii").strip() != str(value):
                raise ValueError(f"{path}: expected {value}")


def configure_shared_media(model: dict, profile: Profile) -> None:
    check_shared_slices(profile)
    share = profile.limits(True)["media"]
    cap = f"{share + share // 2}m"
    for name, service in model["services"].items():
        if name in {"media", "media-auth"}:
            service.update(cgroup_parent="threaddock-media.slice", mem_limit=cap, memswap_limit=cap)
        else:
            service["cgroup_parent"] = "threaddock-core.slice" if name == "bot" else "threaddock.slice"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=[*PROFILES, "custom"])
    parser.add_argument("--custom", type=json.loads)
    parser.add_argument("--authorized", action="store_true")
    parser.add_argument("--systemd", action="store_true", help="Use prepared systemd slices")
    parser.add_argument("--shared-media", action="store_true", help="Rehearse borrowing under a verified media slice")
    for role in IMAGES:
        parser.add_argument("--" + role, required=True)
    args = parser.parse_args()
    if (args.profile == "custom") != (args.custom is not None):
        parser.error("Provide --custom only with the custom profile")
    if args.shared_media and not (args.authorized and args.systemd):
        parser.error("--shared-media requires --authorized and --systemd")
    profile = Profile(**args.custom) if args.custom is not None else PROFILES[args.profile]
    model = configure(
        compose_model(args.authorized), profile, {role: getattr(args, role) for role in IMAGES}, args.authorized
    )
    for name in ("media", "media-auth"):
        if name in model["services"]:
            check_scratch(name, profile.scratch_mib)
    if args.shared_media:
        try:
            configure_shared_media(model, profile)
        except (OSError, ValueError) as error:
            parser.error(f"Shared media budget unavailable: {error}")
    elif args.systemd:
        for name, service in model["services"].items():
            service["cgroup_parent"] = "threaddock-core.slice" if name == "bot" else "threaddock-media.slice"
    print(json.dumps(model, indent=2))


if __name__ == "__main__":
    main()
