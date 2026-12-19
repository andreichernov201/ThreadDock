"""Classify an opt-in development branch against the trusted main tree."""

import os
import re
import subprocess
from collections.abc import Mapping

FULL = "full"
MINI_APP = "mini-app"
MAX_CHANGES = 100
SHA = re.compile(r"[0-9a-f]{40}")
DOC = re.compile(r"docs/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.md")
FILES = frozenset(
    {
        "README.md",
        "CONTRIBUTING.md",
        "archive/web/app.js",
        "archive/web/index.html",
        "archive/web/playback.js",
        "archive/web/statistics.js",
        "archive/web/style.css",
        "archive/web/texts.js",
        "tests/archive_fixture.mjs",
        "tests/ui_smoke.cjs",
        "tests/web_test.js",
    }
)


def git(*args: str) -> bytes:
    return subprocess.run(
        ["git", *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=15,
    ).stdout


def diff_scope(raw: bytes) -> str:
    fields = raw.split(b"\0")
    if fields.pop() != b"" or len(fields) % 2 or not 1 <= len(fields) // 2 <= MAX_CHANGES:
        return FULL
    for header, path in zip(fields[::2], fields[1::2], strict=True):
        # Git raw records include both modes. Symlinks, gitlinks, deletions and
        # type changes always need the full checks.
        fields_match = re.fullmatch(rb":(100644|000000) 100644 [a-f0-9]{40} [a-f0-9]{40} ([AM])", header)
        if not fields_match or (fields_match[1] == b"000000") != (fields_match[2] == b"A"):
            return FULL
        try:
            name = path.decode("ascii")
        except UnicodeDecodeError:
            return FULL
        if len(name) > 240 or not (name in FILES or DOC.fullmatch(name)):
            return FULL
    return MINI_APP


def scope(environment: Mapping[str, str]) -> str:
    if environment.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        return FULL
    ref = environment.get("GITHUB_REF", "")
    if not ref.startswith("refs/heads/") or ref == "refs/heads/main":
        return FULL
    try:
        head = git("rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
        base = git("rev-parse", "--verify", "refs/remotes/origin/main^{commit}").decode("ascii").strip()
        if not (SHA.fullmatch(base) and SHA.fullmatch(head) and head == environment["GITHUB_SHA"]):
            return FULL
        # A stale or unrelated branch is not evidence about the current main tree.
        git("merge-base", "--is-ancestor", base, head)
        return diff_scope(
            git(
                "diff-tree",
                "-r",
                "--raw",
                "--no-abbrev",
                "--no-commit-id",
                "--no-ext-diff",
                "--no-renames",
                "-z",
                base,
                head,
                "--",
            )
        )
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return FULL


if __name__ == "__main__":
    print(f"profile={scope(os.environ)}")
