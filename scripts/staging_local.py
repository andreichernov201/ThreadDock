"""Run a disposable offline ThreadDock probe on CachyOS or a hosted CI runner."""

import argparse
import hashlib
import json
import os
import platform
import re
import secrets
import subprocess
from pathlib import Path

from scripts.deployment_profiles import PROFILES

ROOT = Path(__file__).resolve().parents[1]
DOCKER = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "DOCKER_CONFIG": "/nonexistent"}
WORKER = ("__init__.py", "__main__.py", "server.py", "settings.py")
CHECK = (
    "config.py",
    "services/media_ipc.py",
    "services/pipeline.py",
    "services/local_media.py",
    "services/media_stages.py",
    "services/processes.py",
    "scripts/benchmark_archive_ipc.py",
)
BOOT = """
import hashlib, json, os, pathlib, signal, sys
signal.alarm(150)
if os.geteuid() != 10001 or not pathlib.Path('/.dockerenv').exists():
    raise SystemExit(2)
data = json.load(sys.stdin)
for name, digest in data['check'].items():
    if hashlib.sha256(pathlib.Path('/app', name).read_bytes()).hexdigest() != digest:
        raise SystemExit(3)
root = pathlib.Path('/tmp/stand')
root.mkdir(mode=0o700)
(root / 'worker').mkdir()
for name, source in data['worker'].items():
    (root / 'worker' / name).write_text(source, encoding='utf-8')
(root / 'probe.py').write_text(data['probe'], encoding='utf-8')
sys.path.insert(0, str(root))
from probe import run
print(json.dumps(run(root, data['profile'], data['nvenc']), sort_keys=True))
"""


def regular(path: Path) -> bytes:
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Require regular staging sources")
    return path.read_bytes()


def payload(profile, nvenc):
    return json.dumps(
        {
            "worker": {name: regular(ROOT / "worker" / name).decode() for name in WORKER},
            "probe": regular(ROOT / "scripts/staging_probe.py").decode(),
            "check": {name: hashlib.sha256(regular(ROOT / name)).hexdigest() for name in CHECK},
            "profile": profile,
            "nvenc": nvenc,
        }
    )


def docker(*args, **kwargs):
    return subprocess.run(
        [*DOCKER, *args], env=ENV, capture_output=True, text=True, timeout=kwargs.pop("timeout", 15), **kwargs
    )


def check_local_image(image, *, hosted_ci=False):
    if platform.system() != "Linux" or os.geteuid() == 0:
        raise RuntimeError("Use a non-root Linux staging operator")
    if hosted_ci:
        if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted":
            raise RuntimeError("Hosted cgroup probe requires a GitHub-hosted CI runner")
    elif platform.freedesktop_os_release().get("ID") != "cachyos":
        raise RuntimeError("Use the authorized CachyOS stand")
    if not re.fullmatch("sha256:[a-f0-9]{64}", image):
        raise ValueError("Expected an immutable local image ID")
    inspected = docker("image", "inspect", "--format={{json .Config.Volumes}}", image)
    if inspected.returncode or inspected.stdout.strip() not in ("null", "{}"):
        raise RuntimeError("Need a verified preloaded image without automatic volumes")


def cleanup(token, label):
    # Never enumerate unrelated containers or remove by a non-unique service name.
    found = docker("ps", "--all", "--quiet", "--no-trunc", "--filter", "label=" + label, "--filter", f"name=^/{token}$")
    identifier = found.stdout.strip()
    if found.returncode or (
        identifier
        and (
            not re.fullmatch("[a-f0-9]{64}", identifier) or docker("container", "rm", "--force", identifier).returncode
        )
    ):
        raise RuntimeError(f"Check cleanup for synthetic project {token}")


def launch(profile, image, nvenc, *, hosted_ci=False):
    if hosted_ci and (profile not in {"small", "medium"} or nvenc):
        raise ValueError("Hosted CI is limited to the small and medium CPU profiles")
    check_local_image(image, hosted_ci=hosted_ci)
    token = "tdstage" + secrets.token_hex(12)
    label = "org.threaddock.staging=" + token
    limits = PROFILES[profile]
    args = [
        "run",
        "--rm",
        "--interactive",
        "--pull=never",
        "--init",
        "--no-healthcheck",
        "--name",
        token,
        "--label",
        label,
        "--label",
        "com.docker.compose.project=" + token,
        "--user=10001:10001",
        "--read-only",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        "--network=none",
        "--cgroupns=private",
        "--pids-limit=192",
        "--workdir=/app",
        "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777",
        "--env=HOME=/tmp",
        f"--cpus={limits.cores}",
        f"--memory={limits.ram_mib}m",
        f"--memory-swap={limits.ram_mib}m",
        "--entrypoint=/opt/venv/bin/python",
    ]
    if nvenc:
        args += ["--gpus=device=0", "--env=NVIDIA_DRIVER_CAPABILITIES=video,compute,utility"]
    data = payload(profile, nvenc)
    try:
        result = docker(*args, image, "-B", "-c", BOOT, input=data, timeout=180)
        if result.returncode:
            raise RuntimeError(f"{profile}: failed offline probe (exit {result.returncode}); no acceptance")
        report = json.loads(result.stdout)
        if report["profile"] != profile or report["nvenc"] is not nvenc:
            raise ValueError("Unexpected probe report")
        return report
    finally:
        cleanup(token, label)


