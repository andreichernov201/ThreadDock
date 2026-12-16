import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import Settings
from services.processes import worker_environment
from services.runtime import validate_runtime


class RuntimeProbeTests(unittest.TestCase):
    def test_version_probes_use_restricted_environment(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"PATH": "fixture", "PRIVATE_MARKER": "synthetic"}, clear=True),
            patch("services.runtime.shutil.which", side_effect=lambda name: name),
            patch("services.runtime.subprocess.run") as probe,
        ):
            probe.return_value.returncode = 0
            validate_runtime(Settings(token="", data_dir=Path(directory)), require_token=False)
            self.assertEqual(probe.call_count, 5)
            for call in probe.call_args_list:
                self.assertEqual(call.kwargs["env"], worker_environment())
                self.assertNotIn("PRIVATE_MARKER", call.kwargs["env"])
                self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(call.kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)


@unittest.skipUnless(shutil.which("deno"), "Deno is not installed")
class DenoPermissionsTests(unittest.TestCase):
    def test_clean_worker_environment_and_default_network_denial(self):
        program = "try { await fetch('https://127.0.0.1'); Deno.exit(2); } catch (e) { if (!(e instanceof Deno.errors.NotCapable)) Deno.exit(3); }"
        result = subprocess.run(
            [
                shutil.which("deno"),
                "run",
                "--ext=js",
                "--no-prompt",
                "--no-remote",
                "--no-lock",
                "--no-config",
                "--no-npm",
                "--cached-only",
                "-",
            ],
            input=program.encode(),
            capture_output=True,
            timeout=15,
            env=worker_environment(),
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
