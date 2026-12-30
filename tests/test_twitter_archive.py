"""X history shares the live scheduler, but has independent durable progress."""
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from docsrc.connectors import archive, twitter_schedule as ts
from docsrc.connectors.base import PollResult, ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core import delivery
from docsrc.core.commands import Conflict, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from test_twitter_timeline import ARTICLE, ARTICLE_URL, NOW, node, page, public_profile


class TwitterHistoryTest(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/"state"
        initialize(self.root,Path(tmp.name)/"notes")
        self.now=NOW
        self.calls=[]
        self.focal=node(42,replying_to="other",replying_to_status="40")
        self.parent=node(40,author="other",date=NOW-timedelta(hours=2))
        self.old=node(39,date=NOW-timedelta(days=90))
        self.block=False
        self.enterContext(patch("docsrc.acquisition.pacing.sleep"))

    def get(self,url,size,host):
        p=urlsplit(url)
        self.assertEqual(host,p.hostname)
        self.calls.append(p.path)
        if p.path.endswith("/statuses"):
            q=parse_qs(p.query)
            self.assertEqual(q["with_replies"],["true"])
            if "cursor" in q:
                self.assertEqual(q["cursor"],["next+/="])
                return page(self.old)
            return page(self.focal,node(99,date=NOW+timedelta(seconds=1)),
                        node(80,author="stranger"),bottom="next+/=")
        if self.block:
            raise HTTPError(url,429,"rate limited",{"Retry-After":"1800"},None)
        if p.path=="/2/thread/42":
            raise HTTPError(url,404,"not available",None,None)
        if p.path=="/i/status/42":
            return json.dumps({"code":200,"tweet":self.focal}).encode()
        if p.path=="/i/status/40":
            return json.dumps({"code":200,"tweet":self.parent}).encode()
        if p.path=="/2/thread/39":
            return json.dumps({"code":200,"status":self.old,"thread":[self.old]}).encode()
        raise AssertionError(url)

    def scheduler(self,lib):
        return Scheduler(lib,clock=lambda:self.now,get=self.get)

    def configure(self,s,thread=True,**settings):
        item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",interval_seconds=86400,
            initial_mode="from_now",admission_default="auto_save",
            settings={"adaptive_polling":False,"accounts":[{"author_url":"https://x.com/Fixture",
                     "include_replies":False,"include_thread":thread,"media":"none"}],**settings}))
        # Pausing live author monitoring must not disable historical work.
        definition=ScheduleDefinition.model_validate(item["definition"])
        definition.settings["accounts"][0]["enabled"]=False
        item=s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
        return s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)

    def action(self,s,item,action):
        job=item["authors"][0].get("archive")
        return s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture",action,item["revision"],
            item["generation"],job["revision"] if job else None,job["job_id"] if job else None)

    def step(self,s,minutes=0,*,seconds=0):
        self.now+=timedelta(minutes=minutes,seconds=seconds)
        s.run_due(LOCAL_OWNER)
        return s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]

    def test_bounded_archive_extension_reuses_boundary_across_restart(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,thread=False)
            def control(action,options):
                current=s.list(LOCAL_OWNER)[0]["authors"][0]["archive"] or {}
                return s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture",action,
                    item["revision"],item["generation"],current.get("revision"),current.get("job_id"),
                    archive_options=options)["authors"][0]["archive"]
            begin=lambda days:(NOW-timedelta(days=days)).isoformat()
            job=control("archive_start",{"begin":begin(1)})
            self.step(s)
            with self.assertRaises(Conflict):
                control("archive_update",{"begin":(NOW-timedelta(minutes=30)).isoformat()})
            updated=control("archive_update",{"begin":begin(2)})
            self.assertEqual(updated["job_id"],job["job_id"])
            for _ in range(10):
                done=self.step(s,5)
                if done["status"]!="running":
                    break
            self.assertTrue(done["target_reached"],done)
            self.assertEqual(done["counts"]["saved"],1)
            self.assertEqual(done["pending"],0)
            self.assertEqual(len(self.calls),2)
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            extended=control("archive_update",{})
            self.assertEqual(extended["job_id"],job["job_id"])
            self.assertEqual(extended["pending"],1)
            self.assertEqual(extended["status"],"paused")
            self.assertEqual(self.step(s,5)["status"],"paused")
            self.assertEqual(len(self.calls),2)
            control("archive_resume",None)
            for _ in range(6):
                done=self.step(s,5)
                if done["status"]!="running":
                    break
            self.assertEqual(done["status"],"completed",done)
            self.assertEqual(done["counts"]["saved"],2)
            self.assertEqual(len(self.calls),2)

    def test_initial_archive_live_first_and_separate_normal_intake(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",admission_default="stage",
                settings={"adaptive_polling":False,"accounts":[{"author_url":"https://x.com/Fixture",
                    "media":"none","include_thread":False,"initial_archive":{"normal_processing":True,
                    "begin":(NOW-timedelta(days=30)).isoformat()}}]}))
            job=item["authors"][0]["archive"]
            self.assertTrue(job["options"]["normal_processing"])
            self.assertNotIn("initial_archive",item["definition"]["settings"]["accounts"][0])
            s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            self.now+=timedelta(minutes=1)
            s.get=lambda *_:page(node(43,date=NOW+timedelta(seconds=10)))
            s.run_due(LOCAL_OWNER)
            live=s.list(LOCAL_OWNER)[0]["authors"][0]
            self.assertTrue(live["last_completed_end"],live)
            self.assertEqual(live["archive"]["pages"],0)
            self.assertEqual(live["intake_totals"]["staged"],1)
            s.get=self.get
            for _ in range(8):
                done=self.step(s,5)
                if done["status"]!="running":
                    break
            self.assertEqual(done["counts"].get("staged"),1,done)
            self.assertTrue(done["target_reached"],done)
            self.assertEqual(s.list(LOCAL_OWNER)[0]["authors"][0]["last_completed_end"],live["last_completed_end"])

    def test_history_looks_up_quoted_status_with_threads_disabled(self):
        quote=node(41,author="writer",text=ARTICLE_URL)
        def get(url,*_):
            self.calls.append(urlsplit(url).path)
            if url.endswith("/i/status/41"):
                return json.dumps({"code":200,"tweet":{**quote,"article":ARTICLE}}).encode()
            return page(node(42,quote=quote))

        with open_installation(self.root) as (i,db):
            lib=Library(i,db)
            s=Scheduler(lib,clock=lambda:self.now,get=get)
            self.action(s,self.configure(s,thread=False),"archive_start")
            for _ in range(8):
                job=self.step(s,5)
                if job["status"]!="running":
                    break
            self.assertEqual(job["status"],"completed",job)
            self.assertEqual(self.calls,["/2/profile/Fixture/statuses","/i/status/41"])
            saved,=lib.list(LOCAL_OWNER)
            self.assertIn(b"> The article body contains details",lib.read_markdown(LOCAL_OWNER,saved["document_id"]))
            self.assertFalse(db.execute("SELECT 1 FROM stage_candidates").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM admission_decisions").fetchone())

    def test_history_replays_article_lookup_with_threads_disabled(self):
        self.focal=node(42,text=ARTICLE_URL)
        available=False

        def get(url,size,host):
            if urlsplit(url).path=="/i/status/42" and available:
                self.calls.append("/i/status/42")
                return json.dumps({"code":200,"tweet":{**self.focal,"article":ARTICLE}}).encode()
            return self.get(url,size,host)

        with open_installation(self.root) as (i,db):
            lib=Library(i,db)
            s=Scheduler(lib,clock=lambda:self.now,get=get)
            item=self.configure(s,thread=False)
            self.action(s,item,"archive_start")
            for _ in range(8):
                job=self.step(s,5)
                if job["status"]=="paused":
                    break
            self.assertEqual(job["status"],"paused",job)
            self.assertIn("X Article body unavailable",str(job["last_error"]))
            self.assertEqual(job["counts"]["saved"],0)
            available=True
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_resume")
            for _ in range(8):
                job=self.step(s,5)
                if job["status"]=="completed":
                    break
            self.assertEqual(job["status"],"completed",job)
            self.assertEqual(self.calls.count("/i/status/42"),2)
            self.assertFalse(any(path.startswith("/2/thread/") for path in self.calls))
            self.assertIn(ARTICLE["title"],[r["metadata"]["title"] for r in lib.list(LOCAL_OWNER)])

    def test_pending_live_page_only_holds_archival_for_its_own_author(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,accounts=[{"author_url":"https://x.com/"+name,"enabled":False}
                                             for name in ("Other","Fixture")])
            other,fixture=[a["author_url"] for a in item["authors"]]
            for url in (other,fixture):
                item=s.archives.control(LOCAL_OWNER,item["id"],url,"archive_start",item["revision"],
                                        item["generation"],None,None)
            lease=s._claim(LOCAL_OWNER,item["id"],item["revision"],author_key=other.lower())
            s._freeze(lease,PollResult((),{"page":"retained"},"complete_window"))
            with db:
                db.execute("UPDATE connector_runtime SET lease_until=NULL,due_at=? WHERE instance_id=?",
                           (archive.stamp(self.now+timedelta(minutes=5)),item["id"]))
            self.now+=timedelta(seconds=30)  # Let the shared provider request gap elapse.
            results=s.run_due(LOCAL_OWNER)
            self.assertEqual(len(results),1)
            result=results[0]
            jobs={a["author_url"]:a["archive"] for a in result["authors"]}
            self.assertEqual(jobs[other]["wait"]["reason"],"live_batch")
            self.assertEqual(jobs[other]["pages"],0)
            self.assertEqual(jobs[fixture]["pages"],1)
            self.assertTrue(result["pending_batch"])

    def test_crash_with_pending_lookup_keeps_cursor_and_completed_sibling(self):
        import os
        import subprocess
        import sys
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            self.action(s,self.configure(s),"archive_start")
            s.get=lambda *_:page(node(42),node(41),bottom="next+/=")
            self.step(s)
            self.step(s)
        # Suspend the first lookup, durably complete its sibling and lose
        # the process with no generator cleanup or graceful shutdown.
        child="""
import os,sys
from pathlib import Path
from datetime import timedelta
import json
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import open_installation
from docsrc.core.io_steps import run_inline
from docsrc.core.library import Library
from test_twitter_timeline import NOW,node
def thread(url,*args):
    assert url.endswith('/2/thread/41'),url
    return json.dumps({'code':200,'status':node(41),'thread':[node(41)]}).encode()
with open_installation(Path(sys.argv[1])) as (install,db):
    now=NOW+timedelta(seconds=1)
    scheduler=Scheduler(Library(install,db),clock=lambda:now,get=thread)
    def step():
        return scheduler.archives.run_step(LOCAL_OWNER,backend='twitter')
    interrupted=step()
    next(interrupted)
    for _ in range(2):
        now+=timedelta(seconds=1)
        run_inline(step())
    os._exit(0)
"""
        base=Path(__file__).resolve().parent
        subprocess.run([sys.executable,"-c",child,str(self.root)],check=True,timeout=15,cwd=self.root.parent,
                       env={**os.environ,"PYTHONPATH":os.pathsep.join(map(str,[base,base.parent/"src"]))})
        with open_installation(self.root) as (i,db):
            state=json.loads(db.execute("SELECT state FROM connector_archives").fetchone()[0])
            self.assertEqual(state["cursor"],"next+/=")
            self.assertTrue(state["pending"][1]["responses"])
            self.assertIn("next_request",state["pending"][0])
            s=self.scheduler(Library(i,db))
            for _ in range(18):
                job=self.step(s,minutes=1)
                if job["status"]=="completed":
                    break
            self.assertEqual(job["counts"]["saved"],3,job)
            self.assertNotIn("/2/thread/41",self.calls)
            self.assertEqual(self.calls.count("/2/thread/42"),1)
            self.assertEqual(self.calls.count("/2/profile/Fixture/statuses"),1)

    def test_archive_long_ancestry_across_restart(self):
        ids=[]
        def get(url,*_):
            path=urlsplit(url).path
            if path.endswith("/statuses"):
                return page(self.focal)
            if "/thread/" in path:
                raise HTTPError(url,404,"missing",None,None)
            sid=int(path.split("/")[-1])
            ids.append(sid)
            post=self.focal if sid==42 else node(sid,author="other",**(
                dict(replying_to="other",replying_to_status=str(sid-1)) if sid>9 else {}))
            return json.dumps({"code":200,"tweet":post}).encode()
        for restart in (False,True):
            with open_installation(self.root) as (i,db):
                s=self.scheduler(Library(i,db))
                s.get=get
                if not restart:
                    self.action(s,self.configure(s),"archive_start")
                for _ in range(90):
                    job=self.step(s,seconds=2)
                    if job["status"]!="running" or not restart and len(ids)==24:
                        break
                if not restart:
                    self.assertEqual(len(ids),24)
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["counts"]["saved"],1)
        self.assertEqual(ids,[42,*range(40,8,-1)])

    def test_resumable_thread_budget_and_independent_cursor(self):
        with open_installation(self.root) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s)
            baseline=db.execute("SELECT cursor FROM connector_runtime").fetchone()[0]
            subscription=delivery.create_subscription(lib,LOCAL_OWNER,"reference","reader","from_now")
            self.action(s,item,"archive_start")
            self.assertEqual(self.step(s)["pending"],1)
            self.assertEqual(len(self.calls),1)
            self.assertGreater(ts.provider_gate(db,self.now),archive.stamp(self.now))
            self.step(s)  # local render requests thread
            job=self.step(s)  # quota denies immediate thread query
            self.assertTrue(job["waiting_for_quota"])
            self.assertEqual(job["due_at"],archive.stamp(self.now+timedelta(seconds=.5)))
            self.step(s,seconds=.49)
            self.assertEqual(len(self.calls),1)
            self.step(s,seconds=.01) # thread 404
            self.assertEqual(self.calls[-1],"/2/thread/42")
            self.step(s)  # fallback status requested
            self.assertTrue(self.step(s)["waiting_for_quota"])
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_attempts"],2)
            # A job saved by the previous policy may still have a longer
            # scheduled wait. Its charged attempts and checkpoint carry over.
            with db:
                db.execute("UPDATE connector_archives SET due_at=?",(archive.stamp(self.now+timedelta(minutes=5)),))
        # Restart before fallback. Neither listing nor the failed thread call repeats.
        with open_installation(self.root) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            self.step(s,seconds=30)
            self.assertEqual(self.calls[-1],"/i/status/42")
            self.step(s)
            self.step(s,5)
            self.assertEqual(self.calls[-1],"/i/status/40")
            job=self.step(s)
            self.assertEqual(job["counts"]["saved"],1,job)
            self.step(s,5)  # second page
            self.step(s)
            self.step(s,5)  # thread
            self.step(s)
            job=self.step(s)
            self.assertEqual(job["status"],"completed",job)
            self.assertEqual(job["counts"],{"saved":2,"existing":0,"skipped":0})
            self.assertEqual(self.calls,["/2/profile/Fixture/statuses","/2/thread/42","/i/status/42",
                        "/i/status/40","/2/profile/Fixture/statuses","/2/thread/39"])
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_attempts"],6)
            self.assertEqual(baseline,db.execute("SELECT cursor FROM connector_runtime").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_delivery_blocks").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries WHERE subscription_id=?",
                                        (subscription["id"],)).fetchone()[0],0)
            self.assertNotIn("Synthetic post",db.execute("SELECT state FROM connector_archives").fetchone()[0])

    def test_legacy_fx_default_preserves_attempts_and_manual_override(self):
        with open_installation(self.root) as (_,db):
            data=archive.quota(db,"twitter",NOW)
            data.update(requests_per_hour=120,share_percent=10,archive_attempts=1,
                        next_archive_at=archive.stamp(NOW+timedelta(seconds=300)))
            archive.store_quota(db,data)
            upgraded=archive.quota_view(db,"twitter",NOW,endpoint="lookup")
            self.assertEqual(upgraded["requests_per_hour"],7200)
            self.assertEqual(upgraded["share_percent"],50)
            self.assertEqual(upgraded["archive_attempts"],1)
            self.assertEqual(upgraded["available_at"],archive.stamp(NOW+timedelta(seconds=.5)))
            archive.set_quota(db,"twitter",NOW,120,10,concurrency=1)
        with open_installation(self.root) as (_,db):
            manual=archive.quota_view(db,"twitter",NOW,endpoint="lookup")
            self.assertEqual(manual["requests_per_hour"],120)
            self.assertEqual(manual["share_percent"],10)
            self.assertEqual(manual["rate"]["concurrency"],1)
            self.assertEqual(manual["available_at"],archive.stamp(NOW+timedelta(seconds=30)))

    def test_fx_manual_workers_and_ten_pages_are_opt_in(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,archive_buffer_pages=10)
            self.assertEqual(item["definition"]["settings"]["archive_buffer_pages"],10)
            archive.set_quota(db,"twitter",NOW,None,50,concurrency=8)
            self.assertEqual(archive.quota_view(db,"twitter",NOW)["rate"]["concurrency"],8)
            with self.assertRaises(ValueError):
                archive.set_quota(db,"twitter",NOW,None,50,concurrency=65)

    def test_archive_borrows_only_elapsed_unused_live_slots(self):
        with open_installation(self.root) as (i,db):
            archive.set_quota(db,"twitter",NOW,12,25)  # Three base slots, nine live slots.
            for minutes in (0,5,10):
                self.assertTrue(archive.reserve(db,"twitter",NOW+timedelta(minutes=minutes)))
            for minutes in (12,14):
                archive.live_attempt(db,"twitter",NOW+timedelta(minutes=minutes))
            at=NOW+timedelta(minutes=15)
            self.assertFalse(archive.reserve(db,"twitter",at))
            eligible=NOW+timedelta(minutes=20)
            wait=archive.quota_view(db,"twitter",at)
            self.assertEqual(wait["available_at"],archive.stamp(eligible))
            self.assertEqual(wait["wait_reason"],"live_slots_reserved")
            self.assertTrue(archive.reserve(db,"twitter",eligible))
            for _ in range(6):
                archive.live_attempt(db,"twitter",eligible)
            self.assertFalse(archive.reserve(db,"twitter",NOW+timedelta(minutes=59)))
            self.assertEqual(archive.quota_view(db,"twitter",eligible)["wait_reason"],"hourly_cutoff")
            self.assertTrue(archive.reserve(db,"twitter",NOW+timedelta(hours=1)))
            archive.set_quota(db,"twitter",NOW+timedelta(hours=1),12,0)
            disabled=NOW+timedelta(hours=2)
            self.assertFalse(archive.reserve(db,"twitter",disabled))
            self.assertEqual(archive.quota_view(db,"twitter",disabled)["wait_reason"],"allocation_disabled")

    def test_archive_leaves_gap_for_next_scheduled_live_poll(self):
        with open_installation(self.root) as (i,db):
            lib=Library(i,db)
            def get(url,*args):
                self.calls.append("archive" if "with_replies" in parse_qs(urlsplit(url).query) else "live")
                return page(self.focal)
            s=Scheduler(lib,clock=lambda:self.now,get=get)
            item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",interval_seconds=900,
                initial_mode="backfill",backfill_days=1,
                settings={"adaptive_polling":False,"accounts":[{"author_url":"https://x.com/fixture",
                          "include_replies":False,"include_thread":False,"media":"none"}]}))
            s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            s.run_due(LOCAL_OWNER)
            item=s.list(LOCAL_OWNER)[0]
            deadline=datetime.fromisoformat(item["due_at"])
            self.assertGreater(deadline,self.now+timedelta(seconds=15))
            self.now=deadline-timedelta(seconds=1)
            self.action(s,item,"archive_start")
            waiting=self.step(s)
            self.assertTrue(waiting["waiting_for_quota"])
            self.assertEqual(waiting["wait"]["reason"],"live_poll")
            self.assertEqual(self.calls,["live"])
            self.step(s,seconds=1)
            self.assertEqual(self.calls,["live","live"])
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_attempts"],0)
            self.step(s,seconds=15)
            self.assertEqual(self.calls,["live","live","archive"])

    def test_hung_archive_read_retries_the_same_x_page(self):
        from docsrc.acquisition.network import fetch
        from test_provider_reads import transport
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s)
            self.action(s,item,"archive_start")
            s.get=lambda url,size,host:fetch(url,size,host,timeout=.25,read_seconds=.25)
            with transport(), patch("socket.getaddrinfo",side_effect=AssertionError("unisolated read")):
                job=self.step(s)
            self.assertEqual((job["status"],job["pages"]),("running",0))
            self.assertEqual(job["last_error"]["code"],"network_timeout")
            failed,=s.live_polls.view("reference",item["generation"])
            self.assertEqual((failed["origin"],failed["code"],failed["due_at"]),("archive","network_timeout",job["due_at"]))
            self.assertEqual(job["wait"]["reason"],"archive_retry")
            s.get=self.get
            self.assertEqual(self.step(s,seconds=29)["pages"],0)
            job=self.step(s,seconds=1)
            self.assertEqual((job["pages"],job["pending"]),(1,1))
            latest,prior=s.live_polls.view("reference",item["generation"])
            self.assertEqual(prior,failed)
            self.assertEqual((latest["outcome"],latest["pages"],latest["pending"]),("complete",1,1))
            self.assertIsNone(job["last_error"])

    def test_archive_honors_service_unavailable_retry_date(self):
        from email.utils import format_datetime
        retry=self.now+timedelta(minutes=12)
        def offline(url,*_):
            raise HTTPError(url,503,"unavailable",{"Retry-After":format_datetime(retry,usegmt=True)},None)
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            self.action(s,self.configure(s),"archive_start")
            s.get=offline
            job=self.step(s)
            self.assertEqual(job["last_error"]["code"],"http_503")
            self.assertEqual(job["due_at"],archive.stamp(retry))
            item=s.list(LOCAL_OWNER)[0]
            edited=s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_update",
                item["revision"],item["generation"],job["revision"],job["job_id"],
                archive_options={"hybrid_threads":True})["authors"][0]["archive"]
            self.assertEqual(edited["status"],"running")
            self.assertEqual(edited["due_at"],archive.stamp(retry))

    def test_wait_status_preserves_a_delayed_retry_during_live_work(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s)
            self.action(s,item,"archive_start")

            def offline(url,*_):
                raise HTTPError(url,503,"unavailable",None,None)

            s.get=offline
            job=self.step(s)
            retry=archive.stamp(self.now+timedelta(seconds=30))
            self.assertEqual(job["last_error"]["code"],"http_503")
            self.assertEqual(job["due_at"],retry)
            with db:
                db.execute("UPDATE connector_runtime SET lease_until=? WHERE instance_id=?",
                           (archive.stamp(self.now+timedelta(seconds=60)),item["id"]))
            job=s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual(job["wait"],{"reason":"archive_retry","until":retry})
            with db:
                db.execute("UPDATE connector_runtime SET lease_until=NULL WHERE instance_id=?",(item["id"],))
            archive.cooldown(db,"twitter",self.now,HTTPError("https://api.fxtwitter.com",429,"rate limited",{"Retry-After":"90"},None))
            job=s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual(job["wait"],{"reason":"archive_retry","until":retry})
            self.assertEqual(self.step(s,seconds=30)["wait"]["reason"],"provider_cooldown")

    def test_low_tier_and_archive_both_progress_on_a_busy_watch_list(self):
        # Start with a backlog of due live work, then continue through several
        # ordinary poll intervals on the same paced provider.
        with open_installation(self.root) as (i,db):
            calls=[]
            def get(url,*_):
                if "/statuses" not in url:
                    return public_profile(url)
                target=urlsplit(url)
                author=target.path.split("/")[-2].lower()
                history=parse_qs(target.query).get("with_replies")==["true"]
                calls.append((self.now,author,history))
                return page(node(42,date=NOW-timedelta(days=2))) if history else page()

            authors=[("fixture","low"),*((f"high{n}","high") for n in range(4)),
                     *((f"standard{n}","standard") for n in range(19)),*((f"low{n}","low") for n in range(4))]
            s=Scheduler(Library(i,db),clock=lambda:self.now,get=get)
            configured=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"adaptive_polling":False,"min_interval_seconds":300,"max_interval_seconds":900,
                    "accounts":[{"author_url":"https://x.com/"+author,"poll_tier":tier,"media":"none",
                                 "include_thread":False,"include_replies":False} for author,tier in authors]}))
            item=s.control(LOCAL_OWNER,configured["id"],configured["revision"],enabled=True)
            item=self.action(s,item,"archive_start")
            self.assertEqual(item["authors"][0]["archive"]["wait"]["reason"],"live_poll_due")
            self.assertIsNone(item["authors"][0]["archive"]["wait"]["until"])
            self.assertEqual(item["provider_schedule"]["regular_budget_per_hour"],192)
            s.run_due(LOCAL_OWNER)
            self.assertEqual(calls[0],(NOW,"high0",False))
            # An already overdue Low author gets the next live slot despite
            # the other High authors still waiting for their first poll.
            with db:
                overdue=archive.stamp(NOW-timedelta(minutes=6))
                db.execute("""UPDATE connector_runtime SET due_at=?,
                    counts=json_set(counts,'$.author_schedule."https://x.com/fixture".due_at',?) WHERE instance_id=?""",
                    (overdue,overdue,item["id"]))
            self.now+=timedelta(seconds=15)
            s.run_due(LOCAL_OWNER)
            self.assertEqual(calls[1],(self.now,"fixture",False))
            for _ in range(148):
                self.now+=timedelta(seconds=15)
                s.run_due(LOCAL_OWNER)
            item=s.list(LOCAL_OWNER)[0]
            self.assertTrue(all(a["last_completed_end"] for a in item["authors"]))
            # Each empty timeline also triggers a profile check. The ninth
            # request earns a history turn after the fifth poll finishes.
            self.assertEqual(next(i for i,(_,_,history) in enumerate(calls) if history),5)
            self.assertEqual(item["authors"][0]["archive"]["counts"]["saved"],1)
            self.assertEqual(item["authors"][0]["archive"]["status"],"completed")
            quota=archive.quota_view(db,"twitter",self.now)
            self.assertGreater(quota["live_attempts"],50)
            self.assertGreater(quota["archive_attempts"],0)
            self.assertTrue(all(later[0]-earlier[0]>=timedelta(seconds=15) for earlier,later in zip(calls,calls[1:])))

    def test_focal_only_no_extra_requests_and_rescan(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            self.action(s,self.configure(s,thread=False),"archive_start")
            self.step(s)
            self.assertEqual(self.step(s)["counts"]["saved"],1)
            self.step(s,5)
            self.step(s)
            job=self.step(s)
            self.assertEqual(job["status"],"completed",job)
            self.assertEqual(len(self.calls),2)
            item=s.list(LOCAL_OWNER)[0]
            for status in (item,item["authors"][0]):
                self.assertEqual(status["intake_totals"],{"saved":2})
                self.assertEqual(status["intake_progress"]["discovered"],2)
                self.assertEqual(status["acceptance"]["saved_only"],2)
                self.assertEqual(status["acceptance"]["by_post_type"],{
                    "post":{"discovered":1,"accepted":1},"reply":{"discovered":1,"accepted":1},
                    "unknown":{"discovered":0,"accepted":0}})
            self.assertEqual(item["authors"][0]["historical_saved"],2)
            self.assertIsNone(item["authors"][0]["window_summary"])
            # Older archive receipts predate recording the verified focal type.
            with db:
                db.execute("UPDATE observations SET detail='fxtwitter-timeline' WHERE observed_external_id='42'")
            lifetime=s.overview(LOCAL_OWNER,"reference",start=None,end=0,step=1)[0]["lifetime"]
            self.assertEqual(lifetime["acceptance"]["by_post_type"]["unknown"],{"discovered":1,"accepted":1})
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,5)
            self.assertEqual(self.step(s)["counts"]["existing"],1)
            self.step(s,5)
            self.step(s)
            self.assertEqual(self.step(s)["counts"]["existing"],2)
            self.assertEqual(len(self.calls),4)
            after=s.list(LOCAL_OWNER)[0]
            # The second scan can now capture the one post past the original anchor.
            self.assertEqual(after["authors"][0]["archive"]["counts"]["saved"],1)
            self.assertEqual(after["acceptance"]["accepted"],3)
            self.assertEqual(after["authors"][0]["acceptance"]["accepted"],3)

    def test_repeated_status_on_later_page_is_existing_not_a_second_save(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            def repeated(url,*_):
                return page(self.focal) if "cursor=" in url else page(self.focal,bottom="next")
            s.get=repeated
            self.action(s,self.configure(s,thread=False),"archive_start")
            self.step(s)
            self.assertEqual(self.step(s)["counts"]["saved"],1)
            self.step(s,5)
            job=self.step(s)
            self.assertEqual(job["counts"],{"saved":1,"existing":1,"skipped":0})
            self.assertEqual(self.step(s)["status"],"completed")
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],1)

    def test_rate_limit_pauses_both_lanes_and_preserves_request(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.action(s,self.configure(s,page_gap_seconds=300),"archive_start")
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_limit"],3600)
            archive.set_quota(db,"twitter",self.now,120,50)
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_limit"],60)
            self.step(s);self.step(s)
            self.block=True
            job=self.step(s,10)
            self.assertEqual(job["status"],"running",job)
            self.assertEqual(job["pending"],1)
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_attempts"],2)
            gate=ts.provider_gate(db,self.now)
            self.assertEqual(gate,archive.stamp(self.now+timedelta(minutes=30)))
            result=s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/fixture")
            self.assertEqual(result["deferred_until"],gate)
            self.assertTrue(self.step(s,29)["waiting_for_quota"])
            self.assertEqual(len(self.calls),2)

    def test_provider_pacing_edit_repaces_and_wakes_archive_waiter(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            self.action(s,self.configure(s,thread=False,page_gap_seconds=300),"archive_start")
            self.step(s)
            self.step(s)
            job=self.step(s)
            self.assertTrue(job["waiting_for_quota"],job)
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_limit"],3600)
            item=s.list(LOCAL_OWNER)[0]
            definition=ScheduleDefinition.model_validate(item["definition"])
            definition.settings["page_gap_seconds"]=30
            item=s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            job=item["authors"][0]["archive"]
            self.assertEqual(job["due_at"],archive.stamp(self.now))
            # The prior page retained its reservation. The aggregate lookup
            # budget is unaffected by changes to the discovery gap.
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["available_at"],
                             archive.stamp(self.now+timedelta(minutes=5)))
            job=self.step(s,5)
            self.assertEqual(job["pending"],1)
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_attempts"],2)
            # Tightening the pacing after the next reservation must extend its spacing.
            item=s.list(LOCAL_OWNER)[0]
            definition=ScheduleDefinition.model_validate(item["definition"])
            definition.settings["page_gap_seconds"]=180
            s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["available_at"],
                             archive.stamp(self.now+timedelta(minutes=3)))

    def test_embedded_temporary_api_status_retries_without_focal_fallback(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            self.action(s,self.configure(s),"archive_start")
            self.step(s)
            self.step(s)
            s.get=lambda *_:b'{"code":503}'
            job=self.step(s,5)
            self.assertEqual(job["status"],"running",job)
            self.assertEqual(job["last_error"]["code"],"http_503")
            self.assertEqual(job["pending"],1)
            self.assertEqual(job["focal_only"],0)
            s.get=self.get
            self.step(s,5)
            self.step(s)
            self.assertEqual(self.calls[-1],"/2/thread/42")
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_attempts"],3)

    def test_legacy_page_ceiling_resumes_without_changing_settings(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            self.action(s,self.configure(s,thread=False,archive_max_pages=1),"archive_start")
            self.step(s);self.step(s)
            error={"code":"budget_exceeded","phase":"request","at":archive.stamp(self.now),
                   "detail":"Archive page limit reached (1). Increase the maximum archive pages in Connector settings and resume."}
            with db:
                db.execute("UPDATE connector_archives SET status='paused',state=json_set(state,'$.last_error',json(?))",
                           (json.dumps(error),))
            item=s.list(LOCAL_OWNER)[0]
            self.assertEqual(item["authors"][0]["archive"]["last_error"]["code"],"legacy_archive_limit")
            self.action(s,item,"archive_resume")
            job=self.step(s,5)
            self.assertEqual(job["pages"],2,job)
            self.assertEqual(len(self.calls),2)

    def test_live_priority_and_thread_attempts(self):
        with open_installation(self.root) as (i,db):
            lib=Library(i,db)
            timeline=page(node(123,date=NOW-timedelta(minutes=1)))
            calls=[]
            def discover(url,size,host):
                calls.append("live timeline")
                return timeline
            s=Scheduler(lib,clock=lambda:self.now,get=discover)
            # Use a live window to check that thread attempts count toward recurring demand.
            self.now=NOW-timedelta(minutes=2)
            item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",
                admission_default="auto_save",settings={"accounts":[{"author_url":"https://x.com/fixture",
                "include_replies":False,"media":"none"}]}))
            self.now=NOW
            item=s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            self.action(s,item,"archive_start")
            def get(url,*args,**kwargs):
                calls.append("live thread")
                return json.dumps({"code":200,"status":node(123,date=NOW-timedelta(minutes=1)),
                                   "thread":[node(123,date=NOW-timedelta(minutes=1))]}).encode()
            with patch("docsrc.acquisition.tweet_fetch.fetch",side_effect=get):
                s.run_due(LOCAL_OWNER)
            self.assertEqual(calls,["live timeline","live thread"])
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["live_attempts"],2)
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_attempts"],0)
            polled=s.list(LOCAL_OWNER)[0]
            self.assertEqual(polled["authors"][0]["archive"]["pending"],0)
            self.assertEqual(polled["provider_schedule"]["target_pages_per_hour"],
                             polled["provider_schedule"]["target_polls_per_hour"])
            self.assertEqual(polled["provider_schedule"]["target_requests_per_hour"],
                             2*polled["provider_schedule"]["target_polls_per_hour"])
            s.run_due(LOCAL_OWNER)
            self.assertEqual(len(calls),2)
            self.now+=timedelta(seconds=15)
            s.run_due(LOCAL_OWNER)
            self.assertEqual(len(calls),3)
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["archive_attempts"],1)

    def test_delete_pending_focal_evidence_and_fence(self):
        from docsrc.acquisition.dispatch import produce
        from docsrc.acquisition.tweet_timeline import fetch_page
        from docsrc.core import deletion
        from docsrc.core.commands import IntakeRequest
        from docsrc.core.models import AdmissionPolicy
        with open_installation(self.root) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            self.action(s,self.configure(s,thread=False),"archive_start")
            self.step(s)
            item=self.action(s,s.list(LOCAL_OWNER)[0],"archive_pause")
            request=fetch_page("https://x.com/fixture",begin=NOW-timedelta(days=1),end=NOW,
                               include_thread=False,include_replies=True,media="none",
                               get=lambda *_:page(self.focal)).items[0].request
            receipt=lib.save(LOCAL_OWNER,IntakeRequest("manual","reference",AdmissionPolicy.AUTO_SAVE,produce(request)))
            plan=deletion.plan_delete(lib,LOCAL_OWNER,receipt.document_id)
            self.assertTrue(plan["can_delete"],plan.get("blockers"))
            deletion.delete(lib,LOCAL_OWNER,receipt.document_id,plan["digest"])
            job=s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual(job["pending"],0)
            self.assertEqual(job["counts"]["skipped"],1)
            self.assertGreater(job["revision"],item["authors"][0]["archive"]["revision"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_resume")
            self.step(s,5)
            self.step(s)
            self.assertEqual(self.step(s)["status"],"completed")
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],1)

    def test_live_json_rate_limit_records_installation_cooldown(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,thread=False)
            definition=ScheduleDefinition.model_validate(item["definition"])
            definition.settings["accounts"][0]["enabled"]=True
            item=s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            self.action(s,item,"archive_start")
            s.get=lambda *_:b'{"code":429}'
            self.now+=timedelta(minutes=1)
            result=s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture")
            self.assertEqual(result["error_code"],"rate_limited",result)
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["pause_until"],
                             archive.stamp(self.now+timedelta(seconds=1)))
            self.assertEqual(archive.quota_view(db,"twitter",self.now)["live_attempts"],1)
            self.assertFalse(archive.reserve(db,"twitter",self.now))

    def test_unavailable_thread_preserves_verified_focal_and_continues(self):
        def terminal(url,size,host):
            if "/statuses?" in url:
                return self.get(url,size,host)
            self.calls.append(urlsplit(url).path)
            raise HTTPError(url,404,"missing",None,None)
        with open_installation(self.root) as (i,db):
            s=Scheduler(Library(i,db),clock=lambda:self.now,get=terminal)
            self.action(s,self.configure(s),"archive_start")
            self.step(s);self.step(s)
            self.step(s,5);self.step(s)
            self.step(s,5)
            job=self.step(s)
            self.assertEqual(job["counts"]["saved"],1,job)
            self.assertEqual(job["focal_only"],1)
            self.assertEqual(self.calls,["/2/profile/Fixture/statuses","/2/thread/42","/i/status/42"])
            self.assertEqual(db.execute("SELECT count(*) FROM admission_delivery_blocks").fetchone()[0],1)

    def test_configured_thread_setting_updates_retained_item(self):
        with open_installation(self.root) as (i,db):
            s=self.scheduler(Library(i,db))
            self.action(s,self.configure(s),"archive_start")
            self.step(s);self.step(s)
            item=self.action(s,s.list(LOCAL_OWNER)[0],"archive_pause")
            definition=ScheduleDefinition.model_validate(item["definition"])
            definition.settings["accounts"][0]["include_thread"]=False
            item=s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            self.action(s,item,"archive_resume")
            job=self.step(s)
            self.assertEqual(job["counts"]["saved"],1,job)
            self.assertEqual(job["focal_only"],0)
            self.assertEqual(len(self.calls),1)
