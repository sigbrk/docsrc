"""Offline maintenance against isolated, native X captures."""
from dataclasses import replace
import json
import os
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

SCRIPT = Path(__file__).resolve().parents[1] / "tools/clean_x_posts.py"
URL = "https://x.com/fixture/status/42"
NOTICE = b"\n\n> Thread capture: available author thread context; completeness not verified."
LINK = f"\n\n[View source]({URL})\n".encode()
WARNING = b"\n\n> Media archive incomplete. Available attachments are retained."


class CleanupTest(unittest.TestCase):
    def capture(self, text, status="42"):
        url = f"https://x.com/fixture/status/{status}"
        node = {"id":status, "url":url, "text":text, "lang":"en",
                "author":{"screen_name":"fixture","name":"Fixture Writer"},
                "media":{"photos":[{"url":"https://pbs.twimg.com/media/photo.jpg"}]}}
        def transport(url, *, media=False, **kwargs):
            if media:
                return b"\xff\xd8\xffsynthetic JPEG"
            return json.dumps({"code":200,"status":node,"thread":[node]}).encode()
        with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
            return tweet(url)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        initialize(self.state, Path(tmp.name) / "notes")
        packet = self.capture("Keep this paragraph")
        self.assertTrue(packet.markdown.endswith(LINK))
        self.assertEqual(packet.metadata.title,"Keep this paragraph")
        self.original = replace(packet, metadata=replace(packet.metadata,title="Tweet by "+packet.metadata.authors[0]), markdown=packet.markdown.replace(LINK, NOTICE + WARNING + LINK))
        self.saved = {}
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            create_collection(db, "biology", library=i.library)
            for collection in ("biology", "reference"):
                actor = local_collection_actor(db, collection)
                sub = delivery.create_subscription(lib, actor, collection, "test", "from_now")["id"]
                receipt = lib.save(actor, IntakeRequest("original", collection, AdmissionPolicy.AUTO_SAVE, self.original))
                self.saved[collection] = (receipt, sub, db.execute("SELECT accepted_at FROM versions WHERE id=?",(receipt.version_id,)).fetchone()[0])

    def command(self, *args, success=True):
        result = subprocess.run([sys.executable, str(SCRIPT), "--installation", str(self.state),
                                 "--all-collections", *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        return result.stdout if success else result.stderr

    def test_combined_rename_collision_and_checkpoint(self):
        from docsrc.core import author_views
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            receipt=self.saved["reference"][0]
            old=i.library/receipt.markdown_path
            unrelated=old.with_name("@fixture — Keep this paragraph.md")
            unrelated.write_text("external")
            with db:
                db.execute("INSERT INTO export_checkpoints VALUES (?,?,?,?,?,?)",
                           ("local-owner","reference","fixture","{}",json.dumps({receipt.markdown_path:receipt.markdown_sha256}),"now"))
            packet=self.capture("Keep this paragraph","43")
            packet=replace(packet,metadata=replace(packet.metadata,title=self.original.metadata.title))
            lib.save(local_collection_actor(db,"biology"),IntakeRequest("next","biology",AdmissionPolicy.AUTO_SAVE,packet))
            author_views.refresh(lib,"biology",enable=True)
        self.assertIn("Total: 3 matching",self.command("--rename-files","--dry-run"))
        self.assertTrue(old.is_file())
        self.assertIn("Total: 3 matching",self.command("--rename-files","--apply"))
        self.assertFalse(old.exists())
        self.assertEqual(unrelated.read_text(),"external")
        self.assertIn("Total: 0 matching",self.command("--rename-files","--dry-run"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            expected=old.with_name("@fixture — Keep this paragraph - "+receipt.document_id[:12]+".md")
            self.assertTrue(expected.is_file())
            state=json.loads(db.execute("SELECT state FROM export_checkpoints").fetchone()[0])
            self.assertEqual(list(state),[expected.relative_to(i.library).as_posix()])
            names=[Path(r[0]).name for r in db.execute("""SELECT a.path FROM artifacts a JOIN documents d
                ON d.current_version_id=a.version_id WHERE d.collection='biology' AND a.role='markdown'""")]
            self.assertEqual(len(set(names)),2)
            self.assertIn("@fixture — Keep this paragraph.md",names)
            self.assertTrue(all(name.startswith("@fixture — Keep this paragraph") for name in names))
            self.assertTrue(doctor(lib,local_collection_actor(db,"biology"),"biology",deep=True)["ok"])

    def test_rerun_after_title_only_filenames_preserves_note_bytes(self):
        from importlib.util import module_from_spec, spec_from_file_location
        spec = spec_from_file_location("cleanup", SCRIPT)
        cleanup = module_from_spec(spec)
        spec.loader.exec_module(cleanup)
        with patch.object(cleanup, "tweet_note_stem", lambda title, *args: title):
            cleanup.run(self.state, True, 1, rename_files=True)
        with open_installation(self.state) as (i,db):
            paths = [(i.library / receipt.markdown_path).with_name("Keep this paragraph.md")
                     for receipt,_,_ in self.saved.values()]
            before = {path:path.read_bytes() for path in paths}
        preview = self.command("--rename-files", "--dry-run")
        self.assertIn("Total: 2 matching", preview)
        self.assertIn("@fixture — Keep this paragraph.md", preview)
        self.assertTrue(all(path.exists() for path in paths))
        self.assertIn("Total: 2 matching", self.command("--rename-files", "--apply"))
        for path, original in before.items():
            self.assertFalse(path.exists())
            self.assertEqual(path.with_name("@fixture — Keep this paragraph.md").read_bytes(), original)
        self.assertIn("Total: 0 matching", self.command("--rename-files", "--dry-run"))

    def test_rename_only_can_resume_between_link_and_unlink(self):
        from importlib.util import module_from_spec, spec_from_file_location
        from docsrc.core.commands import CoreError
        self.command("--apply")
        spec=spec_from_file_location("cleanup", SCRIPT)
        cleanup=module_from_spec(spec)
        spec.loader.exec_module(cleanup)
        link=os.link
        def interrupt(*args,**kwargs):
            link(*args,**kwargs)
            raise OSError("interrupted after link")
        with patch.object(os,"link",interrupt), self.assertRaisesRegex(CoreError,"repeat --apply"):
            cleanup.run(self.state,True,1,rename_files=True)
        self.assertIn("Verified note files",self.command("--rename-files","--apply"))
        self.assertIn("Total: 0 matching",self.command("--rename-files","--dry-run"))
        with open_installation(self.state) as (i,db):
            for receipt,_,accepted in self.saved.values():
                old=i.library/receipt.markdown_path
                self.assertFalse(old.exists())
                self.assertTrue(old.with_name("@fixture — Keep this paragraph.md").exists())
                self.assertEqual(db.execute("SELECT accepted_at FROM versions WHERE id=?",(receipt.version_id,)).fetchone()[0],accepted)

    def test_missing_default_points_to_server_state_and_explicit_path_wins(self):
        root=self.state.parent
        wrong=root/"Library/Application Support/Docsrc" if sys.platform=="darwin" else root/"docsrc"
        with patch.dict(os.environ,HOME=str(root),XDG_CONFIG_HOME=str(root/"config"),XDG_STATE_HOME=str(root)):
            for mode in ("--dry-run","--apply"):
                result=subprocess.run([sys.executable,str(SCRIPT),"--all-collections",mode],
                                      capture_output=True,text=True)
                self.assertEqual(result.returncode,1)
                for clue in (str(wrong),"State directory","--installation","registry.sqlite3"):
                    self.assertIn(clue,result.stderr)
                self.assertNotIn("doc init",result.stderr)
                if mode=="--dry-run":
                    self.assertFalse(wrong.exists())
                    wrong.mkdir(mode=0o700,parents=True)
            self.assertFalse(list(wrong.iterdir()))
            self.assertIn("Total: 2 matching",self.command("--dry-run"))

    def test_resume_interrupted_publication(self):
        from importlib.util import module_from_spec, spec_from_file_location
        from docsrc.core.commands import CoreError
        spec = spec_from_file_location("cleanup", SCRIPT)
        cleanup = module_from_spec(spec)
        spec.loader.exec_module(cleanup)
        publish = cleanup.publish
        def interrupt(*args):
            publish(*args)
            raise OSError("interrupted")
        with patch.object(cleanup,"publish",interrupt), self.assertRaisesRegex(CoreError,"repeat --apply"):
            cleanup.run(self.state,True,1)
        with self.assertRaisesRegex(CoreError,"Interrupted X"):
            with open_installation(self.state):
                self.fail("opened an incomplete installation")
        self.assertIn("Verified note files",self.command("--apply"))
        self.assertIn("Total: 0 matching",self.command("--dry-run"))

    def test_old_word_title_and_generic_title_converge_on_new_capture(self):
        sentence = "Petrol chemical refineries spread by product into the human biome via dilution is the solution"
        packet = self.capture(sentence+". Dish detergent is one example.")
        self.assertEqual(packet.metadata.title,sentence)
        versions = {}
        with open_installation(self.state) as (i,db):
            lib = Library(i,db)
            for collection,old in (("biology",sentence+". Dish"),("reference",self.original.metadata.title)):
                previous = replace(packet,metadata=replace(packet.metadata,title=old))
                actor = local_collection_actor(db,collection)
                receipt = lib.save(actor,IntakeRequest("older",collection,AdmissionPolicy.AUTO_SAVE,previous))
                versions[collection] = receipt.version_id
        self.assertIn("Total: 2 matching",self.command("--dry-run"))
        self.assertIn("Total: 2 matching",self.command("--apply"))
        self.assertIn("Total: 0 matching",self.command("--dry-run"))
        with open_installation(self.state) as (i,db):
            lib = Library(i,db)
            for collection,version in versions.items():
                actor = local_collection_actor(db,collection)
                item, = Catalog(lib).search(actor,collection=collection)["items"]
                self.assertEqual(item["metadata"]["title"],sentence)
                self.assertEqual(item["version_id"],version)
                self.assertEqual(read_packet(lib,item["document_id"],version).markdown,packet.markdown)

    def test_explicit_title_that_matches_old_generator_is_protected(self):
        from docsrc.core.metadata_edit import MetadataEdit, correct_metadata
        sentence = "The project has reached its next milestone."
        packet = self.capture(sentence + " The team is now working on the remaining issues for the next release.")
        from docsrc.core.storage_layout import tweet_title
        focal = next(json.loads(a.data)["text"] for a in packet.assets if a.role=="tweet_identity")
        chosen = tweet_title(focal,packet.metadata.authors[0],limit=100,prefer_boundary=False)
        self.assertNotEqual(chosen,packet.metadata.title)
        with open_installation(self.state) as (i,db):
            lib = Library(i,db)
            actor = local_collection_actor(db,"reference")
            receipt = lib.save(actor,IntakeRequest("post","reference",AdmissionPolicy.AUTO_SAVE,packet))
            correct_metadata(lib,actor,MetadataEdit(receipt.document_id,receipt.version_id,"manual",title=chosen))
        self.assertIn("Total: 1 matching",self.command("--apply"))
        with open_installation(self.state) as (i,db):
            item, = Catalog(Library(i,db)).search(actor,collection="reference")["items"]
            self.assertEqual(item["metadata"]["title"],chosen)

    def test_title_only_and_custom_title(self):
        with open_installation(self.state) as (i,db):
            lib = Library(i,db)
            for collection,packet in [
                    ("biology",replace(self.original,markdown=self.original.markdown.replace(NOTICE,b""))),
                    ("reference",replace(self.original,metadata=replace(self.original.metadata,title="Custom headline")))]:
                lib.save(local_collection_actor(db,collection),IntakeRequest("edit",collection,AdmissionPolicy.AUTO_SAVE,packet))
        result = self.command("--apply")
        self.assertIn("'title only': 1",result)
        self.assertIn("'footer only': 1",result)
        with open_installation(self.state) as (i,db):
            self.assertEqual({r[0] for r in db.execute("SELECT json_extract(metadata,'$.title') FROM versions v JOIN documents d ON d.current_version_id=v.id")},
                             {"Custom headline","Keep this paragraph"})

    def test_settings_and_damaged_delivery_preflight(self):
        from docsrc.core.manual_media import ManualMedia
        with open_installation(self.state) as (i,db):
            ManualMedia(media_mib=256,audio_minutes=120,tweet_title_chars=10).save()
        self.assertIn("-> 'Keep this'",self.command("--dry-run"))
        with open_installation(self.state) as (i,db):
            with db:
                db.execute("UPDATE delivery_events SET event_digest=? WHERE collection='reference'",("0"*64,))
        for mode in ("--dry-run","--apply"):
            self.assertIn("delivery event header digest mismatch", self.command(mode,success=False))
        with open_installation(self.state) as (i,db):
            for receipt,_,_ in self.saved.values():
                self.assertIn(NOTICE,(i.library/receipt.markdown_path).read_bytes())
            self.assertEqual(db.execute("SELECT count(*) FROM versions WHERE json_extract(metadata,'$.title') LIKE 'Tweet by %'").fetchone()[0],2)

    def test_leased_delivery_is_unchanged(self):
        with open_installation(self.state) as (i,db):
            _,sub,_=self.saved["biology"]
            lease=delivery.pull(Library(i,db),sub)
        self.assertIn("consumer lease outstanding",self.command("--apply"))
        with open_installation(self.state) as (i,db):
            self.assertEqual(delivery.pull(Library(i,db),sub),lease)
            index=next(n for n,a in enumerate(lease["artifacts"]) if a["role"]=="markdown")
            self.assertIn(NOTICE,delivery.read_artifact(Library(i,db),sub,lease["event"]["id"],lease["lease_id"],index))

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
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries").fetchone()[0], 2)
            for collection, (old, sub, accepted) in self.saved.items():
                actor = local_collection_actor(db, collection)
                lease=delivery.pull(lib, sub)
                idx = next(n for n,a in enumerate(lease["artifacts"]) if a["role"] == "markdown")
                self.assertNotIn(NOTICE, delivery.read_artifact(lib, sub, lease["event"]["id"], lease["lease_id"], idx))
                self.assertFalse(Catalog(lib).search(actor, collection=collection, query="completeness")["items"])
                version = db.execute("SELECT current_version_id FROM documents WHERE id=?", (old.document_id,)).fetchone()[0]
                current = read_packet(lib, old.document_id, version)
                self.assertEqual(current.markdown, self.original.markdown.replace(NOTICE, b""))
                self.assertEqual(current.metadata, replace(self.original.metadata,title="Keep this paragraph"))
                self.assertEqual(version,old.version_id)
                self.assertEqual(db.execute("SELECT accepted_at FROM versions WHERE id=?",(version,)).fetchone()[0],accepted)
                self.assertEqual(Catalog(lib).search(actor,collection=collection)["items"][0]["metadata"]["title"],"Keep this paragraph")
                duplicate=lib.save(actor,IntakeRequest("check",collection,AdmissionPolicy.AUTO_SAVE,current))
                self.assertEqual((duplicate.status,duplicate.version_id),("duplicate",version))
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
        self.assertIn("Total: 2 matching",self.command("--rename-files","--dry-run"))
        self.assertIn("[4/4] Verified",self.command("--rename-files","--apply"))
        self.assertIn("Total: 0 matching",self.command("--rename-files","--apply"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            for collection,(receipt,sub,lease) in self.saved.items():
                actor=local_collection_actor(db,collection)
                row,=Catalog(lib).search(actor,collection=collection,query="tag:markets")["items"]
                self.assertEqual(row["version_id"],receipt.version_id)
                self.assertEqual(row["semantic_summary"],"Kept summary.")
                self.assertFalse(row["reindex_recommended"])
                old = i.library/receipt.markdown_path
                self.assertFalse(old.exists())
                visible = old.with_name("@fixture — Keep this paragraph.md").read_bytes()
                self.assertIn(b"Kept summary.",visible)
                self.assertIn(b'title: "Keep this paragraph"',visible)
                self.assertNotIn(NOTICE,visible)
                self.assertEqual(delivery.pull(lib,sub)["event"]["version_id"],receipt.version_id)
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
        self.assertIn("Total: 2 matching",self.command("--apply"))
        with open_installation(self.state) as (i,db):
            actor=local_collection_actor(db,collection)
            row,=Catalog(Library(i,db)).search(actor,collection=collection,query="tag:markets")["items"]
            self.assertTrue(row["reindex_recommended"])
            self.assertIsNone(row["semantic_summary"])

    def test_pending_reindex_defers_only_affected_post_until_review(self):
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
            from docsrc.core.collections import rename_collection
            rename_collection(db, actor, collection, "Finance")
            old = i.library / receipt.markdown_path
            original = old.read_bytes()
            started = db.execute("SELECT created_at FROM semantic_jobs WHERE id=?", (job.id,)).fetchone()[0]
            proposal = tuple(db.execute("SELECT * FROM semantic_reindex_results").fetchone())
        for mode in ("--dry-run","--apply"):
            output = self.command(mode, "--rename-files")
            self.assertIn("Total: 1 matching", output)
            self.assertIn("pending reindex proposal", output)
            self.assertIn(started, output)
            self.assertIn("Finance", output)
            self.assertIn(receipt.document_id, output)
            self.assertIn("Keep this paragraph", output)
            self.assertEqual(old.read_bytes(), original)
        with open_installation(self.state) as (i,db):
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],2)
            self.assertEqual(tuple(db.execute("SELECT * FROM semantic_reindex_results").fetchone()), proposal)
            self.assertFalse((i.library / self.saved["biology"][0].markdown_path).exists())
            from docsrc.core import semantic_review
            lib = Library(i,db)
            data = semantic_review.documents(lib, actor, collection, reindex_only=True)
            edit = {key:data["items"][0][key] for key in ("document_id","version_id","job_id")}
            semantic_review.save_documents(lib,actor,collection,data["revision"],[
                {**edit, "tags":[], "action":"discard"}])
        self.assertIn("Total: 1 matching", self.command("--apply", "--rename-files"))
        self.assertFalse(old.exists())
        self.assertIn("Total: 0 matching", self.command("--dry-run", "--rename-files"))

    def test_preflight_blocks_all_changes_on_modified_note(self):
        with open_installation(self.state) as (i, db):
            (i.library / self.saved["reference"][0].markdown_path).write_text("edited externally")
        self.assertIn("Cleanup rolled back before replacing any notes", self.command("--apply", success=False))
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
            packet = replace(self.original, metadata=replace(self.original.metadata,title="Custom title"), markdown=b"Quote:" + NOTICE + b"\n\nMore text." + LINK)
            lib.save(local_collection_actor(db, "reference"),
                     IntakeRequest("quote", "reference", AdmissionPolicy.AUTO_SAVE, packet))
        self.assertIn("Total: 0 matching", self.command("--apply"))
