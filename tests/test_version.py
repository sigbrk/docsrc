"""Version display identifies the installed VCS revision, without initialization."""
from __future__ import annotations

from contextlib import redirect_stdout
from importlib import metadata
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from docsrc.version import version_text


COMMIT = "0123456789abcdef" * 2 + "01234567"


class VersionTest(unittest.TestCase):
    def installed(self, provenance):
        dist = Mock(version="0.1.0")
        dist.read_text.return_value = json.dumps(provenance) if provenance is not None else None
        return patch("dardatech_platform.version.metadata.distribution", return_value=dist)

    def test_git_revision_and_commit_without_leaking_origin(self):
        value = {"url": "https://user:secret@example.test/private.git",
                 "vcs_info": {"vcs": "git", "requested_revision": "obsidian-legacy-migration",
                              "commit_id": COMMIT}}
        with self.installed(value):
            self.assertEqual(version_text(), f"docsrc 0.1.0 (git obsidian-legacy-migration @ {COMMIT})")
        value["vcs_info"]["requested_revision"] = COMMIT
        with self.installed(value):
            self.assertEqual(version_text(), f"docsrc 0.1.0 (git @ {COMMIT})")

    def test_local_wheel_invalid_and_missing_metadata(self):
        with self.installed(None):
            self.assertEqual(version_text(), "docsrc 0.1.0")
        with self.installed({"dir_info": {"editable": True}, "url": "file:///private/checkout"}):
            self.assertEqual(version_text(), "docsrc 0.1.0 (editable checkout; git revision unavailable)")
        with self.installed({"vcs_info": {"vcs": "git", "commit_id": "bad"}}):
            self.assertEqual(version_text(), "docsrc 0.1.0 (git commit unavailable)")
        with patch("dardatech_platform.version.metadata.distribution", side_effect=metadata.PackageNotFoundError):
            self.assertEqual(version_text(), "docsrc (uninstalled source; version unknown)")

    def test_long_git_version_is_one_line(self):
        from docsrc.cli import parser
        expected = f"docsrc 0.1.0 (git obsidian-legacy-migration @ {COMMIT})"
        out = io.StringIO()
        with patch("docsrc.version.version_text", return_value=expected), redirect_stdout(out):
            with self.assertRaises(SystemExit) as result:
                parser().parse_args(["--version"])
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(out.getvalue(), expected + "\n")

    def test_cli_version_before_initialization(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "not-initialized"
            for flag in ("--version", "-V"):
                result = subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(state), flag],
                                        capture_output=True, text=True, cwd=folder)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), version_text())
                self.assertFalse(state.exists())
