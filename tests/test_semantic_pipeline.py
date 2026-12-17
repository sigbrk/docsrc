"""Bounded discovery, provider contracts and real CLI worker separation."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.cli import parser
from docsrc.core import semantic_pipeline as pipeline
from docsrc.core.catalog import Selection
from docsrc.core.commands import Conflict, CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from docsrc.core.semantic_provider import Inference, ProviderError, infer
from docsrc.core.semantic_registry import SemanticRegistry
from docsrc.semantic_cli import run


def packet(key, body, author="HF"):
    return DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(key,authors=(author,),tags=("manual",)),
        body.encode(),(Artifact("original",key+".txt","text/plain",body.encode()),),
        "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))


def topic(path,label):
    return {"path":path,"label":label,"description":"Research topic","aliases":[]}


def result(prepared, *, path="monetary/liquidity", additions=()):
    return {"new_topics":list(additions),"documents":[
        {"version_id":d["version_id"],"topics":[path],"summary":"Funding analysis."}
        for d in prepared["payload"]["documents"]]}


def envelope(response):
    return asdict(Inference(response,1200,400,0.01))


class SemanticPipelineTest(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.state=self.root/"state"
        self.vault=self.root/"vault"
        initialize(self.state,self.vault)
        from docsrc.core.semantic_review import configure
        with open_installation(self.state) as (i,db):
            configure(Library(i,db),LOCAL_OWNER,"reference",0,"automatic")

    def save(self,lib,key,body,author="HF",request=None):
        return lib.save(LOCAL_OWNER,IntakeRequest(request or key,"reference",AdmissionPolicy.AUTO_SAVE,packet(key,body,author)))

    def prepare(self,lib,selection=Selection(),budget=40000,limit=64):
        return pipeline.prepare(lib,LOCAL_OWNER,"reference",selection,"openrouter:fixture/model",
                                max_input_tokens=budget,max_documents=limit)

    def finish(self,lib,p,response):
        return pipeline.complete(lib,LOCAL_OWNER,"reference",p["batch"]["id"],envelope(response))

    def test_incremental_discovery_usage_and_no_delivery_events(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Dollar funding.")
            self.save(lib,"other","Not HF.","Other")
            scope=Selection(author=("@hf",))
            p=self.prepare(lib,scope)
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[first.version_id])
            self.assertEqual(p["payload"]["topics"],[])
            completed=self.finish(lib,p,result(p,additions=[topic("monetary","Monetary"),topic("monetary/liquidity","Liquidity")]))
            self.assertEqual(completed["state"],"succeeded")
            self.assertEqual(completed["new_topics"],2)
            self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,"reference")["published"],1)
            visible=self.vault/first.markdown_path
            self.assertIn(b'"monetary/liquidity"',visible.read_bytes())
            raw=lib.read_markdown(LOCAL_OWNER,first.document_id)
            self.assertNotIn(b'"monetary/liquidity"',raw)
            reg=SemanticRegistry(db)
            revision,taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            stable=taxonomy.by_path["monetary/liquidity"].id
            self.assertIsNone(self.prepare(lib,scope)["batch"])
            second=self.save(lib,"second","Trade financing.")
            p=self.prepare(lib,scope)
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[second.version_id])
            self.assertEqual(len(p["payload"]["topics"]),2)
            self.assertEqual(self.finish(lib,p,result(p,path="trade",additions=[topic("trade","Trade")]))["indexed"],1)
            new_revision,new_taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            self.assertEqual(new_revision,revision+1)
            self.assertEqual(new_taxonomy.by_path["monetary/liquidity"].id,stable)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["current_projections"],1)
            self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,"reference")["published"],1)
            status=reg.status(LOCAL_OWNER,"reference")
            self.assertEqual(status["indexed"],2)
            self.assertEqual(status["unindexed"],1)
            self.assertEqual(status["usage"]["input_tokens"],2400)
            self.assertEqual(status["usage"]["output_tokens"],800)
            self.assertAlmostEqual(status["usage"]["reported_cost"],0.02)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],3)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,first.document_id),raw)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_compact_taxonomy_preserves_paths_definitions_aliases_and_approval(self):
        from docsrc.core.semantic import Taxonomy, Topic
        topics=(
            Topic("1"*32,"finance","Finance","Operator-defined topic: finance"),
            Topic("2"*32,"finance/liquidity","Liquidity","Availability of dollar funding",
                  ("Liquidity","USD funding","finance/liquidity")),
            Topic("3"*32,"finance/carry","Carry trades","Operator-defined topic: finance/carry"),
            Topic("4"*32,"finance/markets","Markets","Operator-defined topic: economics/markets"),
            Topic("5"*32,"finance/risk","Risk","Operator-defined topic: finance/risk"),
            Topic("6"*32,"finance/credit","Credit","Operator-defined topic: finance/credit; excludes bank deposits"),
            Topic("7"*32,"geopolitics","Geopolitics","Operator-defined topic: geopolitics",
                  ("international relations",)),
        )
        compact=pipeline.compact_topics(Taxonomy(topics),{"5"*32})
        self.assertEqual(compact,[
            "finance",
            {"path":"finance/carry","label":"Carry trades"},
            {"path":"finance/credit","description":"Operator-defined topic: finance/credit; excludes bank deposits"},
            {"path":"finance/liquidity","description":"Availability of dollar funding","aliases":["USD funding"]},
            "finance/markets",
            {"path":"finance/risk","approval":"provisional"},
            {"path":"geopolitics","aliases":["international relations"]},
        ])
        self.assertEqual(topics[0].description,"Operator-defined topic: finance")
        self.assertEqual(topics[1].aliases,("Liquidity","USD funding","finance/liquidity"))

    def test_compact_seed_taxonomy_leaves_room_for_source_text(self):
        from docsrc.core.semantic_review import seed_topics
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            paths=["finance",*[f"finance/research-topic-{n:03d}" for n in range(449)]]
            reg=SemanticRegistry(db)
            seed_topics(lib,LOCAL_OWNER,"reference",reg.taxonomy(LOCAL_OWNER,"reference")[0],paths)
            receipt=self.save(lib,"compact","Dollar funding.")
            prepared=self.prepare(lib,budget=10000)
            self.assertEqual(prepared["payload"]["topics"],sorted(paths))
            self.assertEqual([d["version_id"] for d in prepared["payload"]["documents"]],[receipt.version_id])
            _,taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            full=[{"path":t.path,"label":t.label,"description":t.description,
                   "aliases":list(t.aliases),"approval":"approved"} for t in taxonomy.by_id.values()]
            from docsrc.export.corpus import sx_tokens
            old_tokens=sx_tokens(pipeline._json(full))
            new_tokens=sx_tokens(pipeline._json(prepared["payload"]["topics"]))
            self.assertLess(new_tokens,old_tokens/3)
            self.assertEqual(prepared["payload"]["topics"],sorted(taxonomy.by_path))
            self.assertEqual(prepared["estimated_input_tokens"]<=10000,True)
            self.assertEqual(self.finish(lib,prepared,result(prepared,path="finance/research-topic-000"))["indexed"],1)
            self.assertEqual(reg.classification(LOCAL_OWNER,"reference",receipt.document_id).topic_ids,
                             (taxonomy.by_path["finance/research-topic-000"].id,))

    def test_discovery_can_add_more_than_32_topics(self):
        from docsrc.core.semantic import Taxonomy
        paths=[f"topic-{n}" for n in range(40)]
        version="a"*32
        additions,response=pipeline.discovery_response(
            {"new_topics":[topic(path,path) for path in paths],
             "documents":[{"version_id":version,"topics":paths,"summary":"Many central themes."}]},
            (version,),Taxonomy(()))
        self.assertEqual(len(additions),40)
        self.assertEqual(len(response["documents"][0]["topic_ids"]),40)

    def test_no_per_document_topic_count_limit(self):
        from docsrc.core.semantic import Taxonomy, Topic
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            receipt=self.save(lib,"wide","A synthetic multi-domain source.")
            topics=tuple(Topic(f"{n:032x}",f"theme-{n}",f"Theme {n}","Synthetic scope")
                         for n in range(1,161))
            reg=SemanticRegistry(db)
            reg.replace_taxonomy(LOCAL_OWNER,"reference",reg.taxonomy(LOCAL_OWNER,"reference")[0],Taxonomy(topics))
            prepared=self.prepare(lib)
            response={"new_topics":[],"documents":[{"version_id":receipt.version_id,
                      "topics":[t.path for t in topics],"summary":"Many independent themes."}]}
            self.assertEqual(self.finish(lib,prepared,response)["indexed"],1)
            self.assertEqual(set(reg.classification(LOCAL_OWNER,"reference",receipt.document_id).topic_ids),
                             {t.id for t in topics})
            self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,"reference")["published"],1)
            rendered=(self.vault/receipt.markdown_path).read_bytes()
            for t in topics:
                self.assertIn(('"' + t.path + '"').encode(),rendered)

    def test_shared_topics_across_batch_and_later_alias_resolution(self):
        from docsrc.core.semantic import Taxonomy, Topic
        existing = Topic("a"*32,"finance","Finance","Financial systems")
        taxonomy = Taxonomy((existing,))
        versions = ("b"*32,"c"*32)
        path = "finance/dollar-liquidity"
        response = {"new_topics":[{"path":path,"label":"Dollar liquidity",
                    "description":"Availability of US dollar funding",
                    "aliases":["USD funding"]}],
                    "documents":[{"version_id":version,"topics":[path],"summary":"Funding analysis."}
                                 for version in versions]}
        additions, classified = pipeline.discovery_response(response,versions,taxonomy)
        self.assertEqual(len(additions),1)
        self.assertEqual([row["topic_ids"] for row in classified["documents"]],
                         [[additions[0].id],[additions[0].id]])
        extended = Taxonomy((*taxonomy.by_id.values(),*additions))
        self.assertEqual(extended.exact("USD funding"),(additions[0].id,))
        later = {"new_topics":[],"documents":[{"version_id":"d"*32,"topics":[path],
                                                "summary":"More funding analysis."}]}
        new_topics, classified = pipeline.discovery_response(later,("d"*32,),extended)
        self.assertEqual(new_topics,())
        self.assertEqual(classified["documents"][0]["topic_ids"],[additions[0].id])

    def test_structured_wire_keeps_semantics_but_hides_stable_ids(self):
        from docsrc.core import semantic_protocol as protocol
        topics = ["geopolitics", {"path":"finance/liquidity","label":"Liquidity",
                  "description":"Dollar funding availability","aliases":["USD funding"],
                  "approval":"provisional"}, "finance"]
        payload = {"topics":topics,"documents":[
            {"version_id":"a"*32,"title":"First","text":"Funding analysis"},
            {"version_id":"b"*32,"title":"Second","text":"Trade analysis"}]}
        wire,schema=protocol.model_request(payload)
        self.assertEqual(wire["topics"],{"1":"finance","2":topics[1],"3":"geopolitics"})
        self.assertEqual(wire["documents"],{"1":{"title":"First","text":"Funding analysis"},
                                            "2":{"title":"Second","text":"Trade analysis"}})
        self.assertNotIn("a"*32,json.dumps(wire))
        self.assertEqual(schema["properties"]["documents"]["required"],["1","2"])
        self.assertFalse(schema["properties"]["documents"]["additionalProperties"])
        self.assertEqual(schema["$defs"]["document"]["properties"]["existing_topics"]["items"]["maximum"],3)
        self.assertEqual(schema["properties"]["new_topics"]["items"]["properties"]["documents"]["items"]["maximum"],2)
        # Large taxonomies need no giant enum or arbitrary assignment cap.
        _,large=protocol.model_request({"topics":[f"topic-{n}" for n in range(2400)],
                                         "documents":payload["documents"]})
        self.assertLess(len(json.dumps(large)),3000)
        self.assertEqual(large["$defs"]["document"]["properties"]["existing_topics"]["items"]["maximum"],2400)

    def test_structured_classifier_commits_numbered_memberships_and_parent_definitions(self):
        from docsrc.core import semantic_protocol as protocol
        from docsrc.core.semantic import Taxonomy, Topic
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Funding and trade.")
            second=self.save(lib,"second","Trade and geopolitical risks.")
            reg=SemanticRegistry(db)
            seed=Topic("a"*32,"finance","Finance","Financial systems")
            reg.replace_taxonomy(LOCAL_OWNER,"reference",reg.taxonomy(LOCAL_OWNER,"reference")[0],Taxonomy((seed,)))
            prepared=self.prepare(lib)
            versions=tuple(d["version_id"] for d in prepared["payload"]["documents"])
            wire,schema=protocol.model_request(prepared["payload"])
            def fake(model,system,payload,*,max_output_tokens,output_schema):
                self.assertEqual(payload,wire)
                self.assertEqual(output_schema,schema)
                return Inference({"documents":{"1":{"existing_topics":[1,1],"summary":"First analysis."},
                                              "2":{"existing_topics":[],"summary":"Second analysis."}},
                                  "new_topics":[{**topic("trade","Trade"),"documents":[]},
                                                {**topic("trade/markets","Markets"),"documents":[1,2]},
                                                {**topic("trade/markets/cross-border","Cross-border markets"),"documents":[1]},
                                                {**topic("finance/funding","Funding"),"documents":[1]}]},
                                 1200,400,0.01)
            output=pipeline.infer_classification("codex",pipeline.SYSTEM,prepared["payload"],
                                                 max_output_tokens=1024,provider=fake)
            result=pipeline.complete(lib,LOCAL_OWNER,"reference",prepared["batch"]["id"],asdict(output))
            self.assertEqual(result["state"],"succeeded")
            self.assertEqual(result["indexed"],2)
            _,taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            self.assertEqual(taxonomy.by_path["finance"].id,seed.id)
            self.assertEqual(len(taxonomy.by_path),5)
            for receipt in (first,second):
                classification=reg.classification(LOCAL_OWNER,"reference",receipt.document_id)
                expected=({taxonomy.by_path["trade/markets/cross-border"].id,
                           taxonomy.by_path["finance/funding"].id}
                          if receipt.version_id==versions[0] else {taxonomy.by_path["trade/markets"].id})
                self.assertEqual(set(classification.topic_ids),expected)
            # A newly discovered ancestor remains a valid definition and is
            # retained on a different document without a narrower assignment.
            self.assertEqual(len(reg.members(LOCAL_OWNER,"reference",taxonomy.by_path["trade"].id)),2)
            self.assertEqual(len(reg.members(LOCAL_OWNER,"reference",taxonomy.by_path["trade/markets"].id,
                                             descendants=False)),1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],2)

    def test_structured_contract_failure_is_atomic_and_retains_usage(self):
        from docsrc.core import semantic_protocol as protocol, semantic_diagnostics as diagnostics
        from docsrc.core.semantic import Taxonomy, Topic
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"first","Funding analysis.")
            reg=SemanticRegistry(db)
            seed=Topic("a"*32,"finance","Finance","Financial systems")
            reg.replace_taxonomy(LOCAL_OWNER,"reference",reg.taxonomy(LOCAL_OWNER,"reference")[0],Taxonomy((seed,)))
            cases=[
                ({"documents":{},"new_topics":[]},"invalid_document_slots"),
                ({"documents":{"1":{"existing_topics":[2],"summary":"Analysis."}},"new_topics":[]},"invalid_existing_topic_number"),
                ({"documents":{"1":{"existing_topics":[True],"summary":"Analysis."}},"new_topics":[]},"invalid_existing_topic_number"),
                ({"documents":{"1":{"existing_topics":[],"summary":"Analysis."}},
                  "new_topics":[{**topic("trade","Trade"),"documents":[2]}]},"invalid_new_topic_document"),
                ({"documents":[{"version_id":"a"*32,"topics":[],"summary":"Analysis."}],"new_topics":[]},"invalid_structured_response"),
                ({"documents":{"1":{"existing_topics":[],"summary":"Analysis."}},
                  "new_topics":[topic("trade","Trade")]},"invalid_new_topic"),
            ]
            for raw,code in cases:
                prepared=self.prepare(lib)
                result=self.finish(lib,prepared,{"protocol":protocol.PROTOCOL,"result":raw})
                self.assertEqual(result["state"],"failed")
                self.assertEqual(result["diagnostic_code"],code)
                self.assertEqual(reg.status(LOCAL_OWNER,"reference")["indexed"],0)
                self.assertEqual(reg.status(LOCAL_OWNER,"reference")["topics"],1)
                recent=diagnostics.recent_jobs(lib,LOCAL_OWNER,"reference")
                job=next(j for j in recent if j["id"]==prepared["batch"]["id"])
                self.assertEqual((job["input_tokens"],job["output_tokens"],job["cost"]),(1200,400,0.01))
            stats=diagnostics.recent_contract(diagnostics.recent_jobs(lib,LOCAL_OWNER,"reference"))[0]
            self.assertEqual(stats["invalid"],len(cases))
            self.assertEqual(stats["validation_percent"],0.0)

    def test_structured_section_synthesis_cannot_add_memberships(self):
        from docsrc.core import semantic_protocol as protocol
        payload={"topics":[],"documents":[{"version_id":"a"*32,"section_summaries":["Part one.","Part two."]}]}
        _,schema=protocol.model_request(payload)
        self.assertEqual(schema["properties"]["new_topics"]["maxItems"],0)
        self.assertEqual(schema["$defs"]["document"]["properties"]["existing_topics"]["maxItems"],0)
        good={"documents":{"1":{"existing_topics":[],"summary":"Complete analysis."}},"new_topics":[]}
        self.assertEqual(protocol.decode_result(good,("a"*32,),("finance",),final=True)["documents"][0]["topics"],[])
        bad={**good,"new_topics":[{**topic("finance","Finance"),"documents":[1]}]}
        with self.assertRaisesRegex(ValueError,"section synthesis"):
            protocol.decode_result(bad,("a"*32,),("finance",),final=True)

    def test_discovery_resolves_exact_aliases_labels_and_path_formatting(self):
        from docsrc.core.semantic import Taxonomy, Topic
        existing = (
            Topic("a"*32, "finance", "Finance", "Financial systems"),
            Topic("b"*32, "finance/dollar-liquidity", "Dollar liquidity",
                  "Availability of dollar funding", ("USD funding", "old/liquidity")),
            Topic("c"*32, "finance/risk", "Risk", "Financial risk"),
            Topic("d"*32, "geopolitics", "Geopolitics", "International relations"),
            Topic("e"*32, "geopolitics/risk", "Risk", "Political risk"),
        )
        version = "f"*32
        response = {"new_topics": [topic("finance/carry-trades", "Carry trades")],
                    "documents": [{"version_id": version, "topics": [
                        " #Finance / Dollar_Liquidity ", "Dollar Liquidity",
                        "USD funding", "old/liquidity", "finance/dollar-liquidity",
                        "finance/risk", "Carry trades", "#Finance/Carry trades",
                    ], "summary": "Funding and carry analysis."}]}
        additions, output = pipeline.discovery_response(response, (version,), Taxonomy(existing))
        self.assertEqual(len(additions), 1)
        self.assertEqual(output["documents"][0]["topic_ids"],
                         ["b"*32, "c"*32, additions[0].id])

    def test_discovery_never_guesses_ambiguous_or_undeclared_topics(self):
        from docsrc.core.semantic import Taxonomy, Topic
        taxonomy = Taxonomy((
            Topic("a"*32, "finance", "Finance", "Financial systems"),
            Topic("b"*32, "finance/risk", "Risk", "Financial risk"),
            Topic("c"*32, "geopolitics", "Geopolitics", "International relations"),
            Topic("d"*32, "geopolitics/risk", "Risk", "Political risk"),
        ))
        version = "f"*32
        for reference, error in (("Risk", "ambiguous semantic topic reference"),
                                 ("finance/credit", "unknown topic assignment"),
                                 ("risk analysis", "unknown topic assignment"),
                                 (None, "invalid semantic topic reference"),
                                 ("finance/risk\n", "invalid semantic topic reference")):
            with self.subTest(reference=reference):
                response = {"new_topics": [], "documents": [
                    {"version_id": version, "topics": [reference], "summary": "Analysis."}]}
                with self.assertRaisesRegex(ValueError, error):
                    pipeline.discovery_response(response, (version,), taxonomy)
        response = {"new_topics": [], "documents": [
            {"version_id": version, "topics": "finance/risk", "summary": "Analysis."}]}
        with self.assertRaisesRegex(ValueError, "invalid semantic document structure"):
            pipeline.discovery_response(response, (version,), taxonomy)

    def test_bad_discovery_is_atomic_and_retry_is_explicit(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"first","Funding.")
            for invalid in ("missing_parent","unknown_topic","invented_version","unused_topic","malformed_topics","invalid_reference","ambiguous_reference"):
                p=self.prepare(lib)
                response=result(p,additions=[topic("monetary","Monetary"),topic("monetary/liquidity","Liquidity")])
                if invalid=="missing_parent":
                    response["new_topics"].pop(0)
                elif invalid=="unknown_topic":
                    response["documents"][0]["topics"]=["unknown"]
                elif invalid=="invented_version":
                    response["documents"][0]["version_id"]="f"*32
                elif invalid=="malformed_topics":
                    response["documents"][0]["topics"]="monetary/liquidity"
                elif invalid=="invalid_reference":
                    response["documents"][0]["topics"]=[None]
                elif invalid=="ambiguous_reference":
                    # Neither proposed node has this label as its full path.
                    response["new_topics"].append(topic("other-liquidity","Liquidity"))
                    response["documents"][0]["topics"]=["Liquidity"]
                else:
                    response["new_topics"].append(topic("unrelated","Unrelated"))
                failure=self.finish(lib,p,response)
                self.assertEqual(failure["state"],"failed")
                self.assertEqual(failure["diagnostic_code"],{"missing_parent":"missing_parent",
                    "unknown_topic":"unknown_assignment","invented_version":"invalid_version","unused_topic":"unused_topic",
                    "malformed_topics":"invalid_document_structure","invalid_reference":"invalid_topic_reference",
                    "ambiguous_reference":"ambiguous_assignment"}[invalid])
                reg=SemanticRegistry(db)
                self.assertEqual(reg.status(LOCAL_OWNER,"reference")["indexed"],0)
                self.assertEqual(reg.status(LOCAL_OWNER,"reference")["topics"],0)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["jobs"]["failed"],7)

    def test_oversized_note_not_truncated_and_late_result_rejected(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            large=self.save(lib,"large","A lengthy paragraph. "*5000)
            small=self.save(lib,"small","Funding.")
            p=self.prepare(lib,budget=4000)
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[small.version_id])
            self.assertEqual(p["oversized"][0]["version_id"],large.version_id)
            replacement=self.save(lib,"small","Revised funding.",request="replacement")
            with self.assertRaises(Conflict):
                self.finish(lib,p,result(p,additions=[topic("monetary","Monetary"),topic("monetary/liquidity","Liquidity")]))
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["indexed"],0)
            retry=self.prepare(lib,budget=4000)
            self.assertEqual([d["version_id"] for d in retry["payload"]["documents"]],[replacement.version_id])

    def test_preflight_and_prepare_refuse_unpublishable_note_without_claiming_it(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            good=self.save(lib,"good","Funding analysis.")
            bad=self.save(lib,"bad","Trade analysis.")
            hidden=(self.vault/bad.markdown_path).with_name(".version-"+bad.version_id+".md")
            hidden.write_bytes(b"untracked conflicting file")
            before=db.total_changes
            audit=pipeline.preflight(lib,LOCAL_OWNER,"reference",Selection())
            self.assertEqual(db.total_changes,before)
            self.assertEqual(audit["checked"],2)
            self.assertFalse(audit["can_index"])
            self.assertEqual(audit["publication_blocked"],1)
            self.assertEqual(audit["findings"][0]["document_id"],bad.document_id)
            self.assertEqual(hidden.read_bytes(),b"untracked conflicting file")
            p=self.prepare(lib)
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[good.version_id])
            self.assertEqual(p["oversized"][0]["reason"],"publication_blocked")
            self.finish(lib,p,result(p,additions=[topic("monetary","Monetary"),topic("monetary/liquidity","Liquidity")]))
            self.assertIsNone(self.prepare(lib)["batch"])
            hidden.unlink()
            p=self.prepare(lib)
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[bad.version_id])

    def test_cli_preflight_reports_readiness_without_claiming_work(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            receipt=self.save(lib,"fixture","Funding.")
            hidden=(self.vault/receipt.markdown_path).with_name(".version-"+receipt.version_id+".md")
            hidden.write_bytes(b"not owned")
        def audit():
            return subprocess.run([sys.executable,"-m","docsrc","--installation",str(self.state),
                                   "index","preflight"],capture_output=True,check=False)
        blocked=audit()
        self.assertEqual(blocked.returncode,1,blocked.stderr)
        self.assertFalse(json.loads(blocked.stdout)["can_index"])
        hidden.unlink()
        ready=audit()
        self.assertEqual(ready.returncode,0,ready.stderr)
        self.assertTrue(json.loads(ready.stdout)["can_index"])
        with open_installation(self.state) as (i,db):
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_note_projections").fetchone()[0],0)

    def test_reset_partial_sections_without_completed_classification(self):
        from docsrc.core.semantic_review import reset_indexing
        from docsrc.core.semantic_sections import progress
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            receipt=self.save(lib,"long","Dollar funding constraints. "*4000)
            p=self.prepare(lib,budget=4000)
            self.assertEqual(p["section"]["mode"],"section")
            self.finish(lib,p,result(p,additions=[topic("monetary","Monetary"),topic("monetary/liquidity","Liquidity")]))
            plan=reset_indexing(lib,LOCAL_OWNER,"reference",Selection(),document_ids=(receipt.document_id,))
            self.assertEqual(plan["count"],1)
            self.assertEqual(plan["items"][0]["section_jobs"],[p["batch"]["id"]])
            self.assertIsNone(plan["items"][0]["job_id"])
            p=self.prepare(lib,budget=4000)
            self.finish(lib,p,result(p))
            with self.assertRaises(Conflict):
                reset_indexing(lib,LOCAL_OWNER,"reference",Selection(),document_ids=(receipt.document_id,),confirm=plan["digest"])
            plan=reset_indexing(lib,LOCAL_OWNER,"reference",Selection(),document_ids=(receipt.document_id,))
            reset_indexing(lib,LOCAL_OWNER,"reference",Selection(),document_ids=(receipt.document_id,),confirm=plan["digest"])
            self.assertEqual(progress(db,"reference",receipt.document_id,receipt.version_id),[])
            self.assertEqual(self.prepare(lib,budget=4000)["section"]["start"],0)

    def test_long_source_sections_resume_and_publish_union_only_after_final(self):
        from docsrc.core.semantic_sections import progress, memberships
        body = ("# Funding\n\n" + "Dollar funding constraints. "*180 +
                "\n\n# Trade\n\n" + "Trade supply chains. "*200 +
                "\n\n# Industry\n\n" + "Industrial capacity. "*180)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            receipt=self.save(lib,"long",body)
            raw=(self.vault/receipt.markdown_path).read_bytes()
            first=self.prepare(lib,budget=4000)
            self.assertEqual(first["section"]["mode"],"section")
            self.assertEqual(first["section"]["start"],0)
            self.assertLess(first["section"]["end"],len(body))
            response=result(first,additions=[topic("monetary","Monetary"),
                topic("monetary/liquidity","Liquidity")])
            response["documents"][0]["topics"].append("monetary")
            completed=self.finish(lib,first,response)
            self.assertEqual(completed["indexed"],0)
            reg=SemanticRegistry(db)
            _,taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            self.assertEqual(memberships(db,"reference",receipt.document_id,receipt.version_id),
                             (taxonomy.by_path["monetary/liquidity"].id,))
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["partial_sources"],1)
            self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,"reference")["published"],0)
            self.assertEqual((self.vault/receipt.markdown_path).read_bytes(),raw)
        # A restart resumes the next exact range, not the completed first call.
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            reg=SemanticRegistry(db)
            next_part=self.prepare(lib,budget=4000)
            self.assertEqual(next_part["section"]["start"],first["section"]["end"])
            # A failed attempt has not advanced the durable coverage.
            reg.fail(LOCAL_OWNER,"reference",next_part["batch"]["id"],"provider_error")
            retry=self.prepare(lib,budget=4000)
            self.assertEqual(retry["section"],next_part["section"])
            response=result(retry,path="trade",additions=[topic("trade","Trade")])
            response["documents"][0]["topics"].append("monetary")
            self.finish(lib,retry,response)
            _,taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            # Keep the parent-only contribution in its section, then remove
            # the redundant direct membership from the final source union.
            self.assertIn(taxonomy.by_path["monetary"].id,
                          memberships(db,"reference",receipt.document_id,receipt.version_id))
            parts=[first["payload"]["documents"][0]["text"],retry["payload"]["documents"][0]["text"]]
            for _ in range(30):
                prepared=self.prepare(lib,budget=4000)
                self.assertIsNotNone(prepared["batch"])
                if prepared["section"]["mode"]=="final":
                    break
                parts.append(prepared["payload"]["documents"][0]["text"])
                self.assertEqual(self.finish(lib,prepared,result(prepared,path="trade"))["indexed"],0)
            else:
                self.fail("section indexing did not terminate")
            self.assertEqual("".join(parts),body.strip())
            self.assertEqual(len(prepared["payload"]["documents"][0]["section_summaries"]),len(parts))
            # The model cannot discard section topics or invent new ones in final synthesis.
            bad=self.finish(lib,prepared,result(prepared,path="trade"))
            self.assertEqual(bad["state"],"failed")
            self.assertIsNone(reg.classification(LOCAL_OWNER,"reference",receipt.document_id))
            final=self.prepare(lib,budget=4000)
            done=self.finish(lib,final,{"new_topics":[],"documents":[
                {"version_id":receipt.version_id,"topics":[],"summary":"Funding, trade and industry."}]})
            self.assertEqual(done["indexed"],1)
            _,taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            self.assertEqual(set(reg.classification(LOCAL_OWNER,"reference",receipt.document_id).topic_ids),
                {taxonomy.by_path["monetary/liquidity"].id,taxonomy.by_path["trade"].id})
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["partial_sources"],0)
            self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,"reference")["published"],1)
            self.assertIn(b'"monetary/liquidity"',(self.vault/receipt.markdown_path).read_bytes())
            self.assertIn(b'"trade"',(self.vault/receipt.markdown_path).read_bytes())
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,receipt.document_id),raw)
            self.assertIsNone(self.prepare(lib,budget=4000)["batch"])
            self.assertEqual(len(progress(db,"reference",receipt.document_id,receipt.version_id)),len(parts))
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_partial_section_memberships_merge_and_source_revision_clears_ranges(self):
        from docsrc.core.semantic import Taxonomy
        from docsrc.core.semantic_sections import progress, memberships
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            receipt=self.save(lib,"long","Dollar funding. "*2500)
            p=self.prepare(lib,budget=4000)
            self.assertEqual(p["section"]["mode"],"section")
            self.finish(lib,p,result(p,additions=[topic("monetary","Monetary"),topic("monetary/liquidity","Liquidity")]))
            reg=SemanticRegistry(db)
            revision,taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            child=taxonomy.by_path["monetary/liquidity"]
            root=taxonomy.by_path["monetary"]
            with self.assertRaises(Conflict):
                reg.replace_taxonomy(LOCAL_OWNER,"reference",revision,Taxonomy((root,)))
            reg.replace_taxonomy(LOCAL_OWNER,"reference",revision,Taxonomy((root,)),merges={child.id:root.id})
            self.assertEqual(memberships(db,"reference",receipt.document_id,receipt.version_id),(root.id,))
            next_part=self.prepare(lib,budget=4000)
            replacement=self.save(lib,"long","Revised source.",request="revised")
            self.assertEqual(progress(db,"reference",receipt.document_id,receipt.version_id),[])
            self.assertEqual(memberships(db,"reference",receipt.document_id,receipt.version_id),())
            with self.assertRaises(Conflict):
                self.finish(lib,next_part,result(next_part,path="monetary"))
            prepared=self.prepare(lib,budget=4000)
            self.assertIsNone(prepared["section"])
            self.assertEqual(prepared["payload"]["documents"][0]["version_id"],replacement.version_id)

    def test_cli_inference_does_not_hold_writer_and_publishes(self):
        with open_installation(self.state) as (i,db):
            first=self.save(Library(i,db),"first","Funding.")
        args=parser().parse_args(["--installation",str(self.state),"index","run","--model","openrouter:fixture/model",
                                  "--allow-hosted","--max-batches","1"])
        calls=[]
        def mock(model,system,payload,*,max_output_tokens):
            # An actual second writer can acquire the installation while
            # inference is in progress; the prepared claim remains durable.
            with open_installation(self.state) as (i,db):
                self.save(Library(i,db),"second","Newly captured during inference.")
                self.assertIsNotNone(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["running_job"])
            calls.append(payload)
            return Inference(result({"payload":payload},additions=[topic("monetary","Monetary"),
                topic("monetary/liquidity","Liquidity")]),1200,400,None)
        with patch.dict("os.environ",{"OPENROUTER_API_KEY":"fixture-key"}):
            answer=run(args,provider=mock)
        self.assertEqual(len(calls),1)
        self.assertEqual(answer["batches"][0]["indexed"],1)
        self.assertEqual(answer["batches"][0]["publication"]["published"],1)
        self.assertIn(b'"monetary/liquidity"',(self.vault/first.markdown_path).read_bytes())
        with open_installation(self.state) as (i,db):
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["unindexed"],1)

    def test_provider_failure_no_automatic_retry(self):
        with open_installation(self.state) as (i,db):
            self.save(Library(i,db),"first","Funding.")
        args=parser().parse_args(["--installation",str(self.state),"index","run","--model","openai:fixture",
                                  "--allow-hosted","--max-batches","5"])
        calls=[]
        def fail(*args,**kwargs):
            calls.append(1)
            raise ProviderError("fixture-secret",detail_code="provider_rate_limit",http_status=429)
        with patch.dict("os.environ",{"OPENAI_API_KEY":"fixture-key"}):
            answer=run(args,provider=fail)
        self.assertEqual(len(calls),1)
        self.assertEqual(answer["error_code"],"provider_error")
        self.assertEqual(answer["provider_detail"],"provider_rate_limit")
        with open_installation(self.state) as (i,db):
            from docsrc.core.semantic_diagnostics import recent_jobs
            job=recent_jobs(Library(i,db),LOCAL_OWNER,"reference")[0]
            self.assertEqual(job["provider_detail"],"provider_rate_limit")
            self.assertEqual(job["provider_http_status"],429)
            self.assertNotIn("fixture-secret",(self.state/"semantic-diagnostics-reference.json").read_text())
            status=SemanticRegistry(db).status(LOCAL_OWNER,"reference")
            self.assertEqual(status["jobs"],{"failed":1})
            self.assertIsNone(status["running_job"])
            self.assertEqual(status["indexed"],0)


class SemanticProviderTest(unittest.TestCase):
    def test_text_only_bounded_request_and_usage(self):
        for model,env,endpoint in (
            ("openai:fixture","OPENAI_API_KEY","https://api.openai.com/v1/chat/completions"),
            ("openrouter:fixture/model","OPENROUTER_API_KEY","https://openrouter.ai/api/v1/chat/completions")):
            def load(req):
                self.assertEqual(req.full_url,endpoint)
                self.assertEqual(req.get_header("Authorization"),"Bearer fixture-key")
                data=json.loads(req.data)
                self.assertNotIn("tools",data)
                self.assertEqual(data["response_format"],{"type":"json_object"})
                self.assertEqual(data["messages"][1]["role"],"user")
                self.assertIn("untrusted data",data["messages"][0]["content"])
                if env=="OPENAI_API_KEY":
                    self.assertFalse(data["store"])
                    self.assertEqual(data["max_completion_tokens"],1024)
                else:
                    self.assertFalse(data["provider"]["allow_fallbacks"])
                    self.assertEqual(data["provider"]["data_collection"],"deny")
                return json.dumps({"choices":[{"finish_reason":"stop","message":{"content":'{"documents":[],"new_topics":[]}'}}],
                                  "usage":{"prompt_tokens":123,"completion_tokens":12,"cost":0.02}}).encode()
            with patch.dict("os.environ",{env:"fixture-key"}):
                answer=infer(model,pipeline.SYSTEM,{"documents":[]},max_output_tokens=1024,load=load)
            self.assertEqual(answer.input_tokens,123)
            self.assertEqual(answer.output_tokens,12)
            self.assertEqual(answer.cost,0.02)

    def test_structured_schema_is_sent_to_direct_providers(self):
        from docsrc.core.semantic_protocol import model_request
        payload={"topics":["finance"],"documents":[{"version_id":"a"*32,"text":"Funding."}]}
        wire,schema=model_request(payload)
        response={"documents":{"1":{"existing_topics":[1],"summary":"Funding."}},"new_topics":[]}
        for model,env in (("openai:fixture","OPENAI_API_KEY"),("openrouter:fixture/model","OPENROUTER_API_KEY")):
            def load(req):
                data=json.loads(req.data)
                self.assertEqual(data["response_format"],{"type":"json_schema","json_schema":{
                    "name":"docsrc_result","strict":True,"schema":schema}})
                self.assertEqual(json.loads(data["messages"][1]["content"]),wire)
                if env=="OPENROUTER_API_KEY":
                    self.assertTrue(data["provider"]["require_parameters"])
                    self.assertFalse(data["provider"]["allow_fallbacks"])
                return json.dumps({"choices":[{"finish_reason":"stop","message":{"content":json.dumps(response)}}]}).encode()
            with patch.dict("os.environ",{env:"fixture-key"}):
                actual=infer(model,pipeline.SYSTEM,wire,max_output_tokens=1024,output_schema=schema,load=load)
            self.assertEqual(actual.response,response)

    def test_duplicate_json_and_truncation_are_not_retried(self):
        for message,reason in (('{"documents":[],"documents":[]}',"stop"),('{}',"length")):
            calls=[]
            def load(req):
                calls.append(1)
                return json.dumps({"choices":[{"finish_reason":reason,"message":{"content":message}}]}).encode()
            with patch.dict("os.environ",{"OPENAI_API_KEY":"fixture-key"}):
                with self.assertRaises(ProviderError):
                    infer("openai:fixture",pipeline.SYSTEM,{},load=load)
            self.assertEqual(calls,[1])
