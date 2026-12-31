"""Upgrade real historical DDL, never a database with a forged user_version."""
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
from docsrc.core.schema import SCHEMA_VERSION

V13 = (Path(__file__).parent / "fixtures" / "registry_v13.sql").read_text()
V15 = (Path(__file__).parent / "fixtures" / "registry_v15.sql").read_text()
V16 = (Path(__file__).parent / "fixtures" / "registry_v16.sql").read_text()
V17 = (Path(__file__).parent / "fixtures" / "registry_v17.sql").read_text()
V18 = (Path(__file__).parent / "fixtures" / "registry_v18.sql").read_text()
V19 = (Path(__file__).parent / "fixtures" / "registry_v19.sql").read_text()
V20 = (Path(__file__).parent / "fixtures" / "registry_v20.sql").read_text()
V21 = (Path(__file__).parent / "fixtures" / "registry_v21.sql").read_text()
V22 = (Path(__file__).parent / "fixtures" / "registry_v22.sql").read_text()
V23 = (Path(__file__).parent / "fixtures" / "registry_v23.sql").read_text()
NOW = "2026-01-01T00:00:00+00:00"


def schema_v43(db):
    db.execute("DROP TRIGGER document_references_discard")
    db.execute("DROP TRIGGER document_references_delete")
    db.execute("DROP TABLE document_references")


def schema_v42(db):
    schema_v43(db)
    db.execute("DROP TABLE consumer_source_opt_out")


def schema_v41(db):
    schema_v42(db)
    db.execute("DROP TRIGGER source_revision_time")
    db.execute("DROP TABLE source_modifications")


def schema_v40(db):
    schema_v41(db)
    db.execute("DROP TABLE inbox_classification_items")
    db.execute("DROP TABLE inbox_classification_runs")


