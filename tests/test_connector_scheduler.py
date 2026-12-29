"""Scheduler integration: real SQLite, no live providers, one disposable writer."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from docsrc.connectors.base import Config, Discovery, PollResult, ScheduleDefinition
from docsrc.connectors.registry import CONNECTORS
from docsrc.connectors.live import LivePolls
from docsrc.connectors.scheduler import Scheduler, LeaseLost, recover_interrupted_polls
from docsrc.core.commands import Actor, Conflict, CoreError, IntakeRequest, LOCAL_OWNER, ReviewCommand
from docsrc.core.deletion import delete, delete_batch, plan_delete, plan_batch_delete
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.staging import Staging
from test_connectors import FEED, XML

NOW=datetime(2026,1,1,tzinfo=timezone.utc)


class FixtureSettings(Config):
    stream: str
    label: str="fixture"


def discovery(context, key="one", *, revision="1", text="Fixture content", admission=None, change="upsert"):
    metadata=DocumentMetadata("Fixture "+key)
    identity=DocumentIdentity("fixture",key)
    packet=DocumentPacket(identity,metadata,text.encode(),
                          (Artifact("original","fixture.txt","text/plain",text.encode()),),
                          "full_text",Provenance("fixture",context.end))
    return Discovery(key,revision,context.end,identity,metadata,admission or context.admission_default,packet,change)


class FixtureAdapter:
    kind="fixture"
    label="Fixture adapter"
    contract_version=1
    config_model=FixtureSettings
    start_modes=("available","from_now","backfill")

    def __init__(self,run=None):
        self.calls=[]
        self.run=run or (lambda config,context: PollResult((discovery(context),),{"opaque":[1]},"complete_window"))

    def identity_scope(self,config):
        return config.stream

    def hosts(self,config):
        return frozenset()

    def poll(self,config,context):
        self.calls.append(context)
        return self.run(config,context)


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.state=self.root/"state"
        self.notes=self.root/"notes"
        initialize(self.state,self.notes)
        self.now=NOW

    def clock(self):
        return self.now

    def fixture(self,**options):
        return ScheduleDefinition(kind="fixture",settings={"stream":"synthetic"},initial_mode="available",**options)

    def scheduler(self,lib,adapter,**options):
        return Scheduler(lib,registry={**CONNECTORS,"fixture":adapter},clock=self.clock,**options)

    def test_live_history_is_scoped_bounded_and_ignores_late_results(self):
        with patch.dict("os.environ",{"DOCSRC_LIVE_POLL_HISTORY":"2"}):
            live=LivePolls()
        running=live.start("reference","first","rss","https://feed.example/private?token=secret","scheduled")
        with running.request("https://feed.example/private","feed.example",10):
            pending,=live.view("reference","first")
            entries=[live.start("reference","first","rss",None,"manual") for _ in range(3)]
            for entry in entries:
                entry.finish("complete")
            self.assertEqual([p["id"] for p in live.view("reference","first")],
                             [running.id,entries[2].id,entries[1].id])
            self.assertFalse(live.view("other","first"))
            self.assertFalse(live.view("reference","second"))
            running.finish("failed",code="network_timeout")
        running.step("intake")
        running.finish("complete")
        latest,prior=live.view("reference","first")
        self.assertEqual(prior["id"],entries[2].id)
        self.assertEqual(latest["outcome"],"failed")
        self.assertEqual(latest["steps"],pending["steps"])
        self.assertNotIn("private",json.dumps(latest))
        self.assertNotIn("secret",json.dumps(latest))
        for _ in range(3):
            live.start("reference","first","rss","https://other.example","scheduled").finish("complete")
        self.assertNotIn(latest,live.view("reference","first"))
        self.assertEqual(live.source_view("reference","first",latest["source_ref"]),[latest])
        self.assertFalse(live.source_view("other","first",latest["source_ref"]))

    def test_live_requests_keep_only_safe_labels_and_summarize_retries(self):
        live=LivePolls()
        for kind,path,phase in [
            ("twitter","/user/fixture/statuses","timeline"),("substack","/api/v1/archive","listing"),
            ("youtube","/feeds/videos.xml","feed"),("rss","/private/feed","feed"),
            ("pubmed","/entrez/eutils/esearch.fcgi","search"),("reddit","/api/comments/search","comments")]:
            with self.subTest(kind=kind):
                run=live.start("reference",kind,kind,None,"manual")
                url="https://provider.example"+path+"?secret=123"
                with self.assertRaises(HTTPError),run.request(url,"provider.example",15):
                    raise HTTPError(url,500,"private",None,None)
                with run.request(url,"provider.example",15):
                    pass
                run.finish("complete")
                record,=live.view("reference",kind)
                request,=record["steps"]
                self.assertEqual((request["phase"],request["number"],request["failed"],
                                  request["last_failure"],request["status"]),(phase,2,1,"HTTP 500",200))
                self.assertNotIn("secret",json.dumps(record))
                self.assertNotIn("private",json.dumps(record))

    def test_live_history_restart_cap_and_expiry_preserve_runtime(self):
        with open_installation(self.state) as (i,db),patch.dict("os.environ",{"DOCSRC_LIVE_POLL_HISTORY":"3"}):
            scheduler=Scheduler(Library(i,db),clock=self.clock)
            public,private="https://example.org/feed","https://example.org/private"
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",settings={"feeds":[
                {"endpoint":public},{"endpoint":private}]}))
            refs={author["author_url"]:author["source_ref"] for author in item["authors"]}
            key=("reference",item["generation"])
            def stored():
                return json.loads(db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
            original=stored()
            interrupted=scheduler.live_polls.start(*key,"rss",private,"scheduled")
            interrupted.step("discovery")
            with db:
                db.execute("""UPDATE connector_runtime SET counts=json_insert(counts,'$.live_polls[#]',json('{}'))""")
            self.now+=timedelta(hours=1)
            history=LivePolls(db,self.clock)
            history.restore()
            for n in range(10):
                history.start(*key,"rss",None,"scheduled",page=n+1).finish("complete")
            snapshot=stored()["live_polls"]
            self.assertEqual([run["page"] for run in snapshot],[10,9,None])
            self.assertEqual(snapshot[-1]["id"],interrupted.id)
            self.assertTrue(snapshot[-1]["restart"])
            self.assertEqual(snapshot[-1]["source"],"example.org")
            self.assertEqual(snapshot[-1]["source_ref"],refs[private])
            self.assertNotEqual(snapshot[-1]["source_ref"],refs[public])
            self.assertNotIn("private",json.dumps(snapshot))
            self.assertEqual(history.view(*key),snapshot)
            with patch.dict("os.environ",{"DOCSRC_LIVE_POLL_HISTORY":"2"}):
                history=LivePolls(db,self.clock)
                history.restore()
                self.assertEqual(stored()["live_polls"],[snapshot[0],snapshot[-1]])
            self.now+=timedelta(hours=23)
            self.assertEqual(history.view(*key),[snapshot[0]])
            history.expire()
            self.assertEqual(stored()["live_polls"],[snapshot[0]])
            self.now+=timedelta(hours=1)
            LivePolls(db,self.clock).restore()
            after=stored()
            self.assertEqual(after.pop("live_polls"),[])
            self.assertEqual(after,original)

    def test_rss_per_item_admission_replay_and_cross_connector_dedup(self):
        raw=FEED
        definition=ScheduleDefinition(kind="rss",settings={"endpoint":"https://example.org/feed",
                    "author_policies":{"A":"auto_save"}},initial_mode="available")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:raw,clock=self.clock)
            configured=scheduler.configure(LOCAL_OWNER,definition)
            self.assertFalse(configured["enabled"])
            self.assertEqual(scheduler.due(),[])
            result=scheduler.poll(LOCAL_OWNER,"reference-rss")
            self.assertIsNone(result["error_code"])
            self.assertEqual(result["counts"],{"replayed":0,"saved":1,"staged":1})
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)
            actor=Actor("connector-"+configured["generation"],frozenset({"reference"}))
            request=db.execute("SELECT request_id FROM connector_items WHERE disposition='saved'").fetchone()[0]
            self.assertEqual(lib.read_observation_artifact(actor,"reference",request,"provider_response","feed.xml"),raw)
            changed=definition.model_copy(update={"admission_default":AdmissionPolicy.AUTO_SAVE})
            edited=scheduler.configure(LOCAL_OWNER,changed,expected_revision=configured["revision"])
            self.assertEqual(edited["revision"],2)
            result=scheduler.poll(LOCAL_OWNER,"reference-rss")
            self.assertEqual(result["counts"],{"replayed":2})
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)
            with self.assertRaisesRegex(Conflict,"already has a rss connector"):
                scheduler.configure(LOCAL_OWNER,definition)
            self.assertEqual(configured["id"],"reference-rss")
            scheduler.delete(LOCAL_OWNER,"reference-rss",edited["revision"],edited["generation"])
            recreated=scheduler.configure(LOCAL_OWNER,definition)
            self.assertNotEqual(recreated["generation"],configured["generation"])
            result=scheduler.poll(LOCAL_OWNER,"reference-rss")
            self.assertEqual(result["counts"],{"replayed":0,"duplicate":1,"staged":1})
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],2)
            self.assertEqual(list(i.work.iterdir()),[])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_rolling_discovery_activity_persists_expires_and_distinguishes_poll_errors(self):
        definition=ScheduleDefinition(kind="rss",settings={"endpoint":"https://example.org/feed"},initial_mode="available")
        def counts(view):
            buckets=view["poll_activity"]["buckets"]
            self.assertEqual(len(buckets),24)
            return tuple(sum(b[key] for b in buckets) for key in ("ok","failed","poll_errors"))
        def missing(*_):
            raise HTTPError("https://example.org/feed",503,"not available",None,None)
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=lambda *_:FEED,clock=self.clock)
            configured=scheduler.configure(LOCAL_OWNER,definition)
            self.assertIsNone(configured["poll_activity"]["since"])
            self.assertEqual(counts(configured),(0,0,0))
            first=scheduler.poll(LOCAL_OWNER,"reference-rss")
            self.assertEqual(counts(first),(1,0,0))
            self.assertEqual(sum(b["latency_samples"] for b in first["poll_activity"]["buckets"]),1)
            self.now+=timedelta(hours=1)
            scheduler.get=missing
            second=scheduler.poll(LOCAL_OWNER,"reference-rss")
            self.assertEqual(counts(second),(1,1,1))
            errors=[e for b in second["poll_activity"]["buckets"] for e in b["errors"]]
            self.assertEqual({(e["scope"],e["code"],e["detail"],e["count"]) for e in errors},
                             {("request","http_503","HTTP 503",1),("poll","http_503","HTTP 503",1)})
            failure=second["last_poll_error"]
            self.assertEqual({e["response_id"] for e in errors},{failure["response_id"]})
            self.assertEqual(second["authors"][0]["last_poll_error"],failure)
            self.now+=timedelta(minutes=5)
            scheduler.get=lambda *_:b"not valid XML"
            third=scheduler.poll(LOCAL_OWNER,"reference-rss")
            self.assertEqual(counts(third),(2,1,2))
            self.assertEqual(sum(b["latency_samples"] for b in third["poll_activity"]["buckets"]),3)
            self.assertEqual(third["failure_count"],2)
            errors=[e for b in third["poll_activity"]["buckets"] for e in b["errors"]]
            self.assertEqual(sum(e["count"] for e in errors),3)
            self.assertEqual(sum(b["unlisted_errors"] for b in third["poll_activity"]["buckets"]),0)
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=lambda *_:FEED,clock=self.clock)
            self.assertEqual(counts(scheduler.list(LOCAL_OWNER)[0]),(2,1,2))
            result=scheduler.poll(LOCAL_OWNER,"reference-rss")
            self.assertEqual(counts(result),(3,1,2))
            self.assertEqual(result["failure_count"],0)
            self.assertIsNone(result["authors"][0]["last_poll_error"])
            self.now=NOW+timedelta(hours=25,minutes=5)
            self.assertEqual(counts(scheduler.list(LOCAL_OWNER)[0]),(0,0,0))
            result=scheduler.poll(LOCAL_OWNER,"reference-rss")
            self.assertEqual(counts(result),(1,0,0))
            stored=json.loads(db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
            self.assertEqual(len(stored["poll_activity"]["bins"]),1)
            self.assertEqual(stored["poll_activity"]["errors"],[])

    def test_collection_reliability_counts_each_review_disposition_once(self):
        from docsrc.core import transient,delivery
        adapter=FixtureAdapter(lambda c,x:PollResult(tuple(discovery(x,key) for key in ("save","both","forward","reject")),
                                                      {"opaque":[1]},"complete_window"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            scheduler.configure(LOCAL_OWNER,self.fixture())
            sub=delivery.create_subscription(lib,LOCAL_OWNER,"reference","all","from_now")
            scheduler.poll(LOCAL_OWNER,"reference-fixture")
            stage=Staging(lib)
            rows=db.execute("SELECT id,revision FROM stage_candidates ORDER BY id").fetchall()
            for row,disposition in zip(rows,("archive_only","save_and_forward","delivery")):
                transient.review(lib,LOCAL_OWNER,"reference",row["id"],row["revision"],"outcome-"+disposition,
                                 disposition=disposition)
            row=rows[-1]
            stage.review(LOCAL_OWNER,ReviewCommand("reject",row["id"],row["revision"],"discard"))
            expected={"accepted":3,"discovered":4,"unattributed":0,
                      "saved_only":1,"saved_and_forwarded":1,"forwarded_only":1,
                      "discarded":1,"pending_review":0,"set_aside":0,"evicted":0}
            current=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(current["acceptance"],expected)
            self.assertNotIn("review_yield",current)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries WHERE subscription_id=?",(sub["id"],)).fetchone()[0],2)
            self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["acceptance"],expected)
            # The dashboard must use the very same disjoint outcome ledger.
            from docsrc.core.overview import activity,connector_activity,connector_activity_periods
            before=db.total_changes
            pulse=activity(lib,LOCAL_OWNER,"reference",now=self.now)
            totals=pulse["connectors"][0]["totals"]
            self.assertEqual({key:totals[key] for key in expected if key!="unattributed"},
                             {key:value for key,value in expected.items() if key!="unattributed"})
            self.assertEqual(totals["classified"],0)
            self.assertEqual(sum(b["discovered"] for b in pulse["buckets"]),4)
            self.assertEqual(sum(b["acknowledged"] for b in pulse["buckets"]),0)
            self.assertEqual(pulse["consumers"][0]["counts"]["pending"],2)
            scoped=connector_activity(lib,LOCAL_OWNER,"reference",now=self.now)
            self.assertEqual(scoped["connectors"],pulse["connectors"])
            self.assertEqual(scoped["buckets"],[{k:v for k,v in b.items() if k not in ("acknowledged","indexed")}
                                               for b in pulse["buckets"]])
            lifetime=connector_activity(lib,LOCAL_OWNER,"reference",days="lifetime",now=self.now+timedelta(days=100))
            self.assertEqual(lifetime["lifetime"]["acceptance"],expected)
            self.assertEqual(lifetime["lifetime"]["intake_progress"]["discovered"],4)
            self.assertEqual(lifetime["connectors"][0]["totals"],{"discovered":4,"accepted":3,"unattributed":0})
            self.assertEqual(lifetime["buckets"],[])
            overview=activity(lib,LOCAL_OWNER,"reference",days=7,lifetime_intake=True,now=self.now+timedelta(days=100))
            self.assertEqual(overview["lifetime"],lifetime["lifetime"])
            self.assertEqual(overview["connectors"],lifetime["connectors"])
            self.assertEqual(len(overview["buckets"]),7)
            self.assertEqual(db.total_changes,before)
            # Grouped windows must agree with standalone reads at the same cutoff.
            for instant in (self.now,self.now+timedelta(days=2)):
                grouped=connector_activity_periods(lib,LOCAL_OWNER,"reference",now=instant)
                for days in (1,7,30):
                    self.assertEqual(grouped[days],connector_activity(lib,LOCAL_OWNER,"reference",days=days,now=instant))
            # A settled revision is not another discovery when replayed.
            for days,slots in ((1,24),(7,7),(30,30)):
                pulse=activity(lib,LOCAL_OWNER,"reference",days=days,now=self.now+timedelta(days=2))
                self.assertEqual(len(pulse["buckets"]),slots)
                self.assertEqual(sum(b["discovered"] for b in pulse["buckets"]),0 if days==1 else 4)

    def test_lifetime_acceptance_uses_one_ledger_for_review_outcomes(self):
        adapter=FixtureAdapter(lambda c,x:PollResult(tuple(discovery(x,key) for key in ("one","two","three","four")),
                                                      {"opaque":[1]},"complete_window"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            scheduler.configure(LOCAL_OWNER,self.fixture())
            result=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(result["intake_progress"],{"discovered":4,"settled":4,"pending":0})
            self.assertEqual(result["acceptance"],{"accepted":0,"discovered":4,"unattributed":0,"saved_only":0,
                "saved_and_forwarded":0,"forwarded_only":0,"discarded":0,"pending_review":4,"set_aside":0,"evicted":0})
            stage=Staging(lib)
            rows=db.execute("SELECT id,revision FROM stage_candidates ORDER BY id").fetchall()
            for n,action in enumerate(("promote","discard","filter")):
                stage.review(LOCAL_OWNER,ReviewCommand("yield-"+action,rows[n]["id"],rows[n]["revision"],action))
            expected={"accepted":1,"discovered":4,"unattributed":0,"saved_only":0,"saved_and_forwarded":1,
                "forwarded_only":0,"discarded":1,"pending_review":1,"set_aside":1,"evicted":0}
            result=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(result["intake_totals"]["staged"],4)
            self.assertEqual(result["acceptance"],expected)
            self.assertNotIn("review_yield",result)
            self.assertNotIn("review_cohort",json.loads(db.execute("SELECT counts FROM connector_runtime").fetchone()[0]))
            self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["acceptance"],expected)
        with open_installation(self.state) as (i,db):
            result=self.scheduler(Library(i,db),adapter).list(LOCAL_OWNER)[0]
            self.assertEqual(result["acceptance"],expected)

    def test_activity_detail_cap_preserves_counts_and_older_unknown_errors(self):
        from docsrc.connectors.scheduler import MAX_ACTIVITY_ERRORS,_activity_view,_record_activity
        from docsrc.connectors.scheduler import _activity_end
        accounting={"poll_activity":{"since":NOW.isoformat(),"bins":{str(_activity_end(NOW)-1):[0,2,1]}}}
        initial=_activity_view(accounting,NOW)["buckets"][-1]
        self.assertEqual(initial["unlisted_errors"],3)
        for n in range(MAX_ACTIVITY_ERRORS+5):
            _record_activity(accounting,NOW,failed=1,error={"scope":"request","author_key":f"fixture{n}",
                "code":"http_404","detail":"HTTP 404","phase":"discovery"})
        last=_activity_view(accounting,NOW)["buckets"][-1]
        self.assertEqual(len(last["errors"]),MAX_ACTIVITY_ERRORS)
        self.assertEqual(last["failed"],MAX_ACTIVITY_ERRORS+7)
        self.assertEqual(last["unlisted_errors"],8)
        self.assertEqual(last["errors"][-1]["detail"],"HTTP 404")

    def test_frozen_batch_backpressure_and_restart_without_retrieval(self):
        adapter=FixtureAdapter(lambda c,x:PollResult((discovery(x,"one"),discovery(x,"two")),
                                                      {"opaque":{"page":1}},"continuation"))
        adapter.newest_first=True
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            scheduler.configure(LOCAL_OWNER,self.fixture())
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1024*1024,overflow="reject")
            result=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(result["error_code"],"admission_blocked")
            self.assertEqual(result["live_checked_at"],result["window_end"])
            self.assertIsNone(result["last_completed_end"])
            self.assertIn("staging capacity exceeded",result["last_poll_error"]["detail"])
            self.assertIn("1 of 1 items",result["last_poll_error"]["detail"])
            self.assertEqual(result["last_poll_error"]["intake_action"],"stage")
            self.assertEqual(result["last_poll_error"]["item_index"],2)
            self.assertTrue(result["pending_batch"])
            from docsrc.core.overview import connector_activity
            lifetime=connector_activity(lib,LOCAL_OWNER,"reference",days="lifetime",now=self.now)
            self.assertEqual(lifetime["lifetime"]["intake_progress"],{
                "discovered":2,"settled":1,"pending":1,"waiting_captions":0})
            recent=connector_activity(lib,LOCAL_OWNER,"reference",now=self.now)
            self.assertEqual(sum(b["discovered"] for b in recent["buckets"]),1)
            self.assertEqual(recent["connectors"][0]["awaiting_intake"],1)
            self.assertEqual(result["progress"]["phase"],"retry_pending")
            self.assertEqual(result["progress"]["completed"],1)
            self.assertEqual(result["progress"]["total"],2)
            self.assertEqual(result["intake_progress"],{"discovered":2,"settled":1,"pending":1})
            self.assertEqual(result["progress"]["counts"],{"replayed":0,"staged":1})
            self.assertIsNone(db.execute("SELECT cursor FROM connector_runtime").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],1)
            self.assertEqual(len(adapter.calls),1)
            self.assertEqual(len(list(i.work.iterdir())),1)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=10,max_bytes=1024*1024)
            def must_not_fetch(*_):
                raise AssertionError("frozen batch must resume without another provider poll")
            resumed=self.scheduler(lib,FixtureAdapter(must_not_fetch))
            self.now+=timedelta(minutes=1)
            checked=result["live_checked_at"]
            result=resumed.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(result["live_checked_at"],checked)
            self.assertIsNone(result["error_code"])
            self.assertEqual(result["coverage"],"continuation")
            self.assertEqual(result["counts"],{"replayed":0,"staged":2})
            self.assertEqual(result["window_summary"]["counts"],{"replayed":0,"staged":2})
            self.assertEqual(result["window_summary"]["pages"],1)
            self.assertEqual(json.loads(db.execute("SELECT cursor FROM connector_runtime").fetchone()[0]),{"opaque":{"page":1}})
            self.assertEqual(len(stage.list(LOCAL_OWNER)["items"]),2)
            self.assertEqual(list(i.work.iterdir()),[])
            follow=FixtureAdapter(lambda c,x:PollResult((discovery(x,"three",admission=AdmissionPolicy.AUTO_SAVE),),
                                                        {"opaque":{"done":True}},"complete_window"))
            self.now+=timedelta(seconds=1)
            final=self.scheduler(lib,follow).poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(final["error_code"])
            self.assertEqual(follow.calls[0].cursor,{"opaque":{"page":1}})
            self.assertEqual(follow.calls[0].end,adapter.calls[0].end)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(final["coverage"],"complete_window")
            self.assertEqual(final["window_summary"]["counts"],{"replayed":0,"staged":2,"saved":1})
            self.assertEqual(final["window_summary"]["pages"],2)
            self.assertEqual(final["intake_totals"],{"staged":2,"saved":1})
            self.assertEqual(db.execute("SELECT count(*) FROM connector_batches").fetchone()[0],0)

    def test_live_check_ignores_initial_history_and_survives_restart(self):
        adapter=FixtureAdapter(lambda *_:PollResult((),{"page":1},"continuation"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=self.scheduler(lib,adapter)
            definition=self.fixture().model_copy(update={"initial_mode":"backfill","backfill_days":1})
            item=scheduler.configure(LOCAL_OWNER,definition)
            scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            scheduler.poll(LOCAL_OWNER,item["id"])
            self.now+=timedelta(hours=5)
            scheduler=self.scheduler(lib,adapter)
            source,=scheduler.list(LOCAL_OWNER)
            self.assertEqual(source["live_status"],"initial_backfill")
            self.assertIsNone(source["live_checked_at"])
            self.assertIsNone(source["live_due_at"])
            self.assertEqual(source["overdue_seconds"],0)
            adapter.run=lambda *_:PollResult((),{"page":2},"provider_window")
            completed=scheduler.poll(LOCAL_OWNER,item["id"])
            # Settling yesterday's snapshot does not imply a check just now.
            self.assertEqual(completed["live_checked_at"],source["window_end"])
            self.assertNotEqual(completed["live_checked_at"],completed["last_success"])
            self.now+=timedelta(minutes=1)
            checked=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(checked["live_status"],"current")
            self.assertEqual(checked["live_due_at"],checked["due_at"])
            self.assertFalse(checked["discovery"].get("latest_published_at"))
            self.now+=timedelta(seconds=definition.interval_seconds+60)
            scheduler=self.scheduler(lib,adapter)
            source,=scheduler.list(LOCAL_OWNER)
            overview,=scheduler.overview(LOCAL_OWNER,"reference",start=None,end=int(self.now.timestamp()),step=3600)
            self.assertEqual(source["overdue_seconds"],60)
            self.assertEqual(overview["overdue_sources"],1)
            self.assertEqual(overview["worst_overdue_seconds"],60)
            self.assertEqual(overview["live_checked_at"],checked["live_checked_at"])
            paused=scheduler.control(LOCAL_OWNER,item["id"],source["revision"],enabled=False)
            self.assertEqual(paused["overdue_seconds"],0)
            self.assertEqual(paused["live_status"],"paused")

    def test_empty_final_page_keeps_backfill_totals_and_next_window_resets(self):
        adapter=FixtureAdapter(lambda c,x:PollResult((discovery(x),),{"page":1},"continuation"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            definition=self.fixture().model_copy(update={"initial_mode":"backfill","backfill_days":1})
            scheduler.configure(LOCAL_OWNER,definition)
            first=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(first["window_summary"]["counts"],{"replayed":0,"staged":1})
            self.assertTrue(first["window_summary"]["initial_backfill"])
            # A successful empty final page must not replace the window totals.
            adapter.run=lambda c,x:PollResult((),{"page":2},"provider_window")
            self.now+=timedelta(seconds=1)
            last=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(last["counts"],{"replayed":0})
            self.assertEqual(last["window_summary"]["counts"],{"replayed":0,"staged":1})
            self.assertEqual(last["window_summary"]["pages"],2)
            self.assertEqual(last["intake_totals"],{"staged":1})
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["window_summary"],last["window_summary"])
            self.now+=timedelta(hours=1)
            adapter.run=lambda c,x:PollResult((discovery(x),),{"page":3},"provider_window")
            next_window=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(next_window["window_summary"]["counts"],{"replayed":1})
            self.assertFalse(next_window["window_summary"]["initial_backfill"])
            self.assertEqual(next_window["window_summary"]["pages"],1)
            self.assertEqual([p["page"] for p in scheduler.live_polls.view("reference",first["generation"])],[1,2,1])
            self.assertEqual(next_window["intake_totals"],{"staged":1})

    def test_pause_during_discovery_fences_worker_and_preserves_window(self):
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db),FixtureAdapter())
            configured=scheduler.configure(LOCAL_OWNER,self.fixture())
            enabled=scheduler.control(LOCAL_OWNER,"reference-fixture",configured["revision"],enabled=True)
            steps=scheduler.poll_steps(LOCAL_OWNER,"reference-fixture",manual=False)
            io=next(steps)
            active=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(active["progress"]["phase"],"discovering")
            paused=scheduler.control(LOCAL_OWNER,active["id"],enabled["revision"],enabled=False)
            self.assertFalse(paused["enabled"])
            self.assertIsNone(paused["lease_until"])
            self.assertEqual(paused["window_begin"],active["window_begin"])
            self.assertEqual(paused["window_end"],active["window_end"])
            with self.assertRaises(LeaseLost):
                steps.send(io.work())
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_batches").fetchone()[0],0)
            self.assertEqual(scheduler.due(),[])
            result=scheduler.poll(LOCAL_OWNER,"reference-fixture",expected_revision=paused["revision"])
            self.assertIsNone(result["error_code"])
            self.assertFalse(result["enabled"])
            self.assertEqual(result["intake_totals"],{"staged":1})

    def test_expired_lease_and_config_revision_fences(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            adapter=FixtureAdapter()
            scheduler=self.scheduler(lib,adapter)
            definition=self.fixture()
            original=scheduler.configure(LOCAL_OWNER,definition)
            lease=scheduler._claim(LOCAL_OWNER,"reference-fixture",original["revision"])
            with self.assertRaises(Conflict):
                scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.now+=timedelta(seconds=601)
            with self.assertRaises(CoreError):
                scheduler._fence(lease)
            result=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(result["error_code"])
            self.assertEqual(len(adapter.calls),1)
            with self.assertRaises(Conflict):
                scheduler.configure(LOCAL_OWNER,definition.model_copy(update={"settings":{"stream":"different"}}),expected_revision=1)
            with self.assertRaises(Conflict):
                scheduler.control(LOCAL_OWNER,"reference-fixture",0,enabled=True)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_batches").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],1)
            self.assertEqual(json.loads(db.execute("SELECT cursor FROM connector_runtime").fetchone()[0]),{"opaque":[1]})

    def test_extension_author_monitoring_is_scoped_revisioned_and_safe_during_poll(self):
        from docsrc.server.auth import Credentials
        from docsrc.core.collections import create_collection
        from docsrc.core.admission_policy import ClassifierSettings, SourcePolicy
        from docsrc.core import admission_classifier
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,clock=self.clock)
            trusted=Credentials(db).trusted_capture().actor
            def inspect(handle):
                return scheduler.monitoring_author(trusted,"reference","twitter",handle)
            def save(view,handle,**changes):
                return scheduler.save_monitoring_author(trusted,"reference","twitter",handle,
                    generation=view["generation"],revision=view["revision"],account={**view["account"],**changes})
            revision,settings=admission_classifier.settings(db,"reference")
            admission_classifier.configure(lib,LOCAL_OWNER,"reference",revision,
                ClassifierSettings(defaults=SourcePolicy(admission="automatic",archive="relevant_and_durable")))
            missing=inspect("MixedCase")
            self.assertFalse(missing["monitored"])
            self.assertEqual(missing["parent_policy"]["admission"],"automatic")
            first=save(missing,"MixedCase",monitoring_reason="Research",
                policy={"classifier":{"relevance_boundaries":"Ignore jokes",
                    "negative_examples":[{"excerpt":"Joke","relevance":"irrelevant"}]}})
            self.assertTrue(first["connector_enabled"])
            self.assertTrue(inspect("mixedcase")["monitored"])
            self.assertEqual(first["account"]["author_url"],"https://x.com/MixedCase")
            self.assertEqual(first["account"]["policy"]["classifier"]["relevance_boundaries"],"Ignore jokes")
            with self.assertRaises(Conflict):
                save(missing,"MixedCase")
            with self.assertRaises(ValueError):
                save(first,"Other")
            # Pure additions can activate without replacing a frozen lease.
            # Edits of existing authors still merge against the desired revision.
            # The saved watch list predates tier settings on upgraded installations.
            db.execute("""UPDATE connector_instances SET definition=json_remove(definition,
                '$.settings.low_min_interval_seconds','$.settings.low_max_interval_seconds',
                '$.settings.accounts[0].poll_tier') WHERE id='reference-twitter'""")
            db.execute("UPDATE connector_runtime SET lease_until=? WHERE instance_id=?",
                ((self.now+timedelta(minutes=5)).isoformat(),"reference-twitter"))
            db.commit()
            second=save(inspect("Second"),"Second",priority=True)
            self.assertFalse(second["queued"])
            self.assertEqual(len(scheduler.list(LOCAL_OWNER)[0]["authors"]),2)
            changed=save(inspect("mixedcase"),"mixedcase",media="all")
            self.assertTrue(changed["queued"])
            self.assertTrue(inspect("Second")["account"]["priority"])
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["definition"]["settings"]["accounts"][0]["media"],None)
            with self.assertRaises(Conflict):
                save(second,"Second",monitoring_reason="stale")
            self.now+=timedelta(minutes=6)
            self.assertTrue(scheduler._apply_pending_configuration("reference-twitter"))
            self.assertEqual(inspect("mixedcase")["account"]["media"],"all")
            self.assertTrue(inspect("Second")["monitored"])
            low=save(inspect("Second"),"Second",poll_tier="low",priority=False)
            self.assertEqual(low["account"]["poll_tier"],"low")
            self.assertFalse(low["account"]["priority"])
            legacy=save(low,"Second",priority=True)
            self.assertEqual(legacy["account"]["poll_tier"],"high")
            # Existing paused connector stays paused; capture credentials do
            # not acquire arbitrary connector management rights.
            active=scheduler.list(LOCAL_OWNER)[0]
            scheduler.control(LOCAL_OWNER,active["id"],active["revision"],enabled=False)
            self.assertFalse(save(inspect("Third"),"Third")["connector_enabled"])
            with self.assertRaises(CoreError):
                scheduler.configure(trusted,ScheduleDefinition(kind="rss"))
            capture=Credentials(db).authenticate(Credentials(db).create("capture","fixture")["token"]).actor
            with self.assertRaises(CoreError):
                scheduler.monitoring_author(capture,"reference","twitter","Second")
            create_collection(db,"other")
            with self.assertRaises(CoreError):
                scheduler.monitoring_author(trusted,"other","twitter","Second")

    def test_author_monitoring_edits_shared_research_priority_without_rescheduling(self):
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=self.clock)

            def inspect(handle):
                return scheduler.monitoring_author(LOCAL_OWNER,"reference","twitter",handle)

            def save(view,handle,**changes):
                return scheduler.save_monitoring_author(LOCAL_OWNER,"reference","twitter",handle,
                    generation=view["generation"],revision=view["revision"],account={**view["account"],**changes})

            first=save(inspect("First"),"First",research_priority="high")
            self.assertEqual(first["account"]["research_priority"],"high")
            self.assertFalse(first["account"]["priority"])
            second=inspect("Second")
            source=second["source_choices"][0]
            self.assertEqual(source["research_priority"],"high")
            linked=save(second,"Second",source_identity={"id":source["id"],"revision":source["revision"]})
            self.assertEqual(linked["account"]["research_priority"],"high")

            first=inspect("First")
            changed=save(first,"First",research_priority="experimental")
            self.assertEqual(changed["revision"],first["revision"])
            self.assertEqual(inspect("Second")["account"]["research_priority"],"experimental")
            with self.assertRaisesRegex(Conflict,"shared research priority changed"):
                save(first,"First",research_priority="standard")

            active=scheduler.list(LOCAL_OWNER)[0]
            definition=ScheduleDefinition.model_validate(active["definition"])
            definition.settings["accounts"]=[a for a in definition.settings["accounts"]
                                             if a["author_url"]==linked["account"]["author_url"]]
            scheduler.configure(LOCAL_OWNER,definition,expected_revision=active["revision"])
            removed=inspect("First")
            self.assertFalse(removed["monitored"])
            self.assertEqual(removed["account"]["source_identity"],changed["account"]["source_identity"])
            self.assertEqual(removed["account"]["research_priority"],"experimental")
            self.assertEqual(save(removed,"First")["account"]["research_priority"],"experimental")

    def test_configuration_edits_during_discovery_keep_the_active_batch_frozen(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            adapter=FixtureAdapter()
            scheduler=self.scheduler(lib,adapter)
            definition=self.fixture()
            original=scheduler.configure(LOCAL_OWNER,definition)
            steps=scheduler.poll_steps(LOCAL_OWNER,original["id"])
            io=next(steps)
            active=scheduler.list(LOCAL_OWNER)[0]
            changed=definition.model_copy(update={"interval_seconds":1800,"admission_default":AdmissionPolicy.AUTO_SAVE})
            queued=scheduler.configure(LOCAL_OWNER,changed,expected_revision=original["revision"])
            self.assertEqual(queued["revision"],original["revision"])
            self.assertEqual(queued["definition"],original["definition"])
            self.assertEqual(queued["lease_until"],active["lease_until"])
            edit=queued["pending_configuration"]
            self.assertEqual(edit["definition"]["interval_seconds"],1800)
            with self.assertRaises(Conflict):
                scheduler.configure(LOCAL_OWNER,definition,expected_revision=original["revision"])
            changed=changed.model_copy(update={"interval_seconds":900})
            queued=scheduler.configure(LOCAL_OWNER,changed,expected_revision=edit["revision"])
            # A repeated request does not create a new revision.
            self.assertEqual(scheduler.configure(LOCAL_OWNER,changed,expected_revision=queued["pending_configuration"]["revision"])["pending_configuration"],
                             queued["pending_configuration"])
            with self.assertRaises(StopIteration) as completed:
                steps.send(io.work())
            result=completed.exception.value
            self.assertIsNone(result["error_code"],result)
            self.assertIsNone(result["pending_configuration"])
            self.assertEqual(result["revision"],queued["pending_configuration"]["revision"])
            self.assertEqual(result["definition"]["interval_seconds"],900)
            self.assertEqual(result["counts"],{"replayed":0,"staged":1})
            self.assertEqual(result["definition"]["admission_default"],"auto_save")
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)
            self.now+=timedelta(minutes=1)
            adapter.run=lambda c,x:PollResult((discovery(x,"next"),),None,"complete_window")
            following=scheduler.poll(LOCAL_OWNER,original["id"])
            self.assertEqual(following["counts"],{"replayed":0,"saved":1})

    def test_busy_dashboard_queue_cannot_starve_recurring_work(self):
        from docsrc.server.runtime import WriterDispatch
        dispatch=WriterDispatch()
        try:
            for _ in range(8):
                dispatch.submit(lambda:None)
            poll=dispatch.submit(lambda:True,network=True,lane="recurring")
            for _ in range(2):
                dispatch.run_one()
            self.assertTrue(poll.result(timeout=0))
        finally:
            dispatch.close()

    def test_overdue_provider_read_releases_lane_and_fences_late_result(self):
        from threading import Event
        from docsrc.server.runtime import WriterDispatch
        from docsrc.core.io_steps import IO
        started=Event()
        release=Event()
        def blocked(config,context):
            started.set()
            release.wait(10)
            return PollResult((discovery(context),),{"late":True},"complete_window")
        def blocked_capture():
            yield IO(lambda:release.wait(10))
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db),FixtureAdapter(blocked),get=lambda *_:FEED)
            for definition in (self.fixture(),ScheduleDefinition(kind="rss",initial_mode="available",
                    settings={"endpoint":"https://example.org/feed"})):
                item=scheduler.configure(LOCAL_OWNER,definition)
                scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            dispatch=WriterDispatch(db)
            def automatic():
                return dispatch.submit(lambda:scheduler.run_due_steps(LOCAL_OWNER,mutate=dispatch.mutate),
                                       network=True,lane="recurring")
            try:
                capture=dispatch.submit(blocked_capture,network=True,lane="capture")
                dispatch.run_one()
                poll=automatic()
                dispatch.run_one()
                self.assertTrue(started.wait(2))
                self.now+=timedelta(seconds=601)
                with patch("docsrc.server.runtime.time.monotonic",return_value=time.monotonic()+601):
                    dispatch.run_one()
                self.assertEqual(poll.result(timeout=0)[0]["error_code"],"network_timeout")
                healthy=automatic()
                deadline=time.monotonic()+5
                while not healthy.done() and time.monotonic()<deadline:
                    if not dispatch.run_one():
                        time.sleep(.01)
                result=healthy.result(timeout=0)[0]
                self.assertEqual(result["id"],"reference-rss")
                self.assertIsNone(result["error_code"])
                self.assertFalse(capture.done())
                release.set()
                self.assertIsInstance(dispatch.draining.exception(timeout=2),TimeoutError)
                dispatch.run_one()
                self.assertIsNone(dispatch.draining)
                row=scheduler._row("reference-fixture")
                self.assertIsNone(row["cursor"])
                self.assertIsNone(row["lease_until"])
                self.assertEqual(row["failure_count"],1)
                self.assertEqual(row["error_code"],"network_timeout")
            finally:
                release.set()
                dispatch.close()

    def test_writer_accepts_configuration_while_poll_io_is_stalled(self):
        from threading import Event
        from docsrc.server.http import Handler
        from docsrc.server.runtime import WriterDispatch
        release=Event()
        def blocked(config,context):
            if not release.wait(5):
                raise RuntimeError("test poll timed out")
            return PollResult((discovery(context),),None,"complete_window")
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db),FixtureAdapter(blocked))
            definition=self.fixture()
            original=scheduler.configure(LOCAL_OWNER,definition)
            dispatch=WriterDispatch(db)
            try:
                poll=dispatch.submit(lambda:scheduler.poll_steps(LOCAL_OWNER,original["id"]),network=True,lane="recurring")
                dispatch.run_one()
                self.assertIn("recurring",dispatch.active)
                handler=object.__new__(Handler)
                handler.command="POST"
                handler.path="/api/v2/collections/reference/connectors/configure"
                handler._body=lambda:json.dumps({"definition":definition.model_dump(mode="json"),
                    "revision":original["revision"]}).encode()
                network=handler._network_mutation()
                self.assertFalse(network)
                edit=dispatch.submit(lambda:scheduler.configure(LOCAL_OWNER,
                    definition.model_copy(update={"interval_seconds":900}),expected_revision=original["revision"]),network=network)
                dispatch.run_one()
                self.assertTrue(edit.done())
                self.assertFalse(poll.done())
                pending=edit.result()["pending_configuration"]
                self.assertIsNotNone(pending)
                # Exhaust the polling queue and hold a classifier batch.
                # Neither may consume the capacity for dashboard I/O.
                from docsrc.core.io_steps import IO
                def classify():
                    yield IO(lambda:release.wait(5))
                classification=dispatch.submit(classify,network=True,lane="classification")
                dispatch.run_one()
                self.assertIn("classification",dispatch.active)
                for _ in range(8):
                    dispatch.submit(lambda:None,network=True,lane="recurring")
                def preview():
                    return (yield IO(lambda:"fixture preview"))
                read=dispatch.submit(preview,network=True)
                local=dispatch.submit(lambda:True)
                deadline=time.monotonic()+2
                while not (read.done() and local.done()) and time.monotonic()<deadline:
                    if not dispatch.run_one():time.sleep(.01)
                self.assertTrue(local.result(timeout=0))
                self.assertEqual(read.result(timeout=0),"fixture preview")
                self.assertFalse(poll.done())
                self.assertFalse(classification.done())
                release.set()
                deadline=time.monotonic()+5
                while not poll.done() and time.monotonic()<deadline:
                    if not dispatch.run_one():time.sleep(.01)
                self.assertTrue(poll.done())
                result=poll.result()
                self.assertEqual(result["revision"],pending["revision"])
                self.assertIsNone(result["pending_configuration"])
                self.assertIsNone(result["error_code"])
            finally:
                release.set()
                dispatch.close()

    def test_poll_tier_changes_commit_while_discovery_is_stalled(self):
        from threading import Event
        from docsrc.connectors.scheduler import PollTierConflict
        from docsrc.server.runtime import WriterDispatch

        release=Event()
        started=Event()

        def blocked(*_):
            started.set()
            if not release.wait(5):
                raise RuntimeError("test poll timed out")
            return b'{"code":200,"results":[],"cursor":{"top":null,"bottom":null}}'

        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=self.clock,get=blocked)
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,settings={"priority_author_limit":1,"accounts":[
                {"author_url":"https://x.com/"+author} for author in ("first","second","third")]})
            item=scheduler.configure(LOCAL_OWNER,definition)
            dispatch=WriterDispatch(db)
            try:
                poll=dispatch.submit(lambda:scheduler.poll_steps(LOCAL_OWNER,item["id"],
                    author_url=item["authors"][0]["author_url"],mutate=dispatch.mutate),network=True)
                dispatch.run_one()
                lease_until=scheduler.list(LOCAL_OWNER)[0]["lease_until"]
                deadline=time.monotonic()+2
                while not started.is_set() and time.monotonic()<deadline:
                    if not dispatch.run_one():time.sleep(.01)
                self.assertTrue(started.is_set())
                for index,tier in enumerate(("low","high","low")):
                    author=item["authors"][index]
                    edit=dispatch.submit(lambda:scheduler.set_poll_tier(LOCAL_OWNER,"reference",author["author_url"],tier,
                        generation=item["generation"],started_at=author["monitoring_started_at"],expected_tier="standard"))
                    dispatch.run_one()
                    self.assertTrue(edit.done())
                    changed=edit.result()
                    self.assertIsNone(changed["pending_configuration"])
                    self.assertEqual(changed["authors"][index]["poll_tier"],tier)
                    self.assertEqual(changed["lease_until"],lease_until)
                    self.assertFalse(poll.done())
                release.set()
                deadline=time.monotonic()+5
                while not poll.done() and time.monotonic()<deadline:
                    if not dispatch.run_one():time.sleep(.01)
                self.assertTrue(poll.done())
                finished=poll.result()
                self.assertIsNone(finished["error_code"])
                self.assertIsNotNone(finished["authors"][0]["last_completed_end"])
                self.assertEqual([a["poll_tier"] for a in finished["authors"]],["low","high","low"])
                first=finished["authors"][0]
                with self.assertRaisesRegex(PollTierConflict,"High tier limit of 1"):
                    scheduler.set_poll_tier(LOCAL_OWNER,"reference",first["author_url"],"high",
                        generation=item["generation"],started_at=first["monitoring_started_at"],expected_tier="low")
                with self.assertRaisesRegex(PollTierConflict,"changed elsewhere"):
                    scheduler.set_poll_tier(LOCAL_OWNER,"reference",first["author_url"],"standard",
                        generation=item["generation"],started_at=first["monitoring_started_at"],expected_tier="high")
            finally:
                release.set()
                dispatch.close()

    def test_queued_configuration_survives_restart_and_frozen_batch_retry(self):
        adapter=FixtureAdapter(lambda c,x:PollResult((discovery(x,"one"),discovery(x,"two")),None,"complete_window"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            definition=self.fixture()
            original=scheduler.configure(LOCAL_OWNER,definition)
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1024*1024,overflow="reject")
            result=scheduler.poll(LOCAL_OWNER,original["id"])
            self.assertTrue(result["pending_batch"])
            blocked,=scheduler.live_polls.view("reference",original["generation"])
            self.assertEqual((blocked["outcome"],blocked["code"],blocked["retained"]),("failed","admission_blocked",True))
            self.assertEqual(blocked["steps"][-1]["counts"]["staged"],1)
            self.assertEqual(blocked["steps"][-1]["index"],2)
            queued=scheduler.configure(LOCAL_OWNER,definition.model_copy(update={"interval_seconds":900,
                "admission_default":AdmissionPolicy.AUTO_SAVE}),expected_revision=result["revision"])
            pending=queued["pending_configuration"]
            self.assertEqual(queued["batch_digest"],result["batch_digest"])
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["pending_configuration"],pending)
            self.assertEqual(scheduler.live_polls.view("reference",original["generation"]),[blocked])
            scheduler.run_due(LOCAL_OWNER)
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["pending_configuration"],pending)
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=10,max_bytes=1024*1024,overflow="reject")
            settled=scheduler.poll(LOCAL_OWNER,original["id"])
            self.assertIsNone(settled["error_code"],settled)
            self.assertFalse(settled["pending_batch"])
            self.assertIsNone(settled["pending_configuration"])
            self.assertEqual(settled["revision"],pending["revision"])
            self.assertEqual(settled["definition"]["interval_seconds"],900)
            self.assertEqual(settled["intake_totals"],{"staged":2})
            resumed,previous=scheduler.live_polls.view("reference",original["generation"])
            self.assertEqual(previous,blocked)
            self.assertEqual([step["phase"] for step in resumed["steps"]],["page","intake"])
            self.assertTrue(resumed["steps"][0]["resumed"])
            self.assertEqual(resumed["counts"]["staged"],2)
            self.assertEqual(len(adapter.calls),1)

    def test_restart_fences_only_abandoned_leases_and_preserves_x_cooldown(self):
        endpoint="https://x.com/fixture"
        def limited(url,*_):
            raise HTTPError(url,429,"limited",{"Retry-After":"360"},None)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,clock=self.clock,get=limited)
            definition=ScheduleDefinition(kind="twitter",settings={"accounts":[{"author_url":endpoint}]})
            item=scheduler.configure(LOCAL_OWNER,definition)
            enabled=scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            lease=scheduler._claim(LOCAL_OWNER,item["id"],enabled["revision"],author_key=endpoint)
            # A compatible scheduling edit keeps the original worker authorized.
            updated=definition.model_copy(update={"settings":{"accounts":[{"author_url":endpoint,"priority":True}]}})
            scheduler.configure(LOCAL_OWNER,updated,expected_revision=enabled["revision"])
            lib.recover()
            other=Scheduler(lib,clock=self.clock)
            self.assertEqual(other.due(),[])
            other._fence(lease)
            # Stop after durable request accounting but before poll completion.
            with self.assertRaises(HTTPError):
                scheduler._provider_get(lease,"https://api.fxtwitter.com/2/profile/fixture/statuses",
                                        4096,"api.fxtwitter.com",lambda work:work())
            before=dict(scheduler._row(item["id"]))
            counts=json.loads(before.pop("counts"))
            self.assertEqual(counts.pop("lease_configuration_revision"),lease.revision)
            self.assertEqual(counts.pop("backend_leases")[endpoint]["epoch"],lease.epoch)
        with open_installation(self.state) as (i,db):
            # First startup seeds the empty publication history for this new
            # membership. Neither that seed nor lease fencing should repeat.
            counts["author_schedule"][endpoint]["freshness"]={"hourly_days":{},"history_seeded":2}
            recover_interrupted_polls(db)
            changes=db.total_changes
            recover_interrupted_polls(db)
            self.assertEqual(db.total_changes,changes)
            scheduler=Scheduler(Library(i,db),clock=self.clock)
            after=dict(scheduler._row(item["id"]))
            self.assertEqual(json.loads(after.pop("counts")),counts)
            self.assertEqual(after,{**before,"lease_epoch":lease.epoch+1,"lease_until":None})
            with self.assertRaises(LeaseLost):
                scheduler._fence(lease)
            self.now+=timedelta(seconds=359)
            self.assertEqual(scheduler.due(),[])
            self.now+=timedelta(seconds=1)
            self.assertEqual(scheduler.due(),[item["id"]])

    def test_queued_configuration_applies_after_abandoned_lease_expires(self):
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db),FixtureAdapter())
            definition=self.fixture()
            original=scheduler.configure(LOCAL_OWNER,definition)
            lease=scheduler._claim(LOCAL_OWNER,original["id"],original["revision"])
            pending=scheduler.configure(LOCAL_OWNER,definition.model_copy(update={"interval_seconds":900}),
                expected_revision=original["revision"])["pending_configuration"]
        self.now=lease.deadline+timedelta(seconds=1)
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db),FixtureAdapter())
            self.assertEqual(scheduler.run_due(LOCAL_OWNER),[])
            result=scheduler.list(LOCAL_OWNER)[0]
            self.assertIsNone(result["pending_configuration"])
            self.assertEqual(result["revision"],pending["revision"])
            self.assertIsNone(result["lease_until"])
            self.assertFalse(result["enabled"])
            self.assertEqual(result["definition"]["interval_seconds"],900)

    def test_invalid_queued_edit_is_isolated_and_retried(self):
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db),FixtureAdapter(),get=lambda *_:FEED)
            item=scheduler.configure(LOCAL_OWNER,self.fixture())
            lease=scheduler._claim(LOCAL_OWNER,item["id"],item["revision"])
            scheduler.configure(LOCAL_OWNER,self.fixture(interval_seconds=900),expected_revision=item["revision"])
            healthy=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",initial_mode="available",
                settings={"endpoint":"https://example.org/feed"}))
            scheduler.control(LOCAL_OWNER,healthy["id"],healthy["revision"],enabled=True)
            self.now=lease.deadline+timedelta(seconds=1)
            with patch.dict(scheduler.registry,{"fixture":None}):
                failed,success=scheduler.run_due(LOCAL_OWNER)
                self.assertEqual(failed["error_code"],"scheduler_configuration")
                self.assertEqual(success["id"],healthy["id"])
                self.assertIsNone(success["error_code"])
                self.assertEqual(scheduler.run_due(LOCAL_OWNER),[])
            self.now+=timedelta(seconds=30)
            self.assertEqual(scheduler.run_due(LOCAL_OWNER),[])
            recovered=scheduler.list(LOCAL_OWNER)[0]
            self.assertIsNone(recovered["pending_configuration"])
            self.assertIsNone(recovered["scheduler_error"])
            self.assertEqual(recovered["definition"]["interval_seconds"],900)

    def test_changed_immutable_revision_rejected_and_retry_delay(self):
        adapter=FixtureAdapter()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            scheduler.configure(LOCAL_OWNER,self.fixture(admission_default=AdmissionPolicy.AUTO_SAVE))
            first=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(first["error_code"])
            adapter.run=lambda c,x:PollResult((discovery(x,text="Different content"),),{"changed":True},"complete_window")
            conflict=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(conflict["error_code"],"conflict")
            self.assertEqual(conflict["failure_count"],1)
            self.assertEqual(json.loads(db.execute("SELECT cursor FROM connector_runtime").fetchone()[0]),{"opaque":[1]})
            def limited(*_):
                raise HTTPError("https://example.org/private-token",429,"secret",{"Retry-After":"900"},None)
            adapter.run=limited
            failure=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(failure["error_code"],"rate_limited")
            self.assertNotIn("private-token",json.dumps(failure))
            self.assertGreaterEqual(datetime.fromisoformat(failure["due_at"])-self.now,timedelta(seconds=900))
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)

    def test_http_failure_reports_status_without_provider_url_or_body(self):
        def missing(*_):
            raise HTTPError("https://example.org/private-token",404,"secret",{},None)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,FixtureAdapter(missing))
            configured=scheduler.configure(LOCAL_OWNER,self.fixture())
            self.assertIsNone(configured["last_poll_error"])
            failure=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(failure["error_code"],"http_404")
            self.assertEqual(failure["error_detail"],"HTTP 404")
            diagnostic={"at":NOW.isoformat(timespec="microseconds"),"code":"http_404","detail":"HTTP 404",
                        "author_url":None,"phase":"discovery"}
            self.assertEqual(failure["last_poll_error"],diagnostic)
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["last_poll_error"],diagnostic)
            self.assertNotIn("private-token",json.dumps(failure))
            self.assertNotIn("secret",json.dumps(failure))
            self.assertIsNone(failure["last_success"])
        self.now+=timedelta(seconds=60)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,FixtureAdapter())
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["last_poll_error"],diagnostic)
            result=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(result["error_code"])
            self.assertEqual(result["last_poll_error"],diagnostic)
            self.assertIsNotNone(result["last_success"])

    def test_recovery_between_shared_save_and_checkpoint_and_delete_suppression(self):
        adapter=FixtureAdapter(lambda c,x:PollResult((discovery(x,"one"),discovery(x,"two")),
                                                      {"opaque":"next"},"complete_window"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            definition=self.fixture(admission_default=AdmissionPolicy.AUTO_SAVE)
            scheduler.configure(LOCAL_OWNER,definition)
            from docsrc.connectors.scheduler import acquire_steps as original_acquire
            def interrupted(*args,**kwargs):
                yield from original_acquire(*args,**kwargs)
                raise KeyboardInterrupt()
            with patch("docsrc.connectors.scheduler.acquire_steps",side_effect=interrupted):
                with self.assertRaises(KeyboardInterrupt):
                    scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            saved=lib.list(LOCAL_OWNER)[0]
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],0)
            batch=db.execute("SELECT * FROM connector_batches").fetchone()
            directory=i.work/batch["work_id"]
            before=json.loads(batch["plan"])
            self.assertEqual(len(list(directory.iterdir())),1)  # Same bytes in both packets.
            plan=plan_delete(lib,LOCAL_OWNER,saved["document_id"])
            self.assertTrue(plan["can_delete"],plan["blockers"])
            delete(lib,LOCAL_OWNER,saved["document_id"],plan["digest"])
            row=db.execute("SELECT * FROM connector_batches").fetchone()
            after=json.loads(row["plan"])
            self.assertEqual(after["items"][0]["kind"],"suppressed")
            self.assertNotIn("metadata",after["items"][0])
            self.assertEqual(after["items"][1],before["items"][1])
            self.assertEqual(row["size"],batch["size"])
            self.assertEqual(len(list(directory.iterdir())),1)
        with open_installation(self.state) as (i,db):
            recover_interrupted_polls(db)
            lib=Library(i,db);scheduler=self.scheduler(lib,FixtureAdapter(lambda *_: (_ for _ in ()).throw(AssertionError("must not fetch"))))
            result=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(result["error_code"])
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["external_id"],"two")
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],1)
            self.assertEqual(result["counts"],{"replayed":0,"suppressed":1,"saved":1})
            revised=FixtureAdapter(lambda c,x:PollResult((discovery(x,revision="2",text="Updated provider content"),),
                                                        {"opaque":"next"},"complete_window"))
            result=self.scheduler(lib,revised).poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(result["error_code"])
            self.assertEqual(result["counts"],{"replayed":0,"suppressed":1})
            self.assertEqual([row["external_id"] for row in lib.list(LOCAL_OWNER)],["two"])

    def test_batch_delete_during_a_blocked_poll_keeps_unrelated_inputs_and_cursor(self):
        def discover(_,context):
            return PollResult((discovery(context,"one",text="common"),
                               discovery(context,"two",text="common"),
                               discovery(context,"three",text="still pending")),
                              {"page":1},"complete_window")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            adapter=FixtureAdapter(discover)
            scheduler=self.scheduler(lib,adapter)
            scheduler.configure(LOCAL_OWNER,self.fixture())
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1024*1024,overflow="reject")
            waiting=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertTrue(waiting["pending_batch"])
            context=adapter.calls[0]
            packets=(*discover(None,context).items[:2],discovery(context,"unrelated"))
            saved=[lib.save(LOCAL_OWNER,IntakeRequest("saved-"+item.provider_item_id,"reference",
                AdmissionPolicy.AUTO_SAVE,item.input)) for item in packets]
            selection=tuple((receipt.document_id,receipt.version_id) for receipt in reversed(saved))
            preview=plan_batch_delete(lib,LOCAL_OWNER,selection)
            self.assertTrue(preview["can_delete"],preview)
            work_files=[entry for entry in preview["files"] if entry["path"].startswith("work/")]
            self.assertEqual([entry["action"] for entry in work_files],["delete"])
            deleted=delete_batch(lib,LOCAL_OWNER,selection,preview["digest"])
            self.assertEqual(deleted["status"],"completed",deleted)
            self.assertFalse((i.state/work_files[0]["path"]).exists())
            self.assertIsNone(db.execute("SELECT cursor FROM connector_runtime").fetchone()[0])
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=10,max_bytes=1024*1024)
            resumed=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(resumed["error_code"],resumed)
            self.assertEqual(resumed["counts"],{"replayed":0,"staged":2,"suppressed":1})
            self.assertEqual(json.loads(db.execute("SELECT cursor FROM connector_runtime").fetchone()[0]),{"page":1})

    def test_delete_during_connector_retrieval_fences_the_save(self):
        url="https://example.org/article"
        identity=DocumentIdentity("web",url)
        def discover(_,context):
            item=replace(discovery(context),identity=identity,input=AcquisitionRequest(url))
            return PollResult((item,discovery(context,"next")),{"page":1},"complete_window")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=self.scheduler(lib,FixtureAdapter(discover))
            scheduler.configure(LOCAL_OWNER,self.fixture(admission_default=AdmissionPolicy.AUTO_SAVE))
            poll=scheduler.poll_steps(LOCAL_OWNER,"reference-fixture")
            page=next(poll).work()
            packet=DocumentPacket(identity,DocumentMetadata("Article",source_url=url),b"Fixture text",(),
                                  "full_text",Provenance("fixture",self.now))
            saved=lib.save(LOCAL_OWNER,IntakeRequest("prior-article","reference",AdmissionPolicy.AUTO_SAVE,packet))
            poll.send(page)  # The producer is waiting off the writer.
            plan=plan_delete(lib,LOCAL_OWNER,saved.document_id)
            self.assertTrue(plan["can_delete"],plan["blockers"])
            delete(lib,LOCAL_OWNER,saved.document_id,plan["digest"])
            with self.assertRaises(StopIteration) as done:
                poll.send(packet)
            self.assertIsNone(done.exception.value["error_code"])
            self.assertEqual(done.exception.value["counts"],{"replayed":0,"suppressed":1,"saved":1})
            self.assertEqual([row["external_id"] for row in lib.list(LOCAL_OWNER)],["next"])

    def test_discard_pending_is_explicit_and_preserves_accepted_items(self):
        adapter=FixtureAdapter(lambda c,x:PollResult((discovery(x,"one"),discovery(x,"two")),{"page":1},"complete_window"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            scheduler.configure(LOCAL_OWNER,self.fixture())
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1024*1024,overflow="reject")
            result=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertTrue(result["pending_batch"])
            with self.assertRaises(Conflict):
                scheduler.discard_pending(LOCAL_OWNER,"reference-fixture",1,"a"*64)
            discarded=scheduler.discard_pending(LOCAL_OWNER,"reference-fixture",1,result["batch_digest"])
            self.assertFalse(discarded["pending_batch"])
            self.assertIsNone(db.execute("SELECT cursor FROM connector_runtime").fetchone()[0])
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items WHERE disposition='discarded'").fetchone()[0],1)
            self.assertEqual(list(i.work.iterdir()),[])
            replay=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(replay["counts"],{"replayed":2})
            self.assertIsNone(replay["error_code"])

    def test_delete_active_connector_preserves_documents_staging_and_evidence(self):
        adapter=FixtureAdapter(lambda c,x:PollResult((
            discovery(x,"saved",admission=AdmissionPolicy.AUTO_SAVE),
            discovery(x,"staged",admission=AdmissionPolicy.STAGE)),None,"complete_window"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            configured=scheduler.configure(LOCAL_OWNER,self.fixture())
            result=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(result["error_code"])
            sources=lib.list(LOCAL_OWNER)
            staged=Staging(lib).list(LOCAL_OWNER)["items"]
            self.assertEqual(len(sources),1)
            self.assertEqual(len(staged),1)
            markdown=lib.read_markdown(LOCAL_OWNER,sources[0]["document_id"])
            generation=configured["generation"]
            with self.assertRaises(CoreError):
                scheduler.delete(Actor("denied",frozenset()),"reference-fixture",1,generation)
            with self.assertRaises(Conflict):
                scheduler.delete(LOCAL_OWNER,"reference-fixture",2,generation)
            active=scheduler.control(LOCAL_OWNER,"reference-fixture",1,enabled=True)
            lease=scheduler._claim(LOCAL_OWNER,"reference-fixture",active["revision"])
            self.assertEqual(scheduler.delete(LOCAL_OWNER,"reference-fixture",active["revision"],generation),
                             {"id":"reference-fixture","deleted":True})
            self.assertEqual(scheduler.list(LOCAL_OWNER),[])
            self.assertEqual(lib.list(LOCAL_OWNER),sources)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,sources[0]["document_id"]),markdown)
            self.assertEqual(Staging(lib).list(LOCAL_OWNER)["items"],staged)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            recreated=scheduler.configure(LOCAL_OWNER,self.fixture())
            self.assertNotEqual(recreated["generation"],generation)
            with self.assertRaises(Conflict):
                scheduler.delete(LOCAL_OWNER,"reference-fixture",recreated["revision"],generation)
            with self.assertRaises(Conflict):
                scheduler.poll(LOCAL_OWNER,"reference-fixture",expected_revision=recreated["revision"],expected_generation=generation)
            with self.assertRaises(LeaseLost):
                scheduler._fence(lease)

    def test_remove_watch_source_then_delete_final_source_with_queued_configuration(self):
        first,second="https://example.org/feed", "https://example.net/feed"
        definition=ScheduleDefinition(kind="rss",settings={"feeds":[{"endpoint":first},{"endpoint":second}]})
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=self.clock,get=lambda *_:FEED)
            item=scheduler.configure(LOCAL_OWNER,definition)
            active=scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            poll=scheduler.poll_steps(LOCAL_OWNER,item["id"],author_url=second)
            try:
                discover=next(poll)
                generation=item["generation"]
                queued=scheduler.remove_source(LOCAL_OWNER,item["id"],active["revision"],generation,first)
                pending=queued["pending_configuration"]
                self.assertEqual([f["endpoint"] for f in pending["definition"]["settings"]["feeds"]],[second])
                with self.assertRaises(Conflict):
                    scheduler.remove_source(LOCAL_OWNER,item["id"],active["revision"],generation,second)
                self.assertEqual(scheduler.remove_source(LOCAL_OWNER,item["id"],pending["revision"],generation,second),
                                 {"id":item["id"],"deleted":True})
                recreated=scheduler.configure(LOCAL_OWNER,definition)
                self.assertNotEqual(recreated["generation"],generation)
                self.assertEqual({a["author_url"] for a in recreated["authors"]},{first,second})
                with self.assertRaises(LeaseLost):
                    poll.send(discover.work())
                self.assertEqual(scheduler.due(),[])
                self.assertEqual(list(i.work.iterdir()),[])
            finally:
                poll.close()

    def test_restart_finishes_connector_deletion_with_retained_batch(self):
        adapter=FixtureAdapter(lambda c,x:PollResult((discovery(x,"one"),discovery(x,"two")),None,"complete_window"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            scheduler.configure(LOCAL_OWNER,self.fixture())
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1024*1024,overflow="reject")
            item=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertTrue(item["pending_batch"])
            with patch("docsrc.connectors.scheduler.shutil.rmtree",side_effect=OSError("interrupted scratch cleanup")):
                with self.assertRaises(OSError):
                    scheduler.delete(LOCAL_OWNER,item["id"],item["revision"],item["generation"])
            self.assertEqual(scheduler.due(),[])
            self.assertEqual(db.execute("SELECT state FROM connector_batches").fetchone()[0],"cleanup")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib,adapter)
            lib.recover()
            self.assertEqual(scheduler.list(LOCAL_OWNER),[])
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)
            self.assertEqual(list(i.work.iterdir()),[])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            recreated=scheduler.configure(LOCAL_OWNER,self.fixture())
            self.assertNotEqual(recreated["generation"],item["generation"])

    def test_provider_windows_from_now_backfill_and_retraction(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            raw=FEED
            scheduler=Scheduler(lib,clock=self.clock,get=lambda *_:raw)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",settings={"endpoint":"https://example.org/feed"}))
            self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-rss")["counts"],{"replayed":0})
            self.assertEqual(lib.list(LOCAL_OWNER),[])
            raw=FEED.replace(b"<guid>1</guid>",b"<guid>3</guid>")
            self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-rss")["counts"],{"replayed":0,"staged":1})
            def get(url,limit,host):
                self.assertEqual(host,"eutils.ncbi.nlm.nih.gov")
                if "esearch" in url:
                    self.assertIn("mindate=2025%2F12%2F25",url)
                    return b'{"esearchresult":{"count":"1","idlist":["7"]}}'
                return XML
            pub=Scheduler(lib,clock=self.clock,get=get)
            pub.configure(LOCAL_OWNER,ScheduleDefinition(kind="pubmed",settings={"query":"fixture"},
                          initial_mode="backfill",backfill_days=7,admission_default=AdmissionPolicy.AUTO_SAVE))
            with patch("docsrc.acquisition.pacing.sleep") as wait:
                result=pub.poll(LOCAL_OWNER,"reference-pubmed")
                self.assertIsNone(result["error_code"])
                self.assertEqual(result["backend_telemetry"][0]["rate"]["interval_seconds"],0.35)
                wait.assert_called_once()
                self.assertEqual(pub.poll(LOCAL_OWNER,"reference-pubmed")["deferred_reason"],"provider_pacing")
            row=lib.list(LOCAL_OWNER)[0]
            self.assertEqual(row["namespace"],"pubmed")
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,row["document_id"],row["version_id"],"provider_record","pubmed.xml"),XML)
            # Retraction cannot inherit an auto-save policy even from a new adapter.
            fake=FixtureAdapter(lambda c,x:PollResult((discovery(x,change="retracted",admission=AdmissionPolicy.AUTO_SAVE),),{},"provider_window"))
            core=self.scheduler(lib,fake)
            core.configure(LOCAL_OWNER,self.fixture())
            self.assertEqual(core.poll(LOCAL_OWNER,"reference-fixture")["counts"],{"replayed":0,"staged":1})
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)

    def test_preclaim_failure_backs_off_without_starving_another_connector(self):
        adapter=FixtureAdapter()
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db),adapter,get=lambda *_:FEED)
            for definition in (self.fixture(),ScheduleDefinition(kind="rss",initial_mode="available",
                    settings={"endpoint":"https://example.org/feed"})):
                item=scheduler.configure(LOCAL_OWNER,definition)
                scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            self.assertEqual(scheduler.due(limit=2),["reference-fixture","reference-rss"])
            with patch.object(adapter,"identity_scope",return_value="different"):
                failure=scheduler.run_due(LOCAL_OWNER)[0]
            self.assertEqual(failure["error_code"],"scheduler_validation")
            self.assertEqual(failure["scheduler_error"]["phase"],"preparation")
            run,=scheduler.live_polls.view("reference",scheduler._row("reference-fixture")["generation"])
            self.assertEqual((run["code"],run["due_at"]),("scheduler_validation",failure["due_at"]))
            self.assertEqual(scheduler.due(),["reference-rss"])
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db),adapter,get=lambda *_:FEED)
            first=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(first["scheduler_error"],failure["scheduler_error"])
            self.assertIsNone(first["last_attempt"])
            self.assertIsNone(first["window_begin"])
            healthy=scheduler.run_due(LOCAL_OWNER)[0]
            self.assertEqual(healthy["id"],"reference-rss")
            self.assertIsNone(healthy["error_code"])
            self.now+=timedelta(seconds=30)
            recovered=scheduler.run_due(LOCAL_OWNER)[0]
            self.assertIsNone(recovered["scheduler_error"])
            self.assertEqual(recovered["last_poll_error"]["code"],"scheduler_validation")
            self.assertEqual(len(adapter.calls),1)

    def test_selection_error_does_not_abort_scan_or_leak_details(self):
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db),FixtureAdapter())
            for definition in (self.fixture(),ScheduleDefinition(kind="rss",settings={"endpoint":"https://example.org/feed"})):
                item=scheduler.configure(LOCAL_OWNER,definition)
                scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            with patch.object(scheduler,"_watch_state",side_effect=ValueError("secret-input")):
                results=scheduler.run_due(LOCAL_OWNER)
            self.assertEqual([r["id"] for r in results],["reference-rss","reference-fixture"])
            self.assertEqual(results[0]["scheduler_error"]["phase"],"selection")
            self.assertNotIn("secret-input",scheduler._row("reference-rss")["counts"])
            self.assertEqual(scheduler.due(),[])

    def test_cli_run_once_and_service_timer_share_scheduler(self):
        # Inject a reviewed in-process fixture adapter into the static registry
        # only in this disposable test process; production has no plugin loader.
        launcher=("import sys; sys.path.insert(0,"+repr(str(Path(__file__).parent))+"); "
                  "from test_connector_scheduler import FixtureAdapter; "
                  "from docsrc.connectors.registry import CONNECTORS; CONNECTORS['fixture']=FixtureAdapter(); "
                  "from docsrc.cli import main; raise SystemExit(main(sys.argv[1:]))")
        prefix=[sys.executable,"-c",launcher,"--installation",str(self.state)]
        def cli(*args):
            result=subprocess.run([*prefix,*args],capture_output=True,timeout=20,check=False)
            self.assertEqual(result.returncode,0,result.stderr)
            return json.loads(result.stdout)
        config=self.root/"connector.json"
        config.write_text(self.fixture(admission_default=AdmissionPolicy.AUTO_SAVE).model_dump_json())
        created=cli("connectors","configure",str(config))
        self.assertFalse(created["enabled"])
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),registry={**CONNECTORS,"fixture":FixtureAdapter()})
            lease=scheduler._claim(LOCAL_OWNER,created["id"],created["revision"])
        self.assertEqual(cli("connectors","list")["items"][0]["lease_until"],lease.deadline.isoformat(timespec="microseconds"))
        self.assertEqual(cli("poll","--once","reference-fixture")["items"][0]["counts"],{"replayed":0,"saved":1})
        self.assertEqual(len(cli("library","list")),1)
        service=subprocess.Popen([*prefix,"serve","--port","0"],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            deadline=time.monotonic()+15
            while not (self.state/"service.json").is_file() and time.monotonic()<deadline:
                if service.poll() is not None:
                    self.fail("service exited before publishing its endpoint")
                time.sleep(.05)
            self.assertTrue((self.state/"service.json").is_file())
            cli("connectors","resume","reference-fixture","--revision","1")
            while time.monotonic()<deadline:
                rows=cli("connectors","list")["items"]
                if rows[0]["counts"].get("replayed")==1:
                    break
                time.sleep(.1)
            self.assertEqual(rows[0]["counts"],{"replayed":1})
            self.assertEqual(len(cli("library","list")),1)
            cli("connectors","pause","reference-fixture","--revision","2")
        finally:
            service.terminate()
            try:
                service.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                service.kill();service.communicate()


if __name__=="__main__":
    unittest.main()
