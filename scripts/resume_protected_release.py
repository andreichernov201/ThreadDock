"""Owner-local checks and continuation of an already authorized maintenance session."""

import argparse
import hashlib
import hmac
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from scripts.abort_protected_release import _require_no_candidate
from scripts.activate_protected_production import ActivationRefused, _image_ref, _paths
from scripts.begin_protected_release import BASE, COMMIT, HEX, Policy, _directory, _file, _unique, load_session
from scripts.copy_protected_source import copy_migration_source, preflight_empty_scratch
from scripts.finish_protected_release import (
    ActivationPlan,
    LegacyCaddy,
    _caddy_state,
    _check_legacy_session,
    _require_caddy_certificate_holders,
)
from scripts.finish_protected_release import finish_protected_release as activate
from scripts.host_maintenance import SOURCE, _docker
from scripts.prepare_protected_production import Authorized, HostPins, prepare_model
from scripts.protected_cutover_fence import CutoverPins, FenceRefused, locked_cutover
from scripts.protected_first_start import OffsiteProof
from scripts.protected_writer_readiness import verify_cutover_readiness
from scripts.release_images import compose_environment
from scripts.run_protected_migration import MigrationPins, OfflineMigrationRefused, migrate_into_new_volume
from scripts.verify_maintenance_receipt import ReceiptPins

RUNTIME_SCHEMA = "threaddock-protected-runtime-v1"


@dataclass(frozen=True)
class Runtime:
    host: HostPins
    caddy: LegacyCaddy
    authorized: Authorized | None
    scratch: Path
    backup_image: str
    omit_legacy_session: bool = False


def _preflight_caddy(caddy: LegacyCaddy, digest: str) -> None:
    if not HEX.fullmatch(digest):
        raise ValueError("Invalid pinned Caddy image digest")
    reference = "docker.io/library/caddy@sha256:" + digest
    image, refs = json.loads(_docker("image", "inspect", "--format", "[{{json .Id}},{{json .RepoDigests}}]", reference))
    if image != caddy.image_id or reference not in {_image_ref(ref) for ref in (refs or [])}:
        raise ValueError("Current pinned Caddy image is not available for protected startup")


def _authorization(raw: object, protected: Path) -> tuple[Authorized | None, bool]:
    if raw is None:
        return None, False
    if raw == "omit-legacy-session":
        return None, True
    if not isinstance(raw, dict) or raw.keys() != {"credential_epoch", "owners"}:
        raise ValueError("Invalid authorized worker policy")
    if not isinstance(raw["owners"], list) or any(type(owner) is not int for owner in raw["owners"]):
        raise ValueError("Invalid authorized worker owners")
    owners = frozenset(raw["owners"])
    if len(owners) != len(raw["owners"]):
        raise ValueError("Duplicate authorized owner")
    return Authorized(protected / "cookies.txt", raw["credential_epoch"], owners), False


def _runtime(base: Path, policy: Policy) -> Runtime:
    shared = base / "shared"
    protected = shared / "protected"
    _directory(protected)
    config = json.loads(_file(protected / "runtime-policy.json", 8192), object_pairs_hook=_unique)
    fields = {
        "schema",
        "caddy_container_id",
        "caddy_image_id",
        "caddy_sha256",
        "storage_generation",
        "database_version",
        "attachment_version",
        "authorized",
    }
    if config.keys() != fields or config["schema"] != RUNTIME_SCHEMA:
        raise ValueError("Invalid local protected runtime policy")
    release = base / "releases" / policy.commit
    manifest = _file(release / "release-images.json", 16384, private=False)
    if not hmac.compare_digest(hashlib.sha256(manifest).hexdigest(), policy.manifest_sha256):
        raise ValueError("Runtime manifest differs from the authorized release")
    manifest = json.loads(manifest, object_pairs_hook=_unique)
    pins = compose_environment(manifest, policy.commit)
    origin = _file(shared / "web-origin", 1024, private=False).decode("ascii").strip()
    domain = urlsplit(origin).hostname
    if not domain or origin != f"https://{domain}":
        raise ValueError("Missing established HTTPS hostname")
    host = HostPins(
        policy.candidate_volume,
        config["storage_generation"],
        config["database_version"],
        config["attachment_version"],
        protected / "core.env",
        protected / "keys",
        shared / "backup-age" / "recipients.txt",
        domain,
        config["caddy_sha256"],
    )
    authorized, omit_legacy_session = _authorization(config["authorized"], protected)
    _check_legacy_session(policy.legacy(), authorized, omit_legacy_session=omit_legacy_session)
    model = prepare_model(release, pins, host, authorized=authorized)
    _paths(model, release)
    caddy = LegacyCaddy(config["caddy_container_id"], config["caddy_image_id"])
    _caddy_state(caddy, base / "releases" / policy.previous_commit)
    _preflight_caddy(caddy, host.caddy_sha256)
    return Runtime(
        host, caddy, authorized, protected / "migration-scratch", manifest["images"]["backup"], omit_legacy_session
    )


