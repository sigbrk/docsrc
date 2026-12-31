"""Compare actual offline X imports to the normal URL acquisition pipeline."""
import hashlib
import json
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.commands import IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy


class ImportTabsTest(unittest.TestCase):
    def test_vault(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def node(i, text):
                return dict(id=str(i), url=f"https://x.com/fixture/status/{i}",
                            text=text, lang="en", author={"screen_name":"fixture"},
                            created_at=f"2025-01-01T12:{i}:00Z")
            def tab(n):
                return dict(url=n["url"], author="@fixture", timestamp=n["created_at"], text=n["text"],
                            quoted=tab(n["quote"]) if "quote" in n else None)
            previous = node(41, "Earlier post")
            focal = dict(node(42, "Main *post*\nSecond line — café"), quote=node(35, "Quoted text"))
            reply = dict(node(43, "Next post"), quote=node(37, "Another quote"))
            row = dict(tab(focal), previous=[tab(previous)], replies=[tab(reply)])
            source = root/"tabs.json"
            source.write_text(json.dumps([row, row]))
            for route in ("tabs", "normal"):
                home = root/route
                home.mkdir()
                initialize(home/"state", home/"notes")
            cmd = [sys.executable, str(Path(__file__).resolve().parents[1]/"tools/import_x_tabs.py"),
                   str(source), "--collection", "reference", "--installation", str(root/"tabs/state")]
            def run(*flags):
                result = subprocess.run([*cmd,*flags], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout
            run()
            with open_installation(root/"tabs/state") as (_, db):
                self.assertEqual(db.execute("select count(*) from documents").fetchone()[0], 0)
            run("--apply")
            self.assertIn("Skipped existing tweet", run("--apply"))
            data = json.dumps(dict(code=200,status=focal,thread=[previous,focal,reply])).encode()
            with open_installation(root/"normal/state") as (installation, db):
                with patch("docsrc.acquisition.tweet.live_http", return_value=data):
                    acquire(Library(installation,db), LOCAL_OWNER, IntakeRequest("normal","reference",
                            AdmissionPolicy.AUTO_SAVE, AcquisitionRequest(focal["url"])))
            def read(route):
                with open_installation(root/route/"state") as (installation, db):
                    lib = Library(installation,db)
                    docs = db.execute("select * from documents").fetchall()
                    self.assertEqual(len(docs), 1)
                    doc = docs[0]
                    self.assertEqual((doc["collection"], doc["namespace"], doc["external_id"],
                                      doc["visibility"]), ("reference", "tweet_status", "42", "active"))
                    listing, = lib.list(LOCAL_OWNER)
                    path = root/route/"notes"/listing["visible_markdown_path"]
                    self.assertEqual(path.parent, root/route/"notes/reference/tweets/posts")
                    content = path.read_bytes()
                    self.assertEqual(content, lib.read_markdown(LOCAL_OWNER, doc["id"]))
                    self.assertEqual(hashlib.sha256(content).hexdigest(), listing["markdown_sha256"])
                    header, body = content.decode().split("---\n\n", 1)
                    self.assertTrue(header.startswith("---\n"))
                    meta = {k: json.loads(v) for k,v in
                            (line.split(": ",1) for line in header.splitlines()[1:])}
                    expected = {
                        "docsrc_source_id": doc["id"], "docsrc_version_id": doc["current_version_id"],
                        "source_namespace": "tweet_status", "source_external_id": "42",
                        "title": "Main post Second line — café", "source_url": focal["url"],
                        "authors": ["fixture (@fixture)"], "tags": [], "coverage": "partial",
                        "producer": "firefox-tweet" if route == "tabs" else "native-tweet-fetch",
                    }
                    self.assertEqual(set(meta), set(expected) | {"observed_at", "published_at", "assets"})
                    self.assertEqual({k:meta[k] for k in expected}, expected)
                    self.assertIsNotNone(datetime.fromisoformat(meta["observed_at"]).utcoffset())
                    self.assertEqual(datetime.fromisoformat(meta["published_at"]),
                                     datetime.fromisoformat(focal["created_at"]))
                    self.assertEqual(listing["metadata"], {k:meta[k] for k in
                                     ("authors","title","source_url","tags","published_at")})
                    assets = {}
                    for asset in meta["assets"]:
                        raw = (path.parent/asset["path"]).read_bytes()
                        self.assertEqual(len(raw), asset["size"])
                        self.assertEqual(hashlib.sha256(raw).hexdigest(), asset["sha256"])
                        assets[asset["name"]] = json.loads(raw)
                    if route == "tabs":
                        self.assertEqual(assets["42.json"], row)
                    return path.name, listing["metadata"], body, assets["identity.json"], assets["observation.json"]["thread"]

            imported = read("tabs")
            self.assertEqual(imported, read("normal"))
            for fragment in ("Earlier post", "Quoted text", "Next post", "Another quote", focal["url"]):
                self.assertIn(fragment, imported[2])
