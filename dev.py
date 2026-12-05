"""Local-only DEV entry point. Never loads the regular .env or production data."""

import argparse
import asyncio
import logging
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from config import PROJECT_ROOT, Settings

RUNTIME_NAME = ".dev-runtime"
DEV_PORT = 18080
LOCAL_KEYS = {"BOT_TOKEN", "DEV_BOT_USERNAME", "BUSINESS_ALLOWED_CHAT_IDS"}
SYSTEM_KEYS = {"PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "LANG", "LC_ALL", "SSL_CERT_FILE"}


def _overlap(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def _check_entry(path: Path) -> None:
    """Reject aliases before any writes (including Windows junctions and hard links)."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("DEV: symbolic links and reparse points are forbidden in runtime paths")
    if stat.S_ISDIR(info.st_mode):
        for child in path.iterdir():
            _check_entry(child)
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("DEV: non-regular or multiply linked runtime file")


def _git_common_dir(checkout: Path) -> Path:
    """Identify the primary worktree using Git metadata, not its .env or database."""
    if not (checkout / ".git").is_file():
        raise ValueError("DEV: launch requires a separate linked Git worktree")
    _check_entry(checkout / ".git")
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=checkout,
            env={key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")},
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        common = Path(result.stdout.strip()).resolve(strict=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("DEV: cannot identify the primary Git worktree") from error
    if common.name != ".git" or not common.is_dir():
        raise ValueError("DEV: the primary Git worktree cannot be verified")
    return common


def validate_paths(checkout: Path, primary: Path) -> Path:
    checkout, primary = checkout.resolve(), primary.resolve()
    if _overlap(checkout, primary):
        raise ValueError("DEV: checkout overlaps the primary worktree")
    runtime = checkout / RUNTIME_NAME
    _check_entry(runtime)
    if not runtime.resolve().is_relative_to(checkout) or _overlap(runtime.resolve(), primary):
        raise ValueError("DEV: runtime overlaps the primary worktree")
    if runtime.exists() and not runtime.is_dir():
        raise ValueError("DEV: runtime root must be a directory")
    return runtime


@dataclass(frozen=True)
class DevRuntime:
    settings: Settings
    username: str
    root: Path

    def activate(self) -> None:
        """Set process-local environment; inherit no application or path overrides."""
        _check_entry(self.root)
        for name in ("data", "tmp", "deno", "home", "home/cache", "home/config"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        temp, home = str(self.root / "tmp"), self.root / "home"
        environment = {key: value for key, value in os.environ.items() if key.upper() in SYSTEM_KEYS}
        environment.update(
            TEMP=temp,
            TMP=temp,
            TMPDIR=temp,
            DENO_DIR=str(self.root / "deno"),
            HOME=str(home),
            USERPROFILE=str(home),
            APPDATA=str(home / "config"),
            LOCALAPPDATA=str(home / "cache"),
            XDG_CACHE_HOME=str(home / "cache"),
            XDG_CONFIG_HOME=str(home / "config"),
            THREADDOCK_DEV_RUNTIME="1",
            ARCHIVE_HOST="127.0.0.1",
            ARCHIVE_PORT=str(DEV_PORT),
        )
        os.environ.clear()
        os.environ.update(environment)
        tempfile.tempdir = temp


def prepare_dev(*, checkout: Path = PROJECT_ROOT, require_token: bool = True) -> DevRuntime:
    checkout = checkout.resolve()
    runtime = validate_paths(checkout, _git_common_dir(checkout).parent)
    env_file = checkout / ".env.dev"
    _check_entry(env_file)
    if env_file.exists() and not env_file.is_file():
        raise ValueError("DEV: .env.dev must be a regular file")
    values = dotenv_values(env_file, interpolate=False) if env_file.is_file() else {}
    if values.keys() - LOCAL_KEYS:
        raise ValueError("DEV: unsupported .env.dev setting; runtime paths are fixed")
    token = (values.get("BOT_TOKEN") or "").strip()
    username = (values.get("DEV_BOT_USERNAME") or "").strip().removeprefix("@")
    if require_token and not token:
        raise ValueError("DEV: set a regenerated test BOT_TOKEN in .env.dev")
    if require_token and not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        raise ValueError("DEV: set the expected test bot username in DEV_BOT_USERNAME")
    try:
        chats = frozenset(
            int(value.strip()) for value in (values.get("BUSINESS_ALLOWED_CHAT_IDS") or "").split(",") if value.strip()
        )
    except ValueError as error:
        raise ValueError("DEV: BUSINESS_ALLOWED_CHAT_IDS must contain numeric chat IDs") from error
    return DevRuntime(
        Settings(token=token, data_dir=runtime / "data", business_chats=chats, reply_media_experiment=True),
        username,
        runtime,
    )


def cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="validate DEV configuration without connecting to Telegram"
    )
    parser.add_argument("--no-token", action="store_true", help="allow an empty test token during --check only")
    arguments = parser.parse_args()
    if arguments.no_token and not arguments.check:
        parser.error("--no-token requires --check")
    from core.logging import configure_logging
    from services.runtime import validate_runtime

    configure_logging()
    try:
        runtime = prepare_dev(require_token=not arguments.no_token)
        runtime.activate()
        if arguments.check:
            validate_runtime(runtime.settings, require_token=not arguments.no_token)
            print("DEV configuration OK (no Telegram connection)")
            return 0
        from main import main

        asyncio.run(main(runtime.settings, expected_bot_username=runtime.username))
    except KeyboardInterrupt:
        return 0
    except (ValueError, RuntimeError) as error:
        # Startup messages do not contain environment values or credentials.
        logging.getLogger(__name__).error("DEV stopped: %s", error)
        return 1
    except Exception as error:
        logging.getLogger(__name__).error("DEV startup failed type=%s", type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
