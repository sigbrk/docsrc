"""Nondestructive selection, custody and ordinary handoff with disposable state."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.connectors.substack_archive import url_identity
from docsrc.core import delivery, semantic_notes
from docsrc.core.acquisition_group import create_group
from docsrc.core.catalog import Catalog
from docsrc.core.collection_split import _split_destination_conflict, create_split, preview
from docsrc.core.collection_transfer import (
    activate_transfer, commit_transfer, export_transfer, import_transfer, plan_transfer,
)
from docsrc.core.collections import collection_name, rename_collection
from docsrc.core.commands import Conflict, IntegrityError, IntakeRequest, LOCAL_OWNER, ReviewCommand, WriterActive
from docsrc.core.installation import initialize, open_installation, open_read_snapshot
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact
from docsrc.core.retention import identity_digest
from docsrc.core.semantic import Taxonomy, Topic
from docsrc.core.semantic_registry import SemanticRegistry
from docsrc.core.staging import Staging
from test_collection_transfer import NOW, packet


class CollectionSplitTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.library = self.root / "vault"
        self.output = self.root / "split"
        self.source = initialize(self.state, self.library)

    def _save(self, library, key, *, body=None, author="New Writer", producer="local", request=None, tags=()):
        item = packet(key, body or key)
        item = replace(item, metadata=replace(item.metadata, authors=(author,), tags=tags),
                       provenance=replace(item.provenance, producer=producer))
        return library.save(LOCAL_OWNER, IntakeRequest(request or key, "reference", AdmissionPolicy.AUTO_SAVE, item))

    def _audit(self, db, request, identity, text):
        with db:
            db.execute("""INSERT INTO admission_decisions(collection,actor,request_id,input_digest,rubric_digest,
                config_revision,policy,model,created_at,finished_at,effective,outcome)
                VALUES ('reference','local-owner',?,'input','rubric',1,'{}','fixture',?,?,'{}','filter')""",
                       (request, NOW.isoformat(), NOW.isoformat()))
            db.execute("INSERT INTO admission_audit VALUES ('reference','local-owner',?,?,?,?,?, 'filtered')",
                       (request, json.dumps([identity_digest(identity)]), json.dumps({"excerpt": text}),
                        NOW.isoformat(), NOW.isoformat()))

    def _vault_bytes(self):
        return {p.relative_to(self.library): p.read_bytes() for p in self.library.rglob("*") if p.is_file()}

    def test_split_and_transfer_preserve_selected_history_index_queue_and_audit(self):
        keep_author = "Keep Writer"
        with open_installation(self.state) as (source, db):
            library = Library(source, db)
            rename_collection(db, LOCAL_OWNER, "reference", "Full Archive")
            scheduler = Scheduler(library, clock=lambda: NOW)
            config = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(
                kind="rss", settings={"endpoint": "https://example.org/feed.xml"}))
            scheduler.control(LOCAL_OWNER, config["id"], config["revision"], enabled=True)
            subscription = delivery.create_subscription(library, LOCAL_OWNER, "reference", "fixture", "from_now")
            delivery.control_subscription(library, LOCAL_OWNER, "reference", subscription["id"],
                                          subscription["revision"], "resume")

            legacy_keep = self._save(library, "legacy-keep", author=keep_author, producer="legacy-ingest-web")
            legacy_drop = self._save(library, "legacy-drop", body="ARCHIVE ONLY MARKER",
                                     author="Other Writer", producer="legacy-ingest-web", tags=("manual/empty",))
            # Later acceptance of a new representation leaves pre-Docsrc origin intact.
            updated_legacy = self._save(library, "legacy-drop", body="ARCHIVE HISTORY MARKER",
                                         author="Other Writer", request="update-legacy", producer="native", tags=("manual/empty",))
            native_history = self._save(library, "native", body="First revision")
            native = self._save(library, "native", body="Second revision", request="second", tags=("manual/live",))
            self.assertEqual(updated_legacy.document_id, legacy_drop.document_id)
            self.assertEqual(native.document_id, native_history.document_id)
            topic = Topic("a" * 32, "research/liquidity", "Liquidity", "Description")
            registry = SemanticRegistry(db)
            archive_topic = Topic("c" * 32, "research/archive", "Archive", "Assigned only in the archive")
            unused_topic = Topic("d" * 32, "research/future", "Future", "Never assigned", ("New leads",))
            provisional_topic = Topic("e" * 32, "research/draft", "Draft", "Unassigned and provisional")
            taxonomy = Taxonomy((Topic("b" * 32, "research", "Research", "Parent"),
                                 topic, archive_topic, unused_topic, provisional_topic))
            revision = registry.replace_taxonomy(LOCAL_OWNER, "reference", 0, taxonomy)
            with db:
                db.execute("INSERT INTO semantic_provisional_topics VALUES (?,?)", ("reference", provisional_topic.id))
                db.execute("""INSERT INTO sources(id,collection,name,kind,aliases,categories,revision)
                    VALUES (?, 'reference', ?, 'person', ?, '[]', 1)""",
                           ("f" * 32, keep_author, json.dumps(["K. Writer"])))
            for row in (native, updated_legacy):
                job = registry.claim(LOCAL_OWNER, "reference", revision, (row.version_id,), "fixture")
                registry.complete(LOCAL_OWNER, "reference", job.id, {"documents": [
                    {"version_id": row.version_id,
                     "topic_ids": [topic.id if row == native else archive_topic.id],
                     "summary": "Fixture summary."}]})
                semantic_notes.publish(library, LOCAL_OWNER, "reference", row.document_id, row.version_id)

            staged_packet = packet("staged", "INDEPENDENT QUEUE MARKER")
            queued = Staging(library).stage(LOCAL_OWNER, IntakeRequest("stage-keep", "reference",
                                           AdmissionPolicy.STAGE, staged_packet))
            excluded_packet = packet("legacy-drop", "LINKED QUEUE MARKER")
            linked = Staging(library).stage(LOCAL_OWNER, IntakeRequest("stage-drop", "reference",
                                            AdmissionPolicy.STAGE, excluded_packet))

            staging = Staging(library)
            set_aside = staging.stage(LOCAL_OWNER, IntakeRequest("stage-set-aside", "reference",
                AdmissionPolicy.STAGE, AcquisitionRequest("https://example.org/set-aside")))
            staging.review(LOCAL_OWNER, ReviewCommand("filter-set-aside", set_aside.candidate_id,
                                                     set_aside.revision, "filter"))
            self._audit(db, "stage-keep", staged_packet.identity, "INDEPENDENT AUDIT MARKER")
            self._audit(db, "stage-drop", excluded_packet.identity, "LINKED AUDIT MARKER")
            self._audit(db, "filtered", packet("filtered", "Filtered").identity, "FILTERED AUDIT MARKER")
            active_event = dict(db.execute("SELECT * FROM delivery_events WHERE version_id=?", (native.version_id,)).fetchone())
            queue_entry = dict(db.execute("SELECT * FROM consumer_deliveries WHERE event_id=?",
                                          (active_event["id"],)).fetchone())
            origin_ids = {r[0] for r in db.execute("SELECT id FROM documents")}
            with open_read_snapshot(self.state) as (snapshot, ro):
                with patch("docsrc.core.collection_split.decode_request", side_effect=AssertionError("preview read a staged payload")):
                    summary = preview(Library(snapshot, ro), LOCAL_OWNER, "reference", authors=("keep writer",),
                                      new_name="Research Archive")
                self.assertEqual(ro.execute("PRAGMA query_only").fetchone()[0], 1)
                self.assertIsNone(ro.execute("SELECT 1 FROM sqlite_temp_master").fetchone())
            self.assertEqual((summary["documents"], summary["legacy_documents"], summary["indexed"]), (2, 1, 1))
            expected_tallies = {"semantic_tags": 5, "manual_tags": 2, "staging_items": 2, "staging_inbox": 1,
                                "staging_set_aside": 1, "pending_deliveries": 3, "audit_records": 2}
            self.assertEqual({key: summary[key] for key in expected_tallies}, expected_tallies)
            self.assertFalse(summary["blockers"])
            self.assertGreater(summary["library_bytes"], 0)
            self.assertIn({"key": "keep writer", "label": keep_author, "aliases": ["K. Writer"]},
                          summary["legacy_authors"])
            with self.assertRaises(WriterActive):
                create_split(self.state, "reference", self.output)
        (self.library / "Untracked note.md").write_text("UNMANAGED MARKER")
        before = self._vault_bytes()
        self.assertEqual(summary["display_name"], "Research Archive")
        with self.assertRaisesRegex(Conflict, "selection changed"):
            create_split(self.state, "reference", self.output, authors=("keep writer",),
                         new_name="Different name", confirmed=summary["digest"])
        result = create_split(self.state, "reference", self.output, authors=("keep writer",),
                              new_name="Research Archive", confirmed=summary["digest"])
        self.assertEqual((result["collection"], result["display_name"]), ("reference", "Research Archive"))
        self.assertNotEqual(result["installation_id"], self.source.id)
        self.assertEqual(self._vault_bytes(), before)
        self.assertEqual({key: result[key] for key in expected_tallies}, expected_tallies)
        with open_installation(self.state) as (source, db):
            self.assertEqual({r[0] for r in db.execute("SELECT id FROM documents")}, origin_ids)
            self.assertEqual(collection_name(db, LOCAL_OWNER, "reference")["display_name"], "Full Archive")
            self.assertEqual(db.execute("SELECT count(*) FROM collection_transfers").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT enabled FROM connector_instances").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM stage_candidates").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0], 3)
        self.assertFalse((self.output / "library" / "Untracked note.md").exists())
        raw_db = (self.output / "state" / "registry.sqlite3").read_bytes()
        for marker in (b"ARCHIVE ONLY MARKER", b"LINKED AUDIT MARKER", b"LINKED QUEUE MARKER"):
            self.assertNotIn(marker, raw_db)
        with open_installation(self.output / "state") as (copy, db):
            library = Library(copy, db)
            self.assertEqual({r[0] for r in db.execute("SELECT id FROM documents")},
                             {legacy_keep.document_id, native.document_id})
            self.assertEqual(len(library.versions(LOCAL_OWNER, native.document_id)), 2)
            self.assertEqual((copy.library / native.markdown_path).read_bytes(), before[Path(native.markdown_path)])
            self.assertEqual(Catalog(library).vocabulary(LOCAL_OWNER), ("manual/empty",))
            self._assert_taxonomy(db, revision, taxonomy, provisional_topic)
            self.assertEqual(Staging(library).show(LOCAL_OWNER, queued.candidate_id)["state"], "inbox")
            self.assertIsNone(db.execute("SELECT 1 FROM stage_candidates WHERE id=?", (linked.candidate_id,)).fetchone())
            self.assertEqual({r[0] for r in db.execute("SELECT request_id FROM admission_audit")}, {"stage-keep", "filtered"})
            self.assertEqual(dict(db.execute("SELECT * FROM delivery_events WHERE id=?", (active_event["id"],)).fetchone()),
                             active_event)
            self.assertEqual(dict(db.execute("SELECT * FROM consumer_deliveries WHERE event_id=?",
                                             (active_event["id"],)).fetchone()), queue_entry)
            self.assertEqual(db.execute("SELECT enabled FROM connector_instances").fetchone()[0], 0)
            plan = plan_transfer(library, "reference")
            self.assertTrue(plan["can_export"], plan)
            bundle = self.root / "bundle"
            export_transfer(library, "reference", bundle, plan["snapshot_digest"])
            with self.assertRaisesRegex(Conflict, "read-only"):
                rename_collection(db, LOCAL_OWNER, "reference", "While frozen")
            imported = import_transfer(bundle, self.root / "target")
            approval = commit_transfer(library, "reference", imported["handoff"])
        with open_installation(Path(imported["state"])) as (target, db):
            library = Library(target, db)
            self.assertEqual(activate_transfer(library, "reference", approval)["status"], "active")
            self.assertEqual(collection_name(db, LOCAL_OWNER, "reference")["display_name"], "Research Archive")
            self.assertTrue((target.library / "reference").is_dir())
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM stage_candidates WHERE state='filtered'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries WHERE state='pending'").fetchone()[0], 3)
            self.assertEqual(Staging(library).show(LOCAL_OWNER, queued.candidate_id)["state"], "inbox")
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER, "reference")["current_projections"], 1)
            self._assert_taxonomy(db, revision, taxonomy, provisional_topic)
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())

    def _assert_taxonomy(self, db, revision, taxonomy, provisional_topic):
        registry = SemanticRegistry(db)
        actual_revision, including_provisional = registry.taxonomy(LOCAL_OWNER, "reference", include_provisional=True)
        self.assertEqual(actual_revision, revision)
        self.assertEqual(including_provisional.by_id, taxonomy.by_id)
        self.assertNotIn(provisional_topic.id, registry.taxonomy(LOCAL_OWNER, "reference")[1].by_id)
        # Only the retained document has an assignment, while every taxonomy
        # definition, including the never-used and archive-only paths, survives.
        self.assertEqual([r[0] for r in db.execute("SELECT topic_id FROM semantic_topic_assignments")], ["a" * 32])

    def test_mixed_group_keeps_individual_receipt_and_omits_parent(self):
        with open_installation(self.state) as (source, db):
            library = Library(source, db)
            old = packet("old", "Legacy")
            old = replace(old, provenance=replace(old.provenance, producer="legacy-ingest-web"))
            native = packet("new", "Native")
            command = IntakeRequest("group", "reference", AdmissionPolicy.AUTO_SAVE, AcquisitionRequest("https://example.org/fixture"))
            with db:
                db.execute("""INSERT INTO acquisition_requests(actor,collection,id,binding)
                    VALUES ('local-owner','reference','group','binding')""")
            receipts = create_group(library, LOCAL_OWNER, command, "binding", packets=(old, native)).items
        create_split(self.state, "reference", self.output)
        with open_installation(self.output / "state") as (copy, db):
            self.assertFalse(db.execute("SELECT 1 FROM acquisition_groups").fetchone())
            row = db.execute("SELECT parent_id,ordinal FROM acquisition_requests").fetchone()
            self.assertEqual(tuple(row), (None, None))
            self.assertEqual(Library(copy, db).receipt(LOCAL_OWNER, "reference", receipts[1].request_id), receipts[1])

    def test_split_keeps_the_cursor_and_only_retained_archive_entries(self):
        home = "https://fixture.substack.com"
        retained = {"id": 41, "url": home + "/p/retained", "date": NOW.isoformat()}
        excluded = {"id": 42, "url": home + "/p/excluded", "date": NOW.isoformat()}
        with open_installation(self.state) as (source, db):
            library = Library(source, db)
            self._save(library, "native")
            old = self._save(library, "old", producer="legacy-ingest-web")
            library.add_alias(LOCAL_OWNER, old.document_id, url_identity(excluded["url"]), "Fixture identity")
            scheduler = Scheduler(library, clock=lambda: NOW)
            connector = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="substack",
                settings={"feeds": [{"endpoint": home}]}))
            scheduler.archives.control(LOCAL_OWNER, connector["id"], home, "archive_start",
                                       connector["revision"], connector["generation"], None, None)
            checkpoint = json.loads(db.execute("SELECT state FROM connector_archives").fetchone()[0])
            checkpoint.update(cursor="continuation", buffered=[retained, excluded])
            with db:
                db.execute("UPDATE connector_archives SET state=?", (json.dumps(checkpoint),))
        create_split(self.state, "reference", self.output)
        with open_installation(self.output / "state") as (_, db):
            state = json.loads(db.execute("SELECT state FROM connector_archives").fetchone()[0])
            self.assertEqual(state["cursor"], checkpoint["cursor"])
            self.assertEqual(state["buffered"], [retained])
            self.assertEqual(state["counts"]["skipped"], 1)
        with open_read_snapshot(self.state) as (_, db):
            self.assertEqual(json.loads(db.execute("SELECT state FROM connector_archives").fetchone()[0]), checkpoint)

    def test_existing_folder_is_untouched(self):
        with open_installation(self.state) as (source, db):
            self._save(Library(source, db), "first")
        self.output.mkdir()
        existing = self.output / "existing.txt"
        existing.write_text("Keep this")
        with self.assertRaisesRegex(Conflict, "Choose an unused name inside an existing folder") as raised:
            create_split(self.state, "reference", self.output)
        self.assertIn(repr(str(self.output.resolve())), str(raised.exception))
        self.assertEqual(list(self.output.iterdir()), [existing])
        self.assertEqual(existing.read_text(), "Keep this")

    def test_destination_case_matching_follows_filesystem(self):
        with open_installation(self.state) as (source, db):
            self._save(Library(source, db), "first")
        occupied = self.root / "Documents"
        occupied.mkdir()
        requested = self.root / "documents"
        if requested.exists():
            with self.assertRaises(Conflict) as raised:
                create_split(self.state, "reference", requested)
            self.assertIn(f"resolves this spelling to {str(occupied.resolve())!r}", str(raised.exception))
        else:
            # Exercise the collision diagnostic on case-sensitive test volumes.
            # An alias is only reported after samefile confirms the match.
            with patch.object(Path, "samefile", autospec=True, return_value=True):
                detail = str(_split_destination_conflict(requested))
            self.assertIn(f"resolves this spelling to {str(occupied)!r}", detail)
            self.assertEqual(create_split(self.state, "reference", requested)["status"], "ready")
        self.assertFalse(list(occupied.iterdir()))

    def test_cli_plan_stale_selection_and_failed_copy_publish_nothing(self):
        with open_installation(self.state) as (source, db):
            first = self._save(Library(source, db), "first")
        base = [sys.executable, "-m", "docsrc", "--installation", str(self.state), "collections", "split"]
        plan = json.loads(subprocess.check_output([*base, "--plan"]))
        with open_installation(self.state) as (source, db):
            self._save(Library(source, db), "new")
        with self.assertRaisesRegex(Conflict, "selection changed"):
            create_split(self.state, "reference", self.output, confirmed=plan["digest"])
        self.assertFalse(self.output.exists())
        (self.library / first.markdown_path).write_bytes(b"Modified outside Docsrc")
        with self.assertRaises(IntegrityError):
            create_split(self.state, "reference", self.output)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.root.glob(".docsrc-split-*")))
