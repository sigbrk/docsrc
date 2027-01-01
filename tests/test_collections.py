"""Disposable CLI collection isolation regressions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class CollectionCliTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.library = self.root / "library"
        self.cli("init", "--library", str(self.library))
        (self.root/"config/docsrc/config.json").unlink(missing_ok=True)

    def cli(self, *args: str, collection: str | None = None,
            ok: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess:
        command = [sys.executable, "-m", "docsrc", "--installation", str(self.state)]
        if collection is not None:
            command.extend(["--collection", collection])
        # Test collection inference without a saved user preference.
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.root/"config"))
        result = subprocess.run([*command, *args], env=env, capture_output=True, text=True, timeout=30, cwd=cwd)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result

    def data(self, *args: str, collection: str | None = None):
        return json.loads(self.cli(*args, collection=collection).stdout)

    def test_collection_management_and_validation(self) -> None:
        self.assertEqual(self.data("collections", "list"), {"items": ["reference"]})
        for name in ("biology", "finance", "biology"):
            self.assertEqual(self.data("collections", "create", name), {"id": name})
        self.assertEqual(self.data("collections", "list"),
                         {"items": ["biology", "finance", "reference"]})
        for name in ("../escape", ".docsrc", "Finance", "a/b", "a"*65):
            self.cli("collections", "create", name, ok=False)
        self.cli("library", "list", collection="missing", ok=False)
        self.cli("library", "list", ok=False)
        self.assertEqual(self.data("library", "list", collection="reference"), [])

    def test_rename_changes_only_the_display_name(self) -> None:
        self.assertEqual(self.data("collections", "rename", "Collected notes"),
                         {"id": "reference", "display_name": "Collected notes", "revision": 1})
        self.assertEqual(self.data("collections", "rename", "Collected notes")["revision"], 1)
        self.assertEqual(self.data("collections", "rename", "Research & analysis", collection="reference"),
                         {"id": "reference", "display_name": "Research & analysis", "revision": 2})
        self.assertEqual(self.data("collections", "list"),
                         {"items": ["reference"], "collection_names": {"reference": "Research & analysis"}})
        self.assertEqual({entry.name for entry in self.library.iterdir()}, {".docsrc", "reference"})
        self.cli("collections", "rename", "  ", ok=False)
        self.cli("collections", "rename", "a\nb", ok=False)
        self.cli("library", "list", collection="Research & analysis", ok=False)
        self.cli("collections", "create", "other")
        self.cli("collections", "rename", "Ambiguous", ok=False)
        self.assertEqual(self.data("collections", "rename", "From the library", collection="other")["id"], "other")

    def test_single_named_collection_needs_no_selector(self) -> None:
        self.state = self.root / "other-state"
        self.library = self.root / "other-library"
        self.cli("init", "--library", str(self.library), collection="biology")
        self.assertEqual(self.data("collections", "list"), {"items": ["biology"]})
        self.assertEqual(self.data("library", "list"), [])
        paper = self.root / "paper.md"
        paper.write_text("# Fixture\n", encoding="utf-8")
        self.cli("add", str(paper))
        self.assertEqual(len(self.data("library", "list")), 1)
        self.assertEqual(self.data("status")["documents"], 1)

    def test_save_search_review_export_and_retention_are_scoped(self) -> None:
        for name in ("biology", "finance"):
            self.cli("collections", "create", name)
        paper = self.root / "paper.md"
        report = self.root / "report.md"
        paper.write_text("# Biology\n\nProtein biomarker fixture.\n", encoding="utf-8")
        report.write_text("# Finance\n\nRevenue cashflow fixture.\n", encoding="utf-8")
        # The same input and request ID can exist in both collections without
        # sharing canonical source or artifact identity.
        for collection in ("biology", "finance"):
            self.cli("add", str(paper), "--request-id", "same-request", collection=collection)
        self.cli("add", str(report), collection="finance")
        bio = self.data("library", "list", collection="biology")
        fin = self.data("library", "list", collection="finance")
        self.assertEqual(len(bio), 1)
        self.assertEqual(len(fin), 2)
        self.assertNotIn(bio[0]["source_id"], [row["source_id"] for row in fin])
        self.assertTrue(bio[0]["markdown_path"].startswith("biology/"))
        self.assertEqual(self.data("library", "list", collection="reference"), [])
        nested = self.library / bio[0]["markdown_path"]
        self.assertEqual(json.loads(self.cli("library", "list", cwd=nested.parent).stdout), bio)
        self.assertEqual(json.loads(self.cli("library", "list", cwd=nested.parent, collection="finance").stdout), fin)
        self.cli("library", "list", cwd=self.library, ok=False)
        misleading = self.root / "biology"
        misleading.mkdir()
        self.cli("library", "list", cwd=misleading, ok=False)
        self.assertEqual(self.data("search", "cashflow", collection="biology")["items"], [])
        self.assertEqual(len(self.data("search", "cashflow", collection="finance")["items"]), 1)
        self.cli("library", "show", bio[0]["source_id"], collection="finance", ok=False)
        self.cli("delete", bio[0]["source_id"], "--plan", collection="finance", ok=False)
        self.cli("stage", str(report), collection="finance", ok=False)
        draft = self.root / "draft.md"
        draft.write_text("# Draft\n\nFinance review fixture.\n", encoding="utf-8")
        self.cli("stage", str(draft), collection="finance")
        self.assertEqual(self.data("review", "list", collection="biology")["items"], [])
        self.assertEqual(len(self.data("review", "list", collection="finance")["items"]), 1)
        self.assertNotIn("cashflow", self.cli("get", collection="biology").stdout)
        self.assertIn("cashflow", self.cli("get", collection="finance").stdout)
        self.cli("library", "tag-vocabulary", "--add", "biology/test", collection="biology")
        self.assertEqual(self.data("library", "tag-vocabulary", collection="finance"), {"tags": []})
        self.assertTrue(self.data("delete", bio[0]["source_id"], "--plan", collection="biology")["can_delete"])


if __name__ == "__main__":
    unittest.main()
