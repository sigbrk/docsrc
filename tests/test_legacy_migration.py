"""Offline legacy schema fixtures and non-destructive migration assertions."""
from __future__ import annotations
from datetime import datetime,timezone
from pathlib import Path
import base64
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.commands import CoreError,Conflict,LOCAL_OWNER,IntakeRequest
from docsrc.core.installation import initialize,open_installation
from docsrc.core.library import Library
from docsrc.core.legacy_migration import migrate
from docsrc.core.models import Artifact,DocumentPacket,DocumentMetadata,Provenance,DocumentIdentity,AdmissionPolicy
from docsrc.core.catalog import Catalog,Selection
from docsrc.core.obsidian import local_embed,public_preview
from docsrc.core.intake import acquire

PNG=base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l2sAAAAASUVORK5CYII=")
WHEN="2024-03-02T12:30:00+00:00"
URL="https://x.com/alice/status/123"
def digest(data):return hashlib.sha256(data).hexdigest()


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.vault=self.root/"old-vault"
        self.vault.mkdir()
        (self.vault/".obsidian").mkdir()
        self.dbpath=self.vault/"reference"/".ingest"/"index.sqlite"
        self.dbpath.parent.mkdir(parents=True)
        with sqlite3.connect(self.dbpath) as db:
            db.executescript((Path(__file__).parent/"fixtures"/"legacy-ingest-schema.sql").read_text())
        self.state=self.root/"state"
        self.library=self.vault/"Docsrc"
        initialize(self.state,self.library)

    def write(self,rel,data):
        p=self.vault/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data);return p

    def insert(self,table,**row):
        with sqlite3.connect(self.dbpath) as db:
            db.execute("INSERT INTO "+table+"("+",".join(row)+") VALUES ("+",".join("?" for _ in row)+")",tuple(row.values()))

    def document(self):
        raw=b"original PDF bytes not reparsed"
        rel="reference/documents/paper.md"
        source="reference/documents/raw/paper.pdf"
        note=b'---\ntype: document\ntitle: "Old paper"\nauthor: "Alice"\ntags: [research]\n---\n# Old paper\n\nExact old text.\n\n[[reference/documents/raw/paper.pdf|Original]]\n'
        self.write(rel,note);self.write(source,raw)
        self.insert("ingest_files",kind="document",sha256=digest(raw),raw_path=source,processed_at=WHEN,
                    processor="document-pdf:v2",output_path=rel,raw_root="vault",raw_relpath="paper.pdf")
        self.insert("note_tags",note_path=rel,tag="history",origin="markdown")
        self.insert("author_source_index",note_path=rel,mtime_ns=1,size_bytes=len(note),source_kind="document",
                    author_key="alice",author_display="Alice",title="Old paper",source_date="2024",
                    indexed_at=WHEN)
        return rel,note,raw

    def tweet(self):
        rel="reference/tweets/posts/canonical.md";alias="reference/tweets/posts/alias.md"
        note=b'---\nauthor: Alice\nauthor_key: alice\ntweet_url: https://x.com/alice/status/123\ntweet_date_iso: 2024-03-02T12:30\n---\n# Tweet by Alice\n\n> An archived tweet.\n\n![[reference/tweets/assets/photo.png|600]]\n'
        self.write(rel,note);self.write(alias,b"Alias note with an annotation.\n")
        media="reference/tweets/assets/photo.png";self.write(media,PNG)
        shot="reference/tweets/raw/shot.png";self.write(shot,PNG+b"shot")
        capture={"schema_version":1,"status_id":"123","tweet_url":URL,
                 "normalized":{"url":URL,"tweet_text":"An archived tweet."},
                 "capture":{"media":[{"local_path":media,"sha256":digest(PNG)}]}}
        data=json.dumps(capture).encode()
        capname="live-123-"+digest(data)+".json";cap="reference/tweets/raw/"+capname
        self.write(cap,data)
        self.insert("tweet_note_index",note_path=rel,mtime_ns=1,size_bytes=len(note),source_kind="plugin",
                    author="Alice",handle="@alice",author_key="alice",timestamp_minute="2024-03-02T12:30",
                    timestamp_date="2024-03-02",year="2024",sortkey="2024-03-02T12:30",
                    display_date="Mar 2, 2024",tweet_url=URL,status_id="123",text="An archived tweet.",indexed_at=WHEN)
        self.insert("tweet_catalog",note_path=rel,author="Alice",handle="@alice",year="2024",display_date="Mar 2, 2024",
                    source_kind="plugin",tweet_url=URL,text="An archived tweet.",author_key="alice")
        self.insert("tweet_aliases",alias_path=alias,canonical_path=rel,reason="same-status-id")
        self.insert("tweet_live_captures",sha256=digest(data),source_path=cap,status_id="123",author_key="alice",
                    timestamp_date="2024-03-02",text="An archived tweet.")
        self.insert("tweet_capture_refs",note_path=rel,name=capname)
        self.insert("tweet_source_links",screenshot_sha256=digest(PNG+b"shot"),source_path=shot,note_path=rel,
                    match_reason="same text",similarity=1)
        self.insert("tweet_evidence",source_kind="live",source_id=digest(data),source_path=cap,note_path=rel)
        self.insert("tweet_evidence",source_kind="screenshot",source_id=digest(PNG+b"shot"),source_path=shot,note_path=rel)
        return rel,note,data

    def test_legacy_live_thread_refresh_preserves_nested_quotes_and_exact_accepted_bytes(self):
        from docsrc.core.author_views import refresh
        from docsrc.core.semantic_notes import restore_current
        from docsrc.core.tweet_presentation import render_note
        rel="reference/tweets/posts/legacy-thread.md"
        media="reference/tweets/assets/photo.png"
        self.write(media,PNG)
        def node(sid,handle,text):
            return {"id":sid,"url":f"https://x.com/{handle}/status/{sid}","text":text,
                    "lang":"en","author":{"screen_name":handle,"name":handle}}
        thread=[node("121","alice","Own earlier post\n\nSecond paragraph."),
                node("122","other","Other participant."),
                node("123","alice","Selected post.")]
        thread[-1]["quote"]=node("120","third","Quoted third-party post.")
        posts=["Own earlier post\n\nSecond paragraph.","Other participant.",
               "Selected post.\n\n![["+media+"|600]]\n\n> [!quote] Quoting @third\n> Quoted third-party post."]
        prefix="\n\n".join("\n".join("> "+line for line in post.split("\n")) for post in posts)
        tail="\n\nUnrelated annotation with > and ![["+media+"|600]].\n\n[View source]("+URL+")\n"
        raw=("---\nauthor: Alice\nauthor_key: alice\ntweet_url: "+URL+
             "\ntweet_date_iso: 2024-03-02T12:30\n---\n# Tweet by Alice\n\n"+prefix+tail).encode()
        self.write(rel,raw)
        payload={"schema_version":1,"status_id":"123","tweet_url":URL,
                 "normalized":{"url":URL,"author_screen_name":"alice","tweet_text":"Selected post.",
                               "thread_texts":posts},
                 "capture":{"provider":"fxtwitter","requested_url":URL,
                            "responses":[{"url":"https://api.fxtwitter.com/2/thread/123",
                                          "response":{"code":200,"status":thread[-1],"thread":thread}}],
                            "media":[{"local_path":media,"sha256":digest(PNG)}]}}
        data=json.dumps(payload).encode()
        name="live-123-"+digest(data)+".json"
        self.write("reference/tweets/raw/"+name,data)
        self.insert("tweet_note_index",note_path=rel,mtime_ns=1,size_bytes=len(raw),source_kind="plugin",
                    author="Alice",handle="@alice",author_key="alice",timestamp_minute="2024-03-02T12:30",
                    timestamp_date="2024-03-02",year="2024",sortkey="2024-03-02T12:30",
                    display_date="Mar 2, 2024",tweet_url=URL,status_id="123",text="Selected post.",indexed_at=WHEN)
        self.insert("tweet_capture_refs",note_path=rel,name=name)
        self.use_vault_root()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            opts={"vault":self.vault,"in_place":True}
            plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertTrue(plan["can_apply"],plan["issues"])
            receipt=migrate(lib,LOCAL_OWNER,"reference",apply=True,confirm=plan["digest"],**opts)["imported"][0]
            sid,vid=receipt["document_id"],receipt["version_id"]
            accepted=lib.read_markdown(LOCAL_OWNER,sid)
            self.assertEqual(accepted,raw)
            with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no fetch")):
                result=refresh(lib,"reference",enable=True,refresh_notes=True)
            self.assertEqual(result["tweet_notes_updated"],1)
            self.assertEqual(result["tweet_notes_unmatched"],0)
            visible=(self.vault/rel).read_bytes()
            self.assertIn(b"\nOwn earlier post\n\nSecond paragraph.",visible)
            self.assertIn(b"\n> Other participant.",visible)
            self.assertIn(b"\nSelected post.\n\n![[reference/tweets/assets/photo.png|600]]",visible)
            self.assertIn(b"\n> [!quote] Quoting @third\n> Quoted third-party post.",visible)
            self.assertTrue(visible.endswith(tail.encode()))
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,sid),accepted)
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],1)
            second=refresh(lib,"reference",enable=True,refresh_notes=True)
            self.assertEqual(second["tweet_notes_updated"],0)
            self.assertEqual((self.vault/rel).read_bytes(),visible)
            self.assertTrue(restore_current(lib,"reference",sid,vid))
            self.assertEqual((self.vault/rel).read_bytes(),accepted)

    def test_legacy_live_capture_prefix_conflicts_and_unknown_threads_are_not_rewritten(self):
        from docsrc.core.tweet_presentation import _legacy_live
        from unittest.mock import Mock
        lib=Mock()
        identity={"status_id":"123","author_key":"alice","text":"Own post"}
        capture={"schema_version":1,"status_id":"123","tweet_url":URL,
                 "normalized":{"url":URL,"author_screen_name":"alice","tweet_text":"Own post",
                               "thread_texts":["Own post"]},
                 "capture":{}}
        artifact={"role":"legacy_capture","name":"capture.json","sha256":"0"*64,"path":"fixture","size":0}
        with patch("docsrc.core.tweet_presentation._json",return_value=capture):
            self.assertEqual(_legacy_live(lib,[artifact],"> Own post\n\nPersonal annotation.\n",None,identity,[]),
                             "Own post\n\nPersonal annotation.\n")
            for body in ("> Own post changed\n","> Own post\n> Additional unknown paragraph\n"):
                self.assertIsNone(_legacy_live(lib,[artifact],body,None,identity,[]))
            capture["normalized"]["thread_texts"]=["Own post","Unknown author"]
            body="> Own post\n\n> Unknown author\n"
            self.assertEqual(_legacy_live(lib,[artifact],body,None,identity,[]),body)
            capture["normalized"]["thread_texts"]=["Own post"]
            capture["normalized"]["author_screen_name"]="other"
            body="> Own post\n"
            self.assertEqual(_legacy_live(lib,[artifact],body,None,identity,[]),body)

    def test_legacy_capture_refuses_unexplained_unquoted_suffix_and_repeated_status_text(self):
        from docsrc.core.tweet_presentation import _captured_post, _legacy_live
        from unittest.mock import Mock
        self.assertIsNone(_captured_post("> Own post\n>\n> ![[photo.png]]\n>\n> Unknown paragraph.",
                                        {"Own post"},structured=True))
        one={"id":"122","url":"https://x.com/other/status/122","text":"Repeated",
             "author":{"screen_name":"other"}}
        two={"id":"123","url":URL,"text":"Repeated","author":{"screen_name":"alice"}}
        capture={"schema_version":1,"status_id":"123","tweet_url":URL,
                 "normalized":{"url":URL,"author_screen_name":"alice","tweet_text":"Repeated",
                               "thread_texts":["Repeated","Repeated"]},
                 "capture":{"provider":"fxtwitter","responses":[{"url":"https://api.fxtwitter.com/2/thread/123",
                             "response":{"code":200,"status":two,"thread":[one,two]}}]}}
        artifact={"role":"legacy_capture","name":"capture.json","sha256":"0"*64,"path":"fixture","size":0}
        with patch("docsrc.core.tweet_presentation._json",return_value=capture):
            identity={"status_id":"123","author_key":"alice","text":"Repeated"}
            body="> Repeated\n\n> Repeated\n"
            self.assertEqual(_legacy_live(Mock(),[artifact],body,None,identity,[]),body)
            from docsrc.core.tweet_presentation import _legacy
            identity_artifact={"role":"legacy_tweet_identity","name":"identity.json"}
            with patch("docsrc.core.tweet_presentation._json",side_effect=lambda _,a:
                       identity if a["role"]=="legacy_tweet_identity" else capture):
                self.assertEqual(_legacy(Mock(),[identity_artifact,artifact],body,None,[]),body)

    def test_legacy_markdown_nested_wrapper_uses_exact_current_focal_text(self):
        from docsrc.core.tweet_presentation import _legacy_live, _legacy_markdown_body
        from unittest.mock import Mock
        identity={"status_id":"123","author_key":"alice","text":"Exact focal text.\n\nSecond paragraph."}
        capture={"schema_version":1,"status_id":"123","tweet_url":URL,
                 "normalized":{"url":URL,"author_screen_name":"alice","tweet_text":"Earlier archived wording."},
                 "capture":{"provider":"legacy_markdown","responses":[]}}
        artifact={"role":"legacy_capture","name":"capture.json"}
        heading="# Tweet by Alice\n\n"
        own="Exact focal text.\n\nSecond paragraph.\n\n![[reference/tweets/assets/photo.png|600]]"
        quote="> [!quote] Quoting @other\n> Quoted third-party text.\n> \n> Second quoted paragraph."
        plain=own+"\n\n"+quote
        old="\n".join("> "+line for line in plain.split("\n"))
        suffix="\n\n[View original]("+URL+")\n\nPersonal annotation.\n"
        body=heading+old+suffix
        with patch("docsrc.core.tweet_presentation._json",return_value=capture):
            matched=[]
            self.assertEqual(_legacy_live(Mock(),[artifact],body,None,identity,matched),
                             heading+plain+suffix)
            self.assertTrue(matched)
            self.assertIsNone(_legacy_markdown_body(body,"Different text."))
            self.assertIsNone(_legacy_markdown_body(body.replace("> Exact focal text.","> Wrong focal text."),identity["text"]))
            self.assertIsNone(_legacy_markdown_body(body.replace("> > Second quoted paragraph.",
                                                                "> Unknown unquoted participant."),identity["text"]))
            self.assertIsNone(_legacy_markdown_body(body.replace("> ![[","> Unverified text.\n> ![["),identity["text"]))
            self.assertIsNone(_legacy_markdown_body(body.replace("# Tweet by Alice","# Personal heading"),identity["text"]))
            capture["normalized"]["author_screen_name"]="other"
            self.assertEqual(_legacy_live(Mock(),[artifact],body,None,identity,[]),body)

    def test_archived_media_only_thread_matches_exact_bindings_and_original_spacing(self):
        from docsrc.core.tweet_presentation import _legacy_live
        from unittest.mock import Mock
        def node(sid,text,author,media=None):
            result={"id":sid,"url":f"https://x.com/{author}/status/{sid}",
                    "author":{"screen_name":author},"text":text,"lang":"en"}
            if media:
                result["media"]={"photos":[{"url":media}]}
            return result
        u1,u2="https://pbs.twimg.com/media/one.jpg","https://pbs.twimg.com/media/two.jpg"
        p1,p2="reference/tweets/assets/one.jpg","reference/tweets/assets/two.jpg"
        thread=[node("123","Focal text.","alice"),node("124","","alice",u1),node("125","","other",u2)]
        posts=["Focal text.","\n\n![["+p1+"|600]]","\n\n![["+p2+"|600]]"]
        capture={"schema_version":1,"status_id":"123","tweet_url":URL,
                 "normalized":{"url":URL,"author_screen_name":"alice","tweet_text":"Focal text.","thread_texts":posts},
                 "capture":{"provider":"fxtwitter","responses":[{"url":"https://api.fxtwitter.com/2/thread/123",
                            "response":{"code":200,"status":thread[0],"thread":thread}}],
                            "media":[{"url":u1,"local_path":p1},{"url":u2,"local_path":p2}]}}
        identity={"status_id":"123","author_key":"alice","text":"Focal text."}
        artifact={"role":"legacy_capture","name":"capture.json"}
        heading="# Tweet by Alice\n\n"
        body=heading+"\n".join("> "+line for line in "\n\n".join(posts).split("\n"))+"\n\n[View original]("+URL+")\n"
        with patch("docsrc.core.tweet_presentation._json",return_value=capture):
            matched=[]
            rendered=_legacy_live(Mock(),[artifact],body,None,identity,matched)
            self.assertTrue(matched)
            self.assertIn("\nFocal text.\n",rendered)
            self.assertIn("\n![["+p1+"|600]]",rendered)
            self.assertIn("\n> ![["+p2+"|600]]",rendered)
            self.assertTrue(rendered.endswith("\n\n[View original]("+URL+")\n"))
            capture["capture"]["media"][1]["url"]="https://pbs.twimg.com/media/different.jpg"
            self.assertEqual(_legacy_live(Mock(),[artifact],body,None,identity,[]),body)

    def test_confirmed_import_alias_and_evidence_idempotent_and_source_unchanged(self):
        doc,note,raw=self.document()
        tweet,tw,cap=self.tweet()
        before={str(p.relative_to(self.vault)):digest(p.read_bytes()) for p in (self.vault/"reference").rglob("*") if p.is_file()}
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.core.intake.produce",side_effect=AssertionError("migration must not retrieve or extract")):
                plan=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault)
                self.assertTrue(plan["can_apply"],plan["issues"])
                self.assertEqual(len(plan["entries"]),2)
                self.assertEqual(lib.list(LOCAL_OWNER),[])
                result=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault,apply=True,confirm=plan["digest"])
                self.assertEqual(len(result["imported"]),2)
                replay=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault,apply=True,confirm=plan["digest"])
                self.assertEqual([x["version_id"] for x in result["imported"]],[x["version_id"] for x in replay["imported"]])
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],2)
            by_note={r["legacy_note"]:r for r in result["imported"]}
            d=by_note[doc];t=by_note[tweet]
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,d["document_id"],d["version_id"],"legacy_note","paper.md"),note)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,d["document_id"],d["version_id"],"original","paper.pdf"),raw)
            text=lib.read_markdown(LOCAL_OWNER,d["document_id"]).decode()
            self.assertIn("Exact old text.",text)
            self.assertNotIn("[[reference/documents/raw/paper.pdf",text)
            self.assertEqual(db.execute("SELECT external_id FROM documents WHERE id=?",(t["document_id"],)).fetchone()[0],"123")
            roles={a["role"] for a in lib._artifacts(t["version_id"])}
            self.assertTrue({"legacy_capture","legacy_alias","original","media","legacy_registry"}<=roles)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,t["document_id"],t["version_id"],"legacy_note","canonical.md"),tw)
            self.assertEqual(len(Catalog(lib).rows(LOCAL_OWNER,Selection(tags=("history",)),"reference")),1)
        after={str(p.relative_to(self.vault)):digest(p.read_bytes()) for p in (self.vault/"reference").rglob("*") if p.is_file()}
        self.assertEqual(before,after)

    def use_vault_root(self):
        # The copy-import fixtures have an empty nested test installation.
        # Remove only that disposable fixture before binding the actual vault.
        import shutil
        shutil.rmtree(self.library)
        self.state=self.root/"adopted-state"
        self.library=self.vault
        initialize(self.state,self.vault)

    def test_in_place_adoption_keeps_paths_bytes_dedup_and_revision_history(self):
        from docsrc.core.corpus_audit import snapshot,compare
        from docsrc.core.representation import read_packet
        from docsrc.core.metadata_edit import MetadataEdit,correct_metadata
        from docsrc.core.deletion import plan_delete
        from docsrc.core.models import AcquisitionRequest
        from docsrc.core.author_views import refresh
        doc,note,raw=self.document()
        tweet,tw,cap=self.tweet()
        self.write("reference/.ingest/backups/tweets/old\nbackup.md",b"historical backup")
        self.write("reference/views/authors/old.md",b"legacy generated page")
        self.write("reference/documents/raw/unassociated.pdf",b"unindexed raw input")
        personal=self.write("Personal Folder/Note.md",("[["+doc+"]]\n").encode())
        self.use_vault_root()
        before=snapshot(self.vault)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            opts={"vault":self.vault,"in_place":True}
            plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertTrue(plan["can_apply"],plan["issues"])
            self.assertEqual(plan["mode"],"in_place")
            self.assertEqual(len(plan["entries"]),2)
            self.assertTrue(compare(before,snapshot(self.vault))["ok"])
            self.assertEqual(plan["reference_inventory"]["counts"]["legacy_generated_view"],1)
            self.assertEqual(plan["reference_inventory"]["counts"]["retained_unassociated_raw_or_sidecar"],1)
            result=migrate(lib,LOCAL_OWNER,"reference",**opts,apply=True,confirm=plan["digest"])
            self.assertTrue(result["migration_complete"])
            self.assertEqual(result["verification"]["active_sources"],2)
            self.assertEqual(result["verification"]["legacy_state_artifact_paths"],[])
            self.assertEqual(Path(result["legacy_database_archive"]["path"]).read_bytes(),self.dbpath.read_bytes())
            self.assertTrue(compare(before,snapshot(self.vault))["ok"])
            self.assertEqual(personal.read_bytes(),("[["+doc+"]]\n").encode())
            replay=migrate(lib,LOCAL_OWNER,"reference",**opts,apply=True,confirm=plan["digest"])
            self.assertEqual(result["imported"],replay["imported"])
            by_note={r["legacy_note"]:r for r in result["imported"]}
            d=by_note[doc];t=by_note[tweet]
            self.assertEqual(d["markdown_path"],doc)
            self.assertEqual(t["markdown_path"],tweet)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,d["document_id"]),note)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,t["document_id"]),tw)
            paths={a["role"]:a["path"] for a in lib._artifacts(d["version_id"])}
            self.assertEqual(paths["original"],"reference/documents/raw/paper.pdf")
            self.assertNotIn("legacy_note",paths)
            self.assertIn("docsrc-asset:"+digest(raw),read_packet(lib,d["document_id"],d["version_id"]).markdown.decode())
            tpaths={a["role"]:a["path"] for a in lib._artifacts(t["version_id"])}
            self.assertEqual(tpaths["media"],"reference/tweets/assets/photo.png")
            self.assertEqual(tpaths["legacy_alias"],"reference/tweets/posts/alias.md")
            self.assertTrue(tpaths["legacy_capture"].startswith("reference/tweets/raw/"))
            with patch("docsrc.core.intake.produce",side_effect=AssertionError("already-adopted tweet should not refetch")):
                dupe=acquire(lib,LOCAL_OWNER,IntakeRequest("adopted-tweet-reuse","reference",AdmissionPolicy.AUTO_SAVE,
                                                           AcquisitionRequest(URL,profile="tweet")))
                self.assertEqual(dupe.status,"duplicate")
                self.assertEqual(dupe.document_id,t["document_id"])
                result=local_embed(lib,LOCAL_OWNER,"reference",URL,action="save",request_id="adopted-embed",
                                   expected_installation=i.id,media="all",vault=self.vault,note="Personal Folder/Note.md")
                self.assertEqual(result["vault_path"],tweet)
                self.assertIn("../reference/tweets/assets/photo.png",result["markdown"])
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],2)
            # Explicit edits use native versioning but do not move the note.
            edit=correct_metadata(lib,LOCAL_OWNER,MetadataEdit(d["document_id"],d["version_id"],"adopted-edit",title="Updated title"))
            self.assertEqual(edit.markdown_path,doc)
            self.assertIn(b'Updated title',(self.vault/doc).read_bytes())
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,d["document_id"],version_id=d["version_id"]),note)
            self.assertEqual(next(a["path"] for a in lib._artifacts(edit.version_id) if a["role"]=="original"),
                             "reference/documents/raw/paper.pdf")
            self.assertIn("Updated title",read_packet(lib,d["document_id"],edit.version_id).metadata.title)
            self.assertTrue(plan_delete(lib,LOCAL_OWNER,d["document_id"])["can_delete"])
            pages=refresh(lib,"reference",enable=True)
            self.assertTrue(pages["enabled"])
            self.assertTrue(any("photo.png" in p.read_text() for p in (self.vault/"reference"/"views"/"authors").rglob("*.md")))
            self.assertEqual((self.vault/"reference/views/authors/old.md").read_bytes(),b"legacy generated page")

    def test_in_place_recovers_moved_raw_and_capture_bytes_without_rewriting_legacy_paths(self):
        from docsrc.core.corpus_audit import snapshot,compare
        doc,note,raw=self.document()
        tweet,tw,cap=self.tweet()
        original=self.vault/"reference/documents/raw/paper.pdf"
        backup=self.vault/"reference/.ingest/backups/documents/old-paper.pdf"
        backup.parent.mkdir(parents=True)
        original.rename(backup)
        old=self.vault/"reference/tweets/raw/shot.png"
        moved=old.with_name("renamed-shot.png")
        old.rename(moved)
        original_capture=next((self.vault/"reference/tweets/raw").glob("live-*.json"))
        new_capture=original_capture.with_name("renamed-capture.json")
        original_capture.rename(new_capture)
        self.use_vault_root()
        before=snapshot(self.vault)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            opts={"vault":self.vault,"in_place":True}
            plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertTrue(plan["can_apply"],plan["issues"])
            recovered=[x for entry in plan["entries"] for x in entry.get("recovered_evidence",[])]
            self.assertEqual({x["sha256"] for x in recovered},{digest(raw),digest(PNG+b"shot"),digest(cap)})
            applied=migrate(lib,LOCAL_OWNER,"reference",**opts,apply=True,confirm=plan["digest"])
            self.assertTrue(applied["migration_complete"])
            d=next(x for x in applied["imported"] if x["legacy_note"]==doc)
            t=next(x for x in applied["imported"] if x["legacy_note"]==tweet)
            self.assertTrue(next(a["path"] for a in lib._artifacts(d["version_id"]) if a["role"]=="original").startswith(".docsrc/assets/"))
            self.assertEqual(next(a["path"] for a in lib._artifacts(t["version_id"]) if a["role"]=="original"),moved.relative_to(self.vault).as_posix())
            self.assertEqual(next(a["path"] for a in lib._artifacts(t["version_id"]) if a["role"]=="legacy_capture"),new_capture.relative_to(self.vault).as_posix())
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,d["document_id"]),note)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,t["document_id"]),tw)
        self.assertTrue(compare(before,snapshot(self.vault))["ok"])

    def test_missing_evidence_reports_hash_and_never_masks_a_present_mismatch(self):
        doc,note,raw=self.document()
        original=self.vault/"reference/documents/raw/paper.pdf"
        original.unlink()
        self.use_vault_root()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            opts={"vault":self.vault,"in_place":True}
            plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertFalse(plan["can_apply"])
            self.assertIn("missing legacy evidence",str(plan["issues"]))
            self.assertIn(digest(raw),str(plan["issues"]))
            self.write("reference/documents/raw/renamed.pdf",raw)
            original.write_bytes(b"wrong original bytes")
            plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertFalse(plan["can_apply"])
            self.assertIn("hash differs",str(plan["issues"]))
            self.assertEqual(lib.list(LOCAL_OWNER),[])

    def test_reconcile_stale_preserves_notes_and_archives_deleted_ledger_rows(self):
        from docsrc.core.corpus_audit import snapshot,compare
        from docsrc.core.representation import read_packet
        doc,note,raw=self.document()
        tweet,tw,cap=self.tweet()
        (self.vault/"reference/documents/raw/paper.pdf").unlink()
        (self.vault/"reference/tweets/raw/shot.png").unlink()
        stale="reference/transcripts/video/deleted.md"
        self.insert("ingest_files",kind="video",sha256=digest(b"old video"),raw_path="reference/transcripts/raw/deleted.mp4",
                    processed_at=WHEN,processor="video",output_path=stale)
        self.use_vault_root()
        before=snapshot(self.vault)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            opts={"vault":self.vault,"in_place":True}
            strict=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertFalse(strict["can_apply"])
            opts["reconcile_stale"]=True
            plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertTrue(plan["can_apply"],plan["issues"])
            self.assertEqual({e["note"] for e in plan["entries"]},{doc,tweet})
            self.assertEqual([x["note"] for x in plan["reconciliation"]["missing_notes"]],[stale])
            self.assertEqual(plan["reconciliation"]["archived_unmapped_accepted"]["processed_inputs"],1)
            missing=plan["reconciliation"]["missing_evidence"]
            self.assertEqual({x["sha256"] for x in missing},{digest(raw),digest(PNG+b"shot")})
            result=migrate(lib,LOCAL_OWNER,"reference",**opts,apply=True,confirm=plan["digest"])
            self.assertTrue(result["migration_complete"])
            self.assertEqual(len(result["imported"]),2)
            d=next(x for x in result["imported"] if x["legacy_note"]==doc)
            t=next(x for x in result["imported"] if x["legacy_note"]==tweet)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,d["document_id"]),note)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,t["document_id"]),tw)
            packet=read_packet(lib,d["document_id"],d["version_id"])
            self.assertEqual(packet.identity,DocumentIdentity("file",digest(raw)))
            self.assertNotIn("original",{a.role for a in packet.assets})
            evidence=json.loads(next(a.data for a in packet.assets if a.role=="legacy_registry"))
            self.assertEqual(evidence["missing_evidence"][0]["sha256"],digest(raw))
            archive=Path(result["legacy_database_archive"]["path"])
            self.assertEqual(archive.read_bytes(),self.dbpath.read_bytes())
            self.assertEqual(len(migrate(lib,LOCAL_OWNER,"reference",**opts,apply=True,confirm=plan["digest"])["imported"]),2)
        self.assertTrue(compare(before,snapshot(self.vault))["ok"])
        self.assertFalse((self.vault/stale).exists())

    def test_reconcile_stale_retains_both_same_file_representations(self):
        from docsrc.core.corpus_audit import snapshot,compare
        from docsrc.core.representation import read_packet
        doc,note,raw=self.document()
        book="reference/books/paper.md"
        book_note=b"# A separate book representation\n"
        self.write(book,book_note)
        self.insert("ingest_files",kind="book",sha256=digest(raw),raw_path="reference/books/raw/paper.pdf",
                    raw_root="vault",raw_relpath="paper.pdf",processed_at=WHEN,output_path=book)
        self.use_vault_root()
        before=snapshot(self.vault)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            opts={"vault":self.vault,"in_place":True}
            strict=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertFalse(strict["can_apply"])
            self.assertIn("same native identity",str(strict["issues"]))
            opts["reconcile_stale"]=True
            plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertTrue(plan["can_apply"],plan["issues"])
            decision=plan["reconciliation"]["shared_file_identities"][0]
            self.assertEqual(decision["primary"],doc)
            self.assertEqual(decision["additional"],[book])
            result=migrate(lib,LOCAL_OWNER,"reference",**opts,apply=True,confirm=plan["digest"])
            self.assertEqual(len(result["imported"]),2)
            records={x["legacy_note"]:x for x in result["imported"]}
            for rel,body in ((doc,note),(book,book_note)):
                self.assertEqual(lib.read_markdown(LOCAL_OWNER,records[rel]["document_id"]),body)
            d=read_packet(lib,records[doc]["document_id"],records[doc]["version_id"])
            b=read_packet(lib,records[book]["document_id"],records[book]["version_id"])
            self.assertEqual(d.identity,DocumentIdentity("file",digest(raw)))
            self.assertEqual(b.identity.namespace,"legacy_ingest")
            self.assertEqual(json.loads(next(a.data for a in b.assets if a.role=="legacy_registry"))["shared_file_identity"]["external_id"],digest(raw))
            for receipt in records.values():
                originals=[a for a in lib._artifacts(receipt["version_id"]) if a["role"]=="original"]
                self.assertEqual(len(originals),1)
                self.assertEqual(originals[0]["path"],"reference/documents/raw/paper.pdf")
            self.assertEqual(len(migrate(lib,LOCAL_OWNER,"reference",**opts,apply=True,confirm=plan["digest"])["imported"]),2)
        self.assertTrue(compare(before,snapshot(self.vault))["ok"])

    def test_reconcile_stale_does_not_bypass_hash_mismatch_or_external_read_failure(self):
        from docsrc.core import legacy_migration
        from docsrc.core.commands import IntegrityError
        book="reference/books/external.md"
        data=b"an externally retained book"
        self.write(book,b"# Book\n\nExtracted text.\n")
        external=self.root/"external"
        external.mkdir()
        original=external/"book.pdf"
        original.write_bytes(data)
        self.insert("ingest_files",kind="book",sha256=digest(data),raw_path="library:book.pdf",
                    raw_root="library",raw_relpath="book.pdf",output_path=book,processed_at=WHEN)
        self.use_vault_root()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            opts={"vault":self.vault,"in_place":True,"reconcile_stale":True,"roots":["library="+str(external)]}
            read=legacy_migration.read_regular
            attempts=[]
            def hydrated(path,*args):
                if path==original:
                    attempts.append(path)
                    if len(attempts)==1:
                        raise IntegrityError("file changed while reading or exceeds limit")
                return read(path,*args)
            with patch("docsrc.core.legacy_migration.read_regular",side_effect=hydrated):
                plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
                self.assertTrue(plan["can_apply"],plan["issues"])
                self.assertGreaterEqual(len(attempts),2)
            def broken(path,*args):
                if path==original:
                    raise IntegrityError("file changed while reading or exceeds limit")
                return read(path,*args)
            with patch("docsrc.core.legacy_migration.read_regular",side_effect=broken):
                plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
                self.assertFalse(plan["can_apply"])
                self.assertIn(str(original),str(plan["issues"]))
            original.write_bytes(b"corrupt or changed")
            plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertFalse(plan["can_apply"])
            self.assertIn("hash differs",str(plan["issues"]))
            self.assertEqual(lib.list(LOCAL_OWNER),[])

    def test_in_place_cli_checks_audit_and_refuses_changed_plan(self):
        from docsrc.core.corpus_audit import snapshot,write_json
        doc,note,_=self.document()
        self.use_vault_root()
        before=snapshot(self.vault)
        baseline=write_json(self.root/"baseline.json",before,self.vault)
        cmd=[sys.executable,"-m","docsrc","--installation",str(self.state),"migrate-legacy",
             "--vault",str(self.vault),"--in-place"]
        from docsrc.core.installation import require_migration_ready
        with open_installation(self.state) as (i,db):
            with self.assertRaises(Conflict):
                require_migration_ready(i)
        run=subprocess.run(cmd+["--plan"],capture_output=True,text=True)
        self.assertEqual(run.returncode,0,run.stderr)
        plan=json.loads(run.stdout)
        self.write("reference/.ignored-by-git",b"unexpected addition")
        rejected=subprocess.run(cmd+["--apply","--confirm",plan["digest"],"--baseline",str(baseline),
                                     "--audit-dir",str(self.root/"blocked-audit")],capture_output=True,text=True)
        self.assertNotEqual(rejected.returncode,0)
        (self.vault/"reference/.ignored-by-git").unlink()
        run=subprocess.run(cmd+["--apply","--confirm",plan["digest"],"--baseline",str(baseline),
                                "--audit-dir",str(self.root/"adopt-audit")],capture_output=True,text=True)
        self.assertEqual(run.returncode,0,run.stderr)
        result=json.loads(run.stdout)
        self.assertTrue(result["migration_complete"])
        self.assertTrue(result["reference_audit"]["ok"])
        self.assertEqual(result["reference_audit"]["counts"],{"added":0,"removed":0,"modified":0})
        self.assertEqual((self.vault/doc).read_bytes(),note)

    def test_multiline_unicode_legacy_tweet_and_extensionless_catalog(self):
        rel,note,_=self.tweet()
        renamed="reference/tweets/posts/Bala 🧤 - the ledger story just got 10x worse\nit's not just (1).md"
        (self.vault/rel).rename(self.vault/renamed)
        with sqlite3.connect(self.dbpath) as db:
            for table in ("tweet_note_index","tweet_capture_refs","tweet_source_links","tweet_evidence"):
                db.execute("UPDATE "+table+" SET note_path=? WHERE note_path=?",(renamed,rel))
            # Original refresh_tweet_catalog stores an extensionless path.
            db.execute("UPDATE tweet_catalog SET note_path=? WHERE note_path=?",(renamed[:-3],rel))
            db.execute("UPDATE tweet_aliases SET canonical_path=? WHERE canonical_path=?",(renamed,rel))
        # Dotted stems must have .md appended, not their suffix replaced.
        other="reference/tweets/posts/Other\tauthor - version 2.0.md"
        self.write(other,b"---\nauthor: Other\ntweet_url: https://x.com/other/status/456\n---\nA second tweet.\n")
        self.insert("tweet_catalog",note_path=other[:-3],author="Other",handle="@other",year="unknown",
                    display_date="",source_kind="plugin",tweet_url="https://x.com/other/status/456",text="A second tweet.")
        from docsrc.core.corpus_audit import snapshot,compare
        before=snapshot(self.vault)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            plan=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault)
            self.assertTrue(plan["can_apply"],plan["issues"])
            self.assertEqual({x["note"] for x in plan["entries"]},{renamed,other})
            self.assertEqual(plan["unmapped"]["tweet_catalog"],[])
            result=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault,apply=True,confirm=plan["digest"])
            receipt=next(x for x in result["imported"] if x["legacy_note"]==renamed)
            assets=lib._artifacts(receipt["version_id"])
            original=next(x for x in assets if x["role"]=="legacy_note")
            self.assertEqual(original["name"],digest(note)+".md")
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,receipt["document_id"],receipt["version_id"],
                                               "legacy_note",original["name"]),note)
            evidence=next(x for x in assets if x["role"]=="legacy_registry")
            data=json.loads(lib.read_artifact(LOCAL_OWNER,receipt["document_id"],receipt["version_id"],
                                              "legacy_registry",evidence["name"]))
            self.assertEqual(data["rows"]["tweet_catalog"][0]["note_path"],renamed[:-3])
        self.assertTrue(compare(before,snapshot(self.vault))["ok"])
        self.assertEqual((self.vault/renamed).read_bytes(),note)

    def test_invalid_rows_and_alias_cycles_are_aggregated(self):
        good,_,_=self.document()
        self.tweet()
        for path in ("../escaped","reference/tweets/posts/../escape","reference/tweets/posts/nul\x00name"):
            self.insert("tweet_catalog",note_path=path,year="unknown",display_date="",source_kind="plugin")
        a="reference/tweets/posts/cycle-a.md"
        b="reference/tweets/posts/cycle-b.md"
        self.write(a,b"A");self.write(b,b"B")
        self.insert("tweet_aliases",alias_path=a,canonical_path=b,reason="broken")
        self.insert("tweet_aliases",alias_path=b,canonical_path=a,reason="broken")
        self.insert("note_tags",note_path="reference/tweets/posts/missing.md",tag="test")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            plan=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault)
            self.assertFalse(plan["can_apply"])
            self.assertIn(good,{e["note"] for e in plan["entries"]})
            self.assertIn("reference/tweets/posts/canonical.md",{e["note"] for e in plan["entries"]})
            self.assertEqual(len(plan["unmapped"]["tweet_catalog"]),3)
            self.assertEqual(len(plan["unmapped"]["tweet_aliases"]),2)
            self.assertEqual(len([x for x in plan["issues"] if x.get("table")=="tweet_catalog"]),3)
            self.assertIn("cycle in legacy tweet_aliases",str(plan["issues"]))
            self.assertIn("missing.md",str(plan["issues"]))
            self.assertEqual(lib.list(LOCAL_OWNER),[])

    def test_marked_sidecar_and_plural_raw_category(self):
        self.document()
        self.write("reference/documents/assets/paper/.ingest-generated",b"")
        self.write("reference/documents/assets/paper/sections/chapter.md",b"# Chapter\n")
        raw=b"another original"
        self.write("reference/books/raw/book.pdf",raw)
        book="reference/books/book.md"
        self.write(book,b"# Book\n")
        self.insert("ingest_files",kind="book",sha256=digest(raw),raw_path="reference/books/raw/book.pdf",
                    output_path=book,processed_at=WHEN,raw_root="vault",raw_relpath="book.pdf")
        self.insert("raw_source_index",category="books",root_name="vault",relpath="book.pdf",
                    size_bytes=len(raw),mtime_ns=1,sha256=digest(raw),indexed_at=WHEN)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            plan=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault)
            self.assertTrue(plan["can_apply"],plan["issues"])
            result=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault,apply=True,confirm=plan["digest"])
            doc=next(x for x in result["imported"] if x["legacy_note"]=="reference/documents/paper.md")
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,doc["document_id"],doc["version_id"],"section","chapter.md"),b"# Chapter\n")

    def test_cli_apply_automatically_audits_full_reference(self):
        self.document()
        # Not an indexed file: the integrity guard still checks its bytes.
        self.write("reference/.ignored-by-git",b"preserve")
        from docsrc.core.corpus_audit import snapshot,write_json
        baseline=write_json(self.root/"baseline.json",snapshot(self.vault),self.vault)
        cmd=[sys.executable,"-m","docsrc","--installation",str(self.state),
             "migrate-legacy","--vault",str(self.vault)]
        result=subprocess.run(cmd+["--plan"],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        plan=json.loads(result.stdout)
        directory=self.root/"migration-audit"
        result=subprocess.run(cmd+["--apply","--confirm",plan["digest"],"--baseline",str(baseline),
                                    "--audit-dir",str(directory)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        report=json.loads(result.stdout)
        self.assertTrue(report["reference_audit"]["ok"])
        self.assertEqual(report["reference_audit"]["counts"],{"added":0,"removed":0,"modified":0})
        self.assertTrue((directory/"before.json").exists())
        self.assertTrue((directory/"after.json").exists())
        self.assertTrue((directory/"diff.json").exists())
        self.assertIn(".ignored-by-git",json.loads((directory/"before.json").read_text())["entries"])

    def test_changed_plan_missing_hash_conflict(self):
        rel,note,raw=self.document()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            plan=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault)
            self.write(rel,note+b"edit")
            with self.assertRaisesRegex(Conflict,"plan changed"):
                migrate(lib,LOCAL_OWNER,"reference",vault=self.vault,apply=True,confirm=plan["digest"])
            self.write("reference/documents/raw/paper.pdf",b"bad")
            blocked=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault)
            self.assertFalse(blocked["can_apply"])
            self.assertIn("hash differs",str(blocked["issues"]))
            self.assertEqual(lib.list(LOCAL_OWNER),[])

    def test_failed_input_frozen_without_processing(self):
        data=b"failed text";rel="reference/documents/raw/failure.txt"
        self.write(rel,data)
        self.insert("ingest_files",kind="document",sha256=digest(data),raw_path=rel,processor="old",
                    error="old failure",failure_count=1)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            plan=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault,stage_failed=True)
            self.assertTrue(plan["can_apply"],plan["issues"])
            self.assertEqual(len(plan["failed_entries"]),1)
            with patch("docsrc.core.intake.produce",side_effect=AssertionError("no extraction")):
                applied=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault,stage_failed=True,apply=True,confirm=plan["digest"])
            self.assertEqual(applied["staged_failures"][0]["status"],"staged")
            self.assertEqual(lib.list(LOCAL_OWNER),[])

    def test_external_book_root_and_unsupported_screenshot_date(self):
        books=self.root/"external-books";books.mkdir()
        data=b"book";(books/"book.pdf").write_bytes(data)
        book="reference/books/book.md"
        self.write(book,b"---\ntype: book\n---\n# Old book\n\nBook contents.\n")
        self.insert("ingest_files",kind="book",sha256=digest(data),raw_path="external:book.pdf",
                    output_path=book,processed_at=WHEN,raw_root="external",raw_relpath="book.pdf")
        fp="a"*64
        rel="reference/tweets/posts/screenshot.md"
        self.write(rel,b"---\nauthor: Alice\nauthor_key: alice\nsource_type: screenshot\n"
                   b"tweet_date_iso: 2024-05-01\ningest_fingerprint: "+fp.encode()+b"\n---\n# Screenshot\n\nTweet.\n")
        shot="reference/tweets/raw/screen.png";self.write(shot,PNG)
        self.insert("tweets",fingerprint=fp,author="Alice",handle="@alice",author_key="alice",
                    timestamp_iso="2024-05-01",timestamp_raw="May 1",text="Tweet.",
                    first_seen_at=WHEN,updated_at=WHEN)
        self.insert("tweet_note_fingerprints",note_path=rel,fingerprint=fp)
        self.insert("tweet_sources",fingerprint=fp,screenshot_sha256=digest(PNG),source_path=shot)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            blocked=migrate(lib,LOCAL_OWNER,"reference",vault=self.vault)
            self.assertFalse(blocked["can_apply"])
            opts={"vault":self.vault,"roots":["external="+str(books)]}
            plan=migrate(lib,LOCAL_OWNER,"reference",**opts)
            self.assertTrue(plan["can_apply"],plan["issues"])
            result=migrate(lib,LOCAL_OWNER,"reference",**opts,apply=True,confirm=plan["digest"])
            record=next(x for x in lib.list(LOCAL_OWNER) if x["namespace"]=="tweet_screenshot")
            self.assertIsNone(record["metadata"]["published_at"])


