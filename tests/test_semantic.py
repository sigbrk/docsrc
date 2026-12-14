from __future__ import annotations

import unittest

from docsrc.core.semantic import Classification, Taxonomy, Topic, render_enrichment, validate_batch


class SemanticTest(unittest.TestCase):
    def setUp(self):
        self.root = Topic("a" * 32, "monetary", "Monetary systems", "Monetary mechanisms")
        self.liquidity = Topic("b" * 32, "monetary/dollar-liquidity", "Dollar liquidity",
                               "USD funding availability", ("dollar funding", "USD liquidity"))
        self.china = Topic("c" * 32, "china", "China", "Chinese economic affairs")
        self.taxonomy = Taxonomy((self.root, self.liquidity, self.china))
        self.version = "d" * 32
        self.result = Classification(self.version, (self.liquidity.id, self.china.id), "Funding and trade.")

    def test_topic_resolution_and_hierarchy(self):
        self.assertEqual(self.taxonomy.resolve("What about dollar funding in China?"),
                         (self.liquidity.id, self.china.id))
        self.assertEqual(self.liquidity.tag, "monetary/dollar-liquidity")
        self.assertEqual(self.taxonomy.resolve("#monetary/dollar-liquidity"), (self.liquidity.id,))
        self.assertEqual(self.taxonomy.exact("#monetary/dollar-liquidity"), (self.liquidity.id,))
        self.assertEqual(self.taxonomy.resolve("unrelated"), ())
        self.assertEqual(self.taxonomy.descendants(self.root.id), (self.root.id, self.liquidity.id))
        with self.assertRaises(ValueError):
            Taxonomy((self.liquidity,))
        with self.assertRaises(ValueError):
            Taxonomy((self.root, self.root))

    def test_prune_only_assigned_ancestors_with_exact_path_boundaries(self):
        deeper = Topic("e"*32, "monetary/dollar-liquidity/repo", "Repo", "Repo funding")
        sibling = Topic("f"*32, "monetary/rates", "Rates", "Interest rates")
        similar = Topic("1"*32, "monetary-policy", "Monetary policy", "Policy")
        taxonomy = Taxonomy((*self.taxonomy.by_id.values(), deeper, sibling, similar))
        ids = (self.root.id, self.liquidity.id, deeper.id, sibling.id, similar.id, self.china.id)
        expected = (deeper.id, sibling.id, similar.id, self.china.id)
        self.assertEqual(taxonomy.prune_ancestors(ids), expected)
        self.assertEqual(taxonomy.prune_ancestors(expected), expected)
        self.assertEqual(taxonomy.prune_ancestors((self.root.id, similar.id)), (self.root.id, similar.id))
        self.assertEqual(taxonomy.prune_ancestors((self.root.id, deeper.id)), (deeper.id,))
        self.assertEqual(taxonomy.prune_ancestors(()), ())
        self.assertEqual(len(taxonomy.by_id), 6)

    def test_model_batch_requires_exact_versions_and_known_topics(self):
        item = {"version_id": self.version, "topic_ids": [self.china.id], "summary": "Chinese trade."}
        self.assertEqual(validate_batch({"documents": [item]}, (self.version,), self.taxonomy)[0].topic_ids,
                         (self.china.id,))
        for bad in ({**item, "version_id": "e" * 32}, {**item, "topic_ids": ["e" * 32]},
                    {**item, "topic_ids": [self.china.id] * 2}, {**item, "summary": "line\nbreak"}):
            with self.assertRaises(ValueError):
                validate_batch({"documents": [bad]}, (self.version,), self.taxonomy)
        with self.assertRaises(ValueError):
            validate_batch({"documents": []}, (self.version,), self.taxonomy)

    def test_native_render_preserves_body_and_manual_metadata(self):
        raw = b'---\ntitle: "Original"\ntags: ["manual", "china"]\nsummary: "Manual summary"\n---\n\nBody\n![[asset.png]]\n'
        enriched = render_enrichment(raw, self.result, self.taxonomy)
        self.assertEqual(enriched, b'---\ntitle: "Original"\ntags: ["manual", "china", "monetary/dollar-liquidity"]\nsummary: "Manual summary"\ndocsrc_semantic_summary: "Funding and trade."\n---\n\nBody\n![[asset.png]]\n')
        self.assertEqual(render_enrichment(raw, self.result, self.taxonomy), enriched)
        with self.assertRaises(ValueError):
            render_enrichment(enriched, self.result, self.taxonomy)

    def test_legacy_tags_crlf_and_no_header(self):
        raw = b'---\r\ntags:\r\n  - manual\r\n  - "china"\r\ntitle: A title\r\n---\r\nBody\r\n'
        enriched = render_enrichment(raw, self.result, self.taxonomy)
        self.assertIn(b'tags: ["manual", "china", "monetary/dollar-liquidity"]\r\n', enriched)
        self.assertTrue(enriched.endswith(b'---\r\nBody\r\n'))
        self.assertTrue(render_enrichment(b'Body\n', self.result, self.taxonomy).endswith(b'---\nBody\n'))

    def test_bom_prefixed_legacy_frontmatter(self):
        raw = b'\xef\xbb\xbf---\ntags: ["manual"]\n---\nBody\n'
        enriched = render_enrichment(raw, self.result, self.taxonomy)
        self.assertTrue(enriched.startswith(b'\xef\xbb\xbf---\ntags: ["manual", '))
        self.assertTrue(enriched.endswith(b'---\nBody\n'))
        self.assertEqual(enriched.count(b'\xef\xbb\xbf'), 1)

    def test_unsupported_tags_fail_closed(self):
        for raw in (b'---\ntags: *alias\n---\nBody', b'---\ntags: ["x"]\ntags: ["y"]\n---\nBody',
                    b'---\ntags:\n', b'---\n"tags": ["x"]\n---\nBody'):
            with self.assertRaises(ValueError):
                render_enrichment(raw, self.result, self.taxonomy)
