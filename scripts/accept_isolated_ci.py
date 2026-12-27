"""Select an immutable image artifact from the first passing main CI attempt."""

import argparse
import os
import re
import subprocess
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from scripts.verify_protected_handoff import CONTEXT, REPOSITORY, gh_api

ARTIFACT = "isolated-ci-image-set"
REQUIRED_JOBS = {
    "Gitleaks and pip-audit",
    "CodeQL / python",
    "CodeQL / javascript-typescript",
    "Python 3.12 / ubuntu-latest",
    "Python 3.13 / ubuntu-latest",
    "Python 3.14 / ubuntu-latest",
    "Python 3.15 / ubuntu-latest",
    "Python 3.14 / macos-26-intel",
    "Python 3.14 / windows-latest",
    "Media and web integration",
    "Development container",
    "image",
}


def select_artifact(commit: str, run_id: str, context: Mapping[str, str]) -> tuple[int, str]:
    if (
        any(context.get(key) != value for key, value in CONTEXT.items())
        or context.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or re.fullmatch(r"[0-9a-f]{40}", commit) is None
        or context.get("GITHUB_SHA") != commit
        or re.fullmatch(r"[1-9][0-9]{0,19}", run_id) is None
    ):
        raise ValueError("Promotion requires an owner dispatch on current main")

    repo = f"repos/{REPOSITORY}"
    run_path = f"{repo}/actions/runs/{run_id}"
    run = gh_api(run_path)
    if (
        str(run.get("id")) != run_id
        or run.get("head_sha") != commit
        or run.get("head_branch") != "main"
        or run.get("path") != ".github/workflows/pipeline.yml"
        or run.get("event") != "push"
        or run.get("run_attempt") != 1
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or (run.get("head_repository") or {}).get("full_name") != REPOSITORY
        or (run.get("repository") or {}).get("full_name") != REPOSITORY
    ):
        raise ValueError("Selected run is not passing first-attempt CI for this main commit")
    if gh_api(f"{repo}/commits/main").get("sha") != commit:
        raise ValueError("Main has moved since the selected build")

    jobs = gh_api(f"{run_path}/attempts/1/jobs?per_page=100")
    if jobs["total_count"] != len(jobs["jobs"]):
        raise ValueError("Incomplete CI job list")
    required = [job for job in jobs["jobs"] if job["name"] in REQUIRED_JOBS]
    if Counter(job["name"] for job in required) != Counter(REQUIRED_JOBS) or any(
        job.get("status") != "completed" or job.get("conclusion") != "success" for job in required
    ):
        raise ValueError("A required CI job did not pass")

    artifacts = gh_api(f"{run_path}/artifacts?name={ARTIFACT}&per_page=100")
    if artifacts["total_count"] != 1 or len(artifacts["artifacts"]) != 1:
        raise ValueError("Exactly one isolated CI artifact is required")
    artifact = artifacts["artifacts"][0]
    artifact_id = artifact.get("id")
    digest = artifact.get("digest") or ""
    producer = artifact.get("workflow_run") or {}
    if (
        artifact.get("name") != ARTIFACT
        or str(producer.get("id")) != run_id
        or producer.get("head_sha") != commit
        or producer.get("head_branch") != "main"
        or type(artifact_id) is not int
        or artifact_id <= 0
        or artifact.get("expired") is not False
        or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
    ):
        raise ValueError("Isolated CI artifact is expired, unpinned or from a different run")
    return artifact_id, digest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("commit")
    parser.add_argument("run_id")
    args = parser.parse_args()
    try:
        artifact_id, digest = select_artifact(args.commit, args.run_id, os.environ)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="ascii") as output:
            output.write(f"artifact_id={artifact_id}\nartifact_digest={digest}\n")
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        detail = str(error) if type(error) is ValueError else "Could not read the GitHub CI record"
        parser.exit(1, f"Promotion refused: {detail}.\n")


if __name__ == "__main__":
    main()
