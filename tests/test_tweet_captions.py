"""Caption-only X media acquisition; synthetic exact provider identities."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

from docsrc.acquisition.network import ProviderResponseError
from docsrc.acquisition.tweet_captions import retrieve
from docsrc.acquisition.dispatch import request_fingerprint, validate_request
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library, packet_fingerprint
from docsrc.core.models import AcquisitionRequest, Artifact, sha256
from docsrc.core.prepared import encode_request
from docsrc.core.representation import read_packet
from docsrc.server.capture import CaptureConflict, capabilities, submit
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
                raise ProviderResponseError("fixture: provider response exceeds byte limit")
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
                with self.assertRaisesRegex(CaptureConflict,"size limit.*Caption lookup was disabled"):
                    submit(lib,LOCAL_OWNER,json.dumps({**body,"capture_id":str(uuid4()),"items":[item]}).encode())
                self.assertFalse(lib.list(LOCAL_OWNER))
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

    def test_firefox_capture_saves_focal_video_captions(self):
        item={"item_id":"1","kind":"web_capture","locator":URL,"profile_hint":"tweet",
              "capture_intent":"link_only","acquisition_policy":"server_if_allowed",
              "tweet_caption_language":"en","metadata":{"status_id":STATUS,"tweet_media":"all"}}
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
                    self.assertTrue(capabilities(LOCAL_OWNER,capture_only=True)["tweet_captions"])
                with self.assertRaisesRegex(ValueError,"individual public X post"):
                    submit(library,LOCAL_OWNER,json.dumps({**body,"sensitivity":"restricted"}).encode())
                with self.assertRaisesRegex(ValueError,"individual public X post"):
                    submit(library,LOCAL_OWNER,json.dumps({**body,"items":[
                        {**item,"acquisition_policy":"none","capture_intent":"bookmark"}]}).encode())
                with (patch("docsrc.acquisition.tweet.live_http",side_effect=lambda url,media,**kw:b"invalid" if media else post),
                      patch("docsrc.acquisition.tweet_captions.require"),
                      patch("docsrc.acquisition.tweet_captions.retrieve",
                            side_effect=lambda *args,**opts:retrieve(*args,runner=runner,**opts)) as captions):
                    receipt=submit(library,LOCAL_OWNER,json.dumps(body).encode())
                    self.assertEqual(receipt["items"][0]["processing_state"],"registered")
                    self.assertEqual(captions.call_args.args[-1],"en")
                    self.assertEqual(db.execute("SELECT sha256 FROM artifacts WHERE role='caption'").fetchone()[0],sha256(VTT))
                    self.assertEqual(submit(library,LOCAL_OWNER,json.dumps(body).encode()),receipt)
                    captions.assert_called_once()

    def test_status_only_then_save_again_recovers_public_hls_captions_without_video(self):
        master="https://video.twimg.com/amplify_video/123/pl/master.m3u8"
        track="https://video.twimg.com/amplify_video/123/pl/s0/captions.m3u8"
        segment="https://video.twimg.com/subtitles/amplify_video/123/0/fixture.vtt"
        item={"item_id":"1","locator":URL,"profile_hint":"tweet","capture_intent":"link_only",
              "acquisition_policy":"server_if_allowed","tweet_caption_language":"en",
              "metadata":{"status_id":STATUS,"tweet_media":"all"}}
        body={"schema_version":2,"capture_id":str(uuid4()),"source_channel":"firefox",
              "sensitivity":"public","items":[item]}
        focal={**self.fixture(),"url":URL,"text":"Fixture post","author":{"screen_name":"fixture"},"lang":"en"}
        focal.pop("quote")

        def provider(url, *, media, **kwargs):
            if media:
                raise OSError("fixture download failed")
            return json.dumps({"code":200,"status":focal,"thread":[focal]}).encode()

        def captions(url, limit, host, **kwargs):
            self.assertEqual(host,"video.twimg.com")
            self.assertNotEqual(url,VIDEO_URL)
            return {
                master: (b'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",LANGUAGE="en",NAME="English (auto-generated)",'
                         b'URI="s0/captions.m3u8",CHARACTERISTICS="twitter.show-text-when-muted,twitter.auto-generated"\n'),
                track: b'#EXTM3U\n#EXTINF:5,\n/subtitles/amplify_video/123/0/fixture.vtt\n#EXT-X-ENDLIST\n',
                segment: VTT,
            }[url]

        with TemporaryDirectory() as folder:
            state=Path(folder)/"state"
            initialize(state,Path(folder)/"notes")
            with (open_installation(state) as (installation,db),
                  patch("docsrc.acquisition.tweet.live_http",side_effect=provider),
                  patch("docsrc.acquisition.tweet_captions.fetch",side_effect=captions) as network):
                library=Library(installation,db)
                item["metadata"]["tweet_media"]="none"
                with patch("docsrc.acquisition.tweet_captions.retrieve") as lookup:
                    status=submit(library,LOCAL_OWNER,json.dumps(body).encode())
                    lookup.assert_not_called()
                    self.assertNotIn("video_results",status["items"][0])
                item["metadata"]["tweet_media"]="all"
                focal["media"]["all"][1]["formats"]=[{"container":"m3u8","url":master}]
                raw=json.dumps({**body,"capture_id":str(uuid4())}).encode()
                with patch("docsrc.acquisition.tweet_captions.require",side_effect=AssertionError("unexpected yt-dlp")):
                    receipt=submit(library,LOCAL_OWNER,raw)
                    self.assertEqual(submit(library,LOCAL_OWNER,raw),receipt)
                self.assertEqual(receipt["items"][0]["video_results"],
                                 [{"video":"failed","captions":["retrieved"]}])
                self.assertEqual([call.args[0] for call in network.call_args_list],[master,track,segment])
                self.assertEqual(db.execute("SELECT sha256 FROM artifacts WHERE role='caption'").fetchone()[0],sha256(VTT))
                current,=library.list(LOCAL_OWNER)
                self.assertIn(b"We will begin",library.read_markdown(LOCAL_OWNER,current["document_id"]))
                self.assertFalse(db.execute("SELECT 1 FROM artifacts WHERE role='media'").fetchone())
                focal.pop("media")
                item["metadata"]["tweet_media"]="all"
                missing=submit(library,LOCAL_OWNER,json.dumps({**body,"capture_id":str(uuid4())}).encode())
                self.assertEqual(missing["items"][0]["video_results"],
                                 [{"video":"not_detected","captions":["no_video"]}])

    def test_failed_video_and_track_reject_before_save_or_forward_without_provider_data(self):
        from docsrc.acquisition.progress import with_progress
        focal={**self.fixture(),"url":URL,"text":"Fixture post","author":{"screen_name":"fixture"},"lang":"en"}
        focal.pop("quote")
        focal["media"]["all"][1]["formats"]=[{"url":"https://video.twimg.com/master.m3u8"}]
        post=json.dumps({"code":200,"status":focal,"thread":[focal]}).encode()
        def provider(url, *, media, **kwargs):
            if media:
                raise OSError("private fixture failure")
            return post
        def fetch(url, *args, **kwargs):
            if url.endswith("master.m3u8"):
                return b'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,LANGUAGE="en",URI="subs.m3u8"'
            if url.endswith("subs.m3u8"):
                return b'#EXTM3U\n#EXTINF:5,\nprivate.vtt\n'
            raise HTTPError(url,403,"private fixture error",{},None)
        with TemporaryDirectory() as folder:
            state=Path(folder)/"state"
            initialize(state,Path(folder)/"notes")
            with (open_installation(state) as (installation,db),
                  patch("docsrc.acquisition.tweet.live_http",side_effect=provider),
                  patch("docsrc.acquisition.tweet_captions.fetch",side_effect=fetch),
                  patch("docsrc.acquisition.tweet_captions.require",side_effect=OSError("private"))):
                library=Library(installation,db)
                for handling in ("forward","retain","save_and_forward"):
                    item={"item_id":"1","locator":URL,"profile_hint":"tweet","capture_intent":"link_only",
                          "handling_intent":handling,"acquisition_policy":"server_if_allowed",
                          "tweet_caption_language":"en","metadata":{"tweet_media":"all"}}
                    raw=json.dumps({"schema_version":2,"capture_id":str(uuid4()),"source_channel":"firefox",
                                    "sensitivity":"public","items":[item]}).encode()
                    phases=[]
                    with self.assertRaisesRegex(CaptureConflict,"HTTP 403") as error:
                        with_progress(lambda:submit(library,LOCAL_OWNER,raw),phases.append)
                    self.assertEqual(error.exception.code,"capture_rejected")
                    self.assertNotIn("private",str(error.exception))
                    self.assertIn("caption_track",phases)
                    self.assertIn("caption_warning",phases)
                    self.assertFalse(library.list(LOCAL_OWNER))
                    self.assertFalse(db.execute("SELECT 1 FROM delivery_events").fetchone())
                # A verified archived video makes missing subtitles a warning.
                def archived(url, *, media, **kwargs):
                    return b"\x00\x00\x00\x18ftypmp42" if media else post
                with patch("docsrc.acquisition.tweet.live_http",side_effect=archived):
                    receipt=submit(library,LOCAL_OWNER,raw)
                    self.assertEqual(receipt["items"][0]["processing_state"],"registered")
                    self.assertEqual(receipt["items"][0]["video_results"][0]["video"],"downloaded")
                    self.assertTrue(db.execute("SELECT 1 FROM artifacts WHERE role='media'").fetchone())

    def test_twex_ordered_attachments_keep_caption_playlist_and_silent_segments(self):
        from docsrc.acquisition.twex import post
        from test_twex import tweet
        focal=post(dict(tweet(STATUS),media=[{"type":"photo","media_url":"https://pbs.twimg.com/media/img.jpg"},
            {"type":"video","media_key":"7_"+MEDIA,"streams":[{"url":VIDEO_URL,"bitrate":3000},
             {"url":"https://video.twimg.com/master.m3u8"}]}]))
        with patch("docsrc.acquisition.tweet_captions.fetch",side_effect=[
            b'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,LANGUAGE="en",URI="subs.m3u8"',
            b'#EXTM3U\n#EXTINF:5,\nsilent.vtt\n#EXTINF:5,\nspoken.vtt\n', b"WEBVTT\n\n", VTT]):
            text,assets=retrieve(focal,URL,"en",runner=lambda *a,**k:self.fail("unexpected fallback"))
        self.assertIn("Video 2",text)
        self.assertIn("We will begin",text)
        self.assertEqual(assets[1].data,VTT)
        self.assertEqual(json.loads(assets[-1].data)["outcomes"][0]["media_id"],MEDIA)

    def test_hls_rejects_untrusted_subtitle_segment_before_fetching_it(self):
        focal=self.fixture()
        focal["media"]["all"][1]["formats"]=[{"url":"https://video.twimg.com/amplify_video/123/pl/master.m3u8"}]
        with (patch("docsrc.acquisition.tweet_captions.fetch",side_effect=[
                b'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,LANGUAGE="en",URI="subs.m3u8"',
                b'#EXTM3U\n#EXTINF:5,\nhttps://example.org/fixture.vtt\n']) as network,
              patch("docsrc.acquisition.tweet_captions.require",side_effect=OSError("yt-dlp unavailable"))):
            text,assets=retrieve(focal,URL,"en")
        self.assertEqual(network.call_count,2)
        self.assertIn("unavailable",text)
        self.assertFalse(any(asset.role=="caption" for asset in assets))


if __name__=="__main__":
    unittest.main()
