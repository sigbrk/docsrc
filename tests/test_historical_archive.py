"""Historical import is independent of live polling, bounded and archive-only."""
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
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

    def get(self, url, size, host):
        self.assertEqual(host, urlsplit(HOME).hostname)
        self.calls.append(url)
        if url == A:
            return self.rss
        if "/api/v1/archive?" in url:
            args = parse_qs(urlsplit(url).query)
            offset, limit = int(args["offset"][0]), int(args["limit"][0])
            return json.dumps(self.archive_records[offset:offset + limit]).encode()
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
            job = self.step(s)  # overlapping final page
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual(job["counts"], {"saved": 2, "existing": 0, "skipped": 0})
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
            self.rss = preview_feed(f"<p>{PREVIEW}</p>", key="new-guid")
            self.calls.clear()
            current = s.list(LOCAL_OWNER)[0]
            result = s.poll(LOCAL_OWNER, current["id"])
            self.assertIsNone(result["error_code"], result)
            self.assertEqual(self.calls, [A])
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 2)
            self.assertIn(BODY.encode(), lib.read_artifact(LOCAL_OWNER, original_id, None, "original", "substack-post.html"))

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
            self.get = lambda url, size, host: (json.dumps(self.archive_records).encode()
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

    def test_overlap_handles_new_post_without_skipping_or_saving_newer_than_anchor(self):
        with open_installation(self.state) as (i, db):
            s = self.scheduler(Library(i,db))
            item = self.configure(s,subscriber=False)
            s.poll(LOCAL_OWNER,item["id"])
            self.action(s,s.list(LOCAL_OWNER)[0],"archive_start")
            self.step(s,0)
            self.step(s,0)  # skip gated
            self.step(s)  # save free
            self.archive_records.insert(0,self.entry(99,"new", "everyone",0))
            job = self.step(s)
            self.assertEqual(job["status"],"running",job)
            self.assertEqual(job["pending"],0)
            job = self.step(s)
            self.assertEqual(job["status"],"completed",job)
            self.assertEqual(job["counts"],{"saved":1,"existing":0,"skipped":1})

    def test_archive_cookie_scope(self):
        from docsrc.acquisition.substack import fetch_archive, SubstackAccessError
        from unittest.mock import patch
        endpoint=HOME+"/api/v1/archive?sort=new&offset=0&limit=25"
        host=urlsplit(HOME).hostname
        with patch("docsrc.acquisition.substack.session_cookie",return_value="substack.sid=fixture") as cookie, \
                patch("docsrc.acquisition.substack.fetch",return_value=b"[]") as get:
            self.assertEqual(fetch_archive(endpoint,100,host),b"[]")
            self.assertEqual(get.call_args.kwargs["cookie_header"],"substack.sid=fixture")
            for bad in (endpoint+"&redirect=https://other.example",endpoint.replace(host,"other.example"),
                        HOME+"/api/v1/posts/example",endpoint.replace("limit=25","limit=1000")):
                with self.assertRaises(SubstackAccessError):
                    fetch_archive(bad,100,host)
            self.assertEqual(cookie.call_count,1)
            self.assertEqual(get.call_count,1)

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
