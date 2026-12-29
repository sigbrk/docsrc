"""Portable collection transfer: disposable SQLite/files and offline handoff."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.catalog import Catalog
from docsrc.core.collection_transfer import (
    abort_transfer, activate_transfer, commit_transfer, export_transfer,
    import_transfer, plan_transfer,
)
from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.commands import Conflict, CoreError, IntakeRequest, ReviewCommand
from docsrc.core.deletion import delete, plan_delete, withdraw
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import (
    AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata,
    DocumentPacket, Provenance, DocumentIdentity,
)
from docsrc.core.staging import Staging
from docsrc.export.service import ExportOptions, prepare_export
from docsrc.server.auth import Credentials, AuthenticationError
from docsrc.server.capture import capture_status, submit
from test_connectors import FEED


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def packet(key: str, text: str) -> DocumentPacket:
    return DocumentPacket(DocumentIdentity("fixture", key), DocumentMetadata("Fixture " + key),
                          ("# " + text + "\n").encode(),
                          (Artifact("original", "source.txt", "text/plain", text.encode()),),
                          "full_text", Provenance("fixture", NOW))


def command(key: str, text: str, *, request: str | None = None,
            collection: str = "biology", admission=AdmissionPolicy.AUTO_SAVE) -> IntakeRequest:
    return IntakeRequest(request or key, collection, admission, packet(key, text))


class CollectionTransferTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "source-state"
        self.notes = self.root / "source-library"
        self.bundle = self.root / "bundle"
        self.target = self.root / "target"
        initialize(self.state, self.notes, collection="biology")
        with open_installation(self.state) as (i, db):
            create_collection(db, "finance", library=i.library)

    def test_complete_scoped_handoff_preserves_state_and_isolation(self) -> None:
        cookie = self.state / "cookies" / "substack.com" / "substack.com.cookie"
        cookie.parent.parent.mkdir(mode=0o700)
        cookie.parent.mkdir(mode=0o700)
        cookie.write_text("substack.sid=transfer-cookie-regression")
        cookie.chmod(0o600)
        capture_id = str(uuid4())
        forward_id = str(uuid4())
        raw = json.dumps({
            "schema_version": 2, "capture_id": capture_id, "source_channel": "fixture",
            "sensitivity": "unknown", "items": [{"item_id": "entry", "text": "captured fixture",
                "capture_intent": "content_only", "handling_intent": "retain"}],
        }).encode()
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            bio = local_collection_actor(db, "biology")
            fin = local_collection_actor(db, "finance")
            first = lib.save(bio, command("paper", "original biological text"))
            current = lib.save(bio, command("paper", "updated biological text", request="new"))
            self.assertEqual(first.document_id, current.document_id)
            self.assertNotEqual(first.version_id, current.version_id)
            previous_bytes = lib.read_markdown(bio, first.document_id, "biology", version_id=first.version_id)
            lib.add_alias(bio, first.document_id, DocumentIdentity("fixture", "alias"), "owner evidence", "biology")
            other = lib.save(fin, command("paper", "finance-private-marker", collection="finance"))
            (i.library / "biology" / "untracked.txt").write_text("untracked-private-marker")
            Staging(lib).configure_limits(bio, "biology", max_items=20, max_bytes=1024**2, overflow="oldest-first")
            staged = Staging(lib).stage(bio, command("staged", "private staged fixture", admission=AdmissionPolicy.STAGE))
            from docsrc.server.capture import capture_lookup
            # A locator-only candidate has an owned empty payload directory.
            empty = Staging(lib).stage(bio, IntakeRequest(
                "locator", "biology", AdmissionPolicy.STAGE, AcquisitionRequest("https://example.org/paper")))
            self.assertFalse(capture_lookup(lib, fin, "finance", "https://example.org/paper")["seen"])
            Catalog(lib).configure_vocabulary(bio, ("biology/papers",), collection="biology")
            gone = lib.save(bio, command("gone", "delete me"))
            delete(lib, bio, gone.document_id, plan_delete(lib, bio, gone.document_id, "biology")["digest"], "biology")
            hidden = lib.save(bio, command("hidden", "withdrawn text"))
            withdraw(lib, bio, hidden.document_id, hidden.version_id, "biology")
            credentials = Credentials(db)
            old = credentials.create("capture", "old capture", collection="biology")
            old_actor = credentials.authenticate(old["token"]).actor
            captured = submit(lib, old_actor, raw)
            forwarded = json.loads(raw)
            forwarded["capture_id"]=forward_id
            forwarded["items"][0].update(text="transferred forward-only fixture",handling_intent="forward")
            forward_receipt=submit(lib,old_actor,json.dumps(forwarded).encode())
            self.assertEqual(forward_receipt["items"][0]["delivery_state"],"waiting")
            Catalog(lib).set_bookmark(bio,"biology",first.document_id,True)
            Catalog(lib).set_bookmark(fin,"finance",other.document_id,True)
            scheduler = Scheduler(lib, get=lambda *_: FEED, clock=lambda: NOW)
            config = scheduler.configure(bio, ScheduleDefinition(collection="biology",
                kind="rss", settings={"endpoint": "https://example.org/feed"}, initial_mode="available"))
            from docsrc.core import source_directory as directory
            entry = directory.list_sources(db,bio,"biology")["items"][0]
            directory.edit(db,bio,"biology",directory.EditInput(id=entry["id"],revision=entry["revision"],
                name="Biology publication",kind="publication",aliases=["Journal alias"],categories=["Research"]))
            scheduler.configure(fin,ScheduleDefinition(collection="finance",kind="rss",
                settings={"endpoint":"https://private-finance-marker.example/feed"}))
            from docsrc.connectors import archive
            sub=scheduler.configure(bio,ScheduleDefinition(collection="biology",kind="substack",
                settings={"endpoint":"https://fixture.substack.com"}))
            job=scheduler.archives.control(bio,sub["id"],"https://fixture.substack.com/feed","archive_start",
                sub["revision"],sub["generation"],None,None)["authors"][0]["archive"]
            archive.set_quota(db,"substack",NOW,240,20)
            # A quota-dependent historical job is part of the portable snapshot.
            with db:
                db.execute("""UPDATE connector_archives SET state=json_set(state,'$.waiting_for_quota',json('true')),
                    due_at=? WHERE instance_id='biology-substack'""",
                    (archive.stamp(NOW+timedelta(hours=1)),))
            job=scheduler.archives.view("biology-substack","https://fixture.substack.com/feed")
            with db:
                directory.save_endpoint_profile(db, "biology", "rss", "https://example.org/feed",
                                                {"display_name":"Biology feed"}, from_feed=True)
                directory.save_endpoint_profile(db, "finance", "rss", "https://private-finance-marker.example/feed",
                                                {"display_name":"Finance feed"}, from_feed=True)
            bio_directory = directory.list_sources(db,bio,"biology")
            self.assertEqual([p["display_name"] for p in bio_directory["profiles"]], ["Biology feed"])
            self.assertIsNone(scheduler.poll(bio, "biology-rss")["error_code"])
            cursor = db.execute("SELECT cursor FROM connector_runtime WHERE instance_id='biology-rss'").fetchone()[0]
            items = db.execute("SELECT count(*) FROM connector_items").fetchone()[0]
            self.assertTrue(items)
            # Preserve only the selected collection's expiring private audit.
            with db:
                for collection in ("biology","finance"):
                    db.execute("""INSERT INTO admission_decisions
                        (collection,actor,request_id,input_digest,rubric_digest,config_revision,policy,model,created_at,outcome)
                        VALUES (?,'connector-fixture','audit-request','input','rubric',0,'{}','fixture',?,'filter')""",
                        (collection,NOW.isoformat()))
                    db.execute("""INSERT INTO admission_audit VALUES
                        (?,'connector-fixture','audit-request','[]',?,?,?,'filtered')""",
                        (collection,json.dumps({"excerpt":collection+"-audit-marker"}),NOW.isoformat(),NOW.isoformat()))
                    db.execute("INSERT INTO inbox_classification_runs VALUES (?,'run',?,?)",
                               (collection,NOW.isoformat(),json.dumps({"phase":"completed","processed":1})))
                    db.execute("""INSERT INTO inbox_classification_items VALUES
                        (?,'run',0,?,NULL,NULL,'connector-fixture','audit-request','filtered',NULL)""",
                        (collection,collection+"-history-marker"))
            plan = plan_transfer(lib, "biology")
            self.assertTrue(plan["can_export"], plan)
            exported = export_transfer(lib, "biology", self.bundle, plan["snapshot_digest"])
            self.assertEqual(exported["status"], "frozen")
            # Freeze survives restart; source bytes are retained for reading.
            self.assertEqual(lib.read_markdown(bio, first.document_id, "biology", version_id=first.version_id), previous_bytes)

        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            bio = local_collection_actor(db, "biology")
            fin = local_collection_actor(db, "finance")
            for action in (
                lambda: lib.save(bio, command("blocked", "blocked")),
                lambda: Staging(lib).stage(bio, command("blocked", "blocked", admission=AdmissionPolicy.STAGE)),
                lambda: Staging(lib).review(bio, ReviewCommand("blocked-review", staged.candidate_id, staged.revision, "discard"), "biology"),
                lambda: withdraw(lib, bio, current.document_id, current.version_id, "biology"),
                lambda: delete(lib, bio, current.document_id, "0"*64, "biology"),
                lambda: Catalog(lib).configure_vocabulary(bio, ("blocked",), collection="biology"),
                lambda: Scheduler(lib).poll(bio, "biology-rss"),
                lambda: prepare_export(lib, bio, ExportOptions(checkpoint="blocked"), "biology"),
                lambda: submit(lib, old_actor, raw),
            ):
                with self.assertRaises(Conflict):
                    action()
            # An installation-wide quota edit from another collection cannot
            # change a frozen job or invalidate the exported snapshot.
            archive.set_quota(db,"substack",NOW,480,20)
            self.assertEqual(Scheduler(lib,clock=lambda:NOW).archives.view(
                "biology-substack","https://fixture.substack.com/feed"),job)
            # The other collection remains independently writable.
            lib.save(fin, command("finance-new", "another finance document", collection="finance"))

        # A fresh registry contains no unrelated rows, deleted pages, or
        # credential hashes; the bundle only carries manifest-owned files.
        db_bytes = (self.bundle / "registry.sqlite3").read_bytes()
        self.assertNotIn(b"finance-private-marker", db_bytes)
        self.assertNotIn(b"transfer-cookie-regression", db_bytes)
        self.assertFalse(any(p.name == "cookies" for p in self.bundle.rglob("*")))
        self.assertNotIn(b"finance-audit-marker", db_bytes)
        self.assertNotIn(b"finance-history-marker", db_bytes)
        self.assertNotIn(b"private-finance-marker", db_bytes)
        self.assertNotIn(old["token"].encode(), db_bytes)
        self.assertFalse((self.bundle / "library" / other.markdown_path).exists())
        self.assertFalse((self.bundle / "library" / "biology" / "untracked.txt").exists())
        with sqlite3.connect(self.bundle / "registry.sqlite3") as bundle_db:
            self.assertEqual(bundle_db.execute("SELECT id FROM collections").fetchall(), [("biology",)])
            self.assertEqual(bundle_db.execute("SELECT count(*) FROM service_credentials").fetchone()[0], 0)
            self.assertEqual(bundle_db.execute("SELECT collection FROM admission_audit").fetchall(),[("biology",)])
            self.assertEqual(bundle_db.execute("SELECT collection FROM inbox_classification_runs").fetchall(),[("biology",)])
            self.assertEqual(bundle_db.execute("SELECT candidate FROM inbox_classification_items").fetchall(),
                             [("biology-history-marker",)])
            self.assertEqual(bundle_db.execute("SELECT count(*) FROM library_catalog").fetchone()[0], 0)
            self.assertEqual(bundle_db.execute("PRAGMA foreign_key_check").fetchall(), [])

        restored = import_transfer(self.bundle, self.target)
        second = import_transfer(self.bundle, self.root / "second-target")
        self.assertEqual(restored["status"], "incoming")
        self.assertEqual(import_transfer(self.bundle, self.target), restored)
        imported_note = Path(restored["library"]) / current.markdown_path
        data = imported_note.read_bytes()
        imported_note.write_bytes(b"edited incoming note")
        with self.assertRaises(CoreError):
            import_transfer(self.bundle, self.target)
        self.assertEqual(imported_note.read_bytes(), b"edited incoming note")
        imported_note.write_bytes(data)
        target_state = Path(restored["state"])
        self.assertFalse((target_state / "cookies").exists())
        with open_installation(target_state) as (i, db):
            lib = Library(i, db)
            bio = local_collection_actor(db, "biology")
            self.assertEqual(lib.read_markdown(bio, first.document_id, "biology", version_id=first.version_id), previous_bytes)
            self.assertEqual(db.execute("SELECT cursor FROM connector_runtime WHERE instance_id='biology-rss'").fetchone()[0], cursor)
            restored_job=Scheduler(lib,clock=lambda:NOW).archives.view("biology-substack","https://fixture.substack.com/feed")
            self.assertEqual(restored_job,job)
            self.assertEqual(db.execute("SELECT count(*) FROM archive_provider_quota").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0], items)
            self.assertEqual(db.execute("SELECT evidence FROM admission_audit").fetchone()[0],
                             json.dumps({"excerpt":"biology-audit-marker"}))
            self.assertEqual(db.execute("SELECT generation FROM connector_instances WHERE id='biology-rss'").fetchone()[0], config["generation"])
            self.assertEqual(directory.list_sources(db,bio,"biology"),bio_directory)
            self.assertEqual(db.execute("SELECT count(*) FROM service_credentials").fetchone()[0], 0)
            self.assertEqual(Catalog(lib).vocabulary(bio, "biology"), ("biology/papers",))
            self.assertEqual(Staging(lib).show(bio, empty.candidate_id, "biology")["retrieval"], "unacquired")
            self.assertEqual(capture_lookup(lib, bio, "biology", "https://example.org/paper")["status"], "staged")
            self.assertEqual(Staging(lib).show(bio, staged.candidate_id, "biology")["state"], "inbox")
            self.assertEqual(Staging(lib).capacity(bio,"biology")["overflow_policy"],"oldest-first")
            self.assertTrue(Catalog(lib).search(bio, collection="biology", query="updated biological")["items"])
            self.assertEqual(capture_status(lib, old_actor, capture_id), captured)
            self.assertEqual(capture_status(lib,old_actor,forward_id),forward_receipt)
            self.assertEqual([row["document_id"] for row in Catalog(lib).recent_bookmarks(bio,"biology",5)],[first.document_id])
            self.assertEqual(db.execute("SELECT count(*) FROM library_bookmarks").fetchone()[0],1)
            with self.assertRaises(Conflict):
                lib.save(bio, command("blocked", "blocked"))
            with self.assertRaises(Conflict):
                activate_transfer(lib, "biology", {**restored["handoff"], "secret": "0"*64})
            with self.assertRaises(AuthenticationError):
                Credentials(db).authenticate(old["token"])

        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            approval = commit_transfer(lib, "biology", restored["handoff"])
            self.assertEqual(commit_transfer(lib, "biology", restored["handoff"]), approval)
            with self.assertRaises(Conflict):
                commit_transfer(lib, "biology", second["handoff"])
            with self.assertRaises(Conflict):
                abort_transfer(lib, "biology", exported["transfer_id"])
            self.assertEqual(db.execute("SELECT state FROM collection_transfers").fetchone()[0], "retired")

        with open_installation(Path(second["state"])) as (i, db):
            with self.assertRaises(Conflict):
                activate_transfer(Library(i, db), "biology", approval)

        with open_installation(target_state) as (i, db):
            lib = Library(i, db)
            bio = local_collection_actor(db, "biology")
            before=datetime.now(timezone.utc)
            self.assertEqual(activate_transfer(lib, "biology", approval)["status"], "active")
            activated=Scheduler(lib,clock=lambda:NOW).archives.view("biology-substack","https://fixture.substack.com/feed")
            self.assertTrue(before<=datetime.fromisoformat(activated["due_at"])<=datetime.now(timezone.utc))
            self.assertEqual({**activated,"due_at":job["due_at"]},job)
            self.assertEqual(activate_transfer(lib, "biology", approval)["status"], "active")
            self.assertEqual(db.execute("SELECT count(*) FROM collection_lineage").fetchone()[0], 1)
            # Reissue a new token for the historical capture actor only by
            # explicit local owner action; exact old requests can replay.
            credentials = Credentials(db)
            rebound = credentials.create("capture", "migrated", collection="biology",
                                         rebind_principal=old_actor.id)
            self.assertNotEqual(rebound["token"], old["token"])
            actor = credentials.authenticate(rebound["token"]).actor
            self.assertEqual(actor.id, old_actor.id)
            self.assertEqual(submit(lib, actor, raw), captured)
            with self.assertRaises(CoreError):
                lib.save(bio, command("gone", "delete me", request="new-gone"))
            self.assertEqual(lib.save(bio, command("after", "new authority")).status, "saved")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.assertRaisesRegex(Conflict, "not an incoming copy"):
            import_transfer(self.bundle, self.target)

    def test_stale_plan_corruption_and_abort(self) -> None:
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            bio = local_collection_actor(db, "biology")
            receipt = lib.save(bio, command("paper", "first"))
            before = plan_transfer(lib, "biology")
            lib.save(bio, command("second", "second"))
            with self.assertRaises(Conflict):
                export_transfer(lib, "biology", self.bundle, before["snapshot_digest"])
            self.assertFalse(self.bundle.exists())
            plan = plan_transfer(lib, "biology")
            exported = export_transfer(lib, "biology", self.bundle, plan["snapshot_digest"])
            self.assertEqual(abort_transfer(lib, "biology", exported["transfer_id"])["status"], "active")
            lib.save(bio, command("third", "third"))
            with self.assertRaises(Conflict):
                commit_transfer(lib, "biology", {})
        (self.bundle / "library" / receipt.markdown_path).write_bytes(b"corrupt")
        with self.assertRaises(CoreError):
            import_transfer(self.bundle, self.target)
        self.assertFalse(self.target.exists())

    def test_cli_roundtrip_and_connector_blocker(self) -> None:
        def cli(state: Path, *args: str, ok: bool = True):
            result = subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(state), *args],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode == 0, ok, result.stderr)
            return json.loads(result.stdout) if result.stdout else None
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            bio = local_collection_actor(db, "biology")
            scheduler = Scheduler(lib)
            config = scheduler.configure(bio, ScheduleDefinition(collection="biology",
                kind="rss", settings={"endpoint": "https://example.org/feed"}))
            scheduler.control(bio, "biology-rss", config["revision"], enabled=True)
            self.assertFalse(plan_transfer(lib, "biology")["can_export"])
            scheduler.control(bio, "biology-rss", config["revision"]+1, enabled=False)
        plan = cli(self.state, "--collection", "biology", "transfer", "plan")
        cli(self.state, "--collection", "biology", "transfer", "export", str(self.bundle), "--confirm", plan["snapshot_digest"])
        imported = cli(self.state, "transfer", "import", str(self.bundle), str(self.target))
        handoff = self.root / "handoff.json"
        handoff.write_text(json.dumps(imported))
        approval = cli(self.state, "--collection", "biology", "transfer", "commit", str(handoff))
        proof = self.root / "approval.json"
        proof.write_text(json.dumps(approval))
        self.assertEqual(cli(Path(imported["state"]), "transfer", "activate", str(proof))["status"], "active")
        self.assertEqual(cli(Path(imported["state"]), "collections", "list")["items"], ["biology"])
        self.assertEqual(cli(Path(imported["state"]), "library", "list"), [])


if __name__ == "__main__":
    unittest.main()
