"""Caption-only X media acquisition; synthetic exact provider identities."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from docsrc.acquisition.network import ProviderResponseError, _read_body
from docsrc.acquisition.tweet import tweet
from docsrc.acquisition.tweet_captions import retrieve
from docsrc.acquisition.dispatch import request_fingerprint, validate_request
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library, packet_fingerprint
from docsrc.core.models import AcquisitionRequest, Artifact, sha256
from docsrc.core.prepared import encode_request
from docsrc.core.representation import read_packet
from docsrc.server.capture import capabilities, submit
from test_transcript_acquisition import VTT

STATUS="1234567890123456789"
MEDIA="1234567890123456788"
URL="https://x.com/fixture/status/"+STATUS
VIDEO_URL="https://video.twimg.com/ext_tw_video/123/pu/vid/fixture.mp4"


class XCaptionTest(unittest.TestCase):
    def fixture(self):
        return {"id":STATUS,"media":{"all":[{"type":"photo"},{"type":"video","id":"7_"+MEDIA,"url":VIDEO_URL}]},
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
        with (patch("docsrc.acquisition.tweet_captions.require"),
              patch("docsrc.acquisition.tweet_captions.transcribe") as whisper):
            video=Artifact("media","fixture.mp4","video/mp4",b"fixture")
            text,assets=retrieve(self.fixture(),URL,"en",runner=run,downloaded_videos={VIDEO_URL:video})
            whisper.assert_not_called()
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

    def test_firefox_override_archives_large_focal_video_then_uses_whisper_if_captions_are_absent(self):
        video_bytes = b"\x00\x00\x00\x18ftypmp42" + bytes(MAX_ARTIFACT_BYTES)
        focal = {**self.fixture(),"url":URL,"text":"Fixture post","author":{"screen_name":"fixture"},"lang":"en"}
        focal.pop("quote")
        post = json.dumps({"code":200,"status":focal,"thread":[focal]}).encode()
        events = []

        def transport(url, *, media: bool, limit, **kwargs):
            if not media:
                return post
            self.assertEqual(url,VIDEO_URL)
            if limit<len(video_bytes):
                raise ProviderResponseError("fixture: media exceeds budget")
            events.append("video")
            return video_bytes

        def captions(argv, **kwargs):
            self.assertIn("--dump-single-json", argv)
            events.append("captions")
            return json.dumps({"id":MEDIA,"display_id":STATUS,"extractor_key":"Twitter","subtitles":{}}).encode()

        def whisper(request, profile, *, max_seconds):
            events.append("whisper")
            self.assertEqual(profile,"video")
            self.assertIs(request.file.data,video_bytes)
            self.assertEqual(max_seconds,120*60)
            transcript = Artifact("transcript","transcript.json","application/json",b'{"text":"Fixture transcript"}')
            return SimpleNamespace(markdown=b"Fixture transcript",assets=(request.file,transcript))

        item = {"item_id":"1","locator":URL,"profile_hint":"tweet","capture_intent":"link_only",
                "acquisition_policy":"server_if_allowed","metadata":{"tweet_media":"all"}}
        body = {"schema_version":2,"source_channel":"firefox","sensitivity":"public"}
        with TemporaryDirectory() as folder:
            state = Path(folder)/"state"
            initialize(state,Path(folder)/"notes")
            with (open_installation(state) as (i,db),
                  patch.dict(os.environ, {"DOCSRC_MAX_MANUAL_MEDIA_MIB":"64","DOCSRC_MAX_MANUAL_AUDIO_MINUTES":"120"}),
                  patch("docsrc.acquisition.tweet.live_http",side_effect=transport),
                  patch("docsrc.acquisition.tweet_captions.require"),
                  patch("docsrc.acquisition.tweet_captions.retrieve",
                        side_effect=lambda *args,**opts:retrieve(*args,runner=captions,**opts)),
                  patch("docsrc.acquisition.tweet_captions.transcribe",side_effect=whisper)):
                os.environ.pop("DOCSRC_MAX_ARTIFACT_MIB",None)
                os.environ.pop("DOCSRC_MAX_PACKET_MIB",None)
                lib = Library(i,db)
                normal = submit(lib,LOCAL_OWNER,json.dumps({**body,"capture_id":str(uuid4()),"items":[item]}).encode())
                self.assertEqual(normal["items"][0]["processing_state"],"registered")
                self.assertEqual(events,[])
                large = {**body,"capture_id":str(uuid4()),"items":[{**item,"large_media_override":True}]}
                response = submit(lib,LOCAL_OWNER,json.dumps(large).encode())
                self.assertEqual(response["items"][0]["processing_state"],"registered")
                self.assertEqual(events,["video","captions","whisper"])
                self.assertEqual(submit(lib,LOCAL_OWNER,json.dumps(large).encode()),response)
                saved = lib.list(LOCAL_OWNER)[0]
                packet = read_packet(lib,saved["document_id"],saved["version_id"])
                self.assertIn(b"Fixture transcript",packet.markdown)
                self.assertFalse(any(a.role=="media" for a in packet.assets))
                version=saved["version_id"]
                name=lib.temporary_videos(LOCAL_OWNER,"reference",(version,))[version][0]
                self.assertEqual(lib.read_artifact(LOCAL_OWNER,saved["document_id"],version,"temporary_video",name),video_bytes)
                packet_fingerprint(packet)

    def test_oversized_video_explains_why_whisper_did_not_start(self):
        focal = {**self.fixture(), "url": URL, "text": "Fixture post", "author": {"screen_name": "fixture"}, "lang": "en"}
        focal.pop("quote")
        response = json.dumps({"code": 200, "status": focal, "thread": [focal]}).encode()

        def transport(url, *, media, limit, **kwargs):
            if not media:
                return response
            self.assertEqual(url, VIDEO_URL)
            declared = SimpleNamespace(getheader=lambda name: str(393 * 1024**2))
            return _read_body(declared, None, "video.twimg.com", limit, 60, 180)

        def captions(argv, **kwargs):
            self.assertIn("--dump-single-json", argv)
            return json.dumps({"id": MEDIA, "display_id": STATUS, "extractor_key": "Twitter", "subtitles": {}}).encode()

        with (patch.dict(os.environ, {"DOCSRC_MAX_MANUAL_MEDIA_MIB": "256"}),
              patch("docsrc.acquisition.tweet_captions.require"),
              patch("docsrc.acquisition.tweet_captions.retrieve",
                    side_effect=lambda *args, **opts: retrieve(*args, runner=captions, **opts)),
              patch("docsrc.acquisition.tweet_captions.transcribe") as whisper):
            os.environ.pop("DOCSRC_MAX_ARTIFACT_MIB", None)
            os.environ.pop("DOCSRC_MAX_PACKET_MIB", None)
            packet = tweet(URL, request_transport=transport, caption_language="en", large_media_override=True)
            whisper.assert_not_called()

        self.assertIn(b"Video 2 has no matching captions. Whisper needs a downloaded copy of the video.", packet.markdown)
        self.assertIn(b"declared response size of 412,090,368 bytes exceeds", packet.markdown)
        self.assertIn(b"byte limit", packet.markdown)
        self.assertNotIn(b"Some focal video captions were unavailable", packet.markdown)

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
