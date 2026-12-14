"""Verify an isolated image publication without granting permission to deploy."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from scripts.release_images import verify_isolated

REPOSITORY = "andreichernov201/ThreadDock"
OWNER = "andreichernov201"
OWNER_ID = 109844848
CONTEXT = {
    "GITHUB_REPOSITORY": REPOSITORY,
    "GITHUB_REF": "refs/heads/main",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_ACTOR": OWNER,
    "GITHUB_ACTOR_ID": str(OWNER_ID),
    "GITHUB_TRIGGERING_ACTOR": OWNER,
    "GITHUB_RUN_ATTEMPT": "1",
}


def gh_api(path: str) -> dict:
    response = subprocess.run(["gh", "api", path], capture_output=True, check=True, timeout=30)
    return json.loads(response.stdout)


def verify_handoff(
    commit: str,
    release_run: str,
    packet: Path,
    context: Mapping[str, str],
) -> dict[str, str]:
    if (
        any(context.get(key) != value for key, value in CONTEXT.items())
        or not re.fullmatch(r"[0-9a-f]{40}", commit)
        or context.get("GITHUB_SHA") != commit
        or not re.fullmatch(r"[1-9][0-9]{0,19}", release_run)
    ):
        raise ValueError("Invalid production handoff context")

    prefix = f"repos/{REPOSITORY}"
    run = gh_api(f"{prefix}/actions/runs/{release_run}")
    if (
        str(run.get("id")) != release_run
        or run.get("head_sha") != commit
        or run.get("head_branch") != "main"
        or run.get("path") != ".github/workflows/pipeline.yml"
        or run.get("event") != "workflow_dispatch"
        or run.get("run_attempt") != 1
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or (run.get("actor") or {}).get("id") != OWNER_ID
        or (run.get("triggering_actor") or {}).get("id") != OWNER_ID
        or (run.get("head_repository") or {}).get("full_name") != REPOSITORY
    ):
        raise ValueError("Publication run does not match the production handoff")

    if gh_api(f"{prefix}/commits/main").get("sha") != commit:
        raise ValueError("Publication is no longer current main")
    pins = verify_isolated(packet / "release-images.json", packet / "release-images.sigstore.json", commit)
    if gh_api(f"{prefix}/commits/main").get("sha") != commit:
        raise ValueError("Main changed while verifying the handoff")
    return pins


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit")
    parser.add_argument("release_run")
    parser.add_argument("packet", type=Path)
    args = parser.parse_args()
    try:
        manifest = args.packet / "release-images.json"
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        bundle = args.packet / "release-images.sigstore.json"
        bundle_digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
        verify_handoff(args.commit, args.release_run, args.packet, os.environ)
        if (
            hashlib.sha256(manifest.read_bytes()).hexdigest() != digest
            or hashlib.sha256(bundle.read_bytes()).hexdigest() != bundle_digest
        ):
            raise ValueError("Release packet changed during verification")
        if output := os.environ.get("GITHUB_OUTPUT"):
            with Path(output).open("a", encoding="ascii") as stream:
                stream.write(f"manifest_sha256={digest}\nbundle_sha256={bundle_digest}\n")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        parser.exit(1, "Protected release handoff refused. Nothing was deployed.\n")
    print("Protected publication verified; no deployment authorized.")


if __name__ == "__main__":
    main()
