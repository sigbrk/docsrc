"""Public RSS monitoring: independent scheduling, durable identity and upgrade."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from docsrc.connectors import archive, rate_limits
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.rss import RSSSettings, RSSConnector, receipt_key
from docsrc.connectors.scheduler import Scheduler
from docsrc.core import delivery, installation, registry_migration, source_directory, transient
from docsrc.core.catalog import Catalog
from docsrc.core.commands import Conflict, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import fingerprint
from docsrc.core.staging import Staging
from test_connectors import context, FEED

A = "https://a.example.org/feed"
B = "https://b.example.org/feed"
C = "https://a.example.org/another-feed"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class RSSWatchlistTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.notes = Path(tmp.name) / "notes"
        self.now = NOW
        self.responses = {A: FEED, B: FEED, C: FEED}
        self.calls = []

    def get(self, url, size, host):
        self.calls.append(url)
        value = self.responses[url]
        if isinstance(value, Exception):
            raise value
        return value

    def scheduler(self, library):
        return Scheduler(library, clock=lambda:self.now, get=self.get)

    def definition(self, *feeds, **options):
        return ScheduleDefinition(kind="rss", settings={"feeds":list(feeds)}, **options)

    def test_dynamic_policy_is_independent_of_connector_kind(self):
        initialize(self.state,self.notes)
        plan=dict(requests_per_hour=18000,concurrency=3,endpoints={"detail":7200})
        rule=rate_limits.Policy(detect=lambda state:dict(plan),endpoint_group=lambda url:"detail")
        with open_installation(self.state) as (_,db), patch.dict(rate_limits.POLICIES,rss=rule):
            archive.live_attempt(db,"rss",self.now)
            rate=rate_limits.limits(db,"rss",self.now)
            self.assertEqual(rate["interval_seconds"],.2)
            self.assertEqual(rate["concurrency"],3)
            self.assertEqual(rate["endpoints"]["detail"],7200)
            plan.update(requests_per_hour=7200,concurrency=2)
            changed=rate_limits.limits(db,"rss",self.now)
            self.assertEqual(changed["interval_seconds"],.5)
            self.assertEqual(changed["concurrency"],2)
            self.assertEqual(changed["attempts"],1)
            self.assertEqual(rate_limits.limits(db,"reddit",self.now)["concurrency"],1)

    def test_concurrent_watch_sources_share_a_resizable_backend(self):
        from docsrc.core.io_steps import run_inline
        initialize(self.state,self.notes)
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db))
            cfg=scheduler.configure(LOCAL_OWNER,self.definition({"endpoint":A},{"endpoint":B}))
            scheduler.control(LOCAL_OWNER,cfg["id"],cfg["revision"],enabled=True)
            archive.set_quota(db,"rss",self.now,120,0,concurrency=2)
            first=scheduler.run_due_steps(LOCAL_OWNER,backend="rss")
            pending=next(first)
            self.assertEqual(scheduler.due(backend="rss"),[cfg["id"]])
            archive.set_quota(db,"rss",self.now,120,0,concurrency=1)
            self.assertEqual(scheduler.due(backend="rss"),[])
            archive.set_quota(db,"rss",self.now,120,0,concurrency=2)
            run_inline(scheduler.run_due_steps(LOCAL_OWNER,backend="rss"),provider_reads=True)
            self.assertEqual(self.calls,[B])
            # Resume the first lease after the second has fully checkpointed.
            def complete():
                value=yield pending
                try:
                    step=first.send(value)
                    while True:
                        step=first.send((yield step))
                except StopIteration:
                    return
            run_inline(complete(),provider_reads=True)
            result=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(self.calls,[B,A])
            self.assertTrue(all(a["last_success"] for a in result["authors"]))
            self.assertIsNone(result["lease_until"])
            self.assertEqual(archive.quota(db,"rss",self.now)["live_attempts"],2)

    def test_feed_titles_are_scoped_and_retained_across_empty_polls(self):
        initialize(self.state,self.notes)
        with open_installation(self.state) as (i, db):
            scheduler=self.scheduler(Library(i,db))
            for kind, endpoint in (("rss", A), ("substack", "https://fixture.substack.com/feed")):
                cfg=scheduler.configure(LOCAL_OWNER, ScheduleDefinition(
                    kind=kind, settings={"feeds":[{"endpoint":endpoint}]}))
                scheduler.control(LOCAL_OWNER,cfg["id"],cfg["revision"],enabled=True)
                for title in ("Fixture &amp; Co", ""):
                    self.responses[endpoint]=f"<rss><channel><title>{title}</title></channel></rss>".encode()
                    scheduler.poll(LOCAL_OWNER,cfg["id"])
                    self.assertEqual(db.execute("SELECT display_name FROM endpoint_profiles WHERE platform=? AND locator=?",
                                                (kind, endpoint)).fetchone()[0], "Fixture & Co")

    def test_independent_baselines_intervals_and_failures_across_restart(self):
        initialize(self.state,self.notes)
        definition=self.definition({"endpoint":A,"poll_interval_seconds":300},{"endpoint":B,"poll_interval_seconds":1800})
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db))
            cfg=scheduler.configure(LOCAL_OWNER,definition)
            scheduler.control(LOCAL_OWNER,cfg["id"],cfg["revision"],enabled=True)
            self.assertEqual(scheduler.due(),[cfg["id"]])
            first=scheduler.poll(LOCAL_OWNER,cfg["id"],manual=False)
            self.assertEqual(self.calls,[A])
            self.assertEqual(first["authors"][0]["counts"],{"replayed":0})
            self.assertIsNone(first["authors"][1]["last_success"])
            self.assertEqual(first["authors"][0]["live_status"],"current")
            self.assertEqual(first["authors"][1]["live_status"],"awaiting")
            self.assertEqual(scheduler.due(),[cfg["id"]])
            scheduler.poll(LOCAL_OWNER,cfg["id"],manual=False)
            self.assertEqual(self.calls,[A,B])
            self.assertEqual(scheduler.due(),[])
        self.now+=timedelta(minutes=5)
        self.responses[A]=FEED.replace(b"First excerpt",b"Edited old post").replace(b"<guid>2</guid>",b"<guid>3</guid>")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib)
            result=scheduler.poll(LOCAL_OWNER,cfg["id"],manual=False)
            self.assertEqual(result["counts"],{"replayed":0,"staged":1})
            self.assertEqual(result["authors"][1]["last_success"],first["authors"][0]["last_success"])
            self.now+=timedelta(minutes=25)
            self.responses[A]=HTTPError(A,503,"unavailable",None,None)
            failed=scheduler.poll(LOCAL_OWNER,cfg["id"],manual=False)
            self.assertEqual(failed["authors"][0]["error_code"],"http_503")
            self.assertEqual(failed["authors"][0]["live_checked_at"],result["authors"][0]["live_checked_at"])
            self.assertEqual([a["overdue_seconds"] for a in failed["authors"]],[1200,0])
            overview,=scheduler.overview(LOCAL_OWNER,"reference",start=None,end=int(self.now.timestamp()),step=3600)
            self.assertEqual(overview["overdue_sources"],1)
            self.assertEqual(overview["worst_overdue_seconds"],1200)
            self.assertEqual(overview["live_checked_at"],result["authors"][0]["live_checked_at"])
            self.assertIsNone(failed["authors"][1]["error_code"])
            self.responses[B]=FEED.replace(b"<guid>2</guid>",b"<guid>3</guid>")
            ok=scheduler.poll(LOCAL_OWNER,cfg["id"],manual=False)
            self.assertIsNone(ok["error_code"])
            self.assertEqual(ok["authors"][0]["failure_count"],1)
            self.assertEqual(ok["authors"][1]["counts"],{"replayed":0,"staged":1})
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),2)
            self.assertEqual(db.execute("SELECT count(DISTINCT item_key) FROM connector_items").fetchone()[0],2)

    def test_rate_limit_recovery_across_sources_and_restart(self):
        initialize(self.state,self.notes)
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db))
            item=scheduler.configure(LOCAL_OWNER,self.definition({"endpoint":A},{"endpoint":B}))
            self.responses[A]=HTTPError(A,429,"limited",{"Retry-After":"17"},None)
            failed=scheduler.poll(LOCAL_OWNER,item["id"],author_url=A)
            rate=failed["backend_telemetry"][0]["rate"]
            self.assertEqual((rate["configured_per_hour"],rate["effective_per_hour"]),(3600,0))
            self.assertEqual(rate["reason"],"cooldown")
            self.assertEqual(rate_limits.limits(db,"youtube",self.now)["effective_per_hour"],3600)
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db))
            def poll():
                return scheduler.poll(LOCAL_OWNER,item["id"],author_url=B)
            self.assertEqual(poll()["deferred_until"],archive.stamp(self.now+timedelta(seconds=17)))
            self.assertEqual(self.calls,[A])
            self.now+=timedelta(seconds=17)
            for n in range(4):
                rate=poll()["backend_telemetry"][0]["rate"]
                self.assertEqual(rate["effective_per_hour"],1800 if n<3 else 3600)
                self.now+=timedelta(seconds=2)
            self.assertEqual(self.calls,[A]+[B]*4)
            self.assertEqual(archive.quota(db,"rss",self.now)["live_attempts"],5)

    def test_hourly_limit_and_manual_poll(self):
        initialize(self.state,self.notes)
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db))
            item=scheduler.configure(LOCAL_OWNER,self.definition({"endpoint":A}))
            archive.set_quota(db,"rss",self.now,1,0)
            first=scheduler.poll(LOCAL_OWNER,item["id"])
            rate=first["backend_telemetry"][0]["rate"]
            self.assertEqual((rate["configured_per_hour"],rate["effective_per_hour"]),(1,0))
            self.assertEqual(rate["reason"],"hourly_cutoff")
            self.assertEqual(scheduler.poll(LOCAL_OWNER,item["id"])["deferred_until"],
                             archive.stamp(self.now+timedelta(hours=1)))
            self.assertEqual(self.calls,[A])
            self.now+=timedelta(hours=1)
            scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(self.calls,[A,A])

    def test_membership_and_exact_source_receipts(self):
        initialize(self.state,self.notes)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib)
            # Both feeds publish the same GUID and identical bytes. Neither may
            # suppress, conflict with or inherit admission policy from the other.
            definition=self.definition({"endpoint":A,"monitoring_reason":"Alpha"},
                {"endpoint":B,"monitoring_reason":"Beta","admission":"auto_save"},initial_mode="available")
            cfg=scheduler.configure(LOCAL_OWNER,definition)
            alpha=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertEqual(alpha["counts"],{"replayed":0,"staged":2})
            beta=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertIsNone(beta["error_code"],beta)
            self.assertEqual(beta["counts"],{"replayed":0,"saved":2})
            self.assertEqual(beta["authors"][1]["acceptance"]["accepted"],2)
            self.assertEqual(beta["authors"][0]["acceptance"]["accepted"],0)
            sources={ep["locator"]:s["id"] for s in source_directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
                     for ep in s["endpoints"]}
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,monitored_source=sources[B])["total"],2)
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,monitored_source=sources[A])["total"],0)
            staged=Staging(lib).list(LOCAL_OWNER,monitored_source=sources[A])
            self.assertEqual(staged["total"],2)
            self.assertEqual(staged["items"][0]["preference_sources"][0]["source_key"],A)
            self.assertEqual(Staging(lib).list(LOCAL_OWNER,monitored_source=sources[B])["total"],0)
            self.now+=timedelta(minutes=1)
            changed=self.definition({"endpoint":A,"enabled":False},{"endpoint":C},initial_mode="available")
            updated=scheduler.configure(LOCAL_OWNER,changed,expected_revision=cfg["revision"])
            self.assertEqual(updated["authors"][0]["last_success"],alpha["authors"][0]["last_success"])
            self.assertFalse(updated["authors"][0]["enabled"])
            self.assertIsNone(updated["authors"][1]["last_success"])
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,monitored_source=sources[B])["total"],2)
            scheduler.control(LOCAL_OWNER,cfg["id"],updated["revision"],enabled=True)
            scheduler.poll(LOCAL_OWNER,cfg["id"],manual=False)
            self.assertEqual(self.calls,[A,B,C])
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],6)

    def test_independent_pending_batches_fence_queued_edit_until_both_settle(self):
        initialize(self.state,self.notes)
        definition=self.definition({"endpoint":A},{"endpoint":B},initial_mode="available")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib)
            cfg=scheduler.configure(LOCAL_OWNER,definition)
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1024*1024,overflow="reject")
            result=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertTrue(result["pending_batch"])
            second=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertTrue(all(a["pending_batch"] for a in second["authors"]))
            self.assertEqual(second["intake_progress"]["pending"],sum(a["intake_progress"]["pending"] for a in second["authors"]))
            self.assertEqual(second["authors"][0]["batch_digest"],result["batch_digest"])
            queued=scheduler.configure(LOCAL_OWNER,self.definition({"endpoint":A},{"endpoint":B},{"endpoint":C},initial_mode="available"),
                                       expected_revision=result["revision"])
            self.assertTrue(queued["pending_configuration"])
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);scheduler=self.scheduler(lib)
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=10,max_bytes=1024*1024,overflow="reject")
            partial=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual([a["pending_batch"] for a in partial["authors"]],[True,False])
            self.assertTrue(partial["pending_configuration"])
            self.assertEqual(partial["batch_digest"],result["batch_digest"])
            settled=scheduler.poll(LOCAL_OWNER,cfg["id"])
            self.assertFalse(settled["pending_batch"])
            self.assertEqual(settled["revision"],queued["pending_configuration"]["revision"])
            self.assertEqual(self.calls,[A,B])
            self.assertEqual(len(settled["authors"]),3)
            self.assertTrue(all(a["last_success"] for a in settled["authors"][:2]))
            self.assertIsNone(settled["authors"][2]["last_success"])

    def test_discard_targets_only_the_inspected_page(self):
        initialize(self.state,self.notes)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=self.scheduler(lib)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition({"endpoint":A},{"endpoint":B},initial_mode="available"))
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1024*1024,overflow="reject")
            for url in [A,B]:
                blocked=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=url)
            first,second=blocked["authors"]
            self.assertTrue(first["batch_digest"] and second["batch_digest"])
            self.assertNotEqual(first["batch_digest"],second["batch_digest"])
            result=scheduler.discard_pending(LOCAL_OWNER,cfg["id"],blocked["revision"],first["batch_digest"])
            self.assertEqual(result["authors"][0]["error_code"],"operator_discarded_pending")
            self.assertEqual(result["authors"][1]["batch_digest"],second["batch_digest"])
            self.assertEqual(len(list(i.work.iterdir())),1)
            # Checkpoints and transfers omit connector scratch files.
            from docsrc.core.checkpoint import create
            from docsrc.core.collection_transfer import plan_transfer
            with self.assertRaisesRegex(Conflict,"unfinished connector batch"):
                create(lib)
            self.assertFalse(plan_transfer(lib,"reference")["can_export"])
            with self.assertRaises(Conflict):
                scheduler.discard_pending(LOCAL_OWNER,cfg["id"],result["revision"],first["batch_digest"])
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=10,max_bytes=1024*1024)
            resumed=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertFalse(resumed["pending_batch"])
            self.assertTrue(resumed["authors"][1]["last_completed_end"])
            self.assertEqual(self.calls,[A,B])

    def test_research_priority_is_frozen_on_new_archive_and_review_deliveries(self):
        initialize(self.state,self.notes)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=self.scheduler(lib)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition(
                {"endpoint":A,"admission":"auto_save","monitoring_reason":"Private research reason"},
                {"endpoint":B},initial_mode="available"))
            sources=source_directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
            source=next(s for s in sources if s["endpoints"][0]["locator"]==A)
            other=next(s for s in sources if s["endpoints"][0]["locator"]==B)
            self.assertEqual(source["research_priority"],"standard")
            feed=delivery.create_subscription(lib,LOCAL_OWNER,"reference","test","from_now")["id"]

            def set_priority(priority,revision):
                source_directory.edit(db,LOCAL_OWNER,"reference",source_directory.EditInput(
                    id=source["id"],revision=revision,name=source["name"],kind=source["kind"],
                    aliases=source["aliases"],categories=source["categories"],research_priority=priority))

            set_priority("high",source["revision"])
            view=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(view["authors"],cfg["authors"])
            self.assertEqual(view["research_priorities"],{A:"high",B:"standard"})
            self.assertEqual(scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)["counts"],{"saved":2,"replayed":0})
            first=delivery.pull(lib,feed)
            extension="source_profile/v1"
            self.assertEqual(first["event"]["assessment"]["extensions"][extension],
                             {"monitored_source_id":source["id"],"research_priority":"high"})
            self.assertNotIn("Private research reason",json.dumps(first))
            set_priority("experimental",source["revision"]+1)
            self.assertEqual(delivery.pull(lib,feed),first)
            snapshot=delivery.source_context(lib,feed,first)
            self.assertEqual(snapshot["monitoring_reason"],"Private research reason")
            self.assertEqual(snapshot["research_priority"],"high")
            self.assertIsNone(snapshot["polling_priority"])
            current=delivery.source_directory(lib,feed)["items"][source["id"]]
            self.assertEqual(current["research_priority"],"experimental")
            self.assertGreater(current["revision"],snapshot["revision"])
            delivery.configure_subscription(lib,LOCAL_OWNER,"reference",feed,1,filter="all_admitted",share_source_metadata=False)
            self.assertIsNone(delivery.source_context(lib,feed,first))
            self.assertEqual(delivery.pull(lib,feed),first)
            visible=Catalog(lib).search(LOCAL_OWNER,include_source_priority=True)["items"]
            self.assertEqual({row["research_priority"] for row in visible},{"experimental"})
            for _ in range(2):
                lease=delivery.pull(lib,feed)
                event=lease["event"]
                delivery.acknowledge(lib,feed,event["id"],lease["lease_id"],event["id"],
                                      event["event_digest"],event["manifest_digest"])

            self.now+=timedelta(hours=2)
            self.responses[A]=FEED.replace(b"First excerpt",b"Updated excerpt")
            scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            current=delivery.pull(lib,feed)
            event=current["event"]
            self.assertEqual(event["assessment"]["extensions"][extension],
                             {"monitored_source_id":source["id"],"research_priority":"experimental"})
            delivery.acknowledge(lib,feed,event["id"],current["lease_id"],event["id"],
                                 event["event_digest"],event["manifest_digest"])
            scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            item=Staging(lib).list(LOCAL_OWNER,monitored_source=other["id"])["items"][0]
            self.assertEqual(item["research_priority"],"standard")
            transient.review(lib,LOCAL_OWNER,"reference",item["candidate_id"],item["revision"],"forward-reviewed")
            forwarded=delivery.pull(lib,feed)
            self.assertEqual(forwarded["event"]["assessment"]["extensions"][extension],
                             {"monitored_source_id":other["id"],"research_priority":"standard"})

    def test_v26_receipt_and_cursor_upgrade(self):
        old=(Path(__file__).parent/"fixtures"/"registry_v26.sql").read_text()
        with patch.object(installation,"SCHEMA",old),patch.object(installation,"SCHEMA_VERSION",26):
            initialize(self.state,self.notes)
        initial=ScheduleDefinition(kind="rss",settings={"endpoint":A},initial_mode="available")
        items=RSSConnector().poll(RSSSettings(endpoint=A),context(lambda *_: FEED)).items
        stamp=NOW.isoformat(timespec="microseconds")
        generation="f"*32
        old_key=fingerprint([items[0].provider_item_id,items[0].revision_key])
        binding=Scheduler._binding(None,items[0])
        with sqlite3.connect(self.state/"registry.sqlite3") as db:
            db.execute("INSERT INTO connector_instances VALUES (?,?,?,?,?,1,0,?)",
                (initial.id,"reference",generation,initial.model_dump_json(),
                 fingerprint(["reference","rss",A,"available",None,1]),stamp))
            db.execute("INSERT INTO connector_runtime(instance_id,cursor,due_at,last_success,last_completed_end,last_attempt,coverage,counts) VALUES (?,?,?,?,?,?,?,?)",
                (initial.id,"null",stamp,stamp,stamp,stamp,"provider_window",json.dumps({"page":{"staged":1},"window":None})))
            db.execute("INSERT INTO connector_items VALUES (?,?,?,?,?,?,?,?)",
                (initial.id,old_key,binding,"poll-original","stage","staged",stamp,None))
            source_id="a"*32
            db.execute("INSERT INTO sources VALUES (?,?,?,?,?,?,?,?)",(source_id,"reference","Feed","publication","[]","[]","Existing reason",1))
            db.execute("INSERT INTO source_endpoints VALUES (?,?,?,?)",("reference","rss",A,source_id))
        self.assertEqual(registry_migration.migrate(self.state)["status"],"planned")
        self.assertEqual(registry_migration.migrate(self.state,apply=True)["status"],"migrated")
        with open_installation(self.state) as (i,db):
            scheduler=self.scheduler(Library(i,db))
            saved=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(saved["generation"],generation)
            self.assertEqual(saved["authors"][0]["monitoring_reason"],"Existing reason")
            self.assertEqual(saved["authors"][0]["last_success"],stamp)
            receipt=db.execute("SELECT item_key,binding,request_id,source_key FROM connector_items").fetchone()
            self.assertEqual(tuple(receipt),(receipt_key(A,old_key),binding,"poll-original",A))
            result=scheduler.poll(LOCAL_OWNER,initial.id)
            self.assertEqual(result["counts"],{"replayed":1,"staged":1})

    def test_content_encoded_and_validation(self):
        raw=b'<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item><guid>1</guid><title>Post</title><description>Preview</description><content:encoded><![CDATA[<p>Full feed text.</p>]]></content:encoded><pubDate>Thu, 01 Jan 2026 00:00:00 GMT</pubDate></item></channel></rss>'
        result=RSSConnector().poll(RSSSettings(endpoint=A),context(lambda *_:raw))
        self.assertIn(b"Full feed text",result.items[0].input.markdown)
        self.assertEqual(result.items[0].input.coverage,"feed_item_only")
        for feeds in ([{"endpoint":A},{"endpoint":A}], [{"endpoint":"https://example.org/feed?token=secret"}],
                      [{"endpoint":"https://127.0.0.1/feed"}],[]):
            with self.assertRaises(ValueError):
                RSSSettings(feeds=feeds)


if __name__=="__main__":
    unittest.main()
