"""Semantic scheduling: explicit consent, durable attempts and collection fences."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core import semantic_schedule as schedules
from docsrc.core.catalog import Selection
from docsrc.core.collection_transfer import _check_quiescent
from docsrc.core.commands import Conflict, CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.semantic_provider import Inference, ProviderError
from docsrc.core.semantic_registry import SemanticRegistry


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root=Path(folder.name)
        self.state=root/"state"
        self.vault=root/"vault"
        initialize(self.state,self.vault)
        self.now=datetime(2026,1,1,12,tzinfo=timezone.utc)
        credentials=patch.dict("os.environ",{"OPENAI_API_KEY":"fixture-key"})
        credentials.start()
        self.addCleanup(credentials.stop)
        self.calls=[]

    def save(self,lib,key,author="HF",body=None,request=None,tags=(),*,actor=LOCAL_OWNER,collection="reference"):
        body=body or "Funding analysis "+key
        packet=DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(key,authors=(author,),tags=tags),
            body.encode(),(Artifact("original",key+".txt","text/plain",body.encode()),),
            "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
        return lib.save(actor,IntakeRequest(request or key,collection,AdmissionPolicy.AUTO_SAVE,packet))

    def configure(self,db,*,daily=1,revision=0):
        return schedules.configure(db,LOCAL_OWNER,"reference",revision,Selection(author=("HF",)),
            "openai:fixture",interval_seconds=10,max_batches_per_day=daily,max_documents=1)

    def resume(self,db,revision):
        return schedules.control(db,LOCAL_OWNER,"reference",revision,enable=True,allow_hosted=True,now=self.now)

    def provider(self,model,system,payload,*,max_output_tokens):
        self.calls.append(payload)
        new=[] if any((t if isinstance(t,str) else t["path"])=="funding" for t in payload["topics"]) else [
            {"path":"funding","label":"Funding","description":"Funding markets","aliases":[]}]
        return Inference({"new_topics":new,"documents":[
            {"version_id":d["version_id"],"topics":["funding"],"summary":"Funding analysis."}
            for d in payload["documents"]]},100,20,None)

    def worker(self,lib,provider=None):
        return schedules.Scheduler(lib,provider=provider or self.provider,clock=lambda:self.now,
                                   elapsed_clock=lambda:self.now.timestamp())

    def finish(self,worker):
        flight=worker.manual_flight or worker.flight
        flight.result.result(timeout=5)
        self.assertTrue(worker.tick())
        self.assertIsNot(flight,worker.manual_flight)
        self.assertIsNot(flight,worker.flight)

    def test_manual_run_for_another_collection_while_automatic_inference_waits(self):
        from docsrc.core.collections import create_collection, local_collection_actor
        release=Event()
        self.addCleanup(release.set)
        def provider(model,system,payload,*,max_output_tokens):
            if payload["documents"][0]["title"]=="scheduled":
                if not release.wait(5):
                    raise RuntimeError("fixture provider gate timed out")
            return self.provider(model,system,payload,max_output_tokens=max_output_tokens)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            create_collection(db,"separate",library=i.library)
            owner=local_collection_actor(db,"separate")
            self.save(lib,"scheduled")
            self.save(lib,"explicit",actor=owner,collection="separate")
            worker=self.worker(lib,provider)
            self.configure(db)
            self.resume(db,1)
            self.assertTrue(worker.tick())
            automatic=worker.flight
            try:
                result=worker.start_manual(owner,"separate","classify","openai:fixture",
                    max_input_tokens=40000,max_output_tokens=1024)
                self.assertEqual(result["state"],"running",result)
                self.finish(worker)
                self.assertFalse(automatic.result.done())
                self.assertEqual(SemanticRegistry(db).status(owner,"separate")["indexed"],1)
            finally:
                release.set()
            self.finish(worker)
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["indexed"],1)

    def test_daily_attempt_budget_and_author_scope(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"first")
            self.save(lib,"second")
            self.save(lib,"private-other","Other")
            worker=self.worker(lib)
            self.assertFalse(worker.tick())
            with self.assertRaises(ValueError):
                schedules.configure(db,LOCAL_OWNER,"reference",0,Selection(),"openai:fixture")
            cfg=self.configure(db)
            self.assertFalse(cfg["enabled"])
            self.assertFalse(worker.tick())
            with self.assertRaises(CoreError):
                schedules.control(db,LOCAL_OWNER,"reference",1,enable=True,now=self.now)
            self.resume(db,1)
            self.assertIn("pause automatic semantic indexing before transfer",_check_quiescent(db,"reference"))
            self.assertTrue(worker.tick())
            row=schedules.status(db,LOCAL_OWNER,"reference")
            self.assertEqual(row["attempts_today"],1)
            self.assertEqual(row["active_job_id"],worker.flight.job_id)
            self.finish(worker)
            self.assertEqual(len(self.calls),1)
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["indexed"],1)
            self.now+=timedelta(seconds=11)
            worker.tick()
            self.assertEqual(schedules.status(db,LOCAL_OWNER,"reference")["last_status"],"budget_exhausted")
            self.assertEqual(len(self.calls),1)
            self.now+=timedelta(days=1)
            worker.tick()
            self.finish(worker)
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["indexed"],2)
            self.assertEqual(len(self.calls),2)
            self.assertTrue(all("private-other" not in str(payload) for payload in self.calls))
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],3)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_manual_run_does_not_repeat_inference_when_publication_is_blocked(self):
        from dataclasses import asdict
        from docsrc.core import semantic_pipeline as pipeline
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            receipt=self.save(lib,"first")
            prepared=pipeline.prepare(lib,LOCAL_OWNER,"reference",Selection(),"openai:fixture",
                                       max_input_tokens=40000,max_documents=1)
            response=self.provider("openai:fixture","",prepared["payload"],max_output_tokens=1024)
            pipeline.complete(lib,LOCAL_OWNER,"reference",prepared["batch"]["id"],asdict(response))
            # Simulate an external edit after the paid result was committed.
            visible=self.vault/receipt.markdown_path
            raw=visible.read_bytes()
            visible.write_bytes(b"external edit")
            self.save(lib,"second")
            worker=self.worker(lib)
            started=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                max_input_tokens=40000,max_output_tokens=1024,max_documents=1)
            self.assertEqual(started["state"],"failed")
            self.assertEqual(started["reason"],"publication_failed")
            self.assertEqual(len(self.calls),1)
            self.assertIsNone(worker.flight)
            self.assertEqual(visible.read_bytes(),b"external edit")
            visible.write_bytes(raw)
            started=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                max_input_tokens=40000,max_output_tokens=1024,max_documents=1)
            self.assertEqual(started["state"],"running")
            self.finish(worker)
            self.assertEqual(len(self.calls),2)
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["indexed"],2)

    def test_finite_manual_run_reuses_taxonomy_and_excludes_new_sources(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            for key in ("first","second","third"):
                self.save(lib,key)
            self.save(lib,"other","Other")
            worker=self.worker(lib)
            started=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                max_input_tokens=40000,max_output_tokens=1024,max_documents=1,
                selection=Selection(author=("HF",)),max_batches=None)
            self.assertEqual(started["selected"],3)
            self.assertEqual(started["state"],"running")
            self.assertEqual(started["elapsed_seconds"],0)
            self.assertIsNone(started["input_tokens"])
            self.save(lib,"later")
            self.now+=timedelta(seconds=15)
            live=worker.manual_status(LOCAL_OWNER,"reference")
            self.assertEqual(live["elapsed_seconds"],15)
            self.assertEqual(live["documents_per_minute"],0)
            self.assertIsNone(live["estimated_remaining_seconds"])
            for n in range(3):
                self.now+=timedelta(seconds=15 if n==0 else 30)
                self.finish(worker)
                report=worker.manual_status(LOCAL_OWNER,"reference")
                self.assertEqual(report["indexed"],n+1)
                self.assertEqual(report["completed_batches"],n+1)
                self.assertEqual(report["elapsed_seconds"],30*(n+1))
                self.assertEqual(report["documents_per_minute"],2)
                self.assertEqual(report["input_tokens"],100*(n+1))
                self.assertEqual(report["output_tokens"],20*(n+1))
                self.assertEqual(report["input_measured_batches"],n+1)
                self.assertEqual(report["output_measured_batches"],n+1)
                self.assertEqual(report["section_batches"],0)
                self.assertEqual(report["estimated_remaining_seconds"],30*(2-n) if n<2 else None)
                if n<2:
                    self.assertEqual(report["state"],"running")
                    self.assertTrue(worker.tick())
            report=worker.manual_status(LOCAL_OWNER,"reference")
            self.assertEqual(report["state"],"completed")
            self.assertEqual(report["reason"],"scope_exhausted")
            self.assertIsNotNone(report["finished_at"])
            self.now+=timedelta(seconds=60)
            self.assertEqual(worker.manual_status(LOCAL_OWNER,"reference"),report)
            self.assertEqual(len(self.calls),3)
            self.assertFalse(worker.tick())
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["pending_review_documents"],3)
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["unindexed"],2)
            self.assertEqual(self.calls[1]["topics"][0]["approval"],"provisional")
            self.assertNotIn("Funding analysis later",str(self.calls))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_recent_throughput_counts_only_completed_documents(self):
        from docsrc.core.semantic_diagnostics import recent_throughput, _elapsed_seconds
        # Different batch sizes and long-document sections must be weighted
        # by duration, not averaged as individual rates.
        jobs=[
            {"kind":"classify","state":"succeeded","model":"a","elapsed_seconds":30,"indexed_count":2,"section_mode":None},
            {"kind":"classify","state":"succeeded","model":"a","elapsed_seconds":60,"indexed_count":0,"section_mode":"section"},
            {"kind":"classify","state":"succeeded","model":"a","elapsed_seconds":30,"indexed_count":1,"section_mode":"final"},
            {"kind":"classify","state":"failed","model":"a","elapsed_seconds":60,"indexed_count":0,"section_mode":None},
            {"kind":"classify","state":"running","model":"a","elapsed_seconds":90,"indexed_count":0,"section_mode":None},
            {"kind":"classify","state":"succeeded","model":"b","elapsed_seconds":10,"indexed_count":1,"section_mode":None},
            {"kind":"classify","state":"succeeded","model":"a","elapsed_seconds":0,"indexed_count":1,"section_mode":None},
            {"kind":"dossier","state":"succeeded","model":"a","elapsed_seconds":120,"indexed_count":None,"section_mode":None},
        ]
        stats={r["model"]:r for r in recent_throughput(jobs)}
        self.assertEqual(stats["a"],{"model":"a","batches":3,"indexed":3,"section_batches":1,
            "elapsed_seconds":120,"documents_per_minute":1.5,"average_batch_seconds":40})
        self.assertEqual(stats["b"]["documents_per_minute"],6)
        self.assertEqual(_elapsed_seconds("2026-01-01T11:59:30Z",None,self.now),30)
        self.assertIsNone(_elapsed_seconds("2026-01-01T12:00:01Z",None,self.now))

    def test_recent_contract_is_separate_from_throughput_and_provider_failures(self):
        from docsrc.core.semantic_diagnostics import recent_contract
        jobs=[
            {"kind":"classify","model":"a","state":"succeeded"},
            {"kind":"classify","model":"a","state":"failed","error_code":"invalid_response"},
            {"kind":"classify","model":"a","state":"failed","error_code":"provider_error","provider_detail":"codex_invalid_response"},
            {"kind":"classify","model":"a","state":"failed","error_code":"provider_error","provider_detail":"provider_rate_limit"},
            {"kind":"classify","model":"a","state":"cancelled"},
            {"kind":"classify","model":"b","state":"failed","error_code":"provider_error"},
            {"kind":"dossier","model":"a","state":"succeeded"},
        ]
        stats={m["model"]:m for m in recent_contract(jobs)}
        self.assertEqual(stats["a"],{"model":"a","validated":1,"invalid":2,"other_failed":1,"validation_percent":33.3})
        self.assertIsNone(stats["b"]["validation_percent"])

    def test_manual_preferences_are_collection_scoped_and_independent_of_schedule(self):
        from docsrc.core.semantic_schedule import last_manual_config
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"one")
            worker=self.worker(lib)
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                max_input_tokens=30000,max_output_tokens=4096,max_documents=7,
                selection=Selection(author=("HF",)),max_sources=1,max_batches=2)
            self.finish(worker)
            prefs=last_manual_config(i.state,"reference")
            self.assertEqual(prefs["model"],"openai:fixture")
            self.assertEqual(prefs["max_documents"],7)
            self.assertEqual(prefs["max_sources"],1)
            self.assertEqual(prefs["max_batches"],2)
            self.assertEqual(prefs["selector"]["author"],["hf"])
            self.assertIsNone(last_manual_config(i.state,"other"))
            self.assertIsNone(schedules.status(db,LOCAL_OWNER,"reference"))

    def test_selected_reindex_replaces_classification_only_after_approval(self):
        from docsrc.core import semantic_review
        from docsrc.core.semantic_schedule import last_manual_config
        from docsrc.core.catalog import Catalog
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            reg=SemanticRegistry(db)
            first=self.save(lib,"first",tags=("manual-tag",))
            second=self.save(lib,"second")
            other=self.save(lib,"unselected")
            semantic_review.configure(lib,LOCAL_OWNER,"reference",0,"automatic")
            opts=dict(max_input_tokens=40000,max_output_tokens=1024,max_documents=1,max_batches=None)
            worker=self.worker(lib)
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",**opts)
            for n in range(3):
                self.finish(worker)
                if n<2:self.assertTrue(worker.tick())
            old={r.document_id:reg.classification(LOCAL_OWNER,"reference",r.document_id) for r in (first,second,other)}
            self.assertTrue(old[first.document_id].topic_ids)
            before={r.document_id:lib.read_markdown(LOCAL_OWNER,r.document_id) for r in (first,second,other)}
            metadata=db.execute("SELECT metadata FROM versions WHERE id=?",(first.version_id,)).fetchone()[0]
            deliveries=db.execute("SELECT count(*) FROM delivery_events").fetchone()[0]
            versions=db.execute("SELECT count(*) FROM versions").fetchone()[0]
            prefs=last_manual_config(i.state,"reference")
            selection=((first.document_id,first.version_id),(second.document_id,second.version_id))
            with self.assertRaises(Conflict):
                worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                    selected_versions=((first.document_id,second.version_id),),**opts)
            def failed(*args,**kwargs):
                raise ProviderError("fixture")
            worker=self.worker(lib,failed)
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:replacement",
                                selected_versions=selection,**opts)
            self.finish(worker)
            self.assertEqual(worker.manual_status(LOCAL_OWNER,"reference")["state"],"failed")
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",first.document_id),old[first.document_id])
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",second.document_id),old[second.document_id])
            calls=[]
            def replace_topics(model,system,payload,*,max_output_tokens):
                calls.extend(d["version_id"] for d in payload["documents"])
                return Inference({"new_topics":[],"documents":[
                    {"version_id":d["version_id"],"topics":[],"summary":"Replacement summary."}
                    for d in payload["documents"]]},10,5,None)
            worker=self.worker(lib,replace_topics)
            started=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:replacement",
                                        selected_versions=selection,**opts)
            self.assertTrue(started["refresh"])
            self.assertEqual(started["selected"],2)
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",first.document_id),old[first.document_id])
            self.finish(worker);self.assertTrue(worker.tick());self.finish(worker)
            self.assertEqual(set(calls),{first.version_id,second.version_id})
            self.assertEqual(worker.manual_status(LOCAL_OWNER,"reference")["indexed"],2)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["pending_reindex_documents"],2)
            for receipt in (first,second):
                self.assertEqual(reg.classification(LOCAL_OWNER,"reference",receipt.document_id),old[receipt.document_id])
            data=semantic_review.documents(lib,LOCAL_OWNER,"reference",reindex_only=True)
            self.assertEqual(len(data["items"]),2)
            for item in data["items"]:
                self.assertEqual(item["approved"],["funding"])
                self.assertEqual(item["pending"],[])
                self.assertEqual(item["reindex"]["before_summary"],"Funding analysis.")
                self.assertEqual(item["reindex"]["proposed_summary"],"Replacement summary.")
                self.assertEqual(item["reindex"]["before_model"],"openai:fixture")
            semantic_review.save_documents(lib,LOCAL_OWNER,"reference",data["revision"],[
                {**{k:item[k] for k in ("document_id","version_id","job_id")},"tags":[]} for item in data["items"]])
            for receipt in (first,second):
                current=reg.classification(LOCAL_OWNER,"reference",receipt.document_id)
                self.assertEqual(current.topic_ids,())
                self.assertEqual(current.summary,"Replacement summary.")
                job=db.execute("SELECT job_id FROM semantic_classifications WHERE document_id=?",(receipt.document_id,)).fetchone()[0]
                history=semantic_review.reindex_history(lib,LOCAL_OWNER,"reference",job)["items"][0]
                self.assertEqual(history["state"],"approved")
                self.assertEqual(history["before_tags"],["funding"])
                self.assertEqual(history["approved_tags"],[])
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",other.document_id),old[other.document_id])
            self.assertEqual(db.execute("SELECT metadata FROM versions WHERE id=?",(first.version_id,)).fetchone()[0],metadata)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],deliveries)
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],versions)
            self.assertEqual(last_manual_config(i.state,"reference"),prefs)
            for receipt in (first,second,other):
                self.assertEqual(lib.read_markdown(LOCAL_OWNER,receipt.document_id),before[receipt.document_id])
            row=Catalog(lib).rows(LOCAL_OWNER,Selection(),version_ids=(first.version_id,))[0]
            self.assertEqual(row["metadata"]["tags"],["manual-tag"])
            self.assertEqual(row["semantic_tags"],[])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            semantic_review.configure(lib,LOCAL_OWNER,"reference",reg.status(LOCAL_OWNER,"reference")["taxonomy_revision"],"review-all")
            worker=self.worker(lib)
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                                selected_versions=((first.document_id,first.version_id),),**opts)
            self.finish(worker)
            items=semantic_review.documents(lib,LOCAL_OWNER,"reference")["items"]
            self.assertEqual([item["document_id"] for item in items],[first.document_id])
            self.assertEqual(items[0]["approved"],[])
            self.assertEqual(items[0]["pending"],["funding"])
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",first.document_id).summary,"Replacement summary.")
            data=semantic_review.documents(lib,LOCAL_OWNER,"reference",reindex_only=True)
            semantic_review.save_documents(lib,LOCAL_OWNER,"reference",data["revision"],[
                {**{k:items[0][k] for k in ("document_id","version_id","job_id")},"tags":[],"action":"discard"}])
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",first.document_id).summary,"Replacement summary.")
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["pending_reindex_documents"],0)

    def test_reindex_unclassified_source_stays_unpublished_until_approval(self):
        from docsrc.core import semantic_review
        from docsrc.core.catalog import Catalog
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            saved=self.save(lib,"first")
            worker=self.worker(lib)
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                max_input_tokens=40000,max_output_tokens=1024,max_batches=None,
                selected_versions=((saved.document_id,saved.version_id),))
            self.finish(worker)
            reg=SemanticRegistry(db)
            self.assertIsNone(reg.classification(LOCAL_OWNER,"reference",saved.document_id))
            self.assertEqual(Catalog(lib).indexing_scope(LOCAL_OWNER,Selection(),snapshot=True)["versions"],())
            data=semantic_review.documents(lib,LOCAL_OWNER,"reference",reindex_only=True)
            item=data["items"][0]
            self.assertEqual(item["pending"],["funding"])
            self.assertIsNone(item["reindex"]["before_summary"])
            semantic_review.save_documents(lib,LOCAL_OWNER,"reference",data["revision"],[
                {**{k:item[k] for k in ("document_id","version_id","job_id")},"tags":item["pending"]}])
            self.assertIsNotNone(reg.classification(LOCAL_OWNER,"reference",saved.document_id))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_retry_replaces_pending_review_only_after_valid_result(self):
        from docsrc.core import semantic_review
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            saved=self.save(lib,"first")
            opts=dict(max_input_tokens=40000,max_output_tokens=1024,max_batches=None)
            selection=((saved.document_id,saved.version_id),)
            worker=self.worker(lib)
            # Start with the ordinary review-new workflow: the small model
            # proposed a topic that the owner has not yet approved.
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",**opts)
            self.finish(worker)
            reg=SemanticRegistry(db)
            active=reg.classification(LOCAL_OWNER,"reference",saved.document_id)
            visible=(self.vault/saved.markdown_path).read_bytes()
            original=semantic_review.documents(lib,LOCAL_OWNER,"reference")["items"][0]
            self.assertEqual(original["pending"],["funding"])
            self.assertNotIn("reindex",original)
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:review-model",
                                selected_versions=selection,**opts)
            self.finish(worker)
            prior=semantic_review.documents(lib,LOCAL_OWNER,"reference",reindex_only=True)["items"][0]
            self.assertEqual(prior["pending"],["funding"])
            self.assertNotEqual(prior["job_id"],original["job_id"])

            def fail(*args,**kwargs):
                raise ProviderError("fixture")
            worker=self.worker(lib,fail)
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:retry",
                                selected_versions=selection,**opts)
            self.finish(worker)
            self.assertEqual(worker.manual_status(LOCAL_OWNER,"reference")["state"],"failed")
            self.assertEqual(semantic_review.documents(lib,LOCAL_OWNER,"reference",reindex_only=True)["items"],[prior])

            def replacement(model,system,payload,*,max_output_tokens):
                return Inference({"new_topics":[],"documents":[
                    {"version_id":d["version_id"],"topics":[],"summary":"Better summary."}
                    for d in payload["documents"]]},10,5,None)
            worker=self.worker(lib,replacement)
            started=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:retry",
                                        selected_versions=selection,**opts)
            # Starting a second attempt never consumes its earlier proposal.
            self.assertEqual(semantic_review.documents(lib,LOCAL_OWNER,"reference",reindex_only=True)["items"],[prior])
            self.finish(worker)
            self.assertEqual(worker.manual_status(LOCAL_OWNER,"reference")["indexed"],1)
            data=semantic_review.documents(lib,LOCAL_OWNER,"reference",reindex_only=True)
            self.assertEqual(len(data["items"]),1)
            current=data["items"][0]
            self.assertEqual(current["job_id"],started["job_id"])
            self.assertEqual(current["pending"],[])
            self.assertEqual(current["summary"],"Better summary.")
            self.assertEqual(semantic_review.reindex_history(lib,LOCAL_OWNER,"reference",prior["job_id"])["items"][0]["state"],"discarded")
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",saved.document_id),active)
            self.assertEqual((self.vault/saved.markdown_path).read_bytes(),visible)
            with self.assertRaises(Conflict):
                semantic_review.save_documents(lib,LOCAL_OWNER,"reference",data["revision"],[
                    {**{k:prior[k] for k in ("document_id","version_id","job_id")},"tags":prior["pending"]}])
            semantic_review.save_documents(lib,LOCAL_OWNER,"reference",data["revision"],[
                {**{k:current[k] for k in ("document_id","version_id","job_id")},"tags":[]}])
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",saved.document_id).summary,"Better summary.")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_reindex_over_input_budget_preserves_classification_without_inference(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            saved=self.save(lib,"long",body="A distinctive research sentence. "*2200)
            worker=self.worker(lib)
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                                max_input_tokens=100000,max_output_tokens=1024)
            self.finish(worker)
            reg=SemanticRegistry(db)
            before=reg.classification(LOCAL_OWNER,"reference",saved.document_id)
            self.assertIsNotNone(before)
            attempted=len(self.calls)
            worker=self.worker(lib)
            result=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                max_input_tokens=4000,max_output_tokens=1024,max_batches=None,
                selected_versions=((saved.document_id,saved.version_id),))
            self.assertEqual(result["state"],"blocked")
            self.assertEqual(result["oversized"][0]["reason"],"reindex_input_budget")
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",saved.document_id),before)
            self.assertEqual(len(self.calls),attempted)

    def test_manual_exact_document_limit_is_independent_of_batch_size(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            for key in ("one","two","three","four","five"):
                self.save(lib,key)
            worker=self.worker(lib)
            started=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                max_input_tokens=40000,max_output_tokens=1024,max_documents=2,
                selection=Selection(author=("HF",)),max_sources=3,max_batches=None)
            self.assertEqual(started["selected"],3)
            self.assertEqual(started["scope"]["unindexed"],5)
            self.finish(worker)
            self.assertTrue(worker.tick())
            self.finish(worker)
            report=worker.manual_status(LOCAL_OWNER,"reference")
            self.assertEqual(report["state"],"completed")
            self.assertEqual(report["indexed"],3)
            self.assertEqual(report["attempted_batches"],2)
            self.assertEqual([len(p["documents"]) for p in self.calls],[2,1])
            self.assertFalse(worker.tick())
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["unindexed"],2)

    def test_manual_batch_limit_and_stop(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            for key in ("one","two","three","four"):
                self.save(lib,key)
            worker=self.worker(lib)
            opts=dict(max_input_tokens=40000,max_output_tokens=1024,max_documents=1,
                      selection=Selection(author=("HF",)))
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",max_batches=2,**opts)
            self.finish(worker)
            self.assertTrue(worker.tick())
            self.finish(worker)
            self.assertEqual(worker.manual_status(LOCAL_OWNER,"reference")["reason"],"batch_limit")
            self.assertEqual(len(self.calls),2)
            started=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",max_batches=None,**opts)
            stopping=worker.stop_manual(LOCAL_OWNER,"reference",started["run_id"])
            self.assertEqual(stopping["state"],"stopping")
            self.finish(worker)
            self.assertEqual(worker.manual_status(LOCAL_OWNER,"reference")["state"],"stopped")
            self.assertFalse(worker.tick())
            self.assertEqual(len(self.calls),3)
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["unindexed"],1)

    def test_cancel_manual_run_discards_only_in_flight_batch(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            for key in ("one","two","three"):
                self.save(lib,key)
            worker=self.worker(lib)
            opts=dict(max_input_tokens=40000,max_output_tokens=1024,max_documents=1,max_batches=None)
            started=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",**opts)
            self.finish(worker)
            self.assertTrue(worker.tick())
            current=worker.manual_status(LOCAL_OWNER,"reference")
            self.assertNotEqual(current["job_id"],started["job_id"])
            with self.assertRaises(Conflict):
                worker.stop_manual(LOCAL_OWNER,"reference","0"*32,cancel_current=True)
            cancelling=worker.stop_manual(LOCAL_OWNER,"reference",started["run_id"],cancel_current=True)
            self.assertEqual(cancelling["state"],"stopping")
            self.assertEqual(cancelling["indexed"],1)
            self.assertEqual(db.execute("SELECT state FROM semantic_jobs WHERE id=?",
                                        (current["job_id"],)).fetchone()[0],"cancelled")
            self.finish(worker)
            stopped=worker.manual_status(LOCAL_OWNER,"reference")
            self.assertEqual((stopped["state"],stopped["reason"],stopped["indexed"]),("stopped","operator_cancelled",1))
            self.assertFalse(worker.tick())
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["indexed"],1)
            self.assertEqual(len(self.calls),2)
            # Cancelling in the gap between batches must not launch another
            # paid request or discard the batch that has already committed.
            started=worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",**opts)
            self.finish(worker)
            self.assertIsNone(worker.manual_status(LOCAL_OWNER,"reference")["job_id"])
            stopped=worker.stop_manual(LOCAL_OWNER,"reference",started["run_id"],cancel_current=True)
            self.assertEqual((stopped["state"],stopped["reason"],stopped["indexed"]),("stopped","operator_cancelled",1))
            self.assertFalse(worker.tick())
            self.assertEqual(len(self.calls),3)
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["indexed"],2)

    def test_manual_run_stops_on_provider_failure(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"first")
            self.save(lib,"second")
            attempts=[]
            def fail(*args,**kwargs):
                attempts.append(1)
                raise ProviderError("fixture-private-text",detail_code="codex_rate_limit",exit_status=1)
            worker=self.worker(lib,fail)
            worker.start_manual(LOCAL_OWNER,"reference","classify","openai:fixture",
                max_input_tokens=40000,max_output_tokens=1024,max_documents=1,
                selection=Selection(author=("HF",)),max_batches=None)
            self.finish(worker)
            report=worker.manual_status(LOCAL_OWNER,"reference")
            self.assertEqual(report["reason"],"provider_error")
            self.assertEqual(report["provider_detail"],"codex_rate_limit")
            from docsrc.core.semantic_diagnostics import recent_jobs
            job=recent_jobs(lib,LOCAL_OWNER,"reference")[0]
            self.assertEqual(job["id"],report["last_job_id"])
            self.assertEqual(job["provider_detail"],"codex_rate_limit")
            self.assertEqual(job["provider_exit_status"],1)
            self.assertEqual(job["document_count"],1)
            self.assertFalse(worker.tick())
            self.assertEqual(len(attempts),1)
        with open_installation(self.state) as (i,db):
            from docsrc.core.semantic_diagnostics import recent_jobs
            job=recent_jobs(Library(i,db),LOCAL_OWNER,"reference")[0]
            self.assertEqual(job["provider_detail"],"codex_rate_limit")
            raw=(self.state/"semantic-diagnostics-reference.json").read_text()
            self.assertNotIn("fixture-private-text",raw)

    def test_pause_fences_late_response_and_preserves_budget(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"first")
            self.configure(db)
            self.resume(db,1)
            entered,release=Event(),Event()
            self.addCleanup(release.set)
            def slow(*args,**kwargs):
                entered.set()
                release.wait(5)
                return self.provider(*args,**kwargs)
            worker=self.worker(lib,slow)
            worker.tick()
            self.assertTrue(entered.wait(5))
            # A source save can proceed while the worker is blocked.
            self.save(lib,"second")
            paused=schedules.control(db,LOCAL_OWNER,"reference",2,enable=False,now=self.now)
            self.assertFalse(paused["enabled"])
            self.assertEqual(paused["attempts_today"],1)
            with self.assertRaises(Conflict):
                self.resume(db,2)
            release.set()
            self.finish(worker)
            reg=SemanticRegistry(db)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["indexed"],0)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["jobs"],{"cancelled":1})
            cfg=self.configure(db,revision=3)
            self.assertEqual(cfg["attempts_today"],1)
            self.resume(db,cfg["revision"])
            worker.tick()
            self.assertEqual(schedules.status(db,LOCAL_OWNER,"reference")["last_status"],"budget_exhausted")
            self.assertEqual(len(self.calls),1)

    def test_provider_failure_pauses_and_recovery_never_retries(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"first")
            self.configure(db,daily=4)
            self.resume(db,1)
            calls=[]
            def fail(*args,**kwargs):
                calls.append(1)
                raise ProviderError("fixture failure",detail_code="provider_rate_limit",http_status=429)
            worker=self.worker(lib,fail)
            worker.tick()
            self.finish(worker)
            row=schedules.status(db,LOCAL_OWNER,"reference")
            self.assertFalse(row["enabled"])
            self.assertEqual(row["last_status"],"provider_error")
            from docsrc.core.semantic_diagnostics import recent_jobs
            job=recent_jobs(lib,LOCAL_OWNER,"reference")[0]
            self.assertEqual(job["provider_detail"],"provider_rate_limit")
            self.assertEqual(job["provider_http_status"],429)
            self.now+=timedelta(days=1)
            self.assertFalse(worker.tick())
            self.assertEqual(calls,[1])
            self.resume(db,row["revision"])
            # Simulate a service exit immediately after the atomic job and
            # budget reservation, before knowing whether a request was sent.
            from docsrc.core.semantic_pipeline import prepare
            enabled=schedules.status(db,LOCAL_OWNER,"reference")
            job=prepare(lib,LOCAL_OWNER,"reference",Selection(author=("HF",)),"openai:fixture",
                max_input_tokens=40000,max_documents=1,schedule=(enabled["revision"],self.now.date().isoformat()))
            self.assertEqual(schedules.status(db,LOCAL_OWNER,"reference")["active_job_id"],job["batch"]["id"])
        with open_installation(self.state) as (i,db):
            self.assertEqual(schedules.recover_interrupted(db,now=self.now),1)
            row=schedules.status(db,LOCAL_OWNER,"reference")
            self.assertFalse(row["enabled"])
            self.assertEqual(row["last_status"],"interrupted")
            self.assertEqual(row["attempts_today"],1)
            self.assertFalse(self.worker(Library(i,db)).tick())
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["jobs"],{"failed":2})
            self.assertEqual(schedules.recover_interrupted(db,now=self.now),0)
