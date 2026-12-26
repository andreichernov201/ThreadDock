"""Run development checks without a bot token or a running application."""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def python_checks(
    executable: str, platform: str, *, record_coverage: bool = False, diagnose_hangs: bool = False
) -> list[list[str]]:
    runner = [executable, "-m"]
    if record_coverage:
        runner.extend(["coverage", "run", "--source=archive,services,storage,handlers,core,worker", "-m"])
    module = "scripts.unittest_trace" if diagnose_hangs else "unittest"
    discovery = [*runner, module, "discover", "-s", "tests"]
    if diagnose_hangs:
        discovery.append("-v")
    commands = [
        [executable, "-m", "ruff", "check", "."],
        [executable, "-m", "ruff", "format", "--check", "."],
        discovery,
    ]
    if platform == "linux":
        # These exercise Linux-specific VPS behavior, not the bot's platform support.
        commands.append([executable, "-m", "unittest", "discover", "-s", "tests", "-p", "vps_*.py"])
    return commands


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="require media, Deno and browser checks")
    parser.add_argument("--record-coverage", action="store_true", help="record coverage from the Python test suite")
    parser.add_argument("--diagnose-hangs", action="store_true", help="show test names and dump stacks after 5 minutes")
    arguments = parser.parse_args()
    os.chdir(ROOT)
    required = ["ffmpeg", "ffprobe", "yt-dlp", "gallery-dl", "deno", "node"] if arguments.full else []
    missing = [name for name in required if not shutil.which(name)]
    if missing:
        print("Missing integration tools: " + ", ".join(missing), file=sys.stderr)
        return 1
    commands = python_checks(
        sys.executable,
        sys.platform,
        record_coverage=arguments.record_coverage,
        diagnose_hangs=arguments.diagnose_hangs,
    )
    if arguments.full:
        commands.extend(
            [
                [
                    "deno",
                    "fmt",
                    "--check",
                    "--no-config",
                    "archive/web",
                    "tests/web_test.js",
                    "tests/archive_fixture.mjs",
                ],
                ["deno", "test", "--no-config", "--allow-read=archive/web", "tests/web_test.js"],
                ["node", "tests/ui_smoke.cjs"],
            ]
        )
    environment = os.environ | {"THREADDOCK_TEST_PYTHON": sys.executable}
    for command in commands:
        print("Running: " + " ".join(command), flush=True)
        result = subprocess.run(command, check=False, env=environment)
        if result.returncode:
            return result.returncode
    if not arguments.full:
        print("Python checks passed. Use --full for required media, Deno and browser checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
