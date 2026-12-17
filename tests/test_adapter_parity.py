"""Regression fixtures for local ingestion behavior lost at the adapters."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docsrc.acquisition import native_io
from docsrc.acquisition.dispatch import produce
from docsrc.acquisition.documents import document,subtitles
from docsrc.acquisition.media_native import YTDLP
from docsrc.acquisition.pdf_text import render_pdf_pages
from docsrc.core.commands import CoreError,IntakeRequest,LOCAL_OWNER
from docsrc.core.installation import initialize,open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.links import relative_wikilink
from docsrc.core.metadata_edit import MetadataEdit,correct_metadata
from docsrc.core.models import AcquisitionRequest,AdmissionPolicy,Artifact,DocumentMetadata,DocumentPacket,Provenance,DocumentIdentity
from docsrc.core.representation import read_packet


class AdapterParityTest(unittest.TestCase):
    def test_markdown_frontmatter_and_source_tags_are_not_lost(self):
        raw=b'---\ntitle: Thread notes\nauthor: "@Fixture"\ndate: 2024-06-01\ntags:\n  - biology\n  - research/neuro\n---\n\nOriginal _emphasis_, 1.5%, A-B.\n'
        request=AcquisitionRequest(file=Artifact("original","note.md","text/markdown",raw),tags=("review",))
        packet=produce(request)
        self.assertEqual(packet.metadata.title,"Thread notes")
        self.assertEqual(packet.metadata.authors,("@Fixture",))
        self.assertEqual(packet.metadata.published_at,"2024-06-01")
        self.assertEqual(packet.metadata.tags,("biology","research/neuro","review"))
        self.assertEqual(packet.markdown,b"\nOriginal _emphasis_, 1.5%, A-B.\n")
        self.assertEqual(packet.assets[0].data,raw)

    def test_original_threadreader_attribution(self):
        raw=b"Thread Reader App\n@Fixture\nA body with 1.5% and A-B."
        packet=document(Artifact("original","thread.txt","text/plain",raw))
        self.assertEqual(packet.metadata.authors,("@fixture",))
        self.assertEqual(packet.markdown,raw)
        html=b'<html><head><title>Thread by @Fixture on Thread Reader App</title></head><body><p>Article body.</p></body></html>'
        with patch("docsrc.acquisition.web.fetch",return_value=("text/html",html)):
            page=produce(AcquisitionRequest("https://threadreaderapp.com/thread/1"))
        self.assertEqual(page.metadata.authors,("@fixture",))

    def test_literal_prose_and_original_pdf_layout(self):
        text=b"A-B, 1.25%. Keep [brackets] and ordinary punctuation.\n"
        self.assertEqual(document(Artifact("original","note.txt","text/plain",text)).markdown,text)
        vtt=b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nA-B and 1.25%.\n"
        result=subtitles(Artifact("original","captions.vtt","text/vtt",vtt))
        self.assertIn(b"A-B and 1.25%.",result.markdown)
        self.assertNotIn(b"1\\.25",result.markdown)
        self.assertEqual(render_pdf_pages(["A-B  1.25\nC-D  2.50"],preserve_layout=True),"A-B  1.25\nC-D  2.50")

    def test_native_command_respects_conversion_budget_and_reports_status(self):
        with native_io.conversion_budget(180),patch("docsrc.acquisition.native_io.bounded_stdout",return_value=b"native") as run:
            self.assertEqual(native_io.run(["fixture"],capture=True).stdout,"native")
            self.assertGreater(run.call_args.kwargs["timeout"],170)
        import sys
        with self.assertRaisesRegex(CoreError,"exit status 7"):
            native_io.bounded_stdout([sys.executable,"-c","raise SystemExit(7)"])
        self.assertNotIn("--retries",YTDLP)
        self.assertNotIn("--fragment-retries",YTDLP)

    def test_relative_wikilink_roundtrip_through_metadata_edit(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            state,notes=root/"state",root/"library"
            initialize(state,notes)
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                asset=Artifact("media","photo.png","image/png",b"synthetic")
                body=f"Text.\n\n![[docsrc-asset:{asset.digest}|600]]\n\n[Ordinary link](docsrc-asset:{asset.digest})\n"
                packet=DocumentPacket(DocumentIdentity("fixture","one"),DocumentMetadata("Fixture"),
                    body.encode(),(asset,),"partial",Provenance("fixture",datetime.now(timezone.utc)))
                receipt=acquire(lib,LOCAL_OWNER,IntakeRequest("save","reference",AdmissionPolicy.AUTO_SAVE,packet))
                note=lib.read_markdown(LOCAL_OWNER,receipt.document_id).decode()
                target=next(a["path"] for a in lib._artifacts(receipt.version_id) if a["role"]=="media")
                from pathlib import PurePosixPath
                import posixpath
                rel=posixpath.relpath(target,str(PurePosixPath(receipt.markdown_path).parent))
                from docsrc.core.links import wiki_path
                self.assertIn(f"![[{wiki_path(rel)}|600]]",note)
                self.assertEqual((notes/receipt.markdown_path).parent.joinpath(rel).resolve(),(notes/target).resolve())
                self.assertEqual(read_packet(lib,receipt.document_id,receipt.version_id).markdown,body.encode())
                edit=MetadataEdit(receipt.document_id,receipt.version_id,"edit",title="Corrected")
                updated=correct_metadata(lib,LOCAL_OWNER,edit)
                self.assertIn(f"![[{wiki_path(rel)}|600]]",lib.read_markdown(LOCAL_OWNER,updated.document_id).decode())
                self.assertEqual(relative_wikilink(receipt.markdown_path,"reference/_views/authors/fixture.md","Source"),
                                 f"[[../../{receipt.markdown_path.split('/',1)[1]}|Source]]")
