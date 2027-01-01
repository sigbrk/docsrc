"""Human-readable paths with exact revisions and scoped asset ownership."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.commands import IntakeRequest, LOCAL_OWNER
from docsrc.core.deletion import delete, plan_delete
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity

MEDIA = Artifact("media", "figure.png", "image/png", b"synthetic figure")
ORIGINAL = Artifact("original", "Research paper.pdf", "application/pdf", b"fixture original PDF")


def packet(key: str, namespace: str = "fixture", producer: str = "fixture") -> DocumentPacket:
    return DocumentPacket(DocumentIdentity(namespace, key), DocumentMetadata("Readable title"),
        ("First paragraph.\n\n![[docsrc-asset:" + MEDIA.digest + "]]\n").encode(),
        (ORIGINAL, MEDIA), "full_text", Provenance(producer, datetime.now(timezone.utc)))


class StorageLayoutTest(unittest.TestCase):
    def test_tweet_filename_uses_only_a_valid_captured_handle(self):
        from docsrc.core.storage_layout import tweet_note_stem
        for key in (None, "", "name/other", "Display Name"):
            self.assertEqual(tweet_note_stem("A title", key), "A title")
        self.assertEqual(tweet_note_stem("A title", "@Example_42"), "@example_42 — A title")
        self.assertLessEqual(len(tweet_note_stem("文" * 100, "example").encode()), 200)

    def test_collision_revision_type_and_collection_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, vault = root / "state", root / "vault"
            initialize(state, vault)
            with open_installation(state) as (i, db):
                lib = Library(i, db)
                def save(key, p, collection="reference"):
                    return lib.save(local_collection_actor(db, collection),
                                    IntakeRequest(key, collection, AdmissionPolicy.AUTO_SAVE, p))
                def path(receipt, role):
                    return next(a["path"] for a in lib._artifacts(receipt.version_id) if a["role"] == role)
                directory = vault / "reference/documents"
                directory.mkdir(parents=True)
                personal = directory / "Readable title.md"
                personal.write_bytes(b"untracked personal note")
                a = save("a", packet("a"))
                b = save("b", packet("b"))
                self.assertTrue(a.markdown_path.startswith("reference/documents/Readable title - "))
                self.assertNotEqual(a.markdown_path, b.markdown_path)
                self.assertEqual(personal.read_bytes(), b"untracked personal note")
                self.assertEqual(path(a, "original"), "reference/documents/raw/" + ORIGINAL.digest + ".pdf")
                self.assertEqual(path(a, "original"), path(b, "original"))
                self.assertEqual(path(a, "media"), path(b, "media"))
                first = lib.read_markdown(LOCAL_OWNER, a.document_id)
                revised = save("rev", replace(packet("a"), metadata=DocumentMetadata("Changed title")))
                self.assertEqual(revised.markdown_path, a.markdown_path)
                self.assertEqual(lib.read_markdown(LOCAL_OWNER, a.document_id, version_id=a.version_id), first)
                self.assertEqual(path(revised, "original"), path(a, "original"))
                self.assertIn(b"![[./assets/", first)
                # Local book convention and independent ownership of identical bytes.
                book = save("book", packet(ORIGINAL.digest, "file", "native-pdf-book"))
                self.assertEqual(book.markdown_path, "reference/books/Research paper-" + ORIGINAL.digest[:10] + ".md")
                self.assertEqual(path(book, "original"), "reference/books/raw/" + ORIGINAL.digest + ".pdf")
                create_collection(db, "finance", library=vault)
                other = save("a", packet("a"), "finance")
                self.assertEqual(other.markdown_path, "finance/documents/Readable title.md")
                self.assertEqual(path(other, "media"), "finance/documents/assets/" + MEDIA.digest + ".png")
                plan = plan_delete(lib, LOCAL_OWNER, a.document_id)
                self.assertTrue(plan["can_delete"], plan["blockers"])
                delete(lib, LOCAL_OWNER, a.document_id, plan["digest"])
                self.assertEqual(personal.read_bytes(), b"untracked personal note")
                self.assertEqual((vault / path(b, "original")).read_bytes(), ORIGINAL.data)
                self.assertFalse((vault / ".docsrc/assets").exists())
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
