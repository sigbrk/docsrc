"""Semantic publication: immutable evidence, visible tags and recovery."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core import checkpoint, delivery, semantic_notes
from docsrc.core.catalog import Catalog
from docsrc.core.collection_transfer import (
    activate_transfer, commit_transfer, export_transfer, import_transfer, plan_transfer,
)
from docsrc.core.commands import Conflict, CoreError, IntegrityError, IntakeRequest, LOCAL_OWNER
from docsrc.core.deletion import delete, plan_delete, withdraw
from docsrc.core.doctor import doctor
from docsrc.core.filesystem import write_new
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.semantic import Taxonomy, Topic
from docsrc.core.semantic_registry import SemanticRegistry
from docsrc.export.service import ExportOptions, commit_checkpoint, prepare_export


class SemanticNotesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = self.root / "state"
        self.vault = self.root / "vault"
        initialize(self.state, self.vault)
        self.topic = Topic("a" * 32, "liquidity", "Liquidity", "Funding availability")
        self.taxonomy = Taxonomy((self.topic,))

    def save(self, lib, body="Funding.", request="save"):
        packet = DocumentPacket(DocumentIdentity("file", "fixture"),
            DocumentMetadata("Fixture", authors=("Author",), tags=("manual",)),
            body.encode(), (Artifact("original", "original.txt", "text/plain", body.encode()),),
            "full_text", Provenance("supplied-document", datetime.now(timezone.utc)))
        return lib.save(LOCAL_OWNER, IntakeRequest(request, "reference", AdmissionPolicy.AUTO_SAVE, packet))

    def classify(self, lib, receipt, *, refresh=False, summary="Funding summary."):
        reg = SemanticRegistry(lib.db)
        revision, _ = reg.taxonomy(LOCAL_OWNER, "reference")
        if not revision:
            revision = reg.replace_taxonomy(LOCAL_OWNER, "reference", 0, self.taxonomy)
        job = reg.claim(LOCAL_OWNER, "reference", revision, (receipt.version_id,), "mock", refresh=refresh)
        reg.complete(LOCAL_OWNER, "reference", job.id, {"documents": [
            {"version_id": receipt.version_id, "topic_ids": [self.topic.id], "summary": summary}]})
        if refresh:
            # Reindex results now await explicit review. Commit the approval,
            # but leave publication to the individual lifecycle test so its
            # fault injection still exercises the intended file transition.
            from docsrc.core import semantic_review
            data=semantic_review.documents(lib,LOCAL_OWNER,"reference",reindex_only=True,
                                           query=receipt.document_id)
            item=data["items"][0]
            with patch("docsrc.core.semantic_pipeline.publish_pending",
                       return_value={"published":0,"pending":1,"failures":[]}):
                semantic_review.save_documents(lib,LOCAL_OWNER,"reference",data["revision"],[
                    {**{k:item[k] for k in ("document_id","version_id","job_id")},"tags":item["pending"]}])
        return reg

    def publish(self, lib, receipt):
        return semantic_notes.publish(lib, LOCAL_OWNER, "reference", receipt.document_id, receipt.version_id)

    def current(self, lib, receipt):
        return next(r for r in lib.versions(LOCAL_OWNER, receipt.document_id) if r["is_current"])

    def test_exact_delivery_and_stable_corpus_checkpoint(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            sub = delivery.create_subscription(lib, LOCAL_OWNER, "reference", "fixture", "from_now")
            sid = delivery.control_subscription(lib, LOCAL_OWNER, "reference", sub["id"], sub["revision"], "resume")["id"]
            receipt = self.save(lib)
            visible = self.vault / receipt.markdown_path
            raw = visible.read_bytes()
            leased = delivery.pull(lib, sid)
            before, update = prepare_export(lib, LOCAL_OWNER, ExportOptions(checkpoint="fixture"))
            commit_checkpoint(lib, LOCAL_OWNER, update)
            reg = self.classify(lib, receipt)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["pending_publication"], 1)
            self.assertTrue(self.publish(lib, receipt)["changed"])
            row = self.current(lib, receipt)
            self.assertEqual(row["visible_markdown_path"], receipt.markdown_path)
            self.assertNotEqual(row["markdown_path"], receipt.markdown_path)
            self.assertEqual((self.vault / row["markdown_path"]).read_bytes(), raw)
            self.assertIn(b'tags: ["manual", "liquidity"]', visible.read_bytes())
            self.assertIn(b'docsrc_semantic_summary: "Funding summary."', visible.read_bytes())
            self.assertEqual(lib.read_markdown(LOCAL_OWNER, receipt.document_id), raw)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["current_projections"], 1)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["pending_publication"], 0)
            self.assertEqual(delivery.pull(lib, sid), leased)
            for idx, artifact in enumerate(leased["artifacts"]):
                if artifact["role"] == "markdown":
                    self.assertEqual(delivery.read_artifact(lib, sid, leased["event"]["id"],
                        leased["lease_id"], idx), raw)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0], 1)
            self.assertEqual(len(lib.versions(LOCAL_OWNER, receipt.document_id)), 1)
            after, _ = prepare_export(lib, LOCAL_OWNER, ExportOptions(new_since="fixture"))
            self.assertEqual(after.sources, 0)
            self.assertEqual(after.removed, 0)
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER, query="Funding")["items"][0]["visible_markdown_path"],
                             receipt.markdown_path)
            mtime = visible.stat().st_mtime_ns
            self.assertFalse(self.publish(lib, receipt)["changed"])
            self.assertEqual(visible.stat().st_mtime_ns, mtime)
            self.assertTrue(doctor(lib, LOCAL_OWNER, "reference", deep=True)["ok"])
            # Current-only backfill also receives only the accepted bytes.
            backfill = delivery.create_subscription(lib, LOCAL_OWNER, "reference", "backfill", "current")
            bid = delivery.control_subscription(lib, LOCAL_OWNER, "reference", backfill["id"], backfill["revision"], "resume")["id"]
            event = delivery.pull(lib, bid)
            self.assertEqual(event["artifacts"], leased["artifacts"])
            self.assertEqual(event["event"]["manifest_digest"], leased["event"]["manifest_digest"])

    def test_refresh_revision_and_withdrawal_preserve_original_evidence(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            receipt = self.save(lib)
            visible = self.vault / receipt.markdown_path
            original = visible.read_bytes()
            self.classify(lib, receipt)
            self.publish(lib, receipt)
            reg = self.classify(lib, receipt, refresh=True, summary="Updated synthesis.")
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["stale_projections"], 1)
            self.publish(lib, receipt)
            self.assertIn(b"Updated synthesis.", visible.read_bytes())
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["stale_projections"], 0)
            # A normal duplicate must not remove the enrichment.
            duplicate = self.save(lib, request="duplicate")
            self.assertEqual(duplicate.version_id, receipt.version_id)
            self.assertIn(b"Updated synthesis.", visible.read_bytes())
            changed = self.save(lib, "Revised funding.", "revision")
            self.assertEqual(self.current(lib, changed)["visible_markdown_path"], receipt.markdown_path)
            self.assertNotEqual(changed.version_id, receipt.version_id)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER, receipt.document_id, version_id=receipt.version_id), original)
            self.assertIn(b'"liquidity"', visible.read_bytes())
            self.assertNotIn(b"Updated synthesis.", visible.read_bytes())
            self.assertNotIn(b"docsrc_semantic_summary", visible.read_bytes())
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["published"], 1)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["indexed"], 0)
            revised = lib.read_markdown(LOCAL_OWNER,changed.document_id,version_id=changed.version_id)
            self.assertNotIn(b'"liquidity"',revised)
            self.classify(lib, changed)
            self.publish(lib, changed)
            withdraw(lib, LOCAL_OWNER, changed.document_id, changed.version_id)
            self.assertEqual(visible.read_bytes(), revised)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_note_projections").fetchone()[0], 0)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["active_sources"], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_reindex_approval_uses_selected_summary_and_preserves_comparison(self):
        from docsrc.core import semantic_review
        from docsrc.server.semantic import ReviewDocumentInput
        collection="reference"
        with open_installation(self.state) as (i, db):
            lib=Library(i,db)
            receipt=self.save(lib)
            raw=lib.read_markdown(LOCAL_OWNER,receipt.document_id)
            reg=self.classify(lib,receipt)
            self.publish(lib,receipt)
            previous="Funding summary."
            for chosen in ("Funding summary.","Owner-edited previous summary.","Owner-edited proposed summary."):
                with self.subTest(chosen=chosen):
                    revision,_=reg.taxonomy(LOCAL_OWNER,collection)
                    job=reg.claim(LOCAL_OWNER,collection,revision,(receipt.version_id,),"mock",refresh=True)
                    reg.complete(LOCAL_OWNER,collection,job.id,{"documents":[
                        {"version_id":receipt.version_id,"topic_ids":[self.topic.id],"summary":"Proposed synthesis."}]})
                    queue=semantic_review.documents(lib,LOCAL_OWNER,collection,reindex_only=True)
                    item=queue["items"][0]
                    edit={**{k:item[k] for k in ("document_id","version_id","job_id")},"tags":item["pending"]}
                    for bad in ("","two\nlines","é"*513,123):
                        with self.assertRaises(ValueError):
                            semantic_review.save_documents(lib,LOCAL_OWNER,collection,queue["revision"],[{**edit,"summary":bad}])
                    with self.assertRaises(ValueError):
                        semantic_review.save_documents(lib,LOCAL_OWNER,collection,queue["revision"],
                            [{**edit,"tags":[],"summary":chosen,"action":"discard"}])
                    self.assertEqual(db.execute("SELECT summary FROM semantic_classifications").fetchone()[0],previous)
                    wire_edit={**edit,"source_id":edit["document_id"]}
                    del wire_edit["document_id"]
                    payload=ReviewDocumentInput(**wire_edit,summary=chosen).model_dump(exclude_none=True)
                    result=semantic_review.save_documents(lib,LOCAL_OWNER,collection,queue["revision"],[payload])
                    self.assertEqual(result["publication"]["failures"],[])
                    self.assertEqual(db.execute("SELECT summary FROM semantic_classifications").fetchone()[0],chosen)
                    self.assertIn(chosen.encode(),(self.vault/receipt.markdown_path).read_bytes())
                    history=semantic_review.reindex_history(lib,LOCAL_OWNER,collection,job.id)["items"][0]
                    self.assertEqual(history["before_summary"],previous)
                    self.assertEqual(history["proposed_summary"],"Proposed synthesis.")
                    self.assertEqual(history["state"],"approved")
                    self.assertEqual(lib.read_markdown(LOCAL_OWNER,receipt.document_id),raw)
                    previous=chosen
            queue=semantic_review.documents(lib,LOCAL_OWNER,collection,pending=False)
            item=queue["items"][0]
            with self.assertRaises(ValueError):
                semantic_review.save_documents(lib,LOCAL_OWNER,collection,queue["revision"],[
                    {**{k:item[k] for k in ("document_id","version_id","job_id")},
                     "tags":item["approved"],"summary":"Ordinary review must not replace summaries."}])

    def test_delete_confirmation_covers_both_owned_notes(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            receipt = self.save(lib)
            self.classify(lib, receipt)
            self.publish(lib, receipt)
            old_plan = plan_delete(lib, LOCAL_OWNER, receipt.document_id)
            self.assertTrue(old_plan["can_delete"], old_plan)
            self.classify(lib, receipt, refresh=True, summary="Changed summary.")
            self.publish(lib, receipt)
            with self.assertRaises(Conflict):
                delete(lib, LOCAL_OWNER, receipt.document_id, old_plan["digest"])
            row = self.current(lib, receipt)
            plan = plan_delete(lib, LOCAL_OWNER, receipt.document_id)
            self.assertTrue(plan["can_delete"], plan)
            paths = {f["path"] for f in plan["files"] if f["action"] == "delete"}
            self.assertIn(row["visible_markdown_path"], paths)
            self.assertIn(row["markdown_path"], paths)
            delete(lib, LOCAL_OWNER, receipt.document_id, plan["digest"])
            self.assertFalse((self.vault / row["visible_markdown_path"]).exists())
            self.assertFalse((self.vault / row["markdown_path"]).exists())
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_note_projections").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_interrupted_file_publication_and_cleanup_replay(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            receipt = self.save(lib)
            visible = self.vault / receipt.markdown_path
            raw = visible.read_bytes()
            reg = self.classify(lib, receipt)
            def interrupted(path, data):
                if path == visible:
                    raise OSError("fixture publication failure")
                return write_new(path, data)
            with patch("docsrc.core.semantic_notes.write_new", side_effect=interrupted):
                with self.assertRaises(OSError):
                    self.publish(lib, receipt)
            self.assertFalse(visible.exists())
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["publication_intents"], 1)
            with self.assertRaises(Conflict):
                reg.claim(LOCAL_OWNER, "reference", 1, (receipt.version_id,), "mock", refresh=True)
            self.assertFalse(plan_delete(lib, LOCAL_OWNER, receipt.document_id)["can_delete"])
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            lib.recover()
            self.assertEqual(lib.read_markdown(LOCAL_OWNER, receipt.document_id), raw)
            self.assertIn(b'"liquidity"', visible.read_bytes())
            self.classify(lib, receipt, refresh=True, summary="Second summary.")
            with patch("docsrc.core.semantic_notes._cleanup", side_effect=OSError("fixture cleanup failure")):
                with self.assertRaises(OSError):
                    self.publish(lib, receipt)
            self.assertEqual(db.execute("SELECT phase FROM semantic_note_intents").fetchone()[0], "cleanup")
            lib.recover()
            self.assertIn(b"Second summary.", visible.read_bytes())
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_note_intents").fetchone()[0], 0)
            self.assertEqual(list(visible.parent.glob(".semantic-*.md")), [])
            self.assertEqual(lib.read_markdown(LOCAL_OWNER, receipt.document_id), raw)

    def test_unknown_visible_edit_never_overwritten(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            receipt = self.save(lib)
            raw = lib.read_markdown(LOCAL_OWNER, receipt.document_id)
            self.classify(lib, receipt)
            self.publish(lib, receipt)
            visible = self.vault / receipt.markdown_path
            changed = visible.read_bytes() + b"\nExternal edit."
            visible.write_bytes(changed)
            with self.assertRaises(IntegrityError):
                self.publish(lib, receipt)
            with self.assertRaises(IntegrityError):
                self.save(lib, "Revised source.", "revision")
            self.assertFalse(plan_delete(lib, LOCAL_OWNER, receipt.document_id)["can_delete"])
            self.assertFalse(doctor(lib, LOCAL_OWNER, "reference", deep=True)["ok"])
            self.assertEqual(visible.read_bytes(), changed)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER, receipt.document_id), raw)

    def test_checkpoint_and_collection_transfer_keep_both_representations(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            receipt = self.save(lib)
            raw = lib.read_markdown(LOCAL_OWNER, receipt.document_id)
            self.classify(lib, receipt)
            self.publish(lib, receipt)
            enriched = (self.vault / receipt.markdown_path).read_bytes()
            report = checkpoint.create(lib)
            self.assertTrue(report["restore_ready"])
            copied = self.root / "copied"
            shutil.copytree(self.vault, copied)
            restored = self.root / "restored"
            checkpoint.restore(copied, restored, confirm=report["digest"])
            with open_installation(restored) as (ri, rdb):
                restored_lib = Library(ri, rdb)
                self.assertEqual(restored_lib.read_markdown(LOCAL_OWNER, receipt.document_id), raw)
                self.assertEqual((ri.library / receipt.markdown_path).read_bytes(), enriched)
                self.assertEqual(SemanticRegistry(rdb).status(LOCAL_OWNER, "reference")["current_projections"], 1)
            plan = plan_transfer(lib, "reference")
            self.assertTrue(plan["can_export"], plan)
            bundle, target = self.root / "bundle", self.root / "target"
            export_transfer(lib, "reference", bundle, plan["snapshot_digest"])
            imported = import_transfer(bundle, target)
            approval = commit_transfer(lib, "reference", imported["handoff"])
        with open_installation(target / "state") as (i, db):
            lib = Library(i, db)
            activate_transfer(lib, "reference", approval)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER, receipt.document_id), raw)
            self.assertEqual((i.library / receipt.markdown_path).read_bytes(), enriched)
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER, "reference")["current_projections"], 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
