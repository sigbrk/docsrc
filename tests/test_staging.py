"""Private candidate lifecycle, permission fences and restart recovery."""
from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.catalog import Catalog
from docsrc.core.commands import Actor, Conflict, CoreError, IntegrityError, IntakeRequest, LOCAL_OWNER, ReviewCommand, StageReceipt
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.staging import Staging
from docsrc.export.service import ExportOptions, prepare_export


def packet(key: str, body: str = "Fixture body", *, title: str = "Fixture title") -> DocumentPacket:
    return DocumentPacket(DocumentIdentity("fixture",key),DocumentMetadata(title,authors=("Fixture Author",)),
                          body.encode(),(Artifact("original","source.txt","text/plain",body.encode()),),
                          "full_text",Provenance("fixture",datetime.now(timezone.utc)))


def command(key, value, policy=AdmissionPolicy.STAGE, collection="reference"):
    return IntakeRequest(key,collection,policy,value)


def action(key, staged, operation, **options):
    return ReviewCommand(key,staged.candidate_id,staged.revision,operation,**options)


class StagingTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.state=self.root/"state"
        self.notes=self.root/"notes"
        initialize(self.state,self.notes)

    def cli(self,*args):
        return subprocess.run([sys.executable,"-m","docsrc","--installation",str(self.state),*args],
                              capture_output=True,check=False)

    def _staging_http(self, lib, dispatch, path="/api/v2/collections/reference/staging"):
        # Exercise the real authenticated HTTP route and writer dispatcher
        # without needing network/Unix sockets in the test environment.
        from email.message import Message
        from types import SimpleNamespace
        from docsrc.server.auth import Credentials, Sessions
        from docsrc.server.http import Handler, SESSION_COOKIE
        from docsrc.server.runtime import Application

        class FixtureHandler(Handler):
            def _send(self, code, data, media, headers=None):
                if getattr(self,"_defer_response",False):
                    return super()._send(code,data,media,headers)
                self.response=(code,json.loads(data))

        credentials=Credentials(lib.db)
        sessions=Sessions(credentials,trusted=True)
        token,_=sessions.start(credentials.trusted_owner())
        handler=object.__new__(FixtureHandler)
        handler.command="GET"
        handler.path=path
        handler.headers=Message()
        handler.headers["Host"]="127.0.0.1:8765"
        handler.headers["Cookie"]=f"{SESSION_COOKIE}={token}"
        app=Application(lib,credentials,sessions,"fixture-service","fixture-nonce","trusted")
        handler.server=SimpleNamespace(app=app,dispatch=dispatch,authorities={"127.0.0.1:8765"})
        return handler

    def test_http_staging_snapshot_retries_after_payload_release(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        import time
        from docsrc.server.runtime import WriterDispatch

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            kept=stage.stage(LOCAL_OWNER,command("keep",packet("keep")))
            removed=stage.stage(LOCAL_OWNER,command("release",AcquisitionRequest("https://example.org/staged")))
            payload=stage._row("reference",removed.candidate_id)["input_payload"]
            dispatch=WriterDispatch(db)
            selected=Event()
            released=Event()
            observed=[]
            original=Staging._payload

            def overlap(reader,row,column):
                if reader.db is not db and row["id"]==removed.candidate_id:
                    selected.set()  # The WAL snapshot contains the old row.
                    if not released.wait(5):
                        raise AssertionError("fixture writer did not release payload")
                    try:
                        return original(reader,row,column)
                    except IntegrityError as exc:
                        observed.append(str(exc))
                        raise
                return original(reader,row,column)

            handler=self._staging_http(lib,dispatch)
            with ThreadPoolExecutor(max_workers=1) as worker, patch.object(Staging,"_payload",overlap):
                pending=worker.submit(handler._handle)
                try:
                    self.assertTrue(selected.wait(5),"reader did not select the staged payload")
                    stage.review(LOCAL_OWNER,action("discard-overlap",removed,"discard"))
                    self.assertFalse((i.staging/payload).exists())
                    released.set()
                    deadline=time.monotonic()+5
                    while not pending.done() and time.monotonic()<deadline:
                        if not dispatch.run_one():
                            time.sleep(.005)
                    self.assertTrue(pending.done(),"snapshot retry did not complete")
                    pending.result()
                    self.assertEqual(observed,["managed directory is missing"])
                    self.assertFalse(hasattr(handler,"_writer_wait"))
                    status,value=handler.response
                    self.assertEqual(status,200,value)
                    self.assertEqual(value["total"],1)
                    self.assertEqual(value["items"][0]["candidate_id"],kept.candidate_id)
                    self.assertEqual(value["capacity"]["inbox_items"],1)
                finally:
                    released.set()
                    dispatch.close()

    def test_http_staging_snapshot_missing_owned_payload_fails_closed(self):
        from concurrent.futures import ThreadPoolExecutor
        import shutil
        from docsrc.server.runtime import WriterDispatch

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            item=stage.stage(LOCAL_OWNER,command("missing",AcquisitionRequest("https://example.org/missing")))
            handler_payload=stage._row("reference",item.candidate_id)["input_payload"]
            dispatch=WriterDispatch(db)
            try:
                def read_without_dispatch(handler):
                    with ThreadPoolExecutor(max_workers=1) as worker:
                        future=worker.submit(handler._handle)
                        try:
                            future.result(timeout=5)
                        except BaseException:
                            dispatch.close()  # Do not hang if a regression queues the read.
                            raise

                # Normal reads still do not queue behind the writer, even
                # while a transaction modifying the candidate is open.
                handler=self._staging_http(lib,dispatch)
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE stage_candidates SET revision=revision+1 WHERE id=?",(item.candidate_id,))
                try:
                    read_without_dispatch(handler)
                finally:
                    db.rollback()
                self.assertEqual(handler.response[0],200)
                self.assertEqual(handler.response[1]["items"][0]["revision"],item.revision)
                self.assertFalse(hasattr(handler,"_writer_wait"))

                # Genuine corruption (no committed change since the reader's
                # snapshot) must not be hidden or converted to an empty queue.
                shutil.rmtree(i.staging/handler_payload)
                broken=self._staging_http(lib,dispatch)
                with self.assertLogs("docsrc.server.http","WARNING") as captured:
                    read_without_dispatch(broken)
                self.assertEqual(broken.response[0],503)
                self.assertIn("IntegrityError",captured.output[0])
                self.assertNotIn(str(i.staging),captured.output[0])
                self.assertFalse(hasattr(broken,"_writer_wait"))
                self.assertEqual(stage._row("reference",item.candidate_id)["state"],"inbox")
                self.assertEqual(db.execute("SELECT status FROM stage_payloads WHERE id=?",
                                            (handler_payload,)).fetchone()[0],"owned")
            finally:
                dispatch.close()

    def test_staging_orders_post_and_capture_dates_independently(self):
        with open_installation(self.state) as (i,db):
            stage=Staging(Library(i,db))
            ids=[]
            for name,stamp in [("latest","2026-02-02"),("early","2026-02-01"),("unknown",None)]:
                item=packet(name)
                receipt=stage.stage(LOCAL_OWNER,command(name,replace(item,metadata=replace(item.metadata,published_at=stamp))))
                ids.append(receipt.candidate_id)
            with db:
                db.execute("UPDATE stage_candidates SET updated_at='2099-01-01' WHERE id=?",(ids[0],))
            def ordered(sort):
                return [r["candidate_id"] for r in stage.list(LOCAL_OWNER,query="sort:"+sort)["items"]]
            self.assertEqual(ordered("newest"),ids)
            self.assertEqual(ordered("oldest"),[ids[1],ids[0],ids[2]])
            self.assertEqual(ordered("captured-newest"),ids[::-1])
            self.assertEqual(ordered("captured-oldest"),ids)

    def test_staging_search_and_all_matching_selection(self):
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.core.collections import create_collection
        with open_installation(self.state) as (i,db):
            stage=Staging(Library(i,db))
            matches=[]
            for n in range(31):
                value=packet("match-"+str(n),title="Research "+str(n))
                tags=("field-notes",) if n%2 else ("field-notes/archived",)
                value=replace(value,metadata=replace(value.metadata,tags=tags))
                matches.append(stage.stage(LOCAL_OWNER,command("match-"+str(n),value)))
            other=packet("other",title="Unrelated")
            stage.stage(LOCAL_OWNER,command("other",replace(other,metadata=replace(other.metadata,authors=("Other Author",)))))
            stage.review(LOCAL_OWNER,action("aside",matches[0],"filter"))
            first=stage.list(LOCAL_OWNER,query="research",author="fixture",limit=25)
            self.assertEqual(len(first["items"]),25)
            self.assertEqual(first["next_offset"],25)
            self.assertEqual(first["total"],30)
            self.assertEqual(stage.list(LOCAL_OWNER,query="research",author="fixture",limit=25,offset=100)["total"],30)
            self.assertEqual(stage.list(LOCAL_OWNER,kind="other")["total"],31)
            self.assertEqual(stage.list(LOCAL_OWNER,kind="file:.txt",author="fixture")["total"],30)
            self.assertEqual(stage.list(LOCAL_OWNER,kind="tweet")["total"],0)
            self.assertEqual(stage.suggestions(LOCAL_OWNER,state="inbox")["tags"],["field-notes","field-notes/archived"])
            self.assertEqual(stage.suggestions(LOCAL_OWNER,state="filtered")["tags"],["field-notes/archived"])
            tagged=stage.list(LOCAL_OWNER,query="research",author="fixture",tag="field-notes",limit=5,offset=5)
            self.assertEqual((tagged["total"],len(tagged["items"]),tagged["next_offset"]),(15,5,10))
            expr='from:Fixture from:Other -from:Other tag:field-notes research type:file:.txt'
            self.assertEqual(stage.list(LOCAL_OWNER,query=expr,limit=1)["total"],15)
            self.assertEqual(stage.list(LOCAL_OWNER,query=expr,selection=True),
                             stage.list(LOCAL_OWNER,tag="field-notes",selection=True))
            exact=stage.list(LOCAL_OWNER,tag="field-notes",selection=True)
            self.assertEqual({item["candidate_id"] for item in exact["items"]},{r.candidate_id for r in matches[1::2]})
            self.assertEqual(stage.suggestions(LOCAL_OWNER)["authors"],["Fixture Author","Other Author"])
            Scheduler(stage.library).configure(LOCAL_OWNER,ScheduleDefinition(
                kind="substack",settings={"feeds":[{"endpoint":"https://fixture-news.substack.com/feed"}]}))
            with db:
                db.execute("""UPDATE sources SET name='Fixture Author',aliases='["Former byline"]'
                    WHERE collection='reference'""")
            self.assertEqual(stage.suggestions(LOCAL_OWNER)["author_aliases"]["Fixture Author"],
                             ["fixture-news","Former byline"])
            self.assertEqual(len(stage.list(LOCAL_OWNER,query="research",author="fixture",limit=25,offset=25)["items"]),5)
            selected=stage.list(LOCAL_OWNER,query="research",author="fixture",selection=True)["items"]
            self.assertEqual({item["candidate_id"] for item in selected},{r.candidate_id for r in matches[1:]})
            self.assertTrue(all(item["revision"]==1 for item in selected))
            self.assertEqual(len(stage.list(LOCAL_OWNER,state="filtered",author="fixture")["items"]),1)
            self.assertEqual(len(stage.list(LOCAL_OWNER,state="all",author="fixture")["items"]),31)
            create_collection(db,"other",library=i.library)
            owner=Actor("other-owner",frozenset({"other"}),can_save=True,can_review=True)
            stage.stage(owner,command("other-match",packet("other-match"),collection="other"))
            self.assertEqual(len(stage.list(owner,"other",author="fixture",selection=True)["items"]),1)
            self.assertEqual(stage.suggestions(owner,"other")["authors"],["Fixture Author"])
            self.assertNotIn("field-notes",stage.suggestions(owner,"other")["tags"])
            self.assertEqual(stage.suggestions(owner,"other")["author_aliases"],{})
            self.assertEqual(len(stage.list(LOCAL_OWNER,author="fixture",selection=True)["items"]),30)

    def test_stage_is_private_and_replay_never_changes_policy(self):
        submitter=Actor("capture",frozenset({"reference"}),can_stage=True)
        value=packet("private","Private fixture text")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            with patch("docsrc.core.staging.produce",side_effect=AssertionError("Stage must not acquire")):
                first=acquire(lib,submitter,command("first",value))
                self.assertIsInstance(first,StageReceipt)
                self.assertEqual((first.status,first.retrieval,first.revision),("staged","ready",1))
                replay=acquire(lib,submitter,command("first",replace(value,provenance=Provenance("fixture",datetime.now(timezone.utc)))))
                self.assertEqual(replay,first)
                same=acquire(lib,LOCAL_OWNER,command("classify",value,AdmissionPolicy.CLASSIFY))
                self.assertEqual(same.candidate_id,first.candidate_id)
                self.assertEqual(db.execute("SELECT count(*) FROM stage_candidates").fetchone()[0],1)
                self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],0)
                self.assertEqual(lib.list(LOCAL_OWNER),[])
                self.assertEqual(Catalog(lib).search(LOCAL_OWNER,query="private")["items"],[])
                result,_=prepare_export(lib,LOCAL_OWNER,ExportOptions())
                self.assertNotIn("Private fixture text",result.markdown)
                self.assertEqual(list(i.library.rglob("*.md")),[])
                self.assertEqual(len(list(i.staging.iterdir())),1)
                with self.assertRaises(CoreError):
                    stage.show(submitter,first.candidate_id)
                with self.assertRaises(CoreError):
                    acquire(lib,submitter,command("save",value,AdmissionPolicy.AUTO_SAVE))
                with self.assertRaises(Conflict):
                    acquire(lib,submitter,command("first",packet("private","Changed text")))
                with self.assertRaises(Conflict):
                    acquire(lib,submitter,command("first",value,AdmissionPolicy.CLASSIFY))
                with self.assertRaises(Conflict):
                    acquire(lib,LOCAL_OWNER,command("classify",value,AdmissionPolicy.AUTO_SAVE))
                preview=stage.show(LOCAL_OWNER,first.candidate_id)
                self.assertEqual(preview["outputs"][0]["preview"],"Private fixture text")
                self.assertEqual(stage.read_artifact(LOCAL_OWNER,first.candidate_id,1,"original","source.txt"),value.assets[0].data)
                self.assertEqual({s["admission"] for s in preview["submissions"]},{"stage","classify"})
            # Review permission alone is not permission to accept a document.
            reviewer=Actor("reviewer",frozenset({"reference"}),can_review=True)
            with self.assertRaises(CoreError):
                stage.review(reviewer,action("denied",first,"promote"))
            approved=stage.review(LOCAL_OWNER,action("approve",first,"promote"))
            self.assertEqual(approved.status,"promoted")
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(list(i.staging.iterdir()),[])
            self.assertEqual(stage.show(LOCAL_OWNER,first.candidate_id)["outputs"][0]["document_id"],lib.list(LOCAL_OWNER)[0]["document_id"])
            self.assertEqual(acquire(lib,submitter,command("first",value)).status,"promoted")
            self.assertEqual(stage.review(LOCAL_OWNER,action("approve",first,"promote")),approved)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_locator_acquisition_freezes_bytes_and_requires_new_review(self):
        locator=AcquisitionRequest("https://example.org/story")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            with patch("docsrc.core.staging.produce",return_value=packet("story","Frozen acquired content")) as producer:
                staged=acquire(lib,LOCAL_OWNER,command("stage",locator))
                self.assertEqual(staged.retrieval,"unacquired")
                producer.assert_not_called()
                with self.assertRaises(Conflict):
                    stage.review(LOCAL_OWNER,action("early",staged,"promote"))
                ready=stage.review(LOCAL_OWNER,action("acquire",staged,"acquire"))
                producer.assert_called_once_with(locator, installation_state=i.state)
                self.assertEqual((ready.status,ready.retrieval,ready.revision),("staged","ready",2))
                self.assertEqual(lib.list(LOCAL_OWNER),[])
                self.assertEqual(stage.review(LOCAL_OWNER,action("acquire",staged,"acquire")),ready)
                producer.assert_called_once()
            with patch("docsrc.core.staging.produce",side_effect=AssertionError("promotion must use frozen bytes")):
                with self.assertRaises(Conflict):
                    stage.review(LOCAL_OWNER,action("stale",staged,"promote"))
                promoted=stage.review(LOCAL_OWNER,action("promote",ready,"promote"))
            self.assertEqual(promoted.status,"promoted")
            self.assertIn(b"Frozen acquired content",lib.read_markdown(LOCAL_OWNER,lib.list(LOCAL_OWNER)[0]["document_id"]))
            self.assertEqual(list(i.staging.iterdir()),[])

    def test_changed_accepted_source_requires_refresh_before_promotion(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            # A candidate that already existed when the source was saved
            # still needs an explicit baseline refresh before promotion.
            staged=acquire(lib,LOCAL_OWNER,command("candidate",packet("a","Reviewed replacement")))
            original=acquire(lib,LOCAL_OWNER,command("base",packet("a","Base"),AdmissionPolicy.AUTO_SAVE))
            with self.assertRaisesRegex(Conflict,"already saved in the Library"):
                acquire(lib,LOCAL_OWNER,command("duplicate",packet("a","Base")))
            concurrent=acquire(lib,LOCAL_OWNER,command("other",packet("a","Changed since review"),AdmissionPolicy.AUTO_SAVE))
            self.assertNotEqual(original.version_id,concurrent.version_id)
            with self.assertRaisesRegex(Conflict,"refresh"):
                stage.review(LOCAL_OWNER,action("stale",staged,"promote"))
            self.assertIn(b"Changed since review",lib.read_markdown(LOCAL_OWNER,original.document_id))
            refreshed=stage.review(LOCAL_OWNER,action("refresh",staged,"refresh"))
            self.assertEqual(refreshed.revision,staged.revision+1)
            self.assertEqual(stage.show(LOCAL_OWNER,staged.candidate_id)["baseline"],[[original.document_id,concurrent.version_id]])
            stage.review(LOCAL_OWNER,action("promote",refreshed,"promote"))
            self.assertIn(b"Reviewed replacement",lib.read_markdown(LOCAL_OWNER,original.document_id))
            self.assertEqual(len(lib.versions(LOCAL_OWNER,original.document_id)),3)

    def test_popup_history_tracks_manual_review_without_creating_a_capture(self):
        from docsrc.server.capture import capture_lookup
        url="https://fixture.substack.com/p/example"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            def lookup():
                return capture_lookup(lib,LOCAL_OWNER,"reference",url+"?utm_source=test")
            before=db.total_changes
            self.assertFalse(lookup()["seen"])
            self.assertEqual(db.total_changes,before)
            receipt=stage.stage(LOCAL_OWNER,command("manual",AcquisitionRequest(url)))
            self.assertEqual(lookup()["status"],"staged")
            filtered=stage.review(LOCAL_OWNER,action("aside",receipt,"filter"))
            match=lookup()
            self.assertEqual(match["status"],"set_aside")
            self.assertNotIn("assessment",match)
            self.assertFalse(match["saved"])
            stage.review(LOCAL_OWNER,action("restore",filtered,"restore"))
            self.assertEqual(lookup()["status"],"staged")

    def test_filter_restore_quota_discard_and_suppression(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1024,overflow="reject")
            value=packet("first","Sensitive fixture")
            first=acquire(lib,LOCAL_OWNER,command("stage",value))
            filtered=stage.review(LOCAL_OWNER,action("filter",first,"filter"))
            self.assertEqual(filtered.status,"filtered")
            self.assertEqual(stage.list(LOCAL_OWNER)["items"],[])
            self.assertEqual(stage.list(LOCAL_OWNER,state="filtered")["items"][0]["candidate_id"],first.candidate_id)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["capacity_reasons"],["items"])
            with self.assertRaisesRegex(CoreError,"capacity"):
                acquire(lib,LOCAL_OWNER,command("other",packet("second")))
            with self.assertRaises(Conflict):
                stage.review(LOCAL_OWNER,action("filtered-promote",filtered,"promote"))
            restored=stage.review(LOCAL_OWNER,action("restore",filtered,"restore"))
            self.assertEqual(restored.status,"staged")
            with self.assertRaises(Conflict):
                stage.review(LOCAL_OWNER,action("stale-discard",first,"discard"))
            discarded=stage.review(LOCAL_OWNER,action("discard",restored,"discard"))
            self.assertEqual(discarded.status,"discarded")
            self.assertEqual(stage.capacity(LOCAL_OWNER)["bytes"],0)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["items"],0)
            self.assertEqual(list(i.staging.iterdir()),[])
            self.assertEqual(db.execute("SELECT count(*) FROM stage_payloads").fetchone()[0],0)
            retained=dict(db.execute("SELECT * FROM stage_candidates").fetchone())
            for field in ("input_payload","prepared_payload","baseline"):
                self.assertIsNone(retained[field])
            self.assertNotIn("Sensitive fixture",json.dumps(retained))
            self.assertNotIn("outputs",stage.show(LOCAL_OWNER,first.candidate_id))
            self.assertEqual(acquire(lib,LOCAL_OWNER,command("again",value)).status,"discarded")
            self.assertEqual(stage.review(LOCAL_OWNER,action("discard",restored,"discard")),discarded)
            another=acquire(lib,LOCAL_OWNER,command("other",packet("second")))
            self.assertEqual(another.status,"staged")

    def test_capacity_reports_storage_at_less_than_the_item_limit(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            acquire(lib,LOCAL_OWNER,command("large",packet("large","Synthetic storage fixture")))
            size=stage.capacity(LOCAL_OWNER)["bytes"]
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=1000,max_bytes=size,overflow="reject")
            capacity=stage.capacity(LOCAL_OWNER)
            self.assertEqual((capacity["items"],capacity["max_items"]),(1,1000))
            self.assertTrue(capacity["backpressure"])
            self.assertEqual(capacity["capacity_reasons"],["collection_bytes"])

    def test_oldest_first_eviction_protects_deferred_items_and_accepted_library(self):
        from docsrc.core.collections import create_collection, local_collection_actor
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["overflow_policy"],"oldest-first")
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=3,max_bytes=1024)
            saved=lib.save(LOCAL_OWNER,command("accepted",packet("accepted","Accepted original"),AdmissionPolicy.AUTO_SAVE))
            deferred=stage.stage(LOCAL_OWNER,command("deferred",packet("deferred")))
            stage.review(LOCAL_OWNER,action("defer",deferred,"filter"))
            old=stage.stage(LOCAL_OWNER,command("old",packet("old","Old private content")))
            newer=stage.stage(LOCAL_OWNER,command("newer",packet("newer","Newer private content")))
            # Timestamp order, not viewing time or ID order, determines eviction.
            with db:
                db.execute("UPDATE stage_candidates SET created_at=? WHERE id=?",("2026-01-01T00:00:00Z",old.candidate_id))
                db.execute("UPDATE stage_candidates SET created_at=? WHERE id=?",("2026-01-02T00:00:00Z",newer.candidate_id))
            create_collection(db,"other",library=i.library)
            other_actor=local_collection_actor(db,"other")
            other=stage.stage(other_actor,command("other",packet("other"),collection="other"))
            incoming=stage.stage(LOCAL_OWNER,command("incoming",packet("incoming")))
            summary=stage.show(LOCAL_OWNER,old.candidate_id)
            self.assertEqual((summary["state"],summary["reason_code"]),("discarded","capacity_evicted"))
            self.assertEqual(stage.show(LOCAL_OWNER,deferred.candidate_id)["state"],"filtered")
            self.assertEqual(stage.show(LOCAL_OWNER,newer.candidate_id)["state"],"inbox")
            self.assertEqual(stage.show(LOCAL_OWNER,incoming.candidate_id)["state"],"inbox")
            self.assertEqual(stage.show(other_actor,other.candidate_id,"other")["state"],"inbox")
            self.assertEqual(stage.capacity(LOCAL_OWNER)["items"],3)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],1)
            self.assertEqual(db.execute("SELECT count(*) FROM stage_payloads WHERE candidate_id=?",(old.candidate_id,)).fetchone()[0],0)
            with self.assertRaises(Conflict):
                stage.review(LOCAL_OWNER,action("stale",old,"promote"))
            self.assertEqual(stage.stage(LOCAL_OWNER,command("old",packet("old","Old private content"))).status,"discarded")
            self.assertIn(b"Accepted original",lib.read_markdown(LOCAL_OWNER,saved.document_id))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
        with open_installation(self.state) as (i,db):
            stage=Staging(Library(i,db))
            self.assertEqual(stage.capacity(LOCAL_OWNER)["overflow_policy"],"oldest-first")
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],1)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=3,max_bytes=1024)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["overflow_policy"],"oldest-first")

    def test_eviction_requires_complete_capacity_plan_and_verified_write(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=2,max_bytes=20,overflow="oldest-first")
            old=stage.stage(LOCAL_OWNER,command("old",packet("old","a"*8)))
            protected=stage.stage(LOCAL_OWNER,command("protected",packet("protected","b"*8)))
            stage.review(LOCAL_OWNER,action("defer",protected,"filter"))
            with self.assertRaisesRegex(CoreError,"capacity"):
                stage.stage(LOCAL_OWNER,command("too-large",packet("large","c"*16)))
            self.assertEqual(stage.show(LOCAL_OWNER,old.candidate_id)["state"],"inbox")
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],0)
            with patch("docsrc.core.staging.write_new",side_effect=OSError("fixture write failed")):
                with self.assertRaises(OSError):
                    stage.stage(LOCAL_OWNER,command("new",packet("new","c"*8)))
            self.assertEqual(stage.show(LOCAL_OWNER,old.candidate_id)["state"],"inbox")
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],0)
            stage.recover()
            new=stage.stage(LOCAL_OWNER,command("new",packet("new","c"*8)))
            self.assertEqual(stage.show(LOCAL_OWNER,new.candidate_id)["state"],"inbox")
            self.assertEqual(stage.show(LOCAL_OWNER,old.candidate_id)["reason_code"],"capacity_evicted")
            self.assertEqual(stage.show(LOCAL_OWNER,protected.candidate_id)["state"],"filtered")
            self.assertLessEqual(stage.capacity(LOCAL_OWNER)["bytes"],20)

    def test_acquisition_growth_evicts_other_eligible_candidate_not_itself(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=2,max_bytes=20,overflow="oldest-first")
            old=stage.stage(LOCAL_OWNER,command("old",packet("old","a"*12)))
            request=stage.stage(LOCAL_OWNER,command("request",AcquisitionRequest("https://example.org/paper")))
            with patch("docsrc.core.staging.produce",return_value=packet("new","b"*12)):
                ready=stage.review(LOCAL_OWNER,action("acquire",request,"acquire"))
            self.assertEqual(ready.retrieval,"ready")
            self.assertEqual(stage.show(LOCAL_OWNER,old.candidate_id)["reason_code"],"capacity_evicted")
            self.assertEqual(stage.capacity(LOCAL_OWNER)["items"],1)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["bytes"],12)

    def test_multi_output_promotion_resumes_and_fences_competing_writes(self):
        values=(packet("one","First frozen output"),packet("two","Second frozen output"))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            staged=acquire(lib,LOCAL_OWNER,command("feed",AcquisitionRequest("https://example.org/feed")))
            with patch("docsrc.core.staging.produce",return_value=values) as producer:
                ready=stage.review(LOCAL_OWNER,action("acquire",staged,"acquire"))
                producer.assert_called_once()
            self.assertEqual(stage.show(LOCAL_OWNER,ready.candidate_id)["output_count"],2)
            promote=action("promote",ready,"promote")
            real_save=lib.save
            calls=0
            def interrupted(*args,**kw):
                nonlocal calls
                calls+=1
                if calls==2:
                    raise OSError("fixture interruption")
                return real_save(*args,**kw)
            with patch.object(lib,"save",side_effect=interrupted):
                with self.assertRaisesRegex(IntegrityError,"1/2 outputs"):
                    stage.review(LOCAL_OWNER,promote)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(stage.show(LOCAL_OWNER,ready.candidate_id)["state"],"promoting")
            with self.assertRaisesRegex(Conflict,"unfinished reviewed promotion"):
                acquire(lib,LOCAL_OWNER,command("compete",packet("one","Competing write"),AdmissionPolicy.AUTO_SAVE))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            with patch("docsrc.core.staging.produce",side_effect=AssertionError("must not reacquire")):
                finished=stage.review(LOCAL_OWNER,promote)
            self.assertEqual(finished.status,"promoted")
            self.assertEqual(len(lib.list(LOCAL_OWNER)),2)
            self.assertEqual(len(stage.show(LOCAL_OWNER,ready.candidate_id)["outputs"]),2)
            self.assertEqual(list(i.staging.iterdir()),[])
            self.assertEqual(list(i.work.iterdir()),[])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            acquire(lib,LOCAL_OWNER,command("after",packet("other"),AdmissionPolicy.AUTO_SAVE))
            self.assertEqual(len(lib.list(LOCAL_OWNER)),3)

    def test_private_payload_interrupted_write_and_discard_cleanup(self):
        value=packet("a","Exact private bytes")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            with patch("docsrc.core.staging.write_new",side_effect=OSError("interrupted payload")):
                with self.assertRaises(OSError):
                    acquire(lib,LOCAL_OWNER,command("stage",value))
            self.assertEqual(db.execute("SELECT count(*) FROM stage_candidates").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM stage_payloads WHERE status='writing'").fetchone()[0],1)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            stage.recover()
            self.assertEqual(list(i.staging.iterdir()),[])
            staged=acquire(lib,LOCAL_OWNER,command("stage",value))
            discard=action("discard",staged,"discard")
            with patch("docsrc.core.staging.shutil.rmtree",side_effect=OSError("interrupted cleanup")):
                with self.assertRaises(OSError):
                    stage.review(LOCAL_OWNER,discard)
            self.assertEqual(stage.show(LOCAL_OWNER,staged.candidate_id)["state"],"discarding")
            with self.assertRaises(Conflict):
                stage.read_artifact(LOCAL_OWNER,staged.candidate_id,staged.revision,"original","source.txt")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            self.assertEqual(stage.review(LOCAL_OWNER,discard).status,"discarded")
            self.assertEqual(list(i.staging.iterdir()),[])
            self.assertEqual(db.execute("SELECT count(*) FROM stage_payloads").fetchone()[0],0)

    def test_hosted_approval_and_uncertain_acquisition_replay(self):
        data=base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aA3sAAAAASUVORK5CYII=")
        request=AcquisitionRequest(file=Artifact("original","fixture.png","image/png",data),
                                   profile="tweet-screenshot",vision_model="fixture/model")
        submitter=Actor("capture",frozenset({"reference"}),can_stage=True)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            with patch("docsrc.core.staging.produce",side_effect=KeyboardInterrupt) as producer:
                staged=acquire(lib,submitter,command("stage",request))
                producer.assert_not_called()
                with self.assertRaisesRegex(CoreError,"explicit"):
                    stage.review(LOCAL_OWNER,action("no-approval",staged,"acquire"))
                producer.assert_not_called()
                allowed=action("approved",staged,"acquire",allow_hosted_vision=True)
                with self.assertRaises(KeyboardInterrupt):
                    stage.review(LOCAL_OWNER,allowed)
                producer.assert_called_once()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            with patch("docsrc.core.staging.produce",side_effect=AssertionError("uncertain attempt must not repeat")):
                stage.recover()
                item=stage.show(LOCAL_OWNER,staged.candidate_id)
                self.assertEqual(item["retrieval"],"uncertain")
                with self.assertRaisesRegex(CoreError,"new request ID"):
                    stage.review(LOCAL_OWNER,allowed)
                self.assertEqual(lib.list(LOCAL_OWNER),[])
                self.assertEqual(stage.read_artifact(LOCAL_OWNER,staged.candidate_id,item["revision"],"original","fixture.png"),data)

    def test_bulk_review_collection_scope_and_stale_items(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            a=acquire(lib,LOCAL_OWNER,command("a",packet("a")))
            b=acquire(lib,LOCAL_OWNER,command("b",packet("b")))
            stage.review(LOCAL_OWNER,action("filter-b",b,"filter"))
            results=stage.bulk(LOCAL_OWNER,(action("filter-a",a,"filter"),action("stale-b",b,"discard")))
            self.assertEqual([r["status"] for r in results],["filtered","failed"])
            with db:
                db.execute("INSERT INTO collections VALUES ('isolated')")
            other=Actor("other",frozenset({"isolated"}),can_stage=True,can_review=True)
            hidden=acquire(lib,other,command("private",packet("a"),collection="isolated"))
            self.assertNotEqual(hidden.candidate_id,a.candidate_id)
            with self.assertRaises(CoreError):
                stage.show(LOCAL_OWNER,hidden.candidate_id,"isolated")
            self.assertEqual(len(stage.list(other,"isolated")["items"]),1)

    def test_cli_stage_review_and_promote(self):
        source=self.root/"input.txt"
        source.write_bytes(b"CLI private fixture")
        staged=self.cli("stage",str(source),"--request-id","cli-stage")
        self.assertEqual(staged.returncode,0,staged.stderr)
        receipt=json.loads(staged.stdout)
        self.assertEqual(receipt["status"],"staged")
        self.assertEqual(json.loads(self.cli("library","list").stdout),[])
        ready=self.cli("review","acquire",receipt["candidate_id"],"--revision",str(receipt["revision"]),"--request-id","cli-acquire")
        self.assertEqual(ready.returncode,0,ready.stderr)
        frozen=json.loads(ready.stdout)
        source.write_bytes(b"External original changed")
        promoted=self.cli("review","promote",receipt["candidate_id"],"--revision",str(frozen["revision"]),"--request-id","cli-promote")
        self.assertEqual(promoted.returncode,0,promoted.stderr)
        self.assertEqual(json.loads(promoted.stdout)["status"],"promoted")
        row=json.loads(self.cli("library","list").stdout)[0]
        self.assertIn(b"CLI private fixture",self.cli("library","show",row["source_id"]).stdout)
        self.assertEqual(source.read_bytes(),b"External original changed")


if __name__=="__main__":
    unittest.main()
