"""Disposable provider fixtures: no live access or credentials."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.acquisition.dispatch import produce
from docsrc.acquisition.providers import canonical_publication_url
from docsrc.connectors.base import PollContext, PollLimits
from docsrc.connectors.pubmed import parse_record
from docsrc.connectors.rss import RSSConnector, RSSSettings
from docsrc.core.commands import Actor, Conflict, CoreError, IntakeRequest, IntegrityError, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact

DOI = "10.1234/example"
PUBMED = "https://pubmed.ncbi.nlm.nih.gov/7/"
FEED_URL = "https://example.org/feed"
XML = b"""<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>7</PMID>
<Article><ArticleTitle>Fixture paper</ArticleTitle><Abstract><AbstractText>Abstract text.</AbstractText></Abstract></Article>
</MedlineCitation><PubmedData><ArticleIdList><ArticleId IdType="pubmed">7</ArticleId>
<ArticleId IdType="doi">10.1234/Example</ArticleId></ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>"""
SEARCH = b'{"esearchresult":{"count":"1","idlist":["7"]}}'
EMPTY_SEARCH = b'{"esearchresult":{"count":"0","idlist":[]}}'
CROSSREF = json.dumps({"status":"ok","message":{"DOI":DOI.upper(),"title":["Fixture publication"],
                        "author":[{"given":"A","family":"Writer"}],
                        "published":{"date-parts":[[2024,2,3]]},
                        "abstract":"<p>Supplied abstract.</p><script>hidden()</script>"}}).encode()
FEED = b"""<rss xmlns:podcast="https://podcastindex.org/namespace/1.0"><channel><title>Fixture podcast</title>
<item><guid>episode-1</guid><title>Episode one</title><link>https://example.org/one</link>
<description>&lt;p&gt;First excerpt&lt;/p&gt;</description>
<enclosure url="https://example.org/never-download.mp3" type="audio/mpeg"/>
<podcast:transcript url="https://example.org/one.vtt" type="text/vtt" language="en"/></item>
<item><guid>episode-2</guid><title>Episode two</title><description>Second excerpt</description></item>
</channel></rss>"""
VTT = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nEpisode transcript words.\n"


def reddit_listing(children):
    return {"kind":"Listing","data":{"children":children}}


def reddit_fixture():
    return json.dumps([reddit_listing([{"kind":"t3","data":{"id":"abc123","title":"Focal title",
                     "selftext":"Focal post body","author":"poster","created_utc":1700000000}}]),
                       reddit_listing([{"kind":"t1","data":{"id":"comment1","link_id":"t3_abc123",
                           "parent_id":"t3_abc123","author":"commenter","body":"Separate discussion",
                           "replies":reddit_listing([{"kind":"t1","data":{"id":"reply1","link_id":"t3_abc123",
                               "parent_id":"t1_comment1","body":"Nested reply","replies":""}}])}},
                           {"kind":"more","data":{"count":10}}])]).encode()


class ProviderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root/"state"
        self.notes = self.root/"notes"
        initialize(self.state, self.notes)

    def command(self, key, locator, **options):
        return IntakeRequest(key, "reference", AdmissionPolicy.AUTO_SAVE, AcquisitionRequest(locator, **options))

    def test_pubmed_and_verified_doi_converge_without_new_version(self):
        self.assertEqual(canonical_publication_url("pmid:7"), PUBMED)
        self.assertEqual(canonical_publication_url("doi:10.1234/EXAMPLE"), "https://doi.org/"+DOI)
        def get(url, size, host, **kw):
            self.assertEqual(host,"eutils.ncbi.nlm.nih.gov")
            return SEARCH if "esearch" in url else XML
        with open_installation(self.state) as (i, db), patch("docsrc.acquisition.providers.fetch", side_effect=get), patch("docsrc.acquisition.providers.time.sleep"):
            lib = Library(i,db)
            direct = acquire(lib, LOCAL_OWNER, self.command("pmid",PUBMED))
            doi = acquire(lib, LOCAL_OWNER, self.command("doi","https://doi.org/"+DOI))
            self.assertEqual(direct.version_id,doi.version_id)
            self.assertEqual(doi.status,"duplicate")
            self.assertEqual(lib.read_observation_artifact(LOCAL_OWNER,"reference","doi","provider_response","doi-search.json"),SEARCH)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,doi.document_id,doi.version_id,"provider_record","pubmed.xml"),XML)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"],"bibliographic_record")
            self.assertEqual(len(lib.versions(LOCAL_OWNER,doi.document_id)),1)

    def test_crossref_only_and_ambiguous_or_wrong_doi(self):
        with open_installation(self.state) as (i, db):
            lib = Library(i,db)
            with patch("docsrc.acquisition.providers.fetch",side_effect=[EMPTY_SEARCH,CROSSREF]) as get:
                receipt = acquire(lib,LOCAL_OWNER,self.command("crossref","https://doi.org/"+DOI))
                self.assertEqual(get.call_count,2)
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["namespace"],"doi")
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["metadata"]["authors"],["A Writer"])
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,receipt.document_id,receipt.version_id,"provider_record","crossref.json"),CROSSREF)
            note=lib.read_markdown(LOCAL_OWNER,receipt.document_id)
            self.assertIn(b"Supplied abstract",note)
            self.assertNotIn(b"hidden()",note)
            with patch("docsrc.acquisition.providers.fetch",return_value=b'{"esearchresult":{"count":"2","idlist":["7","8"]}}'):
                with self.assertRaisesRegex(CoreError,"ambiguous"):
                    acquire(lib,LOCAL_OWNER,self.command("ambiguous","https://doi.org/"+DOI,reprocess=True))
            with patch("docsrc.acquisition.providers.fetch",side_effect=[SEARCH,XML.replace(b"10.1234/Example",b"10.1234/wrong")]), patch("docsrc.acquisition.providers.time.sleep"):
                with self.assertRaisesRegex(ValueError,"DOI evidence"):
                    acquire(lib,LOCAL_OWNER,self.command("wrong","https://doi.org/"+DOI,reprocess=True))
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)

    def test_feed_observation_bytes_and_unchanged_item_revisions(self):
        changed = FEED.replace(b"Second excerpt",b"Updated excerpt")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.acquisition.providers.fetch",side_effect=[FEED,changed]) as get:
                first=acquire(lib,LOCAL_OWNER,self.command("feed-first",FEED_URL))
                second=acquire(lib,LOCAL_OWNER,self.command("feed-second",FEED_URL))
                self.assertEqual(get.call_count,2)
            self.assertEqual(len(first.items),2)
            self.assertEqual(first.items[0].version_id,second.items[0].version_id)
            self.assertEqual(second.items[0].status,"duplicate")
            self.assertNotEqual(first.items[1].version_id,second.items[1].version_id)
            for result,raw in ((first,FEED),(second,changed)):
                for item in result.items:
                    self.assertEqual(lib.read_observation_artifact(LOCAL_OWNER,"reference",item.request_id,"provider_response","feed.xml"),raw)
            self.assertEqual(db.execute("SELECT count(DISTINCT path) FROM observation_artifacts").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],3)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),2)
            with patch("docsrc.acquisition.providers.fetch",side_effect=AssertionError("must not repeat fetch")):
                self.assertEqual(acquire(lib,LOCAL_OWNER,self.command("feed-second",FEED_URL)),second)
            other=Actor("other",frozenset({"reference"}))
            with self.assertRaises(CoreError):
                lib.read_observation_artifact(other,"reference",first.items[0].request_id,"provider_response","feed.xml")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_observation_intent_recovery(self):
        now=datetime.now(UTC)
        first=replace(parse_record("7",XML,now),observation_assets=(Artifact("provider_response","lookup.json","application/json",b'{"first":true}'),))
        second=replace(first,observation_assets=(Artifact("provider_response","lookup.json","application/json",b'{"second":true}'),))
        def cmd(key,packet):
            return IntakeRequest(key,"reference",AdmissionPolicy.AUTO_SAVE,packet)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            saved=lib.save(LOCAL_OWNER,cmd("first",first))
            from docsrc.core.library import write_new
            def interrupt(path,data):
                if path.parent == self.notes/"reference"/"documents"/"raw":
                    raise OSError("fixture interruption")
                return write_new(path,data)
            with patch("docsrc.core.library.write_new",side_effect=interrupt):
                with self.assertRaises(OSError):
                    lib.save(LOCAL_OWNER,cmd("second",second))
            self.assertEqual(db.execute("SELECT count(*) FROM save_intents").fetchone()[0],1)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            lib.recover()
            replay=lib.save(LOCAL_OWNER,cmd("second",second))
            self.assertEqual(replay.version_id,saved.version_id)
            self.assertEqual(replay.status,"duplicate")
            self.assertEqual(lib.read_observation_artifact(LOCAL_OWNER,"reference","second","provider_response","lookup.json"),b'{"second":true}')
            with self.assertRaises(Conflict):
                lib.save(LOCAL_OWNER,cmd("second",first))
            self.assertEqual(list(i.work.iterdir()),[])

    def test_podcast_reuses_feed_identity_and_published_transcript_only(self):
        def get(url,size,host,**kw):
            if url==FEED_URL:
                return FEED
            self.assertEqual(url,"https://example.org/one.vtt")
            self.assertEqual(kw["content_type"],"text/vtt")
            return VTT
        with open_installation(self.state) as (i,db), patch("docsrc.acquisition.providers.fetch",side_effect=get) as fetch:
            lib=Library(i,db)
            feed=acquire(lib,LOCAL_OWNER,self.command("feed",FEED_URL))
            pod=acquire(lib,LOCAL_OWNER,self.command("podcast",FEED_URL,profile="podcast",episode="episode-1",language="en",podcast_transcript=True))
            self.assertEqual(pod.items[0].document_id,feed.items[0].document_id)
            self.assertEqual(fetch.call_count,3)
            r=pod.items[0]
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,r.document_id,r.version_id,"transcript","episode.vtt"),VTT)
            self.assertIn(b"Episode transcript words",lib.read_markdown(LOCAL_OWNER,r.document_id))
            with self.assertRaisesRegex(CoreError,"no unique"):
                acquire(lib,LOCAL_OWNER,self.command("unknown",FEED_URL,profile="podcast",episode="missing"))

    def test_supplied_provider_and_reddit_context(self):
        raw=reddit_fixture()
        supplied=Artifact("provider_record","record.json","application/json",raw)
        with open_installation(self.state) as (i,db), patch("docsrc.acquisition.providers.fetch",side_effect=AssertionError("supplied evidence must not retrieve")):
            lib=Library(i,db)
            packet=acquire(lib,LOCAL_OWNER,self.command("reddit","https://old.reddit.com/r/test/comments/abc123/title/",evidence=(supplied,)))
            note=lib.read_markdown(LOCAL_OWNER,packet.document_id)
            self.assertIn(b"Focal post body",note)
            self.assertIn(b"Separate discussion",note)
            self.assertIn(b"Nested reply",note)
            self.assertIn(b"parent t1",note)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,packet.document_id,packet.version_id,"provider_record","reddit.json"),raw)
            duplicate=acquire(lib,LOCAL_OWNER,self.command("reddit-canonical","https://www.reddit.com/comments/abc123/",evidence=(supplied,)))
            self.assertEqual(packet.version_id,duplicate.version_id)
            with self.assertRaises(ValueError):
                acquire(lib,LOCAL_OWNER,self.command("wrong-reddit","https://www.reddit.com/comments/xyz/",evidence=(supplied,)))
            pub=acquire(lib,LOCAL_OWNER,self.command("supplied-pubmed",PUBMED,evidence=(Artifact("provider_record","record.xml","application/xml",XML),)))
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,pub.document_id,pub.version_id,"provider_record","pubmed.xml"),XML)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),2)

    def test_reddit_denial_does_not_fallback(self):
        with open_installation(self.state) as (i,db), patch("docsrc.acquisition.providers.fetch",side_effect=ValueError("access denied")) as fetch:
            with self.assertRaisesRegex(ValueError,"access denied"):
                acquire(Library(i,db),LOCAL_OWNER,self.command("denied","https://www.reddit.com/comments/abc123/"))
            fetch.assert_called_once()
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],0)

    def test_tombstones_do_not_replace_saved_item(self):
        feed=b'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:at="http://purl.org/atompub/tombstones/1.0"><entry><id>a</id><title>A</title></entry></feed>'
        deleted=feed.replace(b'<entry><id>a</id><title>A</title></entry>',b'<at:deleted-entry ref="a"/>')
        with open_installation(self.state) as (i,db),patch("docsrc.acquisition.providers.fetch",side_effect=[feed,deleted]):
            lib=Library(i,db)
            first=acquire(lib,LOCAL_OWNER,self.command("atom",FEED_URL))
            with self.assertRaisesRegex(CoreError,"non-retracted"):
                acquire(lib,LOCAL_OWNER,self.command("tombstone",FEED_URL))
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["version_id"],first.items[0].version_id)

    def test_feed_link_retrieval_does_not_confuse_discovery_with_target_record(self):
        raw = b"<rss><channel><item><guid>paper</guid><title>Paper</title><link>" + PUBMED.encode() + b"</link></item></channel></rss>"
        now = datetime.now(UTC)
        context = PollContext("fixture",None,now,now+timedelta(seconds=60),now,now,
                              "available",AdmissionPolicy.AUTO_SAVE,PollLimits(),lambda *_:raw)
        discovery = RSSConnector().poll(RSSSettings(endpoint=FEED_URL,acquisition="fetch_link"),context).items[0]
        self.assertEqual(discovery.input.evidence,())
        self.assertEqual(len(discovery.input.observation_assets),2)
        with open_installation(self.state) as (i,db), patch("docsrc.acquisition.providers.fetch",return_value=XML) as fetch:
            lib=Library(i,db)
            receipt=acquire(lib,LOCAL_OWNER,IntakeRequest("linked","reference",AdmissionPolicy.AUTO_SAVE,discovery.input))
            fetch.assert_called_once()
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,receipt.document_id,receipt.version_id,"provider_record","pubmed.xml"),XML)
            self.assertEqual(lib.read_observation_artifact(LOCAL_OWNER,"reference","linked","provider_response","feed.xml"),raw)

    def test_cli_supplied_record(self):
        path=self.root/"record.xml"
        path.write_bytes(XML)
        result=subprocess.run([sys.executable,"-m","docsrc","--installation",str(self.state),"add","pmid:7","--record-file",str(path),"--request-id","cli"],capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        with open_installation(self.state) as (i,db):
            self.assertEqual(Library(i,db).list(LOCAL_OWNER)[0]["external_id"],"7")


if __name__=="__main__":
    unittest.main()
