"""Synthetic TwexAPI reads through the production scheduler and history lane."""
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from docsrc.acquisition import twex, pacing
from docsrc.acquisition.network import fetch as network_fetch
from docsrc.connectors import archive, rate_limits, twitter_coverage, twitter_freshness, twitter_schedule
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler, recover_interrupted_polls
from docsrc.connectors.twitter_debug import author_debug
from docsrc.connectors.twitter_timeline import _segments, author_timeline
from docsrc.core.commands import Actor, CoreError, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from test_twitter_timeline import NOW, node, page


def tweet(sid="42"):
    value = node(sid)
    return {"tweet_id": sid, "user": value["author"], "full_text": value["text"],
            "created_at": value["created_at"], "lang": "en"}


class KeyTest(unittest.TestCase):
    def test_qps_spacing_counts_response_time(self):
        state=Path("synthetic-pacing")
        with patch.dict(pacing._slots,{},clear=True), patch.object(pacing.time,"monotonic",side_effect=[10,10,12,15,20,20]), \
                patch.object(pacing,"sleep") as wait:
            for _ in range(3):
                with pacing.request(state,"twexapi",lambda:twex._rates(state)):
                    pass
            wait.assert_called_once_with(3)

    def test_response_spacing_without_qps_policy(self):
        state=Path("synthetic-pacing")
        with patch.dict(pacing._slots,{},clear=True), patch.object(pacing.time,"monotonic",side_effect=[10,10,15,16,20,22]), \
                patch.object(pacing,"sleep") as wait:
            with pacing.request(state,"twexapi",5):
                pass  # Five seconds spent waiting for the first response.
            with pacing.request(state,"twexapi",5):
                pass
            wait.assert_called_once_with(4)

    def test_key_is_private_and_never_follows_symlinks(self):
        from docsrc.acquisition.cookies import CookieAccessError
        with TemporaryDirectory() as tmp, patch.dict("os.environ",DOCSRC_TWEXAPI_KEY_FILE=""):
            state=Path(tmp)
            directory=state/"api-keys"
            directory.mkdir(mode=0o700)
            path=directory/"twexapi.key"
            path.write_text("synthetic\n")
            path.chmod(0o600)
            self.assertEqual(twex.key(state),"synthetic")
            path.chmod(0o644)
            with self.assertRaises(CookieAccessError):
                twex.key(state)
            target=path.rename(directory/"other")
            target.chmod(0o600)
            path.symlink_to(target)
            with self.assertRaises(CookieAccessError):
                twex.key(state)


class TwexTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)/"state"
        initialize(self.state, Path(tmp.name)/"notes")
        install, self.db = self.enterContext(open_installation(self.state))
        self.now = NOW
        self.enterContext(patch.object(twex.usage,"now",side_effect=lambda:self.now))
        self.calls = []
        self.balance = 500
        self.deny = None
        self.enterContext(patch.object(pacing, "sleep"))
        self.enterContext(patch.object(twex, "key", return_value="synthetic"))
        self.enterContext(patch.object(twex.network, "fetch", self.read))
        self.s = Scheduler(Library(install,self.db), get=self.fx, clock=lambda:self.now)

    def fx(self,url,size,host):
        self.assertEqual(host,twex.FX)
        self.calls.append(url)
        return page(node(42))

    def read(self,url,size,host,**options):
        self.assertEqual(host,twex.HOST)
        self.assertEqual(options["bearer"],"synthetic")
        self.calls.append(url)
        if url==twex.BALANCE:
            return json.dumps({"code":200,"data":{"credits":self.balance}}).encode()
        if self.deny:
            raise self.deny
        if url==twex.PAGE:
            self.assertEqual(options["json_body"],{"screen_name":"Fixture"})
            return json.dumps({"code":200,"data":[tweet()],"has_next_page":False}).encode()
        self.assertEqual(url,twex.THREAD)
        self.assertEqual(options["json_body"],{"tweet_id":"42"})
        return json.dumps({"code":200,"data":[tweet(),tweet("43")]}).encode()

    def configure(self,backend="twexapi",override=None,enabled=True):
        return self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="auto_save",settings={"backend":backend,
            "accounts":[{"author_url":"https://x.com/Fixture","enabled":enabled,
                         "backend":override,"media":"none","include_thread":True}]}))

    def poll(self):
        self.now+=timedelta(minutes=30)
        item=self.s.poll(LOCAL_OWNER,"reference-twitter")
        self.assertIsNone(item["error_code"],item.get("last_poll_error"))
        return item

    def test_protected_empty_twex_stops_until_public_profile(self):
        item=self.configure()
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        def empty(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            self.calls.append(url)
            return b'{"code":200,"data":[],"has_next_page":false}'
        user={"screen_name":"fixture","protected":True}
        def profile(url,size,host):
            self.calls.append(url)
            self.assertEqual(url,"https://api.fxtwitter.com/2/profile/Fixture")
            return json.dumps({"code":200,"user":user}).encode()
        self.s.get=profile
        with patch.object(twex.network,"fetch",empty):
            source=self.poll()["authors"][0]
        self.assertTrue(source["protected"])
        self.assertEqual(source["live_status"],"protected")
        self.assertIsNone(source["live_due_at"])
        self.assertEqual(source["overdue_seconds"],0)
        self.assertIsNone(source["last_completed_end"])
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE,"https://api.fxtwitter.com/2/profile/Fixture"])
        self.s=Scheduler(self.s.library,get=profile,clock=lambda:self.now)
        self.calls.clear()
        self.now+=timedelta(hours=3,minutes=59)
        self.assertFalse(self.s.due())
        self.assertEqual(self.calls,[])
        for value in (True,None,False):
            user["protected"]=value
            self.now=datetime.fromisoformat(source["privacy_due_at"])
            self.assertFalse(self.s.due(backend="twexapi"))
            self.assertEqual(self.s.due(backend="twitter"),[item["id"]])
            self.calls.clear()
            from docsrc.core.io_steps import run_inline
            result=run_inline(self.s.run_due_steps(LOCAL_OWNER,backend="twitter"),provider_reads=True)[0]["authors"][0]
            self.assertEqual(self.calls,["https://api.fxtwitter.com/2/profile/Fixture"])
            self.assertEqual(result["protected"],value is not False)
            self.assertEqual(result["window_end"],source["window_end"])
            self.assertEqual(result["last_attempt"],source["last_attempt"])
            if value is not False:
                self.assertEqual(result["privacy_due_at"],archive.stamp(self.now+timedelta(hours=4)))
                self.assertFalse(self.s.due())
            source=result
        self.assertEqual(self.s.due(backend="twexapi"),[item["id"]])
        self.assertFalse(self.s.due(backend="twitter"))
        resumed=self.s.run_due(LOCAL_OWNER)[0]["authors"][0]
        self.assertIn(twex.PAGE,self.calls)
        self.assertGreaterEqual(resumed["last_completed_end"],source["window_end"])

    def test_protected_upgrade_queues_existing_holds_once(self):
        item=self.configure()
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        root=json.loads(self.s._row(item["id"])["counts"])
        member=next(iter(root["author_schedule"].values()))
        member.update(protected=True,profile_check_after=archive.stamp(self.now+timedelta(days=1)))
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?,due_at=? WHERE instance_id=?",
                (json.dumps(root),archive.stamp(self.now+timedelta(days=365)),item["id"]))
        recover_interrupted_polls(self.db)
        self.s.get=lambda *_:b'{"code":200,"user":{"screen_name":"Wrong","protected":false}}'
        held=self.s.run_due(LOCAL_OWNER)[0]["authors"][0]
        self.assertTrue(held["protected"])
        self.assertEqual(held["privacy_due_at"],archive.stamp(self.now+timedelta(hours=4)))
        recover_interrupted_polls(self.db)
        self.assertFalse(self.s.due())
        self.assertEqual(self.calls,[])

    def test_protected_manual_recheck(self):
        item=self.configure()
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        user={"screen_name":"fixture","protected":True}
        def profile(url,*args):
            self.calls.append(url)
            return json.dumps({"code":200,"user":user}).encode()
        self.s.get=profile
        with patch.object(twex.network,"fetch",return_value=b'{"code":200,"data":[],"has_next_page":false}'):
            source=self.poll()["authors"][0]
        self.assertTrue(source["protected"])
        for value in (True,"false",False):
            user["protected"]=value
            self.now+=timedelta(minutes=5)
            self.calls.clear()
            result=self.s.poll(LOCAL_OWNER,item["id"],author_url=source["author_url"])["authors"][0]
            self.assertEqual(result["protected"],value is not False)
            self.assertEqual(self.calls[0],"https://api.fxtwitter.com/2/profile/Fixture")
            if value is not False:
                self.assertEqual(len(self.calls),1)
                self.assertEqual(result["window_end"],source["window_end"])
            else:
                self.assertIn(twex.PAGE,self.calls)
                self.assertEqual(result["last_completed_end"],source["window_end"])

    def test_protected_after_profile_404_requires_exact_search_match(self):
        item=self.configure()
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        hits=[{"screen_name":"Other","protected":True},{"screen_name":"fixture","protected":"true"}]
        calls=[]
        def profile(url,*args):
            calls.append(url)
            if "/2/profile/" in url:
                raise HTTPError(url,404,"Not found",{},None)
            self.assertEqual(url,"https://api.fxtwitter.com/2/search/users?q=Fixture&count=5")
            return json.dumps({"code":200,"results":hits}).encode()
        def empty(url,*args,**kw):
            if url==twex.PAGE:
                return b'{"code":200,"data":[],"has_next_page":false}'
            return self.read(url,*args,**kw)
        self.s.get=profile
        with patch.object(twex.network,"fetch",empty):
            source=self.poll()["authors"][0]
            self.assertFalse(source["protected"])
            self.assertTrue(source["privacy_unknown"])
            self.assertEqual(len(calls),2)
            hits[1]["protected"]=True
            self.s=Scheduler(self.s.library,get=profile,clock=lambda:self.now)
            self.now+=timedelta(minutes=5)
            with patch.object(twex.network,"fetch",side_effect=AssertionError("unnecessary paid request")):
                held=self.s.poll(LOCAL_OWNER,item["id"],author_url=source["author_url"])["authors"][0]
            self.assertEqual(len(calls),4)
            self.assertTrue(held["protected"])
            self.assertFalse(held["privacy_unknown"])
            self.assertIsNone(held["live_due_at"])
            self.assertEqual(held["last_completed_end"],source["last_completed_end"])
            self.assertEqual(held["last_backend"],"twexapi")

    def test_protected_archive_checks_before_second_empty_page(self):
        item=self.configure(enabled=False)
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        self.s.get=lambda *_:b'{"code":200,"user":{"screen_name":"Fixture","protected":true}}'
        self.archive_slice()
        with patch.object(twex.network,"fetch",return_value=b'{"code":200,"data":[],"has_next_page":false}') as paid:
            self.archive_slice()
            self.archive_slice()
            self.assertTrue(self.s.list(LOCAL_OWNER)[0]["authors"][0]["protected"])
            self.archive_slice()
            paid.assert_called_once()
        source=self.s.list(LOCAL_OWNER)[0]["authors"][0]
        self.now=datetime.fromisoformat(source["privacy_due_at"])
        self.s=Scheduler(self.s.library,get=lambda *_:b'{"code":200,"user":{"screen_name":"Fixture","protected":false}}',
                         clock=lambda:self.now)
        resumed=self.s.run_due(LOCAL_OWNER)[0]["authors"][0]
        self.assertFalse(resumed["protected"])
        self.assertIsNone(resumed["live_due_at"])
        self.assertEqual(resumed["archive"]["status"],"running")
        self.calls.clear()
        self.archive_slice()
        self.assertIn(twex.PAGE,self.calls)

    def test_protected_archive_reserves_separate_search_after_missing_profile(self):
        item=self.configure(enabled=False)
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        calls=[]
        def get(url,*args):
            calls.append(url)
            if "/2/profile/" in url:
                raise HTTPError(url,404,"missing",{},None)
            return b'{"code":200,"results":[{"screen_name":"Fixture","protected":true}]}'
        self.s.get=get
        self.archive_slice()
        with patch.object(twex.network,"fetch",return_value=b'{"code":200,"data":[],"has_next_page":false}') as paid:
            self.archive_slice()
            self.archive_slice()
            self.assertEqual(len(calls),1)
            self.archive_slice()
            self.assertEqual(len(calls),2)
            self.assertTrue(self.s.list(LOCAL_OWNER)[0]["authors"][0]["protected"])
            paid.assert_called_once()

    def test_protected_free_denial_does_not_fallback(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture"}]}))
        def deny(url,*args):
            if "/statuses" in url:
                raise HTTPError(url,403,"Forbidden",{},None)
            return b'{"code":200,"user":{"screen_name":"fixture","protected":true}}'
        self.s.get=deny
        self.assertTrue(self.poll()["authors"][0]["protected"])
        self.assertFalse(self.calls)

    def test_protected_author_does_not_delay_other_authors(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"accounts":[{"author_url":"https://x.com/Fixture"},{"author_url":"https://x.com/Other"}]}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        def free(url,*args):
            self.calls.append(url)
            if "/statuses" in url:
                return page()
            return json.dumps({"code":200,"user":{"screen_name":url.split("/")[-1],
                "protected":url.endswith("Fixture")}}).encode()
        self.s.get=free
        self.now+=timedelta(hours=1)
        result=self.s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture")
        self.assertEqual(result["poll_health"]["active"],1)
        from docsrc.core.source_directory import list_sources
        endpoints={e["locator"]:e for source in list_sources(self.db,LOCAL_OWNER,"reference")["items"]
                   for e in source["endpoints"]}
        self.assertTrue(endpoints["https://x.com/fixture"]["protected"])
        self.assertEqual(endpoints["https://x.com/fixture"]["status"],"paused")
        self.assertEqual(endpoints["https://x.com/other"]["status"],"monitoring")
        self.now+=timedelta(minutes=1)
        self.assertEqual(self.s.due(),[item["id"]])
        self.calls.clear()
        self.s.run_due(LOCAL_OWNER)
        self.assertTrue(self.calls)
        self.assertTrue(all("/Other" in url for url in self.calls))

    def test_unconfirmed_profile_never_pauses_public_source(self):
        self.configure("fxtwitter")
        for user in ({"screen_name":"other","protected":True},{"screen_name":"fixture","protected":"true"},
                     {"screen_name":"fixture","protected":False}):
            self.s.get=lambda url,*args:page() if "/statuses" in url else json.dumps({"code":200,"user":user}).encode()
            self.assertFalse(self.poll()["authors"][0]["protected"])

    def test_inherited_backend_and_thread(self):
        self.configure()
        result=self.poll()
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE,twex.THREAD])
        self.assertEqual(result["twexapi"]["credits"],500)
        self.assertEqual(archive.quota(self.db,"twexapi",self.now)["live_attempts"],3)
        self.assertEqual(archive.quota(self.db,"twitter",self.now)["live_attempts"],0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM documents").fetchone()[0],1)

    def test_page_metrics_before_filtering(self):
        self.initial_outage()
        self.balance=500
        rows=[dict(tweet("10"),full_text="RT @other: forwarded",created_at="2026-01-02T00:00:00Z"),
              dict(tweet("11"),retweeted_tweet={"id":"2"},created_at="2026-01-03T00:00:00Z")]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            return json.dumps({"data":rows,"has_next_page":True,"next_cursor":"private-token"}).encode()
        with patch.object(twex.network,"fetch",read):
            item=self.poll()
        service=next(b for b in item["backend_telemetry"] if b["id"]=="twexapi")
        self.assertEqual(service["counts"]["requests"],2)
        metrics=service["recent"][0]["timeline"]
        self.assertEqual(metrics, next(step["timeline"] for step in self.s.live_polls.view("reference",item["generation"])[0]["steps"] if "timeline" in step))
        self.assertEqual((metrics["returned"],metrics["filtered_reposts"],metrics["number"],metrics["estimated_credits"]),(2,2,1,10))
        self.assertEqual(metrics["oldest"],"2026-01-02T00:00:00+00:00")
        self.assertEqual(metrics["newest"],"2026-01-03T00:00:00+00:00")
        self.assertNotIn("private-token",str(service))
        self.assertEqual(item["authors"][0]["timeline_sample"],dict(pages=1,returned=2,reposts=2))
        self.assertEqual(item["twex_result_costs"],{"page":5,"search":15})
        search=twex.normalize(twex.SEARCH,{"data":rows[::-1],"has_next_page":False},{},include_reposts=True)["page_metrics"]
        self.assertEqual(search["signature"],metrics["signature"])
        self.assertEqual((search["filtered_reposts"],search["estimated_credits"]),(0,30))
        self.assertEqual(search["reposts"],2)
        self.assertTrue(search["dated_search"])

    def debug(self,item,actor=LOCAL_OWNER,**override):
        source=item["authors"][0]
        query=dict(generation=item["generation"],source_ref=source["source_ref"],started_at=source["monitoring_started_at"])
        return author_debug(self.s,actor,"reference",**{**query,**override})

    def test_author_debug_is_read_only_owner_scoped_and_excludes_private_payloads(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
            settings={"accounts":[{"author_url":"https://x.com/Fixture","media":"none","include_thread":False,
                                   "monitoring_reason":"confidential local note"},
                                  {"author_url":"https://x.com/Other","enabled":False}]}))
        self.s.get=lambda *_:page(dict(node(42),text="private post content"))
        item=self.poll()
        with self.assertRaises(CoreError):
            self.debug(item,actor=Actor("capture",frozenset({"reference"}),can_save=True,can_review=True))
        with self.assertRaises(CoreError):
            self.debug(item,actor=Actor("owner",frozenset({"different"}),can_save=True,can_review=True,can_manage_identity=True))
        for key in ("generation","source_ref","started_at"):
            with self.assertRaises(ValueError):
                self.debug(item,**{key:"stale"})
        calls=self.calls.copy()
        changes=self.db.total_changes
        snapshot=self.debug(item)
        self.assertEqual(self.db.total_changes,changes)
        self.assertEqual(self.calls,calls)
        self.assertEqual(snapshot["receipts"]["posts"][0]["id"],"42")
        self.assertEqual(snapshot["receipts"]["posts"][0]["staging"],"inbox")
        self.assertEqual(snapshot["live"]["window_summary"]["counts"]["staged"],1)
        for text in ("x.com/other","private post content","confidential local note","synthetic","observation_assets"):
            self.assertNotIn(text,json.dumps(snapshot).lower())

    def test_poll_reports_raw_pages_and_exclusions_before_deduplication(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={"backend":"twexapi",
            "accounts":[{"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        older=[dict(tweet(str(i)),full_text="RT @other: post" if i<112 else "old post") for i in range(100,126)]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursor=kw["json_body"].get("next_cursor")
            posts=older if not cursor else [tweet("33")]
            return json.dumps({"data":posts,"has_next_page":True,
                               "next_cursor":"private-next" if not cursor else "private-last"}).encode()
        with patch.object(twex.network,"fetch",read):
            item=self.poll()
            recent=next(b["recent"] for b in item["backend_telemetry"] if b["id"]=="twexapi")
            info=recent[0]["timeline"]
            self.assertEqual((info["returned"],info["filtered_reposts"],info["outside_window"],info["estimated_credits"]),
                             (26,12,14,130))
            self.assertTrue(info["all_before_window"])
            self.assertEqual((info["before_window"],info["at_or_after_end"]),(14,0))
            self.assertEqual(info["window_begin"],NOW.isoformat())
            self.assertEqual(info["window_end"],self.now.isoformat())
            self.assertIsNone(info["request_cursor_id"])
            self.assertNotIn("private-next",str(item))
            debug=self.debug(item)
            self.assertNotIn("private-next",json.dumps(debug))
            self.assertIsNone(debug["live"]["position"]["cursor"])
            self.assertEqual(debug["live"]["position"]["older_pages"],0)
            self.assertEqual(debug["backends"]["twexapi"]["requests"][0]["timeline"],info)
            run=self.s.live_polls.view("reference",item["generation"])[0]
            self.assertEqual(next(s["timeline"] for s in run["steps"] if "timeline" in s),info)
            self.assertEqual(next(s["total"] for s in run["steps"] if s["phase"]=="page"),0)
            self.assertEqual(debug["live"]["trace"]["pages"][0]["decision"],"crossed_window")
            self.assertEqual(debug["live"]["trace"]["credits"],130)
            self.assertEqual([s["evidence"] for s in self.timeline(item)["segments"] if s["kind"]=="live"],["twexapi"])
            self.assertEqual(item["authors"][0]["coverage"],"provider_window")

    def test_live_sample_counts_included_reposts_once_across_restarts(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={"accounts":[
            {"author_url":"https://x.com/Fixture","media":"none","include_reposts":True,
             "include_thread":False},{"author_url":"https://x.com/Other","enabled":False}]}))
        post=node(41)
        post["author"]["statuses"]=123456
        self.s.get=lambda *_:page(dict(node(40),text="RT @other: forwarded"),post)
        for _ in range(2):
            view=self.poll()
            self.assertEqual(view["authors"][0]["timeline_sample"],dict(pages=1,returned=2,reposts=1))
            self.assertEqual(view["authors"][1]["timeline_sample"],dict(pages=0,returned=0,reposts=0))
            # After the short request history rolls off, the sample is still available.
            with self.db:
                self.db.execute("UPDATE connector_runtime SET counts=json_remove(counts,'$.backend_metrics','$.live_polls')")
            self.s=Scheduler(self.s.library,get=self.s.get,clock=lambda:self.now)
            authors=self.s.list(LOCAL_OWNER)[0]["authors"]
            self.assertEqual(authors[0]["timeline_sample"],view["authors"][0]["timeline_sample"])
            self.assertEqual(authors[0]["statuses_count"],123456)
            self.assertIsNone(authors[1]["statuses_count"])
        self.assertEqual(self.calls,[])

    def test_dated_search_retains_matching_profile_total_without_sampling(self):
        self.start_buffered_search(days=1)
        def post(sid,author,count):
            row=tweet(str(sid))
            row["user"].update(screen_name=author,statuses_count=count)
            return row
        rows=[post(101,"Other",999),post(102,"Fixture",0),post(103,"Fixture",123456)]
        response=json.dumps({"data":rows,"has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",return_value=response) as read:
            self.archive_slice("twexapi")
        read.assert_called_once()
        self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
        source=self.s.list(LOCAL_OWNER)[0]["authors"][0]
        self.assertEqual(source["statuses_count"],123456)
        self.assertEqual(source["timeline_sample"],dict(pages=0,returned=0,reposts=0))

    def test_existing_timeline_samples_and_bounded_history(self):
        from docsrc.connectors import twitter_samples
        key="https://x.com/fixture"
        at=NOW.isoformat()
        def metrics(signature,n,filtered,cost):
            return dict(signature=signature,returned=n,filtered_reposts=filtered,estimated_credits=cost)
        live=metrics("poll",5,0,0)
        archived=metrics("archive",10,8,50)
        root={"author_schedule":{key:{"created_at":at}},
              "backend_metrics":{"twexapi":{"recent":[
                  dict(at=at,source=key,timeline=archived),
                  dict(at=at,source=key,timeline=metrics("search",10,0,150)),
                  dict(at=at,source="https://x.com/other",timeline=metrics("other",5,0,25)),
                  dict(at=(NOW-timedelta(days=1)).isoformat(),source=key,timeline=metrics("prior",1,1,5))]}},
              "live_polls":[dict(started_at=at,source=key,steps=[dict(timeline=live)])]}
        def sample(include=False):
            return twitter_samples.summary(root,key,{"last_page":archived},include)
        self.assertEqual(sample(),dict(pages=2,returned=15,reposts=8))
        self.assertEqual(sample(True),dict(pages=1,returned=10,reposts=8))
        twitter_samples.record(root,key,dict(live,reposts=2,statuses_count=123))
        twitter_samples.record(root,key,dict(archived,reposts=8))
        twitter_samples.record(root,key,dict(returned=0,estimated_credits=5))
        twitter_samples.record(root,key,dict(archived,signature="search",dated_search=True,reposts=8,statuses_count=90))
        self.assertEqual(root["author_schedule"][key]["statuses_count"],123)
        root.pop("backend_metrics")
        root.pop("live_polls")
        self.assertEqual(sample(True),dict(pages=2,returned=15,reposts=10))
        for i in range(twitter_samples.MAX_PAGES+1):
            twitter_samples.record(root,key,dict(live,signature=str(i),reposts=0))
        self.assertEqual(sample(),dict(pages=twitter_samples.MAX_PAGES,returned=5*twitter_samples.MAX_PAGES,reposts=0))

    def test_staged_save_uses_selected_author(self):
        from docsrc.core.commands import ReviewCommand
        from docsrc.core.staging import Staging
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="stage",settings={"accounts":[
                {"author_url":"https://x.com/Fixture","backend":"twexapi","media":"none"}]}))
        self.poll()
        candidate=self.db.execute("SELECT id,revision FROM stage_candidates").fetchone()
        with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("unexpected fallback")):
            Staging(self.s.library).review(LOCAL_OWNER,ReviewCommand("review-twex",*candidate,"acquire"))
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE,twex.THREAD])

    def test_override_free_backend(self):
        self.configure(override="fxtwitter")
        with patch("docsrc.acquisition.tweet.live_http",return_value=json.dumps(
                {"code":200,"status":node(42),"thread":[node(42)]}).encode()):
            self.assertNotIn("twexapi",self.poll())
        self.assertEqual(len(self.calls),1)
        self.assertIn(twex.FX,self.calls[0])

    def balance_check(self,automatic=False):
        from docsrc.core.io_steps import run_inline
        return run_inline(self.s.check_balance_steps(LOCAL_OWNER,automatic=automatic),provider_reads=True)

    def test_response_does_not_restart_the_twex_page_gap(self):
        item=self.configure(enabled=False)
        self.assertTrue(archive.reserve(self.db,"twexapi",self.now,item["id"]))
        self.now+=timedelta(seconds=2)
        rate_limits.observe(self.db,"twexapi",self.now,item["id"])
        gate=archive.stamp(NOW+timedelta(seconds=5))
        self.assertEqual(rate_limits.live_gate(self.db,"twexapi",self.now),gate)
        self.assertEqual(archive.quota_view(self.db,"twexapi",self.now)["available_at"],gate)

    def test_twex_recovery_spaces_starts_without_adding_response_latency(self):
        item=self.configure(enabled=False)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        def start(endpoint=None):
            return archive.reserve(self.db,"twexapi",self.now,item["id"],endpoint)
        self.assertTrue(start())
        error=HTTPError(twex.THREAD,429,"limited",{"Retry-After":"17"},None)
        rate_limits.observe(self.db,"twexapi",self.now,item["id"],error)
        self.now+=timedelta(seconds=16)
        self.assertFalse(start())
        self.now+=timedelta(seconds=1)
        self.assertTrue(start("search"))
        retry=self.now
        self.now+=timedelta(seconds=1.444)
        rate_limits.observe(self.db,"twexapi",self.now,item["id"])
        # Verify both lanes' deadlines from a separate dashboard reader.
        from docsrc.core.installation import open_read_snapshot
        with open_read_snapshot(self.state) as (_,db):
            rate=rate_limits.limits(db,"twexapi",self.now)
            self.assertEqual((rate["interval_seconds"],rate["successes"]),(2,1))
            gate=archive.stamp(retry+timedelta(seconds=2))
            self.assertEqual(rate["next_at"],gate)
            self.assertEqual(archive.quota_view(db,"twexapi",self.now)["available_at"],gate)
            self.assertEqual(archive.quota_view(db,"twexapi",self.now,endpoint="search")["available_at"],
                             archive.stamp(retry+timedelta(seconds=5)))
        self.assertFalse(start())
        self.now=retry+timedelta(seconds=2)
        self.assertTrue(start())

    def test_twex_learns_the_fastest_working_spacing_across_lanes_and_restarts(self):
        from docsrc.core.installation import open_read_snapshot
        item=self.configure(enabled=False)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        def rate():
            return rate_limits.limits(self.db,"twexapi",self.now)

        # Saturated queue. This provider accepts 1.040 seconds but rejects 1.035.
        rejected=[]
        previous=None
        # Two coarse confirmations, the jump to 1.065 and five fine
        # adjustments, with room to confirm the fallback after rejection.
        rule=rate_limits.policy("twexapi")
        for i in range(2 + 3*rule.recovery_successes + 6*rule.probe_successes):
            current=rate()
            self.now=datetime.fromisoformat(current["next_at"])
            if i%2:
                archive.live_attempt(self.db,"twexapi",self.now,item["id"],track_window=False)
            else:
                self.assertTrue(archive.reserve(self.db,"twexapi",self.now,item["id"]))
            error=None
            if previous and self.now-previous<timedelta(milliseconds=1037):
                rejected.append(current["interval_seconds"])
                error=HTTPError(twex.THREAD,429,"limited",{"Retry-After":"17"},None)
            previous=self.now
            rate_limits.observe(self.db,"twexapi",self.now,item["id"],error)
            if error:
                self.assertEqual(rate()["blocked_until"],archive.stamp(self.now+timedelta(seconds=17)))
                if len(rejected)>1:
                    self.assertEqual(rate()["interval_seconds"],1.040)
                    self.assertEqual(rate()["effective_per_hour"],0)
        self.assertEqual(rejected,[1,1.035])
        self.now+=timedelta(hours=1)
        from docsrc.acquisition.provider_read import ProviderReads
        def balance(request,seconds):
            self.assertEqual(request["url"],twex.BALANCE)
            self.assertEqual(pacing.send_limits.get()[-1][1],1.04)
            return b'{"data":{"credits":750000}}'
        with patch.object(twex.network,"fetch",network_fetch),patch.object(ProviderReads,"_read",side_effect=balance):
            self.balance_check()
        twex.backend_rates._cache.pop(self.state,None)
        twex.usage._cache.pop(self.state,None)
        self.now+=timedelta(seconds=5)
        self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
        view=self.s.list(LOCAL_OWNER)[0]
        current=next(b["rate"] for b in view["backend_telemetry"] if b["id"]=="twexapi")
        self.assertEqual(current["interval_seconds"],1.040)
        self.assertEqual(current["spacing"],dict(status="learned",working_seconds=1.04,rejected_seconds=1.035))
        self.assertEqual((current["configured_per_hour"],current["effective_per_hour"]),(3600,3461.54))
        self.assertEqual(current["overrides"]["plan"],"mini")
        self.assertIsNone(current["overrides"]["concurrency"])
        self.assertEqual(current["endpoints"]["search"],720)
        self.assertTrue(archive.reserve(self.db,"twexapi",self.now,item["id"],"search"))
        gate=archive.stamp(self.now+timedelta(seconds=1.04))
        with open_read_snapshot(self.state) as (_,db):
            self.assertEqual(archive.quota_view(db,"twexapi",self.now)["available_at"],gate)
            self.assertEqual(rate_limits.live_gate(db,"twexapi",self.now),gate)
            self.assertEqual(archive.quota_view(db,"twexapi",self.now,endpoint="search")["available_at"],
                             archive.stamp(self.now+timedelta(seconds=5)))

        # First recheck the settled interval. A repeated rejection can move it.
        error=HTTPError(twex.SEARCH,429,"limited",{},None)
        rate_limits.observe(self.db,"twexapi",self.now,item["id"],error)
        self.assertEqual(rate()["interval_seconds"],1.04)
        self.now=datetime.fromisoformat(rate()["next_at"])
        self.assertTrue(archive.reserve(self.db,"twexapi",self.now,item["id"]))
        rate_limits.observe(self.db,"twexapi",self.now,item["id"],error)
        self.assertEqual(rate()["interval_seconds"],1.045)
        archive.set_quota(self.db,"twexapi",self.now,None,40,plan="mini")
        self.assertEqual(rate()["interval_seconds"],1.045)
        archive.set_quota(self.db,"twexapi",self.now,None,40,plan="lite")
        self.assertEqual(rate()["interval_seconds"],1/3)
        self.assertIsNone(rate()["spacing"])
        self.assertEqual(rate()["reason"],"cooldown")

    def test_twex_probes_use_matching_wire_gaps_and_respect_consecutive_throttles(self):
        instance=self.configure(enabled=False)["id"]
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        def rate():
            return rate_limits.limits(self.db,"twexapi",self.now)
        def attempt(sample=None,limited=False):
            self.now=datetime.fromisoformat(rate()["next_at"])
            self.assertTrue(archive.reserve(self.db,"twexapi",self.now,instance))
            error=HTTPError(twex.THREAD,429,"limited",{},None) if limited else None
            rate_limits.observe(self.db,"twexapi",self.now,instance,error,sample=sample)
        attempt(limited=True)
        for _ in range(4):
            attempt()
        self.assertEqual(rate()["interval_seconds"],1.25)
        with pacing.request(self.state,"twexapi",rate) as sample:
            with twex.backend_rates.transport():
                twex.backend_rates.measured_write({"write_gap_ms":5000})
        attempt(sample)
        attempt(pacing.Sample(2,{"write_gap_ms":2000}))
        self.assertEqual(rate()["successes"],0)
        for _ in range(4):
            attempt(pacing.Sample(1.25,{"write_gap_ms":1251}))
        self.assertEqual(rate()["interval_seconds"],1.065)
        attempt(limited=True)
        self.assertEqual(rate()["interval_seconds"],1.25)
        self.assertEqual(rate()["spacing"]["status"],"restoring")
        # A second worker from the rejected probe must not reject 1.25 too.
        attempt(pacing.Sample(1.065,{"write_gap_ms":1065}),limited=True)
        self.assertEqual(rate()["interval_seconds"],1.25)
        attempt(limited=True)
        self.assertEqual(rate()["interval_seconds"],2)
        self.assertEqual(rate()["blocked_until"],archive.stamp(self.now+timedelta(seconds=10)))
        for _ in range(4):
            attempt()
        self.assertGreater(rate()["interval_seconds"],1.25)
        self.assertLess(rate()["interval_seconds"],2)

    def test_twex_learns_even_when_the_first_backoff_is_too_fast(self):
        instance=self.configure(enabled=False)["id"]
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        def rate():
            return rate_limits.limits(self.db,"twexapi",self.now)
        for i in range(6):
            self.now=datetime.fromisoformat(rate()["next_at"])
            self.assertTrue(archive.reserve(self.db,"twexapi",self.now,instance))
            error=HTTPError(twex.THREAD,429,"limited",{},None) if i<2 else None
            rate_limits.observe(self.db,"twexapi",self.now,instance,error)
        # After four successes at 4 s, probe strictly between the bounds.
        self.assertGreater(rate()["interval_seconds"],2)
        self.assertLess(rate()["interval_seconds"],4)
        self.assertEqual(rate()["spacing"],dict(status="testing",working_seconds=4,rejected_seconds=2))

    def test_twex_only_post_cooldown_successes_recover_the_rate(self):
        item=self.configure(enabled=False)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        error=HTTPError(twex.THREAD,429,"limited",{"Retry-After":"23"},None)
        rate_limits.observe(self.db,"twexapi",self.now,item["id"],error)
        self.now+=timedelta(seconds=.1)
        rate_limits.observe(self.db,"twexapi",self.now,item["id"])
        rate=rate_limits.limits(self.db,"twexapi",self.now)
        self.assertEqual(rate["successes"],0)
        self.assertEqual(rate["blocked_until"],archive.stamp(NOW+timedelta(seconds=23)))
        rate_limits.observe(self.db,"twexapi",self.now,item["id"],error)
        rate=rate_limits.limits(self.db,"twexapi",self.now)
        self.assertEqual((rate["interval_seconds"],rate["level"]),(4,2))

    def learned_mini(self, *, steps=60):
        instance=self.configure(enabled=False)["id"]
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        # As written by the original learner before an upgrade or restart.
        with self.db:
            state=rate_limits._state(self.db,"twexapi")
            state["spacing"]=dict(hourly=3600,working=[200,max(88,steps+1),steps],rejected=steps-1)
            rate_limits._record(self.db,"twexapi",instance,state)
        def attempt(limited=False, *, gap=None, hint=None, epoch=None, unavailable=False):
            rate=rate_limits.limits(self.db,"twexapi",self.now)
            interval=rate["interval_seconds"]
            self.now=datetime.fromisoformat(rate["next_at"])
            self.assertTrue(archive.reserve(self.db,"twexapi",self.now,instance))
            error=HTTPError(twex.THREAD,429,"limited",{},None) if limited else None
            if unavailable:
                error=HTTPError(twex.THREAD,503,"unavailable",{},None)
            if hint:
                error.retry_seconds=hint
            sample=pacing.Sample(interval,{"write_gap_ms":gap or round(interval*1000)},
                                 rate["throttle_epoch"] if epoch is None else epoch)
            rate_limits.observe(self.db,"twexapi",self.now,instance,error,sample=sample)
            return rate_limits.limits(self.db,"twexapi",self.now)
        return attempt

    def test_mixed_throttles_widen_only_after_measured_pressure_on_all_fixed_hosts(self):
        instance=self.configure(enabled=False)["id"]
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        for provider,host in twex.backend_rates.API_HOSTS.items():
            with self.subTest(provider=provider):
                config=rate_limits.configuration(self.db,provider)
                policy=rate_limits.policy(provider)
                steps=round((1.58-config["interval_seconds"])*1000/policy.spacing_step_ms)
                with self.db:
                    state=rate_limits._state(self.db,provider)
                    state["spacing"]=dict(hourly=config["requests_per_hour"],working=[steps+28,steps+1,steps],
                                          rejected=steps-1)
                    rate_limits._record(self.db,provider,instance,state)

                def send(limited=False,*,gap=None,hint=None):
                    rate=rate_limits.limits(self.db,provider,self.now)
                    interval=rate["interval_seconds"]
                    self.now=max(self.now+timedelta(seconds=interval),datetime.fromisoformat(rate["next_at"]))
                    headers={"Retry-After":str(hint)} if hint else {}
                    error=HTTPError("https://"+host,429,"limited",headers,None) if limited else None
                    sample=pacing.Sample(interval,{"write_gap_ms":gap or round(interval*1000)},rate["throttle_epoch"])
                    rate_limits.observe(self.db,provider,self.now,instance,error,sample=sample)
                    return rate_limits.limits(self.db,provider,self.now)

                # Each rejection is separated by enough successes to reset
                # the cooldown. Together they still show a noisy interval.
                for i in range(4):
                    for _ in range(3):
                        self.assertAlmostEqual(send()["interval_seconds"],1.58)
                    rate=send(True,hint=17 if i==3 else None)
                wider=rate["interval_seconds"]
                self.assertGreater(wider,1.58)
                self.assertLessEqual(round(wider*1000),1660)
                self.assertEqual(rate["pause_until"],archive.stamp(self.now+timedelta(seconds=17)))
                self.assertAlmostEqual(rate["spacing"]["working_seconds"],1.58)
                self.assertEqual(rate["probe"]["jitter_margin_ms"],round(1000*(wider-1.58)))
                self.assertEqual(send(gap=18000)["successes"],0)
                for _ in range(policy.recovery_successes):
                    rate=send()
                self.assertAlmostEqual(rate["spacing"]["working_seconds"],wider)
                self.assertAlmostEqual(rate["spacing"]["rejected_seconds"],1.58)
                self.assertEqual(rate["spacing"]["status"],"learned")
                # The same pattern at the new bound cannot stack a second margin.
                for _ in range(4):
                    for _ in range(3):
                        send()
                    self.assertAlmostEqual(send(True)["interval_seconds"],wider)
                for _ in range(policy.recovery_successes):
                    send()
                for _ in range(policy.probe_successes*policy.max_probe_windows):
                    rate=send()
                    if rate["interval_seconds"] < wider:
                        break
                self.assertAlmostEqual(rate["interval_seconds"],wider-policy.spacing_step_ms/1000)

    def test_cautious_fallback_can_detect_jitter_inside_a_failed_jump(self):
        attempt=self.learned_mini(steps=116)
        with self.db:
            state=rate_limits._state(self.db,"twexapi")
            # The trial at 1.5 s failed. Holding 1.58 s while we wait to
            # retest has not established that 1.58 s is safe from jitter.
            state["spacing"].update(rejected=100,margin=15,probe_windows=8)
            rate_limits._record(self.db,"twexapi","reference-twitter",state)
        for _ in range(6):
            for _ in range(7):
                self.assertAlmostEqual(attempt()["interval_seconds"],1.58)
            rate=attempt(True)
        self.assertEqual((rate["probe"]["samples"],rate["probe"]["throttles"]),(48,6))
        self.assertFalse(rate["probe"]["eligible"])
        self.assertAlmostEqual(rate["spacing"]["working_seconds"],1.58)
        self.assertEqual(rate["probe"]["jitter_margin_ms"],35)
        for _ in range(4):
            rate=attempt()
        self.assertAlmostEqual(rate["interval_seconds"],1.615)
        self.assertAlmostEqual(rate["spacing"]["working_seconds"],1.615)
        self.assertAlmostEqual(rate["spacing"]["rejected_seconds"],1.58)
        self.assertEqual(rate["spacing"]["status"],"learned")

    def test_cautious_jitter_signal_still_requires_throttles_in_both_windows(self):
        rule=rate_limits.policy("twexapi")
        settings=twex.backend_rates.PROBE_DEFAULTS
        for pause,throttles,unavailable in ((15,6,6),(8,2,10)):
            with self.subTest(pause=pause,throttles=throttles):
                spacing=rate_limits._Spacing(3600,working=[116],rejected=100,margin=15,probe_windows=8,
                                             eligible=False)
                health=dict(window_seconds=120,samples=96,throttles=throttles+6,unavailable=unavailable)
                sample=pacing.Sample(1.58,{"write_gap_ms":1580})
                for i in range(48):
                    widening=spacing.check_jitter(rule,settings|{"probe_pause_percent":pause},i,
                                                  health,sample,i%8==7)
                    self.assertEqual(widening,0)

    def test_jitter_response_scales_with_pressure_and_requires_fresh_mixed_gaps(self):
        rule=rate_limits.policy("twexapi")
        settings=twex.backend_rates.PROBE_DEFAULTS

        health=dict(window_seconds=120,samples=16,throttles=4)

        def measure(good,*,pause=None,history=health):
            spacing=rate_limits._Spacing(3600,working=[60],rejected=59)
            tuning=settings if pause is None else settings|{"probe_pause_percent":pause}
            sample=pacing.Sample(1.3,{"dispatch_gap_ms":1300})
            for i,limited in enumerate(([False]*good+[True])*4):
                margin=spacing.check_jitter(rule,tuning,i,history,sample,limited)
            return margin

        self.assertEqual(measure(3,history=health|{"samples":65}),0)
        self.assertEqual(measure(0),0)
        self.assertEqual(measure(6),0)
        self.assertEqual(measure(3,pause=25),0)
        self.assertGreater(measure(3),0)
        self.assertLess(measure(3),measure(2))
        self.assertEqual(measure(2),rule.fine_steps)
        spacing=rate_limits._Spacing(3600,working=[60],rejected=59)
        sample=pacing.Sample(1.3,{"write_gap_ms":1300})
        for t in range(100):
            spacing.check_jitter(rule,settings,t,health,sample,False)
        self.assertEqual(len(spacing.close_gaps),settings["probe_samples"])
        spacing.check_jitter(rule,settings,300,health,sample,True)
        self.assertEqual(len(spacing.close_gaps),1)
        spacing.check_jitter(rule,settings,301,health,pacing.Sample(1.4,{"write_gap_ms":1400}),False)
        self.assertEqual(len(spacing.close_gaps),1)

    def test_failed_wider_interval_cannot_restore_a_faster_fallback(self):
        attempt=self.learned_mini()
        for _ in range(4):
            for _ in range(3):
                attempt()
            rate=attempt(True)
        self.assertGreater(rate["probe"]["jitter_margin_ms"],0)
        failed=attempt(True)
        self.assertEqual(failed["pause_until"],archive.stamp(self.now+timedelta(seconds=10)))
        self.assertEqual(failed["probe"]["jitter_margin_ms"],0)
        self.assertAlmostEqual(failed["spacing"]["rejected_seconds"],rate["interval_seconds"])
        self.assertGreater(failed["interval_seconds"],rate["interval_seconds"])

    def test_jitter_evidence_excludes_idle_stale_and_unavailable_requests(self):
        attempt=self.learned_mini()
        for i in range(6):
            for _ in range(4):
                attempt()
            attempt(unavailable=True)
            attempt(True,epoch=999)
            rate=attempt(True,gap=6000)
            self.assertEqual(rate["interval_seconds"],1.3)
        for _ in range(4):
            attempt()
        self.now+=timedelta(minutes=5)
        self.assertEqual(attempt(True)["interval_seconds"],1.3)

    def test_regular_service_errors_cannot_freeze_a_faster_trial(self):
        attempt=self.learned_mini()
        for i in range(450):
            rate=attempt(unavailable=i%25==24)
            if rate["spacing"]["working_seconds"] < 1.3:
                break
        self.assertLess(rate["spacing"]["working_seconds"],1.3)
        self.assertLess(i,100)

    def test_probe_thresholds_are_strict_and_history_is_bounded(self):
        tuning=twex.backend_rates.PROBE_DEFAULTS
        spacing=rate_limits._Spacing(3600)
        for failures,expected in ((5,None),(4,True),(5,True),(8,False),(5,False),(4,True)):
            # Replace the sample in one bucket to exercise exact thresholds.
            spacing.window=[[int(self.now.timestamp()),100,failures//2,failures-failures//2]]
            health=spacing.health(self.now,tuning,1)
            self.assertIs(health["eligible"],expected)
        for _ in range(240):
            self.now+=timedelta(seconds=1)
            health=spacing.health(self.now,tuning,1,status=200)
        self.assertLessEqual(len(spacing.window),24)
        # At the start of a 5 s bucket, the previous 23 full buckets
        # and the first new request remain in the window.
        self.assertEqual((health["samples"],health["throttles"],health["unavailable"]),(116,0,0))
        for _ in range(4):
            self.now+=timedelta(seconds=1)
            health=spacing.health(self.now,tuning,1,status=200)
        self.assertEqual(health["samples"],120)

    def test_probe_health_hysteresis_and_outage_recovery_on_every_fixed_backend(self):
        instance=self.configure(enabled=False)["id"]
        for provider,host in twex.backend_rates.API_HOSTS.items():
            with self.subTest(provider=provider):
                hourly=rate_limits.configuration(self.db,provider)["requests_per_hour"]
                with self.db:
                    state=rate_limits._state(self.db,provider)
                    # Keep the 5 ms retest near the configured pace on every backend.
                    state["spacing"]=dict(hourly=hourly,working=[88,40],rejected=39)
                    rate_limits._record(self.db,provider,instance,state)

                def result(status=200):
                    rate=rate_limits.limits(self.db,provider,self.now)
                    pace=rate["interval_seconds"]
                    self.now+=timedelta(seconds=pace)
                    sample=pacing.Sample(pace,{"write_gap_ms":round(pace*1000)},rate["throttle_epoch"])
                    error=HTTPError("https://"+host,status,"unavailable",{},None) if status!=200 else None
                    rate_limits.observe(self.db,provider,self.now,instance,error,sample=sample)
                    return rate_limits.limits(self.db,provider,self.now)

                working=rate_limits.limits(self.db,provider,self.now)["interval_seconds"]
                for _ in range(48):
                    rate=result()
                self.assertAlmostEqual(rate["interval_seconds"],working-.005)
                for _ in range(5):
                    result()
                for _ in range(4):
                    rate=result(503)
                self.assertTrue(rate["probe"]["eligible"])  # 4/57 is in the dead band
                self.assertEqual(rate["successes"],5)
                rate=result(503)
                self.assertFalse(rate["probe"]["eligible"])
                self.assertEqual(rate["interval_seconds"],working)
                self.assertAlmostEqual(rate["spacing"]["rejected_seconds"],working-.005)
                for _ in range(16):
                    rate=result()
                self.assertFalse(rate["probe"]["eligible"])  # still above 5%
                # An idle interval cannot trigger exploration or keep an old outage alive.
                self.now+=timedelta(hours=1)
                rate=result()
                self.assertEqual(rate["probe"]["samples"],1)
                self.assertIsNone(rate["probe"]["eligible"])
                self.assertEqual(rate["interval_seconds"],working)
                for _ in range(47):
                    rate=result()
                self.assertTrue(rate["probe"]["eligible"])
                self.assertAlmostEqual(rate["interval_seconds"],working-.005)

    def test_unhealthy_window_stops_probes_without_ratchet_at_an_established_speed(self):
        attempt=self.learned_mini()
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",probe_minutes=8)
        with self.db:
            state=rate_limits._state(self.db,"twexapi")
            state["spacing"]["working"]=[200,88,*range(70,59,-1)]
            rate_limits._record(self.db,"twexapi","reference-twitter",state)
        for _ in range(48):
            attempt()
        for _ in range(5):
            rate=attempt(True)
            self.assertEqual(rate["interval_seconds"],1.3)
            for _ in range(4):
                attempt()
        rate=attempt(True)
        self.assertEqual((rate["probe"]["throttles"],rate["probe"]["samples"]),(6,74))
        self.assertFalse(rate["probe"]["eligible"])
        self.assertEqual(rate["interval_seconds"],1.3)
        self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=1)))
        # The same unhealthy window must not keep slowing the learned pace.
        for _ in range(4):
            attempt()
        self.assertEqual(attempt(True)["interval_seconds"],1.3)
        for _ in range(100):
            rate=attempt()
        self.assertTrue(rate["probe"]["eligible"])
        self.assertEqual(rate["spacing"]["working_seconds"],1.3)

    def test_probe_window_counts_only_current_responses_and_honors_retry_after(self):
        attempt=self.learned_mini()
        for _ in range(48):
            rate=attempt()
        before=rate["probe"]
        self.assertEqual(attempt(epoch=17,unavailable=True)["probe"],before)
        error=HTTPError(twex.THREAD,503,"unavailable",{"Retry-After":"90"},None)
        rate_limits.observe(self.db,"twexapi",self.now,"reference-twitter",error,
                            sample=pacing.Sample(1.3,{"write_gap_ms":1300}))
        rate=rate_limits.limits(self.db,"twexapi",self.now)
        self.assertEqual(rate["pause_until"],archive.stamp(self.now+timedelta(seconds=90)))
        self.assertEqual(rate["probe"],before)
        self.assertEqual(rate["interval_seconds"],1.295)

    def test_proven_configured_pace_survives_one_throttle_and_honors_retry_after(self):
        attempt=self.learned_mini()
        with self.db:
            state=rate_limits._state(self.db,"twexapi")
            state.pop("spacing")
            rate_limits._record(self.db,"twexapi","reference-twitter",state)
        for i in range(9):
            rate=attempt(unavailable=i==4)
        self.assertIsNone(rate["spacing"])
        rate=attempt(True,hint=9)
        self.assertEqual(rate["pause_until"],archive.stamp(self.now+timedelta(seconds=9)))
        self.assertEqual(rate["interval_seconds"],1)
        self.assertEqual(rate["spacing"]["status"],"rechecking")
        rate=attempt(True)
        self.assertEqual(rate["interval_seconds"],2)
        self.assertEqual(rate["pause_until"],archive.stamp(self.now+timedelta(seconds=10)))

    def test_healthy_loaded_pace_reopens_a_penalized_range_across_backends(self):
        instance=self.configure(enabled=False)["id"]
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        for provider in twex.backend_rates.API_HOSTS:
            with self.subTest(provider=provider):
                config=rate_limits.configuration(self.db,provider)
                steps=round((1.705-config["interval_seconds"])*200)
                with self.db:
                    state=rate_limits._state(self.db,provider)
                    state["spacing"]=dict(hourly=config["requests_per_hour"],working=[steps+28,steps],
                                          rejected=steps-1,probe_delay=8,retry_samples=256)
                    rate_limits._record(self.db,provider,instance,state)
                def rate():
                    return rate_limits.limits(self.db,provider,self.now)
                def success(gap):
                    self.now+=timedelta(milliseconds=gap)
                    sample=pacing.Sample(1.705,{"write_gap_ms":gap})
                    rate_limits.observe(self.db,provider,self.now,instance,sample=sample)
                self.assertEqual(rate()["probe"]["retest_successes"],256)
                for _ in range(47):
                    success(1705)
                self.assertAlmostEqual(rate()["interval_seconds"],1.705)
                success(1705)
                trial=rate()
                self.assertAlmostEqual(trial["interval_seconds"],1.65)
                self.assertTrue(trial["probe"]["exploring"])
                self.assertEqual(trial["recovery_successes"],32)
                self.assertAlmostEqual(trial["spacing"]["working_seconds"],1.705)
                self.assertAlmostEqual(trial["spacing"]["rejected_seconds"],1.7)

    def test_retest_credit_requires_timely_healthy_traffic_and_respects_safety_bounds(self):
        rule=rate_limits.policy("twexapi")
        settings=twex.backend_rates.PROBE_DEFAULTS
        recent=[[t,1705,0] for t in range(32)]
        for changes,minutes in ((dict(close_gaps=recent[:-1]),None),(dict(eligible=False),None),
                                (dict(baseline_loss=12),None),(dict(burst_bound=132),None),
                                (dict(margin=1,rejected=139),None),(dict(revisit_remaining=4),None),
                                (dict(probe_windows=4),None),({},1)):
            with self.subTest(changes=changes,minutes=minutes):
                state=dict(working=[141],rejected=140,probe_delay=8,retry_samples=256,eligible=True,
                           steady=47,close_gaps=recent)
                spacing=rate_limits._Spacing(3600,**(state|changes))
                spacing.retest(rule,1.705,minutes,settings=settings)
                self.assertIsNone(spacing.probe)
                self.assertEqual((spacing.probe_delay,spacing.retry_samples),(8,256))

        spacing=rate_limits._Spacing(3600,working=[141],rejected=140,probe_delay=8,retry_samples=256,
                                     eligible=True,steady=63,close_gaps=recent,probe_windows=4)
        spacing.retest(rule,1.705,None,settings=settings)
        self.assertEqual((spacing.probe,spacing.probe_windows,spacing.probe_delay,spacing.retry_samples),(130,1,1,0))
        spacing.reject(rule,1.65,None,loss=1.65)
        self.assertEqual((spacing.working[-1],spacing.rejected,spacing.burst_bound),(141,140,130))
        for _ in range(64):
            spacing.retest(rule,1.705,None,settings=settings)
        self.assertIsNone(spacing.probe)

    def test_confirmed_jitter_bound_survives_a_failed_fine_retest(self):
        rule=rate_limits.policy("twexapi")
        spacing=rate_limits._Spacing(3600,working=[200,141],rejected=140,widening=12)
        spacing.confirm_wider(rule)
        # A later 5 ms failure replaces the immediate rejected interval.
        # It must not erase the earlier evidence of timing pressure.
        spacing.probe=152
        spacing.reject(rule,1.76,None,loss=1.76)
        self.assertEqual((spacing.rejected,spacing.margin),(152,0))
        spacing.eligible=True
        spacing.close_gaps=[[i,1765,0] for i in range(48)]
        for _ in range(64):
            spacing.retest(rule,1.765,None,settings=twex.backend_rates.PROBE_DEFAULTS)
        self.assertIsNone(spacing.probe)
        self.assertEqual(spacing.burst_bound,141)

    def test_second_early_throttle_on_a_jump_near_capacity_ends_the_trial(self):
        for provider in twex.backend_rates.API_HOSTS:
            rule=rate_limits.policy(provider)
            for pace,step,successes,tolerated in ((1.41,16,12,False),(1.41,16,16,True),
                                                   (1.61,16,12,True),(1.41,1,12,True)):
                with self.subTest(provider=provider,pace=pace,step=step,successes=successes):
                    trial=round((pace-rule.minimum(3600))*1000/rule.spacing_step_ms)
                    spacing=rate_limits._Spacing(3600,working=[trial+step],probe=trial,rejected=None,
                                                 exploring=True,baseline_loss=2*pace)
                    self.assertTrue(spacing.tolerate(rule,pace,6,1))
                    self.assertEqual(spacing.tolerate(rule,pace,successes,1),tolerated)

    def test_healthy_fallback_can_try_half_a_wide_failed_step(self):
        rule=rate_limits.policy("twexapi")
        settings=twex.backend_rates.PROBE_DEFAULTS
        for distance,loss,burst,expected in ((16,0,None,106),(12,6,None,108),(10,0,None,None),
                                             (16,9,None,None),(16,0,98,None)):
            with self.subTest(distance=distance,loss=loss,burst=burst):
                spacing=rate_limits._Spacing(3600,working=[114],probe=114-distance,rejected=None,
                                             exploring=True,eligible=True,misses=[5])
                spacing.reject(rule,spacing.seconds(rule,spacing.probe),None,loss=1.5,successes=10)
                self.assertTrue(spacing.settled)
                self.assertEqual(spacing.probe_windows,8)
                spacing.burst_bound=burst
                spacing.baseline_loss=loss
                spacing.close_gaps=[[i,1570,0] for i in range(48)]
                for _ in range(63):
                    spacing.retest(rule,1.57,None,settings=settings)
                self.assertIsNone(spacing.probe)
                spacing.retest(rule,1.57,None,settings=settings)
                self.assertEqual(spacing.probe,expected)
                self.assertEqual(spacing.working[-1],114)
                self.assertEqual(spacing.rejected,114-distance)
                if expected is not None:
                    self.assertTrue(spacing.exploring)
                    pace=spacing.seconds(rule,expected)
                    spacing.reject(rule,pace,None,loss=pace)
                    self.assertTrue(spacing.settled)
                    self.assertEqual((spacing.working[-1],spacing.rejected),(114,expected))

    def test_exploration_stops_expanding_when_it_leaves_headroom(self):
        for provider in twex.backend_rates.API_HOSTS:
            rule=rate_limits.policy(provider)
            for misses in ([],[12]):
                with self.subTest(provider=provider,misses=misses):
                    trial=round((1.48-rule.minimum(3600))*1000/rule.spacing_step_ms)
                    spacing=rate_limits._Spacing(3600,working=[trial+10],rejected=trial+9,
                        probe=trial,exploring=True,eligible=True,misses=misses.copy(),
                        trial_loss=1.48*len(misses),baseline_loss=1.53*len(misses))
                    spacing.advance(rule,1.48,rule.probe_successes,None)
                    self.assertEqual(spacing.probe,trial-(1 if misses else rule.burst_steps))

    def test_profitable_exploration_with_a_miss_scales_only_while_room_remains(self):
        rule=rate_limits.policy("twexapi")
        for trial,expected in ((130,16),(90,1)):
            spacing=rate_limits._Spacing(3600,working=[trial+11],rejected=trial+10,probe=trial,exploring=True,
                                         misses=[10],trial_loss=1.65,eligible=True)
            spacing.advance(rule,spacing.seconds(rule,trial),32,None)
            self.assertEqual(spacing.working[-1],trial)
            self.assertEqual(spacing.probe,trial-expected)

        rule=rate_limits.policy("reddit")
        for stride,throttles,expected in ((11,0,16),(16,1,16),(16,0,80)):
            spacing=rate_limits._Spacing(3600,working=[320+stride],rejected=None,probe=320,exploring=True,
                                         window=[[0,48,throttles,0]],eligible=True)
            spacing.advance(rule,1.6,32,None)
            self.assertEqual(spacing.probe,320-expected)

    def test_explore_unmeasured_headroom_across_backends(self):
        instance=self.configure(enabled=False)["id"]
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        for provider in twex.backend_rates.API_HOSTS:
            with self.subTest(provider=provider):
                config=rate_limits.configuration(self.db,provider)
                step=rate_limits.policy(provider).spacing_step_ms
                steps=round((1.58-config["interval_seconds"])*1000/step)
                with self.db:
                    state=rate_limits._state(self.db,provider)
                    state["spacing"]=dict(hourly=config["requests_per_hour"],working=[steps+28,steps],
                                          rejected=steps-1)
                    rate_limits._record(self.db,provider,instance,state)

                def send(count,pace):
                    sample=pacing.Sample(pace,{"write_gap_ms":round(pace*1000)})
                    for _ in range(count):
                        self.now+=timedelta(seconds=pace)
                        rate_limits.observe(self.db,provider,self.now,instance,sample=sample)
                    return rate_limits.limits(self.db,provider,self.now)

                self.assertAlmostEqual(send(47,1.58)["interval_seconds"],1.58)
                rate=send(1,1.58)
                self.assertAlmostEqual(rate["interval_seconds"],1.53)
                self.assertTrue(rate["probe"]["exploring"])
                self.assertFalse(rate["probe"]["accelerated"])
                self.assertEqual(rate["recovery_successes"],32)
                rate_limits.observe(self.db,provider,self.now,instance)
                trial=rate["interval_seconds"]
                self.assertAlmostEqual(send(31,trial)["spacing"]["working_seconds"],1.58)
                self.assertAlmostEqual(send(1,trial)["spacing"]["working_seconds"],1.53)

    def test_exploration_retains_the_bound_and_honors_retry_after(self):
        attempt=self.learned_mini(steps=116)
        for _ in range(48):
            rate=attempt()
        self.assertAlmostEqual(rate["interval_seconds"],1.53)
        rate=attempt(True,hint=12)
        self.assertEqual(rate["pause_until"],archive.stamp(self.now+timedelta(seconds=12)))
        self.assertAlmostEqual(rate["interval_seconds"],1.58)
        self.assertAlmostEqual(rate["spacing"]["rejected_seconds"],1.575)
        self.assertFalse(rate["probe"]["exploring"])
        self.assertEqual(rate["probe"]["confirmation_windows"],4)

    def test_early_throttle_as_headroom_shrinks_stops_exploration(self):
        attempt=self.learned_mini(steps=116)
        for _ in range(48+32):
            rate=attempt()
        self.assertAlmostEqual(rate["spacing"]["working_seconds"],1.53)
        self.assertAlmostEqual(rate["interval_seconds"],1.45)
        self.assertTrue(rate["probe"]["exploring"])
        rate=attempt(True)
        self.assertAlmostEqual(rate["interval_seconds"],1.53)
        self.assertFalse(rate["probe"]["exploring"])
        self.assertEqual(rate["probe"]["confirmation_windows"],8)
        self.assertEqual(rate["probe"]["retest_successes"],256)

    def test_reopened_range_keeps_caution_after_a_large_step_fails(self):
        rule=rate_limits.policy("twexapi")
        for successes,misses,windows in ((1,[],8),(15,[7],8),(15,[],4)):
            with self.subTest(successes=successes,misses=misses):
                spacing=rate_limits._Spacing(3600,working=[86,70],rejected=None,probe=54,misses=misses)
                spacing.reject(rule,1.27,None,loss=1.27,successes=successes)
                self.assertEqual(spacing.probe_windows,windows)
                self.assertTrue(spacing.settled)
                self.assertEqual(spacing.working[-1],70)

    def test_health_hold_abandons_exploration_without_marking_spacing_rejected(self):
        attempt=self.learned_mini(steps=116)
        for _ in range(48):
            attempt()
        for _ in range(5):
            rate=attempt(unavailable=True)
        self.assertFalse(rate["probe"]["eligible"])
        self.assertFalse(rate["probe"]["exploring"])
        self.assertAlmostEqual(rate["interval_seconds"],1.58)
        self.assertAlmostEqual(rate["spacing"]["rejected_seconds"],1.575)

    def test_exploration_requires_spare_capacity_and_automatic_healthy_retests(self):
        rule=rate_limits.policy("twexapi")
        for steps,minutes,windows,delay,burst in ((72,None,1,1,None),(116,1,1,1,None),
                                                 (116,None,2,1,None),(116,None,1,2,None),(116,None,1,1,114)):
            with self.subTest(steps=steps,minutes=minutes,windows=windows,delay=delay,burst=burst):
                spacing=rate_limits._Spacing(3600,working=[steps],rejected=steps-1,eligible=True,
                                             probe_windows=windows,probe_delay=delay,burst_bound=burst)
                interval=spacing.seconds(rule,steps)
                for _ in range(spacing.retest_goal(rule,interval,minutes)):
                    spacing.retest(rule,interval,minutes)
                self.assertEqual(spacing.probe,steps-1)
                self.assertFalse(spacing.exploring)

    def test_exploration_scales_with_the_cost_of_one_slot_and_stops_at_the_plan(self):
        rule=rate_limits.policy("twitter")
        for steps,expected in ((49,1),(50,5),(60,5),(216,10),(500,16)):
            with self.subTest(steps=steps):
                spacing=rate_limits._Spacing(7200,working=[steps],rejected=steps-1,eligible=True)
                self.assertEqual(spacing.exploration_step(rule,spacing.seconds(rule,steps)),expected)
        spacing=rate_limits._Spacing(7200,working=[1],rejected=None,probe=0,exploring=True)
        spacing.advance(rule,.5,32,None)
        self.assertTrue(spacing.settled)
        self.assertFalse(spacing.exploring)
        self.assertIsNone(spacing.probe)

    def test_headroom_jump_is_shared_and_must_prove_its_gain(self):
        instance=self.configure(enabled=False)["id"]
        for provider,host in twex.backend_rates.API_HOSTS.items():
            with self.subTest(provider=provider):
                hourly=rate_limits.configuration(self.db,provider)["requests_per_hour"]
                with self.db:
                    state=rate_limits._state(self.db,provider)
                    state["spacing"]=dict(hourly=hourly,working=[200,88,60],rejected=59)
                    rate_limits._record(self.db,provider,instance,state)

                def send(count,limited=False):
                    for _ in range(count):
                        rate=rate_limits.limits(self.db,provider,self.now)
                        pace=rate["interval_seconds"]
                        self.now=datetime.fromisoformat(rate["next_at"])+timedelta(seconds=pace)
                        sample=pacing.Sample(pace,{"write_gap_ms":round(pace*1000)},rate["throttle_epoch"])
                        error=HTTPError("https://"+host,429,"limited",{},None) if limited else None
                        rate_limits.observe(self.db,provider,self.now,instance,error,sample=sample)
                    return rate_limits.limits(self.db,provider,self.now)

                # Two bursts displace a recently demonstrated interval and
                # defeat its immediate recheck. The fallback is 140 ms slower.
                original=send(44)["interval_seconds"]
                for _ in range(2):
                    send(2,True)
                    rate=send(4)
                self.assertAlmostEqual(rate["spacing"]["working_seconds"],original+.14)
                self.assertAlmostEqual(rate["interval_seconds"],original+.03)
                self.assertTrue(rate["probe"]["accelerated"])
                self.assertEqual(rate["recovery_successes"],32)
                rate_limits.observe(self.db,provider,self.now,instance)
                self.assertAlmostEqual(send(31)["spacing"]["working_seconds"],original+.14)
                rate=send(1)
                self.assertAlmostEqual(rate["spacing"]["working_seconds"],original+.03)
                self.assertFalse(rate["probe"]["accelerated"])

    def test_slow_or_stale_samples_cannot_justify_headroom(self):
        attempt=self.learned_mini()
        for _ in range(31):
            attempt()
        attempt(epoch=17)
        for _ in range(12):
            attempt(gap=1311)
        def evidence():
            state=rate_limits._state(self.db,"twexapi")
            return rate_limits._evidence(state,3600,int(self.now.timestamp()),120)
        self.assertIsNone(evidence().verified)
        attempt()
        self.assertEqual(evidence().verified,60)
        state=rate_limits._state(self.db,"twexapi")
        self.assertIsNone(rate_limits._evidence(state,7200,int(self.now.timestamp()),120).verified)
        self.now+=timedelta(minutes=2)
        self.assertIsNone(evidence().verified)
        attempt()
        self.assertIsNone(evidence().verified)

    def test_accelerated_retest_respects_caution_and_restores_bound_on_failure(self):
        rule=rate_limits.policy("twexapi")
        for steps,minutes,windows,delay in ((76,None,1,1),(88,1,1,1),(88,None,2,1),(88,None,1,4),(88,None,1,1)):
            with self.subTest(steps=steps,minutes=minutes,windows=windows,delay=delay):
                spacing=rate_limits._Spacing(3600,working=[steps],rejected=steps-6,margin=5,
                                             eligible=True,probe_windows=windows,probe_delay=delay)
                for _ in range(4):
                    spacing.retest(rule,spacing.seconds(rule,steps),minutes,verified=60)
                if steps==76 or minutes or windows>1 or delay>1:
                    self.assertIsNone(spacing.probe)
                else:
                    self.assertEqual(spacing.probe,66)
                    spacing.reject(rule,1.33,None,loss=1.33)
                    self.assertEqual((spacing.rejected,spacing.lower_bound),(82,87))
                    self.assertFalse(spacing.accelerated)
                    self.assertTrue(spacing.settled)

    def test_failed_acceleration_waits_at_the_proven_pace_then_rebuilds_confidence(self):
        attempt=self.learned_mini()
        for _ in range(48+32):
            rate=attempt()
        self.assertAlmostEqual(rate["interval_seconds"],1.275)
        rate=attempt(True)
        self.assertAlmostEqual(rate["interval_seconds"],1.295)
        # Previously four successes immediately started another trial 5 ms faster.
        for _ in range(4):
            rate=attempt()
        self.assertAlmostEqual(rate["interval_seconds"],1.295)
        self.assertEqual(rate["probe"]["retest_successes"],128)
        self.assertEqual(rate["probe"]["steady"],4)
        self.assertEqual(attempt(unavailable=True)["probe"]["steady"],4)
        self.assertEqual(attempt(gap=5000)["probe"]["steady"],4)
        for _ in range(123):
            rate=attempt()
        self.assertAlmostEqual(rate["interval_seconds"],1.295)
        rate=attempt()
        self.assertAlmostEqual(rate["interval_seconds"],1.29)
        self.assertEqual(rate["recovery_successes"],64)
        for _ in range(63):
            rate=attempt()
        self.assertAlmostEqual(rate["spacing"]["working_seconds"],1.295)
        rate=attempt()
        self.assertAlmostEqual(rate["spacing"]["working_seconds"],1.29)
        self.assertAlmostEqual(rate["interval_seconds"],1.285)
        self.assertEqual(rate["recovery_successes"],32)
        self.assertEqual(rate["probe"]["confirmation_windows"],1)

    def test_repeated_probe_failures_bound_confirmation_on_every_fixed_backend(self):
        instance=self.configure(enabled=False)["id"]
        for provider,host in twex.backend_rates.API_HOSTS.items():
            with self.subTest(provider=provider):
                hourly=rate_limits.configuration(self.db,provider)["requests_per_hour"]
                with self.db:
                    state=rate_limits._state(self.db,provider)
                    state["spacing"]=dict(hourly=hourly,working=[88,60],rejected=None,probe=56)
                    rate_limits._record(self.db,provider,instance,state)
                for windows in (4,8,8):
                    rate=rate_limits.limits(self.db,provider,self.now)
                    pace=rate["interval_seconds"]
                    sample=pacing.Sample(pace,{"write_gap_ms":round(pace*1000)},rate["throttle_epoch"])
                    error=HTTPError("https://"+host,429,"limited",{},None)
                    rate_limits.observe(self.db,provider,self.now,instance,error,sample=sample)
                    rate=rate_limits.limits(self.db,provider,self.now)
                    self.assertEqual(rate["probe"]["confirmation_windows"],windows)
                    # A costly miss (e.g. Starter) can require a longer wait.
                    required=rate["probe"]["retest_successes"]
                    self.assertGreaterEqual(required,32*windows)
                    self.assertLessEqual(required,256)
                    self.assertEqual(error.backoff_seconds,1)
                    # Resume a healthy run one success short of the next retest.
                    self.now+=timedelta(seconds=2)
                    with self.db:
                        state=rate_limits._state(self.db,provider)
                        state["spacing"].update(steady=required-1,window=[[int(self.now.timestamp()),50,0,0]])
                        rate_limits._record(self.db,provider,instance,state)
                    pace=rate["interval_seconds"]
                    sample=pacing.Sample(pace,{"write_gap_ms":round(pace*1000)},rate["throttle_epoch"])
                    rate_limits.observe(self.db,provider,self.now,instance,sample=sample)
                    rate=rate_limits.limits(self.db,provider,self.now)
                    self.assertAlmostEqual(rate["interval_seconds"],pace-.005)
                    self.assertEqual(rate["recovery_successes"],16*windows)

    def test_health_pause_preserves_cautious_step_when_resuming_an_open_search(self):
        attempt=self.learned_mini()
        with self.db:
            state=rate_limits._state(self.db,"twexapi")
            state["spacing"].update(probe=59,rejected=None,probe_windows=2,eligible=True,
                                    window=[[int(self.now.timestamp()),50,0,0]])
            rate_limits._record(self.db,"twexapi","reference-twitter",state)
        for _ in range(5):
            paused=attempt(unavailable=True)
        self.assertFalse(paused["probe"]["eligible"])
        self.assertAlmostEqual(paused["interval_seconds"],1.3)
        for _ in range(100):
            rate=attempt()
            if rate["spacing"]["status"]=="testing":
                break
        self.assertTrue(rate["probe"]["eligible"])
        self.assertAlmostEqual(rate["interval_seconds"],1.295)
        self.assertEqual(rate["recovery_successes"],64)

    def test_fast_search_expands_after_confirmed_full_stride(self):
        attempt=self.learned_mini(steps=84)
        for count,expected in ((48,1.415),(32,1.395),(32,1.355),(32,1.275)):
            for _ in range(count):
                rate=attempt()
            self.assertAlmostEqual(rate["interval_seconds"],expected)

    def test_probe_rejects_a_net_loss_before_the_confirmation_cap(self):
        attempt=self.learned_mini()
        for _ in range(48+14):
            attempt()
        rate=attempt(True)
        # Even 256 * 5 ms saves only 1.28 seconds, less than a lost 1.295 second slot.
        self.assertEqual(rate["interval_seconds"],1.3)
        self.assertEqual(rate["spacing"]["working_seconds"],1.3)

    def test_probe_must_improve_measured_throughput(self):
        attempt=self.learned_mini()
        for _ in range(48):
            rate=attempt()
        self.assertAlmostEqual(rate["interval_seconds"],1.295)
        for _ in range(32):
            rate=attempt(gap=1300)
        # The transport still took 1.3 s per successful start. Keep the proven pace.
        self.assertEqual(rate["interval_seconds"],1.3)
        self.assertEqual(rate["spacing"]["status"],"learned")

    def test_probe_wait_depends_on_the_cost_of_the_failed_trial(self):
        rule=rate_limits.policy("twitter")
        def wait(loss):
            spacing=rate_limits._Spacing(7200,working=[60],rejected=59,probe=59,eligible=True)
            spacing.reject(rule,.795,None,loss=loss,successes=14)
            for i in range(1,1025):
                spacing.retest(rule,.8,None)
                if spacing.probe is not None:
                    return i
            self.fail("failed trial was never retried")
        self.assertLess(wait(1),wait(10))

    def test_shared_probe_keeps_successes_and_reclaims_capacity(self):
        attempt=self.learned_mini(steps=50)
        for _ in range(47):
            rate=attempt()
        self.assertEqual(rate["interval_seconds"],1.25)
        self.assertEqual(attempt()["interval_seconds"],1.245)
        for _ in range(14):
            attempt()
        noisy=attempt(True)
        self.assertEqual(noisy["blocked_until"],archive.stamp(self.now+timedelta(seconds=1)))
        self.assertEqual(noisy["successes"],14)
        self.assertGreater(noisy["recovery_successes"],32)
        for _ in range(noisy["recovery_successes"]-14):
            rate=attempt()
        self.assertEqual(rate["spacing"]["working_seconds"],1.245)
        # The gain barely paid for the miss. Take one small step before accelerating.
        self.assertAlmostEqual(rate["interval_seconds"],1.24)
        for _ in range(32):
            rate=attempt()
        self.assertAlmostEqual(rate["interval_seconds"],1.2)
        # An expensive retry outweighs the time saved by this faster trial.
        for _ in range(8):
            attempt()
        rate=attempt(True,hint=60)
        self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=60)))
        self.assertAlmostEqual(rate["interval_seconds"],1.24)

    def test_background_loss_allows_two_separated_misses_but_never_three(self):
        attempt=self.learned_mini()
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",probe_minutes=1)
        for _ in range(2):
            for _ in range(10):
                attempt()
            attempt(True)
            for _ in range(4):
                attempt()
        for _ in range(27):
            rate=attempt()
        self.assertEqual(rate["interval_seconds"],1.295)
        for successes in (8,16):
            for _ in range(8):
                attempt()
            rate=attempt(True)
            self.assertEqual(rate["successes"],successes)
            self.assertEqual(rate["interval_seconds"],1.295)
        for _ in range(8):
            attempt()
        self.assertEqual(attempt(True)["interval_seconds"],1.3)

    def test_all_fixed_providers_share_the_same_429_backoff(self):
        instance=self.configure(enabled=False)["id"]
        for provider,host in twex.backend_rates.API_HOSTS.items():
            with self.subTest(provider=provider):
                self.assertEqual(rate_limits.configuration(self.db,provider)["automatic"]["first_retry_seconds"],1)
                for seconds in (1,10,20,40,80,160,300,300):
                    rate=rate_limits.limits(self.db,provider,self.now)
                    self.now=datetime.fromisoformat(rate["next_at"])
                    archive.live_attempt(self.db,provider,self.now,instance,track_window=False,lookup=True)
                    error=HTTPError("https://"+host,429,"limited",{},None)
                    rate_limits.observe(self.db,provider,self.now,instance,error)
                    self.assertEqual(error.backoff_seconds,seconds)
                    self.assertEqual(rate_limits.limits(self.db,provider,self.now)["pause_until"],
                                     archive.stamp(self.now+timedelta(seconds=seconds)))
                error=HTTPError("https://"+host,429,"limited",{"Retry-After":"900"},None)
                self.assertEqual(rate_limits.retry_delay(provider,error,self.now,9),900)

    def test_fx_lookup_probe_respects_cooldown_and_profile_gate(self):
        instance=self.configure(enabled=False)["id"]
        provider="twitter"
        archive.set_quota(self.db,provider,self.now,None,50,probe_minutes=17)
        self.assertTrue(archive.reserve(self.db,provider,self.now,instance,"lookup"))
        error=HTTPError("https://api.fxtwitter.com",429,"limited",{},None)
        rate_limits.observe(self.db,provider,self.now,instance,error,sample=pacing.Sample(.5,{"write_gap_ms":500}))
        self.assertEqual(error.backoff_seconds,1)
        self.assertEqual(rate_limits.live_gate(self.db,provider,self.now),archive.stamp(self.now+timedelta(seconds=1)))
        self.assertFalse(archive.reserve(self.db,provider,self.now,instance,"lookup"))
        rate=rate_limits.limits(self.db,provider,self.now)
        for _ in range(4):
            self.now=datetime.fromisoformat(rate["next_at"])
            self.assertTrue(archive.reserve(self.db,provider,self.now,instance,"lookup"))
            with pacing.request(self.state,provider,rate) as sample:
                twex.backend_rates.dispatched()
                twex.backend_rates.measured_write({"write_gap_ms":1000})
            rate_limits.observe(self.db,provider,self.now,instance,sample=sample)
            rate=rate_limits.limits(self.db,provider,self.now)
        self.assertEqual(rate["overrides"]["probe_minutes"],17)
        self.assertEqual(rate["spacing"]["working_seconds"],1)
        self.assertEqual(rate["spacing"]["rejected_seconds"],.5)
        self.assertAlmostEqual(rate["interval_seconds"],.625)
        spacing=rate["interval_seconds"]
        self.now+=timedelta(seconds=2)
        self.assertTrue(archive.reserve(self.db,provider,self.now,instance))
        profile,_=twitter_schedule.provider_timing(self.db,self.now,"twitter")
        lookup=rate_limits.live_gate(self.db,"twitter",self.now)
        self.assertEqual(lookup,archive.stamp(self.now+timedelta(seconds=spacing)))
        self.assertGreater(profile,lookup)

    def test_provider_hourly_cutoff_does_not_inflate_start_spacing(self):
        instance=self.configure(enabled=False)["id"]
        archive.set_quota(self.db,"pubmed",self.now,2,0)
        archive.live_attempt(self.db,"pubmed",self.now,instance,track_window=False)
        error=HTTPError("https://eutils.ncbi.nlm.nih.gov",429,"limited",{},None)
        rate_limits.observe(self.db,"pubmed",self.now,instance,error,
                            sample=pacing.Sample(.35,{"write_gap_ms":350}))
        rate=rate_limits.limits(self.db,"pubmed",self.now)
        self.assertEqual(rate["interval_seconds"],.7)
        self.assertEqual(rate["probe"]["throttles"],1)
        self.assertEqual(rate["next_at"],archive.stamp(self.now+timedelta(seconds=1)))
        self.now=datetime.fromisoformat(rate["next_at"])
        archive.live_attempt(self.db,"pubmed",self.now,instance,track_window=False)
        rate=rate_limits.limits(self.db,"pubmed",self.now)
        self.assertEqual((rate["attempts"], rate["reason"]),(2,"hourly_cutoff"))

    def test_spacing_policies_share_code_but_isolate_history(self):
        instance=self.configure(enabled=False)["id"]
        for provider,base in (("twitter",.5),("pubmed",.35),("reddit",0),("youtube",0)):
            with self.subTest(provider=provider):
                rate=rate_limits.limits(self.db,provider,self.now)
                self.assertIsNone(rate["automatic"]["probe_minutes"])
                self.assertEqual(rate["automatic"]["probe_window_minutes"],2)
                self.assertEqual(rate["interval_seconds"],base)
                self.assertIsNone(rate["spacing"])
                archive.live_attempt(self.db,provider,self.now,instance,track_window=False)
                error=HTTPError("https://example.org",429,"limited",{"Retry-After":"19"},None)
                rate_limits.observe(self.db,provider,self.now,instance,error,sample=pacing.Sample(base,{}))
                rate=rate_limits.limits(self.db,provider,self.now)
                self.assertEqual(rate["spacing"]["status"],"backoff")
                self.assertGreaterEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=19)))
                for _ in range(4):
                    self.now=datetime.fromisoformat(rate["next_at"])
                    archive.live_attempt(self.db,provider,self.now,instance,track_window=False)
                    rate_limits.observe(self.db,provider,self.now,instance)
                    rate=rate_limits.limits(self.db,provider,self.now)
                self.assertEqual(rate["spacing"]["status"],"testing" if base else "rechecking")
                self.assertGreaterEqual(rate["interval_seconds"],base)
                if not base:
                    self.assertEqual(rate["interval_seconds"],0)
                    for _ in range(4):
                        self.now+=timedelta(seconds=2)
                        rate_limits.observe(self.db,provider,self.now,instance,sample=pacing.Sample(0,{"dispatch_gap_ms":2000}))
                    self.assertEqual(rate_limits.limits(self.db,provider,self.now)["spacing"]["status"],"learned")
        self.assertIsNone(rate_limits.limits(self.db,"twexapi",self.now)["spacing"])
        self.assertNotIn("probe_minutes",rate_limits.configuration(self.db,"substack")["automatic"])

    def test_isolated_twex_throttles_revalidate_and_repeats_escalate(self):
        attempt=self.learned_mini()
        for gap in (1300,1516,1300):
            rate=attempt(True,gap=gap)
            self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=1)))
            self.assertEqual(rate["interval_seconds"],1.3)
            self.assertEqual(rate["spacing"]["status"],"rechecking")
            for _ in range(4):
                rate=attempt()
            self.assertEqual(rate["spacing"]["status"],"learned")
            self.assertEqual(rate["spacing"]["rejected_seconds"],1.295)
        rate=attempt(True,hint=13)
        self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=13)))
        attempt()
        rate=attempt(True)
        self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=10)))
        self.assertEqual(rate["interval_seconds"],1.44)
        rate=attempt(True)
        self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=20)))

    def test_twex_separated_rejections_do_not_accumulate_burst_penalties(self):
        attempt=self.learned_mini()
        for _ in range(3):
            rate=attempt(True)
            self.assertEqual(rate["interval_seconds"],1.3)
            self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=1)))
            attempt()
            attempt()
        attempt()
        self.assertEqual(attempt()["spacing"]["status"],"learned")

    def test_twex_rollback_keeps_its_recheck_through_unrelated_throttles(self):
        attempt=self.learned_mini()
        attempt(True)
        self.assertEqual(attempt(True)["interval_seconds"],1.44)
        attempt()
        attempt(True)
        self.assertEqual(attempt(True)["interval_seconds"],1.44)
        for _ in range(8):
            rate=attempt()
        self.assertEqual(rate["spacing"]["working_seconds"],1.3)
        # After a second clean confirmation window the next burst is
        # independent and still earns a recheck at the learned speed.
        for _ in range(4):
            attempt()
        attempt(True)
        attempt(True)
        for _ in range(8):
            rate=attempt()
        self.assertEqual(rate["spacing"]["working_seconds"],1.3)

    def test_twex_recurring_burst_leaves_room_for_jitter_then_retests(self):
        attempt=self.learned_mini()
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",probe_minutes=1)
        with self.db:
            state=rate_limits._state(self.db,"twexapi")
            state["spacing"]["working"]=[200,88,*range(66,59,-1)]
            rate_limits._record(self.db,"twexapi","reference-twitter",state)
        attempt(True)
        self.assertEqual(attempt(True)["interval_seconds"],1.305)
        for _ in range(8):
            rate=attempt()
        self.assertEqual(rate["interval_seconds"],1.3)
        attempt(True)
        rate=attempt(True)
        self.assertEqual(rate["spacing"],dict(status="learned",working_seconds=1.33,rejected_seconds=1.3))
        for _ in range(46):
            rate=attempt()
        # The manual minimum has elapsed, but four recent failures still
        # exceed the resume threshold. Wait for enough clean traffic.
        self.assertEqual(rate["interval_seconds"],1.33)
        for _ in range(48):
            rate=attempt()
            if rate["interval_seconds"] < 1.33:
                break
        self.assertEqual(rate["interval_seconds"],1.325)
        for _ in range(32):
            rate=attempt()
        self.assertEqual(rate["spacing"]["working_seconds"],1.325)
        self.assertAlmostEqual(rate["interval_seconds"],1.32)

    def test_twex_large_jump_into_fine_range_needs_a_full_sample(self):
        attempt=self.learned_mini()
        # A coarse step landed near the rejected bound. Four good reads
        # alone would make the next probe depend on an unproven fallback.
        with self.db:
            state=rate_limits._state(self.db,"twexapi")
            state["spacing"]=dict(hourly=3600,working=[200,50],rejected=0,probe=13)
            rate_limits._record(self.db,"twexapi","reference-twitter",state)
        for _ in range(4):
            rate=attempt()
        self.assertEqual(rate["interval_seconds"],1.065)
        self.assertEqual(rate["recovery_successes"],32)
        self.assertEqual(attempt(True)["interval_seconds"],1.25)

    def test_twex_intermediate_probe_with_nearby_fallback_can_advance(self):
        attempt=self.learned_mini()
        with self.db:
            state=rate_limits._state(self.db,"twexapi")
            state["spacing"]=dict(hourly=3600,working=[200,88],rejected=68,probe=73)
            rate_limits._record(self.db,"twexapi","reference-twitter",state)
        for _ in range(4):
            rate=attempt()
        self.assertEqual(rate["spacing"]["working_seconds"],1.365)
        self.assertAlmostEqual(rate["interval_seconds"],1.36)
        self.assertEqual(rate["recovery_successes"],32)

    def test_twex_fine_probe_does_not_learn_from_writer_delay(self):
        attempt=self.learned_mini()
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",probe_minutes=1)
        for _ in range(47):
            attempt()
        for _ in range(32):
            rate=attempt(gap=1390)
        self.assertEqual((rate["interval_seconds"],rate["successes"]),(1.295,0))
        for _ in range(32):
            rate=attempt(gap=1297)
        self.assertEqual(rate["spacing"]["working_seconds"],1.295)

    def test_twex_rechecks_displaced_speed_after_a_burst(self):
        attempt=self.learned_mini()
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",probe_minutes=8)
        for _ in range(3):
            for _ in range(32):
                attempt()
            attempt(True)
            self.assertEqual(attempt(True)["interval_seconds"],1.44)
            for _ in range(4):
                rate=attempt()
            self.assertEqual(rate["interval_seconds"],1.3)
            for _ in range(4):
                rate=attempt()
            self.assertEqual(rate["spacing"]["status"],"learned")
            self.assertEqual(rate["spacing"]["rejected_seconds"],1.295)
        for _ in range(32):
            attempt()
        attempt(True)
        attempt(True)
        for _ in range(4):
            attempt()
        # One random failure can also occur during a recheck. A second
        # rejection confirms that the previous speed is no longer safe.
        self.assertEqual(attempt(True)["interval_seconds"],1.3)
        attempt()
        rate=attempt(True)
        self.assertEqual(rate["spacing"]["rejected_seconds"],1.3)
        for _ in range(4):
            rate=attempt()
        self.assertGreater(rate["interval_seconds"],1.3)

    def test_twex_recurring_bursts_do_not_revisit_the_same_unsafe_speed(self):
        attempt=self.learned_mini()
        for _ in range(2):
            attempt(True)
            self.assertEqual(attempt(True)["interval_seconds"],1.44)
            for _ in range(8):
                rate=attempt()
        self.assertEqual(rate["spacing"]["rejected_seconds"],1.3)
        self.assertGreater(rate["interval_seconds"],1.3)

    def test_twex_late_retries_escalate_cooldown_without_rejecting_untried_spacing(self):
        attempt=self.learned_mini()
        attempt(True)
        attempt(True)
        rate=attempt(True,gap=11000)
        self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=20)))
        self.assertEqual(rate["interval_seconds"],1.44)
        self.assertEqual(rate["spacing"]["rejected_seconds"],1.3)
        for _ in range(8):
            rate=attempt()
        self.assertEqual(rate["spacing"]["working_seconds"],1.3)

    def test_twex_overlapping_responses_do_not_confirm_or_displace_a_recheck(self):
        attempt=self.learned_mini()
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",first_retry_seconds=4)
        rate=attempt(True)
        self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=4)))
        self.assertEqual(attempt(epoch=0)["successes"],0)
        rate=attempt(True,epoch=0,hint=17)
        self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=17)))
        self.assertEqual(rate["spacing"]["status"],"rechecking")
        self.assertEqual(rate["interval_seconds"],1.3)
        for _ in range(4):
            rate=attempt()
        self.assertEqual(rate["spacing"]["status"],"learned")

    def test_twex_retest_can_reach_but_never_exceed_the_plan(self):
        attempt=self.learned_mini(steps=1)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",probe_minutes=1)
        for _ in range(60):
            rate=attempt()
        self.assertEqual(rate["interval_seconds"],1)
        self.assertEqual(rate["spacing"]["status"],"testing")
        for _ in range(100):
            rate=attempt()
            self.assertEqual(rate["interval_seconds"],1)
        self.assertEqual(rate["spacing"],dict(status="learned",working_seconds=1,rejected_seconds=None))

    def test_twex_retests_after_sustained_demand_and_backs_off_failed_probes(self):
        attempt=self.learned_mini()
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",probe_minutes=1)
        self.now+=timedelta(hours=1)
        for _ in range(50):
            rate=attempt(gap=5000)
        self.assertEqual(rate["interval_seconds"],1.3)
        for _ in range(47):
            rate=attempt()
        self.assertEqual(rate["interval_seconds"],1.295)
        self.assertEqual(rate["spacing"]["status"],"testing")
        rate=attempt(True)
        self.assertEqual(rate["interval_seconds"],1.3)
        for _ in range(92):
            rate=attempt()
        self.assertEqual(rate["interval_seconds"],1.3)
        self.assertEqual(attempt()["interval_seconds"],1.295)
        for _ in range(32):
            rate=attempt()
        self.assertEqual(rate["spacing"]["working_seconds"],1.295)
        self.assertAlmostEqual(rate["interval_seconds"],1.275)
        self.assertIsNone(rate["spacing"]["rejected_seconds"])
        # Reopening the search must retain earlier working fallbacks.
        self.assertEqual(rate_limits._state(self.db,"twexapi")["spacing"]["working"],[200,88,60,59])

    def test_twex_tuning_limits_are_scoped_and_preserve_exact_overrides(self):
        self.configure(enabled=False)
        for key,maximum in (("first_retry_seconds",10),("probe_minutes",240),("probe_window_minutes",60),
                            ("probe_samples",512),("probe_resume_percent",100),("probe_pause_percent",100)):
            for provider,value in (("substack",1),("twexapi",0),("twexapi",maximum+1),("twexapi",True)):
                with self.assertRaises(ValueError):
                    archive.set_quota(self.db,provider,self.now,None,50,**{key:value})
        with self.assertRaisesRegex(ValueError,"lower error rate"):
            archive.set_quota(self.db,"twexapi",self.now,None,50,probe_resume_percent=8)
        archive.set_quota(self.db,"twexapi",self.now,None,50,first_retry_seconds=3,probe_minutes=39,
                          probe_window_minutes=7,probe_samples=55,probe_resume_percent=9,probe_pause_percent=13)
        twex.backend_rates._cache.pop(self.state,None)
        config=rate_limits.configuration(self.db,"twexapi")
        self.assertEqual(config["overrides"]["first_retry_seconds"],3)
        self.assertEqual(config["overrides"]["probe_minutes"],39)
        self.assertEqual(config["overrides"]["probe_window_minutes"],7)
        self.assertEqual(config["overrides"]["probe_samples"],55)
        self.assertEqual(config["overrides"]["probe_resume_percent"],9)
        self.assertEqual(config["overrides"]["probe_pause_percent"],13)
        self.assertEqual(config["automatic"]["first_retry_seconds"],1)
        self.assertIsNone(config["automatic"]["probe_minutes"])
        self.assertEqual(config["automatic"]["probe_window_minutes"],2)
        archive.set_quota(self.db,"twitter",self.now,None,50,first_retry_seconds=4)
        self.assertEqual(rate_limits.configuration(self.db,"twitter")["overrides"]["first_retry_seconds"],4)
        error=HTTPError("https://api.fxtwitter.com",429,"limited",{},None)
        rate_limits.observe(self.db,"twitter",self.now,None,error)
        self.assertEqual(error.backoff_seconds,4)
        self.assertEqual(rate_limits.configuration(self.db,"twexapi")["overrides"]["first_retry_seconds"],3)

    def test_twex_one_request_slot_can_overlap_archive_render(self):
        from docsrc.acquisition.backend_rates import MAX_WORKERS
        self.start_buffered_search(hybrid=False,width=1)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",concurrency=1)
        lookups=[]
        def read(url,*args,**kw):
            if url==twex.SEARCH:
                return json.dumps({"data":[tweet("42"),tweet("41")],"has_next_page":False}).encode()
            self.assertEqual(url,twex.THREAD)
            sid=kw["json_body"]["tweet_id"]
            lookups.append(sid)
            return json.dumps({"data":[tweet(sid)]}).encode()
        def start(provider):
            work=self.s.archives.run_step(LOCAL_OWNER,backend="twexapi",include_view=False)
            self.addCleanup(work.close)
            request=next(work)
            self.assertEqual(request.archive_checkpoint,provider)
            return work,request
        def finish(pair):
            with self.assertRaises(StopIteration):
                pair[0].send(pair[1].work())
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            self.assertTrue(self.background_step("twexapi"))
            self.now+=timedelta(seconds=2)
            first=start(True)
            # Prepare the next independent lookup during the first read.
            self.assertTrue(self.background_step("twexapi",MAX_WORKERS))
            self.now+=timedelta(seconds=2)
            self.assertFalse(self.background_step("twexapi",MAX_WORKERS))
            finish(first)
            rendering=start(False)
            # While rendering the first post, its sibling may use the free slot.
            self.assertTrue(self.background_step("twexapi",MAX_WORKERS))
            self.assertEqual(lookups,["42","41"])
            finish(rendering)
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            job=self.archive_slice("twexapi")
            self.assertEqual((job["counts"]["saved"],job["pending"]),(2,0))
            self.assertEqual(len(lookups),2)

    def test_concurrent_failures_reduce_workers_once(self):
        from contextlib import ExitStack
        from docsrc.acquisition import backend_rates
        for provider in ("twitter","twexapi"):
            def workers():
                return backend_rates.resolve(self.state,provider,dict(requests_per_hour=10800),{})["workers"]
            def read(fail):
                if fail:
                    raise HTTPError("https://fixture.invalid",503,"",{},None)
                return b"ok"
            def dispatch(fail):
                token=twex.network.isolated_read.set(lambda **kw:read(fail))
                try:
                    network_fetch("https://fixture.invalid/",100,"fixture.invalid")
                finally:
                    twex.network.isolated_read.reset(token)
            with ExitStack() as stack:
                for _ in range(5):
                    stack.enter_context(backend_rates.measure(self.state,provider,workers()))
                    try:
                        dispatch(True)
                    except HTTPError as exc:
                        backend_rates.failed(exc)
            self.assertEqual(workers()["automatic"],2)
            self.assertEqual(workers()["starts_60s"],5)
            self.assertEqual(workers()["recovery_cause"],503)
            self.assertEqual(workers()["recovery_remaining"],8)
            for _ in range(8):
                with backend_rates.measure(self.state,provider,workers()):
                    dispatch(False)
            self.assertEqual(workers()["recovery_remaining"],0)
            with self.assertRaises(HTTPError),backend_rates.measure(self.state,provider,workers()):
                dispatch(True)
            self.assertEqual(workers()["automatic"],1)

    def test_rolling_start_gaps_use_each_admission_and_only_completed_pairs(self):
        from docsrc.acquisition import backend_rates
        self.configure(enabled=False)
        with patch.object(backend_rates,"perf_counter",return_value=0.) as clock:
            for provider in backend_rates.API_HOSTS:
                with self.subTest(provider=provider):
                    def send(start,interval,end):
                        clock.return_value=start
                        with backend_rates.measure(self.state,provider,None,interval=interval):
                            backend_rates.dispatched()
                            clock.return_value=end
                    send(0,1.7,2.2)
                    send(3,1.7,3.6)
                    send(4.8,1.5,5)
                    # An admission without a dispatch contributes no start.
                    with backend_rates.measure(self.state,provider,None):
                        pass
                    timing=backend_rates.start_timing(self.state,provider,1.5)
                    self.assertEqual(timing,dict(starts=3,mean_ms=2400,longest_ms=3000,
                                                 excess_ms=1600,idle_excess_ms=1100))
                    clock.return_value=60
                    self.assertEqual(backend_rates.start_timing(self.state,provider,1.5),
                                     dict(starts=2,mean_ms=1800,longest_ms=55200,excess_ms=55300,idle_excess_ms=54800))
                    clock.return_value=64
                    self.assertEqual(backend_rates.start_timing(self.state,provider,1.5),
                                     dict(starts=1,longest_ms=59200,excess_ms=58000,idle_excess_ms=58000))
            view=self.s.list(LOCAL_OWNER)[0]
            for service in view["backend_telemetry"]:
                self.assertEqual(service["rate"]["start_timing"]["starts"],1)

    def test_idle_gap_entering_the_rate_window_counts_even_if_later_starts_are_on_time(self):
        from docsrc.acquisition import backend_rates
        self.learned_mini(steps=141)
        with patch.object(backend_rates,"perf_counter",return_value=0.) as clock:
            rate=rate_limits.limits(self.db,"twexapi",self.now)
            for start in [-5.35]+[15.82+i*1.705 for i in range(26)]:
                clock.return_value=start
                with pacing.request(self.state,"twexapi",rate):
                    backend_rates.dispatched()
                    clock.return_value+=1.17
            clock.return_value=60
            view=self.s.list(LOCAL_OWNER)[0]
            current=next(b["rate"] for b in view["backend_telemetry"] if b["id"]=="twexapi")
            self.assertEqual(current["workers"]["starts_60s"],26)
            timing=current["start_timing"]
            self.assertEqual(self.debug(view)["backends"]["twexapi"]["rate"]["start_timing"],timing)
            self.assertEqual(timing,dict(starts=26,mean_ms=1705,longest_ms=15820,
                                         excess_ms=15820,idle_excess_ms=15820))

    def test_start_window_is_independent_of_latency_samples(self):
        from docsrc.acquisition import backend_rates
        def rate():
            return twex._rates(self.state)
        with patch.object(backend_rates,"perf_counter",return_value=0.) as clock:
            for start in (0,10,20,30,40,50):
                clock.return_value=start
                with pacing.request(self.state,"twexapi",rate):
                    backend_rates.dispatched()
                    backend_rates.measured_latency(4.369)
            clock.return_value=80
            metrics=rate()["workers"]
            self.assertEqual((metrics["starts_60s"],metrics["starts_per_second"]),(3,.05))
            self.assertEqual((metrics["samples"],metrics["latency_ms"]),(6,4369))

    def test_archive_save_yields_only_for_a_nearby_available_start(self):
        from docsrc.acquisition import backend_rates
        self.learned_mini()
        for provider in backend_rates.ADAPTIVE:
            rate=rate_limits.limits(self.db,provider,self.now)
            interval=rate["interval_seconds"]
            def before(**kw):
                return backend_rates.before_save(self.state,provider,{**rate,**kw},interval/2)
            with patch.object(backend_rates,"perf_counter",return_value=0.) as clock:
                with pacing.request(self.state,provider,rate):
                    backend_rates.dispatched()
                    self.assertIsNone(before())
                    clock.return_value=.8*interval
                    self.assertIsNone(before(concurrency=1))
                    self.assertIsNone(before(blocked_until=archive.stamp(self.now+timedelta(seconds=1))))
                    wait=before()
                    self.assertIsNotNone(wait)
                clock.return_value=interval
                with pacing.request(self.state,provider,rate):
                    backend_rates.dispatched()
                self.assertTrue(wait())
                self.assertIsNone(before())
                # Another Save has just run across the next available slot.
                # Yield once instead of compounding its overrun.
                clock.return_value=2.1*interval
                late=before()
                self.assertIsNotNone(late)
                with pacing.request(self.state,provider,rate):
                    backend_rates.dispatched()
                self.assertTrue(late())
                # A stale start after an idle period cannot predict the next one.
                clock.return_value+=3*interval
                self.assertIsNone(before())

    def test_automatic_workers_cover_repeated_slow_responses(self):
        from docsrc.acquisition import backend_rates
        self.learned_mini()
        for provider in backend_rates.ADAPTIVE:
            def rate():
                return rate_limits.limits(self.db,provider,self.now)
            qps=rate()["workers"]["qps"]
            for i in range(32):
                with pacing.request(self.state,provider,rate):
                    backend_rates.dispatched()
                    backend_rates.measured_latency(3.4 if i in (1,30) else 1.1)
                if i==29:
                    self.assertEqual(rate()["workers"]["target"],2 if qps==1 else 3)
            self.assertEqual(rate()["workers"]["target"],4 if qps==1 else 7)
            # A single busy slot cannot grow an unsaturated pool.
            self.assertEqual(rate()["concurrency"],backend_rates.initial_width(qps))

    def test_worker_starts_exclude_cancelled_slots(self):
        from docsrc.acquisition import backend_rates
        def rate():
            return twex._rates(self.state)
        with self.assertRaises(rate_limits.Deferred),pacing.request(self.state,"twexapi",rate):
            raise rate_limits.Deferred("later")
        self.assertEqual(rate()["workers"]["starts_per_second"],0)

    def test_adaptive_workers_follow_demand_and_preserve_manual_limits(self):
        from docsrc.acquisition import backend_rates
        from docsrc.server.runtime import backend_workers
        from contextlib import ExitStack
        from contextvars import Context
        self.configure()
        for provider,hourly in [("twitter",7200),("twexapi",18000)]:
            self.assertIn(47,backend_workers(provider))
            archive.set_quota(self.db,provider,self.now,hourly,50,worker_ceiling=12)
            def rate():
                return rate_limits.limits(self.db,provider,self.now)
            def batch(delay):
                with ExitStack() as stack:
                    for _ in range(rate()["concurrency"]):
                        ctx=Context()
                        slot=pacing.request(self.state,provider,rate)
                        ctx.run(slot.__enter__)
                        ctx.run(backend_rates.dispatched)
                        stack.callback(ctx.run,slot.__exit__,None,None,None)
                    self.assertEqual(rate()["workers"]["active"],rate()["concurrency"])
                    clock.return_value+=delay
            with patch.object(backend_rates,"perf_counter",return_value=0.) as clock:
                start=rate()["concurrency"]
                batch(6)
                batch(6)
                self.assertGreater(rate()["concurrency"],start)
                for _ in range(10):
                    batch(6)
                self.assertEqual(rate()["concurrency"],12)
                self.assertEqual(rate()["workers"]["reason"],"resource_ceiling")
                self.assertEqual(rate()["workers"]["latency_ms"],6000)
                self.assertGreater(rate()["workers"]["starts_per_second"],0)
                self.assertEqual(rate()["workers"]["active"],0)
                for status in (503,429):
                    before=rate()["concurrency"]
                    with self.assertRaises(HTTPError),pacing.request(self.state,provider,rate):
                        backend_rates.dispatched()
                        raise HTTPError("https://fixture.invalid",status,"",{},None)
                    if status==429:
                        self.assertEqual(rate()["concurrency"],before)
                        self.assertEqual(rate()["workers"]["recovery_cause"],503)
                    else:
                        self.assertLess(rate()["concurrency"],before)
                for _ in range(24):
                    batch(.1)
                self.assertLess(rate()["concurrency"],start)
                self.assertTrue(rate()["start_spacing"])  # single automatic slot still uses start-to-start pacing
                archive.set_quota(self.db,provider,self.now,hourly,50,concurrency=16,worker_ceiling=4)
                backend_rates._cache.clear()
                batch(4)
                self.assertEqual(rate()["concurrency"],16)
                self.assertEqual(rate()["workers"]["reason"],"manual")
                self.assertEqual(rate()["workers"]["ceiling"],4)
                clock.return_value+=61
                self.assertEqual(rate()["workers"]["starts_per_second"],0)

    def test_adaptive_uses_transport_duration_and_handles_fallback_once(self):
        from docsrc.acquisition import backend_rates
        self.configure()
        twex._update(self.state,tier="basic")
        def rate():
            return rate_limits.limits(self.db,"twexapi",self.now)
        with patch.object(backend_rates,"perf_counter",return_value=10.) as clock:
            for _ in range(8):
                with pacing.request(self.state,"twexapi",rate):
                    with pacing.request(self.state,"twexapi",rate):
                        backend_rates.dispatched()
                        backend_rates.measured_latency(2)
                        clock.return_value+=5
            # Slow but serial demand should not cause expansion.
            self.assertEqual(rate()["concurrency"],8)
            metrics=rate()["workers"]
            self.assertEqual((metrics["samples"],metrics["latency_ms"],metrics["target"]),(8,2000,12))
            self.assertEqual(metrics["starts_per_second"],round(8/60,3))
            for status,expected in ((404,8),(503,4)):
                with pacing.request(self.state,"twexapi",rate):
                    backend_rates.dispatched()
                    backend_rates.failed(HTTPError("https://fixture.invalid",status,"",{},None))
                self.assertEqual(rate()["concurrency"],expected)
                self.assertEqual(rate()["workers"]["samples"],8)
            clock.return_value+=301
            self.assertEqual(rate()["workers"]["samples"],0)
            self.assertEqual(rate()["concurrency"],8)

    def test_balance_changes_pacing_without_resetting_usage(self):
        self.configure()
        self.assertTrue(archive.reserve(self.db,"twexapi",self.now))
        def balance(tier,rpm,field="tier"):
            data={field:tier,"rate_limit_per_minute":rpm,"credits":10000}
            with patch.object(twex.network,"fetch",return_value=json.dumps({"data":data}).encode()):
                self.balance_check()
            return archive.quota_view(self.db,"twexapi",self.now)
        faster=balance("Standard",6000)
        self.assertEqual(faster["requests_per_hour"],18000)
        self.assertEqual(faster["archive_limit"],1800)
        self.assertEqual(faster["available_at"],archive.stamp(self.now+timedelta(seconds=.2)))
        self.assertEqual(faster["rate"]["concurrency"],8)
        self.assertEqual(faster["rate"]["endpoints"],{"search":7200})
        self.assertEqual(faster["live_attempts"],1)
        self.assertEqual(faster["archive_attempts"],1)
        mini=balance("Mini","60","plan")
        self.assertEqual(mini["requests_per_hour"],3600)
        self.assertEqual(mini["rate"]["concurrency"],2)
        self.assertEqual(mini["rate"]["endpoints"]["search"],720)
        self.assertEqual(mini["rate"]["automatic"]["reported_per_minute"],60)
        lower=balance("Business",120)
        self.assertEqual(lower["requests_per_hour"],7200)
        self.assertEqual(lower["rate"]["concurrency"],3)
        self.assertEqual(lower["rate"]["endpoints"]["search"],7200)
        self.assertEqual(balance("unknown",6000)["requests_per_hour"],720)
        self.assertEqual(archive.quota(self.db,"twitter",self.now)["requests_per_hour"],7200)

    def test_plan_selection_survives_balance_and_restart(self):
        from docsrc.acquisition import backend_rates
        self.configure()
        for provider,plan in [("twitter","mini"),("twexapi","invalid")]:
            with self.assertRaises(ValueError):
                archive.set_quota(self.db,provider,self.now,None,50,plan=plan)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",worker_ceiling=12)
        for data in (800000,{"credits":700000,"tier":"standard"},600000):
            with patch.object(twex.network,"fetch",return_value=json.dumps({"data":data}).encode()):
                self.balance_check()
            backend_rates._cache.pop(self.state,None)
            backend_rates._loads.pop((self.state,"twexapi"),None)
            twex.usage._cache.pop(self.state,None)
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            r=archive.quota_view(self.db,"twexapi",self.now)["rate"]
            self.assertEqual(r["overrides"]["plan"],"mini")
            self.assertIsNone(r["overrides"]["concurrency"])
            self.assertEqual(r["workers"]["ceiling"],12)
            self.assertEqual((r["requests_per_hour"],r["endpoints"]["search"]),(3600,720))
            self.assertEqual(twex._rates(self.state)["interval_seconds"],1)
        for plan in ("business","scale"):
            archive.set_quota(self.db,"twexapi",self.now,None,50,plan=plan,concurrency=6)
            r=twex._rates(self.state)
            self.assertEqual((r["overrides"]["plan"],r["concurrency"]),(plan,6))
        archive.set_quota(self.db,"twexapi",self.now,None,50)
        self.assertNotIn("plan",twex._rates(self.state)["overrides"])
        self.assertEqual(twex._rates(self.state)["interval_seconds"],5)

    def test_manual_limits_survive_restart_and_reset_under_cooldown(self):
        from docsrc.acquisition import backend_rates
        item=self.configure()
        archive.set_quota(self.db,"twexapi",self.now,36000,20,concurrency=3,endpoints={"search":3600})
        twex._update(self.state,tier="lite")
        backend_rates._cache.pop(self.state,None)
        twex.usage._cache.pop(self.state,None)
        rate=rate_limits.limits(self.db,"twexapi",self.now)
        self.assertEqual((rate["configured_per_hour"],rate["interval_seconds"],rate["concurrency"]),(36000,.1,3))
        self.assertEqual(rate["endpoints"],{"search":3600})
        self.assertEqual(twex._rates(self.state)["interval_seconds"],.1)
        self.assertTrue(archive.reserve(self.db,"twexapi",self.now))
        error=HTTPError(twex.PAGE,429,"limited",{"Retry-After":"180"},None)
        rate_limits.observe(self.db,"twexapi",self.now,item["id"],error)
        view=archive.set_quota(self.db,"twexapi",self.now,None,20)
        self.assertEqual(view["archive_attempts"],1)
        self.assertEqual(view["requests_per_hour"],10800)
        rate=rate_limits.limits(self.db,"twexapi",self.now)
        self.assertEqual(rate["endpoints"],{"search":1800})
        self.assertEqual(rate["blocked_until"],archive.stamp(self.now+timedelta(seconds=180)))
        self.assertEqual(rate["effective_per_hour"],0)
        self.assertEqual(rate["level"],1)
        for args in [dict(concurrency=65),dict(endpoints={"bad":100}),dict(endpoints={"search":0})]:
            with self.assertRaises(ValueError):
                archive.set_quota(self.db,"twexapi",self.now,None,20,**args)

    def test_search_reservation_allows_regular_traffic_and_repacing(self):
        item=self.configure(enabled=False)
        twex._update(self.state,tier="standard")
        self.assertTrue(archive.reserve(self.db,"twexapi",self.now,item["id"],"search"))
        self.now+=timedelta(seconds=.21)
        self.assertFalse(archive.reserve(self.db,"twexapi",self.now,item["id"],"search"))
        self.assertTrue(archive.reserve(self.db,"twexapi",self.now,item["id"]))
        self.now+=timedelta(seconds=.21)
        gate=archive.quota_view(self.db,"twexapi",self.now,endpoint="search")
        self.assertEqual(gate["available_at"],archive.stamp(NOW+timedelta(seconds=.5)))
        self.assertEqual(gate["archive_attempts"],2)
        twex._update(self.state,tier="business")
        self.assertTrue(archive.reserve(self.db,"twexapi",self.now,item["id"],"search"))

    def background_step(self,backend,index=0):
        from docsrc.core.io_steps import run_inline
        from docsrc.server.runtime import backend_steps
        with patch.object(self.s,"_view",wraps=self.s._view) as view:
            result=run_inline(backend_steps(self.s,LOCAL_OWNER,backend,index,lambda work:work()),provider_reads=True)
        self.assertEqual(view.call_count,0)
        return result

    def test_background_live_poll_updates_status_without_building_views(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            admission_default="auto_save",settings={"backend":"fxtwitter","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        reader=Scheduler(self.s.library,live_polls=self.s.live_polls,clock=lambda:self.now)
        self.now+=timedelta(minutes=10)
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.assertTrue(self.background_step("twitter"))
        view=reader.list(LOCAL_OWNER)[0]
        author=view["authors"][0]
        self.assertEqual(author["intake_progress"]["settled"],1)
        self.assertEqual(view["acceptance"]["accepted"],1)
        self.assertEqual(author["last_completed_end"],archive.stamp(self.now))
        self.assertFalse(self.background_step("twitter"))
        self.now=datetime.fromisoformat(author["due_at"])+timedelta(seconds=1)
        def fail(*args):
            raise OSError("offline")
        self.s.get=fail
        self.assertTrue(self.background_step("twitter"))
        failed=reader.list(LOCAL_OWNER)[0]["authors"][0]
        self.assertEqual(failed["failure_count"],1)
        self.assertEqual(failed["last_completed_end"],author["last_completed_end"])
        self.assertEqual(failed["intake_progress"],author["intake_progress"])

    def test_background_archive_resumes_and_updates_status_without_building_views(self):
        from docsrc.acquisition.backend_rates import MAX_WORKERS
        self.start_buffered_search(hybrid=False,width=2)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            return json.dumps({"data":[tweet(str(43-len(cursors)))],"has_next_page":True,
                               "next_cursor":"next"+str(len(cursors))}).encode()
        with patch.object(twex.network,"fetch",read):
            job=self.archive_slice("twexapi")
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            reader=Scheduler(self.s.library,live_polls=self.s.live_polls,clock=lambda:self.now)
            self.now+=timedelta(seconds=6)
            self.assertTrue(self.background_step("twexapi",MAX_WORKERS))
            queued=reader.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual((queued["job_id"],queued["queued_pages"]),(job["job_id"],1))
            for _ in range(3):
                self.now+=timedelta(seconds=2)
                self.assertTrue(self.background_step("twexapi"))
        author=reader.list(LOCAL_OWNER)[0]["authors"][0]
        self.assertEqual(cursors,[None,"next1"])
        self.assertEqual(self.calls.count(twex.THREAD),1)
        self.assertEqual(author["archive"]["counts"]["saved"],1)
        self.assertEqual(author["archive"]["pending"],0)
        self.assertEqual(author["intake_progress"]["settled"],1)

    def test_mini_transport_spacing_after_delayed_reservations(self):
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        def advance(delay):
            clock.return_value+=delay
        starts=[]
        def read(**kw):
            starts.append(clock.return_value)
            advance(.05)
            return b"ok"
        token=twex.network.isolated_read.set(read)
        self.addCleanup(twex.network.isolated_read.reset,token)
        with patch.object(pacing.time,"monotonic",return_value=0.) as clock, patch.object(pacing,"sleep",advance), \
                patch.object(twex.backend_rates,"perf_counter",side_effect=lambda:clock.return_value):
            for url,delay in [(twex.SEARCH,.8),(twex.THREAD,0),(twex.SEARCH,0)]:
                with pacing.request(self.state,"twexapi",lambda:twex._rates(self.state),endpoint=twex.endpoint_group(url)):
                    advance(delay)  # writer work between slot admission and submission
                    before=clock.return_value
                    network_fetch(url,100,twex.HOST)
                    twex.backend_rates.measured_latency(clock.return_value-before)
            self.assertEqual(twex._rates(self.state)["workers"]["latency_ms"],50)
        self.assertAlmostEqual(starts[1]-starts[0],1)
        self.assertAlmostEqual(starts[2]-starts[0],5)

    def test_late_search_dispatch_keeps_the_next_slot_free_for_lookups(self):
        item=self.configure(enabled=False)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        def reserve(endpoint=None):
            return archive.reserve(self.db,"twexapi",self.now,item["id"],endpoint)
        with patch.object(pacing.time,"monotonic",return_value=10.) as clock:
            self.assertTrue(reserve("search"))
            with pacing.request(self.state,"twexapi",lambda:twex._rates(self.state),endpoint="search"):
                clock.return_value+=2
                with twex.backend_rates.transport():
                    pass
            # Five seconds since reservation, only three since dispatch.
            self.now+=timedelta(seconds=5)
            clock.return_value+=3
            view=self.s.list(LOCAL_OWNER)[0]
            rate=next(b["rate"] for b in view["backend_telemetry"] if b["id"]=="twexapi")
            self.assertEqual(rate["endpoint_next_at"]["search"],archive.stamp(self.now+timedelta(seconds=2)))
            self.assertFalse(reserve("search"))
            self.assertTrue(reserve())
            self.now+=timedelta(seconds=2)
            clock.return_value+=2
            self.assertTrue(reserve("search"))

    def test_search_throttle_reports_dispatch_spacing_and_gate(self):
        from docsrc.acquisition.provider_read import ProviderReads
        self.start_buffered_search()
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        calls=[]
        def read(request,seconds):
            calls.append(request["url"])
            if len(calls)>1:
                raise HTTPError(twex.SEARCH,429,"",{"Retry-After":"34"},None)
            return json.dumps({"data":[tweet("82")],"has_next_page":True,"next_cursor":"more"}).encode()
        with patch.object(twex.network,"fetch",network_fetch),patch.object(ProviderReads,"_read",side_effect=read), \
                patch.object(pacing.time,"monotonic",return_value=pacing.time.monotonic()+10) as clock:
            self.archive_slice("twexapi")
            clock.return_value+=5.125
            job=self.archive_slice("twexapi")
        self.assertEqual(calls,[twex.SEARCH,twex.SEARCH])
        self.assertEqual(job["throughput"]["requests"],2)
        self.assertEqual(job["throughput"]["peak_60s"],1)
        record=json.loads(self.s._row(self.stalled["id"])["counts"])["http_failures"][-1]
        self.assertEqual((record["dispatch_gap_ms"],record["search_gap_ms"]),(5125,5125))
        service=next(b for b in self.s.list(LOCAL_OWNER)[0]["backend_telemetry"] if b["id"]=="twexapi")
        self.assertEqual(service["rate"]["reason"],"cooldown")
        self.assertEqual(service["rate"]["endpoint_next_at"]["search"],service["next_at"])
        self.assertEqual(service["next_at"],archive.stamp(self.now+timedelta(seconds=34)))

    def test_live_and_archive_inflight_across_status_readers(self):
        from contextlib import ExitStack
        from contextvars import Context
        self.start_buffered_search()
        item=self.stalled
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        reader=Scheduler(self.s.library,live_polls=self.s.live_polls,clock=lambda:self.now)
        def status():
            source=reader.list(LOCAL_OWNER)[0]["authors"][0]
            return source["live_requests"],source["archive"]["throughput"]
        def start(origin):
            run=self.s.live_polls.start("reference",item["generation"],"twitter","https://x.com/fixture",origin)
            self.addCleanup(run.finish,"complete")
            if origin=="archive":
                run.archive_job=item["authors"][0]["archive"]["job_id"]
            return run
        def check(live,archive):
            current,history=status()
            self.assertEqual(current["in_flight"],live)
            self.assertEqual(history["in_flight"],archive)
        with ExitStack() as stack:
            for origin,provider in [("archive","twexapi"),("archive","twexapi"),("manual","twitter")]:
                run=start(origin)
                ctx=Context()
                slot=pacing.request(self.state,provider,lambda: rate_limits.limits(self.db,provider,self.now),
                                    activity=run.transport)
                ctx.run(slot.__enter__)
                stack.callback(ctx.run,slot.__exit__,None,None,None)
                transport=twex.backend_rates.transport()
                ctx.run(transport.__enter__)
                stack.callback(ctx.run,transport.__exit__,None,None,None)
            check({"twitter":1},{"twexapi":2})
        check({},{})
        self.assertEqual(status()[1]["peak_60s"],2)
        self.now+=timedelta(seconds=61)
        self.assertEqual(status()[1]["peak_60s"],0)

    def test_shared_endpoint_spacing_across_requests(self):
        rate={"interval_seconds":.1,"concurrency":2,"endpoints":{"search":3600}}
        with patch.object(pacing.time,"monotonic",side_effect=[0,0,.2,.2,.3,1,1]), patch.object(pacing,"sleep") as wait:
            for endpoint in ("search",None,"search"):
                with pacing.request(self.state,"example",rate,endpoint=endpoint):
                    pass
            wait.assert_called_once_with(.7)

    def test_zero_and_top_up(self):
        self.configure("fxtwitter","twexapi")
        self.balance=0
        with patch.object(self.s,"get",return_value=page()) as free:
            self.assertTrue(self.poll()["twexapi"]["exhausted"])
            self.assertEqual(free.call_count,2)
            self.assertTrue(free.call_args.args[0].endswith("/profile/Fixture"))
            self.assertEqual(self.calls,[twex.BALANCE])
            self.balance=100
            twex.usage._cache.clear()  # simulate restarting the service
            self.assertTrue(self.poll()["twexapi"]["exhausted"])
            self.assertEqual(self.calls,[twex.BALANCE])
            self.assertEqual(self.balance_check()["credits"],100)
            self.assertFalse(self.poll()["twexapi"]["exhausted"])
            self.assertIn(twex.PAGE,self.calls)

    def test_daily_check_is_shared_restart_safe_and_respects_rate_limits(self):
        self.configure()
        self.balance=0
        self.balance_check()
        self.now+=timedelta(hours=23)
        twex.usage._cache.clear()
        self.s.run_due(LOCAL_OWNER)
        self.assertEqual(self.calls,[twex.BALANCE])
        self.now+=timedelta(hours=1)
        with patch.object(twex.network,"fetch",side_effect=HTTPError(twex.BALANCE,429,"",{},None)) as failed:
            self.s.run_due(LOCAL_OWNER)
            self.s.run_due(LOCAL_OWNER)
            failed.assert_called_once()
        self.assertTrue(twex.status(self.state)["exhausted"])
        self.assertIn("rate limit",twex.status(self.state)["check_error"])
        with self.assertRaises(archive.Conflict):
            self.balance_check()
        self.now+=timedelta(days=1)
        self.balance=250
        self.s.run_due(LOCAL_OWNER)
        self.assertEqual(self.calls,[twex.BALANCE,twex.BALANCE])
        self.assertFalse(twex.status(self.state)["exhausted"])
        self.assertNotIn("check_error",twex.status(self.state))

    def test_estimates_alternatives_and_rolling_expiration(self):
        self.configure()
        self.balance_check()
        twex.usage.record(self.state,"live","page",20)
        twex.usage.record(self.state,"history","lookup")
        twex.usage.record(self.state,"adaptive","page",10)
        twex.usage.record(self.state,"adaptive","free",10)
        twex.usage.record(self.state,"history","search",3)
        self.now+=timedelta(days=2)
        twex.usage._cache.clear()
        info=twex.usage.summary(self.state)["forecast"]
        self.assertEqual(info["remaining"],300)
        self.assertEqual(info["days"],dict(paid_live=3,adaptive=12,live=4,combined=3))
        self.assertEqual((info["pages"],info["pages_with_lookups"],info["lookups"],info["search_results"]),(4,3,60,20))
        self.now+=timedelta(days=6)
        self.assertIsNone(twex.usage.summary(self.state)["forecast"]["days"]["combined"])
        twex.clear_status(self.state)
        self.assertEqual(twex.usage.summary(self.state),{})

    def test_partial_backfill_repairs_legacy_gap_and_preserves_cursor(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=180,admission_default="auto_save",settings={"backend":"twexapi","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        first=NOW-timedelta(days=2)
        second=NOW-timedelta(days=4)
        self.balance=0
        self.s.get=lambda *_:page(node(42,date=first),bottom="more")
        source=self.poll()["authors"][0]
        window=source["window_summary"]
        self.assertEqual(source["verify_since"],archive.stamp(first))
        self.assertEqual(source["verify_until"],window["end"])
        self.assertLess(window["begin"],source["verify_since"])

        # Simulate a pre-upgrade source, including its opaque continuation.
        key="https://x.com/fixture"
        def root():
            return json.loads(self.db.execute("SELECT counts FROM connector_runtime WHERE instance_id=?",
                                             (item["id"],)).fetchone()[0])
        old=root()
        member=old["author_schedule"][key]
        member["verify_since"]=window["begin"]
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(json.dumps(old),item["id"]))
        def failure(url,*_):
            raise HTTPError(url,503,"Unavailable",{},None)
        self.s=Scheduler(self.s.library,get=failure,clock=lambda:self.now)
        restored=self.s.list(LOCAL_OWNER)[0]["authors"][0]
        self.assertEqual(restored["verify_since"],archive.stamp(first))
        self.now+=timedelta(hours=1)
        failed=self.s.poll(LOCAL_OWNER,item["id"])["authors"][0]
        self.assertTrue(failed["error_code"])
        saved=root()["author_schedule"][key]
        self.assertEqual(saved["verify_since"],archive.stamp(first))
        self.assertEqual(saved["cursor"],member["cursor"])
        self.assertIsNone(saved["last_completed_end"])
        self.s.get=lambda *_:page(node(41,date=second),bottom="more2")
        self.now+=timedelta(hours=1)
        continued=self.poll()["authors"][0]
        self.assertEqual(continued["verify_since"],archive.stamp(second))
        self.assertEqual(continued["verify_until"],window["end"])
        self.assertNotIn(twex.SEARCH,self.calls)

    def test_legacy_repair_needs_an_open_backfill_and_reliable_progress(self):
        window={"initial_backfill":True,"begin":"01","end":"30","pages":2}
        state={"window_begin":"01","window_end":"30","counts":{"window":window},
               "verify_since":"01","verify_until":"30","verify_open":True}
        twitter_schedule.repair_backfill(state,20)
        self.assertEqual(state["verify_since"],"01")  # Undated pages are ambiguous.
        window["reached_at"]="20"
        completed=dict(state,window_begin=None,last_completed_end="30")
        twitter_schedule.repair_backfill(completed,20)
        self.assertEqual(completed["verify_since"],"01")
        twitter_schedule.recovered_range(state,"21","24",20)
        twitter_schedule.repair_backfill(state,20)
        twitter_schedule.repair_backfill(state,20)
        self.assertEqual((state["verify_since"],state["verify_until"]),("20","21"))
        self.assertEqual(state["verify_remaining"],[("24","30")])
        state["counts"]["window"]=dict(window,pages=0,reached_at=None)
        twitter_schedule.repair_backfill(state,20)
        self.assertNotIn("verify_since",state)

    def test_backfill_gaps_preserve_verified_and_recovered_segments(self):
        from docsrc.connectors.twitter import TwitterSettings
        config=TwitterSettings(backend="twexapi",accounts=[{"author_url":"https://x.com/Fixture"}])
        state={}
        window={"initial_backfill":True,"begin":"01","end":"30","reached_at":"25"}
        twitter_schedule.note_fallback(state,window,config,failed=True)
        self.assertNotIn("verify_since",state)
        # Twex covered 25..30. Only the next, settled FX page needs checking.
        window["reached_at"]="20"
        twitter_schedule.note_fallback(state,window,config,previous="25",continuation=True)
        self.assertEqual((state["verify_since"],state["verify_until"]),("20","25"))
        twitter_schedule.recovered_range(state,"21","23",20)
        window["reached_at"]="15"
        twitter_schedule.note_fallback(state,window,config,previous="20",continuation=True)
        self.assertEqual((state["verify_since"],state["verify_until"]),("15","21"))
        self.assertEqual(state["verify_remaining"],[("23","25")])
        # At the end of FX pagination, ordinary Twex pagination will cover
        # the historical tail and revisit any partial FX pages.
        twitter_schedule.note_fallback(state,window,config,previous="15")
        self.assertNotIn("verify_since",state)
        self.assertEqual(state["history_retry"]["begin"],"01")

    def initial_outage(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=180,admission_default="auto_save",settings={"backend":"twexapi","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        self.balance=0
        self.s.get=lambda *_:page()

    def legacy_terminal(self,live=False):
        self.initial_outage()
        original=self.poll()["authors"][0]
        if live:
            self.poll()
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        state=root["author_schedule"]["https://x.com/fixture"]
        state.pop("history_retry")
        state.pop("backfill_end")
        state.update(verify_since=original["window_summary"]["begin"],verify_until=state["last_completed_end"],
                     verify_open=True,verify_due=True)
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
        self.balance=500
        self.balance_check()
        return original

    def test_legacy_terminal_uses_profile_pages_and_keeps_live_watermark(self):
        original=self.legacy_terminal()
        restored=self.s.list(LOCAL_OWNER)[0]["authors"][0]
        self.assertIsNone(restored["verify_since"])
        self.assertEqual(restored["history_retry"]["end"],original["last_completed_end"])
        fresh=self.poll()["authors"][0]
        self.assertGreater(fresh["last_completed_end"],original["last_completed_end"])
        pages=[]
        def read(url,*args,**kw):
            self.assertEqual(url,twex.PAGE)
            pages.append(kw["json_body"].get("next_cursor"))
            return json.dumps({"data":[dict(tweet(str(50+len(pages))),
                created_at=(NOW-timedelta(days=len(pages)*70)).isoformat())],
                "has_next_page":len(pages)==1,"next_cursor":"private-older" if len(pages)==1 else None}).encode()
        with patch.object(twex.network,"fetch",read):
            self.now+=timedelta(seconds=15)
            first=self.s.poll(LOCAL_OWNER,"reference-twitter")["authors"][0]
            self.assertEqual(first["history_retry"]["pages"],1)
            self.assertNotIn("private-older",str(first))
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            self.now+=timedelta(seconds=15)
            second=self.s.poll(LOCAL_OWNER,"reference-twitter")["authors"][0]
        self.assertEqual(pages,[None,"private-older"])
        self.assertNotIn("history_retry",second)
        self.assertEqual(second["last_completed_end"],fresh["last_completed_end"])
        self.assertEqual(second["counts"]["saved"],1)

    def test_legacy_search_in_progress_cannot_continue_into_backfill(self):
        self.legacy_terminal(live=True)
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        member=root["author_schedule"]["https://x.com/fixture"]
        member.update(window_begin=member["verify_since"],window_end=member["verify_until"])
        cursor=json.loads(member["cursor"])
        cursor.update(pages=1,cursor=twex.PREFIX+"old-search",seen=["0"*64])
        member["cursor"]=json.dumps(cursor)
        member["counts"]["window"].update(reconcile=True,begin=member["window_begin"])
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        fresh=self.poll()["authors"][0]
        self.assertNotIn(twex.SEARCH,self.calls)
        self.assertIn("history_retry",fresh)
        self.assertEqual(fresh["verify_since"],archive.stamp(NOW))

    def test_history_retry_preserves_position_across_exhaustion_and_expiry(self):
        self.legacy_terminal()
        fresh=self.poll()["authors"][0]
        with patch.object(twex.network,"fetch",return_value=json.dumps({"data":[tweet()],
                "has_next_page":True,"next_cursor":"save-me"}).encode()):
            self.now+=timedelta(seconds=15)
            self.s.poll(LOCAL_OWNER,"reference-twitter")
        for code in (402,410):
            with patch.object(twex.network,"fetch",side_effect=HTTPError(twex.PAGE,code,"",{},None)) as get:
                self.now+=timedelta(seconds=45)
                failed=self.s.poll(LOCAL_OWNER,"reference-twitter")["authors"][0]
            self.assertEqual(get.call_args.kwargs["json_body"]["next_cursor"],"save-me")
            self.assertEqual(failed["last_completed_end"],fresh["last_completed_end"])
            self.assertIsNone(failed["window_begin"])
            self.assertIn("history_retry",failed)
            if code==402:
                self.balance_check()
            self.now+=timedelta(hours=1)
            fresh=self.poll()["authors"][0]
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":false}') as get:
            finished=self.poll()["authors"][0]
        self.assertEqual(get.call_args.args[0],twex.PAGE)
        self.assertNotIn("next_cursor",get.call_args.kwargs["json_body"])
        self.assertIn("history_shortfall",finished)
        self.assertNotIn("history_retry",finished)
        self.assertIsNone(finished["verify_since"])

    def test_legacy_terminal_preserves_later_live_gap(self):
        self.legacy_terminal(live=True)
        fresh=self.poll()["authors"][0]
        self.assertEqual(fresh["verify_since"],archive.stamp(NOW))
        self.assertLess(fresh["verify_until"],fresh["last_completed_end"])
        def read(url,*args,**kw):
            self.assertEqual(url,twex.SEARCH)
            self.assertIn("since_time:"+str(int(NOW.timestamp())),kw["json_body"]["searchTerms"][0])
            return b'{"data":[],"has_next_page":false}'
        with patch.object(twex.network,"fetch",read):
            repaired=self.poll()["authors"][0]
        self.assertIsNone(repaired["verify_since"])
        self.assertIn("history_retry",repaired)
        self.assertNotIn("history_retry",self.poll()["authors"][0])

    def test_repeated_backfill_parks_cursor_without_stopping_live(self):
        self.initial_outage()
        self.balance=10000
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            more=len(cursors) in (1,2,5)
            return json.dumps({"data":[dict(tweet(),full_text="RT @other: forwarded")],
                               "has_next_page":more,"next_cursor":f"private-{len(cursors)}"}).encode()
        with patch.object(twex.network,"fetch",read):
            self.poll()
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            item=self.poll()
            retry=item["authors"][0]["history_retry"]
            self.assertTrue(retry["replay_pause"])
            self.assertTrue(retry["blocked"])
            self.assertNotIn("private-",str(item))
            live=self.poll()["authors"][0]
            self.assertTrue(live["last_completed_end"])
            self.assertTrue(live["history_retry"]["blocked"])
            self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_resume_backfill",
                                    item["revision"],item["generation"],None,None)
            self.poll()
            self.poll()
            self.poll()
        self.assertEqual(cursors,[None,"private-1",None,None,"private-1","private-5"])

    def test_free_replay_pause_and_live_poll_exclusion(self):
        item=self.configure(backend="fxtwitter")
        self.s.get=lambda *_:page(dict(node(42),text="RT @other: forwarded"),bottom="free1")
        self.poll()
        self.s.get=lambda *_:page(dict(node(42),text="RT @other: forwarded"),bottom="free2")
        self.assertTrue(self.poll()["authors"][0]["history_retry"]["blocked"])
        self.s.get=lambda *_:page(dict(node(42),text="RT @other: forwarded"),bottom="live")
        self.assertEqual(self.poll()["coverage"],"continuation")
        self.s.get=lambda *_:page(dict(node(42),text="RT @other: forwarded"),bottom="live2")
        self.assertEqual(self.poll()["coverage"],"continuation")
        self.s.get=lambda *_:page()
        self.poll()
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_resume_backfill",
                                item["revision"],item["generation"],None,None)
        self.poll()
        self.assertNotIn("history_retry",self.poll()["authors"][0])

    def test_dated_archive_default_with_fx_live_and_threads(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={
            "backend":"fxtwitter","hybrid_threads":True,"accounts":[{"author_url":"https://x.com/Fixture",
            "media":"none","initial_archive":{}}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.assertEqual(item["authors"][0]["archive"]["options"]["method"],"search")
        joined=archive.stamp(NOW-timedelta(days=1,hours=1))
        def fx(url,*_):
            self.calls.append(url)
            if "/statuses" in url:
                return page(node(70,date=NOW+timedelta(minutes=5)))
            if "/2/profile/" in url:
                return json.dumps({"code":200,"user":{"screen_name":"Fixture","joined":joined}}).encode()
            sid=url.split("/")[-1].split("?")[0]
            return json.dumps({"code":200,"status":node(sid),"thread":[node(sid)]}).encode()
        self.s.get=fx
        self.poll()
        self.calls.clear()
        queries=[]
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            body=kw["json_body"]
            queries.append(body)
            first=len(queries)==1
            rows=[tweet()] if first else []
            return json.dumps({"data":rows,"has_next_page":first,"next_cursor":"dated" if first else None}).encode()
        with patch.object(twex.network,"fetch",read):
            for _ in range(25):
                job=self.archive_slice()
                if job["status"]!="running":
                    break
                self.s=Scheduler(self.s.library,get=fx,clock=lambda:self.now)
                if len(queries)==1 and job["pending"] and not any("/statuses" in c for c in self.calls):
                    self.poll()
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["counts"]["saved"],1)
        self.assertEqual(job["searched_to"],joined)
        self.assertEqual(job["search"]["empty_ends"],2)
        self.assertEqual([q.get("next_cursor") for q in queries],[None,"dated","dated",None,None])
        self.assertTrue(all("-filter:retweets" in q["searchTerms"][0] for q in queries))
        self.assertNotIn(twex.PAGE,self.calls)
        self.assertNotIn(twex.THREAD,self.calls)
        self.assertTrue(any("/statuses" in url for url in self.calls))
        self.assertTrue(any("/2/thread/42" in url for url in self.calls),self.calls)
        self.assertEqual([(s["kind"],s["evidence"]) for s in self.timeline(item)["segments"] if s.get("evidence")],
                         [("archive","twexapi"),("live","fxtwitter")])
        self.assertEqual(self.s.list(LOCAL_OWNER)[0]["authors"][0]["effective_backend"],"twitter")
        # The newer live discovery awaiting review can't supersede this archived save.
        self.assertEqual(datetime.fromisoformat(self.timeline(item)["latest_saved_published_at"]),NOW-timedelta(hours=1))

    def test_dated_archive_recovers_existing_author_from_saved_record(self):
        item=self.configure()
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        joined=NOW-timedelta(days=1000)
        post=tweet()
        post["user"]["id"]=str((int(joined.timestamp()*1000)-1288834974657)<<22)
        def read(url,*args,**kwargs):
            if url==twex.PAGE:
                return json.dumps({"data":[post],"has_next_page":False}).encode()
            return self.read(url,*args,**kwargs)
        with patch.object(twex.network,"fetch",read):
            self.poll()
        self.calls.clear()
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
            item["revision"],item["generation"],None,None,archive_options={"method":"search"})
        job=self.archive_slice()
        self.assertEqual(job["account_joined"],archive.stamp(joined),job)
        self.assertTrue(job["join_estimated"])
        self.assertEqual(self.archive_slice()["search"]["begin"],archive.stamp(joined))
        self.assertEqual(self.calls,[])

    def test_dated_archive_reuses_poll_date_after_restart(self):
        item=self.configure()
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        post=tweet()
        joined=NOW-timedelta(days=1000)
        post["user"].update(joined="unknown",created_at_timestamp=int(joined.timestamp()*1000))
        def read(url,*args,**kwargs):
            if url==twex.PAGE:
                return json.dumps({"data":[post],"has_next_page":False}).encode()
            return self.read(url,*args,**kwargs)
        with patch.object(twex.network,"fetch",read):
            source=self.poll()["authors"][0]
        self.assertEqual(source["account_joined"],archive.stamp(joined))
        self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
        self.calls.clear()
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
            item["revision"],item["generation"],None,None,archive_options={"method":"search"})
        self.assertEqual(self.archive_slice()["search"]["begin"],archive.stamp(joined))
        self.assertEqual(self.calls,[])

    def test_dated_archive_missing_date_allows_manual_scope(self):
        job=self.stalled_archive()
        item=self.stalled
        def update(**options):
            return self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_update",
                item["revision"],item["generation"],job["revision"],job["job_id"],
                archive_options={"method":"search",**options})["authors"][0]["archive"]
        job=update()
        self.stalled_control(job,"archive_resume")
        job=self.archive_slice()
        self.assertEqual(job["status"],"paused",job)
        self.assertIn("Back to a date",job["last_error"]["detail"])
        with self.assertRaises(CoreError):
            update(begin=archive.stamp(NOW-timedelta(days=1)))
        start=archive.stamp(NOW-timedelta(days=30))
        job=update(begin=start)
        self.assertEqual(job["status"],"paused")
        self.stalled_control(job,"archive_resume")
        resumed=self.archive_slice()
        self.assertEqual(resumed["search"]["begin"],start)
        self.assertEqual(resumed["pages"],304)

    def test_dated_archive_resume_with_newly_available_profile(self):
        job=self.stalled_archive()
        item=self.stalled
        def control(action,options):
            return self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture",action,
                item["revision"],item["generation"],job["revision"],job["job_id"],
                archive_options=options)["authors"][0]["archive"]
        job=control("archive_update",{"method":"search"})
        self.stalled_control(job,"archive_resume")
        job=self.archive_slice()
        self.assertEqual(job["status"],"paused")
        self.calls.clear()
        start=archive.stamp(NOW-timedelta(days=40))
        with self.assertRaises(CoreError):
            control("archive_resume",{"joined_at":start,"normal_processing":True})
        control("archive_resume",{"joined_at":start})
        resumed=self.archive_slice()
        self.assertEqual(resumed["search"]["begin"],start)
        self.assertEqual(self.calls,[])

    def timeline(self,item):
        source=item["authors"][0]
        return author_timeline(self.s,LOCAL_OWNER,"reference",generation=item["generation"],
                               source_ref=source["source_ref"],started_at=source["monitoring_started_at"])

    def test_ladder_dates_saved_post_by_publication(self):
        item=self.configure()
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        ladder=self.timeline(self.poll())
        self.assertEqual(datetime.fromisoformat(ladder["latest_saved_published_at"]),NOW-timedelta(hours=1))
        self.assertEqual(sum(row["posts"] for row in ladder["segments"]),1)

    def test_coverage_disjoint_scans_and_partial_repair(self):
        def t(hour):
            return (NOW+timedelta(hours=hour)).isoformat()
        state=dict(created_at=t(0),counts={"window":None},coverage_intervals={})
        for a,b in [(0,1),(1,3),(6,8),(7,9)]:
            twitter_coverage.settle_window(state,dict(begin=t(a),end=t(b)))
        twitter_coverage.settle_window(state,dict(begin=t(3),end=t(6),sample_limited=True))
        self.assertEqual(len(state["coverage_intervals"]["live"]),2)
        def gaps():
            return [(s["begin"],s["end"]) for s in _segments(state,{},{})[1] if s["kind"]=="gap"]
        self.assertEqual(gaps(),[(t(3),t(6))])
        twitter_coverage.record(state,"recovered",t(4),t(5))
        self.assertEqual(gaps(),[(t(3),t(4)),(t(5),t(6))])
        twitter_coverage.record(state,"recovered",t(3),t(6))
        self.assertEqual(gaps(),[])
        self.assertEqual(len(state["coverage_intervals"]["recovered"]),1)

    def test_coverage_provider_boundaries_and_rechecks(self):
        def t(hour):
            return (NOW+timedelta(hours=hour)).isoformat()
        state=dict(created_at=t(0),counts={"window":None},coverage_intervals={})
        for a,b,provider in [(0,3,"twitter"),(2,4,"twexapi"),(3,5,"twitter"),(5,6,"mixed")]:
            twitter_coverage.settle_window(state,dict(begin=t(a),end=t(b),backend=provider))
        twitter_coverage.settle_window(state,dict(begin=t(0),end=t(6),spot_check=True,sample_limited=True))
        twitter_coverage.record(state,"recovered",t(0),t(1))
        rows=_segments(state,{},{})[1]
        self.assertEqual([(r["begin"],r["end"],r["evidence"]) for r in rows[1:-1]],[
            (t(0),t(1),"twexapi"),(t(1),t(2),"fxtwitter"),(t(2),t(4),"twexapi"),
            (t(4),t(5),"fxtwitter"),(t(5),t(6),"unknown")])

    def test_coverage_upgrade_existing_merged_intervals_once(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"twexapi","accounts":[{"author_url":"https://x.com/Fixture","media":"none"}]}))
        def t(hour):
            return archive.stamp(NOW+timedelta(hours=hour))
        def run(a,b,host,number=1,cursor=None,next_id=None):
            page=dict(number=number,window_begin=t(a),window_end=t(b),request_cursor_id=cursor,next_cursor_id=next_id)
            return dict(source="https://x.com/fixture",started_at=t(b),outcome="complete",
                        coverage="continuation" if next_id else "provider_window",
                        steps=[dict(phase="discovery",workload="live"),dict(phase="timeline",status=200,host=host,timeline=page),
                               dict(phase="thread",status=200,host=twex.FX)])
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        member=root["author_schedule"]["https://x.com/fixture"]
        member.pop("coverage_providers_seeded")
        member.update(last_completed_end=t(6),last_timeline_backend="twexapi",
                      coverage_intervals={"live":[[t(0),t(6)]],"recovered":[[t(-2),t(-1)]]})
        member["counts"]["window"]=dict(begin=t(5),end=t(6),pages=1,backend="twitter")
        root["live_polls"]=[run(4,5,twex.HOST,2,"a"),run(4,5,twex.HOST,next_id="a"),run(3,4,twex.FX),
                            run(2,3,twex.HOST,2,"missing"),dict(run(1,2,twex.HOST),outcome="failed"),
                            dict(run(0,1,twex.FX),source="https://x.com/other")]
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        for _ in range(2):
            recover_interrupted_polls(self.db)
            rows=self.timeline(item)["segments"]
            self.assertEqual([(archive.stamp(datetime.fromisoformat(r["begin"])),r["evidence"]) for r in rows if r.get("evidence")],
                [(t(-2),"twexapi"),(t(0),"unknown"),(t(3),"fxtwitter"),(t(4),"twexapi"),(t(5),"fxtwitter")])
            with self.db:
                self.db.execute("UPDATE connector_runtime SET counts=json_remove(counts,'$.live_polls')")
        self.assertEqual(self.calls,[])

    def test_coverage_archive_listing_ignores_lookup_backend(self):
        def t(n):
            return (NOW-timedelta(days=n)).isoformat()
        state=dict(created_at=t(0),counts={"window":None},coverage_intervals={})
        job=dict(anchor=t(0),oldest_at=t(2),last_backend="fxtwitter",
                 last_page=dict(returned=3,estimated_credits=15,oldest_eligible=t(2),request_cursor_id=None))
        twitter_coverage.settle_archive(state,job)
        job.update(oldest_at=t(4),last_backend="twexapi",last_page=dict(returned=4,oldest_eligible=t(4),
                   listing_backend="fxtwitter",listing_end=t(2),request_cursor_id="next"))
        twitter_coverage.settle_archive(state,job)
        self.assertEqual([r["evidence"] for r in _segments(state,{},{})[1][1:-1]],["fxtwitter","twexapi"])

    def test_coverage_uses_only_settled_windows_and_matching_recoveries(self):
        def t(n):
            return (NOW-timedelta(days=n)).isoformat()
        state=dict(created_at=t(0),counts={"window":None},history_shortfall={"begin":t(6),"end":t(2)})
        run=dict(begin=t(5),end=t(4),status="completed",include_replies=True)
        job=dict(anchor=t(0),recovery_history=[run,dict(run,begin=t(6),skipped_failed=1),
            dict(run,end=t(2),include_replies=False),dict(run,end=t(2),status="cancelled")],
            search={"end":t(0)},oldest_at=t(3),searched_to=t(2),pending=4)
        twitter_coverage.reconstruct(state,job)
        rows=_segments(state,job,{})[1]
        self.assertEqual([(r.get("method",r["kind"]),r["begin"],r["end"]) for r in rows[1:-1]],[
            ("unverified",t(6),t(5)),("recovered",t(5),t(4)),("unverified",t(4),t(2)),("search",t(2),t(0))])
        self.assertFalse(twitter_coverage.settle_archive(state,dict(anchor=t(0),pending=1,oldest_at=t(7))))

    def test_coverage_import_and_retention_across_restart(self):
        item=self.start_range()
        self.complete_range()
        def recovered():
            return [r for r in self.timeline(item)["segments"] if r["kind"]=="recovered"]
        self.assertEqual(recovered(),[dict(begin=self.params["begin"],end=self.params["end"],posts=1,
                                           kind="recovered",evidence="twexapi")])
        key='$.author_schedule."https://x.com/fixture".coverage_intervals'
        before=list(self.calls)
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=json_remove(counts,?)",(key,))
        recover_interrupted_polls(self.db)
        imported=recovered()
        self.assertEqual(imported[0]["posts"],1)
        with self.db:
            self.db.execute("UPDATE connector_archives SET state=json_remove(state,'$.recovery_history')")
        recover_interrupted_polls(self.db)
        self.assertEqual(recovered(),imported)
        self.assertEqual(self.calls,before)

    def test_coverage_import_parked_handoff_and_live_exceptions(self):
        def t(day):
            return (NOW+timedelta(days=day)).isoformat()
        state=dict(created_at=t(0),counts={"window":None},last_completed_end=t(5),
                   verify_since=t(1),verify_until=t(2),verify_remaining=[[t(3),t(4)]])
        job=dict(recovery={"begin":t(-20),"end":t(-10)},status="running")
        parked=dict(anchor=t(0),searched_to=t(-9),search={"end":t(-3)},has_profile_cursor=True)
        twitter_coverage.reconstruct(state,job,parked)
        rows=_segments(state,{},{})[1]
        self.assertEqual([r.get("method",r["kind"]) for r in rows],[
            "earlier","search","pagination","inferred","unverified","inferred","unverified","inferred","pending"])
        self.assertEqual([r["begin"] for r in rows if r.get("handoff")],[t(-3)])
        self.assertEqual([r.get("evidence") for r in rows[1:4]],["twexapi","unknown","inferred"])

    def test_archive_ladder_uses_method_cutoff_and_preserves_recovery(self):
        head=NOW.isoformat()
        checkpoint=(NOW-timedelta(days=6)).isoformat()
        recovery=dict(begin=(NOW-timedelta(days=8)).isoformat(),end=(NOW-timedelta(days=7)).isoformat(),status="completed")
        state=dict(created_at=head,counts={"window":None},backfill_range={
            "begin":(NOW-timedelta(days=180)).isoformat(),"end":head,"reached_at":checkpoint})
        reached=(NOW-timedelta(days=27)).isoformat()
        target=dict(started_at=head,searched_to=reached,resumed_from=checkpoint,
                    search={"end":(NOW-timedelta(days=6)+timedelta(seconds=1)).isoformat()})
        job=dict(**target,recovery_history=[recovery])
        edges,rows,_,_=_segments(state,job,{})
        self.assertEqual([t.isoformat() for t in edges],[reached,recovery["begin"],recovery["end"],checkpoint,head])
        self.assertEqual([r.get("method",r["kind"]) for r in rows],
                         ["earlier","search","recovered","search","pagination","pending"])
        self.assertEqual([r["begin"] for r in rows if r.get("handoff")],[checkpoint])
        # The same history stays visible while a new manual recovery runs.
        active=dict(recovery={"begin":head},recovery_history=[recovery])
        self.assertEqual(_segments(state,active,target)[1],rows)
        # A stale checkpoint inside one method doesn't imply a handoff.
        target["search"]["end"]=head
        target["options"]={"begin":state["backfill_range"]["begin"]}
        _,rows,_,_=_segments(state,target,{})
        self.assertEqual([r.get("method",r["kind"]) for r in rows],["earlier","unexplored","search","pending"])
        self.assertFalse(any(r.get("handoff") for r in rows))

    def test_switch_stalled_archive_to_search_keeps_checkpoint(self):
        job=self.stalled_archive(normal=True)
        item=self.stalled
        end=job["search_before"]
        begin=archive.stamp(NOW-timedelta(days=10))
        job=self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_update",
            item["revision"],item["generation"],job["revision"],job["job_id"],
            archive_options={"method":"search","joined_at":begin})["authors"][0]["archive"]
        self.assertEqual(job["status"],"paused")
        self.assertFalse(job["replay_pause"])
        self.stalled_control(job,"archive_resume")
        queries=[]
        def read(url,*args,**kw):
            if url==twex.BALANCE:
                return self.read(url,*args,**kw)
            self.assertEqual(url,twex.SEARCH)
            queries.append(kw["json_body"])
            return json.dumps({"data":[dict(tweet(),created_at=begin)],"has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",read):
            for _ in range(12):
                self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
                result=self.archive_slice()
                if result["status"]!="running":
                    break
        self.assertEqual(result["status"],"completed",result)
        self.assertEqual(result["job_id"],job["job_id"])
        self.assertEqual(result["pages"],305)
        self.assertEqual(result["search"]["end"],end)
        self.assertEqual(result["searched_to"],begin)
        self.assertEqual(result["counts"]["staged"],1)
        self.assertEqual(len(queries),1)
        self.assertNotIn("next_cursor",queries[0])
        self.assertIn("until_time:"+str(int((NOW-timedelta(days=9)).timestamp())),queries[0]["searchTerms"][0])
        state=json.loads(self.s.archives.row(item["id"],"https://x.com/fixture")["state"])
        self.assertEqual(state["profile_cursors"],{"twexapi":"twexapi:drifted","twitter":"free"})
        ladder=self.timeline(item)
        self.assertIsNone(ladder["latest_saved_published_at"])  # Staging isn't a save.
        rows=[s for s in ladder["segments"] if s["kind"]=="archive"]
        self.assertEqual([r["method"] for r in rows],["search","pagination"])
        self.assertTrue(rows[1]["handoff"])
        self.assertEqual(rows[0]["posts"],1)

    def test_dated_archive_runs_while_fx_live_request_is_outstanding(self):
        self.dated_archive_during_live(hybrid=False)

    def test_dated_buffer_fills_during_same_author_live_request(self):
        self.dated_archive_during_live(hybrid=True)

    def dated_archive_during_live(self,*,hybrid):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={
            "backend":"fxtwitter","hybrid_threads":hybrid,"archive_buffer_pages":3,"accounts":[{"author_url":"https://x.com/Fixture",
            "include_thread":hybrid,"initial_archive":{"begin":archive.stamp(NOW-timedelta(days=1))}}]}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.now+=timedelta(minutes=30)
        live=self.s.poll_steps(LOCAL_OWNER,item["id"])
        try:
            request=next(live)
            self.archive_slice("twexapi")
            self.archive_slice("twexapi")
            pages=[json.dumps({"data":[tweet(str(i))],"has_next_page":hybrid,"next_cursor":"more"+str(i)
                                if hybrid else None}).encode() for i in range(42,45)]
            with patch.object(twex.network,"fetch",side_effect=pages) as paid:
                job=self.archive_slice("twexapi")
                if hybrid:
                    for _ in range(3):
                        job=self.archive_slice("twexapi")
                    self.assertEqual(job["queued_pages"],2)
                    self.assertEqual(paid.call_count,3)
                self.assertEqual(paid.call_args.args[0],twex.SEARCH)
            self.assertEqual(job["pending"],1,job)
            self.assertEqual(job["counts"]["saved"],0)
            self.assertNotIn(twex.PAGE,self.calls)
            self.assertIn("twexapi",self.s.list(LOCAL_OWNER)[0])
            with self.assertRaises(StopIteration):
                while True:
                    request=live.send(request.work())
        finally:
            live.close()

    def start_buffered_search(self,*,days=3,width=3,normal=False,hybrid=True):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",admission_default="stage",settings={
            "backend":"fxtwitter","hybrid_threads":hybrid,"archive_buffer_pages":width,
            "accounts":[{"author_url":"https://x.com/Fixture","enabled":False,"media":"none",
                         "initial_archive":{"method":"search","normal_processing":normal,
                         "begin":archive.stamp(NOW-timedelta(days=days))}}]}))
        self.stalled=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.archive_slice("twexapi")  # establish the exact first window
        self.archive_slice("twexapi")  # balance

    def test_slow_dated_search_uses_x_json_timeout_and_retries_the_same_window(self):
        from docsrc.acquisition import network, provider_read
        clock=self.enterContext(patch.object(pacing,"time"))
        clock.monotonic.side_effect=lambda:(self.now-NOW).total_seconds()
        self.start_buffered_search(hybrid=False)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        requests=[]
        def read(request,seconds):
            self.assertEqual(request["url"],twex.SEARCH)
            requests.append(request["json_body"])
            # Four unresponsive attempts, then a slow but valid search.
            # Simulate waiting for headers inside the isolated transport.
            latency=20 if len(requests)<=4 else 9
            self.now+=timedelta(seconds=min(request["timeout"],latency))
            if latency>min(request["timeout"],seconds):
                raise network.NetworkFailure("response header timeout")
            return json.dumps({"data":[tweet()],"has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",network_fetch),patch.object(provider_read.ProviderReads,"_read",side_effect=read):
            for delay in (30,60,120,240):
                job=self.archive_slice("twexapi")
                self.assertEqual(job["last_error"]["code"],"network_timeout")
                self.assertEqual(job["wait"]["reason"],"archive_retry")
                self.assertEqual(job["pages"],0)
                self.assertEqual(job["pending"],0)
                due=datetime.fromisoformat(job["due_at"])
                self.assertEqual(due-self.now,timedelta(seconds=delay))
                self.now=due-timedelta(seconds=45)
            job=self.archive_slice("twexapi")
        self.assertEqual(len(requests),5)
        self.assertTrue(all(body==requests[0] for body in requests))
        self.assertIsNone(job["last_error"])
        self.assertEqual((job["pages"],job["pending"]),(1,1))
        self.assertIsNone(rate_limits.limits(self.db,"twexapi",self.now)["pause_until"])

    def test_dated_buffer_replay_stops_search_but_manual_pause_stops_all_work(self):
        self.start_buffered_search()
        requests=[]
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            requests.append(kw["json_body"])
            posts=[dict(tweet(str(100+i)),created_at=(NOW-timedelta(hours=1,minutes=i)).isoformat()) for i in range(17)]
            return json.dumps({"data":posts,"has_next_page":True,"next_cursor":"private-continuation"}).encode()
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            paused=self.archive_slice("twexapi")
            self.assertEqual(paused["status"],"running")
            self.assertEqual(paused["search_buffer"]["state"],"pagination_paused")
            self.assertEqual(paused["pending"],17)
            self.assertEqual(paused["pages"],1)
            self.assertEqual(paused["queued_pages"],0)
            self.assertEqual(paused["replay_pause"],paused["last_page"]["signature"])
            replay=paused["replay_page"]
            self.assertTrue(replay["matches_previous"] and replay["lookahead"])
            self.assertEqual(replay["request_cursor_id"],paused["last_page"]["next_cursor_id"])
            self.assertEqual(replay["number"],2)
            self.assertNotIn("private-continuation",json.dumps(paused))
            self.assertEqual(paused["search"]["estimated_credits"],510)
            self.archive_slice("twexapi")
            self.assertEqual(len(requests),2)
            held=self.stalled_control(paused,"archive_pause")
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            for backend in ("twitter","twexapi",None):
                job=self.archive_slice(backend)
                self.assertEqual(job["status"],"paused")
            self.assertEqual(job["pending"],17)
            self.assertEqual(len(requests),2)
            job=self.stalled_control(held,"archive_resume")
            self.assertEqual(job["pagination_pause"],paused["pagination_pause"])
            self.assertEqual(job["replay_page"],replay)
            self.assertEqual(job["search_buffer"]["state"],"pagination_paused")

    def test_dated_buffer_replay_survives_inflight_lookup_and_repeated_retry(self):
        self.start_buffered_search()
        requests=[]
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            requests.append(kw["json_body"])
            # The third page repeats the first with a different continuation.
            hours=2 if len(requests)==2 else 1
            row=dict(tweet(str(79+hours)),created_at=(NOW-timedelta(hours=hours)).isoformat())
            return json.dumps({"data":[row],"has_next_page":True,
                               "next_cursor":f"opaque-{len(requests)}"}).encode()
        def thread(url,*_):
            sid=url.split("/")[-1].split("?")[0]
            post=node(sid,date=NOW-timedelta(hours=int(sid)-79))
            return json.dumps({"code":200,"status":post,"thread":[post]}).encode()
        self.s.get=thread
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            self.archive_slice("twitter")
            self.now+=timedelta(seconds=45)
            active=self.s.archives.run_step(LOCAL_OWNER,backend="twitter")
            try:
                request=next(active)
                self.archive_slice("twexapi")
                paused=self.archive_slice("twexapi")
                self.assertEqual(paused["status"],"running")
                self.assertEqual(paused["queued_items"],1)
                self.assertEqual(paused["replay_page"]["number"],3)
                self.assertTrue(paused["replay_page"]["lookahead"])
                self.now+=timedelta(seconds=2)
                with self.assertRaises(StopIteration):
                    active.send(request.work())
            finally:
                active.close()
            job=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual(job["replay_page"],paused["replay_page"])
            self.assertEqual(job["pagination_pause"],paused["pagination_pause"])
            self.assertEqual(job["search"]["estimated_credits"],45)
            self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
            for _ in range(20):
                job=self.archive_slice()
                if len(requests)==4:break
            self.assertEqual([q.get("next_cursor") for q in requests],[None,"opaque-1","opaque-2",None])
            self.assertEqual(requests[3]["searchTerms"],[requests[2]["searchTerms"][0].replace(
                str(int(NOW.timestamp())),str(int((NOW-timedelta(hours=2)).timestamp())+1))])
            self.assertEqual(job["status"],"paused")
            self.assertEqual(job["replay_pause"],paused["replay_pause"])
            self.assertEqual((job["pages"],job["pending"],job["queued_pages"]),(2,0,0))
            self.assertEqual(job["counts"]["saved"],2)
            self.assertEqual(job["search"]["estimated_credits"],60)
            self.assertIsNone(job["searched_to"])
            self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
            self.assertEqual(self.archive_slice()["status"],"paused")
            self.assertEqual(len(requests),4)
            self.stalled_control(job,"archive_resume")
            for _ in range(3):
                job=self.archive_slice()
                if job["status"]=="paused":break
            self.assertEqual(requests[3:], [requests[3],requests[3]])
            self.assertEqual(job["status"],"paused")

    def test_dated_buffer_old_pause_drains_then_narrows_and_reuses_boundary_second(self):
        self.start_buffered_search(days=2,normal=True)
        requests,lookups=[],[]
        hours={"80":1,"81":2,"82":2,"83":3,"84":26}
        def read(url,*args,**kw):
            self.assertEqual(url,twex.SEARCH)
            requests.append(kw["json_body"])
            ids=[["80"],["81"],["80"],["81","82","83"],["84"]][len(requests)-1]
            rows=[dict(tweet(sid),created_at=(NOW-timedelta(hours=hours[sid])).isoformat()) for sid in ids]
            return json.dumps({"data":rows,"has_next_page":len(requests)<=3,
                               "next_cursor":"private-"+str(len(requests))}).encode()
        def thread(url,*_):
            sid=url.split("/")[-1].split("?")[0]
            lookups.append(sid)
            post=node(sid,date=NOW-timedelta(hours=hours[sid]))
            return json.dumps({"code":200,"status":post,"thread":[post]}).encode()
        with patch.object(twex.network,"fetch",read):
            for _ in range(3):
                self.archive_slice("twexapi")
            # Simulate a previous release, including the missing replay_page.
            with self.db:
                self.db.execute("""UPDATE connector_archives SET status='paused',
                    state=json_remove(state,'$.pagination_pause','$.replay_page')""")
            self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
            job=self.archive_slice()
            self.assertEqual(job["search_buffer"]["state"],"pagination_paused")
            self.assertEqual(job["search_buffer"]["used"],2)
            self.assertEqual(job["pending"]+job["queued_items"],2)
            self.assertEqual(job["pagination_pause"]["retry_until"],(NOW-timedelta(hours=2)+timedelta(seconds=1)).isoformat())
            for _ in range(16):
                job=self.archive_slice()
                self.assertEqual(len(requests),3)
                if job["narrowed_search"]:break
            self.assertEqual(lookups,["80","81"])
            self.assertEqual(job["counts"]["staged"],2)
            self.assertIsNone(job["searched_to"])
            self.assertFalse(job["has_cursor"])
            self.assertNotIn("private-",json.dumps(job))
            self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
            for _ in range(30):
                job=self.archive_slice()
                if job["status"]!="running":break
            self.assertEqual(job["status"],"completed",job.get("last_error"))
            self.assertEqual([r.get("next_cursor") for r in requests],[None,"private-1","private-2",None,None])
            self.assertEqual(requests[3]["searchTerms"],[requests[0]["searchTerms"][0].replace(
                str(int(NOW.timestamp())),str(int((NOW-timedelta(hours=2)).timestamp())+1))])
            self.assertIn("until_time:"+str(int((NOW-timedelta(days=1)).timestamp())),requests[4]["searchTerms"][0])
            self.assertEqual(lookups,list(hours))
            self.assertEqual(job["counts"]["staged"],5)
            self.assertEqual(job["counts"]["existing"],1)
            self.assertEqual(job["search"]["estimated_credits"],105)
            self.assertEqual(job["searched_to"],archive.stamp(NOW-timedelta(days=2)))

    def test_dated_buffer_looping_cursor_retains_new_posts_and_narrows_while_progressing(self):
        self.start_buffered_search(days=1)
        requests=[]
        def read(url,*args,**kw):
            self.assertEqual(url,twex.SEARCH)
            requests.append(kw["json_body"])
            i=len(requests)
            row=dict(tweet(str(80+i)),created_at=(NOW-timedelta(hours=min(i,5))).isoformat())
            return json.dumps({"data":[row],"has_next_page":True,"next_cursor":"same"}).encode()
        def thread(url,*_):
            sid=url.split("/")[-1].split("?")[0]
            post=node(sid,date=NOW-timedelta(hours=min(int(sid)-80,5)))
            return json.dumps({"code":200,"status":post,"thread":[post]}).encode()
        self.s.get=thread
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            job=self.archive_slice("twexapi")
            self.assertEqual(job["replay_pause"],"cursor_loop")
            self.assertEqual((job["pending"],job["queued_items"]),(1,1))
            for _ in range(32):
                job=self.archive_slice()
                if job["status"]=="paused":break
            self.assertEqual(job["status"],"paused")
            self.assertEqual(job["counts"]["saved"],8)
            self.assertEqual(job["search"]["estimated_credits"],120)
            self.assertEqual([r.get("next_cursor") for r in requests],[None,"same"]*4)
            self.assertEqual(job["replay_pause"],"cursor_loop")
            self.assertIsNone(job["pagination_pause"]["retry_until"])
            self.assertIsNone(job["searched_to"])

    def test_dated_buffer_replay_wont_narrow_out_of_order_results(self):
        self.start_buffered_search(days=1)
        rows=[dict(tweet(str(80+i)),created_at=(NOW-timedelta(hours=i)).isoformat()) for i in (23,1)]
        with patch.object(twex.network,"fetch",return_value=json.dumps(
                {"data":rows,"has_next_page":True,"next_cursor":"repeated"}).encode()):
            self.archive_slice("twexapi")
            job=self.archive_slice("twexapi")
        self.assertEqual(job["status"],"running")
        self.assertIsNone(job["pagination_pause"]["retry_until"])
        self.assertTrue(job["has_cursor"])

    def test_dated_buffer_advances_cursor_and_window_during_lookup_then_restarts(self):
        self.start_buffered_search(normal=True)
        requests,lookups=[],[]
        dates={"80":1,"81":2,"82":27,"83":51}
        def read(url,*args,**kw):
            if url==twex.BALANCE:
                return self.read(url,*args,**kw)
            self.assertEqual(url,twex.SEARCH)
            requests.append(kw["json_body"])
            sid=str(79+len(requests))
            row=dict(tweet(sid),created_at=(NOW-timedelta(hours=dates[sid])).isoformat())
            return json.dumps({"data":[row],"has_next_page":sid=="80",
                               "next_cursor":"first-day" if sid=="80" else None}).encode()
        def thread(url,*_):
            sid=url.split("/")[-1].split("?")[0]
            lookups.append(sid)
            post=node(sid,date=NOW-timedelta(hours=dates[sid]))
            return json.dumps({"code":200,"status":post,"thread":[post]}).encode()
        def state():
            return json.loads(self.db.execute("SELECT state FROM connector_archives").fetchone()[0])
        self.s.get=thread
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            self.archive_slice("twitter")  # produce the lookup plan
            self.now+=timedelta(seconds=45)
            active=self.s.archives.run_step(LOCAL_OWNER,backend="twitter")
            try:
                request=next(active)
                for _ in range(3):
                    job=self.archive_slice("twexapi")
                self.assertEqual(job["search_buffer"]["state"],"full",job)
                self.assertEqual([q.get("next_cursor") for q in requests],[None,"first-day",None])
                self.assertEqual(requests[0]["searchTerms"],requests[1]["searchTerms"])
                self.assertNotEqual(requests[0]["searchTerms"],requests[2]["searchTerms"])
                self.assertTrue(all("-filter:retweets" in q["searchTerms"][0] for q in requests))
                self.assertEqual(job["pages"],1)
                self.assertIsNone(job["searched_to"])
                self.assertEqual(state()["cursor"],"twexapi:first-day")
                self.assertTrue(all(p["pending"][0]["admission"] for p in state()["prefetched"]))
                self.assertEqual(state()["prefetched"][1]["search_until"],state()["search_since"])
                for _ in range(6):
                    job=self.archive_slice("twitter")
                self.assertEqual(job["counts"]["staged"],2)
                self.assertEqual(job["throughput"]["workers"],1)
                self.assertGreater(job["throughput"]["posts"],0)
                self.assertIsNone(job["searched_to"])
                self.assertIsNone(job["oldest_at"])
                with self.assertRaises(StopIteration):
                    active.send(request.work())
            finally:
                active.close()
            self.assertEqual(state()["search"]["scanned"],3)
            self.assertEqual(state()["search"]["estimated_credits"],45)
            job=self.stalled_control(job,"archive_pause")
            self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
            self.stalled_control(job,"archive_resume")
            for _ in range(35):
                job=self.archive_slice()
                if job["status"]!="running":
                    break
            self.assertEqual(job["status"],"completed",job)
            self.assertEqual(job["counts"]["staged"],4)
            self.assertEqual(lookups,["81","82","80","83"])
            self.assertEqual(len(requests),4)
            self.assertEqual(job["search"]["estimated_credits"],60)
            self.assertEqual(job["searched_to"],archive.stamp(NOW-timedelta(days=3)))
            self.assertFalse(state().get("profile_cursors"))

    def test_dated_buffer_retries_empty_at_saved_cursor_and_respects_end(self):
        self.start_buffered_search(days=1,width=2)
        cursors=[]
        def read(url,*args,**kw):
            self.assertEqual(url,twex.SEARCH)
            cursors.append(kw["json_body"].get("next_cursor"))
            return json.dumps({"data":[tweet()] if len(cursors)==1 else [],"has_next_page":True,
                               "next_cursor":"kept" if len(cursors)==1 else "unverified"}).encode()
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            job=self.archive_slice("twexapi")
            self.assertEqual(job["queued_pages"],1)
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            for _ in range(3):
                job=self.archive_slice("twexapi")
            self.assertEqual(job["search_buffer"]["state"],"target",job)
            self.assertEqual(cursors,[None,"kept","kept"])
            self.assertIsNone(job["searched_to"])
            self.assertEqual(job["search"]["estimated_credits"],45)
            self.assertEqual(job["queued_pages"],1)
            for _ in range(10):
                job=self.archive_slice()
                if job["status"]!="running":
                    break
            self.assertEqual(job["status"],"completed",job)
            self.assertEqual(job["search"]["empty_ends"],1)
            self.assertEqual(job["search"]["estimated_credits"],45)
            self.assertEqual(job["pages"],2)
            self.assertEqual(len(cursors),3)

    def test_dated_buffer_respects_search_limit_while_live_has_fx_turn(self):
        self.start_buffered_search(width=2)
        def read(url,*args,**kw):
            self.assertEqual(url,twex.SEARCH)
            sid=str(len(requests)+70)
            requests.append(kw["json_body"])
            return json.dumps({"data":[tweet(sid)],"has_next_page":True,"next_cursor":"next"+sid}).encode()
        requests=[]
        with patch.object(twex.network,"fetch",read),patch.object(archive,"_next_live_poll",
                side_effect=lambda db,before,provider,**kw:kw["current"] if provider=="twitter" else None):
            self.archive_slice("twexapi")
            self.archive_slice("twitter")
            job=self.archive_slice("twitter")
            self.assertEqual(job["wait"]["reason"],"live_poll_due")
            self.assertEqual(job["wait"]["endpoint"],"lookup")
            self.assertEqual(job["search_buffer"]["state"],"ready")
            with patch.object(archive,"quota_view",wraps=archive.quota_view) as quota:
                from docsrc.core.io_steps import run_inline
                run_inline(self.s.archives.run_step(LOCAL_OWNER,backend="twexapi"),provider_reads=True)
                self.assertTrue(any(c.kwargs.get("endpoint")=="search" for c in quota.call_args_list))
            job=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual(job["search_buffer"]["state"],"full",job)
            self.assertEqual(job["wait"]["reason"],"live_poll_due")
            self.assertEqual(len(requests),2)

    def test_paid_archive_eight_requests_share_one_start_rate(self):
        self.check_paid_workers(switch=False)

    def test_running_search_switches_buffered_lookups_to_paid_workers(self):
        self.check_paid_workers(switch=True)

    def check_paid_workers(self,*,switch):
        from docsrc.core.io_steps import run_inline
        self.start_buffered_search(hybrid=switch,width=2,days=1)
        twex._update(self.state,tier="basic")
        rows=[tweet(str(n)) for n in range(50,59)]
        # Hold search behind the thread requests without blocking them.
        archive.set_quota(self.db,"twexapi",self.now,None,50,endpoints={"search":360})
        with patch.object(twex.network,"fetch",return_value=json.dumps(
                {"data":rows,"has_next_page":True,"next_cursor":"more"}).encode()):
            job=self.archive_slice("twexapi")
        if switch:
            item=self.stalled
            updated=self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_update",
                item["revision"],item["generation"],job["revision"],job["job_id"],
                archive_options={**job["options"],"hybrid_threads":False})["authors"][0]["archive"]
            self.assertEqual(updated["status"],"running")
            self.assertEqual(updated["pending"],len(rows))
        def attempts():
            return archive.quota_view(self.db,"twexapi",self.now)["archive_attempts"]
        initial=attempts()
        for i in range(8):
            # Discover the next independent URL, keeping earlier reads in flight.
            run_inline(self.s.archives.run_step(LOCAL_OWNER,backend="twexapi"),provider_reads=True)
            self.now+=timedelta(milliseconds=199)
            self.assertFalse(archive.reserve(self.db,"twexapi",self.now))
            self.now+=timedelta(milliseconds=1)
            work=self.s.archives.run_step(LOCAL_OWNER,backend="twexapi")
            self.addCleanup(work.close)
            next(work)
            self.assertEqual(attempts(),initial+i+1)
        self.now+=timedelta(seconds=1)
        with self.assertRaises(StopIteration):
            next(self.s.archives.run_step(LOCAL_OWNER,backend="twexapi"))
        self.assertEqual(attempts(),initial+8)

    def test_promote_paid_page_during_its_first_lookup(self):
        self.check_page_promotion(rendering=False)

    def test_last_background_save_updates_promoted_page_frontier(self):
        self.check_page_promotion(rendering=True)

    def check_page_promotion(self,*,rendering):
        from docsrc.acquisition.backend_rates import MAX_WORKERS
        self.start_buffered_search(hybrid=False,width=2)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini")
        pages,lookups=[],[]
        def post(sid):
            return dict(tweet(sid),created_at=(NOW-timedelta(hours=82-int(sid))).isoformat())
        def read(url,*args,**kw):
            if url==twex.SEARCH:
                pages.append(kw["json_body"].get("next_cursor"))
                ids=["81"] if len(pages)==1 else ["80","79"]
                return json.dumps({"data":[post(i) for i in ids],"has_next_page":len(pages)==1,
                                   "next_cursor":"more" if len(pages)==1 else None}).encode()
            self.assertEqual(url,twex.THREAD)
            sid=kw["json_body"]["tweet_id"]
            lookups.append(sid)
            return json.dumps({"data":[post(sid)]}).encode()
        def start(*,lookup=True):
            self.now+=timedelta(seconds=1)
            work=self.s.archives.run_step(LOCAL_OWNER,backend="twexapi")
            self.addCleanup(work.close)
            request=next(work)
            self.assertEqual(request.archive_checkpoint,lookup)
            return work,request.work()
        def finish(pair):
            with self.assertRaises(StopIteration):
                pair[0].send(pair[1])
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            self.now+=timedelta(seconds=5)
            self.assertTrue(self.background_step("twexapi",MAX_WORKERS))
            self.assertTrue(self.background_step("twexapi"))  # plan the last item of page one
            first=start()
            self.assertTrue(self.background_step("twexapi"))  # plan the first item of page two
            second=start()
            if rendering:
                finish(second)
                second=start(lookup=False)
            finish(first)
            self.assertTrue(self.background_step("twexapi"))
            drained=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual((drained["pages"],drained["pending"],drained["queued_pages"]),(1,0,1))
            self.background_step("twexapi")
            promoted=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual((promoted["pages"],promoted["pending"],promoted["queued_pages"]),(2,2,0))
            self.assertEqual(promoted["counts"]["saved"],1)
            self.assertTrue(self.background_step("twexapi"))
            third=start()
            finish(third)
            if rendering:
                self.assertTrue(self.background_step("twexapi"))  # settle the third item first
            finish(second)
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            if not rendering:
                self.archive_slice()
                self.archive_slice()
            job=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual((job["pending"],job["counts"]["saved"]),(0,3))
            self.assertEqual(datetime.fromisoformat(job["oldest_at"]),NOW-timedelta(hours=3))
            self.assertEqual(pages,[None,"more"])
            self.assertEqual(lookups,["81","80","79"])

    def test_prefetch_transient_retries_same_cursor_while_buffered(self):
        from docsrc.acquisition.backend_rates import MAX_WORKERS
        clock=self.enterContext(patch.object(pacing,"time"))
        clock.monotonic.side_effect=lambda:(self.now-NOW).total_seconds()
        self.start_buffered_search(hybrid=False,width=3)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",concurrency=3)
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            if len(cursors) in (2,3):
                code=429 if len(cursors)==2 else 503
                raise HTTPError(url,code,"temporary",{"Retry-After":"8"},None)
            return json.dumps({"data":[tweet(str(41+len(cursors)))],"has_next_page":True,
                               "next_cursor":"c"+str(len(cursors))}).encode()
        initial_attempts=archive.quota_view(self.db,"twexapi",self.now)["archive_attempts"]
        def ahead(seconds):
            self.now+=timedelta(seconds=seconds)
            return self.background_step("twexapi",MAX_WORKERS)
        def job():
            return self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            self.assertTrue(ahead(6))
            self.assertFalse(ahead(7))
            self.assertTrue(ahead(1))
            self.assertEqual(cursors,[None,"c1","c1"])
            self.assertEqual(job()["search_buffer"]["wait"]["reason"],"archive_retry")
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            self.assertFalse(ahead(29))
            self.assertTrue(ahead(1))
            self.assertEqual(cursors,[None,"c1","c1","c1"])
            self.assertEqual((job()["pages"],job()["pending"],job()["queued_pages"]),(1,1,1))
            self.assertEqual(job()["search"]["scanned"],2)
            self.assertEqual(archive.quota_view(self.db,"twexapi",self.now)["archive_attempts"],initial_attempts+4)

    def test_prefetch_retry_survives_drain_and_continues_ordered_backoff(self):
        from docsrc.acquisition.backend_rates import MAX_WORKERS
        clock=self.enterContext(patch.object(pacing,"time"))
        clock.monotonic.side_effect=lambda:(self.now-NOW).total_seconds()
        self.start_buffered_search(hybrid=False,width=2)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",concurrency=2)
        cursors=[]
        def read(url,*args,**kw):
            if url==twex.THREAD:
                return json.dumps({"data":[tweet("42")]}).encode()
            cursors.append(kw["json_body"].get("next_cursor"))
            if len(cursors)>1:
                raise HTTPError(url,502,"temporary",{"Retry-After":"35"},None)
            return json.dumps({"data":[tweet("42")],"has_next_page":True,"next_cursor":"c1"}).encode()
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            self.now+=timedelta(seconds=6)
            self.assertTrue(self.background_step("twexapi",MAX_WORKERS))
            due=self.now+timedelta(seconds=35)
            for _ in range(3):
                self.now+=timedelta(seconds=2)
                self.assertTrue(self.background_step("twexapi"))
            job=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual((job["pending"],job["counts"]["saved"]),(0,1))
            self.assertEqual(job["wait"],{"reason":"archive_retry","until":archive.stamp(due)})
            self.assertEqual(job["due_at"],archive.stamp(due))
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            self.now=due-timedelta(seconds=1)
            self.assertFalse(self.background_step("twexapi"))
            self.now=due
            self.assertTrue(self.background_step("twexapi"))
            self.assertEqual(cursors,[None,"c1","c1"])
            job=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual(job["due_at"],archive.stamp(due+timedelta(seconds=60)))

    def test_slow_prefetch_does_not_block_an_already_buffered_page(self):
        from docsrc.acquisition.backend_rates import MAX_WORKERS
        clock=self.enterContext(patch.object(pacing,"time"))
        clock.monotonic.side_effect=lambda:(self.now-NOW).total_seconds()
        self.start_buffered_search(hybrid=False,width=3)
        archive.set_quota(self.db,"twexapi",self.now,None,50,plan="mini",concurrency=3)
        cursors,lookups=[],[]
        def read(url,*args,**kw):
            if url==twex.SEARCH:
                cursors.append(kw["json_body"].get("next_cursor"))
                return json.dumps({"data":[tweet(str(41+len(cursors)))],"has_next_page":True,
                                   "next_cursor":"c"+str(len(cursors))}).encode()
            sid=kw["json_body"]["tweet_id"]
            lookups.append(sid)
            return json.dumps({"data":[tweet(sid)]}).encode()
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            self.now+=timedelta(seconds=6)
            self.assertTrue(self.background_step("twexapi",MAX_WORKERS))
            self.now+=timedelta(seconds=6)
            slow=self.s.archives.run_step(LOCAL_OWNER,backend="twexapi",lookahead_only=True)
            self.addCleanup(slow.close)
            request=next(slow)
            result=request.work()
            for _ in range(6):
                self.now+=timedelta(seconds=2)
                self.assertTrue(self.background_step("twexapi"))
            self.assertEqual(lookups,["42","43"])
            with self.assertRaises(StopIteration):
                slow.send(result)
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            job=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual((job["pages"],job["counts"]["saved"],job["queued_pages"]),(2,1,1))
            self.assertEqual(cursors,[None,"c1","c2"])
            self.assertEqual(job["search"]["estimated_credits"],55)

    def test_paid_archive_lookahead_shares_slots_and_restarts(self):
        from docsrc.core.io_steps import run_inline
        from docsrc.server.runtime import backend_workers, backend_ready, backend_lane
        self.start_buffered_search(hybrid=False,width=2)
        archive.set_quota(self.db,"twexapi",self.now,18000,50,concurrency=8,endpoints={"search":3600})
        self.assertIn(7,backend_workers("twexapi"))
        self.assertTrue(backend_ready("twexapi",7,8,{backend_lane("twexapi",6)}))
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            return json.dumps({"data":[tweet(str(41+len(cursors)))],"has_next_page":True,
                               "next_cursor":"next"+str(len(cursors))}).encode()
        def step():
            run_inline(self.s.archives.run_step(LOCAL_OWNER,backend="twexapi"),provider_reads=True)
        with patch.object(twex.network,"fetch",read):
            self.archive_slice("twexapi")
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            self.assertEqual(archive.quota_view(self.db,"twexapi",self.now)["rate"]["concurrency"],8)
            step()  # discover the thread URL while search is paced
            self.now+=timedelta(milliseconds=200)
            active=self.s.archives.run_step(LOCAL_OWNER,backend="twexapi")
            try:
                request=next(active)
                self.now+=timedelta(milliseconds=200)
                step()
                self.assertEqual(cursors,[None])
                self.now+=timedelta(milliseconds=600)
                with patch.object(archive,"_next_live_poll",side_effect=lambda *a,**kw:kw["current"]):
                    step()
                self.assertEqual(cursors,[None])
                step()
                self.assertEqual(cursors,[None,"next1"])
                with self.assertRaises(StopIteration):
                    active.send(request.work())
            finally:
                active.close()
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            job=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual(job["search_buffer"]["state"],"full")
            self.assertEqual(job["queued_pages"],1)
            self.assertEqual(self.calls.count(twex.THREAD),1)
            for _ in range(2):
                self.archive_slice("twexapi")
            self.assertEqual(cursors,[None,"next1"])
            self.assertEqual(self.calls.count(twex.THREAD),1)

    def test_dated_buffer_disabled(self):
        self.start_buffered_search(width=1)
        with patch.object(twex.network,"fetch",return_value=json.dumps(
                {"data":[tweet()],"has_next_page":True,"next_cursor":"keep"}).encode()) as paid:
            for _ in range(4):
                job=self.archive_slice("twexapi")
            self.assertEqual(job["queued_pages"],0)
            paid.assert_called_once()

    def test_dated_archive_switch_drains_paid_lookahead_before_search(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={
            "backend":"fxtwitter","hybrid_threads":True,"accounts":[{"author_url":"https://x.com/Fixture",
            "enabled":False,"media":"none","initial_archive":{"method":"timeline","backend":"twexapi",
            "begin":archive.stamp(NOW-timedelta(days=1))}}]}))
        self.stalled=item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        pages=[]
        def read(url,*args,**kw):
            if url==twex.BALANCE:
                return self.read(url,*args,**kw)
            pages.append((url,kw["json_body"]))
            n=len(pages)
            if url==twex.SEARCH:
                return json.dumps({"data":[dict(tweet("82"),created_at=(NOW-timedelta(hours=2)).isoformat())],
                                   "has_next_page":False}).encode()
            return json.dumps({"data":[dict(tweet(str(80+n)),created_at=(NOW-timedelta(hours=n)).isoformat())],
                "has_next_page":True,"next_cursor":f"paid{n}"}).encode()
        def thread(url,*_):
            sid=url.split("/")[-1].split("?")[0]
            post=node(sid,date=NOW-timedelta(hours=int(sid)-80))
            return json.dumps({"code":200,"status":post,"thread":[post]}).encode()
        with patch.object(twex.network,"fetch",read):
            for _ in range(3):
                job=self.archive_slice("twexapi")
            self.assertEqual(job["queued_pages"],1,job)
            job=self.stalled_control(job,"archive_pause")
            job=self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_update",
                item["revision"],item["generation"],job["revision"],job["job_id"],
                archive_options={"method":"search"})["authors"][0]["archive"]
            self.stalled_control(job,"archive_resume")
            for _ in range(25):
                self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
                job=self.archive_slice()
                if job["status"]!="running":
                    break
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual([u for u,b in pages],[twex.PAGE,twex.PAGE,twex.SEARCH])
        self.assertNotIn("next_cursor",pages[-1][1])
        self.assertIn("until_time:"+str(int((NOW-timedelta(hours=2)).timestamp())+1),pages[-1][1]["searchTerms"][0])
        self.assertEqual((job["counts"]["saved"],job["counts"]["existing"]),(2,1))

    def stalled_archive(self,*,normal=False):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",admission_default="stage",
            settings={"backend":"twexapi","accounts":[{"author_url":"https://x.com/Fixture",
            "media":"none","include_thread":False,"initial_archive":{"method":"timeline","normal_processing":normal}}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.poll()
        # The legacy job advanced through empty pages without processing a single status.
        reached=archive.stamp(NOW-timedelta(days=9,seconds=1))
        member='$.author_schedule."https://x.com/fixture"'
        with self.db:
            self.db.execute("""UPDATE connector_runtime SET counts=json_set(counts,?,
                json_object('oldest',?,'cursor','twexapi:original'))""",(member+".backfill_positions.twexapi",reached))
            self.db.execute("""UPDATE connector_archives SET status='paused',state=json_set(state,
                '$.pages',304,'$.resumed_from',?,'$.replay_pause','empty_pages',
                '$.cursor','twexapi:drifted','$.profile_cursors',json_object('twexapi','twexapi:drifted','twitter','free'),
                '$.last_page',json_object('number',304,'returned',0,'estimated_credits',5,'filtered_reposts',0))""",
                (reached,))
        self.stalled=item
        return self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]

    def stalled_control(self,job,action,params=None):
        item=self.stalled
        return self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture",action,item["revision"],
            item["generation"],job["revision"],job["job_id"],archive_range=params)["authors"][0]["archive"]

    def test_repair_stalled_archive_from_matching_backfill(self):
        paused=self.stalled_archive()
        self.assertEqual(paused["search_before"],archive.stamp(NOW-timedelta(days=9)))
        job=self.stalled_control(paused,"archive_resume")
        self.assertTrue(job["restored_backfill"])
        self.archive_slice()
        with patch.object(twex.network,"fetch",return_value=json.dumps(
                {"data":[tweet()],"has_next_page":True,"next_cursor":"advanced"}).encode()) as paid:
            job=self.archive_slice()
        self.assertEqual(paid.call_args.kwargs["json_body"]["next_cursor"],"original")
        self.assertEqual(job["pending"],1)
        self.assertEqual(job["pages"],305)
        self.assertNotIn("twexapi:",str(job))
        self.assertEqual(json.loads(self.s.archives.row(self.stalled["id"],"https://x.com/fixture")["state"])
                         ["profile_cursors"],{"twexapi":"twexapi:advanced","twitter":"free"})

    def test_stalled_archive_does_not_rewind_a_mismatched_backfill(self):
        job=self.stalled_archive()
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,
                '$.resumed_from','2025-12-17T00:00:00+00:00')""")
        retry=self.stalled_control(job,"archive_resume")
        self.assertFalse(retry["restored_backfill"])
        self.archive_slice()
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":false}') as paid:
            paused=self.archive_slice()
        self.assertEqual(paid.call_args.kwargs["json_body"]["next_cursor"],"drifted")
        self.assertEqual(paused["status"],"paused")
        self.assertTrue(paused["search_before"])

    def test_stalled_archive_search_respects_bounded_target_and_extension(self):
        job=self.stalled_archive()
        target=archive.stamp(NOW-timedelta(days=10))
        options={"begin":target,"normal_processing":False}
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,'$.options',json(?))""",
                            (json.dumps(options),))
        params=dict(continue_history=True,begin=target,end=job["search_before"],
                    normal_processing=False,include_replies=True,include_reposts=False)
        with self.assertRaises(archive.Conflict):
            self.stalled_control(job,"archive_start_range",{**params,"begin":archive.stamp(NOW-timedelta(days=11))})
        self.stalled_control(job,"archive_start_range",params)
        self.archive_slice()
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":true,"next_cursor":"bogus"}') as paid:
            for _ in range(5):
                restored=self.archive_slice()
            self.assertEqual(paid.call_count,2)
        self.assertEqual(restored["status"],"completed")
        self.assertTrue(restored["target_reached"])
        self.assertEqual(restored["recovery_history"][0]["estimated_credits"],30)
        item=self.stalled
        extended=self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_update",
            item["revision"],item["generation"],restored["revision"],restored["job_id"],
            archive_options={"normal_processing":False})["authors"][0]["archive"]
        self.assertEqual(extended["status"],"paused")
        self.assertEqual(extended["search_before"],target)

    def test_rejected_deep_cursor_cannot_restart_paid_history(self):
        job=self.stalled_archive()
        self.stalled_control(job,"archive_resume")
        self.archive_slice()
        with patch.object(twex.network,"fetch",side_effect=HTTPError(twex.PAGE,410,"",{},None)) as paid:
            for _ in range(3):
                job=self.archive_slice()
            paid.assert_called_once()
        self.assertEqual(job["status"],"paused")
        self.assertEqual(job["replay_pause"],"cursor_rejected")
        self.assertFalse(job["cursor_restarted"])
        self.assertTrue(job["search_before"])

    def test_stalled_archive_continues_day_by_day_across_restart(self):
        job=self.stalled_archive()
        end=NOW-timedelta(days=9)
        begin=end-timedelta(days=3)
        split=archive.stamp(end-timedelta(days=1))
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,'$.shared_backfill',
                json_object('begin',?,'end',?))""",(split,archive.stamp(NOW)))
        def live_position():
            member=json.loads(self.s._row(self.stalled["id"])["counts"])["author_schedule"]["https://x.com/fixture"]
            return {k:member.get(k) for k in ("cursor","last_completed_end","window_end","verify_since","verify_until")}
        live=live_position()
        params=dict(continue_history=True,begin=archive.stamp(begin),end=job["search_before"],
                    normal_processing=False,include_replies=True,include_reposts=False)
        for change in (dict(end=archive.stamp(NOW)),dict(normal_processing=True),dict(include_reposts=True)):
            with self.assertRaises(archive.Conflict):
                self.stalled_control(job,"archive_start_range",{**params,**change})
        active=self.stalled_control(job,"archive_start_range",params)
        self.assertEqual(active["recovery"]["window_begin"],(end-timedelta(days=1)).isoformat())
        self.assertTrue(active["recovery"]["by_date"])
        requests=[]
        def read(url,*args,**kw):
            if url==twex.BALANCE:
                return self.read(url,*args,**kw)
            self.assertEqual(url,twex.SEARCH)
            request=kw["json_body"]
            requests.append((request["searchTerms"][0],request.get("next_cursor")))
            n=len(requests)
            if n==1:
                return json.dumps({"data":[dict(tweet(),created_at=archive.stamp(end-timedelta(hours=3)))],
                    "has_next_page":True,"next_cursor":"day-one"}).encode()
            if n==2:
                return json.dumps({"data":[dict(tweet("43"),created_at=archive.stamp(end-timedelta(hours=5)))],
                    "has_next_page":False}).encode()
            if n in (3,4):
                return b'{"data":[],"has_next_page":true,"next_cursor":"bogus"}'
            return json.dumps({"data":[dict(tweet("44"),created_at=archive.stamp(begin))],
                "has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",read):
            for _ in range(30):
                restored=self.archive_slice()
                if restored["status"]!="running":
                    break
                self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
        self.assertEqual(restored["job_id"],job["job_id"])
        self.assertEqual(restored["status"],"paused",restored)
        self.assertEqual(restored["searched_to"],archive.stamp(begin))
        self.assertEqual(restored["search_before"],archive.stamp(begin))
        self.assertEqual(restored["counts"]["saved"],1)
        self.assertEqual(restored["counts"]["staged"],2)
        self.assertEqual(restored["oldest_at"],begin.isoformat())
        summary=restored["recovery_history"][0]
        self.assertEqual(summary["estimated_credits"],75)
        self.assertEqual(summary["empty_ends"],1)
        self.assertEqual(live_position(),live)
        self.assertNotIn("drifted",str(restored))
        self.assertEqual(json.loads(self.s.archives.row(self.stalled["id"],"https://x.com/fixture")["state"])
                         ["profile_cursors"],{"twexapi":"twexapi:drifted","twitter":"free"})
        def query(day):
            upper=int(end.timestamp())-day*86400
            return f"from:Fixture until_time:{upper} since_time:{upper-86400} -filter:retweets"
        self.assertEqual(requests,[(query(0),None),(query(0),"day-one"),(query(1),None),(query(1),None),(query(2),None)])

    def test_continuation_avoids_completed_day_and_cancel_restores_original(self):
        job=self.stalled_archive(normal=True)
        end=NOW-timedelta(days=9)
        begin=end-timedelta(days=2)
        previous={"status":"completed","begin":archive.stamp(begin+timedelta(hours=4)),
            "end":archive.stamp(end-timedelta(hours=20)),"include_replies":True,"include_reposts":False,
            "counts":{"saved":4},"scanned":4}
        with self.db:
            self.db.execute("UPDATE connector_archives SET state=json_set(state,'$.recovery_history',json_array(json(?)))",
                            (json.dumps(previous),))
        params=dict(continue_history=True,begin=archive.stamp(begin),end=job["search_before"],
                    normal_processing=True,include_replies=True,include_reposts=False)
        active=self.stalled_control(job,"archive_start_range",params)
        self.assertEqual(active["recovery"]["window_begin"],(end-timedelta(hours=20)).isoformat())
        self.archive_slice()
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":false}') as paid:
            for _ in range(3):
                active=self.archive_slice()
            self.assertEqual(paid.call_count,2)
        self.assertEqual(active["recovery"]["window_end"],(begin+timedelta(hours=4)).isoformat())
        self.assertEqual(active["recovery"]["reused_intervals"],1)
        restored=self.stalled_control(active,"archive_cancel")
        self.assertEqual(restored["job_id"],job["job_id"])
        self.assertEqual(restored["search_before"],job["search_before"])
        self.assertIsNone(restored["searched_to"])

    def test_paid_empty_continuations_stop_at_saved_cursor_across_restart(self):
        item=self.start_history()
        self.step(0)
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,'$.pages',290,
                '$.cursor','twexapi:paid-position','$.profile_cursors.twexapi','twexapi:paid-position')""")
        def state():
            return json.loads(self.db.execute("SELECT state FROM connector_archives").fetchone()[0])
        calls=[]
        def empty(url,*args,**kw):
            if url==twex.BALANCE:
                return self.read(url,*args,**kw)
            self.assertEqual(url,twex.PAGE)
            calls.append(kw["json_body"]["next_cursor"])
            return json.dumps({"data":[],"has_next_page":True,"next_cursor":"opaque-"+str(len(calls))}).encode()
        with patch.object(twex.network,"fetch",empty):
            first=self.step(5)
            self.assertEqual(first["status"],"running")
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            for t in range(10,75,5):
                job=self.step(t)
            self.assertEqual(calls,["paid-position","paid-position"])
            self.assertEqual(job["pages"],290)
            self.assertEqual(job["status"],"paused")
            self.assertEqual(job["replay_pause"],"empty_pages")
            self.assertEqual(state()["cursor"],"twexapi:paid-position")
            self.assertEqual(state()["profile_cursors"]["twexapi"],"twexapi:paid-position")
            self.assertIsNone(job["oldest_at"])
            self.assertNotIn("opaque-",str(job))
            self.assertTrue(first["last_page"]["has_more"])
            self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_resume",
                                    item["revision"],item["generation"],job["revision"],job["job_id"])
            self.step(80)
            self.step(90)
            self.assertEqual(calls[-1],"paid-position")

    def test_already_empty_archive_stops_on_next_empty_continuation(self):
        self.start_history()
        self.step(0)
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,
                '$.pages',304,'$.cursor','twexapi:old','$.last_page',json_object('number',304,
                'returned',0,'estimated_credits',5,'filtered_reposts',0))""")
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":true,"next_cursor":"new"}') as paid:
            job=self.step(5)
            self.assertEqual(job["status"],"paused")
            self.assertEqual(job["replay_pause"],"empty_pages")
            self.step(60)
            paid.assert_called_once()

    def test_paid_empty_cursor_cycle_stops_before_repeating_the_request(self):
        self.start_history()
        self.step(0)
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,
                '$.pages',290,'$.cursor','twexapi:same')""")
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":true,"next_cursor":"same"}') as paid:
            job=self.step(5)
            self.assertEqual(job["status"],"paused")
            self.assertEqual(job["replay_pause"],"empty_pages")
            self.step(60)
            paid.assert_called_once()

    def test_rejected_empty_probe_does_not_restart_archive_from_the_head(self):
        item=self.start_history()
        self.step(0)
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,
                '$.pages',290,'$.cursor','twexapi:original')""")
        with patch.object(twex.network,"fetch",side_effect=[
                b'{"data":[],"has_next_page":true,"next_cursor":"expired"}',
                HTTPError(twex.PAGE,410,"",{},None)]) as paid:
            self.step(5)
            job=self.step(10)
            self.assertEqual(job["status"],"paused")
            self.assertFalse(job["cursor_restarted"])
            self.step(60)
            self.assertEqual(paid.call_count,2)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_resume",
                                item["revision"],item["generation"],job["revision"],job["job_id"])
        self.step(70)
        with patch.object(twex.network,"fetch",return_value=json.dumps(
                {"data":[tweet()],"has_next_page":False}).encode()) as read:
            self.assertEqual(self.step(80)["pending"],1)
            self.assertEqual(read.call_args.kwargs["json_body"]["next_cursor"],"original")

    def test_empty_dated_search_continuation_never_confirms_coverage(self):
        item=self.start_range()
        self.step(0)
        with patch.object(twex.network,"fetch",side_effect=[
                b'{"data":[],"has_next_page":true,"next_cursor":"probe"}',
                b'{"data":[],"has_next_page":false}']) as fetch:
            self.step(10)
            job=self.step(20)
            self.assertEqual(job["status"],"paused",job)
            self.assertEqual(job["recovery"]["estimated_credits"],30)
            self.assertEqual(job["recovery_history"],[])
            self.assertEqual(fetch.call_count,2)
            rows=self.timeline(item)["segments"]
            self.assertTrue(any(r.get("reason")=="Date recovery paused" for r in rows))
            self.assertFalse(any(r["kind"]=="recovered" for r in rows))

    def test_isolated_empty_page_retries_the_same_request(self):
        self.start_history()
        self.step(0)
        with patch.object(twex.network,"fetch",side_effect=[
                b'{"data":[],"has_next_page":true,"next_cursor":"probe"}',
                json.dumps({"data":[tweet()],"has_next_page":False}).encode()]) as fetch:
            self.step(5)
            self.step(50)  # first-page privacy check
            job=self.step(100)
            self.assertNotIn("next_cursor",fetch.call_args.kwargs["json_body"])
            self.assertEqual(job["pending"],1,job)
            self.assertIsNone(job["replay_pause"])

    def test_archive_replay_stops_before_another_page(self):
        item=self.start_history()
        self.step(0)
        cursors=[]
        def read(url,*args,**kw):
            if url==twex.BALANCE:
                return self.read(url,*args,**kw)
            self.assertEqual(url,twex.PAGE)
            cursors.append(kw["json_body"].get("next_cursor"))
            return json.dumps({"data":[dict(tweet(),full_text="RT @other: forwarded")],
                               "has_next_page":True,"next_cursor":f"private-{len(cursors)}"}).encode()
        with patch.object(twex.network,"fetch",read):
            self.step(5)
            job=self.step(10)
            self.assertEqual(job["status"],"paused")
            self.assertTrue(job["replay_pause"])
            self.step(15)
            self.assertEqual(len(cursors),2)
            self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_resume",
                                    item["revision"],item["generation"],job["revision"],job["job_id"])
            self.step(20)
            self.step(25)
        self.assertEqual(cursors,[None,"private-1","private-1"])

    def test_existing_paid_replay_prefers_furthest_checkpoint(self):
        saved={"cursor":"twexapi:original","pages":20,"seen":[]}
        for depth,expected in [(4,"twexapi:original"),(21,"twexapi:current")]:
            current={"cursor":"twexapi:current","pages":depth,"seen":[]}
            state={"twex_resume":{"cursor":saved},"cursor":json.dumps(current)}
            twitter_schedule.resume_paid_backfill(state)
            self.assertEqual(json.loads(state["cursor"])["cursor"],expected)
            self.assertNotIn("twex_resume",state)

    def test_topup_restores_paid_cursor_during_fx_backfill(self):
        self.check_paid_resume(0)

    def test_topup_restores_paid_cursor_after_fx_rewind(self):
        self.check_paid_resume(3)

    def test_topup_after_all_fx_fallback_pages_failed(self):
        self.check_paid_resume(3,blocked=True)

    def check_paid_resume(self,failures,blocked=False):
        self.initial_outage()
        self.balance=10000
        paid=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            paid.append(kw["json_body"].get("next_cursor"))
            if len(paid)==2:
                raise HTTPError(url,402,"credits",{},None)
            rows=[tweet()] if len(paid)==1 else [
                dict(tweet(str(100*len(paid)+i)), full_text="RT @other: forwarded") for i in range(25)]
            return json.dumps({"data":rows,"has_next_page":True,
                               "next_cursor":"paid"+str(max(1,len(paid)-1))}).encode()
        def free(url,*_):
            if blocked or "cursor=" in url:
                raise HTTPError(url,503,"unavailable",{},None)
            return page(node(42),bottom="fx1")
        self.s.get=free
        with patch.object(twex.network,"fetch",read):
            self.poll()
            if not blocked:
                self.poll()
            for _ in range(failures):
                self.now+=timedelta(minutes=45)
                self.s.poll(LOCAL_OWNER,"reference-twitter")
            self.balance_check()
            self.s=Scheduler(self.s.library,get=free,clock=lambda:self.now)
            source=self.poll()["authors"][0]
            self.poll()
        self.assertEqual(paid,[None,"paid1","paid1","paid2"])
        # Two distinct repost-only pages cost credits even with no new documents.
        forecast=twex.usage.summary(self.state)["forecast"]
        self.assertEqual(forecast["page_samples"],3)
        self.assertEqual(forecast["remaining"],self.balance-250)
        self.assertEqual(source["window_summary"]["pages"],2 if blocked else 3)
        self.assertNotIn("paid1",str(source))

    def test_empty_fx_terminal_resumes_private_twex_cursor_after_topup(self):
        self.initial_outage()
        self.balance=100
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            if "next_cursor" in kw["json_body"]:
                raise HTTPError(url,402,"credits",{},None)
            return json.dumps({"data":[tweet()],"has_next_page":True,"next_cursor":"private-page"}).encode()
        with patch.object(twex.network,"fetch",read):
            self.poll()
            terminal=self.poll()["authors"][0]
        self.assertIsNone(terminal["verify_since"])
        self.assertIn("history_retry",terminal)
        self.assertNotIn("private-page",str(terminal))
        self.balance_check()
        live=self.poll()["authors"][0]
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":false}') as get:
            done=self.poll()["authors"][0]
        self.assertEqual(get.call_args.args[0],twex.PAGE)
        self.assertEqual(get.call_args.kwargs["json_body"]["next_cursor"],"private-page")
        self.assertNotIn("history_retry",done)
        self.assertEqual(done["last_completed_end"],live["last_completed_end"])
        self.assertEqual(done["live_checked_at"],live["live_checked_at"])
        self.assertNotEqual(done["last_success"],live["last_success"])
        self.assertNotEqual(live["live_due_at"],live["due_at"])

    def test_reconcile_partial_fallback_after_restart(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="auto_save",settings={"backend":"twexapi","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        initial=self.poll()["authors"][0]
        self.balance=0
        published=NOW+timedelta(minutes=40)
        self.s.get=lambda *_:page(node(52,date=published))
        first=self.poll()["authors"][0]
        self.assertEqual(first["counts"]["saved"],1)
        self.assertEqual(first["verify_since"],initial["last_completed_end"])
        self.balance=100
        self.balance_check()
        normal=self.poll()["authors"][0]
        self.assertEqual(normal["verify_since"],first["verify_since"])
        self.assertIn("twexapi",normal["timeline_checked"])
        bodies=[]
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            bodies.append(kw["json_body"])
            return json.dumps({"data":[dict(tweet("52" if len(bodies)==1 else "53"),created_at=published.isoformat())],
                "has_next_page":len(bodies)==1,"next_cursor":"dated" if len(bodies)==1 else None}).encode()
        with patch.object(twex.network,"fetch",read):
            one=self.poll()["authors"][0]
            self.assertTrue(one["window_summary"]["reconcile"])
            self.assertEqual(one["verify_since"],first["verify_since"])
            self.assertEqual(one["last_completed_end"],normal["last_completed_end"])
            self.assertEqual(one["live_checked_at"],normal["live_checked_at"])
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            two=self.poll()["authors"][0]
        self.assertIsNone(two["verify_since"])
        self.assertEqual(two["last_completed_end"],normal["last_completed_end"])
        self.assertEqual(two["live_checked_at"],normal["live_checked_at"])
        self.assertEqual(two["window_summary"]["counts"]["saved"],1)
        self.assertIn("since_time:",bodies[0]["searchTerms"][0])
        self.assertEqual(bodies[1],{**bodies[0],"next_cursor":"dated"})

    def test_empty_fallback_failed_search_retains_gap(self):
        self.configure()
        self.poll()  # Establish the initial watermark before a live outage.
        self.balance=0
        self.s.get=lambda *_:page()
        gap=self.poll()["authors"][0]["verify_since"]
        self.assertTrue(gap)
        self.balance=100
        self.balance_check()
        prior=self.poll()["authors"][0]["last_completed_end"]
        self.now+=timedelta(hours=1)
        with patch.object(twex.network,"fetch",side_effect=HTTPError(twex.SEARCH,402,"",{},None)):
            failed=self.s.poll(LOCAL_OWNER,"reference-twitter")["authors"][0]
        self.assertEqual(failed["verify_since"],gap)
        self.assertIsNone(failed["window_begin"])
        self.assertEqual(failed["last_completed_end"],prior)
        self.assertTrue(failed["error_code"])
        self.now+=timedelta(hours=1)
        self.assertFalse(self.poll()["authors"][0]["window_summary"].get("reconcile"))

    def test_expired_search_cursor_splits_gap_without_moving_live_checkpoint(self):
        self.configure()
        self.poll()  # Establish the initial watermark before a live outage.
        self.balance=0
        self.s.get=lambda *_:page()
        fallback=self.poll()["authors"][0]
        gap=fallback["verify_since"]
        self.balance=100
        self.balance_check()
        end=self.poll()["authors"][0]["last_completed_end"]
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            if "next_cursor" in kw["json_body"]:
                raise HTTPError(url,410,"expired",{},None)
            return json.dumps({"data":[],"has_next_page":True,"next_cursor":"expired"}).encode()
        with patch.object(twex.network,"fetch",read):
            self.poll()
            self.now+=timedelta(hours=1)
            failed=self.s.poll(LOCAL_OWNER,"reference-twitter")["authors"][0]
        self.assertEqual(failed["last_completed_end"],end)
        self.assertEqual(failed["error_code"],"http_410")
        self.assertEqual(failed["verify_since"],gap)
        self.now+=timedelta(hours=1)
        latest=self.poll()["authors"][0]["last_completed_end"]
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":false}'):
            part=self.poll()["authors"][0]
        self.assertLess(gap,part["verify_since"])
        self.assertLess(part["verify_since"],end)
        self.assertEqual(part["last_completed_end"],latest)
        self.assertEqual(part["verify_until"],fallback["verify_until"])

    def test_blocked_history_fallback_keeps_original_cursor(self):
        self.start_history()
        self.balance=0
        self.step(0)
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,
                '$.cursor','twexapi:keep','$.pages',1,'$.seen',json_array('old'))""")
        with patch.object(self.s,"get",side_effect=HTTPError("https://api.fxtwitter.com",403,"",{},None)):
            job=self.step(60)
        self.assertTrue(job["verification_pending"])
        self.assertEqual(job["status"],"running")
        self.assertNotIn("twexapi:keep",str(job))
        twex._update(self.state,credits=100,exhausted=False)
        with patch.object(twex.network,"fetch",return_value=json.dumps(
                {"data":[tweet()],"has_next_page":False}).encode()) as read:
            job=self.step(600)
        self.assertEqual(read.call_args.kwargs["json_body"]["next_cursor"],"keep")
        self.assertFalse(job["verification_pending"])

    def test_fx_empty_first_page_needs_confirmation(self):
        item=self.configure("fxtwitter",enabled=False)
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        self.s.get=lambda *_:page()
        self.assertEqual(self.step(0)["status"],"running")
        self.assertEqual(self.step(60)["status"],"running")  # separate profile quota slice
        stopped=self.step(120)
        self.assertEqual(stopped["status"],"paused")
        self.assertIn("two empty",stopped["last_error"]["detail"])

    def test_history_distinguishes_filtered_and_empty_first_page(self):
        self.start_history()
        self.step(0)
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":false}'):
            self.assertEqual(self.step(10)["status"],"running")
        self.assertEqual(self.step(15)["status"],"running")
        rows=[dict(tweet(),retweeted_tweet={"id":"41"})]
        with patch.object(twex.network,"fetch",return_value=json.dumps(
                {"data":rows,"has_next_page":False}).encode()):
            self.assertEqual(self.step(20)["status"],"completed")

    def test_empty_history_waits_for_top_up(self):
        self.start_history()
        self.balance=0
        self.s.get=lambda *_:page()
        self.step(0)
        job=self.step(60)
        self.assertEqual(job["status"],"running")
        self.assertTrue(job["verification_pending"])
        self.step(120)
        self.balance=100
        self.balance_check()
        self.step(600)
        job=self.step(660)
        self.assertFalse(job["verification_pending"])
        self.assertEqual(self.calls[-1],twex.PAGE)

    def test_archive_expired_cursor_rewinds_once(self):
        self.start_history()
        self.step(0)
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,
                '$.cursor','twexapi:expired','$.pages',1,'$.seen',json_array('old'))""")
        with patch.object(twex.network,"fetch",side_effect=HTTPError(twex.PAGE,410,"",{},None)):
            job=self.step(60)
        self.assertTrue(job["cursor_restarted"])
        self.assertEqual(job["status"],"running")
        self.assertIn("Continuation",job["last_error"]["detail"])
        self.step(600)
        self.assertEqual(self.calls[-1],twex.PAGE)

    def test_forbidden_is_not_always_exhaustion(self):
        self.configure()
        self.deny=HTTPError(twex.PAGE,403,"Forbidden",{},None)
        with patch.object(self.s,"get",return_value=page()):
            self.deny.body_json='{"detail":"Protected account"}'
            self.assertFalse(self.poll()["twexapi"]["exhausted"])
            self.deny.body_json='{"detail":"Insufficient credits"}'
            self.assertTrue(self.poll()["twexapi"]["exhausted"])

    def start_history(self):
        item=self.configure(enabled=False)
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        return item

    def step(self, seconds):
        self.now=NOW+timedelta(seconds=seconds)
        self.s.run_due(LOCAL_OWNER)
        return self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]

    def test_single_author_ignores_stale_fx_wait_and_respects_twex_spacing(self):
        item=self.start_history()
        self.assertTrue(archive.reserve(self.db,"twitter",self.now,item["id"]))
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,
                '$.waiting_for_quota',1,'$.quota_provider','twitter'),due_at=?""",
                (archive.stamp(NOW+timedelta(seconds=36)),))
        self.step(0)
        self.assertEqual(self.calls,[twex.BALANCE])
        job=self.step(1)
        self.assertEqual(job["wait"]["backend"],"twexapi")
        self.assertEqual(job["due_at"],archive.stamp(NOW+timedelta(seconds=5)))
        self.step(4)
        self.assertEqual(self.calls,[twex.BALANCE])
        self.step(5)
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])

    def test_single_author_fx_fallback_explains_18_second_wait(self):
        archive.set_quota(self.db,"twitter",self.now,120,10)
        item=self.start_history()
        self.deny=HTTPError(twex.PAGE,403,"private detail",{},None)
        for t in (0,5,6,7,11,18):
            job=self.step(t)
        self.assertEqual(job["last_backend"],"twexapi")
        self.assertEqual(job["wait"],{"backend":"fxtwitter","reason":"archive_pacing","endpoint":"lookup",
                                      "until":archive.stamp(self.now+timedelta(seconds=18))})
        run=self.s.live_polls.view("reference",item["generation"])[0]
        self.assertEqual(run["quota_provider"],"twitter")
        self.assertEqual(run["wait_reason"],"archive_pacing")
        self.assertEqual(run["fallback_reason"],"TwexAPI HTTP 403")
        self.assertEqual(run["request_limit"],120)
        self.assertNotIn("private detail",str(run))
        self.step(35)
        self.assertEqual(len(self.calls),4)
        self.step(36)
        self.assertIn(twex.FX,self.calls[-1])

    def test_top_up_releases_fallback_wait_without_ignoring_fx_quota(self):
        item=self.start_history()
        self.assertTrue(archive.reserve(self.db,"twitter",self.now,item["id"]))
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,
                '$.cursor','twexapi:keep-me','$.pages',1,'$.seen',json_array('old'))""")
        self.deny=HTTPError(twex.PAGE,402,"",{},None)
        for t in (0,5,6):
            job=self.step(t)
        self.assertEqual(job["wait"]["backend"],"fxtwitter")
        self.deny=None
        twex._update(self.state,exhausted=False,credits=100)
        with patch.object(twex.network,"fetch",return_value=json.dumps(
                {"code":200,"data":[tweet()],"has_next_page":False}).encode()) as http:
            self.step(10)
            self.assertEqual(http.call_args.kwargs["json_body"],{"screen_name":"Fixture","next_cursor":"keep-me"})
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])
        self.assertEqual(archive.quota(self.db,"twitter",self.now)["archive_attempts"],1)

    def test_fx_archive_can_use_lookup_slots_while_live_profiles_wait(self):
        item=self.configure(backend="fxtwitter")
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.assertFalse(archive.reserve(self.db,"twitter",self.now,item["id"],endpoint="lookup"))
        twitter_schedule.note_request(self.db,item["id"],self.now)
        self.now+=timedelta(seconds=1)
        self.assertTrue(archive.reserve(self.db,"twitter",self.now,item["id"],endpoint="lookup"))
        self.assertFalse(archive.reserve(self.db,"twitter",self.now,item["id"]))

    def test_catchup_window_does_not_become_hourly_demand(self):
        state={"interval_seconds":3600,"requests_per_poll":600}
        window=dict(pages=65,request_attempts=600,backend_slots={"twexapi":72})
        twitter_schedule.learn_demand(state,window,60*3600)
        self.assertEqual(state["poll_cost"],{"total":10,"twexapi":1.2,"pages":65/60})

    def test_twex_live_poll_does_not_reserve_fx_slot(self):
        item=self.configure()
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.assertIsNone(archive.quota_view(self.db,"twitter",self.now)["wait_reason"])

    def start_range(self,normal=False,admission="stage",rules=None):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",admission_default=admission,
            archive_by_priority=rules or {},
            settings={"backend":"fxtwitter","accounts":[{"author_url":"https://x.com/Fixture",
            "enabled":False,"media":"none","include_thread":False}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.params=dict(begin=(NOW-timedelta(hours=2)).isoformat(),end=NOW.isoformat(),
                         include_replies=True,include_reposts=False,normal_processing=normal)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start_range",
                                item["revision"],item["generation"],None,None,archive_range=self.params)
        return item

    def complete_range(self):
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            self.calls.append(url)
            query=kw["json_body"]["searchTerms"][0]
            self.assertIn("since_time:"+str(int((NOW-timedelta(hours=2)).timestamp())),query)
            self.assertIn("until_time:"+str(int(NOW.timestamp())),query)
            self.assertIn("-filter:retweets",query)
            return json.dumps({"data":[tweet(),dict(tweet("49"),created_at=NOW.isoformat()),
                dict(tweet("48"),created_at=(NOW-timedelta(days=3)).isoformat())],"has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",read):
            for t in range(0,600,60):
                job=self.step(t)
                if job["status"]!="running":
                    break
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["recovery"]["scanned"],3)
        self.assertEqual(job["recovery"]["estimated_credits"],45)
        self.assertEqual(self.calls,[twex.BALANCE,twex.SEARCH])
        return job

    def test_manual_range_replay_pause_counts_paid_duplicate(self):
        self.start_range()
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.SEARCH:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            return json.dumps({"data":[dict(tweet(),full_text="RT @other: forwarded")],
                               "has_next_page":True,"next_cursor":f"search{len(cursors)}"}).encode()
        with patch.object(twex.network,"fetch",read):
            for t in range(0,300,60):
                job=self.step(t)
        self.assertEqual(cursors,[None,"search1"])
        self.assertEqual(job["status"],"paused")
        self.assertEqual(job["recovery"]["estimated_credits"],30)

    def test_manual_range_listing_and_live_poll_same_author(self):
        item=self.start_range()
        self.step(0)
        self.now+=timedelta(minutes=3)
        self.s.get=lambda *_:page()
        listing=self.s.archives.run_step(LOCAL_OWNER,backend="twexapi")
        work=next(listing)
        live=self.s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture")["authors"][0]
        self.assertTrue(live["last_completed_end"])
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":false}'):
            with self.assertRaises(StopIteration):
                listing.send(work.work())
        current=self.s.list(LOCAL_OWNER)[0]["authors"][0]
        self.assertEqual(current["last_completed_end"],live["last_completed_end"])
        self.assertEqual(current["archive"]["status"],"completed")

    def test_manual_range_subtracts_only_covered_intervals(self):
        state={"verify_since":"01","verify_until":"10","verify_due":True}
        twitter_schedule.recovered_range(state,"03","07",20)
        self.assertEqual((state["verify_since"],state["verify_until"]),("01","03"))
        twitter_schedule.complete_scan(state,{"reconcile":True,"end":"03"})
        self.assertEqual((state["verify_since"],state["verify_until"]),("07","10"))
        twitter_schedule.recovered_range(state,"06","11",20)
        self.assertFalse(state.get("verify_since"))

    def test_recovery_preserves_paused_full_archive(self):
        item=self.start_history()
        self.step(0)
        job=self.step(60)
        params=dict(begin=(NOW-timedelta(hours=2)).isoformat(),end=NOW.isoformat(),
                    include_replies=True,include_reposts=False,normal_processing=False)
        def control(action,job,options=None):
            return self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture",action,
                item["revision"],item["generation"],job["revision"],job["job_id"],archive_range=options)["authors"][0]["archive"]
        def checkpoint():
            return json.loads(self.db.execute("SELECT state FROM connector_archives").fetchone()[0])
        with self.assertRaises(archive.Conflict):
            control("archive_start_range",job,params)
        paused=control("archive_pause",job)
        original=checkpoint()
        self.assertTrue(original["pending"])
        run=control("archive_start_range",paused,params)
        self.assertTrue(run["has_paused_archive"])
        self.assertNotIn("paused_archive",run)
        # Deletion must also prune suspended inputs without skipping the active focal post.
        copy=checkpoint()
        digest=original["pending"][0]["identity_digest"]
        self.assertEqual(archive.prune_checkpoint(copy,"twitter","https://x.com/fixture",{digest}),(True,False))
        self.assertNotIn(digest,{p["identity_digest"] for p in copy["paused_archive"]["state"]["pending"]})
        run=control("archive_pause",run)
        with self.assertRaises(archive.Conflict):
            control("archive_start_range",run,params)
        restored=control("archive_cancel",run)
        self.assertEqual(restored["job_id"],paused["job_id"])
        self.assertEqual(restored["status"],"paused")
        with self.assertRaises(archive.Conflict):
            control("archive_resume",paused)
        control("archive_start_range",restored,params)
        with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":false}'):
            restored=self.step(120)
            if restored["status"]=="running":
                restored=self.step(180)
        self.assertEqual(restored["job_id"],paused["job_id"])
        self.assertEqual(restored["status"],"paused")
        self.assertEqual([r["status"] for r in restored["recovery_history"]],["completed","cancelled"])
        saved=checkpoint()
        saved.pop("recovery_history")
        self.assertEqual(saved,original)
        self.assertEqual(control("archive_resume",restored)["status"],"running")

    def test_manual_range_owns_slot_and_never_uses_fx_for_search(self):
        item=self.start_range()
        self.balance=0
        self.step(0)
        job=self.step(60)
        self.assertEqual(job["status"],"paused")
        self.assertIn("credits",job["last_error"]["detail"])
        self.assertEqual(self.calls,[twex.BALANCE])
        def control(action,job,options=None):
            return self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture",action,
                item["revision"],item["generation"],job["revision"],job["job_id"],archive_range=options)["authors"][0]["archive"]
        with self.assertRaises(archive.Conflict):
            control("archive_start",job)
        cancelled=control("archive_cancel",job)
        self.assertEqual(cancelled["recovery_history"][0]["status"],"cancelled")
        with self.assertRaises(ValueError):
            control("archive_start_range",cancelled,dict(self.params,begin=self.params["end"]))
        with patch.object(twex,"configured",return_value=False),self.assertRaises(archive.Conflict):
            control("archive_start_range",cancelled,self.params)

    def test_manual_range_replay_deduplicates_and_keeps_history(self):
        item=self.start_range(normal=True)
        first=self.complete_range()
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start_range",
            item["revision"],item["generation"],first["revision"],first["job_id"],archive_range=self.params)
        self.calls.clear()
        self.now+=timedelta(hours=1)
        def read(url,*args,**kw):
            if url==twex.SEARCH:
                self.calls.append(url)
                return json.dumps({"data":[tweet()],"has_next_page":False}).encode()
            return self.read(url,*args,**kw)
        with patch.object(twex.network,"fetch",read):
            for _ in range(6):
                self.now+=timedelta(minutes=1)
                self.s.run_due(LOCAL_OWNER)
        job=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
        self.assertEqual(job["status"],"completed")
        self.assertEqual(job["counts"]["existing"],1)
        self.assertEqual(len(job["recovery_history"]),2)
        self.assertEqual(self.calls,[twex.BALANCE,twex.SEARCH])
        self.assertEqual(self.db.execute("SELECT count(*) FROM connector_items").fetchone()[0],1)

    def test_archive_only_range_does_not_mistake_an_unreviewed_post_for_a_save(self):
        from docsrc.core.staging import Staging
        item=self.start_range(normal=True)
        first=self.complete_range()
        self.assertEqual(first["counts"]["staged"],1)
        self.assertEqual(self.s.library.list(LOCAL_OWNER),[])
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start_range",
            item["revision"],item["generation"],first["revision"],first["job_id"],
            archive_range={**self.params,"normal_processing":False})
        self.calls.clear()
        second=self.complete_range()
        self.assertEqual(second["counts"]["saved"],1,second["counts"])
        self.assertEqual(len(self.s.library.list(LOCAL_OWNER)),1)
        usage=Staging(self.s.library).capacity(LOCAL_OWNER)
        self.assertEqual((usage["items"],usage["bytes"]),(0,0))
        self.assertIsNone(self.db.execute("SELECT 1 FROM stage_candidates").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM consumer_deliveries").fetchone())

    def test_manual_range_default_save_preserves_poll_and_history(self):
        item=self.start_range()
        job=self.complete_range()
        self.assertEqual(job["counts"]["saved"],1)
        self.assertEqual(job["recovery_history"][0]["status"],"completed")
        self.assertEqual(self.s.list(LOCAL_OWNER)[0]["authors"][0]["timeline_sample"],dict(pages=0,returned=0,reposts=0))
        self.assertFalse(self.db.execute("SELECT 1 FROM admission_decisions").fetchone())
        self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
        resumed=self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],job["revision"],job["job_id"])
        source=resumed["authors"][0]
        self.assertIsNone(source["last_completed_end"])
        self.assertIsNone(source["archive"]["recovery"])
        self.assertEqual(source["archive"]["recovery_history"],job["recovery_history"])

    def fill_staging(self):
        from docsrc.core.staging import Staging
        from test_staging import command,packet
        stage=Staging(self.s.library)
        stage.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1048576,overflow="oldest-first")
        return stage,stage.stage(LOCAL_OWNER,command("inbox",packet("inbox")))

    def test_full_staging_blocks_normal_recovery_before_paid_requests(self):
        from test_staging import action
        self.start_range(normal=True)
        stage,existing=self.fill_staging()
        for t in (0,1,30,60):
            job=self.step(t)
            self.assertEqual(job["wait"]["reason"],"staging_capacity",job)
            capacity=job["wait"]["capacity"]
            self.assertEqual(capacity["capacity_reasons"],["items"])
            self.assertEqual((capacity["items"],capacity["max_items"],capacity["inbox_items"]),(1,1,1))
            self.assertEqual(job["pages"],0)
        self.assertEqual(self.calls,[])
        self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],0)
        stage.review(LOCAL_OWNER,action("free-slot",existing,"discard"))
        self.assertEqual(self.complete_range()["counts"]["staged"],1)

    def test_full_staging_allows_normal_direct_save(self):
        self.start_range(normal=True,admission="auto_save")
        stage,existing=self.fill_staging()
        self.assertEqual(self.complete_range()["counts"]["saved"],1)
        self.assertEqual(self.db.execute("SELECT disposition FROM connector_items").fetchone()[0],"saved")
        self.assertEqual(stage.show(LOCAL_OWNER,existing.candidate_id)["state"],"inbox")
        self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],0)

    def test_full_staging_allows_frozen_direct_save_but_holds_new_review_pages(self):
        from test_staging import action
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",admission_default="auto_save",
            settings={"backend":"twexapi","hybrid_threads":True,"accounts":[{"author_url":"https://x.com/Fixture",
            "media":"none","enabled":False,"include_thread":True,"initial_archive":{"method":"timeline","normal_processing":True}}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.archive_slice()  # balance
        self.s.get=lambda *_:json.dumps({"code":200,"status":node(42),"thread":[node(42)]}).encode()
        first=json.dumps({"data":[tweet()],"has_next_page":True,"next_cursor":"next"}).encode()
        second=json.dumps({"data":[tweet("43")],"has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",side_effect=[first,second]) as fetch:
            self.assertEqual(self.archive_slice()["pending"],1)
            stage,existing=self.fill_staging()
            definition=ScheduleDefinition.model_validate({**item["definition"],"admission_default":"stage"})
            self.s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            self.assertEqual(self.archive_slice("twexapi")["queued_pages"],0)
            for _ in range(6):
                job=self.archive_slice()
                if job["wait"]:
                    break
            self.assertEqual(job["counts"]["saved"],1,job)
            self.assertEqual(job["wait"]["reason"],"staging_capacity",job)
            self.assertEqual(fetch.call_count,1)
            stage.review(LOCAL_OWNER,action("free-slot",existing,"discard"))
            self.assertEqual(self.archive_slice()["pages"],2)
            self.assertEqual(fetch.call_args.kwargs["json_body"]["next_cursor"],"next")

    def test_full_staging_respects_selective_page_after_settings_change(self):
        from docsrc.core import admission_classifier as classifier
        from test_staging import action
        self.start_range(normal=True,admission="auto_save",rules={"standard":"all_relevant"})
        self.step(0)
        data=json.dumps({"data":[tweet()],"has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",return_value=data) as fetch:
            self.assertEqual(self.step(10)["pending"],1)
            stage,existing=self.fill_staging()
            # A classifier revision change sends an undecided frozen item to review,
            # even if the current source would otherwise save automatically.
            revision,config=classifier.settings(self.db,"reference")
            classifier.configure(self.s.library,LOCAL_OWNER,"reference",revision,config)
            waiting=self.step(20)
            self.assertEqual(waiting["wait"]["reason"],"staging_capacity",waiting)
            self.assertEqual(waiting["pending"],1)
            stage.review(LOCAL_OWNER,action("free-slot",existing,"discard"))
            resumed=self.step(51)
            self.assertEqual(resumed["counts"]["staged"],1)
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],0)

    def test_full_staging_does_not_block_archive_only(self):
        self.start_range(normal=False)
        stage,existing=self.fill_staging()
        self.assertEqual(self.complete_range()["counts"]["saved"],1)
        self.assertEqual(stage.show(LOCAL_OWNER,existing.candidate_id)["state"],"inbox")
        self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],0)

    def test_manual_range_normal_processing(self):
        self.start_range(normal=True)
        job=self.complete_range()
        self.assertEqual(job["counts"]["staged"],1)
        self.assertEqual(self.db.execute("SELECT disposition FROM connector_items").fetchone()[0],"staged")
        source=self.s.list(LOCAL_OWNER)[0]["authors"][0]
        self.assertIsNone(source["last_completed_end"])
        self.assertEqual(source["freshness"]["samples"],1)
        self.assertIsNone(source["freshness"]["latest_at"])

    def test_manual_range_normal_priority_overrides_connector_default(self):
        self.start_range(normal=True,admission="auto_save",rules={"standard":"none"})
        job=self.complete_range()
        self.assertEqual(job["counts"]["staged"],1)

    def test_live_priority_archive_uses_directory_not_polling_tier(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",
            policy={"admission":"automatic","archive":"none"},archive_by_priority={"high":"all"},
            settings={"accounts":[{"author_url":"https://x.com/Fixture","research_priority":"high",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        self.assertEqual(self.db.execute("SELECT disposition FROM connector_items").fetchone()[0],"saved")

    def test_manual_range_normal_auto_save(self):
        self.start_range(normal=True,admission="auto_save")
        job=self.complete_range()
        self.assertEqual(job["counts"]["saved"],1)
        self.assertEqual(self.db.execute("SELECT disposition FROM connector_items").fetchone()[0],"saved")
        self.assertEqual(self.s.list(LOCAL_OWNER)[0]["authors"][0]["live_totals"].get("saved",0),0)

    def test_adaptive_daily_check_yields_to_free_retry(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        first=self.poll()["authors"][0]
        self.assertNotIn("check_at",first["routing"])
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        member=root["author_schedule"]["https://x.com/fixture"]
        member["rate_per_day"]=1000
        member["freshness"]["suspect_since"]=archive.stamp(self.now)
        member["freshness"]["empty"]=2
        for _ in range(4):
            twitter_schedule.adaptive_failure(member,self.now)
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        self.now+=timedelta(hours=24)
        self.s.get=lambda *_:page()
        resumed=self.poll()["authors"][0]
        self.assertEqual(resumed["routing"]["failures"],0)
        self.assertEqual(resumed["routing"]["fx_pages"],2)
        self.assertFalse(self.calls)
        self.assertEqual(self.poll()["authors"][0]["routing"]["checks"],1)
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])

    def test_manual_poll_records_actual_hourly_gate_and_releases_on_auto(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.now+=timedelta(minutes=15)
        archive.set_quota(self.db,"twitter",self.now,240,10)
        with self.db:
            self.db.execute("UPDATE archive_provider_quota SET live_attempts=240 WHERE provider='twitter'")
        def attempt():
            return self.s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture")
        result=attempt()
        self.assertEqual(result["deferred_backend"],"twitter")
        self.assertEqual(result["deferred_until"],archive.stamp(self.now+timedelta(minutes=45)))
        self.assertEqual(result["wait_reason"],"hourly_cutoff")
        self.assertFalse(self.calls)
        restored=archive.set_quota(self.db,"twitter",self.now,None,10)
        self.assertEqual(restored["requests_per_hour"],7200)
        self.assertEqual(restored["live_attempts"],240)
        self.assertNotIn("deferred_reason",attempt())
        self.assertEqual(len(self.calls),1)
        self.assertIn(twex.FX,self.calls[0])
        run=self.s.live_polls.view("reference",item["generation"])[1]
        self.assertEqual((run["deferred_backend"],run["request_count"],run["request_limit"]),("twitter",240,240))

    def test_adaptive_disable_checks_preserves_paid_fallback(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","verification_hours":0,"accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        self.poll()
        self.now+=timedelta(days=8)
        self.assertNotIn("check_at",self.poll()["authors"][0]["routing"])
        self.assertNotIn(twex.BALANCE,self.calls)
        with patch.object(self.s,"get",side_effect=HTTPError(twex.FX,403,"",{},None)):
            self.assertEqual(self.poll()["authors"][0]["routing"]["fallbacks"],1)
        self.assertEqual(self.calls[-2:],[twex.BALANCE,twex.PAGE])

    def test_adaptive_routes_free_first_then_paid_and_probes_again(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        first=self.poll()["authors"][0]
        self.assertEqual(first["routing"]["fx_pages"],1)
        self.assertFalse(self.calls)
        def denied(url,*_):
            raise HTTPError(url,403,"Unavailable",{},None)
        self.s.get=denied
        paid=self.poll()["authors"][0]
        # The denied profile already triggered a privacy recheck. The
        # immediate fallback spends only the timeline request.
        self.assertEqual(self.calls,[twex.PAGE])
        self.assertEqual(paid["routing"]["fallbacks"],1)
        self.assertEqual(paid["effective_backend"],"twexapi")
        self.assertIsNone(paid["verify_since"])
        self.s.get=lambda *_:page(node(82,date=NOW+timedelta(minutes=61)))
        resumed=self.poll()["authors"][0]
        self.assertEqual(resumed["effective_backend"],"twitter")
        self.assertEqual(resumed["routing"]["fx_pages"],2)
        self.now+=timedelta(days=1)
        checked=self.poll()["authors"][0]
        self.assertNotIn("checks",checked["routing"])
        self.assertNotIn(twex.SEARCH,self.calls)

    def test_adaptive_suspicious_empty_waits_a_day_and_failed_check_cools_down(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        first=self.poll()["authors"][0]
        self.assertGreater(first["rate_per_day"],0)
        self.deny=HTTPError(twex.PAGE,503,"Unavailable",{},None)
        self.now+=timedelta(minutes=30)
        with patch.object(self.s,"get",return_value=page()) as free:
            self.s.poll(LOCAL_OWNER,"reference-twitter")
        self.assertEqual(free.call_count,2)
        self.assertTrue(free.call_args.args[0].endswith("/profile/Fixture"))
        self.s.get=lambda *_:page()
        suspect=self.poll()["authors"][0]
        self.assertEqual(suspect["freshness"]["status"],"suspected")
        self.assertEqual(suspect["routing"]["check_at"],archive.stamp(self.now+timedelta(days=1)))
        self.now+=timedelta(hours=23)
        recent=self.poll()["authors"][0]
        self.assertFalse(self.calls)
        self.now+=timedelta(minutes=30)
        failed=self.s.poll(LOCAL_OWNER,"reference-twitter")["authors"][0]
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])
        self.assertEqual(failed["last_completed_end"],recent["last_completed_end"])
        self.poll()
        self.assertEqual(self.calls.count(twex.PAGE),1)

    def test_freshness_fx_global_and_per_author_billing_defaults(self):
        from docsrc.connectors.twitter import TwitterSettings
        accounts=[{"author_url":"https://x.com/"+name,**settings} for name,settings in (
            ("Free",{}),("Adaptive",{"backend":"adaptive"}),("Paid",{"backend":"twexapi"}),
            ("On",{"verification_hours":48}),("Off",{"backend":"adaptive","verification_hours":0}))]
        def delays(**options):
            settings=TwitterSettings(accounts=accounts,**options)
            return [settings.verification_delay(a) for a in settings.accounts]
        self.assertEqual(delays(verification_scope="all",verification_hours=1),[1,1,0,48,0])
        self.assertEqual(delays(verification_hours=24),[0,24,0,48,0])
        self.assertEqual(delays(verification_scope="all"),[24,24,0,48,0])
        self.assertEqual(delays(verification_scope="all",verification_hours=0),[0,0,0,48,0])

    def test_freshness_maximum_inheritance_and_first_check_floor(self):
        from docsrc.connectors.twitter import TwitterSettings
        config=TwitterSettings(verification_scope="all",verification_hours=1,verification_max_hours=3,
            accounts=[{"author_url":"https://x.com/Free"},
                      {"author_url":"https://x.com/Hourly","verification_max_hours":1},
                      {"author_url":"https://x.com/Slow","verification_hours":12}])
        state={"freshness":{"suspect_since":archive.stamp(NOW),"quiet_checks":3}}
        for account,hours in zip(config.accounts,[3,1,12]):
            check=twitter_freshness.check_at(state,config.verification_delay(account),config.verification_limit(account))
            self.assertEqual(check,archive.stamp(NOW+timedelta(hours=hours)))

    def test_freshness_deleted_head_requires_repeated_nonempty_agreement(self):
        from types import SimpleNamespace
        latest=int(NOW.timestamp())
        state={"freshness":{"dates":[latest],"suspect_since":archive.stamp(NOW),
                            "fx_recovery":"failed","twex_head":{"at":latest,"ids":["500"]}}}
        def observe(backend,minutes,ids):
            page=SimpleNamespace(listing_backend=backend,live_page={},items=[],scanned=len(ids),
                                 filtered_page=False,eligible_head_ids=ids,
                                 eligible_times=[latest-600] if ids else [])
            window={"pages":0,"spot_check":backend=="twexapi","begin":archive.stamp(NOW)}
            twitter_freshness.observe(state,window,page,None,NOW+timedelta(minutes=minutes),late=0)
        observe("twexapi",0,["42"])
        observe("twexapi",5,["42"])
        observe("fxtwitter",10,["42"])
        self.assertIn("fx_recovery",state["freshness"])
        observe("twexapi",60,[])
        observe("twexapi",120,["42"])
        observe("fxtwitter",125,["42"])
        self.assertIn("fx_recovery",state["freshness"])
        state=json.loads(json.dumps(state))
        observe("twexapi",180,["42"])
        observe("fxtwitter",185,["43"])
        self.assertIn("fx_recovery",state["freshness"])
        observe("fxtwitter",190,["42"])
        self.assertNotIn("fx_recovery",state["freshness"])
        self.assertEqual(state["freshness"]["dates"][-1],latest)
        self.assertIsNone(twitter_freshness.check_at(state,1,1))

    def test_freshness_fx_one_hour_override_after_errors(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","accounts":[{"author_url":"https://x.com/Fixture",
                "verification_hours":1,"media":"none","include_thread":False}]}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        self.now+=timedelta(hours=1)
        due=self.now+timedelta(hours=1)
        with patch.object(self.s,"get",side_effect=HTTPError(twex.FX,500,"unavailable",{},None)):
            self.s.poll(LOCAL_OWNER,item["id"])
            self.now+=timedelta(minutes=30)
            source=self.s.poll(LOCAL_OWNER,item["id"])["authors"][0]
        self.assertEqual(source["freshness"]["check_at"],archive.stamp(due))
        self.assertFalse(self.calls)
        self.now=due
        checked=self.s.run_due(LOCAL_OWNER)[0]["authors"][0]
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])
        self.assertEqual(checked["freshness"]["check_at"],archive.stamp(due+timedelta(hours=2)))

        # Tighten an existing quiet episode while routine polling is slower.
        item=self.s.list(LOCAL_OWNER)[0]
        definition=item["definition"]
        definition["settings"]["accounts"][0].update(verification_max_hours=1,poll_interval_seconds=14400)
        self.s.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(definition),expected_revision=item["revision"])
        self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
        for hour in (1,2,3):
            self.now=due+timedelta(hours=hour,minutes=-30)
            self.assertEqual(self.s.due(backend="twitter"),[item["id"]])
            with patch.object(self.s,"get",side_effect=HTTPError(twex.FX,500,"unavailable",{},None)):
                self.s.run_due(LOCAL_OWNER)
            self.now=due+timedelta(hours=hour)
            self.assertEqual(self.s.due(backend="twexapi"),[item["id"]])
            def check(url,*args,**kwargs):
                if hour==2 and url==twex.PAGE:
                    self.calls.append(url)
                    post=dict(tweet("500"),created_at=(self.now-timedelta(minutes=1)).isoformat())
                    return json.dumps({"data":[post],"has_next_page":False}).encode()
                return self.read(url,*args,**kwargs)
            with patch.object(twex.network,"fetch",check):
                source=self.s.run_due(LOCAL_OWNER)[0]["authors"][0]
            self.assertEqual(source["freshness"]["check_at"],archive.stamp(self.now+timedelta(hours=1)))
            self.assertEqual(self.calls.count(twex.PAGE),hour+1)
        # The last Twex page was older. Keep the strongest paid evidence
        # across restarts and compare eligible IDs even outside intake.
        confirmed=due+timedelta(hours=2,minutes=-1)
        for result,reason in [(page(),"empty"),(page(node(42)),"stale"),
                              (page(node(501,date=confirmed)),"stale")]:
            self.now+=timedelta(minutes=5)
            self.s.get=lambda *_:result
            source=self.s.poll(LOCAL_OWNER,item["id"])["authors"][0]
            self.assertEqual(source["freshness"]["fx_recovery"],reason)
            self.assertEqual(source["freshness"]["check_at"],archive.stamp(due+timedelta(hours=4)))
        self.now=due+timedelta(hours=4)
        self.assertEqual(self.s.due(backend="twexapi"),[item["id"]])
        self.s.run_due(LOCAL_OWNER)
        self.assertEqual(self.calls.count(twex.PAGE),5)
        self.s=Scheduler(self.s.library,get=lambda *_:page(node(500,date=confirmed)),clock=lambda:self.now)
        self.now+=timedelta(minutes=5)
        recovered=self.s.poll(LOCAL_OWNER,item["id"])["authors"][0]
        self.assertIsNone(recovered["freshness"]["check_at"])
        self.assertNotIn("fx_recovery",recovered["freshness"])

    def test_freshness_legacy_dropped_failure_needs_newer_fx_head(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","verification_hours":1,"verification_max_hours":1,
                "verification_scope":"all","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        member=root["author_schedule"]["https://x.com/fixture"]
        member["freshness"].update(verified_at=archive.stamp(self.now),quiet=True,
            verified_count=None,unchanged=1,inconclusive=True)
        member["due_at"]=archive.stamp(self.now+timedelta(hours=4))
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?,due_at=?",(json.dumps(root),member["due_at"]))
        recover_interrupted_polls(self.db)
        saved=self.db.execute("SELECT counts,due_at FROM connector_runtime").fetchone()
        self.assertEqual(saved["due_at"],archive.stamp(self.now+timedelta(hours=1)))
        self.assertIn("fx_recovery",json.loads(saved["counts"])["author_schedule"]["https://x.com/fixture"]["freshness"])
        self.s=Scheduler(self.s.library,get=self.s.get,clock=lambda:self.now)
        status=self.s.list(LOCAL_OWNER)[0]["authors"][0]["freshness"]
        self.assertEqual(status["fx_recovery"],"unconfirmed")
        self.assertEqual(status["check_at"],archive.stamp(self.now+timedelta(hours=1)))
        self.assertEqual(self.poll()["authors"][0]["freshness"]["fx_recovery"],"stale")
        self.now+=timedelta(minutes=5)
        self.s.get=lambda *_:page(node(82,date=self.now-timedelta(minutes=1)))
        status=self.s.poll(LOCAL_OWNER,"reference-twitter")["authors"][0]["freshness"]
        self.assertNotIn("fx_recovery",status)
        self.assertIsNone(status["check_at"])
        self.assertFalse(self.calls)

    def test_freshness_fx_automatic_verification_survives_repeated_errors(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","verification_scope":"all","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        first=self.poll()["authors"][0]
        def errors(url,*_):
            raise HTTPError(url,500,"unavailable",{},None)
        self.s.get=errors
        due=self.now+timedelta(hours=25)
        for code in (500,404,503):
            self.now+=timedelta(hours=1)
            with patch.object(self.s,"get",side_effect=HTTPError(twex.FX,code,"unavailable",{},None)):
                source=self.s.poll(LOCAL_OWNER,item["id"])["authors"][0]
            self.assertEqual(source["error_code"],"http_"+str(code))
            self.assertEqual(source["last_completed_end"],first["last_completed_end"])
            self.assertEqual(source["effective_backend"],"twitter")
        self.assertEqual(source["freshness"]["check_at"],archive.stamp(due))
        self.assertFalse(self.calls)
        self.now=due
        self.assertEqual(self.s.due(backend="twitter"),[])
        self.assertEqual(self.s.due(backend="twexapi"),[item["id"]])
        checked=self.s.run_due(LOCAL_OWNER)[0]["authors"][0]
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])
        self.assertEqual(checked["effective_backend"],"twitter")
        self.assertEqual(checked["freshness"]["check_at"],archive.stamp(due+timedelta(days=2)))
        self.now+=timedelta(hours=1)
        self.s.poll(LOCAL_OWNER,item["id"])
        self.assertEqual(self.calls.count(twex.PAGE),1)

    def test_freshness_fx_missing_key_and_opt_out_keep_due_checks_free(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","verification_scope":"all","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        self.s.get=lambda *_:page()
        self.poll()
        self.poll()
        self.now+=timedelta(days=2)
        with patch.object(twex,"configured",return_value=False):
            source=self.poll()["authors"][0]
            self.assertEqual(source["effective_backend"],"twitter")
            self.assertTrue(source["freshness"]["check_at"])
        definition=item["definition"]
        definition["settings"]["accounts"][0]["verification_hours"]=0
        self.s.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(definition),expected_revision=item["revision"])
        self.assertIsNone(self.poll()["authors"][0]["freshness"]["check_at"])
        self.assertFalse(self.calls)

    def test_freshness_fx_override_resumes_paid_cursor_after_limit_and_restart(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"verification_hours":0,"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture",
                "backend":"fxtwitter","verification_hours":48,"catchup_pages":1,"media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        self.s.get=lambda *_:page()
        self.poll()
        prior=self.poll()["authors"][0]
        self.assertEqual(prior["freshness"]["check_at"],archive.stamp(self.now+timedelta(hours=48)))
        self.now+=timedelta(hours=47)
        last=self.poll()["authors"][0]
        self.assertFalse(self.calls)
        cursors=[]
        def sample(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            self.calls.append(url)
            cursors.append(kw["json_body"].get("next_cursor"))
            i=len(cursors)
            return json.dumps({"data":[dict(tweet(str(81+i)),created_at=(NOW+timedelta(minutes=135-15*i)).isoformat())],
                               "has_next_page":i<3,"next_cursor":"private-"+str(i)}).encode()
        self.enterContext(patch.object(twex.network,"fetch",side_effect=sample))
        checked=self.poll()["authors"][0]
        self.assertGreater(checked["last_completed_end"],last["last_completed_end"])
        self.assertEqual(checked["last_completed_end"],checked["live_checked_at"])
        self.assertEqual(checked["effective_backend"],"twexapi")
        self.assertEqual(checked["freshness"]["status"],"behind")
        self.assertEqual(checked["intake_progress"]["discovered"],2)
        self.assertEqual(checked["discovery"]["latest_origin"],"verification")
        self.assertEqual(checked["discovery"]["latest_observed_at"],archive.stamp(self.now))
        self.s=Scheduler(self.s.library,get=self.s.get,clock=lambda:self.now)
        limited=self.poll()["authors"][0]
        self.assertEqual(cursors,[None,"private-1"])
        self.assertEqual(limited["effective_backend"],"twitter")
        self.assertTrue(limited["freshness"]["catchup"]["paused"])
        self.assertEqual(limited["live_checked_at"],checked["live_checked_at"])
        self.assertEqual(limited["last_completed_end"],checked["last_completed_end"])
        self.assertNotIn("private-",json.dumps(limited))
        due=self.now+timedelta(hours=48)
        self.assertEqual(limited["freshness"]["catchup"]["next_at"],archive.stamp(due))
        def broken(url,*args):
            self.assertNotIn("private-",url)
            raise HTTPError(url,500,"unavailable",{},None)
        self.s.get=broken
        self.now+=timedelta(hours=12)
        self.s.poll(LOCAL_OWNER,"reference-twitter")
        self.assertEqual(len(cursors),2)
        self.s=Scheduler(self.s.library,get=broken,clock=lambda:self.now)
        self.now=due
        resumed=self.poll()["authors"][0]
        self.assertEqual(cursors,[None,"private-1","private-2"])
        self.assertEqual(resumed["intake_progress"]["discovered"],4)
        self.assertEqual(resumed["live_totals"]["staged"],4)
        self.assertEqual(resumed["last_completed_end"],checked["live_checked_at"])
        self.assertNotIn("catchup",resumed["freshness"])
        # The older cursor finished after the next head check became due.
        # Failed FxTwitter reads cannot clear that check.
        self.assertEqual(resumed["effective_backend"],"twexapi")
        self.assertLessEqual(resumed["freshness"]["check_at"],archive.stamp(self.now))
        self.poll()
        self.assertEqual(cursors,[None,"private-1","private-2",None])
        self.assertNotIn(twex.SEARCH,self.calls)

    def test_live_totals_accumulate_repeats_and_seed_old_installations_once(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",admission_default="auto_save",
            settings={"backend":"fxtwitter","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=29)))
        self.poll()
        expected={"saved":1,"replayed":1,"pending":0}
        self.assertEqual(self.poll()["authors"][0]["live_totals"],expected)
        self.s.get=lambda *_:page()
        self.assertEqual(self.poll()["authors"][0]["live_totals"],expected)
        rows=self.timeline(self.s.list(LOCAL_OWNER)[0])["segments"]
        self.assertEqual([r["evidence"] for r in rows if r["kind"]=="live"],["fxtwitter"])
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        root["author_schedule"]["https://x.com/fixture"].pop("live_totals")
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        for _ in range(2):
            recover_interrupted_polls(self.db)
            self.assertEqual(self.s.list(LOCAL_OWNER)[0]["authors"][0]["live_totals"],
                             dict(expected,estimated=True,replayed=0))

    def test_freshness_whole_gap_upgrades_old_tail_and_interleaves_free_head_across_restarts(self):
        from docsrc.core.io_steps import run_inline
        # Exercise crossing the rolling cursor history size without a long test.
        self.enterContext(patch("docsrc.connectors.twitter.MAX_SCAN_PAGES",4))
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",admission_default="auto_save",
            settings={"backend":"fxtwitter","catchup_pages":37,"accounts":[{"author_url":"https://x.com/Fixture",
                "catchup_pages":0,"media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=29)))
        first=self.poll()["authors"][0]
        cursors=[]
        def sample(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            i=len(cursors)
            return json.dumps({"data":[dict(tweet(str(90+i)),created_at=(NOW+timedelta(minutes=180-5*i)).isoformat())],
                               "has_next_page":i<13,"next_cursor":"private-"+str(i)}).encode()
        self.enterContext(patch.object(twex.network,"fetch",side_effect=sample))
        self.now=NOW+timedelta(hours=3)
        head=self.now
        checked=run_inline(self.s.poll_steps(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture",verify=True),
                           provider_reads=True)
        rows=self.timeline(checked)["segments"]
        gap=next(r for r in rows if r["kind"]=="catchup")
        self.assertEqual(datetime.fromisoformat(gap["end"]),head-timedelta(minutes=5))
        self.assertEqual(next(r for r in rows if r["kind"]=="verified")["posts"],1)
        # Recreate the stored shape before live and paid checkpoints were split.
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        state=root["author_schedule"]["https://x.com/fixture"]
        state["last_completed_end"]=first["last_completed_end"]
        for key in ("gap_begin","live_due_at"):
            state["verification_tail"].pop(key)
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        recover_interrupted_polls(self.db)
        self.s=Scheduler(self.s.library,get=lambda *_:page(node(88,date=head+timedelta(minutes=8))),clock=lambda:self.now)
        self.now+=timedelta(minutes=10)
        live=self.s.poll(LOCAL_OWNER,item["id"])["authors"][0]
        self.assertEqual(cursors,[None])
        self.assertEqual(datetime.fromisoformat(live["window_summary"]["begin"]),head-twitter_schedule.TIMELINE_OVERLAP)
        self.assertEqual(live["last_completed_end"],archive.stamp(self.now))
        self.assertEqual(live["freshness"]["catchup_pages"],0)
        self.now+=timedelta(seconds=30)
        live=self.s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture")["authors"][0]
        self.assertEqual(cursors,[None])
        self.assertEqual(live["last_completed_end"],archive.stamp(self.now))
        for i in range(12):
            if i==5:
                recover_interrupted_polls(self.db)
                self.s=Scheduler(self.s.library,get=self.s.get,clock=lambda:self.now)
            self.now+=timedelta(seconds=10)
            if i==7:
                class Stopped(BaseException):
                    pass
                with patch.object(self.s,"_admit_steps",side_effect=Stopped),self.assertRaises(Stopped):
                    self.s.poll(LOCAL_OWNER,item["id"])
                recover_interrupted_polls(self.db)
                self.s=Scheduler(self.s.library,get=self.s.get,clock=lambda:self.now)
                self.assertTrue(self.s.list(LOCAL_OWNER)[0]["authors"][0]["pending_batch"])
                self.now+=timedelta(seconds=10)
            current=self.s.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(current["error_code"])
            status=current["authors"][0]
            self.assertEqual(status["last_completed_end"],live["last_completed_end"])
            self.assertEqual(status["live_checked_at"],live["live_checked_at"])
            if i<11:
                self.assertEqual(datetime.fromisoformat(status["freshness"]["catchup"]["gap_end"]),
                                 head-timedelta(minutes=5*(i+2)))
        self.assertEqual(cursors,[None]+["private-"+str(i) for i in range(1,13)])
        self.assertNotIn("catchup",status["freshness"])
        self.assertNotIn("catchup",[r["kind"] for r in self.timeline(current)["segments"]])
        self.assertEqual(status["intake_progress"]["discovered"],15)

    def test_freshness_empty_gap_page_keeps_cursor_and_pauses_paid_requests(self):
        from docsrc.core.io_steps import run_inline
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","catchup_pages":0,"accounts":[{"author_url":"https://x.com/Fixture",
                "verification_hours":24,"media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        cursors=[]
        def sample(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            i=len(cursors)
            data=[] if i==2 else [dict(tweet(str(81+i)),created_at=(NOW+timedelta(minutes=25-i)).isoformat())]
            return json.dumps({"data":data,"has_next_page":i<3,"next_cursor":"private-"+str(i)}).encode()
        self.enterContext(patch.object(twex.network,"fetch",side_effect=sample))
        def manual():
            self.now+=timedelta(minutes=30)
            return run_inline(self.s.poll_steps(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture",
                              verify=True),provider_reads=True)
        self.assertTrue(any(r["kind"]=="catchup" for r in self.timeline(manual())["segments"]))
        paused=self.poll()
        self.assertTrue(paused["authors"][0]["freshness"]["catchup"]["blocked"])
        self.assertNotIn("private-",json.dumps(paused))
        recover_interrupted_polls(self.db)
        self.now+=timedelta(days=2)
        self.assertTrue(any(r["kind"]=="catchup" for r in self.timeline(self.poll())["segments"]))
        self.assertEqual(cursors,[None,"private-1"])
        self.assertNotIn("catchup",manual()["authors"][0]["freshness"])
        self.assertEqual(cursors,[None,"private-1","private-1"])

    def test_freshness_upgrade_preserves_old_off_and_new_zero_across_restarts(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"catchup_pages":0,"accounts":[{"author_url":"https://x.com/Fixture","catchup_pages":0}]}))
        recover_interrupted_polls(self.db)
        self.assertEqual(self.s.list(LOCAL_OWNER)[0]["authors"][0]["freshness"]["catchup_pages"],0)
        with self.db:
            self.db.execute("UPDATE connector_instances SET definition=json_remove(definition,'$.settings.catchup_version')")
        for _ in range(2):
            recover_interrupted_polls(self.db)
            settings=self.s.list(LOCAL_OWNER)[0]["definition"]["settings"]
            self.assertEqual(settings["catchup_pages"],-1)
            self.assertEqual(settings["accounts"][0]["catchup_pages"],-1)

    def test_freshness_sample_crossing_known_head_needs_no_extra_page(self):
        from docsrc.core.io_steps import run_inline
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=29)))
        self.poll()
        self.now+=timedelta(hours=25)
        def sample(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            self.calls.append(url)
            return json.dumps({"data":[dict(tweet(str(i)),created_at=(NOW+timedelta(minutes=m)).isoformat())
                                       for i,m in [(82,60),(80,10)]],
                               "has_next_page":True,"next_cursor":"unused"}).encode()
        self.enterContext(patch.object(twex.network,"fetch",side_effect=sample))
        checked=run_inline(self.s.poll_steps(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture",
                           verify=True),provider_reads=True)["authors"][0]
        self.assertNotIn("catchup",checked["freshness"])
        self.assertEqual(checked["last_completed_end"],archive.stamp(self.now))
        self.assertEqual(checked["intake_progress"]["discovered"],3)
        self.poll()
        self.assertEqual(self.calls.count(twex.PAGE),1)

    def test_freshness_manual_catchup_stops_at_limit_then_continues_without_rewinding_live(self):
        from docsrc.core.io_steps import run_inline
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","verification_hours":0,"catchup_pages":1,
                "accounts":[{"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        cursors=[]
        def sample(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            i=len(cursors)
            if i>1:
                root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
                tail=root["author_schedule"]["https://x.com/fixture"]["verification_tail"]
                self.assertEqual(tail["used"],1)
                self.assertEqual(tail["cursor"]["cursor"],"twexapi:"+cursors[-1])
            return json.dumps({"data":[dict(tweet(str(81+i)),created_at=(NOW+timedelta(minutes=29-i)).isoformat())],
                               "has_next_page":i<3,"next_cursor":"private-"+str(i)}).encode()
        self.enterContext(patch.object(twex.network,"fetch",side_effect=sample))
        def manual():
            self.now+=timedelta(minutes=30)
            return run_inline(self.s.poll_steps(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture",verify=True),
                              provider_reads=True)["authors"][0]
        self.assertEqual(manual()["freshness"]["catchup"]["used"],0)
        limited=self.poll()["authors"][0]
        self.assertIsNone(limited["freshness"]["catchup"]["next_at"])
        self.now+=timedelta(days=8)
        newer=self.poll()["authors"][0]
        self.assertEqual(cursors,[None,"private-1"])
        resumed=manual()
        self.assertEqual(cursors,[None,"private-1","private-2"])
        self.assertNotIn("catchup",resumed["freshness"])
        self.assertEqual(resumed["last_completed_end"],newer["last_completed_end"])
        self.assertEqual(resumed["live_checked_at"],newer["live_checked_at"])

    def test_freshness_learns_live_page_times_and_cancels_check_when_activity_resumes(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","verification_hours":1,"accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        timeline=page(*(node(100+i,date=NOW-timedelta(hours=i)) for i in range(25)),
                      node(130,date=NOW+timedelta(minutes=1),text="RT @other: skipped"))
        self.s.get=lambda *_:timeline
        active=self.poll()["authors"][0]
        self.assertEqual(active["freshness"]["p99_seconds"],3600)
        self.assertEqual(active["freshness"]["samples"],25)
        self.now+=timedelta(hours=4)
        quiet=self.poll()["authors"][0]
        self.assertEqual(quiet["freshness"]["status"],"suspected")
        self.assertEqual(quiet["routing"]["check_at"],archive.stamp(self.now+timedelta(hours=1)))
        self.now+=timedelta(minutes=29)
        self.s.get=lambda *_:page(node(202,date=self.now-timedelta(minutes=2)))
        current=self.poll()["authors"][0]
        self.assertNotIn("check_at",current["routing"])
        self.assertEqual(current["freshness"]["status"],"normal")
        self.now+=timedelta(hours=2)
        self.poll()
        self.assertFalse(self.calls)

    def test_freshness_prolific_author_overnight_across_utc_midnight(self):
        from types import SimpleNamespace
        # UTC+10 author posts between 07:00 and 21:00 local time.
        midnight=int(NOW.replace(hour=0).timestamp())
        model={"dates":[midnight+6*3600]}
        for day in range(10,0,-1):
            twitter_freshness.add_history(model,[midnight-day*86400+hour*3600+minute*60
                for hour in (*range(11),21,22,23) for minute in range(0,60,2)])
        self.assertLess(model["history"][-1]-model["history"][0],86400)
        state={"freshness":json.loads(json.dumps(model))}
        night=NOW.replace(hour=17)
        info=twitter_freshness.describe(state,night)
        self.assertEqual(info["pattern_source"],"history")
        self.assertEqual(info["pattern_days"],8)
        self.assertTrue(info["quiet_hours"])
        self.assertEqual(len(info["hourly_rates"]),24)
        self.assertIn(17,info["quiet_hours_utc"])
        self.assertNotIn(1,info["quiet_hours_utc"])
        self.assertGreater(info["hourly_rates"][1],info["hourly_rates"][17])
        self.assertEqual(info["status"],"normal")
        self.assertEqual(twitter_freshness.describe(state,night+timedelta(hours=7))["status"],"quiet")
        page=SimpleNamespace(live_page={},listing_backend="fxtwitter",eligible_times=[],
                             items=[],scanned=0,filtered_page=False)
        for _ in range(2):
            twitter_freshness.observe(state,{"pages":0},page,None,night,late=0)
        self.assertEqual(twitter_freshness.describe(state,night)["reason"],"empty")

    def test_freshness_weights_sleep_and_active_hours_from_existing_evidence(self):
        from types import SimpleNamespace
        midnight=NOW.replace(hour=0)
        head=int(midnight.timestamp())
        history=[head-day*86400+hour*3600 for day in range(9,0,-1) for hour in range(9,22)]
        for posting in (None,{"exposure":[8]*24,"posts":[0]*9+[8]*13+[0]*2}):
            model={"dates":[head]}
            twitter_freshness.add_history(model,history)
            state={"freshness":model,"posting":posting}
            page=SimpleNamespace(live_page={},listing_backend="fxtwitter",eligible_times=[head],
                                 items=[],scanned=1,filtered_page=False)
            for hour,status in ((7,"normal"),(21,"suspected")):
                now=midnight+timedelta(hours=hour)
                twitter_freshness.observe(state,{"pages":0},page,None,now,late=0)
                result=twitter_freshness.describe(state,now)
                self.assertEqual(result["status"],status)
                if hour==7:
                    self.assertLess(result["expected_posts"],1)
                    self.assertIsNone(twitter_freshness.check_at(state,1))
                else:
                    self.assertGreater(result["expected_posts"],9)
                    self.assertEqual(result["reason"],"silence")
            self.assertAlmostEqual(twitter_freshness.describe(state,midnight+timedelta(days=2))["expected_posts"],26)

    def test_freshness_remembers_a_day_even_if_the_latest_256_posts_are_recent(self):
        now=int(NOW.timestamp())
        model={"dates":[now-i*60 for i in reversed(range(256))]}
        state={"freshness":model}
        self.assertEqual(twitter_freshness.describe(state,NOW)["status"],"learning")
        twitter_freshness.add_history(model,[now-86400])
        result=twitter_freshness.describe(state,NOW)
        self.assertEqual(result["status"],"normal")
        self.assertEqual(result["samples"],256)
        self.assertEqual(result["p99_seconds"],60)

    def test_freshness_recovers_saved_history_once_without_advancing_live_state(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",admission_default="auto_save",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.now+=timedelta(hours=26)
        self.s.get=lambda *_:page(*(node(100+i,date=NOW+timedelta(hours=i+1)) for i in range(25)))
        source=self.poll()["authors"][0]
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        root["author_schedule"]["https://x.com/fixture"].pop("freshness")
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        recover_interrupted_polls(self.db)
        recovered=self.s.list(LOCAL_OWNER)[0]["authors"][0]
        self.assertEqual(recovered["freshness"]["samples"],25)
        self.assertEqual(recovered["freshness"]["p99_seconds"],3600)
        self.assertEqual(recovered["freshness"]["status"],"normal")
        self.assertEqual(recovered["last_completed_end"],source["last_completed_end"])
        self.assertEqual(recovered["discovery"],source["discovery"])
        with patch("docsrc.connectors.twitter_timeline._records",side_effect=AssertionError):
            recover_interrupted_polls(self.db)
        self.assertFalse(self.calls)

    def test_freshness_reuses_staged_publication_times_for_the_right_author(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/"+name,
                "media":"none","include_thread":False} for name in ("Fixture","Other")]}))
        published=NOW+timedelta(minutes=1)
        ident=(int(published.timestamp()*1000)-1288834974657)<<22
        self.s.get=lambda *_:page(node(ident,date=published))
        self.poll()
        self.assertEqual(self.db.execute("SELECT disposition FROM connector_items").fetchone()[0],"staged")
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        for member in root["author_schedule"].values():
            member.pop("freshness",None)
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        recover_interrupted_polls(self.db)
        sources=self.s.list(LOCAL_OWNER)[0]["authors"]
        self.assertEqual([s["freshness"]["samples"] for s in sources],[1,0])
        self.assertFalse(self.calls)

    def test_freshness_existing_suppression_retries_from_old_verification(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        member=root["author_schedule"]["https://x.com/fixture"]
        member["freshness"].update(checked_episode=True,verified_at=archive.stamp(self.now),quiet=True,
                                   inconclusive=True,missed=0)
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        due=self.now+timedelta(hours=48)
        self.now=due-timedelta(hours=1)
        self.assertEqual(self.poll()["authors"][0]["routing"]["check_at"],archive.stamp(due))
        self.assertFalse(self.calls)
        self.poll()
        self.assertEqual(self.calls.count(twex.PAGE),1)

    def test_freshness_cached_count_and_inconclusive_check_hold_watermark_and_spend(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        counts={"https://x.com/fixture":12}
        self.s.twitter_counts=lambda _:counts
        self.poll()
        counts["https://x.com/fixture"]+=2
        self.now+=timedelta(hours=5)
        self.poll()
        prior=self.poll()["authors"][0]
        self.assertEqual(prior["freshness"]["reason"],"profile")
        self.assertEqual(prior["statuses_count"],14)
        # Older installations kept the last reported total in the freshness model.
        with self.db:
            self.db.execute("""UPDATE connector_runtime SET counts=json_remove(counts,
                '$.author_schedule."https://x.com/fixture".statuses_count')""")
        self.assertEqual(self.s.list(LOCAL_OWNER)[0]["authors"][0]["statuses_count"],14)
        self.assertFalse(self.calls)
        self.now+=timedelta(days=1)
        def empty(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            self.calls.append(url)
            return b'{"data":[],"has_next_page":false}'
        with patch.object(twex.network,"fetch",side_effect=empty):
            checked=self.poll()["authors"][0]
        self.assertEqual(checked["freshness"]["status"],"inconclusive")
        self.assertEqual(checked["last_completed_end"],prior["last_completed_end"])
        with patch.object(twex.network,"fetch",side_effect=empty):
            for i,hours in enumerate((48,96,168,168),1):
                due=self.now+timedelta(hours=hours)
                self.assertEqual(checked["routing"]["check_at"],archive.stamp(due))
                self.now=due-timedelta(hours=1)
                self.poll()
                self.assertEqual(self.calls.count(twex.PAGE),i)
                checked=self.poll()["authors"][0]
                self.assertEqual(self.calls.count(twex.PAGE),i+1)
        earliest=self.now+timedelta(days=1)
        counts["https://x.com/fixture"]+=1
        self.assertEqual(self.poll()["authors"][0]["routing"]["check_at"],archive.stamp(earliest))
        self.s.get=lambda *_:page(node(82,date=self.now-timedelta(minutes=2)))
        self.assertNotIn("check_at",self.poll()["authors"][0]["routing"])
        self.assertEqual(self.calls.count(twex.PAGE),5)

    def test_freshness_free_recovery_processes_posts_hidden_by_empty_heads(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"adaptive","accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        self.s.get=lambda *_:page()
        self.poll()
        self.poll()
        self.s.get=lambda *_:page(node(82,date=NOW+timedelta(minutes=40)))
        source=self.poll()["authors"][0]
        self.assertEqual(source["intake_progress"]["discovered"],2)
        self.assertNotIn("check_at",source["routing"])
        self.assertNotIn("empty_since",source["freshness"])
        self.assertFalse(self.calls)

    def test_freshness_recommendation_expiry_and_clean_history(self):
        from docsrc.connectors import twitter_bulk as bulk
        key="https://x.com/fixture"
        def ago(days):
            return archive.stamp(NOW-timedelta(days=days))
        state=dict(created_at=ago(100),freshness={},verification_incidents=[
            dict(at=ago(day),missed=1,hours=0) for day in (12,10)])
        root=dict(author_schedule={key:state},freshness_runs=[])
        source=dict(author_url=key,configured_backend="twitter",enabled=True,protected=False,freshness={"can_verify":False})
        view=dict(authors=[source],definition={"settings":{}},generation="g",revision=1)
        def advice(now=NOW):
            bulk.project(view,root,now)
            return view["freshness_actions"].get("apply",{}).get("sources",[])
        self.assertEqual(advice()[0]["last_miss"],ago(10))
        self.assertFalse(advice(NOW+timedelta(days=21)))
        model=state["freshness"]
        model.update(suspect_since=ago(15),fx_recovery="stale")
        self.assertTrue(advice(NOW+timedelta(days=40)))
        for day in (2,4,6):
            row=dict(membership=state["created_at"],backend="twitter",pages=1,continued=False,
                     status="current",missed=0,at=ago(day))
            root["freshness_runs"].append(dict(started_at=ago(day+1),sources={key:row}))
        model.update(verified_at=ago(2),missed=0,inconclusive=False)
        self.assertEqual(advice()[0]["clean_checks"],3)
        model.pop("fx_recovery")
        self.assertTrue(advice())
        state.update(discovery=dict(latest_origin="live",latest_observed_at=ago(1)),
                     timeline_checked={"twitter":ago(1)})
        self.assertFalse(advice())
        row["status"]="inconclusive"
        self.assertEqual(advice()[0]["clean_checks"],2)
        bulk.preserve_history(root,key)
        root["freshness_runs"].clear()
        model.update(verified_at=ago(0.5),inconclusive=True)
        bulk.record_check(root,key,ago(0.5),0)
        self.assertEqual(advice()[0]["clean_checks"],2)
        model.update(verified_at=ago(0.2),inconclusive=False)
        bulk.record_check(root,key,ago(0.2),0)
        self.assertFalse(advice())
        model.update(verified_at=ago(0),missed=10)
        bulk.record_check(root,key,ago(0),10)
        self.assertEqual(advice()[0]["clean_checks"],0)

    def test_freshness_recommendation_automatic_outage_and_legacy(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","verification_scope":"all","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        for hours in (1,20):
            self.now+=timedelta(hours=hours)
            with patch.object(self.s,"get",side_effect=HTTPError(twex.FX,500,"unavailable",{},None)):
                self.s.poll(LOCAL_OWNER,item["id"])
        self.now+=timedelta(hours=30)
        self.assertNotIn("apply",self.s.list(LOCAL_OWNER)[0]["freshness_actions"])
        def sample(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            return json.dumps({"data":[dict(tweet(str(i)),created_at=(NOW+timedelta(hours=h)).isoformat())
                for i,h in [(82,50),(83,12)]],"has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",side_effect=sample):
            self.s.run_due(LOCAL_OWNER)
        def advice():
            view=self.s.list(LOCAL_OWNER)[0]
            self.assertFalse(view["freshness_runs"])
            return view["freshness_actions"]["apply"]["sources"][0]
        self.assertEqual(advice()["missed"],1)
        self.assertGreaterEqual(advice()["hours"],48)
        root=json.loads(self.db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
        member=root["author_schedule"]["https://x.com/fixture"]
        self.assertEqual(len(member.pop("verification_incidents")),1)
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        self.s=Scheduler(self.s.library,get=self.s.get,clock=lambda:self.now)
        self.assertEqual(advice()["incidents"],1)
        member["freshness"].update(suspect_since=archive.stamp(self.now),missed=10)
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        self.assertEqual(advice()["peak"],10)
        self.assertEqual(advice()["hours"],0)
        member["freshness"]["missed"]=1
        with self.db:
            self.db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(root),))
        self.assertNotIn("apply",self.s.list(LOCAL_OWNER)[0]["freshness_actions"])
        self.now+=timedelta(minutes=10)
        from docsrc.core.io_steps import run_inline
        def manual(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            return json.dumps({"data":[dict(tweet("84"),created_at=(NOW+timedelta(hours=49)).isoformat())],
                               "has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",side_effect=manual):
            run_inline(self.s.poll_steps(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture",
                       verify=True),provider_reads=True)
        self.assertEqual(advice()["incidents"],2)
        self.assertEqual(advice()["missed"],2)

    def test_freshness_bulk_cursor_after_restart(self):
        from types import SimpleNamespace
        from docsrc.connectors import twitter_bulk
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","verification_hours":0,"catchup_pages":0,
                "accounts":[{"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        self.poll()
        self.s.get=lambda *_:page()
        self.poll()
        self.poll()
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        cursors=[]
        def sample(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            i=len(cursors)
            return json.dumps({"data":[dict(tweet(str(81+i)),created_at=(NOW+timedelta(minutes=45 if i==1 else 1)).isoformat())],
                "has_next_page":i==1,"next_cursor":"paid-one" if i==1 else None}).encode()
        self.enterContext(patch.object(twex.network,"fetch",side_effect=sample))
        def action(name):
            v=self.s.list(LOCAL_OWNER)[0]
            options=v["freshness_actions"]
            token=options.get("control") or options[name]["digest"]
            return twitter_bulk.control(self.s,LOCAL_OWNER,item["id"],SimpleNamespace(action="freshness_"+name,
                generation=v["generation"],revision=v["revision"],digest=token))
        def advance():
            self.now+=timedelta(seconds=20)
            self.background_step("twexapi")
            return self.s.list(LOCAL_OWNER)[0]["freshness_runs"][0]
        action("start")
        action("cancel")
        self.assertEqual(advance()["status"],"cancelled")
        self.assertFalse(cursors)
        action("retry")
        self.assertEqual(advance()["status"],"running")
        action("pause")
        recover_interrupted_polls(self.db)
        self.s=Scheduler(self.s.library,get=self.s.get,clock=lambda:self.now)
        self.assertEqual(advance()["status"],"paused")
        self.assertEqual(cursors,[None])
        action("resume")
        report=advance()
        self.assertEqual(cursors,[None,"paid-one"])
        self.assertEqual(report["status"],"completed")
        self.assertEqual(next(iter(report["sources"].values()))["pages"],2)

    def test_freshness_bulk_restart_retry_and_recommendation(self):
        from types import SimpleNamespace
        from docsrc.connectors import twitter_bulk
        from docsrc.core.io_steps import run_inline
        urls=["https://x.com/Fixture","https://x.com/Other"]
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","verification_hours":0,"accounts":[
                {"author_url":url,"media":"none","include_thread":False} for url in urls]}))
        def view():
            return self.s.list(LOCAL_OWNER)[0]
        def action(name):
            v=view()
            options=v["freshness_actions"]
            token=options["control"] if name in ("pause","resume","cancel") else options[name]["digest"]
            return twitter_bulk.control(self.s,LOCAL_OWNER,item["id"],SimpleNamespace(action="freshness_"+name,
                generation=v["generation"],revision=v["revision"],digest=token))
        def advance():
            self.now+=timedelta(seconds=20)
            run_inline(self.s.run_due_steps(LOCAL_OWNER,backend="twexapi"),provider_reads=True)
            return view()["freshness_runs"][0]
        for i,url in enumerate(urls):
            self.s.get=lambda *_:page(node(81+i,author=url.split("/")[-1],date=NOW+timedelta(minutes=2)))
            self.now+=timedelta(minutes=10)
            self.s.poll(LOCAL_OWNER,item["id"],author_url=url)
            self.s.get=lambda *_:page()
            for _ in range(2):
                self.now+=timedelta(minutes=10)
                self.s.poll(LOCAL_OWNER,item["id"],author_url=url)
        checks=[]
        def sample(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            checks.append(kw["json_body"])
            n=len(checks)
            return json.dumps({"data":[] if n==2 else [dict(tweet(str(180+n)),user=node(1,"other" if n in (2,3,5) else "fixture")["author"],
                created_at=(NOW+timedelta(minutes=4+n)).isoformat())],"has_next_page":False}).encode()
        self.enterContext(patch.object(twex.network,"fetch",side_effect=sample))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.assertEqual(view()["freshness_actions"]["start"]["count"],2)
        action("start")
        self.assertEqual(advance()["status"],"running")
        self.assertEqual(len(checks),1)
        action("pause")
        recover_interrupted_polls(self.db)
        self.s=Scheduler(self.s.library,get=self.s.get,clock=lambda:self.now)
        self.assertEqual(advance()["status"],"paused")
        action("resume")
        report=advance()
        self.assertEqual(report["status"],"completed",report)
        self.assertEqual(len(checks),2)
        self.assertEqual([r["status"] for r in report["sources"].values()],["recovered","inconclusive"])
        self.assertEqual(view()["freshness_actions"]["retry"]["count"],1)
        action("retry")
        self.assertEqual(advance()["status"],"completed")
        self.assertEqual(len(checks),3)
        self.assertEqual(len(view()["freshness_runs"]),2)
        self.assertNotIn("retry",view()["freshness_actions"])
        action("start")
        advance()
        advance()
        self.assertIn("apply",view()["freshness_actions"])
        action("apply")
        self.assertEqual(view()["authors"][0]["configured_backend"],"twexapi")

    def test_freshness_one_paid_page_processes_late_posts_and_preserves_live_progress(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
            settings={"backend":"fxtwitter","catchup_pages":-1,"accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":False}]}))
        self.s.get=lambda *_:page(node(81,date=NOW+timedelta(minutes=2)))
        first=self.poll()["authors"][0]
        self.now+=timedelta(hours=30)
        def sample(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            self.calls.append(url)
            return json.dumps({"data":[dict(tweet("82"),created_at=(NOW+timedelta(minutes=5)).isoformat())],
                               "has_next_page":True,"next_cursor":"paid-only"}).encode()
        from docsrc.core.io_steps import run_inline
        with patch.object(twex.network,"fetch",side_effect=sample):
            checked=run_inline(self.s.poll_steps(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture",
                               verify=True),provider_reads=True)["authors"][0]
        self.assertEqual(checked["last_completed_end"],first["last_completed_end"])
        self.assertEqual(checked["freshness"]["status"],"behind")
        self.assertEqual(checked["freshness"]["missed"],1)
        self.assertEqual(checked["intake_progress"]["discovered"],2)
        self.assertEqual(checked["effective_backend"],"twitter")
        self.s.get=lambda *_:page(node(82,date=NOW+timedelta(minutes=5)))
        recovered=self.poll()["authors"][0]
        self.assertEqual(recovered["freshness"]["status"],"recovered")
        self.assertEqual(recovered["intake_progress"]["discovered"],2)
        self.assertEqual(self.calls.count(twex.PAGE),1)

    def buffered_backfill(self,width=3,*,repeat=False,topup=False):
        from docsrc.core.io_steps import run_inline
        from docsrc.connectors.scheduler import recover_interrupted_polls
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="auto_save",settings={"backend":"adaptive","hybrid_threads":True,
            "archive_buffer_pages":width,"accounts":[{"author_url":"https://x.com/Fixture","media":"none"}]}))
        if topup:
            self.balance=0
            self.s.get=lambda *_:page()
            self.assertIn("history_retry",self.poll()["authors"][0])
            self.balance=500
            self.balance_check()
            with patch.object(twex.network,"fetch",return_value=b'{"data":[],"has_next_page":false}'):
                self.live_head=self.poll()["authors"][0]["last_completed_end"]
        pages=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            pages.append(kw["json_body"].get("next_cursor"))
            n=len(pages)
            return json.dumps({"data":[tweet(str(80 if repeat else 81-n))],"has_next_page":n<3,
                               "next_cursor":"next"+str(n)}).encode()
        def thread(url,**kw):
            sid=url.split("/")[-1].split("?")[0]
            return json.dumps({"code":200,"status":node(sid),"thread":[node(sid)]}).encode()
        self.enterContext(patch.object(twex.network,"fetch",read))
        self.enterContext(patch("docsrc.acquisition.tweet.live_http",thread))
        self.now+=timedelta(seconds=30)
        steps=self.s.poll_steps(LOCAL_OWNER,item["id"])
        try:
            io=next(steps)
            while not self.s._backfills and not self.db.execute("SELECT 1 FROM connector_batches").fetchone():
                io=steps.send(io.work())
            for _ in range(3):
                self.now+=timedelta(seconds=10)
                run_inline(self.s.backfill_steps(LOCAL_OWNER))
            self.assertEqual(pages,[None,"next1","next2"][:2 if repeat else width])
            self.assertEqual(self.db.execute("SELECT count(*) FROM connector_items").fetchone()[0],0)
            self.assertEqual(self.db.execute("SELECT count(*) FROM connector_batches WHERE state='ready'").fetchone()[0],
                             1 if repeat else width)
        finally:
            steps.close()
        recover_interrupted_polls(self.db)
        self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
        return pages

    def test_backfill_shutdown_during_lookahead(self):
        from docsrc.server.runtime import WriterDispatch
        from docsrc.connectors.scheduler import recover_interrupted_polls
        from threading import Event
        import time
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="auto_save",settings={"backend":"adaptive","hybrid_threads":True,
            "accounts":[{"author_url":"https://x.com/Fixture","media":"none"}]}))
        pages=[]
        started,release,returned=Event(),Event(),Event()
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            pages.append(kw["json_body"].get("next_cursor"))
            if len(pages)==2:
                returned.set()
            return json.dumps({"data":[tweet(str(81-len(pages)))],"has_next_page":len(pages)==1,
                               "next_cursor":"next1"}).encode()
        def thread(url,**kw):
            sid=url.split("/")[-1].split("?")[0]
            started.set()
            self.assertTrue(release.wait(8))
            return json.dumps({"code":200,"status":node(sid),"thread":[node(sid)]}).encode()
        self.enterContext(patch.object(twex.network,"fetch",read))
        self.enterContext(patch("docsrc.acquisition.tweet.live_http",thread))
        dispatch=WriterDispatch(self.db)
        def pump(done):
            until=time.monotonic()+5
            while not done():
                self.assertLess(time.monotonic(),until)
                if not dispatch.run_one():
                    time.sleep(.001)
        try:
            self.now+=timedelta(seconds=10)
            first=dispatch.submit(lambda:self.s.poll_steps(LOCAL_OWNER,item["id"],mutate=dispatch.mutate),
                                  network=True,lane="poll")
            pump(lambda:started.is_set() or first.done())
            if first.done():
                self.fail(first.result())
            self.now+=timedelta(seconds=10)
            second=dispatch.submit(lambda:self.s.backfill_steps(LOCAL_OWNER,mutate=dispatch.mutate),
                                   network=True,lane="backfill")
            pump(lambda:returned.is_set() or second.done())
            self.assertTrue(returned.is_set())
            self.assertFalse(first.done())
        finally:
            release.set()
            dispatch.close()
        second.result()
        recover_interrupted_polls(self.db)
        self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
        self.assertEqual(self.s.list(LOCAL_OWNER)[0]["authors"][0]["backfill_queued_pages"],1)
        self.poll()
        self.poll()
        self.assertEqual(pages,[None,"next1"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM documents").fetchone()[0],2)

    def test_buffered_post_survives_unavailable_thread(self):
        pages=self.buffered_backfill()
        with patch("docsrc.acquisition.tweet.live_http",side_effect=OSError("offline")), \
                patch.object(twex.network,"fetch",side_effect=OSError("offline")):
            item=self.poll()
        self.assertEqual(pages,[None,"next1","next2"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM documents").fetchone()[0],1)
        runs=self.s.live_polls.view("reference",item["generation"])
        self.assertIn("timeline_fallback",[step["phase"] for step in runs[0]["steps"]])

    def test_hybrid_backfill_buffer_survives_restart(self):
        pages=self.buffered_backfill()
        for n in range(1,4):
            self.poll()
            self.assertEqual(self.db.execute("SELECT count(*) FROM connector_items").fetchone()[0],n)
            self.assertEqual(self.db.execute("SELECT count(*) FROM connector_batches").fetchone()[0],3-n)
            self.assertEqual(pages,[None,"next1","next2"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM documents").fetchone()[0],3)

    def test_hybrid_backfill_buffer_after_topup(self):
        pages=self.buffered_backfill(topup=True)
        for _ in range(3):
            source=self.poll()["authors"][0]
            self.assertEqual(source["last_completed_end"],self.live_head)
        self.assertNotIn("history_retry",source)
        self.assertEqual(pages,[None,"next1","next2"])

    def test_hybrid_backfill_buffer_config_drain(self):
        pages=self.buffered_backfill(2)
        item=self.s.list(LOCAL_OWNER)[0]
        definition=item["definition"]
        definition["settings"]["archive_buffer_pages"]=1
        pending=self.s.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(definition),expected_revision=item["revision"])
        self.assertTrue(pending["pending_configuration"])
        self.assertTrue(self.poll()["pending_configuration"])
        settled=self.poll()
        self.assertIsNone(settled["pending_configuration"])
        self.assertEqual(settled["definition"]["settings"]["archive_buffer_pages"],1)
        self.assertEqual(pages,[None,"next1"])

    def test_hybrid_backfill_buffer_disabled(self):
        self.buffered_backfill(1)

    def test_hybrid_backfill_buffer_two(self):
        pages=self.buffered_backfill(2)
        self.poll()
        self.poll()
        self.poll()
        self.assertEqual(pages,[None,"next1","next2"])

    def test_hybrid_backfill_buffer_replay(self):
        pages=self.buffered_backfill(repeat=True)
        author=self.poll()["authors"][0]
        self.assertTrue(author["history_retry"]["replay_pause"])
        self.assertEqual(pages,[None,"next1"])

    def test_hybrid_live_backfill_free_thread(self):
        self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="auto_save",settings={"backend":"adaptive","hybrid_threads":True,
            "accounts":[{"author_url":"https://x.com/Fixture","media":"none"}]}))
        with patch("docsrc.acquisition.tweet.live_http",return_value=json.dumps(
                {"code":200,"status":node(42),"thread":[node(42)]}).encode()) as free:
            item=self.poll()
        self.assertEqual(item["authors"][0]["thread_policy"],"free_first")
        run=self.s.live_polls.view("reference",item["generation"])[0]
        start=next(step for step in run["steps"] if step["phase"]=="discovery")
        self.assertEqual((start["workload"],start["thread_policy"]),("backfill","free_first"))
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])
        free.assert_called_once()
        self.assertIn("/thread/42",free.call_args.args[0])

    def archive_slice(self,backend=None):
        from docsrc.core.io_steps import run_inline
        self.now+=timedelta(seconds=45)
        run_inline(self.s.archives.run_step(LOCAL_OWNER,backend=backend),provider_reads=True)
        return self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]

    def test_migrate_active_backfill_to_bounded_history(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=180,admission_default="stage",settings={"backend":"adaptive","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            return json.dumps({"data":[tweet(str(80+len(cursors)))],"has_next_page":len(cursors)==1,
                               "next_cursor":"private-first"}).encode()
        with patch.object(twex.network,"fetch",read):
            first=self.poll()["authors"][0]
            for _ in range(2):
                self.assertEqual(self.s.settle_pending_configurations(LOCAL_OWNER),[])
            moved=self.s.list(LOCAL_OWNER)[0]["authors"][0]
            self.assertEqual(moved["archive"]["options"]["begin"],first["window_begin"])
            self.assertTrue(moved["archive"]["options"]["normal_processing"])
            self.assertNotIn("private-first",json.dumps(moved))
            self.s.get=lambda *_:page(node(82,date=NOW+timedelta(minutes=31)))
            fresh=self.poll()["authors"][0]
            self.assertEqual(fresh["window_summary"]["begin"],first["window_end"])
            for _ in range(6):
                job=self.archive_slice()
                if job["status"]!="running":
                    break
        self.assertEqual(cursors,[None,"private-first"])
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["counts"]["staged"],1)

    def test_shared_archive_inherits_active_paid_page_and_live_starts_at_head(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=180,admission_default="stage",settings={"backend":"adaptive","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            return json.dumps({"data":[tweet(str(80+len(cursors)))],"has_next_page":len(cursors)==1,
                               "next_cursor":"private-first"}).encode()
        with patch.object(twex.network,"fetch",read):
            first=self.poll()["authors"][0]
            self.assertTrue(first["window_begin"])
            self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                    item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
            self.s.get=lambda *_:page(node(82,date=NOW+timedelta(minutes=31)))
            fresh=self.poll()["authors"][0]
            self.assertEqual(fresh["window_summary"]["begin"],first["window_end"])
            self.assertNotIn("history_retry",fresh)
            for _ in range(5):
                job=self.archive_slice()
                if job["status"]!="running":
                    break
        self.assertEqual(cursors,[None,"private-first"])
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["counts"]["staged"],1)

    def test_explicit_archive_only_takes_over_backfill_without_admission(self):
        from docsrc.core import admission_classifier as classifier
        from docsrc.core.staging import Staging
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=180,admission_default="stage",settings={"backend":"twexapi","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
            item["revision"],item["generation"],None,None,
            archive_options={"method":"timeline","normal_processing":False})
        reply=dict(tweet(),created_at=(NOW-timedelta(days=90)).isoformat(),
                   in_reply_to="40",in_reply_to_screen_name="other")
        data=json.dumps({"data":[reply],"has_next_page":False}).encode()
        self.poll()
        def read(url,*args,**kwargs):
            return data if url==twex.PAGE else self.read(url,*args,**kwargs)
        with patch.object(twex.network,"fetch",read):
            for _ in range(5):
                job=self.archive_slice()
                if job["pending"]:
                    break
            self.assertEqual(job["pending"],1,job)
            revision,config=classifier.settings(self.db,"reference")
            classifier.configure(self.s.library,LOCAL_OWNER,"reference",revision,config)
            for _ in range(5):
                job=self.archive_slice()
                if job["status"]!="running":
                    break
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["counts"]["saved"],1,job["counts"])
        self.assertIsNone(job["shared_backfill"])
        self.assertEqual(len(self.s.library.list(LOCAL_OWNER)),1)
        for table in ("stage_candidates","stage_requests","stage_payloads","admission_decisions","consumer_deliveries"):
            self.assertIsNone(self.db.execute("SELECT 1 FROM "+table).fetchone(),table)
        usage=Staging(self.s.library).capacity(LOCAL_OWNER)
        self.assertEqual((usage["items"],usage["bytes"]),(0,0))

    def test_shared_full_archive_crosses_backfill_once(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="stage",settings={"backend":"adaptive","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        first=self.poll()["authors"][0]
        self.assertEqual(first["window_summary"]["begin"],archive.stamp(NOW))
        self.assertFalse(first["window_summary"]["initial_backfill"])
        self.assertTrue(first["archive"]["shared_backfill"])
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            self.calls.append(url)
            return json.dumps({"data":[tweet(),dict(tweet("40"),created_at=(NOW-timedelta(days=3)).isoformat())],
                               "has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",read):
            for _ in range(10):
                job=self.archive_slice()
                if job["status"]!="running":
                    break
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["counts"]["saved"],1)
        self.assertEqual(job["counts"]["staged"],1)
        self.assertEqual(self.calls.count(twex.PAGE),1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM connector_items").fetchone()[0],1)

    def test_shared_resume_absorbs_legacy_terminal_without_losing_live_gap(self):
        self.legacy_terminal(live=True)
        item=self.s.list(LOCAL_OWNER)[0]
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        before=item["authors"][0]
        state={"anchor":archive.stamp(self.now),"last_step_at":archive.stamp(self.now),"pending":[],
               "cursor":"twexapi:private","pages":1,"seen":[],"exhausted":False,
               "counts":{"saved":1,"existing":0,"skipped":0}}
        with self.db:
            self.db.execute("INSERT INTO connector_archives VALUES (?,?,?,1,'paused',?,?)",
                (item["id"],"https://x.com/fixture","legacy",archive.stamp(self.now),json.dumps(state)))
        resumed=self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_resume",
                 item["revision"],item["generation"],1,"legacy")["authors"][0]
        self.assertNotIn("history_retry",resumed)
        self.assertTrue(resumed["verify_since"])
        self.assertEqual(resumed["verify_since"],before["verify_since"])
        self.assertEqual(resumed["archive"]["shared_backfill"]["end"],before["history_retry"]["end"])
        self.assertNotIn("private",str(resumed))
        self.assertEqual(json.loads(self.db.execute("SELECT state FROM connector_archives").fetchone()[0])["cursor"],
                         "twexapi:private")

    def test_shared_archive_switches_back_to_each_native_cursor(self):
        from urllib.parse import parse_qs,urlsplit
        cursors=[]
        def configure(backend,revision=None):
            return self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={"backend":backend,
                "accounts":[{"author_url":"https://x.com/Fixture","enabled":False,"include_thread":False,"media":"none"}]}),
                expected_revision=revision)
        item=configure("twexapi")
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(("paid",kw["json_body"].get("next_cursor")))
            return json.dumps({"data":[tweet("43" if cursors[-1][1] else "42")],"has_next_page":True,"next_cursor":"paid"+str(len(cursors))}).encode()
        def free(url,*_):
            cursors.append(("free",parse_qs(urlsplit(url).query).get("cursor",[None])[0]))
            return page(node(43 if cursors[-1][1] else 42),bottom="free"+str(len(cursors)))
        self.s.get=free
        with patch.object(twex.network,"fetch",read):
            for n,backend in enumerate(("twexapi","fxtwitter","twexapi","fxtwitter"),1):
                if n>1:
                    item=configure(backend,item["revision"])
                for _ in range(5):
                    job=self.archive_slice()
                    if job["pages"]==n:
                        break
                self.assertEqual(job["pages"],n,job)
        self.assertEqual(cursors,[("paid",None),("free",None),("paid","paid1"),("free","free2")])
        self.assertNotIn("paid1",str(job))

    def test_dated_search_missing_paid_thread_keeps_verified_post(self):
        self.start_buffered_search(days=1)
        def missing(url,*args,**kwargs):
            if url==twex.SEARCH:
                return json.dumps({"data":[tweet()],"has_next_page":False}).encode()
            self.calls.append(url)
            raise HTTPError(url,404,"missing",{},None)
        self.s.get=missing
        with patch.object(twex.network,"fetch",missing):
            for _ in range(8):
                job=self.archive_slice()
                if job["paid_retries"]:
                    break
            self.assertEqual(job["paid_retries"],1)
            paused=self.stalled_control(job,"archive_pause")
            self.s=Scheduler(self.s.library,get=missing,clock=lambda:self.now)
            self.stalled_control(paused,"archive_resume")
            for _ in range(12):
                job=self.archive_slice()
                if job["status"]!="running":
                    break
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["counts"]["saved"],1)
        self.assertEqual(job["focal_only"],1)
        self.assertEqual(self.calls.count(twex.THREAD),1)

    def test_hybrid_paid_retry_once(self):
        self.hybrid_paid_retry(503)

    def test_hybrid_paid_retry_preserves_free_provider_cooldown(self):
        denied=self.hybrid_paid_retry(429)
        self.assertEqual(archive.quota(self.db,"twitter",self.now)["pause_until"],
                         archive.stamp(denied+timedelta(seconds=600)))
        self.assertIsNone(archive.quota(self.db,"twexapi",self.now)["pause_until"])

    def hybrid_paid_retry(self,code):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={"backend":"adaptive",
            "accounts":[{"author_url":"https://x.com/Fixture","enabled":False,"media":"none","hybrid_threads":True}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        attempted=None
        def unavailable(url,*_):
            nonlocal attempted
            attempted=self.now
            self.calls.append("free")
            if code==429:
                return b'{"code":429,"message":"rate limited","retry_after":600}'
            raise HTTPError(url,code,"unavailable",{},None)
        self.s.get=unavailable
        for _ in range(10):
            job=self.archive_slice()
            if job["status"]!="running":
                break
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["paid_retries"],1)
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE,"free",twex.THREAD])
        return attempted

    def test_lookup_and_page_commits_survive_out_of_order_completion_and_restart(self):
        self.concurrent_timeline_restart(hybrid=True)

    def test_paid_timeline_shares_workers_and_resumes_in_order(self):
        self.concurrent_timeline_restart(hybrid=False)

    def concurrent_timeline_restart(self,*,hybrid):
        from docsrc.server.runtime import WriterDispatch
        from threading import Event
        import time
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={"backend":"twexapi",
            "hybrid_threads":hybrid,"archive_buffer_pages":3,
            "accounts":[{"author_url":"https://x.com/Fixture","enabled":False,"media":"none"}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        provider="twitter" if hybrid else "twexapi"
        if not hybrid:
            archive.set_quota(self.db,"twexapi",self.now,18000,50,concurrency=8)
        pages,lookups=[],[]
        started,release=Event(),Event()
        def read(url,*args,**kw):
            if url==twex.THREAD and not hybrid:
                sid=kw["json_body"]["tweet_id"]
                record(sid)
                return json.dumps({"data":[tweet(sid)]}).encode()
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            pages.append(kw["json_body"].get("next_cursor"))
            n=len(pages)
            return json.dumps({"data":[tweet("82"),tweet("81")] if n==1 else [tweet(str(82-n))],
                               "has_next_page":n<4,"next_cursor":"next"+str(n)}).encode()
        def record(sid):
            lookups.append(sid)
            if len(lookups)==1:
                started.set()
                self.assertTrue(release.wait(8))
        def thread(url,*_):
            self.assertTrue(hybrid)
            sid=url.split("/")[-1].split("?")[0]
            record(sid)
            return json.dumps({"code":200,"status":node(sid),"thread":[node(sid)]}).encode()
        def state():
            return json.loads(self.db.execute("SELECT state FROM connector_archives").fetchone()[0])
        dispatch=WriterDispatch(self.db)
        def launch(provider,lane):
            self.now+=timedelta(seconds=6)
            return dispatch.submit(lambda:self.s.archives.run_step(LOCAL_OWNER,backend=provider,mutate=dispatch.mutate),
                                   network=True,lane="backend:"+lane)
        def pump(done):
            until=time.monotonic()+4
            while not done():
                self.assertLess(time.monotonic(),until)
                if not dispatch.run_one():
                    time.sleep(.001)
        self.s.get=thread
        with patch.object(twex.network,"fetch",read):
            for _ in range(3):
                self.archive_slice() # balance, first page, first request plan
            self.assertEqual(len(state()["pending"]),2)
            try:
                first=launch(provider,provider)
                pump(lambda:started.is_set() or first.done())
                if first.done():
                    self.fail(first.result())
                for service in [provider,"twexapi",provider,"twexapi"]:
                    other=launch(service,service+":1" if service==provider else service)
                    pump(other.done)
                    other.result()
                self.assertFalse(first.done())
                self.assertEqual(len(lookups),2)
                self.assertEqual(state()["cursor"],"twexapi:next1")
                self.assertEqual([p["cursor"] for p in state()["prefetched"]],["twexapi:next2","twexapi:next3"])
                self.assertEqual(state()["last_page"]["number"],1)
                self.assertEqual([p["last_page"]["number"] for p in state()["prefetched"]],[2,3])
                self.assertTrue(state()["pending"][1]["responses"])
                # Finish the second item and both buffered pages while the
                # first thread is blocked. The listing frontier must not move.
                for _ in range(7):
                    other=launch(provider,provider+":1")
                    pump(other.done)
                    other.result()
                self.assertEqual(state()["counts"]["saved"],3)
                self.assertEqual(state()["pages"],1)
                self.assertEqual([len(p["pending"]) for p in state()["prefetched"]],[0,0])
                self.assertEqual(len(state()["pending"]),1)
            finally:
                release.set()
                # Close without another ordinary scheduler turn.
                dispatch.close()
            first.result()
            self.assertTrue(all(e["responses"] for e in state()["pending"]))
            self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
            for _ in range(35):
                job=self.archive_slice()
                self.assertEqual(job["last_page"]["number"],job["pages"])
                if job["status"]!="running":
                    break
            self.assertEqual(job["status"],"completed",job)
            self.assertEqual(job["counts"]["saved"],5)
            self.assertEqual(pages,[None,"next1","next2","next3"])
            self.assertCountEqual(lookups,["82","81","80","79","78"])

    def test_hybrid_empty_lookahead_keeps_the_paid_position_and_drains_pending(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={"backend":"twexapi",
            "hybrid_threads":True,"accounts":[{"author_url":"https://x.com/Fixture","enabled":False,"media":"none",
                                             "initial_archive":{"method":"timeline"}}]}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            n=len(cursors)
            return json.dumps({"data":[tweet()] if n==1 else [],"has_next_page":True,"next_cursor":"next"+str(n)}).encode()
        with patch.object(twex.network,"fetch",read):
            for _ in range(5):
                job=self.archive_slice("twexapi")
            self.assertEqual(cursors,[None,"next1"])
            self.assertEqual((job["pending"],job["queued_pages"]),(1,1))
            def thread(*_):
                return json.dumps({"code":200,"status":node(42),"thread":[node(42)]}).encode()
            self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
            for _ in range(10):
                job=self.archive_slice()
            self.assertEqual(cursors,[None,"next1","next1"])
            self.assertEqual(job["status"],"paused")
            self.assertEqual(job["counts"]["saved"],1)
            self.assertEqual(job["replay_pause"],"empty_pages")
            state=json.loads(self.db.execute("SELECT state FROM connector_archives").fetchone()[0])
            self.assertEqual(state["cursor"],"twexapi:next1")

    def test_hybrid_replay_pauses_listing_then_drains_before_timeline_pause(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={"backend":"twexapi",
            "hybrid_threads":True,"accounts":[{"author_url":"https://x.com/Fixture","enabled":False,"media":"none"}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            return json.dumps({"data":[tweet()],"has_next_page":True,"next_cursor":"next"+str(len(cursors))}).encode()
        with patch.object(twex.network,"fetch",read):
            for _ in range(4):
                job=self.archive_slice("twexapi")
        self.assertEqual(cursors,[None,"next1"])
        run=self.s.live_polls.view("reference",item["generation"])[0]
        self.assertTrue(run["steps"][0]["lookahead"])
        self.assertEqual(job["status"],"running")
        self.assertTrue(job["replay_pause"])
        self.assertEqual(job["pending"],1)
        self.s.get=lambda *_:json.dumps({"code":200,"status":node("42"),"thread":[node("42")]}).encode()
        for _ in range(8):
            job=self.archive_slice()
            if job["status"]=="paused":break
        self.assertEqual(job["status"],"paused")
        self.assertEqual(job["pending"],0)
        self.assertEqual(job["counts"]["saved"],1)
        self.assertTrue(job["has_cursor"])

    def test_hybrid_queue_survives_restart_and_preserves_both_cursors(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={"backend":"twexapi","archive_buffer_pages":3,
            "hybrid_threads":True,"accounts":[{"author_url":"https://x.com/Fixture","enabled":False,"media":"none"}]}))
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursors.append(kw["json_body"].get("next_cursor"))
            n=len(cursors)
            return json.dumps({"data":[tweet(str(80+n))],"has_next_page":n<4,"next_cursor":"next"+str(n)}).encode()
        def thread(url,*_):
            self.calls.append(url)
            sid=url.split("/")[-1].split("?")[0]
            return json.dumps({"code":200,"status":node(sid),"thread":[node(sid)]}).encode()
        self.s.get=thread
        def tick():
            self.now+=timedelta(microseconds=1)
            return self.now
        self.s.archives.clock=tick
        with patch.object(twex.network,"fetch",read):
            for _ in range(2):
                job=self.archive_slice("twexapi")
            self.assertEqual(cursors,[None])
            archive.set_quota(self.db,"twexapi",self.now,720,0)
            self.assertEqual(self.archive_slice("twexapi")["queued_pages"],0)
            self.assertEqual(cursors,[None])
            archive.set_quota(self.db,"twexapi",self.now,720,10)
            for _ in range(3):
                job=self.archive_slice("twexapi")
            self.assertEqual(cursors,[None,"next1","next2"])
            self.assertEqual(job["queued_pages"],2,job)
            self.assertNotIn("next2",str(job))
            snapshot=self.debug(item)
            checkpoint=snapshot["archive"]["checkpoint"]
            self.assertEqual(checkpoint["cursor"],checkpoint["profile_cursors"]["twexapi"])
            self.assertEqual(checkpoint["cursor"]["id"],checkpoint["last_page"]["next_cursor_id"])
            self.assertEqual([p["pending"][0]["id"] for p in checkpoint["prefetched"]],["82","83"])
            for text in ("next1","next2","next3","blobs","observation_assets","synthetic"):
                self.assertNotIn(text,json.dumps(snapshot))
            state=json.loads(self.db.execute("SELECT state FROM connector_archives").fetchone()[0])
            victim=state["prefetched"][1]["pending"][0]["identity_digest"]
            self.assertEqual(archive.prune_checkpoint(state,"twitter","https://x.com/fixture",{victim}),(True,False))
            self.assertEqual(state["prefetched"][1]["pending"],[])
            for action in ("archive_pause","archive_resume"):
                job=self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture",action,
                    item["revision"],item["generation"],job["revision"],job["job_id"])["authors"][0]["archive"]
                self.assertEqual(job["queued_pages"],2)
            self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
            for _ in range(30):
                job=self.archive_slice()
                if job["status"]!="running":
                    break
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(cursors,[None,"next1","next2","next3"])
        self.assertEqual(job["counts"]["saved"],4)
        self.assertNotIn(twex.THREAD,self.calls)
        self.assertTrue(any("/thread/" in url for url in self.calls))

    def test_archive(self):
        item=self.configure(enabled=False)
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        for _ in range(10):
            self.now+=timedelta(minutes=5)
            self.s.run_due(LOCAL_OWNER)
            job=self.s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            if job["status"]=="completed":
                break
        self.assertEqual(job["counts"]["saved"],1,job)
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE,twex.THREAD])

        self.assertEqual(job["last_backend"],"twexapi")
        self.assertEqual(archive.quota(self.db,"twexapi",self.now)["archive_attempts"],3)
        post=self.debug(item)["receipts"]["posts"][0]
        self.assertEqual((post["id"],post["archive_only"],post["outcome"]),("42",1,"saved_only"))
        self.assertIsNotNone(post["published_at"])

    def test_archive_reuses_first_uncovered_page(self):
        item=self.configure(enabled=False)
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            cursor=kw["json_body"].get("next_cursor")
            cursors.append(cursor)
            posts=[tweet()] if not cursor else [dict(tweet("40"),created_at=(NOW-timedelta(days=3)).isoformat())]
            return json.dumps({"data":posts,"has_next_page":not cursor,"next_cursor":"private-boundary" if not cursor else None}).encode()
        with patch.object(twex.network,"fetch",read):
            for _ in range(2):
                self.now+=timedelta(minutes=1)
                result=self.s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture")
                self.assertIsNone(result["error_code"],result.get("last_poll_error"))
            self.assertEqual(cursors,[None,"private-boundary"])
            self.assertTrue(result["authors"][0]["archive_resume_at"])
            self.assertNotIn("private-boundary",str(result["authors"]))
            self.s=Scheduler(self.s.library,get=self.fx,clock=lambda:self.now)
            item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                    item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
            self.step(130)
            job=self.step(140)
            self.assertEqual(cursors,[None,"private-boundary","private-boundary"])
            self.assertEqual(job["pending"],1,job)

    def test_fx_mixed_page_is_revisited_and_cursor_is_provider_specific(self):
        from urllib.parse import parse_qs,urlsplit
        pages=[]
        def fx(url,*args):
            cursor=parse_qs(urlsplit(url).query).get("cursor",[None])[0]
            pages.append(cursor)
            if cursor:
                return page(node(10,date=NOW-timedelta(days=3)),node(30))
            return page(node(42),bottom="fx-boundary")
        self.s.get=fx
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="auto_save",settings={"accounts":[
                {"author_url":"https://x.com/Fixture","enabled":False,"media":"none","include_thread":False}]}))
        for _ in range(2):
            self.now+=timedelta(minutes=1)
            result=self.s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture")
            self.assertIsNone(result["error_code"])
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        job=self.step(180)
        self.assertEqual(pages,[None,"fx-boundary","fx-boundary"])
        self.assertEqual(job["pending"],2)
        self.assertEqual(job["counts"]["saved"],0)

    def test_legacy_dated_history_is_opt_in(self):
        item=self.configure(enabled=False)
        self.now+=timedelta(minutes=1)
        self.s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture")
        with self.db:
            self.db.execute("""UPDATE connector_runtime SET counts=json_remove(counts,
                '$.author_schedule."https://x.com/fixture".history_boundary')""")
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.assertTrue(item["authors"][0]["archive_search_before"])
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start_older",
                                item["revision"],item["generation"],None,None)
        self.step(70)
        def read(url,*args,**kw):
            self.assertEqual(url,twex.SEARCH)
            bound=int((NOW-timedelta(hours=1)).timestamp())+1
            self.assertEqual(kw["json_body"],{"searchTerms":[f"from:Fixture until_time:{bound} -filter:retweets"],"sortBy":"Latest"})
            return b'{"data":[],"has_next_page":false}'
        with patch.object(twex.network,"fetch",read):
            self.assertEqual(self.step(80)["status"],"completed")

    def test_include_reposts_for_one_author_poll_and_history(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="auto_save",settings={"backend":"twexapi","accounts":[
                {"author_url":"https://x.com/Fixture","enabled":False,"media":"none",
                 "include_thread":False,"include_reposts":True}]}))
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            self.assertEqual(kw["json_body"],{"screen_name":"Fixture"})
            return json.dumps({"data":[dict(tweet("51"),full_text="RT @writer: text"),
                dict(tweet("52"),retweeted_tweet={"id":"50"})],"has_next_page":False}).encode()
        with patch.object(twex.network,"fetch",read):
            self.now+=timedelta(minutes=1)
            result=self.s.poll(LOCAL_OWNER,item["id"],author_url="https://x.com/Fixture")
            self.assertEqual(result["counts"]["saved"],2)
            item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start_full",
                                    item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
            self.step(70)
            self.assertEqual(self.step(80)["pending"],2)
        def search(url,*args,**kw):
            self.assertEqual(url,twex.SEARCH)
            self.assertEqual(kw["payload"]["searchTerms"],["from:Fixture until_time:123"])
        twex.route(self.state,True,search,history=True,search_until=123,include_reposts=True)(
            "https://api.fxtwitter.com/2/profile/Fixture/statuses",4096,twex.FX)

    def test_backfill_progress_advances_on_settled_pages_only(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=7,admission_default="stage",settings={"accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False}]}))
        def poll():
            self.now+=timedelta(minutes=2)
            return self.s.poll(LOCAL_OWNER,item["id"])["authors"][0]["window_summary"]
        first=NOW-timedelta(days=1)
        second=NOW-timedelta(days=3)
        self.s.get=lambda *_:page(node(42,date=first),node(43),bottom="more")
        self.assertEqual(poll()["reached_at"],archive.stamp(first))
        def failure(url,*_):
            raise HTTPError(url,503,"Unavailable",{},None)
        self.s.get=failure
        self.assertEqual(poll()["reached_at"],archive.stamp(first))
        self.s.get=lambda *_:page(node(41,date=second),bottom="older")
        self.assertEqual(poll()["reached_at"],archive.stamp(second))
        self.s.get=lambda *_:page()
        self.assertEqual(poll()["reached_at"],archive.stamp(second))

    def test_repost_only_page_still_continues(self):
        item=self.start_history()
        self.step(0)
        def read(url,*args,**kw):
            self.assertEqual(url,twex.PAGE)
            cursor=kw["json_body"].get("next_cursor")
            posts=[dict(tweet(),full_text="RT @other: forwarded"),dict(tweet("44"),retweeted_tweet={"id":"1"})]
            if cursor:
                self.assertEqual(cursor,"next")
                posts=[dict(tweet("45"),full_text="RT is a useful abbreviation",quote=tweet("46"))]
            return json.dumps({"data":posts,"has_next_page":not cursor,"next_cursor":"next" if not cursor else None}).encode()
        with patch.object(twex.network,"fetch",read):
            job=self.step(5)
            self.assertEqual(job["pending"],0)
            self.assertEqual(job["status"],"running")
            metrics=job["last_page"]
            self.assertEqual((metrics["number"],metrics["returned"],metrics["filtered_reposts"],metrics["selected"]),(1,2,2,0))
            self.assertEqual(metrics["estimated_credits"],10)
            next_job=self.step(10)
            self.assertEqual(next_job["pending"],1)
            self.assertEqual(next_job["last_page"]["selected"],1)
            self.assertNotEqual(metrics["signature"],next_job["last_page"]["signature"])
            view=self.s.list(LOCAL_OWNER)[0]
            self.assertEqual(view["authors"][0]["timeline_sample"],dict(pages=2,returned=3,reposts=2))
            services=view["backend_telemetry"]
            recent=next(b["recent"] for b in services if b["id"]=="twexapi")
            self.assertEqual([r["timeline"]["number"] for r in recent if r["phase"]=="timeline"],[2,1])
        self.assertEqual(self.calls,[twex.BALANCE])

    def test_library_reposts_use_focal_text(self):
        from docsrc.core.catalog import Catalog
        from docsrc.core.commands import IntakeRequest
        from docsrc.core.models import AdmissionPolicy
        from docsrc.acquisition.tweet import tweet as packet
        for sid,text in [("91","RT @other: text"),("92","RT news"),("93","Discussing RT @other: text")]:
            data=packet("https://x.com/fixture/status/"+sid,include_thread=False,media_mode="none",
                        request_transport=lambda *a,**kw:json.dumps({"code":200,"tweet":node(sid,text=text)}).encode())
            self.s.library.save(LOCAL_OWNER,IntakeRequest("save-"+sid,"reference",AdmissionPolicy.AUTO_SAVE,data))
        result=Catalog(self.s.library).search(LOCAL_OWNER,reposts=True)
        self.assertEqual(result["total"],1)
        self.assertEqual(result["items"][0]["external_id"],"91")

    def test_archive_override_restarts_old_fx_cursor_under_twex_quota(self):
        item=self.configure("fxtwitter","twexapi",enabled=False)
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        with self.db:
            self.db.execute("""UPDATE connector_archives SET state=json_set(state,'$.cursor','old-fx',
                '$.pages',1,'$.seen',json_array('old'))""")
        archive.set_quota(self.db,"twitter",self.now,120,0)
        archive.set_quota(self.db,"twexapi",self.now,720,0)
        self.s.run_due(LOCAL_OWNER)
        self.assertEqual(self.calls,[])
        archive.set_quota(self.db,"twexapi",self.now,720,10)
        for _ in range(2):
            self.now+=timedelta(seconds=6)
            self.s.run_due(LOCAL_OWNER)
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])
        self.assertEqual(archive.quota(self.db,"twitter",self.now)["archive_attempts"],0)
        self.assertEqual(archive.quota(self.db,"twexapi",self.now)["archive_attempts"],2)

    def test_live_fallback_honors_fx_gate_then_resumes_without_rebilling(self):
        item=self.configure()
        self.now+=timedelta(minutes=30)
        self.deny=HTTPError(twex.PAGE,403,"private",{},None)
        self.assertTrue(archive.reserve(self.db,"twitter",self.now,item["id"]))
        deferred=self.s.poll(LOCAL_OWNER,item["id"])
        self.assertEqual(deferred["deferred_reason"],"provider_pacing")
        self.assertEqual(deferred["authors"][0]["effective_backend"],"twitter")
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])
        self.s.get=lambda *args:page()
        self.now+=timedelta(minutes=30)
        resumed=self.s.poll(LOCAL_OWNER,item["id"])
        self.assertIsNone(resumed["error_code"])
        self.assertEqual(resumed["authors"][0]["effective_backend"],"twexapi")
        self.assertEqual(resumed["authors"][0]["last_backend"],"twitter")
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])

    def test_transport_failure_visible_when_fx_recovers(self):
        self.configure()
        self.deny=TimeoutError("private")
        self.s.get=lambda *args:page()
        item=self.poll()
        root=json.loads(self.s._row(item["id"])["counts"])
        failure=root["http_failures"][-1]
        self.assertIsNone(failure["status"])
        self.assertEqual(failure["host"],twex.HOST)
        self.assertNotIn("private",str(root))
        self.assertEqual(root["backend_metrics"]["twexapi"]["recent"][0]["error"],"Transport")

    def test_failed_attempt_survives_successful_fallback(self):
        from docsrc.acquisition.provider_read import request_observer
        self.configure()
        def observed_fx(url,size,host):
            with request_observer.get().request(url,host,39):
                return page()
        self.s.get=observed_fx
        for payload,expected in [(b'{"code":403,"msg":"secret"}',"API 403"),
                                 (b'{"invalid":"secret"}',"Invalid response")]:
            def read(url,*args,**kw):
                return payload if url==twex.PAGE else self.read(url,*args,**kw)
            with patch.object(twex.network,"fetch",read):
                item=self.poll()
            run=self.s.live_polls.view("reference",item["generation"])[0]
            self.assertEqual(run["outcome"],"complete")
            steps=[s for s in run["steps"] if s["phase"] in ("timeline","fallback")]
            self.assertEqual([s.get("host") for s in steps],[twex.HOST,None,twex.FX])
            services={b["id"]:b for b in item["backend_telemetry"]}
            attempt=services["twexapi"]["recent"][0]
            self.assertEqual(attempt["error"],expected)
            self.assertEqual(steps[0]["response_id"],attempt["response_id"])
            free=next(r for r in services["twitter"]["recent"] if r["phase"]=="timeline")
            self.assertTrue(free["fallback"])
            self.assertEqual(free["timeline"]["estimated_credits"],0)
            self.assertNotIn("timeline",attempt)
            root=json.loads(self.s._row(item["id"])["counts"])
            self.assertIn(attempt["response_id"],[f["id"] for f in root["http_failures"]])
            self.assertNotIn("secret",str(root))
        self.assertEqual(services["twexapi"]["counts"]["failed"],2)
        self.assertEqual(services["twitter"]["counts"]["fallbacks"],2)

    def test_catchup_shares_twex_with_archive_before_live_queue_drains(self):
        from docsrc.core.io_steps import run_inline
        # Separate authors, one backend worker. The live queue stays nonempty
        # through the archive balance check and the first timeline listing.
        accounts=[{"author_url":"https://x.com/Live"+str(i),"media":"none","include_thread":False}
                  for i in range(16)]
        accounts.append({"author_url":"https://x.com/Fixture","enabled":False,
                         "initial_archive":{"method":"timeline"},"include_thread":False,"media":"none"})
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",
            settings={"backend":"twexapi","accounts":accounts}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        archive.set_quota(self.db,"twexapi",self.now,720,25,concurrency=1)
        self.now+=timedelta(minutes=30)
        names=[]
        def read(url,*args,**kw):
            if url==twex.PAGE:
                name=kw["json_body"]["screen_name"]
                names.append(name)
                if name!="Fixture":
                    row=tweet()
                    row["user"]["screen_name"]=name
                    return json.dumps({"data":[row],"has_next_page":False}).encode()
            return self.read(url,*args,**kw)
        with patch.object(twex.network,"fetch",read):
            for _ in range(10):
                self.assertTrue(self.s.due(backend="twexapi"))
                run_inline(self.s.run_due_steps(LOCAL_OWNER,backend="twexapi"),provider_reads=True)
                self.now+=timedelta(seconds=6)
        self.assertNotEqual(names[0],"Fixture")
        self.assertIn("Fixture",names)
        self.assertNotEqual(names[-1],"Fixture")
        job=self.s.list(LOCAL_OWNER)[0]["authors"][-1]["archive"]
        self.assertEqual(job["pages"],1,job)
        self.assertGreaterEqual(archive.quota(self.db,"twexapi",self.now)["archive_attempts"],2)

    def test_archive_turn_is_backend_local_and_respects_cooldown(self):
        item=self.configure()
        archive.set_quota(self.db,"twexapi",self.now,720,25)
        for i in range(3):
            self.assertFalse(rate_limits.archive_turn(self.db,"twexapi",self.now))
            rate_limits.note_start(self.db,"twexapi",item["id"],self.now,None,share=25)
            self.now+=timedelta(seconds=6)
        self.assertTrue(rate_limits.archive_turn(self.db,"twexapi",self.now))
        self.assertFalse(rate_limits.archive_turn(self.db,"twitter",self.now))
        archive.cooldown(self.db,"twexapi",self.now,HTTPError(twex.PAGE,429,"",{"Retry-After":"120"},None))
        self.assertFalse(archive.reserve(self.db,"twexapi",self.now,item["id"]))
        self.now+=timedelta(minutes=3)
        self.assertTrue(archive.reserve(self.db,"twexapi",self.now,item["id"]))
        self.assertFalse(rate_limits.archive_turn(self.db,"twexapi",self.now))
        archive.set_quota(self.db,"twexapi",self.now,720,0)
        self.assertFalse(archive.reserve(self.db,"twexapi",self.now+timedelta(minutes=10),item["id"]))

    def test_same_author_archive_fills_buffer_during_live_fx_lookup(self):
        self.archive_while_live(same=True)

    def test_another_authors_archive_uses_idle_slots_during_live_fx_lookup(self):
        self.archive_while_live(same=False)

    def archive_while_live(self,*,same):
        from docsrc.server.runtime import WriterDispatch, backend_lane, backend_ready, backend_steps, backend_workers
        from docsrc.acquisition.backend_rates import MAX_WORKERS
        from threading import Event
        import time
        accounts=[{"author_url":"https://x.com/Fixture","media":"none","poll_tier":"high"}]
        accounts.extend({"author_url":f"https://x.com/Other{i}","media":"none"} for i in range(39))
        accounts[0 if same else 1]["initial_archive"]={"method":"timeline","normal_processing":True}
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",admission_default="auto_save",
            settings={"backend":"twexapi","hybrid_threads":True,"archive_buffer_pages":3,
                      "accounts":accounts}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        archive.set_quota(self.db,"twexapi",self.now,720,10,concurrency=1)
        self.now+=timedelta(minutes=30)
        started,release=Event(),Event()
        cursors=[]
        def read(url,*args,**kw):
            if url!=twex.PAGE:
                return self.read(url,*args,**kw)
            if not started.is_set():
                post=tweet()
                post["created_at"]=(NOW+timedelta(minutes=1)).isoformat()
                return json.dumps({"data":[post],"has_next_page":False}).encode()
            self.assertEqual(kw["json_body"]["screen_name"],"Fixture" if same else "Other0")
            cursors.append(kw["json_body"].get("next_cursor"))
            n=len(cursors)
            post=tweet(str(42-n))
            if not same:
                post["user"]["screen_name"]="Other0"
            return json.dumps({"data":[post],"has_next_page":True,"next_cursor":"next"+str(n)}).encode()
        def blocked(url,**kw):
            self.assertIn("/thread/42",url)
            started.set()
            self.assertTrue(release.wait(10))
            post=node(42,date=NOW+timedelta(minutes=1))
            return json.dumps({"code":200,"status":post,"thread":[post]}).encode()
        dispatch=WriterDispatch(self.db)
        self.addCleanup(dispatch.close)
        def pump(done):
            deadline=time.monotonic()+6
            while not done():
                self.assertLess(time.monotonic(),deadline)
                if not dispatch.run_one():
                    time.sleep(.001)
        def launch(index):
            self.assertIn(index,backend_workers("twexapi"))
            self.assertTrue(backend_ready("twexapi",index,1,dispatch.active))
            return dispatch.submit(lambda:backend_steps(self.s,LOCAL_OWNER,"twexapi",index,dispatch.mutate),
                                   network=True,lane=backend_lane("twexapi",index))
        def source():
            return self.s.list(LOCAL_OWNER)[0]["authors"][0]
        def history():
            return self.s.list(LOCAL_OWNER)[0]["authors"][0 if same else 1]["archive"]
        with patch.object(twex.network,"fetch",read),patch("docsrc.acquisition.tweet.live_http",blocked):
            live=launch(0)
            try:
                pump(lambda:started.is_set() or live.done())
                if live.done():
                    self.fail(live.result())
                self.assertTrue(source()["pending_batch"])
                # A second live author is queued but cannot run on the one
                # occupied live worker. Its reservation must not slide forever.
                self.assertFalse(backend_ready("twexapi",1,1,dispatch.active))
                self.assertTrue(pacing.has_capacity(self.state,"twexapi",1))
                # A busy provider or zero archive allocation must still win.
                self.now+=timedelta(seconds=6)
                with pacing.request(self.state,"twexapi",0):
                    self.assertFalse(pacing.has_capacity(self.state,"twexapi",1))
                    extra=launch(MAX_WORKERS)
                    pump(extra.done)
                    extra.result()
                archive.set_quota(self.db,"twexapi",self.now,720,0,concurrency=1)
                extra=launch(MAX_WORKERS)
                pump(extra.done)
                extra.result()
                self.assertEqual(archive.quota(self.db,"twexapi",self.now)["archive_attempts"],0)
                archive.set_quota(self.db,"twexapi",self.now,720,10,concurrency=1)
                for _ in range(5):
                    self.now+=timedelta(seconds=6)
                    extra=launch(MAX_WORKERS)
                    pump(extra.done)
                    extra.result()
                self.assertFalse(live.done())
                job=history()
                self.assertEqual(cursors,[None,"next1","next2"],job)
                self.assertEqual((job["pages"],job["queued_pages"],job["pending"]),(1,2,1))
                runs=self.s.live_polls.view("reference",item["generation"])
                self.assertEqual([r["queued_pages"] for r in runs if r.get("buffered")],[2,1])
                self.assertEqual(any(step.get("during_live_intake") for r in runs for step in r["steps"]),same)
                self.assertEqual(job["counts"]["saved"],0)
                self.assertIsNone(source()["last_completed_end"])
            finally:
                release.set()
                pump(live.done)
            live.result()
        self.assertTrue(source()["last_completed_end"])
        self.assertEqual(history()["queued_pages"],2)
        self.assertEqual(history()["counts"]["saved"],0)
        if not same:
            return
        # Reopen the scheduler. The buffered evidence should drain through
        # ordinary processing without another timeline request.
        def thread(url,*_):
            post=node(url.split("/")[-1].split("?")[0])
            return json.dumps({"code":200,"status":post,"thread":[post]}).encode()
        self.s=Scheduler(self.s.library,get=thread,clock=lambda:self.now)
        with patch.object(twex.network,"fetch",side_effect=AssertionError("unexpected paid request")):
            for _ in range(16):
                job=self.archive_slice("twitter")
                if job["counts"]["saved"]==3:
                    break
        self.assertEqual(job["counts"]["saved"],3,job)
        self.assertEqual(job["queued_pages"],0)
        self.assertEqual(len(self.s.library.list(LOCAL_OWNER)),4)

    def test_parallel_archives(self):
        self.parallel(history=True)

    def test_parallel_backends(self):
        self.parallel(history=False)

    def test_archive_while_other_backend_polls(self):
        self.parallel(history=False,mixed=True)

    def test_parallel_manual_polls(self):
        self.parallel(history=False,manual=True)

    def test_parallel_same_backend_live(self):
        self.parallel(history=False,same=True)

    def test_parallel_same_backend_mixed(self):
        self.parallel(history=False,mixed=True,same=True)

    def test_parallel_same_backend_archive(self):
        self.parallel(history=True,same=True)

    def parallel(self,history,mixed=False,manual=False,same=False):
        if same:
            twex._update(self.state,tier="standard")
        from docsrc.server.runtime import WriterDispatch
        from threading import Event
        import time
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="stage",settings={"backend":"twexapi","accounts":[
                {"author_url":"https://x.com/Fixture","media":"none","include_thread":False},
                {"author_url":"https://x.com/Other","backend":"twexapi" if same else "fxtwitter","media":"none"}]}))
        if history or mixed:
            definition=ScheduleDefinition.model_validate(item["definition"])
            for account in definition.settings["accounts"]:
                account["enabled"]=bool(mixed and account["author_url"].lower().endswith("/fixture"))
            item=self.s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        if history or mixed:
            for author in item["authors"]:
                if author["enabled"]:
                    continue
                self.s.archives.control(LOCAL_OWNER,item["id"],author["author_url"],"archive_start",
                                        item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        self.now+=timedelta(minutes=30)
        dispatch=WriterDispatch(self.db)
        self.addCleanup(dispatch.close)
        started,release=Event(),Event()
        def blocked(*args,**kw):
            if not started.is_set():
                started.set()
                self.assertTrue(release.wait(10))
            if same:
                if args[0]==twex.BALANCE:
                    return b'{"data":{"credits":500,"tier":"standard"}}'
                if kw["json_body"].get("screen_name")=="Other":
                    return b'{"data":[],"has_next_page":false}'
            return self.read(*args,**kw)
        def pump(done):
            deadline=time.monotonic()+5
            while not done():
                self.assertLess(time.monotonic(),deadline)
                if not dispatch.run_one():
                    time.sleep(.001)
        def launch(backend,index=0):
            if manual:
                source=item["authors"][int(backend=="twitter")]["author_url"]
                return dispatch.submit(lambda:self.s.poll_steps(LOCAL_OWNER,item["id"],author_url=source,mutate=dispatch.mutate),
                                       network=True,lane="poll")
            return dispatch.submit(lambda:self.s.run_due_steps(LOCAL_OWNER,backend=backend,mutate=dispatch.mutate),
                                   network=True,lane="backend:"+backend+(f":{index}" if index else ""))
        self.s.get=lambda *args:page()
        with patch.object(twex.network,"fetch",blocked):
            first=launch("twexapi")
            try:
                pump(lambda:started.is_set() or first.done())
                if first.done():
                    self.fail(first.result())
                if same:
                    self.now+=timedelta(seconds=.25)
                second=launch("twexapi",1) if same else launch("twitter")
                pump(second.done)
                second.result()
                self.assertFalse(first.done())
                other=self.s.list(LOCAL_OWNER)[0]["authors"][1]
                if same and (history or mixed):
                    self.assertEqual(other["archive"]["last_backend"],"twexapi")
                else:
                    self.assertTrue(other["archive"]["pages"] if history or mixed else other["last_success"])
            finally:
                release.set()
                pump(first.done)
            first.result()
        result=self.s.list(LOCAL_OWNER)[0]
        if mixed:
            self.assertTrue(result["authors"][0]["last_success"])
            self.assertEqual(archive.quota(self.db,"twexapi" if same else "twitter",self.now)["archive_attempts"],1)
        elif history and same:
            self.assertEqual(archive.quota(self.db,"twexapi",self.now)["archive_attempts"],2)
        elif history:
            for backend in ("twitter","twexapi"):
                self.assertEqual(archive.quota(self.db,backend,self.now)["archive_attempts"],1)
        else:
            self.assertTrue(all(a["last_success"] for a in result["authors"]),result["last_poll_error"])
            self.assertEqual([a["last_backend"] for a in result["authors"]],["twexapi","twexapi" if same else "twitter"])
        self.assertIsNone(result["lease_until"])

    def test_mixed_live_schedule_selects_author_outside_cooldown(self):
        item=self.s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",
            backfill_days=1,admission_default="stage",settings={"backend":"twexapi","accounts":[
                {"author_url":"https://x.com/TwexAuthor","media":"none"},
                {"author_url":"https://x.com/Fixture","backend":"fxtwitter","media":"none"}]}))
        self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.now+=timedelta(minutes=10)  # Both staggered authors are due.
        archive.cooldown(self.db,"twexapi",self.now,HTTPError(twex.PAGE,429,"",{},None))
        self.s.run_due(LOCAL_OWNER)
        self.assertEqual(len(self.calls),1)
        self.assertIn("/profile/Fixture/statuses",self.calls[0])
        self.assertEqual(archive.quota(self.db,"twitter",self.now)["live_attempts"],1)
        self.assertEqual(archive.quota(self.db,"twexapi",self.now)["live_attempts"],0)

    def test_fx_cooldown_does_not_block_twex(self):
        self.configure()
        archive.cooldown(self.db,"twitter",self.now,HTTPError("https://api.fxtwitter.com",429,"",{},None))
        self.s.poll(LOCAL_OWNER,"reference-twitter")
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE,twex.THREAD])

    def test_history_credit_failure_reserves_fx_attempt_separately(self):
        self.deny=HTTPError(twex.PAGE,403,"Forbidden",{},None)
        self.deny.body_json='{"detail":"No credits left"}'
        item=self.configure(enabled=False)
        item=self.s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        self.s.archives.control(LOCAL_OWNER,item["id"],"https://x.com/Fixture","archive_start",
                                item["revision"],item["generation"],None,None,archive_options={"method":"timeline"})
        for count in range(1,4):
            self.now+=timedelta(minutes=5)
            self.s.run_due(LOCAL_OWNER)
            self.assertEqual(len(self.calls),count)
        self.assertIn(twex.FX,self.calls[-1])
        self.assertTrue(self.s.list(LOCAL_OWNER)[0]["twexapi"]["exhausted"])
        self.assertEqual(dict(self.db.execute("SELECT provider,archive_attempts FROM archive_provider_quota")),
                         {"twitter":1,"twexapi":2})

    def test_archive_retries_throttle_without_skipping_page(self):
        item=self.start_history()
        self.step(0)
        self.deny=HTTPError(twex.PAGE,429,"",{},None)
        self.deny.body_json=json.dumps({"msg":"Rate limit exceeded. Retry after 12.4 seconds. Bearer synthetic",
                                        "retry_after":14,"data":["private"]})
        job=self.step(5)
        self.assertEqual(job["due_at"],archive.stamp(NOW+timedelta(seconds=19)))
        self.assertEqual(job["pages"],0)
        record=json.loads(self.s._row(item["id"])["counts"])["http_failures"][-1]
        self.assertEqual(job["last_error"]["response_id"],record["id"])
        self.assertEqual(record["retry_after_seconds"],14)
        self.assertIn("Rate limit exceeded",record["body_text"])
        self.assertNotIn("synthetic",str(record))
        self.assertNotIn("private",str(record))
        self.step(18)
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])
        self.deny.body_json='{"msg":"Too many requests"}'
        job=self.step(19)
        self.assertEqual(job["due_at"],archive.stamp(NOW+timedelta(seconds=39)))
        self.deny=None
        job=self.step(39)
        self.assertEqual(job["pages"],1)
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE,twex.PAGE,twex.PAGE])

    def test_archive_fallback_links_original_request(self):
        archive.set_quota(self.db,"twitter",self.now,120,10)
        item=self.start_history()
        self.step(0)
        self.deny=HTTPError(twex.PAGE,401,"",{},None)
        self.deny.body_json='{"detail":"Invalid API key synthetic"}'
        job=self.step(5)
        record=json.loads(self.s._row(item["id"])["counts"])["http_failures"][-1]
        self.assertNotIn("synthetic",str(record))
        self.assertIn("Replace",record["body_note"])
        self.assertEqual(job["fallback_error"]["response_id"],record["id"])
        for t in (6,7,11,18):
            job=self.step(t)
        run=self.s.live_polls.view("reference",item["generation"])[0]
        self.assertEqual(run["fallback_error"]["response_id"],record["id"])
        self.assertEqual(next(s for s in run["steps"] if s["phase"]=="fallback")["failure"]["response_id"],record["id"])

    def test_rate_limit_is_not_a_credit_error(self):
        self.configure()
        self.deny=HTTPError(twex.PAGE,429,"Too many requests",{"Retry-After":"600"},None)
        item=self.s.poll(LOCAL_OWNER,"reference-twitter")
        self.assertEqual(item["error_code"],"rate_limited")
        self.assertFalse(item["twexapi"]["exhausted"])
        rates={b["id"]:b["rate"] for b in item["backend_telemetry"]}
        self.assertEqual(rates["twexapi"]["effective_per_hour"],0)
        self.assertEqual(rates["twitter"]["effective_per_hour"],7200)
        self.assertEqual(self.calls,[twex.BALANCE,twex.PAGE])
        self.assertIsNone(twitter_schedule.provider_timing(self.db,self.now)[1])
        self.assertIsNotNone(twitter_schedule.provider_timing(self.db,self.now,"twexapi")[1])

    def test_media_reply_and_quote(self):
        value=twex.post(dict(tweet(),in_reply_to="41",in_reply_to_screen_name="other",
            quote=tweet("39"),media=[{"type":"photo","media_url":"https://pbs.twimg.com/media/example.jpg"},
            {"type":"video","streams":[{"url":"https://video.twimg.com/example.mp4","bitrate":3000}]}]))
        self.assertEqual(value["replying_to_status"],"41")
        self.assertEqual(value["quote"]["id"],"39")
        self.assertEqual(value["media"]["videos"][0]["url"],"https://video.twimg.com/example.mp4")

    def test_twex_continuation_and_exact_parent(self):
        from docsrc.acquisition.tweet_timeline import fetch_reply_parent,fetch_page
        def read(url,size,host,**options):
            return twex.fetch(self.state,url,size,host,**options)
        get=twex.route(self.state,True,read)
        bodies=[{"code":200,"data":[tweet()],"has_next_page":True,"next_cursor":"next+/="},
                {"code":200,"data":[tweet("40")],"has_next_page":False},
                {"code":200,"data":[tweet("39")]}]
        with patch.object(twex.network,"fetch",side_effect=[json.dumps(v).encode() for v in bodies]) as http:
            cursor=None
            for expected in ("42","40"):
                result=fetch_page("https://x.com/Fixture",begin=NOW-timedelta(days=1),end=NOW,
                                  get=get,cursor=cursor)
                self.assertEqual(result.items[0].identity.external_id,expected)
                cursor=result.next_cursor
            self.assertIsNone(cursor)
            self.assertEqual(http.call_args.kwargs["json_body"]["next_cursor"],"next+/=")
            parent=fetch_reply_parent({"id":"39","handle":"fixture"},get)
            self.assertEqual(parent["id"],"39")
            self.assertEqual(http.call_args.args[0],twex.LOOKUP)
            self.assertEqual(http.call_args.kwargs["json_body"],["39"])

    def test_cursor_and_embedded_error(self):
        def read(url,size,host,**options):
            if host==twex.FX:
                self.assertNotIn("cursor",url)
                return page()
            self.assertEqual(options["payload"]["next_cursor"],"opaque+/=")
            with patch.object(twex.network,"fetch",return_value=b'{"code":403,"msg":"Insufficient balance"}'):
                return twex.fetch(self.state,url,size,host,**options)
        get=twex.route(self.state,True,read)
        self.assertEqual(get("https://api.fxtwitter.com/2/profile/Fixture/statuses?count=20&cursor=twexapi%3Aopaque%2B%2F%3D",
                             4096,twex.FX),page())
        self.assertTrue(twex.status(self.state)["exhausted"])
        self.assertEqual(twex.credits({"balance":0.125,"currency":"USD"}),12500)
