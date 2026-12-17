"""Synthetic acquisition fixtures; no live provider access."""
from __future__ import annotations

from dataclasses import replace
import json
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.acquisition.dispatch import UnsupportedProfile
from docsrc.acquisition.documents import subtitles
from docsrc.acquisition.network import Redirect
from docsrc.acquisition.web import retrieve
from docsrc.core.commands import Conflict, CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, sha256


def cmd(id: str, input: AcquisitionRequest) -> IntakeRequest:
    return IntakeRequest(id, "reference", AdmissionPolicy.AUTO_SAVE, input)


def file(data: bytes, name: str = "fixture.txt", media: str = "text/plain") -> AcquisitionRequest:
    return AcquisitionRequest(file=Artifact("original", name, media, data))


class AcquisitionIntakeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.notes = self.root / "notes"
        initialize(self.state, self.notes)

    def test_local_cache_reprocess_and_request_binding(self) -> None:
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            item = file(b"exact original")
            first = acquire(lib, LOCAL_OWNER, cmd("first", item))
            with patch("docsrc.core.intake.produce", side_effect=AssertionError("must not re-extract")):
                self.assertEqual(acquire(lib, LOCAL_OWNER, cmd("first", item)), first)
                duplicate = acquire(lib, LOCAL_OWNER, cmd("new", item))
                self.assertEqual(duplicate.status, "duplicate")
                self.assertEqual(first.version_id, duplicate.version_id)
                with self.assertRaises(Conflict):
                    acquire(lib, LOCAL_OWNER, cmd("first", file(b"changed")))
            from docsrc.acquisition.dispatch import produce
            with patch("docsrc.core.intake.produce", wraps=produce) as processor:
                again = acquire(lib, LOCAL_OWNER, cmd("reprocess", replace(item, reprocess=True)))
                processor.assert_called_once()
                self.assertEqual(again.version_id, first.version_id)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.document_id, first.version_id,
                                               "original", "fixture.txt"), b"exact original")

    def test_web_retrieval_exact_bytes_and_replay(self) -> None:
        page = b'<html><head><title>Fixture</title><meta name="author" content="A. Writer"></head><body><nav>menu</nav><article><p>Article text.</p><script>evil()</script></article></body></html>'
        item = AcquisitionRequest("https://example.org/story")
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.web.fetch", return_value=("text/html", page)) as fetch:
                first = acquire(lib, LOCAL_OWNER, cmd("web", item))
                self.assertEqual(acquire(lib, LOCAL_OWNER, cmd("web", item)), first)
                fetch.assert_called_once()
                self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.document_id, first.version_id,
                                                   "original", "response.html"), page)
                current = lib.read_markdown(LOCAL_OWNER, first.document_id).decode()
                self.assertIn("Article text", current)
                self.assertNotIn("evil()", current)
                self.assertNotIn("menu", current)
                self.assertIn("A. Writer", current)
                self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"], "partial")
                acquire(lib, LOCAL_OWNER, cmd("refresh", item))
                self.assertEqual(fetch.call_count, 2)
            with patch("docsrc.acquisition.web.fetch", side_effect=AssertionError("no provider fallback")):
                with self.assertRaises(ValueError):
                    acquire(lib, LOCAL_OWNER, cmd("youtube", AcquisitionRequest("https://youtu.be/fixture")))

    def test_redirect_validation_and_limits(self) -> None:
        with patch("docsrc.acquisition.web.fetch", side_effect=[Redirect("/next"), ("text/plain", b"body")]) as fetch:
            self.assertEqual(retrieve("https://example.org/start#fragment"),
                             ("https://example.org/next", "text/plain", b"body"))
            self.assertEqual(fetch.call_count, 2)
        for target in ("http://example.org/next", "https://127.0.0.1/private", "https://youtu.be/fixture"):
            with patch("docsrc.acquisition.web.fetch", side_effect=Redirect(target)) as fetch:
                with self.assertRaises((CoreError, ValueError)):
                    retrieve("https://example.org/start")
                fetch.assert_called_once()

    def test_web_failed_request_can_retry_but_not_change_binding(self) -> None:
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            item = AcquisitionRequest("https://example.org/story")
            with patch("docsrc.acquisition.web.fetch", side_effect=TimeoutError("fixture timeout")):
                with self.assertRaisesRegex(CoreError, "before save"):
                    acquire(lib, LOCAL_OWNER, cmd("web", item))
            self.assertEqual(lib.list(LOCAL_OWNER), [])
            with self.assertRaises(Conflict):
                acquire(lib, LOCAL_OWNER, cmd("web", AcquisitionRequest("https://example.org/other")))
            with patch("docsrc.acquisition.web.fetch", return_value=("text/plain", b"retried")):
                self.assertEqual(acquire(lib, LOCAL_OWNER, cmd("web", item)).status, "saved")

    def test_original_ingestor_normalization_is_reused(self) -> None:
        from docsrc.acquisition.pdf_text import reflow_pdf_page
        from docsrc.acquisition.html_text import extract
        from docsrc.acquisition.vtt import webvtt_to_prose
        from docsrc.acquisition.dispatch import produce
        from docsrc.acquisition.web import PageText
        data = (b"WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nWe will begin\n\n"
                b"00:00:02.000 --> 00:00:04.000\nwill begin today\n\n"
                b"00:00:08.000 --> 00:00:09.000\nNext point\n")
        prose = webvtt_to_prose(data.decode())
        self.assertEqual(prose, "We will begin today\n\nNext point")
        packet = produce(file(data, "captions.vtt", "text/vtt"))
        self.assertIn(prose.encode(), packet.markdown)
        self.assertEqual(packet.assets[0].data, data)
        self.assertEqual(reflow_pdf_page("The informa-\ntion is complete."), "The information is complete.")
        table = "Name    Count\nAlpha   10\nBeta    20"
        self.assertEqual(reflow_pdf_page(table), table)
        page = b"<html><head><title>Fixture</title></head><body><p>Visible text</p><script>evil()</script></body></html>"
        self.assertEqual(extract(page), "Visible text")
        from docsrc.acquisition.html_text import PageText as SharedPageText
        self.assertIs(PageText, SharedPageText)

    def test_subtitles_and_pdf_signature(self) -> None:
        asset = Artifact("original", "captions.vtt", "text/vtt",
                         b"WEBVTT\n\nNOTE metadata\n\n00:00:01.000 --> 00:00:03.000\n<v Speaker>Hello world</v>\n")
        packet = subtitles(asset)
        self.assertEqual(packet.assets, (asset,))
        self.assertEqual(packet.coverage, "transcript")
        self.assertIn(b"00:00:01.000", packet.markdown)
        self.assertIn(b"Hello world", packet.markdown)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with self.assertRaises(ValueError):
                acquire(lib, LOCAL_OWNER, cmd("bad", file(b"not pdf", "fake.pdf", "application/pdf")))
            self.assertEqual(lib.list(LOCAL_OWNER), [])

    @unittest.skipUnless(shutil.which("pdftotext"), "Poppler unavailable")
    def test_real_pdf_text_layer_retains_original(self) -> None:
        stream = b"BT /F1 12 Tf 20 50 Td (Synthetic source text) Tj ET"
        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 100] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        ]
        pdf = bytearray(b"%PDF-1.4\n")
        offsets = []
        for n, obj in enumerate(objects, 1):
            offsets.append(len(pdf))
            pdf.extend(str(n).encode() + b" 0 obj\n" + obj + b"\nendobj\n")
        start = len(pdf)
        pdf.extend(b"xref\n0 6\n0000000000 65535 f \n"
                   + b"".join(f"{v:010d} 00000 n \n".encode() for v in offsets)
                   + f"trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n{start}\n%%EOF\n".encode())
        item = replace(file(bytes(pdf), "paper.pdf", "application/pdf"), page_markers=True)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            result = acquire(lib, LOCAL_OWNER, cmd("pdf", item))
            self.assertIn(b"Synthetic source text", lib.read_markdown(LOCAL_OWNER, result.document_id))
            self.assertIn(b"## Page 1", lib.read_markdown(LOCAL_OWNER, result.document_id))
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"], "partial")
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, result.document_id, result.version_id,
                                               "original", "paper.pdf"), bytes(pdf))

    def test_format_checks_and_missing_dependencies(self) -> None:
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            for bad in (file(b"%PDF-1.4 binary", "fake.txt"), file(b"ordinary text", "fake.html", "text/html"),
                        file(b"text", "fake.pdf", "text/plain")):
                with self.assertRaises(ValueError):
                    acquire(lib, LOCAL_OWNER, cmd(sha256(bad.file.data)[:12], bad))
            with patch("docsrc.acquisition.native_io.shutil.which", return_value=None):
                with self.assertRaisesRegex(CoreError, "requires pdftotext"):
                    acquire(lib, LOCAL_OWNER, cmd("missing", file(b"%PDF-1.4\n", "paper.pdf", "application/pdf")))
            with self.assertRaises(ValueError):
                acquire(lib, LOCAL_OWNER, cmd("docx", file(b"PK\x03\x04", "paper.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")))
            self.assertEqual(lib.list(LOCAL_OWNER), [])

    def test_url_lists_and_stdin_use_ordinary_batch(self) -> None:
        listing = self.root / "urls.txt"
        listing.write_text("# comment\nhttps://example.org/one\n\n", encoding="utf-8")
        argv = [sys.executable, "-m", "docsrc", "--installation", str(self.state), "add",
                "--bookmark", "--from-file", str(listing), "--from-file", "-", "--request-id", "url-list"]
        def run_list():
            return subprocess.run(argv, input=b"https://example.org/two\n", capture_output=True, check=False)
        first = run_list()
        self.assertEqual(first.returncode, 0, first.stderr)
        report = json.loads(first.stdout)
        self.assertEqual(report["counts"]["saved"], 2)
        self.assertEqual([x["input"] for x in report["items"]],
                         ["https://example.org/one", "https://example.org/two"])
        replay = run_list()
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout), report)
        listing.write_text("https://example.org/three\n/tmp/local.txt\n", encoding="utf-8")
        self.assertNotEqual(run_list().returncode, 0)
        with open_installation(self.state) as (i, db):
            self.assertEqual(len(Library(i, db).list(LOCAL_OWNER)), 2)

    def test_oversized_local_input_reports_limit_and_keeps_source(self) -> None:
        from docsrc.acquisition.batch import file_request
        from docsrc.core.filesystem import MAX_ARTIFACT_BYTES
        oversized = self.root / "oversized.txt"
        with oversized.open("wb") as stream:
            stream.truncate(MAX_ARTIFACT_BYTES + 1)
        with self.assertRaisesRegex(CoreError, "25 MiB artifact limit"):
            file_request(oversized, "auto", (), False)
        self.assertEqual(oversized.stat().st_size, MAX_ARTIFACT_BYTES + 1)

    def test_cli_batch_and_excluded_paths(self) -> None:
        folder = self.root / "inputs"
        folder.mkdir()
        (folder / "nested").mkdir()
        (folder / "a.txt").write_bytes(b"first")
        (folder / "nested" / "b.md").write_bytes(b"# second")
        (folder / "c.unknown").write_bytes(b"unsupported")
        (folder / ".hidden.txt").write_bytes(b"hidden")
        (folder / "linked.txt").symlink_to(folder / "a.txt")
        def cli(*args):
            return subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(self.state), *args],
                                  capture_output=True, check=False)
        result = cli("add", str(folder), "--request-id", "batch-1", "--tag", "research")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["counts"]["saved"], 2)
        self.assertEqual(report["counts"]["unsupported"], 1)
        self.assertEqual([Path(x["input"]).name for x in report["items"]], ["a.txt", "c.unknown", "b.md"])
        replay = json.loads(cli("add", str(folder), "--request-id", "batch-1", "--tag", "research").stdout)
        self.assertEqual([x.get("version_id") for x in replay["items"]], [x.get("version_id") for x in report["items"]])
        again = json.loads(cli("add", str(folder), "--tag", "research").stdout)
        self.assertEqual(again["counts"]["duplicate"], 2)
        records = json.loads(cli("library", "list").stdout)
        self.assertEqual(len(records), 2)
        self.assertTrue(all(r["metadata"]["tags"] == ["research"] for r in records))
        self.assertNotEqual(cli("add", str(self.notes)).returncode, 0)


if __name__ == "__main__":
    unittest.main()
