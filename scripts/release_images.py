"""Emit a release image plan or validate a complete immutable image manifest."""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPOSITORY = "andreichernov201/ThreadDock"
REGISTRY = "ghcr.io/andreichernov201/threaddock"
# Each row binds the local tag, build target, build variant and registry suffix.
PLANS = {
    "legacy": {
        "reference": ("ci", "bot", "debian", ""),
        "worker": ("media-worker", "media-worker", "debian", "/media-worker"),
        "gateway": ("egress", "egress", "debian", "/egress"),
    },
    "isolated": {
        "core": ("core-isolated", "core-isolated", "debian", "/core-isolated"),
        "minimal_worker": ("media-worker-minimal", "media-worker", "minimal", "/media-worker-minimal"),
        "gateway": ("egress", "egress", "debian", "/egress"),
        "backup": ("backup", "backup", "debian", "/backup"),
    },
}
COMPOSE_ENV = {
    "core": "CORE_SHA256",
    "minimal_worker": "MEDIA_SHA256",
    "gateway": "EGRESS_SHA256",
    "backup": "BACKUP_SHA256",
}
ISSUER = "https://token.actions.githubusercontent.com"
WORKFLOW = f"{REPOSITORY}/.github/workflows/pipeline.yml"
IDENTITY = f"https://github.com/{WORKFLOW}@refs/heads/main"


def promotion_record(run_id: str, artifact_id: str, artifact_digest: str) -> dict:
    if (
        not all(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) for value in (run_id, artifact_id))
        or not isinstance(artifact_digest, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", artifact_digest) is None
    ):
        raise ValueError("Invalid source CI run, artifact ID or artifact digest")
    return {"run_id": run_id, "run_attempt": 1, "artifact_id": artifact_id, "artifact_digest": artifact_digest}


def manifest(profile: str, commit: str, refs: dict[str, str], *, promotion: dict | None = None) -> dict:
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or profile not in PLANS or refs.keys() != PLANS[profile].keys():
        raise ValueError("Invalid commit, profile or incomplete set of image roles")
    for role, reference in refs.items():
        repository = REGISTRY + PLANS[profile][role][3]
        if not re.fullmatch(re.escape(repository) + r"@sha256:[a-f0-9]{64}", reference):
            raise ValueError(f"Incorrect repository or immutable digest for {role}")
    document = {"schema": 1, "commit": commit, "profile": profile, "images": refs}
    if promotion is not None:
        if profile != "isolated" or not isinstance(promotion, dict) or type(promotion.get("run_attempt")) is not int:
            raise ValueError("Expected first-attempt isolated promotion evidence")
        expected = promotion_record(
            promotion.get("run_id"), promotion.get("artifact_id"), promotion.get("artifact_digest")
        )
        if promotion != expected:
            raise ValueError("Incomplete or unexpected isolated promotion evidence")
        document["promotion"] = expected
    return document


def compose_environment(document: dict, expected_commit: str) -> dict[str, str]:
    if (
        document.get("schema") != 1
        or document.get("profile") != "isolated"
        or document.get("commit") != expected_commit
    ):
        raise ValueError("Expected the pinned isolated manifest")
    if "promotion" in document and document["promotion"] is None:
        raise ValueError("Missing isolated promotion evidence")
    verified = manifest("isolated", expected_commit, document["images"], promotion=document.get("promotion"))
    return {name: verified["images"][role].rsplit(":", 1)[1] for role, name in COMPOSE_ENV.items()}


def verify_provenance(reference: str, expected_commit: str) -> None:
    subprocess.run(
        [
            "gh",
            "attestation",
            "verify",
            f"oci://{reference}",
            "--repo",
            REPOSITORY,
            "--signer-workflow",
            WORKFLOW,
            "--source-ref",
            "refs/heads/main",
            "--source-digest",
            expected_commit,
            "--signer-digest",
            expected_commit,
            "--deny-self-hosted-runners",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        timeout=90,
    )


def verify_isolated(document: Path, bundle: Path, expected_commit: str) -> dict[str, str]:
    # Verify and parse the exact same bytes, regardless of changes to the caller's files.
    with tempfile.TemporaryDirectory() as work:
        manifest_bytes = document.read_bytes()
        local = Path(work) / "release-images.json"
        local_bundle = Path(work) / "release-images.sigstore.json"
        local.write_bytes(manifest_bytes)
        local_bundle.write_bytes(bundle.read_bytes())
        verify = ["--certificate-identity", IDENTITY, "--certificate-oidc-issuer", ISSUER]
        subprocess.run(
            ["cosign", "verify-blob", str(local), "--bundle", str(local_bundle), *verify],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=90,
        )
        model = json.loads(manifest_bytes)
        environment = compose_environment(model, expected_commit)
        for reference in model["images"].values():
            subprocess.run(["cosign", "verify", *verify, reference], check=True, stdout=subprocess.DEVNULL, timeout=90)
            subprocess.run(
                ["cosign", "verify-attestation", *verify, "--type", "cyclonedx", reference],
                check=True,
                stdout=subprocess.DEVNULL,
                timeout=90,
            )
            verify_provenance(reference, expected_commit)
        return environment


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "manifest"):
        command = group.add_parser(action)
        command.add_argument("profile", choices=PLANS)
        if action == "manifest":
            command.add_argument("commit")
            command.add_argument("--promotion", nargs=3, metavar=("RUN_ID", "ARTIFACT_ID", "ARTIFACT_DIGEST"))
    env = group.add_parser("verify-isolated")
    env.add_argument("commit")
    env.add_argument("document", type=Path)
    env.add_argument("bundle", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "plan":
            for role, (tag, target, variant, suffix) in PLANS[args.profile].items():
                print(role, tag, target, variant, REGISTRY + suffix)
        elif args.action == "manifest":
            # Input is the output of the signed image publication loop.
            entries = [line.rstrip("\n").split("=", 1) for line in sys.stdin if line.strip()]
            if any(len(entry) != 2 for entry in entries) or len(dict(entries)) != len(entries):
                raise ValueError("Malformed or duplicate image role")
            promotion = promotion_record(*args.promotion) if args.promotion else None
            document = manifest(args.profile, args.commit, dict(entries), promotion=promotion)
            print(json.dumps(document, indent=2, sort_keys=True))
        else:
            for key, value in verify_isolated(args.document, args.bundle, args.commit).items():
                print(f"{key}={value}")
    except (KeyError, TypeError, ValueError, AttributeError, OSError, subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
