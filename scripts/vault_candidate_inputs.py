"""Verify immutable account and rehearsal image inputs without opening an archive."""

import argparse
import ast
import hashlib
import io
import json
import re
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

AGE_ARCHIVE_SHA256 = "63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd"
AGE_SHA256 = "65a454c0b16fe181637ac89b7040f0292620b87ee7cb808a81224ba703263193"
UPSTREAM_AGE_SHA256 = "6626cb0c408c915ed7a0142e07a372407b7026acc851ae9850bdfed17f5707af"
AGE_LICENSE_SHA256 = "afbdb4e07a359499db587ae632815809b1fc1670a92d5449af112ce9a67833a2"
ROOT = Path("/opt/threaddock-vault")
PROTOTYPES = Path("/app/prototypes/private_vault")
RUNTIME = frozenset(
    "age_sealer attachment_read_adapter attachment_store author_policy backup deferred_media durable_sqlite "
    "erasure_authority erasure_types hidden_context_sweep hpke_sealer intake_adapter intake_history "
    "owner_erasure owner_erasure_requests pilot_composition record_erasure sqlite_store "
    "timeline_index timeline_read_adapter timeline_store".split()
)
MIGRATION = frozenset({"migration_import", "migration_rehearsal", "migration_saved_bytes", "migration_source"})
ACCOUNT_RUNTIME = RUNTIME | MIGRATION
CLIENT_FILES = {"vault-client.mjs", "licenses.txt", "manifest.json"}
SHARED_ARCHIVE_TEXT = "archive_texts.js"
FORBIDDEN = ("age", "age-keygen", "ffmpeg", "ffprobe", "yt-dlp", "gallery-dl", "deno", "uv")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def file_bytes(path, limit):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, "Expected bounded regular artifact")
    with path.open("rb") as source:
        raw = source.read(limit + 1)
    require(0 < len(raw) <= limit, "Invalid artifact size")
    return raw


def prepare_age(archive, target):
    raw = file_bytes(archive, 24 * 1024**2)
    require(digest(raw) == AGE_ARCHIVE_SHA256, "Unexpected age release archive")
    proved = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as release:
        for name, pin, mode in (("age", UPSTREAM_AGE_SHA256, 0o555), ("LICENSE", AGE_LICENSE_SHA256, 0o444)):
            member = release.getmember(f"age/{name}")
            require(member.isfile() and 0 < member.size <= 16 * 1024**2, "Unexpected age artifact")
            with release.extractfile(member) as source:
                value = source.read()
            require(digest(value) == pin, "Unexpected age release file")
            proved["age" if name == "age" else "LICENSE.age"] = (value, mode)
    target.mkdir(mode=0o700)
    try:
        for name, (value, mode) in proved.items():
            with (target / name).open("xb") as output:
                output.write(value)
            (target / name).chmod(mode)
    except BaseException:
        shutil.rmtree(target)
        raise


def verify_client(path, pin, sources=None, *, archive_texts=None):
    from archive.private_vault_candidate import CandidateAssets

    require(set(p.name for p in path.iterdir()) == CLIENT_FILES, "Unexpected browser artifact")
    assets = CandidateAssets.load(path, manifest_sha256=pin)
    model = json.loads(assets.manifest)
    if sources is not None:
        require(
            digest(file_bytes(sources / "package-lock.json", 1024**2)) == model["package_lock_sha256"],
            "Candidate lockfile changed",
        )
        require(isinstance(model["sources"], dict) and len(model["sources"]) >= 20, "Missing client source receipts")
        require(SHARED_ARCHIVE_TEXT in model["sources"], "Missing shared archive text receipt")
        require(
            archive_texts is not None
            and archive_texts.is_absolute()
            and archive_texts.resolve(strict=True) == archive_texts,
            "Expected the explicitly pinned archive text source",
        )
        for name, expected in model["sources"].items():
            if name == SHARED_ARCHIVE_TEXT:
                # The builder stages this one existing archive asset under a
                # fixed module name. Never treat manifest paths as host paths.
                source = archive_texts
            else:
                require(bool(re.fullmatch(r"(?:browser/)?[a-z_]+\.mjs", name)), "Invalid client source path")
                source = sources / name
            require(digest(file_bytes(source, 1024**2)) == expected, "Candidate source changed")
    return assets


def runtime_inputs(source, modules=RUNTIME):
    files = {name: file_bytes(source / f"{name}.py", 1024**2) for name in modules}
    for raw in files.values():
        for node in ast.walk(ast.parse(raw)):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("prototypes.private_vault."):
                require(node.module.rsplit(".", 1)[1] in modules, "Vault runtime imports excluded prototype")
            if isinstance(node, ast.Import):
                for name in node.names:
                    if name.name.startswith("prototypes.private_vault."):
                        require(name.name.rsplit(".", 1)[1] in modules, "Vault runtime imports excluded prototype")
    return files


