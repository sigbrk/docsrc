"""Preserve version provenance and exact receipts while retiring media copies."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docsrc.core.commands import CoreError, Conflict, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
from docsrc.core import video_retention


class ManualVideoRetentionTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state"
        initialize(self.state, Path(directory.name) / "library")

    def save_video(self, library, sid, *, transcribed=True, manual=True, media=b"fixture video"):
        source=f"https://x.com/fixture/status/{sid}"
        url=f"https://video.twimg.com/fixture/{sid}.mp4"
        source_bytes=Artifact("media","fixture.mp4","video/mp4",media)
        video=Artifact("media",source_bytes.digest+".mp4",source_bytes.media_type,media)
        ref="docsrc-asset:"+video.digest
        capture=Artifact("provenance","observation.json","application/json",
                         json.dumps({"media":[{"url":url,"requested_url":url,"local_path":ref}]}).encode())
        captions=Artifact("provenance","x-caption-info.json","application/json",
                          json.dumps({"outcomes":[{"status":"transcribed" if transcribed else "transcription_failed",
                                                   "video_sha256":video.digest}]}).encode())
        identity=Artifact("tweet_identity","identity.json","application/json",json.dumps({"status_id":sid,"author_key":"fixture"}).encode())
        transcript=Artifact("transcript","x-video-1-transcript.json","application/json",b'{"text":"Verified transcript"}')
        data=f"![[{ref}|600]]\n\nVerified transcript\n\n[Original media]({ref})\n".encode()
        assets=(video,capture,captions,identity,transcript) if transcribed else (video,capture,captions,identity)
        packet=DocumentPacket(DocumentIdentity("tweet_status",sid),DocumentMetadata("Fixture video",source_url=source),
                             data,assets,"partial",Provenance("native-tweet-fetch",datetime.now(timezone.utc)),
                             large_media_override=manual)
        return library.save(LOCAL_OWNER,IntakeRequest("video-"+sid,"reference",AdmissionPolicy.AUTO_SAVE,packet))

    def test_expiry_preserves_transcript_receipt_and_other_archived_videos(self):
        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            receipt=self.save_video(library,"12345")
            permanent=self.save_video(library,"12346",transcribed=False,media=b"retryable video")
            self.assertEqual(video_retention.inventory(db)["files"],2)
            temp=db.execute("SELECT * FROM observation_artifacts WHERE role='temporary_video'").fetchone()
            path=installation.library/temp["path"]
            self.assertTrue(path.is_file())
            self.assertEqual(library.temporary_videos(LOCAL_OWNER,"reference",(receipt.version_id,)),
                             {receipt.version_id:[temp["name"]]})
            self.assertEqual(library.read_artifact(LOCAL_OWNER,receipt.document_id,receipt.version_id,
                                                  "temporary_video",temp["name"]),b"fixture video")
            now=datetime.now(timezone.utc)
            video_retention.maintain(library,now=now+timedelta(days=6))
            self.assertTrue(path.is_file())
            # Simulate an interruption after the registry commits the cleanup intent.
            with patch.object(library,"_cleanup",side_effect=OSError("interrupted unlink")):
                with self.assertRaises(OSError):
                    video_retention.maintain(library,now=now+timedelta(days=8))
            self.assertTrue(path.is_file())
        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            video_retention.maintain(library,now=now+timedelta(days=8))
            self.assertFalse(path.exists())
            self.assertEqual(library.receipt(LOCAL_OWNER,"reference","video-12345"),receipt)
            note=library.read_markdown(LOCAL_OWNER,receipt.document_id)
            self.assertIn(b"Verified transcript",note)
            self.assertNotIn(b"docsrc-asset:",note)
            self.assertEqual(library.read_artifact(LOCAL_OWNER,receipt.document_id,receipt.version_id,
                                                  "transcript","x-video-1-transcript.json"),b'{"text":"Verified transcript"}')
            with self.assertRaises(CoreError):
                library.read_artifact(LOCAL_OWNER,receipt.document_id,receipt.version_id,"temporary_video",temp["name"])
            self.assertEqual(library.receipt(LOCAL_OWNER,"reference","video-12346"),permanent)
            inventory=video_retention.inventory(db)
            self.assertEqual((inventory["files"],inventory["archived"],inventory["bytes"]),(1,1,len(b"retryable video")))

    def test_keep_then_confirm_purge_preserves_shared_and_unapproved_files(self):
        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            self.assertEqual(video_retention.configure(self.state,None,0),{"days":None,"revision":1})
            self.save_video(library,"12345")
            archived=self.save_video(library,"12346",manual=False)
            future=datetime.now(timezone.utc)+timedelta(days=100)
            video_retention.maintain(library,now=future)
            inventory=video_retention.inventory(db)
            self.assertEqual((inventory["files"],inventory["bytes"],inventory["archived"]),(1,len(b"fixture video"),1))
            self.assertTrue(inventory["items"][0]["saved_at"])
            stale=video_retention.purge(library)
            self.save_video(library,"12347",media=b"purge me")
            with self.assertRaises(Conflict):
                video_retention.purge(library,confirm=stale["digest"])
            approved=video_retention.purge(library)
            self.assertEqual(approved["files"],2)
            self.assertTrue(video_retention.purge(library,confirm=approved["digest"])["queued"])
            self.save_video(library,"12348",media=b"new capture")
            for _ in range(2):
                video_retention.maintain(library,now=future)
            inventory=video_retention.inventory(db)
            self.assertEqual((inventory["files"],inventory["archived"],inventory["retained"],inventory["queued"]),(2,1,1,0))
            self.assertEqual(library.receipt(LOCAL_OWNER,"reference","video-12346"),archived)
            self.assertEqual(video_retention.purge(library)["files"],1)
