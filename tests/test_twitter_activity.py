"""Adaptive X polling and bounded request efficiency, without live traffic."""
from datetime import timedelta,timezone
import json
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from docsrc.connectors import twitter_activity as activity, twitter_health, twitter_schedule, watch_schedule as ws
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core import admission_classifier
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import open_installation
from docsrc.core.library import Library
import test_twitter_timeline as fixture
from test_twitter_timeline import NOW,node,page,public_profile


def definition(**settings):
    return ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
        settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}],**settings})


def cadence(state,tier="standard",*,fixed=None,**options):
    model=definition(**options)
    config=ws.settings(model)
    author=config.accounts[0].model_copy(update={"poll_tier":tier,"priority":tier=="high",
                                                "poll_interval_seconds":fixed})
    return ws.interval(model,config,author,state)


class ForecastTest(unittest.TestCase):
    def test_batch_targets_and_nonadaptive_modes(self):
        self.assertEqual(cadence({}),14400)
        self.assertEqual(cadence({},"low"),43200)
        self.assertEqual(cadence({"rate_per_day":2000}),900)
        self.assertEqual(cadence({"rate_per_day":2000},"low"),3600)
        state={"rate_per_day":96}
        self.assertEqual(cadence(state),7200)
        self.assertEqual(cadence(state,"low"),12600)
        self.assertEqual(cadence(state,"high"),600)
        self.assertEqual(cadence(state,"high",fixed=1800),1800)
        self.assertEqual(cadence(state,"low",fixed=1800),1800)
        self.assertEqual(cadence(state,adaptive_polling=False),14400)
        self.assertEqual(cadence(state,"low",adaptive_polling=False),43200)
        self.assertEqual(cadence(state,max_interval_seconds=5400),5400)
        self.assertEqual(cadence(state,target_page_percent=25),4500)
        self.assertEqual(cadence(state,"low",low_target_page_percent=50),9000)
        for key in ("target_page_percent","low_target_page_percent"):
            for bad in (0,101,True):
                with self.assertRaises(ValueError):
                    ws.settings(definition(**{key:bad}))

    def test_daily_cycle_looks_ahead_across_midnight_and_bursts_decay(self):
        state={}
        midnight=NOW.replace(hour=0)
        # Activity concentrated at 01:00–09:00 UTC. Include an offset clock.
        for day in range(10):
            end=midnight+timedelta(days=day)
            activity.learn(state,{"posting_hours":{str(h):6 for h in range(1,10)}},
                           end-timedelta(days=1),end)
        def at(hour):
            return cadence({**state,"last_completed_end":(end+timedelta(hours=hour)).isoformat()})
        self.assertAlmostEqual(state["rate_per_day"],54,places=2)
        self.assertEqual(at(14),14400)
        self.assertLess(at(-1),at(14))  # tomorrow's activity falls inside the forecast
        self.assertLess(at(4),at(-1))
        start=end+timedelta(hours=4)
        local=start.astimezone(timezone(timedelta(hours=5,minutes=30)))
        self.assertEqual(cadence({**state,"last_completed_end":local.isoformat()}),at(4))
        usual=at(5)
        activity.learn(state,{"posting_hours":{"4":18},"recent_posts":18},start,start+timedelta(hours=1))
        fast=at(5)
        self.assertLess(fast,usual)
        activity.learn(state,{},start+timedelta(hours=1),start+timedelta(hours=2))
        self.assertGreater(at(6),fast)
        self.assertLess(at(6),usual)
        self.assertEqual(len(state["posting"]["posts"]),24)
        self.assertEqual(len(state["posting"]["exposure"]),24)

    def test_exposure_and_capacity_smoothing(self):
        state={}
        activity.learn(state,{"capacity_sample":12,"posting_hours":{"11":4}},NOW-timedelta(hours=1),NOW)
        self.assertEqual(state["rate_per_day"],96)
        self.assertEqual(state["page_capacity"],12)
        activity.learn(state,{"capacity_sample":20},NOW,NOW+timedelta(minutes=30))
        self.assertAlmostEqual(state["rate_per_day"],64,delta=0.1)
        self.assertEqual(state["page_capacity"],14)
        self.assertAlmostEqual(state["posting"]["exposure"][12],0.5,delta=.001)
        activity.learn(state,{},NOW+timedelta(minutes=30),NOW+timedelta(hours=1))
        self.assertEqual(state["page_capacity"],14)
        self.assertAlmostEqual(state["rate_per_day"],48,delta=0.1)


