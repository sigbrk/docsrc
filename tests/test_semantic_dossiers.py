"""Dossier inference uses exact original evidence, caches and retention fences."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from docsrc.cli import parser
from docsrc.core import author_views, checkpoint, semantic_dossiers as dossiers
from docsrc.core import semantic_pipeline, topic_views
from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.commands import Conflict, CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.deletion import delete, plan_delete, withdraw
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.semantic import Taxonomy, Topic
from docsrc.core.semantic_provider import Inference
from docsrc.core.semantic_registry import SemanticRegistry
from docsrc.semantic_cli import run_dossier


def synthesis(version, text="The author describes offshore funding pressures."):
    return {"overview":[{"text":text,"versions":[version]}],"arguments":[],"development":[],"contradictions":[]}


def envelope(result):
    return asdict(Inference(result,100,50,0.01))


class DossierTest(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name).resolve()
        self.state=self.root/"state"
        self.vault=self.root/"vault"
        initialize(self.state,self.vault)
        self.topic=Topic("a"*32,"liquidity","Dollar liquidity","Funding constraints",("USD funding",))
        self.other=Topic("b"*32,"trade","Trade","Trade flows")

    def save(self,lib,key,body,author="HF",collection="reference",request=None):
        packet=DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(key,authors=(author,)),
            body.encode(),(Artifact("original",key+".txt","text/plain",body.encode()),),
            "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
        return lib.save(local_collection_actor(lib.db,collection),
                        IntakeRequest(request or key,collection,AdmissionPolicy.AUTO_SAVE,packet))

    def classify(self,lib,*receipts,collection="reference",topic=None):
        actor=local_collection_actor(lib.db,collection)
        reg=SemanticRegistry(lib.db)
        revision,_=reg.taxonomy(actor,collection)
        if not revision:
            revision=reg.replace_taxonomy(actor,collection,0,Taxonomy((self.topic,self.other)))
        job=reg.claim(actor,collection,revision,tuple(r.version_id for r in receipts),"mock")
        reg.complete(actor,collection,job.id,{"documents":[
            {"version_id":r.version_id,"topic_ids":[(topic or self.topic).id],
             "summary":"Generated document summary, not evidence."} for r in receipts]})
        semantic_pipeline.publish_pending(lib,actor,collection)

    def prepare(self,lib,*,author="HF",model="openai:fixture",budget=100000,topic="liquidity"):
        return dossiers.prepare(lib,LOCAL_OWNER,"reference",topic,author,model,max_input_tokens=budget)

    def finish(self,lib,prepared,result):
        return dossiers.complete(lib,LOCAL_OWNER,"reference",prepared["job_id"],envelope(result))

    def page(self,author="hf"):
        folder=(topic_views.collection_root("reference") if author is None else
                Path("reference")/"views"/"authors"/{"hf":"HF","other":"Other"}[author]/"topics")
        return self.vault/folder/topic_views._name(self.topic)

    def test_cache_hit_stale_addition_and_exact_original_evidence(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Original offshore liability argument.")
            other=self.save(lib,"other","Other author's position.","Other")
            create_collection(db,"private",library=i.library)
            private=self.save(lib,"secret","Private evidence.","HF","private")
            self.classify(lib,private,collection="private")
            self.classify(lib,first,other)
            author_views.refresh(lib,"reference",enable=True)
            p=self.prepare(lib)
            self.assertEqual(p["state"],"prepared")
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[first.version_id])
            serialized=str(p["payload"])
            self.assertIn("Original offshore liability argument.",serialized)
            self.assertNotIn("Generated document summary",serialized)
            self.assertNotIn("Private evidence",serialized)
            self.assertNotIn("Other author's position",serialized)
            self.assertEqual(self.finish(lib,p,synthesis(first.version_id))["state"],"succeeded")
            page=self.page()
            self.assertIn(b"**Synthesis:** Current (1/1 sources)",page.read_bytes())
            self.assertIn(b"offshore funding pressures",page.read_bytes())
            self.assertIn(first.version_id[:12].encode(),page.read_bytes())
            old_mtime=page.stat().st_mtime_ns
            count=db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0]
            hit=self.prepare(lib)
            self.assertEqual(hit["state"],"cached")
            self.assertEqual(hit["synthesis"],synthesis(first.version_id))
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],count)
            self.assertEqual(page.stat().st_mtime_ns,old_mtime)
            new=self.save(lib,"second","Original analysis of FX lines.")
            self.classify(lib,new)
            self.assertIn(b"Outdated",page.read_bytes())
            self.assertIn(b"(1/2 sources)",page.read_bytes())
            self.assertIn(b"offshore funding pressures",page.read_bytes())
            self.assertEqual(dossiers.status(lib,LOCAL_OWNER,"reference")["items"][0]["state"],"stale")
            p=self.prepare(lib)
            self.assertEqual({d["version_id"] for d in p["payload"]["documents"]},{first.version_id,new.version_id})
            self.assertNotIn("offshore funding pressures",str(p["payload"]))
            done=self.finish(lib,p,synthesis(new.version_id,"New analysis of FX lines."))
            self.assertEqual(done["state"],"succeeded")
            self.assertIn(b"Current (2/2 sources)",page.read_bytes())
            self.assertNotIn(b"offshore funding pressures",page.read_bytes())
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_dossier_runs WHERE result IS NOT NULL").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],4)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_revision_hides_old_evidence_and_uncited_withdrawal_purges_cache(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Original first source.")
            second=self.save(lib,"second","Original second source.")
            self.classify(lib,first,second)
            author_views.refresh(lib,"reference",enable=True)
            p=self.prepare(lib)
            self.finish(lib,p,synthesis(first.version_id,"Sensitive synthesis from both sources."))
            page=self.page()
            self.assertIn(b"Sensitive synthesis",page.read_bytes())
            revised=self.save(lib,"second","Replacement second source.",request="revision")
            self.assertIn(b"Outdated; hidden",page.read_bytes())
            self.assertNotIn(b"Sensitive synthesis",page.read_bytes())
            state=dossiers.status(lib,LOCAL_OWNER,"reference")["items"][0]
            self.assertFalse(state["usable"])
            self.assertEqual(state["state"],"stale")
            # The withdrawn source was not cited and its old version is no
            # longer current, but the original synthesis used its contents.
            withdraw(lib,LOCAL_OWNER,revised.document_id,revised.version_id)
            self.assertEqual(dossiers.status(lib,LOCAL_OWNER,"reference")["total"],0)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_dossier_runs WHERE result IS NOT NULL").fetchone()[0],0)
            self.assertNotIn(b"Sensitive synthesis",page.read_bytes())
            p=self.prepare(lib)
            self.finish(lib,p,synthesis(first.version_id,"First source only."))
            plan=plan_delete(lib,LOCAL_OWNER,first.document_id)
            self.assertTrue(plan["can_delete"],plan)
            delete(lib,LOCAL_OWNER,first.document_id,plan["digest"])
            self.assertFalse(page.exists())
            self.assertEqual(dossiers.status(lib,LOCAL_OWNER,"reference")["total"],0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_late_results_and_invalid_citations_never_replace_valid_cache(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Source body.")
            self.classify(lib,first)
            author_views.refresh(lib,"reference",enable=True)
            p=self.prepare(lib)
            self.finish(lib,p,synthesis(first.version_id,"Valid synthesis."))
            original=self.page().read_bytes()
            p=self.prepare(lib,model="openai:other")
            invalid=self.finish(lib,p,synthesis("f"*32,"Invented citation."))
            self.assertEqual(invalid["state"],"failed")
            self.assertEqual(self.page().read_bytes(),original)
            self.assertEqual(self.prepare(lib)["state"],"cached")
            p=self.prepare(lib,model="openai:other")
            withdraw(lib,LOCAL_OWNER,first.document_id,first.version_id)
            with self.assertRaises(Conflict):
                self.finish(lib,p,synthesis(first.version_id))
            self.assertFalse(self.page().exists())
            self.assertEqual(dossiers.status(lib,LOCAL_OWNER,"reference")["total"],0)

    def test_taxonomy_definition_change_hides_cache_without_call(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Source body.")
            self.classify(lib,first)
            author_views.refresh(lib,"reference",enable=True)
            p=self.prepare(lib)
            self.finish(lib,p,synthesis(first.version_id,"Old interpretation."))
            reg=SemanticRegistry(db)
            rev,tax=reg.taxonomy(LOCAL_OWNER,"reference")
            changed=Topic(self.topic.id,self.topic.path,self.topic.label,"Changed scope definition",self.topic.aliases)
            reg.replace_taxonomy(LOCAL_OWNER,"reference",rev,Taxonomy((changed,self.other)))
            author_views.refresh_topics(lib,"reference")
            self.assertIn(b"Outdated; hidden",self.page().read_bytes())
            self.assertNotIn(b"Old interpretation",self.page().read_bytes())
            p=self.prepare(lib)
            self.assertEqual(p["state"],"prepared")
            self.finish(lib,p,synthesis(first.version_id,"Current interpretation."))
            self.assertIn(b"Current (1/1 sources)",self.page().read_bytes())

    def test_budget_rejects_before_claim_and_cli_cache_without_provider_key(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Original evidence. "*2500)
            self.classify(lib,first)
            before=db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0]
            with self.assertRaises(CoreError):
                self.prepare(lib,budget=4000)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],before)
        args=parser().parse_args(["--installation",str(self.state),"index","dossier","liquidity",
            "--author","HF","--model","openai:fixture","--allow-hosted"])
        calls=[]
        def model(name,system,payload,*,max_output_tokens):
            calls.append(payload)
            with open_installation(self.state) as (i,db):
                self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["running_job"]["kind"],"dossier")
            return Inference(synthesis(first.version_id),100,50,None)
        with patch.dict("os.environ",{"OPENAI_API_KEY":"fixture-key"}):
            self.assertEqual(run_dossier(args,provider=model)["state"],"succeeded")
        with patch.dict("os.environ",{"OPENAI_API_KEY":""}):
            self.assertEqual(run_dossier(args,provider=model)["state"],"cached")
        self.assertEqual(len(calls),1)

    def test_checkpoint_restores_synthesis_and_exact_provenance(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Source body.")
            self.classify(lib,first)
            author_views.refresh(lib,"reference",enable=True)
            p=self.prepare(lib)
            self.finish(lib,p,synthesis(first.version_id,"Cached interpretation."))
            report=checkpoint.create(lib)
            self.assertTrue(report["restore_ready"])
            copied=self.root/"restored-vault"
            shutil.copytree(self.vault,copied)
            restored=self.root/"restored-state"
            checkpoint.restore(copied,restored,confirm=report["digest"])
        with open_installation(restored) as (i,db):
            lib=Library(i,db)
            self.assertEqual(self.prepare(lib)["state"],"cached")
            self.assertEqual(dossiers.status(lib,LOCAL_OWNER,"reference")["items"][0]["state"],"fresh")
            withdraw(lib,LOCAL_OWNER,first.document_id,first.version_id)
            self.assertEqual(dossiers.status(lib,LOCAL_OWNER,"reference")["total"],0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])


class DossierValidationTest(unittest.TestCase):
    def test_citations_and_output_shape_are_fenced(self):
        version="a"*32
        for value in (synthesis("f"*32),{"overview":[],"arguments":[],"development":[],"contradictions":[]},
                      {**synthesis(version),"extra":[]},synthesis(version,"line\nbreak")):
            with self.assertRaises(ValueError):
                dossiers.validate_result(value,{version})
        value=synthesis(version)
        value["overview"][0]["versions"]=[version,version]
        with self.assertRaises(ValueError):
            dossiers.validate_result(value,{version})
        self.assertEqual(dossiers.validate_result(synthesis(version),{version}),synthesis(version))
