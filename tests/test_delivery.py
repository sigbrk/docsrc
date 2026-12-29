"""Real registry/filesystem delivery tests using only disposable synthetic inputs."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from docsrc.core import delivery
from docsrc.core.catalog import Catalog
from docsrc.core.collection_transfer import (
    activate_transfer,commit_transfer,export_transfer,import_transfer,plan_transfer,
)
from docsrc.core.collections import create_collection,local_collection_actor
from docsrc.core.commands import Conflict,CoreError,IntegrityError,IntakeRequest
from docsrc.core.deletion import delete,plan_delete,withdraw
from docsrc.core.installation import initialize,open_installation
from docsrc.core.library import Library
from docsrc.core.models import (
    AdmissionPolicy,Artifact,DocumentMetadata,DocumentPacket,Provenance,DocumentIdentity,fingerprint,
)
from docsrc.core.staging import Staging
from docsrc.server.auth import AuthenticationError


def command(collection: str, key: str, text: str, *, request: str | None=None,
            admission=AdmissionPolicy.AUTO_SAVE) -> IntakeRequest:
    now=datetime.now(timezone.utc)
    value=DocumentPacket(DocumentIdentity("fixture",key),DocumentMetadata("Fixture "+key),
        ("# "+text+"\n").encode(),(Artifact("original","original.txt","text/plain",text.encode()),),
        "full_text",Provenance("fixture",now))
    return IntakeRequest(request or key,collection,admission,value)


def start(lib,actor,collection,name,backfill="from_now"):
    return delivery.create_subscription(lib,actor,collection,name,backfill)


def ack(lib,sub,leased,*,id=None,now=None):
    event=leased["event"]
    return delivery.acknowledge(lib,sub,event["id"],leased["lease_id"],id or uuid4().hex,
                                event["event_digest"],event["manifest_digest"],now=now)


class DeliveryTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.state=self.root/"state"
        self.notes=self.root/"notes"
        initialize(self.state,self.notes,collection="biology")
        with open_installation(self.state) as (i,db):
            create_collection(db,"finance",library=i.library)

    def test_source_metadata_defaults_on_and_tracks_each_subscription(self):
        with open_installation(self.state) as (i, db):
            lib=Library(i, db)
            actor=local_collection_actor(db, "biology")
            feed=start(lib,actor,"biology","desk")
            self.assertTrue(feed["share_source_metadata"])
            other=delivery.create_subscription(lib,actor,"biology","other","from_now",share_source_metadata=False)
            self.assertFalse(other["share_source_metadata"])
            self.assertEqual(delivery.source_directory(lib,feed["id"])["items"],{})
            with self.assertRaises(Conflict):
                delivery.source_directory(lib,other["id"])
            change=delivery.configure_subscription(lib,actor,"biology",feed["id"],feed["revision"],
                filter=feed["filter"],share_source_metadata=False)
            with self.assertRaises(Conflict):
                delivery.configure_subscription(lib,actor,"biology",feed["id"],feed["revision"],
                    filter=feed["filter"],share_source_metadata=True)
            delivery.configure_subscription(lib,actor,"biology",feed["id"],change["revision"],filter="archived")
        with open_installation(self.state) as (i, db):
            lib=Library(i, db)
            feeds=delivery.list_subscriptions(lib,actor,"biology")
            self.assertEqual([f["share_source_metadata"] for f in feeds],[False,False])
            delivery.configure_subscription(lib,actor,"biology",feed["id"],feeds[0]["revision"],
                filter="archived",share_source_metadata=True)
            self.assertEqual([f["share_source_metadata"] for f in delivery.list_subscriptions(lib,actor,"biology")],[True,False])

    def test_large_video_legacy_lease_is_replaced_without_changing_old_ack(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            actor = local_collection_actor(db, "biology")
            original = start(lib, actor, "biology", "original")["id"]
            pending = start(lib, actor, "biology", "pending")["id"]
            command_obj = command("biology", "video", "Transcript remains")
            video = Artifact("media", "large.mp4", "video/mp4", b"large fixture")
            small = Artifact("media", "small.mp4", "video/mp4", b"short")
            packet = replace(command_obj.input, assets=(*command_obj.input.assets, video, small))
            saved = lib.save(actor, replace(command_obj, input=packet))
            with patch.object(delivery, "forward_video_limit", return_value=1024):
                legacy_ack_lease = delivery.pull(lib, original)
                receipt = ack(lib, original, legacy_ack_lease)
                legacy_pending = delivery.pull(lib, pending)
                index = next(n for n, item in enumerate(legacy_pending["artifacts"]) if item["name"] == video.name)
                self.assertEqual(delivery.read_artifact(
                    lib, pending, legacy_pending["event"]["id"], legacy_pending["lease_id"], index
                ), video.data)
            with patch.object(delivery, "forward_video_limit", return_value=len(small.data)):
                lease = delivery.pull(lib, pending)
            event = lease["event"]
            self.assertEqual(event["id"], legacy_pending["event"]["id"])
            self.assertNotEqual(lease["lease_id"], legacy_pending["lease_id"])
            self.assertNotEqual(event["manifest_digest"], legacy_pending["event"]["manifest_digest"])
            self.assertEqual(event["manifest_digest"], fingerprint(lease["artifacts"]))
            self.assertEqual(event["assessment"]["extensions"]["delivery_media/v1"]["omitted_large_videos"], 1)
            self.assertEqual({item["name"] for item in lease["artifacts"]},
                             {"document.md", "original.txt", "small.mp4"})
            self.assertEqual(delivery.pull(lib, pending), lease)
            self.assertEqual(ack(lib, original, legacy_ack_lease, id=receipt["ack_id"]), receipt)
            with self.assertRaises(Conflict):
                ack(lib, pending, legacy_pending)
            with self.assertRaises(Conflict):
                delivery.read_artifact(lib, pending, event["id"], legacy_pending["lease_id"], index)
            self.assertEqual(ack(lib, pending, lease)["status"], "acked")
            archived_video = next(item for item in lib._artifacts(saved.version_id) if item["name"] == video.name)
            self.assertEqual(lib._path(archived_video["path"]).read_bytes(), video.data)
            with db:
                db.execute("BEGIN IMMEDIATE")
                delivery.register_revocation(lib,"biology",event["source_id"],saved.version_id,"withdraw")
            self.assertEqual(delivery.pull(lib, pending)["event"]["manifest_digest"], event["manifest_digest"])
            self.assertEqual(delivery.pull(lib, original)["event"]["manifest_digest"],
                             legacy_ack_lease["event"]["manifest_digest"])

    def test_library_forward_routes_to_all_matching_feeds_or_holds_the_version(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            bio=local_collection_actor(db,"biology")
            fin=local_collection_actor(db,"finance")
            saved=lib.save(bio,command("biology","article","Private article"),delivery_enabled=False)
            version=((saved.document_id,saved.version_id),)
            held=delivery.forward_archived(lib,bio,"biology",version)
            self.assertEqual(held["waiting_for_consumer"],1)
            filtered=delivery.create_subscription(lib,bio,"biology","filtered","from_now",filter="relevant")
            self.assertEqual(delivery.forward_archived(lib,bio,"biology",version)["waiting_for_consumer"],1)
            first=start(lib,bio,"biology","first")
            second=start(lib,bio,"biology","second")
            delivery.control_subscription(lib,bio,"biology",second["id"],second["revision"],"pause")
            revoked=start(lib,bio,"biology","revoked")
            delivery.control_subscription(lib,bio,"biology",revoked["id"],revoked["revision"],"revoke")
            other=start(lib,fin,"finance","other")
            result=delivery.forward_archived(lib,bio,"biology",version)
            self.assertEqual((result["queued"],result["filtered"],result["waiting_for_consumer"]),(2,1,0))
            self.assertEqual({r[0] for r in db.execute("SELECT subscription_id FROM consumer_deliveries")},
                             {first["id"],second["id"]})
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_waiting").fetchone()[0],0)
            self.assertEqual(delivery.forward_archived(lib,bio,"biology",version)["already_offered"],2)
            self.assertIsNone(delivery.pull(lib,filtered["id"])["event"])
            self.assertIsNone(delivery.pull(lib,other["id"])["event"])

    def test_library_forward_reenters_waiting_after_its_only_offer_is_revoked(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            bio=local_collection_actor(db,"biology")
            saved=lib.save(bio,command("biology","article","Private article"),delivery_enabled=False)
            version=((saved.document_id,saved.version_id),)
            original=start(lib,bio,"biology","original")
            self.assertEqual(delivery.forward_archived(lib,bio,"biology",version)["queued"],1)
            delivery.control_subscription(lib,bio,"biology",original["id"],original["revision"],"revoke")
            delivery.create_subscription(lib,bio,"biology","filtered","from_now",filter="relevant")
            self.assertEqual(delivery.forward_archived(lib,bio,"biology",version)["waiting_for_consumer"],1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_waiting").fetchone()[0],1)
            replacement=start(lib,bio,"biology","replacement")
            self.assertEqual(delivery.forward_archived(lib,bio,"biology",version)["queued"],1)
            self.assertEqual(delivery.pull(lib,replacement["id"])["event"]["version_id"],saved.version_id)

    def test_library_forward_keeps_pending_visible_after_another_feed_acknowledges(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            bio=local_collection_actor(db,"biology")
            first=start(lib,bio,"biology","first")["id"]
            second=start(lib,bio,"biology","second")["id"]
            saved=lib.save(bio,command("biology","article","Private article"),delivery_enabled=False)
            version=((saved.document_id,saved.version_id),)
            self.assertEqual(delivery.forward_archived(lib,bio,"biology",version)["queued"],2)
            ack(lib,first,delivery.pull(lib,first))
            repeat=delivery.forward_archived(lib,bio,"biology",version)
            self.assertEqual((repeat["queued"],repeat["already_pending"],repeat["already_delivered"]),(0,1,1))
            catalog=Catalog(lib)
            self.assertEqual(catalog.dashboard_state("biology",saved.document_id)["forwarding_state"],"queued")
            ack(lib,second,delivery.pull(lib,second))
            self.assertEqual(catalog.dashboard_state("biology",saved.document_id)["forwarding_state"],"forwarded")

    def test_atomic_events_independent_consumers_and_exact_history(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            bio=local_collection_actor(db,"biology")
            fin=local_collection_actor(db,"finance")
            one=start(lib,bio,"biology","research")["id"]
            two=start(lib,bio,"biology","second")["id"]
            other=start(lib,fin,"finance","finance")["id"]
            saved=lib.save(bio,command("biology","paper","first version"))
            previous=lib.read_markdown(bio,saved.document_id,"biology")
            duplicate=lib.save(bio,command("biology","paper","first version",request="duplicate"))
            self.assertEqual(duplicate.version_id,saved.version_id)
            Staging(lib).stage(bio,command("biology","private","not released",admission=AdmissionPolicy.STAGE))
            lib.save(fin,command("finance","report","finance-only"))
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries").fetchone()[0],3)
            first=delivery.pull(lib,one)
            self.assertEqual(delivery.pull(lib,one),first)
            self.assertEqual(first["event"]["version_id"],saved.version_id)
            self.assertEqual(first["event"]["manifest_digest"],fingerprint(first["artifacts"]))
            self.assertEqual(first["event"]["origin_installation"],i.id)
            # Replacement archives the old bytes without changing the
            # event/manifest identity or breaking an existing consumer lease.
            new=lib.save(bio,command("biology","paper","second version",request="replacement"))
            for idx,entry in enumerate(first["artifacts"]):
                payload=delivery.read_artifact(lib,one,first["event"]["id"],first["lease_id"],idx)
                self.assertEqual(hashlib.sha256(payload).hexdigest(),entry["sha256"])
                if entry["role"]=="markdown":
                    self.assertEqual(payload,previous)
            second=delivery.pull(lib,two)
            self.assertEqual(second["event"],first["event"])
            self.assertNotEqual(second["lease_id"],first["lease_id"])
            with self.assertRaises(Conflict):
                delivery.read_artifact(lib,two,first["event"]["id"],first["lease_id"],0)
            with self.assertRaises(CoreError):
                delivery.read_artifact(lib,other,first["event"]["id"],first["lease_id"],0)
            with self.assertRaises(Conflict):
                delivery.acknowledge(lib,one,first["event"]["id"],first["lease_id"],uuid4().hex,
                                     "0"*64,first["event"]["manifest_digest"])
            receipt=ack(lib,one,first)
            self.assertEqual(ack(lib,one,first,id=receipt["ack_id"]),receipt)
            from docsrc.core.overview import activity
            pulse=activity(lib,bio,"biology")
            self.assertEqual(sum(b["acknowledged"] for b in pulse["buckets"]),1)
            consumers={c["name"]:c for c in pulse["consumers"]}
            self.assertEqual(set(consumers),{"research","second"})
            self.assertEqual(consumers["research"]["acknowledged"],1)
            self.assertIsNotNone(consumers["research"]["last_ack_at"])
            self.assertEqual(consumers["second"]["counts"]["leased"],1)
            self.assertEqual(consumers["second"]["acknowledged"],0)
            self.assertEqual(sum(b["acknowledged"] for b in activity(lib,fin,"finance")["buckets"]),0)
            self.assertEqual(delivery.pull(lib,two),second)
            replacement=delivery.pull(lib,one)["event"]
            self.assertEqual(replacement["version_id"],new.version_id)
            self.assertEqual(replacement["prior_version_id"],saved.version_id)
            self.assertEqual(delivery.event_status(lib,one,first["event"]["id"])["access_state"],"available")
            self.assertEqual(delivery.pull(lib,other)["event"]["collection"],"finance")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_recovery_lease_expiry_backoff_and_backfill(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);bio=local_collection_actor(db,"biology")
            old=lib.save(bio,command("biology","one","old"))
            current=lib.save(bio,command("biology","one","current",request="current"))
            first=start(lib,bio,"biology","current","current")["id"]
            new=start(lib,bio,"biology","new","from_now")["id"]
            self.assertIsNone(delivery.pull(lib,new)["event"])
            # Publication and event registration are atomic even if delivery
            # enqueue fails after exact file publication.
            pending=command("biology","two","interrupted")
            with patch("docsrc.core.delivery.register_accepted",side_effect=RuntimeError("fixture failure")):
                with self.assertRaises(RuntimeError):
                    lib.save(bio,pending)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],2)
            lib.recover()
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],3)
            self.assertEqual(lib.save(bio,pending).status,"saved")
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],3)
            now=datetime.now(timezone.utc)+timedelta(seconds=1)
            lease=delivery.pull(lib,first,now=now)
            self.assertEqual(lease["event"]["version_id"],current.version_id)
            self.assertNotEqual(lease["event"]["version_id"],old.version_id)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.assertEqual(delivery.pull(lib,first,now=now),lease)
            future=now+timedelta(seconds=delivery.LEASE_SECONDS+1)
            replacement=delivery.pull(lib,first,now=future)
            self.assertEqual(replacement["event"],lease["event"])
            self.assertNotEqual(replacement["lease_id"],lease["lease_id"])
            with self.assertRaises(Conflict):
                ack(lib,first,lease,now=future)
            retry=delivery.retry(lib,first,replacement["event"]["id"],replacement["lease_id"],now=future)
            self.assertIsNone(delivery.pull(lib,first,now=future)["event"])
            self.assertEqual(delivery.pull(lib,first,now=future)["next_due_at"],retry["due_at"])
            later=future+timedelta(seconds=10)
            again=delivery.pull(lib,first,now=later)
            self.assertEqual(again["attempt"],3)
            self.assertEqual(ack(lib,first,again,now=later)["status"],"acked")

    def test_withdraw_delete_and_subscription_revocation(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);bio=local_collection_actor(db,"biology")
            first=start(lib,bio,"biology","one")["id"]
            other=start(lib,bio,"biology","two")["id"]
            saved=lib.save(bio,command("biology","source","private-content-marker"))
            one=delivery.pull(lib,first);two=delivery.pull(lib,other)
            receipt=ack(lib,first,one)
            withdraw(lib,bio,saved.document_id,saved.version_id,"biology")
            with self.assertRaises(Conflict):
                delivery.read_artifact(lib,other,two["event"]["id"],two["lease_id"],0)
            with self.assertRaises(Conflict):
                ack(lib,other,two)
            self.assertEqual(ack(lib,first,one,id=receipt["ack_id"]),receipt)
            self.assertEqual(delivery.event_status(lib,first,one["event"]["id"])["access_state"],"revoked")
            rev=delivery.pull(lib,first)
            self.assertEqual(rev["event"]["kind"],"withdraw")
            self.assertEqual(rev["event"]["accepted_event_id"],one["event"]["id"])
            self.assertEqual(rev["event"]["manifest_digest"],one["event"]["manifest_digest"])
            self.assertNotEqual(rev["event"]["event_digest"],one["event"]["event_digest"])
            self.assertEqual(rev["artifacts"],[])
            # ACK changes invalidate a previously displayed deletion plan.
            stale=plan_delete(lib,bio,saved.document_id,"biology")
            ack(lib,first,rev)
            with self.assertRaises(Conflict):
                delete(lib,bio,saved.document_id,stale["digest"],"biology")
            plan=plan_delete(lib,bio,saved.document_id,"biology")
            self.assertTrue(plan["can_delete"],plan["blockers"])
            delete(lib,bio,saved.document_id,plan["digest"],"biology")
            tombstone=delivery.pull(lib,first)
            self.assertEqual(tombstone["event"]["kind"],"delete")
            self.assertEqual(tombstone["artifacts"],[])
            self.assertEqual(tombstone["event"]["accepted_event_id"],one["event"]["id"])
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],0)
            self.assertNotIn("private-content-marker",str([dict(r) for r in db.execute("SELECT * FROM delivery_events")]))
            self.assertEqual(ack(lib,first,tombstone)["status"],"acked")
            token=delivery.issue_token(lib,bio,"biology",other)["token"]
            self.assertEqual(delivery.authorize_consumer(db,other,trusted=False,token=token)["id"],other)
            row=next(x for x in delivery.list_subscriptions(lib,bio,"biology") if x["id"]==other)
            delivery.control_subscription(lib,bio,"biology",other,row["revision"],"revoke")
            for credential in (token,None):
                with self.assertRaises(AuthenticationError):
                    delivery.authorize_consumer(db,other,trusted=True,token=credential)

    def test_manual_library_forward_audit_and_permanent_feed_deletion(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);bio=local_collection_actor(db,"biology")
            first=start(lib,bio,"biology","chosen")
            other=start(lib,bio,"biology","unselected")
            filtered=delivery.create_subscription(lib,bio,"biology","filtered","from_now",filter="relevant")
            original=lib.save(bio,command("biology","source","Original"),delivery_enabled=False)
            current=lib.save(bio,command("biology","source","Revised",request="revision"),delivery_enabled=False)
            selection=((current.document_id,current.version_id),)
            targets=((first["id"],first["revision"]),(filtered["id"],filtered["revision"]))
            with self.assertRaises(Conflict):
                delivery.forward_archived(lib,bio,"biology",((original.document_id,original.version_id),),targets)
            with self.assertRaises(Conflict):
                delivery.forward_archived(lib,bio,"biology",selection,((first["id"],first["revision"]+1),))
            with self.assertRaises(Conflict):
                delivery.forward_archived(lib,bio,"biology",(*selection,(uuid4().hex,uuid4().hex)),targets)
            self.assertEqual(delivery.delivery_audit(lib,bio,"biology")["items"],[])

            self.assertEqual(delivery.forward_archived(lib,bio,"biology",selection,targets),
                             {"queued":1,"already_offered":0,"filtered":1,"expired":0,
                              "already_pending":0,"already_delivered":0,"already_expired":0,"already_cancelled":0})
            self.assertEqual(delivery.forward_archived(lib,bio,"biology",selection,targets)["already_offered"],1)
            self.assertIsNone(delivery.pull(lib,other["id"])["event"])
            self.assertIsNone(delivery.pull(lib,filtered["id"])["event"])
            later=delivery.create_subscription(lib,bio,"biology","backfill","current")
            self.assertIsNone(delivery.pull(lib,later["id"])["event"])

            pending,=delivery.delivery_audit(lib,bio,"biology",outcome="pending")["items"]
            self.assertEqual((pending["status"],pending["title"],pending["version_id"]),
                             ("pending","Fixture source",current.version_id))
            lease=delivery.pull(lib,first["id"])
            acknowledged=ack(lib,first["id"],lease)
            entry,=delivery.delivery_audit(lib,bio,"biology",subscription=first["id"],outcome="delivered")["items"]
            self.assertEqual((entry["at"],entry["attempts"],entry["library_available"]),
                             (acknowledged["acked_at"],1,1))
            with patch("docsrc.core.delivery._now",return_value=datetime.now(timezone.utc)+timedelta(days=8)):
                self.assertEqual(delivery.delivery_audit(lib,bio,"biology",days=7)["items"],[])
                self.assertEqual(len(delivery.delivery_audit(lib,bio,"biology",days=30)["items"]),1)
            finance=local_collection_actor(db,"finance")
            self.assertEqual(delivery.delivery_audit(lib,finance,"finance")["items"],[])
            with self.assertRaises(CoreError):
                delivery.delivery_audit(lib,finance,"finance",subscription=first["id"])
            manual=delivery.forward_archived(lib,bio,"biology",selection,((filtered["id"],filtered["revision"]),),
                                             override_filters=True)
            self.assertEqual(manual["queued"],1)
            self.assertEqual(delivery.pull(lib,filtered["id"])["event"]["version_id"],current.version_id)
            self.assertEqual(next(item for item in delivery.list_subscriptions(lib,bio,"biology")
                                  if item["id"]==filtered["id"])["filter"],"relevant")

            self.assertEqual(delivery.forward_archived(lib,bio,"biology",selection,((other["id"],other["revision"]),))["queued"],1)
            delivery.issue_token(lib,bio,"biology",first["id"])
            revoked=delivery.control_subscription(lib,bio,"biology",first["id"],first["revision"],"revoke")
            with self.assertRaises(Conflict):
                delivery.delete_subscription(lib,bio,"biology",first["id"],first["revision"])
            delivery.delete_subscription(lib,bio,"biology",first["id"],revoked["revision"])
            recreated=start(lib,bio,"biology","chosen")
            self.assertNotEqual(recreated["id"],first["id"])
            for table in ("delivery_ext_offers","consumer_deliveries","consumer_credentials"):
                self.assertIsNone(db.execute(f"SELECT 1 FROM {table} WHERE subscription_id=?",(first["id"],)).fetchone())
            self.assertEqual(delivery.pull(lib,other["id"])["event"]["version_id"],current.version_id)
            self.assertEqual(len(lib.versions(bio,current.document_id,"biology")),2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_portable_delivery_state_and_origin(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);bio=local_collection_actor(db,"biology")
            one=start(lib,bio,"biology","one")
            two=delivery.create_subscription(lib,bio,"biology","two","from_now",share_source_metadata=False)
            saved=lib.save(bio,command("biology","source","portable"))
            first=delivery.pull(lib,one["id"])
            receipt=ack(lib,one["id"],first)
            second=delivery.pull(lib,two["id"])
            token=delivery.issue_token(lib,bio,"biology",one["id"])["token"]
            self.assertFalse(plan_transfer(lib,"biology")["can_export"])
            for item in (one,two):
                delivery.control_subscription(lib,bio,"biology",item["id"],item["revision"],"pause")
            plan=plan_transfer(lib,"biology")
            self.assertTrue(plan["can_export"],plan["blockers"])
            bundle=self.root/"bundle"
            export_transfer(lib,"biology",bundle,plan["snapshot_digest"])
            with self.assertRaises(Conflict):
                delivery.control_subscription(lib,bio,"biology",one["id"],one["revision"]+1,"resume")
        restored=import_transfer(bundle,self.root/"target")
        with open_installation(self.state) as (i,db):
            approval=commit_transfer(Library(i,db),"biology",restored["handoff"])
        with open_installation(Path(restored["state"])) as (i,db):
            lib=Library(i,db);bio=local_collection_actor(db,"biology")
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_credentials").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT ack_id FROM consumer_deliveries WHERE subscription_id=?",(one["id"],)).fetchone()[0],receipt["ack_id"])
            with self.assertRaises(Conflict):
                delivery.control_subscription(lib,bio,"biology",two["id"],two["revision"]+1,"resume")
            activate_transfer(lib,"biology",approval)
            self.assertEqual([f["share_source_metadata"] for f in delivery.list_subscriptions(lib,bio,"biology")],[True,False])
            delivery.control_subscription(lib,bio,"biology",two["id"],two["revision"]+1,"resume")
            replay=delivery.pull(lib,two["id"])
            self.assertEqual(replay["event"],second["event"])
            self.assertNotEqual(replay["lease_id"],second["lease_id"])
            self.assertEqual(replay["event"]["version_id"],saved.version_id)
            self.assertNotEqual(i.id,replay["event"]["origin_installation"])
            with self.assertRaises(AuthenticationError):
                delivery.authorize_consumer(db,one["id"],trusted=False,token=token)


if __name__=="__main__":
    unittest.main()
