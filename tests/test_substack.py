"""Substack public monitoring shares scheduler, feed identity and intake."""
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.registry import validate
from docsrc.connectors.rss import RSSConnector, RSSSettings
from docsrc.connectors.scheduler import Scheduler
from docsrc.connectors.substack import SubstackConnector, SubstackSettings
from docsrc.core import source_directory
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.catalog import Catalog
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.staging import Staging
from test_connectors import FEED, NOW, context

HOME = "https://study.substack.com"
A = HOME + "/feed"
B = "https://other.example/feed"


class SubstackTest(unittest.TestCase):
    def test_publication_normalization_and_duplicates(self):
        result, adapter, config = validate(ScheduleDefinition(kind="substack",
            settings={"feeds":[{"endpoint":HOME},{"endpoint":B}]}))
        self.assertIsInstance(adapter, SubstackConnector)
        self.assertEqual(result.id, "reference-substack")
        self.assertEqual([f.endpoint for f in config.feeds], [A,B])
        self.assertEqual(SubstackSettings(endpoint=A+"/").feeds[0].endpoint,A)
        for endpoint in ["http://study.substack.com","https://substack.com","https://www.substack.com/feed",
                         HOME+"/p/article", HOME+"/feed?token=private", HOME+"/feed#fragment",
                         "https://u:p@study.substack.com", "https://other.example",
                         "https://127.0.0.1/feed"]:
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                SubstackSettings(endpoint=endpoint)
        with self.assertRaises(ValueError):
            SubstackSettings(feeds=[{"endpoint":HOME},{"endpoint":A}])

    def test_shared_feed_identity_and_coverage(self):
        raw = FEED.replace(b"https://example.org/1", (HOME+"/p/example").encode())
        fetch = lambda *_:raw
        sub = SubstackConnector().poll(SubstackSettings(endpoint=HOME),context(fetch))
        rss = RSSConnector().poll(RSSSettings(endpoint=A),context(fetch))
        self.assertEqual(sub.items,rss.items)
        self.assertEqual(sub.items[0].input.coverage,"feed_item_only")

    def test_publication_scheduling_receipts_and_example_curation(self):
        with tempfile.TemporaryDirectory() as tmp:
            state,notes=Path(tmp)/"state",Path(tmp)/"notes"
            initialize(state,notes)
            calls=[]
            responses={A:FEED,B:FEED}
            def get(url,*_):
                calls.append(url)
                return responses[url]
            now=NOW
            definition=ScheduleDefinition(kind="substack",settings={"feeds":[
                {"endpoint":HOME,"poll_interval_seconds":300,"monitoring_reason":"Research"},
                {"endpoint":B,"poll_interval_seconds":600}]})
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                scheduler=Scheduler(lib,clock=lambda:now,get=get)
                configured=scheduler.configure(LOCAL_OWNER,definition)
                scheduler.control(LOCAL_OWNER,configured["id"],configured["revision"],enabled=True)
                # Explicit homepage selection resolves to the same canonical member.
                scheduler.poll(LOCAL_OWNER,configured["id"],author_url=HOME)
                scheduler.poll(LOCAL_OWNER,configured["id"],author_url=B)
                self.assertEqual(calls,[A,B])
                self.assertEqual(scheduler.due(),[])
            now+=timedelta(minutes=5)
            responses[A]=FEED.replace(b"<guid>1</guid>",b"<guid>3</guid>")
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                scheduler=Scheduler(lib,clock=lambda:now,get=get)
                result=scheduler.poll(LOCAL_OWNER,configured["id"],manual=False)
                self.assertEqual(calls,[A,B,A])
                self.assertEqual(result["counts"],{"replayed":0,"staged":1})
                sources=source_directory.list_sources(db,LOCAL_OWNER,"reference")["items"]
                source=next(s for s in sources if s["endpoints"][0]["locator"]==A)
                self.assertEqual(source["endpoints"][0]["platform"],"substack")
                self.assertEqual(source["monitoring_reason"],"Research")
                staging=Staging(lib)
                items=staging.list(LOCAL_OWNER,monitored_source=source["id"])["items"]
                self.assertEqual(len(items),1)
                preference=items[0]["preference_sources"][0]
                self.assertEqual((preference["kind"],preference["source_key"]),("substack",A))
                examples=staging.example_page(LOCAL_OWNER,"reference",kind="rss",author="A")
                self.assertEqual(len(examples["items"]),1)

    def test_cross_connector_document_deduplication(self):
        with tempfile.TemporaryDirectory() as tmp:
            state,notes=Path(tmp)/"state",Path(tmp)/"notes"
            initialize(state,notes)
            with open_installation(state) as (i,db):
                lib=Library(i,db); scheduler=Scheduler(lib,clock=lambda:NOW,get=lambda *_:FEED)
                for kind,endpoint in [("rss",A),("substack",HOME)]:
                    configured=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind=kind,
                        initial_mode="available",settings={"endpoint":endpoint,"admission":"auto_save"}))
                    result=scheduler.poll(LOCAL_OWNER,configured["id"])
                    self.assertIsNone(result["error_code"],result)
                self.assertEqual(Catalog(lib).search(LOCAL_OWNER)["total"],2)


if __name__ == "__main__":
    unittest.main()
