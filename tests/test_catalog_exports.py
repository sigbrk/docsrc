"""Registry-backed metadata, search and original corpus export behavior."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.catalog import Catalog, Selection, KINDS, FILE_TYPES
from docsrc.core.commands import Actor, Conflict, CoreError, IntegrityError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.metadata_edit import MetadataEdit, correct_metadata
from docsrc.core.search_query import PLATFORM_SITES
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, sha256
from docsrc.export.service import ExportOptions, prepare_export, commit_checkpoint


def packet(key: str, title: str, body: str, *, authors=(), tags=(), published=None) -> DocumentPacket:
    original=Artifact("original",key+".txt","text/plain",body.encode())
    return DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(title,authors=tuple(authors),tags=tuple(tags),
                          published_at=published),body.encode(),(original,),"full_text",
                          Provenance("supplied-document",datetime.now(timezone.utc)))


class CatalogExportTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.state=self.root/"state"
        self.notes=self.root/"notes"
        initialize(self.state,self.notes)

    def save(self,library,request_id,p,actor=LOCAL_OWNER,collection="reference"):
        return library.save(actor,IntakeRequest(request_id,collection,AdmissionPolicy.AUTO_SAVE,p))

    def cli(self,*args):
        return subprocess.run([sys.executable,"-m","docsrc","--installation",str(self.state),*args],
                              capture_output=True,check=False)

    def test_long_article_title_outranks_short_mentions_before_pagination(self):
        from docsrc.acquisition.supplied import snapshot_packet
        title="Stellar self-regulation - by Casey Writer"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            article=snapshot_packet(DocumentMetadata(title,"https://letter.substack.com/p/stellar"),
                "article_extract",Artifact("original","browser.txt","text/plain",b"Many paragraphs. "*3000),
                Provenance("browser-supplied",datetime.now(timezone.utc)))
            saved=self.save(lib,"article",article)
            for n in range(26):
                self.save(lib,str(n),packet(str(n),f"Comment {n} about Stellar self-regulation",title,published="2025-04-01"))
        with open_installation(self.state) as (i,db):
            catalog=Catalog(Library(i,db))
            for query in ("stellar","Stellar self-regulation",title,'"Stellar self-regulation"'):
                page=catalog.search(LOCAL_OWNER,query=query,limit=25)
                self.assertEqual(page["total"],27)
                self.assertEqual(page["items"][0]["document_id"],saved.document_id,query)
                ids=[r["document_id"] for r in page["items"]+catalog.search(LOCAL_OWNER,query=query,offset=25)["items"]]
                self.assertEqual(len(set(ids)),27)
            dated=catalog.search(LOCAL_OWNER,query="stellar",sort="newest",limit=1)
            self.assertNotEqual(dated["items"][0]["document_id"],saved.document_id)

    def test_bookmark_count_is_independent_of_preview_and_bookmark_search(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            catalog=Catalog(lib)
            for index in range(6):
                body="Neutrino fixture" if index==5 else "Ordinary fixture"
                saved=self.save(lib,str(index),packet(str(index),f"Fixture {index}",body))
                catalog.set_bookmark(LOCAL_OWNER,"reference",saved.document_id,True)
            self.save(lib,"other",packet("other","Other fixture","Neutrino fixture"))
            self.assertEqual(catalog.bookmark_count(LOCAL_OWNER,"reference"),6)
            self.assertEqual(len(catalog.recent_bookmarks(LOCAL_OWNER,"reference",5)),5)
            result=catalog.search(LOCAL_OWNER,query="neutrino",bookmarked=True)
            self.assertEqual([row["metadata"]["title"] for row in result["items"]],["Fixture 5"])

    def test_dashboard_book_list_omits_body_without_reading_markdown(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            book=replace(packet("book","A book","Book contents"),provenance=Provenance("native-epub",datetime.now(timezone.utc)))
            saved=self.save(lib,"book",book)
            with patch.object(lib,"read_markdown",side_effect=AssertionError("unexpected book read")):
                result=Catalog(lib).search(LOCAL_OWNER,dashboard_preview=lambda *_: self.fail("book preview"))["items"][0]
            self.assertEqual(result["document_id"],saved.document_id)
            self.assertEqual(result["kind"],"book")
            self.assertEqual(result["metadata"]["title"],"A book")
            self.assertEqual(result["version_count"],1)
            self.assertNotIn("preview",result)
            self.assertIn(b"Book contents",lib.read_markdown(LOCAL_OWNER,saved.document_id))

    def test_library_autocomplete_includes_known_paths_and_is_collection_scoped(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);catalog=Catalog(lib)
            self.save(lib,"alice",packet("alice","Research","Some research",authors=("Alice",),tags=("finance/credit",)))
            catalog.configure_vocabulary(LOCAL_OWNER,("unused/topic",))
            with db:db.execute("INSERT INTO collections VALUES ('private')")
            private=Actor("private",frozenset({"private"}),can_save=True)
            self.save(lib,"private",packet("private","Private","Private material",authors=("Private Author",),tags=("secret/topic",)),private,"private")
            common={"kinds":list(KINDS),"file_types":list(FILE_TYPES),"available_kinds":["document"],
                    "available_file_types":[".txt"],"websites":[],"platforms":PLATFORM_SITES}
            self.assertEqual(catalog.suggestions(LOCAL_OWNER),
                {**common,"authors":["Alice"],"tags":["finance","finance/credit","unused","unused/topic"]})
            self.assertEqual(catalog.suggestions(private,"private"),
                {**common,"authors":["Private Author"],"tags":["secret","secret/topic"]})
            with self.assertRaises(CoreError):
                catalog.suggestions(private,"reference")

    def test_author_identity_suggestions_and_original_file_type_filters(self):
        from docsrc.acquisition.tweet import tweet
        from test_twitter_timeline import node
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);catalog=Catalog(lib)
            for sid,name in ((42,"Harem Finacer"),(43,"Harem Finance"),(44,"Harem Financer")):
                focal=node(sid,author="haremfinacer")
                focal["author"]["name"]=name
                record=Artifact("tweet_record","timeline-content.json","application/json",json.dumps(focal).encode())
                self.save(lib,str(sid),tweet(focal["url"],record=record,include_thread=False,media_mode="none"))
            pdf=replace(packet("pdf","PDF","PDF text"),assets=(Artifact("original","report.PDF","application/pdf",b"%PDF-test"),))
            book=replace(pdf,identity=DocumentIdentity("file","book-pdf"),provenance=Provenance("native-pdf-book",datetime.now(timezone.utc)))
            first=self.save(lib,"pdf",pdf);second=self.save(lib,"book",book)
            self.save(lib,"plain",packet("plain","Plain","Plain text"))
            suggestions=catalog.suggestions(LOCAL_OWNER,profile_names={"haremfinacer":"Current X profile"})
            self.assertEqual(set(suggestions["available_kinds"]),{"tweet","document","book"})
            self.assertEqual(set(suggestions["available_file_types"]),{".pdf",".txt"})
            names=suggestions["authors"]
            self.assertEqual(len(names),1)
            self.assertTrue(names[0].endswith("(@haremfinacer)"))
            self.assertTrue({"Harem Finacer","Harem Finance","Harem Financer","Current X profile"}
                            <= set(suggestions["author_aliases"][names[0]]))
            self.assertEqual(suggestions["author_values"][names[0]],"@haremfinacer")
            self.assertEqual(len(catalog.search(LOCAL_OWNER,Selection(author=(names[0],)))["items"]),3)
            self.assertEqual({r["document_id"] for r in catalog.search(LOCAL_OWNER,Selection(kind=("file:.pdf",)))["items"]},{first.document_id,second.document_id})
            self.assertEqual([r["document_id"] for r in catalog.search(LOCAL_OWNER,Selection(kind=("book",)))["items"]],[second.document_id])
            self.assertEqual(len(catalog.search(LOCAL_OWNER,Selection(kind=("file:.txt","tweet")))["items"]),4)

    def test_post_order_is_independent_of_capture_order(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            # A backfill captures the latest post first. Wall times have different offsets.
            for name,stamp in [("latest","2026-01-01T09:00:00Z"),("early","2026-01-01T10:00:00+02:00"),("unknown",None)]:
                self.save(lib,name,packet(name,name,"fixture",published=stamp))
            def titles(sort):
                return [Catalog(lib).search(LOCAL_OWNER,query="sort:"+sort,limit=1,offset=n)["items"][0]["metadata"]["title"]
                        for n in range(3)]
            self.assertEqual(titles("newest"),["latest","early","unknown"])
            self.assertEqual(titles("oldest"),["early","latest","unknown"])
            self.assertEqual(titles("captured-newest"),["unknown","early","latest"])
            self.assertEqual(titles("captured-oldest"),["latest","early","unknown"])

    def test_combined_query_terms_exclusions_and_paging(self):
        from dataclasses import replace
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            for key,author,text in [("a","Alice Smith","blue sky"),("b","Bob","blue ocean sky"),("c","Chris","sky")]:
                item=packet(key,key,text,authors=(author,),tags=("news","daily"),published="2025-02-01")
                item=replace(item,metadata=replace(item.metadata,source_url="https://sub.example.org/"+key))
                self.save(lib,key,item)
            def count(query):
                return Catalog(lib).search(LOCAL_OWNER,query=query,limit=1)["total"]
            self.assertEqual(count('blue sky'),2)
            self.assertEqual(count('"blue sky"'),1)
            self.assertEqual(count('from:"Alice Smith" from:Bob -from:Chris site:example.org'),2)
            self.assertEqual(count('sky -blue'),1)
            self.assertEqual(count('sky -from:Bob -tag:other type:document tag:daily tag:news'),2)
            self.assertEqual(count('indexed:false since:2025-02-01 until:2025-02-01 sort:oldest'),3)
            self.assertEqual(count('website:https://sub.example.org/a -site:other.net -is:repost'),3)
            self.assertEqual(count('-type:document'),0)
            self.assertEqual(count('is:bookmarked'),0)
            self.assertEqual(count('added:7d'),3)
            for invalid in ('unknown:field','since:2025-02-30','indexed:maybe','sort:random','from:'):
                with self.assertRaises(ValueError):
                    count(invalid)

    def test_search_current_only_scope_nested_tags_and_date_precision(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first",packet("a","First","obsolete phrase",authors=("Alice",),
                            tags=("#History/WW1","Research"),published="2024"))
            second=self.save(lib,"second",packet("b","Second","new material",authors=("Bob",),
                             tags=("history/ww2",),published="2025-03"))
            updated=self.save(lib,"update",packet("a","First updated","revised material",authors=("Alice",),
                              tags=("history/ww1","research"),published="2024"))
            self.assertEqual(first.document_id,updated.document_id)
            self.assertNotEqual(first.version_id,updated.version_id)
            c=Catalog(lib)
            self.assertEqual(c.search(LOCAL_OWNER,query="obsolete")["items"],[])
            self.assertEqual(len(c.search(LOCAL_OWNER,query="material")["items"]),2)
            result=c.search(LOCAL_OWNER,Selection(author=("ALICE",),tags=("history","research"),since="2024-06",until="2024-07"))
            self.assertEqual([r["document_id"] for r in result["items"]],[first.document_id])
            self.assertEqual(result["items"][0]["year"],"2024")
            self.assertEqual(result["items"][0]["kind"],"document")
            self.assertEqual(result["items"][0]["metadata"]["tags"],["history/ww1","research"])
            page=c.search(LOCAL_OWNER,limit=1)
            self.assertEqual(page["next_offset"],1)
            self.assertEqual(page["total"],2)
            self.assertEqual(c.search(LOCAL_OWNER,query="material",limit=1,offset=5)["total"],2)
            self.assertEqual(c.search(LOCAL_OWNER,query="obsolete")["total"],0)
            self.assertEqual(c.search(LOCAL_OWNER,limit=1,offset=1)["next_offset"],None)
            self.assertTrue(any(r["author_key"]=="alice" and r["year"]=="2024" for r in c.authors(LOCAL_OWNER)["items"]))
            self.assertTrue(any(r["tag"]=="history/ww1" for r in c.tags(LOCAL_OWNER)["items"]))
            # Another collection has independently owned sources and indexes.
            with db: db.execute("INSERT INTO collections VALUES ('private')")
            other=Actor("other",frozenset({"private"}),can_save=True)
            self.save(lib,"secret",packet("x","Private","privateword material"),other,"private")
            self.assertEqual(c.search(LOCAL_OWNER,query="privateword")["items"],[])
            self.assertEqual(len(c.search(other,collection="private",query="privateword")["items"]),1)
            with self.assertRaises(CoreError):
                c.search(LOCAL_OWNER,collection="private")
            self.assertEqual(c.search(LOCAL_OWNER,query='"; DROP TABLE documents; --')["items"],[])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_tag_browser_paths_and_parent_selection(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            one=self.save(lib,"one",packet("one","One","First text",
                tags=("finance/rates/us/treasuries","finance/rates/us/bills")))
            two=self.save(lib,"two",packet("two","Two","Second text",
                tags=("finance/rates/eu/bunds",)))
            self.save(lib,"similar",packet("similar","Similar","Third text",
                tags=("finances/other",)))
            c=Catalog(lib)
            self.assertEqual({row["tag"] for row in c.tags(LOCAL_OWNER)["items"]},
                {"finance/rates/us/treasuries","finance/rates/us/bills",
                 "finance/rates/eu/bunds","finances/other"})
            self.assertEqual({row["document_id"] for row in c.search(LOCAL_OWNER,Selection(tags=("finance",)))["items"]},
                {one.document_id,two.document_id})
            self.assertEqual([row["document_id"] for row in c.search(LOCAL_OWNER,Selection(tags=("finance/rates/us",)))["items"]],
                [one.document_id])
            self.assertEqual([row["document_id"] for row in c.search(LOCAL_OWNER,Selection(tags=("finance/rates/us/bills",)))["items"]],
                [one.document_id])

    def test_metadata_edit_reuses_exact_artifacts_and_fences(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            p=packet("a","Original","Original body\n",authors=("Before",),tags=("old",))
            p=replace(p,markdown=(f"Original body\n\n[Original](docsrc-asset:{p.assets[0].digest})\n").encode())
            before=self.save(lib,"save",p)
            old_bytes=lib.read_markdown(LOCAL_OWNER,before.document_id,version_id=before.version_id)
            edit=MetadataEdit(before.document_id,before.version_id,"edit",title="Corrected",authors=("After",),
                              tags=("#New/Topic",),published_at="2025-02")
            with patch("docsrc.core.intake.produce",side_effect=AssertionError("metadata edit must not extract")):
                new=correct_metadata(lib,LOCAL_OWNER,edit)
                self.assertEqual(correct_metadata(lib,LOCAL_OWNER,edit),new)
            self.assertEqual(new.document_id,before.document_id)
            self.assertNotEqual(new.version_id,before.version_id)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,before.document_id,version_id=before.version_id),old_bytes)
            new_bytes=lib.read_markdown(LOCAL_OWNER,new.document_id)
            self.assertEqual(new_bytes.split(b"\n---\n\n",1)[1],old_bytes.split(b"\n---\n\n",1)[1])
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,new.document_id,new.version_id,"original","a.txt"),p.assets[0].data)
            c=Catalog(lib)
            self.assertEqual(c.search(LOCAL_OWNER,Selection(author=("Before",)))["items"],[])
            item=c.search(LOCAL_OWNER,Selection(author=("After",),tags=("new",)))["items"][0]
            self.assertEqual(item["metadata"]["title"],"Corrected")
            self.assertEqual(item["kind"],"document")
            with self.assertRaises(Conflict):
                correct_metadata(lib,LOCAL_OWNER,replace(edit,request_id="stale",title="Other"))
            with self.assertRaises(Conflict):
                correct_metadata(lib,LOCAL_OWNER,replace(edit,title="Different replay"))
            with self.assertRaises(CoreError):
                correct_metadata(lib,Actor("writer",frozenset({"reference"}),can_save=True),
                                 MetadataEdit(new.document_id,new.version_id,"denied",title="No"))
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],2)

    def test_rebuild_reports_edited_notes_without_adoption(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"a",packet("a","A","alpha words"))
            second=self.save(lib,"b",packet("b","B","beta words"))
            c=Catalog(lib)
            with db:
                db.execute("DELETE FROM library_keywords")
            self.assertEqual(c.missing_count(LOCAL_OWNER,"reference"),2)
            with patch("docsrc.core.intake.produce",side_effect=AssertionError("index rebuild must not extract")):
                result=c.rebuild(LOCAL_OWNER)
            self.assertEqual(result,{"indexed":2,"issues":[]})
            self.assertEqual(len(c.search(LOCAL_OWNER,query="alpha")["items"]),1)
            path=i.library/first.markdown_path
            accepted=path.read_bytes()
            path.write_bytes(b"user edit")
            with self.assertRaises(IntegrityError):
                c.search(LOCAL_OWNER,query="alpha")
            result=c.rebuild(LOCAL_OWNER)
            self.assertEqual(result["indexed"],1)
            self.assertEqual(result["issues"][0]["document_id"],first.document_id)
            self.assertEqual(path.read_bytes(),b"user edit")
            self.assertEqual(c.search(LOCAL_OWNER,query="beta")["unindexed"],1)
            with self.assertRaises(IntegrityError):
                prepare_export(lib,LOCAL_OWNER,ExportOptions())
            path.write_bytes(accepted)
            self.assertEqual(c.rebuild(LOCAL_OWNER)["indexed"],2)
            self.assertEqual(c.missing_count(LOCAL_OWNER,"reference"),0)

    def test_projection_and_save_recover_together(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.core.library.write_projection",side_effect=OSError("fixture interruption")):
                with self.assertRaises(OSError):
                    self.save(lib,"recover",packet("a","Recover","recovery keyword"))
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],0)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            lib.recover()
            found=Catalog(lib).search(LOCAL_OWNER,query="recovery")["items"]
            self.assertEqual(len(found),1)
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0],0)
            replay=self.save(lib,"recover",packet("a","Recover","recovery keyword"))
            self.assertEqual(replay.version_id,found[0]["version_id"])

    def test_original_export_timeline_rank_and_checkpoint(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"a",packet("a","First item","Early discussion of mitochondria.",authors=("Alice",),published="2020"))
            b=self.save(lib,"b",packet("b","Second item","Later ordinary document.",authors=("Alice",),published="2021-05"))
            self.save(lib,"c",packet("c","Undated item","Undated material.",authors=("Alice",)))
            selection=Selection(author=("Alice",))
            options=ExportOptions(selection,timeline=True,checkpoint="alice")
            result,update=prepare_export(lib,LOCAL_OWNER,options)
            self.assertEqual(result.sources,3)
            self.assertLess(result.markdown.index("Early discussion"),result.markdown.index("Later ordinary"))
            self.assertLess(result.markdown.index("Later ordinary"),result.markdown.index("Undated material"))
            self.assertIn("Unknown date",result.markdown)
            self.assertNotIn("**Coverage:**",result.markdown)
            self.assertNotIn("**Version:**",result.markdown)
            self.assertNotIn("**Note:**",result.markdown)
            self.assertEqual(db.execute("SELECT count(*) FROM export_checkpoints").fetchone()[0],0)
            commit_checkpoint(lib,LOCAL_OWNER,update)
            follow=replace(options,new_since="alice")
            result,update=prepare_export(lib,LOCAL_OWNER,follow)
            self.assertEqual(result.sources,0)
            self.assertIn("No matching new/changed content",result.markdown)
            self.save(lib,"rev",packet("b","Second item","Updated ordinary document.",authors=("Alice",),published="2021-05"))
            result,update=prepare_export(lib,LOCAL_OWNER,follow)
            self.assertEqual(result.sources,1)
            self.assertIn("Updated ordinary",result.markdown)
            self.assertNotIn("Early discussion",result.markdown)
            commit_checkpoint(lib,LOCAL_OWNER,update)
            with self.assertRaises(Conflict):
                prepare_export(lib,LOCAL_OWNER,replace(follow,selection=Selection(author=("Bob",))))
            ranked,_=prepare_export(lib,LOCAL_OWNER,ExportOptions(selection,query="mitochondria",tokens=600))
            self.assertIn("Early discussion",ranked.markdown)
            self.assertIn("**Excerpt:** passage",ranked.markdown)
            self.assertEqual(ranked.sources,1)
            self.assertNotIn("Updated ordinary",ranked.markdown)
            with self.assertRaises(ValueError):
                ExportOptions(selection,query="mitochondria",checkpoint="invalid")

    def test_verified_tweet_author_has_one_key_and_display_alias(self):
        from docsrc.core.catalog import make_projection, write_projection
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            def tweet(key, label, handle):
                match={"status_id":key,"author_key":handle,"timestamp_minute":None,
                       "timestamp_date":None,"text":"Synthetic tweet "+key}
                value=DocumentPacket(DocumentIdentity("tweet_status",key),
                    DocumentMetadata("Tweet by "+label,authors=(label,),published_at="2026-01-01",
                                     source_url="https://x.com/"+handle+"/status/"+key),
                    ("Synthetic tweet "+key).encode(),
                    (Artifact("tweet_identity","identity.json","application/json",__import__("json").dumps(match).encode()),),
                    "partial",Provenance("native-tweet-fetch",datetime.now(timezone.utc)))
                return self.save(lib,"tweet-"+key,value)
            first=tweet("101","Display Name (@fixture)","fixture")
            second=tweet("102","Changed Name (@fixture)","fixture")
            third=tweet("103","Display Name (@other)","other")
            catalog=Catalog(lib)
            rows=catalog.authors(LOCAL_OWNER)["items"]
            self.assertEqual({r["author_key"]:r["sources"] for r in rows},{"fixture":2,"other":1})
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(author=("@fixture",)))),2)
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(author=("Display Name",)))),3)
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(author=("Changed Name (@fixture)",)))),2)
            # Repair a previously duplicated derived catalog without changing
            # accepted versions or invoking any acquisition/classification.
            with db:
                db.execute("INSERT INTO library_authors VALUES (?,?,?)",(first.document_id,"display name","Display Name"))
            self.assertEqual(len(catalog.authors(LOCAL_OWNER)["items"]),3)
            self.assertEqual(catalog.rebuild(LOCAL_OWNER)["issues"],[])
            self.assertEqual({r["author_key"]:r["sources"] for r in catalog.authors(LOCAL_OWNER)["items"]},{"fixture":2,"other":1})
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,first.document_id,version_id=first.version_id),
                             lib.read_markdown(LOCAL_OWNER,first.document_id))

    def test_views_repair_legacy_duplicate_author_folders_without_touching_personal_notes(self):
        from docsrc.core import author_views, topic_views
        from docsrc.core.semantic_registry import SemanticRegistry
        from docsrc.core.semantic import Taxonomy, Topic
        import hashlib
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            def tweet(key,label,handle):
                match={"status_id":key,"author_key":handle,"timestamp_minute":None,
                       "timestamp_date":None,"text":"Synthetic tweet "+key}
                value=DocumentPacket(DocumentIdentity("tweet_status",key),
                    DocumentMetadata("Tweet by "+label,authors=(label,),published_at="2026-01-01",
                                     source_url="https://x.com/"+handle+"/status/"+key),
                    ("Synthetic tweet "+key).encode(),
                    (Artifact("tweet_identity","identity.json","application/json",json.dumps(match).encode()),),
                    "partial",Provenance("native-tweet-fetch",datetime.now(timezone.utc)))
                return self.save(lib,"tweet-"+key,value)
            first=tweet("401","Display Name (@fixture)","fixture")
            second=tweet("402","Changed Name (@fixture)","fixture")
            other=tweet("403","Display Name (@other)","other")
            self.save(lib,"named",packet("named","Research note","Body.",authors=("Jane Example",)))
            self.save(lib,"collision-a",packet("collision-a","One","Body.",authors=("A/B",)))
            self.save(lib,"collision-b",packet("collision-b","Two","Body.",authors=("AB",)))
            # Reproduce the old three-key catalog, then generate the old
            # hashed layout from its exact registered projections.
            with db:
                db.executemany("INSERT INTO library_authors VALUES (?,?,?)",[
                    (first.document_id,"display name","Display Name"),
                    (first.document_id,"display name (@fixture)","Display Name (@fixture)")])
            keys={r[0] for r in db.execute("SELECT DISTINCT author_key FROM library_authors")}
            import re
            legacy={key:(re.sub(r"[^a-z0-9_-]+","-",key.lower()).strip("-")[:64] or "author")
                +"-"+hashlib.sha256(key.encode()).hexdigest()[:12] for key in keys}
            with patch("docsrc.core.author_views._prefix",return_value=Path("reference/authors")),patch(
                    "docsrc.core.author_views.author_folders",return_value=legacy),patch(
                    "docsrc.core.author_aliases.repair_tweet_author_projections",return_value=0):
                author_views.refresh(lib,"reference",enable=True)
            old_root=i.library/"reference"/"authors"
            root=i.library/"reference"/"views"/"authors"
            old_dirs={old_root/name for name in legacy.values()}
            personal=old_root/legacy["display name"]/"Personal.md"
            personal.write_text("Personal Obsidian note")
            original=lib.read_markdown(LOCAL_OWNER,first.document_id)
            result=author_views.refresh(lib,"reference",enable=True)
            self.assertEqual(result["author_projections_repaired"],1)
            self.assertEqual({r["author_key"]:r["sources"] for r in Catalog(lib).authors(LOCAL_OWNER)["items"]
                if r["author_key"] in {"fixture","other","display name","display name (@fixture)"}},
                {"fixture":2,"other":1})
            self.assertIn("Synthetic tweet 401",(root/"@fixture"/"2026.md").read_text())
            self.assertIn("Synthetic tweet 402",(root/"@fixture"/"2026.md").read_text())
            self.assertNotIn("Synthetic tweet 403",(root/"@fixture"/"2026.md").read_text())
            self.assertTrue((root/"@other"/"2026.md").exists())
            self.assertTrue((root/"Jane Example"/"index.md").exists())
            collisions=[p for p in root.iterdir() if p.name=="AB" or p.name.startswith("AB (")]
            self.assertEqual(len(collisions),2)
            self.assertTrue(all((p/"index.md").is_file() for p in collisions))
            self.assertEqual(personal.read_text(),"Personal Obsidian note")
            self.assertEqual({p for p in old_dirs if p.exists()},{personal.parent})
            self.assertEqual(list(personal.parent.iterdir()),[personal])
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,first.document_id),original)
            topic=Topic("a"*32,"research","Research","Research notes")
            reg=SemanticRegistry(db)
            rev=reg.replace_taxonomy(LOCAL_OWNER,"reference",0,Taxonomy((topic,)))
            job=reg.claim(LOCAL_OWNER,"reference",rev,(first.version_id,second.version_id),"fixture")
            reg.complete(LOCAL_OWNER,"reference",job.id,{"documents":[
                {"version_id":r.version_id,"topic_ids":[topic.id],"summary":"Fixture summary."}
                for r in (first,second)]})
            from docsrc.core.semantic_pipeline import publish_pending
            # Annual files are not rebuilt for a normal topic-only refresh.
            annual=root/"@fixture"/"2026.md"
            before=annual.stat().st_mtime_ns
            publish_pending(lib,LOCAL_OWNER,"reference")
            self.assertTrue((root/"@fixture"/"topics"/topic_views._name(topic)).exists())
            self.assertIn(b"../authors/@fixture/topics/index.md",
                          (i.library/topic_views.collection_root("reference")/"index.md").read_bytes())
            self.assertEqual(annual.stat().st_mtime_ns,before)

    def test_author_review_merge_preserves_versions_and_classifications(self):
        from docsrc.core.author_aliases import review, resolve, load_rules
        from docsrc.core.semantic_registry import SemanticRegistry
        from docsrc.core.semantic import Taxonomy
        from docsrc.core.collections import create_collection, local_collection_actor
        from docsrc.core.collection_transfer import plan_transfer, export_transfer, import_transfer
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            def screenshot(key,label="Display Name",actor=LOCAL_OWNER,collection="reference"):
                value=DocumentPacket(DocumentIdentity("tweet_screenshot",sha256(key.encode())),
                    DocumentMetadata("Tweet by "+label,authors=(label,),published_at="2026-01-01"),
                    ("Synthetic screenshot "+key).encode(),(),"partial",
                    Provenance("fixture",datetime.now(timezone.utc)))
                return self.save(lib,"shot-"+key,value,actor,collection)
            def tweet(key,handle,label="Display Name"):
                match={"status_id":key,"author_key":handle,"timestamp_minute":None,
                       "timestamp_date":None,"text":"Synthetic tweet "+key}
                value=DocumentPacket(DocumentIdentity("tweet_status",key),
                    DocumentMetadata("Tweet by "+label,authors=(label+" (@"+handle+")",),
                                     source_url="https://x.com/"+handle+"/status/"+key,published_at="2026-01-01"),
                    ("Synthetic tweet "+key).encode(),
                    (Artifact("tweet_identity","identity.json","application/json",json.dumps(match).encode()),),
                    "partial",Provenance("native-tweet-fetch",datetime.now(timezone.utc)))
                return self.save(lib,"tweet-"+key,value)
            known=tweet("501","diff_handle")
            old=screenshot("one")
            reg=SemanticRegistry(db)
            rev=reg.replace_taxonomy(LOCAL_OWNER,"reference",0,Taxonomy(()))
            job=reg.claim(LOCAL_OWNER,"reference",rev,(old.version_id,),"fixture")
            reg.complete(LOCAL_OWNER,"reference",job.id,{"documents":[
                {"version_id":old.version_id,"topic_ids":[],"summary":"Fixture summary."}]})
            before=lib.read_markdown(LOCAL_OWNER,old.document_id)
            result=review(lib,LOCAL_OWNER,"reference")
            group=result["items"][0]
            self.assertEqual(group["display"],"Display Name")
            self.assertEqual(group["sources"],1)
            self.assertEqual([a["handle"] for a in group["candidates"]],["diff_handle"])
            self.assertEqual(load_rules(i.state,"reference"),{})
            second=screenshot("two")
            with self.assertRaises(Conflict):
                resolve(lib,LOCAL_OWNER,"reference",alias=group["alias"],digest=group["digest"],handle="diff_handle")
            group=review(lib,LOCAL_OWNER,"reference")["items"][0]
            with self.assertRaises(ValueError):
                resolve(lib,LOCAL_OWNER,"reference",alias=group["alias"],digest=group["digest"],handle="unrecorded")
            # An identical display name on a different account is not an
            # automatic match: the reviewer must choose the exact handle.
            different=tweet("502","other_account")
            group=review(lib,LOCAL_OWNER,"reference")["items"][0]
            self.assertEqual(group["candidate_count"],2)
            from docsrc.core.author_views import refresh
            refresh(lib,"reference",enable=True)
            author_root=i.library/"reference"/"views"/"authors"
            self.assertTrue((author_root/"Display Name"/"2026.md").exists())
            chosen=resolve(lib,LOCAL_OWNER,"reference",alias=group["alias"],digest=group["digest"],handle="@diff_handle")
            self.assertEqual(chosen["updated"],2)
            self.assertFalse((author_root/"Display Name").exists())
            self.assertIn("Synthetic screenshot one",(author_root/"@diff_handle"/"2026.md").read_text())
            catalog=Catalog(lib)
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(author=("diff_handle",)))),3)
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(author=("other_account",)))),1)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,old.document_id),before)
            self.assertEqual(db.execute("SELECT current_version_id FROM documents WHERE id=?",(old.document_id,)).fetchone()[0],old.version_id)
            self.assertEqual(db.execute("SELECT version_id FROM semantic_classifications WHERE document_id=?",(old.document_id,)).fetchone()[0],old.version_id)
            self.assertIsNone(db.execute("SELECT author_key FROM tweet_match_index WHERE document_id=?",(old.document_id,)).fetchone())
            self.assertEqual(review(lib,LOCAL_OWNER,"reference")["items"],[])
            third=screenshot("three")
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(author=("diff_handle",)))),4)
            self.assertEqual(catalog.rebuild(LOCAL_OWNER)["issues"],[])
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(author=("diff_handle",)))),4)
            create_collection(db,"other",library=i.library)
            other=local_collection_actor(db,"other")
            unrelated=screenshot("outside",actor=other,collection="other")
            self.assertEqual(load_rules(i.state,"other"),{})
            self.assertEqual(len(catalog.rows(other,Selection(author=("diff_handle",)),"other")),0)
            mapped=review(lib,LOCAL_OWNER,"reference",view="mapped")["items"][0]
            resolve(lib,LOCAL_OWNER,"reference",alias=mapped["alias"],digest=mapped["digest"],handle=None)
            self.assertEqual(len(catalog.rows(LOCAL_OWNER,Selection(author=("diff_handle",)))),1)
            self.assertEqual(load_rules(i.state,"reference"),{})
            self.assertEqual(db.execute("SELECT author_key FROM library_authors WHERE document_id=?",(old.document_id,)).fetchone()[0],"display name")
            group=review(lib,LOCAL_OWNER,"reference")["items"][0]
            resolve(lib,LOCAL_OWNER,"reference",alias=group["alias"],digest=group["digest"],handle="diff_handle")
            plan=plan_transfer(lib,"reference")
            self.assertTrue(plan["can_export"],plan)
            bundle=self.root/"bundle"
            export_transfer(lib,"reference",bundle,plan["snapshot_digest"])
        imported=import_transfer(bundle,self.root/"imported")
        with open_installation(Path(imported["state"])) as (i,db):
            lib=Library(i,db)
            self.assertEqual(load_rules(i.state,"reference")["display name"]["handle"],"diff_handle")
            self.assertEqual(len(Catalog(lib).rows(LOCAL_OWNER,Selection(author=("diff_handle",)))),4)

    def test_author_corpus_dated_entries_and_chronology(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            def tweet(key, body, published):
                return DocumentPacket(DocumentIdentity("tweet_status",key),
                    DocumentMetadata("Tweet by Alice",authors=("Alice",),published_at=published,
                                     source_url="https://x.com/alice/status/"+key),
                    ("# Tweet by Alice\n\n"+body).encode(),(),"partial",
                    Provenance("fixture",datetime.now(timezone.utc)))
            self.save(lib,"later",tweet("123","Later tweet.","2025-03-04T09:30:00-08:00"))
            self.save(lib,"early",tweet("124","Earlier tweet.","2025-03-04T10:15+01:00"))
            self.save(lib,"middle",packet("paper","Actual document title","Middle document.",
                           authors=("Alice",),published="2025-03-04T12:00Z"))
            self.save(lib,"undated",tweet("125","Undated tweet.",None))
            self.save(lib,"date-only",packet("old","Old document","Old text.",
                           authors=("Alice",),published="2024-12"))
            selection=Selection(author=("Alice",))
            result,_=prepare_export(lib,LOCAL_OWNER,ExportOptions(selection))
            rendered=result.markdown
            headings=[line for line in rendered.splitlines() if line.startswith("## ")]
            self.assertEqual(headings,[
                "## 2024-12 — Old document",
                "## 2025-03-04 10:15+01:00",
                "## 2025-03-04 12:00Z — Actual document title",
                "## 2025-03-04 09:30:00-08:00",
                "## Unknown date",
            ])
            self.assertNotIn("Tweet by Alice",rendered)
            for field in ("Version","Coverage","Note","Author","Date"):
                self.assertNotIn("**"+field+":**",rendered)
            self.assertIn("**Source:** https://x.com/alice/status/124",rendered)
            self.assertLess(rendered.index("Earlier tweet."),rendered.index("Middle document."))
            self.assertLess(rendered.index("Middle document."),rendered.index("Later tweet."))
            self.assertLess(rendered.index("Later tweet."),rendered.index("Undated tweet."))
            without_citations,_=prepare_export(lib,LOCAL_OWNER,ExportOptions(selection,no_citations=True))
            self.assertNotIn("**Source:**",without_citations.markdown)
            generic,_=prepare_export(lib,LOCAL_OWNER,ExportOptions())
            self.assertIn("**Version:**",generic.markdown)
            self.assertIn("**Coverage:**",generic.markdown)
            self.assertIn("**Note:**",generic.markdown)
        exported=self.cli("get","--author","Alice")
        self.assertEqual(exported.returncode,0,exported.stderr)
        self.assertEqual(exported.stdout.decode(),rendered)

    def test_budget_never_checkpoints_omitted_notes(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"short",packet("short","Short","Small note.",published="2020"))
            self.save(lib,"long",packet("long","Long","Long content "*2000,published="2021"))
            options=ExportOptions(timeline=True,tokens=300,checkpoint="budget")
            result,update=prepare_export(lib,LOCAL_OWNER,options)
            self.assertEqual(result.sources,1)
            self.assertEqual(result.omitted,1)
            self.assertLessEqual(result.estimated_tokens,300)
            commit_checkpoint(lib,LOCAL_OWNER,update)
            result,update=prepare_export(lib,LOCAL_OWNER,replace(options,tokens=None,new_since="budget"))
            self.assertEqual(result.sources,1)
            self.assertIn("Long content",result.markdown)
            self.assertNotIn("Small note",result.markdown)

    def test_cli_approved_path_tags_and_relative_input_identity(self):
        folder=self.root/"imports"
        source=folder/"History"/"WW1"/"Unapproved Folder"/"paper.txt"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"Vocabulary fixture")
        result=self.cli("library","tag-vocabulary","--add","history/ww1")
        self.assertEqual(result.returncode,0,result.stderr)
        result=self.cli("add",str(folder),"--tags-from-path","--tag","#Research")
        self.assertEqual(result.returncode,0,result.stderr)
        found=self.cli("search","Vocabulary","--tag","history")
        self.assertEqual(found.returncode,0,found.stderr)
        item=json.loads(found.stdout)["items"][0]
        self.assertEqual(item["metadata"]["tags"],["research","history/ww1"])
        self.assertEqual(item["metadata"]["automated_tags"],["history/ww1"])
        with open_installation(self.state) as (i,db):
            row=db.execute("SELECT relative_path FROM acquisition_requests WHERE parent_id IS NULL").fetchone()
            self.assertEqual(row["relative_path"],"History/WW1/Unapproved Folder/paper.txt")
            note=Library(i,db).read_markdown(LOCAL_OWNER,item["source_id"])
            self.assertNotIn(b"Unapproved Folder",note)
        exported=self.cli("get","--tag","history","--timeline")
        self.assertEqual(exported.returncode,0,exported.stderr)
        self.assertIn(b"Vocabulary fixture",exported.stdout)

    def test_remap_legacy_tag_origins_keeps_current_content_and_scope(self):
        from docsrc.core.collections import create_collection, local_collection_actor
        from docsrc.core.tag_edit import edit_branches

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            create_collection(db,"other",library=i.library)
            actor=local_collection_actor(db,"other")
            shared=("provider/example","owner-note")
            old=self.save(lib,"old",packet("same","Old","Old text",tags=shared))
            current=self.save(lib,"new",packet("same","Current","Current text",tags=shared))
            other=self.save(lib,"other",packet("another","Other","Other text",tags=shared),actor,"other")
            body=lib.read_markdown(LOCAL_OWNER,current.document_id)
            events=list(map(tuple,db.execute("SELECT * FROM delivery_events ORDER BY collection,sequence")))

        command=[sys.executable,str(Path(__file__).resolve().parents[1]/"tools/remap_tag_origins.py"),
                 "--installation",str(self.state),"--collection","reference","--tag","provider/example"]
        for flags,mode,documents in [((), "preview",1),(("--apply",), "applied",1),(("--apply",), "applied",0)]:
            run=subprocess.run([*command,*flags],capture_output=True,check=True)
            report=json.loads(run.stdout)
            self.assertEqual((report["mode"],report["documents"]),(mode,documents))

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            c=Catalog(lib)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,current.document_id),body)
            self.assertEqual(list(map(tuple,db.execute("SELECT * FROM delivery_events ORDER BY collection,sequence"))),events)
            for version in (old.version_id,other.version_id):
                self.assertNotIn("automated_tags",json.loads(db.execute(
                    "SELECT metadata FROM versions WHERE id=?",(version,)).fetchone()[0]))
            self.assertEqual(c.tags(LOCAL_OWNER,tag_origin="automated")["items"],[{"tag":"provider/example","sources":1}])
            self.assertEqual(c.tags(LOCAL_OWNER,tag_origin="manual")["items"],[{"tag":"owner-note","sources":1}])
            self.assertEqual(c.search(LOCAL_OWNER,Selection(tags=("provider",)),tag_origin="manual")["total"],0)
            self.assertEqual(c.search(LOCAL_OWNER,Selection(tags=("provider",)),tag_origin="automated")["total"],1)
            move={"destination":"automatic","tag_origin":"automated"}
            plan=edit_branches(lib,LOCAL_OWNER,"reference",["provider"],**move)
            self.assertTrue(plan["can_apply"],plan)
            result=edit_branches(lib,LOCAL_OWNER,"reference",["provider"],confirm=plan["digest"],**move)
            self.assertEqual(result["status"],"completed",result)
            self.assertEqual(c.tags(LOCAL_OWNER,tag_origin="automated")["items"],[{"tag":"automatic/example","sources":1}])


if __name__=="__main__":
    unittest.main()
