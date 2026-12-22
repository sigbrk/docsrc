"""Disposable regressions for restored local workflows; no live provider calls."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import json
import base64
import os
import posixpath
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.commands import CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.author_views import refresh
from docsrc.core.author_resolution import suggest_author
from docsrc.core.deletion import withdraw, plan_delete, delete
from docsrc.core.source_preferences import set_root, set_value, load
from docsrc.core.screenshot_maintenance import audit_screenshots, stage_reprocess
from docsrc.core.staging import Staging
from docsrc.core.link_audit import audit_links
from docsrc.export.service import ExportOptions, prepare_export
from docsrc.acquisition.codex_provider import request_codex


class LocalParityRestorationTest(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root=Path(directory.name)
        self.state=self.root/"state"
        self.notes=self.root/"library"
        initialize(self.state,self.notes)

    def save(self,lib,key,body="Body.",assets=(),*,namespace="fixture",author="Alice",identity=None,date="2024-06-01"):
        packet=DocumentPacket(DocumentIdentity(namespace,identity or key),
            DocumentMetadata("Fixture",authors=(author,) if author else (),published_at=date),
            body.encode(),assets,"full_text",Provenance("fixture",datetime.now(timezone.utc)))
        return acquire(lib,LOCAL_OWNER,IntakeRequest(key,"reference",AdmissionPolicy.AUTO_SAVE,packet))

    def test_configurable_storage_limit_and_read_after_lowering(self):
        asset=Artifact("original","large.bin","application/octet-stream",b"x"*(26*1024**2))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch.dict(os.environ,{"DOCSRC_MAX_ARTIFACT_MIB":"25","DOCSRC_MAX_PACKET_MIB":"100"}):
                with self.assertRaises(CoreError):
                    self.save(lib,"large",assets=(asset,))
            with patch.dict(os.environ,{"DOCSRC_MAX_ARTIFACT_MIB":"0","DOCSRC_MAX_PACKET_MIB":"0"}):
                receipt=self.save(lib,"large",assets=(asset,))
            with patch.dict(os.environ,{"DOCSRC_MAX_ARTIFACT_MIB":"1","DOCSRC_MAX_PACKET_MIB":"1"}):
                self.assertEqual(lib.read_artifact(LOCAL_OWNER,receipt.document_id,receipt.version_id,
                                                 "original","large.bin","reference"),asset.data)
                plan=plan_delete(lib,LOCAL_OWNER,receipt.document_id)
                self.assertTrue(plan["can_delete"],plan)
                delete(lib,LOCAL_OWNER,receipt.document_id,plan["digest"])

    def test_incremental_views_and_verified_sync_conflict_archive(self):
        from docsrc.core.author_views import inventory, archive_conflicts
        from docsrc.core.doctor import doctor
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"alice","Alice original",namespace="tweet_status",identity="123")
            self.save(lib,"bob","Bob original",namespace="tweet_status",identity="124",author="Bob")
            refresh(lib,"reference",enable=True)
            entries=inventory(lib,"reference")["files"]
            alice=self.notes/"reference"/"views"/"authors"/"Alice"/"2024.md"
            bob=self.notes/"reference"/"views"/"authors"/"Bob"/"2024.md"
            self.assertEqual({p.name for p in alice.parent.parent.iterdir()},{"Alice","Bob"})
            old=alice.read_bytes()
            before=bob.stat()
            unchanged=refresh(lib,"reference",enable=True)
            self.assertEqual(unchanged["written"],0)
            self.assertEqual(unchanged["unchanged"],len(entries))
            self.save(lib,"alice-next","Alice new",namespace="tweet_status",identity="125")
            self.assertIn("Alice new",alice.read_text())
            self.assertEqual((bob.stat().st_ino,bob.stat().st_mtime_ns),(before.st_ino,before.st_mtime_ns))
            identical=alice.with_name("2024 2.md")
            identical.write_bytes(alice.read_bytes())
            stale=alice.with_name("2024 3.md")
            stale.write_bytes(old)
            unknown=alice.with_name("unrelated.md")
            unknown.write_text("personal annotation")
            report=doctor(lib,LOCAL_OWNER,"reference",deep=True,all_findings=True)
            self.assertEqual(report["generated_view_sync_copies"],{"identical":1,"divergent":1})
            self.assertEqual(report["finding_counts"],{"generated_view_sync_conflict":1,"untracked_file":1})
            archived=archive_conflicts(lib,"reference",self.root/"view-archive")
            self.assertEqual(archived["archived_conflicts"],2)
            self.assertFalse(identical.exists())
            self.assertFalse(stale.exists())
            self.assertTrue(unknown.exists())
            self.assertEqual({Path(e["archive"]).read_bytes() for e in archived["files"]},
                             {old,alice.read_bytes()})
            self.assertEqual(doctor(lib,LOCAL_OWNER,"reference",deep=True)["finding_counts"],{"untracked_file":1})

    def test_prune_verifies_survivors_and_references_without_an_archive(self):
        import hashlib
        from docsrc.core.author_views import inventory
        from docsrc.core.commands import Conflict
        from docsrc.core.prune import prune
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            original=Artifact("original","book.pdf","application/pdf",b"original bytes")
            first=self.save(lib,"book","Old book.",(original,),identity="stable")
            old=self.notes/first.markdown_path
            old_bytes=old.read_bytes()
            second=self.save(lib,"book-revision","New book.",(original,),identity="stable")
            self.assertEqual(first.document_id,second.document_id)
            self.assertNotEqual(first.version_id,second.version_id)
            copy=old.with_name(old.stem+" 2.md")
            copy.write_bytes(old_bytes)
            divergent=old.with_name(old.stem+" 3.md")
            divergent.write_text("edited conflict")
            raw=self.notes/"reference/books/raw"
            raw.mkdir(parents=True)
            duplicate=raw/"duplicate.pdf"
            linked=raw/"linked.pdf"
            unique=raw/"unique.pdf"
            duplicate.write_bytes(original.data)
            linked.write_bytes(original.data)
            unique.write_bytes(b"unique source evidence")
            (self.notes/"Personal.md").write_text("[[reference/books/raw/linked.pdf]]")
            refresh(lib,"reference",enable=True)
            view=next(self.notes/e["path"] for e in inventory(lib,"reference")["files"])
            view_copy=view.with_name(view.stem+" 2.md")
            view_copy.write_bytes(view.read_bytes())
            legacy=self.notes/"reference/views/authors/alice.md"
            legacy.parent.mkdir(parents=True,exist_ok=True)
            legacy_data=b"# Old generated index\n"
            legacy.write_bytes(legacy_data)
            (self.state/"legacy-adoption-reference.json").write_text(json.dumps({
                "format":"DocsrcLegacyMigration/v1","collection":"reference",
                "reference_inventory":{"retained":[{"path":legacy.relative_to(self.notes).as_posix(),
                    "classification":"legacy_generated_view","kind":"file",
                    "sha256":hashlib.sha256(legacy_data).hexdigest(),"bytes":len(legacy_data)}]}}))
            expected={p.relative_to(self.notes).as_posix() for p in (copy,duplicate,legacy,view_copy)}
            plan=prune(lib,LOCAL_OWNER,"reference")
            self.assertEqual({e["path"] for e in plan["remove"]},expected,plan)
            self.assertEqual({e["path"] for e in plan["retained"]},
                             {p.relative_to(self.notes).as_posix() for p in (linked,unique,divergent)})
            self.assertTrue(copy.exists())
            (self.notes/"New reference.md").write_text("[["+copy.relative_to(self.notes).as_posix()+"]]")
            with self.assertRaises(Conflict):
                prune(lib,LOCAL_OWNER,"reference",confirm=plan["digest"])
            self.assertTrue(copy.exists())
            (self.notes/"New reference.md").unlink()
            result=prune(lib,LOCAL_OWNER,"reference",confirm=plan["digest"])
            self.assertTrue(result["applied"])
            self.assertTrue(all(not (self.notes/path).exists() for path in expected))
            self.assertTrue(all(p.exists() for p in (linked,unique,divergent,old,view)))
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,first.document_id,version_id=first.version_id),old_bytes)
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],2)
            self.assertEqual(prune(lib,LOCAL_OWNER,"reference")["summary"]["remove_files"],0)

    def test_author_views_and_external_asset_link(self):
        asset=Artifact("media","photo.png","image/png",b"fixture image")
        body=f"Unique annual tweet body.\n\n![[docsrc-asset:{asset.digest}]]\n"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            r=self.save(lib,"tweet",body,(asset,),namespace="tweet_status",identity="123")
            self.assertTrue(refresh(lib,"reference",enable=True)["enabled"])
            annual=next((self.notes/"reference"/"views"/"authors").rglob("2024.md"))
            self.assertIn("Unique annual tweet body.",annual.read_text())
            target=next(a["path"] for a in lib._artifacts(r.version_id) if a["role"]=="media")
            self.assertIn(posixpath.relpath(self.notes/target,annual.parent),annual.read_text())
            result,_=prepare_export(lib,LOCAL_OWNER,ExportOptions(raw=True,output_path=self.root/"export.md"))
            self.assertIn(posixpath.relpath(self.notes/target,self.root),result.markdown)
            withdraw(lib,LOCAL_OWNER,r.document_id,r.version_id)
            self.assertFalse(annual.exists())

    def test_named_roots_and_review_only_author_suggestion(self):
        incoming=self.root/"incoming"
        incoming.mkdir()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            set_root(lib,"reference","incoming",incoming)
            set_value(lib,"reference","author-model","fixture/model")
            set_value(lib,"reference","youtube-audio-fallback","on")
            self.assertEqual(load(lib,"reference")["roots"]["incoming"],str(incoming))
            self.assertTrue(load(lib,"reference")["youtube_audio_fallback"])
            r=self.save(lib,"byline","By Alice Example.\n\nBody.",author="")
            suggestion={"decision":"new","author":"Alice Example","confidence":0.95,
                        "evidence":"By Alice Example."}
            with patch("docsrc.core.author_resolution._request_model",return_value=suggestion) as model:
                result=suggest_author(lib,LOCAL_OWNER,"reference",r.document_id,r.version_id)
                self.assertEqual(result["suggestion"]["proposed_authors"],["Alice Example"])
                self.assertFalse(result["applied"])
                self.assertEqual(model.call_args.args[0],"fixture/model")
            with patch("docsrc.core.author_resolution._request_model",return_value={**suggestion,"evidence":"invented"}):
                self.assertIsNone(suggest_author(lib,LOCAL_OWNER,"reference",r.document_id,r.version_id)["suggestion"])
            self.assertEqual(lib.db.execute("SELECT current_version_id FROM documents WHERE id=?",(r.document_id,)).fetchone()[0],r.version_id)
            h=self.save(lib,"handle",author="@ExactHandle")
            with patch("docsrc.core.author_resolution._request_model",side_effect=AssertionError("must not call")):
                self.assertIsNone(suggest_author(lib,LOCAL_OWNER,"reference",h.document_id,h.version_id)["suggestion"])

    def test_screenshot_audit_and_staged_reprocess(self):
        image=Artifact("original","shot.png","image/png",base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l2sAAAAASUVORK5CYII="))
        evidence=Artifact("screenshot_extraction","result.json","application/json",json.dumps({
            "image_sha256":image.digest,"post":{"author_key":"alice","author":"Alice",
            "timestamp":"2024-05-01","timestamp_raw":"May 1"}}).encode())
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            r=self.save(lib,"shot1",assets=(image,evidence))
            self.save(lib,"shot2",assets=(image,evidence))
            report=audit_screenshots(lib,LOCAL_OWNER,"reference",author="@Alice")
            self.assertEqual(report["split_count"],1)
            self.assertEqual(report["date_count"],2)
            staged=stage_reprocess(lib,LOCAL_OWNER,"reference",r.document_id,r.version_id,"fixture/model","retry-shot")
            self.assertEqual(staged.status,"staged")
            self.assertEqual(lib.db.execute("SELECT current_version_id FROM documents WHERE id=?",(r.document_id,)).fetchone()[0],r.version_id)

    def test_retain_definite_failed_input(self):
        request=AcquisitionRequest("https://example.org/fixture")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.core.intake.produce",side_effect=CoreError("fixture retrieval failure")):
                with self.assertRaises(CoreError):
                    acquire(lib,LOCAL_OWNER,IntakeRequest("failed","reference",AdmissionPolicy.AUTO_SAVE,request))
            s=Staging(lib)
            first=s.retain_failed(LOCAL_OWNER,"reference","failed",request)
            self.assertIsNotNone(first)
            self.assertEqual(first.retrieval,"failed")
            replay=s.retain_failed(LOCAL_OWNER,"reference","failed",request)
            self.assertEqual(first.candidate_id,replay.candidate_id)
            self.assertEqual(lib.db.execute("SELECT count(*) FROM documents").fetchone()[0],0)

    def test_codex_adapter_and_link_diagnostics(self):
        def fake(argv,**kwargs):
            self.assertIn("--ephemeral",argv)
            self.assertIn('permissions.restricted_inference.filesystem={":root"="deny"}',argv)
            self.assertTrue(kwargs["input_path"].read_text().endswith("fixture prompt"))
            raw=b'{"author":"Alice"}'
            (kwargs["cwd"]/"last-message.json").write_bytes(raw)
            return ("\n".join(json.dumps(x) for x in (
                {"type":"thread.started","thread_id":"fixture"},
                {"type":"turn.started"},
                {"type":"item.completed","item":{"type":"agent_message","text":raw.decode()}},
                {"type":"turn.completed","usage":{"input_tokens":20,"output_tokens":10}},
            ))+"\n").encode()
        with patch("dardatech_platform.codex_provider.shutil.which",return_value="/usr/bin/codex"), \
             patch("dardatech_platform.codex_provider.bounded_stdout",side_effect=fake):
            parsed,raw=request_codex("fixture prompt","codex")
            self.assertEqual(parsed,{"author":"Alice"})
            self.assertEqual(raw,b'{"author":"Alice"}')
        paths={"reference/a/note.md","reference/a/other.md","reference/b/same.md","reference/c/same.md"}
        self.assertEqual(list(audit_links("[[./other]] [[same]] [missing](no.md) [web](https://example.org)", 
                                         "reference/a/note.md",paths)),
                         [("ambiguous_local_link","same"),("unresolved_local_link","no.md")])
