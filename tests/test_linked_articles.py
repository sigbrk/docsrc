"""End-to-end linked web intake using local synthetic tweet evidence."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from docsrc.acquisition.firefox_tweet import SuppliedTweet
from docsrc.acquisition.tweet import tweet
from docsrc.core.commands import LOCAL_OWNER, Conflict, IntakeRequest, ReviewCommand
from docsrc.core.deletion import delete, plan_delete
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.io_steps import run_inline
from docsrc.core.library import Library
from docsrc.core.linked_articles import links, manual_steps, references
from docsrc.core.models import AdmissionPolicy, DocumentIdentity
from docsrc.core.staging import Staging

ARTICLE="https://example.org/article"
SHORT="https://t.co/story"
HTML=b'<html><head><title>Local</title></head><body><article>Article evidence</article></body></html>'


class LinkedArticles(TestCase):
    def setUp(self):
        tmp=Path(self.enterContext(TemporaryDirectory()))
        initialize(tmp/"state",tmp/"notes")
        i,self.db=self.enterContext(open_installation(tmp/"state"))
        self.lib=Library(i,self.db)
        self.fetch=self.enterContext(patch("docsrc.acquisition.web.fetch",return_value=("text/html",HTML)))

    def post(self,sid,text,stage=False):
        item=SuppliedTweet(status_id=sid,handle="fixture",privacy="protected",attachments=[],
            published_at="2026-01-01T00:00:00Z",text=text)
        packet=tweet("https://x.com/fixture/status/"+sid,supplied=item,include_thread=False)
        return acquire(self.lib,LOCAL_OWNER,IntakeRequest("post-"+sid,"reference",
            AdmissionPolicy.STAGE if stage else AdmissionPolicy.AUTO_SAVE,packet))

    def download(self,id,revision,url):
        return run_inline(manual_steps(self.lib,LOCAL_OWNER,"reference",id,revision,url))

    def test_trust_only_extends_to_the_monitored_authors_own_text(self):
        import json
        from docsrc.core.linked_articles import monitored_links
        from docsrc.core.models import AcquisitionRequest, Artifact
        def request(text):
            data=json.dumps({"author":{"screen_name":"Fixture"},"text":text,
                             "quote":{"text":SHORT}}).encode()
            asset=Artifact("tweet_record","timeline-content.json","application/json",data)
            return AcquisitionRequest("https://x.com/Fixture/status/41","tweet",evidence=(asset,))
        author="https://x.com/fixture"
        self.assertEqual(monitored_links(request(ARTICLE),author),[ARTICLE])
        self.assertEqual(monitored_links(request(ARTICLE),"https://x.com/other"),[])
        self.assertEqual(monitored_links(request("RT @other: "+ARTICLE),author),[])

    def test_multiple_external_links_and_restrictions(self):
        text=("Read "+ARTICLE+". "+SHORT+"! "+ARTICLE+" https://x.com/test/status/10 "
              "https://pbs.twimg.com/media/x https://example.org/a.mp4 https://localhost/path "
              "https://example.org/login https://www.linkedin.com/in/writer https://example.org/secure?token=secret")
        self.assertEqual(links(text),[ARTICLE,SHORT])
        saved=self.post("41",text)
        with self.assertRaises(ValueError):
            self.download(saved.document_id,saved.version_id,"https://example.org/forged")
        with self.assertRaises(Conflict):
            self.download(saved.document_id,"0"*32,ARTICLE)
        self.fetch.assert_not_called()

    def test_canonical_reuse_backlinks_and_deletion(self):
        from docsrc.acquisition.network import Redirect
        first=self.post("41",SHORT)
        second=self.post("42",ARTICLE)
        self.fetch.side_effect=[Redirect(ARTICLE),("text/html",HTML)]
        target=self.download(first.document_id,first.version_id,SHORT)
        self.assertEqual(target,self.download(second.document_id,second.version_id,ARTICLE))
        self.assertEqual(target,self.download(first.document_id,first.version_id,SHORT))
        self.assertEqual(self.fetch.call_count,2)
        identity=DocumentIdentity("web",ARTICLE)
        def sources():
            return {item["source_id"] for item in references(self.lib,"reference",identity)["referenced_by"]}
        self.assertEqual(sources(),{first.document_id,second.document_id})
        for doc in [second.document_id,target["source_id"]]:
            plan=plan_delete(self.lib,LOCAL_OWNER,doc)
            delete(self.lib,LOCAL_OWNER,doc,plan["digest"])
            self.assertEqual(sources(),{first.document_id} if doc==second.document_id else set())
        self.assertIsNone(references(self.lib,"reference",DocumentIdentity("tweet_status","41"),SHORT)["articles"][0]["target"])
        self.assertIn(b"t\\.co/story",self.lib.read_markdown(LOCAL_OWNER,first.document_id))

    def test_redirect_does_not_fetch_excluded_target(self):
        from docsrc.acquisition.network import Redirect
        from docsrc.core.commands import CoreError
        source=self.post("41",SHORT)
        self.fetch.side_effect=Redirect("https://www.instagram.com/somebody")
        with self.assertRaises(CoreError):
            self.download(source.document_id,source.version_id,SHORT)
        self.fetch.assert_called_once()
        self.assertEqual(len(self.lib.list(LOCAL_OWNER)),1)

    def test_staging_promotion_updates_both_directions(self):
        source=self.post("41",ARTICLE,True)
        target=self.download(source.candidate_id,source.revision,ARTICLE)
        self.assertEqual(target["state"],"inbox")
        self.assertEqual(self.db.execute("SELECT reason FROM admission_decisions").fetchone()[0],"classifier_disabled")
        stage=Staging(self.lib)
        for key in [target["candidate_id"],source.candidate_id]:
            revision=stage.show(LOCAL_OWNER,key)["revision"]
            stage.review(LOCAL_OWNER,ReviewCommand("approve-"+key,key,revision,"promote"))
        ref=references(self.lib,"reference",DocumentIdentity("web",ARTICLE))["referenced_by"][0]
        self.assertIn("source_id",ref)
        self.assertIn("source_id",references(self.lib,"reference",DocumentIdentity("tweet_status","41"),ARTICLE)["articles"][0]["target"])
