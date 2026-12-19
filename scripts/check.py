"""Run development checks without a bot token or a running application."""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def lint_checks(executable: str) -> list[list[str]]:
    return [
        [executable, "-m", "ruff", "check", "."],
        [executable, "-m", "ruff", "format", "--check", "."],
    ]


def python_checks(executable: str, platform: str) -> list[list[str]]:
    commands = [
        *lint_checks(executable),
        [executable, "-m", "unittest", "discover", "-s", "tests"],
    ]
    if platform == "linux":
        # These exercise Linux-specific VPS behavior, not the bot's platform support.
        commands.append([executable, "-m", "unittest", "discover", "-s", "tests", "-p", "vps_*.py"])
    return commands


def web_checks() -> list[list[str]]:
    return [
        ["deno", "fmt", "--check", "--no-config", "archive/web", "tests/web_test.js", "tests/archive_fixture.mjs"],
        ["deno", "test", "--no-config", "--allow-read=archive/web", "tests/web_test.js"],
        ["node", "tests/ui_smoke.cjs"],
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    profiles = parser.add_mutually_exclusive_group()
    profiles.add_argument("--full", action="store_true", help="require media, Deno and browser checks")
    profiles.add_argument(
        "--mini-app", action="store_true", help="run Mini App and archive access checks without Docker"
    )
    arguments = parser.parse_args()
    os.chdir(ROOT)
    required = ["deno", "node", "ffmpeg"] if arguments.full or arguments.mini_app else []
    if arguments.full:
        required.extend(("ffprobe", "yt-dlp", "gallery-dl"))
    missing = [name for name in required if not shutil.which(name)]
    if missing:
        print("Missing integration tools: " + ", ".join(missing), file=sys.stderr)
        return 1
    if arguments.mini_app:
        commands = [
            *lint_checks(sys.executable),
            [sys.executable, "-m", "unittest", "-q", "tests.test_archive", "tests.test_archive_lifecycle"],
            *web_checks(),
        ]
    else:
        commands = python_checks(sys.executable, sys.platform)
        if arguments.full:
            commands.extend(web_checks())
    for command in commands:
        print("Running: " + " ".join(command), flush=True)
        result = subprocess.run(command, check=False)
        if result.returncode:
            return result.returncode
    if not (arguments.full or arguments.mini_app):
        print("Python checks passed. Add --mini-app for the browser and archive, or --full for media integration.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
