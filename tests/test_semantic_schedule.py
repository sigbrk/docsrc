"""Automatic semantic scheduling: explicit consent, durable attempts, one worker."""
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
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity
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

    def save(self,lib,key,author="HF",body=None,request=None):
        body=body or "Funding analysis "+key
        packet=DocumentPacket(SourceIdentity("file",key),DocumentMetadata(key,authors=(author,)),
            body.encode(),(Artifact("original",key+".txt","text/plain",body.encode()),),
            "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
        return lib.save(LOCAL_OWNER,IntakeRequest(request or key,"reference",AdmissionPolicy.AUTO_SAVE,packet))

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
        worker.flight.result.result(timeout=5)
        self.assertTrue(worker.tick())
        self.assertIsNone(worker.flight)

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
            self.assertEqual(job["source_count"],1)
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
