"""Substack public monitoring shares scheduler, feed identity and intake."""
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from docsrc.acquisition.web import website
from docsrc.core.models import AcquisitionRequest
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.registry import validate
from docsrc.connectors.rss import RSSConnector, RSSSettings, CONTENT
from docsrc.connectors.scheduler import Scheduler
from docsrc.connectors.substack import (SubstackConnector, SubstackSettings,
    LIKELY_PAID_PREVIEW, likely_paid_preview)
from docsrc.core import source_directory
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.catalog import Catalog, Selection
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.staging import Staging
from test_connectors import FEED, NOW, context

HOME = "https://study.substack.com"
A = HOME + "/feed"
B = "https://other.example/feed"


POST = HOME + "/p/example"


def preview_feed(html: str, *, key: str = "1", description: str = "") -> bytes:
    root = ET.Element("rss")
    item = ET.SubElement(ET.SubElement(root, "channel"), "item")
    for field, text in [("guid", key), ("link", POST), ("title", "Example post"),
                        ("description", description), (CONTENT + "encoded", html)]:
        ET.SubElement(item, field).text = text
    return ET.tostring(root, encoding="utf-8")


class SubstackTest(unittest.TestCase):
    def test_paid_preview_heuristic_positive_only(self):
        cta = f'<p><a href="{POST}">Read more</a></p>'
        samples = [
            ("<p>Excerpt</p>" + cta, True),
            (f'<p>Long preview</p><p><a href="{POST}?utm_source=rss"><b>Read</b> more</a></p>', True),
            ('<a href="/p/example/">Read more</a>\n', True),
            ("<p>Short but complete.</p>", False),
            ("<p>Read more</p>", False),
            (cta + "<p>Continues after the link.</p>", False),
            (cta + '<img src="https://example.org/image.png">', False),
            (f'<a href="{HOME}/p/another">Read more</a>', False),
            ('<a href="https://different.example/p/example">Read more</a>', False),
            ('<a href="#">Read more</a>', False),
            (f'<a href="{POST}">Subscribe</a>', False),
            (f'<script>{cta}</script>', False),
            (f'<div hidden>{cta}</div>', False),
        ]
        for body, expected in samples:
            with self.subTest(body=body):
                raw = preview_feed(body)
                node = ET.fromstring(raw).find("channel/item")
                self.assertEqual(likely_paid_preview(node, POST), expected)
                sub = SubstackConnector().poll(SubstackSettings(endpoint=HOME), context(lambda *_:raw))
                rss = RSSConnector().poll(RSSSettings(endpoint=A), context(lambda *_:raw))
                self.assertEqual(sub.items[0].intake_tags, (LIKELY_PAID_PREVIEW,) if expected else ())
                self.assertEqual(rss.items[0].intake_tags, ())
                self.assertEqual(sub.items[0].identity,rss.items[0].identity)
                self.assertEqual(sub.items[0].revision_key,rss.items[0].revision_key)
        # A description/teaser alone is not a reliable body marker.
        raw = preview_feed("", description=cta)
        self.assertFalse(likely_paid_preview(ET.fromstring(raw).find("channel/item"),POST))

    def test_preview_labels_are_durable_and_replay_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            state,notes=Path(tmp)/"state",Path(tmp)/"notes"
            initialize(state,notes)
            body=f'<p>Excerpt</p><p><a href="{POST}">Read more</a></p>'
            raw=preview_feed(body)
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                scheduler=Scheduler(lib,clock=lambda:NOW,get=lambda *_:raw)
                config=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",
                    initial_mode="available", settings={"feeds":[{"endpoint":HOME}]}))
                # An item discovered before classification was introduced
                # does not conflict with the same immutable revision now.
                with patch.object(SubstackConnector,"intake_tags",return_value=()):
                    first=scheduler.poll(LOCAL_OWNER,config["id"])
                    self.assertEqual(first["counts"],{"replayed":0,"staged":1})
                replay=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(replay["error_code"],replay)
                self.assertEqual(replay["counts"],{"replayed":1})
                raw=preview_feed(body,key="2")
                result=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertEqual(result["counts"],{"replayed":0,"staged":1})
                outputs=[item["outputs"][0]["metadata"]["tags"]
                         for item in Staging(lib).list(LOCAL_OWNER)["items"]]
                self.assertCountEqual(outputs,[[],[LIKELY_PAID_PREVIEW]])

    def test_preview_labels_on_link_acquisition_and_save(self):
        body=f'<p>Excerpt</p><p><a href="{POST}">Read more</a></p>'
        raw=preview_feed(body)
        for acquisition in ("provider_record","fetch_link","bookmark_link"):
            with self.subTest(acquisition=acquisition), tempfile.TemporaryDirectory() as tmp:
                state,notes=Path(tmp)/"state",Path(tmp)/"notes"
                initialize(state,notes)
                with open_installation(state) as (i,db):
                    lib=Library(i,db)
                    scheduler=Scheduler(lib,clock=lambda:NOW,get=lambda *_:raw)
                    # Do not retrieve pages: check the frozen staged link
                    # request and an auto-saved feed record.
                    settings={"endpoint":HOME,"acquisition":acquisition}
                    if acquisition=="provider_record":
                        settings["admission"]="auto_save"
                    config=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",
                        initial_mode="available",settings=settings))
                    result=scheduler.poll(LOCAL_OWNER,config["id"])
                    self.assertIsNone(result["error_code"],result)
                    if acquisition=="provider_record":
                        result=Catalog(lib).search(LOCAL_OWNER,Selection(tags=(LIKELY_PAID_PREVIEW,)))
                        self.assertEqual(result["total"],1)
                        self.assertEqual(result["items"][0]["metadata"]["tags"],[LIKELY_PAID_PREVIEW])
                    else:
                        item=Staging(lib).list(LOCAL_OWNER)["items"][0]
                        self.assertEqual(item["input"]["tags"],[LIKELY_PAID_PREVIEW])


    def test_publication_normalization_and_duplicates(self):
        result, adapter, config = validate(ScheduleDefinition(kind="substack",
            settings={"feeds":[{"endpoint":HOME},{"endpoint":B}]}))
        self.assertIsInstance(adapter, SubstackConnector)
        self.assertEqual(result.id, "reference-substack")
        self.assertEqual([f.endpoint for f in config.feeds], [A,B])
        self.assertEqual(SubstackSettings(endpoint=A+"/").feeds[0].endpoint,A)
        self.assertEqual(SubstackSettings(endpoint="https://other.example").feeds[0].endpoint,B)
        self.assertEqual(SubstackSettings(endpoint="https://www.other.example/").feeds[0].endpoint,
                         "https://www.other.example/feed")
        for endpoint in ["http://study.substack.com","https://substack.com","https://www.substack.com/feed",
                         HOME+"/p/article", HOME+"/feed?token=private", HOME+"/feed#fragment",
                         "https://u:p@study.substack.com", "https://other.example/p/article",
                         "https://127.0.0.1/feed"]:
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                SubstackSettings(endpoint=endpoint)
        with self.assertRaises(ValueError):
            SubstackSettings(feeds=[{"endpoint":HOME},{"endpoint":A}])

    def test_skip_detected_previews_only(self):
        import xml.etree.ElementTree as ET
        preview = preview_feed(f'<p>Excerpt</p><p><a href="{POST}">Read more</a></p>')
        root = ET.fromstring(preview)
        full = ET.fromstring(preview_feed("<p>Complete article.</p>",key="2"))
        root.find("channel").append(full.find("channel/item"))
        raw = ET.tostring(root)
        for acquisition in ("provider_record","fetch_link","bookmark_link"):
            settings = SubstackSettings(endpoint=HOME,skip_paid_previews=True,acquisition=acquisition)
            result = SubstackConnector().poll(settings,context(lambda *_:raw))
            self.assertEqual([item.provider_item_id for item in result.items],["2"])
            self.assertEqual(result.next_cursor,{"baseline_ids":[]})
        # Authenticated acquisition must not skip paid previews that it could upgrade.
        settings=SubstackSettings(endpoint=HOME,skip_paid_previews=True,acquisition="subscriber")
        self.assertEqual(len(SubstackConnector().poll(settings,context(lambda *_:raw)).items),2)
        # Skipped previews can be picked up when the setting changes.
        settings=SubstackSettings(endpoint=HOME,skip_paid_previews=False)
        self.assertEqual(len(SubstackConnector().poll(settings,context(lambda *_:raw)).items),2)
        with tempfile.TemporaryDirectory() as tmp:
            state,notes=Path(tmp)/"state",Path(tmp)/"notes"
            initialize(state,notes)
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                scheduler=Scheduler(lib,clock=lambda:NOW,get=lambda *_:raw)
                definition=ScheduleDefinition(kind="substack",initial_mode="available",
                    settings={"endpoint":HOME,"skip_paid_previews":True,"admission":"auto_save"})
                config=scheduler.configure(LOCAL_OWNER,definition)
                result=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(result["error_code"],result)
                self.assertEqual(Catalog(lib).search(LOCAL_OWNER)["total"],1)
                self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],1)
                updated=definition.model_copy(update={"settings":{"endpoint":HOME,"skip_paid_previews":False,"admission":"auto_save"}})
                scheduler.configure(LOCAL_OWNER,updated,expected_revision=config["revision"])
                result=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(result["error_code"],result)
                self.assertEqual(Catalog(lib).search(LOCAL_OWNER)["total"],2)

    def test_large_rss_feed_with_full_articles(self):
        from docsrc.connectors.rss import DEFAULT_FEED_BYTES
        from dataclasses import replace
        body="<p>"+("Lorem ipsum text. " * 45000)+"</p>"
        root=ET.fromstring(preview_feed(body))
        root.find("channel").append(ET.fromstring(preview_feed(body,key="2")).find("channel/item"))
        raw=ET.tostring(root)
        self.assertGreater(len(raw),1024*1024)
        calls=[]
        def get(url,size,host):
            calls.append(size)
            self.assertLessEqual(len(raw),size)
            return raw
        result=SubstackConnector().poll(SubstackSettings(endpoint=HOME),context(get))
        self.assertEqual(len(result.items),2)
        self.assertEqual(calls,[DEFAULT_FEED_BYTES])
        ctx=context(get)
        ctx=replace(ctx,limits=replace(ctx.limits,bytes=3*1024*1024))
        SubstackConnector().poll(SubstackSettings(endpoint=HOME),ctx)
        self.assertEqual(calls[-1],3*1024*1024)
        settings=SubstackSettings(endpoint=HOME,max_feed_bytes=20*1024*1024,max_item_bytes=4*1024*1024)
        ctx=replace(ctx,limits=replace(ctx.limits,bytes=24*1024*1024))
        SubstackConnector().poll(settings,ctx)
        self.assertEqual(calls[-1],20*1024*1024)
        with self.assertRaisesRegex(ValueError,"max_item_bytes"):
            SubstackConnector().poll(SubstackSettings(endpoint=HOME,max_item_bytes=1024),context(get))
        with self.assertRaisesRegex(ValueError,"feed byte budget"):
            SubstackConnector().poll(SubstackSettings(endpoint=HOME,max_feed_bytes=1024),context(lambda *_:raw))
        # Host defaults apply to new or unset settings, not explicit overrides.
        with patch.dict("os.environ",{"DOCSRC_RSS_MAX_FEED_MIB":"24","DOCSRC_RSS_MAX_ITEM_MIB":"3"}):
            publication=SubstackSettings(endpoint=HOME).feeds[0]
            self.assertEqual(publication.max_feed_bytes,24*1024*1024)
            self.assertEqual(publication.max_item_bytes,3*1024*1024)
            self.assertEqual(SubstackSettings(endpoint=HOME,max_feed_bytes=1234).feeds[0].max_feed_bytes,1234)
        budget=ScheduleDefinition(kind="substack",settings={"endpoint":HOME},budget={"bytes":24*1024*1024})
        self.assertEqual(budget.budget.bytes,24*1024*1024)

    def test_direct_post_keeps_headings_and_escapes_literal_markdown(self):
        html = (b'<head><title>Issue #1</title></head><article><h3>Section</h3>'
                b'<p>First\nparagraph</p><p>[Link](url)</p></article><aside>Hidden</aside>')
        with patch("docsrc.acquisition.web.retrieve", return_value=(POST, "text/html", html)):
            packet = website(AcquisitionRequest(POST))
        self.assertEqual(packet.metadata.title, "Issue #1")
        self.assertEqual(packet.markdown, b"### Section\n\nFirst paragraph\n\n\\[Link\\]\\(url\\)\n")

    def test_substack_feed_preserves_visible_blocks(self):
        raw = preview_feed('<h2>First <em>section</em></h2><p>One</p><p>Two</p>'
                           '<script>secret</script><h6>Details</h6><p># literal</p>')
        packet = SubstackConnector().poll(SubstackSettings(endpoint=HOME), context(lambda *_:raw)).items[0].input
        self.assertIn(b"## First section\n\nOne\n\nTwo\n\n###### Details\n\n\\# literal", packet.markdown)
        self.assertNotIn(b"secret", packet.markdown)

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