def nvenc_worker(image, device):
    if type(device) is not int or not 0 <= device <= 15:
        raise ValueError("Invalid NVIDIA GPU index")
    check_local_image(image)
    token = "tdnvenc" + secrets.token_hex(12)
    label = "org.threaddock.staging=" + token
    try:
        process = docker(
            "run",
            "--rm",
            "--pull=never",
            "--no-healthcheck",
            "--name",
            token,
            "--label",
            label,
            "--user=10002:10001",
            "--read-only",
            "--security-opt=no-new-privileges",
            "--cap-drop=ALL",
            "--network=none",
            "--pids-limit=64",
            "--cpus=1",
            "--memory=1g",
            "--memory-swap=1g",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=32m,mode=1777",
            "--env=HOME=/tmp",
            f"--gpus=device={device}",
            "--env=NVIDIA_DRIVER_CAPABILITIES=video,compute,utility",
            "--entrypoint=ffmpeg",
            image,
            "-nostdin",
            "-v",
            "error",
            "-nostats",
            "-progress",
            "pipe:1",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=640x360:r=24:d=1",
            "-an",
            "-frames:v",
            "24",
            "-threads",
            "1",
            "-c:v",
            "h264_nvenc",
            "-f",
            "null",
            "-",
            timeout=30,
        )
        report = dict(row.split("=", 1) for row in process.stdout.splitlines() if "=" in row)
        if process.returncode or report.get("progress") != "end" or report.get("frame", "").strip() != "24":
            raise RuntimeError("NVENC did not finish 24 synthetic frames on the requested device")
        return {"gpu_index": device, "frames": 24, "encoder": "h264_nvenc", "image_id": image}
    finally:
        cleanup(token, label)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=["all", *PROFILES], default="all")
    parser.add_argument("--run", action="store_true", help="Run instead of printing the plan")
    parser.add_argument("--image-id", default="", help="Trusted local bot image ID, not a registry tag")
    parser.add_argument("--nvenc", action="store_true", help="Opt in to one synthetic encode on GPU 0 per profile")
    parser.add_argument("--nvenc-worker-id", help="Run only the NVENC probe against a trusted minimal worker image ID")
    parser.add_argument("--gpu-device", type=int, help="NVIDIA index for --nvenc-worker-id (default: 0)")
    parser.add_argument("--github-hosted-ci", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.github_hosted_ci and (
        not args.run or args.profile not in {"small", "medium"} or args.nvenc or args.nvenc_worker_id is not None
    ):
        parser.error("Hosted CI requires one explicit small or medium CPU run")
    if args.nvenc_worker_id is not None:
        if args.run or args.nvenc or args.image_id or args.profile != "all":
            parser.error("--nvenc-worker-id is a standalone probe")
        try:
            print(json.dumps(nvenc_worker(args.nvenc_worker_id, args.gpu_device or 0), sort_keys=True))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            parser.exit(1, f"{error if isinstance(error, RuntimeError) else type(error).__name__}\n")
        return
    if args.gpu_device is not None:
        parser.error("--gpu-device requires --nvenc-worker-id")
    if args.run and not re.fullmatch("sha256:[a-f0-9]{64}", args.image_id):
        parser.error("--run requires --image-id sha256:<64 lowercase hex characters>")
    for name in PROFILES if args.profile == "all" else [args.profile]:
        if not args.run:
            limits = PROFILES[name]
            print(json.dumps(dict(plan=name, cores=limits.cores, ram_mib=limits.ram_mib, nvenc=args.nvenc)))
            continue
        try:
            report = launch(name, args.image_id, args.nvenc, hosted_ci=args.github_hosted_ci)
            print(json.dumps(report, sort_keys=True), flush=True)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            parser.exit(1, f"{error if isinstance(error, RuntimeError) else type(error).__name__}\n")


if __name__ == "__main__":
    main()
