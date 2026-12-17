"""Disposable real-SQLite and filesystem tests for the first vertical slice."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.commands import Actor, Conflict, CoreError, IntegrityError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, sha256


def packet(body: bytes = b"# Test\n", detail: str = "") -> DocumentPacket:
    return DocumentPacket(DocumentIdentity("fixture", "one"), DocumentMetadata("Test"),
                          body, (Artifact("original", "test.txt", "text/plain", b"original"),),
                          "full_text", Provenance("fixture", datetime.now(timezone.utc), detail))


def request(id: str, p: DocumentPacket | None = None) -> IntakeRequest:
    return IntakeRequest(id, "reference", AdmissionPolicy.AUTO_SAVE, p or packet())


class UnifiedCoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.notes = self.root / "notes"
        self.installation = initialize(self.state, self.notes)

    def test_init_binding_and_writer_lock(self) -> None:
        self.assertEqual(initialize(self.state).id, self.installation.id)
        with self.assertRaises(Conflict):
            initialize(self.state, self.root / "different")
        with self.assertRaises(Conflict):
            initialize(self.root / "other", self.notes)
        with self.assertRaises(Conflict):
            initialize(self.root / "another", self.notes / "nested")
        with open_installation(self.state):
            with self.assertRaises(Conflict):
                with open_installation(self.state):
                    self.fail("competing writer")

    def test_missing_binding_is_not_recreated_after_init(self) -> None:
        self.installation.marker.unlink()
        with self.assertRaises(IntegrityError):
            initialize(self.state)
        self.assertFalse(self.installation.marker.exists())
        with self.assertRaises(IntegrityError):
            with open_installation(self.state):
                self.fail("unbound library")

    def test_exact_save_duplicate_replay_and_scope(self) -> None:
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            saved = library.save(LOCAL_OWNER, request("first"))
            self.assertEqual(saved.status, "saved")
            self.assertEqual(library.save(LOCAL_OWNER, request("first")), saved)
            duplicate = library.save(LOCAL_OWNER, request("second"))
            self.assertEqual(duplicate.status, "duplicate")
            self.assertEqual(saved.version_id, duplicate.version_id)
            self.assertEqual(db.execute("SELECT count(*) FROM observations").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            note = library.read_markdown(LOCAL_OWNER, saved.document_id)
            self.assertEqual(sha256(note), saved.markdown_sha256)
            self.assertTrue(note.endswith(b"# Test\n"))
            original = db.execute("SELECT path FROM artifacts WHERE role='original'").fetchone()[0]
            self.assertEqual((self.notes / original).read_bytes(), b"original")
            self.assertEqual(list(i.work.iterdir()), [])
            with self.assertRaises(CoreError):
                library.list(Actor("other", frozenset()))
            with self.assertRaises(CoreError):
                library.save(Actor("readonly", frozenset({"reference"})), request("forbidden"))
            with self.assertRaises(Conflict):
                library.save(LOCAL_OWNER, request("first", packet(b"different")))
            self.assertEqual(library.save(LOCAL_OWNER, request("third", packet(b"different"))).status, "saved")
        with open_installation(self.state) as (i, db):
            self.assertEqual(Library(i, db).list(LOCAL_OWNER)[0]["document_id"], saved.document_id)

    def test_interruption_after_intent_and_partial_publish(self) -> None:
        from docsrc.core import library as implementation
        real_write = implementation.write_new
        def interrupted(path: Path, data: bytes) -> None:
            if path.name == "Test.md":
                raise OSError("simulated interruption")
            real_write(path, data)
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            with patch.object(implementation, "write_new", side_effect=interrupted):
                with self.assertRaises(OSError):
                    library.save(LOCAL_OWNER, request("recover"))
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0], 1)
            self.assertEqual(library.list(LOCAL_OWNER), [])
        status = subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(self.state), "status"],
                                capture_output=True, check=True)
        self.assertEqual(json.loads(status.stdout)["pending_saves"], 1)
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            library.recover()
            receipt = library.save(LOCAL_OWNER, request("recover"))
            self.assertEqual(receipt.status, "saved")
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0], 0)
            self.assertEqual(list(i.work.iterdir()), [])
            self.assertEqual(len(library.list(LOCAL_OWNER)), 1)

    def test_recovery_refuses_changed_published_bytes(self) -> None:
        from docsrc.core import library as implementation
        real_write = implementation.write_new

        def interrupted(path: Path, data: bytes) -> None:
            if path.name == "Test.md":
                raise OSError("simulated interruption")
            real_write(path, data)

        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            with patch.object(implementation, "write_new", side_effect=interrupted):
                with self.assertRaises(OSError):
                    library.save(LOCAL_OWNER, request("broken"))
            plan = json.loads(db.execute("SELECT plan FROM save_intents").fetchone()[0])
            original = self.notes / plan["manifest"][0]["path"]
            original.write_bytes(b"untracked edit")
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            with self.assertRaises(IntegrityError):
                library.recover()
            self.assertEqual(original.read_bytes(), b"untracked edit")
            self.assertEqual(library.list(LOCAL_OWNER), [])
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0], 1)

    def test_corruption_and_symlink_refused(self) -> None:
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            receipt = library.save(LOCAL_OWNER, request("first"))
            note = self.notes / receipt.markdown_path
            note.write_bytes(b"personal edit")
            with self.assertRaises(IntegrityError):
                library.save(LOCAL_OWNER, request("first"))
            self.assertEqual(note.read_bytes(), b"personal edit")
            note.unlink()
            outside = self.root / "outside"
            outside.write_bytes(b"external file")
            note.symlink_to(outside)
            with self.assertRaises(IntegrityError):
                library.read_markdown(LOCAL_OWNER, receipt.document_id)
            self.assertEqual(outside.read_bytes(), b"external file")

    def test_version_replacement_and_exact_history(self) -> None:
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            first = library.save(LOCAL_OWNER, request("first"))
            first_bytes = library.read_markdown(LOCAL_OWNER, first.document_id)
            second = library.save(LOCAL_OWNER, request("second", packet(b"# Revised\n")))
            self.assertEqual(first.document_id, second.document_id)
            self.assertNotEqual(first.version_id, second.version_id)
            self.assertEqual(first.markdown_path, second.markdown_path)
            self.assertTrue(library.read_markdown(LOCAL_OWNER, first.document_id).endswith(b"# Revised\n"))
            self.assertEqual(library.read_markdown(LOCAL_OWNER, first.document_id, version_id=first.version_id), first_bytes)
            replay = library.save(LOCAL_OWNER, request("first"))
            self.assertEqual(replay.version_id, first.version_id)
            self.assertEqual(replay.markdown_sha256, first.markdown_sha256)
            self.assertNotEqual(replay.markdown_path, first.markdown_path)
            self.assertEqual(library.save(LOCAL_OWNER, request("old-again")).status, "duplicate")
            self.assertEqual(library.list(LOCAL_OWNER)[0]["version_id"], second.version_id)
            versions = library.versions(LOCAL_OWNER, first.document_id)
            self.assertEqual([v["is_current"] for v in versions], [True, False])
            rows = db.execute("SELECT path FROM artifacts WHERE role='original'").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["path"], rows[1]["path"])
            self.assertEqual(db.execute("SELECT count(*) FROM replacement_cleanup").fetchone()[0], 0)
            self.assertFalse(list(self.notes.rglob(".replace-*.md")))
            self.assertEqual(list(i.work.iterdir()), [])
            self.assertEqual((self.notes / replay.markdown_path).stat().st_nlink, 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_recovery_after_displacement_and_before_publication(self) -> None:
        from docsrc.core import library as implementation
        real_write = implementation.write_new
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            first = library.save(LOCAL_OWNER, request("first"))
            first_bytes = library.read_markdown(LOCAL_OWNER, first.document_id)

            def interrupted(path: Path, data: bytes) -> None:
                if path.name == "Test.md":
                    raise OSError("simulated interruption")
                real_write(path, data)

            with patch.object(implementation, "write_new", side_effect=interrupted):
                with self.assertRaises(OSError):
                    library.save(LOCAL_OWNER, request("second", packet(b"revised")))
            self.assertFalse((self.notes / first.markdown_path).exists())
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0], 1)
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            library.recover()
            second = library.save(LOCAL_OWNER, request("second", packet(b"revised")))
            self.assertEqual(library.read_markdown(LOCAL_OWNER, first.document_id, version_id=first.version_id), first_bytes)
            self.assertTrue(library.read_markdown(LOCAL_OWNER, second.document_id).endswith(b"revised"))
            self.assertFalse(list(self.notes.rglob(".replace-*.md")))
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0], 0)

    def test_recovery_after_registration_preserves_edited_displacement(self) -> None:
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            first = library.save(LOCAL_OWNER, request("first"))
            with patch.object(library, "_cleanup", side_effect=OSError("simulated process interruption")):
                with self.assertRaises(OSError):
                    library.save(LOCAL_OWNER, request("second", packet(b"revised")))
            row = db.execute("SELECT * FROM replacement_cleanup").fetchone()
            self.assertIsNotNone(row)
            displaced = self.notes / row["path"]
            original = displaced.read_bytes()
            displaced.write_bytes(b"late external edit")
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            with self.assertRaises(IntegrityError):
                library.recover()
            self.assertEqual(displaced.read_bytes(), b"late external edit")
            self.assertEqual(len(library.versions(LOCAL_OWNER, first.document_id)), 2)
            # Simulate explicit operator reconciliation of the displaced edit.
            preserved = self.root / "preserved-edit.md"
            preserved.write_bytes(displaced.read_bytes())
            displaced.write_bytes(original)
            library.recover()
            self.assertFalse(displaced.exists())
            self.assertEqual(preserved.read_bytes(), b"late external edit")
            self.assertEqual(db.execute("SELECT count(*) FROM replacement_cleanup").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM requests WHERE operation_id IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(library.save(LOCAL_OWNER, request("second", packet(b"revised"))).status, "saved")

    def test_edited_current_blocks_replacement(self) -> None:
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            first = library.save(LOCAL_OWNER, request("first"))
            path = self.notes / first.markdown_path
            path.write_bytes(b"user edit")
            with self.assertRaises(IntegrityError):
                library.save(LOCAL_OWNER, request("second", packet(b"revised")))
            self.assertEqual(path.read_bytes(), b"user edit")
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0], 0)

    def test_alias_scope_dedup_and_cross_source_asset_sharing(self) -> None:
        from dataclasses import replace
        alias = DocumentIdentity("fixture", "alternate")
        other = DocumentIdentity("fixture", "other")
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            first = library.save(LOCAL_OWNER, request("first"))
            with self.assertRaises(CoreError):
                library.add_alias(Actor("capture", frozenset({"reference"}), True), first.document_id, alias, "evidence")
            library.add_alias(LOCAL_OWNER, first.document_id, alias, "fixture establishes equivalence")
            equivalent = library.save(LOCAL_OWNER, request("alias", replace(packet(), identity=alias)))
            self.assertEqual(equivalent.document_id, first.document_id)
            self.assertEqual(equivalent.version_id, first.version_id)
            self.assertEqual(equivalent.status, "duplicate")
            with self.assertRaises(Conflict):
                library.save(LOCAL_OWNER, request("first", replace(packet(), identity=alias)))
            self.assertEqual(db.execute("SELECT observed_external_id FROM observations WHERE request_id='alias'").fetchone()[0], "alternate")
            self.assertEqual(db.execute("SELECT count(*) FROM document_aliases").fetchone()[0], 1)
            second = library.save(LOCAL_OWNER, request("other", replace(packet(), identity=other)))
            self.assertNotEqual(second.document_id, first.document_id)
            self.assertEqual(db.execute("SELECT count(DISTINCT path) FROM artifacts WHERE role='original'").fetchone()[0], 1)
            self.assertEqual(library.read_artifact(LOCAL_OWNER, second.document_id, second.version_id, "original", "test.txt"), b"original")
            with self.assertRaises(CoreError):
                library.read_artifact(LOCAL_OWNER, second.document_id, first.version_id, "original", "test.txt")
            with self.assertRaises(Conflict):
                library.add_alias(LOCAL_OWNER, second.document_id, alias, "conflicting claim")
            with self.assertRaises(Conflict):
                library.add_alias(LOCAL_OWNER, first.document_id, other, "conflicting claim")
            with self.assertRaises(CoreError):
                library.versions(Actor("other", frozenset()), first.document_id)
            # Content deduplication cannot silently cross authorization scopes.
            with db:
                db.execute("INSERT INTO collections VALUES ('isolated')")
            isolated = Actor("isolated", frozenset({"isolated"}), True)
            library.save(isolated, IntakeRequest("first", "isolated", AdmissionPolicy.AUTO_SAVE, packet()))
            self.assertEqual(db.execute("SELECT count(DISTINCT path) FROM artifacts WHERE role='original'").fetchone()[0], 2)

    def test_corrupt_shared_asset_is_not_reused(self) -> None:
        from dataclasses import replace
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            first = library.save(LOCAL_OWNER, request("first"))
            path = self.notes / db.execute("SELECT path FROM artifacts WHERE role='original'").fetchone()[0]
            path.write_bytes(b"edited asset")
            with self.assertRaises(IntegrityError):
                library.save(LOCAL_OWNER, request("other", replace(packet(), identity=DocumentIdentity("fixture", "other"))))
            self.assertEqual(path.read_bytes(), b"edited asset")
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 1)

    def test_untracked_asset_is_not_adopted_even_if_bytes_match(self) -> None:
        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            target = self.notes / "reference" / "documents" / "raw" / (sha256(b"original") + ".txt")
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original")
            with self.assertRaises(Conflict):
                library.save(LOCAL_OWNER, request("first"))
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 0)

    def test_cli_round_trip(self) -> None:
        def cli(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(self.state),
                                   *args], capture_output=True, check=False)
        note = self.root / "input.md"
        note.write_bytes(b"# CLI fixture\n")
        result = cli("add", str(note), "--request-id", "cli-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "saved")
        self.assertEqual(json.loads(cli("library", "list").stdout)[0]["source_id"], receipt["source_id"])
        self.assertTrue(cli("library", "show", receipt["source_id"]).stdout.endswith(note.read_bytes()))
        replay = cli("add", str(note), "--request-id", "cli-1")
        self.assertEqual(json.loads(replay.stdout), receipt)
        self.assertNotEqual(cli("add", "https://www.youtube.com/watch?v=fixture").returncode, 0)
        self.assertEqual(cli("add", "https://example.org/", "--bookmark").returncode, 0)


if __name__ == "__main__":
    unittest.main()
