"""Coverage health is independent of FxTwitter request reliability."""
from datetime import timedelta
import unittest
from urllib.error import HTTPError

from docsrc.connectors import twitter_health as health, twitter_schedule as schedule
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import open_installation
from docsrc.core.library import Library
import test_twitter_timeline as fixture

NOW=fixture.NOW


def author(interval=3600,overdue=0,**changes):
    return {"enabled":True,"pending_batch":False,"error_code":None,"last_poll_error":None,"intake_failures":0,
            "monitoring_started_at":schedule.stamp(NOW-timedelta(days=1)),
            "timeline_success":None,"interval_seconds":interval,"overdue_seconds":overdue,
            "window_end":None,"due_at":schedule.stamp(NOW),"failure_count":0,**changes}


def state(authors,**changes):
    options={"enabled":True,"scheduler_error":False,"rate_limited":False,**changes}
    return health.coverage(authors,NOW,**options)["state"]


class CoverageTest(unittest.TestCase):
    def test_mixed_intervals_quorum_and_progress(self):
        # 1/6 is below the threshold. Disabled authors do not count.
        fast=author(interval=300,overdue=600)
        others=[author() for _ in range(5)]
        self.assertEqual(state([fast,*others]),"recovering")
        self.assertTrue(fast["persistent_overdue"])
        others[-1]["enabled"]=False
        self.assertEqual(state([fast,*others]),"stalled")
        # An hourly cadence elsewhere keeps a brief quiet period normal.
        others[0]["timeline_success"]=schedule.stamp(NOW-timedelta(minutes=20))
        self.assertEqual(state([fast,*others]),"stalled")  # Historical progress only.
        others[0]["live_checked_at"]=others[0]["timeline_success"]
        self.assertEqual(state([fast,*others]),"degraded")
        self.assertEqual(state([author(10800,7200)]),"recovering")
        self.assertEqual(state([author(10800,10800)]),"degraded")
        self.assertEqual(state([author(10800,21600)]),"stalled")
        idle=author(overdue=9000,due_at=schedule.stamp(NOW+timedelta(hours=1)))
        self.assertNotEqual(state([idle]),"stalled")
        idle["window_end"]=schedule.stamp(NOW-timedelta(hours=3))
        self.assertEqual(state([idle]),"stalled")

    def test_retry_cannot_hide_a_blocker(self):
        retry=author(error_code="http_500",failure_count=30)
        self.assertEqual(state([retry]),"healthy")
        self.assertEqual(state([retry],rate_limited=True),"recovering")
        self.assertEqual(state([retry],scheduler_error=True),"blocked")
        self.assertEqual(state([retry,author(error_code="credential_required")]),"blocked")
        blocked=author(error_code="http_500",failure_count=9,intake_failures=1,pending_batch=True,
                       last_poll_error={"phase":"admission"})
        self.assertEqual(state([retry,blocked]),"recovering")
        blocked["intake_failures"]=3
        self.assertEqual(state([retry,blocked]),"blocked")
        self.assertFalse(blocked["provider_retry"])
        blocked["enabled"]=False
        self.assertEqual(state([retry,blocked]),"healthy")
        self.assertEqual(state([retry],enabled=False),"paused")

    def test_disjoint_windows_sample_floor_and_expiry(self):
        root={}
        def record(ok,failed,age):
            for code in [None]*ok+["http_500"]*failed:
                health.record_request(root,NOW-timedelta(hours=age),code)
        record(0,800,192)
        record(35,15,191)
        record(35,15,24)
        record(21,8,23)
        self.assertEqual(health.reliability(root,NOW)["trend"],"learning")
        health.record_request(root,NOW,"http_404")
        self.assertEqual(health.reliability(root,NOW),{"requests":30,"ok":21,"http_500":8,"http_404":1,
                         "other":0,"baseline_ok":70,"baseline_requests":100,"trend":"normal"})
        record(1,9,0)
        self.assertEqual(health.reliability(root,NOW)["trend"],"elevated")
        record(8,52,0)
        self.assertEqual(health.reliability(root,NOW)["trend"],"outage")
        later=NOW+timedelta(days=9)
        self.assertEqual(health.reliability(root,later)["requests"],0)
        health.record_request(root,later,"network_timeout")
        self.assertEqual(len(root["timeline_requests"]),1)
        self.assertEqual(health.reliability(root,later)["other"],1)


class SchedulerHealthTest(unittest.TestCase):
    setUp=fixture.TimelineTest.setUp

    def test_shared_backoff_requires_recent_distinct_handles(self):
        from docsrc.core.collections import create_collection,local_installation_actor
        now=NOW
        def unavailable(url,*_):
            raise HTTPError(url,503,"unavailable",None,None)
        with open_installation(self.state) as (i,db):
            create_collection(db,"finance",library=i.library)
            owner=local_installation_actor(db)
            scheduler=Scheduler(Library(i,db),get=unavailable,clock=lambda:now)
            for collection,accounts in (("reference",["First"]),("finance",["first","second"])):
                scheduler.configure(owner,ScheduleDefinition(kind="twitter",collection=collection,
                    initial_mode="backfill",backfill_days=1,settings={"accounts":[{"author_url":"https://x.com/"+x} for x in accounts]}))
            for collection,handle,minutes in (("reference","First",0),("finance","first",1),("finance","second",35)):
                now=NOW+timedelta(minutes=minutes)
                failed=scheduler.poll(owner,collection+"-twitter",author_url="https://x.com/"+handle)
                self.assertEqual(failed["error_code"],"http_503")
                self.assertIsNone(failed["provider_backoff_until"])
            now+=timedelta(minutes=1)
            failed=scheduler.poll(owner,"reference-twitter")
            self.assertEqual(failed["provider_backoff_until"],schedule.stamp(now+timedelta(seconds=30)))

    def test_hourly_failures_survive_restart_and_recover_without_resetting_history(self):
        now=NOW
        def outage(url,*_):
            raise HTTPError(url,500,"unavailable",None,None)
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=outage,clock=lambda:now)
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
                settings={"accounts":[{"author_url":"https://x.com/fixture","poll_interval_seconds":3600}]}))
            scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            for minute in (1,6,16,36):
                now=NOW+timedelta(minutes=minute)
                failed=scheduler.poll(LOCAL_OWNER,item["id"])
                self.assertEqual(failed["poll_health"]["state"],"healthy")
                self.assertEqual(failed["poll_health"]["retrying"],1)
                self.assertEqual(failed["error_code"],"http_500")
                self.assertIsNone(failed["provider_backoff_until"])
                self.assertIsNone(failed["last_completed_end"])
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=lambda *_:fixture.page(),clock=lambda:now)
            for minute,expected in ((61,"recovering"),(119,"recovering"),(120,"degraded"),(180,"stalled")):
                now=NOW+timedelta(minutes=minute)
                view,=scheduler.list(LOCAL_OWNER)
                overview,=scheduler.overview(LOCAL_OWNER,"reference",start=None,end=int(now.timestamp()),step=3600)
                self.assertEqual(view["poll_health"],overview["poll_health"])
                self.assertEqual(view["poll_health"]["state"],expected)
            first=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(first["timeline_reliability"]["http_500"],4)
            self.assertEqual(first["timeline_reliability"]["ok"],1)
            self.assertNotEqual(first["poll_health"]["state"],"stalled")
            now+=timedelta(minutes=1)
            settled=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(settled["poll_health"]["state"],"healthy")
            self.assertEqual(settled["poll_health"]["retrying"],0)
