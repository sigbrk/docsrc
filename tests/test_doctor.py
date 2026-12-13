"""Doctor is a collection-scoped, no-repair audit."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.doctor import doctor
from docsrc.core.commands import IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact


class DoctorTest(unittest.TestCase):
    def test_reusable_link_inventory_preserves_exact_and_ambiguous_resolution(self):
        from docsrc.core.link_audit import audit_links, LinkInventory
        paths={"reference/a/first.md","reference/b/first.md","reference/a/relative.md",
               "reference/c/unique.md","reference/c/unique","reference/c/Space name.md"}
        inventory=LinkInventory(paths)
        notes=[
            ("reference/a/note.md","[[first]] [[relative]] [[unique]] [[Space%20name]] [[absent]] [[../b/first]]",
             [("ambiguous_local_link","unique"),("unresolved_local_link","absent")]),
            ("reference/z/note.md","[[first]] [[a/relative]] [[c/unique.md]] [[./first]]",
             [("ambiguous_local_link","first"),("unresolved_local_link","./first")]),
        ]
        for note,body,expected in notes:
            self.assertEqual(list(audit_links(body,note,inventory)),expected)
            self.assertEqual(list(audit_links(body,note,paths)),expected)
        # Many exact repeated suffixes only need two witnesses.
        self.assertEqual(len(inventory.suffix_matches({"first.md"})),2)
        self.assertEqual(inventory.suffix_matches({"relative.md"}),{"reference/a/relative.md"})
        self.assertEqual(inventory.suffix_matches({"does-not-exist"}),set())


    def test_bookkeeping_noise_is_counted_separately_but_content_is_audited(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state, notes = root/"state", root/"notes"
            initialize(state, notes)
            with open_installation(state) as (installation, db):
                lib = Library(installation, db)
                request = AcquisitionRequest(file=Artifact("original", "fixture.txt", "text/plain", b"content"))
                acquire(lib, LOCAL_OWNER, IntakeRequest("fixture", "reference", AdmissionPolicy.AUTO_SAVE, request))
                ref = notes/"reference"
                book = ref/"books"/"legacy"
                assets = ref/"documents"/"assets"/"legacy"
                book.mkdir(parents=True)
                assets.mkdir(parents=True)
                fixtures = {
                    ref/".DS_Store": b"metadata",
                    assets/".DS_Store": b"metadata",
                    book/"._.DS_Store": b"metadata",
                    book/"Thumbs.db": b"metadata",
                    book/"desktop.ini": b"metadata",
                    book/".ingest-generated": b"legacy marker",
                    assets/".ingest-generated": b"legacy marker",
                    book/".gitkeep": b"",
                    assets/".keep": b"",
                }
                for path, data in fixtures.items():
                    path.write_bytes(data)
                healthy = doctor(lib, LOCAL_OWNER, "reference", deep=True, all_findings=True)
                self.assertTrue(healthy["ok"], healthy)
                self.assertEqual(healthy["ignored_untracked_counts"], {
                    "filesystem_metadata": 5, "legacy_generated_marker": 2, "empty_directory_marker": 2,
                })
                self.assertEqual(healthy["finding_counts"], {})
                genuine = {
                    book/"orphan.md": b"unregistered note",
                    assets/"raw.pdf": b"unregistered original",
                    assets/".unexpected": b"unknown hidden data",
                    book/".keep": b"not an empty placeholder",
                    ref/".ingest-generated": b"not a recognized sidecar marker",
                }
                for path, data in genuine.items():
                    path.write_bytes(data)
                symlink = assets/"Thumbs.db"
                symlink.symlink_to(book/"orphan.md")
                report = doctor(lib, LOCAL_OWNER, "reference", deep=True, all_findings=True)
                self.assertFalse(report["ok"])
                self.assertEqual(report["ignored_untracked_counts"], healthy["ignored_untracked_counts"])
                self.assertEqual(report["finding_counts"], {"untracked_file": 5, "untracked_symlink": 1})
                self.assertEqual({x["path"] for x in report["findings"] if x["code"] == "untracked_file"},
                                 {p.relative_to(notes).as_posix() for p in genuine})
                for path, data in {**fixtures, **genuine}.items():
                    self.assertEqual(path.read_bytes(), data)
                self.assertTrue(symlink.is_symlink())

    def test_only_unchanged_inventoried_legacy_views_are_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state, notes = root/"state", root/"notes"
            initialize(state, notes)
            with open_installation(state) as (installation, db):
                lib = Library(installation, db)
                paths = [
                    "reference/views/authors/alice.md",
                    "reference/tweets/authors/alice/2026.md",
                ]
                body = b"# Generated legacy page\n"
                for path in paths:
                    (notes/path).parent.mkdir(parents=True, exist_ok=True)
                    (notes/path).write_bytes(body)
                report_path = state/"legacy-adoption-reference.json"
                report_path.write_text(json.dumps({
                    "format": "DocsrcLegacyMigration/v1",
                    "collection": "reference",
                    "reference_inventory": {"retained": [
                        {"classification": "legacy_generated_view", "kind": "file",
                         "path": path, "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
                        for path in paths
                    ]},
                }))
                report = doctor(lib, LOCAL_OWNER, "reference", deep=True)
                self.assertTrue(report["ok"], report)
                self.assertEqual(report["ignored_untracked_counts"], {"legacy_generated_view": 2})
                (notes/paths[0]).write_bytes(b"# User edited this page\n")
                extra = notes/"reference/views/authors/bob.md"
                extra.write_text("# New unregistered page")
                media = notes/"reference/tweets/assets/orphan.png"
                media.parent.mkdir(parents=True)
                media.write_bytes(b"unknown picture")
                report = doctor(lib, LOCAL_OWNER, "reference", deep=True)
                self.assertEqual(report["ignored_untracked_counts"], {"legacy_generated_view": 1})
                self.assertEqual(report["finding_counts"], {
                    "legacy_view_changed_or_unverified": 1, "untracked_file": 2,
                })
                self.assertIn({"code": "untracked_file", "path": media.relative_to(notes).as_posix()},
                              report["findings"])
                self.assertFalse(report["ok"])

    def test_audit_reports_damage_and_untracked_files_without_repair(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state, notes = root/"state", root/"notes"
            initialize(state, notes)
            with open_installation(state) as (installation, db):
                lib = Library(installation, db)
                actor = LOCAL_OWNER
                request = AcquisitionRequest(file=Artifact("original", "fixture.txt", "text/plain", b"content"))
                receipt = acquire(lib, actor, IntakeRequest("fixture", "reference", AdmissionPolicy.AUTO_SAVE, request))
                healthy = doctor(lib, actor, "reference", deep=True)
                self.assertTrue(healthy["ok"], healthy)
                note = notes/lib.list(actor)[0]["markdown_path"]
                before = note.read_bytes()
                note.write_bytes(before.replace(b"content", b"changed"))
                extra = note.parent/"untracked.txt"
                extra.write_text("not registered")
                # No recovery, repair, retrieval or write is allowed.
                with patch.object(lib, "recover", side_effect=AssertionError("doctor must not recover")):
                    damaged = doctor(lib, actor, "reference", deep=True)
                self.assertFalse(damaged["ok"])
                self.assertEqual(damaged["finding_counts"]["artifact_missing_or_unverified"], 1)
                self.assertEqual(damaged["finding_counts"]["untracked_file"], 1)
                self.assertTrue(extra.exists())
                self.assertNotEqual(note.read_bytes(), before)
                create_collection(db, "other", library=notes)
                other = doctor(lib, local_collection_actor(db, "other"), "other")
                self.assertTrue(other["ok"], other)


if __name__ == "__main__":
    unittest.main()
