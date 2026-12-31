import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from docsrc.core.commands import LOCAL_OWNER, ReviewCommand
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.staging import Staging
from docsrc.server.capture import submit, capture_status, capture_lookup, CaptureConflict

PHOTO = "https://pbs.twimg.com/media/photo.jpg"
VIDEO = "https://video.twimg.com/ext_tw_video/24/pu/vid/320x240/test.mp4"
JPEG = b"\xff\xd8\xfffixture"
MP4 = b"\x00\x00\x00\x18ftypisomfixture"


class FirefoxTweetTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.notes = root/"notes"
        initialize(root/"state", self.notes)
        installation, self.db = self.enterContext(open_installation(root/"state"))
        self.lib = Library(installation, self.db)
        self.post = dict(status_id="42", handle="fixture", display_name="Test Writer",
                         published_at="2025-01-01T12:00:00Z", text="Unique focal words", privacy="protected",
                         attachments=[dict(status_id="42", kind="photo", url=PHOTO, alt="Example"),
                                      dict(status_id="42", kind="video", url=VIDEO)])
        self.item = dict(item_id="1", locator="https://x.com/fixture/status/42", profile_hint="tweet",
                         observed_at="2025-01-02T12:00:00Z", capture_intent="page", acquisition_policy="none",
                         supplied_tweet=self.post, download_attachments=True)
        self.enterContext(patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("provider request")))

    def send(self):
        self.cid = str(uuid4())
        self.raw = json.dumps(dict(schema_version=2, capture_id=self.cid, source_channel="firefox",
                              requested_destination="reference", sensitivity="restricted", items=[self.item])).encode()
        return submit(self.lib, LOCAL_OWNER, self.raw)["items"][0]

    def test_snapshot_is_not_native(self):
        del self.item["supplied_tweet"], self.item["download_attachments"]
        self.item["snapshot"]=dict(scope="visible_post",format="text",content="Post",extractor="dom",extractor_version="1")
        self.send()
        self.assertEqual(self.lib.list(LOCAL_OWNER)[0]["metadata"]["title"],"Post")
        self.assertEqual(self.db.execute("select namespace from documents").fetchone()[0],"browser_snapshot")
        self.assertFalse(capture_lookup(self.lib, LOCAL_OWNER,"reference",self.item["locator"])["tweet_saved"])

    def test_stage_media_only(self):
        self.post["text"]=""
        from docsrc.core.delivery import create_subscription
        create_subscription(self.lib,LOCAL_OWNER,"reference","before","from_now")
        self.item["handling_intent"]="stage"
        with patch("docsrc.acquisition.tweet_fetch.fetch",side_effect=[JPEG,MP4]) as fetch:
            self.assertEqual(self.send()["reference_state"],"staged")
            row=self.db.execute("select * from stage_candidates").fetchone()
            Staging(self.lib).review(LOCAL_OWNER,ReviewCommand("approve",row["id"],row["revision"],"promote"))
            self.assertEqual([c.args[0] for c in fetch.call_args_list],[PHOTO+"?name=medium",VIDEO])
        receipt=capture_status(self.lib,LOCAL_OWNER,self.cid,"reference")["items"][0]
        self.assertEqual(receipt["tweet_status_id"],"42")
        self.assertEqual(self.db.execute("select count(*) from admission_delivery_blocks").fetchone()[0],1)
        create_subscription(self.lib,LOCAL_OWNER,"reference","after","current")
        self.assertEqual(self.db.execute("select count(*) from consumer_deliveries").fetchone()[0],0)
        self.assertEqual(receipt["missing_attachments"],[])
        self.assertEqual(tuple(self.db.execute("select namespace,external_id from documents").fetchone()),("tweet_status","42"))
        note=next(self.notes.rglob("tweets/posts/*.md"))
        self.assertIn("fixture",note.read_text())
        self.assertEqual(note.read_text().count("![["),2)
        self.assertEqual({p.read_bytes() for p in self.notes.rglob("tweets/assets/*") if p.is_file()},{JPEG,MP4})

    def test_supplied_parent_chain(self):
        self.post["attachments"]=[]
        self.post["parents"]=[dict(status_id=str(i),handle=handle,text=text,
            published_at="2025-01-01T00:00:00Z",attachments=[]) for i,handle,text in
            [(40,"first","Conversation root"),(41,"second","Intermediate reply")]]
        with patch("docsrc.acquisition.tweet_fetch.fetch") as fetch:
            result = self.send()
            self.assertEqual(result["tweet_status_id"],"42")
            fetch.assert_not_called()
        artifact=self.db.execute("select path from artifacts where role='provenance' and name='observation.json'").fetchone()
        record=json.loads(self.lib._path(artifact["path"]).read_bytes())
        self.assertEqual(record["thread"]["focal_id"],"42")
        self.assertEqual([(p["id"],p["reply_to"]) for p in record["thread"]["posts"]],
                         [("40",None),("41","40"),("42","41")])
        note=next(self.notes.rglob("tweets/posts/*.md")).read_text()
        self.assertEqual(self.lib.list(LOCAL_OWNER)[0]["metadata"]["title"],"Unique focal words")
        note=note.split("\n---\n\n",1)[1]
        self.assertLess(note.index("Conversation root"),note.index("Intermediate reply"))
        self.assertLess(note.index("Intermediate reply"),note.index("Unique focal words"))
        self.assertIn("second",note)
        self.assertEqual(tuple(self.db.execute("select namespace,external_id from documents").fetchone()),("tweet_status","42"))

    def test_supplied_self_replies(self):
        self.post["attachments"]=[]
        reply=dict(status_id="43",handle="fixture",text="Next installment",
                   published_at="2025-01-01T13:00:00Z",attachments=[dict(status_id="43",kind="photo",url=PHOTO)])
        self.post["replies"]=[reply]
        with patch("docsrc.acquisition.tweet_fetch.fetch",return_value=JPEG) as fetch:
            self.assertEqual(self.send()["missing_attachments"],[])
            fetch.assert_called_once()
        note=next(self.notes.rglob("tweets/posts/*.md")).read_text()
        note=note.split("\n---\n\n",1)[1]
        self.assertLess(note.index("Unique focal words"),note.index("Next installment"))
        self.assertIn("![[",note)

    def test_supplied_quote_is_attributed_and_media_scoped(self):
        self.post["attachments"]=[]
        self.post["quote"]=dict(status_id="31",handle="quoted",text="Quoted text",
            published_at="2025-01-01T00:00:00Z",attachments=[dict(status_id="31",kind="photo",url=PHOTO)])
        with patch("docsrc.acquisition.tweet_fetch.fetch",return_value=JPEG) as fetch:
            self.assertEqual(self.send()["missing_attachments"],[])
            fetch.assert_called_once()
        note=next(self.notes.rglob("tweets/posts/*.md")).read_text()
        self.assertIn("Quoting @quoted",note)
        self.assertIn("> Quoted text",note)
        self.assertIn("> ![[",note)

    def quote_chains(self):
        records=self.db.execute("select path from artifacts where role='provenance' and name='observation.json'")
        return [json.loads(self.lib._path(row["path"]).read_bytes()).get("quote_chains") for row in records]

    def test_nested_quote_provenance_without_thread(self):
        self.post["attachments"]=[]
        self.post["quote"]=dict(status_id="31",handle="outer",text="Outer…")
        self.post["nested_quotes"]=[dict(status_id="21",handle="inner",text="Inner…",
            published_at="2025-01-01T00:00:00Z",attachments=[dict(status_id="21",kind="photo",url=PHOTO)])]
        with patch("docsrc.acquisition.tweet_fetch.fetch",return_value=JPEG) as fetch:
            self.assertEqual(self.send()["tweet_status_id"],"42")
            fetch.assert_called_once()
        self.assertEqual(self.quote_chains(),[{"42":["31","21"]}])
        note=next(self.notes.rglob("tweets/posts/*.md")).read_text()
        self.assertIn("Quoting @outer [source](https://x.com/i/web/status/31)",note)
        self.assertIn("Quoting @inner [source](https://x.com/i/web/status/21)",note)
        self.assertIn("> > [!quote] Quoting @inner",note)
        self.assertIn("> > Inner…",note)
        self.assertIn("> > ![[",note)

    def test_resave_adds_quote_chain_to_existing_item(self):
        self.post["attachments"]=[]
        self.send()
        original=self.db.execute("select id from documents").fetchone()[0]
        self.item["reprocess"]=True
        self.post["quote"]=dict(handle="outer",text="Excerpt")
        self.post["nested_quotes"]=[dict(handle="inner",text="Older",status_id="19")]
        self.send()
        self.assertEqual(self.db.execute("select id from documents").fetchone()[0],original)
        self.assertEqual(self.db.execute("select count(*) from documents").fetchone()[0],1)
        self.assertEqual(self.db.execute("select count(*) from versions").fetchone()[0],2)
        self.assertIn(b"Quoting @inner [source](https://x.com/i/web/status/19)",self.lib.read_markdown(LOCAL_OWNER,original))
        self.assertIn({"42":[None,"19"]},self.quote_chains())

    def test_invalid_quote_chains(self):
        quote=dict(handle="writer",text="excerpt",status_id="31")
        for first,rest in [(None,[quote]),(quote,[quote]),(quote,[dict(quote,status_id="32")]),
                           (quote,[dict(handle="other",text="text")]*12)]:
            self.post.update(quote=first,nested_quotes=rest)
            with self.assertRaises(ValueError):
                self.send()
        self.assertEqual(self.db.execute("select count(*) from documents").fetchone()[0],0)

    def test_invalid_thread_evidence(self):
        reply=dict(status_id="43",handle="fixture",text="Next installment",
                   published_at="2025-01-01T13:00:00Z",attachments=[])
        for bad in [[dict(reply,handle="commenter")],[reply,reply],[dict(reply,status_id="41")],
                    [dict(reply,attachments=self.post["attachments"])],[dict(reply,published_at="2030-01-01T00:00:00Z")]]:
            self.post["replies"]=bad
            with self.assertRaises(ValueError):
                self.send()
        self.assertEqual(self.db.execute("select count(*) from documents").fetchone()[0],0)

    def test_partial_retry(self):
        self.post["attachments"][1].pop("url")
        with patch("docsrc.acquisition.tweet_fetch.fetch",return_value=MP4):
            result=self.send()
            self.assertEqual(result["missing_attachments"],["photo","video"])
            self.assertEqual(result["reference_state"],"partially_saved")
        note=next(self.notes.rglob("tweets/posts/*.md"))
        self.assertNotIn("twimg",note.read_text())
        self.post["attachments"][1]["url"]=VIDEO
        self.item["reprocess"]=True
        with patch("docsrc.acquisition.tweet_fetch.fetch",side_effect=[JPEG,MP4]):
            self.assertEqual(self.send()["missing_attachments"],[])
            submit(self.lib,LOCAL_OWNER,self.raw)
        self.assertEqual(self.db.execute("select count(*) from documents").fetchone()[0],1)
        self.assertEqual(self.db.execute("select count(*) from versions").fetchone()[0],2)

    def test_invalid_ownership_and_urls(self):
        with patch("docsrc.acquisition.tweet_fetch.fetch") as fetch:
            for url in ("https://pbs.twimg.com/avatar/a","https://u@pbs.twimg.com/media/a",
                        "https://pbs.twimg.com.evil.test/media/a","http://pbs.twimg.com/media/a", "blob:test",PHOTO+"?token=private",
                        "https://video.twimg.com/ext_tw_video/not-media.mp4"):
                self.post["attachments"][0]["url"]=url
                with self.assertRaises(ValueError): self.send()
            self.post["attachments"][0].update(url=PHOTO,status_id="43")
            with self.assertRaises(ValueError): self.send()
            fetch.assert_not_called()

    def test_text_search_and_timeline_reconciliation(self):
        from docsrc.core.author_views import refresh
        from docsrc.core.catalog import Catalog
        from docsrc.core.commands import IntakeRequest
        from docsrc.core.intake import acquire
        from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact
        self.post["attachments"]=[]
        with patch("docsrc.acquisition.tweet_fetch.fetch") as fetch:
            self.assertEqual(self.send()["tweet_status_id"],"42")
            fetch.assert_not_called()
        evidence=self.db.execute("select * from observation_artifacts where role='capture_observation'").fetchone()
        observed=json.loads(self.lib._path(evidence["path"]).read_bytes())
        self.assertEqual(observed["sensitivity"],"restricted")
        self.assertEqual(observed["supplied_tweet"]["handle"],"fixture")
        self.assertEqual(self.db.execute("select producer from observations").fetchone()[0],"firefox-tweet")
        result=Catalog(self.lib).search(LOCAL_OWNER,query="Unique focal words")
        self.assertEqual(result["total"],1)
        refresh(self.lib,"reference",enable=True)
        year=next(self.notes.rglob("2025.md"))
        self.assertIn("[[",year.read_text())
        self.assertIn("Unique focal words",year.read_text())
        with self.assertRaises(CaptureConflict): self.send()
        self.item["reprocess"]=True
        self.assertTrue(self.send()["already_saved"])
        url=self.item["locator"]
        node=dict(id="42",url=url,text=self.post["text"],created_at=self.post["published_at"],
                  author=dict(screen_name="fixture",name="Test Writer"),quote=dict(id="28",text="Verified quote",quote=dict(id="17",text="Public nested quote")))
        record=Artifact("tweet_record","timeline-content.json","application/json",json.dumps(node).encode())
        saved=acquire(self.lib,LOCAL_OWNER,IntakeRequest("timeline","reference",AdmissionPolicy.AUTO_SAVE,
            AcquisitionRequest(url,profile="tweet",tweet_thread=False,evidence=(record,))))
        self.assertEqual(saved.document_id,result["items"][0]["document_id"])
        with self.assertRaises(CaptureConflict): self.send()
        self.assertIn({"42":["28","17"]},self.quote_chains())
        self.assertIn(b"Verified quote",self.lib.read_markdown(LOCAL_OWNER,saved.document_id))

    def test_authorization_and_empty_media(self):
        self.item["download_attachments"]=False
        with patch("docsrc.acquisition.tweet_fetch.fetch") as fetch:
            result=self.send()
            self.assertEqual(result["missing_attachments"],["photo","video"])
            self.assertEqual(result["reference_state"],"partially_saved")
            self.item["reprocess"]=True
            self.post["text"]=""
            with self.assertRaises(CaptureConflict): self.send()
            self.item["acquisition_policy"]="server_if_allowed"
            with self.assertRaises(ValueError): self.send()
            fetch.assert_not_called()

    def test_redirect_and_file_limit(self):
        from docsrc.acquisition.network import Redirect
        from docsrc.acquisition.tweet import tweet
        from docsrc.acquisition.firefox_tweet import SuppliedTweet
        self.post["attachments"]=self.post["attachments"][:1]
        post=SuppliedTweet.model_validate(self.post)
        for response in [Redirect("https://pbs.twimg.com/media/other"),JPEG]:
            def fetch(url, limit, host, **kwargs):
                self.assertEqual(limit,3)
                self.assertEqual(host,"pbs.twimg.com")
                if isinstance(response,Exception):raise response
                return response
            with patch("docsrc.acquisition.tweet_fetch.fetch",side_effect=fetch) as http:
                packet=tweet(self.item["locator"],supplied=post,include_thread=False,image_max_bytes=3)
                self.assertEqual([c.args[0] for c in http.call_args_list],[PHOTO+"?name=medium",PHOTO])
                self.assertIn(b"Missing attachments (1)",packet.markdown)
                self.assertNotIn(b"twimg",packet.markdown)

    def test_ordered_photos_and_author_conflict(self):
        self.post["attachments"][1]=dict(kind="photo",url="https://pbs.twimg.com/media/another?format=jpg&name=small",status_id="42")
        with patch("docsrc.acquisition.tweet_fetch.fetch",side_effect=[JPEG,JPEG+b"2"]) as fetch:
            self.assertEqual(self.send()["missing_attachments"],[])
            self.assertEqual([c.args[0] for c in fetch.call_args_list],[PHOTO+"?name=medium",
                             "https://pbs.twimg.com/media/another?format=jpg&name=medium"])
        self.item.update(reprocess=True,locator="https://x.com/another/status/42")
        with self.assertRaises(ValueError): self.send()
        self.post.update(handle="another",attachments=[])
        with self.assertRaises(CaptureConflict): self.send()

    def test_isolation_and_authorization(self):
        from docsrc.core.collections import create_collection, local_collection_actor
        from docsrc.server.auth import AuthorizationError
        self.post["attachments"]=[]
        self.send()
        create_collection(self.db,"second",library=self.notes)
        second=local_collection_actor(self.db,"second")
        other=json.loads(self.raw)
        other["requested_destination"]="second"
        other["items"][0]["supplied_tweet"]["text"]="Other collection"
        raw=json.dumps(other).encode()
        with self.assertRaises(AuthorizationError):
            submit(self.lib,LOCAL_OWNER,raw)
        self.assertEqual(submit(self.lib,second,raw)["items"][0]["tweet_status_id"],"42")
        self.assertEqual({tuple(row) for row in self.db.execute("select collection,external_id from documents")},
                         {("reference","42"),("second","42")})
        self.assertEqual(self.db.execute("select count(*) from admission_delivery_blocks").fetchone()[0],2)