class ActivityTest(unittest.TestCase):
    setUp=fixture.TimelineTest.setUp

    def test_capacity_pressure_spares_high_and_fixed_intervals(self):
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),clock=lambda:NOW)
            item=s.configure(LOCAL_OWNER,definition(accounts=[
                {"author_url":"https://x.com/high","poll_tier":"high"},
                {"author_url":"https://x.com/fixed","poll_interval_seconds":1800}]))
            s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            rows=twitter_schedule.demand(db)
            plan=twitter_schedule.allocation(rows,1)
            self.assertEqual(sorted(plan.values()),[600,1800])
            self.assertTrue(all(a["batching"] is None for a in s.list(LOCAL_OWNER)[0]["authors"]))

    def test_page_capacity_replay_retry_and_completed_samples_survive_restart(self):
        now=NOW
        first=node(1)
        old=node(3,date=NOW-timedelta(days=2))
        pages=iter([page(first,{**first,"lang":"und"},old,node(4,author="other"),
                         {"type":"tombstone"},node(5,replying_to_status="2"),bottom="next"),
                    None,page(first,node(2)),page()])
        def get(url,*_):
            if "/statuses" not in url:
                return public_profile(url)
            data=next(pages)
            if data is None:
                raise HTTPError(url,500,"busy",None,None)
            return data
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),get=get,clock=lambda:now)
            model=definition(accounts=[{"author_url":"https://x.com/fixture","include_replies":False,"media":"none"}])
            s.configure(LOCAL_OWNER,model)
            first_page=s.poll(LOCAL_OWNER,model.id)
            self.assertIsNone(first_page["authors"][0]["rate_per_day"])
            self.assertFalse(first_page["authors"][0]["batching"]["learned"])
            now+=timedelta(minutes=1)
            failed=s.poll(LOCAL_OWNER,model.id)
            self.assertEqual(failed["error_code"],"http_500")
            self.assertIsNone(failed["authors"][0]["rate_per_day"])
            self.assertIsNone(failed["last_completed_end"])
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),get=get,clock=lambda:now)
            now+=timedelta(minutes=5)
            complete=s.poll(LOCAL_OWNER,model.id)
            author=complete["authors"][0]
            self.assertEqual(author["last_completed_end"],ws.stamp(NOW))
            self.assertEqual(author["due_at"],ws.stamp(NOW+timedelta(seconds=author["interval_seconds"])))
            self.assertEqual(author["rate_per_day"],2)
            self.assertEqual(author["batching"],{"capacity":2,"target_posts":1,"learned":True})
            self.assertEqual(author["window_summary"]["posting_hours"],{"11":2})
            now+=timedelta(hours=1)
            empty=s.poll(LOCAL_OWNER,model.id)
            self.assertEqual(empty["authors"][0]["batching"],author["batching"])
            info=empty["timeline_reliability"]["efficiency"]
            self.assertEqual(info,{"first":2,"first_failed":0,"continuation":2,"continuation_failed":1,
                                   "pages":3,"usable":4,"new_posts":2,"windows":2,"empty":1})
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],3)

    def test_blocked_admission_counts_the_page_once_and_waits_to_learn(self):
        now=NOW
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),get=lambda *_:page(node(42)),clock=lambda:now)
            model=definition()
            s.configure(LOCAL_OWNER,model)
            with patch.object(admission_classifier,"assess_steps",side_effect=ValueError("blocked")):
                failed=s.poll(LOCAL_OWNER,model.id)
            self.assertTrue(failed["pending_batch"])
            self.assertIsNone(failed["authors"][0]["rate_per_day"])
            stats=failed["timeline_reliability"]["efficiency"]
            self.assertEqual(stats["new_posts"],1)
            self.assertNotIn("windows",stats)
        now+=timedelta(minutes=2)
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),get=lambda *_:self.fail("refetched"),clock=lambda:now)
            done=s.poll(LOCAL_OWNER,model.id)
            self.assertEqual(done["authors"][0]["rate_per_day"],1)
            self.assertEqual(done["timeline_reliability"]["efficiency"],{**stats,"windows":1,"empty":0})
            self.assertFalse(done["pending_batch"])

    def test_old_settings_and_rate_without_hourly_history(self):
        model=definition(max_interval_seconds=5400,low_max_interval_seconds=10800)
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),get=lambda *_:page(),clock=lambda:NOW)
            s.configure(LOCAL_OWNER,model)
            with db:
                db.execute("""UPDATE connector_instances SET definition=json_remove(definition,
                    '$.settings.target_page_percent','$.settings.low_target_page_percent')""")
                root=json.loads(s._row(model.id)["counts"])
                next(iter(root["author_schedule"].values()))["rate_per_day"]=96
                db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
            item=s.poll(LOCAL_OWNER,model.id)
            self.assertEqual(item["authors"][0]["interval_seconds"],5400)
            self.assertAlmostEqual(item["authors"][0]["rate_per_day"],46,delta=1)
            self.assertEqual(item["authors"][0]["batching"]["target_posts"],8)
            changed=s.configure(LOCAL_OWNER,definition(max_interval_seconds=5400,low_max_interval_seconds=10800,
                target_page_percent=5),expected_revision=item["revision"])
            self.assertLess(changed["authors"][0]["interval_seconds"],5400)
            self.assertEqual(changed["authors"][0]["last_completed_end"],ws.stamp(NOW))

    def test_bounded_stats_count_retries_without_fabricating_empty_windows(self):
        root={}
        for age in reversed(range(200)):
            now=NOW-timedelta(hours=age)
            twitter_health.record_request(root,now,"http_404",continuation=False)
            twitter_health.record_request(root,now,None,continuation=False)
        self.assertEqual(len(root["timeline_efficiency"]),24)
        result=twitter_health.reliability(root,NOW)
        self.assertEqual(result["efficiency"],{"first":48,"first_failed":24})
        self.assertEqual(result["baseline_days"],7)
        self.assertEqual(result["baseline_requests"],336)
        self.assertNotIn("efficiency",twitter_health.reliability(root,NOW+timedelta(hours=24)))
