"""Offline fixtures for the extracted native conversion algorithms."""
from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib

from docsrc.acquisition.book_structure import epub_package_info, epub_toc_entries
from docsrc.acquisition.dispatch import produce
from docsrc.core.commands import IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, sha256


def chunk(name: bytes, value: bytes) -> bytes:
    return struct.pack(">I", len(value)) + name + value + struct.pack(">I", zlib.crc32(name + value))


PNG = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1,1,8,2,0,0,0))
       + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00")) + chunk(b"IEND", b""))
EPUB_MEDIA = "application/epub+zip"
DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def zip_bytes(files: dict[str, str | bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    return output.getvalue()


def epub_fixture(*, ncx: bool = False) -> bytes:
    container = '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OPS/book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
    nav_item = ('<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>' if ncx
                else '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>')
    version = "2.0" if ncx else "3.0"
    spine = ' toc="ncx"' if ncx else ""
    opf = f'''<package xmlns="http://www.idpf.org/2007/opf" version="{version}" unique-identifier="id">
      <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
        <dc:identifier id="id">fixture-book</dc:identifier><dc:title>Fixture Book</dc:title>
        <dc:creator>Fixture Author</dc:creator><dc:language>en</dc:language><dc:date>2024-01-01</dc:date>
        <meta property="dcterms:modified">2024-01-01T00:00:00Z</meta>
      </metadata>
      <manifest>{nav_item}<item id="one" href="one.xhtml" media-type="application/xhtml+xml"/>
        <item id="two" href="two.xhtml" media-type="application/xhtml+xml"/>
        <item id="image" href="picture.png" media-type="image/png"/></manifest>
      <spine{spine}><itemref idref="one"/><itemref idref="two"/></spine></package>'''
    first = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>First Chapter</title></head><body><h1 id="first">First Chapter</h1><p>This is the first source chapter, with sufficient fixture prose for structure detection.</p><p><img src="picture.png" alt="Fixture image"/></p></body></html>'
    second = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Second Chapter</title></head><body><h1 id="second">Second Chapter</h1><p>This is the second source chapter, with distinct original words and meaningful prose.</p></body></html>'
    files = {"mimetype": EPUB_MEDIA, "META-INF/container.xml": container, "OPS/book.opf": opf,
             "OPS/one.xhtml": first, "OPS/two.xhtml": second, "OPS/picture.png": PNG}
    if ncx:
        files["OPS/toc.ncx"] = '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><navMap><navPoint id="one" playOrder="1"><navLabel><text>First Chapter</text></navLabel><content src="one.xhtml#first"/></navPoint><navPoint id="two" playOrder="2"><navLabel><text>Second Chapter</text></navLabel><content src="two.xhtml#second"/></navPoint></navMap></ncx>'
    else:
        files["OPS/nav.xhtml"] = '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Contents</title></head><body><nav epub:type="toc"><ol><li><a href="one.xhtml#first">First Chapter</a></li><li><a href="two.xhtml#second">Second Chapter</a></li></ol></nav></body></html>'
    return zip_bytes(files)


def docx_fixture() -> bytes:
    types = '''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
    <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
    <Default Extension="xml" ContentType="application/xml"/>
    <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
    <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
    <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/></Types>'''
    rels = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>'
    doc_rels = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>'
    styles = '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style></w:styles>'
    doc = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Section One</w:t></w:r></w:p><w:p><w:r><w:t>First document paragraph.</w:t></w:r></w:p><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Section Two</w:t></w:r></w:p><w:p><w:r><w:t>Second document paragraph.</w:t></w:r></w:p></w:body></w:document>'
    core = '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Fixture Document</dc:title><dc:creator>Fixture Writer</dc:creator></cp:coreProperties>'
    return zip_bytes({"[Content_Types].xml": types, "_rels/.rels": rels,
                      "word/document.xml": doc, "word/styles.xml": styles,
                      "word/_rels/document.xml.rels": doc_rels, "docProps/core.xml": core})


def pdf_fixture() -> bytes:
    objects = [b"<< /Type /Catalog /Pages 2 0 R /Outlines 6 0 R >>", b"",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>", b"",
               b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceRGB /BitsPerComponent 8 /Length 3 >>\nstream\n\x00\x00\x00\nendstream",
               b"<< /Type /Outlines /First 7 0 R /Last 9 0 R /Count 3 >>",
               b"<< /Title (First Division) /Parent 6 0 R /Next 8 0 R /Dest [10 0 R /Fit] >>",
               b"<< /Title (Second Division) /Parent 6 0 R /Prev 7 0 R /Next 9 0 R /Dest [20 0 R /Fit] >>",
               b"<< /Title (Third Division) /Parent 6 0 R /Prev 8 0 R /Dest [30 0 R /Fit] >>"]
    stream = b"BT /F1 10 Tf 20 80 Td (A meaningful synthetic PDF page with sufficiently substantial text for outline sections.) Tj ET q 8 0 0 8 20 20 cm /Im1 Do Q"
    objects[3] = b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"
    objects[1] = b"<< /Type /Pages /Count 30 /Kids [" + b" ".join(f"{i} 0 R".encode() for i in range(10,40)) + b"] >>"
    objects.extend([b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 100] /Resources << /Font << /F1 3 0 R >> /XObject << /Im1 5 0 R >> >> /Contents 4 0 R >>"] * 30)
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode()
               + b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
               + f"trailer\n<< /Root 1 0 R /Size {len(objects)+1} >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(out)


class StructuredDocumentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.notes = self.root / "notes"
        initialize(self.state, self.notes)

    def request(self, key, name, data, media, **options):
        return IntakeRequest(key, "reference", AdmissionPolicy.AUTO_SAVE,
                             AcquisitionRequest(file=Artifact("original", name, media, data), **options))

    def structure(self, library, receipt):
        return json.loads(library.read_artifact(LOCAL_OWNER, receipt.document_id, receipt.version_id,
                                                "structure", "structure.json"))

    def test_original_epub2_and_epub3_navigation(self):
        for ncx in (False, True):
            with self.subTest(ncx=ncx):
                path = self.root / "book.epub"
                path.write_bytes(epub_fixture(ncx=ncx))
                toc = epub_toc_entries(path)
                self.assertEqual([e["title"] for e in toc], ["First Chapter", "Second Chapter"])
                self.assertEqual(toc[0]["target_path"], "OPS/one.xhtml")
                self.assertEqual(toc[0]["fragment"], "first")
                self.assertEqual(epub_package_info(path)["spine"], ["OPS/one.xhtml", "OPS/two.xhtml"])

    @unittest.skipUnless(shutil.which("pandoc"), "Pandoc unavailable")
    def test_epub_real_conversion_owned_sections_and_history(self):
        data = epub_fixture()
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            first = acquire(lib, LOCAL_OWNER, self.request("first", "book.epub", data, EPUB_MEDIA))
            self.assertEqual(self.structure(lib, first)["method"], "toc-target-files")
            command = self.request("sections", "book.epub", data, EPUB_MEDIA, sections=True)
            saved = acquire(lib, LOCAL_OWNER, command)
            self.assertEqual(first.document_id, saved.document_id)
            self.assertNotEqual(first.version_id, saved.version_id)
            self.assertEqual(len(lib.list(LOCAL_OWNER)), 1)
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["metadata"]["title"], "Fixture Book")
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["metadata"]["authors"], ["Fixture Author"])
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, saved.document_id, saved.version_id, "original", "book.epub"), data)
            structure = self.structure(lib, saved)
            self.assertEqual([s["display_title"] for s in structure["sections"]], ["First Chapter", "Second Chapter"])
            self.assertEqual(len(structure["toc"]), 2)
            current = lib.read_markdown(LOCAL_OWNER, saved.document_id).decode()
            self.assertIn("Derived sections", current)
            self.assertIn("first source chapter", current)
            self.assertIn("second source chapter", current)
            self.assertNotIn("docsrc-asset:", current)
            section = lib.read_artifact(LOCAL_OWNER, saved.document_id, saved.version_id, "section", "section-0001.md")
            self.assertIn(b"first source chapter", section)
            self.assertIn(sha256(PNG).encode(), section)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, saved.document_id, saved.version_id, "media", sha256(PNG)+".png"), PNG)
            rows = db.execute("SELECT path FROM artifacts WHERE role='section'").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row["path"].endswith(".md") and (i.library/row["path"]).is_file() for row in rows))
            self.assertEqual(acquire(lib, LOCAL_OWNER, command), saved)
            self.assertNotIn(b"Derived sections", lib.read_markdown(LOCAL_OWNER, saved.document_id, version_id=first.version_id))

    @unittest.skipUnless(shutil.which("pandoc"), "Pandoc unavailable")
    def test_docx_real_conversion(self):
        data = docx_fixture()
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            saved = acquire(lib, LOCAL_OWNER, self.request("docx", "source.docx", data, DOCX_MEDIA, sections=True))
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["metadata"]["title"], "Fixture Document")
            self.assertIn(b"First document paragraph", lib.read_markdown(LOCAL_OWNER, saved.document_id))
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, saved.document_id, saved.version_id, "original", "source.docx"), data)
            structure = self.structure(lib, saved)
            self.assertEqual(structure["method"], "document-headings")
            self.assertEqual([s["title"] for s in structure["sections"]], ["Section One", "Section Two"])

    @unittest.skipUnless(shutil.which("pdftotext") and shutil.which("mutool"), "PDF tools unavailable")
    def test_pdf_real_outline_images_and_sections(self):
        data = pdf_fixture()
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            saved = acquire(lib, LOCAL_OWNER, self.request("pdf", "book.pdf", data, "application/pdf",
                                                          profile="book", sections=True, page_markers=True))
            structure = self.structure(lib, saved)
            self.assertEqual(structure["method"], "pdf-outline")
            self.assertEqual([(x["page_start"], x["page_end"]) for x in structure["sections"]], [(1,10),(11,20),(21,30)])
            note = lib.read_markdown(LOCAL_OWNER, saved.document_id).decode()
            self.assertIn("First Division", note)
            self.assertIn("### Page 1", note)
            self.assertIn("Derived sections", note)
            self.assertIn("![[./assets/", note)
            self.assertEqual(db.execute("SELECT count(*) FROM artifacts WHERE role='media'").fetchone()[0], 1)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, saved.document_id, saved.version_id, "original", "book.pdf"), data)

    @unittest.skipUnless(shutil.which("pandoc"), "Pandoc unavailable")
    def test_calibre_adapter_reuses_epub_pipeline(self):
        from docsrc.acquisition import book_structure
        original_run = book_structure.run
        data = b"\x00"*60 + b"BOOKMOBI" + b"fixture"
        def convert(argv, *, capture=False):
            if argv[0] == "ebook-convert":
                Path(argv[2]).write_bytes(epub_fixture())
                return subprocess.CompletedProcess(argv,0,stdout="",stderr="")
            return original_run(argv, capture=capture)
        with patch.object(book_structure, "require", return_value=None), patch.object(book_structure, "run", side_effect=convert):
            for suffix, media in (("mobi", "application/x-mobipocket-ebook"), ("azw3", "application/vnd.amazon.ebook")):
                packet = produce(self.request("book", "book."+suffix, data, media, sections=True).input)
                self.assertEqual(packet.metadata.title, "Fixture Book")
                self.assertEqual(packet.assets[0].data, data)
                self.assertEqual(packet.provenance.producer, "native-calibre-ebook")
                self.assertTrue(any(a.role == "section" for a in packet.assets))

    def test_unsafe_package_rejected_before_conversion(self):
        data = zip_bytes({"../escape": "unsafe", "mimetype": EPUB_MEDIA, "META-INF/container.xml": "fixture"})
        with patch("docsrc.acquisition.book_structure.run", side_effect=AssertionError("must not convert")):
            with self.assertRaises(ValueError):
                produce(self.request("bad", "bad.epub", data, EPUB_MEDIA).input)
        self.assertFalse((self.root/"escape").exists())

    @unittest.skipUnless(shutil.which("pandoc"), "Pandoc unavailable")
    def test_inspect_does_not_save(self):
        path = self.root / "book.epub"
        path.write_bytes(epub_fixture())
        out = subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(self.state),
                              "inspect", str(path)], capture_output=True, check=False)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertEqual(report["metadata"]["title"], "Fixture Book")
        self.assertEqual(len(report["structure"]["sections"]), 2)
        with open_installation(self.state) as (i, db):
            self.assertEqual(Library(i, db).list(LOCAL_OWNER), [])


if __name__ == "__main__":
    unittest.main()
