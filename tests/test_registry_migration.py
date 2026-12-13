"""Upgrade real v13 DDL, not a v15 database with a forged user_version."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from docsrc.cli import main
from docsrc.core import installation, registry_migration as migration
from docsrc.core.commands import Conflict, CoreError, IntegrityError
from docsrc.core.installation import initialize, open_installation, writer_lock

V13 = (Path(__file__).parent / "fixtures" / "registry_v13.sql").read_text()
NOW = "2026-01-01T00:00:00+00:00"


class RegistryMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state, self.library = self.root / "state", self.root / "library"
        with patch.object(installation, "SCHEMA", V13), patch.object(installation, "SCHEMA_VERSION", 13):
            self.original = initialize(self.state, self.library)
        self.path = self.state / "registry.sqlite3"

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--installation", str(self.state), *args])
        return code, out.getvalue(), err.getvalue()

    def version(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("PRAGMA user_version").fetchone()[0]

    def test_cli_plan_apply_and_doctor(self):
        code, _, err = self.cli("doctor", "--deep")
        self.assertEqual(code, 1)
        self.assertIn("unsupported registry schema version", err)
        code, out, err = self.cli("migrate", "--plan")
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual(plan["status"], "planned")
        self.assertEqual(self.version(), 13)
        self.assertFalse(list(self.state.glob("registry-v13-backup-*")))
        code, out, err = self.cli("migrate", "--apply", "--confirm", plan["plan_digest"])
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["status"], "migrated")
        self.assertEqual(self.version(), 15)
        self.assertEqual(self.cli("doctor", "--deep")[0], 0)
        self.assertEqual(migration.migrate(self.state)["status"], "up_to_date")
        self.assertEqual(len(list(self.state.glob("registry-v13-backup-*"))), 1)

    def test_preserves_wal_rows_credentials_fts_delivery_and_corpus(self):
        note = self.library / "reference" / "fixture.md"
        body = b"# Fixture\n\nExisting accepted bytes.\n"
        note.write_bytes(body)
        digest = hashlib.sha256(body).hexdigest()
        marker_before = self.original.marker.read_bytes()
        # Keep the old connection open to retain committed WAL pages during
        # planning and migration. It does not hold the application writer lock.
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        with db:
            db.execute("INSERT INTO collections VALUES ('other')")
            db.execute("INSERT INTO sources(id,collection,namespace,external_id) VALUES ('s','reference','test','fixture')")
            db.execute("INSERT INTO versions VALUES ('v','s','fp','{}','{}',?,'document')", (NOW,))
            db.execute("UPDATE sources SET current_version_id='v' WHERE id='s'")
            db.execute("INSERT INTO artifacts VALUES ('v','markdown','fixture.md','text/markdown',?,?,?)",
                       ("reference/fixture.md", digest, len(body)))
            db.execute("INSERT INTO library_catalog VALUES ('s','v','document','2026-01-01',NULL,NULL,'2026')")
            db.execute("INSERT INTO library_keywords(rowid,title,authors,tags,body) VALUES "
                       "((SELECT rowid FROM library_catalog WHERE source_id='s'),'Fixture','','','original corpus')")
            db.execute("INSERT INTO service_credentials VALUES ('owner','owner','owner','token1',?,NULL,NULL)", (NOW,))
            db.execute("INSERT INTO service_credentials VALUES ('capture','capture','capture','token2',?,?,'other')", (NOW,NOW))
            db.execute("INSERT INTO delivery_events VALUES ('event','reference',1,?,'s','v',NULL,'accepted',NULL,'manifest','digest',?)",
                       (self.original.id,NOW))
            db.execute("INSERT INTO consumer_subscriptions VALUES ('sub','reference','reader','paused','current','version-artifacts/v1',1,?)",(NOW,))
            db.execute("INSERT INTO consumer_deliveries VALUES ('reference','sub','event','acked',1,?,NULL,NULL,'ack',?,'lease')",(NOW,NOW))
        self.assertTrue((self.state / "registry.sqlite3-wal").exists())
        tables = migration._tables(db)
        before = migration._data_digest(db, tables)
        plan = migration.migrate(self.state)
        result = migration.migrate(self.state, apply=True, confirm=plan["plan_digest"])
        backup = Path(result["backup"])
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup.parent.stat().st_mode & 0o777, 0o700)
        with sqlite3.connect(backup) as copy:
            self.assertEqual(copy.execute("PRAGMA user_version").fetchone()[0], 13)
            self.assertEqual(migration._data_digest(copy, tables), before)
        db.close()
        with open_installation(self.state) as (current, upgraded):
            self.assertEqual(current.id, self.original.id)
            self.assertEqual(migration._data_digest(upgraded, tables), before)
            self.assertEqual(upgraded.execute("SELECT title FROM library_keywords WHERE library_keywords MATCH 'corpus'").fetchone()[0], "Fixture")
            self.assertEqual(upgraded.execute("SELECT count(*) FROM semantic_classifications").fetchone()[0], 0)
            self.assertEqual(upgraded.execute("SELECT ack_id FROM consumer_deliveries").fetchone()[0], "ack")
            with upgraded:
                upgraded.execute("INSERT INTO service_credentials VALUES ('reader','reader','reader','token3',?,NULL,'reference')",(NOW,))
        self.assertEqual(note.read_bytes(), body)
        self.assertEqual(self.original.marker.read_bytes(), marker_before)

    def test_stale_plan_and_writer_lock(self):
        plan = migration.migrate(self.state)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO path_tag_vocabulary VALUES ('reference','changed')")
        with self.assertRaisesRegex(Conflict, "plan changed"):
            migration.migrate(self.state, apply=True, confirm=plan["plan_digest"])
        self.assertEqual(self.version(), 13)
        self.assertFalse(list(self.state.glob("registry-v13-backup-*")))
        with writer_lock(self.state):
            with self.assertRaisesRegex(Conflict, "stop the installation service"):
                migration.migrate(self.state)

    def test_unsupported_schema_and_version_fail_closed(self):
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE unexpected (id TEXT)")
        with self.assertRaisesRegex(IntegrityError, "schema does not match"):
            migration.migrate(self.state)
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE unexpected")
            db.execute("PRAGMA user_version=14")
        with self.assertRaisesRegex(CoreError, "only v13 is supported"):
            migration.migrate(self.state)
        self.assertEqual(self.version(), 14)

    def test_failure_rolls_back_ddl_and_keeps_backup(self):
        plan = migration.migrate(self.state)
        real = migration._apply_schema

        def fail(db, target):
            real(db, target)
            raise sqlite3.OperationalError("synthetic failure")

        with patch.object(migration, "_apply_schema", side_effect=fail):
            with self.assertRaisesRegex(CoreError, "synthetic failure"):
                migration.migrate(self.state, apply=True, confirm=plan["plan_digest"])
        self.assertEqual(self.version(), 13)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_schema WHERE name='semantic_topics'").fetchone()[0], 0)
        self.assertEqual(len(list(self.state.glob("registry-v13-backup-*"))), 1)
        self.assertEqual(migration.migrate(self.state)["plan_digest"], plan["plan_digest"])

    def test_unfinished_transfer_blocks_migration(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO collection_transfers VALUES ('reference','transfer','frozen',?,NULL,'snapshot','commitment',NULL)",
                       (self.original.id,))
        with self.assertRaisesRegex(Conflict, "unfinished collection transfer"):
            migration.migrate(self.state)

    def test_cli_rejects_collection_and_destination(self):
        for flag in ("--collection", "--destination"):
            code, _, err = self.cli(flag, "reference", "migrate", "--plan")
            self.assertEqual(code, 1)
            self.assertIn("installation-wide", err)
        self.assertEqual(self.version(), 13)


if __name__ == "__main__":
    unittest.main()
