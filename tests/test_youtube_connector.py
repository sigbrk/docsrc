"""Synthetic channel feeds exercise the shared scheduler and subtitle producer."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.acquisition.author_urls import youtube_channel_locator
from docsrc.acquisition.native_io import NativeProcessError, bounded_stdout
from docsrc.core import admission_classifier, delivery
from docsrc.core.admission_policy import ClassifierSettings
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.connectors.youtube import YouTubeSettings, caption_eligible_at, caption_retry_seconds
from docsrc.core.commands import LOCAL_OWNER, Conflict, CoreError
from docsrc.core.io_steps import IO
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
        env=patch.dict(os.environ,{"DOCSRC_YOUTUBE_COOKIES_FILE":""})
        env.start()
        self.addCleanup(env.stop)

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

    def test_background_backfill_retains_names_across_restart_and_failed_refresh(self):
        from docsrc.server.source_profiles import SourceProfileCache
        from docsrc.core.source_directory import endpoint_profiles
        with open_installation(self.state) as (installation, db):
            scheduler=Scheduler(Library(installation,db),get=self.get,clock=lambda:self.now)
            scheduler.configure(LOCAL_OWNER,self.definition())
            with patch("docsrc.server.source_profiles._lookup",return_value={"display_name":"Saved channel"}) as lookup:
                cache=SourceProfileCache()
                cache.maintain(db)
                for entry in cache._entries.values():
                    entry.pending.result(timeout=2)
                cache.close()
                cache.flush(db)
                self.assertEqual(lookup.call_count,2)
            saved=endpoint_profiles(db,"reference")
            self.assertEqual([p["display_name"] for p in saved],["Saved channel"]*2)
        with open_installation(self.state) as (_, db), patch(
                "docsrc.server.source_profiles._lookup",return_value={}) as lookup:
            cache=SourceProfileCache()
            cache.maintain(db)
            cache.close()
            lookup.assert_not_called()
            with db:
                db.execute("UPDATE endpoint_profiles SET checked_at=0")
            cache=SourceProfileCache()
            cache.maintain(db)
            for entry in cache._entries.values():
                entry.pending.result(timeout=2)
            cache.close()
            cache.flush(db)
            self.assertEqual(lookup.call_count,2)
            self.assertEqual(endpoint_profiles(db,"reference"),saved)

    def test_first_monitored_channel_starts_polling_from_now(self):
        from docsrc.server.auth import Credentials
        self.raw[A]=feed(A,[(ONE,NOW-timedelta(days=1))])
        with open_installation(self.state) as (installation,db):
            scheduler=Scheduler(Library(installation,db),get=self.get,clock=lambda:self.now)
            trusted=Credentials(db).trusted_capture().actor
            view=scheduler.monitoring_author(trusted,"reference","youtube",A)
            saved=scheduler.save_monitoring_author(trusted,"reference","youtube",A,
                generation=view["generation"],revision=view["revision"],account=view["account"])
            self.assertTrue(saved["connector_enabled"])
            self.assertTrue(saved["monitored"])
            self.assertEqual(saved["account"]["initial_mode"],"from_now")
            result=scheduler.poll(LOCAL_OWNER,"reference-youtube")
            self.assertEqual(self.calls,[A])
            self.assertIsNone(result["error_code"])
            self.assertEqual(result["counts"],{"replayed":0})

    def test_verified_feed_title_survives_handle_only_refresh(self):
        from docsrc.core.source_directory import save_endpoint_profile, endpoint_profiles
        self.raw[A]=feed(A,[]).replace(b"</feed>",b"<title>Fixture Channel</title></feed>")
        with open_installation(self.state) as (installation,db):
            scheduler=Scheduler(Library(installation,db),get=self.get,clock=lambda:self.now)
            created=scheduler.configure(LOCAL_OWNER,self.definition())
            scheduler.poll(LOCAL_OWNER,created["id"],author_url=A)
            locator="https://www.youtube.com/channel/"+A
            with db:
                save_endpoint_profile(db,"reference","youtube",locator,
                    {"display_name":"@fixture","profile_url":"https://www.youtube.com/@fixture"})
            self.assertEqual(endpoint_profiles(db,"reference"), [
                {"platform":"youtube","locator":locator,"display_name":"Fixture Channel",
                 "profile_url":"https://www.youtube.com/@fixture"}])

    def test_independent_checkpoints_and_existing_native_caption_flow(self):
        self.raw[A]=feed(A,[(ONE,NOW-timedelta(days=2))])
        self.raw[B]=feed(B,[(THREE,NOW-timedelta(days=2))])
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            all_feed=delivery.create_subscription(lib,LOCAL_OWNER,"reference","all-uploads","from_now")
            relevant=delivery.create_subscription(lib,LOCAL_OWNER,"reference","relevant-uploads","from_now",filter="relevant")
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
            forwarded=delivery.delivery_audit(lib,LOCAL_OWNER,"reference",subscription=all_feed["id"])["items"]
            self.assertEqual({row["status"] for row in forwarded},{"pending"})
            self.assertEqual(len(forwarded),2)
            self.assertEqual(delivery.delivery_audit(lib,LOCAL_OWNER,"reference",subscription=relevant["id"])["items"],[])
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
            self.assertEqual(first["authors"][0]["caption_queue"],[{
                "title":"Fixture "+ONE,"url":"https://www.youtube.com/watch?v="+ONE,
                "reason":"initial_delay","eligible_at":(NOW+timedelta(hours=30)).isoformat(),"attempts":0}])
            waiting={"discovered":1,"settled":0,"pending":0,"waiting_captions":1}
            self.assertEqual(first["intake_progress"],waiting)
            self.assertEqual(first["authors"][0]["intake_progress"],waiting)
            self.assertEqual(first["acceptance"]["discovered"],1)
            self.assertEqual(first["authors"][0]["acceptance"]["discovered"],1)
            self.assertFalse(self.native)
            # Initial historical uploads remain immediately eligible.
            second=poll(B)
            self.assertEqual(second["counts"],{"replayed":0,"saved":1})
            self.assertEqual(second["intake_progress"],{"discovered":2,"settled":1,"pending":0,"waiting_captions":1})
            self.assertEqual(second["authors"][0]["intake_progress"],waiting)
            self.assertEqual(second["authors"][1]["intake_progress"],{"discovered":1,"settled":1,"pending":0})
            self.now+=timedelta(hours=29)
            self.raw[A]=feed(A,[])
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            delayed=poll(A)
            self.assertEqual(delayed["counts"],{"replayed":0})
            self.assertEqual(delayed["authors"][0]["caption_queue"],first["authors"][0]["caption_queue"])
            self.assertEqual(len(self.native),2)
            self.now+=timedelta(hours=1)
            collected=poll(A)
            self.assertEqual(collected["counts"],{"replayed":0,"saved":1})
            self.assertEqual(collected["authors"][0]["caption_queue"],[])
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
            self.assertEqual(result["authors"][0]["caption_queue"],[
                {"title":"Fixture "+sid,"url":"https://www.youtube.com/watch?v="+sid,
                 "reason":kind,"eligible_at":(NOW+timedelta(hours=2)).isoformat(),"attempts":1}
                for sid,kind in ((ONE,"replay"),(TWO,"captions"))])
            waiting={"discovered":2,"settled":0,"pending":0,"waiting_captions":2}
            self.assertEqual(result["intake_progress"],waiting)
            self.assertEqual(result["authors"][0]["intake_progress"],waiting)
            self.assertEqual(result["acceptance"]["discovered"],2)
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
            self.assertEqual(poll(A)["counts"],{"replayed":0}) # second retry waits two hours
            self.now+=timedelta(hours=1)
            self.assertEqual(poll(A)["counts"],{"replayed":0,"saved":1})
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE,TWO,THREE})

    def test_caption_delay_is_from_publication_not_first_discovery(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(hours=29)),(TWO,NOW-timedelta(hours=31))])
        definition=self.definition(caption_delay_seconds=30*3600)
        definition.settings["channels"][1].update(backfill_uploads=2)
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,definition)
            first=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(first["counts"],{"replayed":0,"saved":1})
            self.assertEqual(first["authors"][1]["caption_queue"],[{
                "title":"Fixture "+ONE,"url":"https://www.youtube.com/watch?v="+ONE,
                "reason":"initial_delay","eligible_at":(NOW+timedelta(hours=1)).isoformat(),"attempts":0}])
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{TWO})
            self.now+=timedelta(hours=1)
            done=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(done["counts"],{"replayed":0,"saved":1})
            self.assertEqual(done["intake_progress"],{"discovered":2,"settled":2,"pending":0})
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE,TWO})
        self.assertEqual([caption_retry_seconds(i) for i in range(1,9)],
                         [3600,7200,14400,28800,57600,86400,86400,86400])

    def test_backfill_caption_retry_does_not_wait_initial_delay_again(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(days=2))])
        self.missing={ONE}
        definition=self.definition(caption_delay_seconds=30*3600)
        definition.settings["channels"][1].update(backfill_uploads=1)
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,definition)
            first=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(first["counts"],{"replayed":0,"deferred":1})
            self.assertEqual(first["authors"][1]["caption_queue"],[{
                "title":"Fixture "+ONE,"url":"https://www.youtube.com/watch?v="+ONE,
                "reason":"captions","eligible_at":(NOW+timedelta(hours=1)).isoformat(),"attempts":1}])
            self.assertEqual(len(self.native),1)
            self.missing.clear()
            self.now+=timedelta(minutes=59)
            restarted=Scheduler(lib,get=self.get,clock=lambda:self.now)
            early=restarted.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(early["counts"],{"replayed":0})
            self.assertEqual(early["authors"][1]["caption_queue"],first["authors"][1]["caption_queue"])
            self.assertEqual(len(self.native),1)
            self.now+=timedelta(minutes=1)
            done=restarted.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(done["counts"],{"replayed":0,"saved":1})
            self.assertEqual(done["authors"][1]["caption_queue"],[])
            self.assertEqual(done["intake_progress"],{"discovered":1,"settled":1,"pending":0})
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE})

    def test_legacy_first_retry_is_eligible_after_one_hour(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(days=8))])
        self.statuses[ONE]="post_live"
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition(caption_delay_seconds=30*3600))
            with patch("docsrc.connectors.youtube.caption_retry_seconds",return_value=86400):
                first=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
                self.assertEqual(first["authors"][1]["caption_queue"][0]["eligible_at"],(NOW+timedelta(days=1)).isoformat())
            self.now+=timedelta(minutes=59)
            self.statuses[ONE]="was_live"
            restarted=Scheduler(lib,get=self.get,clock=lambda:self.now)
            early=restarted.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(early["authors"][1]["caption_queue"][0]["eligible_at"],(NOW+timedelta(hours=1)).isoformat())
            self.assertEqual(len(self.native),1)
            self.now+=timedelta(minutes=1)
            done=restarted.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(done["intake_progress"],{"discovered":1,"settled":1,"pending":0})
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"],"transcript")
        # Later attempts do not have a recorded exact last-check timestamp.
        stored=NOW+timedelta(hours=9)
        self.assertEqual(caption_eligible_at({"attempt":2,"retry_started":NOW.isoformat(),
                                             "retry_at":stored.isoformat()},NOW,0),stored)

    def test_partial_metadata_auth_block_retains_batch_and_cookie_retry_saves(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(days=8)),(TWO,NOW-timedelta(days=9))])
        cookie_root=self.state/"cookies"
        cookie_root.mkdir(mode=0o700)
        cookie_site=cookie_root/"youtube.com"
        cookie_site.mkdir(mode=0o700)
        cookie_file=cookie_site/"youtube.com.cookie"
        cookie_data=b"# Netscape HTTP Cookie File\n#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture-secret\n"
        scratch_paths=[]
        def downloader(argv,**kwargs):
            self.assertNotIn("--no-warnings",argv)
            self.assertIn("--no-cookies-from-browser",argv)
            if "--no-cookies" in argv:
                self.assertNotIn("--cookies",argv)
                kwargs["stderr_path"].write_text("WARNING: [youtube] Sign in to confirm you’re not a bot. private-diagnostic")
                return json.dumps({"id":argv[-1].split("=")[-1],"live_status":None,"is_live":None,
                                   "was_live":None,"duration":None,"availability":None,
                                   "subtitles":{"live_chat":[]},"automatic_captions":{}}).encode()
            copy=Path(argv[argv.index("--cookies")+1])
            self.assertNotEqual(copy,cookie_file)
            self.assertEqual(copy.parent,kwargs["cwd"])
            self.assertEqual(copy.stat().st_mode & 0o777,0o600)
            self.assertEqual(copy.read_bytes(),cookie_data)
            scratch_paths.append(copy)
            if "--dump-single-json" in argv:
                return json.dumps({"id":argv[-1].split("=")[-1],"title":"Fixture lecture",
                                   "live_status":"was_live","availability":"public","subtitles":{"en":[]}}).encode()
            self.assertIn("live_status = was_live & availability = public",argv)
            self.assertIn("live_status = not_live & availability = public",argv)
            output=Path(argv[argv.index("--output")+1]).parent
            (output/(argv[-1].split("=")[-1]+".en.vtt")).write_bytes(VTT)
            copy.write_bytes(b"rewritten by yt-dlp")
            return b""
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition(caption_delay_seconds=30*3600))
            failed=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertTrue(failed["pending_batch"])
            self.assertEqual(failed["error_code"],"youtube_auth_required")
            self.assertIn("YouTube requires sign-in",failed["last_poll_error"]["detail"])
            self.assertEqual(failed["authors"][1]["caption_queue"],[])
            self.assertEqual(failed["intake_progress"],{"discovered":2,"settled":0,"pending":2})
            self.assertNotIn("private-diagnostic",json.dumps(failed))
            self.assertFalse(lib.list(LOCAL_OWNER))
            self.assertFalse(Staging(lib).list(LOCAL_OWNER)["items"])
            self.now+=timedelta(minutes=1)
            cookie_file.write_bytes(cookie_data)
            cookie_file.chmod(0o600)
            with patch.dict(os.environ,{"DOCSRC_INSTALLATION":str(self.state.parent/"wrong-state")}):
                os.environ.pop("DOCSRC_YOUTUBE_COOKIES_FILE",None)
                done=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertIsNone(done["error_code"],done.get("last_poll_error"))
            self.assertEqual(done["intake_progress"],{"discovered":2,"settled":2,"pending":0})
            self.assertEqual(self.calls,[B])
            self.assertEqual({(r["external_id"],r["coverage"]) for r in lib.list(LOCAL_OWNER)},
                             {(ONE,"transcript"),(TWO,"transcript")})
            self.assertNotIn("fixture-secret",json.dumps(done))
            self.assertNotIn(str(cookie_file),json.dumps(done))
            self.assertEqual(cookie_file.read_bytes(),cookie_data)
            self.assertEqual(len(scratch_paths),4)
            self.assertTrue(all(not p.exists() for p in scratch_paths))

    def test_unknown_live_status_is_not_replay_pending(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(days=8))])
        self.statuses[ONE]=None
        self.missing={ONE}
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            scheduler=Scheduler(Library(installation,db),get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition())
            failed=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(failed["error_code"],"youtube_retrieval_failed")
            self.assertIn("metadata is incomplete",failed["last_poll_error"]["detail"])
            self.assertTrue(failed["pending_batch"])
            self.assertEqual(failed["authors"][1]["caption_queue"],[])
            self.assertEqual(len(self.native),1)

    def test_nonfatal_auth_warning_with_valid_caption_metadata(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(days=8))])
        def downloader(argv,**kwargs):
            if "--dump-single-json" in argv:
                kwargs["stderr_path"].write_text("WARNING: [youtube] Sign in to confirm you’re not a bot.")
            return self.downloader(argv,**kwargs)
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition())
            result=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertIsNone(result["error_code"],result.get("last_poll_error"))
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"],"transcript")

    def test_metadata_output_limit_identifies_video_and_retains_batch_for_retry(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(days=8))])
        limits=[]

        def downloader(argv,**kwargs):
            limits.append(kwargs["limit"])
            if "--dump-single-json" not in argv:
                return self.downloader(argv,**kwargs)
            return bounded_stdout([sys.executable,"-c",
                "import json, sys\n"
                "print('WARNING: private provider diagnostic', file=sys.stderr)\n"
                "print(json.dumps({'id': sys.argv[1], 'live_status': 'not_live', 'subtitles': {'en': []}, "
                "'padding': 'x' * (8 * 1024**2)}))",ONE],**kwargs)

        with open_installation(self.state) as (installation,db), patch.dict(os.environ), \
             patch("docsrc.acquisition.transcripts.require"), \
             patch("docsrc.acquisition.transcripts.bounded_stdout",side_effect=downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            connector=scheduler.configure(LOCAL_OWNER,self.definition())["id"]
            with patch.dict(os.environ,{"DOCSRC_YOUTUBE_METADATA_MAX_MIB":"8"}):
                failed=scheduler.poll(LOCAL_OWNER,connector,author_url=B)
            error=failed["last_poll_error"]
            self.assertEqual((error["code"],error["step"],error["video_id"]),("youtube_output_limit","Video metadata",ONE))
            self.assertIn("yt-dlp video metadata output exceeded the 8 MiB limit",error["detail"])
            self.assertIn("DOCSRC_YOUTUBE_METADATA_MAX_MIB above 8",error["next_action"])
            self.assertEqual((error["item_index"],error["item_total"],error["intake_action"]),(1,1,"save"))
            self.assertIn("dardatech_platform.native_io.bounded_stdout:",error["failure_site"])
            self.assertNotIn("private provider diagnostic",json.dumps(failed))
            self.assertTrue(failed["pending_batch"])
            self.assertFalse(lib.list(LOCAL_OWNER))

            os.environ.pop("DOCSRC_YOUTUBE_METADATA_MAX_MIB",None)
            self.now+=timedelta(minutes=1)
            done=scheduler.poll(LOCAL_OWNER,connector,author_url=B)
            self.assertIsNone(done["error_code"],done.get("last_poll_error"))
            self.assertFalse(done["pending_batch"])
            self.assertEqual(self.calls,[B])
            self.assertEqual(limits,[8*1024**2,32*1024**2,8*1024**2])
            self.assertEqual([row["external_id"] for row in lib.list(LOCAL_OWNER)],[ONE])

    def test_backfill_downloader_error_reports_pending_and_retries_without_duplicate_discovery(self):
        self.raw[A]=feed(A,[(ONE,NOW-timedelta(days=2)),(TWO,NOW-timedelta(days=3)),(THREE,NOW)])
        definition=self.definition(caption_delay_seconds=3600)
        definition.settings["channels"][0].update(initial_mode="available",backfill_uploads=3)
        blocked=True
        def downloader(argv,**kwargs):
            if blocked and argv[-1].endswith(TWO) and "--write-subs" in argv:
                kwargs["stderr_path"].write_text("ERROR: HTTP Error 429: Too Many Requests (private-token)")
                raise NativeProcessError("yt-dlp",1)
            return self.downloader(argv,**kwargs)
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=downloader):
            lib=Library(installation,db)
            admission_classifier.configure(lib,LOCAL_OWNER,"reference",0,ClassifierSettings(enabled=True,allow_hosted=True))
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,definition)
            failed=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertTrue(failed["pending_batch"])
            self.assertEqual(failed["error_code"],"youtube_retrieval_failed")
            self.assertIn("caption download failed",failed["last_poll_error"]["detail"])
            self.assertIn("HTTP 429",failed["last_poll_error"]["detail"])
            self.assertNotIn("private-token",json.dumps(failed))
            self.assertEqual(failed["intake_progress"],{"discovered":3,"settled":1,"pending":1,"waiting_captions":1})
            self.assertEqual(failed["authors"][0]["intake_progress"],failed["intake_progress"])
            self.assertEqual(failed["acceptance"]["discovered"],3)
            self.assertEqual(failed["acceptance"]["accepted"],1)
            self.assertEqual(failed["classification"]["outcomes"]["archive"],2)
            self.assertEqual(failed["progress"]["pending_items"],[{"title":"Fixture "+TWO,
                "url":"https://www.youtube.com/watch?v="+TWO}])
            self.assertEqual({k:sum(b[k] for b in failed["poll_activity"]["buckets"]) for k in ("ok","failed","poll_errors")},
                             {"ok":1,"failed":0,"poll_errors":1})
            self.assertEqual([r["external_id"] for r in lib.list(LOCAL_OWNER)],[ONE])
            blocked=False
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            self.now+=timedelta(minutes=1)
            recovered=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertEqual(self.calls,[A]) # retry the exact retained batch, not another feed request
            self.assertIsNone(recovered["error_code"],recovered.get("last_poll_error"))
            self.assertEqual(recovered["intake_progress"],{"discovered":3,"settled":2,"pending":0,"waiting_captions":1})
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE,TWO})
            self.now+=timedelta(hours=1)
            done=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertEqual(done["intake_progress"],{"discovered":3,"settled":3,"pending":0})
            self.assertEqual(done["authors"][0]["acceptance"]["accepted"],3)
            self.assertEqual({(r["external_id"],r["coverage"]) for r in lib.list(LOCAL_OWNER)},
                             {(v,"transcript") for v in (ONE,TWO,THREE)})

    def test_archive_decisions_do_not_mean_saved_when_downloader_is_missing(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(days=8)),(TWO,NOW-timedelta(days=8))])
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require",
                side_effect=CoreError("missing")) as require, patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            admission_classifier.configure(lib,LOCAL_OWNER,"reference",0,ClassifierSettings(enabled=True,allow_hosted=True))
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition())
            failed=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(failed["classification"]["outcomes"]["archive"],2)
            self.assertEqual(failed["intake_progress"],{"discovered":2,"settled":0,"pending":2})
            self.assertEqual(failed["authors"][1]["intake_progress"],failed["intake_progress"])
            self.assertEqual(failed["acceptance"]["accepted"],0)
            self.assertTrue(failed["pending_batch"])
            self.assertIn("yt-dlp is not available",failed["last_poll_error"]["detail"])
            self.assertFalse(lib.list(LOCAL_OWNER))
            self.assertFalse(Staging(lib).list(LOCAL_OWNER)["items"])
            require.side_effect=None
            self.now+=timedelta(minutes=1)
            done=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertEqual(done["intake_progress"],{"discovered":2,"settled":2,"pending":0})
            self.assertEqual(done["acceptance"]["accepted"],2)
            self.assertEqual(self.calls,[B])
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE,TWO})

    def test_removed_video_is_staged_and_does_not_block_other_transcripts(self):
        self.raw[B]=feed(B,[(ONE,NOW-timedelta(days=8)),(TWO,NOW-timedelta(days=8))])
        def downloader(argv,**kwargs):
            if argv[-1].endswith(ONE):
                kwargs["stderr_path"].write_text("ERROR: This video has been removed by the uploader.")
                raise NativeProcessError("yt-dlp",1)
            return self.downloader(argv,**kwargs)
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition())
            result=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertIsNone(result["error_code"],result.get("last_poll_error"))
            self.assertEqual(result["intake_progress"],{"discovered":2,"settled":2,"pending":0})
            self.assertEqual(result["counts"],{"replayed":0,"staged":1,"saved":1})
            self.assertEqual(Staging(lib).list(LOCAL_OWNER)["items"][0]["retrieval"],"failed")
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{TWO})

    def test_channel_url_normalization(self):
        for value, expected in (
                (A, A),
                ("https://youtube.com/channel/"+A+"/streams?options=x#top", A),
                (" https://www.youtube.com/@TraderXO/streams?si=x#top ", "https://www.youtube.com/@TraderXO"),
                ("youtube.com/@TraderXO/videos?options=https://example.org", "https://www.youtube.com/@TraderXO"),
                ("https://m.youtube.com/c/Fixture/videos/", "https://www.youtube.com/c/Fixture"),
                ("http://youtube.com/user/Fixture/about", "https://www.youtube.com/user/Fixture")):
            with self.subTest(value=value):
                self.assertEqual(youtube_channel_locator(value),expected)
        for value in ("https://youtube.com.evil/@fixture","https://youtube.com/watch?v=fixture",
                      "https://youtu.be/fixture","https://youtube.com/playlist?list=fixture",
                      "https://youtube.com/@fixture/status/a","https://youtube.com/@fixture%2fstreams",
                      "https://youtube.com/@fixture/../streams","https://user@youtube.com/@fixture"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                youtube_channel_locator(value)

    def test_configure_resolves_handle_once_and_persists_canonical_id(self):
        metadata={"_type":"playlist","id":A,"channel_id":A,"channel":"Fixture Channel","uploader_id":"@TraderXO",
                  "channel_url":"https://www.youtube.com/channel/"+A,"entries":[]}
        definition=self.definition()
        definition.settings["channels"][0]["channel_id"]="https://youtube.com/@TraderXO/streams?si=x#top"
        definition.settings["channels"][1]["channel_id"]="https://youtube.com/channel/"+B+"/videos?si=y"
        with open_installation(self.state) as (installation,db), patch(
                "docsrc.acquisition.media_native.require"), patch(
                "docsrc.acquisition.media_native.bounded_stdout",return_value=json.dumps(metadata).encode()) as probe:
            scheduler=Scheduler(Library(installation,db),get=self.get,clock=lambda:self.now)
            saved=scheduler.configure(LOCAL_OWNER,definition)
            self.assertFalse(saved["enabled"])
            self.assertEqual(tuple(db.execute("SELECT display_name,profile_url FROM endpoint_profiles").fetchone()),
                             ("Fixture Channel","https://www.youtube.com/@TraderXO"))
            self.assertEqual([x["channel_id"] for x in saved["definition"]["settings"]["channels"]],[A,B])
            self.assertEqual(probe.call_count,1)
            argv=probe.call_args.args[0]
            self.assertEqual(argv[-1],"https://www.youtube.com/@TraderXO/about")
            for flag in ("--ignore-config","--skip-download","--no-cookies","--flat-playlist"):
                self.assertIn(flag,argv)
            self.assertEqual(argv[argv.index("--playlist-items")+1],"0")
            reread=scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(saved["definition"]),
                                       expected_revision=saved["revision"])
            self.assertEqual(reread["revision"],saved["revision"])
            self.assertEqual(probe.call_count,1)

    def test_failed_or_duplicate_resolution_is_atomic(self):
        definition=self.definition()
        definition.settings["channels"][0]["channel_id"]="https://youtube.com/@fixture"
        definition.settings["channels"][1]["channel_id"]="https://youtube.com/c/other"
        with open_installation(self.state) as (installation,db):
            scheduler=Scheduler(Library(installation,db),get=self.get,clock=lambda:self.now)
            with patch("docsrc.connectors.youtube.resolve_youtube_channel",return_value=(A,{})):
                with self.assertRaisesRegex(ValueError,"duplicate watched channel"):
                    scheduler.configure(LOCAL_OWNER,definition)
            self.assertEqual(scheduler.list(LOCAL_OWNER),[])
            for metadata in ({"_type":"video","channel_id":A},
                             {"_type":"playlist","channel_id":"invalid"},
                             {"_type":"playlist","channel_id":A,"channel_url":"https://youtube.com/channel/"+B}):
                with patch("docsrc.acquisition.media_native.require"), patch(
                        "docsrc.acquisition.media_native.bounded_stdout",return_value=json.dumps(metadata).encode()):
                    with self.assertRaisesRegex(CoreError,"Could not resolve"):
                        scheduler.configure(LOCAL_OWNER,definition)
                self.assertEqual(scheduler.list(LOCAL_OWNER),[])

    def test_configuration_lookup_cannot_overwrite_concurrent_edit(self):
        with open_installation(self.state) as (installation,db):
            scheduler=Scheduler(Library(installation,db),get=self.get,clock=lambda:self.now)
            definition=self.definition()
            saved=scheduler.configure(LOCAL_OWNER,definition)
            proposed=self.definition()
            proposed.settings["channels"][1]["channel_id"]="https://youtube.com/@fixture"
            steps=scheduler.configure_steps(LOCAL_OWNER,proposed,expected_revision=saved["revision"])
            pending=next(steps)
            self.assertIsInstance(pending,IO)
            with patch("docsrc.connectors.youtube.resolve_youtube_channel",return_value=(B,{})):
                resolved=pending.work()
            definition.settings["caption_delay_seconds"]=3600
            updated=scheduler.configure(LOCAL_OWNER,definition,expected_revision=saved["revision"])
            with self.assertRaises(Conflict):
                steps.send(resolved)
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["revision"],updated["revision"])
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["definition"]["settings"]["caption_delay_seconds"],3600)

    def test_bounded_backfill_and_removal_preserve_other_checkpoint_and_content(self):
        from docsrc.core.source_directory import list_sources
        self.raw[A]=feed(A,[(ONE,NOW-timedelta(days=3)),(TWO,NOW-timedelta(days=8))])
        # The provider maximum is the entire feed, not a 90-day time limit.
        self.raw[B]=feed(B,[(THREE,NOW-timedelta(days=400))])
        definition=self.definition()
        definition.settings["caption_delay_seconds"]=30*3600
        definition.settings["channels"][0].update(initial_mode="backfill",backfill_days=7)
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,definition)
            self.assertEqual(cfg["authors"][0]["backfill_days"],7)
            self.assertEqual(cfg["authors"][0]["initial_mode"],"backfill")
            polled=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertIsNone(polled["error_code"],polled.get("last_poll_error"))
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE})
            polled=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=B)
            self.assertIsNone(polled["error_code"],polled.get("last_poll_error"))
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE,THREE})
            self.now+=timedelta(hours=1)
            proposed=ScheduleDefinition.model_validate(polled["definition"])
            proposed.settings["channels"][0]["backfill_days"]=30
            with self.assertRaisesRegex(ValueError,"initial collection is fixed"):
                scheduler.configure(LOCAL_OWNER,proposed,expected_revision=polled["revision"])
            proposed.settings["channels"].pop(0)
            removed=scheduler.configure(LOCAL_OWNER,proposed,expected_revision=polled["revision"])
            self.assertEqual([a["channel_id"] for a in removed["authors"]],[B])
            self.assertEqual(removed["authors"][0]["last_completed_end"],polled["authors"][1]["last_completed_end"])
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE,THREE})
            endpoints=[ep for source in list_sources(db,LOCAL_OWNER,"reference")["items"] for ep in source["endpoints"]]
            self.assertEqual(next(ep["status"] for ep in endpoints if ep["locator"]=="https://www.youtube.com/channel/"+A),"removed")
        for mode,days in (("backfill",None),("from_now",7),("backfill",0),("backfill",91)):
            with self.subTest(mode=mode,days=days),self.assertRaises(ValueError):
                YouTubeSettings(channels=[{"channel_id":A,"initial_mode":mode,"backfill_days":days}])

    def test_upload_count_backfill_only_selects_newest_and_then_monitors_new_uploads(self):
        old, recent, middle, fresh, reappeared = ("a"*11,"b"*11,"c"*11,"d"*11,"e"*11)
        self.raw[A]=feed(A,[(old,NOW-timedelta(days=400)),(recent,NOW-timedelta(days=1)),
                            (middle,NOW-timedelta(days=200))])
        definition=self.definition()
        definition.settings["channels"][0].update(initial_mode="available",backfill_uploads=2)
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,definition)
            self.assertEqual(cfg["authors"][0]["backfill_uploads"],2)
            first=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertIsNone(first["error_code"],first.get("last_poll_error"))
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{recent,middle})
            self.assertTrue(first["authors"][0]["window_summary"]["initial_backfill"])
            self.now+=timedelta(hours=1)
            self.raw[A]=feed(A,[(fresh,self.now),(reappeared,NOW-timedelta(days=3)),(old,NOW-timedelta(days=400))])
            restarted=Scheduler(lib,get=self.get,clock=lambda:self.now)
            second=restarted.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertIsNone(second["error_code"],second.get("last_poll_error"))
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{recent,middle,fresh})
            updated=ScheduleDefinition.model_validate(second["definition"])
            updated.settings["channels"][0]["backfill_uploads"]=15
            with self.assertRaisesRegex(ValueError,"initial collection is fixed"):
                restarted.configure(LOCAL_OWNER,updated,expected_revision=second["revision"])
        for mode,count in (("available",0),("available",16),("available",1.5),("from_now",1),("backfill",1)):
            with self.subTest(mode=mode,count=count),self.assertRaises(ValueError):
                YouTubeSettings(channels=[{"channel_id":A,"initial_mode":mode,"backfill_uploads":count}])

    def test_upload_count_backfill_caps_initial_feed_at_15_and_preserves_pending(self):
        definition=self.definition(caption_delay_seconds=3600)
        definition.settings["channels"][0].update(initial_mode="available",backfill_uploads=15)
        entries=[(str(i).zfill(11),NOW-timedelta(minutes=i)) for i in range(16)]
        self.raw[A]=feed(A,list(reversed(entries)))
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,definition)
            first=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertIsNone(first["error_code"],first.get("last_poll_error"))
            self.assertEqual(first["authors"][0]["pending_captions"],15)
            self.assertEqual(first["intake_progress"]["discovered"],15)
            self.assertEqual(first["authors"][0]["acceptance"]["discovered"],15)
            self.assertEqual(self.native,[])
            self.now+=timedelta(hours=1)
            self.raw[A]=feed(A,[entries[-1]]) # Selected uploads roll out of the feed.
            restarted=Scheduler(lib,get=self.get,clock=lambda:self.now)
            second=restarted.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertIsNone(second["error_code"],second.get("last_poll_error"))
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{sid for sid,_ in entries[:15]})
            self.assertEqual(second["intake_progress"],{"discovered":15,"settled":15,"pending":0})
            self.assertEqual(second["authors"][0]["acceptance"]["accepted"],15)

    def test_existing_channel_state_without_backfill_field_remains_readable(self):
        self.raw[A]=feed(A,[(ONE,NOW)])
        with open_installation(self.state) as (installation,db), patch("docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.downloader):
            lib=Library(installation,db)
            scheduler=Scheduler(lib,get=self.get,clock=lambda:self.now)
            cfg=scheduler.configure(LOCAL_OWNER,self.definition())
            before=scheduler.poll(LOCAL_OWNER,cfg["id"],author_url=A)
            self.assertIsNone(before["error_code"])
            # Mimic a definition persisted by the previous release: channel
            # initial modes exist, but no channel has a backfill_days field.
            with db:
                stored=json.loads(db.execute("SELECT definition FROM connector_instances WHERE id=?",(cfg["id"],)).fetchone()[0])
                for channel in stored["settings"]["channels"]:
                    channel.pop("backfill_days",None)
                    channel.pop("backfill_uploads",None)
                db.execute("UPDATE connector_instances SET definition=? WHERE id=?",(json.dumps(stored),cfg["id"]))
            reread=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(reread["authors"][0]["backfill_days"],None)
            self.assertIsNone(reread["authors"][0]["backfill_uploads"])
            self.assertEqual(reread["authors"][0]["last_completed_end"],before["authors"][0]["last_completed_end"])
            updated=ScheduleDefinition.model_validate(reread["definition"])
            updated.settings["channels"][0]["priority"]=True
            after=scheduler.configure(LOCAL_OWNER,updated,expected_revision=reread["revision"])
            self.assertEqual(after["authors"][0]["last_completed_end"],before["authors"][0]["last_completed_end"])
            self.assertEqual(after["authors"][1]["initial_mode"],"available")
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{ONE})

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
