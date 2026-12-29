"""Private custody, v2 offers and Git adapter qualification on synthetic fixtures."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from docsrc.core import delivery, transient
from docsrc.core.collections import local_collection_actor
from docsrc.core.commands import Conflict, IntakeRequest, ReviewCommand
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact
from docsrc.core.staging import FREE_RESERVE, Staging, StagingCapacityExceeded
from docsrc.core.collection_transfer import (
    activate_transfer, commit_transfer, export_transfer, import_transfer, plan_transfer,
)
from test_delivery import command, ack, start


def assessment(now):
    return {"effective": {
        "relevance": {"label": "relevant", "confidence": .99},
        "archival_value": {"label": "ephemeral", "confidence": .95},
        "time_sensitivity": {"label": "time_sensitive", "confidence": .99, "horizon": "hours"},
    }, "published_at": now.isoformat(), "observed_at": now.isoformat(), "assessed_at": now.isoformat()}


def subscribe(lib, actor, name, filter, **kwargs):
    return delivery.create_subscription(lib, actor, "finance", name, "from_now", filter=filter, **kwargs)


class TransientTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.vault = self.root / "vault"
        initialize(self.state, self.vault, collection="finance")

    def snapshot(self):
        return {str(p.relative_to(self.vault)): p.read_bytes() for p in self.vault.rglob("*") if p.is_file()}

    def test_multi_document_forward_uses_one_staged_slot_and_publishes_atomically(self):
        collection="finance"
        packets=tuple(command(collection,key,key).input for key in ("first","second"))
        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            actor=local_collection_actor(db,collection)
            stage=Staging(library)
            candidate=stage.stage(actor,IntakeRequest("stage-feed",collection,AdmissionPolicy.STAGE,
                AcquisitionRequest("https://example.org/feed")))
            with patch("docsrc.core.staging.produce",return_value=packets):
                ready=stage.review(actor,ReviewCommand("acquire-feed",candidate.candidate_id,candidate.revision,"acquire"),collection)
            usage=stage.capacity(actor,collection)
            stage.configure_limits(actor,collection,max_items=1,max_bytes=usage["bytes"])
            args=(actor,collection,ready.candidate_id,ready.revision,"forward-feed")
            with self.assertRaisesRegex(StagingCapacityExceeded,"shared staging limit"):
                transient.review(library,*args)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)
            stage.configure_limits(actor,collection,max_items=2,max_bytes=usage["bytes"])
            delivery.configure_waiting(library,actor,collection,0,1)
            with self.assertRaises(delivery.WaitingCapacity):
                transient.review(library,*args)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)
            subscription=subscribe(library,actor,"forward","all_admitted")["id"]

            usage_for=Staging._usage
            def low_space(stage,collection):
                return {**usage_for(stage,collection),"free_bytes":FREE_RESERVE}
            with patch.object(Staging,"_usage",low_space):
                with self.assertRaisesRegex(StagingCapacityExceeded,"free disk space"):
                    transient.review(library,*args)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_ext_transients").fetchone()[0],0)

            complete=transient._complete_forward_review
            def interrupt(*args,**kwargs):
                complete(*args,**kwargs)
                raise OSError("fixture interruption before commit")
            with patch.object(transient,"_complete_forward_review",interrupt):
                with self.assertRaisesRegex(OSError,"before commit"):
                    transient.review(library,*args)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)
            self.assertEqual(stage.show(actor,ready.candidate_id,collection)["state"],"inbox")
            self.assertEqual(stage._packets(stage._row(collection,ready.candidate_id)),packets)

        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            actor=local_collection_actor(db,collection)
            stage=Staging(library)
            args=(actor,collection,ready.candidate_id,ready.revision,"forward-feed")
            with patch.object(Staging,"_cleanup",side_effect=OSError("fixture interruption after commit")):
                with self.assertRaisesRegex(OSError,"after commit"):
                    transient.review(library,*args)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],2)
            self.assertEqual(stage.show(actor,ready.candidate_id,collection)["state"],"forwarded")

        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            actor=local_collection_actor(db,collection)
            stage=Staging(library)
            stage.recover()
            result=transient.review(library,actor,collection,ready.candidate_id,ready.revision,"forward-feed")
            self.assertEqual((result["status"],len(result["items"])),("delivery_approved",2))
            usage=stage.capacity(actor,collection)
            self.assertEqual((usage["items"],usage["inbox_items"],usage["transient_items"]),(2,0,2))
            self.assertEqual(len(library.list(actor,collection=collection)),0)
            later=datetime.now(timezone.utc)+timedelta(days=30)
            transient.maintain(library,collection,now=later)
            self.assertEqual(stage.capacity(actor,collection)["transient_items"],2)
            for packet,item in zip(packets,result["items"],strict=True):
                lease=delivery.pull(library,subscription,now=later)
                self.assertEqual(lease["event"]["id"],item["event_id"])
                index=next(i for i,entry in enumerate(lease["artifacts"]) if entry["role"]=="markdown")
                data=delivery.read_artifact(library,subscription,item["event_id"],lease["lease_id"],index,now=later)
                self.assertEqual(data,packet.markdown)
                ack(library,subscription,lease,now=later)
            transient.maintain(library,collection,now=later)
            self.assertEqual(stage.capacity(actor,collection)["items"],2)
            transient.maintain(library,collection,now=later+timedelta(hours=24))
            self.assertEqual(stage.capacity(actor,collection)["items"],0)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries WHERE state='acked'").fetchone()[0],2)

    def test_large_video_stays_private_in_forward_only_custody(self):
        packet = command("finance", "video", "Transcript").input
        video = Artifact("media", "video.mp4", "video/mp4", b"large video")
        packet = replace(packet, assets=(*packet.assets, video))
        before = self.snapshot()
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            actor = local_collection_actor(db, "finance")
            sub = subscribe(library, actor, "feed", "all_admitted")["id"]
            receipt = transient.admit(library, actor, "finance", packet, assessment(datetime.now(timezone.utc)))
            with patch.object(delivery, "forward_video_limit", return_value=3):
                lease = delivery.pull(library, sub)
            self.assertEqual(lease["event"]["id"], receipt["event_id"])
            self.assertEqual(lease["representation"], "transient")
            self.assertEqual({entry["name"] for entry in lease["artifacts"]}, {"document.md", "original.txt"})
            self.assertEqual(delivery.pull(library, sub), lease)
            index = next(n for n, item in enumerate(lease["artifacts"]) if item["role"] == "markdown")
            data = delivery.read_artifact(library, sub, receipt["event_id"], lease["lease_id"], index)
            self.assertEqual(data, packet.markdown)
            self.assertEqual(ack(library, sub, lease)["status"], "acked")
            self.assertEqual(self.snapshot(), before)

    def test_waiting_forward_survives_cleanup_and_routes_only_to_selected_match(self):
        now=datetime.now(timezone.utc)
        packet=command("finance","unrouted","Frozen forward").input
        with open_installation(self.state) as (i,db):
            library=Library(i,db)
            actor=local_collection_actor(db,"finance")
            delivery.configure_waiting(library,actor,"finance",0,1)
            transient.configure(library,actor,"finance",0,0,None)
            held=transient.admit(library,actor,"finance",packet,assessment(now))
            transient.maintain(library,"finance",now=now+timedelta(days=5))
            self.assertEqual(delivery.list_waiting(library,actor,"finance")["total"],1)
        with open_installation(self.state) as (i,db):
            library=Library(i,db)
            actor=local_collection_actor(db,"finance")
            staging=Staging(library)
            blocked=staging.stage(actor,command("finance","second","Protected",admission=AdmissionPolicy.STAGE))
            with self.assertRaises(delivery.WaitingCapacity):
                transient.review(library,actor,"finance",blocked.candidate_id,blocked.revision,"try-forward")
            self.assertTrue(staging.show(actor,blocked.candidate_id,"finance")["waiting_capacity_blocked"])
            self.assertFalse(db.execute("SELECT 1 FROM delivery_ext_reviews WHERE completed_at IS NULL").fetchone())
            mismatch=delivery.create_subscription(library,actor,"finance","archive","current",filter="archived")
            events=(held["event_id"],)
            kwargs={"subscription":mismatch["id"],"revision":mismatch["revision"]}
            self.assertEqual(delivery.resolve_waiting(library,actor,"finance",events,**kwargs)["filtered"],1)
            destination=subscribe(library,actor,"target","all_admitted")
            other=subscribe(library,actor,"other","all_admitted")
            self.assertIsNone(delivery.pull(library,destination["id"])["event"])
            kwargs={"subscription":destination["id"],"revision":destination["revision"]}
            self.assertEqual(delivery.resolve_waiting(library,actor,"finance",events,**kwargs)["queued"],1)
            self.assertEqual(delivery.resolve_waiting(library,actor,"finance",events,**kwargs)["already_queued"],1)
            self.assertIsNone(delivery.pull(library,other["id"])["event"])
            lease=delivery.pull(library,destination["id"])
            self.assertEqual(lease["event"]["id"],held["event_id"])
            index=next(n for n,item in enumerate(lease["artifacts"]) if item["role"]=="markdown")
            self.assertEqual(delivery.read_artifact(library,destination["id"],held["event_id"],lease["lease_id"],index),packet.markdown)
            transient.review(library,actor,"finance",blocked.candidate_id,blocked.revision,"retry-forward")
            self.assertEqual(delivery.list_waiting(library,actor,"finance")["blocked_staging"],0)

    def test_explicit_archived_forward_waits_and_can_be_dismissed(self):
        with open_installation(self.state) as (i,db):
            library=Library(i,db)
            actor=local_collection_actor(db,"finance")
            library.save(actor,command("finance","ordinary","Ordinary local save"))
            self.assertEqual(delivery.list_waiting(library,actor,"finance")["total"],0)
            staged=Staging(library).stage(actor,command("finance","archive","Archived approval",admission=AdmissionPolicy.STAGE))
            result=transient.review(library,actor,"finance",staged.candidate_id,staged.revision,"approve",
                                    disposition="save_and_forward")
            event=result["items"][0]["event_id"]
            self.assertEqual(result["waiting_for_consumer"],1)
            self.assertEqual(delivery.list_waiting(library,actor,"finance")["transient_items"],0)
            feed=delivery.create_subscription(library,actor,"finance","fresh","current")
            self.assertFalse(db.execute("SELECT 1 FROM consumer_deliveries WHERE event_id=?", (event,)).fetchone())
            self.assertEqual(delivery.resolve_waiting(library,actor,"finance",(event,))["dismissed"],1)
            self.assertEqual(delivery.list_waiting(library,actor,"finance")["total"],0)
            self.assertEqual(len(library.list(actor,"finance")),2)

    def test_independent_current_backfill_and_selected_waiting_with_no_horizon_expiry(self):
        now=datetime.now(timezone.utc)
        with open_installation(self.state) as (i,db):
            library=Library(i,db)
            actor=local_collection_actor(db,"finance")
            library.save(actor,command("finance","archived","Previously archived version"))
            archived=library.save(actor,command("finance","archived","Current archived version",request="update"))
            packet=command("finance","held","Approved, waiting forward").input
            old=now-timedelta(days=3)
            held=transient.admit(library,actor,"finance",packet,assessment(old),now=old)
            peer=subscribe(library,actor,"peer","all_admitted")
            feed=delivery.create_subscription(library,actor,"finance","research","current",
                                              filter="all_admitted",max_age_seconds=365*86400)
            self.assertIsNone(feed["horizon_seconds"])
            first=delivery.pull(library,feed["id"])
            self.assertEqual(first["event"]["version_id"],archived.version_id)
            self.assertEqual(first["expiry_rule"],"queue_age")
            ack(library,feed["id"],first)
            self.assertIsNone(delivery.pull(library,feed["id"])["event"])
            self.assertEqual(delivery.resolve_waiting(library,actor,"finance",(held["event_id"],),
                subscription=feed["id"],revision=feed["revision"])["queued"],1)
            waiting=delivery.pull(library,feed["id"])
            self.assertEqual(waiting["event"]["id"],held["event_id"])
            self.assertEqual(waiting["expiry_rule"],"queue_age")
            ack(library,feed["id"],waiting)
            self.assertIsNone(delivery.pull(library,peer["id"])["event"])

    def test_private_immutable_offers_expire_and_clean_up(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db); actor = local_collection_actor(db, "finance")
            before = self.snapshot()
            all_forwarded = delivery.create_subscription(lib, actor, "finance", "default", "from_now")["id"]
            relevant = subscribe(lib, actor, "relevant", "relevant")["id"]
            timely = subscribe(lib, actor, "timely", "time_sensitive", max_age_seconds=5)["id"]
            archived = subscribe(lib, actor, "archived", "archived")["id"]
            now = datetime.now(timezone.utc)
            packet = command("finance", "call", "private marker").input
            accepted = transient.admit(lib, actor, "finance", packet, assessment(now), now=now)
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 0)
            self.assertEqual(transient.admit(lib, actor, "finance", packet, assessment(now))["event_id"], accepted["event_id"])
            self.assertIsNone(delivery.pull(lib, archived, now=now)["event"])
            all_lease=delivery.pull(lib,all_forwarded,now=now)
            self.assertEqual(all_lease["event"]["id"],accepted["event_id"])
            ack(lib,all_forwarded,all_lease,now=now)
            leased = delivery.pull(lib, relevant, now=now)
            expiring = delivery.pull(lib, timely, now=now)
            self.assertEqual(leased["event"], expiring["event"])
            self.assertEqual(leased["schema"], delivery.CONTRACT)
            for index, item in enumerate(leased["artifacts"]):
                if item["role"] == "markdown":
                    self.assertEqual(delivery.read_artifact(lib, relevant, accepted["event_id"], leased["lease_id"], index, now=now), packet.markdown)
            receipt = ack(lib, relevant, leased, now=now)
            future = now + timedelta(seconds=6)
            with patch.object(delivery,"_now",return_value=future):
                changes=db.total_changes
                status=delivery.event_status(lib,timely,accepted["event_id"],snapshot=True)
                self.assertEqual(status["delivery_state"],"expired")
                self.assertEqual(db.total_changes,changes)
            with self.assertRaises(Conflict):
                ack(lib, timely, expiring, now=future)
            transient.configure(lib, actor, "finance", 0, 0, None)
            transient.maintain(lib, "finance", now=future)
            self.assertEqual(delivery.event_status(lib, timely, accepted["event_id"])["delivery_state"], "expired")
            self.assertEqual(delivery.event_status(lib, relevant, accepted["event_id"])["access_state"], "expired")
            self.assertEqual(ack(lib, relevant, leased, id=receipt["ack_id"], now=future), receipt)
            self.assertFalse((self.state / "transient" / accepted["version_id"]).exists())
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_promotion_keeps_identity_and_prior_offer(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db); actor = local_collection_actor(db, "finance")
            archived = subscribe(lib, actor, "archive", "archived")["id"]
            relevant = subscribe(lib, actor, "relevant", "relevant")["id"]
            now = datetime.now(timezone.utc)
            packet = command("finance", "call", "promotion marker").input
            accepted = transient.admit(lib, actor, "finance", packet, assessment(now))
            leased = delivery.pull(lib, relevant)
            saved = transient.promote(lib, actor, "finance", accepted["version_id"], uuid4().hex)
            self.assertEqual(saved.document_id, accepted["document_id"])
            self.assertEqual(saved.version_id, accepted["version_id"])
            self.assertEqual(delivery.pull(lib, relevant), leased)
            permanent = delivery.pull(lib, archived)
            self.assertEqual(permanent["event"]["id"], accepted["event_id"])
            self.assertNotEqual(permanent["event"]["manifest_digest"], leased["event"]["manifest_digest"])
            ack(lib, relevant, leased)
            self.assertIsNone(delivery.pull(lib, relevant)["event"])
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0], 1)

    def test_owner_review_independent_and_replay(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db); actor = local_collection_actor(db, "finance")
            sub = subscribe(lib, actor, "relevant", "relevant")["id"]
            before = self.snapshot()
            staged = Staging(lib).stage(actor, command("finance", "review", "manual", admission=AdmissionPolicy.STAGE))
            request = uuid4().hex
            result = transient.review(lib, actor, "finance", staged.candidate_id, staged.revision, request,
                                      labels={"relevance": "relevant"})
            self.assertEqual(result, transient.review(lib, actor, "finance", staged.candidate_id, staged.revision, request,
                                                     labels={"relevance": "relevant"}))
            lease = delivery.pull(lib, sub)
            self.assertEqual(lease["event"]["assessment"]["effective"]["relevance"]["owner_override"], True)
            self.assertEqual(self.snapshot(), before)
            stage=Staging(lib)
            forwarded=stage.show(actor,staged.candidate_id,"finance")
            self.assertEqual(forwarded["state"],"forwarded")
            self.assertEqual(forwarded["delivery"],{"delivered":0,"pending":1,"expired":0,"cancelled":0})
            self.assertEqual(stage.list(actor,"finance")["items"],[])
            self.assertEqual(stage.list(actor,"finance",state="discarded")["items"],[])
            self.assertEqual(stage.list(actor,"finance",state="forwarded")["items"][0]["candidate_id"],staged.candidate_id)
            self.assertEqual(db.execute("SELECT count(*) FROM stage_rejected_examples").fetchone()[0],0)
            transient.promote(lib, actor, "finance", result["items"][0]["version_id"], uuid4().hex)
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 1)
            self.assertEqual(delivery.pull(lib, sub), lease)

    def test_v36_upgrade_preserves_interrupted_actions_and_allows_exact_retry(self):
        from docsrc.core.registry_migration import migrate

        actions = ("delivery", "archive_only", "save_and_forward")
        requests = {}
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            actor = local_collection_actor(db, "finance")
            subscribe(lib, actor, "forward", "all_admitted")
            existing = Staging(lib).stage(actor, command("finance", "sent", "sent", admission=AdmissionPolicy.STAGE))
            transient.review(lib, actor, "finance", existing.candidate_id, existing.revision, "sent")
            deliveries = "SELECT * FROM consumer_deliveries"
            queued = list(map(tuple, db.execute(deliveries)))
            self.assertEqual(len(queued), 1)
            for action in actions:
                item = Staging(lib).stage(actor, command("finance", action, action, admission=AdmissionPolicy.STAGE))
                args = (actor, "finance", item.candidate_id, item.revision, action)
                requests[action] = args
                stop = (patch.object(transient, "_admit_packets", side_effect=InterruptedError)
                        if action == "delivery" else patch.object(Staging, "review_steps", side_effect=InterruptedError))
                with stop, self.assertRaises(InterruptedError):
                    transient.review(lib, *args, disposition=action)
            query = "SELECT rowid,* FROM delivery_ext_reviews ORDER BY rowid"
            before = list(map(tuple, db.execute(query)))
            self.assertEqual(len(before), 4)
            with db:
                from docsrc.core.registry_migration import CANDIDATE_INDEXES
                for name in CANDIDATE_INDEXES:
                    db.execute("DROP INDEX IF EXISTS "+name)
                db.execute("DROP TRIGGER IF EXISTS capture_seen_suppress")
                db.execute("DROP TABLE IF EXISTS capture_seen")
                db.execute("DROP TABLE endpoint_profiles")
                db.execute("DROP TABLE capture_archive_forwards")
                db.execute("PRAGMA user_version=36")

        plan = migrate(self.state, apply=False)
        self.assertEqual(plan["preserved_pending_reviews"], {"forward": 1, "save": 1, "save_and_forward": 1})
        applied = migrate(self.state, apply=True)
        self.assertEqual(plan["plan_digest"], applied["plan_digest"])
        with open_installation(self.state) as (i, db):
            self.assertEqual(list(map(tuple, db.execute(query))), before)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0], 1)
            self.assertEqual(list(map(tuple, db.execute(deliveries))), queued)
            lib = Library(i, db)
            for action, args in requests.items():
                receipt = transient.review(lib, *args, disposition=action)
                self.assertEqual(transient.review(lib, *args, disposition=action), receipt)
            self.assertIsNone(db.execute("SELECT 1 FROM delivery_ext_reviews WHERE completed_at IS NULL").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries").fetchone()[0], 3)

    def test_save_and_forward_resolves_and_offers_archived_version(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            stage=Staging(lib)
            archived=subscribe(lib,actor,"archive","archived")["id"]
            relevant=subscribe(lib,actor,"relevant","relevant")["id"]
            item=stage.stage(actor,command("finance","both","both marker",admission=AdmissionPolicy.STAGE))
            result=transient.review(lib,actor,"finance",item.candidate_id,item.revision,"both",
                disposition="save_and_forward",labels={"relevance":"relevant"})
            self.assertEqual(result["status"],"saved_and_forwarded")
            self.assertEqual(result["matched_subscriptions"],2)
            self.assertEqual(result,transient.review(lib,actor,"finance",item.candidate_id,item.revision,"both",
                disposition="save_and_forward",labels={"relevance":"relevant"}))
            self.assertEqual(stage.show(actor,item.candidate_id,"finance")["state"],"promoted")
            self.assertEqual(stage.list(actor,"finance")["items"],[])
            for sub in (archived,relevant):
                event=delivery.pull(lib,sub)["event"]
                self.assertEqual(event["version_id"],result["outputs"][0]["version_id"])
                self.assertEqual(event["assessment"]["effective"]["relevance"]["label"],"relevant")
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_ext_transients").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],1)

    def test_user_context_forwarding_manifest_and_purge(self):
        text="Research: **independent context** · https://example.invalid/"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            sub=subscribe(lib,actor,"all","all_admitted")["id"]
            archived=subscribe(lib,actor,"archive","archived")["id"]
            stage=Staging(lib)
            command_obj=command("finance","context","context marker",admission=AdmissionPolicy.STAGE)
            item=stage.stage(actor,command_obj)
            before=self.snapshot()
            for bad in ("x"*16001,"bad\x00"):
                with self.assertRaises(ValueError):
                    transient.review(lib,actor,"finance",item.candidate_id,item.revision,"bad",user_context=bad)
            with self.assertRaises(ValueError):
                transient.review(lib,actor,"finance",item.candidate_id,item.revision,"save",disposition="archive_only",user_context=text)
            result=transient.review(lib,actor,"finance",item.candidate_id,item.revision,"context",user_context=text)
            self.assertEqual(self.snapshot(),before)
            self.assertEqual(result,transient.review(lib,actor,"finance",item.candidate_id,item.revision,"context",user_context=text))
            with self.assertRaises(Conflict):
                transient.review(lib,actor,"finance",item.candidate_id,item.revision,"context",user_context="changed")
            lease=delivery.pull(lib,sub)
            event=lease["event"]
            self.assertEqual(event["manifest_digest"],delivery.fingerprint(lease["artifacts"]))
            self.assertNotIn(text,json.dumps(event))
            entry=next(x for x in lease["artifacts"] if x["role"]==delivery.CONTEXT_ROLE)
            data=delivery.read_artifact(lib,sub,event["id"],lease["lease_id"],lease["artifacts"].index(entry))
            self.assertEqual(data,delivery.context_bytes(text))
            self.assertEqual(delivery.pull(lib,sub),lease)
            version=result["items"][0]["version_id"]
            saved=transient.promote(lib,actor,"finance",version,"promote-context")
            self.assertEqual(saved.version_id,version)
            self.assertEqual(lease,delivery.pull(lib,sub))
            self.assertFalse(any(text.encode() in value for value in self.snapshot().values()))
            archive_lease=delivery.pull(lib,archived)
            self.assertIn(entry,archive_lease["artifacts"])
            ack_id=uuid4().hex
            receipt=ack(lib,sub,lease,id=ack_id)
            with db:
                db.execute("BEGIN IMMEDIATE")
                delivery.register_revocation(lib,"finance",event["source_id"],version,"withdraw")
            self.assertNotIn(text,json.dumps(delivery.context_for(db,"finance",event["id"])))
            self.assertEqual(receipt,ack(lib,sub,lease,id=ack_id))
            self.assertEqual(delivery.pull(lib,archived)["event"]["kind"],"withdraw")

    def test_user_context_save_and_forward_is_not_archived(self):
        text="Owner-only research annotation"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            sub=subscribe(lib,actor,"all","all_admitted")["id"]
            stage=Staging(lib)
            cmd=command("finance","both-context","source only",admission=AdmissionPolicy.STAGE)
            item=stage.stage(actor,cmd)
            result=transient.review(lib,actor,"finance",item.candidate_id,item.revision,"both-context",
                                    disposition="save_and_forward",user_context=text)
            self.assertEqual(result["status"],"saved_and_forwarded")
            self.assertEqual(result,transient.review(lib,actor,"finance",item.candidate_id,item.revision,"both-context",
                                                    disposition="save_and_forward",user_context=text))
            lease=delivery.pull(lib,sub)
            self.assertEqual(lease["representation"],"archive")
            self.assertTrue(any(a["role"]==delivery.CONTEXT_ROLE for a in lease["artifacts"]))
            self.assertFalse(any(text.encode() in value for value in self.snapshot().values()))
            self.assertNotIn(text,db.execute("SELECT assessment FROM delivery_ext_reviews").fetchone()[0])
            self.assertNotIn(text,json.dumps(lease["event"]))
            # The ephemeral note is not in the immutable archived artifact registry.
            self.assertFalse(db.execute("SELECT 1 FROM artifacts WHERE role=?",(delivery.CONTEXT_ROLE,)).fetchone())
            for n,a in enumerate(lease["artifacts"]):
                if a["role"]==delivery.CONTEXT_ROLE:
                    self.assertEqual(delivery.read_artifact(lib,sub,lease["event"]["id"],lease["lease_id"],n),delivery.context_bytes(text))
            # A second review cannot change notes on the already admitted version.
            duplicate=stage.stage(actor,command("finance","both-context","source only",request="duplicate",admission=AdmissionPolicy.STAGE))
            with self.assertRaises(Conflict):
                transient.review(lib,actor,"finance",duplicate.candidate_id,duplicate.revision,"duplicate-forward",user_context="new notes")

    def test_user_context_expiry_retains_only_receipt_metadata(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            sub=subscribe(lib,actor,"all","all_admitted")["id"]
            item=Staging(lib).stage(actor,command("finance","exp-context","text",admission=AdmissionPolicy.STAGE))
            transient.review(lib,actor,"finance",item.candidate_id,item.revision,"expire",user_context="temporary research")
            lease=delivery.pull(lib,sub)
            receipt=ack(lib,sub,lease,id="a"*32)
            transient.configure(lib,actor,"finance",0,0,None)
            transient.maintain(lib,"finance")
            record=delivery.context_for(db,"finance",lease["event"]["id"])
            self.assertNotIn("text",record)
            self.assertEqual(receipt,ack(lib,sub,lease,id="a"*32))
            # An exact later capture can still be archived; the expired
            # annotation must not resurrect or prevent a new archive offer.
            archived=subscribe(lib,actor,"archive","archived")["id"]
            saved=lib.save(actor,command("finance","exp-context","text",request="later-save"))
            later=delivery.pull(lib,archived)
            self.assertEqual(later["event"]["version_id"],saved.version_id)
            self.assertFalse(any(a["role"]==delivery.CONTEXT_ROLE for a in later["artifacts"]))
            self.assertEqual(receipt,ack(lib,sub,lease,id="a"*32))

    def test_save_archive_only_blocks_all_subscriptions(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            sub=subscribe(lib,actor,"all","all_admitted")["id"]
            stage=Staging(lib)
            item=stage.stage(actor,command("finance","save","save marker",admission=AdmissionPolicy.STAGE))
            result=transient.review(lib,actor,"finance",item.candidate_id,item.revision,"save",disposition="archive_only")
            self.assertEqual(result["status"],"promoted")
            self.assertEqual(len(result["outputs"]),1)
            self.assertIsNone(delivery.pull(lib,sub)["event"])
            self.assertEqual(stage.list(actor,"finance")["items"],[])

    def test_forward_retained_unacquired_timeline_without_archival(self):
        from unittest.mock import patch
        from docsrc.acquisition.tweet_timeline import fetch_page
        from docsrc.core.commands import IntakeRequest
        from test_twitter_timeline import BEGIN,NOW,node,page,PHOTO
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            stage=Staging(lib); before=self.snapshot()
            all_sub=subscribe(lib,actor,"all","all_admitted")["id"]
            relevant=subscribe(lib,actor,"relevant","relevant")["id"]
            archived=subscribe(lib,actor,"archive","archived")["id"]
            request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                media="none",get=lambda *_:page(node(42,media={"photos":[{"url":PHOTO}]}))).items[0].request
            candidate=stage.stage(actor,IntakeRequest("stage-twitter","finance",AdmissionPolicy.STAGE,request))
            self.assertEqual(candidate.retrieval,"unacquired")
            with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no media downloads")) as transport:
                with self.assertRaises(Conflict):
                    transient.review(lib,actor,"finance",candidate.candidate_id,candidate.revision+1,"stale")
                result=transient.review(lib,actor,"finance",candidate.candidate_id,candidate.revision,"forward",
                    labels={"relevance":"relevant"})
                self.assertEqual(result,transient.review(lib,actor,"finance",candidate.candidate_id,candidate.revision,"forward",
                    labels={"relevance":"relevant"}))
                with self.assertRaises(Conflict):
                    transient.review(lib,actor,"finance",candidate.candidate_id,candidate.revision,"forward",
                        labels={"relevance":"irrelevant"})
                transport.assert_not_called()
            self.assertEqual(result["matched_subscriptions"],2)
            self.assertEqual(result["revision"],candidate.revision+2)
            current=stage.show(actor,candidate.candidate_id,"finance")
            self.assertEqual(current["state"],"forwarded")
            self.assertEqual(current["retrieval"],"none")
            self.assertTrue(result["resolved"])
            self.assertEqual(self.snapshot(),before)
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],1)
            for sub in (all_sub,relevant):
                self.assertEqual(delivery.pull(lib,sub)["event"]["id"],result["items"][0]["event_id"])
            self.assertIsNone(delivery.pull(lib,archived)["event"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_forward_full_acquired_thread_and_quote_markdown(self):
        from unittest.mock import patch
        from docsrc.acquisition.tweet_timeline import fetch_page
        from docsrc.core.commands import IntakeRequest
        from test_twitter_timeline import BEGIN,NOW,node,page
        parent=node(40,text="Immediate parent context")
        earlier=node(41,text="Earlier author context")
        focal=node(42,text="Focal reply content",quote=node(39,"other",text="Embedded quote content"))
        request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=True,
            media="none",get=lambda *_:page(focal)).items[0].request
        raw=json.dumps({"code":200,"status":focal,"thread":[parent,earlier,focal]}).encode()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            stage=Staging(lib); before=self.snapshot()
            sub=subscribe(lib,actor,"all","all_admitted")["id"]
            item=stage.stage(actor,IntakeRequest("thread","finance",AdmissionPolicy.STAGE,request))
            with patch("docsrc.acquisition.tweet.live_http",return_value=raw) as transport:
                result=transient.review(lib,actor,"finance",item.candidate_id,item.revision,"forward-thread")
                transport.assert_called_once()
            leased=delivery.pull(lib,sub)
            index=next(i for i,a in enumerate(leased["artifacts"]) if a["role"]=="markdown")
            body=delivery.read_artifact(lib,sub,result["items"][0]["event_id"],leased["lease_id"],index).decode()
            for text in ("Immediate parent context","Earlier author context","Focal reply content","Embedded quote content"):
                self.assertIn(text,body)
            self.assertEqual(self.snapshot(),before)

    def test_forward_http_dispatch_and_recovery_after_interrupted_acquisition(self):
        import time
        from docsrc.acquisition.tweet_timeline import fetch_page
        from docsrc.core.commands import IntakeRequest
        from docsrc.core.status import operations,recover_operations
        from docsrc.server.http import Handler
        from docsrc.server.runtime import WriterDispatch
        from test_twitter_timeline import BEGIN,NOW,node,page
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            stage=Staging(lib); before=self.snapshot()
            sub=subscribe(lib,actor,"forward","all_admitted")["id"]
            request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                media="none",get=lambda *_:page(node(42))).items[0].request
            candidate=stage.stage(actor,IntakeRequest("stage-twitter","finance",AdmissionPolicy.STAGE,request))
            dispatch=WriterDispatch(db)
            try:
                # Reproduce the previous service bug, without network sockets:
                # a local-only dispatcher rejects the acquisition I/O yield.
                old=dispatch.submit(lambda:transient.review_steps(lib,actor,"finance",
                    candidate.candidate_id,candidate.revision,"old-forward"),network=False)
                dispatch.run_one()
                with self.assertRaisesRegex(RuntimeError,"unexpected I/O suspension"):
                    old.result()
                self.assertEqual(stage.show(actor,candidate.candidate_id,"finance")["retrieval"],"acquiring")
                pending=operations(lib,actor,"finance")["operations"]["reviews"]
                self.assertEqual(pending[0]["status"],"pending")
                self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)
                recover_operations(lib,actor,"finance")
                recovered=stage.show(actor,candidate.candidate_id,"finance")
                self.assertEqual(recovered["retrieval"],"uncertain")
                # Use the actual HTTP lane selection and writer continuation.
                handler=object.__new__(Handler)
                handler.command="POST"
                handler.path="/api/v2/collections/finance/staging/"+candidate.candidate_id+"/actions"
                body={"action":"deliver","request_id":"retry-forward","revision":recovered["revision"],"user_context":"Timeline research note"}
                handler._body=lambda *args:json.dumps(body).encode()
                network=handler._network_mutation()
                self.assertTrue(network)
                from docsrc.server.http import ReviewInput
                parsed=ReviewInput.model_validate(body)
                future=dispatch.submit(lambda:transient.review_steps(lib,actor,"finance",
                    candidate.candidate_id,parsed.revision,parsed.request_id,user_context=parsed.user_context),network=network)
                deadline=time.monotonic()+5
                while not future.done() and time.monotonic()<deadline:
                    if not dispatch.run_one():time.sleep(.01)
                self.assertTrue(future.done(),"forward acquisition never completed")
                result=future.result()
                self.assertEqual(result["status"],"delivery_approved")
                self.assertEqual(result["matched_subscriptions"],1)
                lease=delivery.pull(lib,sub)
                self.assertEqual(lease["event"]["id"],result["items"][0]["event_id"])
                self.assertTrue(any(a["role"]==delivery.CONTEXT_ROLE for a in lease["artifacts"]))
                self.assertEqual(self.snapshot(),before)
                self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],1)
            finally:
                dispatch.close()

    def test_incomplete_independent_review_visible_in_operations(self):
        from docsrc.core.commands import CoreError
        from docsrc.core.status import operations
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);actor=local_collection_actor(db,"finance")
            staged=Staging(lib).stage(actor,command("finance","review","manual",admission=AdmissionPolicy.STAGE))
            with patch.object(transient,"write_new",side_effect=CoreError("synthetic interrupted delivery")):
                with self.assertRaises(CoreError):
                    transient.review(lib,actor,"finance",staged.candidate_id,staged.revision,"forward")
            state=operations(lib,actor,"finance")
            self.assertEqual(state["pending_independent_reviews"],1)
            self.assertEqual(state["operations"]["independent_reviews"][0]["candidate_id"],staged.candidate_id)
            self.assertEqual(state["operations"]["independent_reviews"][0]["action"],"delivery")
            transient.review(lib,actor,"finance",staged.candidate_id,staged.revision,"forward")
            self.assertEqual(operations(lib,actor,"finance")["operations"]["independent_reviews"],[])

    def test_archive_first_then_independent_delivery(self):
        with open_installation(self.state) as (i, db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            sub=subscribe(lib,actor,"timely","time_sensitive")["id"]
            staged=Staging(lib).stage(actor,command("finance","archive-first","archive marker",admission=AdmissionPolicy.STAGE))
            transient.review(lib,actor,"finance",staged.candidate_id,staged.revision,uuid4().hex,disposition="archive_only")
            self.assertIsNone(delivery.pull(lib,sub)["event"])
            rev=Staging(lib)._row("finance",staged.candidate_id)["revision"]
            request=uuid4().hex
            labels={"relevance":"relevant","time_sensitivity":"time_sensitive","horizon":"hours"}
            result=transient.review(lib,actor,"finance",staged.candidate_id,rev,request,labels=labels)
            self.assertEqual(result,transient.review(lib,actor,"finance",staged.candidate_id,rev,request,labels=labels))
            self.assertEqual(delivery.pull(lib,sub)["event"]["version_id"],result["items"][0]["version_id"])
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_ext_transients").fetchone()[0],0)

    def test_horizon_and_prospective_settings(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            sub=subscribe(lib,actor,"timely","time_sensitive",max_age_seconds=300,horizon_seconds=delivery.DEFAULT_HORIZONS)
            now=datetime.now(timezone.utc)
            value=assessment(now); value["published_at"]=(now-timedelta(hours=23,minutes=59,seconds=30)).isoformat()
            first=transient.admit(lib,actor,"finance",command("finance","first","deadline").input,value,now=now)
            lease=delivery.pull(lib,sub["id"],now=now)
            self.assertEqual(lease["expiry_rule"],"information_horizon")
            delivery.configure_subscription(lib,actor,"finance",sub["id"],sub["revision"],filter="archived")
            self.assertEqual(delivery.pull(lib,sub["id"],now=now),lease)
            transient.admit(lib,actor,"finance",command("finance","second","future").input,assessment(now),now=now)
            with self.assertRaises(Conflict):
                ack(lib,sub["id"],lease,now=now+timedelta(seconds=31))
            self.assertIsNone(delivery.pull(lib,sub["id"],now=now+timedelta(seconds=31))["event"])

    def test_horizon_expiry_does_not_apply_to_timeless_information(self):
        now=datetime.now(timezone.utc)
        config={"horizon_seconds":json.dumps(delivery.DEFAULT_HORIZONS),"max_age_seconds":None}
        value=assessment(now)
        value["published_at"]=(now-timedelta(days=365)).isoformat()
        for label,horizon in (("not_time_sensitive","weeks"),("uncertain","hours"),("time_sensitive","unknown")):
            value["effective"]["time_sensitivity"].update(label=label,horizon=horizon)
            self.assertEqual(delivery._deadline(config,value,now.isoformat()),(None,None))
        self.assertEqual(delivery._deadline(config,{},now.isoformat()),(None,None))
        config["max_age_seconds"]=600
        self.assertEqual(delivery._deadline(config,value,now.isoformat())[1],"queue_age")

    def test_private_checkpoint_and_restore(self):
        from docsrc.core import checkpoint
        backup=self.root/"private-checkpoint"
        private=self.root/"payload-backup"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db); actor=local_collection_actor(db,"finance")
            sub=subscribe(lib,actor,"all","all_admitted")
            accepted=transient.admit(lib,actor,"finance",command("finance","checkpoint","private checkpoint marker").input,
                                     assessment(datetime.now(timezone.utc)))
            before=self.snapshot()
            with self.assertRaises(Conflict):
                checkpoint.create(lib)
            report=checkpoint.create(lib,checkpoint_dir=backup)
            self.assertEqual(self.snapshot(),before)
            self.assertTrue((backup/"registry.sqlite3").is_file())
            shutil.copytree(self.state/"transient",private/"transient")
        restored=self.root/"restored-checkpoint"
        checkpoint.restore(self.vault,restored,confirm=report["digest"],private_state=private,checkpoint_dir=backup)
        with open_installation(restored) as (i,db):
            lib=Library(i,db);actor=local_collection_actor(db,"finance")
            delivery.control_subscription(lib,actor,"finance",sub["id"],sub["revision"],"resume")
            self.assertEqual(delivery.pull(lib,sub["id"])["event"]["id"],accepted["event_id"])
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],0)

    def test_private_payload_transfers_without_vault_projection(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db); actor = local_collection_actor(db, "finance")
            sub = subscribe(lib, actor, "all", "all_admitted")
            now = datetime.now(timezone.utc)
            staged=Staging(lib).stage(actor,command("finance","portable","portable private marker",admission=AdmissionPolicy.STAGE))
            accepted=transient.review(lib,actor,"finance",staged.candidate_id,staged.revision,"portable-review",
                                     user_context="portable user context")["items"][0]
            lease = delivery.pull(lib, sub["id"])
            delivery.control_subscription(lib, actor, "finance", sub["id"], sub["revision"], "pause")
            plan = plan_transfer(lib, "finance")
            self.assertTrue(plan["can_export"], plan["blockers"])
            bundle = self.root / "bundle"
            export_transfer(lib, "finance", bundle, plan["snapshot_digest"])
        restored = import_transfer(bundle, self.root / "restored")
        with open_installation(self.state) as (i, db):
            approval = commit_transfer(Library(i, db), "finance", restored["handoff"])
        with open_installation(Path(restored["state"])) as (i, db):
            lib = Library(i, db); actor = local_collection_actor(db, "finance")
            activate_transfer(lib, "finance", approval)
            delivery.control_subscription(lib, actor, "finance", sub["id"], sub["revision"] + 1, "resume")
            replay = delivery.pull(lib, sub["id"])
            self.assertEqual(replay["event"], lease["event"])
            self.assertEqual(replay["artifacts"],lease["artifacts"])
            n=next(n for n,a in enumerate(replay["artifacts"]) if a["role"]==delivery.CONTEXT_ROLE)
            self.assertEqual(delivery.read_artifact(lib,sub["id"],replay["event"]["id"],replay["lease_id"],n),
                             delivery.context_bytes("portable user context"))
            self.assertTrue((i.state / "transient" / accepted["version_id"]).is_dir())
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 0)


class GitAdapterTest(unittest.TestCase):
    def adapter(self):
        spec = importlib.util.spec_from_file_location("git_delivery", Path(__file__).parents[1] / "clients/git-delivery/consume.py")
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        return adapter

    def test_malformed_port_is_reported_before_polling(self):
        with self.assertRaisesRegex(ValueError,"invalid port in --docsrc"):
            self.adapter().Client("http://127.0.0.1:8766,","1"*32,"finance","2"*32,None)

    def test_watch_waits_when_empty_and_drains_available_events(self):
        from unittest.mock import Mock, patch, call
        from contextlib import redirect_stdout, redirect_stderr
        import io
        adapter=self.adapter()
        client=Mock()
        repo=Mock()
        idle={"event":None,"next_due_at":None}
        events=[{"event":{"id":uuid4().hex,"kind":"accepted"}} for _ in range(2)]
        client.pull.side_effect=[idle,{**idle,"paused":True},*events,idle,KeyboardInterrupt]
        client.artifacts.return_value={"document.md":b"fixture"}
        repo.publish.side_effect=["a"*40,"b"*40]
        out,err=io.StringIO(),io.StringIO()
        with patch.object(adapter.time,"sleep") as sleep,redirect_stdout(out),redirect_stderr(err):
            self.assertEqual(adapter.run(client,repo),0)
        self.assertEqual(sleep.call_args_list,[call(5),call(5),call(5)])
        self.assertEqual(client.ack.call_args_list,[call(e) for e in events])
        self.assertEqual([json.loads(line)["event_id"] for line in out.getvalue().splitlines()],
                         [e["event"]["id"] for e in events])
        self.assertIn("Watching Docsrc",err.getvalue())
        self.assertIn("Queue empty",err.getvalue())
        self.assertIn("Subscription paused",err.getvalue())
        self.assertIn("Stopped.",err.getvalue())

    def test_one_shot_and_retry_unverified_delivery(self):
        from unittest.mock import Mock,patch,call
        from contextlib import redirect_stdout,redirect_stderr
        import io
        adapter=self.adapter()
        lease={"event":{"id":uuid4().hex,"kind":"accepted"}}
        client=Mock()
        repo=Mock()
        client.pull.return_value={"event":None}
        with patch.object(adapter.time,"sleep") as sleep,redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            self.assertEqual(adapter.run(client,repo,once=True),0)
            sleep.assert_not_called()
            repo.publish.assert_not_called()
        client.pull.return_value=lease
        repo.publish.side_effect=adapter.RetryableError("unverified")
        with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            self.assertEqual(adapter.run(client,repo,once=True),1)
        client.ack.assert_not_called()
        client.pull.side_effect=[lease,lease,KeyboardInterrupt]
        repo.publish.side_effect=[adapter.RetryableError("unverified"),"a"*40]
        out,err=io.StringIO(),io.StringIO()
        with patch.object(adapter.time,"sleep") as sleep,redirect_stdout(out),redirect_stderr(err):
            self.assertEqual(adapter.run(client,repo),0)
        self.assertEqual(sleep.call_args_list,[call(5)])
        client.ack.assert_called_once_with(lease)
        self.assertEqual(len(out.getvalue().splitlines()),1)
        self.assertIn("Retrying in 5s",err.getvalue())

    def test_paused_capability_and_identity_fence(self):
        from unittest.mock import Mock
        adapter=self.adapter()
        client=adapter.Client("http://127.0.0.1:8765","a"*32,"finance","b"*32,None)
        cap={"schema":"DocsrcDelivery/v2","profile":"admitted-artifacts/v2",
             "installation_id":"a"*32,"collection":"finance","subscription_id":"b"*32,
             "state":"paused"}
        client.json=Mock(return_value=cap)
        self.assertTrue(client.pull()["paused"])
        client.json.assert_called_once_with("/capabilities")
        cap["installation_id"]="c"*32
        with self.assertRaisesRegex(RuntimeError,"identity"):
            client.pull()

    def test_command_defaults_to_watch_and_authorization_errors_are_fatal(self):
        from unittest.mock import Mock,patch
        from urllib.error import HTTPError
        adapter=self.adapter()
        args=["--docsrc","http://127.0.0.1:8765","--installation","a"*32,
              "--collection","finance","--subscription","b"*32,"--repo","fixture",
              "--remote","fixture","--branch","main","--confirm-private-destination"]
        with patch.object(adapter,"Client"),patch.object(adapter,"Repository"),patch.object(adapter,"run",return_value=0) as run:
            self.assertEqual(adapter.main(args),0)
            self.assertEqual(run.call_args.kwargs,{"once":False,"poll_interval":5})
            self.assertEqual(adapter.main([*args,"--once","--poll-interval","9"]),0)
            self.assertEqual(run.call_args.kwargs,{"once":True,"poll_interval":9})
        client=adapter.Client("http://127.0.0.1:8765","a"*32,"finance","b"*32,"fixture-token")
        client.opener=Mock()
        client.opener.open.side_effect=HTTPError(client.base,401,"fixture",{},None)
        with self.assertRaisesRegex(RuntimeError,"authorization rejected") as error:
            client.pull()
        self.assertNotIsInstance(error.exception,adapter.RetryableError)
        self.assertNotIn("fixture-token",str(error.exception))
        client.opener.open.assert_called_once()
        client.opener.open.side_effect=HTTPError(client.base,503,"fixture",{},None)
        with self.assertRaises(adapter.RetryableError):
            client.pull()

    def test_verified_user_context_artifact(self):
        from unittest.mock import Mock
        adapter=self.adapter()
        client=adapter.Client("http://127.0.0.1:8765","a"*32,"finance","b"*32,None)
        document=b"# exact source"
        note=b"# User context\n\nOwner research"
        manifest=[{"role":"markdown","name":"document.md","media_type":"text/markdown","size":len(document),"sha256":adapter.digest(document)},
                  {"role":"user_context","name":"user-context.md","media_type":"text/markdown","size":len(note),"sha256":adapter.digest(note)}]
        profile={"monitored_source_id":"e"*32,"research_priority":"experimental"}
        event={"id":"c"*32,"origin_installation":"a"*32,"collection":"finance","kind":"accepted",
               "manifest_digest":adapter.digest(adapter.canonical(manifest)),
               "assessment":{"extensions":{"source_profile/v1":profile}}}
        event["event_digest"]=adapter.digest(adapter.canonical(event))
        lease={"event":event,"artifacts":manifest,"lease_id":"d"*32}
        client.get=Mock(side_effect=[document,note])
        files=client.artifacts(lease)
        self.assertEqual(files["document.md"],document)
        self.assertEqual(files["user-context.md"],note)
        self.assertEqual(json.loads(files["event.json"]),event)
        client.get=Mock(side_effect=[document,b"corrupted"])
        with self.assertRaisesRegex(RuntimeError,"byte verification"):
            client.artifacts(lease)

    def test_preflight_size_diagnostics_before_any_download(self):
        from unittest.mock import Mock
        adapter = self.adapter()
        client = adapter.Client("http://127.0.0.1:8765", "a"*32, "finance", "b"*32, None)
        client.get = Mock()
        manifest = [
            {"role":"markdown", "name":"document.md", "media_type":"text/markdown", "size":8, "sha256":"e"*64},
            {"role":"media", "name":"video.mp4", "media_type":"video/mp4", "size":900*adapter.MIB, "sha256":"f"*64},
        ]
        event = {"id":"c"*32, "origin_installation":"a"*32, "collection":"finance", "kind":"accepted"}

        def lease():
            event["manifest_digest"] = adapter.digest(adapter.canonical(manifest))
            header = {k: v for k, v in event.items() if k != "event_digest"}
            event["event_digest"] = adapter.digest(adapter.canonical(header))
            return {"event":event, "artifacts":manifest, "lease_id":"d"*32}

        with self.assertRaisesRegex(adapter.DeliverySizeError, "artifact 2 is 900.0 MiB"):
            client.artifacts(lease())
        client.get.assert_not_called()
        manifest[1]["sha256"] = "bad"
        with self.assertRaisesRegex(RuntimeError, "invalid SHA-256"):
            client.artifacts(lease())
        client.get.assert_not_called()

    def test_idempotent_remote_commit_and_revocation(self):
        adapter=self.adapter()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, clone = root / "remote", root / "clone"
            def git(*args):
                return subprocess.run(["git", *map(str, args)], check=True, capture_output=True).stdout
            git("init", "--bare", remote)
            git("clone", remote, clone)
            git("-C", clone, "config", "user.name", "Fixture")
            git("-C", clone, "config", "user.email", "fixture@example.invalid")
            git("-C", clone, "commit", "--allow-empty", "-m", "init")
            git("-C", clone, "push", "origin", "HEAD:refs/heads/main")
            repo = adapter.Repository(clone, str(remote), "main")
            event = {"id": uuid4().hex, "kind": "accepted"}
            files = {"document.md": b"private marker", "user-context.md": b"# User context\n\nNote", "event.json": b"{}"}
            first = repo.publish(event, files)
            self.assertEqual(repo.publish(event, files), first)
            self.assertEqual(git("-C", remote, "show", f"main:events/{event['id']}/document.md"), files["document.md"])
            self.assertEqual(git("-C",remote,"show",f"main:events/{event['id']}/user-context.md"),files["user-context.md"])
            revoke = {"id": uuid4().hex, "kind": "withdraw", "accepted_event_id": event["id"]}
            old = repo.publish(revoke, {"event.json": b"revoked"})
            self.assertEqual(repo.publish(revoke, {"event.json": b"revoked"}), old)
            self.assertFalse(repo.paths(old, "events/" + event["id"] + "/"))
            self.assertEqual(git("-C", clone, "status", "--porcelain"), b"")
            # A live consumer must not follow a changed or additional push target.
            git("-C",clone,"remote","set-url","--add","--push","origin",str(remote))
            git("-C",clone,"remote","set-url","--add","--push","origin",str(root/"other"))
            with self.assertRaisesRegex(RuntimeError,"Git push origin differs"):
                repo.publish({"id":uuid4().hex,"kind":"accepted"},files)