def schema_v39(db):
    schema_v40(db)
    for index in migration.CANDIDATE_INDEXES:
        db.execute("DROP INDEX "+index)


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

    def test_v33_upgrade_preserves_capture_link_event_and_ack(self):
        from docsrc.core import delivery
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.library import Library
        from docsrc.server.capture import submit
        from test_delivery import ack
        from test_service import envelope

        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            sub=delivery.create_subscription(lib,LOCAL_OWNER,"reference","test","from_now")["id"]
            receipt=submit(lib,LOCAL_OWNER,json.dumps(envelope("Existing approved forward",handling="forward")).encode())
            lease=delivery.pull(lib,sub)
            confirmation=ack(lib,sub,lease,id="a"*32)
            with db:
                db.execute("""INSERT INTO sources(id,collection,name,kind,aliases,categories,monitoring_reason,revision)
                              VALUES ('fixture','reference','Existing source','person','[]','[]','Private reason',7)""")
                self.connector_batches_v33(db)
                db.execute("ALTER TABLE sources DROP COLUMN research_priority")
                db.execute("PRAGMA user_version=33")
            tables={name:columns for name,columns in migration._tables(db).items() if name!="sources"}
            preserved=migration._data_digest(db,tables)
        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (i,db):
            self.assertEqual(migration._data_digest(db,tables),preserved)
            self.assertEqual(tuple(db.execute("SELECT id,monitoring_reason,revision,research_priority FROM sources").fetchone()),
                             ("fixture","Private reason",7,"standard"))
            self.assertEqual(db.execute("SELECT delivery_event_id FROM capture_requests").fetchone()[0],lease["event"]["id"])
            self.assertEqual(receipt["items"][0]["source_version_id"].replace("-",""),lease["event"]["version_id"])
            self.assertEqual(ack(Library(i,db),sub,lease,id="a"*32),confirmation)

    def test_service_reports_schema_mismatch_without_private_paths(self):
        for version, guidance in ((13, "doc migrate --apply"), (SCHEMA_VERSION + 1, "Update the service executable")):
            with sqlite3.connect(self.path) as db:
                db.execute(f"PRAGMA user_version={version}")
            db.close()
            with patch("dardatech_platform.service_logging.configure_service_logging"), \
                    self.assertLogs("docsrc.server", level="ERROR") as logs:
                code, _, _ = self.cli("serve")
            self.assertEqual(code, 1)
            message = logs.output[-1]
            self.assertIn(f"version {version} (expected {SCHEMA_VERSION})", message)
            self.assertIn(guidance, message)
            self.assertNotIn(str(self.state), message)
            self.assertNotIn("listener", message)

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
        code, out, err = self.cli("migrate", "--apply")
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["status"], "migrated")
        self.assertEqual(self.version(), SCHEMA_VERSION)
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
        unaffected={k:v for k,v in tables.items() if k not in migration.DELIVERY_RESHAPED}
        retained=migration._data_digest(db,unaffected)
        plan = migration.migrate(self.state)
        result = migration.migrate(self.state, apply=True)
        backup = Path(result["backup"])
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup.parent.stat().st_mode & 0o777, 0o700)
        with sqlite3.connect(backup) as copy:
            self.assertEqual(copy.execute("PRAGMA user_version").fetchone()[0], 13)
            self.assertEqual(migration._data_digest(copy, tables), before)
        db.close()
        with open_installation(self.state) as (current, upgraded):
            self.assertEqual(current.id, self.original.id)
            self.assertEqual(migration._data_digest(upgraded, unaffected, renamed=True), retained)
            self.assertEqual(upgraded.execute("SELECT filter FROM consumer_subscriptions WHERE id='sub'").fetchone()[0], "archived")
            self.assertEqual(upgraded.execute("SELECT title FROM library_keywords WHERE library_keywords MATCH 'corpus'").fetchone()[0], "Fixture")
            self.assertEqual(upgraded.execute("SELECT count(*) FROM semantic_classifications").fetchone()[0], 0)
            self.assertEqual(upgraded.execute("SELECT ack_id FROM consumer_deliveries").fetchone()[0], "ack")
            with upgraded:
                upgraded.execute("INSERT INTO service_credentials VALUES ('reader','reader','reader','token3',?,NULL,'reference')",(NOW,))
        self.assertEqual(note.read_bytes(), body)
        self.assertEqual(self.original.marker.read_bytes(), marker_before)

    def test_apply_revalidates_current_state_and_writer_lock(self):
        plan = migration.migrate(self.state)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO path_tag_vocabulary VALUES ('reference','changed')")
        with writer_lock(self.state):
            with self.assertRaisesRegex(Conflict, "stop the installation service"):
                migration.migrate(self.state, apply=True)
        result = migration.migrate(self.state, apply=True)
        self.assertNotEqual(result["plan_digest"], plan["plan_digest"])
        self.assertEqual(self.version(), SCHEMA_VERSION)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT tag FROM path_tag_vocabulary WHERE collection='reference'").fetchone()[0], "changed")

    def test_unsupported_schema_and_version_fail_closed(self):
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE unexpected (id TEXT)")
        with self.assertRaisesRegex(IntegrityError, "schema does not match"):
            migration.migrate(self.state)
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE unexpected")
            db.execute("PRAGMA user_version=14")
        with self.assertRaisesRegex(CoreError, "supported versions:"):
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
                migration.migrate(self.state, apply=True)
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

    def test_v15_upgrade_preserves_projection_rows(self):
        state, vault = self.root / "v15-state", self.root / "v15-library"
        with patch.object(installation, "SCHEMA", V15), patch.object(installation, "SCHEMA_VERSION", 15):
            initialize(state, vault)
        path = state / "registry.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("INSERT INTO sources(id,collection,namespace,external_id) VALUES ('s','reference','tweet_status','42')")
            db.execute("INSERT INTO versions VALUES ('v','s','fp','{}','{}',?,'tweet')", (NOW,))
            db.execute("UPDATE sources SET current_version_id='v' WHERE id='s'")
            db.execute("INSERT INTO semantic_taxonomies VALUES ('reference',1)")
            db.execute("""INSERT INTO semantic_jobs(collection,id,taxonomy_revision,model,state,created_at,finished_at)
                          VALUES ('reference','job',1,'fixture','succeeded',?,?)""",(NOW,NOW))
            db.execute("INSERT INTO semantic_note_projections VALUES ('reference','s','v','reference/note.md','digest',10,1,'job')")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE semantic_note_projections SET job_id=NULL,taxonomy_revision=NULL")
        with sqlite3.connect(path) as db:
            tables=migration._tables(db)
            before = migration._data_digest(db,tables)
        plan=migration.migrate(state)
        self.assertEqual(plan["from_version"],15)
        result=migration.migrate(state,apply=True)
        self.assertEqual(result["to_version"],SCHEMA_VERSION)
        self.assertIn("registry-v15-backup-",result["backup"])
        with open_installation(state) as (_,db):
            self.assertEqual(migration._data_digest(db,tables,renamed=True),before)
            self.assertEqual(tuple(db.execute("SELECT taxonomy_revision,job_id FROM semantic_note_projections").fetchone()),(1,"job"))
            with db:
                db.execute("UPDATE semantic_note_projections SET taxonomy_revision=NULL,job_id=NULL")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE semantic_note_projections SET taxonomy_revision=1")

    def test_v16_upgrade_preserves_pending_review_rows_and_memberships(self):
        state,vault=self.root/"v16-state",self.root/"v16-library"
        with patch.object(installation,"SCHEMA",V16),patch.object(installation,"SCHEMA_VERSION",16):
            initialize(state,vault)
        with sqlite3.connect(state/"registry.sqlite3") as db:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("INSERT INTO sources(id,collection,namespace,external_id) VALUES ('s','reference','test','fixture')")
                db.execute("INSERT INTO versions VALUES ('v','s','fp','{}','partial',?,'document')",(NOW,))
                db.execute("UPDATE sources SET current_version_id='v' WHERE id='s'")
                db.execute("INSERT INTO semantic_taxonomies VALUES ('reference',1)")
                db.execute("INSERT INTO semantic_topics VALUES ('reference','topic','topic','Topic','Description','[]')")
                db.execute("""INSERT INTO semantic_jobs(collection,id,taxonomy_revision,model,state,created_at,finished_at)
                    VALUES ('reference','job',1,'fixture','succeeded',?,?)""",(NOW,NOW))
                db.execute("INSERT INTO semantic_classifications VALUES ('reference','s','v','job','Existing summary')")
                db.execute("INSERT INTO semantic_review_documents(rowid,collection,source_id,mode) VALUES (19,'reference','s','review-all')")
                db.execute("INSERT INTO semantic_pending_assignments(rowid,collection,source_id,topic_id) VALUES (23,'reference','s','topic')")
            tables=migration._tables(db)
            before=migration._data_digest(db,tables)
        plan=migration.migrate(state)
        self.assertEqual(plan["from_version"],16)
        migration.migrate(state,apply=True)
        with open_installation(state) as (_,db):
            self.assertEqual(migration._data_digest(db,tables,renamed=True),before)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_reindex_results").fetchone()[0],0)

    def test_v17_upgrade_preserves_rows_without_enabling_classifier(self):
        state,vault=self.root/"v17-state",self.root/"v17-library"
        with patch.object(installation,"SCHEMA",V17),patch.object(installation,"SCHEMA_VERSION",17):
            initialize(state,vault)
        with sqlite3.connect(state/"registry.sqlite3") as db:
            tables=migration._tables(db)
            before=migration._data_digest(db,tables)
        plan=migration.migrate(state)
        self.assertEqual(plan["from_version"],17)
        migration.migrate(state,apply=True)
        with open_installation(state) as (_,db):
            self.assertEqual(migration._data_digest(db,tables,renamed=True),before)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_settings").fetchone()[0],0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_v18_upgrade_preserves_existing_delivery(self):
        state,vault=self.root/"v18-state",self.root/"v18-library"
        with patch.object(installation,"SCHEMA",V18),patch.object(installation,"SCHEMA_VERSION",18):
            old=initialize(state,vault)
        with sqlite3.connect(state/"registry.sqlite3") as db:
            with db:
                db.execute("INSERT INTO consumer_subscriptions VALUES ('sub','reference','reader','paused','current','version-artifacts/v1',1,?)",(NOW,))
                db.execute("INSERT INTO delivery_events VALUES ('event','reference',1,?,'s','v',NULL,'accepted',NULL,'manifest','digest',?)",(old.id,NOW))
                db.execute("INSERT INTO consumer_deliveries VALUES ('reference','sub','event','acked',1,?,NULL,NULL,'ack',?,'lease')",(NOW,NOW))
            tables={k:v for k,v in migration._tables(db).items() if k not in migration.DELIVERY_RESHAPED}
            before=migration._data_digest(db,tables)
        plan=migration.migrate(state)
        self.assertEqual(plan["from_version"],18)
        migration.migrate(state,apply=True)
        with open_installation(state) as (_,db):
            self.assertEqual(migration._data_digest(db,tables,renamed=True),before)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            self.assertEqual(db.execute("SELECT filter FROM consumer_subscriptions").fetchone()[0],"archived")
            self.assertEqual(db.execute("SELECT variant FROM delivery_ext_offers").fetchone()[0],"archive")

    def test_v19_upgrade_unifies_filters_and_preserves_private_offers(self):
        state,vault=self.root/"v19-state",self.root/"v19-library"
        with patch.object(installation,"SCHEMA",V19),patch.object(installation,"SCHEMA_VERSION",19):
            old=initialize(state,vault)
        with sqlite3.connect(state/"registry.sqlite3") as db:
            with db:
                db.execute("INSERT INTO consumer_subscriptions VALUES ('sub','reference','reader','paused','current','version-artifacts/v1',1,?)",(NOW,))
                db.execute("INSERT INTO consumer_subscriptions VALUES ('extended','reference','finance','active','from_now','version-artifacts/v1',2,?)",(NOW,))
                db.execute("INSERT INTO delivery_ext_subscriptions VALUES ('reference','extended','relevant',3600,NULL)")
                db.execute("INSERT INTO delivery_events VALUES ('event','reference',1,?,'s','v',NULL,'accepted',NULL,'manifest','digest',?)",(old.id,NOW))
                db.execute("INSERT INTO consumer_deliveries VALUES ('reference','sub','event','acked',1,?,NULL,NULL,'ack',?,'lease')",(NOW,NOW))
                db.execute("INSERT INTO consumer_deliveries VALUES ('reference','extended','event','pending',0,?,NULL,NULL,NULL,NULL,NULL)",(NOW,))
                db.execute("INSERT INTO delivery_ext_offers VALUES ('reference','extended','event','transient',?,'queue_age',NULL)",(NOW,))
            before=migration._delivery_projection(db,19)
        plan=migration.migrate(state)
        self.assertEqual(plan["from_version"],19)
        migration.migrate(state,apply=True)
        with open_installation(state) as (_,db):
            self.assertEqual(migration._delivery_projection(db,20),before)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='delivery_ext_subscriptions'").fetchone())
            self.assertEqual(db.execute("SELECT ack_id FROM consumer_deliveries WHERE subscription_id='sub'").fetchone()[0],"ack")

    def test_v20_adds_rejection_excerpts_without_rewriting_existing_rows(self):
        state,vault=self.root/"v20-state",self.root/"v20-library"
        with patch.object(installation,"SCHEMA",V20),patch.object(installation,"SCHEMA_VERSION",20):
            initialize(state,vault)
        with sqlite3.connect(state/"registry.sqlite3") as db:
            tables=migration._tables(db)
            before=migration._data_digest(db,tables)
        result=migration.migrate(state,apply=True)
        self.assertEqual((result["from_version"],result["to_version"]),(20,SCHEMA_VERSION))
        with open_installation(state) as (_,db):
            self.assertEqual(migration._data_digest(db,tables,renamed=True),before)
            self.assertEqual(db.execute("SELECT count(*) FROM stage_rejected_examples").fetchone()[0],0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_v21_adds_only_expiring_audit_objects(self):
        state,vault=self.root/"v21-state",self.root/"v21-library"
        with patch.object(installation,"SCHEMA",V21),patch.object(installation,"SCHEMA_VERSION",21):
            initialize(state,vault)
        with sqlite3.connect(state/"registry.sqlite3") as db:
            db.execute("INSERT INTO admission_settings VALUES ('reference',1,'{}')")
            tables=migration._tables(db)
            before=migration._data_digest(db,tables)
        result=migration.migrate(state,apply=True)
        self.assertEqual((result["from_version"],result["to_version"]),(21,SCHEMA_VERSION))
        with open_installation(state) as (_,db):
            self.assertEqual(migration._data_digest(db,tables,renamed=True),before)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0],0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_v21_migration_requeues_only_unacknowledged_leases(self):
        state,vault=self.root/"leased-state",self.root/"leased-library"
        with patch.object(installation,"SCHEMA",V21),patch.object(installation,"SCHEMA_VERSION",21):
            installed=initialize(state,vault)
        path=state/"registry.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO consumer_subscriptions VALUES ('sub','reference','reader','active','current',7,?,'relevant',7200,NULL)",(NOW,))
            db.execute("INSERT INTO consumer_credentials VALUES ('sub','digest',?)",(NOW,))
            for sequence,event in enumerate(("leased","acked","pending"),1):
                db.execute("INSERT INTO delivery_events VALUES (?,'reference',?,?,'s',?,NULL,'accepted',NULL,'manifest','digest',?)",
                           (event,sequence,installed.id,event,NOW))
                db.execute("INSERT INTO delivery_ext_offers VALUES ('reference','sub',?,'archive','2026-01-02T00:00:00+00:00','queue_age',NULL)",(event,))
            db.execute("INSERT INTO consumer_deliveries VALUES ('reference','sub','leased','leased',2,?,'live-lease',?,NULL,NULL,NULL)",(NOW,NOW))
            db.execute("INSERT INTO consumer_deliveries VALUES ('reference','sub','acked','acked',1,?,NULL,NULL,'ack',?,'old-lease')",(NOW,NOW))
            db.execute("INSERT INTO consumer_deliveries VALUES ('reference','sub','pending','pending',0,?,NULL,NULL,NULL,NULL,NULL)",(NOW,))
        with sqlite3.connect(path) as db:
            tables=migration._tables(db)
            before=migration._data_digest(db,tables)
            unaffected={k:v for k,v in tables.items() if k!="consumer_deliveries"}
            retained=migration._data_digest(db,unaffected)
            deliveries=db.execute("SELECT * FROM consumer_deliveries ORDER BY event_id").fetchall()
        plan=migration.migrate(state)
        self.assertEqual(plan["leases_requeued"],1)
        with sqlite3.connect(path) as db:
            self.assertEqual(migration._data_digest(db,tables),before)
        applied=migration.migrate(state,apply=True)
        self.assertEqual(applied["leases_requeued"],1)
        with sqlite3.connect(applied["backup"]) as backup:
            self.assertEqual(migration._data_digest(backup,tables),before)
        with open_installation(state) as (_,db):
            self.assertEqual(migration._data_digest(db,unaffected,renamed=True),retained)
            migrated=[tuple(r) for r in db.execute("SELECT * FROM consumer_deliveries ORDER BY event_id")]
            expected=[tuple(list(r[:3])+["pending"]+list(r[4:6])+[None,None]+list(r[8:]))
                      if r[3]=="leased" else r for r in deliveries]
            self.assertEqual(migrated,expected)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_cli_rejects_collection_and_destination(self):
        for flag in ("--collection", "--destination"):
            code, _, err = self.cli(flag, "reference", "migrate", "--plan")
            self.assertEqual(code, 1)
            self.assertIn("installation-wide", err)
        self.assertEqual(self.version(), 13)


    def test_v23_document_rename_preserves_rows_ids_search_and_receipt_bytes(self):
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.delivery import _header
        from docsrc.core.deletion import delete
        from docsrc.core.library import Library
        from docsrc.core.models import fingerprint
        state,vault=self.root/"v23-state",self.root/"v23-library"
        with patch.object(installation,"SCHEMA",V23),patch.object(installation,"SCHEMA_VERSION",23):
            installed=initialize(state,vault)
        path=state/"registry.sqlite3"
        sid,vid="a"*32,"b"*32
        deleted="c"*32
        note=vault/"reference"/"fixture.md"
        raw=(f'---\ndocsrc_source_id: "{sid}"\ndocsrc_version_id: "{vid}"\n---\n\n'
             'Original corpus.\n').encode()
        note.write_bytes(raw)
        metadata=json.dumps({"title":"Fixture","authors":["Fixture author"],"tags":["macro"],
                             "published_at":"2026-01-01","source_url":None})
        header={"id":"d"*32,"collection":"reference","sequence":1,"origin_installation":installed.id,
                "source_id":sid,"version_id":vid,"prior_version_id":None,"kind":"accepted",
                "accepted_event_id":None,"manifest_digest":"manifest","occurred_at":NOW}
        summary=json.dumps({"source_id":deleted,"versions":1,"deleted_files":2})
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO sources(rowid,id,collection,namespace,external_id) VALUES (11,?,'reference','test','fixture')",(sid,))
            db.execute("INSERT INTO versions(rowid,id,source_id,fingerprint,metadata,coverage,accepted_at,kind) VALUES (13,?,?,?,?,'full_text',?,'document')",
                       (vid,sid,"fp",metadata,NOW))
            db.execute("UPDATE sources SET current_version_id=? WHERE id=?",(vid,sid))
            db.execute("INSERT INTO artifacts VALUES (?,'markdown','document.md','text/markdown','reference/fixture.md',?,?)",
                       (vid,hashlib.sha256(raw).hexdigest(),len(raw)))
            db.execute("INSERT INTO aliases VALUES ('reference','url','alias',?,'local-owner','verified',?)",(sid,NOW))
            db.execute("INSERT INTO library_catalog(rowid,source_id,version_id,kind,date_key,year) VALUES (23,?,?,'document','2026-01-01','2026')",(sid,vid))
            db.execute("INSERT INTO library_authors VALUES (?,'fixture author','Fixture author')",(sid,))
            db.execute("INSERT INTO library_tags VALUES (?,'macro')",(sid,))
            db.execute("INSERT INTO library_keywords(rowid,title,authors,tags,body) VALUES (23,'Fixture','Fixture author','macro','Original corpus')")
            db.execute("INSERT INTO semantic_taxonomies VALUES ('reference',1)")
            db.execute("INSERT INTO semantic_jobs(collection,id,taxonomy_revision,model,state,created_at,finished_at) VALUES ('reference','job',1,'fixture','succeeded',?,?)",(NOW,NOW))
            db.execute("INSERT INTO semantic_job_items(collection,job_id,source_id,version_id,ordinal) VALUES ('reference','job',?,?,0)",(sid,vid))
            db.execute("INSERT INTO semantic_classifications(rowid,collection,source_id,version_id,job_id,summary) VALUES (31,'reference',?,?,'job','Distinctive macro evidence')",(sid,vid))
            db.execute("INSERT INTO semantic_topics VALUES ('reference','topic','macro','Macro','Macro research','[]')")
            db.execute("INSERT INTO semantic_topic_assignments VALUES ('reference',?,'topic')",(sid,))
            db.execute("INSERT INTO delivery_events (id,collection,sequence,origin_installation,source_id,version_id,prior_version_id,kind,accepted_event_id,manifest_digest,occurred_at,event_digest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",(*header.values(),fingerprint(header)))
            db.execute("INSERT INTO consumer_subscriptions VALUES ('sub','reference','Reader','active','current',1,?,'archived',NULL,NULL)",(NOW,))
            db.execute("INSERT INTO consumer_deliveries VALUES ('reference','sub',?,'leased',2,?,'lease',?,NULL,NULL,NULL)",(header["id"],NOW,NOW))
            db.execute("INSERT INTO delivery_ext_offers VALUES ('reference','sub',?,'archive',NULL,NULL,NULL)",(header["id"],))
            db.execute("INSERT INTO suppressed_identities VALUES ('reference','tombstone',?)",(deleted,))
            db.execute("INSERT INTO deletion_operations VALUES ('done','reference',?,'digest','completed',NULL,?,?,?)",(deleted,summary,NOW,NOW))
        with sqlite3.connect(path) as db:
            tables=migration._tables(db)
            before=migration._data_digest(db,tables)
            logical={k:v for k,v in tables.items() if not k.startswith("semantic_summary_keywords_")}
            logical["semantic_summary_keywords"]=(4,0)
            logical_before=migration._data_digest(db,logical)
        plan=migration.migrate(state)
        self.assertEqual(plan["from_version"],23)
        self.assertEqual(plan["to_version"],SCHEMA_VERSION)
        self.assertEqual(plan["leases_requeued"],0)
        result=migration.migrate(state,apply=True)
        with sqlite3.connect(result["backup"]) as backup:
            self.assertEqual(migration._data_digest(backup,tables),before)
        with open_installation(state) as (i,db):
            self.assertEqual(migration._data_digest(db,logical,renamed=True),logical_before)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            self.assertEqual(migration._objects(db),migration._schemas()[1])
            self.assertEqual(tuple(db.execute("SELECT rowid,document_id FROM semantic_summary_keywords WHERE semantic_summary_keywords MATCH 'Distinctive'").fetchone()),(31,sid))
            self.assertEqual(db.execute("SELECT rowid FROM library_keywords WHERE library_keywords MATCH 'corpus'").fetchone()[0],23)
            self.assertEqual(_header(db.execute("SELECT * FROM delivery_events").fetchone()),{**header,"event_digest":fingerprint(header)})
            self.assertEqual(db.execute("SELECT summary FROM deletion_operations").fetchone()[0],summary)
            lib=Library(i,db)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,sid),raw)
            self.assertEqual(delete(lib,LOCAL_OWNER,deleted,"digest")["document_id"],deleted)
        self.assertEqual(note.read_bytes(),raw)
        self.assertEqual(migration.migrate(state)["status"],"up_to_date")

    def test_v23_rename_failure_preserves_original_registry(self):
        state,vault=self.root/"rollback-v23",self.root/"rollback-vault"
        with patch.object(installation,"SCHEMA",V23),patch.object(installation,"SCHEMA_VERSION",23):
            initialize(state,vault)
        path=state/"registry.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO sources(id,collection,namespace,external_id) VALUES (?,'reference','test','rollback')",("a"*32,))
            tables=migration._tables(db)
            before=migration._data_digest(db,tables)
            objects=migration._objects(db)
        real=migration._rename_document_registry

        def fail(db,old,target):
            real(db,old,target)
            raise sqlite3.OperationalError("synthetic rename failure")

        with patch.object(migration,"_rename_document_registry",side_effect=fail):
            with self.assertRaisesRegex(CoreError,"synthetic rename failure"):
                migration.migrate(state,apply=True)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],23)
            self.assertEqual(migration._objects(db),objects)
            self.assertEqual(migration._data_digest(db,tables),before)
        backups=list(state.glob("registry-v23-backup-*"))
        self.assertEqual(len(backups),1)
        with sqlite3.connect(backups[0]/"registry.sqlite3") as db:
            self.assertEqual(migration._data_digest(db,tables),before)

    def test_v22_recovers_exact_staged_post_types_without_changing_receipts(self):
        from datetime import datetime, timedelta, timezone
        from test_twitter_timeline import node,page
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.library import Library
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.connectors.base import ScheduleDefinition

        state,vault=self.root/"v22-state",self.root/"v22-library"
        initialize(state,vault)
        now=datetime.now(timezone.utc)
        first=node(42,date=now-timedelta(minutes=3))
        second=node(43,date=now-timedelta(minutes=2),replying_to="fixture",replying_to_status="42")
        third=node(44,date=now-timedelta(minutes=1))
        with open_installation(state) as (i,db):
            lib=Library(i,db)
            sched=Scheduler(lib,get=lambda *_:page(first,second,third),clock=lambda:now)
            sched.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            poll=sched.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(poll["error_code"],poll)
            self.assertEqual(poll["acceptance"]["by_post_type"]["reply"]["discovered"],1)
            # Reconstruct the genuine previous receipt layout and IDs.
            # Keep exact linked staging bytes for two old records; the
            # remaining receipt keeps its previously encoded native type.
            with db:
                requests=db.execute("SELECT actor,id,candidate_id FROM stage_requests ORDER BY id").fetchall()
                for row in (requests[0],requests[-1]):
                    old=row["id"]
                    new=old.replace("-post-","-").replace("-reply-","-")
                    db.execute("UPDATE stage_requests SET id=? WHERE actor=? AND id=?",(new,row["actor"],old))
                    db.execute("UPDATE admission_decisions SET request_id=? WHERE actor=? AND request_id=?",(new,row["actor"],old))
                    db.execute("UPDATE connector_items SET request_id=? WHERE request_id=?",(new,old))
            receipts=[tuple(r) for r in db.execute("SELECT instance_id,item_key,binding,request_id,admission,disposition,observed_at FROM connector_items ORDER BY rowid")]
        with sqlite3.connect(state/"registry.sqlite3") as db:
            # Build an exact legacy fixture registry (not merely a forged version).
            db.execute("PRAGMA foreign_keys=OFF")
            legacy=sqlite3.connect(":memory:")
            try:
                legacy.executescript(V22)
                legacy.execute("PRAGMA foreign_keys=OFF")
                for name,(kind,_,sql) in migration._objects(legacy).items():
                    if kind=="trigger":
                        legacy.execute(f'DROP TRIGGER "{name}"')
                for name,(kind,_,_) in migration._objects(legacy).items():
                    if kind!="table":continue
                    current=migration.RENAMED_TABLES.get(name,name)
                    if name=="connector_items":
                        rows=db.execute("SELECT rowid,instance_id,item_key,binding,request_id,admission,disposition,observed_at FROM connector_items")
                    else:
                        rows=db.execute(f'SELECT rowid,* FROM "{current}"')
                    columns=1+len(legacy.execute(f'PRAGMA table_info("{name}")').fetchall())
                    legacy.executemany(f'INSERT INTO "{name}" (rowid,'+','.join(r[1] for r in legacy.execute(f'PRAGMA table_info("{name}")'))+') VALUES ('+','.join('?'*columns)+')',
                                       (tuple(row) for row in rows))
                for name,(kind,_,sql) in migration._schemas()[0][22].items():
                    if kind=="trigger":legacy.execute(sql)
                legacy.execute("PRAGMA user_version=22")
                legacy.commit()
                legacy.backup(db)
            finally:
                legacy.close()
        report=migration.migrate(state,apply=True)
        self.assertEqual(report["x_post_types"],{"post":2,"reply":1,"unavailable":0})
        with open_installation(state) as (i,db):
            self.assertEqual([tuple(r) for r in db.execute("SELECT instance_id,item_key,binding,request_id,admission,disposition,observed_at FROM connector_items ORDER BY rowid")],receipts)
            view=Scheduler(Library(i,db),clock=lambda:now).list(LOCAL_OWNER)[0]
            self.assertEqual(view["acceptance"]["by_post_type"],{
                "post":{"accepted":0,"discovered":2},"reply":{"accepted":0,"discovered":1},"unknown":{"accepted":0,"discovered":0}})


    def test_v27_archive_upgrade_preserves_populated_live_checkpoint(self):
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.library import Library
        from test_connectors import NOW as INSTANT, FEED
        # Build a populated registry, then remove the objects introduced
        # after v27 to reconstruct its exact DDL.
        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (i,db):
            s=Scheduler(Library(i,db),get=lambda *_:FEED,clock=lambda:INSTANT)
            item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",initial_mode="available",
                settings={"endpoint":"https://example.org/feed"}))
            self.assertIsNone(s.poll(LOCAL_OWNER,item["id"])["error_code"])
        with sqlite3.connect(self.path) as db:
            with db:
                self.remove_waiting_tables(db)
                db.execute("DROP TABLE collection_storage")
                db.execute("DROP TABLE collection_names")
                db.execute("DROP INDEX connector_archives_due")
                db.execute("DROP TABLE connector_archives")
                db.execute("DROP TABLE archive_provider_quota")
                db.execute("PRAGMA user_version=27")
            self.assertEqual(migration._objects(db),migration._schemas()[0][27])
            tables=migration._tables(db)
            tables.pop("sources")  # v34 adds a column; tested separately in the v33 upgrade.
            before=migration._data_digest(db,tables)
        result=migration.migrate(self.state,apply=True)
        self.assertEqual((result["from_version"],result["to_version"]),(27,SCHEMA_VERSION))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(migration._data_digest(db,tables),before)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_archives").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM archive_provider_quota").fetchone()[0],0)


    def test_v28_name_upgrade_keeps_populated_registry_and_vault(self):
        migration.migrate(self.state, apply=True)
        source = self.root / "note.md"
        source.write_text("# Existing note\n\nSaved before the name upgrade.\n")
        code, _, error = self.cli("add", str(source))
        self.assertEqual(code, 0, error)
        files_before = {p: p.read_bytes() for p in self.library.rglob("*") if p.is_file()}
        with sqlite3.connect(self.path) as db:
            self.remove_waiting_tables(db)
            db.execute("DROP TABLE collection_storage")
            db.execute("DROP TABLE collection_names")
            db.execute("PRAGMA user_version=28")
            self.assertEqual(migration._objects(db), migration._schemas()[0][28])
            tables = migration._tables(db)
            digest = migration._data_digest(db, tables)
        result = migration.migrate(self.state, apply=True)
        self.assertEqual((result["from_version"], result["to_version"]), (28, SCHEMA_VERSION))
        with open_installation(self.state) as (_, db):
            self.assertEqual(migration._data_digest(db, tables), digest)
            self.assertFalse(db.execute("SELECT 1 FROM collection_names").fetchone())
        code, output, error = self.cli("collections", "rename", "Research Archive")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output), {"id": "reference", "display_name": "Research Archive", "revision": 1})
        self.assertEqual({p: p.read_bytes() for p in self.library.rglob("*") if p.is_file()}, files_before)

    def test_v29_storage_key_upgrade_keeps_existing_names_and_paths(self):
        migration.migrate(self.state, apply=True)
        code, _, error = self.cli("collections", "rename", "Research Archive")
        self.assertEqual(code, 0, error)
        with sqlite3.connect(self.path) as db:
            self.remove_waiting_tables(db)
            db.execute("DROP TABLE collection_storage")
            db.execute("PRAGMA user_version=29")
            self.assertEqual(migration._objects(db), migration._schemas()[0][29])
            tables = migration._tables(db)
            digest = migration._data_digest(db, tables)
        result = migration.migrate(self.state, apply=True)
        self.assertEqual((result["from_version"], result["to_version"]), (29, SCHEMA_VERSION))
        with open_installation(self.state) as (_, db):
            from docsrc.core.collections import storage_keys
            self.assertEqual(migration._data_digest(db, tables), digest)
            self.assertEqual(storage_keys(db), {"reference": "reference"})
        self.assertTrue((self.library / "reference").is_dir())

    def test_v33_ready_page_survives_upgrade_and_resumes_without_refetch(self):
        self.check_ready_upgrade(33)

    def test_main_v34_ready_page_and_priority_survive_upgrade(self):
        self.check_ready_upgrade(34)

    def test_polling_v34_ready_page_survives_priority_upgrade(self):
        self.check_ready_upgrade(34,polling=True)

    def test_v35_adds_a_library_byline_table_without_touching_sources(self):
        from docsrc.core.source_directory import _new_source
        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (_, db), db:
            _new_source(db, "reference", "Fixture source", "person")
            before = [tuple(row) for row in db.execute("SELECT * FROM sources")]
            schema_v39(db)
            db.execute("DROP TRIGGER IF EXISTS capture_seen_suppress")
            db.execute("DROP TABLE IF EXISTS capture_seen")
            db.execute("DROP TABLE endpoint_profiles")
            db.execute("DROP TABLE capture_archive_forwards")
            db.execute("DROP TABLE source_library_bylines")
            db.execute("PRAGMA user_version=35")
        report = migration.migrate(self.state,apply=True)
        self.assertEqual((report["from_version"], report["to_version"]), (35, SCHEMA_VERSION))
        with open_installation(self.state) as (_, db):
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM sources")], before)
            self.assertEqual(db.execute("SELECT count(*) FROM source_library_bylines").fetchone()[0], 0)

    def test_v43_indexes_links_without_fetching_or_editing_notes(self):
        from docsrc.core.commands import LOCAL_OWNER, IntakeRequest
        from docsrc.core.library import Library
        from docsrc.core.models import AdmissionPolicy
        from docsrc.acquisition.firefox_tweet import SuppliedTweet
        from docsrc.acquisition.tweet import tweet
        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            url="https://example.org/article"
            post=SuppliedTweet(status_id="41",handle="writer",privacy="protected",attachments=[],
                published_at="2026-01-01T00:00:00Z",text="See "+url)
            packet=tweet("https://x.com/writer/status/41",supplied=post,include_thread=False)
            saved=lib.save(LOCAL_OWNER,IntakeRequest("tweet","reference",AdmissionPolicy.AUTO_SAVE,packet))
            before=lib.read_markdown(LOCAL_OWNER,saved.document_id)
            with db:
                schema_v43(db)
                db.execute("PRAGMA user_version=43")
        with patch("docsrc.acquisition.web.fetch") as fetch:
            migration.migrate(self.state,apply=True)
            fetch.assert_not_called()
        with open_installation(self.state) as (i,db):
            self.assertEqual(Library(i,db).read_markdown(LOCAL_OWNER,saved.document_id),before)
            self.assertEqual(tuple(db.execute("SELECT source_key,locator FROM document_references").fetchone()),("41",url))

    def test_v42_existing_subscription_shares_metadata_without_rewriting_queue(self):
        from docsrc.core import delivery
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.library import Library
        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (i,db):
            feed=delivery.create_subscription(Library(i,db),LOCAL_OWNER,"reference","desk","from_now")
            with db:
                schema_v42(db)
                db.execute("PRAGMA user_version=42")
            tables=migration._tables(db)
            before=migration._data_digest(db,tables)
        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (i,db):
            self.assertEqual(migration._data_digest(db,tables),before)
            self.assertEqual(delivery.list_subscriptions(Library(i,db),LOCAL_OWNER,"reference"),[feed])
            self.assertTrue(feed["share_source_metadata"])

    def test_v41_source_time_unknown_until_edit(self):
        from docsrc.core.source_directory import consumer_directory
        migration.migrate(self.state,apply=True)
        with sqlite3.connect(self.path) as db:
            schema_v41(db)
            db.execute("PRAGMA user_version=41")
            db.execute("""INSERT INTO sources(id,collection,name,kind,aliases,categories,revision)
                          VALUES ('fixture','reference','Existing','person','[]','[]',4)""")
        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (_,db):
            self.assertIsNone(consumer_directory(db,"reference")["fixture"]["modified_at"])
            with db:
                db.execute("UPDATE sources SET revision=revision+1 WHERE id='fixture'")
            self.assertIsNotNone(consumer_directory(db,"reference")["fixture"]["modified_at"])

    def test_v40_adds_empty_inbox_history_without_changing_existing_records(self):
        migration.migrate(self.state, apply=True)
        with sqlite3.connect(self.path) as db:
            schema_v40(db)
            db.execute("PRAGMA user_version=40")
            tables=migration._tables(db)
            preserved=migration._data_digest(db,tables)
        plan=migration.migrate(self.state,apply=False)
        self.assertEqual((plan["from_version"],plan["to_version"]),(40,SCHEMA_VERSION))
        self.assertEqual(migration.migrate(self.state,apply=True)["plan_digest"],plan["plan_digest"])
        with open_installation(self.state) as (_,db):
            self.assertEqual(migration._data_digest(db,tables),preserved)
            self.assertEqual(db.execute("SELECT count(*) FROM inbox_classification_runs").fetchone()[0],0)

    def test_v39_indexes_without_replaying_history(self):
        migration.migrate(self.state, apply=True)
        with sqlite3.connect(self.path) as db:
            schema_v39(db)
            db.execute("PRAGMA user_version=39")
        with patch.object(migration, "_backfill_seen", side_effect=AssertionError):
            self.assertEqual(migration.migrate(self.state, apply=True)["from_version"], 39)
        with open_installation(self.state) as (_, db):
            for index in migration.CANDIDATE_INDEXES:
                self.assertEqual(db.execute("PRAGMA index_info("+index+")").fetchone()[2], "candidate_id")

    def test_v38_backfills_public_locators_from_staging(self):
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.library import Library
        from docsrc.core.models import AcquisitionRequest
        from docsrc.core.staging import Staging
        from docsrc.server.capture import capture_lookup
        from test_staging import command

        migration.migrate(self.state, apply=True)
        with open_installation(self.state) as (i, db):
            stage = Staging(Library(i, db))
            stage.stage(LOCAL_OWNER, command("video", AcquisitionRequest("https://youtu.be/abcdefghijk")))
            stage.stage(LOCAL_OWNER, command("article", AcquisitionRequest("https://example.org/page?utm_source=a")))
            with db:
                schema_v39(db)
                db.execute("DROP TRIGGER capture_seen_suppress")
                db.execute("DROP TABLE capture_seen")
                db.execute("PRAGMA user_version=38")
        report = migration.migrate(self.state, apply=True)
        self.assertEqual(report["from_version"], 38)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            for url in ("https://www.youtube.com/watch?v=abcdefghijk", "https://example.org/page#section"):
                result = capture_lookup(lib, LOCAL_OWNER, "reference", url)
                self.assertEqual((result["seen"], result["status"], result["saved"]), (True, "staged", False))
            self.assertFalse(capture_lookup(lib, LOCAL_OWNER, "reference", "https://example.org/page?id=2")["seen"])

    def test_v37_adds_endpoint_profiles_without_renaming_sources(self):
        migration.migrate(self.state, apply=True)
        with open_installation(self.state) as (_, db), db:
            schema_v39(db)
            db.execute("DROP TRIGGER IF EXISTS capture_seen_suppress")
            db.execute("DROP TABLE IF EXISTS capture_seen")
            db.execute("DROP TABLE endpoint_profiles")
            db.execute("PRAGMA user_version=37")
            before = list(map(tuple, db.execute("SELECT * FROM sources")))
        report = migration.migrate(self.state, apply=True)
        self.assertEqual((report["from_version"], report["to_version"]), (37, SCHEMA_VERSION))
        with open_installation(self.state) as (_, db):
            self.assertEqual(list(map(tuple, db.execute("SELECT * FROM sources"))), before)
            self.assertEqual(db.execute("SELECT count(*) FROM endpoint_profiles").fetchone()[0], 0)

    def test_v36_preserves_existing_capture_receipts(self):
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.library import Library
        from docsrc.server.capture import capture_status, submit
        from test_service import envelope

        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (i, db):
            before=submit(Library(i,db),LOCAL_OWNER,json.dumps(envelope()).encode())
            with db:
                schema_v39(db)
                db.execute("DROP TRIGGER IF EXISTS capture_seen_suppress")
                db.execute("DROP TABLE IF EXISTS capture_seen")
                db.execute("DROP TABLE endpoint_profiles")
                db.execute("DROP TABLE capture_archive_forwards")
                db.execute("PRAGMA user_version=36")
        report=migration.migrate(self.state,apply=True)
        self.assertEqual((report["from_version"],report["to_version"]),(36,SCHEMA_VERSION))
        with open_installation(self.state) as (i,db):
            self.assertEqual(capture_status(Library(i,db),LOCAL_OWNER,before["capture_id"]),before)

    def check_ready_upgrade(self,version,*,polling=False):
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.library import Library
        from docsrc.core.staging import Staging
        from test_connectors import NOW as instant,FEED
        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:FEED,clock=lambda:instant)
            cfg=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",initial_mode="available",
                settings={"feeds":[{"endpoint":"https://a.example.org/feed"},{"endpoint":"https://b.example.org/feed"}]}))
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1024*1024,overflow="reject")
            blocked=scheduler.poll(LOCAL_OWNER,cfg["id"])
            self.assertTrue(blocked["pending_batch"])
            with db:
                if not polling:
                    self.connector_batches_v33(db)
                    db.execute("UPDATE connector_runtime SET due_at=?",(blocked["authors"][0]["due_at"],))
                else:
                    schema_v39(db)
                    db.execute("DROP TRIGGER IF EXISTS capture_seen_suppress")
                    db.execute("DROP TABLE IF EXISTS capture_seen")
                    db.execute("DROP TABLE endpoint_profiles")
                    db.execute("DROP TABLE capture_archive_forwards")
                    db.execute("DROP TABLE source_library_bylines")
                if version==33 or polling:
                    db.execute("ALTER TABLE sources DROP COLUMN research_priority")
                else:
                    db.execute("UPDATE sources SET research_priority='high'")
                db.execute(f"PRAGMA user_version={version}")
            old,_=migration._schemas()
            expected={**old[35],"sources":old[33]["sources"]} if polling else old[version]
            self.assertEqual(migration._objects(db),expected)
            batch=tuple(db.execute("SELECT rowid,* FROM connector_batches").fetchone())
        report=migration.migrate(self.state,apply=True)
        self.assertEqual((report["from_version"],report["to_version"]),(version,SCHEMA_VERSION))
        with open_installation(self.state) as (i,db):
            self.assertEqual({r[0] for r in db.execute("SELECT research_priority FROM sources")},
                             {"high" if version==34 and not polling else "standard"})
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:self.fail("unexpected refetch"),clock=lambda:instant)
            self.assertEqual(tuple(db.execute("SELECT rowid,* FROM connector_batches").fetchone()),batch)
            upgraded=scheduler.list(LOCAL_OWNER)[0]
            self.assertEqual(upgraded["batch_digest"],blocked["batch_digest"])
            self.assertEqual(upgraded["due_at"],blocked["authors"][1]["due_at"])
            self.assertEqual(upgraded["authors"][0]["due_at"],blocked["authors"][0]["due_at"])
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=10,max_bytes=1024*1024)
            resumed=scheduler.poll(LOCAL_OWNER,cfg["id"])
            self.assertFalse(resumed["pending_batch"])
            self.assertEqual(resumed["intake_progress"]["settled"],2)

    @staticmethod
    def connector_batches_v33(db):
        schema_v39(db)
        db.execute("DROP TRIGGER IF EXISTS capture_seen_suppress")
        db.execute("DROP TABLE IF EXISTS capture_seen")
        db.execute("DROP TABLE IF EXISTS endpoint_profiles")
        db.execute("DROP TABLE IF EXISTS capture_archive_forwards")
        db.execute("DROP TABLE IF EXISTS source_library_bylines")
        db.execute("ALTER TABLE connector_batches RENAME TO batches_v34")
        db.execute(migration._schemas()[0][33]["connector_batches"][2])
        db.execute("INSERT INTO connector_batches SELECT * FROM batches_v34")
        db.execute("DROP TABLE batches_v34")

    @classmethod
    def capture_requests_v32(cls,db):
        cls.connector_batches_v33(db)
        db.execute("ALTER TABLE sources DROP COLUMN research_priority")
        for name in migration.CAPTURE_LOOKUP_INDEXES:
            db.execute(f"DROP INDEX {name}")
        db.execute("ALTER TABLE capture_requests RENAME TO capture_requests_v33")
        old,_=migration._schemas()
        db.execute(old[32]["capture_requests"][2])
        db.execute(old[32]["capture_forwards"][2])
        db.execute("""INSERT INTO capture_requests SELECT actor,collection,capture_id,core_id,binding,client_item_id,
            CASE WHEN handling='forward' THEN 'retain' ELSE handling END,accepted_scope,retrieval,confidence,note,rationale,received_at
            FROM capture_requests_v33""")
        db.execute("""INSERT INTO capture_forwards SELECT actor,collection,capture_id,delivery_event_id,delivery_coverage
            FROM capture_requests_v33 WHERE handling='forward'""")
        db.execute("DROP TABLE capture_requests_v33")

    @classmethod
    def remove_bookmark_forward_objects(cls,db):
        cls.capture_requests_v32(db)
        db.execute("DROP TABLE capture_forwards")
        db.execute("DROP TABLE library_bookmarks")
        db.execute("DROP INDEX consumer_deliveries_event_state")

    @classmethod
    def remove_waiting_tables(cls,db):
        cls.remove_bookmark_forward_objects(db)
        for table in ("delivery_waiting","delivery_waiting_limits","delivery_waiting_staged"):
            db.execute("DROP TABLE "+table)

    def test_v31_bookmarks_and_capture_forward_upgrade_preserves_rows(self):
        migration.migrate(self.state,apply=True)
        with sqlite3.connect(self.path) as db:
            self.remove_bookmark_forward_objects(db)
            db.execute("INSERT INTO documents(id,collection,namespace,external_id) VALUES ('saved','reference','fixture','post')")
            db.execute("PRAGMA user_version=31")
            self.assertEqual(migration._objects(db),migration._schemas()[0][31])
            tables=migration._tables(db)
            before=migration._data_digest(db,tables)
        result=migration.migrate(self.state,apply=True)
        self.assertEqual((result["from_version"],result["to_version"]),(31,SCHEMA_VERSION))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(migration._data_digest(db,tables),before)
            self.assertEqual(db.execute("SELECT count(*) FROM library_bookmarks").fetchone()[0],0)

    def test_v32_moves_capture_event_link_without_changing_delivery(self):
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.library import Library
        from docsrc.server.capture import capture_status,submit
        from test_service import envelope

        migration.migrate(self.state,apply=True)
        request=envelope("Migration forwarding evidence",handling="forward")
        with open_installation(self.state) as (installed,db):
            before=submit(Library(installed,db),LOCAL_OWNER,json.dumps(request).encode())
            pending=envelope("Unsent evidence",handling="forward")["capture_id"]
            with db:
                db.execute("""INSERT INTO capture_requests
                    (actor,collection,capture_id,core_id,binding,client_item_id,handling,accepted_scope,retrieval,confidence,received_at)
                    VALUES ('local-owner','reference',?,?,'pending-binding','1','forward','supplied_text',0,'unassessed',?)""",
                    (pending,"capture-"+pending,NOW))
        with sqlite3.connect(self.path) as db:
            self.capture_requests_v32(db)
            db.execute("PRAGMA user_version=32")
            self.assertEqual(migration._objects(db),migration._schemas()[0][32])
        report=migration.migrate(self.state,apply=True)
        self.assertEqual((report["from_version"],report["to_version"]),(32,SCHEMA_VERSION))
        self.assertIn("move delivery links into capture requests and remove the capture_forwards table",report["changes"])
        with open_installation(self.state) as (installed,db):
            lib=Library(installed,db)
            self.assertEqual(capture_status(lib,LOCAL_OWNER,request["capture_id"]),before)
            self.assertEqual(capture_status(lib,LOCAL_OWNER,pending)["items"][0]["processing_state"],"needs_reconciliation")
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='capture_forwards'").fetchone())

    def test_v30_recovers_still_retained_unoffered_approvals(self):
        from docsrc.core import delivery, transient
        from docsrc.core.collections import local_collection_actor
        from docsrc.core.library import Library
        from test_delivery import command

        migration.migrate(self.state,apply=True)
        with open_installation(self.state) as (installed,db):
            actor=local_collection_actor(db,"reference")
            library=Library(installed,db)
            first=transient.admit(library,actor,"reference",command("reference","owned","Retained").input,{})
            second=transient.admit(library,actor,"reference",command("reference","purge","Purged").input,{})
            delivery.resolve_waiting(library,actor,"reference",(second["event_id"],))
            transient.configure(library,actor,"reference",0,0,None)
            transient.maintain(library,"reference")
        with sqlite3.connect(self.path) as db:
            self.remove_waiting_tables(db)
            db.execute("UPDATE delivery_ext_transients SET settled_at=? WHERE version_id=?", (NOW,first["version_id"]))
            db.execute("PRAGMA user_version=30")
            self.assertEqual(migration._objects(db),migration._schemas()[0][30])
        report=migration.migrate(self.state,apply=True)
        self.assertEqual((report["from_version"],report["to_version"]),(30,SCHEMA_VERSION))
        with open_installation(self.state) as (installed,db):
            library=Library(installed,db)
            actor=local_collection_actor(db,"reference")
            transient.maintain(library,"reference")
            result=delivery.list_waiting(library,actor,"reference")
            self.assertEqual([row["event_id"] for row in result["items"]],[first["event_id"]])
            self.assertEqual([row[0] for row in db.execute(
                "SELECT state FROM delivery_ext_transients ORDER BY created_at")],["owned","purged"])


if __name__ == "__main__":
    unittest.main()
