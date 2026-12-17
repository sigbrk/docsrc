"""Synthetic channel feeds exercise the shared scheduler and subtitle producer."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.connectors.youtube import YouTubeSettings
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy
from docsrc.core.staging import Staging
from test_transcript_acquisition import VTT

A="UC"+"a"*22
B="UC"+"b"*22
ONE="a"*11
TWO="b"*11
THREE="c"*11
NOW=datetime(2026,1,1,tzinfo=timezone.utc)


def feed(channel, entries):
    rows="".join(f"""<entry><id>yt:video:{v}</id><yt:videoId>{v}</yt:videoId>
        <yt:channelId>{channel}</yt:channelId><title>Fixture {v}</title>
        <author><name>Fixture channel</name></author><published>{date.isoformat()}</published>
        <media:group><media:description>Fixture upload description</media:description></media:group></entry>""" for v,date in entries)
    return f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015"
        xmlns:media="http://search.yahoo.com/mrss/"><yt:channelId>{channel[2:]}</yt:channelId>{rows}</feed>""".encode()


class YouTubeTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state=Path(tmp.name)/"state"
        initialize(self.state,Path(tmp.name)/"notes")
        self.now=NOW
        self.raw={}
        self.calls=[]
        self.native=[]
        self.missing=set()
        self.statuses={}

    def get(self,url,limit,host):
        self.assertEqual(host,"www.youtube.com")
        channel=url.split("=")[-1]
        self.assertEqual(url,"https://www.youtube.com/feeds/videos.xml?channel_id="+channel)
        self.calls.append(channel)
        return self.raw[channel]

    def downloader(self,argv,**kwargs):
        self.assertIn("--skip-download",argv)
        self.assertNotIn("-x",argv)
        video=argv[-1].split("=")[-1]
        self.native.append((video,argv))
        if "--dump-single-json" in argv:
            return json.dumps({"id":video,"title":"Fixture lecture","live_status":self.statuses.get(video,"not_live"),
                               "subtitles":{} if video in self.missing else {"en":[]}}).encode()
        self.assertIn("live_status = was_live",argv)
        self.assertIn("live_status = not_live",argv)
        self.assertIn(self.statuses.get(video,"not_live"),{"was_live","not_live"})
        output=Path(argv[argv.index("--output")+1]).parent
        (output/(video+".en.vtt")).write_bytes(VTT)
        return b""

    def definition(self,**options):
        return ScheduleDefinition(kind="youtube",initial_mode="from_now",admission_default=AdmissionPolicy.AUTO_SAVE,
            settings={"caption_delay_seconds":0,"channels":[{"channel_id":A,"poll_interval_seconds":3600},
                                  {"channel_id":B,"initial_mode":"available"}],**options})

    def test_independent_checkpoints_and_existing_native_caption_flow(self):
        self.raw[A]=feed(A,[(ONE,NOW-timedelta(days=2))])
        self.raw[B]=feed(B,[(THREE,NOW-timedelta(days=2))])
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            created=scheduler.configure(LOCAL_OWNER,self.definition())
            self.assertEqual([a["interval_seconds"] for a in created["authors"]],[3600,86400])
            one=scheduler.poll(LOCAL_OWNER,created["id"],author_url=A)
            self.assertIsNone(one["error_code"],one.get("last_poll_error"))
            self.assertEqual(one["counts"],{"replayed":0})
            two=scheduler.poll(LOCAL_OWNER,created["id"],author_url=B)
            self.assertIsNone(two["error_code"],two.get("last_poll_error"))
            self.assertEqual(two["counts"],{"replayed":0,"saved":1})
            self.now+=timedelta(hours=2)
            self.raw[A]=feed(A,[(TWO,NOW+timedelta(hours=1)),(ONE,NOW-timedelta(days=2))])
            three=scheduler.poll(LOCAL_OWNER,created["id"],author_url=A)
            self.assertIsNone(three["error_code"],three.get("last_poll_error"))
            self.assertEqual(three["counts"],{"replayed":0,"saved":1})
            self.assertEqual([a["channel_id"] for a in three["authors"]],[A,B])
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{TWO,THREE})
            self.assertEqual(three["authors"][0]["acceptance"]["accepted"],1)
            self.raw[A]=self.raw[A].replace(b"Fixture upload description",b"Edited description")
            restarted=Scheduler(lib,get=self.get,clock=lambda:self.now)
            self.assertEqual(restarted.poll(LOCAL_OWNER,created["id"],author_url=A)["counts"],{"replayed":0})
            self.assertEqual(len(self.native),4)

    def test_missing_caption_retained_without_blocking_batch(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(days=8)),(TWO,NOW-timedelta(days=8))])
        self.missing={ONE}
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            created=scheduler.configure(LOCAL_OWNER,self.definition())
            result=scheduler.poll(LOCAL_OWNER,created["id"],author_url=B)
            self.assertIsNone(result["error_code"],result.get("last_poll_error"))
            self.assertFalse(result["pending_batch"])
            self.assertEqual(result["counts"],{"replayed":0,"staged":1,"saved":1})
            candidate=Staging(lib).list(LOCAL_OWNER)["items"][0]
            self.assertEqual(candidate["retrieval"],"failed")
            self.assertEqual(result["authors"][1]["acceptance"]["pending_review"],1)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(scheduler.poll(LOCAL_OWNER,created["id"],author_url=B)["counts"],{"replayed":0})

    def test_delayed_discovery_survives_restart_and_feed_eviction(self):
        self.assertEqual(YouTubeSettings(channels=[{"channel_id":A}]).caption_delay_seconds,30*3600)
        self.raw[A]=feed(A,[(ONE,NOW)])
        self.raw[B]=feed(B,[(THREE,NOW-timedelta(days=5))])
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition(caption_delay_seconds=30*3600))
            poll=lambda author: scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=author)
            first=poll(A)
            self.assertEqual(first["counts"],{"replayed":0})
            self.assertEqual(first["authors"][0]["pending_captions"],1)
            self.assertFalse(self.native)
            # Initial historical uploads remain immediately eligible.
            self.assertEqual(poll(B)["counts"],{"replayed":0,"saved":1})
            self.now+=timedelta(hours=29)
            self.raw[A]=feed(A,[])
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            self.assertEqual(poll(A)["counts"],{"replayed":0})
            self.assertEqual(len(self.native),2)
            self.now+=timedelta(hours=1)
            self.assertEqual(poll(A)["counts"],{"replayed":0,"saved":1})
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE,THREE})

    def test_live_status_and_missing_caption_retries_do_not_block_other_items(self):
        self.raw[A]=feed(A,[(ONE,NOW),(TWO,NOW)])
        self.raw[B]=feed(B,[(THREE,NOW-timedelta(days=5))])
        self.statuses[ONE]="is_live"
        self.missing={TWO}
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition(caption_delay_seconds=3600))
            poll=lambda author: scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=author)
            self.assertEqual(poll(A)["counts"],{"replayed":0})
            self.now+=timedelta(hours=1)
            result=poll(A)
            self.assertIsNone(result["error_code"],result.get("last_poll_error"))
            self.assertEqual(result["counts"],{"replayed":0,"deferred":2})
            self.assertFalse(result["pending_batch"])
            self.assertEqual(result["authors"][0]["pending_captions"],2)
            self.assertEqual(len(self.native),2)
            self.assertTrue(all("--dump-single-json" in args for _,args in self.native))
            self.assertEqual(poll(B)["counts"],{"replayed":0,"saved":1})
            self.assertEqual(poll(A)["counts"],{"replayed":0}) # manual runs respect retry delay
            self.now+=timedelta(hours=1)
            self.statuses[ONE]="post_live"
            self.missing.clear()
            self.assertEqual(poll(A)["counts"],{"replayed":0,"deferred":1,"saved":1})
            self.now+=timedelta(hours=1)
            self.statuses[ONE]="was_live"
            self.assertEqual(poll(A)["counts"],{"replayed":0,"saved":1})
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE,TWO,THREE})

    def test_bad_channel_and_feed_identity(self):
        for value in ("@example", "https://youtube.com.evil/channel/"+A):
            with self.assertRaises(ValueError):
                YouTubeSettings(channels=[{"channel_id":value}])
        self.raw[A]=feed(B,[(ONE,NOW)])
        with open_installation(self.state) as (installation,db):
            scheduler=Scheduler(Library(installation,db),get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition())
            result=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertIsNotNone(result["error_code"])
            self.assertEqual(result["authors"][1]["failure_count"],0)
            self.assertEqual(self.native,[])


if __name__=="__main__":
    unittest.main()
