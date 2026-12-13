"""Static import rules for process and domain boundaries."""

import ast
import unittest
from pathlib import Path


class ArchitectureTests(unittest.TestCase):
    def test_imports(self):
        for package, forbidden in {
            "core": {"storage", "services", "handlers", "worker", "archive", "sqlite3"},
            "storage": {"handlers", "worker", "archive", "services"},
            "worker": {"storage", "archive", "handlers", "sqlite3", "aiogram"},
        }.items():
            for source in (Path(__file__).resolve().parents[1] / package).rglob("*.py"):
                tree = ast.parse(source.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        names = [node.module or ""]
                    elif isinstance(node, ast.Import):
                        names = [entry.name for entry in node.names]
                    else:
                        continue
                    self.assertFalse(forbidden & {name.split(".")[0] for name in names}, str(source))
