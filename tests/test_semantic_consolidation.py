"""Model-assisted taxonomy consolidation is reviewable and never rereads corpus text."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docsrc.cli import parser
from docsrc.core import semantic_consolidation as consolidation, semantic_pipeline as pipeline
from docsrc.core.catalog import Selection
from docsrc.core.commands import Conflict, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.semantic import Taxonomy, Topic
from docsrc.core.semantic_provider import Inference
from docsrc.core.semantic_registry import SemanticRegistry
from docsrc.semantic_cli import run_consolidation


def envelope(value):
    return asdict(Inference(value,120,30,0.001))


def topic(path,label,aliases=()):
    return {"path":path,"label":label,"description":"Dollar funding market","aliases":list(aliases)}


class ConsolidationTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.state=self.root/"state"
        self.vault=self.root/"vault"
        initialize(self.state,self.vault)
        from docsrc.core.semantic_review import configure
        with open_installation(self.state) as (i,db):
            configure(Library(i,db),LOCAL_OWNER,"reference",0,"automatic")

    def save(self,library,key,body):
        packet=DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(key,authors=("HF",)),
            body.encode(),(Artifact("original",key+".txt","text/plain",body.encode()),),
            "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
        return library.save(LOCAL_OWNER,IntakeRequest(key,"reference",AdmissionPolicy.AUTO_SAVE,packet))

    def seed(self,library):
        one=self.save(library,"one","Private source body one.")
        two=self.save(library,"two","Private source body two.")
        p=pipeline.prepare(library,LOCAL_OWNER,"reference",Selection(),"openai:fixture",max_input_tokens=40000)
        result={"new_topics":[topic("dollar-liquidity","Dollar liquidity",("Dollar funding",)),
                              topic("usd-funding","USD funding",("USD stress",))],
                "documents":[{"version_id":r.version_id,"topics":[path],"summary":"Summary."}
                             for r,path in ((one,"dollar-liquidity"),(two,"usd-funding"))]}
        self.assertEqual(pipeline.complete(library,LOCAL_OWNER,"reference",p["batch"]["id"],envelope(result))["indexed"],2)
        self.assertEqual(pipeline.publish_pending(library,LOCAL_OWNER,"reference")["published"],2)
        reg=SemanticRegistry(library.db)
        rev,tax=reg.taxonomy(LOCAL_OWNER,"reference")
        return one,two,rev,tax.by_path["dollar-liquidity"],tax.by_path["usd-funding"]

    def proposal(self,library,keep,remove):
        p=consolidation.prepare(library,LOCAL_OWNER,"reference","openai:fixture",max_input_tokens=40000)
        response={"merges":[{"source_id":remove.id,"target_id":keep.id,"reason":"Equivalent scope."}]}
        self.assertNotIn("Private source body",json.dumps(p["payload"]))
        self.assertEqual(set(p["payload"]),{"topics"})
        return consolidation.complete(library,LOCAL_OWNER,"reference",p["job_id"],envelope(response))

    def test_review_apply_and_republish_without_reclassification_or_delivery(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            one,two,rev,keep,remove=self.seed(lib)
            reg=SemanticRegistry(db)
            original=lib.read_markdown(LOCAL_OWNER,two.document_id)
            proposal=self.proposal(lib,keep,remove)
            self.assertEqual(proposal["state"],"succeeded")
            self.assertEqual(reg.taxonomy(LOCAL_OWNER,"reference")[0],rev)
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",two.document_id).topic_ids,(remove.id,))
            pending=consolidation.proposals(lib,LOCAL_OWNER,"reference")["items"]
            self.assertEqual(len(pending),1)
            self.assertFalse(pending[0]["stale"])
            with self.assertRaises(Conflict):
                consolidation.apply(lib,LOCAL_OWNER,"reference",proposal["proposal_id"],"0"*64)
            applied=consolidation.apply(lib,LOCAL_OWNER,"reference",proposal["proposal_id"],proposal["digest"])
            self.assertEqual(applied["taxonomy_revision"],rev+1)
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",two.document_id).topic_ids,(keep.id,))
            _,tax=reg.taxonomy(LOCAL_OWNER,"reference")
            self.assertEqual(tax.resolve("USD stress"),(keep.id,))
            self.assertEqual(tax.resolve("#usd-funding"),(keep.id,))
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["indexed"],2)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["pending_publication"],2)
            self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,"reference")["published"],2)
            note=(self.vault/two.markdown_path).read_bytes()
            self.assertIn(b'"dollar-liquidity"',note)
            self.assertNotIn(b'"usd-funding"',note)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,two.document_id),original)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],2)
            self.assertEqual(consolidation.apply(lib,LOCAL_OWNER,"reference",proposal["proposal_id"],proposal["digest"])["state"],"applied")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_stale_proposal_and_explicit_discard(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            _,_,rev,keep,remove=self.seed(lib)
            proposal=self.proposal(lib,keep,remove)
            reg=SemanticRegistry(db)
            _,tax=reg.taxonomy(LOCAL_OWNER,"reference")
            extra=Topic("f"*32,"trade","Trade","Trade markets")
            reg.replace_taxonomy(LOCAL_OWNER,"reference",rev,Taxonomy((*tax.by_id.values(),extra)))
            self.assertTrue(consolidation.proposals(lib,LOCAL_OWNER,"reference")["items"][0]["stale"])
            with self.assertRaises(Conflict):
                consolidation.apply(lib,LOCAL_OWNER,"reference",proposal["proposal_id"],proposal["digest"])
            with self.assertRaises(Conflict):
                consolidation.prepare(lib,LOCAL_OWNER,"reference","openai:fixture",max_input_tokens=40000)
            for _ in range(2):
                self.assertEqual(consolidation.apply(lib,LOCAL_OWNER,"reference",proposal["proposal_id"],
                    proposal["digest"],discard=True)["state"],"discarded")
            self.assertEqual(consolidation.proposals(lib,LOCAL_OWNER,"reference")["items"],[])

    def test_model_call_does_not_hold_writer_and_requires_review(self):
        with open_installation(self.state) as (i,db):
            _,_,rev,keep,remove=self.seed(Library(i,db))
        args=parser().parse_args(["--installation",str(self.state),"index","consolidate",
                                  "--model","openai:fixture","--allow-hosted"])
        def model(name,system,payload,*,max_output_tokens):
            self.assertEqual(set(payload),{"topics"})
            with open_installation(self.state) as (i,db):
                self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["running_job"]["kind"],"consolidate")
                self.save(Library(i,db),"three","New source while consolidating.")
            return Inference({"merges":[{"source_id":remove.id,"target_id":keep.id,
                                          "reason":"Same funding scope."}]},120,30,None)
        with patch.dict("os.environ",{"OPENAI_API_KEY":"fixture-key"}):
            proposal=run_consolidation(args,provider=model)
        with open_installation(self.state) as (i,db):
            reg=SemanticRegistry(db)
            self.assertEqual(proposal["state"],"succeeded")
            self.assertEqual(reg.taxonomy(LOCAL_OWNER,"reference")[0],rev)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["unindexed"],1)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["pending_taxonomy_proposals"],1)


class MergePlanTest(unittest.TestCase):
    def test_rejects_hierarchical_merges_chains_and_orphans(self):
        root=Topic("a"*32,"money","Money","Monetary matters")
        child=Topic("b"*32,"money/funding","Funding","Funding markets")
        other=Topic("c"*32,"liquidity","Liquidity","Liquidity markets")
        taxonomy=Taxonomy((root,child,other))
        def merge(s,t):
            return {"source_id":s.id,"target_id":t.id,"reason":"Same topic."}
        for entries in ([merge(child,root)],[merge(root,other)],[merge(child,other),merge(other,child)],
                        [merge(child,other),merge(other,root)],[merge(other,other)]):
            with self.assertRaises(ValueError):
                consolidation.merge_plan(taxonomy,{"merges":entries})
        new,mapping,_=consolidation.merge_plan(taxonomy,{"merges":[merge(other,child)]})
        self.assertEqual(mapping,{other.id:child.id})
        self.assertEqual(new.resolve("Liquidity"),(child.id,))
