"""Overview projection and real route logic on a committed, read-only registry."""
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from docsrc.core import delivery
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation, open_read_snapshot
from docsrc.core.io_steps import run_inline
from docsrc.core.library import Library
from docsrc.core.overview import activity, activity_periods, connector_activity, connector_activity_periods
from docsrc.server.http import Handler, snapshot_route
from docsrc.server.runtime import SchedulerHeartbeat
from test_delivery import command


class OverviewTest(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        self.state=root/"state"
        initialize(self.state,root/"notes")

    def test_read_only_route_and_periods(self):
        with open_read_snapshot(self.state) as (installation,db):
            lib=Library(installation,db)
            handler=Handler.__new__(Handler)
            handler.server=SimpleNamespace(authorities={"localhost:12345"},
                app=SimpleNamespace(library=lib,connector_heartbeat=SchedulerHeartbeat(),semantic_scheduler=None,
                                    tool_health=SimpleNamespace(view=lambda:{"issues":[]})))
            handler.command="GET"
            handler.headers=Message()
            handler.headers["Host"]="localhost:12345"
            handler._auth=lambda: SimpleNamespace(actor=LOCAL_OWNER,role="owner")
            result=[]
            handler._json=lambda code,value:result.append((code,value))
            for days,slots in ((1,24),(7,7),(30,30)):
                handler.path=f"/api/v2/collections/reference/overview?days={days}"
                self.assertTrue(snapshot_route("GET",handler.path))
                run_inline(handler._route())
                code,value=result.pop()
                self.assertEqual(code,200)
                self.assertEqual(len(value["activity"]["buckets"]),slots)
                self.assertEqual(value["activity"]["connectors"],[])
                self.assertEqual(value["index"]["active_sources"],0)
                self.assertIn("last_check",value["scheduler_status"])
            handler.path="/api/v2/collections/reference/overview?days=7&intake=lifetime"
            run_inline(handler._route())
            code,value=result.pop()
            pulse=value["activity"]
            self.assertEqual(code,200)
            self.assertEqual(pulse["lifetime"]["intake_progress"]["discovered"],0)
            self.assertEqual((pulse["days"],pulse["bucket_seconds"],len(pulse["buckets"])),(7,86400,7))
            self.assertTrue(all(b["acknowledged"]==b["indexed"]==0 for b in pulse["buckets"]))
            handler.path="/api/v2/overview?intake=bad"
            with self.assertRaises(ValueError):
                run_inline(handler._route())
            for days,slots in ((1,24),(7,7),(30,30),("lifetime",0)):
                handler.path=f"/api/v2/collections/reference/connectors/activity?days={days}"
                self.assertTrue(snapshot_route("GET",handler.path))
                run_inline(handler._route())
                code,pulse=result.pop()
                self.assertEqual(code,200)
                self.assertEqual(pulse["days"],days)
                self.assertEqual(len(pulse["buckets"]),slots)
                self.assertEqual(pulse["connectors"],[])
                self.assertNotIn("consumers",pulse)
                self.assertNotIn("classifier",pulse)
                if days=="lifetime":
                    self.assertEqual(pulse["lifetime"]["intake_progress"]["discovered"],0)
                    self.assertEqual(pulse["lifetime"]["acceptance"]["accepted"],0)
            for days,slots in ((1,24),(7,7),(30,30)):
                handler.path=f"/api/v2/collections/reference/index/activity?days={days}"
                self.assertTrue(snapshot_route("GET",handler.path))
                run_inline(handler._route())
                code,pulse=result.pop()
                self.assertEqual(code,200)
                self.assertEqual(pulse["days"],days)
                self.assertEqual(len(pulse["buckets"]),slots)
                self.assertEqual(sum(b["indexed"] for b in pulse["buckets"]),0)
                self.assertIsNone(pulse["last_indexed_batch"])
                self.assertNotIn("connectors",pulse)
            for path,has_lifetime in (("/api/v2/overview",False),("/api/v2/connectors/activity",True),
                                      ("/api/v2/index/activity",False)):
                handler.path=path+"?days=all"
                self.assertTrue(snapshot_route("GET",handler.path))
                run_inline(handler._route())
                code,bundle=result.pop()
                self.assertEqual(code,200)
                periods=bundle["periods"]
                expected={1,7,30,"lifetime"} if has_lifetime else {1,7,30}
                self.assertEqual(set(periods),expected)
                self.assertEqual(len({period["as_of"] for period in periods.values()}),1)
                self.assertEqual(periods[7]["buckets"],periods[30]["buckets"][-7:])
                self.assertEqual(len(periods[1]["buckets"]),24)
            handler.path="/api/v2/overview?days=all&intake=lifetime"
            with self.assertRaises(ValueError):
                run_inline(handler._route())
            for path in ("/api/v2/overview","/api/v2/connectors/activity","/api/v2/index/activity"):
                for query in ("days=2","days=1&days=7","other=1","days=bad"):
                    handler.path=path+"?"+query
                    with self.assertRaises(ValueError):
                        run_inline(handler._route())
            self.assertEqual(db.total_changes,0)

    def test_eligible_backlog_ignores_live_leases_and_expired_offers(self):
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            sub=delivery.create_subscription(lib,LOCAL_OWNER,"reference","consumer","from_now")
            exp=delivery.create_subscription(lib,LOCAL_OWNER,"reference","expiring","from_now",max_age_seconds=60)
            lib.save(LOCAL_OWNER,command("reference","item","Saved fixture"))
            now=datetime.now(timezone.utc)+timedelta(seconds=2)
            delivery.pull(lib,sub["id"],now=now)
            by_name=lambda at:{c["name"]:c for c in activity(lib,LOCAL_OWNER,"reference",now=at)["consumers"]}
            self.assertIsNone(by_name(now)["consumer"]["oldest_due_at"])
            aged=by_name(now+timedelta(hours=2))
            self.assertIsNotNone(aged["consumer"]["oldest_due_at"])
            self.assertIsNone(aged["expiring"]["oldest_due_at"])
            bundle=activity_periods(lib,LOCAL_OWNER,"reference",now=now)
            for days,pulse in bundle["periods"].items():
                self.assertEqual(pulse,activity(lib,LOCAL_OWNER,"reference",days=days,now=now))
            intake=connector_activity_periods(lib,LOCAL_OWNER,"reference",now=now)
            for days,pulse in intake.items():
                self.assertEqual(pulse,connector_activity(lib,LOCAL_OWNER,"reference",days=days,now=now))
            lifetime=activity(lib,LOCAL_OWNER,"reference",days=7,lifetime_intake=True,now=now)
            self.assertEqual(lifetime["lifetime"],bundle["lifetime_intake"]["lifetime"])
            self.assertEqual(aged["consumer"]["counts"]["leased"],1)
