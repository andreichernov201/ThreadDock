"""Check each production role in a fresh interpreter, without services or tokens."""

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DENY_IMPORTS = """
import sys

blocked = set(sys.argv[1:])

class RoleBoundary:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in blocked or name in blocked:
            raise AssertionError(f"Unexpected role dependency: {name}")

assert not blocked.intersection(sys.modules)
sys.meta_path.insert(0, RoleBoundary())
"""


class MediaBoundaryTests(unittest.TestCase):
    def check_role(self, source, *denied):
        result = subprocess.run(
            [sys.executable, "-B", "-c", DENY_IMPORTS + source, *denied],
            cwd=ROOT,
            env={key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ},
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_isolated_application_does_not_load_local_extractors(self):
        self.check_role(
            """
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from config import Settings
from services.application import Application
from storage.database import Database

with TemporaryDirectory() as directory:
    root = Path(directory).resolve()
    settings = Settings(
        token="",
        data_dir=root,
        media_mode="isolated",
        media_socket=str(root / "public.sock"),
        preview_socket=str(root / "preview.sock"),
    )
    with closing(Database(settings.data_dir / "fixture.sqlite3", settings.data_dir)) as database:
        app = Application(settings, database, SimpleNamespace(id=1), None)
        assert app.pipeline.local is None
""",
            "services.local_media",
            "services.media",
            "services.cobalt",
            "services.gallery",
            "services.instagram",
            "services.tiktok",
            "services.youtube_posts",
            "services.ytdlp",
        )

    def test_worker_does_not_load_core_or_sqlite(self):
        self.check_role(
            """
from worker.__main__ import main
from worker.server import Server
from worker.settings import WorkerSettings

assert main and Server(WorkerSettings()).settings.slots == 1
""",
            "archive",
            "storage",
            "sqlite3",
            "aiogram",
            "services.application",
            "services.jobs",
            "services.pipeline",
        )