def preflight(base: Path, commit: str, manifest_hash: str) -> None:
    if sys.platform != "linux" or sys.version_info < (3, 11):
        raise ValueError("Protected deployment requires Python 3.11 or later on Linux")
    openssl = subprocess.run(["openssl", "pkeyutl", "-help"], capture_output=True, check=True, timeout=10)
    if b"-rawin" not in openssl.stderr + openssl.stdout:
        raise ValueError("Host OpenSSL lacks raw Ed25519 verification")
    protected = base / "shared" / "protected"
    _directory(protected)
    policy = Policy(**json.loads(_file(protected / "maintenance-policy.json", 8192), object_pairs_hook=_unique))
    if (policy.commit, policy.manifest_sha256) != (commit, manifest_hash):
        raise ValueError("Runtime preflight does not match local maintenance policy")
    host = _runtime(base, policy)
    _require_no_candidate()
    _require_caddy_certificate_holders(host.caddy)
    preflight_empty_scratch(host.scratch, host.backup_image, host.host.volume)


def resume(base: Path, commit: str, manifest_hash: str) -> str:
    session = load_session(base, commit)
    policy = session.policy
    if not session.snapshot_sha256 or policy.manifest_sha256 != manifest_hash:
        raise ValueError("No matching completed maintenance snapshot")
    runtime = _runtime(base, policy)
    packet = base / "shared" / "protected" / commit / "offsite-receipt"
    raw = _file(packet / "receipt.json", 8192)
    receipt = json.loads(raw, object_pairs_hook=_unique)
    source_sha = receipt["source_sha256"]
    if not re.fullmatch(r"[a-f0-9]{64}", source_sha):
        raise ValueError("Missing signed restored source fingerprint")
    receipt_pins = ReceiptPins(
        commit,
        manifest_hash,
        session.snapshot_sha256,
        session.maintenance_nonce,
        policy.operator_key_sha256,
        session.fence_started_at,
        source_sha,
    )
    proof = OffsiteProof(raw, _file(packet / "receipt.sig", 64), _file(packet / "operator.der", 44), receipt_pins)
    cutover = CutoverPins(commit, SOURCE, policy.candidate_volume, session.snapshot_sha256)
    old = policy.legacy()
    stopped = {
        "old_container_id": old.container_id,
        "old_image_id": old.image_id,
    }
    source = copy_migration_source(
        base,
        cutover,
        proof,
        **stopped,
        scratch=runtime.scratch,
        verified_backup_image=runtime.backup_image,
    )
    host = runtime.host
    migration = MigrationPins(
        session.snapshot_sha256,
        host.volume,
        host.generation,
        host.database_version,
        host.attachment_version,
    )
    with locked_cutover(base) as fence:
        if not fence.awaiting_first_writer(cutover):
            raise FenceRefused("Wrong maintenance transaction for migration")
        verify_cutover_readiness(
            **stopped,
            source_volume=cutover.source_volume,
            candidate_volume=host.volume,
            candidate_created=False,
        )
        migrated = migrate_into_new_volume(
            source,
            migration,
            keys=host.key_directory,
            verified_backup_image=runtime.backup_image,
        )
    return activate(
        base,
        ActivationPlan(
            cutover,
            old,
            runtime.caddy,
            host,
            receipt_pins,
            migrated,
            source_sha,
            runtime.authorized,
            omit_legacy_session=runtime.omit_legacy_session,
        ),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("preflight", "finish"))
    parser.add_argument("commit")
    parser.add_argument("manifest_sha256")
    args = parser.parse_args()
    try:
        if not COMMIT.fullmatch(args.commit) or not HEX.fullmatch(args.manifest_sha256):
            raise ValueError("Invalid verified release inputs")
        if args.phase == "preflight":
            preflight(BASE, args.commit, args.manifest_sha256)
        else:
            resume(BASE, args.commit, args.manifest_sha256)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        ActivationRefused,
        FenceRefused,
        OfflineMigrationRefused,
        subprocess.SubprocessError,
    ):
        parser.exit(1, "Protected release refused or interrupted. Inspect local state; do not retry blindly.\n")
    print("protected-preflight-ready" if args.phase == "preflight" else "protected-release-active")


if __name__ == "__main__":
    main()
