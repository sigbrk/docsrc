"""Topic and FTS union, current-version fences and original-text semantic exports."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core import checkpoint, semantic_pipeline as pipeline
from docsrc.core.catalog import Catalog, Selection
from docsrc.core.commands import CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.deletion import withdraw
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.semantic import Taxonomy, Topic
from docsrc.core.semantic_registry import SemanticRegistry
from docsrc.export.service import ExportOptions, prepare_export


class SemanticRetrievalTest(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root=Path(folder.name)
        self.state=root/"state"
        self.vault=root/"vault"
        initialize(self.state,self.vault)

    def save(self,lib,key,text,*,author="HF",collection="reference",request=None,tags=()):
        actor=local_collection_actor(lib.db,collection)
        packet=DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(key,authors=(author,),tags=tags),
            text.encode(),(Artifact("original",key+".txt","text/plain",text.encode()),),
            "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
        return lib.save(actor,IntakeRequest(request or key,collection,AdmissionPolicy.AUTO_SAVE,packet))

    def seed(self,lib):
        root=Topic("a"*32,"monetary","Monetary","Funding conditions")
        liquidity=Topic("b"*32,"monetary/liquidity","Dollar liquidity","Availability of dollar funding",("USD funding stress",))
        trade=Topic("c"*32,"trade","Trade","Trade flows")
        reg=SemanticRegistry(lib.db)
        rev=reg.replace_taxonomy(LOCAL_OWNER,"reference",0,Taxonomy((root,liquidity,trade)))
        semantic=self.save(lib,"semantic","Banks are finding it harder to roll over offshore liabilities.")
        summary=self.save(lib,"summary","Foreign exchange lines have narrowed.")
        lexical=self.save(lib,"lexical","Dollar liquidity conditions are deteriorating.")
        unrelated=self.save(lib,"unrelated","Orchards are expanding.")
        other=self.save(lib,"other","Dollar liquidity conditions.",author="Other")
        job=reg.claim(LOCAL_OWNER,"reference",rev,(semantic.version_id,summary.version_id,unrelated.version_id),"mock")
        reg.complete(LOCAL_OWNER,"reference",job.id,{"documents":[
            {"version_id":semantic.version_id,"topic_ids":[liquidity.id],"summary":"Credit contraction."},
            {"version_id":summary.version_id,"topic_ids":[trade.id],"summary":"Dollar liquidity pressures."},
            {"version_id":unrelated.version_id,"topic_ids":[trade.id],"summary":"Fruit production."}]})
        pipeline.publish_pending(lib,LOCAL_OWNER,"reference")
        return semantic,summary,lexical,unrelated,other

    def test_hybrid_union_filters_and_coverage(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            semantic,summary,lexical,unrelated,other=self.seed(lib)
            create_collection(db,"private",library=i.library)
            self.save(lib,"secret","Dollar liquidity private material.",collection="private")
            cat=Catalog(lib)
            scoped=Selection(author=("HF",))
            result=cat.search(LOCAL_OWNER,scoped,query="dollar liquidity")
            rows={r["document_id"]:r for r in result["items"]}
            self.assertEqual(set(rows),{semantic.document_id,summary.document_id,lexical.document_id})
            self.assertTrue(rows[semantic.document_id]["topic_match"])
            self.assertFalse(rows[semantic.document_id]["lexical_match"])
            self.assertTrue(rows[summary.document_id]["summary_match"])
            self.assertTrue(rows[lexical.document_id]["lexical_match"])
            self.assertEqual(result["semantic_coverage"]["sources"],4)
            self.assertEqual(result["semantic_coverage"]["indexed"],3)
            self.assertEqual(result["semantic_coverage"]["unindexed"],1)
            for sel in (Selection(author=("HF",),topics=("monetary",)),
                        Selection(topics=("USD funding stress",)),
                        Selection(tags=("monetary",))):
                matched=cat.search(LOCAL_OWNER,sel)
                self.assertEqual([r["document_id"] for r in matched["items"]],[semantic.document_id])
                self.assertIn("monetary/liquidity",matched["items"][0]["semantic_tags"])
            with self.assertRaises(CoreError):
                cat.search(LOCAL_OWNER,Selection(topics=("missing topic",)))
            tags={r["tag"]:r["sources"] for r in cat.tags(LOCAL_OWNER)["items"]}
            self.assertEqual(tags["monetary/liquidity"],1)
            self.assertEqual(tags["trade"],2)
            first=cat.search(LOCAL_OWNER,scoped,query="dollar liquidity",limit=1)
            rest=cat.search(LOCAL_OWNER,scoped,query="dollar liquidity",limit=2,offset=1)
            self.assertEqual(first["next_offset"],1)
            self.assertEqual(len(rest["items"]),2)
            self.assertNotIn(first["items"][0]["document_id"],{r["document_id"] for r in rest["items"]})

    def test_manual_and_semantic_tags_share_paths_without_double_counting(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            root=Topic("a"*32,"monetary","Monetary","Funding conditions")
            child=Topic("b"*32,"monetary/liquidity","Liquidity","Funding availability")
            reg=SemanticRegistry(db)
            rev=reg.replace_taxonomy(LOCAL_OWNER,"reference",0,Taxonomy((root,child)))
            both=self.save(lib,"both","Funding analysis.",tags=(child.path,"manual/scope"))
            generated=self.save(lib,"generated","Funding research.")
            manual=self.save(lib,"manual","A manually tagged source.",tags=(child.path,"manual/scope"))
            self.save(lib,"outside","Unrelated source.")
            job=reg.claim(LOCAL_OWNER,"reference",rev,(both.version_id,generated.version_id),"mock")
            reg.complete(LOCAL_OWNER,"reference",job.id,{"documents":[
                {"version_id":r.version_id,"topic_ids":[child.id],"summary":"Funding."}
                for r in (both,generated)]})
            self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,"reference")["published"],2)
            cat=Catalog(lib)
            selected=cat.search(LOCAL_OWNER,Selection(tags=("monetary",)))
            self.assertEqual({r["document_id"] for r in selected["items"]},
                             {both.document_id,generated.document_id,manual.document_id})
            self.assertEqual(selected["semantic_coverage"]["sources"],4)
            self.assertEqual(selected["semantic_coverage"]["indexed"],2)
            exact=cat.search(LOCAL_OWNER,Selection(topics=(child.path,)))
            self.assertEqual({r["document_id"] for r in exact["items"]},
                             {both.document_id,generated.document_id})
            scoped=cat.search(LOCAL_OWNER,Selection(tags=("manual","monetary")))
            self.assertEqual({r["document_id"] for r in scoped["items"]},{both.document_id,manual.document_id})
            self.assertEqual(scoped["semantic_coverage"]["sources"],2)
            self.assertEqual(scoped["semantic_coverage"]["indexed"],1)
            counts={r["tag"]:r["sources"] for r in cat.tags(LOCAL_OWNER)["items"]}
            self.assertEqual(counts[child.path],3)
            note=(self.vault/both.markdown_path).read_bytes()
            self.assertEqual(note.count(b'"monetary/liquidity"'),1)
            self.assertIn(b'"manual/scope"',note)
            export,_=prepare_export(lib,LOCAL_OWNER,ExportOptions(Selection(tags=("monetary",))))
            self.assertEqual(export.sources,3)
            self.assertIn("2/4 scoped sources indexed",export.markdown)

    def test_export_reads_only_candidates_and_keeps_original_evidence(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            semantic,summary,lexical,unrelated,other=self.seed(lib)
            with patch.object(lib,"read_markdown",wraps=lib.read_markdown) as read:
                result,_=prepare_export(lib,LOCAL_OWNER,ExportOptions(
                    Selection(author=("HF",)),query="dollar liquidity",tokens=5000))
            self.assertEqual({c.args[1] for c in read.call_args_list},
                             {semantic.document_id,summary.document_id,lexical.document_id})
            self.assertEqual(result.sources,3)
            self.assertEqual(result.candidate_sources,3)
            self.assertEqual(result.omitted_sources,0)
            self.assertIn("Banks are finding it harder",result.markdown)
            self.assertIn("Foreign exchange lines",result.markdown)
            self.assertIn("Dollar liquidity conditions",result.markdown)
            self.assertNotIn("Credit contraction.",result.markdown)
            self.assertNotIn("Dollar liquidity pressures.",result.markdown)
            self.assertNotIn("Orchards",result.markdown)
            self.assertIn(semantic.version_id,result.markdown)
            self.assertIn("3/4 scoped sources indexed",result.markdown)
            topic_result,_=prepare_export(lib,LOCAL_OWNER,ExportOptions(
                Selection(author=("HF",),topics=("monetary",)),tokens=5000))
            self.assertEqual(topic_result.sources,1)
            self.assertIn(semantic.version_id,topic_result.markdown)
            self.assertIn("3/4 scoped sources indexed",topic_result.markdown)

    def test_approved_topics_follow_edits_until_successful_replacement(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            old,*_=self.seed(lib)
            cat=Catalog(lib)
            reg=SemanticRegistry(db)
            for n in range(2):
                revised=self.save(lib,"semantic",f"Revision {n}.",request=f"edit-{n}",tags=("manual",))
                for selection in (Selection(tags=("monetary",)),Selection(topics=("monetary",))):
                    row,=cat.rows(LOCAL_OWNER,selection,tag_origin="semantic")
                    self.assertEqual(row["version_id"],revised.version_id)
                    self.assertTrue(row["reindex_recommended"])
                    self.assertEqual(row["semantic_tags"],["monetary/liquidity"])
                    self.assertIsNone(row["semantic_summary"])
                    self.assertEqual(row["metadata"]["tags"],["manual"])
                self.assertIn(old.document_id,{r["document_id"] for r in cat.search(
                    LOCAL_OWNER,query="USD funding stress")["items"]})
                self.assertFalse(cat.search(LOCAL_OWNER,query="contraction")["items"])
                self.assertEqual(reg.members(LOCAL_OWNER,"reference","a"*32),[
                    {"document_id":old.document_id,"version_id":revised.version_id,"summary":None}])
            cat.rebuild(LOCAL_OWNER)
            self.assertFalse(cat.search(LOCAL_OWNER,query="contraction")["items"])
            revision,_=reg.taxonomy(LOCAL_OWNER,"reference")
            job=reg.claim(LOCAL_OWNER,"reference",revision,(revised.version_id,),"mock",refresh=True)
            reg.fail(LOCAL_OWNER,"reference",job.id,"provider_error")
            self.assertEqual(cat.search(LOCAL_OWNER,query="tag:monetary")["total"],1)
            self.assertEqual(cat.tags(LOCAL_OWNER,tag_origin="semantic")["document_count"],3)
            job=reg.claim(LOCAL_OWNER,"reference",revision,(revised.version_id,),"mock")
            reg.complete(LOCAL_OWNER,"reference",job.id,{"documents":[
                {"version_id":revised.version_id,"topic_ids":["c"*32],"summary":"Replacement."}]})
            self.assertEqual(cat.search(LOCAL_OWNER,query="tag:monetary")["total"],0)
            row=next(r for r in cat.rows(LOCAL_OWNER,Selection(tags=("trade",))) if r["document_id"]==old.document_id)
            self.assertFalse(row["reindex_recommended"])
            self.assertEqual(row["semantic_summary"],"Replacement.")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_summary_projection_fences_reconcile_and_checkpoint(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            semantic,summary,lexical,unrelated,other=self.seed(lib)
            cat=Catalog(lib)
            scoped=Selection(author=("HF",))
            with db:
                db.execute("DELETE FROM semantic_summary_keywords")
            self.assertEqual(cat.semantic_coverage(LOCAL_OWNER,scoped)["searchable_summaries"],0)
            cat.rebuild(LOCAL_OWNER)
            self.assertEqual(cat.semantic_coverage(LOCAL_OWNER,scoped)["searchable_summaries"],3)
            result=checkpoint.create(lib)
            self.assertTrue(result["restore_ready"])
            restored=self.state.parent/"restored"
            checkpoint.restore(self.vault,restored,confirm=result["digest"])
            with open_installation(restored) as (ri,rdb):
                rcat=Catalog(Library(ri,rdb))
                self.assertEqual(rcat.semantic_coverage(LOCAL_OWNER,scoped)["searchable_summaries"],3)
                self.assertIn(summary.document_id,{r["document_id"] for r in rcat.search(LOCAL_OWNER,scoped,query="dollar liquidity")["items"]})
            replacement=self.save(lib,"summary","New unrelated material.",request="revision")
            withdraw(lib,LOCAL_OWNER,semantic.document_id,semantic.version_id)
            matches=cat.search(LOCAL_OWNER,scoped,query="dollar liquidity")
            self.assertEqual([r["document_id"] for r in matches["items"]],[lexical.document_id])
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_summary_keywords").fetchone()[0],1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
