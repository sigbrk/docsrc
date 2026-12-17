"""Generated topic dossiers: stable evidence links, ownership and retention."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core import author_views, checkpoint, semantic_pipeline, topic_views
from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.commands import IntegrityError, IntakeRequest, LOCAL_OWNER
from docsrc.core.deletion import delete, plan_delete, withdraw
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.semantic import Taxonomy, Topic
from docsrc.core.semantic_registry import SemanticRegistry


class TopicViewsTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.state=self.root/"state"
        self.vault=self.root/"vault"
        initialize(self.state,self.vault)
        self.parent=Topic("a"*32,"monetary","Monetary","Monetary mechanisms")
        self.child=Topic("b"*32,"monetary/liquidity","Liquidity","Funding markets")
        self.other=Topic("c"*32,"trade","Trade","Trade markets")
        self.tax=Taxonomy((self.parent,self.child,self.other))

    def save(self,lib,key,body,author="HF",collection="reference",request=None):
        packet=DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(key,authors=(author,)),
            body.encode(),(Artifact("original",key+".txt","text/plain",body.encode()),),
            "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
        return lib.save(local_collection_actor(lib.db,collection),
                        IntakeRequest(request or key,collection,AdmissionPolicy.AUTO_SAVE,packet))

    def classify(self,lib,documents,collection="reference"):
        actor=local_collection_actor(lib.db,collection)
        reg=SemanticRegistry(lib.db)
        rev,_=reg.taxonomy(actor,collection)
        if not rev:
            rev=reg.replace_taxonomy(actor,collection,0,self.tax)
        job=reg.claim(actor,collection,rev,tuple(r.version_id for r,topics,summary in documents),"mock")
        reg.complete(actor,collection,job.id,{"documents":[
            {"version_id":r.version_id,"topic_ids":[t.id for t in topics],"summary":summary}
            for r,topics,summary in documents]})
        return semantic_pipeline.publish_pending(lib,actor,collection)

    def page(self,topic,author=None,collection="reference"):
        folder=topic_views.collection_root(collection) if author is None else (
            Path(collection)/"views"/"authors"/{"hf":"HF","other":"Other"}[author]/"topics")
        return self.vault/folder/topic_views._name(topic)

    def test_topic_views_use_current_versions_and_update_without_rebuilding_author_pages(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Original funding body.")
            second=self.save(lib,"second","Original trade body.","Other")
            raw=lib.read_markdown(LOCAL_OWNER,first.document_id)
            author_views.refresh(lib,"reference",enable=True)
            author_index=self.vault/"reference"/"views"/"authors"/"HF"/"index.md"
            initial_mtime=author_index.stat().st_mtime_ns
            create_collection(db,"private",library=i.library)
            secret=self.save(lib,"secret","Private source.","HF",collection="private")
            self.classify(lib,[(secret,[self.child],"Private secret summary.")],collection="private")
            # Semantic publication must not rerender annual or ordinary
            # author views; only the new topic projection is updated.
            with patch("docsrc.core.author_views._render",side_effect=AssertionError("unexpected author rebuild")):
                report=self.classify(lib,[(first,[self.parent,self.child],"Funding pressure."),
                                          (second,[self.other],"Trade flows.")])
            self.assertNotIn("error_code",report["topic_views"])
            self.assertEqual(author_index.stat().st_mtime_ns,initial_mtime)
            parent=self.page(self.parent).read_bytes()
            self.assertEqual(parent.count(topic_views.document_marker(first.document_id)),1)
            self.assertIn(first.version_id.encode(),parent)
            self.assertIn(b"Funding pressure",parent)
            self.assertNotIn(b"Original funding body",parent)
            self.assertNotIn(b"Private secret summary",parent)
            self.assertIn(b"**Sources:** 1",parent)
            self.assertIn(topic_views.document_marker(first.document_id),self.page(self.child,"hf").read_bytes())
            self.assertFalse(self.page(self.child,"other").exists())
            self.assertIn(topic_views.document_marker(second.document_id),self.page(self.other,"other").read_bytes())
            root=self.vault/topic_views.collection_root("reference")/"index.md"
            self.assertIn(b"Author topics",root.read_bytes())
            self.assertIn(b"../authors/HF/topics/index.md",root.read_bytes())
            old_time=self.page(self.child).stat().st_mtime_ns
            self.assertEqual(author_views.refresh_topics(lib,"reference")["written"],0)
            self.assertEqual(self.page(self.child).stat().st_mtime_ns,old_time)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,first.document_id),raw)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],3)

    def test_revision_withdrawal_deletion_and_edited_view_fence(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Old source.")
            second=self.save(lib,"second","Unrelated source.","Other")
            self.classify(lib,[(first,[self.child],"Withdrawable summary."),
                              (second,[self.other],"Retained summary.")])
            author_views.refresh(lib,"reference",enable=True)
            page=self.page(self.child)
            exact=page.read_bytes()
            unaffected=self.page(self.other)
            unaffected_time=unaffected.stat().st_mtime_ns
            page.write_bytes(exact+b"\nmanual edit")
            with self.assertRaises(IntegrityError):
                withdraw(lib,LOCAL_OWNER,first.document_id,first.version_id)
            self.assertIn(b"manual edit",page.read_bytes())
            page.write_bytes(exact)
            # Simulate a crash/failure after invalidation and source commit
            # but before the automatic generated-file rebuild.
            with patch("docsrc.core.author_views.refresh_enabled",return_value=None):
                changed=self.save(lib,"first","Revised source.",request="revision")
            self.assertNotEqual(changed.version_id,first.version_id)
            self.assertFalse(page.exists())
            self.assertFalse(self.page(self.parent).exists())
            self.assertFalse(self.page(self.child,"hf").exists())
            self.assertFalse(author_views.inventory(lib,"reference")["complete"])
            self.assertEqual(unaffected.stat().st_mtime_ns,unaffected_time)
            author_views.refresh(lib,"reference")
            self.classify(lib,[(changed,[self.child],"Revised summary.")])
            self.assertIn(b"Revised summary",page.read_bytes())
            self.assertNotIn(first.version_id.encode(),page.read_bytes())
            withdraw(lib,LOCAL_OWNER,changed.document_id,changed.version_id)
            self.assertFalse(page.exists())
            self.assertFalse(self.page(self.child,"hf").exists())
            self.assertEqual(unaffected.stat().st_mtime_ns,unaffected_time)
            plan=plan_delete(lib,LOCAL_OWNER,second.document_id)
            self.assertTrue(plan["can_delete"],plan)
            delete(lib,LOCAL_OWNER,second.document_id,plan["digest"])
            self.assertFalse(unaffected.exists())
            self.assertFalse(self.page(self.other,"other").exists())
            self.assertTrue(author_views.inventory(lib,"reference")["complete"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_move_legacy_author_tree_on_topic_refresh_without_touching_personal_notes(self):
        from docsrc.core.links import relative_wikilink
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Source body.")
            second=self.save(lib,"second","Other body.","Other")
            self.classify(lib,[(first,[self.child],"Indexed summary."),
                              (second,[self.child],"Other summary.")])
            # Simulate the previous generated layout with real manifest
            # ownership and links calculated relative to the old paths.
            old_root=Path("reference/authors")
            with patch("docsrc.core.author_views._prefix",return_value=old_root):
                author_views.refresh(lib,"reference",enable=True)
            old_paths={e["path"] for e in author_views.inventory(lib,"reference")["files"]
                       if e["path"].startswith("reference/authors/")}
            self.assertTrue(old_paths)
            old_topic=(old_root/"HF"/"topics"/topic_views._name(self.child)).as_posix()
            self.assertIn(old_topic,old_paths)
            self.assertTrue(topic_views.is_topic_page("reference",old_topic))
            self.assertTrue(topic_views.is_topic_page("reference",old_topic.replace("/authors/","/_authors/")))
            self.assertTrue(checkpoint.create(lib)["restore_ready"])
            personal=self.vault/old_root/"HF"/"Personal.md"
            personal.write_text("Personal Obsidian note")
            new_root=self.vault/"reference"/"views"/"authors"
            occupied=new_root/"HF"/"index.md"
            occupied.parent.mkdir(parents=True)
            occupied.write_text("Untracked destination")
            # An untracked target blocks the transition before any old
            # generated page is removed.
            with self.assertRaises(IntegrityError):
                author_views.refresh_topics(lib,"reference")
            self.assertEqual(occupied.read_text(),"Untracked destination")
            self.assertTrue(all((self.vault/path).is_file() for path in old_paths))
            occupied.unlink()
            result=author_views.refresh_topics(lib,"reference")
            self.assertTrue(result["enabled"])
            self.assertTrue(all(not (self.vault/path).exists() for path in old_paths))
            self.assertEqual(personal.read_text(),"Personal Obsidian note")
            self.assertFalse((self.vault/old_root/"Other").exists())
            manifest=author_views.inventory(lib,"reference")
            self.assertTrue(manifest["complete"])
            self.assertTrue(all(e["path"].startswith("reference/views/") for e in manifest["files"]))
            page=self.page(self.child,"hf")
            self.assertTrue(page.is_file())
            self.assertTrue(topic_views.is_topic_page("reference",page.relative_to(self.vault).as_posix()))
            self.assertIn(relative_wikilink(first.markdown_path,page.relative_to(self.vault).as_posix(),"Original source"),
                          page.read_text())
            index=new_root/"HF"/"index.md"
            self.assertIn(relative_wikilink(first.markdown_path,index.relative_to(self.vault).as_posix(),"first"),
                          index.read_text())
            self.assertIn("[[../authors/HF/topics/index.md|HF]]",
                          (self.vault/topic_views.collection_root("reference")/"index.md").read_text())
            self.assertEqual(author_views.refresh(lib,"reference")["written"],0)
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],2)
            self.assertTrue(checkpoint.create(lib)["restore_ready"])
            withdraw(lib,LOCAL_OWNER,first.document_id,first.version_id)
            self.assertFalse(page.exists())
            self.assertTrue(self.page(self.child,"other").exists())
            self.assertEqual(personal.read_text(),"Personal Obsidian note")

    def test_checkpoint_preserves_generated_topic_ownership(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Source body.")
            self.classify(lib,[(first,[self.child],"Indexed summary.")])
            author_views.refresh(lib,"reference",enable=True)
            report=checkpoint.create(lib)
            self.assertTrue(report["restore_ready"])
            path=self.page(self.child).relative_to(self.vault)
            exact=(self.vault/path).read_bytes()
            copied=self.root/"restored-vault"
            shutil.copytree(self.vault,copied)
            restored=self.root/"restored-state"
            checkpoint.restore(copied,restored,confirm=report["digest"])
        with open_installation(restored) as (i,db):
            lib=Library(i,db)
            self.assertEqual((copied/path).read_bytes(),exact)
            self.assertIn(path.as_posix(),{e["path"] for e in author_views.check_inventory(lib,"reference")})
            self.assertEqual(author_views.refresh_topics(lib,"reference")["written"],0)
            withdraw(lib,LOCAL_OWNER,first.document_id,first.version_id)
            self.assertFalse((copied/path).exists())