def install_runtime(source, target, modules=RUNTIME):
    inputs = runtime_inputs(source, modules)
    target.mkdir(mode=0o755, parents=True)
    for name, raw in sorted(inputs.items()):
        path = target / f"{name}.py"
        with path.open("xb") as file:
            file.write(raw)
        path.chmod(0o444)


def verify_account():
    """Run as the runtime UID in both production images without Bot API credentials."""
    from archive.private_vault_candidate import CandidateAssets
    from archive.vault_migrate import migrate
    from archive.vault_runtime import VaultRuntime
    from scripts.check_vault_integrity import inspect

    require(
        callable(VaultRuntime) and callable(migrate) and callable(inspect),
        "Missing archive entry point",
    )
    root = Path("/opt/vault")
    require(
        set(p.name for p in PROTOTYPES.iterdir()) == {f"{name}.py" for name in ACCOUNT_RUNTIME},
        "Unexpected account runtime inputs",
    )
    require(digest(file_bytes(root / "age", 16 * 1024**2)) == AGE_SHA256, "Account age pin mismatch")
    require(digest(file_bytes(root / "LICENSE.age", 256 * 1024)) == AGE_LICENSE_SHA256, "Account license mismatch")
    client = root / "client"
    require(set(p.name for p in client.iterdir()) == CLIENT_FILES | {"manifest.sha256"}, "Unexpected client files")
    pin = file_bytes(client / "manifest.sha256", 65).decode("ascii").strip()
    CandidateAssets.load(client, manifest_sha256=pin)
    for path in (
        root,
        client,
        *client.iterdir(),
        root / "age",
        root / "LICENSE.age",
        PROTOTYPES,
        *PROTOTYPES.iterdir(),
    ):
        info = path.lstat()
        require(info.st_uid == 0 and not info.st_mode & 0o022, "Writable account artifact")
    version = subprocess.run([str(root / "age"), "--version"], check=True, capture_output=True, timeout=5)
    require(version.stdout.strip() == b"v1.4.0", "Unexpected account age version")


def verify_image(pin):
    from core.image_policy import ISOLATED_CORE

    require(ISOLATED_CORE, "Vault is derived only from isolated Core")
    require(Path("/app/.private-vault-candidate").is_file(), "Missing distinct Vault candidate role marker")
    for path in (ROOT, ROOT / "bin", ROOT / "client", PROTOTYPES, Path("/app/.private-vault-candidate")):
        metadata = path.lstat()
        require(metadata.st_uid == 0 and not metadata.st_mode & 0o022, "Vault runtime must be root-owned")
    require(set(p.name for p in (ROOT / "bin").iterdir()) == {"age"}, "Unexpected Vault executable")
    require(set(p.name for p in PROTOTYPES.iterdir()) == {f"{name}.py" for name in RUNTIME}, "Unexpected prototypes")
    require(not any(shutil.which(name) for name in FORBIDDEN), "Unexpected runtime tool on PATH")
    require(digest(file_bytes(ROOT / "bin/age", 16 * 1024**2)) == AGE_SHA256, "age executable pin mismatch")
    require(digest(file_bytes(ROOT / "LICENSE.age", 256 * 1024)) == AGE_LICENSE_SHA256, "age license pin mismatch")
    for path in (ROOT / "bin/age", ROOT / "LICENSE.age", *(ROOT / "client").iterdir(), *PROTOTYPES.iterdir()):
        metadata = path.lstat()
        require(
            stat.S_ISREG(metadata.st_mode) and metadata.st_uid == 0 and not metadata.st_mode & 0o022,
            "Writable artifact",
        )
    verify_client(ROOT / "client", pin)
    version = subprocess.run([str(ROOT / "bin/age"), "--version"], check=True, capture_output=True, timeout=5)
    require(version.stdout.strip() == b"v1.4.0", "Unexpected age executable version")
    # The candidate is never permitted to fall back to media tools or missing prototypes.
    __import__("archive.private_vault_runtime")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    age = sub.add_parser("prepare-age")
    age.add_argument("archive", type=Path)
    age.add_argument("target", type=Path)
    client = sub.add_parser("check-client")
    client.add_argument("path", type=Path)
    client.add_argument("pin")
    client.add_argument("sources", type=Path)
    client.add_argument("--archive-texts", required=True, type=Path)
    runtime = sub.add_parser("install-runtime")
    runtime.add_argument("source", type=Path)
    runtime.add_argument("target", type=Path)
    runtime.add_argument("--account", action="store_true")
    sub.add_parser("verify-account")
    image = sub.add_parser("verify-image")
    image.add_argument("pin")
    args = parser.parse_args()
    if args.command == "prepare-age":
        prepare_age(args.archive, args.target)
    elif args.command == "check-client":
        verify_client(args.path, args.pin, args.sources, archive_texts=args.archive_texts)
    elif args.command == "install-runtime":
        install_runtime(args.source, args.target, ACCOUNT_RUNTIME if args.account else RUNTIME)
    elif args.command == "verify-account":
        verify_account()
    else:
        verify_image(args.pin)


if __name__ == "__main__":
    main()
