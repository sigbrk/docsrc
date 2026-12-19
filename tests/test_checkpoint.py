"""Verified periodic registry checkpoints, credential privacy, and recovery."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from docsrc.core import checkpoint
from docsrc.core.author_views import refresh
from docsrc.core.catalog import Catalog
from docsrc.core.collections import create_collection,local_collection_actor
from docsrc.core.commands import Conflict,CoreError,IntegrityError,IntakeRequest,LOCAL_OWNER
from docsrc.core.installation import initialize,open_installation
from docsrc.core.legacy_migration import migrate
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy,Artifact,DocumentMetadata,DocumentPacket,Provenance,DocumentIdentity
from docsrc.core.staging import Staging


def packet(key, text):
    return DocumentPacket(DocumentIdentity("fixture",key),
                          DocumentMetadata(key,authors=("Fixture Author",)),
                          text.encode(),(Artifact("original","source.txt","text/plain",text.encode()),),
                          "full_text",Provenance("fixture",datetime.now(timezone.utc)))


class CheckpointTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.state=self.root/"state"
        self.vault=self.root/"vault"
        self.install=initialize(self.state,self.vault)
        self.folder=self.vault/".docsrc/checkpoints"

    def cli(self,*args,state=None):
        return subprocess.run([sys.executable,"-m","docsrc","--installation",
                               str(state or self.state),*args],capture_output=True,text=True)

    def save(self,lib,key,text,collection="reference"):
        return lib.save(local_collection_actor(lib.db,collection),
                        IntakeRequest(key,collection,AdmissionPolicy.AUTO_SAVE,packet(key,text)))

    def test_wal_checkpoint_all_collections_credentials_and_restore(self):
        personal=self.vault/"Personal Notes.md"
        personal.write_text("outside collection scope")
        raw=self.vault/"reference/raw/ignored-original.bin"
        raw.parent.mkdir()
        raw.write_bytes(b"unregistered but retained raw evidence")
        cookie=self.state/"cookies"/"substack.com"/"substack.com.cookie"
        cookie.parent.parent.mkdir(mode=0o700)
        cookie.parent.mkdir(mode=0o700)
        cookie.write_text("substack.sid=checkpoint-cookie-regression")
        cookie.chmod(0o600)
        secret="secret-token-digest-for-regression"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            doc=self.save(lib,"original","searchable alpha text")
            self.save(lib,"second","searchable beta text")
            create_collection(db,"science",library=self.vault)
            sci=self.save(lib,"science","independent gamma text","science")
            refresh(lib,"reference",enable=True)
            with db:
                db.execute("INSERT INTO service_credentials VALUES (?,?,?,?,?,?,?)",
                           ("test-credential","owner","test",secret,"2024-01-01",None,None))
                # Give the catalog an explicit rowid gap; its FTS rowid join
                # must survive the sanitized checkpoint VACUUM.
                rowid=db.execute("SELECT rowid FROM library_catalog WHERE document_id=?",(doc.document_id,)).fetchone()[0]
                db.execute("UPDATE library_catalog SET rowid=500 WHERE rowid=?",(rowid,))
                db.execute("UPDATE library_keywords SET rowid=500 WHERE rowid=?",(rowid,))
            self.assertTrue((self.state/"registry.sqlite3-wal").exists())
            report=checkpoint.create(lib)
            self.assertEqual(report["collections"],["reference","science"])
            self.assertEqual(report["documents"],3)
            self.assertTrue(report["restore_ready"])
            self.assertEqual(db.execute("SELECT token_digest FROM service_credentials").fetchone()[0],secret)
            self.assertEqual(len(Catalog(lib).search(LOCAL_OWNER,query="alpha")["items"]),1)
            # Periodic checkpoint updates the same two Git paths.
            self.save(lib,"third","later delta text")
            second=checkpoint.create(lib)
            self.assertNotEqual(report["digest"],second["digest"])
            self.assertEqual(second["documents"],4)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()),["manifest.json","registry.sqlite3"])
        self.assertNotIn(secret.encode(),(self.folder/"registry.sqlite3").read_bytes())
        with sqlite3.connect((self.folder/"registry.sqlite3").as_uri()+"?mode=ro&immutable=1",uri=True) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0],"ok")
            self.assertEqual(db.execute("SELECT count(*) FROM service_credentials").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_credentials").fetchone()[0],0)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0],"delete")
        value=json.loads((self.folder/"manifest.json").read_text())
        self.assertIn("reference/raw/ignored-original.bin",value["corpus"])
        self.assertNotIn("Personal Notes.md",value["corpus"])
        self.assertFalse(any(f["path"].startswith("cookies/") for f in value["private_files"]))
        self.assertNotIn(b"checkpoint-cookie-regression",(self.folder/"registry.sqlite3").read_bytes())
        self.assertNotIn(".docsrc/checkpoints/registry.sqlite3",value["corpus"])
        # Git-like restore into a different worktree and a fresh private state.
        copied=self.root/"restored-vault"
        shutil.copytree(self.vault,copied)
        restored=self.root/"restored-state"
        verified,_=checkpoint.verify_checkpoint(copied)
        self.assertTrue(verified["ok"])
        with self.assertRaises(Conflict):
            checkpoint.restore(copied,restored,confirm="0"*64)
        self.assertFalse(restored.exists())
        done=checkpoint.restore(copied,restored,confirm=second["digest"])
        self.assertTrue(done["restored"])
        self.assertFalse((restored/"cookies").exists())
        with open_installation(restored) as (i,db):
            self.assertEqual(i.id,self.install.id)
            self.assertEqual(i.library,copied)
            lib=Library(i,db)
            self.assertIn(b"searchable alpha text",lib.read_markdown(LOCAL_OWNER,doc.document_id))
            self.assertIn(b"independent gamma text",lib.read_markdown(local_collection_actor(db,"science"),sci.document_id,"science"))
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,query="alpha")["items"][0]["document_id"],doc.document_id)
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,query="beta")["items"][0]["metadata"]["title"],"second")
            self.assertEqual(db.execute("SELECT count(*) FROM service_credentials").fetchone()[0],0)
            self.assertTrue(refresh(lib,"reference")["enabled"])
        with self.assertRaises(Conflict):
            checkpoint.restore(copied,restored,confirm=second["digest"])
        self.assertEqual(personal.read_text(),"outside collection scope")

    def test_changed_missing_added_and_corrupt_registry_are_detected(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            doc=self.save(lib,"note","body")
            first=checkpoint.create(lib)
        note=self.vault/doc.markdown_path
        original=note.read_bytes()
        note.write_bytes(original+b"changed")
        new=self.vault/"reference/new.md"
        new.write_text("unexpected")
        verified,_=checkpoint.verify_checkpoint(self.vault)
        self.assertFalse(verified["ok"])
        self.assertIn(doc.markdown_path,verified["modified"])
        self.assertIn("reference/new.md",verified["added"])
        note.unlink()
        verified,_=checkpoint.verify_checkpoint(self.vault)
        self.assertIn(doc.markdown_path,verified["missing"])
        new.unlink()
        note.write_bytes(original)
        path=self.folder/"registry.sqlite3"
        data=path.read_bytes()
        path.write_bytes(data+b"tampered")
        with self.assertRaisesRegex(IntegrityError,"hash mismatch"):
            checkpoint.verify_checkpoint(self.vault)
        with open_installation(self.state) as (i,db):
            with self.assertRaises(Conflict):
                checkpoint.create(Library(i,db))
            self.assertEqual(Library(i,db).read_markdown(LOCAL_OWNER,doc.document_id),original)
        path.write_bytes(data)
        self.assertTrue(checkpoint.verify_checkpoint(self.vault)[0]["ok"])

    def test_private_staging_payloads_remain_outside_git_and_are_required_for_restore(self):
        text="private staged body only"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib).stage(LOCAL_OWNER,IntakeRequest("stage","reference",AdmissionPolicy.STAGE,packet("staged",text)))
            report=checkpoint.create(lib)
            self.assertGreater(report["private_payload_files"],0)
        self.assertNotIn(text.encode(),(self.folder/"registry.sqlite3").read_bytes())
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()),["manifest.json","registry.sqlite3"])
        verify,_=checkpoint.verify_checkpoint(self.vault)
        self.assertTrue(verify["ok"])
        self.assertFalse(verify["restore_ready"])
        restored=self.root/"restored"
        with self.assertRaises(Conflict):
            checkpoint.restore(self.vault,restored,confirm=report["digest"])
        self.assertFalse(restored.exists())
        backup=self.root/"private-backup"
        shutil.copytree(self.state/"staging",backup/"staging")
        verify,_=checkpoint.verify_checkpoint(self.vault,private_state=backup)
        self.assertTrue(verify["restore_ready"])
        done=checkpoint.restore(self.vault,restored,confirm=report["digest"],private_state=backup)
        self.assertTrue(done["restored"])
        with open_installation(restored) as (i,db):
            shown=Staging(Library(i,db)).show(LOCAL_OWNER,stage.candidate_id)
            self.assertEqual(shown["outputs"][0]["preview"],text)
        blob=next(p for p in (backup/"staging").rglob("*") if p.is_file())
        blob.write_bytes(b"invalid")
        with self.assertRaises(IntegrityError):
            checkpoint.verify_checkpoint(self.vault,private_state=backup)

    def test_private_collection_settings_are_verified_and_restored_without_staging(self):
        from docsrc.core.author_aliases import _save_rules, load_rules, rule_path
        from docsrc.core.staging import overflow_policy_path
        rules={"synthetic private display name":{"handle":"fixture","display":"Fixture (@fixture)"}}
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=11,max_bytes=1024,overflow="reject")
            _save_rules(i.state,"reference",rules)
            report=checkpoint.create(lib)
            self.assertEqual(report["private_payload_files"],2)
            self.assertEqual(report["private_payload_directories"],0)
        self.assertNotIn(b"synthetic private display name",(self.folder/"manifest.json").read_bytes())
        verified,manifest=checkpoint.verify_checkpoint(self.vault)
        self.assertTrue(verified["ok"])
        self.assertFalse(verified["restore_ready"])
        self.assertEqual({f["path"] for f in manifest["private_files"]},
                         {"author-aliases-reference.json","staging-overflow-reference.json"})
        restored=self.root/"restored-settings"
        with self.assertRaises(Conflict):
            checkpoint.restore(self.vault,restored,confirm=report["digest"])
        backup=self.root/"settings-backup"
        backup.mkdir()
        for source in (rule_path(self.state,"reference"),overflow_policy_path(self.state,"reference")):
            shutil.copy2(source,backup/source.name)
        self.assertTrue(checkpoint.verify_checkpoint(self.vault,private_state=backup)[0]["restore_ready"])
        checkpoint.restore(self.vault,restored,confirm=report["digest"],private_state=backup)
        with open_installation(restored) as (i,db):
            self.assertEqual(load_rules(i.state,"reference"),rules)
            capacity=Staging(Library(i,db)).capacity(LOCAL_OWNER)
            self.assertEqual(capacity["overflow_policy"],"reject")
            self.assertEqual(capacity["max_items"],11)
        overflow_policy_path(backup,"reference").write_text('"oldest-first"')
        with self.assertRaises(IntegrityError):
            checkpoint.verify_checkpoint(self.vault,private_state=backup)

    def test_adopted_legacy_vault_checkpoint_without_modifying_reference(self):
        # A fresh registry bound to an existing legacy tree must not be
        # backed up as though it had already adopted that tree.
        rel="reference/documents/legacy.md"
        path=self.vault/rel
        path.parent.mkdir()
        note=b"---\ntitle: Old document\n---\n\nExact legacy body.\n"
        path.write_bytes(note)
        source=self.vault/"reference/.ingest/index.sqlite"
        source.parent.mkdir()
        with sqlite3.connect(source) as db:
            db.executescript((Path(__file__).parent/"fixtures/legacy-ingest-schema.sql").read_text())
        from docsrc.core.corpus_audit import snapshot,compare
        before=snapshot(self.vault)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with self.assertRaises(Conflict):
                checkpoint.create(lib)
            plan=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault,in_place=True)
            self.assertTrue(plan["can_apply"],plan["issues"])
            result=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault,in_place=True,apply=True,confirm=plan["digest"])
            self.assertTrue(result["migration_complete"])
            report=checkpoint.create(lib)
            self.assertTrue(report["restore_ready"])
        self.assertTrue(compare(before,snapshot(self.vault))["ok"])
        self.assertTrue(json.loads((self.folder/"manifest.json").read_text())["legacy_adopted"])
        restored=self.root/"restored"
        checkpoint.restore(self.vault,restored,confirm=report["digest"])
        with open_installation(restored) as (i,db):
            lib=Library(i,db)
            from docsrc.core.installation import require_migration_ready
            require_migration_ready(i)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,result["imported"][0]["document_id"]),note)

    def test_cli_verification_and_offline_writer_fence(self):
        with open_installation(self.state) as (i,db):
            self.save(Library(i,db),"one","one body")
            locked=self.cli("backup")
            self.assertNotEqual(locked.returncode,0)
            self.assertIn("stop this installation's service",locked.stderr)
        run=self.cli("backup")
        self.assertEqual(run.returncode,0,run.stderr)
        created=json.loads(run.stdout)
        missing=self.root/"no-installation"
        run=self.cli("backup","verify","--vault",str(self.vault),state=missing)
        self.assertEqual(run.returncode,0,run.stderr)
        self.assertFalse(missing.exists())
        run=self.cli("backup","restore","--vault",str(self.vault),"--confirm",created["digest"],state=missing)
        self.assertEqual(run.returncode,0,run.stderr)
        self.assertTrue(missing.exists())
