from datetime import UTC, datetime, timedelta
import json
import time
import unittest
from unittest.mock import patch

from docsrc.acquisition.network import fetch, public_addresses
from docsrc.connectors.base import PollContext, PollLimits, ScheduleDefinition, scoped_fetch
from docsrc.connectors.pubmed import PubMedConnector, PubMedSettings, parse_record
from docsrc.connectors.registry import validate
from docsrc.connectors.rss import RSSConnector, RSSSettings
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentPacket


NOW = datetime(2026, 1, 1, tzinfo=UTC)
XML = b"""<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>7</PMID>
<Article><ArticleTitle>Example paper</ArticleTitle><Abstract><AbstractText Label="RESULTS">Observed effect.</AbstractText></Abstract></Article>
</MedlineCitation></PubmedArticle></PubmedArticleSet>"""
FEED = b"""<rss><channel><item><guid>1</guid><title>First</title><author>A</author>
<link>https://example.org/1</link><description>&lt;p&gt;First excerpt&lt;/p&gt;</description></item>
<item><guid>2</guid><title>Second</title><author>B</author></item></channel></rss>"""


def context(get, *, cursor=None, mode="available", instance="test"):
    return PollContext(instance, cursor, NOW, NOW+timedelta(minutes=1), NOW, NOW, mode,
        AdmissionPolicy.STAGE, PollLimits(), get)


class ConnectorTest(unittest.TestCase):
    def test_public_network_policy(self):
        for address in ("127.0.0.1", "::1", "169.254.169.254", "192.0.2.1", "ff02::1"):
            with patch("socket.getaddrinfo", return_value=[
                (2, 1, 6, "", ("8.8.8.8", 443)), (2, 1, 6, "", (address, 443))]):
                with self.assertRaises(ValueError):
                    public_addresses("example.org")
        for url in ("https://example.com/", "http://example.org", "https://u:p@example.org",
                    "https://example.org:5555/a"):
            with self.assertRaises(ValueError):
                fetch(url, 100, "example.org")

    def test_scope_budget(self):
        get = scoped_fetch(frozenset({"example.org"}), lambda *a: b"1234",
            PollLimits(requests=1, bytes=8), time.monotonic()+5)
        self.assertEqual(get("https://example.org/a", 8, "example.org"), b"1234")
        with self.assertRaises(ValueError):
            get("https://example.org/b", 4, "example.org")

    def test_mixed_admission_and_generic_packets(self):
        connector = RSSConnector()
        cfg = RSSSettings(endpoint="https://example.org/feed",
            author_policies={" A ": AdmissionPolicy.AUTO_SAVE})
        result = connector.poll(cfg, context(lambda *a: FEED))
        self.assertEqual([d.admission for d in result.items], [AdmissionPolicy.AUTO_SAVE, AdmissionPolicy.STAGE])
        self.assertIsInstance(result.items[0].input, DocumentPacket)
        packet = result.items[0].input
        self.assertIn(b"First excerpt", packet.markdown)
        self.assertEqual(packet.coverage, "feed_item_only")
        self.assertEqual(packet.assets[0].role, "provider_record")
        other = connector.poll(cfg, context(lambda *a: FEED, instance="other"))
        self.assertEqual(result.items[0].identity, other.items[0].identity)
        self.assertEqual(result.items[0].revision_key, other.items[0].revision_key)

    def test_from_now_and_locator(self):
        connector = RSSConnector()
        cfg = RSSSettings(endpoint="https://example.org/feed", acquisition="fetch_link")
        result = connector.poll(cfg, context(lambda *a: FEED, mode="from_now"))
        self.assertEqual(result.items, ())
        self.assertEqual(connector.poll(cfg, context(lambda *a: FEED,
            mode="from_now", cursor=result.next_cursor)).items, ())
        edited = connector.poll(cfg, context(lambda *a: FEED.replace(b"First excerpt", b"New"),
            mode="from_now", cursor=result.next_cursor))
        self.assertEqual(edited.items, ())
        new = connector.poll(cfg, context(lambda *a: FEED.replace(b"<guid>1</guid>", b"<guid>3</guid>"),
            mode="from_now", cursor=edited.next_cursor))
        self.assertEqual(len(new.items), 1)
        self.assertIsInstance(new.items[0].input, AcquisitionRequest)
        self.assertEqual(new.items[0].input.locator, "https://example.org/1")
        self.assertTrue(new.items[0].input.observation_assets)
        with self.assertRaises(ValueError):
            connector.poll(cfg, context(lambda *a: b"<!DOCTYPE feed><feed/>"))

    def test_atom_and_retraction(self):
        raw = b'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:at="http://purl.org/atompub/tombstones/1.0"><entry><id>a</id></entry><at:deleted-entry ref="b"/></feed>'
        result = RSSConnector().poll(RSSSettings(endpoint="https://example.org/feed"),
            context(lambda *a: raw))
        self.assertEqual([d.provider_item_id for d in result.items], ["a", "b"])
        self.assertEqual(result.items[1].change, "retracted")
        self.assertEqual(result.items[1].admission, AdmissionPolicy.STAGE)

    def test_pubmed_exact_evidence_and_markdown(self):
        def get(url, limit, host):
            self.assertEqual(host, "eutils.ncbi.nlm.nih.gov")
            if "esearch" in url:
                self.assertIn("datetype=mdat", url)
                return json.dumps({"esearchresult": {"count": "1", "idlist": ["7"]}}).encode()
            return XML
        with patch("docsrc.connectors.pubmed.time.sleep"):
            packet = PubMedConnector().poll(PubMedSettings(query="fixture"),
                context(get)).items[0].input
        self.assertIsInstance(packet, DocumentPacket)
        self.assertEqual(packet.assets[0].data, XML)
        self.assertIn(b"Example paper", packet.markdown)
        self.assertIn(b"Observed effect", packet.markdown)
        self.assertEqual(packet.coverage, "bibliographic_record")
        with self.assertRaises(ValueError):
            parse_record("8", XML, NOW)

    def test_config_and_artifact_validation(self):
        cfg, adapter, model = validate(ScheduleDefinition(kind="rss",
            settings={"endpoint": "https://example.org/feed"}))
        self.assertEqual(adapter.kind, "rss")
        self.assertEqual(cfg.id,"reference-rss")
        self.assertEqual(cfg.model_copy(update={"collection":"biology"}).id,"biology-rss")
        for field in ("id","label"):
            with self.assertRaises(ValueError):
                ScheduleDefinition.model_validate({"kind":"rss",field:"custom"})
        self.assertEqual(model.feeds[0].endpoint, "https://example.org/feed")
        with self.assertRaises(ValueError):
            Artifact("original", "../escape", "text/plain", b"x")

    def test_x_initial_window_options(self):
        account={"author_url":"https://x.com/fixture"}
        current=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                                   settings={"accounts":[account]})
        _,adapter,_=validate(current)
        self.assertEqual(adapter.start_modes,("from_now","backfill"))
        with self.assertRaisesRegex(ValueError,"unsupported connector or initial window"):
            validate(current.model_copy(update={"initial_mode":"available","backfill_days":None}))
        with self.assertRaisesRegex(ValueError,"initial_mode"):
            validate(current.model_copy(update={"settings":{"accounts":[{**account,"initial_mode":"available"}]}}))
