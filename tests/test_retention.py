"""Disposable source-retention fixtures, no production filesystem mutations."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.catalog import Catalog
from docsrc.core.commands import Actor, Conflict, CoreError, IntegrityError, IntakeRequest, LOCAL_OWNER, ReviewCommand
from docsrc.core.deletion import delete, plan_delete, withdraw, withdrawn, plan_batch_delete, delete_batch
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.staging import Staging
from docsrc.export.service import ExportOptions, prepare_export


SHARED=Artifact("original","shared.txt","text/plain",b"shared exact bytes")
OBS=Artifact("provider_response","response.json","application/json",b'{"shared":"observation"}')


def packet(key, text, *, assets=(), observations=()):
    return DocumentPacket(DocumentIdentity("fixture",key),DocumentMetadata("Fixture "+key,authors=("Fixture Writer",),
                          tags=("fixture",)),text.encode(),tuple(assets),"full_text",
                          Provenance("fixture",datetime.now(timezone.utc)),tuple(observations))


def save(lib,key,p,*,actor=LOCAL_OWNER,collection="reference",resave_of=None):
    return acquire(lib,actor,IntakeRequest(key,collection,AdmissionPolicy.AUTO_SAVE,p,resave_of))


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.state=self.root/"state"
        self.notes=self.root/"notes"
        initialize(self.state,self.notes)

    def cli(self,*args):
        return subprocess.run([sys.executable,"-m","docsrc","--installation",str(self.state),*args],
                              capture_output=True,check=False)

    def test_withdraw_retains_all_bytes_but_fences_reads_and_saves(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=save(lib,"first",packet("a","older hidden content",assets=(SHARED,),observations=(OBS,)))
            current=save(lib,"current",packet("a","current hidden content",assets=(SHARED,),observations=(OBS,)))
            manifest={r["path"]:(self.notes/r["path"]).read_bytes()
                      for r in db.execute("SELECT path FROM artifacts UNION SELECT path FROM observation_artifacts")}
            with self.assertRaises(Conflict):
                withdraw(lib,LOCAL_OWNER,current.document_id,first.version_id)
            with self.assertRaises(CoreError):
                withdraw(lib,Actor("writer",frozenset({"reference"}),can_save=True),current.document_id,current.version_id)
            result=withdraw(lib,LOCAL_OWNER,current.document_id,current.version_id)
            self.assertEqual(result["status"],"withdrawn")
            self.assertEqual(withdraw(lib,LOCAL_OWNER,current.document_id,current.version_id),result)
            self.assertEqual(lib.list(LOCAL_OWNER),[])
            self.assertEqual(withdrawn(lib,LOCAL_OWNER),[{"document_id":current.document_id,"version_id":current.version_id}])
            with self.assertRaises(CoreError):
                lib.read_markdown(LOCAL_OWNER,current.document_id,version_id=first.version_id)
            with self.assertRaises(CoreError):
                lib.versions(LOCAL_OWNER,current.document_id)
            with self.assertRaises(CoreError):
                lib.receipt(LOCAL_OWNER,"reference","current")
            with self.assertRaises(CoreError):
                lib.read_observation_artifact(LOCAL_OWNER,"reference","first",OBS.role,OBS.name)
            with self.assertRaises(CoreError):
                save(lib,"another",packet("a","new content"))
            with self.assertRaises(CoreError):
                lib.add_alias(LOCAL_OWNER,current.document_id,DocumentIdentity("fixture","new-alias"),"evidence")
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,query="hidden")["items"],[])
            self.assertEqual(Catalog(lib).rebuild(LOCAL_OWNER)["indexed"],0)
            self.assertEqual(Catalog(lib).authors(LOCAL_OWNER)["items"],[])
            report,_=prepare_export(lib,LOCAL_OWNER,ExportOptions())
            self.assertNotIn("hidden content",report.markdown)
            self.assertEqual(db.execute("SELECT count(*) FROM lifecycle_events WHERE kind='withdraw'").fetchone()[0],2)
            for path,content in manifest.items():
                self.assertEqual((self.notes/path).read_bytes(),content)
            plan=plan_delete(lib,LOCAL_OWNER,current.document_id)
            self.assertTrue(plan["can_delete"],plan["blockers"])
            self.assertEqual(delete(lib,LOCAL_OWNER,current.document_id,plan["digest"])["status"],"completed")

    def test_plan_shared_assets_history_observations_and_linked_stage_cleanup(self):
        external=self.root/"external.txt"
        external.write_bytes(SHARED.data)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            private=Artifact("section","section.md","text/markdown",b"exclusive private section")
            a=save(lib,"a",packet("a","First private document",assets=(SHARED,private),observations=(OBS,)))
            updated=save(lib,"a-new",packet("a","Second private document",assets=(SHARED,),observations=(OBS,)))
            duplicate=save(lib,"a-dup",packet("a","Second private document",assets=(SHARED,),observations=(OBS,)))
            self.assertEqual(updated.version_id,duplicate.version_id)
            b=save(lib,"b",packet("b","Surviving document",assets=(SHARED,),observations=(OBS,)))
            alias=DocumentIdentity("fixture","alternate")
            lib.add_alias(LOCAL_OWNER,a.document_id,alias,"verified alias")
            stage=Staging(lib)
            # Existing registries can contain a staged revision of a saved item.
            staged=stage.stage(LOCAL_OWNER,IntakeRequest("stage","reference",AdmissionPolicy.STAGE,
                    replace(packet("a","Private staged replacement"),identity=alias)))
            extra=(self.notes/updated.markdown_path).parent/"personal.md"
            extra.write_bytes(b"untracked personal note")
            before=db.total_changes
            plan=plan_delete(lib,LOCAL_OWNER,a.document_id)
            self.assertEqual(db.total_changes,before)
            self.assertTrue(plan["can_delete"],plan["blockers"])
            self.assertEqual(len(plan["versions"]),2)
            self.assertEqual(len(plan["requests"]),3)
            self.assertEqual([r["id"] for r in plan["candidates"]],[staged.candidate_id])
            shared=[e for e in plan["files"] if e["action"]=="preserve"]
            self.assertEqual({e["sha256"] for e in shared},{SHARED.digest,OBS.digest})
            removed=[e for e in plan["files"] if e["action"]=="delete"]
            result=delete(lib,LOCAL_OWNER,a.document_id,plan["digest"])
            self.assertEqual(result["status"],"completed")
            self.assertEqual(result["versions"],2)
            self.assertEqual(result["preserved_shared_files"],2)
            self.assertEqual(result["discarded_candidates"],1)
            self.assertEqual(delete(lib,LOCAL_OWNER,a.document_id,plan["digest"]),result)
            self.assertEqual([r["document_id"] for r in lib.list(LOCAL_OWNER)],[b.document_id])
            for entry in removed:
                root=self.notes if entry["root"]=="library" else self.state
                self.assertFalse(os.path.lexists(root/entry["path"]))
            for entry in shared:
                self.assertTrue((self.notes/entry["path"]).is_file())
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,b.document_id,b.version_id,SHARED.role,SHARED.name),SHARED.data)
            self.assertEqual(lib.read_observation_artifact(LOCAL_OWNER,"reference","b",OBS.role,OBS.name),OBS.data)
            self.assertEqual(external.read_bytes(),SHARED.data)
            self.assertEqual(extra.read_bytes(),b"untracked personal note")
            self.assertEqual(stage.show(LOCAL_OWNER,staged.candidate_id)["state"],"discarded")
            self.assertEqual(list(i.staging.iterdir()),[])
            self.assertEqual(db.execute("SELECT count(*) FROM versions WHERE document_id=?",(a.document_id,)).fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM document_aliases WHERE document_id=?",(a.document_id,)).fetchone()[0],0)
            self.assertIsNone(db.execute("SELECT plan FROM deletion_operations WHERE document_id=?",(a.document_id,)).fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM deletion_files").fetchone()[0],0)
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,query="private")["items"],[])
            with self.assertRaises(Conflict):
                save(lib,"a",packet("a","First private document"))
            with self.assertRaises(Conflict):
                save(lib,"again",packet("a","Rediscovered content"))
            with self.assertRaises(Conflict):
                save(lib,"alias-new",replace(packet("a","Rediscovered alias"),identity=alias))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_batch_delete_shared_files_and_exact_selection(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            only_batch=Artifact("original","batch.txt","text/plain",b"shared within selected sources only")
            a=save(lib,"a",packet("a","First",assets=(SHARED,only_batch),observations=(OBS,)))
            a=save(lib,"a-next",packet("a","Updated first",assets=(SHARED,only_batch),observations=(OBS,)))
            b=save(lib,"b",packet("b","Second",assets=(SHARED,only_batch),observations=(OBS,)))
            survivor=save(lib,"survivor",packet("c","Keep this",assets=(SHARED,),observations=(OBS,)))
            selection=tuple((r.document_id,r.version_id) for r in (a,b))
            before=db.total_changes
            preview=plan_batch_delete(lib,LOCAL_OWNER,selection)
            self.assertEqual(db.total_changes,before)
            self.assertTrue(preview["can_delete"],preview)
            self.assertEqual(preview["versions"],3)
            manifest=preview["files"]
            self.assertEqual({e["sha256"] for e in manifest if e["action"]=="preserve"},{SHARED.digest,OBS.digest})
            self.assertTrue(any(e["sha256"]==only_batch.digest and e["action"]=="delete" for e in manifest))
            with self.assertRaises(Conflict):
                delete_batch(lib,LOCAL_OWNER,selection[:1],preview["digest"])
            self.assertEqual(len(lib.list(LOCAL_OWNER)),3)
            result=delete_batch(lib,LOCAL_OWNER,selection,preview["digest"])
            self.assertEqual(result["status"],"completed",result)
            self.assertEqual(result["completed"],2)
            self.assertEqual([r["document_id"] for r in lib.list(LOCAL_OWNER)],[survivor.document_id])
            for e in manifest:
                self.assertEqual((self.notes/e["path"]).exists(),e["action"]=="preserve")
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,survivor.document_id,survivor.version_id,SHARED.role,SHARED.name),SHARED.data)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_batch_delete_preflight_blockers_and_interrupted_result(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            a=save(lib,"a",packet("a","First"))
            b=save(lib,"b",packet("b","Second"))
            selection=tuple((r.document_id,r.version_id) for r in (a,b))
            with self.assertRaises(CoreError):
                plan_batch_delete(lib,Actor("writer",frozenset({"reference"}),can_save=True),selection)
            with self.assertRaises(ValueError):
                plan_batch_delete(lib,LOCAL_OWNER,selection+selection[:1])
            preview=plan_batch_delete(lib,LOCAL_OWNER,selection)
            target=self.notes/b.markdown_path
            original=target.read_bytes()
            target.write_bytes(b"external edit")
            blocked=plan_batch_delete(lib,LOCAL_OWNER,selection)
            self.assertFalse(blocked["can_delete"])
            with self.assertRaises(Conflict):
                delete_batch(lib,LOCAL_OWNER,selection,preview["digest"])
            with self.assertRaises(Conflict):
                delete_batch(lib,LOCAL_OWNER,selection,blocked["digest"])
            self.assertEqual(len(lib.list(LOCAL_OWNER)),2)
            target.write_bytes(original)
            preview=plan_batch_delete(lib,LOCAL_OWNER,selection)
            from docsrc.core import deletion
            original_delete=deletion.delete
            def fail_second(library,actor,document_id,digest,collection):
                if document_id==b.document_id:
                    raise Conflict("fixture interrupted")
                return original_delete(library,actor,document_id,digest,collection)
            with patch("docsrc.core.deletion.delete",side_effect=fail_second):
                result=delete_batch(lib,LOCAL_OWNER,selection,preview["digest"])
            self.assertEqual(result["status"],"partial")
            self.assertEqual(result["completed"],1)
            self.assertEqual([r["status"] for r in result["items"]],["completed","failed"])
            self.assertEqual([r["document_id"] for r in lib.list(LOCAL_OWNER)],[b.document_id])

    def test_stale_plan_and_edited_missing_symlink_hardlink_files(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            a=save(lib,"a",packet("a","Original content",assets=(SHARED,)))
            plan=plan_delete(lib,LOCAL_OWNER,a.document_id)
            b=save(lib,"b",packet("b","New shared owner",assets=(SHARED,)))
            with self.assertRaisesRegex(Conflict,"stale"):
                delete(lib,LOCAL_OWNER,a.document_id,plan["digest"])
            path=self.notes/a.markdown_path
            original=path.read_bytes()
            path.write_bytes(b"human edit")
            edited=plan_delete(lib,LOCAL_OWNER,a.document_id)
            self.assertFalse(edited["can_delete"])
            with self.assertRaises(Conflict):
                delete(lib,LOCAL_OWNER,a.document_id,edited["digest"])
            self.assertEqual(path.read_bytes(),b"human edit")
            path.unlink()
            self.assertFalse(plan_delete(lib,LOCAL_OWNER,a.document_id)["can_delete"])
            outside=self.root/"outside.md"
            outside.write_bytes(original)
            path.symlink_to(outside)
            self.assertFalse(plan_delete(lib,LOCAL_OWNER,a.document_id)["can_delete"])
            path.unlink()
            os.link(outside,path)
            self.assertFalse(plan_delete(lib,LOCAL_OWNER,a.document_id)["can_delete"])
            path.unlink()
            path.write_bytes(original)
            self.assertTrue(plan_delete(lib,LOCAL_OWNER,a.document_id)["can_delete"])
            self.assertEqual(outside.read_bytes(),original)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),2)

    def test_delete_settles_only_the_independent_reviews_linked_to_the_document(self):
        from docsrc.core import delivery, transient

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            staging=Staging(lib)
            delivery.create_subscription(lib,LOCAL_OWNER,"reference","forward-review","from_now")
            target=save(lib,"saved",packet("target","Saved document"))
            related=staging.stage(LOCAL_OWNER,IntakeRequest("stage-target","reference",AdmissionPolicy.STAGE,
                packet("target","Related staged revision")))
            other=staging.stage(LOCAL_OWNER,IntakeRequest("stage-other","reference",AdmissionPolicy.STAGE,
                packet("other","Independent staged item")))
            related_args=(lib,LOCAL_OWNER,"reference",related.candidate_id,related.revision,"related-forward")
            other_args=(lib,LOCAL_OWNER,"reference",other.candidate_id,other.revision,"other-forward")
            for args in (related_args,other_args):
                with (patch.object(transient,"_admit_packets",side_effect=OSError("interrupted before approval")),
                      self.assertRaises(OSError)):
                    transient.review(*args)
            plan=plan_delete(lib,LOCAL_OWNER,target.document_id)
            self.assertTrue(plan["can_delete"],plan["blockers"])
            self.assertEqual([r["request_id"] for r in plan["pending_independent_reviews"]],["related-forward"])
            result=delete(lib,LOCAL_OWNER,target.document_id,plan["digest"])
            self.assertEqual(result["discarded_candidates"],1)
            self.assertEqual(staging.show(LOCAL_OWNER,related.candidate_id)["state"],"discarded")
            self.assertEqual(staging.show(LOCAL_OWNER,other.candidate_id)["state"],"inbox")
            self.assertEqual([r[0] for r in db.execute("SELECT request_id FROM delivery_ext_reviews")],["other-forward"])
            with self.assertRaisesRegex(Conflict,"revoked by source deletion"):
                transient.review(*related_args)
            self.assertEqual(transient.review(*other_args)["status"],"delivery_approved")

    def test_delete_revokes_unfinished_approval_for_a_published_promotion(self):
        from docsrc.core import transient

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            candidate=Staging(lib).stage(LOCAL_OWNER,IntakeRequest("stage-promoted","reference",AdmissionPolicy.STAGE,
                packet("promoted","Library write can finish before its review receipt.")))
            args=(lib,LOCAL_OWNER,"reference",candidate.candidate_id,candidate.revision,"promoted-approval")
            with (patch.object(transient,"_forward_result",side_effect=OSError("interrupted after publication")),
                  self.assertRaises(OSError)):
                transient.review(*args,disposition="save_and_forward")
            document,=lib.list(LOCAL_OWNER)
            plan=plan_delete(lib,LOCAL_OWNER,document["document_id"])
            self.assertTrue(plan["can_delete"],plan["blockers"])
            self.assertEqual([r["request_id"] for r in plan["pending_independent_reviews"]],["promoted-approval"])
            delete(lib,LOCAL_OWNER,document["document_id"],plan["digest"])
            self.assertFalse(db.execute("SELECT 1 FROM delivery_ext_reviews").fetchone())
            with self.assertRaisesRegex(Conflict,"revoked by source deletion"):
                transient.review(*args,disposition="save_and_forward")

    def test_quarantine_restart_and_reappearing_path_protection(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            a=save(lib,"a",packet("a","Exact document"))
            plan=plan_delete(lib,LOCAL_OWNER,a.document_id)
            with patch("docsrc.core.deletion.os.unlink",side_effect=OSError("fixture interruption")):
                with self.assertRaisesRegex(IntegrityError,"fenced"):
                    delete(lib,LOCAL_OWNER,a.document_id,plan["digest"])
            op=db.execute("SELECT * FROM deletion_operations").fetchone()
            self.assertEqual(op["status"],"pending")
            self.assertEqual(lib.list(LOCAL_OWNER),[])
            row=db.execute("SELECT * FROM deletion_files").fetchone()
            self.assertEqual(row["phase"],"quarantined")
            path=self.notes/a.markdown_path
            self.assertFalse(path.exists())
            path.write_bytes(b"new human edit")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with self.assertRaisesRegex(IntegrityError,"reappeared"):
                lib.recover()
            self.assertEqual(path.read_bytes(),b"new human edit")
            preserved=self.root/"preserved.md"
            path.rename(preserved)
            result=delete(lib,LOCAL_OWNER,a.document_id,plan["digest"])
            self.assertEqual(result["status"],"completed")
            self.assertEqual(preserved.read_bytes(),b"new human edit")
            self.assertEqual(list((self.notes/".docsrc").glob("delete-*")),[])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_restart_after_private_directories_removed_before_registry_commit(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            a=save(lib,"a",packet("a","Saved"))
            candidate=Staging(lib).stage(LOCAL_OWNER,IntakeRequest("stage","reference",AdmissionPolicy.STAGE,
                                  packet("a","Staged replacement")))
            plan=plan_delete(lib,LOCAL_OWNER,a.document_id)
            self.assertTrue(plan["can_delete"],plan["blockers"])
            with patch("docsrc.core.deletion._purge_registry",side_effect=OSError("fixture interruption")):
                with self.assertRaises(OSError):
                    delete(lib,LOCAL_OWNER,a.document_id,plan["digest"])
            self.assertEqual(list(i.staging.iterdir()),[])
            self.assertEqual(db.execute("SELECT count(*) FROM deletion_files WHERE phase<>'done'").fetchone()[0],0)
            self.assertEqual(Staging(lib).show(LOCAL_OWNER,candidate.candidate_id)["state"],"discarding")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            lib.recover()
            self.assertEqual(delete(lib,LOCAL_OWNER,a.document_id,plan["digest"])["status"],"completed")
            self.assertEqual(Staging(lib).show(LOCAL_OWNER,candidate.candidate_id)["state"],"discarded")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_multi_output_group_revoked_without_deleting_surviving_child(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            command=IntakeRequest("feed","reference",AdmissionPolicy.AUTO_SAVE,AcquisitionRequest("https://example.org/feed"))
            with patch("docsrc.core.intake.produce",return_value=(packet("a","Deleted output"),packet("b","Surviving output"))):
                group=acquire(lib,LOCAL_OWNER,command)
            a,b=group.items
            plan=plan_delete(lib,LOCAL_OWNER,a.document_id)
            self.assertTrue(plan["can_delete"],plan["blockers"])
            self.assertEqual(len(plan["groups"]),1)
            delete(lib,LOCAL_OWNER,a.document_id,plan["digest"])
            self.assertEqual(lib.receipt(LOCAL_OWNER,"reference",b.request_id).version_id,b.version_id)
            self.assertIn(b"Surviving output",lib.read_markdown(LOCAL_OWNER,b.document_id))
            with patch("docsrc.core.intake.produce",side_effect=AssertionError("revoked group must not fetch")):
                with self.assertRaises(Conflict):
                    acquire(lib,LOCAL_OWNER,command)
            with self.assertRaises(Conflict):
                lib.receipt(LOCAL_OWNER,"reference",a.request_id)
            self.assertEqual(db.execute("SELECT count(*) FROM acquisition_groups").fetchone()[0],0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_mixed_staged_candidate_blocks_deletion(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            a=save(lib,"a",packet("a","Saved"))
            staged=acquire(lib,LOCAL_OWNER,IntakeRequest("feed","reference",AdmissionPolicy.STAGE,
                                                        AcquisitionRequest("https://example.org/feed")))
            with patch("docsrc.core.staging.produce",return_value=(packet("a","A"),packet("b","Unrelated"))):
                ready=stage.review(LOCAL_OWNER,ReviewCommand("acquire",staged.candidate_id,staged.revision,"acquire"))
            plan=plan_delete(lib,LOCAL_OWNER,a.document_id)
            self.assertFalse(plan["can_delete"])
            self.assertTrue(any("mixed staged candidate" in b for b in plan["blockers"]))
            self.assertEqual(stage.show(LOCAL_OWNER,ready.candidate_id)["output_count"],2)
            stage.review(LOCAL_OWNER,ReviewCommand("discard",ready.candidate_id,ready.revision,"discard"))
            self.assertTrue(plan_delete(lib,LOCAL_OWNER,a.document_id)["can_delete"])

    def test_explicit_resave_is_fresh_and_scoped(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            value=packet("a","Original document")
            a=save(lib,"old",value)
            plan=plan_delete(lib,LOCAL_OWNER,a.document_id)
            delete(lib,LOCAL_OWNER,a.document_id,plan["digest"])
            with self.assertRaises(Conflict):
                save(lib,"auto",value)
            with self.assertRaises(CoreError):
                save(lib,"no-grant",value,actor=Actor("writer",frozenset({"reference"}),can_save=True),resave_of=a.document_id)
            with self.assertRaises(Conflict):
                save(lib,"wrong",packet("b","Unrelated"),resave_of=a.document_id)
            fresh=save(lib,"new",value,resave_of=a.document_id)
            self.assertNotEqual(fresh.document_id,a.document_id)
            self.assertNotEqual(fresh.version_id,a.version_id)
            self.assertEqual(save(lib,"new",value,resave_of=a.document_id),fresh)
            with self.assertRaises(Conflict):
                save(lib,"old",value)
            with db:
                db.execute("INSERT INTO collections VALUES ('other')")
            other=Actor("other",frozenset({"other"}),can_save=True,can_delete=True)
            same=save(lib,"same",value,actor=other,collection="other")
            self.assertNotEqual(same.document_id,fresh.document_id)
            with self.assertRaises(CoreError):
                plan_delete(lib,LOCAL_OWNER,same.document_id,"other")

    def test_cli_confirm_delete_suppress_and_resave_local_input(self):
        original=self.root/"input.txt"
        original.write_bytes(b"CLI source bytes")
        first=self.cli("add",str(original),"--request-id","cli-old")
        self.assertEqual(first.returncode,0,first.stderr)
        receipt=json.loads(first.stdout)
        plan=self.cli("delete",receipt["source_id"],"--plan")
        self.assertEqual(plan.returncode,0,plan.stderr)
        digest=json.loads(plan.stdout)["digest"]
        deleted=self.cli("delete",receipt["source_id"],"--confirm",digest)
        self.assertEqual(deleted.returncode,0,deleted.stderr)
        self.assertEqual(json.loads(deleted.stdout)["status"],"completed")
        self.assertNotEqual(self.cli("add",str(original),"--request-id","auto").returncode,0)
        fresh=self.cli("add",str(original),"--resave-deleted",receipt["source_id"],"--request-id","cli-new")
        self.assertEqual(fresh.returncode,0,fresh.stderr)
        new=json.loads(fresh.stdout)
        self.assertNotEqual(new["source_id"],receipt["source_id"])
        self.assertEqual(original.read_bytes(),b"CLI source bytes")
        self.assertEqual(self.cli("add",str(original),"--resave-deleted",receipt["source_id"],"--request-id","cli-new").returncode,0)
        self.assertNotEqual(self.cli("add",str(original),"--request-id","cli-old").returncode,0)


if __name__=="__main__":
    unittest.main()
