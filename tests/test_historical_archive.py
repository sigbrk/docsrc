"""Historical import is independent of live polling, bounded and archive-only."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from docsrc.connectors import archive
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core import delivery
from docsrc.core.commands import LOCAL_OWNER, Conflict
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from test_substack import HOME, A, POST, preview_feed
from test_substack_subscriber import BODY, PREVIEW, response
from test_connectors import NOW


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        initialize(self.state, Path(tmp.name) / "notes")
        self.now = NOW
        self.calls = []
        self.archive_page_size = 12
        self.archive_records = [
            self.entry(42, "example", "only_paid", 1),
            self.entry(41, "free", "everyone", 2),
        ]
        self.paid_response = response()
        self.rss = preview_feed(f"<p>{PREVIEW}</p><a href='{POST}'>Read more</a>")

    def entry(self, id, slug, audience, days):
        return {"id": id, "slug": slug, "canonical_url": HOME + "/p/" + slug,
                "post_date": (NOW - timedelta(days=days)).isoformat(),
                "audience": audience, "title": slug, "publishedBylines": [{"name": "Author"}],
                "private": "never-retain"}

    @staticmethod
    def listing(posts, cursor=None):
        return json.dumps({"posts":posts,"nextCursor":cursor}).encode()

    def get(self, url, size, host):
        self.assertEqual(host, urlsplit(HOME).hostname)
        self.calls.append(url)
        if url == A:
            return self.rss
        if "/api/v1/archive?" in url:
            args = parse_qs(urlsplit(url).query)
            if invalid := next((key for key in ("limit","offset") if key in args),None):
                error=HTTPError(url,400,"Invalid value",{"Content-Type":"application/json"},None)
                error.body_json=json.dumps({"errors":[{"location":"query","param":invalid,
                    "value":args[invalid][0],"msg":"Invalid value"}]})
                raise error
            cursor=args.get("cursor",[None])[0]
            start=0 if cursor is None else next(i+1 for i,entry in enumerate(self.archive_records)
                                                if cursor==f"after:{entry['id']}")
            end=start+self.archive_page_size
            posts=self.archive_records[start:end]
            return self.listing(posts,f"after:{posts[-1]['id']}" if end<len(self.archive_records) else None)
        if url.endswith("/example"):
            return response(PREVIEW)
        return response(BODY, id=41, slug="free", canonical_url=HOME + "/p/free", audience="everyone")

    def subscriber_get(self, url, size, host):
        self.calls.append("authenticated:" + url)
        return self.paid_response

    def scheduler(self, lib):
        return Scheduler(lib, clock=lambda: self.now, get=self.get, subscriber_get=self.subscriber_get, subscriber_archive_get=self.get)

    def configure(self, s, *, subscriber=True, kind="substack"):
        item = s.configure(LOCAL_OWNER, ScheduleDefinition(kind=kind, interval_seconds=86400,
            initial_mode="available", admission_default="auto_save",
            settings={"feeds": [{"endpoint": HOME if kind=="substack" else A,
                "acquisition": "subscriber" if subscriber else "provider_record"}]}))
        return s.control(LOCAL_OWNER, item["id"], item["revision"], enabled=True)

    def action(self, s, item, action):
        job = item["authors"][0].get("archive")
        return s.archives.control(LOCAL_OWNER, item["id"], A, action, item["revision"], item["generation"],
            job["revision"] if job else None, job["job_id"] if job else None)

    def step(self, s, minutes=5):
        self.now += timedelta(minutes=minutes)
        s.run_due(LOCAL_OWNER)
        return s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]

    def test_bounded_publication_archive_with_source_processing(self):
        with open_installation(self.state) as (i,db):
            s=self.scheduler(Library(i,db))
            item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",admission_default="stage",
                settings={"feeds":[{"endpoint":HOME,"enabled":False,"acquisition":"subscriber",
                    "initial_archive":{"normal_processing":True,"begin":(NOW-timedelta(hours=36)).isoformat()}}]}))
            s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            for _ in range(8):
                done=self.step(s)
                if done["status"]!="running":
                    break
            self.assertTrue(done["target_reached"],done)
            self.assertEqual(done["counts"]["staged"],1)
            self.assertFalse(any(url.endswith("/free") for url in self.calls))

    def test_preview_upgrade_restart_quota_no_delivery_and_live_alias(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            s = self.scheduler(lib)
            item = self.configure(s, subscriber=False)
            first = s.poll(LOCAL_OWNER, item["id"])
            self.assertEqual(first["counts"].get("saved"), 1, first)
            original = db.execute("SELECT id,current_version_id FROM documents").fetchone()
            original_id, original_version = tuple(original)
            # Enable authorized acquisition after an existing feed preview.
            definition = ScheduleDefinition.model_validate(first["definition"])
            definition.settings["feeds"][0]["acquisition"] = "subscriber"
            item = s.configure(LOCAL_OWNER, definition, expected_revision=first["revision"])
            active = delivery.create_subscription(lib, LOCAL_OWNER, "reference", "reader", "from_now")
            item = self.action(s, item, "archive_start")
            self.assertEqual(item["authors"][0]["archive"]["status"], "running")
            baseline = db.execute("SELECT cursor FROM connector_runtime").fetchone()[0]
            self.calls.clear()
            self.step(s, 0)  # listing
            self.assertEqual(len(self.calls), 1)
            self.step(s, 0)  # quota denies another immediate request
            self.assertEqual(len(self.calls), 1)
            self.step(s)  # anonymous preview
            self.assertEqual(len(self.calls), 2)
        # Reopen the installation after persisting the exact preview word count.
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            s = self.scheduler(lib)
            self.step(s)  # subscriber article
            self.assertTrue(self.calls[-1].startswith("authenticated:"))
            self.step(s)  # free article
            job = self.step(s)  # exhausted listing and all entries settled
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual(job["counts"], {"saved": 2, "existing": 0, "skipped": 0})
            status=s.list(LOCAL_OWNER)[0]
            for totals in (status,status["authors"][0]):
                self.assertEqual(totals["intake_totals"]["saved"],3)
                self.assertEqual(totals["intake_progress"]["discovered"],3)
                self.assertEqual(totals["acceptance"]["accepted"],3)
                self.assertEqual(totals["acceptance"]["saved_only"],2)
            start=int(NOW.timestamp())
            activity=s.overview(LOCAL_OWNER,"reference",start=start,end=start+3600,step=3600)[0]["activity"][0]
            self.assertEqual((activity["discovered"],activity["saved_only"],activity["classified"]),(3,2,0))
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 2)
            self.assertIn(BODY.encode(), lib.read_artifact(LOCAL_OWNER, original_id, None, "original", "substack-post.html"))
            self.assertNotEqual(db.execute("SELECT current_version_id FROM documents WHERE id=?", (original_id,)).fetchone()[0],
                                original_version)
            self.assertEqual(db.execute("SELECT cursor FROM connector_runtime").fetchone()[0], baseline)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_delivery_blocks").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries WHERE subscription_id=?",
                                        (active["id"],)).fetchone()[0], 0)
            self.assertNotIn("never-retain", db.execute("SELECT state FROM connector_archives").fetchone()[0])
            # Subsequent RSS with a different GUID must not duplicate/downgrade.
            self.rss = preview_feed(f"<p>{PREVIEW}</p><a href='{POST}'>Read more</a>", key="new-guid")
            self.calls.clear()
            current = s.list(LOCAL_OWNER)[0]
            result = s.poll(LOCAL_OWNER, current["id"])
            self.assertIsNone(result["error_code"], result)
            self.assertEqual(self.calls, [A])
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 2)
            self.assertIn(BODY.encode(), lib.read_artifact(LOCAL_OWNER, original_id, None, "original", "substack-post.html"))
            # A changed access marker can signal a public/paid transition;
            # one successful verification is enough if the body and access
            # are actually unchanged.
            saved_version=db.execute("SELECT current_version_id FROM documents WHERE id=?",(original_id,)).fetchone()[0]
            self.rss=preview_feed(f"<p>{PREVIEW}</p>",key="new-guid")
            self.calls.clear()
            self.assertIsNone(s.poll(LOCAL_OWNER,current["id"])["error_code"])
            self.assertEqual(self.calls,[A,"authenticated:"+HOME+"/api/v1/posts/example"])
            self.assertEqual(db.execute("SELECT current_version_id FROM documents WHERE id=?",(original_id,)).fetchone()[0],saved_version)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries WHERE subscription_id=?",(active["id"],)).fetchone()[0],0)
            self.calls.clear()
            self.assertIsNone(s.poll(LOCAL_OWNER,current["id"])["error_code"])
            self.assertEqual(self.calls,[A])

    def test_paid_skip_pause_resume_and_cancel(self):
        with open_installation(self.state) as (i, db):
            s = self.scheduler(Library(i, db))
            item = self.configure(s, subscriber=False)
            s.poll(LOCAL_OWNER, item["id"])
            item = s.list(LOCAL_OWNER)[0]
            item = self.action(s, item, "archive_start")
            self.step(s, 0)
            job = self.step(s, 0)
            self.assertEqual(job["counts"]["skipped"], 1)
            fresh = s.list(LOCAL_OWNER)[0]
            paused = self.action(s, fresh, "archive_pause")
            self.assertEqual(paused["authors"][0]["archive"]["status"], "paused")
            with self.assertRaises(Conflict):
                self.action(s, fresh, "archive_cancel")
            self.step(s)
            self.assertEqual(len(self.calls), 2)
            resumed = self.action(s, s.list(LOCAL_OWNER)[0], "archive_resume")
            self.step(s)
            cancelled = self.action(s, s.list(LOCAL_OWNER)[0], "archive_cancel")
            self.assertEqual(cancelled["authors"][0]["archive"]["status"], "cancelled")
            self.assertEqual(db.execute("SELECT count(*) FROM connector_archives").fetchone()[0], 1)
            self.assertEqual(resumed["authors"][0]["archive"]["job_id"], cancelled["authors"][0]["archive"]["job_id"])

    def test_denial_keeps_descriptor_and_resumes(self):
        with open_installation(self.state) as (i, db):
            s = self.scheduler(Library(i, db))
            item = self.configure(s)
            # Avoid consuming the history fixture through ordinary live polling.
            s.poll(LOCAL_OWNER, item["id"])
            # Different archive article from the live one.
            self.archive_records = [self.entry(43, "old", "only_paid", 1)]
            self.get = lambda url, size, host: (self.listing(self.archive_records)
                if "/archive?" in url else response(PREVIEW, id=43, slug="old", canonical_url=HOME+"/p/old"))
            s.get = self.get
            s.subscriber_archive_get = self.get
            s.subscriber_get = lambda *_: response(PREVIEW, id=43, slug="old", canonical_url=HOME+"/p/old")
            self.action(s, s.list(LOCAL_OWNER)[0], "archive_start")
            self.step(s)
            self.step(s)
            job = self.step(s)
            self.assertEqual(job["status"], "paused", job)
            self.assertEqual(job["pending"], 1)
            self.assertIn("preview", job["last_error"]["detail"])
            s.subscriber_get = lambda *_: response(BODY, id=43, slug="old", canonical_url=HOME+"/p/old")
            self.action(s, s.list(LOCAL_OWNER)[0], "archive_resume")
            job = self.step(s)
            self.assertEqual(job["counts"]["saved"], 1, job)

    def test_provider_cooldown_and_shared_hourly_accounting(self):
        with open_installation(self.state) as (_, db):
            archive.set_quota(db, "substack", NOW, 20, 10)
            self.assertTrue(archive.reserve(db, "substack", NOW))
            self.assertFalse(archive.reserve(db, "substack", NOW))
            later = NOW + timedelta(minutes=30)
            for _ in range(19):
                archive.live_attempt(db, "substack", later)
            self.assertFalse(archive.reserve(db, "substack", later))
            archive.cooldown(db, "substack", later, HTTPError(A, 429, "rate", {"Retry-After": "7200"}, None))
            self.assertFalse(archive.reserve(db, "substack", later+timedelta(hours=1)))
            self.assertGreater(archive.live_gate(db, "substack", later+timedelta(hours=1)), archive.stamp(later))
            self.assertTrue(archive.reserve(db, "substack", later+timedelta(hours=2)))
            archive.set_quota(db, "substack", later+timedelta(hours=2), 20, 0)
            self.assertFalse(archive.reserve(db, "substack", later+timedelta(hours=3)))

    def test_generic_rss_has_no_archive_capability(self):
        with open_installation(self.state) as (i, db):
            s = self.scheduler(Library(i, db))
            item = self.configure(s, subscriber=False, kind="rss")
            self.assertNotIn("archive", item["authors"][0])
            with self.assertRaises(ValueError):
                self.action(s, item, "archive_start")
            self.assertEqual([r["kind"] for r in s.catalogue() if r["historical_archive"]], ["substack", "twitter"])

    def test_extend_during_listing_keeps_paid_result_and_revision_fence(self):
        with open_installation(self.state) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            def control(action,revision,job_id,days):
                return s.archives.control(LOCAL_OWNER,item["id"],A,action,item["revision"],item["generation"],
                    revision,job_id,archive_options={"begin":(NOW-timedelta(days=days)).isoformat()})["authors"][0]["archive"]
            job=control("archive_start",None,None,1)
            steps=s.run_due_steps(LOCAL_OWNER)
            response=next(steps).work()
            extended=control("archive_update",job["revision"],job["job_id"],3)
            with self.assertRaises(Conflict):
                control("archive_update",job["revision"],job["job_id"],5)
            with self.assertRaises(StopIteration):
                steps.send(response)
            current=s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual(current["revision"],extended["revision"])
            self.assertEqual(current["options"],extended["options"])
            self.assertEqual(current["pending"],2)
            self.assertEqual(current["pages"],1)
            self.assertEqual(archive.quota_view(db,"substack",self.now)["archive_attempts"],1)

    def test_pause_during_listing_fences_result_but_charges_request(self):
        from docsrc.core.io_steps import IO
        with open_installation(self.state) as (i, db):
            s = self.scheduler(Library(i, db))
            item = self.configure(s, subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            item = self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            steps = s.run_due_steps(LOCAL_OWNER)
            request = next(steps)
            self.assertIsInstance(request, IO)
            result = request.work()
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_pause")
            with self.assertRaises(StopIteration):
                steps.send(result)
            job = s.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual(job["status"],"paused")
            self.assertEqual(job["pending"],0)
            self.assertEqual(archive.quota_view(db,"substack",self.now)["archive_attempts"],1)

    def test_cursor_resumes_after_restart_without_skipping_existing_entries(self):
        with open_installation(self.state) as (i, db):
            self.archive_page_size=1
            s = self.scheduler(Library(i,db))
            item = self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0)
            self.step(s,0)  # skip gated
        self.archive_records.insert(0,self.entry(99,"new", "everyone",0))
        with open_installation(self.state) as (i, db):
            s = self.scheduler(Library(i,db))
            job = self.step(s)
            self.assertEqual(job["status"],"running",job)
            self.assertEqual(job["pending"],1)
            self.assertTrue(self.calls[-1].endswith("&cursor=after%3A42"))
            self.step(s)  # save free
            job = self.step(s)
            self.assertEqual(job["status"],"completed",job)
            self.assertEqual(job["counts"],{"saved":1,"existing":0,"skipped":1})

    def test_archive_cookie_scope(self):
        from docsrc.acquisition.substack import fetch_archive, SubstackAccessError
        from unittest.mock import patch
        endpoint=HOME+"/api/v1/archive?sort=new"
        host=urlsplit(HOME).hostname
        with patch("docsrc.acquisition.substack.session_cookie",return_value="substack.sid=fixture") as cookie, \
                patch("docsrc.acquisition.substack.fetch",return_value=b"[]") as get:
            self.assertEqual(fetch_archive(endpoint,100,host),b"[]")
            self.assertEqual(fetch_archive(endpoint+"&cursor=next%2B%2F%3D",100,host),b"[]")
            self.assertEqual(get.call_args.kwargs["cookie_header"],"substack.sid=fixture")
            for bad in (endpoint+"&redirect=https://other.example",endpoint.replace(host,"other.example"),
                        HOME+"/api/v1/posts/example",endpoint+"&limit=50",endpoint+"&offset=11",
                        endpoint+"&cursor=abc&cursor=def",endpoint+"&cursor=%00"):
                with self.assertRaises(SubstackAccessError):
                    fetch_archive(bad,100,host)
            self.assertEqual(cookie.call_count,2)
            self.assertEqual(get.call_count,2)

    def test_restart_old_offset_archive_reuses_saved_article(self):
        self.archive_records=[self.entry(41,"free","everyone",1)]
        with open_installation(self.state) as (i, db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0)
            self.assertEqual(self.step(s)["counts"]["saved"],1)
            row=s.archives.row(item["id"],A)
            state=json.loads(row["state"])
            for key in ("cursor","seen","exhausted","last_listing"):
                state.pop(key)
            state.update(offset=0,overlap=41,last_error={"code":"http_400","detail":"HTTP 400"})
            with db:
                db.execute("UPDATE connector_archives SET status='paused',state=? WHERE job_id=?",
                           (json.dumps(state),row["job_id"]))
            self.calls.clear()
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_resume")
            job=self.step(s,0)
            self.assertEqual((job["status"],job["counts"]["saved"]),("paused",1))
            self.assertIn("Cancel the archive and start Archive history again",job["last_error"]["detail"])
            self.assertEqual((job["last_error"]["code"],job["last_error"]["phase"]),
                             ("substack_archive_checkpoint_incompatible","preparation"))
            self.assertEqual(self.calls,[])
            self.assertEqual(job["job_id"],row["job_id"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_cancel")
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.assertEqual(self.step(s)["pending"],1)
            self.step(s)
            completed=self.step(s)
            self.assertEqual(completed["status"],"completed")
            self.assertEqual(completed["counts"],{"saved":0,"existing":1,"skipped":0})
            self.assertEqual(self.calls,[HOME+"/api/v1/archive?sort=new"])

    def test_local_subscriber_lookup_failure_is_identified_before_http(self):
        from docsrc.acquisition.substack import COOKIES_ENV
        from docsrc.core.status import operations

        with patch.dict(os.environ), open_installation(self.state) as (i, db):
            os.environ.pop(COOKIES_ENV, None)
            library = Library(i, db)
            scheduler = Scheduler(library, clock=lambda: self.now, get=self.get,
                                  subscriber_get=self.subscriber_get)
            item = self.configure(scheduler)
            scheduler.poll(LOCAL_OWNER, item["id"])
            self.action(scheduler, scheduler.list(LOCAL_OWNER)[0], "archive_start")
            with patch("docsrc.acquisition.substack.fetch") as fetch:
                job = self.step(scheduler, 0)
                fetch.assert_not_called()
            self.assertEqual(job["status"], "paused", job)
            failure = job["last_error"]
            self.assertEqual((failure["code"], failure["phase"]), ("substack_cookie_lookup_failed", "credentials"))
            self.assertIn("State directory under Settings", failure["detail"])
            self.assertNotIn(str(self.state), failure["detail"])
            self.assertNotIn("response_id", failure)
            diagnostics = operations(library, LOCAL_OWNER)["operations"]
            self.assertEqual(diagnostics["http_failures"], [])
            recorded, = diagnostics["archive_failures"]
            self.assertEqual(recorded["detail"], failure["detail"])

    def test_http_errors_show_bounded_details_and_expire(self):
        from docsrc.connectors.http_diagnostics import expire_connector_diagnostics
        from docsrc.core.status import connector_http_failure, operations

        started=datetime.now(timezone.utc)
        self.now=started
        body=BytesIO(b'{"message":"private provider response"}')
        preview='{\n  "message": "Invalid offset"\n}'
        def archive_rejected(url,*_):
            error=HTTPError(url,400,"private reason",{"Content-Type":"application/json; charset=UTF-8",
                "Content-Length":"39","CF-Ray":"0123456789abcdef-IAD","Set-Cookie":"private cookie"},body)
            error.body_json=preview
            raise error

        with open_installation(self.state) as (i,db):
            library=Library(i,db)
            scheduler=self.scheduler(library)
            item=self.configure(scheduler)
            scheduler.poll(LOCAL_OWNER,item["id"])
            scheduler.subscriber_archive_get=archive_rejected
            self.action(scheduler,scheduler.list(LOCAL_OWNER)[0],"archive_start")
            with patch.object(body,"read",wraps=body.read) as read:
                job=self.step(scheduler,0)
                read.assert_not_called()
            self.assertEqual(job["status"],"paused",job)
            entries=operations(library,LOCAL_OWNER)["operations"]
            response,=entries["http_failures"]
            self.assertEqual(connector_http_failure(library,LOCAL_OWNER,"reference",response["id"]),response)
            failure,=entries["archive_failures"]
            self.assertEqual((failure["state"],failure["response_id"]),("paused",response["id"]))
            slot=scheduler.list(LOCAL_OWNER)[0]["poll_activity"]["buckets"][-1]
            self.assertEqual((slot["archive_errors"],slot["poll_errors"],slot["failed"]),(1,0,0))
            event,=slot["errors"]
            self.assertEqual((event["scope"],event["response_id"]),("archive",response["id"]))
            self.assertEqual(response,{"id":job["last_error"]["response_id"],"at":archive.stamp(started),
                "kind":"substack","lane":"archive","status":400,"host":urlsplit(HOME).hostname,
                "source":urlsplit(HOME).hostname,"subscriber_request":True,"endpoint":"/api/v1/archive",
                "sort":"new","continuation":False,"content_type":"application/json","content_length":39,
                "cloudflare_ray":"0123456789abcdef-IAD","body_json":preview})
            self.assertNotIn("private",db.execute("SELECT counts FROM connector_runtime").fetchone()[0])

            self.now+=timedelta(hours=23)
            def poll_rejected(url,*_):
                raise HTTPError(url,502,"bad gateway",{"Content-Type":"text/html"},None)
            scheduler.get=poll_rejected
            poll=scheduler.poll(LOCAL_OWNER,item["id"])
            poll_id=poll["last_poll_error"]["response_id"]
            self.assertEqual(poll["error_code"],"http_502")
            self.now=started+timedelta(hours=24)
            with patch("docsrc.core.status.datetime") as clock:
                clock.now.return_value=self.now
                entries=operations(library,LOCAL_OWNER)["operations"]
                current,=entries["http_failures"]
                self.assertEqual((current["id"],current["endpoint"],current["lane"]),(poll_id,"/feed","poll"))
                active,=entries["archive_failures"]
                self.assertNotIn("response_id",active)
                self.assertIsNone(connector_http_failure(library,LOCAL_OWNER,"reference",response["id"]))
            job=scheduler.list(LOCAL_OWNER)[0]["authors"][0]["archive"]
            self.assertEqual((job["status"],job["last_error"]["code"]),("paused","http_400"))
            self.assertNotIn("response_id",job["last_error"])
            expire_connector_diagnostics(db,self.now)
            retained=json.loads(db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
            self.assertEqual([event["id"] for event in retained["http_failures"]],[poll_id])
            self.assertEqual(retained["poll_activity"]["archive_errors"],[])
            with db:
                db.execute("""UPDATE connector_archives SET state=json_set(state,'$.last_error',
                           json('{"code":"http_400","detail":"HTTP 400"}'))""")
            with patch("docsrc.core.status.datetime") as clock:
                clock.now.return_value=self.now
                legacy,=operations(library,LOCAL_OWNER)["operations"]["archive_failures"]
            self.assertEqual((legacy["code"],legacy["detail"],legacy["state"]),("http_400","HTTP 400","paused"))
            self.assertNotIn("at",legacy)

    def test_existing_article_reused_and_deleted_article_not_reimported(self):
        from docsrc.core.deletion import delete, plan_delete
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            s=self.scheduler(lib)
            item=self.configure(s)
            result=s.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(result["error_code"],result)
            self.archive_records=self.archive_records[:1]
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0)
            job=self.step(s,0)
            self.assertEqual(job["counts"]["existing"],1,job)
            job=self.step(s)
            self.assertEqual(job["status"],"completed",job)
            source=db.execute("SELECT id FROM documents").fetchone()[0]
            delete(lib,LOCAL_OWNER,source,plan_delete(lib,LOCAL_OWNER,source)["digest"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s)
            job=self.step(s,0)
            self.assertEqual(job["counts"]["skipped"],1,job)
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],0)

    def test_quota_change_reschedules_without_erasing_usage(self):
        with open_installation(self.state) as (_,db):
            archive.set_quota(db,"substack",NOW,10,10)
            self.assertTrue(archive.reserve(db,"substack",NOW))
            later=NOW+timedelta(minutes=10)
            view=archive.set_quota(db,"substack",later,120,10)
            self.assertEqual(view["archive_attempts"],1)
            self.assertEqual(view["available_at"],archive.stamp(later))
            self.assertTrue(archive.reserve(db,"substack",later))
            reduced=archive.set_quota(db,"substack",later,100,5)
            self.assertEqual(reduced["archive_attempts"],2)
            self.assertEqual(reduced["available_at"],archive.stamp(later+timedelta(minutes=12)))

    def test_zero_share_round_trip_keeps_reservation_spacing(self):
        with open_installation(self.state) as (_,db):
            archive.set_quota(db,"substack",NOW,120,10)
            self.assertTrue(archive.reserve(db,"substack",NOW))
            archive.set_quota(db,"substack",NOW+timedelta(minutes=1),120,0)
            view=archive.set_quota(db,"substack",NOW+timedelta(minutes=2),60,10)
            self.assertEqual(view["available_at"],archive.stamp(NOW+timedelta(minutes=10)))
            self.assertEqual(view["archive_attempts"],1)
            archive.set_quota(db,"substack",NOW+timedelta(minutes=2),60,0)
            rewound=archive.set_quota(db,"substack",NOW-timedelta(minutes=1),120,10)
            self.assertEqual(rewound["next_archive_at"],archive.stamp(NOW+timedelta(minutes=5)))
            self.assertEqual(rewound["archive_attempts"],1)

    def test_cancel_clears_stale_error_and_quota_wait(self):
        with open_installation(self.state) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            def limited(url,*_):
                raise HTTPError(url,429,"rate limited",{"Retry-After":"900"},None)
            s.get=limited
            job=self.step(s,0)
            self.assertTrue(job["waiting_for_quota"])
            self.assertIsNotNone(job["last_error"])
            job=self.action(s,s.list(LOCAL_OWNER)[0],"archive_cancel")["authors"][0]["archive"]
            self.assertEqual(job["status"],"cancelled")
            self.assertFalse(job["waiting_for_quota"])
            self.assertIsNone(job["last_error"])
            self.assertEqual(job["pending"],0)

    def test_429_retries_on_provider_cooldown_not_daily_poll(self):
        with open_installation(self.state) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            def limited(url,*_):
                raise HTTPError(url,429,"rate limited",{"Retry-After":"900"},None)
            s.get=limited
            job=self.step(s,0)
            self.assertEqual(job["status"],"running")
            self.assertEqual(job["due_at"],archive.stamp(self.now+timedelta(minutes=15)))
            blocked=s.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(blocked["deferred_until"],job["due_at"])
            self.assertEqual(blocked["backend_telemetry"][0]["rate"]["effective_per_hour"],0)
            s.get=self.get
            job=self.step(s,15)
            self.assertEqual(job["pending"],2,job)
            rate=s.list(LOCAL_OWNER)[0]["backend_telemetry"][0]["rate"]
            self.assertEqual((rate["configured_per_hour"],rate["effective_per_hour"]),(120,60))

    def test_quota_increase_wakes_rate_limited_job_after_cooldown(self):
        with open_installation(self.state) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            archive.set_quota(db,"substack",self.now,10,10)
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            def limited(url,*_):
                raise HTTPError(url,429,"rate limited",{"Retry-After":"300"},None)
            s.get=limited
            job=self.step(s,0)
            self.assertEqual(job["due_at"],archive.stamp(self.now+timedelta(hours=1)))
            self.assertTrue(job["waiting_for_quota"])
            self.now+=timedelta(minutes=10)
            archive.set_quota(db,"substack",self.now,120,10)
            s.get=self.get
            job=self.step(s,0)
            self.assertEqual(job["pending"],2,job)
            self.assertEqual(archive.quota_view(db,"substack",self.now)["archive_attempts"],2)

    def test_transient_archive_error_retries_independently_of_live_interval(self):
        with open_installation(self.state) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            def unavailable(url,*_):
                raise HTTPError(url,503,"unavailable",None,None)
            s.get=unavailable
            job=self.step(s,0)
            self.assertEqual(job["status"],"running")
            self.assertEqual(job["due_at"],archive.stamp(self.now+timedelta(seconds=30)))
            self.assertEqual(self.step(s,1)["waiting_for_quota"],True)
            s.get=self.get
            self.assertEqual(self.step(s,4)["pending"],2)

    def test_local_save_io_failure_pauses_without_network_retry(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            self.archive_records=self.archive_records[1:]
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0)
            with patch.object(lib,"save",side_effect=OSError(28,"private path","/private/archive")):
                job=self.step(s,5)
            self.assertEqual(job["status"],"paused",job)
            self.assertEqual(job["last_error"]["code"],"archive_storage_io")
            self.assertNotIn("/private/archive",json.dumps(job))
            self.assertFalse(job["waiting_for_quota"])
            self.assertEqual(job["pending"],1)
            slot=s.list(LOCAL_OWNER)[0]["poll_activity"]["buckets"][-1]
            self.assertEqual(slot["archive_errors"],1)
            error,=slot["errors"]
            self.assertEqual((error["code"],error["phase"]),("archive_storage_io","processing"))
            self.assertNotIn("response_id",error)
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_resume")
            self.assertEqual(self.step(s,5)["counts"]["saved"],1)

    def test_deleting_article_removes_buffered_listing_entry(self):
        from docsrc.core.deletion import delete,plan_delete
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s,subscriber=False)
            item=s.poll(LOCAL_OWNER,item["id"])
            document=db.execute("SELECT id FROM documents").fetchone()[0]
            definition=ScheduleDefinition.model_validate(item["definition"])
            definition.budget.items=1
            item=s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            self.archive_records=[self.entry(41,"free","everyone",1),self.entry(42,"example","only_paid",2)]
            self.action(s,item,"archive_start")
            self.step(s,0)
            state=json.loads(db.execute("SELECT state FROM connector_archives").fetchone()[0])
            self.assertEqual([entry["id"] for entry in state["buffered"]],[42])
            delete(lib,LOCAL_OWNER,document,plan_delete(lib,LOCAL_OWNER,document)["digest"])
            self.assertEqual(self.step(s)["counts"],{"saved":1,"existing":0,"skipped":1})
            self.assertEqual(self.step(s)["status"],"completed")
            self.assertNotIn(HOME+"/api/v1/posts/example",self.calls)

    def test_deleting_failed_pending_article_clears_private_metadata_and_skip_permission(self):
        from docsrc.core.deletion import delete,plan_delete
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s,subscriber=False)
            item=s.poll(LOCAL_OWNER,item["id"])
            source=db.execute("SELECT id FROM documents").fetchone()[0]
            definition=ScheduleDefinition.model_validate(item["definition"])
            definition.settings["feeds"][0]["acquisition"]="subscriber"
            item=s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            self.action(s,item,"archive_start")
            self.step(s,0)
            self.step(s,5)
            self.paid_response=response(PREVIEW)
            failed=self.step(s,5)
            self.assertEqual(failed["status"],"paused",failed)
            self.assertTrue(failed["can_skip"])
            delete(lib,LOCAL_OWNER,source,plan_delete(lib,LOCAL_OWNER,source)["digest"])
            restored=s.list(LOCAL_OWNER)[0]
            job=restored["authors"][0]["archive"]
            self.assertEqual(job["pending"],1)
            self.assertFalse(job["can_skip"])
            self.assertIsNone(job["last_error"])
            self.assertGreater(job["revision"],failed["revision"])
            state=json.loads(db.execute("SELECT state FROM connector_archives").fetchone()[0])
            self.assertEqual([e["id"] for e in state["pending"]],[41])
            self.assertNotIn(POST,json.dumps(state["pending"]))
            self.action(s,restored,"archive_resume")
            self.assertEqual(self.step(s,5)["counts"],{"saved":1,"existing":0,"skipped":1})

    def test_preview_deleted_before_archive_is_suppressed_by_canonical_url(self):
        from docsrc.core.deletion import delete,plan_delete
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s,subscriber=False)
            saved=s.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(saved["counts"].get("saved"),1)
            source=db.execute("SELECT id FROM documents").fetchone()[0]
            delete(lib,LOCAL_OWNER,source,plan_delete(lib,LOCAL_OWNER,source)["digest"])
            definition=ScheduleDefinition.model_validate(saved["definition"])
            definition.settings["feeds"][0]["acquisition"]="subscriber"
            item=s.configure(LOCAL_OWNER,definition,expected_revision=saved["revision"])
            self.archive_records=self.archive_records[:1]
            self.action(s,item,"archive_start")
            self.calls.clear()
            self.step(s,0)
            job=self.step(s,0)
            self.assertEqual(job["counts"]["skipped"],1,job)
            self.assertEqual(len(self.calls),1)
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],0)
            self.rss=preview_feed(f"<p>{PREVIEW}</p>",key="changed-guid")
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],0)

    def test_repeated_listing_and_page_ceiling_are_recoverable(self):
        with open_installation(self.state) as (i,db):
            self.archive_page_size=1
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            definition=ScheduleDefinition.model_validate(item["definition"])
            definition.settings["feeds"][0]["archive_max_pages"]=1
            item=s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            self.action(s,item,"archive_start")
            self.step(s,0);self.step(s,0)
            job=self.step(s,5)
            self.assertEqual(job["status"],"paused")
            self.assertIn("maximum archive pages",job["last_error"]["detail"])
            item=s.list(LOCAL_OWNER)[0]
            definition.settings["feeds"][0]["archive_max_pages"]=10
            item=s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            self.action(s,item,"archive_resume")
            # A provider returning the same cursor must not loop indefinitely.
            s.get=lambda *_:self.listing(self.archive_records[:1],"after:42")
            job=self.step(s,5)
            self.assertEqual(job["status"],"paused")
            self.assertIn("did not advance",job["last_error"]["detail"])

    def test_failed_post_can_be_skipped_without_losing_remainder(self):
        with open_installation(self.state) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=True)
            s.poll(LOCAL_OWNER,item["id"])
            self.archive_records=[self.entry(43,"missing","everyone",1),self.archive_records[1]]
            original_get=self.get
            def get(url,*args):
                if url.endswith("/missing"):
                    raise HTTPError(url,404,"not found",None,None)
                return original_get(url,*args)
            s.get=get
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0)
            job=self.step(s,5)
            self.assertEqual(job["status"],"paused",job)
            self.assertEqual(job["pending"],2)
            self.assertTrue(job["can_skip"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_skip")
            job=self.step(s,5)
            self.assertEqual(job["counts"]["saved"],1)
            self.assertEqual(job["counts"]["skipped"],1)
            self.assertEqual(job["skipped_failed"],1)
            self.assertEqual(self.step(s,5)["status"],"completed")

    def test_saved_post_with_unfinished_identity_binding_cannot_be_skipped(self):
        with open_installation(self.state) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=True)
            s.poll(LOCAL_OWNER,item["id"])
            self.archive_records=self.archive_records[1:]
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0)
            with patch.object(archive.SubstackHistory,"bind",side_effect=Conflict("Identity conflict")):
                job=self.step(s,5)
            self.assertEqual(job["status"],"paused",job)
            self.assertEqual(job["pending"],1)
            self.assertFalse(job["can_skip"])
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],2)
            with self.assertRaisesRegex(Conflict,"saved or pending intake"):
                self.action(s,s.list(LOCAL_OWNER)[0],"archive_skip")
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_resume")
            self.assertEqual(self.step(s,0)["counts"]["saved"],1)

    def test_live_changed_preview_can_update_archived_article_but_not_reused_slug(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s)
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.archive_records=self.archive_records[:1]
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0);self.step(s,0);self.step(s,5)
            original=db.execute("SELECT id,current_version_id FROM documents").fetchone()
            revised_preview="The revised beginning of this article."
            revised_body=revised_preview+" The rest of this revised article provides several important new conclusions."
            self.rss=preview_feed(f"<p>{revised_preview}</p>",key="changed")
            self.paid_response=response(revised_body,wordcount=len(revised_body.split()))
            updated=s.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(updated["error_code"],updated)
            current=db.execute("SELECT id,current_version_id FROM documents").fetchone()
            self.assertEqual(current["id"],original["id"])
            self.assertNotEqual(current["current_version_id"],original["current_version_id"])
            self.assertIn(revised_body.encode(),lib.read_artifact(LOCAL_OWNER,current["id"],None,"original","substack-post.html"))
            # A new provider ID at the same URL must never overwrite history.
            self.rss=preview_feed("<p>Different article</p>",key="new-id")
            self.paid_response=response(BODY,id=99)
            bad=s.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(bad["error_code"],"substack_access_unverified",bad)
            self.assertEqual(db.execute("SELECT current_version_id FROM documents").fetchone()[0],current["current_version_id"])

    def test_archive_only_article_is_in_monitored_source_library_filter(self):
        from docsrc.core.catalog import Catalog
        from docsrc.core import source_directory
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            self.archive_records=[self.archive_records[1]]
            item=self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0);self.step(s,5);self.step(s,5)
            ident=source_directory.list_sources(db,LOCAL_OWNER,"reference")["items"][0]["id"]
            result=Catalog(lib).search(LOCAL_OWNER,monitored_source=ident)
            self.assertEqual(result["total"],2,result)

    def test_withdrawn_preview_requires_same_publication_evidence(self):
        from docsrc.core.deletion import withdraw

        other_feed="https://other.example/feed"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            self.archive_records[0]["audience"]="everyone"
            self.rss=preview_feed("<p>Publication preview</p>",key="free-guid").replace(
                POST.encode(),(HOME+"/p/free").encode())

            def get(url,size,host):
                if url==other_feed:
                    return preview_feed("<p>External feed excerpt</p>",key="external-guid")
                if url==HOME+"/api/v1/posts/example":
                    self.calls.append(url)
                    return response(audience="everyone")
                return self.get(url,size,host)

            s.get=get
            other=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",initial_mode="available",
                admission_default="auto_save",settings={"feeds":[{"endpoint":other_feed}]}))
            item=self.configure(s,subscriber=False)
            for connector in (other,item):
                self.assertIsNone(s.poll(LOCAL_OWNER,connector["id"])["error_code"])
            for source in db.execute("SELECT id,current_version_id FROM documents").fetchall():
                withdraw(lib,LOCAL_OWNER,source["id"],source["current_version_id"])

            self.action(s,item,"archive_start")
            s.run_due(LOCAL_OWNER)
            self.now+=timedelta(minutes=5)
            s.run_due(LOCAL_OWNER)
            s.run_due(LOCAL_OWNER)
            job=s.archives.view(item["id"],A)
            self.assertEqual(job["counts"],{"saved":1,"existing":0,"skipped":1})
            self.assertIn(HOME+"/api/v1/posts/example",self.calls)
            self.assertNotIn(HOME+"/api/v1/posts/free",self.calls)
            self.assertEqual(db.execute("SELECT count(*) FROM documents WHERE visibility='withdrawn'").fetchone()[0],2)

    def test_changed_preview_with_same_body_does_not_deliver_or_refetch(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s)
            s.poll(LOCAL_OWNER,item["id"])
            self.archive_records=self.archive_records[:1]
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0);self.step(s,0);self.step(s,5)
            active=delivery.create_subscription(lib,LOCAL_OWNER,"reference","reader","from_now")
            original=db.execute("SELECT current_version_id FROM documents").fetchone()[0]
            self.rss=preview_feed("<p>The beginning of the article. The remaining discussion</p>",key="changed-preview-only")
            self.calls.clear()
            first=s.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(first["error_code"],first)
            self.assertEqual(len(self.calls),2)
            self.assertEqual(db.execute("SELECT current_version_id FROM documents").fetchone()[0],original)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries WHERE subscription_id=?",(active["id"],)).fetchone()[0],0)
            self.calls.clear()
            second=s.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(second["error_code"],second)
            self.assertEqual(self.calls,[A])

    def test_same_verified_body_with_changed_title_is_a_live_revision(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s)
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.archive_records=self.archive_records[:1]
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0);self.step(s,0);self.step(s,5)
            original=db.execute("SELECT id,current_version_id FROM documents").fetchone()
            self.rss=self.rss.replace(b"<title>Example post</title>",b"<title>Corrected title</title>")
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            current=db.execute("SELECT d.id,d.current_version_id,v.metadata FROM documents d JOIN versions v ON v.id=d.current_version_id").fetchone()
            self.assertEqual(current["id"],original["id"])
            self.assertNotEqual(current["current_version_id"],original["current_version_id"])
            self.assertEqual(json.loads(current["metadata"])["title"],"Corrected title")

    def test_same_body_access_change_updates_paid_labels(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            item=self.configure(s)
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.archive_records=self.archive_records[:1]
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0);self.step(s,0);self.step(s,5)
            old=db.execute("SELECT v.id,v.metadata FROM documents d JOIN versions v ON v.id=d.current_version_id").fetchone()
            self.assertIn("substack/paid",json.loads(old["metadata"])["tags"])
            self.rss=preview_feed(f"<p>{PREVIEW}</p>")
            self.paid_response=response(audience="everyone")
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            current=db.execute("SELECT v.id,v.metadata FROM documents d JOIN versions v ON v.id=d.current_version_id").fetchone()
            self.assertNotEqual(current["id"],old["id"])
            self.assertNotIn("substack/paid",json.loads(current["metadata"])["tags"])
            self.assertNotIn("substack/subscriber-acquired",json.loads(current["metadata"])["tags"])

    def test_archive_only_public_article_preserves_first_live_revisions(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            self.archive_records=[{**self.entry(42,"example","everyone",1),"title":"Example post"}]
            self.rss=b"<rss><channel></channel></rss>"
            self.paid_response=response(audience="everyone")
            def public_get(url,size,host):
                if url.endswith("/example"):
                    self.calls.append(url)
                    return self.paid_response
                return self.get(url,size,host)
            s.get=public_get
            item=self.configure(s,subscriber=False)
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0);self.step(s,5)
            original=db.execute("SELECT id,current_version_id FROM documents").fetchone()
            self.rss=preview_feed(f"<p>{BODY}</p>")
            self.calls.clear()
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.assertEqual(self.calls,[A])
            # A free article edited to remove its ending is not a preview.
            shorter=" ".join(BODY.split()[:-5])
            self.paid_response=response(shorter,audience="everyone",wordcount=len(shorter.split()))
            self.rss=preview_feed(f"<p>{shorter}</p>",key="shorter")
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            current=db.execute("SELECT id,current_version_id FROM documents").fetchone()
            self.assertEqual(current["id"],original["id"])
            self.assertNotEqual(current["current_version_id"],original["current_version_id"])
            self.assertIn(shorter.encode(),lib.read_artifact(LOCAL_OWNER,current["id"],None,"original","substack-post.html"))

    def test_archive_only_article_title_revision_with_same_body(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            self.archive_records=[{**self.entry(42,"example","everyone",1),"title":"Example post"}]
            self.rss=b"<rss><channel></channel></rss>"
            self.paid_response=response(audience="everyone")
            def public_get(url,size,host):
                if url.endswith("/example"):
                    self.calls.append(url)
                    return self.paid_response
                return self.get(url,size,host)
            s.get=public_get
            item=self.configure(s,subscriber=False)
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0);self.step(s,5)
            original=db.execute("SELECT id,current_version_id FROM documents").fetchone()
            self.rss=preview_feed(f"<p>{BODY}</p>").replace(b"<title>Example post</title>",b"<title>Revised title</title>")
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            current=db.execute("SELECT d.id,d.current_version_id,v.metadata FROM documents d JOIN versions v ON v.id=d.current_version_id").fetchone()
            self.assertEqual(current["id"],original["id"])
            self.assertNotEqual(current["current_version_id"],original["current_version_id"])
            metadata=json.loads(current["metadata"])
            self.assertEqual(metadata["title"],"Revised title")
            self.assertEqual(metadata["authors"],["Author"])
            self.assertEqual(metadata["published_at"],self.archive_records[0]["post_date"])
            # Reappearing metadata that matches the preserved archive values
            # is not another article revision.
            self.rss=self.rss.replace(b"</item>",(f"<author>Author</author><pubDate>{metadata['published_at']}</pubDate></item>").encode())
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.assertEqual(db.execute("SELECT current_version_id FROM documents").fetchone()[0],current["current_version_id"])

    def test_archive_only_article_byline_and_date_revision_with_same_body(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            date=(NOW-timedelta(days=1)).replace(microsecond=123000)
            self.archive_records=[{**self.entry(42,"example","everyone",1),"title":"Example post",
                                  "post_date":date.isoformat()}]
            self.rss=b"<rss><channel/></rss>"

            def get(url,size,host):
                if url==HOME+"/api/v1/posts/example":
                    self.calls.append(url)
                    return response(audience="everyone")
                return self.get(url,size,host)

            s.get=get
            item=self.configure(s,subscriber=False)
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0);self.step(s,5)
            original=db.execute("SELECT id,current_version_id FROM documents").fetchone()
            with_metadata=preview_feed(f"<p>{BODY}</p>").replace(b"</item>",
                f"<author>Author</author><pubDate>{format_datetime(date)}</pubDate></item>".encode())
            self.rss=with_metadata
            self.calls.clear()
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.assertEqual(self.calls,[A])

            revised_date=format_datetime(date-timedelta(hours=1))
            self.rss=with_metadata.replace(b"<author>Author</author>",b"<author>Corrected Author</author>").replace(
                format_datetime(date).encode(),revised_date.encode())
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            current=db.execute("SELECT d.id,d.current_version_id,v.metadata FROM documents d JOIN versions v ON v.id=d.current_version_id").fetchone()
            self.assertEqual(current["id"],original["id"])
            self.assertNotEqual(current["current_version_id"],original["current_version_id"])
            metadata=json.loads(current["metadata"])
            self.assertEqual(metadata["authors"],["Corrected Author"])
            self.assertEqual(metadata["published_at"],revised_date)

    def test_archived_free_article_can_receive_verified_public_updates(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);s=self.scheduler(lib)
            self.archive_records=[self.entry(42,"example","everyone",1)]
            # Start with an archived free article, then change its RSS body.
            self.rss=preview_feed(f"<p>{BODY}</p>")
            self.paid_response=response(audience="everyone")
            def public_get(url,size,host):
                if url.endswith("/example"):
                    self.calls.append(url)
                    return self.paid_response
                return self.get(url,size,host)
            s.get=public_get
            item=self.configure(s,subscriber=False)
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0);self.step(s,5)
            original=db.execute("SELECT id,current_version_id FROM documents").fetchone()
            revised=BODY+" Updated public article text."
            self.paid_response=response(revised,audience="everyone",wordcount=len(revised.split()))
            self.rss=preview_feed(f"<p>{revised}</p>",key="updated")
            self.calls.clear()
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            current=db.execute("SELECT id,current_version_id FROM documents").fetchone()
            self.assertEqual(current["id"],original["id"])
            self.assertNotEqual(current["current_version_id"],original["current_version_id"])
            self.assertIn(revised.encode(),lib.read_artifact(LOCAL_OWNER,current["id"],None,"original","substack-post.html"))
            self.assertEqual(self.calls,[A,HOME+"/api/v1/posts/example"])
            # A formerly free article becoming gated cannot replace the full
            # copy with a preview or cause subscriber-cookie access.
            self.rss=preview_feed(f"<p>{PREVIEW}</p><a href='{POST}'>Read more</a>",key="gated")
            self.paid_response=response(PREVIEW,audience="only_paid")
            self.calls.clear()
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.assertEqual(db.execute("SELECT current_version_id FROM documents").fetchone()[0],current["current_version_id"])
            self.assertEqual(self.calls,[A,HOME+"/api/v1/posts/example"])
            self.calls.clear()
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
            self.assertEqual(self.calls,[A])
            # Even a full public article cannot overwrite a different
            # native post that happens to share the same URL.
            self.rss=preview_feed("<p>An unrelated article</p>",key="different-post")
            self.paid_response=response(audience="everyone",id=99)
            failed=s.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(failed["error_code"],"substack_access_unverified",failed)
            self.assertEqual(db.execute("SELECT current_version_id FROM documents").fetchone()[0],current["current_version_id"])

    def test_noop_revision_cache_is_independent_per_publication(self):
        second="https://other.example"
        by_home={home:self.rss.replace(HOME.encode(),home.encode()) for home in (HOME,second)}
        def get(url,size,host):
            home="https://"+host
            self.calls.append(url)
            if url.endswith("/feed"):
                return by_home[home]
            if "/api/v1/archive?" in url:
                return self.listing([self.entry(42,"example","only_paid",1)]).replace(HOME.encode(),home.encode())
            return response(PREVIEW).replace(HOME.encode(),home.encode())
        def paid(url,size,host):
            self.calls.append("authenticated:"+url)
            return response().replace(HOME.encode(),("https://"+host).encode())
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),clock=lambda:self.now,get=get,
                        subscriber_get=paid,subscriber_archive_get=get)
            item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",interval_seconds=86400,
                initial_mode="available",admission_default="auto_save",budget={"items":1},
                settings={"feeds":[{"endpoint":home,"acquisition":"subscriber"} for home in by_home]}))
            item=s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            for home in by_home:
                self.assertIsNone(s.poll(LOCAL_OWNER,item["id"],author_url=home)["error_code"])
                current=s.list(LOCAL_OWNER)[0]
                s.archives.control(LOCAL_OWNER,current["id"],home,"archive_start",current["revision"],
                                   current["generation"],None,None)
            archive.set_quota(db,"substack",self.now,3600,100)
            for _ in range(10):
                self.now+=timedelta(seconds=1)
                s.run_due(LOCAL_OWNER)
            self.assertTrue(all(a["archive"]["status"]=="completed" for a in s.list(LOCAL_OWNER)[0]["authors"]))
            for home in by_home:
                by_home[home]=preview_feed("<p>The beginning of the article. The remaining discussion</p>",
                                           key="changed-preview-only").replace(HOME.encode(),home.encode())
                self.assertIsNone(s.poll(LOCAL_OWNER,item["id"],author_url=home)["error_code"])
            self.calls.clear()
            for home in by_home:
                self.assertIsNone(s.poll(LOCAL_OWNER,item["id"],author_url=home)["error_code"])
            self.assertEqual(self.calls,[HOME+"/feed",second+"/feed"])

    def test_default_listing_respects_item_budget_without_skipping_rows(self):
        with open_installation(self.state) as (i,db):
            s=self.scheduler(Library(i,db))
            item=self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            definition=ScheduleDefinition.model_validate(item["definition"])
            definition.budget.items=1
            item=s.configure(LOCAL_OWNER,definition,expected_revision=item["revision"])
            self.action(s,item,"archive_start")
            self.assertEqual(self.step(s,0)["pending"],1)
            self.step(s,0)
            self.assertEqual(self.step(s,5)["pending"],1)
            self.step(s,5)
            completed=self.step(s,5)
            self.assertEqual(completed["status"],"completed",completed)
            self.assertEqual(completed["counts"],{"saved":1,"existing":0,"skipped":1})
            listing=HOME+"/api/v1/archive?sort=new"
            self.assertEqual([url for url in self.calls if url.startswith(listing)],[listing])

    def test_clock_rewind_does_not_reset_charged_quota(self):
        with open_installation(self.state) as (_,db):
            archive.set_quota(db,"substack",NOW,20,10)
            self.assertTrue(archive.reserve(db,"substack",NOW))
            before=NOW-timedelta(hours=1)
            self.assertEqual(archive.quota_view(db,"substack",before)["archive_attempts"],1)
            archive.live_attempt(db,"substack",before)
            self.assertEqual(archive.quota_view(db,"substack",NOW)["archive_attempts"],1)
            self.assertEqual(archive.quota_view(db,"substack",NOW)["live_attempts"],1)
