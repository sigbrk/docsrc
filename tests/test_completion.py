"""Test completion through the same command entry point and shell protocol."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from docsrc.core.collections import create_collection
from docsrc.core.commands import Actor, IntakeRequest
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity


class CompletionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.state = self.root / "state"
        self.notes = self.root / "notes"
        self.cli = [sys.executable, "-m", "docsrc"]

    def complete(self, line, cwd=None, *, state=True):
        output = self.root / "completions"
        if state:
            line = "doc --installation " + shlex.quote(str(self.state)) + " " + line
        else:
            line = "doc " + line
        env = dict(os.environ, _ARGCOMPLETE="1", COMP_LINE=line,
                   COMP_POINT=str(len(line)), _ARGCOMPLETE_IFS="\v",
                   _ARGCOMPLETE_SUPPRESS_SPACE="1", COMP_TYPE="9",
                   _ARGCOMPLETE_STDOUT_FILENAME=str(output))
        env.pop("_ARGCOMPLETE_SHELL", None)
        result = subprocess.run(self.cli, env=env, cwd=cwd or self.root,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return {x.strip() for x in output.read_text().split("\v") if x.strip()}

    def test_fresh_commands_options_choices_and_files(self):
        self.assertTrue({"add", "stage", "get", "search", "completion"} <= self.complete(""))
        self.assertNotIn("save", self.complete(""))
        self.assertIn("configure", self.complete("connectors con"))
        self.assertIn("--author", self.complete("get --au"))
        self.assertIn("tweet-author", self.complete("add --profile tweet-"))
        self.assertIn("images", self.complete("add --media i"))
        self.assertIn("trusted", self.complete("serve --auth t"))
        self.assertEqual(self.complete("completion z"), {"zsh"})
        (self.root / "local-note.md").write_text("sample")
        self.assertIn("local-note.md", self.complete("add local-"))
        self.assertFalse(self.state.exists(), "completion must never initialize state")

    def seed(self):
        initialize(self.state, self.notes, collection="biology")
        with open_installation(self.state) as (installation, db):
            create_collection(db, "finance", library=installation.library)
            library = Library(installation, db)
            for collection, author, tag in (
                    ("biology", "Alice", "science/biology"),
                    ("finance", "Bob", "markets")):
                packet = DocumentPacket(
                    DocumentIdentity("fixture", collection),
                    DocumentMetadata("Example", authors=(author,), tags=(tag,)),
                    b"Fixture content.", (), "full_text",
                    Provenance("fixture", datetime.now(timezone.utc)))
                actor = Actor("local-owner", frozenset({collection}), can_save=True)
                library.save(actor, IntakeRequest("fixture", collection, AdmissionPolicy.AUTO_SAVE, packet))
            with db:
                db.execute("INSERT INTO path_tag_vocabulary VALUES (?, ?)", ("biology", "neuroscience"))

    def test_saved_collection_completion(self):
        from unittest.mock import patch
        from docsrc.core import defaults
        self.seed()
        with patch.dict(os.environ,XDG_CONFIG_HOME=str(self.root/"config")):
            os.environ.pop("DOCSRC_INSTALLATION",None)
            defaults.use(self.state,"biology")
            self.assertIn("alice",self.complete("get --author a"))
            self.assertIn("alice",self.complete("get --author a",state=False))
            self.assertEqual(self.complete("get --author b",state=False),set())

    def test_local_scope_and_metadata_completion(self):
        self.seed()
        self.assertEqual(self.complete("--collection "), {"biology", "finance"})
        self.assertIn("alice", self.complete("--collection biology get --author a"))
        self.assertEqual(self.complete("--collection biology get --author b"), set())
        self.assertIn("science/biology", self.complete("--collection biology get --tag s"))
        self.assertIn("neuroscience", self.complete("--collection biology add --tag n"))
        self.assertEqual(self.complete("get --author a"), set())
        self.assertIn("bob", self.complete("get --author b", self.notes / "finance"))
        self.assertEqual(self.complete("--collection nonexistent get --tag "), set())

    def test_destinations_use_only_local_configured_names(self):
        self.seed()
        path = self.state / "remote-clients.json"
        path.write_text(json.dumps({"profiles": {"lab": {"collection": "research",
                                    "token_env": "DOCSRC_TOKEN", "origin": "http://127.0.0.1:9"}},
                                    "pending": None}))
        path.chmod(0o600)
        self.assertEqual(self.complete("--destination l"), {"lab"})
        self.assertEqual(self.complete("--destination lab --collection r"), {"research"})
        self.assertEqual(self.complete("destinations remove l"), {"lab"})
        self.assertEqual(self.complete("--destination lab get --author "), set())
        self.assertNotIn("DOCSRC_TOKEN", self.complete("--destination "))
        self.assertFalse((self.state / "remote-clients.lock").exists())

    def test_registration_without_registry(self):
        for shell in ("bash", "zsh"):
            result = subprocess.run([*self.cli, "--installation", str(self.state), "completion", shell],
                                    capture_output=True, text=True, timeout=15, check=True)
            self.assertIn("doc", result.stdout)
            if shutil.which(shell):
                script = self.root / (shell + ".completion")
                script.write_text(result.stdout)
                subprocess.run([shell, "-n", str(script)], check=True, timeout=15)
        self.assertFalse(self.state.exists())
