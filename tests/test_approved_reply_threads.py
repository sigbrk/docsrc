"""Connector replies use the shared grabber at the approval boundary."""
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core import admission_classifier, transient
from docsrc.core.admission_policy import ClassifierSettings, Rubric, SourcePolicy
from docsrc.core.commands import Actor, CoreError, LOCAL_OWNER, ReviewCommand
from docsrc.core.installation import open_installation
from docsrc.core.library import Library
from docsrc.core.staging import Staging
from test_admission_classifier import assessment, result
import test_twitter_timeline as timeline


class ApprovedReplyThreadTest(unittest.TestCase):
    setUp = timeline.TimelineTest.setUp

    def fixture(self, lib, *, archive=None, include_thread=True, unavailable=False):
        self.now = timeline.NOW
        root = timeline.node(40, author="root", text="Opening argument.")
        parent = timeline.node(41, author="other", text="Verified parent.",
                               replying_to_status="40", replying_to="root")
        focal = timeline.node(42, text="Approved focal reply.",
                              replying_to_status="41", replying_to="other")
        followup = timeline.node(43, text="Author follow-up.",
                                 replying_to_status="42", replying_to="fixture")
        calls = []
        if archive is not None:
            settings = ClassifierSettings(enabled=True, allow_hosted=True,
                defaults=SourcePolicy(admission="automatic", archive=archive, delivery_enabled=True,
                                      classifier=Rubric(research_interests="Research")))
            admission_classifier.configure(lib, LOCAL_OWNER, "reference", 0, settings)

        def discover(url, *_):
            calls.append(urlsplit(url).path)
            if calls[-1].endswith("/statuses"):
                return timeline.page(focal, parent)
            self.fail(f"Unexpected discovery request {calls[-1]}")

        def retrieve(url, **_):
            path = urlsplit(url).path
            calls.append(path)
            if unavailable:
                raise HTTPError(url,404,"not available",None,None)
            self.assertEqual(path,"/2/thread/42")
            edited = {**focal,"text":"A later edit."}
            return json.dumps({"code":200,"status":edited,"thread":[root,parent,edited,followup]}).encode()

        scheduler = Scheduler(lib, get=discover, clock=lambda:self.now)
        item = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="twitter", initial_mode="backfill", backfill_days=1,
            settings={"accounts":[{"author_url":"https://x.com/fixture",
                                   "include_thread":include_thread,"media":"none"}]}))
        return scheduler,item["id"],calls,retrieve

    def assert_conversation(self, body):
        for paragraph in (b"Opening argument",b"Verified parent",b"Approved focal reply",br"Author follow\-up"):
            self.assertIn(paragraph,body)
        self.assertNotIn(b"A later edit",body)
        self.assertNotIn(b"Partial conversation capture",body)
        self.assertNotIn(b"Thread lookup failed",body)

    def assert_delivery_thread(self, lib):
        assessment, = lib.db.execute("SELECT assessment FROM delivery_ext_assessments").fetchone()
        thread = json.loads(assessment)["extensions"]["tweet_thread/v1"]
        self.assertEqual(thread["focal_id"], "42")
        posts = thread["posts"]
        self.assertEqual([p["id"] for p in posts], ["40", "41", "42", "43"])
        self.assertEqual(posts[2]["reply_to"], "41")
        self.assertEqual(posts[3]["author"], "fixture")
        self.assertGreater(posts[3]["line"], posts[2]["line"])
        self.assertNotIn("argument", str(thread))

    def assert_forwarded(self, lib, *, partial=False):
        row, = lib.db.execute("SELECT * FROM delivery_ext_transients")
        body = transient.read(lib,row,next(a for a in transient.manifest(row) if a["role"]=="markdown"))
        if partial:
            self.assertIn(b"Approved focal reply",body)
            self.assertIn(b"Verified parent",body)
            self.assertIn(b"Thread lookup failed",body)
        else:
            self.assert_conversation(body)
            self.assert_delivery_thread(lib)

    def test_generic_preview_then_promote_reads_thread_once(self):
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            scheduler,connector,calls,retrieve=self.fixture(lib)
            stage=Staging(lib)
            with patch("docsrc.acquisition.tweet.live_http",side_effect=retrieve):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,connector)["error_code"])
                candidate,=stage.list(LOCAL_OWNER)["items"]
                ready=stage.review(LOCAL_OWNER,ReviewCommand("preview",candidate["candidate_id"],
                                                            candidate["revision"],"acquire"))
                self.assertEqual(calls,["/2/profile/fixture/statuses"])
                command=ReviewCommand("promote",ready.candidate_id,ready.revision,"promote")
                saved=stage.review(LOCAL_OWNER,command)
                self.assertEqual(saved.status,"promoted")
                self.assertEqual(stage.review(LOCAL_OWNER,command),saved)
            self.assertEqual(calls.count("/2/thread/42"),1)
            document,=lib.list(LOCAL_OWNER)
            self.assertEqual(document["external_id"],"42")
            self.assert_delivery_thread(lib)
            self.assert_conversation(lib.read_markdown(LOCAL_OWNER,document["document_id"]))

    def test_forward_unprepared_reply_saves_conversation_without_archiving(self):
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            scheduler,connector,calls,retrieve=self.fixture(lib)
            scheduler.poll(LOCAL_OWNER,connector)
            candidate,=Staging(lib).list(LOCAL_OWNER)["items"]
            with patch("docsrc.acquisition.tweet.live_http",side_effect=retrieve):
                args=(lib,LOCAL_OWNER,"reference",candidate["candidate_id"],candidate["revision"],"forward")
                approved=transient.review(*args)
                self.assertEqual(transient.review(*args),approved)
            self.assertEqual(calls.count("/2/thread/42"),1)
            self.assertEqual(lib.list(LOCAL_OWNER),[])
            self.assert_forwarded(lib)

    def test_save_and_forward_reuses_prepared_conversation_after_restart(self):
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            scheduler,connector,calls,retrieve=self.fixture(lib)
            scheduler.poll(LOCAL_OWNER,connector)
            candidate,=Staging(lib).list(LOCAL_OWNER)["items"]
            review=(LOCAL_OWNER,"reference",candidate["candidate_id"],candidate["revision"],"both")
            with patch("docsrc.acquisition.tweet.live_http",side_effect=retrieve), \
                 patch.object(transient,"_review_ready",side_effect=CoreError("interrupted after acquisition")):
                with self.assertRaisesRegex(CoreError,"interrupted"):
                    transient.review(lib,*review,disposition="save_and_forward")
            self.assertEqual(calls.count("/2/thread/42"),1)
        with open_installation(self.state) as (installation,db), \
             patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("unexpected refetch")):
            lib=Library(installation,db)
            saved=transient.review(lib,*review,disposition="save_and_forward")
            self.assertEqual(saved["status"],"saved_and_forwarded")
            document,=lib.list(LOCAL_OWNER)
            self.assert_conversation(lib.read_markdown(LOCAL_OWNER,document["document_id"]))

    def auto_disposition(self, archive, *, label="relevant", unavailable=False, include_thread=True, backlog=False):
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            scheduler,connector,calls,retrieve=self.fixture(
                lib,archive=archive,unavailable=unavailable,include_thread=include_thread)
            decision = result(assessment(relevance=label)) if archive!="none" else result(
                {k:v for k,v in assessment(relevance=label).items() if k!="archival_value"})

            def infer(*_,**__):
                self.assertNotIn("/2/thread/42",calls)
                return decision

            with patch("docsrc.acquisition.tweet.live_http",side_effect=retrieve), \
                 patch.object(admission_classifier,"infer",side_effect=infer if not backlog else None):
                if backlog:
                    revision,config=admission_classifier.settings(db,"reference")
                    admission_classifier.configure(lib,LOCAL_OWNER,"reference",revision,
                        config.model_copy(update={"enabled":False}))
                poll=scheduler.poll(LOCAL_OWNER,connector)
                self.assertIsNone(poll["error_code"],poll)
                if backlog:
                    from docsrc.core.io_steps import run_inline
                    candidate,=Staging(lib).list(LOCAL_OWNER)["items"]
                    # A connector-prepared packet is still eligible for automatic
                    # routing. An owner-acquired packet requires owner approval.
                    reviewer=Actor("connector-"+poll["generation"],frozenset({"reference"}),can_review=True)
                    Staging(lib).review(reviewer,ReviewCommand("preview",candidate["candidate_id"],
                        candidate["revision"],"acquire"))
                    candidate,=Staging(lib).list(LOCAL_OWNER)["items"]
                    revision,config=admission_classifier.settings(db,"reference")
                    admission_classifier.configure(lib,LOCAL_OWNER,"reference",revision,
                        config.model_copy(update={"enabled":True}))
                    with patch.object(admission_classifier,"infer",side_effect=infer):
                        classified=run_inline(admission_classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                            [(candidate["candidate_id"],candidate["revision"])]))
                        self.assertEqual(classified["dispositions"],{"transient":1},classified)
                if label=="irrelevant":
                    self.assertNotIn("/2/thread/42",calls)
                    self.assertEqual(poll["counts"]["filtered"],1)
                elif not include_thread:
                    self.assertNotIn("/2/thread/42",calls)
                    self.assertEqual(poll["counts"]["saved"],1)
                else:
                    self.assertEqual(calls.count("/2/thread/42"),1)
                    if archive=="none":
                        self.assert_forwarded(lib,partial=unavailable)
                    else:
                        document,=lib.list(LOCAL_OWNER)
                        self.assert_conversation(lib.read_markdown(LOCAL_OWNER,document["document_id"]))

    def test_classifier_archival_fetches_after_judgment(self):
        self.auto_disposition("all_relevant")

    def test_classifier_forward_uses_retained_parent_if_thread_unavailable(self):
        self.auto_disposition("none",unavailable=True)

    def test_classifier_forward_expands_a_prepared_backlog_preview(self):
        self.auto_disposition("none",backlog=True)

    def test_filtered_reply_never_requests_thread(self):
        self.auto_disposition("all_relevant",label="irrelevant")

    def test_focal_only_setting_still_skips_thread(self):
        self.auto_disposition("all_relevant",include_thread=False)
