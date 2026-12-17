"""Persistent semantic state, lifecycle fences and collection isolation."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.collection_transfer import _copy_rows, _check_quiescent
from docsrc.core.commands import Actor, Conflict, CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.deletion import delete, plan_delete, withdraw
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.schema import SCHEMA
from docsrc.core.semantic import Taxonomy, Topic
from docsrc.core.semantic_registry import SemanticRegistry


def packet(key: str, body: str) -> DocumentPacket:
    original = Artifact("original", key + ".txt", "text/plain", body.encode())
    return DocumentPacket(DocumentIdentity("file", key), DocumentMetadata(key, authors=("Author",)),
                          body.encode(), (original,), "full_text",
                          Provenance("supplied-document", datetime.now(timezone.utc)))


class SemanticRegistryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state = root / "state"
        initialize(self.state, root / "notes")
        self.root = Topic("a" * 32, "monetary", "Monetary systems", "Monetary mechanisms")
        self.liquidity = Topic("b" * 32, "monetary/dollar-liquidity", "Dollar liquidity", "USD funding")
        self.trade = Topic("c" * 32, "trade", "Trade", "International trade")
        self.taxonomy = Taxonomy((self.root, self.liquidity, self.trade))

    def save(self, lib, key, body, request, actor=LOCAL_OWNER, collection="reference"):
        return lib.save(actor, IntakeRequest(request, collection, AdmissionPolicy.AUTO_SAVE, packet(key, body)))

    def result(self, receipt, topics=None, summary="Dollar funding and trade."):
        return {"version_id": receipt.version_id, "topic_ids": topics if topics is not None else [self.liquidity.id],
                "summary": summary}

    def start(self, registry, *receipts, collection="reference", actor=LOCAL_OWNER, refresh=False):
        revision, _ = registry.taxonomy(actor, collection)
        return registry.claim(actor, collection, revision, tuple(r.version_id for r in receipts), "mock-model", refresh=refresh)

    def test_batch_validation_atomicity_and_no_source_or_delivery_changes(self):
        with open_installation(self.state) as (installation, db):
            lib = Library(installation, db)
            reg = SemanticRegistry(db)
            first = self.save(lib, "a", "Dollar funding.", "first")
            second = self.save(lib, "b", "Trade.", "second")
            before = lib.read_markdown(LOCAL_OWNER, first.document_id, version_id=first.version_id)
            artifacts = [tuple(r) for r in db.execute("SELECT * FROM artifacts ORDER BY version_id,role,name")]
            delivery = [tuple(r) for r in db.execute("SELECT * FROM delivery_events ORDER BY id")]
            self.assertEqual(reg.replace_taxonomy(LOCAL_OWNER, "reference", 0, self.taxonomy), 1)
            job = self.start(reg, first, second)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["running_job"]["id"], job.id)
            with self.assertRaises(Conflict):
                self.start(reg, first)
            with self.assertRaises(Conflict):
                reg.replace_taxonomy(LOCAL_OWNER, "reference", 1, Taxonomy((self.root, self.liquidity)))
            with self.assertRaises(ValueError):
                reg.complete(LOCAL_OWNER, "reference", job.id, {"documents": [self.result(first)]})
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["indexed"], 0)
            response = {"documents": [self.result(second, [self.trade.id]),
                                      self.result(first, [self.liquidity.id, self.root.id])]}
            self.assertEqual(reg.complete(LOCAL_OWNER, "reference", job.id, response), 2)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["indexed"], 2)
            from datetime import datetime, timedelta, timezone
            from docsrc.core.overview import activity, indexing_activity
            now=datetime.now(timezone.utc)
            pulse=activity(lib,LOCAL_OWNER,"reference",now=now)
            dedicated=indexing_activity(lib,LOCAL_OWNER,"reference",now=now)
            self.assertEqual(dedicated["buckets"],[{k:b[k] for k in ("start","indexed")} for b in pulse["buckets"]])
            self.assertEqual(dedicated["last_indexed_batch"],pulse["last_indexed_batch"])
            self.assertEqual(sum(b["indexed"] for b in indexing_activity(lib,LOCAL_OWNER,"reference",now=now+timedelta(days=2))["buckets"]),0)
            self.assertEqual(sum(b["indexed"] for b in pulse["buckets"]),2)
            self.assertIsNotNone(pulse["last_indexed_batch"])
            self.assertEqual(len(reg.members(LOCAL_OWNER, "reference", self.root.id)), 1)
            self.assertEqual(reg.members(LOCAL_OWNER, "reference", self.root.id, descendants=False), [])
            self.assertEqual(reg.classification(LOCAL_OWNER, "reference", first.document_id).topic_ids,
                             (self.liquidity.id,))
            self.assertEqual(reg.classification(LOCAL_OWNER, "reference", first.document_id).summary,
                             "Dollar funding and trade.")
            with self.assertRaises(Conflict):
                reg.complete(LOCAL_OWNER, "reference", job.id, response)
            with self.assertRaises(Conflict):
                self.start(reg, first)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER, first.document_id, version_id=first.version_id), before)
            self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM artifacts ORDER BY version_id,role,name")], artifacts)
            self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM delivery_events ORDER BY id")], delivery)
            self.assertEqual(len(lib.versions(LOCAL_OWNER, first.document_id)), 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_version_change_withdraw_and_delete_invalidate_results(self):
        with open_installation(self.state) as (installation, db):
            lib = Library(installation, db)
            reg = SemanticRegistry(db)
            first = self.save(lib, "a", "First.", "first")
            reg.replace_taxonomy(LOCAL_OWNER, "reference", 0, self.taxonomy)
            job = self.start(reg, first)
            reg.complete(LOCAL_OWNER, "reference", job.id, {"documents": [self.result(first)]})
            stale = self.start(reg, first, refresh=True)
            changed = self.save(lib, "a", "Changed.", "changed")
            self.assertEqual(first.document_id, changed.document_id)
            self.assertIsNone(reg.classification(LOCAL_OWNER, "reference", first.document_id))
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["jobs"]["cancelled"], 1)
            with self.assertRaises(Conflict):
                reg.complete(LOCAL_OWNER, "reference", stale.id, {"documents": [self.result(first)]})
            job = self.start(reg, changed)
            reg.complete(LOCAL_OWNER, "reference", job.id, {"documents": [self.result(changed)]})
            late = self.start(reg, changed, refresh=True)
            withdraw(lib, LOCAL_OWNER, changed.document_id, changed.version_id)
            self.assertIsNone(reg.classification(LOCAL_OWNER, "reference", changed.document_id))
            self.assertEqual(reg.members(LOCAL_OWNER, "reference", self.root.id), [])
            with self.assertRaises(Conflict):
                reg.complete(LOCAL_OWNER, "reference", late.id, {"documents": [self.result(changed)]})
            plan = plan_delete(lib, LOCAL_OWNER, changed.document_id)
            self.assertTrue(plan["can_delete"], plan)
            delete(lib, LOCAL_OWNER, changed.document_id, plan["digest"])
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_classifications").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_job_items").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_taxonomy_merge_and_rename_do_not_require_reclassification(self):
        with open_installation(self.state) as (installation, db):
            lib = Library(installation, db)
            reg = SemanticRegistry(db)
            first = self.save(lib, "a", "First.", "first")
            reg.replace_taxonomy(LOCAL_OWNER, "reference", 0, self.taxonomy)
            job = self.start(reg, first)
            reg.complete(LOCAL_OWNER, "reference", job.id,
                         {"documents": [self.result(first, [self.trade.id, self.liquidity.id])]})
            renamed = Topic(self.liquidity.id, "monetary/funding", "Dollar funding", "USD funding")
            new = Taxonomy((self.root, renamed))
            with self.assertRaises(Conflict):
                reg.replace_taxonomy(LOCAL_OWNER, "reference", 1, new)
            self.assertEqual(reg.replace_taxonomy(LOCAL_OWNER, "reference", 1, new,
                                                 merges={self.trade.id: renamed.id}), 2)
            self.assertEqual(reg.classification(LOCAL_OWNER, "reference", first.document_id).topic_ids,
                             (renamed.id,))
            self.assertEqual(reg.members(LOCAL_OWNER, "reference", self.root.id)[0]["document_id"], first.document_id)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["indexed"], 1)
            self.assertEqual(reg.replace_taxonomy(LOCAL_OWNER, "reference", 2, new), 2)
            with self.assertRaises(Conflict):
                reg.replace_taxonomy(LOCAL_OWNER, "reference", 1, new)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_scope_transfer_and_running_batch_fence(self):
        with open_installation(self.state) as (installation, db):
            lib = Library(installation, db)
            reg = SemanticRegistry(db)
            create_collection(db, "private", library=installation.library)
            other = local_collection_actor(db, "private")
            first = self.save(lib, "a", "Public.", "first")
            private = self.save(lib, "a", "Private.", "private", other, "private")
            reg.replace_taxonomy(LOCAL_OWNER, "reference", 0, self.taxonomy)
            reg.replace_taxonomy(other, "private", 0, self.taxonomy)
            with self.assertRaises(CoreError):
                reg.taxonomy(LOCAL_OWNER, "private")
            with self.assertRaises(CoreError):
                reg.replace_taxonomy(Actor("reader", frozenset({"reference"})), "reference", 1, self.taxonomy)
            with self.assertRaises(Conflict):
                self.start(reg, private)
            job = self.start(reg, first)
            self.assertIn("settle running semantic batch before transfer", _check_quiescent(db, "reference"))
            self.assertNotIn("settle running semantic batch before transfer", _check_quiescent(db, "private"))
            reg.complete(LOCAL_OWNER, "reference", job.id, {"documents": [self.result(first)]})
            job = self.start(reg, private, collection="private", actor=other)
            reg.complete(other, "private", job.id, {"documents": [self.result(private, summary="Private summary.")]})
            target = sqlite3.connect(":memory:")
            self.addCleanup(target.close)
            target.row_factory = sqlite3.Row
            target.execute("PRAGMA foreign_keys=ON")
            target.executescript(SCHEMA)
            _copy_rows(db, target, "reference")
            copied = SemanticRegistry(target)
            self.assertEqual(copied.status(LOCAL_OWNER, "reference")["indexed"], 1)
            self.assertIsNone(copied.classification(LOCAL_OWNER, "reference", private.document_id))
            self.assertEqual(target.execute("SELECT DISTINCT collection FROM semantic_jobs").fetchall()[0][0],
                             "reference")
            self.assertEqual(target.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_uncertain_job_survives_reopen_and_requires_explicit_settlement(self):
        with open_installation(self.state) as (installation, db):
            lib = Library(installation, db)
            reg = SemanticRegistry(db)
            first = self.save(lib, "a", "First.", "first")
            reg.replace_taxonomy(LOCAL_OWNER, "reference", 0, self.taxonomy)
            job = self.start(reg, first)
        with open_installation(self.state) as (_, db):
            reg = SemanticRegistry(db)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["running_job"]["id"], job.id)
            with self.assertRaises(Conflict):
                self.start(reg, first)
            reg.fail(LOCAL_OWNER, "reference", job.id, "interrupted")
            retry = self.start(reg, first)
            reg.cancel(LOCAL_OWNER, "reference", retry.id)
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["jobs"], {"cancelled": 1, "failed": 1})
            self.assertEqual(reg.status(LOCAL_OWNER, "reference")["unindexed"], 1)
