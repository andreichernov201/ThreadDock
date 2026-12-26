"""Emit a release image plan or validate a complete immutable image manifest."""

import argparse
import hashlib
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
CHAT_TOOLS_ROLE = "chat_tools_worker"
ISOLATED_CI_PLAN = PLANS["isolated"] | {
    CHAT_TOOLS_ROLE: ("chat-tools-worker", "chat-tools-worker", "minimal", "/chat-tools-worker")
}
CHAT_TOOLS_ENV = "CHAT_TOOLS_SHA256"
CHAT_TOOLS_SCHEMA = "threaddock.isolated-chat-tools.v1"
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


def _verify_blob(document: bytes, bundle: bytes) -> None:
    with tempfile.TemporaryDirectory() as work:
        local = Path(work) / "manifest.json"
        local_bundle = Path(work) / "manifest.sigstore.json"
        local.write_bytes(document)
        local_bundle.write_bytes(bundle)
        subprocess.run(
            [
                "cosign",
                "verify-blob",
                str(local),
                "--bundle",
                str(local_bundle),
                "--certificate-identity",
                IDENTITY,
                "--certificate-oidc-issuer",
                ISSUER,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=90,
        )


def _verify_image(reference: str, expected_commit: str) -> None:
    flags = ["--certificate-identity", IDENTITY, "--certificate-oidc-issuer", ISSUER]
    subprocess.run(["cosign", "verify", *flags, reference], check=True, stdout=subprocess.DEVNULL, timeout=90)
    subprocess.run(
        ["cosign", "verify-attestation", *flags, "--type", "cyclonedx", reference],
        check=True,
        stdout=subprocess.DEVNULL,
        timeout=90,
    )
    verify_provenance(reference, expected_commit)


def verify_isolated(document: Path, bundle: Path, expected_commit: str) -> dict[str, str]:
    # Verify and parse the exact same bytes, regardless of changes to the caller's files.
    manifest_bytes = document.read_bytes()
    _verify_blob(manifest_bytes, bundle.read_bytes())
    model = json.loads(manifest_bytes)
    environment = compose_environment(model, expected_commit)
    for reference in model["images"].values():
        _verify_image(reference, expected_commit)
    return environment


def _unique(items: list) -> dict:
    model = dict(items)
    if len(model) != len(items):
        raise ValueError("Duplicate manifest key")
    return model


def _read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if not raw or len(raw) > limit:
        raise ValueError("Missing or oversized signed manifest input")
    return raw


def chat_tools_manifest(expected_commit: str, base: bytes, image: str) -> dict:
    model = json.loads(base, object_pairs_hook=_unique)
    compose_environment(model, expected_commit)
    if type(model["schema"]) is not int or set(model) - {"schema", "commit", "profile", "images", "promotion"}:
        raise ValueError("Unexpected base manifest fields")
    repository = REGISTRY + ISOLATED_CI_PLAN[CHAT_TOOLS_ROLE][3]
    if not isinstance(image, str) or not re.fullmatch(re.escape(repository) + r"@sha256:[a-f0-9]{64}", image):
        raise ValueError("Expected the immutable Chat Tools worker image")
    return {
        "schema": CHAT_TOOLS_SCHEMA,
        "commit": expected_commit,
        "base_manifest_sha256": hashlib.sha256(base).hexdigest(),
        "image": image,
    }


def verify_chat_tools(
    base: Path, base_bundle: Path, document: Path, bundle: Path, expected_commit: str
) -> dict[str, str]:
    # This produces only the optional pin; the base verifier still verifies its four images.
    base_bytes = _read_bounded(base, 16384)
    manifest_bytes = _read_bounded(document, 16384)
    _verify_blob(base_bytes, _read_bounded(base_bundle, 1024**2))
    _verify_blob(manifest_bytes, _read_bounded(bundle, 1024**2))
    model = json.loads(manifest_bytes, object_pairs_hook=_unique)
    reference = model["image"]
    if model != chat_tools_manifest(expected_commit, base_bytes, reference):
        raise ValueError("Chat Tools manifest does not match the verified base release")
    _verify_image(reference, expected_commit)
    return {CHAT_TOOLS_ENV: reference.rsplit(":", 1)[1]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "manifest"):
        command = group.add_parser(action)
        command.add_argument("profile", choices=PLANS)
        if action == "plan":
            command.add_argument("--with-chat-tools", action="store_true")
        if action == "manifest":
            command.add_argument("commit")
            command.add_argument("--promotion", nargs=3, metavar=("RUN_ID", "ARTIFACT_ID", "ARTIFACT_DIGEST"))
    env = group.add_parser("verify-isolated")
    env.add_argument("commit")
    env.add_argument("document", type=Path)
    env.add_argument("bundle", type=Path)
    companion = group.add_parser("manifest-chat-tools")
    companion.add_argument("commit")
    companion.add_argument("base", type=Path)
    companion.add_argument("image")
    verify_companion = group.add_parser("verify-chat-tools")
    verify_companion.add_argument("commit")
    for option in ("base", "base_bundle", "document", "bundle"):
        verify_companion.add_argument(option, type=Path)
    args = parser.parse_args()
    try:
        if args.action == "plan":
            if args.with_chat_tools and args.profile != "isolated":
                raise ValueError("Chat Tools is not a legacy image")
            plan = ISOLATED_CI_PLAN if args.with_chat_tools else PLANS[args.profile]
            for role, (tag, target, variant, suffix) in plan.items():
                print(role, tag, target, variant, REGISTRY + suffix)
        elif args.action == "manifest":
            # Input is the output of the signed image publication loop.
            entries = [line.rstrip("\n").split("=", 1) for line in sys.stdin if line.strip()]
            if any(len(entry) != 2 for entry in entries) or len(dict(entries)) != len(entries):
                raise ValueError("Malformed or duplicate image role")
            promotion = promotion_record(*args.promotion) if args.promotion else None
            document = manifest(args.profile, args.commit, dict(entries), promotion=promotion)
            print(json.dumps(document, indent=2, sort_keys=True))
        elif args.action == "manifest-chat-tools":
            document = chat_tools_manifest(args.commit, _read_bounded(args.base, 16384), args.image)
            print(json.dumps(document, indent=2, sort_keys=True))
        elif args.action == "verify-chat-tools":
            for key, value in verify_chat_tools(
                args.base, args.base_bundle, args.document, args.bundle, args.commit
            ).items():
                print(f"{key}={value}")
        else:
            for key, value in verify_isolated(args.document, args.bundle, args.commit).items():
                print(f"{key}={value}")
    except (KeyError, TypeError, ValueError, AttributeError, OSError, subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
