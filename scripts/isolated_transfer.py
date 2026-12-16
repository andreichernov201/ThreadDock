"""Bind the scanned isolated image IDs, CycloneDX bytes and CI transport archive to one run.

These receipts only compare two jobs in the same workflow. They are NOT
registry digests, attestations, operator decisions or authorization to deploy.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import BinaryIO

from scripts.release_images import PLANS
from scripts.staging_local import DOCKER, ENV

PLAN = PLANS["isolated"]
TAGS = [f"threaddock:{spec[0]}" for spec in PLAN.values()]


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("Isolated transfer mismatch")


def fingerprint(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def image_pin() -> str:
    images = {}
    for role, (target, _, _, suffix) in PLAN.items():
        identity = subprocess.check_output(
            [*DOCKER, "image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}}", f"threaddock:{target}"],
            env=ENV,
            text=True,
            timeout=30,
        ).strip()
        require(bool(re.fullmatch("sha256:[0-9a-f]{64} linux/amd64", identity)))
        images[role] = [target, suffix, identity]
    require(len({image[-1] for image in images.values()}) == len(PLAN))
    return fingerprint(images)


def receipt(root: Path, commit: str, pin: str, stream: BinaryIO) -> str:
    require(bool(re.fullmatch("[0-9a-f]{64}", pin)))
    documents = {}
    for role, (target, *_) in PLAN.items():
        path = root / f"{target}.cdx.json"
        require(stat.S_ISREG(path.lstat().st_mode))
        raw = path.read_bytes()
        model = json.loads(raw)
        require(
            model["bomFormat"] == "CycloneDX" and isinstance(model["components"], list) and bool(model["components"])
        )
        documents[role] = hashlib.sha256(raw).hexdigest()
    info = os.fstat(stream.fileno())
    require(stat.S_ISREG(info.st_mode) and info.st_size > 0)
    checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    return fingerprint(
        {
            "schema": "threaddock.isolated-transfer.v1",
            "commit": commit,
            "run": os.environ["GITHUB_RUN_ID"],
            "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
            "image_pin": pin,
            "cyclonedx": documents,
            "archive": checksum,
        }
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("pin")
    commands.add_parser("seal").add_argument("pin")
    commands.add_parser("load").add_argument("proof")
    commands.add_parser("rehearse").add_argument("proof")
    args = parser.parse_args()
    try:
        require(sys.platform == "linux" and os.environ.get("GITHUB_ACTIONS") == "true")
        require(os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted")
        require(os.environ.get("GITHUB_EVENT_NAME") in {"pull_request", "workflow_dispatch"})
        commit = os.environ["GITHUB_SHA"]
        require(bool(re.fullmatch("[0-9a-f]{40}", commit)))
        require(subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=15).strip() == commit)
        if args.action == "pin":
            print(image_pin())
            return 0
        root = Path(os.environ["RUNNER_TEMP"])
        require(root.is_absolute())
        if args.action == "seal":
            require(image_pin() == args.pin)
            with (root / "runtime.tar").open("xb") as output:
                subprocess.run([*DOCKER, "save", *TAGS], env=ENV, stdout=output, timeout=180, check=True)
            with (root / "runtime.tar").open("rb") as stream:
                print(f"{args.pin}:{receipt(root, commit, args.pin, stream)}")
        else:
            # The expected value comes from the producer job output, never from the artifact itself.
            pin, expected = args.proof.split(":")
            archive = root / "runtime.tar"
            require(stat.S_ISREG(archive.lstat().st_mode))
            with archive.open("rb") as stream:
                require(receipt(root, commit, pin, stream) == expected)
                if args.action == "rehearse":
                    # The PR producer already has all four tags. Discard only
                    # those proven temporary tags on its own hosted runner;
                    # otherwise the import check could see the original tags.
                    require(os.environ["GITHUB_EVENT_NAME"] == "pull_request" and image_pin() == pin)
                    subprocess.run([*DOCKER, "image", "rm", *TAGS], env=ENV, timeout=60, check=True)
                # Reuse the verified descriptor, not a second lookup by filename.
                stream.seek(0)
                subprocess.run([*DOCKER, "load"], env=ENV, stdin=stream, timeout=180, check=True)
            require(image_pin() == pin)
            print("Isolated transfer verified: four local image IDs, CycloneDX files, archive and checkout.")
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        print("Isolated image transfer not verified. Do not publish.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
