"""Owner review policy, provisional reuse, manual edits and publication fences."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime,timezone
from pathlib import Path
import tempfile
import unittest

from docsrc.core import semantic_pipeline as pipeline, semantic_review as review, author_views
from docsrc.core.catalog import Catalog,Selection
from docsrc.core.collection_transfer import _check_tables
from docsrc.core.commands import Actor,Conflict,CoreError,IntakeRequest,LOCAL_OWNER
from docsrc.core.deletion import withdraw
from docsrc.core.installation import initialize,open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy,Artifact,DocumentMetadata,DocumentPacket,Provenance,DocumentIdentity
from docsrc.core.semantic import Taxonomy,Topic
from docsrc.core.semantic_provider import Inference
from docsrc.core.semantic_registry import SemanticRegistry

C="reference"


def proposed(path):
    return {"path":path,"label":path.split("/")[-1],"description":"Synthetic research scope","aliases":[]}


class SemanticReviewTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.state=root/"state"
        self.vault=root/"vault"
        initialize(self.state,self.vault)

    def save(self,lib,key,body="Synthetic source text.",request=None,tags=("manual",),authors=("HF",)):
        packet=DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(key,authors=authors,tags=tags),
            body.encode(),(Artifact("original",key+".txt","text/plain",body.encode()),),
            "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
        return lib.save(LOCAL_OWNER,IntakeRequest(request or key,C,AdmissionPolicy.AUTO_SAVE,packet))

    def revision(self,lib):
        return SemanticRegistry(lib.db).taxonomy(LOCAL_OWNER,C)[0]

    def mode(self,lib,mode):
        return review.configure(lib,LOCAL_OWNER,C,self.revision(lib),mode)

    def classify(self,lib,paths,additions=(),*,limit=1):
        p=pipeline.prepare(lib,LOCAL_OWNER,C,Selection(),"codex",max_input_tokens=40000,max_documents=limit)
        self.assertIsNotNone(p["batch"])
        response={"new_topics":[proposed(path) for path in additions],
                  "documents":[{"version_id":d["version_id"],"topics":paths,"summary":"Synthetic summary."}
                               for d in p["payload"]["documents"]]}
        out=pipeline.complete(lib,LOCAL_OWNER,C,p["batch"]["id"],asdict(Inference(response,10,10,None)))
        self.assertEqual(out["state"],"succeeded")
        self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,C)["failures"],[])
        return p

    def edit(self,lib,item,tags,revision=None):
        return review.save_documents(lib,LOCAL_OWNER,C,self.revision(lib) if revision is None else revision,[
            {**{key:item[key] for key in ("document_id","version_id","job_id")},"tags":tags}])

    def test_document_author_filter_matches_author_instead_of_title(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"Case study",request="case-study",authors=("Example Author",))
            self.save(lib,"About Example Author","Another document about that author.",request="about-author")
            self.classify(lib,[],limit=2)
            matching=review.documents(lib,LOCAL_OWNER,C,pending=False,query="author:Example Author")
            self.assertEqual([item["title"] for item in matching["items"]],["Case study"])
            keyword=review.documents(lib,LOCAL_OWNER,C,pending=False,query="Example Author")
            self.assertEqual(keyword["total"],2)

    def test_unrelated_tag_and_document_edits_leave_running_index_batch_valid(self):
        from docsrc.core.tag_edit import edit_branches
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.mode(lib,"automatic")
            review.seed_topics(lib,LOCAL_OWNER,C,self.revision(lib),["finance","elsewhere"])
            a=self.save(lib,"a",tags=("manual/old",))
            self.classify(lib,["finance"])
            b=self.save(lib,"b",tags=("busy/old",))
            pending=pipeline.prepare(lib,LOCAL_OWNER,C,Selection(),"codex",max_input_tokens=40000)
            batch=pending["batch"]
            self.assertEqual(batch["version_ids"],(b.version_id,))
            change=edit_branches(lib,LOCAL_OWNER,C,["manual/old"],destination="manual/new",tag_origin="manual")
            self.assertTrue(change["can_apply"],change)
            self.assertEqual(edit_branches(lib,LOCAL_OWNER,C,["manual/old"],destination="manual/new",
                tag_origin="manual",confirm=change["digest"])["status"],"completed")
            overlap=edit_branches(lib,LOCAL_OWNER,C,["busy/old"],destination="busy/new",tag_origin="manual")
            self.assertFalse(overlap["can_apply"])
            row=review.documents(lib,LOCAL_OWNER,C,pending=False)["items"][0]
            self.assertEqual(row["document_id"],a.document_id)
            self.edit(lib,row,["elsewhere"])
            with self.assertRaisesRegex(Conflict,"running taxonomy job"):
                self.edit(lib,row,["new-topic"])
            response={"new_topics":[],"documents":[{"version_id":b.version_id,"topics":["finance"],
                                                     "summary":"Synthetic summary."}]}
            self.assertEqual(pipeline.complete(lib,LOCAL_OWNER,C,batch["id"],
                asdict(Inference(response,10,10,None)))["state"],"succeeded")
            self.assertEqual([r["document_id"] for r in Catalog(lib).rows(
                LOCAL_OWNER,Selection(tags=("manual/new",)),C)],[a.document_id])

    def test_tag_branch_update_and_delete_preserve_other_assignments(self):
        from docsrc.core.tag_edit import edit_branches
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            self.mode(lib,"automatic")
            review.seed_topics(lib,LOCAL_OWNER,C,self.revision(lib),["finance/rates/us","elsewhere"])
            a=self.save(lib,"a",tags=("finance/rates/us","keep"))
            b=self.save(lib,"b",tags=("manual",))
            self.classify(lib,["finance/rates/us","elsewhere"],limit=2)
            old_a=lib.read_markdown(LOCAL_OWNER,a.document_id,C)
            old_b=lib.read_markdown(LOCAL_OWNER,b.document_id,C)
            catalog=Catalog(lib)
            preview=edit_branches(lib,LOCAL_OWNER,C,["finance"],destination="markets")
            self.assertEqual(preview["summary"]["manual_sources"],1)
            self.assertEqual(preview["summary"]["semantic_assignments"],2)
            self.assertTrue(preview["can_apply"],preview["blockers"])
            with self.assertRaises(Conflict):
                edit_branches(lib,LOCAL_OWNER,C,["finance"],destination="elsewhere")
            with self.assertRaises(Conflict):
                edit_branches(lib,LOCAL_OWNER,C,["finance"],destination="markets",confirm="0"*64)
            result=edit_branches(lib,LOCAL_OWNER,C,["finance"],destination="markets",confirm=preview["digest"])
            self.assertEqual(result["status"],"completed",result)
            self.assertEqual(result["publication"]["failures"],[])
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(tags=("markets",)),C)),2)
            self.assertEqual(catalog.rows(LOCAL_OWNER,Selection(tags=("finance",)),C),[])
            self.assertEqual(reg.status(LOCAL_OWNER,C)["indexed"],2)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,a.document_id,C,version_id=a.version_id),old_a)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,b.document_id,C),old_b)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],3)
            preview=edit_branches(lib,LOCAL_OWNER,C,["markets","markets/rates"])
            self.assertEqual(preview["paths"],["markets"])
            result=edit_branches(lib,LOCAL_OWNER,C,["markets"],confirm=preview["digest"])
            self.assertEqual(result["status"],"completed",result)
            self.assertEqual(result["publication"]["failures"],[])
            self.assertEqual(catalog.rows(LOCAL_OWNER,Selection(tags=("markets",)),C),[])
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(tags=("elsewhere",)),C)),2)
            self.assertEqual(reg.status(LOCAL_OWNER,C)["indexed"],2)
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],2)
            self.assertNotIn(b'"markets/rates/us"',(self.vault/a.markdown_path).read_bytes())
            self.assertNotIn(b'"markets/rates/us"',(self.vault/b.markdown_path).read_bytes())
            self.assertIn(b'"keep"',(self.vault/a.markdown_path).read_bytes())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_tag_origin_filters_and_scoped_branch_changes(self):
        from docsrc.core.tag_edit import edit_branches
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            self.mode(lib,"automatic")
            review.seed_topics(lib,LOCAL_OWNER,C,self.revision(lib),["finance/rates/us","other"])
            a=self.save(lib,"a",tags=("finance","finance/rates/us","finance/rates/eu","manual-only"))
            b=self.save(lib,"b",tags=())
            self.classify(lib,["finance/rates/us","other"],limit=2)
            c=self.save(lib,"c",tags=("finance/rates/eu",))
            self.save(lib,"untagged",tags=())
            catalog=Catalog(lib)
            self.assertEqual({r["tag"]:r["sources"] for r in catalog.tags(LOCAL_OWNER,C)["items"]},
                             {"finance":1,"finance/rates/us":2,"finance/rates/eu":2,"manual-only":1,"other":2})
            self.assertEqual({r["tag"] for r in catalog.tags(LOCAL_OWNER,C,tag_origin="manual")["items"]},
                             {"finance","finance/rates/us","finance/rates/eu","manual-only"})
            self.assertEqual({r["tag"] for r in catalog.tags(LOCAL_OWNER,C,tag_origin="semantic")["items"]},
                             {"finance/rates/us","other"})
            def found(origin, tags=()):
                return {r["document_id"] for r in catalog.search(LOCAL_OWNER,Selection(tags=tags),C,
                                                              tag_origin=origin)["items"]}
            self.assertEqual(found("all",("finance",)),{a.document_id,b.document_id,c.document_id})
            self.assertEqual(found("manual",("finance",)),{a.document_id,c.document_id})
            self.assertEqual(found("semantic",("finance",)),{a.document_id,b.document_id})
            self.assertEqual(found("manual"),{a.document_id,c.document_id})
            self.assertEqual(found("semantic"),{a.document_id,b.document_id})
            self.assertEqual(found("semantic",("manual-only",)),set())
            self.assertEqual(found("manual",("other",)),set())
            expected_counts={
                "all":{"finance":3,"finance/rates":3,"finance/rates/us":2,
                       "finance/rates/eu":2,"manual-only":1,"other":2},
                "manual":{"finance":2,"finance/rates":2,"finance/rates/us":1,
                          "finance/rates/eu":2,"manual-only":1},
                "semantic":{"finance":2,"finance/rates":2,"finance/rates/us":2,"other":2},
            }
            for origin,expected in expected_counts.items():
                inventory=catalog.tags(LOCAL_OWNER,C,tag_origin=origin,include_descendants=True)
                counts={r["tag"]:r["sources"] for r in inventory["items"]}
                self.assertEqual(inventory["document_count"],len(found(origin)))
                self.assertEqual(inventory["document_count"],4 if origin=="all" else 2)
                self.assertEqual(counts,expected)
                for path,count in counts.items():
                    self.assertEqual(count,len(found(origin,(path,))))
            plan=edit_branches(lib,LOCAL_OWNER,C,["finance/rates/us"],tag_origin="semantic")
            self.assertEqual(plan["summary"]["manual_sources"],0)
            self.assertEqual(plan["summary"]["semantic_assignments"],2)
            with self.assertRaises(Conflict):
                edit_branches(lib,LOCAL_OWNER,C,["finance/rates/us"],tag_origin="all",confirm=plan["digest"])
            result=edit_branches(lib,LOCAL_OWNER,C,["finance/rates/us"],tag_origin="semantic",confirm=plan["digest"])
            self.assertEqual(result["status"],"completed",result)
            self.assertEqual(found("manual",("finance/rates/us",)),{a.document_id})
            self.assertEqual(found("semantic",("finance/rates/us",)),set())
            plan=edit_branches(lib,LOCAL_OWNER,C,["finance"],tag_origin="manual",destination="markets")
            self.assertEqual(plan["summary"]["semantic_topics"],0)
            result=edit_branches(lib,LOCAL_OWNER,C,["finance"],tag_origin="manual",
                                 destination="markets",confirm=plan["digest"])
            self.assertEqual(result["status"],"completed",result)
            self.assertEqual(found("manual",("markets",)),{a.document_id,c.document_id})
            self.assertEqual(found("semantic",("other",)),{a.document_id,b.document_id})
            self.assertIn("finance",reg.taxonomy(LOCAL_OWNER,C)[1].by_path)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_tag_branch_preview_blocks_historical_match_without_writes(self):
        from docsrc.core.tag_edit import edit_branches
        from docsrc.core.metadata_edit import MetadataEdit,correct_metadata
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            a=self.save(lib,"a",tags=("manual",))
            updated=correct_metadata(lib,LOCAL_OWNER,
                MetadataEdit(a.document_id,a.version_id,"add-tag",tags=("manual","extra")),C)
            before=lib.read_markdown(LOCAL_OWNER,a.document_id,C)
            plan=edit_branches(lib,LOCAL_OWNER,C,["extra"])
            self.assertFalse(plan["can_apply"])
            self.assertIn("historical version",str(plan["blockers"]))
            with self.assertRaises(Conflict):
                edit_branches(lib,LOCAL_OWNER,C,["extra"],confirm=plan["digest"])
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,a.document_id,C),before)
            self.assertEqual(db.execute("SELECT current_version_id FROM documents WHERE id=?",
                                        (a.document_id,)).fetchone()[0],updated.version_id)

    def test_tag_branch_delete_includes_pending_and_preserves_other_collection(self):
        from docsrc.core.tag_edit import edit_branches
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            review.seed_topics(lib,LOCAL_OWNER,C,self.revision(lib),["finance","other"])
            self.mode(lib,"review-new")
            a=self.save(lib,"a")
            self.classify(lib,["finance","finance/pending","other"],["finance/pending"])
            self.assertEqual(reg.status(LOCAL_OWNER,C)["pending_review_documents"],1)
            with db: db.execute("INSERT INTO collections VALUES ('private')")
            actor=Actor("other",frozenset({"private"}),can_save=True,can_manage_identity=True)
            packet=DocumentPacket(DocumentIdentity("file","private"),DocumentMetadata("Private",tags=("finance",)),
                b"Private fixture",(Artifact("original","private.txt","text/plain",b"Private fixture"),),
                "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
            lib.save(actor,IntakeRequest("private-save","private",AdmissionPolicy.AUTO_SAVE,packet))
            old=lib.read_markdown(LOCAL_OWNER,a.document_id,C)
            plan=edit_branches(lib,LOCAL_OWNER,C,["finance"])
            self.assertEqual(plan["summary"]["pending_assignments"],1)
            result=edit_branches(lib,LOCAL_OWNER,C,["finance"],confirm=plan["digest"])
            self.assertEqual(result["status"],"completed")
            self.assertEqual(reg.status(LOCAL_OWNER,C)["pending_review_documents"],0)
            self.assertEqual(reg.status(LOCAL_OWNER,C)["provisional_topics"],0)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,a.document_id,C),old)
            self.assertEqual(len(Catalog(lib).rows(LOCAL_OWNER,Selection(tags=("other",)),C)),1)
            self.assertEqual(len(Catalog(lib).rows(actor,Selection(tags=("finance",)),"private")),1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_review_new_cross_batch_approval_and_rename(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            reg.replace_taxonomy(LOCAL_OWNER,C,0,Taxonomy((Topic("a"*32,"finance","Finance","Financial systems"),)))
            self.mode(lib,"review-new")
            a=self.save(lib,"a")
            self.classify(lib,["finance","finance/liquidity"],["finance/liquidity"])
            b=self.save(lib,"b")
            p=self.classify(lib,["finance/liquidity"])
            self.assertEqual(next(t for t in p["payload"]["topics"] if isinstance(t,dict) and t["path"]=="finance/liquidity")["approval"],"provisional")
            self.assertEqual(reg.status(LOCAL_OWNER,C)["indexed"],2)
            self.assertEqual(reg.status(LOCAL_OWNER,C)["pending_review_documents"],2)
            # The child is the only proposed membership. Its approved
            # ancestor must not leak into the active set while it is pending.
            self.assertEqual(reg.classification(LOCAL_OWNER,C,a.document_id).topic_ids,())
            self.assertEqual(reg.classification(LOCAL_OWNER,C,b.document_id).topic_ids,())
            with self.assertRaises(CoreError):
                Catalog(lib).rows(LOCAL_OWNER,Selection(topics=("finance/liquidity",)),C)
            self.assertEqual(Catalog(lib).rows(LOCAL_OWNER,Selection(tags=("finance/liquidity",)),C),[])
            self.assertNotIn(b'"finance/liquidity"',(self.vault/a.markdown_path).read_bytes())
            self.assertIsNone(pipeline.prepare(lib,LOCAL_OWNER,C,Selection(),"codex",
                max_input_tokens=40000)["batch"])
            original=lib.read_markdown(LOCAL_OWNER,a.document_id,C)
            topic=next(t for t in review.topics(lib,LOCAL_OWNER,C)["items"] if t["provisional"])
            self.assertEqual(topic["pending_sources"],2)
            revision=self.revision(lib)
            with self.assertRaises(Conflict):
                review.resolve_topic(lib,LOCAL_OWNER,C,revision-1,topic["id"],"approve")
            out=review.resolve_topic(lib,LOCAL_OWNER,C,revision,topic["id"],"approve",
                                     path="finance/dollar-liquidity",label="Dollar liquidity")
            self.assertEqual(out["changed_sources"],2)
            self.assertEqual(out["pending_review_documents"],0)
            self.assertEqual(len(Catalog(lib).rows(LOCAL_OWNER,Selection(topics=("finance/dollar-liquidity",)),C)),2)
            for receipt in (a,b):
                note=(self.vault/receipt.markdown_path).read_bytes()
                self.assertIn(b'"finance/dollar-liquidity"',note)
                self.assertNotIn(b'"finance/liquidity"',note)
                self.assertIn(b'"manual"',note)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,a.document_id,C),original)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],2)
            _check_tables(db)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_ai_ancestor_pruning_preserves_manual_tags_and_review_choices(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            self.mode(lib,"review-all")
            paths=["energy","energy/security","energy/security/reserves",
                   "energy/security/supply","energy-security"]
            review.seed_topics(lib,LOCAL_OWNER,C,self.revision(lib),paths)
            a=self.save(lib,"a",tags=("energy",))
            accepted=lib.read_markdown(LOCAL_OWNER,a.document_id,C)
            self.classify(lib,paths)
            data=review.documents(lib,LOCAL_OWNER,C)
            item=data["items"][0]
            expected=["energy-security","energy/security/reserves","energy/security/supply"]
            self.assertEqual(item["pending"],expected)
            self.assertEqual(item["approved"],[])
            self.assertEqual(set(reg.taxonomy(LOCAL_OWNER,C)[1].by_path),set(paths))
            self.assertIn(b'"energy"',accepted)
            # The owner may deliberately assign both a parent and child.
            chosen=sorted(["energy",*expected])
            self.edit(lib,item,chosen)
            self.assertEqual(review.documents(lib,LOCAL_OWNER,C,pending=False)["items"][0]["approved"],chosen)
            active=reg.classification(LOCAL_OWNER,C,a.document_id)
            visible=(self.vault/a.markdown_path).read_bytes()
            prepared=pipeline.prepare(lib,LOCAL_OWNER,C,Selection(),"codex",
                max_input_tokens=40000,version_ids=(a.version_id,),refresh=True)
            response={"new_topics":[],"documents":[
                {"version_id":a.version_id,"topics":paths,"summary":"Reindexed summary."}]}
            out=pipeline.complete(lib,LOCAL_OWNER,C,prepared["batch"]["id"],
                                  asdict(Inference(response,10,10,None)))
            self.assertEqual(out["state"],"succeeded")
            item=review.documents(lib,LOCAL_OWNER,C,reindex_only=True)["items"][0]
            self.assertEqual(item["pending"],expected)
            self.assertEqual(item["approved"],chosen)
            self.assertEqual(item["reindex"]["before_tags"],chosen)
            self.assertEqual(item["reindex"]["proposed_tags"],expected)
            self.assertEqual(reg.classification(LOCAL_OWNER,C,a.document_id),active)
            self.assertEqual((self.vault/a.markdown_path).read_bytes(),visible)
            self.edit(lib,item,chosen)
            self.assertEqual(review.documents(lib,LOCAL_OWNER,C,pending=False)["items"][0]["approved"],chosen)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,a.document_id,C),accepted)
            self.assertEqual(Catalog(lib).rows(LOCAL_OWNER,Selection(),C)[0]["metadata"]["tags"],["energy"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_confirmed_reset_makes_rejected_document_eligible_without_new_source_version(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            a=self.save(lib,"a")
            self.classify(lib,["unwanted"],["unwanted"])
            topic=next(t for t in review.topics(lib,LOCAL_OWNER,C)["items"] if t["path"]=="unwanted")
            review.resolve_topic(lib,LOCAL_OWNER,C,self.revision(lib),topic["id"],"reject")
            self.assertEqual(reg.status(LOCAL_OWNER,C)["indexed"],1)
            b=self.save(lib,"b")
            self.classify(lib,["wanted"],["wanted"])
            original=lib.read_markdown(LOCAL_OWNER,a.document_id,C)
            plan=review.reset_indexing(lib,LOCAL_OWNER,C,Selection(),document_ids=(a.document_id,))
            self.assertEqual(plan["count"],1)
            self.assertFalse(plan["applied"])
            self.assertEqual(reg.status(LOCAL_OWNER,C)["indexed"],2)
            with self.assertRaises(Conflict):
                review.reset_indexing(lib,LOCAL_OWNER,C,Selection(),document_ids=(a.document_id,),confirm="0"*64)
            result=review.reset_indexing(lib,LOCAL_OWNER,C,Selection(),document_ids=(a.document_id,),confirm=plan["digest"])
            self.assertTrue(result["applied"])
            self.assertEqual(reg.status(LOCAL_OWNER,C)["indexed"],1)
            self.assertEqual((self.vault/a.markdown_path).read_bytes(),original)
            self.assertIsNotNone(reg.classification(LOCAL_OWNER,C,b.document_id))
            p=pipeline.prepare(lib,LOCAL_OWNER,C,Selection(),"codex",max_input_tokens=40000)
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[a.version_id])
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_large_seed_import_normalizes_lines_and_has_no_topic_count_ceiling(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            paths=[f"  finance/topic-{n:04d} \t" for n in range(2100)]
            result=review.seed_topics(lib,LOCAL_OWNER,C,0,["",*paths," finance/topic-0000 ", " \t "])
            self.assertEqual(result["created"],2101)
            revision,taxonomy=reg.taxonomy(LOCAL_OWNER,C)
            self.assertEqual(len(taxonomy.by_id),2101)
            self.assertEqual(reg.status(LOCAL_OWNER,C)["indexed"],0)
            self.assertEqual(review.seed_topics(lib,LOCAL_OWNER,C,revision,[" finance/topic-0000 "])["created"],0)
            with self.assertRaisesRegex(review.SeedTopicsError,"line 3"):
                review.seed_topics(lib,LOCAL_OWNER,C,revision,["new-root"," ","bad path"])
            self.assertEqual(reg.taxonomy(LOCAL_OWNER,C)[0],revision)
            self.assertNotIn("new-root",reg.taxonomy(LOCAL_OWNER,C)[1].by_path)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_seed_and_global_edits_keep_membership_and_approval_independent(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            seeded=review.seed_topics(lib,LOCAL_OWNER,C,0,["finance/markets","geopolitics"])
            self.assertEqual(seeded["created"],3)
            self.assertEqual(reg.status(LOCAL_OWNER,C)["indexed"],0)
            tax=review.topics(lib,LOCAL_OWNER,C)["items"]
            self.assertTrue(all(not t["provisional"] and t["direct_sources"]==0 for t in tax))
            a=self.save(lib,"a")
            p=self.classify(lib,["finance/markets","finance/funding"],["finance/funding"])
            self.assertIn("geopolitics",p["payload"]["topics"])
            b=self.save(lib,"b")
            self.classify(lib,["finance/funding"])
            original=next(t for t in review.topics(lib,LOCAL_OWNER,C)["items"] if t["path"]=="finance/funding")
            out=review.resolve_topic(lib,LOCAL_OWNER,C,self.revision(lib),original["id"],"edit",
                                     path="economics/liquidity",label="Liquidity")
            self.assertEqual(out["changed_sources"],0)
            self.assertEqual(out["pending_review_documents"],2)
            all_topics=review.topics(lib,LOCAL_OWNER,C)["items"]
            renamed=next(t for t in all_topics if t["path"]=="economics/liquidity")
            self.assertEqual(renamed["id"],original["id"])
            self.assertTrue(renamed["provisional"])
            self.assertTrue(next(t for t in all_topics if t["path"]=="economics")["provisional"])
            self.assertEqual(renamed["pending_sources"],2)
            for item in review.documents(lib,LOCAL_OWNER,C)["items"]:
                self.assertEqual(item["pending"],["economics/liquidity"])
            with self.assertRaisesRegex(review.SeedTopicsError,"Line 1.*provisional"):
                review.seed_topics(lib,LOCAL_OWNER,C,self.revision(lib),["economics/policy"])
            self.assertNotIn(b'"economics/liquidity"',(self.vault/a.markdown_path).read_bytes())
            review.resolve_topic(lib,LOCAL_OWNER,C,self.revision(lib),original["id"],"approve")
            self.assertEqual(reg.status(LOCAL_OWNER,C)["pending_review_documents"],0)
            for receipt in (a,b):
                self.assertIn(b'"economics/liquidity"',(self.vault/receipt.markdown_path).read_bytes())
            author_views.refresh(lib,C,enable=True)
            approved=next(t for t in review.topics(lib,LOCAL_OWNER,C)["items"] if t["path"]=="economics")
            out=review.resolve_topic(lib,LOCAL_OWNER,C,self.revision(lib),approved["id"],"edit",path="macro",label="Macro")
            self.assertEqual(out["changed_sources"],2)
            for receipt in (a,b):
                note=(self.vault/receipt.markdown_path).read_bytes()
                self.assertIn(b'"macro/liquidity"',note)
                self.assertNotIn(b'"economics/liquidity"',note)
            self.assertEqual(len(Catalog(lib).rows(LOCAL_OWNER,Selection(topics=("macro",)),C)),2)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            _check_tables(db)

    def test_review_all_global_definition_approval_does_not_commit_other_documents(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            self.mode(lib,"review-all")
            a=self.save(lib,"a");b=self.save(lib,"b")
            self.classify(lib,["markets/funding"],["markets","markets/funding"],limit=2)
            topic=next(t for t in review.topics(lib,LOCAL_OWNER,C)["items"] if t["path"]=="markets/funding")
            out=review.resolve_topic(lib,LOCAL_OWNER,C,self.revision(lib),topic["id"],"approve")
            self.assertEqual(out["provisional_topics"],0)
            self.assertEqual(out["changed_sources"],0)
            self.assertEqual(out["pending_review_documents"],2)
            self.assertEqual(Catalog(lib).rows(LOCAL_OWNER,Selection(tags=("markets",)),C),[])
            items=review.documents(lib,LOCAL_OWNER,C)["items"]
            item=next(x for x in items if x["document_id"]==a.document_id)
            rev=self.revision(lib)
            self.edit(lib,item,["markets/funding","economics/policy"])
            self.assertEqual(reg.status(LOCAL_OWNER,C)["pending_review_documents"],1)
            self.assertEqual(Catalog(lib).rows(LOCAL_OWNER,Selection(tags=("markets",)),C)[0]["document_id"],a.document_id)
            self.assertIn(b'"economics/policy"',(self.vault/a.markdown_path).read_bytes())
            self.assertEqual(reg.classification(LOCAL_OWNER,C,b.document_id).topic_ids,())
            with self.assertRaises(Conflict):
                self.edit(lib,item,[],revision=rev)
            all_docs=review.documents(lib,LOCAL_OWNER,C,pending=False)["items"]
            item=next(x for x in all_docs if x["document_id"]==a.document_id)
            self.edit(lib,item,[])
            self.assertEqual(reg.classification(LOCAL_OWNER,C,a.document_id).topic_ids,())
            self.assertNotIn(b'"markets/funding"',(self.vault/a.markdown_path).read_bytes())
            self.assertIn(b'"manual"',(self.vault/a.markdown_path).read_bytes())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_global_merge_reject_and_mode_switch(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);reg=SemanticRegistry(db)
            reg.replace_taxonomy(LOCAL_OWNER,C,0,Taxonomy((Topic("a"*32,"finance","Finance","Financial systems"),)))
            self.mode(lib,"review-new")
            a=self.save(lib,"a")
            self.classify(lib,["finance/credit","finance/irrelevant"],["finance/credit","finance/irrelevant"])
            self.mode(lib,"automatic")
            b=self.save(lib,"b")
            self.classify(lib,["finance/credit"])
            topics={t["path"]:t for t in review.topics(lib,LOCAL_OWNER,C)["items"]}
            review.resolve_topic(lib,LOCAL_OWNER,C,self.revision(lib),topics["finance/credit"]["id"],"merge",target_id="a"*32)
            review.resolve_topic(lib,LOCAL_OWNER,C,self.revision(lib),topics["finance/irrelevant"]["id"],"reject")
            self.assertEqual(review.review_status(db,C)["pending_review_documents"],0)
            for receipt in (a,b):
                self.assertEqual(reg.classification(LOCAL_OWNER,C,receipt.document_id).topic_ids,("a"*32,))
            self.assertEqual(review.review_status(db,C)["provisional_topics"],0)

    def test_pending_reviews_survive_checkpoint_and_remain_private(self):
        from docsrc.core import checkpoint
        from docsrc.core.collection_transfer import _row_manifest
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.mode(lib,"review-new")
            receipt=self.save(lib,"a")
            self.classify(lib,["funding"],["funding"])
            state=review.documents(lib,LOCAL_OWNER,C)
            manifest=_row_manifest(db,C)
            self.assertEqual(manifest["semantic_review_documents"]["count"],1)
            self.assertEqual(manifest["semantic_pending_assignments"]["count"],1)
            self.assertEqual(manifest["semantic_provisional_topics"]["count"],1)
            saved=checkpoint.create(lib)
            self.assertTrue(saved["restore_ready"])
            restored=self.state.parent/"restored"
            checkpoint.restore(self.vault,restored,confirm=saved["digest"])
            with open_installation(restored) as (ri,rdb):
                rlib=Library(ri,rdb)
                self.assertEqual(review.documents(rlib,LOCAL_OWNER,C),state)
                self.assertEqual(review.review_status(rdb,C)["provisional_topics"],1)
                self.assertEqual(Catalog(rlib).rows(LOCAL_OWNER,Selection(tags=("funding",)),C),[])
                self.assertEqual(rdb.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_revised_document_keeps_approved_tags_during_review(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.mode(lib,"automatic")
            first=self.save(lib,"a")
            self.classify(lib,["funding"],["funding"])
            self.mode(lib,"review-all")
            revised=self.save(lib,"a","Changed.",request="revision")
            self.save(lib,"b")
            self.classify(lib,["rates"],["rates"],limit=2)
            items=review.documents(lib,LOCAL_OWNER,C)["items"]
            self.assertEqual(len(items),2)
            item=next(r for r in items if r["document_id"]==first.document_id)
            self.assertEqual(item["approved"],["funding"])
            self.assertEqual(item["pending"],["rates"])
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,query="tag:funding")["total"],1)
            self.edit(lib,item,["rates"])
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,query="tag:funding")["total"],0)
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,query="tag:rates")["items"][0]["version_id"],revised.version_id)

    def test_revision_withdrawal_and_collection_scope(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.mode(lib,"review-new")
            receipt=self.save(lib,"a")
            self.classify(lib,["funding"],["funding"])
            item=review.documents(lib,LOCAL_OWNER,C)["items"][0]
            self.save(lib,"a","Revised text.",request="revision")
            self.assertEqual(review.documents(lib,LOCAL_OWNER,C)["items"],[])
            with self.assertRaises(Conflict):
                self.edit(lib,item,["funding"])
            self.classify(lib,["funding"])
            item=review.documents(lib,LOCAL_OWNER,C)["items"][0]
            withdraw(lib,LOCAL_OWNER,item["document_id"],item["version_id"],C)
            self.assertEqual(review.documents(lib,LOCAL_OWNER,C)["items"],[])
            with self.assertRaises(Conflict):
                self.edit(lib,item,["funding"])
            with self.assertRaises(CoreError):
                review.topics(lib,Actor("reader",frozenset({C})),C)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
