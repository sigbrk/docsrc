"""Caption-only X media acquisition; synthetic exact provider identities."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from docsrc.acquisition.tweet_captions import retrieve
from docsrc.acquisition.dispatch import request_fingerprint, validate_request
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, sha256
from docsrc.core.prepared import encode_request
from docsrc.server.capture import capabilities, submit
from test_transcript_acquisition import VTT

STATUS="1234567890123456789"
MEDIA="1234567890123456788"
URL="https://x.com/fixture/status/"+STATUS


class XCaptionTest(unittest.TestCase):
    def fixture(self):
        return {"id":STATUS,"media":{"all":[{"type":"photo"},{"type":"video","id":"7_"+MEDIA}]},
                "quote":{"id":"9876","media":{"all":[{"type":"video","id":"8765"}]}}}

    def test_verified_focal_caption_only(self):
        calls=[]
        def run(argv,**kwargs):
            calls.append(argv)
            self.assertEqual(argv[-1],f"https://x.com/i/web/status/{STATUS}/video/2")
            self.assertIn("--skip-download",argv)
            self.assertNotIn("-x",argv)
            if "--dump-single-json" in argv:
                return json.dumps({"id":MEDIA,"display_id":STATUS,"extractor_key":"Twitter","subtitles":{"en":[]}}).encode()
            self.assertIn("--write-subs",argv)
            Path(kwargs["cwd"],MEDIA+".en.vtt").write_bytes(VTT)
            return b""
        with patch("docsrc.acquisition.tweet_captions.require"):
            text,assets=retrieve(self.fixture(),URL,"en",runner=run)
        self.assertIn("We will begin",text)
        self.assertEqual(assets[0].data,VTT)
        self.assertEqual(json.loads(assets[-1].data)["outcomes"][0]["status"],"retrieved")
        self.assertEqual(len(calls),2)

    def test_no_caption_wrong_identity_and_unverified_media(self):
        for identity,tracks,expected in [(MEDIA,{},"no_matching_caption"),("99",{"en":[]},"caption_retrieval_failed")]:
            def run(argv,**kwargs):
                self.assertIn("--dump-single-json",argv)
                return json.dumps({"id":identity,"display_id":STATUS,"extractor_key":"Twitter","subtitles":tracks}).encode()
            with patch("docsrc.acquisition.tweet_captions.require"):
                text,assets=retrieve(self.fixture(),URL,"en",runner=run)
            self.assertIn("unavailable",text)
            self.assertEqual(json.loads(assets[-1].data)["outcomes"][0]["status"],expected)
        focal=self.fixture()
        focal["media"]["all"][1].pop("id")
        text,assets=retrieve(focal,URL,"en",runner=lambda *a,**k:self.fail("unverified request"))
        self.assertEqual(json.loads(assets[-1].data)["outcomes"][0]["status"],"unverified_media_identity")

    def test_opt_in_binding_and_legacy_request(self):
        old=AcquisitionRequest(locator=URL,profile="tweet")
        new=AcquisitionRequest(locator=URL,profile="tweet",tweet_caption_language="en")
        self.assertNotIn("tweet_caption_language",encode_request(old)[0])
        self.assertEqual(encode_request(new)[0]["tweet_caption_language"],"en")
        self.assertNotEqual(request_fingerprint(old,validate_request(old)),request_fingerprint(new,validate_request(new)))

    def test_firefox_capture_saves_focal_video_captions(self):
        item={"item_id":"1","kind":"web_capture","locator":URL,"profile_hint":"tweet",
              "capture_intent":"link_only","acquisition_policy":"server_if_allowed",
              "tweet_caption_language":"en","metadata":{"status_id":STATUS,"tweet_media":"none"}}
        body={"schema_version":2,"capture_id":str(uuid4()),"source_channel":"firefox",
              "sensitivity":"public","items":[item]}
        focal={**self.fixture(),"url":URL,"text":"Fixture post","author":{"screen_name":"fixture"},"lang":"en"}
        focal.pop("quote")
        post=json.dumps({"code":200,"status":focal,"thread":[focal]}).encode()

        def runner(argv,**kwargs):
            self.assertIn("--skip-download",argv)
            self.assertEqual(argv[-1],f"https://x.com/i/web/status/{STATUS}/video/2")
            if "--dump-single-json" in argv:
                return json.dumps({"id":MEDIA,"display_id":STATUS,"extractor_key":"Twitter","subtitles":{"en":[]}}).encode()
            self.assertIn("--write-subs",argv)
            Path(kwargs["cwd"],MEDIA+".en.vtt").write_bytes(VTT)
            return b""

        with TemporaryDirectory() as folder:
            state=Path(folder)/"state"
            initialize(state,Path(folder)/"notes")
            with open_installation(state) as (installation,db):
                library=Library(installation,db)
                with patch("docsrc.server.capture.shutil.which",return_value=None):
                    self.assertFalse(capabilities(LOCAL_OWNER,capture_only=True)["tweet_captions"])
                with patch("docsrc.server.capture.shutil.which",return_value="/fixture/yt-dlp"):
                    self.assertTrue(capabilities(LOCAL_OWNER,capture_only=True)["tweet_captions"])
                with self.assertRaisesRegex(ValueError,"individual public X post"):
                    submit(library,LOCAL_OWNER,json.dumps({**body,"sensitivity":"restricted"}).encode())
                with self.assertRaisesRegex(ValueError,"individual public X post"):
                    submit(library,LOCAL_OWNER,json.dumps({**body,"items":[
                        {**item,"acquisition_policy":"none","capture_intent":"bookmark"}]}).encode())
                with (patch("docsrc.acquisition.tweet.live_http",return_value=post),
                      patch("docsrc.acquisition.tweet_captions.require"),
                      patch("docsrc.acquisition.tweet_captions.retrieve",
                            side_effect=lambda *args:retrieve(*args,runner=runner)) as captions):
                    receipt=submit(library,LOCAL_OWNER,json.dumps(body).encode())
                    self.assertEqual(receipt["items"][0]["processing_state"],"registered")
                    self.assertEqual(captions.call_args.args[-1],"en")
                    self.assertEqual(db.execute("SELECT sha256 FROM artifacts WHERE role='caption'").fetchone()[0],sha256(VTT))
                    self.assertEqual(submit(library,LOCAL_OWNER,json.dumps(body).encode()),receipt)
                    captions.assert_called_once()


if __name__=="__main__":
    unittest.main()
