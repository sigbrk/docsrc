"""Monitored identity metadata is scoped, fenced and independent of documents."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core import installation, registry_migration, source_directory as directory
from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.commands import Actor, Conflict, CoreError, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library

X = ScheduleDefinition(kind="twitter", settings={"accounts": [
    {"author_url": "https://twitter.com/MixedCase", "monitoring_reason": "Macro and rates"},
    {"author_url": "https://x.com/Other", "monitoring_reason": "Oil and gas", "enabled": False},
]})
RSS = ScheduleDefinition(kind="rss", settings={"endpoint": "https://example.substack.com/feed"})
YT = ScheduleDefinition(kind="youtube", settings={"channels": [{"channel_id": "UC" + "a" * 22}]})
PUBMED = ScheduleDefinition(kind="pubmed", settings={"query": "fixture query"})


class SourceDirectoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state, self.notes = self.root / "state", self.root / "notes"
        initialize(self.state, self.notes)

    def test_sync_merge_edit_delete_readd_and_separate(self):
        with open_installation(self.state) as (i, db):
            scheduler = Scheduler(Library(i, db))
            x = scheduler.configure(LOCAL_OWNER, X)
            r = scheduler.configure(LOCAL_OWNER, RSS)
            scheduler.configure(LOCAL_OWNER, YT)
            scheduler.configure(LOCAL_OWNER, PUBMED)
            def by_name():
                return {item["name"]: item for item in directory.list_sources(db, LOCAL_OWNER, "reference")["items"]}
            items = by_name()
            self.assertEqual(len(items), 5)
            author = items["@MixedCase"]
            rss = items["example.substack.com"]
            self.assertEqual(author["endpoints"][0]["locator"], "https://x.com/mixedcase")
            self.assertEqual(author["endpoints"][0]["monitoring_reason"], "Macro and rates")
            self.assertEqual(author["endpoints"][0]["status"], "paused")
            self.assertEqual(items["PubMed: fixture query"]["kind"], "search")
            self.assertEqual(items["UC" + "a" * 22]["endpoints"][0]["platform"], "youtube")
            # Only directory metadata changes. Hash all other physical tables.
            tables = {k: v for k, v in registry_migration._tables(db).items() if k not in {"sources", "source_endpoints"}}
            before = registry_migration._data_digest(db, tables)
            edit = directory.EditInput(id=author["id"], revision=1, name="Macro analyst", kind="person",
                aliases=[" M. Analyst ", "m. analyst", "Macro Analyst"], categories=["Macro", "macro", "Trading"])
            directory.edit(db, LOCAL_OWNER, "reference", edit)
            author = by_name()["Macro analyst"]
            self.assertEqual(author["aliases"], ["M. Analyst"])
            self.assertEqual(author["categories"], ["Macro", "Trading"])
            directory.edit(db, LOCAL_OWNER, "reference", directory.EditInput(id=rss["id"], revision=1,
                name="Newsletter", kind="publication", aliases=["Substack"], categories=["Research", "MACRO"]))
            rss = by_name()["Newsletter"]
            merge = directory.MergeInput(target_id=author["id"], target_revision=2,
                other_id=rss["id"], other_revision=2)
            merged = directory.merge(db, LOCAL_OWNER, "reference", merge)
            self.assertEqual(len(merged["items"]), 4)
            author = by_name()["Macro analyst"]
            self.assertEqual(author["revision"], 3)
            self.assertEqual(author["aliases"], ["M. Analyst", "Newsletter", "Substack"])
            self.assertEqual(author["categories"], ["Macro", "Research", "Trading"])
            self.assertEqual({e["platform"] for e in author["endpoints"]}, {"twitter", "rss"})
            self.assertEqual(registry_migration._data_digest(db, tables), before)
            with self.assertRaises(Conflict):
                directory.merge(db, LOCAL_OWNER, "reference", merge)
            with self.assertRaises(Conflict):
                directory.edit(db, LOCAL_OWNER, "reference", edit)
            # Monitoring is independent of directory identity.
            enabled = scheduler.control(LOCAL_OWNER, x["id"], x["revision"], enabled=True)
            self.assertEqual(by_name()["Macro analyst"]["endpoints"][-1]["status"], "monitoring")
            self.assertEqual(by_name()["@Other"]["endpoints"][0]["status"], "paused")
            scheduler.control(LOCAL_OWNER, x["id"], enabled["revision"], enabled=False)
            scheduler.delete(LOCAL_OWNER, r["id"], r["revision"], r["generation"])
            self.assertEqual(by_name()["Macro analyst"]["endpoints"][0]["status"], "removed")
            scheduler.configure(LOCAL_OWNER, RSS)
            self.assertEqual(by_name()["Macro analyst"]["id"], author["id"])
            self.assertEqual(by_name()["Macro analyst"]["endpoints"][0]["status"], "paused")
            directory.separate(db, LOCAL_OWNER, "reference", directory.SeparateInput(id=author["id"], revision=3,
                platform="rss", locator=RSS.settings["endpoint"]))
            self.assertEqual(len(by_name()["Macro analyst"]["endpoints"]), 1)
            self.assertEqual(by_name()["example.substack.com"]["categories"], ["Macro", "Research", "Trading"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_config_edits_scoping_and_transfer_fence(self):
        with open_installation(self.state) as (i, db):
            scheduler = Scheduler(Library(i, db))
            x = scheduler.configure(LOCAL_OWNER, X)
            author = directory.list_sources(db, LOCAL_OWNER, "reference")["items"][0]
            # Case-only changes must retain the canonical account/source.
            changed = X.model_copy(update={"settings": {"accounts": [
                {"author_url": "https://x.com/mixedcase", "monitoring_reason": "Updated"},
                {"author_url": "https://x.com/NewAccount"},
            ]}})
            scheduler.configure(LOCAL_OWNER, changed, expected_revision=x["revision"])
            items = directory.list_sources(db, LOCAL_OWNER, "reference")["items"]
            self.assertEqual(len(items), 3)
            self.assertEqual(next(s for s in items if s["name"] == "@MixedCase")["id"], author["id"])
            self.assertEqual(next(s for s in items if s["name"] == "@MixedCase")["endpoints"][0]["monitoring_reason"], "Updated")
            self.assertEqual(next(s for s in items if s["name"] == "@Other")["endpoints"][0]["status"], "removed")
            create_collection(db, "finance", library=i.library)
            finance = local_collection_actor(db, "finance")
            scheduler.configure(finance, X.model_copy(update={"collection":"finance"}))
            other = directory.list_sources(db, finance, "finance")["items"][0]
            self.assertNotEqual(other["id"], author["id"])
            with self.assertRaises(Conflict):
                directory.merge(db, LOCAL_OWNER, "reference", directory.MergeInput(
                    target_id=author["id"], target_revision=1, other_id=other["id"], other_revision=1))
            with self.assertRaises(CoreError):
                directory.list_sources(db, Actor("capture", frozenset({"reference"}), can_save=True), "reference")
            with self.assertRaises(CoreError):
                directory.list_sources(db, LOCAL_OWNER, "finance")
            with db:
                db.execute("INSERT INTO collection_transfers VALUES ('reference','transfer','frozen','origin',NULL,'snapshot','commitment',NULL)")
            with self.assertRaises(Conflict):
                directory.edit(db, LOCAL_OWNER, "reference", directory.EditInput(id=author["id"], revision=1,
                    name="Not allowed", kind="person", aliases=[], categories=[]))

    def test_pending_connector_configuration_only_registers_when_committed(self):
        from datetime import datetime, timedelta, timezone
        with open_installation(self.state) as (i, db):
            now = datetime(2026,1,1,tzinfo=timezone.utc)
            scheduler = Scheduler(Library(i,db),clock=lambda:now)
            original = scheduler.configure(LOCAL_OWNER,X)
            # Simulate an active polling lease with no provider call. An
            # edit that changes existing inputs must wait for the checkpoint.
            with db:
                db.execute("UPDATE connector_runtime SET lease_until=? WHERE instance_id=?",
                           ((now+timedelta(minutes=5)).isoformat(),original["id"]))
            changed = X.model_copy(update={"settings":{"accounts":[
                {"author_url":"https://x.com/MixedCase","monitoring_reason":"Changed"},
                {"author_url":"https://x.com/Added"},
            ]}})
            queued = scheduler.configure(LOCAL_OWNER,changed,expected_revision=original["revision"])
            self.assertIsNotNone(queued["pending_configuration"])
            before = directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
            self.assertEqual({s["name"] for s in before},{"@MixedCase","@Other"})
            now += timedelta(minutes=6)
            self.assertTrue(scheduler._apply_pending_configuration(original["id"]))
            after = directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
            self.assertEqual({s["name"] for s in after},{"@MixedCase","@Other","@Added"})
            self.assertEqual(next(s for s in after if s["name"]=="@Other")["endpoints"][0]["status"],"removed")

    def test_v24_upgrade_seeds_without_mutating_existing_bytes(self):
        # Construct real v24 DDL, preserving the pre-upgrade scheduler bytes.
        # Scheduler configuration is generated by the ordinary v25 core then
        # copied to the pre-upgrade registry as exact existing fixture rows.
        with open_installation(self.state) as (i, db):
            scheduler = Scheduler(Library(i, db))
            for definition in (X, RSS, YT, PUBMED):
                scheduler.configure(LOCAL_OWNER, definition)
            instances = [tuple(r) for r in db.execute("SELECT * FROM connector_instances")]
            runtime = [tuple(r) for r in db.execute("SELECT * FROM connector_runtime")]
        state, notes = self.root / "old-state", self.root / "old-notes"
        v24 = (Path(__file__).parent / "fixtures" / "registry_v24.sql").read_text()
        with patch.object(installation, "SCHEMA", v24), patch.object(installation, "SCHEMA_VERSION", 24):
            initialize(state, notes)
        path = state / "registry.sqlite3"
        with sqlite3.connect(path) as db:
            db.executemany("INSERT INTO connector_instances VALUES (?,?,?,?,?,?,?,?)", instances)
            n = len(runtime[0])
            db.executemany("INSERT INTO connector_runtime VALUES (" + ",".join("?"*n) + ")", runtime)
        with sqlite3.connect(path) as db:
            tables = registry_migration._tables(db)
            digest = registry_migration._data_digest(db, tables)
        plan = registry_migration.migrate(state)
        self.assertEqual((plan["from_version"], plan["to_version"]), (24, 25))
        result = registry_migration.migrate(state, apply=True)
        with sqlite3.connect(result["backup"]) as db:
            self.assertEqual(registry_migration._data_digest(db, tables), digest)
        with open_installation(state) as (_, db):
            self.assertEqual(registry_migration._data_digest(db, tables), digest)
            items = directory.list_sources(db, LOCAL_OWNER, "reference")["items"]
            self.assertEqual(len(items), 5)
            self.assertEqual(next(s for s in items if s["name"] == "@MixedCase")["endpoints"][0]["monitoring_reason"], "Macro and rates")
        self.assertEqual(registry_migration.migrate(state)["status"], "up_to_date")
