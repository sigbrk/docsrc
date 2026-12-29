"""Nondestructive selection, custody and ordinary handoff with disposable state."""
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import patch
from uuid import UUID

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.connectors.substack_archive import url_identity
from docsrc.core import author_views, checkpoint, delivery, semantic_notes, server_transfer, transient
from docsrc.core.acquisition_group import create_group
from docsrc.core.catalog import Catalog
from docsrc.core.collection_split import _split_destination_conflict, create_split, preview
from docsrc.core.collection_transfer import (
    activate_transfer, commit_transfer, export_transfer, import_transfer, plan_transfer,
)
from docsrc.core.collections import collection_name, create_collection, local_collection_actor, rename_collection, select_collection
from docsrc.core.commands import Conflict, CoreError, IntegrityError, IntakeRequest, LOCAL_OWNER, ReviewCommand, WriterActive
from docsrc.core.deletion import plan_delete
from docsrc.core.installation import initialize, open_installation, open_read_snapshot, writer_lock
from docsrc.core.io_steps import run_inline
from docsrc.core.library import AdoptedPaths, Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, sha256
from docsrc.core.representation import LEGACY_FORMAT, LEGACY_ROLE, read_representation
from docsrc.core.retention import identity_digest
from docsrc.core.semantic import Taxonomy, Topic
from docsrc.core.semantic_pipeline import indexing_body
from docsrc.core.semantic_registry import SemanticRegistry
from docsrc.core.semantic_sections import Section, digest as section_digest
from docsrc.core.staging import Staging
from test_collection_transfer import NOW, packet
from test_connectors import FEED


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
            with db:
                db.executemany("INSERT INTO capture_seen VALUES ('reference','probe',?,?,?)",
                    [(key, identity_digest(packet(key, "fixture").identity), NOW.isoformat())
                     for key in ("legacy-drop", "legacy-keep")])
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
            with db:
                for name,candidates in (("keep",[queued]),("mixed",[queued,linked])):
                    db.execute("INSERT INTO inbox_classification_runs VALUES ('reference',?,?,?)",
                               (name,NOW.isoformat(),json.dumps({"phase":"completed","processed":len(candidates)})))
                    for pos,item in enumerate(candidates):
                        db.execute("""INSERT INTO inbox_classification_items VALUES
                            ('reference',?,?,?,NULL,NULL,NULL,NULL,'skipped','candidate_changed')""",
                            (name,pos,item.candidate_id))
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
            self.assertEqual([r[0] for r in db.execute("SELECT request_id FROM capture_seen WHERE actor='probe'")],
                             ["legacy-keep"])
            self.assertEqual(len(library.versions(LOCAL_OWNER, native.document_id)), 2)
            self.assertEqual((copy.library / native.markdown_path).read_bytes(), before[Path(native.markdown_path)])
            self.assertEqual(Catalog(library).vocabulary(LOCAL_OWNER), ("manual/empty",))
            self._assert_taxonomy(db, revision, taxonomy, provisional_topic)
            self.assertEqual(Staging(library).show(LOCAL_OWNER, queued.candidate_id)["state"], "inbox")
            self.assertIsNone(db.execute("SELECT 1 FROM stage_candidates WHERE id=?", (linked.candidate_id,)).fetchone())
            self.assertEqual({r[0] for r in db.execute("SELECT request_id FROM admission_audit")}, {"stage-keep", "filtered"})
            self.assertEqual([r[0] for r in db.execute("SELECT id FROM inbox_classification_runs")],["keep"])
            self.assertEqual([r[0] for r in db.execute("SELECT candidate FROM inbox_classification_items")],[queued.candidate_id])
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

    def test_uuid_server_transfer_retries_and_preserves_the_archive(self):
        adopted_path = "reference/documents/Imported/Adopted Note.md"
        adopted_markdown = b"# Exact original\n\nOld note body.\n"
        path = self.library / adopted_path
        path.parent.mkdir(parents=True)
        path.write_bytes(adopted_markdown)
        item = packet("retained-legacy", "Old note body.")
        legacy = {"format": LEGACY_FORMAT, "identity": asdict(item.identity), "legacy_path": adopted_path,
                  "markdown_sha256": sha256(adopted_markdown), "logical_markdown": item.markdown.decode()}
        item = replace(item, assets=(*item.assets, Artifact(LEGACY_ROLE, "representation.json", "application/json",
                       json.dumps(legacy).encode())), metadata=replace(item.metadata, authors=("Keep Author",)),
                       provenance=replace(item.provenance, producer="legacy-ingest-web"))
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            from docsrc.core import transient
            held_packet = packet("held-forward", "Waiting for the server consumer.")
            held = transient.admit(library, LOCAL_OWNER, "reference", held_packet, {})
            old = delivery.create_subscription(library, LOCAL_OWNER, "reference", "git", "from_now")
            adopted = library.save(LOCAL_OWNER, IntakeRequest("adopt", "reference", AdmissionPolicy.AUTO_SAVE, item),
                                   adoption=AdoptedPaths(adopted_path, adopted_markdown, {}))
            native = self._save(library, "native")
            self._save(library, "archive-only", author="Other Author", producer="legacy-ingest-web")
            staging = Staging(library)
            staging.configure_limits(LOCAL_OWNER, "reference", max_items=12, max_bytes=4096, overflow="reject")
            staged = staging.stage(LOCAL_OWNER, IntakeRequest("fixture-stage", "reference", AdmissionPolicy.STAGE,
                                   packet("native", "Prepared replacement")))
            self._audit(db, "fixture-stage", item.identity, "Retained audit excerpt")
            registry = SemanticRegistry(db)
            topic = Topic("e" * 32, "research", "Research", "Assigned")
            unused = Topic("b" * 32, "unused", "Unused", "Never assigned")
            revision = registry.replace_taxonomy(LOCAL_OWNER, "reference", 0, Taxonomy((topic, unused)))
            job = registry.claim(LOCAL_OWNER, "reference", revision, (native.version_id,), "fixture")
            registry.complete(LOCAL_OWNER, "reference", job.id, {"documents": [
                {"version_id": native.version_id, "topic_ids": [topic.id], "summary": "Stored summary."}]})
            semantic_notes.publish(library, LOCAL_OWNER, "reference", native.document_id, native.version_id)
            author_views.refresh(library, "reference", enable=True)
            scheduler = Scheduler(library, clock=lambda: NOW, get=lambda *_: FEED)
            rss = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(
                kind="rss", initial_mode="available", settings={"endpoint": "https://example.org/feed.xml"}))
            rss = scheduler.control(LOCAL_OWNER, rss["id"], rss["revision"], enabled=True)
            rss = scheduler.poll(LOCAL_OWNER, rss["id"])
            self.assertIsNone(rss["error_code"], rss)
            substack = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(
                kind="substack", settings={"feeds": [{"endpoint": "https://example.substack.com"}]}))
            scheduler.archives.control(LOCAL_OWNER, substack["id"], "https://example.substack.com",
                                       "archive_start", substack["revision"], substack["generation"], None, None)
            checkpoint_row = dict(db.execute("SELECT * FROM connector_archives").fetchone())
            checkpoint_state = json.loads(checkpoint_row["state"])
            checkpoint_state.update(cursor="opaque-checkpoint", pages=2)
            with db:
                db.execute("UPDATE connector_archives SET state=?", (json.dumps(checkpoint_state),))
            old_lease = delivery.pull(library, old["id"])
            self.assertIsNotNone(old_lease.get("lease_id"))
            selection = preview(library, LOCAL_OWNER, "reference", authors=("keep author",),
                                new_name="Server Library", server_transfer=True, vault_folder="reference")
            self.assertFalse(selection["blockers"], selection)
            self.assertGreater(selection["archive_pending_deliveries"], 0)
            self.assertEqual(selection["pending_deliveries"], 0)
            source_delivery = dict(db.execute("SELECT * FROM delivery_events WHERE version_id=?",
                                             (native.version_id,)).fetchone())
        before = self._vault_bytes()
        fail_export = server_transfer.export_transfer
        def interrupted(library, collection, path, digest):
            fail_export(library, collection, path, digest)
            raise OSError("interrupted after writing the bundle")
        options = dict(confirmed=selection["digest"], authors=("keep author",), new_name="Server Library",
                       vault_folder="reference")
        with patch.object(server_transfer, "export_transfer", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted"):
                server_transfer.prepare(self.state, "reference", **options)
        work = self.state / "server-transfers" / selection["digest"]
        reserved = json.loads((work / "selection.json").read_text())["collection"]
        prepared = server_transfer.prepare(self.state, "reference", **options)
        self.assertEqual(prepared, server_transfer.prepare(self.state, "reference", **options))
        target_id = prepared["collection"]
        self.assertEqual((target_id, UUID(target_id).version, prepared["storage_key"]), (reserved, 4, "reference"))
        self.assertEqual(self._vault_bytes(), before)
        imported = import_transfer(Path(prepared["bundle"]), self.root / "server")
        approval = server_transfer.commit(self.state, prepared["workspace"], imported["handoff"])
        self.assertEqual(approval, server_transfer.commit(self.state, prepared["workspace"], imported["handoff"]))
        with open_installation(Path(imported["state"])) as (i, db):
            library = Library(i, db)
            actor = local_collection_actor(db, target_id)
            activate_transfer(library, target_id, approval)
            self.assertEqual(collection_name(db, actor, target_id)["display_name"], "Server Library")
            self.assertFalse(db.execute("SELECT 1 FROM collections WHERE id='reference'").fetchone())
            self.assertEqual(read_representation(library, adopted.document_id, adopted.version_id)[-1], item.markdown)
            self.assertEqual((i.library / adopted_path).read_bytes(), adopted_markdown)
            self.assertFalse(plan_delete(library, actor, adopted.document_id, target_id)["blockers"])
            self.assertEqual(Staging(library).show(actor, staged.candidate_id, target_id)["state"], "inbox")
            self.assertEqual(Staging(library).capacity(actor, target_id)["overflow_policy"], "reject")
            self.assertIn("Retained audit excerpt", db.execute("SELECT evidence FROM admission_audit").fetchone()[0])
            registry = SemanticRegistry(db)
            self.assertEqual(registry.taxonomy(actor, target_id)[1].by_id.keys(), {topic.id, unused.id})
            self.assertEqual(registry.classification(actor, target_id, native.document_id).summary, "Stored summary.")
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_subscriptions").fetchone()[0], 0)
            waiting = delivery.list_waiting(library, actor, target_id)
            self.assertEqual([row["event_id"] for row in waiting["items"]], [held["event_id"]])
            rebound = dict(db.execute("SELECT * FROM delivery_events WHERE id=?", (source_delivery["id"],)).fetchone())
            self.assertEqual(delivery._header(rebound)["collection"], target_id)
            self.assertNotEqual(rebound["event_digest"], source_delivery["event_digest"])
            self.assertEqual(rebound["manifest_digest"], source_delivery["manifest_digest"])
            new = delivery.create_subscription(library, actor, target_id, "git", "current")
            self.assertEqual(delivery.resolve_waiting(library, actor, target_id, (held["event_id"],),
                subscription=new["id"], revision=new["revision"])["queued"], 1)
            self.assertGreater(db.execute("SELECT count(*) FROM consumer_deliveries WHERE subscription_id=?",
                                          (new["id"],)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_instances WHERE enabled=1").fetchone()[0], 0)
            resumed = db.execute("SELECT * FROM connector_archives").fetchone()
            self.assertEqual((resumed["instance_id"], resumed["job_id"], json.loads(resumed["state"])),
                             (target_id + "-substack", checkpoint_row["job_id"], checkpoint_state))
            scheduler = Scheduler(library, clock=lambda: NOW + timedelta(hours=1), get=lambda *_: FEED)
            self.assertIsNone(scheduler.poll(actor, target_id + "-rss")["error_code"])
            def archived_page(url, *_):
                self.assertTrue(url.endswith("&cursor=opaque-checkpoint"), url)
                return b'{"posts":[],"nextCursor":null}'
            scheduler.get = archived_page
            scheduler.control(actor, target_id + "-substack", substack["revision"], enabled=True)
            run_inline(scheduler.archives.run_step(actor))
            self.assertEqual(scheduler.archives.row(target_id + "-substack", checkpoint_row["source_key"])["status"],
                             "completed")
            saved = library.save(actor, IntakeRequest("on-server", target_id, AdmissionPolicy.AUTO_SAVE,
                                                      packet("new-server-item", "Saved after transfer.")))
            self.assertTrue(saved.markdown_path.startswith("reference/"))
            other = create_collection(db, "other", library=i.library)
            self.assertEqual(select_collection(frozenset({target_id, other}), library=i.library,
                                               cwd=i.library / "reference", db=db), target_id)
            with self.assertRaisesRegex(Conflict, "owns that managed folder"):
                create_collection(db, "reference", library=i.library)
            author_views.refresh(library, target_id, enable=True)
            self.assertTrue(all(f["path"].startswith("reference/") for f in author_views.inventory(library, target_id)["files"]))
            backup = self.root / "server-checkpoint"
            checkpoint.create(library, checkpoint_dir=backup)
            self.assertTrue(checkpoint.verify_checkpoint(i.library, private_state=i.state,
                                                         checkpoint_dir=backup)[0]["restore_ready"])
        with open_read_snapshot(self.state) as (_, db):
            self.assertEqual(db.execute("SELECT id FROM consumer_subscriptions").fetchone()[0], old["id"])
            self.assertEqual(db.execute("SELECT event_id FROM delivery_waiting").fetchone()[0], held["event_id"])
            self.assertIsNotNone(db.execute("SELECT 1 FROM consumer_deliveries WHERE lease_id=?",
                                            (old_lease["lease_id"],)).fetchone())
            self.assertEqual(db.execute("SELECT enabled FROM connector_instances WHERE id=?", (rss["id"],)).fetchone()[0], 1)
            self.assertEqual(dict(db.execute("SELECT * FROM delivery_events WHERE id=?",
                                             (source_delivery["id"],)).fetchone()), source_delivery)
            self.assertFalse(db.execute("SELECT 1 FROM collection_transfers").fetchone())
        self.assertEqual(self._vault_bytes(), before)

    def test_uuid_server_vault_folder_relocates_linked_notes_and_legacy_evidence(self):
        old_path = "reference/documents/Imported/Adopted.md"
        source_path = self.library / old_path
        source_path.parent.mkdir(parents=True)
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            linked = self._save(library, "linked")
            body = f"[[{linked.markdown_path}#Heading|Link]]\n\n`[[{linked.markdown_path}]]`\n"
            original = body.encode()
            source_path.write_bytes(original)
            item = packet("legacy", "Fixture")
            evidence = item.assets[0]
            proof = {"format": LEGACY_FORMAT, "identity": asdict(item.identity), "legacy_path": old_path,
                     "markdown_sha256": sha256(original), "logical_markdown": body}
            item = replace(item, markdown=original, metadata=replace(item.metadata, authors=("Keep Author",)),
                           provenance=replace(item.provenance, producer="legacy-ingest-web"),
                           assets=(*item.assets, Artifact(LEGACY_ROLE, "representation.json", "application/json",
                                                        json.dumps(proof).encode())))
            historical = library.save(LOCAL_OWNER, IntakeRequest("adopt", "reference", AdmissionPolicy.AUTO_SAVE, item),
                                      adoption=AdoptedPaths(old_path, original, {}))
            native_body = f"![Attachment](docsrc-asset:{evidence.digest})\n\n" + body
            native_body += ("\n\n[Evidence][asset]\n\n"
                            f"[asset]: <../../../.docsrc/assets/reference/{evidence.digest}> \"File\"\n\n"
                            "[Wrapped evidence][wrapped]\n\n"
                            f"[wrapped]:\n    <../../../.docsrc/assets/reference/{evidence.digest}> \"File\"\n\n"
                            "> [Quoted evidence][quoted]\n>\n"
                            f"> [quoted]:\n> <../../../.docsrc/assets/reference/{evidence.digest}> \"File\"\n\n"
                            f"    [code]: <../../../.docsrc/assets/reference/{evidence.digest}>\n\n"
                            f"``wrapped\n[[{linked.markdown_path}]]``\n\n"
                            f"    [[{linked.markdown_path}]]\n")
            item = replace(item, markdown=native_body.encode(), assets=(evidence,),
                           provenance=replace(item.provenance, producer="fixture"))
            current = library.save(LOCAL_OWNER, IntakeRequest("refresh", "reference", AdmissionPolicy.AUTO_SAVE, item))
            current_bytes = source_path.read_bytes()
            self.assertIn(b".docsrc/assets/reference/", current_bytes)
            kind = db.execute("SELECT kind FROM versions WHERE id=?", (current.version_id,)).fetchone()[0]
            text = indexing_body(current_bytes, kind)
            registry = SemanticRegistry(db)
            topic = Topic("c" * 32, "finance", "Finance", "A retained classification")
            revision = registry.replace_taxonomy(LOCAL_OWNER, "reference", 0, Taxonomy((topic,)))
            section = Section("section", section_digest(text), len(text), 0, text.index("\n\n") + 2)
            claim = registry.claim(LOCAL_OWNER, "reference", revision, (current.version_id,), "fixture", section=section)
            registry.complete(LOCAL_OWNER, "reference", claim.id, {"documents": [
                {"version_id": current.version_id, "topic_ids": [topic.id], "summary": "First section."}]})
            summary = preview(library, LOCAL_OWNER, "reference", authors=("keep author",),
                              server_transfer=True, vault_folder="finance", new_name="Finance")
        before = self._vault_bytes()
        result = server_transfer.prepare(self.state, "reference", confirmed=summary["digest"], authors=("keep author",),
                                         vault_folder="finance", new_name="Finance")
        self.assertEqual(result["storage_key"], "finance")
        with self.assertRaisesRegex(Conflict, "selection changed"):
            server_transfer.prepare(self.state, "reference", confirmed=summary["digest"], authors=("keep author",),
                                    vault_folder="biology", new_name="Finance")
        imported = import_transfer(Path(result["bundle"]), self.root / "server")
        key = result["collection"]
        approval = server_transfer.commit(self.state, result["workspace"], imported["handoff"])
        with open_installation(Path(imported["state"])) as (i, db):
            library = Library(i, db)
            actor = local_collection_actor(db, key)
            activate_transfer(library, key, approval)
            self.assertFalse((i.library / "reference").exists())
            self.assertFalse((i.library / ".docsrc/assets/reference").exists())
            visible = (i.library / "finance/documents/Imported/Adopted.md").read_text()
            self.assertIn(".docsrc/assets/finance/", visible)
            self.assertIn(f"[asset]: <../../../.docsrc/assets/finance/{evidence.digest}> \"File\"", visible)
            self.assertIn(f"[wrapped]:\n    <../../../.docsrc/assets/finance/{evidence.digest}> \"File\"", visible)
            self.assertIn(f"> [quoted]:\n> <../../../.docsrc/assets/finance/{evidence.digest}> \"File\"", visible)
            self.assertIn(f"    [code]: <../../../.docsrc/assets/reference/{evidence.digest}>", visible)
            self.assertIn(f"[[{linked.markdown_path.replace('reference/', 'finance/', 1)}#Heading|Link]]", visible)
            self.assertIn(f"`[[{linked.markdown_path}]]`", visible)
            self.assertIn(f"``wrapped\n[[{linked.markdown_path}]]``", visible)
            self.assertIn(f"    [[{linked.markdown_path}]]", visible)
            old = read_representation(library, historical.document_id, historical.version_id)[-1]
            self.assertIn(b"[[finance/", old)
            new = read_representation(library, current.document_id, current.version_id)[-1]
            self.assertIn(f"docsrc-asset:{evidence.digest}".encode(), new)
            section_row = db.execute("SELECT * FROM semantic_sections WHERE version_id=?", (current.version_id,)).fetchone()
            relocated_text = indexing_body(visible.encode(), kind)
            self.assertEqual((section_row["body_sha256"], section_row["end_char"], section_row["summary"]),
                             (section_digest(relocated_text), relocated_text.index("\n\n") + 2, "First section."))
            self.assertFalse(plan_delete(library, actor, current.document_id, key)["blockers"])
            consumer = delivery.create_subscription(library, actor, key, "git", "current")
            for _ in range(2):
                offer = delivery.pull(library, consumer["id"])
                event = offer["event"]
                if event is None or event["version_id"] == current.version_id:
                    break
                delivery.acknowledge(library, consumer["id"], event["id"], offer["lease_id"],
                                     "a" * 32, event["event_digest"], event["manifest_digest"])
            self.assertEqual(event["version_id"], current.version_id)
        self.assertEqual(self._vault_bytes(), before)

    def test_fresh_server_preview_prepares_new_queue_snapshot(self):
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            self._save(library, "initial")
            unnamed = preview(library, LOCAL_OWNER, "reference", server_transfer=True)
            first = preview(library, LOCAL_OWNER, "reference", server_transfer=True, new_name="Finance")
        with self.assertRaisesRegex(ValueError, "--new-name"):
            server_transfer.prepare(self.state, "reference", confirmed=unnamed["digest"], workspace_id=unnamed["workspace"])
        def prepare(plan):
            return server_transfer.prepare(self.state, "reference", confirmed=plan["digest"],
                                           workspace_id=plan["workspace"], new_name="Finance")
        old = prepare(first)
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            candidate = Staging(library).stage(LOCAL_OWNER, IntakeRequest("new-stage", "reference",
                AdmissionPolicy.STAGE, packet("new", "New staging evidence")))
            second = preview(library, LOCAL_OWNER, "reference", server_transfer=True, new_name="Finance")
        self.assertEqual(first["digest"], second["digest"])
        self.assertNotEqual(first["workspace"], second["workspace"])
        new = prepare(second)
        self.assertEqual(prepare(first), old)
        self.assertNotEqual(old["collection"], new["collection"])
        imported = import_transfer(Path(new["bundle"]), self.root / "fresh-target")
        with open_read_snapshot(Path(imported["state"])) as (_, db):
            self.assertEqual(db.execute("SELECT collection FROM stage_candidates WHERE id=?",
                                        (candidate.candidate_id,)).fetchone()[0], new["collection"])

    def test_ready_workspace_expiry_respects_retention_and_active_lock(self):
        with open_installation(self.state) as (installation, db):
            library = Library(installation, db)
            self._save(library, "expiry-fixture")
            plan = preview(library, LOCAL_OWNER, "reference", new_name="Fixture", server_transfer=True)
        archive = self._vault_bytes()
        prepared = server_transfer.prepare(self.state, "reference", confirmed=plan["digest"],
                                           workspace_id=plan["workspace"], new_name="Fixture")
        workspace = Path(prepared["bundle"]).parent
        unrelated = workspace.with_name("unrelated")
        unrelated.mkdir(mode=0o700)
        storage = server_transfer.transfer_storage(self.state, self.source.id)
        item, = storage["workspaces"]
        self.assertEqual((item["display_name"], item["status"]), ("Fixture", "ready"))
        self.assertEqual(item["bytes"], storage["total_bytes"])
        self.assertGreater(item["bytes"], (workspace / "bundle" / "registry.sqlite3").stat().st_size)
        last_used = datetime.fromisoformat(item["last_used_at"])
        self.assertEqual(datetime.fromisoformat(item["expires_at"]), last_used + timedelta(days=14))
        due = (last_used + timedelta(days=2)).timestamp()
        server_transfer.expire_workspaces(self.state, self.source.id, now=due)
        self.assertTrue(workspace.is_dir())
        server_transfer.set_retention(self.state, None, revision=0)
        server_transfer.expire_workspaces(self.state, self.source.id, now=due + 30 * 86400)
        self.assertTrue(workspace.is_dir())
        self.assertIsNone(server_transfer.transfer_storage(self.state, self.source.id)["workspaces"][0]["expires_at"])
        server_transfer.set_retention(self.state, 1, revision=1)
        with writer_lock(workspace):
            server_transfer.expire_workspaces(self.state, self.source.id, now=due)
            self.assertTrue(workspace.is_dir())
        server_transfer.expire_workspaces(self.state, self.source.id, now=due)
        self.assertFalse(workspace.exists())
        self.assertTrue(unrelated.is_dir())
        self.assertEqual(server_transfer.transfer_storage(self.state, self.source.id)["total_bytes"], 0)
        self.assertEqual(self._vault_bytes(), archive)

    def test_ssh_cutover_replays_and_resumes_rekeyed_x_connector(self):
        with open_installation(self.state) as (installation, db):
            library = Library(installation, db)
            note = self._save(library, "fixture")
            scheduler = Scheduler(library, clock=lambda: NOW)
            definition = ScheduleDefinition(kind="twitter", settings={"accounts": [
                {"author_url": "https://x.com/OfflineFixture", "enabled": False},
            ]})
            original = scheduler.configure(LOCAL_OWNER, definition)
            # The writer can stop between completing a poll and applying its
            # durable queued edit. The edit still belongs to the new UUID.
            row = scheduler._row(original["id"])
            counts = json.loads(row["counts"])
            counts["pending_configuration"] = {
                "definition": json.loads(row["definition"]), "revision": original["revision"] + 1,
            }
            with db:
                db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?", (json.dumps(counts), row["id"]))
            plan = preview(library, LOCAL_OWNER, "reference", new_name="Finance & Markets", server_transfer=True)
            self.assertEqual(plan["vault_folder"], "finance-markets")
        prepared = server_transfer.prepare(self.state, "reference", confirmed=plan["digest"],
                                           workspace_id=plan["workspace"], new_name="Finance & Markets")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        ssh = bin_dir / "ssh"
        ssh.write_text(f"#!{sys.executable}\nimport os, shlex, sys\n"
                       "assert sys.argv[1:4] == ['-T', '--', 'fixture-host']\n"
                       "command = shlex.split(sys.argv[-1])\n"
                       "if command[0] == 'doc': sys.exit(127)\n"
                       "assert command[0] == '/custom path/doc'\n"
                       "os.execv(sys.executable, [sys.executable, '-m', 'docsrc', *command[1:]])\n")
        ssh.chmod(0o700)
        target = self.root / "server with spaces"
        call = server_transfer._ssh_json

        def lose_activation_reply(destination, command, write):
            result = call(destination, command, write)
            if command[-2:] == ["activate", "-"]:
                raise OSError("activation reply lost")
            return result

        with patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}):
            args = (self.state, prepared["workspace"], "fixture-host", target)
            with self.assertRaisesRegex(CoreError, "retry with --remote-doc"):
                server_transfer.send(*args)
            self.assertFalse(target.exists())
            samples = []
            with patch.object(server_transfer, "_ssh_json", side_effect=lose_activation_reply):
                with self.assertRaisesRegex(OSError, "activation reply lost"):
                    server_transfer.send(*args, remote_doc="/custom path/doc",
                                         copy_progress=lambda copied, total: samples.append((copied, total)))
            manifest_path = Path(prepared["bundle"]) / "manifest.json"
            item, = server_transfer.transfer_storage(self.state, self.source.id)["workspaces"]
            self.assertEqual(item["status"], "unconfirmed")
            self.assertIsNone(item["expires_at"])
            due = (datetime.fromisoformat(item["last_used_at"]) + timedelta(days=15)).timestamp()
            server_transfer.expire_workspaces(self.state, self.source.id, now=due)
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_bytes())
            total = manifest_path.stat().st_size + manifest["registry"]["size"] + sum(f["size"] for f in manifest["files"])
            self.assertEqual(samples[0], (0, total))
            self.assertEqual(samples[-1], (total, total))
            self.assertTrue(any(0 < copied < total for copied, _ in samples))
            result = server_transfer.send(*args, remote_doc="/custom path/doc",
                                          copy_progress=lambda *_: self.fail("retry recopied the staged bundle"))
            self.assertEqual(result["status"], "active")
            with self.assertRaisesRegex(Conflict, "different SSH destination or server path"):
                server_transfer.send(self.state, prepared["workspace"], "fixture-host", self.root / "other")
        item, = server_transfer.transfer_storage(self.state, self.source.id)["workspaces"]
        self.assertEqual(item["status"], "activated")
        due = datetime.fromisoformat(item["expires_at"]).timestamp() + 1
        server_transfer.expire_workspaces(self.state, self.source.id, now=due)
        self.assertFalse(manifest_path.exists())
        collection = prepared["collection"]
        with open_installation(target / "state") as (installation, db):
            self.assertTrue((installation.library / note.markdown_path.replace("reference/", "finance-markets/", 1)).is_file())
            scheduler = Scheduler(Library(installation, db), clock=lambda: NOW)
            actor = local_collection_actor(db, collection)
            view = scheduler.list(actor)[0]
            self.assertEqual((view["id"], view["generation"]), (collection + "-twitter", original["generation"]))
            self.assertEqual(view["pending_configuration"]["definition"]["collection"], collection)
            scheduler.settle_pending_configurations(actor)
            view = scheduler.list(actor)[0]
            self.assertIsNone(view["pending_configuration"])
            self.assertEqual(view["revision"], original["revision"] + 1)
            with self.assertRaisesRegex(Conflict, "revision changed"):
                scheduler.control(actor, view["id"], original["revision"], enabled=True)
            with self.assertRaisesRegex(Conflict, "generation changed"):
                scheduler.control(actor, view["id"], view["revision"], enabled=True, expected_generation="wrong")
            self.assertTrue(scheduler.control(actor, view["id"], view["revision"], enabled=True,
                                              expected_generation=original["generation"])["enabled"])
        with open_read_snapshot(self.state) as (installation, db):
            self.assertTrue((installation.library / note.markdown_path).is_file())
            self.assertFalse(db.execute("SELECT 1 FROM collection_transfers").fetchone())

    def test_uuid_server_split_substack_reads_the_activated_installations_cookie(self):
        from docsrc.acquisition.substack import COOKIES_ENV
        from docsrc.core.status import operations

        endpoint = "https://fixture.substack.com"
        def install_cookie(state, session):
            cookies = state / "cookies"
            cookies.mkdir(mode=0o700)
            site = cookies / "substack.com"
            site.mkdir(mode=0o700)
            path = site / "substack.com.cookie"
            path.write_text(f"substack.sid={session}")
            path.chmod(0o600)

        install_cookie(self.state, "source-session-fixture")
        with open_installation(self.state) as (installation, db):
            library = Library(installation, db)
            self._save(library, "fixture")
            scheduler = Scheduler(library, clock=lambda: NOW)
            view = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="substack", settings={"feeds": [
                {"endpoint": endpoint, "acquisition": "subscriber", "enabled": False},
            ]}))
            original = scheduler.archives.control(LOCAL_OWNER, view["id"], endpoint, "archive_start",
                view["revision"], view["generation"], None, None)["authors"][0]["archive"]
            plan = preview(library, LOCAL_OWNER, "reference", new_name="Newsletter Server", server_transfer=True)
        prepared = server_transfer.prepare(self.state, "reference", confirmed=plan["digest"],
                                           workspace_id=plan["workspace"], new_name="Newsletter Server")
        target = self.root / "server" / "docsrc"
        target.parent.mkdir()
        received = import_transfer(Path(prepared["bundle"]), target)
        target_state = Path(received["state"])
        self.assertFalse((target_state / "cookies").exists())
        install_cookie(target_state, "server-session-fixture")
        approval = server_transfer.commit(self.state, prepared["workspace"], received["handoff"])
        collection = prepared["collection"]
        listing = endpoint + "/api/v1/archive?sort=new"

        # Deliberately point the environment at a different installation with
        # valid credentials. The archive must use the selected imported state.
        with patch.dict(os.environ, {"DOCSRC_INSTALLATION": str(self.state)}), open_installation(target_state) as (i, db):
            os.environ.pop(COOKIES_ENV, None)
            library = Library(i, db)
            activate_transfer(library, collection, approval)
            actor = local_collection_actor(db, collection)
            now = datetime.now(timezone.utc)
            scheduler = Scheduler(library, clock=lambda: now)
            view = scheduler.list(actor)[0]
            self.assertEqual(view["authors"][0]["archive"]["job_id"], original["job_id"])
            view = scheduler.control(actor, view["id"], view["revision"], enabled=True)
            rejection = HTTPError(listing, 403, "Forbidden", {}, None)
            with patch("docsrc.acquisition.substack.fetch", side_effect=rejection) as fetch:
                view = run_inline(scheduler.archives.run_step(actor))
                fetch.assert_called_once()
                self.assertEqual(fetch.call_args.args[0], listing)
                self.assertEqual(fetch.call_args.kwargs["cookie_header"], "substack.sid=server-session-fixture")
            failed = view["authors"][0]["archive"]
            self.assertEqual((failed["status"], failed["last_error"]["code"], failed["last_error"]["phase"]),
                             ("paused", "substack_session_rejected", "request"))
            responses = operations(library, actor, collection)["operations"]["http_failures"]
            self.assertEqual([record["status"] for record in responses], [403])
            view = scheduler.archives.control(actor, view["id"], endpoint, "archive_resume",
                view["revision"], view["generation"], failed["revision"], failed["job_id"])
            now += timedelta(minutes=10)
            with patch("docsrc.acquisition.substack.fetch",return_value=b'{"posts":[],"nextCursor":null}') as fetch:
                view = run_inline(scheduler.archives.run_step(actor))
                fetch.assert_called_once()
                self.assertEqual(fetch.call_args.kwargs["cookie_header"], "substack.sid=server-session-fixture")
            completed = view["authors"][0]["archive"]
            self.assertEqual((completed["job_id"], completed["status"]), (original["job_id"], "completed"))
            self.assertIsNone(completed["last_error"])
            self.assertNotIn("server-session-fixture", json.dumps(view))

    def test_offline_split_drops_connector_lease_only_from_the_copy(self):
        with open_installation(self.state) as (installation, db):
            library = Library(installation, db)
            self._save(library, "settled-document")
            scheduler = Scheduler(library, clock=lambda: datetime.now(timezone.utc))
            endpoint = "https://x.com/fixture"
            connector = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="twitter", settings={
                "accounts": [{"author_url": endpoint}],
            }))
            acquired = scheduler._claim(LOCAL_OWNER, connector["id"], connector["revision"], author_key=endpoint)
            with db:
                db.execute("""UPDATE connector_runtime SET counts=json_set(counts,'$.lease_configuration_revision',?)
                    WHERE instance_id=?""", (acquired.revision, connector["id"]))
            before = dict(db.execute("SELECT * FROM connector_runtime").fetchone())
            self.assertIsNotNone(before["lease_until"])
            self.assertIn("connector lease must be cleared", plan_transfer(library, "reference")["blockers"])
            with db:
                db.execute("INSERT INTO connector_batches VALUES (?,?, 'ready','{}',0)",
                           (connector["id"], "connector-" + "a" * 32))
        with self.assertRaisesRegex(Conflict, "unfinished connector batch"):
            create_split(self.state, "reference", self.output)
        with open_installation(self.state) as (installation, db):
            with db:
                db.execute("DELETE FROM connector_batches WHERE instance_id=?", (connector["id"],))
            plan = preview(Library(installation, db), LOCAL_OWNER, "reference", server_transfer=True, new_name="Finance")
            self.assertEqual(plan["blockers"], [])
            with self.assertRaises(WriterActive):
                create_split(self.state, "reference", self.output)

        prepared = server_transfer.prepare(self.state, "reference", confirmed=plan["digest"],
                                           workspace_id=plan["workspace"], new_name="Finance")
        imported = import_transfer(Path(prepared["bundle"]), self.root / "server")
        with open_read_snapshot(Path(imported["state"])) as (_, db):
            copied = dict(db.execute("SELECT * FROM connector_runtime").fetchone())
            self.assertEqual(copied["instance_id"], prepared["collection"] + "-twitter")
            self.assertIsNone(copied["lease_until"])
            self.assertEqual(copied["lease_epoch"], acquired.epoch + 1)
            original_counts = json.loads(before["counts"])
            original_counts.pop("lease_configuration_revision")
            self.assertEqual(json.loads(copied["counts"]), original_counts)
            for key in ("cursor", "window_begin", "window_end", "last_attempt", "last_completed_end"):
                self.assertEqual(copied[key], before[key])
        with open_read_snapshot(self.state) as (_, db):
            self.assertEqual(dict(db.execute("SELECT * FROM connector_runtime").fetchone()), before)

    def test_split_omits_mixed_forwarding_review_and_keeps_retained_accepted_event(self):
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            self._save(library, "legacy", producer="legacy-ingest-web")
            candidate = Staging(library).stage(LOCAL_OWNER, IntakeRequest("staged", "reference",
                AdmissionPolicy.STAGE, packet("staged", "Separately acquired candidate")))
            omitted = transient.admit(library, LOCAL_OWNER, "reference", packet("legacy", "Private legacy revision"), {})
            retained = transient.admit(library, LOCAL_OWNER, "reference", packet("native", "Keep this"), {},
                                       candidate_id=candidate.candidate_id)
            transient.promote(library, LOCAL_OWNER, "reference", retained["version_id"], "make-permanent")
            with db:
                db.execute("""INSERT INTO delivery_ext_reviews VALUES
                    ('reference',?,'local-owner','forwarded','binding','{}','delivery',?,?)""",
                           (candidate.candidate_id, NOW.isoformat(), json.dumps({"items": [omitted, retained]})))
            before = preview(library, LOCAL_OWNER, "reference", server_transfer=True, new_name="Finance")
            self.assertEqual(before["staging_items"], 0)
        result = server_transfer.prepare(self.state, "reference", confirmed=before["digest"],
                                         workspace_id=before["workspace"], new_name="Finance")
        imported = import_transfer(Path(result["bundle"]), self.root / "fresh-target")
        with open_read_snapshot(Path(imported["state"])) as (_, db):
            self.assertFalse(db.execute("SELECT 1 FROM stage_candidates").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM delivery_ext_reviews").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM delivery_ext_transients").fetchone())
            self.assertEqual([row[0] for row in db.execute("SELECT id FROM delivery_events")], [retained["event_id"]])
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_ext_archived").fetchone()[0], 1)

    def test_split_and_transfer_keep_only_the_selected_collections_archive_forward(self):
        from docsrc.server.capture import capture_status, submit
        from test_service import envelope

        kept=envelope("Selected archive with forwarding",handling="save_and_forward")
        omitted=envelope("Unrelated private archive",handling="save_and_forward",requested_destination="unrelated")
        kept["context"]["user_context"]="Selected delivery context."
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            create_collection(db,"unrelated",library=i.library)
            for value in (kept,omitted):
                actor=local_collection_actor(db,value["requested_destination"])
                submit(lib,actor,json.dumps(value).encode())
        create_split(self.state,"reference",self.output)
        bundle=self.root/"archive-forward-bundle"
        with open_installation(self.output/"state") as (i,db):
            lib=Library(i,db)
            plan=plan_transfer(lib,"reference")
            export_transfer(lib,"reference",bundle,plan["snapshot_digest"])
        imported=import_transfer(bundle,self.root/"archive-forward-target")
        with open_read_snapshot(Path(imported["state"])) as (i,db):
            lib=Library(i,db)
            status=capture_status(lib,LOCAL_OWNER,kept["capture_id"])
            self.assertEqual(status["items"][0]["delivery_state"],"waiting")
            self.assertIsNone(capture_status(lib,LOCAL_OWNER,omitted["capture_id"]))
            event,=db.execute("SELECT event_id FROM capture_archive_forwards").fetchone()
            self.assertEqual(delivery.context_for(db,"reference",event)["text"],kept["context"]["user_context"])
            saved,=lib.list(LOCAL_OWNER)
            self.assertIn(b"Selected archive with forwarding",(i.library/saved["markdown_path"]).read_bytes())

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
