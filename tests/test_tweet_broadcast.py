"""Public broadcast links on synthetic, individually verified X posts."""
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from docsrc.acquisition.tweet_broadcast import focal_broadcast
from docsrc.acquisition.tweet_captions import retrieve
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.server.capture import CaptureConflict, submit
from test_transcript_acquisition import VTT

BID = "2DemoReplayABC"
LINK = "https://x.com/i/broadcasts/" + BID
URL = "https://x.com/fixture/status/12345"
HOST = "fixture.video.pscp.tv"
MASTER = "https://" + HOST + "/replay/master.m3u8?type=replay"
POST = {"id":"12345", "url":URL, "author":{"screen_name":"fixture"}, "lang":"en",
        "text":"A conversation " + LINK}
INFO = {"id":BID, "display_id":BID, "extractor_key":"TwitterBroadcast", "live_status":"was_live",
        "formats":[{"manifest_url":MASTER, "url":"https://example.org/ignored.mp4"}]}
PLAYLIST = b'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,LANGUAGE="en",URI="captions.m3u8"\n'


class BroadcastTest(TestCase):
    def test_text_only_status_retries_as_broadcast_and_saves_under_tweet(self):
        def provider(url, *, media, **kwargs):
            self.assertFalse(media)
            return json.dumps({"code":200,"status":POST,"thread":[POST]}).encode()

        def runner(argv, **kwargs):
            self.assertEqual(argv[-2:], ["--", LINK])
            self.assertEqual(argv[argv.index("--use-extractors")+1], "twitter:broadcast")
            for flag in ("--skip-download","--no-cookies","--dump-single-json"):
                self.assertIn(flag,argv)
            return json.dumps(INFO).encode()

        def fetch(url, limit, host, **kwargs):
            self.assertEqual(host,HOST)
            return {MASTER:PLAYLIST, "https://"+HOST+"/replay/captions.m3u8":b"#EXTM3U\n#EXTINF:5,\n0.vtt\n",
                    "https://"+HOST+"/replay/0.vtt":VTT}[url]

        def capture(media):
            item={"item_id":"1","locator":URL,"profile_hint":"tweet","capture_intent":"link_only",
                  "acquisition_policy":"server_if_allowed","tweet_caption_language":"en","metadata":{"tweet_media":media}}
            return json.dumps({"schema_version":2,"capture_id":str(uuid4()),"source_channel":"firefox",
                               "sensitivity":"public","items":[item]}).encode()

        with TemporaryDirectory() as folder:
            state=Path(folder)/"state"
            initialize(state,Path(folder)/"notes")
            with (open_installation(state) as (installation,db),
                  patch("docsrc.acquisition.tweet.live_http",side_effect=provider),
                  patch("docsrc.acquisition.tweet_captions.fetch",side_effect=fetch),
                  patch("docsrc.acquisition.tweet_captions.retrieve",
                        side_effect=lambda *a,**kw:retrieve(*a,runner=runner,**kw)) as lookup):
                library=Library(installation,db)
                with patch("docsrc.acquisition.tweet_broadcast.require"):
                    with patch("docsrc.acquisition.tweet_captions.fetch",return_value=b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nstream.m3u8"):
                        with self.assertRaisesRegex(CaptureConflict,"playlist listed no subtitles"):
                            submit(library,LOCAL_OWNER,capture("all"))
                        self.assertFalse(library.list(LOCAL_OWNER))
                    status=submit(library,LOCAL_OWNER,capture("none"))
                    self.assertNotIn("video_results",status["items"][0])
                    raw=capture("all")
                    receipt=submit(library,LOCAL_OWNER,raw)
                    self.assertEqual(receipt["items"][0]["video_results"],[{"video":"broadcast","captions":["retrieved"]}])
                    self.assertEqual(submit(library,LOCAL_OWNER,raw),receipt)
                self.assertEqual(lookup.call_count,2)
                current,=library.list(LOCAL_OWNER)
                text=library.read_markdown(LOCAL_OWNER,current["document_id"])
                for part in (URL.encode(),LINK.encode(),b"A conversation",b"We will begin"):
                    self.assertIn(part,text)
                self.assertFalse(db.execute("SELECT 1 FROM artifacts WHERE role='media'").fetchone())

    def test_card_and_long_segmented_replay(self):
        card={"broadcast_id":BID,"state":"ENDED","stream":{"url":MASTER}}
        focal={**POST,"text":"Replay", "media":{"broadcast":card,"all":[{"type":"video",
            "url":"https://stream-test.fxembed.com/download.mp4?url=ignored"}]}}
        segments=b"#EXTM3U\n"+b"".join(f"{n}.vtt\n".encode() for n in range(12))
        with patch("docsrc.acquisition.tweet_captions.fetch",side_effect=[PLAYLIST,segments,*([VTT]*12)]):
            text,assets=retrieve(focal,URL,"en",runner=lambda *a,**kw:self.fail("unneeded metadata"))
        self.assertIn("We will begin",text)
        self.assertEqual(len(assets),2)
        with ZipFile(BytesIO(assets[0].data)) as bundle:
            self.assertEqual(len(bundle.namelist()),12)
            self.assertEqual(bundle.read("00012.vtt"),VTT)

    def test_focal_link_validation(self):
        for text in ("https://example.org/?next="+LINK,LINK+"/other",LINK+" "+LINK+"2",
                     LINK.replace("x.com","x.com.example.org"),"no links"):
            self.assertIsNone(focal_broadcast({"text":text,"quote":POST}))
        self.assertIsNone(focal_broadcast({**POST,"media":{"broadcast":{"broadcast_id":"other"}}}))
        self.assertEqual(focal_broadcast({"text":LINK+"?s=20"}).id,BID)
        from docsrc.acquisition.twex import post
        from test_twex import tweet
        self.assertEqual(focal_broadcast(post(dict(tweet(),urls=[{"expanded_url":LINK}]))).id,BID)

    def test_wrong_or_live_broadcast_and_foreign_segment_never_downloaded(self):
        with (patch("docsrc.acquisition.tweet_broadcast.require"),
              patch("docsrc.acquisition.tweet_captions.fetch") as network):
            for fields,reason in (({"id":"wrong"},"identity_mismatch"),({"live_status":"is_live"},"broadcast_not_ended")):
                _,assets=retrieve(POST,URL,"en",runner=lambda *a,**kw:json.dumps({**INFO,**fields}),downloaded_videos={})
                self.assertEqual(json.loads(assets[-1].data)["outcomes"][0]["reason"],reason)
            network.assert_not_called()
            network.side_effect=[PLAYLIST,b"#EXTM3U\nhttps://example.org/subs.vtt"]
            text,_=retrieve(POST,URL,"en",runner=lambda *a,**kw:json.dumps(INFO))
            self.assertIn("unsupported",text)
            self.assertEqual(network.call_count,2)

    def test_local_transcription_requires_override_and_missing_track(self):
        def runner(argv,**kwargs):
            if "--dump-single-json" in argv:
                return json.dumps(INFO)
            self.assertNotIn("--skip-download",argv)
            self.assertIn("live_status = was_live",argv[argv.index("--match-filters")+1])
            self.assertEqual(argv[-1],LINK)
            Path(kwargs["cwd"],BID+".mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42fixture")
            return b""
        with (patch("docsrc.acquisition.tweet_broadcast.require"),
              patch("docsrc.acquisition.tweet_captions.fetch",return_value=b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nstream.m3u8"),
              patch("docsrc.acquisition.tweet_captions.transcribe",return_value=SimpleNamespace(markdown=b"Speech",assets=())) as whisper):
            text,_=retrieve(POST,URL,"en",runner=runner)
            self.assertIn("no subtitles",text)
            whisper.assert_not_called()
            text,_=retrieve(POST,URL,"en",runner=runner,downloaded_videos={})
            self.assertIn("Speech",text)
            whisper.assert_called_once()
