"""Audit registry packages via PyPI and direct-source dependencies via their locked OSV version."""

import subprocess
import sys
import tomllib
from pathlib import Path

# Pillow has no fixed PyPI release for GHSA-rr9w-vmjp-9cg9 yet. The official
# upstream fix is pinned by both Git commit and source bytes. Remove this
# special case when upgrading to the next patched PyPI release.
PILLOW_FIX = "https://github.com/python-pillow/Pillow/archive/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08.tar.gz"
SOURCE_HASH = "sha256:df52016021bf423b62e56a09d5feb303d3ff429c320df4b2dbe7dff6bff25e05"


def split_requirements(export, lock):
    (pillow,) = (pkg for pkg in lock["package"] if pkg["name"] == "pillow")
    direct = f"pillow @ {PILLOW_FIX}"
    lines = export.splitlines()
    if (
        pillow["source"] != {"url": PILLOW_FIX}
        or pillow["sdist"]["hash"] != SOURCE_HASH
        or pillow["version"] != "13.1.0.dev0"
        or lines.count(direct) != 1
    ):
        raise ValueError("Unexpected Pillow source or version")
    lines.remove(direct)
    return "\n".join(lines) + "\n", f"pillow=={pillow['version']}\n"


def main(export: Path):
    registry, source = split_requirements(export.read_text(), tomllib.loads(Path("uv.lock").read_text()))
    for service, requirements in (("pypi", registry), ("osv", source)):
        path = export.with_suffix(f".{service}.txt")
        path.write_text(requirements)
        subprocess.run(
            [
                "uvx",
                "--python",
                "3.13",
                "--from",
                "pip-audit==2.10.1",
                "pip-audit",
                "--strict",
                "--disable-pip",
                "--no-deps",
                "-s",
                service,
                "-r",
                str(path),
            ],
            check=True,
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
