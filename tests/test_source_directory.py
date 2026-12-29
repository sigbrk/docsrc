"""Monitored identity metadata is scoped, fenced and independent of documents."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core import installation, registry_migration, source_directory as directory
from docsrc.core.schema import SCHEMA_VERSION
from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.commands import Actor, Conflict, CoreError, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library

X = ScheduleDefinition(kind="twitter", settings={"accounts": [
    {"author_url": "https://twitter.com/MixedCase", "monitoring_reason": "Macro and rates"},
    {"author_url": "https://x.com/Other", "monitoring_reason": "Oil and gas", "enabled": False},
]})
RSS = ScheduleDefinition(kind="rss", settings={"endpoint": "https://example.substack.com/feed"})
YT = ScheduleDefinition(kind="youtube", settings={"channels": [{"channel_id": "UC" + "a" * 22}]})
PUBMED = ScheduleDefinition(kind="pubmed", settings={"query": "fixture query"})


def _legacy_rss(definition):
    feed=definition["settings"]["feeds"][0]
    return {**definition,"settings":{k:v for k,v in feed.items()
        if k in {"endpoint","acquisition","author_policies","author_overrides","monitoring_reason"}}}


def _legacy_runtime(row):
    values=list(row)
    if row["instance_id"]=="reference-rss":
        counts=json.loads(row["counts"])
        for key in ("author_schedule","selected_author","intake_by_author"):
            counts.pop(key,None)
        values[list(row.keys()).index("counts")]=json.dumps(counts)
    return tuple(values)


class SourceDirectoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state, self.notes = self.root / "state", self.root / "notes"
        initialize(self.state, self.notes)

    def test_source_names_follow_oldest_endpoint_and_search_all_handles(self):
        from docsrc.core.search_query import source_id, sources
        with open_installation(self.state) as (i, db):
            scheduler = Scheduler(Library(i, db))
            scheduler.configure(LOCAL_OWNER, YT)
            scheduler.configure(LOCAL_OWNER, X)
            scheduler.configure(LOCAL_OWNER, RSS)
            channel = "https://www.youtube.com/channel/UC" + "a" * 22
            account = "https://x.com/mixedcase"
            feed = "https://example.substack.com/feed"
            def owner(kind, locator):
                return directory.endpoint_source(db, "reference", kind, locator)
            def combine(kind, locator):
                target, other = owner("twitter", account), owner(kind, locator)
                directory.merge(db, LOCAL_OWNER, "reference", directory.MergeInput(
                    target_id=target["id"], target_revision=target["revision"],
                    other_id=other["id"], other_revision=other["revision"]))
            combine("youtube", channel)
            combine("rss", feed)
            combine("twitter", "https://x.com/other")
            with db:
                directory.save_endpoint_profile(db, "reference", "twitter", account, {"display_name":"X Writer"})
                self.assertEqual(owner("twitter", account)["name"], "X Writer")
                directory.save_endpoint_profile(db, "reference", "youtube", channel,
                    {"display_name":"First Channel","profile_url":"https://www.youtube.com/@video"})
                directory.save_endpoint_profile(db, "reference", "rss", feed, {"display_name":"Newsletter"})
            first = owner("twitter", account)
            self.assertEqual(first["name"], "First Channel")
            for term in ("First Channel", "X Writer", "@mixedcase", "OTHER", "@video", "video", "@example", "Newsletter"):
                self.assertEqual(source_id(db, "reference", term), first["id"])
            self.assertIn("@video", sources(db, LOCAL_OWNER, "reference")[0]["aliases"])
            self.assertIn("@other", directory.source_choices(db, "reference")[0]["search_terms"])
            with db:
                db.execute("UPDATE sources SET name='@MixedCase' WHERE id=?", (first["id"],))
            directory.backfill_source_names(db)
            directory.backfill_source_names(db)
            self.assertEqual(owner("twitter", account)["name"], "First Channel")
            self.assertEqual(owner("twitter", account)["revision"], first["revision"]+1)
            with db:
                db.execute("UPDATE sources SET name='Custom' WHERE id=?", (first["id"],))
                directory.save_endpoint_profile(db, "reference", "youtube", channel, {"display_name":"Changed"})
            self.assertEqual(owner("twitter", account)["name"], "Custom")

    def test_library_bylines_keep_same_named_accounts_separate(self):
        from dataclasses import replace
        from datetime import datetime, timezone
        from docsrc.core.catalog import Catalog
        from docsrc.core.deletion import withdraw
        from docsrc.core.models import AdmissionPolicy, Artifact, DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
        from test_staging import command, packet

        def tweet(key, handle):
            identity = {"status_id": key, "author_key": handle, "timestamp_minute": None,
                        "timestamp_date": None, "text": "Synthetic tweet " + key}
            return DocumentPacket(DocumentIdentity("tweet_status", key),
                DocumentMetadata("Tweet", authors=("Shared Byline",), published_at="2026-01-01",
                                 source_url=f"https://x.com/{handle}/status/{key}"),
                identity["text"].encode(),
                (Artifact("tweet_identity", "identity.json", "application/json", json.dumps(identity).encode()),),
                "partial", Provenance("native-tweet-fetch", datetime.now(timezone.utc)))

        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            scheduler = Scheduler(lib)
            scheduler.configure(LOCAL_OWNER, X)
            directory_source = directory.endpoint_source(db, "reference", "twitter", "https://x.com/mixedcase")
            directory.edit(db, LOCAL_OWNER, "reference", directory.EditInput(
                id=directory_source["id"], revision=directory_source["revision"], name="Shared Byline",
                kind="person", aliases=[], categories=[]))
            doc = packet("shared-byline", "Saved article")
            doc = replace(doc, metadata=replace(doc.metadata, authors=("Shared Byline",)))
            saved = lib.save(LOCAL_OWNER, command("shared-article", doc, AdmissionPolicy.AUTO_SAVE))
            for key, handle in [("101", "mixedcase"), ("102", "another"), ("103", "another")]:
                lib.save(LOCAL_OWNER, command("tweet-" + key, tweet(key, handle), AdmissionPolicy.AUTO_SAVE))
            rows = {row["handle"]:row for row in directory.library_authors(db, LOCAL_OWNER, "reference", "Shared Byline")["items"]}
            self.assertEqual({handle: row["document_count"] for handle,row in rows.items()},
                             {None:1, "mixedcase":1, "another":2})
            self.assertEqual(rows["mixedcase"]["source_id"], directory_source["id"])
            self.assertIsNone(rows[None]["source_id"])
            self.assertIsNone(rows["another"]["source_id"])
            select = directory.AddLibraryAuthorInput(author_key=rows[None]["author_key"], verified_handle=False)
            author = directory.add_library_author(db,LOCAL_OWNER,"reference",select)["source_id"]
            self.assertNotEqual(author,directory_source["id"])
            self.assertEqual(directory.add_library_author(db,LOCAL_OWNER,"reference",select)["source_id"],author)
            second = directory.add_library_author(db,LOCAL_OWNER,"reference",
                directory.AddLibraryAuthorInput(author_key="another",verified_handle=True))["source_id"]
            self.assertEqual(directory.endpoint_source(db,"reference","twitter","https://x.com/another")["id"],second)
            self.assertEqual(len(scheduler.list(LOCAL_OWNER)),1)
            self.assertEqual(Catalog(lib).search(LOCAL_OWNER,monitored_source=author)["total"],1)
            withdraw(lib,LOCAL_OWNER,saved.document_id,saved.version_id)
            with self.assertRaises(directory.SourceDeleteBlocked):
                directory.delete(db,LOCAL_OWNER,"reference",directory.DeleteInput(id=author,revision=1))
            create_collection(db,"private",library=i.library)
            private = local_collection_actor(db,"private")
            self.assertEqual(directory.library_authors(db,private,"private")["items"],[])
            with self.assertRaises(Conflict):
                directory.add_library_author(db,private,"private",select)
            with self.assertRaises(CoreError):
                directory.library_authors(db,Actor("reader",frozenset({"reference"})),"reference")

    def test_library_source_includes_all_x_handles_and_unindexed_status_links(self):
        from datetime import datetime, timezone
        from docsrc.core.catalog import Catalog
        from docsrc.core.commands import IntakeRequest
        from docsrc.core.models import AdmissionPolicy, Artifact, DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance

        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            scheduler = Scheduler(lib)
            original = scheduler.configure(LOCAL_OWNER, X)
            definition = original["definition"]
            binding = definition["settings"]["accounts"][0]["source_identity"]
            definition["settings"]["accounts"].append({"author_url":"https://x.com/SecondHandle",
                                                       "source_identity":binding,"initial_archive":{"method":"timeline"}})
            scheduler.configure(LOCAL_OWNER, ScheduleDefinition.model_validate(definition),
                                expected_revision=original["revision"])

            def save(key, handle, indexed=True, url_id=None, owner=LOCAL_OWNER):
                identity = {"status_id":key, "author_key":handle.lower(), "text":"Post "+key,
                            "timestamp_minute":None, "timestamp_date":None}
                assets = (Artifact("tweet_identity","identity.json","application/json",json.dumps(identity).encode()),)
                packet = DocumentPacket(DocumentIdentity("tweet_status",key),
                    DocumentMetadata("Post "+key,authors=("Shared name",),
                                     source_url=f"https://x.com/{handle}/status/{url_id or key}"),
                    ("Post "+key).encode(),assets if indexed else (), "partial" if indexed else "full_text",
                    Provenance("native-tweet-fetch" if indexed else "native-x-article", datetime.now(timezone.utc)))
                lib.save(owner,IntakeRequest("save-"+key,"reference",AdmissionPolicy.AUTO_SAVE,packet))

            save("101","MixedCase")
            save("102","SecondHandle")
            save("103","SecondHandle",indexed=False)
            save("104","Other")
            save("105","SecondHandleExtra",indexed=False)
            save("106","SecondHandle",indexed=False,url_id="999")
            catalog = Catalog(lib)
            result = catalog.search(LOCAL_OWNER,monitored_source=binding["id"],limit=2)
            self.assertEqual(result["total"],3)
            self.assertEqual(result["source_endpoint_count"],2)
            self.assertEqual(result["source_x_handles"],["mixedcase","secondhandle"])
            self.assertEqual(result["semantic_coverage"]["sources"],3)
            more = catalog.search(LOCAL_OWNER,monitored_source=binding["id"],offset=result["next_offset"])
            self.assertEqual({item["external_id"] for item in result["items"]+more["items"]},{"101","102","103"})
            self.assertEqual(catalog.search(LOCAL_OWNER,query="source:"+binding["id"])["total"],3)

            # Archived posts can predate a handle change and have no live poll receipt.
            from dataclasses import replace
            from test_staging import packet
            job = db.execute("SELECT job_id FROM connector_archives WHERE instance_id=? AND source_key=?",
                             (original["id"], "https://x.com/secondhandle")).fetchone()[0]
            archive = replace(LOCAL_OWNER, id="archive-"+job)
            save("107","Other",owner=archive)
            lib.save(archive, IntakeRequest("archive-post","reference",AdmissionPolicy.AUTO_SAVE,
                                            packet("archive-post","Archived document")))
            self.assertEqual(catalog.search(LOCAL_OWNER,monitored_source=binding["id"])["total"],4)

            # Older captures can still have an explicit Library author
            # projection even when neither the match row nor a permalink survives.
            save("108","MixedCase",url_id="999")
            db.execute("""DELETE FROM tweet_match_index WHERE document_id IN
                          (SELECT id FROM documents WHERE namespace='tweet_status' AND external_id='108')""")
            db.commit()
            result = catalog.search(LOCAL_OWNER,monitored_source=binding["id"])
            self.assertIn("108",{item["external_id"] for item in result["items"]})
            self.assertNotIn("107",{item["external_id"] for item in result["items"]})

    def test_library_source_does_not_rescan_intake_history_for_every_receipt(self):
        from docsrc.core.catalog import Catalog
        from docsrc.core.models import AdmissionPolicy
        from test_staging import command, packet

        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            connector = Scheduler(lib).configure(LOCAL_OWNER, X)
            ident = connector["definition"]["settings"]["accounts"][0]["source_identity"]["id"]
            saved = lib.save(LOCAL_OWNER, command("unrelated", packet("other", "Other"), AdmissionPolicy.AUTO_SAVE))
            actor = "connector-"+connector["generation"]
            stamp = "2026-01-01T00:00:00+00:00"
            for n in range(1000):
                key = "poll-other-"+str(n)
                db.execute("INSERT INTO requests VALUES (?,'reference',?,?,'duplicate',?,NULL)",
                           (actor,key,key,saved.version_id))
                db.execute("""INSERT INTO connector_items VALUES
                           (?,?,?,?,'auto_save','duplicate',?,'post','https://x.com/other')""",
                           (connector["id"],key,key,key,stamp))
                db.execute("""INSERT INTO stage_candidates VALUES
                           (?,'reference',?,'discarded','none',1,NULL,NULL,NULL,?,?,NULL,NULL)""",
                           (key,key,stamp,stamp))
                db.execute("INSERT INTO stage_requests VALUES (?,'reference',?,?,'stage',?)",
                           (actor,key,key,key))
            db.commit()
            # Bound SQLite instructions independently of machine speed. Even
            # one full ledger scan per receipt exceeds this by several times.
            db.set_progress_handler(lambda: 1, 2_000_000)
            try:
                self.assertEqual(Catalog(lib).search(LOCAL_OWNER,monitored_source=ident)["total"],0)
            finally:
                db.set_progress_handler(None, 0)

    def test_source_shortcuts_scope_merged_accounts_and_retained_receipts(self):
        from dataclasses import replace
        from datetime import datetime, timezone
        from docsrc.core.catalog import Catalog
        from docsrc.core.commands import IntakeRequest, ReviewCommand
        from docsrc.core.models import AdmissionPolicy, Artifact, DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
        from docsrc.core.staging import Staging
        from docsrc.core.admission_classifier import audit
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            scheduler = Scheduler(lib)
            scheduler.configure(LOCAL_OWNER, X)
            rss = scheduler.configure(LOCAL_OWNER, RSS)
            yt = scheduler.configure(LOCAL_OWNER, YT)
            items = {item["name"]:item for item in directory.list_sources(db,LOCAL_OWNER,"reference")["items"]}
            ident = items["@MixedCase"]["id"]
            directory.edit(db,LOCAL_OWNER,"reference",directory.EditInput(id=ident,revision=1,
                name="Macro analyst",kind="person",aliases=["Newsletter writer"],categories=[]))
            directory.merge(db,LOCAL_OWNER,"reference",directory.MergeInput(target_id=ident,target_revision=2,
                other_id=items["example.substack.com"]["id"],other_revision=1))
            directory.merge(db,LOCAL_OWNER,"reference",directory.MergeInput(target_id=ident,target_revision=3,
                other_id=items["UC"+"a"*22]["id"],other_revision=1))
            def actor(generation):
                return replace(LOCAL_OWNER,id="connector-"+generation)
            def packet(key, author):
                return DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(key,authors=(author,)),
                    key.encode(),(Artifact("original",key+".txt","text/plain",key.encode()),),
                    "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
            def tweet(key, handle):
                match={"status_id":key,"author_key":handle,"timestamp_minute":None,"timestamp_date":None,"text":"Synthetic tweet "+key}
                return DocumentPacket(DocumentIdentity("tweet_status",key),
                    DocumentMetadata("Tweet",authors=("Macro analyst",),published_at="2026-01-01",
                                     source_url="https://x.com/"+handle+"/status/"+key),
                    ("Synthetic tweet "+key).encode(),
                    (Artifact("tweet_identity","identity.json","application/json",json.dumps(match).encode()),),
                    "partial",Provenance("native-tweet-fetch",datetime.now(timezone.utc)))
            def rss_receipt(key,owner,disposition):
                if owner.id=="connector-"+rss["generation"]:
                    db.execute("INSERT INTO connector_items VALUES (?,?,?,?,?,?,?,?,?)",
                        (rss["id"],key,"fixture",key,"stage",disposition,datetime.now(timezone.utc).isoformat(),
                         None,RSS.settings["endpoint"]))
                    db.commit()
            def save(key, value, owner=LOCAL_OWNER):
                receipt=lib.save(owner,IntakeRequest(key,"reference",AdmissionPolicy.AUTO_SAVE,value))
                rss_receipt(key,owner,"saved")
                return receipt
            stage=Staging(lib)
            def submit(key,value,owner=LOCAL_OWNER):
                receipt=stage.stage(owner,IntakeRequest(key,"reference",AdmissionPolicy.STAGE,value))
                rss_receipt(key,owner,"staged")
                return receipt
            expected=[save("tweet-in",tweet("101","mixedcase")),
                      save("alias-in",packet("alias-in","Newsletter writer")),
                      save("rss-in",packet("rss-in","Another byline"),actor(rss["generation"])),
                      save("poll-UC"+"a"*22+"-video",packet("video","Channel display name"),actor(yt["generation"]))]
            save("tweet-out",tweet("102","other"))
            save("name-out",packet("name-out","Newsletter writer jr"))
            promoted=submit("rss-stage",packet("promoted","Guest writer"),actor(rss["generation"]))
            stage.review(LOCAL_OWNER,ReviewCommand("approve",promoted.candidate_id,promoted.revision,"promote"))
            catalog=Catalog(lib)
            result=catalog.search(LOCAL_OWNER,monitored_source=ident)
            self.assertEqual(result["total"],5)
            self.assertEqual(result["semantic_coverage"]["sources"],5)
            self.assertTrue({r.document_id for r in expected}<={r["document_id"] for r in result["items"]})
            self.assertEqual(catalog.search(LOCAL_OWNER,monitored_source=ident,limit=2,offset=2)["total"],5)
            self.assertEqual(catalog.search(LOCAL_OWNER,monitored_source=ident,query="alias")["total"],1)
            matches=[submit("tweet-stage",tweet("103","mixedcase")),submit("alias-stage",packet("alias-stage","Newsletter writer")),
                     submit("feed-stage",packet("feed-stage","Guest writer"),actor(rss["generation"]))]
            submit("tweet-other",tweet("104","other"))
            submit("other-stage",packet("other-stage","Newsletter writer jr"))
            self.assertEqual(stage.list(LOCAL_OWNER,monitored_source=ident,limit=1)["total"],3)
            self.assertEqual({r["candidate_id"] for r in stage.list(LOCAL_OWNER,monitored_source=ident,selection=True)["items"]},
                             {r.candidate_id for r in matches})
            self.assertEqual(stage.list(LOCAL_OWNER,monitored_source=ident,state="all")["total"],4)
            self.assertEqual(stage.list(LOCAL_OWNER,monitored_source=ident,query="alias-stage")["total"],1)
            self.assertEqual(audit(lib,LOCAL_OWNER,"reference",monitored_source=ident)["total"],0)
            with self.assertRaises(CoreError):
                catalog.search(Actor("reader",frozenset({"reference"})),monitored_source=ident)
            with self.assertRaises(CoreError):
                stage.list(LOCAL_OWNER,monitored_source=items["example.substack.com"]["id"])
            create_collection(db,"private",library=i.library)
            with self.assertRaises(CoreError):
                catalog.search(local_collection_actor(db,"private"),collection="private",monitored_source=ident)

    def test_sync_merge_edit_delete_readd_and_separate(self):
        with open_installation(self.state) as (i, db):
            scheduler = Scheduler(Library(i, db))
            x = scheduler.configure(LOCAL_OWNER, X)
            r = scheduler.configure(LOCAL_OWNER, RSS)
            scheduler.configure(LOCAL_OWNER, YT)
            scheduler.configure(LOCAL_OWNER, PUBMED)
            def by_name():
                return {item["name"]: item for item in directory.list_sources(db, LOCAL_OWNER, "reference")["items"]}
            items = by_name()
            self.assertEqual(len(items), 5)
            author = items["@MixedCase"]
            rss = items["example.substack.com"]
            self.assertEqual(author["endpoints"][0]["locator"], "https://x.com/mixedcase")
            self.assertEqual(author["endpoints"][0]["monitoring_reason"], "Macro and rates")
            self.assertEqual(author["endpoints"][0]["status"], "paused")
            self.assertEqual(items["PubMed: fixture query"]["kind"], "search")
            self.assertEqual(items["UC" + "a" * 22]["endpoints"][0]["platform"], "youtube")
            # Only directory metadata changes. Hash all other physical tables.
            tables = {k: v for k, v in registry_migration._tables(db).items() if k not in {"sources", "source_endpoints", "source_modifications"}}
            before = registry_migration._data_digest(db, tables)
            edit = directory.EditInput(id=author["id"], revision=1, name="Macro analyst", kind="person",
                aliases=[" M. Analyst ", "m. analyst", "Macro Analyst"], categories=["Macro", "macro", "Trading"])
            directory.edit(db, LOCAL_OWNER, "reference", edit)
            author = by_name()["Macro analyst"]
            self.assertEqual(author["aliases"], ["M. Analyst"])
            self.assertEqual(author["categories"], ["Macro", "Trading"])
            directory.edit(db, LOCAL_OWNER, "reference", directory.EditInput(id=rss["id"], revision=1,
                name="Newsletter", kind="publication", aliases=["Substack"], categories=["Research", "MACRO"]))
            rss = by_name()["Newsletter"]
            merge = directory.MergeInput(target_id=author["id"], target_revision=2,
                other_id=rss["id"], other_revision=2)
            merged = directory.merge(db, LOCAL_OWNER, "reference", merge)
            self.assertEqual(len(merged["items"]), 4)
            author = by_name()["Macro analyst"]
            self.assertEqual(author["revision"], 3)
            self.assertEqual({r[0] for r in db.execute("SELECT source_id FROM source_modifications")},
                             {s["id"] for s in merged["items"]})
            self.assertEqual(author["aliases"], ["M. Analyst", "Newsletter", "Substack"])
            self.assertEqual(author["categories"], ["Macro", "Research", "Trading"])
            self.assertEqual({e["platform"] for e in author["endpoints"]}, {"twitter", "rss"})
            self.assertEqual(registry_migration._data_digest(db, tables), before)
            with self.assertRaises(Conflict):
                directory.merge(db, LOCAL_OWNER, "reference", merge)
            with self.assertRaises(Conflict):
                directory.edit(db, LOCAL_OWNER, "reference", edit)
            # Monitoring is independent of directory identity.
            enabled = scheduler.control(LOCAL_OWNER, x["id"], x["revision"], enabled=True)
            self.assertEqual(by_name()["Macro analyst"]["endpoints"][-1]["status"], "monitoring")
            self.assertEqual(by_name()["@Other"]["endpoints"][0]["status"], "paused")
            scheduler.control(LOCAL_OWNER, x["id"], enabled["revision"], enabled=False)
            scheduler.delete(LOCAL_OWNER, r["id"], r["revision"], r["generation"])
            self.assertEqual(by_name()["Macro analyst"]["endpoints"][0]["status"], "removed")
            scheduler.configure(LOCAL_OWNER, RSS)
            self.assertEqual(by_name()["Macro analyst"]["id"], author["id"])
            self.assertEqual(by_name()["Macro analyst"]["endpoints"][0]["status"], "paused")
            directory.separate(db, LOCAL_OWNER, "reference", directory.SeparateInput(id=author["id"], revision=3,
                platform="rss", locator=RSS.settings["endpoint"]))
            self.assertEqual(len(by_name()["Macro analyst"]["endpoints"]), 1)
            self.assertEqual(by_name()["example.substack.com"]["categories"], ["Macro", "Research", "Trading"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_delete_only_unmonitored_source_without_saved_documents(self):
        from dataclasses import replace
        from docsrc.core.deletion import withdraw
        from docsrc.core.models import AdmissionPolicy
        from test_staging import command, packet

        with open_installation(self.state) as (i, db):
            library = Library(i, db)
            scheduler = Scheduler(library)
            configured = scheduler.configure(LOCAL_OWNER, X)
            author, empty = directory.list_sources(db, LOCAL_OWNER, "reference")["items"]
            with self.assertRaisesRegex(directory.SourceDeleteBlocked, "configured"):
                directory.delete(db, LOCAL_OWNER, "reference",
                                 directory.DeleteInput(id=empty["id"], revision=empty["revision"]))
            doc = packet("directory-retained", "Saved document")
            doc = replace(doc, metadata=replace(doc.metadata, authors=(author["name"],)))
            saved = library.save(LOCAL_OWNER, command("directory-retained", doc, AdmissionPolicy.AUTO_SAVE))
            scheduler.delete(LOCAL_OWNER, configured["id"], configured["revision"], configured["generation"])
            for item in directory.list_sources(db, LOCAL_OWNER, "reference")["items"]:
                self.assertEqual(item["endpoints"][0]["status"], "removed")
            target = directory.DeleteInput(id=author["id"], revision=author["revision"])
            with self.assertRaisesRegex(directory.SourceDeleteBlocked, "documents"):
                directory.delete(db, LOCAL_OWNER, "reference", target)
            withdraw(library, LOCAL_OWNER, saved.document_id, saved.version_id)
            with self.assertRaisesRegex(directory.SourceDeleteBlocked, "withdrawn"):
                directory.delete(db, LOCAL_OWNER, "reference", target)
            target = directory.DeleteInput(id=empty["id"], revision=empty["revision"])
            self.assertEqual(directory.delete(db, LOCAL_OWNER, "reference", target.model_copy(update={"check_only":True})),
                             {"deletable":True})
            self.assertEqual(len(directory.list_sources(db, LOCAL_OWNER, "reference")["items"]), 2)
            remaining = directory.delete(db, LOCAL_OWNER, "reference", target)["items"]
            self.assertEqual([item["id"] for item in remaining], [author["id"]])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_config_edits_scoping_and_transfer_fence(self):
        with open_installation(self.state) as (i, db):
            scheduler = Scheduler(Library(i, db))
            x = scheduler.configure(LOCAL_OWNER, X)
            author = directory.list_sources(db, LOCAL_OWNER, "reference")["items"][0]
            # Case-only changes must retain the canonical account/source.
            changed = X.model_copy(update={"settings": {"accounts": [
                {"author_url": "https://x.com/mixedcase", "monitoring_reason": "Updated", "source_identity":{"id":author["id"],"revision":author["revision"]}},
                {"author_url": "https://x.com/NewAccount"},
            ]}})
            scheduler.configure(LOCAL_OWNER, changed, expected_revision=x["revision"])
            items = directory.list_sources(db, LOCAL_OWNER, "reference")["items"]
            self.assertEqual(len(items), 3)
            self.assertEqual(next(s for s in items if s["name"] == "@MixedCase")["id"], author["id"])
            self.assertEqual(next(s for s in items if s["name"] == "@MixedCase")["endpoints"][0]["monitoring_reason"], "Updated")
            self.assertEqual(next(s for s in items if s["name"] == "@Other")["endpoints"][0]["status"], "removed")
            create_collection(db, "finance", library=i.library)
            finance = local_collection_actor(db, "finance")
            scheduler.configure(finance, X.model_copy(update={"collection":"finance"}))
            other = directory.list_sources(db, finance, "finance")["items"][0]
            self.assertNotEqual(other["id"], author["id"])
            with self.assertRaises(Conflict):
                directory.merge(db, LOCAL_OWNER, "reference", directory.MergeInput(
                    target_id=author["id"], target_revision=1, other_id=other["id"], other_revision=1))
            with self.assertRaises(CoreError):
                directory.list_sources(db, Actor("capture", frozenset({"reference"}), can_save=True), "reference")
            with self.assertRaises(CoreError):
                directory.list_sources(db, LOCAL_OWNER, "finance")
            with db:
                db.execute("INSERT INTO collection_transfers VALUES ('reference','transfer','frozen','origin',NULL,'snapshot','commitment',NULL)")
            with self.assertRaises(Conflict):
                directory.edit(db, LOCAL_OWNER, "reference", directory.EditInput(id=author["id"], revision=1,
                    name="Not allowed", kind="person", aliases=[], categories=[]))

    def test_endpoint_routing_resolves_defaults_overrides_and_publications(self):
        from docsrc.core.admission_classifier import configure
        from docsrc.core.admission_policy import ClassifierSettings, SourcePolicy
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            scheduler = Scheduler(lib)
            configure(lib, LOCAL_OWNER, "reference", 0, ClassifierSettings(
                defaults=SourcePolicy(archive="none", delivery_enabled=False)))
            x = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="twitter",
                policy={"archive":"all_relevant"}, settings={"accounts":[
                    {"author_url":"https://x.com/archive"},
                    {"author_url":"https://x.com/forward","policy":{"archive":"none","delivery_enabled":True}},
                    {"author_url":"https://x.com/both","policy":{"delivery_enabled":True}},
                    {"author_url":"https://x.com/neither","policy":{"archive":"none"}}
                ]}))
            scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="rss", settings={"feeds":[
                {"endpoint":"https://mixed.example/feed","policy":{"archive":"all"},
                 "author_overrides":{"writer":{"delivery_enabled":True}}},
                {"endpoint":"https://uniform.example/feed","policy":{"archive":"all"},
                 "author_overrides":{"writer":{"archive":"all_relevant"}}},
                {"endpoint":"https://legacy.example/feed","author_policies":{"writer":"auto_save"}},
                {"endpoint":"https://precedence.example/feed","author_policies":{"writer":"auto_save"},
                 "author_overrides":{"writer":{"archive":"none"}}}
            ]}))
            scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="substack",
                policy={"delivery_enabled":True}, settings={"feeds":[{"endpoint":"https://fixture.substack.com/feed"}]}))
            scheduler.configure(LOCAL_OWNER, YT)
            scheduler.configure(LOCAL_OWNER, PUBMED)
            def by_locator():
                changes=db.total_changes
                result={ep["locator"]:ep for source in directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
                        for ep in source["endpoints"]}
                self.assertEqual(db.total_changes,changes)
                return result
            entries=by_locator()
            expected={"archive":("all_relevant",False),"forward":("none",True),
                      "both":("all_relevant",True),"neither":("none",False)}
            for author in x["authors"]:
                ep=entries[author["author_url"]]
                self.assertEqual(ep["effective_policy"],author["effective_policy"])
                self.assertNotIn("classifier",ep["effective_policy"])
                policy=ep["effective_policy"]
                self.assertEqual((policy["archive"],policy["delivery_enabled"]),expected[author["author_url"].split("/")[-1]])
                self.assertFalse(ep["routing_mixed"])
            for locator,mixed in (("mixed",True),("uniform",False),("legacy",True),("precedence",False)):
                self.assertEqual(entries[f"https://{locator}.example/feed"]["routing_mixed"],mixed)
            self.assertEqual(entries["https://fixture.substack.com/feed"]["effective_policy"],
                             {"admission":"review","archive":"none","delivery_enabled":True})
            self.assertEqual(entries["fixture query"]["effective_policy"],
                             {"admission":"review","archive":"none","delivery_enabled":False})
            sources={source["name"]:source for source in directory.list_sources(db,LOCAL_OWNER,"reference")["items"]}
            a,b=sources["@archive"],sources["mixed.example"]
            merged=directory.merge(db,LOCAL_OWNER,"reference",directory.MergeInput(
                target_id=a["id"],target_revision=a["revision"],other_id=b["id"],other_revision=b["revision"]))
            endpoints=next(source["endpoints"] for source in merged["items"] if source["id"]==a["id"])
            self.assertEqual(len(endpoints),2)
            self.assertEqual({ep["platform"]:ep["routing_mixed"] for ep in endpoints},{"twitter":False,"rss":True})
            configure(lib, LOCAL_OWNER, "reference", 1, ClassifierSettings(
                defaults=SourcePolicy(archive="all", delivery_enabled=True)))
            self.assertEqual(by_locator()["fixture query"]["effective_policy"],
                             {"admission":"review","archive":"all","delivery_enabled":True})

    def test_pending_connector_configuration_is_not_monitoring(self):
        from datetime import datetime, timedelta, timezone
        with open_installation(self.state) as (i, db):
            now = datetime(2026,1,1,tzinfo=timezone.utc)
            scheduler = Scheduler(Library(i,db),clock=lambda:now)
            original = scheduler.configure(LOCAL_OWNER,X)
            # Simulate an active polling lease with no provider call. An
            # edit that changes existing inputs must wait for the checkpoint.
            with db:
                db.execute("UPDATE connector_runtime SET lease_until=? WHERE instance_id=?",
                           ((now+timedelta(minutes=5)).isoformat(),original["id"]))
            changed = X.model_copy(update={"settings":{"accounts":[
                {"author_url":"https://x.com/MixedCase","monitoring_reason":"Changed","source_identity":original["definition"]["settings"]["accounts"][0]["source_identity"],
                 "policy":{"archive":"none"}},
                {"author_url":"https://x.com/Added","policy":{"delivery_enabled":False}},
            ]}})
            queued = scheduler.configure(LOCAL_OWNER,changed,expected_revision=original["revision"])
            self.assertIsNotNone(queued["pending_configuration"])
            before = directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
            self.assertEqual({s["name"] for s in before},{"@MixedCase","@Other","@Added"})
            self.assertEqual(next(s for s in before if s["name"]=="@Added")["endpoints"][0]["status"],"pending")
            before_by_name={s["name"]:s["endpoints"][0] for s in before}
            self.assertEqual(before_by_name["@Added"]["effective_policy"],
                             {"admission":"review","archive":"all","delivery_enabled":False})
            self.assertEqual(before_by_name["@MixedCase"]["effective_policy"],
                             {"admission":"review","archive":"all","delivery_enabled":True})
            self.assertEqual(next(s for s in before if s["name"]=="@MixedCase")["monitoring_reason"],"Changed")
            now += timedelta(minutes=6)
            self.assertTrue(scheduler._apply_pending_configuration(original["id"]))
            after = directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
            self.assertEqual({s["name"] for s in after},{"@MixedCase","@Other","@Added"})
            self.assertEqual(next(s for s in after if s["name"]=="@Other")["endpoints"][0]["status"],"removed")
            after_by_name={s["name"]:s["endpoints"][0] for s in after}
            self.assertIsNone(after_by_name["@Other"]["effective_policy"])
            self.assertEqual(after_by_name["@MixedCase"]["effective_policy"],
                             {"admission":"review","archive":"none","delivery_enabled":True})

    def test_v24_upgrade_seeds_without_mutating_existing_bytes(self):
        # Construct real v24 DDL, preserving the pre-upgrade scheduler bytes.
        # Scheduler configuration is generated by the ordinary core then
        # copied to the pre-upgrade registry as exact existing fixture rows.
        with open_installation(self.state) as (i, db):
            scheduler = Scheduler(Library(i, db))
            for definition in (X, RSS, YT, PUBMED):
                scheduler.configure(LOCAL_OWNER, definition)
            projected={item["id"]:directory.strip_definition(item["definition"],selection_only=True) for item in scheduler.list(LOCAL_OWNER)}
            instances = [list(r) for r in db.execute("SELECT * FROM connector_instances")]
            for row in instances:
                definition=projected[row[0]]
                if row[0]=="reference-rss":definition=_legacy_rss(definition)
                row[3]=json.dumps(definition,sort_keys=True,separators=(",",":"))
            runtime = [_legacy_runtime(r) for r in db.execute("SELECT * FROM connector_runtime")]
        state, notes = self.root / "old-state", self.root / "old-notes"
        v24 = (Path(__file__).parent / "fixtures" / "registry_v24.sql").read_text()
        with patch.object(installation, "SCHEMA", v24), patch.object(installation, "SCHEMA_VERSION", 24):
            initialize(state, notes)
        path = state / "registry.sqlite3"
        with sqlite3.connect(path) as db:
            db.executemany("INSERT INTO connector_instances VALUES (?,?,?,?,?,?,?,?)", instances)
            n = len(runtime[0])
            db.executemany("INSERT INTO connector_runtime VALUES (" + ",".join("?"*n) + ")", runtime)
        with sqlite3.connect(path) as db:
            tables = registry_migration._tables(db)
            digest = registry_migration._data_digest(db, tables)
            unaffected_digest=registry_migration._data_digest(db,{k:v for k,v in tables.items() if k not in {"connector_instances","connector_runtime","connector_items"}})
        plan = registry_migration.migrate(state)
        self.assertEqual((plan["from_version"], plan["to_version"]), (24, SCHEMA_VERSION))
        result = registry_migration.migrate(state, apply=True)
        with sqlite3.connect(result["backup"]) as db:
            self.assertEqual(registry_migration._data_digest(db, tables), digest)
        with open_installation(state) as (_, db):
            unaffected={k:v for k,v in tables.items() if k not in {"connector_instances","connector_runtime","connector_items"}}
            self.assertEqual(registry_migration._data_digest(db,unaffected), unaffected_digest)
            for row in db.execute("SELECT id,definition FROM connector_instances"):
                self.assertEqual(json.loads(row["definition"]),directory.strip_definition(projected[row["id"]]))
            items = directory.list_sources(db, LOCAL_OWNER, "reference")["items"]
            self.assertEqual(len(items), 5)
            self.assertEqual(next(s for s in items if s["name"] == "@MixedCase")["endpoints"][0]["monitoring_reason"], "Macro and rates")
        self.assertEqual(registry_migration.migrate(state)["status"], "up_to_date")


    def test_priority_archive_defaults_use_shared_identity_and_yield_to_source_policy(self):
        with open_installation(self.state) as (i, db):
            scheduler = Scheduler(Library(i, db))
            rules = {"high":"all_relevant","standard":"relevant_and_durable","experimental":"none"}
            definition = X.model_copy(deep=True, update={"archive_by_priority":rules})
            high, standard = definition.settings["accounts"]
            high["research_priority"] = "high"
            standard["policy"] = {"archive":"all"}
            item = scheduler.configure(LOCAL_OWNER, definition)
            self.assertEqual([a["effective_policy"]["archive"] for a in item["authors"]], ["all_relevant","all"])
            parent = scheduler.monitoring_author(LOCAL_OWNER,"reference","twitter","Other")["parent_policy"]
            self.assertEqual(parent["archive"], "relevant_and_durable")
            sources = directory.list_sources(db, LOCAL_OWNER, "reference")["items"]
            self.assertEqual({s["endpoints"][0]["effective_policy"]["archive"] for s in sources}, {"all_relevant","all"})
            edited = item["definition"]
            edited["settings"]["accounts"][0]["research_priority"] = "experimental"
            updated = scheduler.configure(LOCAL_OWNER, ScheduleDefinition.model_validate(edited),expected_revision=item["revision"])
            self.assertEqual(updated["authors"][0]["effective_policy"]["archive"], "none")
            edited["archive_by_priority"] = {}
            edited["settings"] = updated["definition"]["settings"]
            reset = scheduler.configure(LOCAL_OWNER, ScheduleDefinition.model_validate(edited),expected_revision=updated["revision"])
            self.assertNotIn("archive_by_priority",reset["definition"])
            self.assertEqual(reset["authors"][0]["effective_policy"]["archive"],"all")

    def test_connector_research_priority_updates_shared_source_without_rescheduling(self):
        with open_installation(self.state) as (i, db):
            scheduler = Scheduler(Library(i, db))
            x_definition = X.model_copy(deep=True)
            x_definition.settings["accounts"][0]["research_priority"] = "high"
            x = scheduler.configure(LOCAL_OWNER, x_definition)
            account = x["definition"]["settings"]["accounts"][0]
            self.assertEqual(account["research_priority"], "high")
            self.assertEqual(x["definition"]["settings"]["accounts"][1]["research_priority"], "standard")
            rss_definition = RSS.model_copy(update={"settings": {
                **RSS.settings, "source_identity": account["source_identity"],
            }})
            rss = scheduler.configure(LOCAL_OWNER, rss_definition)
            feed = rss["definition"]["settings"]["feeds"][0]
            self.assertEqual(feed["research_priority"], "high")
            self.assertEqual(feed["source_identity"]["id"], account["source_identity"]["id"])
            before = list(db.execute("SELECT * FROM connector_runtime ORDER BY instance_id"))
            rss_revision = rss["revision"]
            feed["research_priority"] = "experimental"
            rss = scheduler.configure(LOCAL_OWNER, ScheduleDefinition.model_validate(rss["definition"]),
                                      expected_revision=rss_revision)
            updated_x = next(view for view in scheduler.list(LOCAL_OWNER) if view["id"] == x["id"])
            updated_account = updated_x["definition"]["settings"]["accounts"][0]
            self.assertEqual(updated_account["research_priority"], "experimental")
            self.assertEqual(updated_account["source_identity"]["revision"], feed["source_identity"]["revision"] + 1)
            self.assertEqual(updated_x["revision"], x["revision"])
            self.assertEqual(rss["revision"], rss_revision)
            self.assertEqual(list(db.execute("SELECT * FROM connector_runtime ORDER BY instance_id")), before)
            exported = directory.strip_definition(rss["definition"], selection_only=True)
            self.assertNotIn("research_priority", exported["settings"]["feeds"][0])
            for row in db.execute("SELECT definition FROM connector_instances"):
                self.assertNotIn("research_priority", row["definition"])
            with self.assertRaisesRegex(Conflict, "shared research priority changed"):
                scheduler.configure(LOCAL_OWNER, ScheduleDefinition.model_validate(x["definition"]),
                                    expected_revision=x["revision"])
            sources = directory.list_sources(db, LOCAL_OWNER, "reference")["items"]
            source = next(item for item in sources if item["id"] == account["source_identity"]["id"])
            self.assertEqual(source["research_priority"], "experimental")

    def test_shared_reason_selection_category_rename_and_fence(self):
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db))
            x=scheduler.configure(LOCAL_OWNER,X)
            owner=directory.list_sources(db,LOCAL_OWNER,"reference")["items"][0]
            chosen={"id":owner["id"],"revision":owner["revision"]}
            feed=RSS.model_copy(update={"settings":{**RSS.settings,"source_identity":chosen}})
            rss=scheduler.configure(LOCAL_OWNER,feed)
            self.assertEqual(rss["definition"]["settings"]["feeds"][0]["monitoring_reason"],"Macro and rates")
            self.assertEqual(rss["definition"]["settings"]["feeds"][0]["source_identity"]["id"],owner["id"])
            data=directory.list_sources(db,LOCAL_OWNER,"reference")
            self.assertEqual(len(data["items"]),2)
            self.assertEqual(len(data["items"][0]["endpoints"]),2)
            self.assertEqual(data["items"][0]["revision"],owner["revision"]+1)
            # Preserve one canonical reason for both connectors, not two copies.
            for row in db.execute("SELECT definition FROM connector_instances"):
                self.assertNotIn("monitoring_reason",row["definition"])
                self.assertNotIn("source_identity",row["definition"])
            for item in data["items"]:
                directory.edit(db,LOCAL_OWNER,"reference",directory.EditInput(id=item["id"],revision=item["revision"],
                    name=item["name"],kind=item["kind"],aliases=item["aliases"],categories=["Macro"],
                    monitoring_reason="Shared updated" if item["id"]==owner["id"] else None))
            data=directory.list_sources(db,LOCAL_OWNER,"reference")
            stamp=data["category_revisions"]["macro"]
            renamed=directory.rename_category(db,LOCAL_OWNER,"reference",directory.RenameCategoryInput(
                key="macro",revision=stamp,name="Global Macro"))
            self.assertTrue(all(s["categories"]==["Global Macro"] for s in renamed["items"]))
            with self.assertRaises(Conflict):
                directory.rename_category(db,LOCAL_OWNER,"reference",directory.RenameCategoryInput(key="macro",revision=stamp,name="Other"))
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["definition"]["settings"]["feeds"][0]["monitoring_reason"],"Shared updated")
            stale=RSS.model_copy(update={"settings":{**RSS.settings,"source_identity":chosen,"monitoring_reason":"Stale overwrite"}})
            with self.assertRaises(Conflict):
                scheduler.configure(LOCAL_OWNER,stale,expected_revision=rss["revision"])
            # Reservation freezes the current reason, even if shared metadata is edited during I/O.
            lease=scheduler._claim(LOCAL_OWNER,rss["id"],rss["revision"],author_key=RSS.settings["endpoint"])
            item=next(s for s in renamed["items"] if s["id"]==owner["id"])
            directory.edit(db,LOCAL_OWNER,"reference",directory.EditInput(id=item["id"],revision=item["revision"],
                name=item["name"],kind=item["kind"],aliases=item["aliases"],categories=item["categories"],monitoring_reason="Next poll"))
            self.assertEqual(lease.monitoring_reason,"Shared updated")
            self.assertEqual(directory.reason_for_definition(db,lease.definition.model_dump()),"Next poll")

    def test_v25_upgrade_consolidates_distinct_reasons_on_merged_sources(self):
        v25=(Path(__file__).parent/"fixtures"/"registry_v25.sql").read_text()
        state,notes=self.root/"old25",self.root/"notes25"
        with patch.object(installation,"SCHEMA",v25),patch.object(installation,"SCHEMA_VERSION",25):
            initialize(state,notes)
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db))
            scheduler.configure(LOCAL_OWNER,X)
            scheduler.configure(LOCAL_OWNER,RSS)
            configs={item["id"]:directory.strip_definition(item["definition"],selection_only=True) for item in scheduler.list(LOCAL_OWNER)}
            configs["reference-rss"]["settings"]["feeds"][0]["monitoring_reason"]="Newsletter context"
            instances=[list(r) for r in db.execute("SELECT * FROM connector_instances")]
            for row in instances:row[3]=json.dumps(_legacy_rss(configs[row[0]]) if row[0]=="reference-rss" else configs[row[0]],sort_keys=True)
            runtime=[_legacy_runtime(r) for r in db.execute("SELECT * FROM connector_runtime")]
        with sqlite3.connect(state/"registry.sqlite3") as db:
            db.executemany("INSERT INTO connector_instances VALUES (?,?,?,?,?,?,?,?)",instances)
            db.executemany("INSERT INTO connector_runtime VALUES ("+",".join("?"*len(runtime[0]))+")",runtime)
            db.execute("INSERT INTO sources VALUES ('merged','reference','Analyst','person','[\"Alias\"]','[\"Rates\"]',3)")
            db.execute("INSERT INTO sources VALUES ('other','reference','Other','person','[]','[]',1)")
            db.executemany("INSERT INTO source_endpoints VALUES ('reference',?,?,?)",[
                ("twitter","https://x.com/mixedcase","merged"),("rss",RSS.settings["endpoint"],"merged"),
                ("twitter","https://x.com/other","other")])
        result=registry_migration.migrate(state,apply=True)
        self.assertEqual((result["from_version"],result["to_version"]),(25,SCHEMA_VERSION))
        with open_installation(state) as (_,db):
            items=directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
            merged=next(s for s in items if s["id"]=="merged")
            self.assertEqual(set(merged["monitoring_reason"].split("\n\n")),{"Macro and rates","Newsletter context"})
            self.assertEqual((merged["revision"],merged["aliases"],merged["categories"]),(3,["Alias"],["Rates"]))
            self.assertEqual(len(merged["endpoints"]),2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
