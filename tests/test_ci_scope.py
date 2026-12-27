"""Verify the optional CI profile never treats a mixed diff as web-only."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import ci_scope

ROOT = Path(__file__).resolve().parents[1]
CLASSIFIER = ROOT / "scripts" / "ci_scope.py"
WORKFLOWS = ROOT / ".github" / "workflows"
A, B = "a" * 40, "b" * 40


def record(path: str, *, old: str = "100644", new: str = "100644", status: str = "M") -> bytes:
    return f":{old} {new} {A} {B} {status}\0{path}\0".encode()


class ScopeTests(unittest.TestCase):
    def test_only_exact_web_paths_and_regular_markdown_docs(self):
        self.assertEqual(
            ci_scope.diff_scope(
                record("archive/web/playback.js")
                + record("tests/ui_smoke.cjs")
                + record("docs/modernization/plan.md", old="000000", status="A")
            ),
            ci_scope.MINI_APP,
        )
        for path in (
            "archive/web.py",
            "archive/web/vendor/video.min.js",
            "archive/web/style.css.bak",
            "docs/template.sh",
            ".github/workflows/pipeline.yml",
            "Dockerfile",
            "ops/example.md",
            "uv.lock",
            "docs/more\nnames.md",
            "docs/../README.md",
            "docs/пример.md",
        ):
            with self.subTest(path=path):
                self.assertEqual(ci_scope.diff_scope(record("README.md") + record(path)), ci_scope.FULL)

    def test_unknown_changes_fail_closed(self):
        for raw in (
            b"",
            b"bad\0README.md\0",
            record("README.md")[:-1],
            record("README.md", new="120000", status="T"),
            record("README.md", new="100755"),
            record("README.md", new="000000", status="D"),
            record("README.md", status="R100") + b"docs/README.md\0",
            record("README.md") * (ci_scope.MAX_CHANGES + 1),
        ):
            with self.subTest(raw=raw[:90]):
                self.assertEqual(ci_scope.diff_scope(raw), ci_scope.FULL)

    def test_cli_classifies_complete_git_tree_and_refuses_untrusted_context(self):
        with tempfile.TemporaryDirectory() as workdir:
            tree = Path(workdir)

            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-c", "core.autocrlf=false", *args], cwd=tree, text=True, stderr=subprocess.PIPE
                ).strip()

            def classify(**overrides: str) -> str:
                environment = os.environ | {
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_REF": "refs/heads/mini-app",
                    "GITHUB_SHA": git("rev-parse", "HEAD"),
                }
                return subprocess.check_output(
                    [sys.executable, "-IB", str(CLASSIFIER)], cwd=tree, env=environment | overrides, text=True
                ).strip()

            def commit(message: str) -> None:
                git("add", "--all")
                git("commit", "-m", message)

            git("init", "--initial-branch=main")
            git("config", "user.name", "Integration test")
            git("config", "user.email", "test@example.invalid")
            git("config", "commit.gpgsign", "false")
            (tree / "archive/web").mkdir(parents=True)
            style = tree / "archive/web/style.css"
            style.write_text("html { color: black; }\n", encoding="utf-8")
            commit("base")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            git("checkout", "-b", "mini-app")
            self.assertEqual(classify(), "profile=full")
            style.write_text("html { color: silver; }\n", encoding="utf-8")
            commit("style only")
            self.assertEqual(classify(), "profile=mini-app")
            self.assertEqual(classify(GITHUB_SHA=A), "profile=full")
            self.assertEqual(classify(GITHUB_EVENT_NAME="pull_request"), "profile=full")
            self.assertEqual(classify(GITHUB_REF="refs/heads/main"), "profile=full")

            (tree / "archive/web.py").write_text("backend = True\n", encoding="utf-8")
            commit("mixed changes")
            self.assertEqual(classify(), "profile=full")

            git("checkout", "main")
            (tree / "README.md").write_text("# A newer main\n", encoding="utf-8")
            commit("main advanced")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            git("checkout", "mini-app~1")
            self.assertEqual(classify(), "profile=full")
            git("update-ref", "-d", "refs/remotes/origin/main")
            self.assertEqual(classify(), "profile=full")

    def test_workflow_is_opt_in_and_does_not_replace_required_checks(self):
        quick = (WORKFLOWS / "mini-app-quick.yml").read_text(encoding="utf-8")
        pipeline = (WORKFLOWS / "pipeline.yml").read_text(encoding="utf-8")
        self.assertIn("\non:\n  workflow_dispatch:\n\npermissions:\n  contents: read\n\n", quick)
        self.assertIn("name: Optional Mini App feedback\n", quick)
        self.assertNotIn("Optional Mini App feedback", pipeline)
        self.assertIn('git show "$base:scripts/ci_scope.py"', quick)
        self.assertIn("Run full CI instead.", quick)
        self.assertIn("persist-credentials: false", quick)
        self.assertNotRegex(quick, r"(?m)^\s+environment:|secrets\.|actions/upload-artifact|docker/(?:build|login)")

    def test_normal_push_cannot_cancel_owner_dispatch(self):
        pipeline = (WORKFLOWS / "pipeline.yml").read_text(encoding="utf-8")
        event_and_ref = "${{ github.event_name }}-${{ github.ref }}"
        for group in (
            "compatibility-${{ matrix.os }}-${{ matrix.python }}",
            "test",
            "image",
            "development",
        ):
            with self.subTest(group=group):
                self.assertIn(f"group: {group}-{event_and_ref}\n", pipeline)
        self.assertIn("group: production\n      cancel-in-progress: false", pipeline)
