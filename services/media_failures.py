"""List recent failed downloads and save an explicitly approved public test case."""

import argparse
import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from services.links import LinkError, normalize_url

SAFE_CODES = re.compile(r"[a-z][a-z0-9_]{0,31}", re.ASCII)


def classify(url: str) -> str:
    try:
        return normalize_url(url).platform
    except LinkError:
        return "unknown"


def public_sample(raw: str) -> str:
    source = urlsplit(raw)
    if source.username is not None or source.password is not None or source.query or source.fragment:
        raise ValueError("Use a clean publication URL without query parameters or fragments")
    link = normalize_url(raw)
    url = urlsplit(link.url)
    if link.platform == "Instagram" and re.fullmatch(r"/(?:p|reel)/[A-Za-z0-9_-]{5,40}/?", url.path):
        return "https://www.instagram.com" + url.path.rstrip("/") + "/"
    if link.platform == "TikTok" and re.fullmatch(r"/@[A-Za-z0-9_.-]{1,40}/(?:video|photo)/[0-9]{8,30}/?", url.path):
        return "https://www.tiktok.com" + url.path.rstrip("/")
    if link.platform == "TikTok" and url.hostname in {"vm.tiktok.com", "vt.tiktok.com"}:
        if re.fullmatch(r"/[A-Za-z0-9_-]{4,40}/?", url.path):
            return link.url
    raise ValueError("Only clean TikTok and Instagram publication URLs are supported")


def list_failed(db, limit: int = 30) -> list[dict]:
    records = db.execute(
        """SELECT id,url,mode,attempts,error_code,updated_at FROM jobs
        WHERE status='failed' ORDER BY updated_at DESC,id DESC LIMIT ?""",
        (limit,),
    )
    return [
        {
            "job": job,
            "platform": classify(url),
            "mode": mode if mode in {"video", "photos", "audio"} else "unknown",
            "attempts": attempts,
            "code": code if isinstance(code, str) and SAFE_CODES.fullmatch(code) else "unknown",
            "updated_at": updated,
        }
        for job, url, mode, attempts, code, updated in records
    ]


def save_sample(db, job_id: int, directory: Path) -> None:
    row = db.execute(
        """SELECT url,mode FROM jobs WHERE id=? AND status='failed'
        AND business_id='' AND chat_id=requester_id AND chat_id>0 AND mode IN ('video','photos','audio')""",
        (job_id,),
    ).fetchone()
    if row is None:
        raise ValueError("No eligible failed personal-chat job")
    url = public_sample(row[0])
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("The case directory must be private")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise ValueError("The case directory must belong to the operator")
    path = directory / f"case-{job_id}.json"
    payload = json.dumps({"url": url, "mode": row[1]}, ensure_ascii=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(payload)
    except OSError:
        path.unlink(missing_ok=True)
        raise


def main() -> None:
    from config import load_settings
    from services.secure_storage import pinned_keys

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="Show the last 30 failed jobs, without URLs")
    save = commands.add_parser("save", help="Keep one explicitly approved public test case")
    save.add_argument("job", type=int)
    save.add_argument("--directory", type=Path, required=True)
    save.add_argument(
        "--confirm-public",
        action="store_true",
        required=True,
        help="I am authorized to use this link and verified that the post opens when signed out",
    )
    args = parser.parse_args()
    try:
        settings = load_settings(require_token=False)
        path = settings.data_dir / "threaddock.sqlite3"
        if settings.storage_mode == "sqlcipher":
            connection = pinned_keys(settings).open_existing(path, readonly=True)
        else:
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        with closing(connection) as db:
            db.execute("PRAGMA query_only=ON")
            if args.command == "list":
                for record in list_failed(db):
                    print(json.dumps(record))
            else:
                save_sample(db, args.job, args.directory)
                print(f"Saved public test case for job {args.job}.")
    except Exception:
        parser.exit(
            1, "Could not inspect or save the case. Check storage pins, job eligibility and directory rights.\n"
        )


if __name__ == "__main__":
    main()
