"""Synthetic FxTwitter timelines through manual and recurring shared intake."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime,timedelta,timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.parse import parse_qs,urlsplit

from docsrc.acquisition.dispatch import produce, url_profile
from docsrc.acquisition.tweet_timeline import author_handle,fetch_page,provider_author_url
from docsrc.cli import parser,execute
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.connectors.twitter import DEFAULT_PAGE_GAP_SECONDS
from docsrc.core.author import save_authors
from docsrc.core.collections import create_collection,local_collection_actor,local_installation_actor
from docsrc.core.commands import Actor,CoreError,IntakeRequest,LOCAL_OWNER
from docsrc.core.installation import initialize,open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy,DocumentIdentity
from docsrc.core.staging import Staging

NOW=datetime(2026,1,10,12,tzinfo=timezone.utc)
BEGIN=NOW-timedelta(days=2)
PHOTO="https://pbs.twimg.com/media/fixture.jpg"
VIDEO="https://video.twimg.com/ext_tw_video/fixture.mp4"
IMAGE=b"\xff\xd8\xffsynthetic"
MOVIE=b"\x00\x00\x00\x18ftypmp42synthetic"


def node(sid,author="fixture",date=NOW-timedelta(hours=1),**extra):
    return {"id":str(sid),"url":f"https://x.com/{author}/status/{sid}","text":f"Synthetic post {sid}",
            "lang":"en","created_at":date.isoformat(),"author":{"id":"100","name":"Fixture Writer","screen_name":author},**extra}


def public_profile(url):
    handle=urlsplit(url).path.split("/")[-1]
    return json.dumps({"code":200,"user":{"screen_name":handle,"protected":False}}).encode()


def page(*nodes,bottom=None):
    return json.dumps({"code":200,"results":list(nodes),"cursor":{"top":None,"bottom":bottom}}).encode()


ARTICLE_URL = "https://x.com/i/article/12345"
ARTICLE = {"id": "12345", "title": "Quarterly outlook",
           "content": {"blocks": [{"type": "header-one", "text": "Demand outlook"},
                       {"type": "atomic", "text": "", "entityRanges": [{"key": 0}]},
                       {"type": "unstyled", "text": "The article body contains details about infrastructure spending."},
                       {"type": "unstyled", "text": "📊 Data", "entityRanges": [{"key":1,"offset":3,"length":4}]}],
                       "entityMap": [{"key": 0, "value": {"type": "MEDIA", "data": {"mediaItems": [{"mediaId": "30"}]}}},
                                     {"key":1,"value":{"type":"LINK","data":{"url":"https://fixture.example/data"}}}]},
           "media_entities": [{"media_id": "30", "media_info": {"__typename": "ApiImage", "original_img_url": PHOTO}}]}


class TimelineTest(unittest.TestCase):
    def test_origin_capture_is_bounded_and_bound_to_the_exact_post(self):
        from docsrc.core.follow_context import AuthorDiscoveryContext,fetch_followed_post
        from docsrc.connectors.twitter import TwitterAccount
        calls=[]
        def get(url,limit,host):
            calls.append((url,limit,host))
            return json.dumps({"code":200,"tweet":node(42,author="Endorser",text="x"*1500)}).encode()
        post=fetch_followed_post("https://twitter.com/Endorser/status/42",get)
        self.assertEqual(calls,[("https://api.fxtwitter.com/i/status/42",1024*1024,"api.fxtwitter.com")])
        self.assertEqual(post.handle,"endorser")
        self.assertEqual(post.url,"https://x.com/endorser/status/42")
        self.assertEqual(post.text,"x"*1200)
        self.assertTrue(post.truncated)
        context=AuthorDiscoveryContext(url=post.url,post=post,note="Endorsement by trusted researcher")
        account=TwitterAccount(author_url="https://x.com/fixture",discovery_context=context)
        restored=TwitterAccount.model_validate_json(account.model_dump_json()).discovery_context
        self.assertEqual(restored,context)
        self.assertEqual(restored.classifier_context()["origin_post"]["text"],post.text)
        self.assertNotIn("url",restored.classifier_context()["origin_post"])
        self.assertEqual(restored.model_copy(update={"include_excerpt":False}).classifier_context(),
                         {"owner_note":context.note})
        with self.assertRaises(ValueError):
            fetch_followed_post("https://x.com/Endorser/status/43",get)
        with self.assertRaises(ValueError):
            AuthorDiscoveryContext(url="https://x.com/endorser/status/43",post=post)
        with self.assertRaises(ValueError):
            fetch_followed_post("https://example.com/status/42",get)

    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.state=self.root/"state"
        self.notes=self.root/"notes"
        initialize(self.state,self.notes)

    def test_live_article_uses_focal_status_and_saves_under_wrapper_identity(self):
        focal=node(42,text=ARTICLE_URL)
        calls=[]
        def get(url, size, host):
            path=urlsplit(url).path
            calls.append(path)
            if path.endswith("/statuses"):
                return page(focal)
            self.assertEqual(path,"/i/status/42")
            return json.dumps({"code":200,"tweet":{**focal,"article":ARTICLE}}).encode()

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=get,clock=lambda:NOW)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                admission_default="auto_save",settings={"accounts":[{"author_url":"https://x.com/fixture",
                    "media":"none","include_thread":False}]}))
            result=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(result["error_code"],result.get("error_detail"))
            self.assertEqual(calls,["/2/profile/fixture/statuses","/i/status/42"])
            record,=lib.list(LOCAL_OWNER)
            self.assertEqual(record["metadata"]["title"],ARTICLE["title"])
            self.assertEqual(record["metadata"]["source_url"],focal["url"])
            self.assertIsNotNone(lib._document("reference",DocumentIdentity("tweet_status","42")))
            text=next(self.notes.rglob("*.md")).read_text()
            self.assertIn("## Demand outlook",text)
            self.assertIn("The article body contains details",text)
            self.assertIn(PHOTO,text)

    def test_unavailable_article_does_not_stall_live_batch_and_can_retry(self):
        from docsrc.core.commands import ReviewCommand

        focal=node(42,text=ARTICLE_URL)
        def get(url, size, host):
            if urlsplit(url).path.endswith("/statuses"):
                return page(focal,node(43))
            # A different attached article must not satisfy the wrapper link.
            return json.dumps({"code":200,"tweet":{**focal,"article":{**ARTICLE,"id":"1000"}}}).encode()

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=get,clock=lambda:NOW)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                admission_default="auto_save",settings={"accounts":[{"author_url":"https://x.com/fixture",
                    "media":"none","include_thread":False}]}))
            result=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(result["error_code"],result.get("error_detail"))
            self.assertEqual(result["intake_totals"],{"staged":1,"saved":1})
            stage=Staging(lib)
            item,=stage.list(LOCAL_OWNER)["items"]
            self.assertFalse(item["tweet_preview"]["article"]["available"])
            attempt=ReviewCommand("retry-article",item["candidate_id"],item["revision"],"acquire")
            def transport(url,**kwargs):
                self.assertTrue(url.endswith("/i/status/42"),url)
                return json.dumps({"code":200,"tweet":{**focal,"article":ARTICLE}}).encode()
            from docsrc.core.io_steps import run_inline
            ready=run_inline(stage.review_steps(LOCAL_OWNER,attempt,tweet_transport=transport))
            self.assertEqual(ready.retrieval,"ready")
            item=stage.show(LOCAL_OWNER,item["candidate_id"])
            self.assertIn("The article body contains details",item["outputs"][0]["preview"])

    def test_retry_of_auto_detected_tweet_uses_the_same_timeline_evidence(self):
        from docsrc.core.admission_classifier import _source_text
        focal=node(42)
        discovery,=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                             media="none",get=lambda *_:page(focal)).items
        with open_installation(self.state) as (i,db):
            stage=Staging(Library(i,db))
            item=stage.stage(LOCAL_OWNER,IntakeRequest("auto-profile","reference",AdmissionPolicy.STAGE,
                             replace(discovery.request,profile="auto")))
            value,metadata,_,_=stage._classification_input(stage._row("reference",item.candidate_id))
            self.assertEqual(_source_text(value,metadata,8192)["text"],focal["text"])

    def test_existing_prepared_teaser_can_be_upgraded_in_place(self):
        from docsrc.core import transient
        from docsrc.core.commands import ReviewCommand
        from docsrc.core.io_steps import run_inline

        focal=node(42,text=ARTICLE_URL)
        discovery,=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                             media="none",get=lambda *_:page(focal)).items
        with open_installation(self.state) as (i,db):
            stage=Staging(Library(i,db))
            item=stage.stage(LOCAL_OWNER,IntakeRequest("old-wrapper","reference",AdmissionPolicy.STAGE,discovery.request))
            acquire=ReviewCommand("old-acquisition",item.candidate_id,item.revision,"acquire")
            with patch("docsrc.acquisition.x_article.focal_article_id",return_value=None):
                teaser=stage.review(LOCAL_OWNER,acquire)
            self.assertTrue(stage.needs_article(stage._row("reference",item.candidate_id)))
            with self.assertRaisesRegex(CoreError,"only contains the X Article teaser"):
                transient.review(stage.library,LOCAL_OWNER,"reference",item.candidate_id,teaser.revision,
                                 "save-missing-article",disposition="archive_only")
            retry=ReviewCommand("acquire-body",item.candidate_id,teaser.revision,"acquire_article")

            def transport(url,**kwargs):
                self.assertTrue(url.endswith("/i/status/42"),url)
                return json.dumps({"code":200,"tweet":{**focal,"article":ARTICLE}}).encode()

            result=run_inline(stage.review_steps(LOCAL_OWNER,retry,tweet_transport=transport))
            self.assertEqual(result.candidate_id,teaser.candidate_id)
            current=stage.show(LOCAL_OWNER,result.candidate_id)
            self.assertEqual(current["outputs"][0]["metadata"]["title"],ARTICLE["title"])
            self.assertFalse(stage.needs_article(stage._row("reference",item.candidate_id)))
            self.assertTrue(current["tweet_preview"]["article"]["available"])
            self.assertIn("infrastructure spending",current["tweet_preview"]["text"])
            from docsrc.core import admission_classifier as classifier
            from docsrc.core.admission_policy import ClassifierSettings,SourcePolicy,Rubric
            from test_admission_classifier import assessment,result as judged
            classifier.configure(stage.library,LOCAL_OWNER,"reference",0,ClassifierSettings(
                enabled=True,allow_hosted=True,defaults=SourcePolicy(archive="relevant_and_durable",
                    classifier=Rubric(research_interests="Infrastructure"))))
            with patch.object(classifier,"infer",return_value=judged(assessment())) as infer:
                batch=run_inline(classifier.classify_staged_steps(stage.library,LOCAL_OWNER,"reference",
                    [(item.candidate_id,result.revision)]))
            self.assertEqual(batch["classified"],1)
            self.assertIn("infrastructure spending",infer.call_args.args[2]["items"][0]["source"]["text"])

    def test_review_uses_retained_x_article_without_fetching_status_again(self):
        from docsrc.acquisition.tweet_timeline import enrich_article_observation
        from docsrc.core import transient
        from docsrc.core.commands import ReviewCommand

        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            stage=Staging(lib)
            for sid,disposition,status in [(42,"archive_only","promoted"),(43,"delivery","delivery_approved"),
                                           (44,"save_and_forward","saved_and_forwarded")]:
                with self.subTest(disposition=disposition):
                    focal=node(sid,text=ARTICLE_URL,**({"article":ARTICLE} if sid==42 else {}))
                    item,=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                                     media="none",get=lambda *_:page(focal)).items
                    request=enrich_article_observation(item.request,lambda *_:json.dumps(
                        {"code":200,"tweet":{**focal,"article":ARTICLE}}).encode(),{})
                    staged=stage.stage(LOCAL_OWNER,IntakeRequest(f"stage-article-{sid}","reference",AdmissionPolicy.STAGE,request))
                    if sid==44:
                        # Older service builds could prepare the wrapper even though its body was retained.
                        with patch("docsrc.acquisition.x_article.focal_article_id",return_value=None):
                            staged=stage.review(LOCAL_OWNER,ReviewCommand("prepare-wrapper",staged.candidate_id,staged.revision,"acquire"))
                        self.assertTrue(stage.needs_article(stage._row("reference",staged.candidate_id)))
                    shown=stage.show(LOCAL_OWNER,staged.candidate_id)
                    self.assertTrue(shown["tweet_preview"]["article"]["available"])
                    self.assertIn("infrastructure spending",shown["tweet_preview"]["text"])
                    from docsrc.core.admission_classifier import _source_text
                    value,metadata,_,_=stage._classification_input(stage._row("reference",staged.candidate_id))
                    self.assertIn("infrastructure spending",_source_text(value,metadata,8192)["text"])

                    args=(lib,LOCAL_OWNER,"reference",staged.candidate_id,staged.revision,f"review-article-{sid}")
                    with patch("docsrc.acquisition.x_article.retrieve_article_status",
                               side_effect=AssertionError("The text was already retained")) as fetch_status:
                        result=transient.review(*args,disposition=disposition)
                        self.assertEqual(result,transient.review(*args,disposition=disposition))
                        fetch_status.assert_not_called()
                    self.assertEqual(result["status"],status)
                    saved=lib._document("reference",DocumentIdentity("tweet_status",str(sid)))
                    if disposition=="delivery":
                        self.assertIsNone(saved)
                        copy=db.execute("SELECT * FROM delivery_ext_transients WHERE version_id=?",
                                        (result["items"][0]["version_id"],)).fetchone()
                        markdown=next(entry for entry in transient.manifest(copy) if entry["role"]=="markdown")
                        self.assertIn(b"infrastructure spending",transient.read(lib,copy,markdown))
                    else:
                        self.assertIsNotNone(saved)
                        self.assertEqual(len(lib.list(LOCAL_OWNER)),1 if sid==42 else 2)
                        self.assertTrue(all("infrastructure spending" in doc.read_text()
                                            for doc in self.notes.rglob("*.md")))

    def test_quoted_article_retained_in_timeline_and_verified_on_lookup(self):
        quote=node(41,author="writer",text=ARTICLE_URL)
        def request(post):
            item,=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,media="none",
                             get=lambda *_:page(node(42,quote=post))).items
            return item.request
        attached={**quote,"article":ARTICLE}
        packet=produce(request(attached),tweet_transport=lambda *_a,**_kw:self.fail("unexpected lookup"))
        self.assertIn(b"> The article body contains details",packet.markdown)
        self.assertIn(b"Media not archived",packet.markdown)
        self.assertEqual(packet.coverage,"partial")
        for changed in (node(40,author="writer",article=ARTICLE),node(41,author="other",article=ARTICLE),
                        {**attached,"created_at":NOW.isoformat()},
                        {**quote,"article":{**ARTICLE,"id":"999"}},quote):
            with self.subTest(changed=changed):
                result=produce(request(quote),tweet_transport=lambda *_a,**_kw:json.dumps(
                    {"code":200,"tweet":changed}).encode())
                self.assertIn(b"Quoted X Article body unavailable",result.markdown)
                self.assertIn(ARTICLE_URL.encode(),result.markdown)
                self.assertNotIn(b"Quarterly outlook",result.markdown)
                self.assertIn(b"Synthetic post 42",result.markdown)

    def test_article_evidence_for_classification_and_attachment_rendering(self):
        from docsrc.core.admission_classifier import _source_text
        focal=node(42,text=ARTICLE_URL,article=ARTICLE)
        request,=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,get=lambda *_:page(focal)).items
        content=_source_text(request.request,request.metadata.record(),4096)
        self.assertIn("infrastructure spending",content["text"])
        self.assertEqual(content["title"],ARTICLE["title"])
        def transport(url,*,media=False,**kwargs):
            self.assertTrue(media)
            self.assertIn("pbs.twimg.com/media/",url)
            return IMAGE
        from docsrc.acquisition.dispatch import produce
        saved=produce(request.request,tweet_transport=transport)
        self.assertEqual(saved.coverage,"full_text")
        self.assertIn(b"![Article image](docsrc-asset:",saved.markdown)
        self.assertIn(b"[Data](<https://fixture.example/data>)",saved.markdown)
        self.assertEqual([asset.data for asset in saved.assets if asset.role=="media"],[IMAGE])

    def test_discovery_dates_authors_and_opaque_cursor(self):
        calls=[]
        def get(url,size,host):
            calls.append((url,size,host))
            return page(node(11,date=BEGIN),node(12,date=NOW),node(13,author="someone_else"),
                        node(14,date=BEGIN-timedelta(seconds=1)),node(15),bottom="opaque+/=?")
        result=fetch_page("https://twitter.com/Fixture/media?token=x#top",begin=BEGIN,end=NOW,count=5,
                          cursor="start+/=",include_replies=True,media="none",get=get)
        self.assertEqual([item.identity.external_id for item in result.items],["11","15"])
        self.assertEqual(result.next_cursor,"opaque+/=?")
        self.assertEqual(result.scanned,5)
        self.assertEqual(result.skipped_other_author,1)
        self.assertEqual(result.skipped_outside_window,2)
        url,size,host=calls[0]
        self.assertEqual(host,"api.fxtwitter.com")
        self.assertEqual(urlsplit(url).path,"/2/profile/Fixture/statuses")
        self.assertEqual(parse_qs(urlsplit(url).query),
                         {"count":["5"],"cursor":["start+/="],"with_replies":["true"]})
        self.assertTrue(result.items[0].request.tweet_thread)
        self.assertEqual(result.items[0].request.tweet_media,"none")
        self.assertEqual(author_handle("https://x.com/Fixture/likes?token=x#top"),"fixture")
        self.assertEqual(provider_author_url("twitter.com/Fixture/with_replies?options=https://example.org"),
                         "https://x.com/Fixture")
        for bad in ("https://x.com/fixture/status/12","https://x.com/home","https://example.org/fixture",
                    "https://x.com/fixture/unsupported","https://x.com/@fixture",
                    "https://x.com.evil/fixture","https://x.com/fixture%2Fmedia"):
            with self.assertRaises(ValueError):
                author_handle(bad)
        for payload in (page(node(11),bottom="same"),page(node(11),{**node(11),"created_at":NOW.isoformat()}),
                        page({**node(11),"url":"https://x.com/fixture/status/12"}),
                        b'{"code":200,"results":{}}'):
            with self.assertRaises(ValueError):
                fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,cursor="same",get=lambda *_:payload)

    def test_filter_counts_are_disjoint_on_mixed_fx_page(self):
        rows=[node(1,text="RT @other: post"),node(2,author="other"),node(3,date=NOW),
              node(4,replying_to="other",replying_to_status="9"),node(5),node(5),{"type":"tombstone"}]
        result=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,
                          include_replies=False,get=lambda *_:page(*rows))
        self.assertEqual(result.metrics["returned"],7)
        for key in ("filtered_reposts","other_authors","outside_window","filtered_replies","page_duplicates","unavailable"):
            self.assertEqual(result.metrics[key],1,key)
        self.assertEqual([item.identity.external_id for item in result.items if not item.is_reply],["5"])

    def test_duplicate_timeline_statuses_only_coalesce_identical_stable_content(self):
        first=node(42,likes=1)
        duplicate=node(42,likes=100)
        result=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,
                          get=lambda *_:page(first,duplicate,node(43),bottom="next"))
        self.assertEqual([item.identity.external_id for item in result.items],["42","43"])
        self.assertEqual(result.scanned,3)
        self.assertEqual(result.next_cursor,"next")
        variants=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,
            get=lambda *_:page(first,{**duplicate,"text":"Different content"},duplicate,bottom="next"))
        self.assertEqual([item.identity.external_id for item in variants.items],["42","42"])
        self.assertEqual(len({item.revision for item in variants.items}),2)
        self.assertEqual(variants.next_cursor,"next")
        with self.assertRaisesRegex(ValueError,"conflicting native identity"):
            fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,
                       get=lambda *_:page(first,node(42,author="other")))

    def test_archive_and_live_intake_share_only_exact_timeline_revisions(self):
        from docsrc.core.status import navigation_counts,staging_snapshot
        from docsrc.core.admission_classifier import classification_candidates

        posts=[node(n) for n in range(42,47)]
        items=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                         media="none",get=lambda *_:page(*posts)).items
        worker=Actor("archive-fixture",frozenset({"reference"}),can_save=True)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            def save(item):
                lib.save(worker,IntakeRequest("save-"+item.identity.external_id,"reference",
                    AdmissionPolicy.AUTO_SAVE,produce(item.request)),delivery_enabled=False)
            save(items[0])
            # Archive first, live first, a changed snapshot, and an unrelated post.
            scheduler=Scheduler(lib,get=lambda *_:page(*posts[:2],node(44,text="Edited"),posts[3]),clock=lambda:NOW)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none","include_thread":False}]}))
            result=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(result["error_code"],result.get("error_detail"))
            self.assertEqual(result["intake_totals"],{"saved":1,"duplicate":1,"staged":3})
            self.assertEqual(stage.list(LOCAL_OWNER)["total"],3)
            # Prepared packets can also arrive through normal recovery.
            stage.stage(Actor("connector-fixture",frozenset({"reference"}),can_stage=True),
                IntakeRequest("prepared","reference",AdmissionPolicy.STAGE,produce(items[4].request)))
            before=staging_snapshot(lib,"reference","inbox")
            for item in (items[1],items[2],items[4]):
                save(item)
            self.assertNotEqual(staging_snapshot(lib,"reference","inbox"),before)
            self.assertEqual(navigation_counts(lib,LOCAL_OWNER),{"library":4,"staging":2})
            usage=stage.capacity(LOCAL_OWNER)
            self.assertEqual((usage["items"],usage["inbox_items"],usage["other_candidate_items"]),(2,2,0))
            for table in ("stage_candidates","stage_requests","stage_payloads"):
                self.assertEqual(db.execute("SELECT count(*) FROM "+table).fetchone()[0],2,table)
            self.assertEqual(len(list(i.staging.iterdir())),2)
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["acceptance"]["pending_review"],2)
            expected=set(classification_candidates(db,"reference"))
            self.assertEqual(len(expected),2)
            pending=navigation_counts(lib,LOCAL_OWNER,pending_discards=[r[0] for r in db.execute("SELECT id FROM stage_candidates")])
            self.assertEqual(set(pending["pending_inbox"]),expected)
            self.assertEqual(pending["staging"],2)
            for query in ("","sort:captured-newest"):
                first=stage.list(LOCAL_OWNER,query=query,limit=1)
                second=stage.list(LOCAL_OWNER,query=query,limit=1,offset=1)
                self.assertEqual(first["total"],2)
                self.assertEqual(first["unclassified_total"],2)
                self.assertEqual({r["tweet_preview"]["text"] for r in first["items"]+second["items"]},
                                 {"Edited","Synthetic post 45"})
                selected=stage.list(LOCAL_OWNER,query=query,state="all",selection=True)
                self.assertEqual({r["candidate_id"] for r in selected["items"]},expected)
            # Explicit owner review of the same packet remains visible.
            stage.stage(LOCAL_OWNER,IntakeRequest("manual","reference",AdmissionPolicy.STAGE,produce(items[4].request)))
            self.assertEqual(stage.list(LOCAL_OWNER)["total"],3)

    def test_archive_release_recovers_after_commit_and_protects_independent_work(self):
        items=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
            media="none",get=lambda *_:page(node(42),node(43),node(44),node(45))).items
        worker=Actor("archive-fixture",frozenset({"reference"}),can_save=True)
        connector=Actor("connector-fixture",worker.collections,can_stage=True)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            saved=[produce(item.request) for item in items]
            commands=[IntakeRequest("stage-"+str(n),"reference",AdmissionPolicy.STAGE,packet)
                      for n,packet in enumerate(saved)]
            commands[3]=replace(commands[3],input=replace(saved[3],markdown=b"Distinct evidence"))
            rows=[stage.stage(connector,command) for command in commands]
            stage.stage(LOCAL_OWNER,replace(commands[1],request_id="explicit"))
            with db:
                db.execute("INSERT INTO delivery_waiting_staged VALUES (?,?)",("reference",rows[2].candidate_id))
            def save(n):
                lib.save(worker,IntakeRequest("archived-"+str(n),"reference",AdmissionPolicy.AUTO_SAVE,
                    saved[n]),delivery_enabled=False)
            for n in (1,2,3):
                save(n)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["items"],4)
            with patch.object(Staging,"_cleanup",side_effect=OSError("interrupted")),self.assertRaises(OSError):
                save(0)
            self.assertEqual(db.execute("SELECT count(*) FROM stage_payloads WHERE status='cleanup'").fetchone()[0],1)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            lib.recover()
            lib.recover()
            self.assertEqual(len(lib.list(LOCAL_OWNER)),4)
            expected={r.candidate_id for r in rows[1:]}
            self.assertEqual({r[0] for r in db.execute("SELECT id FROM stage_candidates")},expected)
            self.assertEqual({r[0] for r in db.execute("SELECT candidate_id FROM stage_payloads")},expected)
            self.assertEqual(len(list(i.staging.iterdir())),3)
            self.assertEqual(Staging(lib).capacity(LOCAL_OWNER)["items"],3)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_recurring_same_id_distinct_snapshots_are_admitted_once_per_revision(self):
        from docsrc.core import delivery, source_directory, transient

        first=node(42)
        alternate={**first,"text":"A different valid snapshot"}
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:page(first,alternate,first,node(43)),clock=lambda:NOW)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none","include_thread":False}]}))
            result=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(result["error_code"])
            self.assertEqual(result["intake_totals"],{"staged":3})
            staged=Staging(lib).list(LOCAL_OWNER)["items"]
            self.assertEqual(len(staged),3)
            self.assertEqual(result["coverage"],"provider_window")
            source,=source_directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
            feed=delivery.create_subscription(lib,LOCAL_OWNER,"reference","test","from_now")["id"]
            item=staged[0]
            transient.review(lib,LOCAL_OWNER,"reference",item["candidate_id"],item["revision"],"forward-tweet")
            assessment=delivery.pull(lib,feed)["event"]["assessment"]
            self.assertEqual(assessment["extensions"]["source_profile/v1"],
                             {"monitored_source_id":source["id"],"research_priority":"standard"})

    def test_repeated_cursor_only_finishes_empty_or_wholly_older_page(self):
        from docsrc.acquisition.tweet_timeline import TimelinePaginationStalled
        def read(raw):
            return fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,
                              cursor="same",get=lambda *_:raw)
        for raw in (page(bottom="same"),page(node(1,date=BEGIN-timedelta(seconds=1)),bottom="same")):
            result=read(raw)
            self.assertEqual(result.items,())
            self.assertIsNone(result.next_cursor)
        for raw in (page(node(1,date=BEGIN),bottom="same"),
                    page(node(2,author="someone_else"),bottom="same"),
                    page(node(3,date=NOW),bottom="same"),
                    page({"type":"tombstone"},bottom="same")):
            with self.assertRaises(TimelinePaginationStalled):
                read(raw)
        # Invalid data must not be hidden by an otherwise terminal cursor.
        with self.assertRaises(ValueError):
            read(page({**node(4,date=BEGIN-timedelta(days=1)),"url":"https://x.com/fixture/status/5"},bottom="same"))
        # An advancing cursor may expose more posts even after an empty page.
        self.assertEqual(read(page(bottom="next")).next_cursor,"next")

    def test_recurring_quiet_terminal_cursor_is_a_successful_poll(self):
        current=[NOW]
        def get(url,*_):
            cursor=parse_qs(urlsplit(url).query).get("cursor",[None])[0]
            if cursor is None:
                return page(node(1,date=NOW-timedelta(days=3)),bottom="end")
            self.assertEqual(cursor,"end")
            return page(bottom="end")
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=get,clock=lambda:current[0])
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            first=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertEqual(first["coverage"],"continuation")
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            final=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(final["error_code"])
            self.assertIsNone(final["authors"][0]["error_code"])
            self.assertEqual(final["authors"][0]["last_completed_end"],NOW.isoformat(timespec="microseconds"))
            self.assertEqual(final["coverage"],"provider_window")
            self.assertEqual(final["authors"][0]["failure_count"],0)
            self.assertEqual(final["intake_totals"],{})
            self.assertIsNone(final["last_poll_error"])
            buckets=final["poll_activity"]["buckets"]
            self.assertEqual(sum(b["ok"] for b in buckets),2)
            self.assertEqual(sum(b["failed"]+b["poll_errors"] for b in buckets),0)

    def test_recurring_live_cursor_stall_preserves_checkpoint_until_recovery(self):
        current=[NOW]
        exhausted=[False]
        def get(url,*_):
            cursor=parse_qs(urlsplit(url).query).get("cursor",[None])[0]
            if cursor is None:
                return page(node(1),bottom="same")
            self.assertEqual(cursor,"same")
            return page(node(2,date=NOW-timedelta(days=3)) if exhausted[0] else node(2),bottom="same")
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=get,clock=lambda:current[0])
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            first=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertEqual(first["coverage"],"continuation")
            self.assertEqual(first["intake_totals"],{"staged":1})
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            failed=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertEqual(failed["error_code"],"timeline_pagination_stalled")
            self.assertEqual(failed["authors"][0]["error_code"],"timeline_pagination_stalled")
            self.assertIsNone(failed["authors"][0]["last_completed_end"])
            self.assertEqual(failed["authors"][0]["page"],2)
            self.assertEqual(failed["intake_totals"],{"staged":1})
            self.assertEqual(failed["last_poll_error"]["author_url"],"https://x.com/fixture")
            current[0]+=timedelta(seconds=31)
            exhausted[0]=True
            final=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(final["error_code"])
            self.assertIsNone(final["authors"][0]["error_code"])
            self.assertEqual(final["authors"][0]["failure_count"],0)
            self.assertEqual(final["coverage"],"provider_window")
            self.assertEqual(final["intake_totals"],{"staged":1})
            buckets=final["poll_activity"]["buckets"]
            self.assertEqual(sum(b["ok"] for b in buckets),3)
            self.assertEqual(sum(b["failed"] for b in buckets),0)
            self.assertEqual(sum(b["poll_errors"] for b in buckets),1)
            self.assertEqual(final["last_poll_error"],failed["last_poll_error"])

    def test_stale_continuation_rewinds_without_advancing_coverage(self):
        current=[NOW]
        calls=[]
        recovered=[False]
        def get(url,*_):
            cursor=parse_qs(urlsplit(url).query).get("cursor",[None])[0]
            calls.append(cursor)
            if cursor is None:
                return page(node(1),node(1,likes=99),node(2),bottom="fresh" if recovered[0] else "stale")
            if cursor=="stale":
                return page(node(3),bottom="stale")
            return page(node(3),bottom=None)
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=get,clock=lambda:current[0])
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            first=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            begin,end=first["authors"][0]["window_begin"],first["authors"][0]["window_end"]
            self.assertEqual(first["intake_totals"],{"staged":2})
            for n in range(3):
                current[0]+=timedelta(minutes=10)
                failed=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                author=failed["authors"][0]
                self.assertEqual(author["error_code"],"timeline_pagination_stalled")
                self.assertEqual((author["window_begin"],author["window_end"]),(begin,end))
                self.assertIsNone(author["last_completed_end"])
                self.assertEqual(author["page"],2 if n<2 else 1)
            self.assertIn("Pagination restarted",failed["last_poll_error"]["detail"])
            recovered[0]=True
            current[0]+=timedelta(minutes=10)
            restarted=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertEqual(restarted["counts"]["replayed"],2)
            self.assertEqual(restarted["intake_totals"],{"staged":2})
            current[0]+=timedelta(minutes=10)
            final=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertEqual(final["authors"][0]["last_completed_end"],end)
            self.assertEqual(final["intake_totals"],{"staged":3})
            self.assertEqual(calls,[None,"stale","stale","stale",None,"fresh"])

    def test_rejected_cursor_resumes_from_first_page_in_same_window(self):
        from urllib.error import HTTPError
        now=NOW
        calls=[]
        def get(url,*_):
            cursor=parse_qs(urlsplit(url).query).get("cursor",[None])[0]
            calls.append(cursor)
            if len(calls)==1:
                return page(node(1),bottom="rejected")
            if cursor:
                if len(calls)==3:
                    raise HTTPError(url,400,"bad request",None,None)
                return b'{"code":400,"message":"Invalid cursor"}'
            return page(node(1),node(2))
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),get=get,clock=lambda:now)
            item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            first=s.poll(LOCAL_OWNER,item["id"])
            for n in range(3):
                now+=timedelta(minutes=10)
                failed=s.poll(LOCAL_OWNER,item["id"])
                author=failed["authors"][0]
                self.assertEqual(author["error_code"],"http_400")
                self.assertEqual(author["page"],2 if n<2 else 1)
                self.assertIsNone(author["last_completed_end"])
            now+=timedelta(minutes=10)
            recovered=s.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(calls,[None,"rejected","rejected","rejected",None])
            self.assertEqual(recovered["last_completed_end"],first["window_end"])
            self.assertEqual(recovered["intake_totals"],{"staged":2})
            self.assertEqual(recovered["counts"]["replayed"],1)

    def test_manual_mixed_case_timeline_preserves_spelling_and_deduplicates(self):
        from urllib.error import HTTPError
        def timeline(url, **kwargs):
            # Model the provider's observed case-sensitive lookup. The
            # returned account spelling may differ in case and still match.
            if urlsplit(url).path!="/2/profile/MixedCase/statuses":
                raise HTTPError(url,404,"not found",None,None)
            return page(node(42,author="mixedcase"),node(43,author="other"),bottom="older")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.acquisition.tweet_timeline.live_http",side_effect=timeline) as discovery,patch(
                    "docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no focal-only refetch")):
                report=save_authors(lib,LOCAL_OWNER,"reference",
                    ("https://x.com/MixedCase","https://twitter.com/mixedcase/"),
                    since=BEGIN.isoformat(),until=NOW.isoformat(),page_size=5,
                    include_thread=False,media="none")
            self.assertEqual(len(report["authors"]),1)
            first=report["authors"][0]
            self.assertEqual(first["author"],"https://x.com/MixedCase")
            self.assertEqual(first["pages"],1)
            self.assertEqual(first["skipped_other_author"],1)
            self.assertEqual(first["next_cursor"],"older")
            self.assertEqual(first["items"][0]["status"],"saved")
            discovery.assert_called_once()

    def test_timeline_404_retry_preserves_request_and_checkpoint(self):
        from urllib.error import HTTPError
        calls=[]
        current=[NOW]
        def get(url,size,host):
            calls.append((url,size,host))
            if len(calls)!=2:
                raise HTTPError(url,404,"not found",None,None)
            return page(node(42),bottom="older")
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=get,clock=lambda:current[0])
            owner=local_installation_actor(db)
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/Fixture","include_replies":True,
                    "media":"none","include_thread":False}]})
            scheduler.configure(owner,definition)
            with patch("docsrc.acquisition.tweet_timeline.time.sleep") as delay:
                first=scheduler.poll(owner,"reference-twitter")
                self.assertIsNone(first["error_code"])
                self.assertEqual(first["coverage"],"continuation")
                self.assertEqual(first["counts"]["staged"],1)
                self.assertEqual(calls[0],calls[1])
                self.assertEqual(delay.call_count,1)
                before=db.execute("SELECT cursor,window_begin,window_end FROM connector_runtime WHERE instance_id='reference-twitter'").fetchone()
                deferred=scheduler.poll(owner,"reference-twitter")
                self.assertEqual(deferred["deferred_reason"],"provider_pacing")
                self.assertEqual(len(calls),2)
                current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
                failed=scheduler.poll(owner,"reference-twitter")
                self.assertEqual(failed["error_code"],"http_404")
                self.assertEqual(failed["failure_count"],1)
                self.assertEqual(calls[2],calls[3])
                self.assertEqual(parse_qs(urlsplit(calls[2][0]).query)["cursor"],["older"])
                self.assertEqual(delay.call_count,2)
                after=db.execute("SELECT cursor,window_begin,window_end FROM connector_runtime WHERE instance_id='reference-twitter'").fetchone()
                self.assertEqual(tuple(before),tuple(after))
                self.assertEqual(len(Staging(lib).list(owner)["items"]),1)

    def test_save_failure_keeps_safe_wrapped_http_context_separate_from_discovery(self):
        from urllib.error import HTTPError
        now=NOW
        calls=[]
        def get(url,*_):
            calls.append(url)
            return page(node(42))
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),get=get,clock=lambda:now)
            item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","admission":"auto_save",
                                       "include_thread":False,"media":"none"}]}))
            failure=HTTPError("https://example.org/private-token",503,"secret body",{},None)
            failure.response_id="a"*32
            s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            with patch("docsrc.core.intake.produce",side_effect=failure):
                for expected in ("recovering","recovering","blocked"):
                    blocked=s.poll(LOCAL_OWNER,item["id"])
                    self.assertEqual(blocked["poll_health"]["state"],expected)
                    self.assertEqual(blocked["poll_health"]["retrying"],0)
                    now+=timedelta(minutes=5)
            error=blocked["last_poll_error"]
            self.assertEqual((error["phase"],error["intake_action"],error["detail"]),("admission","save","HTTP 503"))
            self.assertEqual(error["response_id"],failure.response_id)
            self.assertIsNone(blocked["provider_backoff_until"])
            self.assertIsNone(blocked["last_completed_end"])
            history=s.live_polls.view("reference",item["generation"])
            self.assertEqual(history[0]["response_id"],failure.response_id)
            for secret in ("private-token","secret body"):
                self.assertNotIn(secret,s._row(item["id"])["counts"])
            now+=timedelta(minutes=1)
            recovered=s.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(recovered["intake_totals"],{"saved":1})
            self.assertEqual(recovered["poll_health"]["state"],"healthy")
            self.assertEqual(recovered["poll_health"]["last_success"],blocked["poll_health"]["last_success"])
            self.assertIsNotNone(recovered["poll_health"]["last_success"])
            self.assertEqual(len(calls),1)

    def test_404_is_preserved_if_retry_cannot_fit_poll_budget(self):
        for budget in ({"requests":1},{"seconds":5}):
            with self.subTest(budget=budget),open_installation(self.state) as (i,db):
                s=Scheduler(Library(i,db),get=lambda *_:b'{"code":404}',clock=lambda:NOW)
                item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,budget=budget,
                    settings={"accounts":[{"author_url":"https://x.com/Fixture"}]}))
                with patch("docsrc.acquisition.tweet_timeline.time.sleep") as sleep:
                    failed=s.poll(LOCAL_OWNER,item["id"])
                sleep.assert_not_called()
                self.assertEqual(failed["error_code"],"http_404")
                self.assertEqual(sum(b["failed"] for b in failed["poll_activity"]["buckets"]),1)
                s.delete(LOCAL_OWNER,item["id"],item["revision"],item["generation"])

    def test_connector_spelling_correction_preserves_identity(self):
        from docsrc.connectors.twitter import TwitterConnector,TwitterSettings
        connector=TwitterConnector()
        def settings(handle):
            return TwitterSettings.model_validate({"accounts":[{"author_url":"https://x.com/"+handle}]})
        old,new=settings("mixedcase"),settings("MixedCase")
        self.assertEqual(new.accounts[0].author_url,"https://x.com/MixedCase")
        self.assertEqual(connector.identity_scope(old),connector.identity_scope(new))
        with self.assertRaises(ValueError):
            TwitterSettings.model_validate({"accounts":[{"author_url":"https://x.com/MixedCase"},
                {"author_url":"https://twitter.com/mixedcase/"}]})

    def test_provider_count_is_advisory_but_full_page_is_bounded(self):
        from docsrc.acquisition.network import ProviderResponseError
        raw=page(*(node(i) for i in range(10,30)),bottom="older")
        result=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,count=5,
                          include_thread=False,media="none",get=lambda *_:raw)
        self.assertEqual(result.scanned,20)
        self.assertEqual(len(result.items),20)
        self.assertEqual(result.next_cursor,"older")
        with self.assertRaisesRegex(ProviderResponseError,"exceeds the 5-result safety budget"):
            fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,count=5,
                       max_results=5,get=lambda *_:raw)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.acquisition.tweet_timeline.live_http",return_value=raw),patch(
                    "docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no focal-only refetch")):
                report=save_authors(lib,LOCAL_OWNER,"reference",("https://x.com/fixture",),
                    since=BEGIN.isoformat(),until=NOW.isoformat(),page_size=5,
                    include_thread=False,media="none")["authors"][0]
            self.assertEqual(report["oversized_provider_pages"],1)
            self.assertEqual(report["pages"],1)
            self.assertEqual(len(report["items"]),20)
            self.assertEqual(report["next_cursor"],"older")
            with patch("docsrc.acquisition.tweet_timeline.live_http",return_value=b'{"code":503}'):
                failure=save_authors(lib,LOCAL_OWNER,"reference",("https://x.com/fixture",),
                    since=BEGIN.isoformat(),until=NOW.isoformat(),page_size=5,
                    include_thread=False,media="none")["authors"][0]
            self.assertEqual(failure["pages"],0)
            self.assertIn("API code 503",failure["error_detail"])

    def test_focal_only_no_refetch_media_types_and_per_file_limits(self):
        post=node(42,media={"photos":[{"url":PHOTO}],"videos":[{"url":VIDEO}]})
        def request(media,limit=1024):
            return fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                media=media,image_max_bytes=limit,video_max_bytes=2048,get=lambda *_:page(post)).items[0].request
        calls=[]
        def transport(url,*,media=False,limit=None,**kwargs):
            self.assertTrue(media,"focal-only must not retrieve the status/thread again")
            calls.append((url,limit))
            if url.startswith(PHOTO):
                self.assertLessEqual(limit,1024)
                return IMAGE
            self.assertEqual(url,VIDEO)
            self.assertEqual(limit,2048)
            return MOVIE
        with patch("docsrc.acquisition.tweet.live_http",side_effect=transport):
            packet=produce(request("none"))
            self.assertEqual(calls,[])
            self.assertIn(b"Media not archived",packet.markdown)
            self.assertNotIn(b"Timeline capture",packet.markdown)
            self.assertEqual(packet.coverage,"partial")
            self.assertEqual(len([a for a in packet.assets if a.role=="media"]),0)
            packet=produce(request("images"))
            self.assertEqual(calls,[(PHOTO+"?name=medium",1024)])
            self.assertEqual([a.data for a in packet.assets if a.role=="media"],[IMAGE])
            calls.clear()
            packet=produce(request("videos"))
            self.assertEqual(calls,[(VIDEO,2048)])
            self.assertEqual([a.data for a in packet.assets if a.role=="media"],[MOVIE])
            calls.clear()
            packet=produce(request("all"))
            self.assertEqual(set(a.data for a in packet.assets if a.role=="media"),{IMAGE,MOVIE})
            packet=produce(request("images",limit=3))
            self.assertFalse(any(a.role=="media" for a in packet.assets))
            self.assertIn(b"Media archive incomplete",packet.markdown)
        self.assertIn("timeline-status.json",[a.name for a in packet.observation_assets])

    def test_single_post_with_thread_lookup_has_no_routine_notice(self):
        focal=node(42)
        item,=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=True,
            media="none",get=lambda *_:page(focal)).items
        response=json.dumps({"code":200,"status":focal,"thread":[focal]}).encode()
        with patch("docsrc.acquisition.tweet.live_http",return_value=response):
            packet=produce(item.request)
        self.assertIn(b"Synthetic post 42",packet.markdown)
        self.assertNotIn(b"Thread capture:",packet.markdown)
        self.assertNotIn(b"Thread lookup failed",packet.markdown)
        self.assertEqual(packet.coverage,"partial")

    def test_cli_full_thread_default_cursor_resume_and_source_dedup(self):
        focal=node(42)
        later=node(43)
        earlier=node(41)
        calls=[]
        def timeline(url,**kwargs):
            query=parse_qs(urlsplit(url).query)
            calls.append(query.get("cursor"))
            return page(later) if query.get("cursor")==["older"] else page(focal,bottom="older")
        def thread(url,**kwargs):
            self.assertTrue(url.endswith("/2/thread/42") or url.endswith("/2/thread/43"))
            focal_node=focal if url.endswith("/42") else later
            return json.dumps({"code":200,"status":focal_node,"thread":[earlier,focal_node]}).encode()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            args=["add","https://x.com/fixture","--since",BEGIN.isoformat(),"--until",NOW.isoformat(),
                  "--media","none","--max-pages","1"]
            with patch("docsrc.acquisition.tweet_timeline.live_http",side_effect=timeline),patch("docsrc.acquisition.tweet.live_http",side_effect=thread) as get:
                stdout=io.StringIO()
                with redirect_stdout(stdout):
                    self.assertEqual(execute(lib,parser().parse_args(args)),0)
                result=json.loads(stdout.getvalue())
                first=result["authors"][0]
                self.assertEqual(first["next_cursor"],"older")
                self.assertTrue(result["include_thread"])
                self.assertEqual(first["coverage"],"continuation")
                saved=first["items"][0]
                self.assertEqual(saved["status"],"saved")
                body=lib.read_markdown(LOCAL_OWNER,saved["source_id"])
                self.assertIn(b"Synthetic post 41",body)
                self.assertIn(b"Synthetic post 42",body)
                self.assertNotIn(b"Thread capture:",body)
                replay=save_authors(lib,LOCAL_OWNER,"reference",("https://x.com/fixture",),
                    since=BEGIN.isoformat(),until=NOW.isoformat(),media="none")
                self.assertEqual(replay["authors"][0]["items"][0]["status"],"duplicate")
                self.assertEqual(get.call_count,1)
                stdout=io.StringIO()
                with redirect_stdout(stdout):
                    self.assertEqual(execute(lib,parser().parse_args([*args,"--cursor","older"])),0)
                self.assertEqual(json.loads(stdout.getvalue())["authors"][0]["items"][0]["status_id"],"43")
                self.assertEqual(len(lib.list(LOCAL_OWNER)),2)
                self.assertEqual(get.call_count,2)
                self.assertEqual(calls,[None,None,["older"]])
                self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_recurring_scan_continues_until_verified_old_page_boundary(self):
        from docsrc.connectors.base import PollContext,PollLimits
        from docsrc.connectors.twitter import TwitterConnector,TwitterSettings
        config=TwitterSettings.model_validate({"accounts":[
            {"author_url":"https://x.com/Fixture","include_thread":False,"media":"none"}]})
        old=BEGIN-timedelta(days=1)
        pages={
            None:page(node(101,date=old),node(102),bottom="p2"),
            "p2":page(node(103,date=old),bottom="p3"),
            "p3":page(node(104),bottom="p4"),
            "p4":page(node(105,date=old),bottom="p5"),
            "p5":page(node(106,date=old),bottom="p6"),
        }
        calls=[]
        def get(url,*_):
            cursor=parse_qs(urlsplit(url).query).get("cursor",[None])[0]
            calls.append(cursor)
            return pages[cursor]
        adapter=TwitterConnector()
        context=PollContext("fixture",None,NOW,NOW+timedelta(minutes=10),
            BEGIN,NOW,"backfill",AdmissionPolicy.AUTO_SAVE,PollLimits(),get)
        collected=[]
        for _ in range(5):
            result=adapter.poll(config,context)
            collected.extend(x.provider_item_id for x in result.items)
            context=replace(context,cursor=result.next_cursor)
        self.assertEqual(result.coverage,"provider_window")
        self.assertEqual(collected,["102","104"])
        self.assertEqual(calls,[None,"p2","p3","p4","p5"])
        self.assertEqual(result.next_cursor["pages"],0)

    def test_recurring_twitter_polls_with_advancing_clock(self):
        # A real clock advances between calls. Fixed test clocks previously
        # hid a comparison of the idle gate against an earlier timestamp.
        current=[NOW]
        calls=[]
        def clock():
            current[0]+=timedelta(microseconds=1)
            return current[0]
        def get(url,*_):
            if "/statuses" not in url:
                return public_profile(url)
            author=urlsplit(url).path.split("/")[-2]
            calls.append(author)
            return page()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);owner=local_installation_actor(db)
            scheduler=Scheduler(lib,get=get,clock=clock)
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,settings={"accounts":[
                {"author_url":"https://x.com/first"},{"author_url":"https://x.com/second"}]})
            configured=scheduler.configure(owner,definition)
            self.assertEqual(scheduler.due(),[])
            scheduler.control(owner,"reference-twitter",configured["revision"],enabled=True)
            current[0]+=timedelta(seconds=500)
            self.assertEqual(scheduler.due(),["reference-twitter"])
            result=scheduler.run_due(owner)
            self.assertEqual(len(result),1)
            self.assertIsNone(result[0]["error_code"])
            self.assertEqual(calls,["first"])
            self.assertEqual(scheduler.due(),[]) # The real pacing reservation still applies.
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            self.assertEqual(scheduler.due(),["reference-twitter"])
            result=scheduler.run_due(owner)
            self.assertEqual(len(result),1)
            self.assertIsNone(result[0]["error_code"])
            self.assertEqual(calls,["first","second"])
            self.assertEqual(scheduler.due(),[])
            self.assertTrue(all(a["last_completed_end"] for a in result[0]["authors"]))

    def test_discovery_reserves_shared_spacing_before_transport_starts(self):
        with open_installation(self.state) as (i,db):
            create_collection(db,"finance",library=i.library)
            owner=local_installation_actor(db)
            scheduler=Scheduler(Library(i,db),get=lambda *_:page(),clock=lambda:NOW)
            definition=ScheduleDefinition(kind="twitter",settings={"accounts":[{"author_url":"https://x.com/fixture"}]})
            for collection in ("reference","finance"):
                scheduler.configure(owner,definition.model_copy(update={"collection":collection}))
            steps=scheduler.poll_steps(owner,"reference-twitter")
            work=next(steps)
            self.assertEqual(scheduler.poll(owner,"finance-twitter")["deferred_reason"],"provider_pacing")
            with self.assertRaises(StopIteration) as finished:
                steps.send(work.work())
            self.assertIsNone(finished.exception.value["error_code"])

    def test_scheduler_multi_account_per_collection_and_restart(self):
        current=[NOW]
        recent=NOW-timedelta(minutes=1)
        def get(url,*_):
            name=urlsplit(url).path.split("/")[-2]
            query=parse_qs(urlsplit(url).query)
            if name=="Fixture":
                return page(node(43,date=recent)) if query.get("cursor")==["older"] else page(node(42,date=recent),bottom="older")
            self.assertEqual(name,"second")
            return page(node(51,author="second",date=recent))
        with open_installation(self.state) as (i,db):
            create_collection(db,"finance",library=i.library)
            lib=Library(i,db)
            owner=local_installation_actor(db)
            scheduler=Scheduler(lib,get=get,clock=lambda:current[0])
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,settings={"accounts":[
                {"author_url":"https://x.com/Fixture","admission":"auto_save","media":"none","include_thread":False},
                {"author_url":"https://x.com/second","admission":"stage","media":"videos","video_max_bytes":1024}]})
            scheduler.configure(owner,definition)
            scheduler.configure(owner,definition.model_copy(update={"collection":"finance"}))
            with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no refetch")):
                first=scheduler.poll(owner,"reference-twitter")
                self.assertIsNone(first["error_code"])
                self.assertEqual(first["coverage"],"continuation")
                self.assertEqual(first["counts"]["saved"],1)
                self.assertEqual(scheduler.poll(owner,"finance-twitter")["deferred_reason"],"provider_pacing")
                current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
                self.assertEqual(scheduler.poll(owner,"finance-twitter")["counts"]["saved"],1)
                cursor=json.loads(db.execute("SELECT cursor FROM connector_runtime WHERE instance_id='reference-twitter'").fetchone()[0])
                self.assertEqual(cursor["cursor"],"older")
                self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
                self.assertEqual(len(lib.list(owner,"finance")),1)
                self.assertNotEqual(lib.list(LOCAL_OWNER)[0]["document_id"],lib.list(owner,"finance")[0]["document_id"])
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);owner=local_installation_actor(db)
            scheduler=Scheduler(lib,get=get,clock=lambda:current[0])
            with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no refetch")):
                current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
                self.assertEqual(scheduler.poll(owner,"reference-twitter")["counts"]["saved"],1)
                current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
                result=scheduler.poll(owner,"reference-twitter")
                self.assertIsNone(result["error_code"])
                self.assertEqual(result["counts"]["staged"],1)
                self.assertEqual(result["coverage"],"provider_window")
                self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)
                self.assertEqual(len(lib.list(LOCAL_OWNER)),2)
                # Re-reading the same observations does not promote staged
                # discoveries or produce another accepted version.
                current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
                self.assertEqual(scheduler.poll(owner,"reference-twitter")["counts"]["replayed"],1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_backfill_prefers_retained_tweets_then_falls_back_only_for_missing_accounts(self):
        from docsrc.server import source_profiles
        from docsrc.core.source_directory import endpoint_profiles, endpoint_source
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            owner = local_installation_actor(db)
            with patch("docsrc.acquisition.tweet_timeline.live_http", return_value=page(node(90, author="saved"))):
                save_authors(lib, owner, "reference", ("https://x.com/Saved",),
                    since=BEGIN.isoformat(), until=NOW.isoformat(), page_size=5, include_thread=False, media="none")
            focal = node(42, author="staged", quote=node(41, author="other"))
            focal["author"]["name"] = "Staged Writer"
            scheduler = Scheduler(lib, get=lambda *_: page(focal), clock=lambda: NOW)
            scheduler.configure(owner, ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/"+user,"media":"none"}
                                      for user in ("Saved","Staged","Other","Locked")]}))
            self.assertIsNone(scheduler.poll(owner,"reference-twitter",author_url="https://x.com/staged")["error_code"])
            with db:
                db.execute("DELETE FROM endpoint_profiles")
                db.execute("DELETE FROM admission_audit")
                db.execute("""UPDATE connector_runtime SET counts=json_set(counts,
                    '$.author_schedule."https://x.com/locked".protected',1) WHERE instance_id='reference-twitter'""")
            cache = source_profiles.SourceProfileCache(i)
            self.addCleanup(cache.close)
            with patch.object(source_profiles,"_lookup",return_value={"display_name":"Other Writer"}) as lookup:
                cache.maintain(db)
                cache._recoveries["reference"][1].result(timeout=3)
                lookup.assert_not_called()
                cache._next_scan=0
                cache.maintain(db)
                for entry in cache._entries.values():
                    if entry.pending:
                        entry.pending.result(timeout=3)
                cache.flush(db)
                lookup.assert_called_once_with("twitter", "https://x.com/Other")
            self.assertEqual({p["locator"]:p["display_name"] for p in endpoint_profiles(db,"reference")},
                {"https://x.com/saved":"Fixture Writer","https://x.com/staged":"Staged Writer",
                 "https://x.com/other":"Other Writer"})
            self.assertEqual(endpoint_source(db,"reference","twitter","https://x.com/saved")["name"],"Fixture Writer")

    def test_live_poll_refreshes_name_from_newest_matching_author(self):
        with open_installation(self.state) as (i,db):
            from docsrc.core.source_directory import endpoint_source
            older = node(41,date=NOW-timedelta(hours=2))
            older["author"]["name"]="Old name"
            unrelated = node(43,author="other")
            unrelated["author"]["name"]="Unrelated"
            fresh = node(42)
            scheduler=Scheduler(Library(i,db),get=lambda *_:page(older, unrelated, fresh),clock=lambda:NOW)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            scheduler.clock=lambda:NOW+timedelta(minutes=10)
            self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-twitter")["error_code"])
            self.assertEqual(endpoint_source(db,"reference","twitter","https://x.com/fixture")["name"], "Fixture Writer")

    def test_staging_search_matches_focal_text_and_exact_handle(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);owner=local_installation_actor(db)
            scheduler=Scheduler(lib,get=lambda *_:page(node(42,text="Synthetic distinctive focal wording",
                quote=node(41,author="quoted",text="Quoted separate context"))),clock=lambda:NOW)
            scheduler.configure(owner,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            self.assertIsNone(scheduler.poll(owner,"reference-twitter")["error_code"])
            stage=Staging(lib)
            self.assertEqual(len(stage.list(owner,query="distinctive focal",author="@fixture",kind="tweet")["items"]),1)
            self.assertEqual(stage.list(owner,kind="tweet")["total"],1)
            self.assertEqual(stage.list(owner,kind="publication")["total"],0)
            self.assertIn("@fixture",stage.suggestions(owner)["authors"])
            self.assertNotIn("@quoted",stage.suggestions(owner)["authors"])
            self.assertEqual(stage.suggestions(owner,state="inbox")["available_kinds"],["tweet"])
            self.assertEqual(stage.suggestions(owner,state="filtered")["available_kinds"],[])
            self.assertEqual(stage.list(owner,query="quoted separate")["items"],[])
            self.assertEqual(stage.list(owner,author="@quoted")["items"],[])
            selected=stage.list(owner,query="distinctive focal",author="@fixture",selection=True)["items"]
            self.assertEqual(len(selected),1)
            self.assertIn("tweet_preview",selected[0])
            self.assertNotIn("text",selected[0]["tweet_preview"])

    def test_resume_makes_healthy_watch_due(self):
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=lambda:NOW,get=lambda *_:page(node(42)))
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",
                settings={"accounts":[{"author_url":"https://x.com/fixture","include_thread":False}]}))
            item=scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            scheduler.poll(LOCAL_OWNER,item["id"])
            item=scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=False)
            self.assertGreater(datetime.fromisoformat(item["authors"][0]["due_at"]),NOW)
            item=scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            self.assertEqual(datetime.fromisoformat(item["authors"][0]["due_at"]),NOW)

    def test_individually_paused_author_survives_connector_resume(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);owner=local_installation_actor(db)
            scheduler=Scheduler(lib,clock=lambda:NOW)
            definition=ScheduleDefinition(kind="twitter",settings={"accounts":[
                {"author_url":"https://x.com/active"},
                {"author_url":"https://x.com/paused","enabled":False}]})
            item=scheduler.configure(owner,definition)
            item=scheduler.control(owner,item["id"],item["revision"],enabled=True)
            item=scheduler.control(owner,item["id"],item["revision"],enabled=False)
            item=scheduler.control(owner,item["id"],item["revision"],enabled=True)
            self.assertEqual({a["author_url"]:a["enabled"] for a in item["authors"]},
                {"https://x.com/active":True,"https://x.com/paused":False})
            self.assertTrue(item["enabled"])

    def test_append_authors_during_discovery_keeps_active_lease_and_cutoffs(self):
        from docsrc.core.io_steps import run_inline
        current=[NOW]
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:page(node(42)),clock=lambda:current[0])
            original=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"default_media":"none","accounts":[{"author_url":"https://x.com/fixture","include_thread":False},
                    {"author_url":"https://x.com/paused","enabled":False}]}))
            steps=scheduler.poll_steps(LOCAL_OWNER,original["id"],author_url="https://x.com/fixture")
            request=next(steps)
            active=scheduler._row(original["id"])
            before=json.loads(active["counts"])["author_schedule"]
            current[0]+=timedelta(minutes=2)
            status=original
            for handle in ("second","third"):
                definition=status["definition"]
                updated={**definition,"settings":{**definition["settings"],"accounts":[
                    *definition["settings"]["accounts"],{"author_url":"https://x.com/"+handle}]}}
                status=scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(updated),expected_revision=status["revision"])
                self.assertIsNone(status["pending_configuration"])
                author=next(a for a in status["authors"] if a["author_url"]=="https://x.com/"+handle)
                self.assertEqual(author["due_at"],current[0].isoformat(timespec="microseconds"))
                self.assertIsNone(author["last_attempt"])
            changed=scheduler._row(original["id"])
            self.assertEqual(changed["lease_epoch"],active["lease_epoch"])
            self.assertEqual(changed["lease_until"],active["lease_until"])
            current_states=json.loads(changed["counts"])["author_schedule"]
            for key in before:self.assertEqual(before[key],current_states[key])
            self.assertEqual(current_states["https://x.com/second"]["created_at"],current[0].isoformat(timespec="microseconds"))
            self.assertEqual(status["revision"],original["revision"]+2)
            def remaining():
                value=yield request
                while True:
                    try:pending=steps.send(value)
                    except StopIteration as done:return done.value
                    value=yield pending
            completed=run_inline(remaining())
            self.assertIsNone(completed["error_code"],completed)
            self.assertEqual(completed["counts"],{"replayed":0,"staged":1})
            self.assertEqual(len(completed["authors"]),4)
            self.assertFalse(next(a for a in completed["authors"] if a["author_url"]=="https://x.com/paused")["enabled"])
            self.assertIsNotNone(next(a for a in completed["authors"] if a["author_url"]=="https://x.com/fixture")["last_completed_end"])
            self.assertEqual(completed["revision"],status["revision"])

    def test_retained_page_does_not_block_healthy_author_or_advance_failed_window(self):
        now=NOW
        calls=[]
        def fetch(url,*_):
            name=urlsplit(url).path.split("/")[-2]
            calls.append(name)
            return page(node(41 if name=="first" else 42,name))
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=lambda:now,get=fetch)
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"default_media":"none","accounts":[{"author_url":"https://x.com/"+name,
                    "include_thread":False} for name in ("first","second")]}))
            scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            now+=timedelta(minutes=10)
            with patch.object(Staging,"stage_steps",side_effect=CoreError("sensitive failure")):
                blocked=scheduler.run_due(LOCAL_OWNER)[0]
            self.assertEqual(blocked["error_code"],"admission_blocked")
            self.assertNotIn("sensitive failure",json.dumps(blocked))
            self.assertFalse(scheduler.due())
            now+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            healthy=scheduler.run_due(LOCAL_OWNER)[0]
            self.assertEqual(calls,["first","second"])
            self.assertIsNone(healthy["error_code"])
            self.assertEqual(healthy["batch_digest"],blocked["batch_digest"])
            first,second=healthy["authors"]
            self.assertTrue(first["pending_batch"])
            self.assertIsNone(first["last_completed_end"])
            self.assertEqual(first["window_end"],blocked["authors"][0]["window_end"])
            self.assertFalse(second["pending_batch"])
            self.assertTrue(second["last_completed_end"])
            self.assertEqual(healthy["intake_progress"],{"discovered":2,"settled":1,"pending":1})
            self.assertTrue(scheduler.archives.live_busy(item["id"],first["author_url"],now))
            self.assertFalse(scheduler.archives.live_busy(item["id"],second["author_url"],now))
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=lambda:now,get=fetch)
            now=datetime.fromisoformat(first["due_at"])
            resumed=scheduler.run_due(LOCAL_OWNER)[0]
            self.assertFalse(resumed["pending_batch"])
            self.assertEqual(resumed["authors"][0]["last_completed_end"],first["window_end"])
            self.assertEqual(resumed["intake_progress"]["settled"],2)
            self.assertEqual(resumed["provider_next_at"],now.isoformat(timespec="microseconds"))
            self.assertEqual(calls,["first","second"])
            self.assertEqual(list(i.work.iterdir()),[])

    def test_append_author_with_retained_batch_preserves_frozen_retry(self):
        from unittest.mock import patch
        current=[NOW]
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:page(node(42)),clock=lambda:current[0])
            original=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"default_media":"none","accounts":[{"author_url":"https://x.com/fixture","include_thread":False}]}))
            with patch.object(Staging,"stage_steps",side_effect=CoreError("synthetic stalled intake")):
                failed=scheduler.poll(LOCAL_OWNER,original["id"])
            self.assertTrue(failed["pending_batch"],failed)
            frozen=db.execute("SELECT plan,work_id FROM connector_batches WHERE instance_id=?",(original["id"],)).fetchone()
            old_state=json.loads(scheduler._row(original["id"])["counts"])["author_schedule"]["https://x.com/fixture"]
            definition=failed["definition"]
            updated={**definition,"settings":{**definition["settings"],"accounts":[
                *definition["settings"]["accounts"],{"author_url":"https://x.com/second"}]}}
            added=scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(updated),expected_revision=failed["revision"])
            self.assertIsNone(added["pending_configuration"])
            self.assertEqual(len(added["authors"]),2)
            self.assertEqual(added["batch_digest"],failed["batch_digest"])
            self.assertEqual(tuple(db.execute("SELECT plan,work_id FROM connector_batches WHERE instance_id=?",
                (original["id"],)).fetchone()),tuple(frozen))
            row=scheduler._row(original["id"])
            self.assertEqual(json.loads(row["counts"])["author_schedule"]["https://x.com/fixture"],old_state)
            self.assertEqual(row["due_at"],added["authors"][1]["due_at"])
            # Simulate a crash after a pure addition was durably queued,
            # before the scheduler applied it, even while paused.
            definition=added["definition"]
            desired=ScheduleDefinition.model_validate({**definition,"settings":{**definition["settings"],"accounts":[
                *definition["settings"]["accounts"],{"author_url":"https://x.com/third"}]}})
            from docsrc.connectors.registry import validate
            normalized,_,_=validate(desired,scheduler.registry)
            accounting=json.loads(row["counts"])
            from docsrc.core import source_directory
            incoming=normalized.model_dump(mode="json")
            accounting["pending_configuration"]={"definition":source_directory.strip_definition(incoming),"revision":added["revision"]+1}
            with db:
                source_directory.register_definition(db,incoming)
                db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
                    (json.dumps(accounting),original["id"]))
            self.assertEqual(scheduler.run_due(LOCAL_OWNER),[])
            recovered=scheduler.list(LOCAL_OWNER)[0]
            self.assertIsNone(recovered["pending_configuration"])
            self.assertEqual(len(recovered["authors"]),3)
            self.assertEqual(recovered["batch_digest"],failed["batch_digest"])
            success=scheduler.poll(LOCAL_OWNER,original["id"])
            self.assertFalse(success["pending_batch"],success)
            self.assertEqual(success["counts"],{"replayed":0,"staged":1})
            self.assertEqual(len(success["authors"]),3)

    def test_pause_fences_lease_after_immediate_author_addition(self):
        from docsrc.connectors.scheduler import LeaseLost
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=lambda:NOW)
            original=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={
                "accounts":[{"author_url":"https://x.com/fixture"}]}))
            lease=scheduler._claim(LOCAL_OWNER,original["id"],original["revision"],author_key="https://x.com/fixture")
            definition=original["definition"]
            changed={**definition,"settings":{**definition["settings"],"accounts":[
                *definition["settings"]["accounts"],{"author_url":"https://x.com/second"}]}}
            added=scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(changed),expected_revision=original["revision"])
            self.assertIsNone(added["pending_configuration"])
            scheduler._fence(lease)
            paused=scheduler.control(LOCAL_OWNER,original["id"],added["revision"],enabled=False)
            self.assertIsNone(paused["lease_until"])
            self.assertEqual(len(paused["authors"]),2)
            with self.assertRaises(LeaseLost):scheduler._fence(lease)

    def test_add_and_edit_authors_during_poll(self):
        current=[NOW]
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:page(node(42,date=current[0]-timedelta(seconds=1))),
                                clock=lambda:current[0])
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,settings={
                "default_media":"none","accounts":[{"author_url":"https://x.com/Fixture","include_thread":False}]})
            original=scheduler.configure(LOCAL_OWNER,definition)
            steps=scheduler.poll_steps(LOCAL_OWNER,original["id"])
            io=next(steps)
            normalized=original["definition"]
            accounts=normalized["settings"]["accounts"]
            changed={**normalized,"settings":{**normalized["settings"],"page_gap_seconds":30,"backoff_initial_seconds":45,"accounts":[
                {**accounts[0],"policy":{"admission":"automatic","archive":"all"}},
                {"author_url":"https://x.com/second","media":"none","include_thread":False}]}}
            queued=scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(changed),expected_revision=original["revision"])
            self.assertEqual(len(queued["authors"]),1)
            self.assertEqual(queued["provider_schedule"]["page_gap_seconds"],DEFAULT_PAGE_GAP_SECONDS)
            self.assertEqual(queued["authors"][0]["effective_policy"]["admission"],"review")
            pending=queued["pending_configuration"]
            self.assertEqual(len(pending["definition"]["settings"]["accounts"]),2)
            from docsrc.core.io_steps import run_inline
            def remaining():
                # Resume the real suspended poll through subsequent
                # context/acquisition I/O using the ordinary driver.
                value=yield io
                while True:
                    try:
                        request=steps.send(value)
                    except StopIteration as completed:
                        return completed.value
                    value=yield request
            result=run_inline(remaining())
            self.assertIsNone(result["error_code"],result)
            self.assertEqual(result["counts"],{"replayed":0,"staged":1})
            self.assertIsNone(result["pending_configuration"])
            self.assertEqual(result["provider_schedule"]["page_gap_seconds"],30)
            self.assertEqual(result["provider_schedule"]["backoff_initial_seconds"],45)
            self.assertEqual(scheduler.poll(LOCAL_OWNER,original["id"])["deferred_until"],
                             (NOW+timedelta(seconds=30)).isoformat(timespec="microseconds"))
            self.assertEqual(result["revision"],pending["revision"])
            self.assertEqual(len(result["authors"]),2)
            self.assertEqual(result["authors"][0]["effective_policy"]["admission"],"automatic")
            self.assertIsNotNone(result["authors"][0]["last_completed_end"])
            self.assertIsNone(result["authors"][1]["last_completed_end"])

    def test_parent_changes_update_inheriting_author_policies_and_deadlines(self):
        from docsrc.core import admission_classifier as classifier
        from docsrc.core.admission_policy import ClassifierSettings,SourcePolicy,PolicyOverride
        from docsrc.connectors.twitter_schedule import stamp
        current=[NOW]
        first="https://x.com/inherited"
        fixed="https://x.com/fixed"
        next_id=[0]
        def get(url,*_):
            name=urlsplit(url).path.split("/")[-2]
            next_id[0]+=1
            return page(node(100+next_id[0],author=name,date=current[0]-timedelta(seconds=1)))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=get,clock=lambda:current[0])
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"adaptive_polling":False,"default_media":"none","accounts":[
                    {"author_url":first,"include_thread":False},
                    {"author_url":fixed,"include_thread":False,"media":"none","poll_interval_seconds":900,
                     "policy":{"admission":"review","archive":"all","delivery_enabled":False}}]})
            scheduler.configure(LOCAL_OWNER,definition)
            scheduler.poll(LOCAL_OWNER,"reference-twitter",author_url=first)
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            initial=scheduler.poll(LOCAL_OWNER,"reference-twitter",author_url=fixed)
            self.assertEqual(initial["authors"][0]["effective_policy"],
                {"admission":"review","archive":"all","delivery_enabled":True})
            # Collection edits affect subsequent discovery without changing
            # connector/author records or resetting either checkpoint.
            classifier.configure(lib,LOCAL_OWNER,"reference",0,ClassifierSettings(
                defaults=SourcePolicy(admission="automatic",archive="all",delivery_enabled=False)))
            after=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(after["revision"],initial["revision"])
            self.assertEqual(after["authors"][0]["effective_policy"],
                {"admission":"automatic","archive":"all","delivery_enabled":False})
            self.assertEqual(after["authors"][1]["effective_policy"],initial["authors"][1]["effective_policy"])
            definition=ScheduleDefinition.model_validate(after["definition"])
            changed=definition.model_copy(update={"policy":PolicyOverride(delivery_enabled=True),
                "settings":{**definition.settings,"max_interval_seconds":3600}})
            edited=scheduler.configure(LOCAL_OWNER,changed,expected_revision=after["revision"])
            self.assertEqual(edited["authors"][0]["effective_policy"],
                {"admission":"automatic","archive":"all","delivery_enabled":True})
            self.assertEqual(edited["authors"][1]["effective_policy"],initial["authors"][1]["effective_policy"])
            self.assertEqual(edited["authors"][0]["interval_seconds"],3600)
            self.assertEqual(edited["authors"][0]["due_at"],stamp(NOW+timedelta(hours=1)))
            self.assertEqual(edited["authors"][1]["due_at"],initial["authors"][1]["due_at"])
            self.assertEqual(edited["authors"][0]["last_completed_end"],initial["authors"][0]["last_completed_end"])
            changed=changed.model_copy(update={"settings":{**changed.settings,"max_interval_seconds":1200}})
            edited=scheduler.configure(LOCAL_OWNER,changed,expected_revision=edited["revision"])
            self.assertEqual(edited["authors"][0]["due_at"],stamp(NOW+timedelta(minutes=20)))
            self.assertEqual(edited["authors"][1]["due_at"],initial["authors"][1]["due_at"])
            self.assertIsNone(edited["definition"]["settings"]["accounts"][0]["policy"])
            current[0]+=timedelta(minutes=1)
            polled=scheduler.poll(LOCAL_OWNER,"reference-twitter",author_url=first)
            self.assertIsNone(polled["error_code"],polled)
            self.assertEqual(polled["counts"].get("saved"),1)
            self.assertEqual(polled["authors"][0]["acceptance"]["accepted"],1)
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            polled=scheduler.poll(LOCAL_OWNER,"reference-twitter",author_url=fixed)
            self.assertIsNone(polled["error_code"],polled)
            self.assertEqual(polled["counts"].get("staged"),1)
            self.assertEqual(polled["authors"][1]["acceptance"]["accepted"],0)

    def test_author_backfill_notes_and_adaptive_polling(self):
        from docsrc.core.commands import Conflict
        from docsrc.connectors.twitter_schedule import allocation,PollDemand,ProviderPacing
        from docsrc.connectors.twitter import DEFAULT_BACKOFF_INITIAL_SECONDS,DEFAULT_BACKOFF_MAX_SECONDS
        regular_budget=ProviderPacing(DEFAULT_PAGE_GAP_SECONDS,DEFAULT_BACKOFF_INITIAL_SECONDS,DEFAULT_BACKOFF_MAX_SECONDS).regular_budget
        current=[NOW-timedelta(hours=1)]
        calls=[]
        def get(url,*_):
            if "/statuses" not in url:
                return public_profile(url)
            name=urlsplit(url).path.split("/")[-2]
            calls.append(name)
            return page(*(node(n,author=name,date=NOW-timedelta(minutes=10)) for n in range(1,9))) if name=="busy" else page()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);owner=local_installation_actor(db)
            scheduler=Scheduler(lib,get=get,clock=lambda:current[0])
            definition=ScheduleDefinition(kind="twitter",settings={"accounts":[
                {"author_url":"https://x.com/busy","initial_mode":"from_now","media":"none","monitoring_reason":"Hardware"},
                {"author_url":"https://x.com/quiet","initial_mode":"from_now","media":"none"}]})
            created=scheduler.configure(owner,definition)
            self.assertTrue(created["definition"]["settings"]["adaptive_polling"])
            self.assertTrue(created["definition"]["settings"]["accounts"][0]["include_replies"])
            self.assertLess(created["authors"][0]["due_at"],created["authors"][1]["due_at"])
            with self.assertRaisesRegex(Conflict,"already has a twitter connector"):
                scheduler.configure(owner,definition)
            current[0]=NOW
            first=scheduler.poll(owner,"reference-twitter")
            # Eight posts per hour fill the default Standard target in an hour.
            self.assertEqual(first["authors"][0]["interval_seconds"],3600)
            self.assertEqual(first["authors"][0]["monitoring_reason"],"Hardware")
            self.assertGreater(first["authors"][0]["rate_per_day"],100)
            self.assertEqual(first["authors"][0]["last_completed_end"],NOW.isoformat(timespec="microseconds"))
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            second=scheduler.poll(owner,"reference-twitter")
            self.assertEqual(second["authors"][1]["interval_seconds"],14400)
            self.assertEqual(calls,["busy","quiet"])
            definition=ScheduleDefinition.model_validate(second["definition"])
            values=definition.settings
            updated=[{**values["accounts"][0],"monitoring_reason":"Updated hardware focus","enabled":False},
                     values["accounts"][1],
                     {"author_url":"https://x.com/new","initial_mode":"backfill","backfill_days":3,"media":"none",
                      "monitoring_reason":"AI testing"}]
            edited=scheduler.configure(owner,definition.model_copy(update={"settings":{**values,"accounts":updated}}),
                                       expected_revision=second["revision"])
            self.assertEqual(edited["authors"][0]["last_completed_end"],first["authors"][0]["last_completed_end"])
            self.assertEqual(edited["authors"][0]["monitoring_reason"],"Updated hardware focus")
            self.assertFalse(edited["authors"][0]["enabled"])
            self.assertIsNone(edited["authors"][2]["last_completed_end"])
            self.assertEqual(edited["authors"][2]["backfill_days"],3)
            self.assertEqual(edited["authors"][2]["monitoring_reason"],"AI testing")
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            result=scheduler.poll(owner,"reference-twitter")
            self.assertEqual(calls[-1],"new")
            self.assertTrue(result["authors"][2]["window_summary"]["initial_backfill"])
            self.assertEqual(result["authors"][2]["window_summary"]["begin"],
                             (NOW+timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS,days=-3)).isoformat(timespec="microseconds"))
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),8)
        rows=[PollDemand("watch",str(n),"standard",300,5400) for n in range(100)]
        plan=allocation(rows,regular_budget)
        self.assertGreater(min(plan.values()),300)
        self.assertLessEqual(sum(3600/value for value in plan.values()),regular_budget+0.01)

    def test_capacity_stretches_low_then_standard_using_request_cost(self):
        from docsrc.connectors.twitter_schedule import allocation,PollDemand

        high=PollDemand("watch","high","high",300,300,requests=2)
        standard=PollDemand("watch","standard","standard",600,1800,requests=2)
        low=PollDemand("watch","low","low",3600,10800,requests=3)
        fixed=PollDemand("watch","fixed","low",3600,3600)
        rows=[high,standard,low,fixed]
        ample=allocation(rows,40)
        self.assertEqual(ample,{row:row.desired for row in rows})
        low_first=allocation(rows,39)
        self.assertEqual(low_first[high],high.desired)
        self.assertEqual(low_first[standard],standard.desired)
        self.assertGreater(low_first[low],low.desired)
        standard_next=allocation(rows,32)
        self.assertEqual(standard_next[high],high.desired)
        self.assertEqual(standard_next[low],low.maximum)
        self.assertGreater(standard_next[standard],standard.desired)
        overloaded=allocation(rows,20)
        self.assertEqual(overloaded[standard],standard.maximum)
        self.assertEqual(overloaded[low],low.maximum)
        self.assertEqual(overloaded[high],high.desired)
        self.assertEqual(overloaded[fixed],fixed.desired)

    def test_shared_backoff_is_bounded_and_resets_on_any_valid_timeline(self):
        from urllib.error import HTTPError
        from docsrc.connectors.twitter_schedule import provider_health,stamp
        current=[NOW]
        recovered=[False]
        calls=[]
        def get(url,*_):
            handle=urlsplit(url).path.split("/")[-2]
            calls.append(handle)
            if recovered[0] and handle=="healthy":
                return page()
            # Malformed 200 responses are failures, not a reset of the streak.
            if handle=="healthy":
                return b"invalid timeline"
            raise HTTPError(url,500,"temporary provider error",None,None)
        with open_installation(self.state) as (i,db):
            create_collection(db,"finance",library=i.library)
            owner=local_installation_actor(db)
            scheduler=Scheduler(Library(i,db),get=get,clock=lambda:current[0])
            for collection,handle in [("reference","bad"),("finance","healthy")]:
                scheduler.configure(owner,ScheduleDefinition(collection=collection,kind="twitter",
                    initial_mode="backfill",backfill_days=1,settings={"accounts":[{"author_url":"https://x.com/"+handle}]}))
            for index,seconds in enumerate([DEFAULT_PAGE_GAP_SECONDS,30,60,120,240,300]):
                instance="reference-twitter" if index%2==0 else "finance-twitter"
                other="finance-twitter" if index%2==0 else "reference-twitter"
                result=scheduler.poll(owner,instance)
                self.assertIsNotNone(result["error_code"])
                deadline=stamp(current[0]+timedelta(seconds=seconds))
                self.assertEqual(result["provider_backoff_until"],deadline if index else None)
                before=len(calls)
                deferred=scheduler.poll(owner,other)
                self.assertEqual(deferred["deferred_until"],deadline)
                self.assertEqual(len(calls),before)
                current[0]+=timedelta(seconds=seconds)
            self.assertEqual(provider_health(db)["failures"],6)
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=get,clock=lambda:current[0])
            self.assertEqual(provider_health(db)["failures"],6)
            recovered[0]=True
            healthy=scheduler.poll(owner,"finance-twitter")
            self.assertIsNone(healthy["error_code"],healthy)
            self.assertIsNone(healthy["provider_backoff_until"])
            self.assertEqual(provider_health(db)["failures"],0)
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            failed=scheduler.poll(owner,"reference-twitter")
            self.assertIsNone(failed["provider_backoff_until"])
            self.assertGreater(failed["authors"][0]["failure_count"],1)

    def test_provider_pacing_configuration_bounds(self):
        from docsrc.connectors.twitter import TwitterSettings
        values={"accounts":[{"author_url":"https://x.com/fixture"}]}
        for key,value in {"min_interval_seconds":299,"max_interval_seconds":299,
                          "priority_interval_seconds":299,"priority_author_limit":-1,
                          "page_gap_seconds":9,"backoff_initial_seconds":14,"backoff_max_seconds":59}.items():
            with self.subTest(key=key),self.assertRaises(ValueError):
                TwitterSettings.model_validate({**values,key:value})
        for key,value in {"priority_interval_seconds":3601,"priority_author_limit":21,
                          "page_gap_seconds":301,"backoff_initial_seconds":301,"backoff_max_seconds":1801}.items():
            with self.subTest(key=key),self.assertRaises(ValueError):
                TwitterSettings.model_validate({**values,key:value})
        with self.assertRaisesRegex(ValueError,"initial provider backoff"):
            TwitterSettings.model_validate({**values,"backoff_initial_seconds":100,"backoff_max_seconds":60})
        with self.assertRaisesRegex(ValueError,"at most 0 priority"):
            TwitterSettings(accounts=[{"author_url":"https://x.com/fixture","priority":True}],priority_author_limit=0)

    def test_configured_priority_and_shared_pacing_apply_without_reset(self):
        from urllib.error import HTTPError
        from docsrc.connectors.twitter_schedule import stamp
        current=[NOW]
        calls=[]
        fail=[False]
        def get(url,*_):
            if "/statuses" not in url:
                return public_profile(url)
            calls.append(urlsplit(url).path.split("/")[-2])
            if fail[0]:
                raise HTTPError(url,500,"provider error",None,None)
            return page()
        with open_installation(self.state) as (i,db):
            create_collection(db,"finance",library=i.library)
            owner=local_installation_actor(db)
            scheduler=Scheduler(Library(i,db),get=get,clock=lambda:current[0])
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,settings={
                "priority_interval_seconds":420,"priority_author_limit":1,"page_gap_seconds":10,
                "backoff_initial_seconds":15,"backoff_max_seconds":60,
                "accounts":[{"author_url":"https://x.com/urgent","priority":True}]})
            created=scheduler.configure(owner,definition)
            self.assertEqual(created["authors"][0]["interval_seconds"],420)
            self.assertEqual(created["provider_schedule"]["page_budget_per_hour"],360)
            self.assertEqual(created["provider_schedule"]["regular_budget_per_hour"],288)
            first=scheduler.poll(owner,created["id"])
            self.assertEqual(first["authors"][0]["due_at"],stamp(NOW+timedelta(seconds=420)))
            self.assertEqual(scheduler.poll(owner,created["id"])["deferred_until"],stamp(NOW+timedelta(seconds=10)))
            raw=first["definition"]
            edited=scheduler.configure(owner,ScheduleDefinition.model_validate({**raw,"settings":{
                **raw["settings"],"priority_interval_seconds":300}}),expected_revision=first["revision"])
            self.assertEqual(edited["authors"][0]["interval_seconds"],300)
            self.assertEqual(edited["authors"][0]["due_at"],stamp(NOW+timedelta(seconds=300)))
            self.assertEqual(edited["authors"][0]["last_completed_end"],first["authors"][0]["last_completed_end"])
            # A paused second collection still permits manual polling and
            # participates in the installation-wide conservative limits.
            second=scheduler.configure(owner,ScheduleDefinition(collection="finance",kind="twitter",
                initial_mode="backfill",backfill_days=1,settings={"page_gap_seconds":30,"backoff_initial_seconds":45,
                    "backoff_max_seconds":120,"accounts":[{"author_url":"https://x.com/second"}]}))
            self.assertEqual(second["provider_schedule"]["page_budget_per_hour"],120)
            self.assertEqual(second["provider_schedule"]["regular_budget_per_hour"],96)
            self.assertEqual(second["provider_schedule"]["backoff_initial_seconds"],45)
            self.assertEqual(scheduler.poll(owner,second["id"])["deferred_until"],stamp(NOW+timedelta(seconds=30)))
            current[0]+=timedelta(seconds=30)
            fail[0]=True
            for index,delay in enumerate([30,45,90,120]):
                instance=second["id"] if index%2 else created["id"]
                result=scheduler.poll(owner,instance)
                self.assertEqual(result["error_code"],"http_500")
                deadline=stamp(current[0]+timedelta(seconds=delay))
                self.assertEqual(result["provider_backoff_until"],deadline if index else None)
                self.assertEqual(scheduler.poll(owner,created["id"])["deferred_until"],deadline)
                current[0]+=timedelta(seconds=delay)
            fail[0]=False
            self.assertIsNone(scheduler.poll(owner,second["id"])["provider_backoff_until"])
            self.assertEqual(calls,["urgent","urgent","second","urgent","second","second"])

    def test_priority_monitoring_first_and_bounded(self):
        from docsrc.connectors.twitter import TwitterSettings
        from docsrc.connectors.twitter_schedule import stamp
        current=[NOW]
        calls=[]
        def get(url,*_):
            if "/statuses" not in url:
                return public_profile(url)
            calls.append(urlsplit(url).path.split("/")[-2])
            return page()
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=get,clock=lambda:current[0])
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,settings={"accounts":[
                {"author_url":"https://x.com/ordinary"},
                {"author_url":"https://x.com/urgent","priority":True}]})
            created=scheduler.configure(LOCAL_OWNER,definition)
            self.assertEqual(created["authors"][0]["interval_seconds"],14400)
            self.assertEqual(created["authors"][1]["interval_seconds"],600)
            self.assertTrue(created["authors"][1]["priority"])
            enabled=scheduler.control(LOCAL_OWNER,created["id"],created["revision"],enabled=True)
            # Both accounts are due; urgent wins despite being listed second.
            first=scheduler.run_due(LOCAL_OWNER)[0]
            self.assertEqual(calls,["urgent"])
            self.assertEqual(first["authors"][1]["due_at"],stamp(NOW+timedelta(minutes=10)))
            self.assertEqual(scheduler.due(),[])
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            normal=scheduler.run_due(LOCAL_OWNER)[0]
            self.assertEqual(calls,["urgent","ordinary"])
            self.assertEqual(normal["authors"][0]["due_at"],stamp(current[0]+timedelta(hours=4)))
            raw=normal["definition"]
            edited=scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate({**raw,
                "settings":{**raw["settings"],"accounts":[{**a,"priority":not a["priority"]} for a in raw["settings"]["accounts"]]}}),
                expected_revision=normal["revision"])
            self.assertEqual(edited["authors"][0]["interval_seconds"],600)
            self.assertEqual(edited["authors"][1]["interval_seconds"],14400)
            self.assertEqual(edited["authors"][0]["last_completed_end"],normal["authors"][0]["last_completed_end"])
            with self.assertRaisesRegex(ValueError,"at most 5 priority"):
                TwitterSettings(accounts=[{"author_url":"https://x.com/author"+str(n),"priority":True} for n in range(6)])

    def test_author_failure_isolated_and_provider_cooldown_shared(self):
        from urllib.error import HTTPError
        current=[NOW]
        calls=[]
        def get(url,*_):
            if "/statuses" not in url:
                return public_profile(url)
            name=urlsplit(url).path.split("/")[-2]
            calls.append(name)
            if name=="bad":
                raise HTTPError(url,404,"not found",None,None)
            if name=="limited":
                raise HTTPError(url,429,"rate limit",{"Retry-After":"600"},None)
            return page(node(55,author=name))
        with open_installation(self.state) as (i,db):
            create_collection(db,"finance",library=i.library)
            lib=Library(i,db);owner=local_installation_actor(db)
            scheduler=Scheduler(lib,get=get,clock=lambda:current[0])
            first=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,settings={"accounts":[
                {"author_url":"https://x.com/bad"},{"author_url":"https://x.com/good","include_thread":False,"media":"none"}]})
            scheduler.configure(owner,first)
            with patch("docsrc.acquisition.tweet_timeline.time.sleep"):
                failed=scheduler.poll(owner,"reference-twitter")
                self.assertEqual(failed["authors"][0]["error_code"],"http_404")
                self.assertEqual(failed["last_poll_error"]["author_url"],"https://x.com/bad")
                self.assertEqual(failed["last_poll_error"]["detail"],"HTTP 404")
                buckets=failed["poll_activity"]["buckets"]
                self.assertEqual(sum(b["failed"] for b in buckets),2) # The explicit 404 retry is a second request.
                self.assertEqual(sum(b["poll_errors"] for b in buckets),1)
                errors=[e for b in buckets for e in b["errors"]]
                self.assertEqual({(e["scope"],e["author_key"],e["code"],e["count"]) for e in errors},
                                 {("request","bad","http_404",2),("poll","bad","http_404",1)})
                current[0]+=timedelta(seconds=150)
                repeated=scheduler.poll(owner,"reference-twitter",author_url="https://x.com/bad")
                self.assertIsNone(repeated["provider_backoff_until"])
                self.assertEqual(calls,["bad","bad","bad"])
                self.assertEqual(repeated["timeline_reliability"]["http_404"],3)
                retry=(datetime.fromisoformat(repeated["authors"][0]["due_at"])-current[0]).total_seconds()
                self.assertTrue(240<=retry<=288)
                current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
                healthy=scheduler.poll(owner,"reference-twitter",author_url="https://x.com/good")
                self.assertIsNone(healthy["provider_backoff_until"])
            self.assertEqual(healthy["authors"][0]["error_code"],"http_404")
            self.assertIsNone(healthy["authors"][1]["error_code"])
            self.assertEqual(healthy["last_poll_error"]["author_url"],"https://x.com/bad")
            self.assertEqual(healthy["last_poll_error"]["code"],"http_404")
            self.assertEqual(scheduler.list(owner)[0]["last_poll_error"],healthy["last_poll_error"])
            self.assertIsNone(healthy["provider_pause_until"])
            self.assertEqual(healthy["counts"]["staged"],1)
            good=healthy["authors"][1]
            self.assertNotIn("review_yield",good)
            self.assertEqual(good["intake_progress"],{"discovered":1,"settled":1,"pending":0})
            self.assertEqual(good["acceptance"],{"accepted":0,"discovered":1,"unattributed":0,"saved_only":0,"saved_and_forwarded":0,"forwarded_only":0,
                "discarded":0,"pending_review":1,"set_aside":0,"evicted":0,
                "by_post_type":{"post":{"accepted":0,"discovered":1},"reply":{"accepted":0,"discovered":0},"unknown":{"accepted":0,"discovered":0}}})
            self.assertEqual(healthy["acceptance"]["discovered"],1)
            self.assertIsNotNone(good["discovery"]["latest_published_at"])
            self.assertIsNotNone(good["discovery"]["last_new_at"])
            self.assertIsNotNone(good["coverage_lag_seconds"])
            self.assertGreaterEqual(sum(b["ok"] for b in healthy["poll_activity"]["buckets"]),1)
            from docsrc.core import transient
            staged=Staging(lib).list(owner)["items"][0]
            transient.review(lib,owner,"reference",staged["candidate_id"],staged["revision"],"forward-good")
            routed=scheduler.list(owner)[0]
            self.assertEqual(routed["acceptance"],{"accepted":1,"discovered":1,"unattributed":0,
                "saved_only":0,"saved_and_forwarded":0,"forwarded_only":1,
                "discarded":0,"pending_review":0,"set_aside":0,"evicted":0,
                "by_post_type":{"post":{"accepted":1,"discovered":1},"reply":{"accepted":0,"discovered":0},"unknown":{"accepted":0,"discovered":0}}})
            self.assertEqual(routed["authors"][1]["acceptance"],routed["acceptance"])
            self.assertEqual(routed["authors"][0]["acceptance"]["accepted"],0)
            second=ScheduleDefinition(collection="finance",kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/limited"}]})
            scheduler.configure(owner,second)
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            limited=scheduler.poll(owner,"finance-twitter")
            self.assertEqual(limited["error_code"],"rate_limited")
            cooldown=scheduler.poll(owner,"reference-twitter")
            self.assertEqual(cooldown["deferred_reason"],"provider_pacing")
            self.assertEqual(cooldown["poll_activity"],healthy["poll_activity"])
            self.assertEqual(cooldown["deferred_until"],(current[0]+timedelta(seconds=600)).isoformat(timespec="microseconds"))
            self.assertEqual(cooldown["provider_pause_until"],cooldown["deferred_until"])
            self.assertEqual(cooldown["last_poll_error"]["author_url"],"https://x.com/bad")
            self.assertNotIn("limited",json.dumps(cooldown["last_poll_error"]))
            self.assertEqual(calls[-1],"limited")
            current[0]+=timedelta(seconds=601)
            views={item["id"]:item for item in scheduler.list(owner)}
            self.assertIsNone(views["reference-twitter"]["provider_pause_until"])
            self.assertEqual(views["finance-twitter"]["last_poll_error"]["code"],"rate_limited")

    def test_malformed_priority_continuation_yields_to_due_healthy_author(self):
        from docsrc.connectors.twitter_schedule import stamp

        current=[NOW]
        calls=[]
        first_post=node(41,author="bad",date=NOW+timedelta(minutes=1))
        def get(url,*_):
            parsed=urlsplit(url)
            author=parsed.path.split("/")[-2]
            cursor=parse_qs(parsed.query).get("cursor",[None])[0]
            calls.append((author,cursor))
            if current[0]<NOW+timedelta(minutes=5):
                return page(node(40 if author=="bad" else 50,author=author))
            if author=="good":
                return page(node(51,author=author,date=NOW+timedelta(minutes=4)))
            if cursor=="stale":
                return b'{"code":200,"results":null}'
            if current[0]==NOW+timedelta(minutes=5):
                return page(first_post,bottom="stale")
            return page(first_post,node(42,author=author,date=NOW+timedelta(minutes=2)))

        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=get,clock=lambda:current[0])
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,settings={"min_interval_seconds":300,
                "accounts":[{"author_url":"https://x.com/good","poll_interval_seconds":300},
                            {"author_url":"https://x.com/bad","poll_interval_seconds":300,"priority":True}]})
            item=scheduler.configure(LOCAL_OWNER,definition)
            scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)

            def run_at(seconds):
                current[0]=NOW+timedelta(seconds=seconds)
                return scheduler.run_due(LOCAL_OWNER)

            self.assertEqual(run_at(0)[0]["counts"]["staged"],1)
            self.assertEqual(run_at(15)[0]["counts"]["staged"],1)
            opened=run_at(300)[0]["authors"][1]
            self.assertEqual(opened["coverage_lag_seconds"],300)
            failed=run_at(315)[0]
            self.assertEqual(failed["authors"][1]["error_code"],"invalid_or_incomplete_provider_result")
            self.assertEqual(failed["last_poll_error"]["detail"],"timeline results are not an array")
            self.assertIsNone(failed["provider_backoff_until"])
            self.assertEqual(run_at(329),[])
            healthy=run_at(330)[0]
            self.assertEqual(calls[-1],("good",None))
            self.assertEqual(healthy["authors"][0]["intake_totals"],{"staged":2})
            self.assertIsNone(healthy["provider_backoff_until"])

            self.assertEqual(run_at(360)[0]["authors"][1]["failure_count"],2)
            rewound=run_at(420)[0]
            self.assertIn("Pagination restarted",rewound["last_poll_error"]["detail"])
            bad=rewound["authors"][1]
            self.assertEqual(bad["last_completed_end"],opened["last_completed_end"])
            self.assertEqual((bad["window_begin"],bad["window_end"]),(opened["window_begin"],opened["window_end"]))
            recovered=run_at(540)[0]["authors"][1]
            self.assertEqual(recovered["last_completed_end"],opened["window_end"])
            self.assertEqual(recovered["coverage_lag_seconds"],240)
            self.assertEqual(recovered["intake_totals"],{"staged":3})
            self.assertIsNone(recovered["error_code"])
            caught_up=run_at(840)[0]["authors"][1]
            self.assertEqual(caught_up["coverage_lag_seconds"],0)
            self.assertEqual(caught_up["intake_totals"],recovered["intake_totals"])
            self.assertEqual(calls,[("bad",None),("good",None),("bad",None),("bad","stale"),
                                    ("good",None),("bad","stale"),("bad","stale"),("bad",None),("bad",None)])

    def test_initial_backfill_seeds_rate_and_author_totals_across_pages(self):
        current=[NOW]
        calls=[]
        def get(url,*_):
            handle=urlsplit(url).path.split("/")[-2]
            calls.append(handle)
            self.assertEqual(handle,"busy")
            second=parse_qs(urlsplit(url).query).get("cursor")==["older"]
            posts=[node(n,author=handle,date=NOW-timedelta(hours=12 if second else 1))
                   for n in range(31,61) if second] or [
                   node(n,author=handle,date=NOW-timedelta(hours=1)) for n in range(1,31)]
            return page(*posts,bottom=None if second else "older")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);owner=local_installation_actor(db)
            scheduler=Scheduler(lib,get=get,clock=lambda:current[0])
            initial=scheduler.configure(owner,ScheduleDefinition(kind="twitter",settings={"accounts":[
                {"author_url":"https://x.com/quiet","enabled":False},
                {"author_url":"https://x.com/busy","initial_mode":"backfill","backfill_days":1,"media":"none"}]}))
            initial=scheduler.control(owner,initial["id"],initial["revision"],enabled=True)
            first=scheduler.poll(owner,"reference-twitter",author_url="https://x.com/busy",
                                 expected_revision=initial["revision"],expected_generation=initial["generation"])
            self.assertEqual(first["authors"][1]["intake_totals"],{"staged":30})
            self.assertEqual(first["authors"][0]["intake_totals"],{})
            self.assertIsNone(first["authors"][1]["rate_per_day"])
            self.assertEqual(first["authors"][1]["window_summary"]["pages"],1)
            current[0]+=timedelta(hours=6)
            snapshot,=scheduler.list(owner)
            busy=snapshot["authors"][1]
            self.assertEqual(busy["live_status"],"initial_backfill")
            self.assertIsNone(busy["live_checked_at"])
            self.assertTrue(busy["discovery"]["latest_published_at"])
            self.assertEqual(busy["discovery"]["latest_origin"],"history")
            self.assertEqual(busy["overdue_seconds"],0)
            self.assertEqual(snapshot["poll_health"]["initial_backfills"],1)
            self.assertIsNone(snapshot["poll_health"]["live_checked_at"])
            self.assertEqual(snapshot["poll_health"]["on_schedule"],0)
            current[0]=NOW
            self.assertEqual(scheduler.poll(owner,"reference-twitter",author_url="https://x.com/quiet")["deferred_reason"],"provider_pacing")
            current[0]+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
            final=scheduler.poll(owner,"reference-twitter",author_url="https://x.com/busy")
            author=final["authors"][1]
            self.assertEqual(author["rate_per_day"],60)
            self.assertEqual(author["interval_seconds"],14400)
            self.assertEqual(author["batching"],{"capacity":30,"target_posts":12,"learned":True})
            self.assertEqual(author["window_summary"]["activity_count"],60)
            self.assertEqual(author["window_summary"]["pages"],2)
            self.assertEqual(author["window_summary"]["request_attempts"],2)
            capacity=final["provider_schedule"]
            self.assertEqual(capacity["target_requests_per_hour"],capacity["target_polls_per_hour"])
            self.assertEqual(author["intake_totals"],{"staged":60})
            self.assertEqual(final["removed_author_intake"],{})
            self.assertEqual(calls,["busy","busy"])
            self.assertEqual(db.execute("SELECT count(*) FROM stage_candidates WHERE state='inbox'").fetchone()[0],60)
        with open_installation(self.state) as (i,db):
            result=Scheduler(Library(i,db),clock=lambda:current[0]).list(local_installation_actor(db))[0]
            self.assertEqual(result["authors"][1]["intake_totals"],{"staged":60})
            self.assertEqual(result["authors"][1]["rate_per_day"],60)

    def test_long_backfill_covers_recent_and_older_pages_in_one_window(self):
        now=NOW
        definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=365,
            settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]})
        pages={
            None:page(node(42),bottom="older"),
            "older":page(node(41,date=NOW-timedelta(days=180)),node(40,date=NOW-timedelta(days=400))),
        }
        def get(url,*_):
            cursor=parse_qs(urlsplit(url).query).get("cursor",[None])[0]
            return pages[cursor]

        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=lambda:now,get=get)
            with self.assertRaisesRegex(ValueError,"outside the supported date range"):
                scheduler.configure(LOCAL_OWNER,definition.model_copy(update={"backfill_days":NOW.toordinal()}))
            scheduler.configure(LOCAL_OWNER,definition)
            first=scheduler.poll(LOCAL_OWNER,definition.id)
            author=first["authors"][0]
            self.assertEqual(first["counts"]["staged"],1)
            self.assertEqual(first["coverage"],"continuation")
            self.assertEqual(datetime.fromisoformat(author["window_begin"]),NOW-timedelta(days=365))
            self.assertEqual(datetime.fromisoformat(author["window_end"]),NOW)

        now+=timedelta(seconds=DEFAULT_PAGE_GAP_SECONDS)
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=lambda:now,get=get)
            final=scheduler.poll(LOCAL_OWNER,definition.id)
            self.assertEqual(final["coverage"],"provider_window")
            self.assertEqual(final["counts"]["staged"],1)
            self.assertEqual(final["authors"][0]["intake_totals"],{"staged":2})
            self.assertEqual(datetime.fromisoformat(final["authors"][0]["last_completed_end"]),NOW)

    def test_reply_preview_retains_exact_parent_without_admitting_ancestors(self):
        from docsrc.core.io_steps import run_inline
        parent=node(40,author="other",replying_to_status="39",replying_to="ancestor")
        focal=node(42,replying_to_status="40",replying_to="other")
        calls=[]
        def get(*args):
            calls.append(args)
            return page(focal,parent,node(39,author="ancestor"))
        discovery=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_replies=True,media="none",get=get)
        self.assertEqual(len(calls),1)
        self.assertEqual([x.identity.external_id for x in discovery.items],["42"])
        without=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_replies=True,
                           media="none",get=lambda *_:page(focal)).items[0]
        self.assertEqual(discovery.items[0].revision,without.revision)
        with open_installation(self.state) as (i,db):
            stage=Staging(Library(i,db))
            candidate=stage.stage(LOCAL_OWNER,IntakeRequest("reply","reference",AdmissionPolicy.STAGE,
                                 discovery.items[0].request))
            preview=stage.show(LOCAL_OWNER,candidate.candidate_id)["tweet_preview"]
            self.assertEqual(preview["text"],"Synthetic post 42")
            self.assertEqual(preview["reply_to"]["post"]["text"],"Synthetic post 40")
            self.assertNotIn("Synthetic post 39",json.dumps(preview))
            with patch("docsrc.acquisition.tweet_timeline.live_http",side_effect=AssertionError("no lookup needed")):
                result=run_inline(stage.reply_context_steps(LOCAL_OWNER,candidate.candidate_id,candidate.revision))
            self.assertTrue(result["retained"])
            self.assertEqual(result["post"]["handle"],"other")
            self.assertEqual(len(stage.list(LOCAL_OWNER)["items"]),1)

    def test_existing_reply_preview_fetches_only_parent_and_does_not_change_revision(self):
        from docsrc.core.io_steps import run_inline
        from docsrc.core.commands import Conflict
        focal=node(42,replying_to={"post":"40","screen_name":"other"})
        request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_replies=True,media="none",
                           get=lambda *_:page(focal)).items[0].request
        parent=node(40,author="other",replying_to_status="39",replying_to="ancestor")
        with open_installation(self.state) as (i,db):
            stage=Staging(Library(i,db))
            candidate=stage.stage(LOCAL_OWNER,IntakeRequest("reply","reference",AdmissionPolicy.STAGE,request))
            before=stage.show(LOCAL_OWNER,candidate.candidate_id)
            self.assertNotIn("post",before["tweet_preview"]["reply_to"])
            def response(url,**kwargs):
                self.assertEqual(url,"https://api.fxtwitter.com/i/status/40")
                self.assertEqual(kwargs["retries"],1)
                return json.dumps({"code":200,"tweet":parent}).encode()
            with patch("docsrc.acquisition.tweet_timeline.live_http",side_effect=response) as get:
                with self.assertRaises(CoreError):
                    run_inline(stage.reply_context_steps(Actor("denied",frozenset()),candidate.candidate_id,candidate.revision))
                with self.assertRaises(Conflict):
                    run_inline(stage.reply_context_steps(LOCAL_OWNER,candidate.candidate_id,candidate.revision+1))
                get.assert_not_called()
                result=run_inline(stage.reply_context_steps(LOCAL_OWNER,candidate.candidate_id,candidate.revision))
                get.assert_called_once()
            self.assertFalse(result["retained"])
            self.assertEqual(result["post"]["text"],"Synthetic post 40")
            self.assertNotIn("Synthetic post 39",json.dumps(result))
            self.assertEqual(stage.show(LOCAL_OWNER,candidate.candidate_id),before)
            for wrong in (node(41,author="other"),node(40,author="wrong")):
                with patch("docsrc.acquisition.tweet_timeline.live_http",return_value=json.dumps({"code":200,"tweet":wrong}).encode()):
                    result=run_inline(stage.reply_context_steps(LOCAL_OWNER,candidate.candidate_id,candidate.revision))
                    self.assertIsNone(result["post"])

    def test_reply_criteria_can_change_with_open_window_but_discovery_cannot(self):
        current=[NOW]
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db),get=lambda *_:page(node(42),bottom="older"),clock=lambda:current[0])
            status=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            first=scheduler.poll(LOCAL_OWNER,status["id"])
            self.assertEqual(first["coverage"],"continuation")
            author=first["authors"][0]
            self.assertTrue(author["window_begin"])
            definition=first["definition"]
            definition["settings"]["accounts"][0]["reply_criteria"]="normal"
            edited=scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(definition),expected_revision=first["revision"])
            changed=edited["authors"][0]
            self.assertEqual(changed["reply_mode"],"normal")
            for key in ("window_begin","window_end","page","last_completed_end"):
                self.assertEqual(changed[key],author[key])
            definition=edited["definition"]
            definition["settings"]["accounts"][0]["include_replies"]=False
            with self.assertRaisesRegex(ValueError,"open window"):
                scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(definition),expected_revision=edited["revision"])

    def test_new_reply_enriches_focal_only_reference_before_inference_and_staging(self):
        from docsrc.core import admission_classifier as classifier
        from docsrc.core.admission_policy import ClassifierSettings,SourcePolicy,Rubric
        from test_admission_classifier import result,assessment
        focal=node(42,text="Yes, I agree.",replying_to="other")
        resolved={**focal,"replying_to_status":"40"}
        parent=node(40,author="other",text="The economic model assumes a fixed discount rate.")
        # This item never exposes an exact parent ID. Classify the observed
        # focal text without attaching a guessed ancestor.
        missing=node(43,text="Observe",replying_to="missing")
        calls=[]
        def get(url,*_):
            path=urlsplit(url).path;calls.append(path)
            if path.endswith("/statuses"):return page(focal,missing)
            if path=="/i/status/42":value={"code":200,"tweet":resolved}
            elif path=="/i/status/40":value={"code":200,"tweet":parent}
            elif path=="/i/status/43":value={"code":200,"tweet":missing}
            else:raise AssertionError(path)
            return json.dumps(value).encode()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            classifier.configure(lib,LOCAL_OWNER,"reference",0,ClassifierSettings(enabled=True,allow_hosted=True,
                defaults=SourcePolicy(admission="review",archive="all_relevant",
                    classifier=Rubric(relevance_boundaries="Ignore unrelated personal updates"))))
            now=[NOW]
            scheduler=Scheduler(lib,get=get,clock=lambda:now[0])
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none",
                    "monitoring_reason":"Economic modelling",
                    "policy":{"classifier":{"relevance_boundaries":"Ignore empty replies"}}}]}))
            def judge(_model,_system,wire,*args,**kwargs):
                return result(*(assessment(item["slot"],relevance="irrelevant" if item["source"]["text"]=="Observe" else "relevant")
                                for item in wire["items"]))
            with patch.object(classifier,"infer",side_effect=judge) as infer:
                polled=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(polled["error_code"],polled)
                infer.assert_called_once()
                wire=infer.call_args.args[2]
                operator=next(iter(wire["operator_rubrics"].values()))
                self.assertEqual(operator["monitoring_reason"],"Economic modelling")
                self.assertNotIn("Economic modelling",operator["rubric"])
                self.assertIn("Ignore unrelated personal updates\n\nIgnore empty replies",operator["rubric"])
                evidence=wire["items"]
                self.assertEqual(len(evidence),2)
                verified=next(item for item in evidence if item["source"]["text"]=="Yes, I agree.")
                self.assertEqual(verified["reply_criteria"],"selective")
                self.assertEqual(verified["source"]["reply_context_status"],"verified")
                self.assertEqual(parent["text"],verified["source"]["reply_context"])
                self.assertNotIn(parent["text"],verified["source"]["text"])
                self.assertNotIn("tweet_preview",verified["source"])
                unavailable=next(item for item in evidence if item["source"]["text"]=="Observe")
                self.assertEqual(unavailable["source"]["reply_context_status"],"unavailable")
                self.assertNotIn("reply_context",unavailable["source"])
                self.assertNotIn("quoted_post",unavailable["source"])
                now[0]+=timedelta(seconds=15)
                scheduler.poll(LOCAL_OWNER,"reference-twitter")
                infer.assert_called_once()
            self.assertEqual(calls.count("/i/status/42"),1)
            self.assertEqual(calls.count("/i/status/40"),1)
            self.assertEqual(calls.count("/i/status/43"),1)
            self.assertNotIn("/2/thread/43",calls)
            items=Staging(lib).list(LOCAL_OWNER)["items"]
            self.assertEqual(len(items),2)
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["acceptance"]["by_post_type"]["reply"]["discovered"],2)
            previews={item["tweet_preview"]["url"].rsplit("/",1)[-1]:item for item in items}
            self.assertEqual(previews["42"]["tweet_preview"]["reply_to"]["post"]["text"],parent["text"])
            verdict=previews["43"]["classifications"][0]
            self.assertEqual(verdict["effective"]["relevance"]["label"],"irrelevant")
            self.assertEqual(verdict["outcome"],"review")  # explicit manual-review policy
            self.assertNotIn("post",previews["43"]["tweet_preview"].get("reply_to") or {})
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)

    def test_existing_handle_only_reply_resolves_exact_parent_before_approval(self):
        from docsrc.core.io_steps import run_inline
        focal=node(42,replying_to="other")
        parent=node(40,author="other")
        request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_replies=True,media="none",
                           get=lambda *_:page(focal)).items[0].request
        with open_installation(self.state) as (i,db):
            stage=Staging(Library(i,db))
            candidate=stage.stage(LOCAL_OWNER,IntakeRequest("handle-only","reference",AdmissionPolicy.STAGE,request))
            before=stage.show(LOCAL_OWNER,candidate.candidate_id)
            self.assertTrue(before["tweet_preview"]["is_reply"])
            self.assertNotIn("reply_to",before["tweet_preview"])
            def get(url,**_):
                if url.endswith("/42"):value={**focal,"replying_to_status":"40"}
                elif url.endswith("/40"):value=parent
                else:raise AssertionError(url)
                return json.dumps({"code":200,"tweet":value}).encode()
            with patch("docsrc.acquisition.tweet_timeline.live_http",side_effect=get) as transport:
                response=run_inline(stage.reply_context_steps(LOCAL_OWNER,candidate.candidate_id,candidate.revision))
                self.assertEqual(transport.call_count,2)
            self.assertEqual(response["post"]["text"],parent["text"])
            self.assertEqual(stage.show(LOCAL_OWNER,candidate.candidate_id),before)

    def test_timeline_save_without_downloads_and_already_prepared(self):
        from docsrc.core.commands import ReviewCommand
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);staging=Staging(lib)
            for sid,prepared in ((42,False),(43,True)):
                request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                    media="none",get=lambda *_:page(node(sid,media={"photos":[{"url":PHOTO}]}))).items[0].request
                candidate=staging.stage(LOCAL_OWNER,IntakeRequest(f"stage-{sid}","reference",AdmissionPolicy.STAGE,request))
                with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no additional downloads")) as transport:
                    if prepared:
                        candidate=staging.review(LOCAL_OWNER,ReviewCommand(f"acquire-{sid}",candidate.candidate_id,
                            candidate.revision,"acquire"))
                        self.assertEqual(staging.show(LOCAL_OWNER,candidate.candidate_id)["tweet_preview"]["text"],f"Synthetic post {sid}")
                    saved=staging.save_timeline(LOCAL_OWNER,f"save-{sid}",candidate.candidate_id,candidate.revision)
                    self.assertEqual(saved.status,"promoted")
                    self.assertEqual(staging.save_timeline(LOCAL_OWNER,f"save-{sid}",candidate.candidate_id,candidate.revision),saved)
                    self.assertEqual(staging.list(LOCAL_OWNER)["items"],[])
                    transport.assert_not_called()
            self.assertEqual(len(lib.list(LOCAL_OWNER)),2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_explicit_timeline_media_saves_and_replays(self):
        from docsrc.core.commands import ReviewCommand
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);staging=Staging(lib)
            for sid,initial,prepared,choice,expected_downloads in (
                    (80,"all",False,"none",0),(81,"none",False,"all",1),
                    (82,"all",True,"none",0),(83,"none",True,"all",1)):
                with self.subTest(sid=sid):
                    request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                        media=initial,get=lambda *_:page(node(sid,media={"photos":[{"url":PHOTO}]}))).items[0].request
                    candidate=staging.stage(LOCAL_OWNER,IntakeRequest(f"stage-{sid}","reference",AdmissionPolicy.STAGE,request))
                    with patch("docsrc.acquisition.tweet.live_http",return_value=IMAGE) as transport:
                        if prepared:
                            candidate=staging.review(LOCAL_OWNER,ReviewCommand(f"acquire-{sid}",candidate.candidate_id,candidate.revision,"acquire"))
                        transport.reset_mock()
                        saved=staging.save_timeline(LOCAL_OWNER,f"save-{sid}",candidate.candidate_id,candidate.revision,media=choice)
                        self.assertEqual(saved.status,"promoted")
                        self.assertEqual(transport.call_count,expected_downloads)
                        self.assertTrue(all(call.kwargs.get("media") for call in transport.call_args_list))
                        self.assertEqual(staging.save_timeline(LOCAL_OWNER,f"save-{sid}",candidate.candidate_id,candidate.revision,media=choice),saved)
                        with self.assertRaises(CoreError):
                            staging.save_timeline(LOCAL_OWNER,f"save-{sid}",candidate.candidate_id,candidate.revision,media="all" if choice=="none" else "none")
                    output=staging.show(LOCAL_OWNER,candidate.candidate_id)["outputs"][0]
                    artifacts=lib._artifacts(output["version_id"])
                    self.assertEqual(sum(a["role"]=="media" for a in artifacts),int(choice=="all"))
                    markdown=lib.read_markdown(LOCAL_OWNER,output["document_id"])
                    self.assertIn(f"Synthetic post {sid}".encode(),markdown)
                    if choice=="none":self.assertIn(b"Media not archived",markdown)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_frozen_staging_media_policy_and_authorization(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.acquisition.tweet_timeline.live_http",return_value=page(node(42))) as discovery,patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("staging cannot fetch thread")):
                with self.assertRaises(CoreError):
                    save_authors(lib,Actor("denied",frozenset()),"reference",("https://x.com/fixture",))
                discovery.assert_not_called()
                report=save_authors(lib,LOCAL_OWNER,"reference",("https://x.com/fixture",),
                    since=BEGIN.isoformat(),until=NOW.isoformat(),admission=AdmissionPolicy.STAGE,media="videos",video_max_bytes=1024)
                self.assertEqual(report["authors"][0]["items"][0]["status"],"staged")
                self.assertEqual(lib.list(LOCAL_OWNER),[])
                items=Staging(lib).list(LOCAL_OWNER)["items"]
                self.assertEqual(len(items),1)
                item=items[0]
                self.assertEqual(item["retrieval"],"unacquired")
                self.assertEqual(item["tweet_preview"]["text"],"Synthetic post 42")
                self.assertEqual(item["tweet_preview"]["handle"],"fixture")
                self.assertEqual(item["tweet_preview"]["url"],"https://x.com/fixture/status/42")
                detail=Staging(lib).show(LOCAL_OWNER,item["candidate_id"])
                self.assertEqual(detail["tweet_preview"],item["tweet_preview"])
                self.assertEqual(detail["revision"],item["revision"])

    def test_staged_image_previews_are_private_and_reused_for_save(self):
        from urllib.error import HTTPError
        from docsrc.core.commands import Conflict, ReviewCommand
        from docsrc.core.collection_transfer import _owned_files
        from docsrc.core.io_steps import run_inline
        from docsrc.core.transient import review_steps

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            staging=Staging(lib)
            for sid,prepared in ((84,False),(85,True)):
                request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,media="none",
                    get=lambda *_:page(node(sid,media={"photos":[{"url":PHOTO}]}))).items[0].request
                candidate=staging.stage(LOCAL_OWNER,IntakeRequest(f"stage-image-{sid}","reference",AdmissionPolicy.STAGE,request))
                if prepared:
                    candidate=staging.review(LOCAL_OWNER,ReviewCommand(f"acquire-image-{sid}",candidate.candidate_id,
                        candidate.revision,"acquire"))
                key=candidate.candidate_id
                before=staging.capacity(LOCAL_OWNER)["bytes"]
                with patch("docsrc.acquisition.tweet.live_http") as transport:
                    detail=staging.show(LOCAL_OWNER,key)
                    self.assertEqual(len(detail["images"]),1)
                    image=detail["images"][0]
                    self.assertFalse(image["ready"])
                    with self.assertRaises(CoreError):
                        staging.read_image(LOCAL_OWNER,key,candidate.revision,image["id"])
                    with self.assertRaises(Conflict):
                        run_inline(staging.load_image_steps(LOCAL_OWNER,key,candidate.revision+1,image["id"]))
                    with self.assertRaises(CoreError):
                        run_inline(staging.load_image_steps(Actor("denied",frozenset()),key,candidate.revision,image["id"]))
                    transport.assert_not_called()

                    # The sized URL may fail. Reuse the raw URL bytes with their exact provenance.
                    transport.side_effect=[HTTPError(PHOTO+"?name=medium",404,"missing",None,None),IMAGE]
                    for _ in range(2):
                        self.assertEqual(run_inline(staging.load_image_steps(
                            LOCAL_OWNER,key,candidate.revision,image["id"])),{"ready":True})
                    self.assertEqual([call.args[0] for call in transport.call_args_list],[PHOTO+"?name=medium",PHOTO])
                    self.assertEqual(staging.capacity(LOCAL_OWNER)["bytes"],before+len(IMAGE))
                    detail=staging.show(LOCAL_OWNER,key)
                    self.assertEqual(detail["revision"],candidate.revision)
                    self.assertTrue(detail["images"][0]["ready"])
                    self.assertEqual(staging.read_image(LOCAL_OWNER,key,candidate.revision,image["id"]),("image/jpeg",IMAGE))
                    cached=db.execute("""SELECT id FROM stage_payloads WHERE candidate_id=?
                        AND json_extract(plan,'$.kind')='preview_image'""",(key,)).fetchone()["id"]
                    files,_=_owned_files(db,"reference")
                    self.assertTrue(any(entry["path"].startswith("staging/"+cached+"/") for entry in files))

                    transport.reset_mock()
                    result=run_inline(review_steps(lib,LOCAL_OWNER,"reference",key,candidate.revision,
                        f"save-image-{sid}",disposition="archive_only",media="all"))
                    self.assertEqual(result["status"],"promoted")
                    transport.assert_not_called()
                output=staging.show(LOCAL_OWNER,key)["outputs"][0]
                artifacts=lib._artifacts(output["version_id"])
                image_asset=next(a for a in artifacts if a["role"]=="media")
                self.assertEqual(lib.read_artifact(LOCAL_OWNER,output["document_id"],output["version_id"],
                    "media",image_asset["name"]),IMAGE)
                self.assertFalse(db.execute("SELECT 1 FROM stage_payloads WHERE candidate_id=?",(key,)).fetchone())


    def test_save_infers_author_and_rejects_mismatched_flags_before_discovery(self):
        self.assertEqual(url_profile("https://x.com/Fixture"),"tweet-author")
        self.assertEqual(url_profile("https://twitter.com/fixture/"),"tweet-author")
        self.assertEqual(url_profile("https://x.com/fixture/status/42"),"tweet")
        self.assertEqual(url_profile("https://x.com/home"),"tweet")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.acquisition.tweet_timeline.live_http",return_value=page(node(42))) as discovery:
                for args in (
                    ["add","https://x.com/fixture/status/42","--max-pages","2"],
                    ["add","https://example.org/article","--media","none"],
                    ["add","https://x.com/fixture","https://x.com/fixture/status/42"],
                    ["add","https://x.com/fixture","--profile","tweet-author","--sections"],
                    ["add","https://x.com/fixture","--page-size","0"],
                    ["add","https://x.com/fixture","--bookmark","--since","2026-01-01"],
                ):
                    with self.subTest(args=args),self.assertRaises(ValueError):
                        execute(lib,parser().parse_args(args))
                discovery.assert_not_called()
                stdout=io.StringIO()
                with redirect_stdout(stdout):
                    self.assertEqual(execute(lib,parser().parse_args(
                        ["add","https://x.com/fixture","--bookmark"])),0)
                self.assertEqual(json.loads(stdout.getvalue())["status"],"saved")
                discovery.assert_not_called()
                stdout=io.StringIO()
                with redirect_stdout(stdout):
                    self.assertEqual(execute(lib,parser().parse_args([
                        "stage","https://x.com/fixture","--since",BEGIN.isoformat(),
                        "--until",NOW.isoformat(),"--tag","fixture","--focal-only","--media","none"])),0)
                self.assertEqual(json.loads(stdout.getvalue())["authors"][0]["items"][0]["status"],"staged")
                self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
                self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)
                discovery.assert_called_once()

    def test_remote_author_options_are_not_silently_ignored(self):
        from docsrc.remote_client import _submit_body
        for argv in (
            ["add","https://x.com/fixture"],
            ["add","https://x.com/fixture/status/42","--max-pages","2"],
        ):
            with self.assertRaises(CoreError):
                _submit_body(parser().parse_args(argv),{"collection":"reference"})
        _,_,body=_submit_body(parser().parse_args(
            ["add","https://x.com/fixture","--bookmark"]),{"collection":"reference"})
        self.assertEqual(json.loads(body)["items"][0]["capture_intent"],"bookmark")
