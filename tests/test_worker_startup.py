import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from worker.__main__ import main
from worker.settings import WorkerSettings


class ReachedToolsCheck(Exception):
    pass


class WorkerStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_worker_can_start_without_cli_diagnostics_option(self):
        args = SimpleNamespace(authorized=False, offline=False, check=False, socket=Path("/tmp/test-work.sock"))
        with (
            patch("worker.__main__.load_worker", return_value=WorkerSettings()),
            patch("worker.__main__.validate_tools", side_effect=ReachedToolsCheck),
            patch("worker.__main__.enable_media_diagnostics") as enable,
            self.assertRaises(ReachedToolsCheck),
        ):
            # Only the CLI enters through argparse; the cgroup probe calls main directly.
            await main(args)
        enable.assert_not_called()