class ObsidianBridgeTest(unittest.TestCase):
    def test_preview_and_save_replay_scoped_stage(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);state=root/"state";vault=root/"vault";vault.mkdir()
            initialize(state,vault/"Docsrc")
            media=Artifact("media","photo.png","image/png",PNG)
            packet=DocumentPacket(DocumentIdentity("tweet_status","123"),DocumentMetadata("Tweet by Alice",source_url=URL,authors=("Alice",)),
                ("Tweet body.\n\n![[docsrc-asset:"+media.digest+"]]\n").encode(),(media,),"partial",
                Provenance("fixture",datetime.now(timezone.utc)))
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                with patch("docsrc.core.obsidian.tweet",return_value=packet) as provider:
                    preview=public_preview(URL)
                    self.assertEqual(preview["status_id"],"123")
                    self.assertEqual(provider.call_args.kwargs,{"media_mode":"all","preview":True})
                self.assertEqual(lib.list(LOCAL_OWNER),[])
                opts={"action":"save","request_id":"plugin-one","expected_installation":i.id,"media":"all","vault":vault,"note":"notes/test.md"}
                with patch("docsrc.core.intake.produce",return_value=packet) as provider:
                    result=local_embed(lib,LOCAL_OWNER,"reference",URL,**opts)
                    replay=local_embed(lib,LOCAL_OWNER,"reference",URL,**opts)
                    self.assertEqual(result,replay)
                    self.assertEqual(provider.call_count,1)
                self.assertTrue(result["vault_path"].startswith("Docsrc/reference/"))
                self.assertIn("../Docsrc/reference/tweets/assets/",result["markdown"])
                with self.assertRaises(Conflict):
                    local_embed(lib,LOCAL_OWNER,"reference",URL,**{**opts,"expected_installation":"0"*32})
                staged=local_embed(lib,LOCAL_OWNER,"reference","https://x.com/i/status/456",
                    action="stage",request_id="stage-plugin",expected_installation=i.id,media="none")
                self.assertEqual(staged["status"],"staged")
                self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
