"""Offline maintenance against isolated, native X captures."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.acquisition.tweet import tweet
from docsrc.core import delivery
from docsrc.core.catalog import Catalog
from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.commands import IntakeRequest
from docsrc.core.doctor import doctor
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy
from docsrc.core.representation import read_packet

SCRIPT = Path(__file__).resolve().parents[1] / "tools/clean_x_notices.py"
URL = "https://x.com/fixture/status/42"
NOTICE = b"\n\n> Thread capture: available author thread context; completeness not verified."
LINK = f"\n\n[View source]({URL})\n".encode()
WARNING = b"\n\n> Media archive incomplete. Available attachments are retained."


class CleanupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        initialize(self.state, Path(tmp.name) / "notes")
        node = {"id":"42", "url":URL, "text":"Keep this paragraph", "lang":"en",
                "author":{"screen_name":"fixture","name":"Fixture Writer"},
                "media":{"photos":[{"url":"https://pbs.twimg.com/media/photo.jpg"}]}}
        def transport(url, *, media=False, **kwargs):
            if media:
                return b"\xff\xd8\xffsynthetic JPEG"
            return json.dumps({"code":200,"status":node,"thread":[node]}).encode()
        with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
            packet = tweet(URL)
        self.assertTrue(packet.markdown.endswith(LINK))
        self.original = replace(packet, markdown=packet.markdown.replace(LINK, NOTICE + WARNING + LINK))
        self.saved = {}
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            create_collection(db, "biology", library=i.library)
            for collection in ("biology", "reference"):
                actor = local_collection_actor(db, collection)
                sub = delivery.create_subscription(lib, actor, collection, "test", "from_now")["id"]
                receipt = lib.save(actor, IntakeRequest("original", collection, AdmissionPolicy.AUTO_SAVE, self.original))
                self.saved[collection] = (receipt, sub, delivery.pull(lib, sub))

    def command(self, *args, success=True):
        result = subprocess.run([sys.executable, str(SCRIPT), "--installation", str(self.state),
                                 "--all-collections", *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        return result.stdout if success else result.stderr

    def test_multi_collection_preview_apply_replay_and_delivery(self):
        self.assertIn("Total: 2 matching", self.command("--dry-run"))
        self.assertIn("Total: 2 matching", self.command())
        with open_installation(self.state) as (i, db):
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0], 2)
            self.assertTrue(Catalog(Library(i, db)).search(local_collection_actor(db, "biology"),
                            collection="biology", query="completeness")["items"])
        self.assertIn("[2/2] Verified", self.command("--apply"))
        self.assertIn("Total: 0 matching", self.command("--apply"))
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries").fetchone()[0], 2)
            for collection, (old, sub, lease) in self.saved.items():
                actor = local_collection_actor(db, collection)
                self.assertEqual(delivery.pull(lib, sub), lease)
                idx = next(n for n,a in enumerate(lease["artifacts"]) if a["role"] == "markdown")
                self.assertIn(NOTICE, delivery.read_artifact(lib, sub, lease["event"]["id"], lease["lease_id"], idx))
                self.assertFalse(Catalog(lib).search(actor, collection=collection, query="completeness")["items"])
                version = db.execute("SELECT current_version_id FROM documents WHERE id=?", (old.document_id,)).fetchone()[0]
                current = read_packet(lib, old.document_id, version)
                self.assertEqual(current.markdown, self.original.markdown.replace(NOTICE, b""))
                self.assertEqual(current.metadata, self.original.metadata)
                self.assertCountEqual(current.assets, self.original.assets)
                self.assertEqual(current.coverage, self.original.coverage)
                health = doctor(lib, actor, collection, deep=True)
                self.assertTrue(health["ok"], health["findings"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_cleanup_keeps_reviewed_tags_and_published_summary(self):
        from docsrc.core.semantic import Topic, Taxonomy
        from docsrc.core.semantic_registry import SemanticRegistry
        from docsrc.core.semantic_notes import publish
        topic=Topic("a"*32,"markets","Markets","Market conditions")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            for collection,(receipt,_,_) in self.saved.items():
                actor=local_collection_actor(db,collection)
                reg=SemanticRegistry(db)
                revision=reg.replace_taxonomy(actor,collection,0,Taxonomy((topic,)))
                job=reg.claim(actor,collection,revision,(receipt.version_id,),"mock")
                reg.complete(actor,collection,job.id,{"documents":[{"version_id":receipt.version_id,
                    "topic_ids":[topic.id],"summary":"Kept summary."}]})
                publish(lib,actor,collection,receipt.document_id,receipt.version_id)
        self.assertIn("Total: 2 matching",self.command("--dry-run"))
        self.assertIn("[2/2] Verified",self.command("--apply"))
        self.assertIn("Total: 0 matching",self.command("--apply"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            for collection,(receipt,sub,lease) in self.saved.items():
                actor=local_collection_actor(db,collection)
                row,=Catalog(lib).search(actor,collection=collection,query="tag:markets")["items"]
                self.assertNotEqual(row["version_id"],receipt.version_id)
                self.assertEqual(row["semantic_summary"],"Kept summary.")
                self.assertFalse(row["reindex_recommended"])
                self.assertIn(b"Kept summary.",(i.library/receipt.markdown_path).read_bytes())
                self.assertEqual(delivery.pull(lib,sub),lease)
                self.assertEqual(db.execute("SELECT version_id FROM semantic_job_items WHERE collection=?",
                                            (collection,)).fetchone()[0],receipt.version_id)
                self.assertTrue(doctor(lib,actor,collection,deep=True)["ok"])

    def test_cleanup_cannot_make_an_older_summary_current(self):
        from docsrc.core.semantic import Topic, Taxonomy
        from docsrc.core.semantic_registry import SemanticRegistry
        collection="reference"
        receipt=self.saved[collection][0]
        with open_installation(self.state) as (i,db):
            actor=local_collection_actor(db,collection)
            reg=SemanticRegistry(db)
            topic=Topic("a"*32,"markets","Markets","Market conditions")
            revision=reg.replace_taxonomy(actor,collection,0,Taxonomy((topic,)))
            job=reg.claim(actor,collection,revision,(receipt.version_id,),"mock")
            reg.complete(actor,collection,job.id,{"documents":[{"version_id":receipt.version_id,
                "topic_ids":[topic.id],"summary":"Outdated summary."}]})
            edited=replace(self.original,markdown=self.original.markdown.replace(b"Keep this",b"Updated"))
            Library(i,db).save(actor,IntakeRequest("edit",collection,AdmissionPolicy.AUTO_SAVE,edited))
        self.assertIn("[2/2] Verified",self.command("--apply"))
        with open_installation(self.state) as (i,db):
            actor=local_collection_actor(db,collection)
            row,=Catalog(Library(i,db)).search(actor,collection=collection,query="tag:markets")["items"]
            self.assertTrue(row["reindex_recommended"])
            self.assertIsNone(row["semantic_summary"])

    def test_pending_reindex_blocks_all_cleanup_before_first_write(self):
        from docsrc.core.semantic_registry import SemanticRegistry
        with open_installation(self.state) as (i,db):
            collection="reference"
            actor=local_collection_actor(db,collection)
            receipt=self.saved[collection][0]
            reg=SemanticRegistry(db)
            from docsrc.core.semantic import Taxonomy
            revision=reg.replace_taxonomy(actor,collection,0,Taxonomy(()))
            job=reg.claim(actor,collection,revision,(receipt.version_id,),"mock",refresh=True)
            reg.complete(actor,collection,job.id,{"documents":[{"version_id":receipt.version_id,
                "topic_ids":[],"summary":"Awaiting review."}]})
        for mode in ("--dry-run","--apply"):
            self.assertIn("pending reindex proposal",self.command(mode,success=False))
        with open_installation(self.state) as (_,db):
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT state FROM semantic_reindex_results").fetchone()[0],"pending")

    def test_preflight_blocks_all_changes_on_modified_note(self):
        with open_installation(self.state) as (i, db):
            (i.library / self.saved["reference"][0].markdown_path).write_text("edited externally")
        self.assertIn("No cleanup revisions started", self.command("--apply", success=False))
        with open_installation(self.state) as (i, db):
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0], 2)

    def test_other_footers_keep_warnings_transcripts_and_embedded_quotes(self):
        timeline = b"\n\n> Timeline capture: focal post and available embedded context; thread completeness not verified."
        reply = b"\n\n> Partial conversation capture. Includes the verified reply and any available thread context."
        failure = b"\n\n> Partial capture. Thread lookup failed."
        transcript = b"\n\n## Video transcripts\n\nUnchanged transcript."
        expected = {}
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            for collection, provider, marker in (("biology", "twexapi-timeline", timeline),
                                                  ("reference", "fxtwitter", reply)):
                actor = local_collection_actor(db, collection)
                assets = []
                for asset in self.original.assets:
                    if asset.name == "observation.json":
                        data = json.loads(asset.data)
                        data.update(provider=provider, reply_thread_attempted=marker == reply)
                        asset = replace(asset, data=json.dumps(data).encode())
                    assets.append(asset)
                text = b"Quoted paragraph" + NOTICE + b"\n\nKeep quoting." + failure
                body = text + marker + WARNING + transcript + LINK
                packet = replace(self.original, assets=tuple(assets), markdown=body)
                lib.save(actor, IntakeRequest("another", collection, AdmissionPolicy.AUTO_SAVE, packet))
                expected[collection] = text + WARNING + transcript + LINK
        self.assertIn("Total: 2 matching", self.command("--apply"))
        self.assertIn("Total: 0 matching", self.command("--dry-run"))
        with open_installation(self.state) as (i, db):
            for collection, doc, version in db.execute("SELECT collection,id,current_version_id FROM documents"):
                self.assertEqual(read_packet(Library(i, db), doc, version).markdown, expected[collection])

    def test_withdrawn_and_non_footer_text_are_untouched(self):
        from docsrc.core.deletion import withdraw
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            old = self.saved["biology"][0]
            withdraw(lib, local_collection_actor(db, "biology"), old.document_id, old.version_id, "biology")
            packet = replace(self.original, markdown=b"Quote:" + NOTICE + b"\n\nMore text." + LINK)
            lib.save(local_collection_actor(db, "reference"),
                     IntakeRequest("quote", "reference", AdmissionPolicy.AUTO_SAVE, packet))
        self.assertIn("Total: 0 matching", self.command("--apply"))
