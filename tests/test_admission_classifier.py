"""Admission classifier contract and frozen-poll integration (no hosted calls)."""
from dataclasses import replace
from contextlib import redirect_stdout
import io
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

from pydantic import ValidationError
from docsrc.core import admission_classifier as classifier, delivery, transient
from docsrc.core.admission_policy import (
    BatchJudgments, ClassifierSettings, Judgment, PolicyOverride, Rubric, RubricAddition,
    SourcePolicy, ResolvedSourcePolicy, Example, Thresholds, disposition, legacy_override, uncertain,
)
from docsrc.core.commands import LOCAL_OWNER, Actor, Conflict, CoreError, ReviewCommand, IntakeRequest
from docsrc.core.deletion import delete_batch, plan_batch_delete
from docsrc.core.installation import open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy
from docsrc.core.semantic_provider import Inference
from docsrc.core.staging import Staging
from docsrc.connectors.base import PollResult, ScheduleDefinition
from docsrc.connectors.scheduler import LeaseLost, Scheduler
from docsrc.cli import main
import test_connector_scheduler as fixtures
from test_connector_scheduler import FixtureAdapter, discovery


def assessment(slot=0, relevance="relevant", archival="durable", confidence=.99):
    return {"slot":slot,"relevance":{"label":relevance,"confidence":confidence},
            "archival_value":{"label":archival,"confidence":.99},
            "time_sensitivity":{"label":"time_sensitive","confidence":.99,"horizon":"days"},
            "rationale":"Synthetic source judgment."}


def result(*rows):
    return Inference({"results":list(rows)},100,100,None)


class PolicyTest(unittest.TestCase):
    def test_extended_inference_budget_bounds_and_unchanged_defaults(self):
        defaults=ClassifierSettings()
        self.assertEqual((defaults.daily_tokens,defaults.daily_requests),(1000000,100))
        limits={"max_input_tokens":1048576,"max_output_tokens":65536,
                "daily_requests":100000,"daily_tokens":1000000000}
        model=ClassifierSettings(**limits)
        self.assertEqual(ClassifierSettings.model_validate_json(model.model_dump_json()),model)
        for key,value in limits.items():
            with self.subTest(key=key),self.assertRaises(ValidationError):
                ClassifierSettings(**{key:value+1})

    def test_additive_rubrics_and_independent_policy_inheritance(self):
        first=Example(excerpt="Collection sample",relevance="relevant")
        second=Example(excerpt="Connector sample",relevance="relevant")
        third=Example(excerpt="Author sample",relevance="relevant")
        parent=SourcePolicy(admission="automatic",archive="all_relevant",
            classifier=Rubric(research_interests="Economic history",relevance_boundaries="No spam",
                archival_criteria="Keep evidence",positive_examples=[first],negative_examples=[first]))
        connector=parent.resolve(PolicyOverride(archive="relevant_and_durable",
            classifier=RubricAddition(research_interests="Credit cycles",relevance_boundaries="No gossip",
                positive_examples=[second])))
        author=connector.resolve(PolicyOverride(delivery_enabled=False,
            classifier=RubricAddition(research_interests="Market structure",archival_criteria="   ",
                positive_examples=[third],negative_examples=[])))
        self.assertEqual(author.archive,"relevant_and_durable")
        self.assertFalse(author.delivery_enabled)
        self.assertEqual(author.classifier.research_interests,"Economic history\n\nCredit cycles\n\nMarket structure")
        self.assertEqual(author.classifier.relevance_boundaries,"No spam\n\nNo gossip")
        self.assertEqual(author.classifier.archival_criteria,"Keep evidence")
        self.assertEqual(author.classifier.positive_examples,[first,second,third])
        self.assertEqual(author.classifier.negative_examples,[first])
        self.assertEqual(author,ResolvedSourcePolicy.model_validate(author.model_dump()))
        self.assertEqual(parent.classifier.research_interests,"Economic history")
        self.assertEqual(parent.classifier.positive_examples,[first])
        self.assertEqual(parent.resolve(legacy_override(AdmissionPolicy.AUTO_SAVE)).archive,"all")
        self.assertEqual(parent.resolve(legacy_override(AdmissionPolicy.CLASSIFY)).admission,"review")
        self.assertEqual(SourcePolicy().admission,"review")
        with self.assertRaises(ValidationError):
            ClassifierSettings(enabled=True)
        with self.assertRaises(ValidationError):
            ClassifierSettings(daily_cost_usd=1)

    def test_additive_rubrics_keep_local_and_resolved_limits(self):
        examples=[Example(excerpt=str(i),relevance="relevant") for i in range(12)]
        parent=SourcePolicy(classifier=Rubric(research_interests="a"*4096,positive_examples=examples))
        addition=PolicyOverride(classifier=RubricAddition(research_interests="b"*4096,positive_examples=examples))
        resolved=parent.resolve(addition).resolve(addition)
        self.assertEqual(len(resolved.classifier.research_interests),3*4096+4)
        self.assertEqual(len(resolved.classifier.positive_examples),36)
        self.assertEqual(ResolvedSourcePolicy.model_validate(resolved.model_dump()),resolved)
        with self.assertRaises(ValidationError):
            ClassifierSettings.model_validate({"defaults":resolved.model_dump()})
        with self.assertRaises(ValidationError):
            RubricAddition(research_interests="a"*4097)
        with self.assertRaises(ValidationError):
            RubricAddition(positive_examples=examples+[examples[0]])

    def test_disabled_dimensions_are_omitted_and_slot_validation_is_exact(self):
        dims=("relevance",)
        row=assessment()
        partial={k:v for k,v in row.items() if k in {"slot","relevance","rationale"}}
        judgment=BatchJudgments.model_validate({"results":[partial]}).ordered(1,[dims])[0]
        self.assertEqual(judgment.effective(Thresholds()),{"relevance":{"label":"relevant","confidence":.99}})
        for invalid in (row,{**partial,"archival_value":None},
                        {k:v for k,v in partial.items() if k!="relevance"}):
            with self.assertRaises(ValueError):
                BatchJudgments.model_validate({"results":[invalid]}).ordered(1,[dims])
        with self.assertRaises(ValueError):
            BatchJudgments.model_validate({"results":[partial]}).ordered(1,[("relevance","time_sensitivity")])
        schema=classifier._schema((dims,))["properties"]["results"]["items"]
        self.assertEqual(set(schema["properties"]),{"slot","relevance","rationale"})
        self.assertEqual(set(schema["required"]),set(schema["properties"]))
        self.assertEqual(schema["properties"]["slot"],{"type":"integer","enum":[0]})

    def test_response_schema_binds_dimensions_and_horizons_to_exact_slots(self):
        mixed=(("relevance",),("relevance","time_sensitivity"),("relevance",))
        variants=classifier._schema(mixed)["properties"]["results"]["items"]["anyOf"]
        by_slots={tuple(v["properties"]["slot"]["enum"]):v["properties"] for v in variants}
        self.assertEqual(set(by_slots),{(0,2),(1,)})
        self.assertEqual(set(by_slots[(0,2)]),{"slot","rationale","relevance"})
        time=by_slots[(1,)]["time_sensitivity"]["anyOf"]
        self.assertEqual(time[0]["properties"]["label"]["enum"],["time_sensitive"])
        self.assertEqual(time[0]["properties"]["horizon"]["anyOf"][0]["enum"],["hours","days","weeks","unknown"])
        self.assertEqual(time[1]["properties"]["label"]["enum"],["not_time_sensitive","uncertain"])
        self.assertEqual(time[1]["properties"]["horizon"]["anyOf"],[{"type":"string","enum":["unknown"]},{"type":"null"}])
        single=classifier._schema((mixed[0],mixed[0]))["properties"]["results"]["items"]
        self.assertEqual(single["properties"]["slot"]["enum"],[0,1])
        self.assertIn("512 characters",classifier.SYSTEM)


    def test_thresholds_and_decisions(self):
        cases=[
            ("all","irrelevant","ephemeral",False,"archive"),
            ("all","uncertain","uncertain",True,"archive"),
            ("all_relevant","relevant","ephemeral",True,"archive"),
            ("all_relevant","irrelevant","durable",True,"filter"),
            ("all_relevant","uncertain","durable",True,"review"),
            ("relevant_and_durable","relevant","durable",True,"archive"),
            ("relevant_and_durable","relevant","ephemeral",True,"delivery_pending"),
            ("relevant_and_durable","relevant","ephemeral",False,"filter"),
            ("relevant_and_durable","relevant","uncertain",True,"review"),
            ("none","relevant","durable",True,"delivery_pending"),
            ("none","relevant","durable",False,"filter"),
            ("none","irrelevant","ephemeral",True,"filter"),
            ("none","uncertain","uncertain",True,"review"),
        ]
        for archive,relevance,archival,enabled,expected in cases:
            with self.subTest(archive=archive,relevance=relevance,archival=archival,enabled=enabled):
                policy=SourcePolicy(admission="automatic",archive=archive,delivery_enabled=enabled)
                judgment=BatchJudgments.model_validate({"results":[assessment(relevance=relevance,archival=archival)]}).ordered(1)[0]
                effective=judgment.effective(Thresholds())
                self.assertEqual(disposition(policy,effective),expected)
                self.assertEqual(disposition(policy,effective,stale=True),"review")
                self.assertEqual(disposition(policy.model_copy(update={"admission":"review"}),effective),"review")
        negative=BatchJudgments.model_validate({"results":[assessment(relevance="irrelevant",confidence=.94)]}).ordered(1)[0]
        self.assertEqual(negative.effective(Thresholds())["relevance"]["label"],"uncertain")
        trial=Thresholds(relevance_negative=.90)
        self.assertEqual(negative.effective(trial)["relevance"]["label"],"irrelevant")
        undecided=BatchJudgments.model_validate({"results":[assessment(relevance="uncertain",confidence=.94)]}).ordered(1)[0]
        self.assertEqual(undecided.effective(trial)["relevance"]["label"],"uncertain")
        with self.assertRaises(ValueError):
            BatchJudgments.model_validate({"results":[assessment(),assessment()]}).ordered(2)
        with self.assertRaises(ValidationError):
            BatchJudgments.model_validate({"results":[assessment(confidence=float("nan"))]})


class AdmissionIntegrationTest(unittest.TestCase):
    # Reuse the disposable registry setup, not the unrelated inherited tests.
    setUp=fixtures.SchedulerTest.setUp
    clock=fixtures.SchedulerTest.clock
    fixture=fixtures.SchedulerTest.fixture
    scheduler=fixtures.SchedulerTest.scheduler

    def test_linked_article_classified_even_when_tweet_filtered(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        url="https://news.example.org/story"
        focal=node(42,text="Read this synthetic publication https://t.co/sample")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            scheduler=Scheduler(lib,get=lambda *_:page(focal),clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","download_articles":True,"media":"none"}]}))
            article=assessment()
            article.pop("time_sensitivity")
            with patch.object(classifier,"infer",side_effect=[result(assessment(relevance="irrelevant",archival="ephemeral")),result(article)]) as infer, \
                    patch("docsrc.acquisition.web.retrieve",return_value=(url,"text/html",b"<article>Independent synthetic research evidence</article>")) as fetch:
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"],poll)
                self.assertEqual(fetch.call_args.args,("https://t.co/sample",))
                self.assertEqual(infer.call_count,2)
                self.assertIn("Independent synthetic research",str(infer.call_args))
            self.assertEqual([r["external_id"] for r in lib.list(LOCAL_OWNER)],[url])
            staged=Staging(lib).list(LOCAL_OWNER,state="filtered")["items"][0]
            self.assertEqual(db.execute("select source_candidate from document_references").fetchone()[0],staged["candidate_id"])
            self.assertEqual({r[0] for r in db.execute("select outcome from admission_decisions")},{"filter","archive"})


    def test_linked_article_requires_opt_in(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        focal=node(42,text="Read https://news.example.org/story")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:page(focal),clock=self.clock)
            account={"author_url":"https://x.com/fixture","media":"none"}
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[account]})
            scheduler.configure(LOCAL_OWNER,definition)
            with patch("docsrc.acquisition.web.retrieve",side_effect=OSError) as fetch:
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"])
                fetch.assert_not_called()
                self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)

    def test_linked_article_error_does_not_rollback_tweet_or_other_link(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        focal=node(42,text="Read https://news.example.org/broken and https://news.example.org/working")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:page(focal),clock=self.clock)
            account={"author_url":"https://x.com/fixture","media":"none","download_articles":True}
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[account]}))
            with patch("docsrc.acquisition.web.fetch",side_effect=[OSError(),("text/html",b"<article>Readable text</article>")]) as fetch:
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"])
                self.assertEqual(fetch.call_count,2)
                self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),2)

    def test_manual_linked_article_can_pass_while_tweet_remains_staged(self):
        from docsrc.core.io_steps import run_inline
        from docsrc.core.linked_articles import manual_steps
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        url="https://news.example.org/research"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:page(node(42,text="Read "+url)),clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            scheduler.poll(LOCAL_OWNER,"reference-twitter")
            staged=Staging(lib).list(LOCAL_OWNER)["items"][0]
            self.configured(lib)
            article=assessment()
            article.pop("time_sensitivity")
            with patch.object(classifier,"infer",return_value=result(article)) as infer, patch(
                    "docsrc.acquisition.web.fetch",return_value=("text/html",b"<article>Independent research evidence</article>")):
                target=run_inline(manual_steps(lib,LOCAL_OWNER,"reference",staged["candidate_id"],staged["revision"],url))
                infer.assert_called_once()
            self.assertIn("source_id",target)
            self.assertEqual(Staging(lib).show(LOCAL_OWNER,staged["candidate_id"])["state"],"inbox")

    def configured(self,lib,*,archive="relevant_and_durable",delivery_enabled=True,**settings):
        config=ClassifierSettings(enabled=True,allow_hosted=True,
            defaults=SourcePolicy(admission="automatic",archive=archive,delivery_enabled=delivery_enabled,
                classifier=Rubric(research_interests="Synthetic economic evidence")),**settings)
        classifier.configure(lib,LOCAL_OWNER,"reference",0,config)
        return config

    def adapter(self,keys=("one","two","three"),text="Meaningful synthetic source evidence"):
        return FixtureAdapter(lambda _,ctx:PollResult(tuple(
            replace(discovery(ctx,key,text=text+" "+key),resolved_policy=ctx.policy,author_key="fixture-author")
            for key in keys),{"opaque":[1]},"complete_window"))

    def test_delete_during_inference_cannot_restore_deleted_inputs_or_audit(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib,batch_size=2)
            adapter=self.adapter()
            scheduler=self.scheduler(lib,adapter)
            scheduler.configure(LOCAL_OWNER,self.fixture())
            poll=scheduler.poll_steps(LOCAL_OWNER,"reference-fixture")
            discovery_result=next(poll).work()
            removed=[lib.save(LOCAL_OWNER,IntakeRequest("prior-"+item.provider_item_id,
                     "reference",AdmissionPolicy.AUTO_SAVE,item.input))
                     for item in (discovery_result.items[0],discovery_result.items[2])]
            inference=poll.send(discovery_result)
            selection=tuple((receipt.document_id,receipt.version_id) for receipt in removed)
            plan=plan_batch_delete(lib,LOCAL_OWNER,selection)
            self.assertTrue(plan["can_delete"],plan)
            self.assertEqual(delete_batch(lib,LOCAL_OWNER,selection,plan["digest"])["status"],"completed")
            with patch.object(classifier,"infer",return_value=result(assessment(0),assessment(1))) as provider:
                with self.assertRaises(StopIteration) as done:
                    poll.send(inference.work())
            self.assertEqual(provider.call_count,1)
            self.assertEqual(done.exception.value["counts"],{"replayed":0,"suppressed":2,"saved":1})
            self.assertEqual([row["external_id"] for row in lib.list(LOCAL_OWNER)],["two"])
            self.assertEqual(db.execute("SELECT count(*) FROM admission_decisions").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0],1)

    def test_delete_source_during_initial_backfill_cancels_classifier_and_allows_readd(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        author="https://x.com/fixture"
        definition=ScheduleDefinition(kind="twitter",settings={"accounts":[
            {"author_url":author,"initial_mode":"backfill","backfill_days":2,"media":"none"}]})
        payload=page(node(42,text="Detailed synthetic evidence on trade and demand."))
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",
                return_value=result(assessment(relevance="irrelevant"))) as infer:
            lib=Library(i,db)
            self.configured(lib)
            scheduler=Scheduler(lib,get=lambda *_:payload,clock=self.clock)
            item=scheduler.configure(LOCAL_OWNER,definition)
            poll=scheduler.poll_steps(LOCAL_OWNER,item["id"],author_url=author)
            try:
                inference=poll.send(next(poll).work())
                self.assertEqual(inference.connector_generation,item["generation"])
                response=inference.work()
                infer.assert_called_once()
                self.assertEqual(db.execute("SELECT state FROM admission_runs").fetchone()[0],"running")
                self.assertTrue(scheduler.remove_source(LOCAL_OWNER,item["id"],item["revision"],item["generation"],author)["deleted"])
                with self.assertRaises(LeaseLost):
                    poll.send(response)
                self.assertEqual(tuple(db.execute("SELECT state,error_code FROM admission_runs").fetchone()),
                                 ("uncertain","connector_deleted"))
                self.assertEqual(db.execute("SELECT count(*) FROM connector_batches").fetchone()[0],0)
                self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0],0)
                self.assertEqual(list(i.work.iterdir()),[])
                self.assertEqual(Staging(lib).list(LOCAL_OWNER)["items"],[])
                self.assertEqual(lib.list(LOCAL_OWNER),[])
                self.now+=timedelta(minutes=10)
                recreated=scheduler.configure(LOCAL_OWNER,definition)
                self.assertNotEqual(recreated["generation"],item["generation"])
                self.assertTrue(classifier.status(lib,LOCAL_OWNER,"reference")["config"]["enabled"])
                self.assertEqual(scheduler.poll(LOCAL_OWNER,item["id"],author_url=author)["counts"]["filtered"],1)
                self.assertEqual(infer.call_count,2)
            finally:
                poll.close()

    def test_initial_backfill_inherits_new_collection_archive_policy(self):
        from docsrc.core.collections import create_named_collection
        from docsrc.core.io_steps import run_inline
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        payload=page(node(42,text="Synthetic market analysis for the initial backfill."))
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",
                return_value=result(assessment())) as infer:
            lib=Library(i,db)
            collection=create_named_collection(db,"Backfill test",library=i.library)
            owner=replace(LOCAL_OWNER,collections=frozenset({collection}))
            config=ClassifierSettings(enabled=True,allow_hosted=True)
            classifier.configure(lib,owner,collection,0,config)
            scheduler=Scheduler(lib,get=lambda *_:payload,clock=self.clock)

            def backfill(handle,*,archive=None,reason="Track synthetic market analysis"):
                view=scheduler.monitoring_author(owner,collection,"twitter",handle)
                account={**view["account"],"initial_mode":"backfill","backfill_days":2,
                         "media":"none","monitoring_reason":reason,
                         "policy":{"archive":archive} if archive else None}
                scheduler.save_monitoring_author(owner,collection,"twitter",handle,
                    generation=view["generation"],revision=view["revision"],account=account)
                return scheduler.poll(owner,collection+"-twitter",author_url=account["author_url"])

            self.assertEqual(backfill("fixture")["counts"]["staged"],1)
            [staged]=Staging(lib).list(owner,collection)["items"]
            self.assertEqual(staged["classifications"][0]["reason"],"archive_all_bypasses_classifier")
            self.assertIsNone(classifier.status(lib,owner,collection)["last_run"])
            infer.assert_not_called()

            self.now+=timedelta(minutes=10)
            payload=page(node(43,author="second",text="Another synthetic market analysis."))
            self.assertEqual(backfill("second",archive="relevant_and_durable",reason="")["counts"]["staged"],1)
            [blocked]=Staging(lib).list(owner,collection,author="@second")["items"]
            self.assertEqual(blocked["classifications"][0]["reason"],"rubric_not_configured")
            self.assertIsNone(classifier.status(lib,owner,collection)["last_run"])
            infer.assert_not_called()

            self.now+=timedelta(minutes=10)
            payload=page(node(44,author="third",text="Independent synthetic market analysis."))
            self.assertEqual(backfill("third",archive="relevant_and_durable")["counts"]["staged"],1)
            infer.assert_called_once()
            self.assertEqual(classifier.status(lib,owner,collection)["last_run"]["state"],"succeeded")

            classifier.configure(lib,owner,collection,1,ClassifierSettings(enabled=True,allow_hosted=True,batch_size=1,
                defaults=SourcePolicy(archive="relevant_and_durable",classifier=Rubric(research_interests="Synthetic analysis"))))
            retry=run_inline(classifier.classify_staged_steps(lib,owner,collection,
                [(staged["candidate_id"],staged["revision"]),(blocked["candidate_id"],blocked["revision"])]))
            self.assertEqual(retry["classified"],2)
            self.assertEqual(infer.call_count,3)
            self.assertTrue(all(item["classifications"][0]["proposed"]
                                for item in Staging(lib).list(owner,collection)["items"]))

    def test_staging_edit_during_reclassification_only_invalidates_that_candidate(self):
        from docsrc.core.io_steps import run_inline
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler=self.scheduler(lib,self.adapter(("one","two")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["counts"]["staged"],2)
            self.configured(lib,batch_size=2)
            stage=Staging(lib)
            items=[(r["candidate_id"],r["revision"]) for r in stage.list(LOCAL_OWNER)["items"]]
            task=classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",items)
            next(task)
            first,revision=items[0]
            self.assertEqual(stage.review(LOCAL_OWNER,ReviewCommand("owner-filter",first,revision,"filter")).status,
                             "filtered")
            with self.assertRaises(StopIteration) as done:
                task.send(result(assessment(0),assessment(1)))
            self.assertEqual(done.exception.value["reasons"],{"candidate_changed":1})
            self.assertEqual(done.exception.value["classified"],1)
            self.assertEqual(stage.show(LOCAL_OWNER,first)["state"],"filtered")
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0],1)
            with patch.object(classifier,"infer") as infer:
                stale=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",[(first,revision)]))
                infer.assert_not_called()
            self.assertEqual((stale["skipped"],stale["reasons"]),(1,{"candidate_changed":1}))

    def test_inbox_reclassification_runs_again_with_unchanged_criteria_and_routes_new_decision(self):
        from docsrc.core.io_steps import run_inline
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,delivery_enabled=False)
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            first=assessment(confidence=.1)
            del first["time_sensitivity"]
            with patch.object(classifier,"infer",return_value=result(first)):
                self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["counts"]["staged"],1)
            stage=Staging(lib)
            [item]=stage.list(LOCAL_OWNER,selection=True)["items"]
            self.assertTrue(item["reclassifiable"])
            self.assertFalse(item["unclassified"])
            def retry(revision,provider):
                [row]=stage.list(LOCAL_OWNER,selection=True)["items"]
                binding=[(row["candidate_id"],row["revision"])]
                return run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",binding,
                    reclassify=True,expected_revision=revision,provider=provider))

            with patch.object(classifier,"infer",return_value=result(first)) as infer:
                self.assertEqual(retry(1,infer)["dispositions"],{"staged":1})
                classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"daily_requests":200}))
                self.assertEqual(retry(2,infer)["dispositions"],{"staged":1})
                with self.assertRaisesRegex(Conflict,"settings changed"):
                    retry(1,infer)
                self.assertEqual(infer.call_count,2)

            classifier.configure(lib,LOCAL_OWNER,"reference",2,config.model_copy(update={"defaults":
                config.defaults.model_copy(update={"classifier":Rubric(research_interests="Only detailed synthetic evidence")})}))
            new=assessment(relevance="irrelevant")
            del new["time_sensitivity"]
            with patch.object(classifier,"infer",return_value=result(new)) as infer:
                self.assertEqual(retry(3,infer)["dispositions"],{"filtered":1})
                infer.assert_called_once()
            self.assertEqual(stage.list(LOCAL_OWNER)["total"],0)
            [entry]=stage.list(LOCAL_OWNER,state="filtered")["items"]
            self.assertEqual([d["outcome"] for d in entry["classifications"]],["filter","review","review","review"])
            self.assertEqual(classifier.status(lib,LOCAL_OWNER,"reference")["outcomes"],{"filter":1})

    def test_selected_inbox_run_only_reassesses_checked_revisions(self):
        from email.message import Message
        from types import SimpleNamespace
        from uuid import uuid4
        from docsrc.core.io_steps import run_inline
        from docsrc.server.http import Handler
        from docsrc.server.inbox_classification import InboxClassifications

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,delivery_enabled=False,batch_size=1)
            scheduler=self.scheduler(lib,self.adapter())
            scheduler.configure(LOCAL_OWNER,self.fixture())
            initial=assessment(confidence=.1)
            del initial["time_sensitivity"]
            with patch.object(classifier,"infer",return_value=result(initial)):
                self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["counts"]["staged"],3)
            stage=Staging(lib)
            page=stage.list(LOCAL_OWNER)["items"]
            self.assertTrue(all(row["reclassifiable"] for row in page))
            first,second,other=[{k:row[k] for k in ("candidate_id","revision")} for row in page]
            jobs=InboxClassifications(lib)
            def submit(selected,**extra):
                handler=object.__new__(Handler)
                handler.command="POST";handler.path="/api/v2/collections/reference/staging/classification"
                handler.headers=Message();handler.headers["Host"]="127.0.0.1:8080"
                handler.server=SimpleNamespace(authorities={"127.0.0.1:8080"},app=SimpleNamespace(library=lib,inbox_classifications=jobs))
                handler._auth=lambda:SimpleNamespace(actor=LOCAL_OWNER,role="owner")
                body={"request_id":str(uuid4()),"reclassify":True,"selected":selected,**extra}
                handler._body=lambda *args:json.dumps(body).encode()
                replies=[]
                handler._json=lambda code,data:replies.append((code,data))
                run_inline(handler._route())
                self.assertEqual(replies[0][0],202)
                return replies[0][1]["run"]

            for invalid in (None,[],[first,first],[{"candidate_id":first["candidate_id"]}]):
                with self.assertRaises(ValueError):
                    submit(invalid)
            for extra in ({"reclassify":False},{"filters":{}},{"exclude":[other["candidate_id"]]}):
                with self.assertRaises(ValueError):
                    submit([first],**extra)
            with self.assertRaises(Conflict):
                submit([first,dict(second,candidate_id="f"*32)])
            self.assertIsNone(jobs.status(LOCAL_OWNER,"reference"))
            with patch.object(classifier,"infer",return_value=result(initial)) as provider:
                earlier=submit([first])
                self.assertEqual(earlier["total"],1)
                run_inline(jobs.tick())
                self.assertEqual(jobs.status(LOCAL_OWNER,"reference")["dispositions"],{"staged":1})
                provider.assert_called_once()
            first["revision"]=next(row["revision"] for row in stage.list(LOCAL_OWNER)["items"]
                                   if row["candidate_id"]==first["candidate_id"])

            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"defaults":
                config.defaults.model_copy(update={"classifier":Rubric(research_interests="Changed synthetic criteria")})}))
            run=submit([first,dict(second,revision=second["revision"]+1)])
            self.assertTrue(run["selected"])
            self.assertEqual(run["total"],2)
            decision=assessment(relevance="irrelevant")
            del decision["time_sensitivity"]
            with patch.object(classifier,"infer",return_value=result(decision)) as provider:
                run_inline(jobs.tick())
                run_inline(jobs.tick())
                provider.assert_called_once()
            done=jobs.status(LOCAL_OWNER,"reference")
            self.assertEqual((done["phase"],done["classified"],done["reasons"]),("completed",1,{"candidate_changed":1}))
            self.assertEqual({row["candidate_id"] for row in stage.list(LOCAL_OWNER)["items"]},
                             {second["candidate_id"],other["candidate_id"]})
            self.assertEqual(stage.list(LOCAL_OWNER,state="filtered")["items"][0]["candidate_id"],first["candidate_id"])
            self.assertNotIn("results",done)
            page=jobs.results(lib,LOCAL_OWNER,"reference",run["id"])
            self.assertEqual([r["action"] for r in page["items"]],["filtered","skipped"])
            self.assertEqual(page["items"][1]["reason"],"candidate_changed")
            self.assertNotIn("current",page["items"][1])
            self.assertEqual(page["items"][0]["previous"]["effective"]["relevance"]["label"],"uncertain")
            self.assertEqual(page["items"][0]["current"]["effective"]["relevance"]["label"],"irrelevant")
            self.assertNotIn("audit",page["items"][1])
            self.assertNotIn("audit",jobs.results(lib,LOCAL_OWNER,"reference",earlier["id"])["items"][0])
            receipt=page["items"][0]["audit"]
            self.assertEqual(receipt["action"],"filtered")
            self.assertEqual({o["action"] for o in receipt["correction_options"]},{"save","forward","save_and_forward"})
            with self.assertRaises(Conflict):
                jobs.results(lib,LOCAL_OWNER,"reference",str(uuid4()))

    def test_inbox_history_survives_restart_and_keeps_exact_assessments(self):
        from uuid import uuid4
        from docsrc.core.io_steps import run_inline
        from docsrc.server.inbox_classification import InboxClassifications
        ids=[str(uuid4()) for _ in range(6)]
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib)
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment(relevance="uncertain"))):
                scheduler.poll(LOCAL_OWNER,"reference-fixture")
            jobs=InboxClassifications(lib)
            for k,run_id in enumerate(ids):
                [item]=Staging(lib).list(LOCAL_OWNER)["items"]
                jobs.start(LOCAL_OWNER,"reference",run_id,reclassify=True,exclude=set(),filters={},
                           selected=((item["candidate_id"],item["revision"]),))
                judgment=assessment(relevance="uncertain",confidence=.5+k/100)
                with patch.object(classifier,"infer",return_value=result(judgment)):
                    run_inline(jobs.tick())
                self.assertEqual(jobs.status(LOCAL_OWNER,"reference")["phase"],"completed")
            original=jobs.results(lib,LOCAL_OWNER,"reference",ids[-1])
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            jobs=InboxClassifications(lib)
            self.assertEqual(jobs.results(lib,LOCAL_OWNER,"reference",ids[-1]),original)
            self.assertFalse(jobs.has_work())
            history=jobs.history(lib,LOCAL_OWNER,"reference")
            self.assertEqual([run["id"] for run in history],ids[:0:-1])
            self.assertTrue(all(r["selected"] and r["phase"]=="completed" for r in history))
            self.assertNotIn("filters",history[0])
            with self.assertRaises(Conflict):
                jobs.results(lib,LOCAL_OWNER,"reference",ids[0])
            [prior]=jobs.results(lib,LOCAL_OWNER,"reference",ids[2])["items"]
            self.assertEqual(prior["current"]["proposed"]["relevance"]["confidence"],.52)
            self.assertEqual(prior["previous"]["proposed"]["relevance"]["confidence"],.51)
            # Replaying a request ID after restart must never repeat a paid classification.
            replay=jobs.start(LOCAL_OWNER,"reference",ids[-1],reclassify=True,exclude=set(),filters={})
            self.assertEqual(replay["phase"],"completed")
            self.assertFalse(jobs.has_work())
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"inbox_history_runs":2}))
            self.assertEqual([r["id"] for r in jobs.history(lib,LOCAL_OWNER,"reference")],ids[:-3:-1])
            self.assertEqual(db.execute("SELECT count(*) FROM inbox_classification_items").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_decisions").fetchone()[0],7)

    def test_selected_reviewed_items_only_move_on_fresh_confident_rejection(self):
        from uuid import uuid4
        from docsrc.core.io_steps import run_inline
        from docsrc.server.inbox_classification import InboxClassifications
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,batch_size=5,thresholds=Thresholds(relevance_negative=.85))
            scheduler=self.scheduler(lib,self.adapter(("one","two","three","four","five")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"SYSTEM","Prior prompt"),patch.object(classifier,"infer",return_value=result(
                    *(assessment(k,relevance="uncertain") for k in range(5)))):
                self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["counts"]["staged"],5)
            stage=Staging(lib)
            def inbox():
                return [(r["candidate_id"],r["revision"]) for r in stage.list(LOCAL_OWNER)["items"]]
            for k,(candidate,revision) in enumerate(inbox()):
                for action in ("filter","restore"):
                    revision=stage.review(LOCAL_OWNER,ReviewCommand(f"{action}-{k}",candidate,revision,action)).revision
            jobs=InboxClassifications(lib)
            def run(selected,judgments):
                run_id=str(uuid4())
                jobs.start(LOCAL_OWNER,"reference",run_id,reclassify=True,selected=selected,filters={},exclude=set())
                with patch.object(classifier,"infer",return_value=result(*judgments)) as infer:
                    run_inline(jobs.tick())
                    self.assertEqual(infer.call_count,int(bool(judgments)))
                self.assertEqual(jobs.status(LOCAL_OWNER,"reference")["phase"],"completed")
                return jobs.results(lib,LOCAL_OWNER,"reference",run_id)["items"]
            def negative(slot,confidence=.99):
                return assessment(slot,relevance="irrelevant",archival="ephemeral",confidence=confidence)
            # Explicitly checked negatives can move. A low-confidence negative,
            # a durable positive and a forward-only positive all stay protected.
            sample=tuple(inbox()[:4])
            rows=run(sample,[negative(0),negative(1,.84),assessment(2),assessment(3,archival="ephemeral")])
            self.assertEqual([r["action"] for r in rows],["filtered","staged","staged","staged"])
            self.assertTrue(all(r["reason"]=="prior_review" for r in rows[1:]))
            self.assertEqual(rows[1]["current"]["effective"]["relevance"]["label"],"uncertain")
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)
            # Inbox-wide runs respect all prior reviews. Explicit selection
            # gets a fresh assessment even with identical saved criteria.
            rows=run(None,[negative(k,.98) for k in range(4)])
            self.assertEqual([r["reason"] for r in rows],["prior_review"]*4)
            [fresh]=run(tuple(inbox()[:1]),[negative(0,.99)])
            self.assertEqual(fresh["action"],"filtered")
            self.assertFalse(fresh.get("reused"))
            self.assertEqual(fresh["previous"]["effective"]["relevance"]["confidence"],.98)
            self.assertEqual(fresh["current"]["effective"]["relevance"]["confidence"],.99)
            self.assertEqual(classifier.audit(lib,LOCAL_OWNER,"reference",outcome="rejected")["total"],2)
            self.assertEqual(len(inbox()),3)
            # The configured manual-approval mode takes precedence even when
            # another change makes all checked candidates eligible again.
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"defaults":
                config.defaults.model_copy(update={"admission":"review","classifier":Rubric(
                    research_interests="New interests for a manual source")})}))
            rows=run(tuple(inbox()),[negative(k) for k in range(3)])
            self.assertEqual([(r["action"],r["reason"]) for r in rows],[("staged","manual_approval")]*3)

    def test_prompt_history_does_not_block_explicit_inbox_reassessment(self):
        from docsrc.core.io_steps import run_inline
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib,delivery_enabled=False,thresholds=Thresholds(relevance_negative=.85))
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            first=assessment(relevance="uncertain",confidence=.90)
            del first["time_sensitivity"]
            def retry(provider):
                [row]=Staging(lib).list(LOCAL_OWNER,selection=True)["items"]
                return run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                    [(row["candidate_id"],row["revision"])],reclassify=True,provider=provider))
            with (patch.object(classifier,"SYSTEM","Earlier fixture prompt"),
                  patch.object(classifier,"infer",return_value=result(first)) as infer):
                scheduler.poll(LOCAL_OWNER,"reference-fixture")
                with db:
                    db.execute("UPDATE admission_decisions SET rubric_digest=substr(rubric_digest,1,64)")
                self.assertEqual(retry(infer)["classified"],1)
                self.assertEqual(retry(infer)["classified"],1)
                self.assertEqual(infer.call_count,3)
            # At the same confidence, a directional proposal can now pass the 85% minimum.
            revised=assessment(relevance="irrelevant",archival="ephemeral",confidence=.90)
            del revised["time_sensitivity"]
            with patch.object(classifier,"infer",return_value=result(revised)) as infer:
                self.assertEqual(retry(infer)["dispositions"],{"filtered":1})
                infer.assert_called_once()
                self.assertEqual(infer.call_args.args[1],classifier.SYSTEM)
                system=" ".join(infer.call_args.args[1].split())
                self.assertIn("what the reader learns and how it advances the collection's research objective",system)
                self.assertIn("If its value to that objective is negligible or depends on a speculative "
                              "chain of implications, choose irrelevant with high confidence",system)
                self.assertIn("Credit implications supported by the evidence",system)

    def test_frozen_inference_receives_all_three_rubric_scopes(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            collection=Example(excerpt="collection-example",relevance="relevant")
            connector=Example(excerpt="connector-example",relevance="relevant")
            author=Example(excerpt="author-example",relevance="relevant")
            config=ClassifierSettings(enabled=True,allow_hosted=True,
                defaults=SourcePolicy(admission="review",archive="all_relevant",
                    classifier=Rubric(research_interests="collection-criteria",positive_examples=[collection])))
            classifier.configure(lib,LOCAL_OWNER,"reference",0,config)
            def discover(_,ctx):
                effective=ctx.policy.resolve(PolicyOverride(classifier=RubricAddition(
                    relevance_boundaries="author-boundaries",positive_examples=[author])))
                return PollResult((replace(discovery(ctx,"one",text="Meaningful synthetic evidence"),
                    resolved_policy=effective,author_key="fixture-author",monitoring_reason="author-context",
                    discovery_context={"owner_note":"Historical endorsement","owner_supplied_excerpt":"Original observation"}),),{"opaque":[1]},"complete_window")
            scheduler=self.scheduler(lib,FixtureAdapter(discover))
            definition=self.fixture().model_copy(update={"policy":PolicyOverride(classifier=RubricAddition(
                research_interests="connector-criteria",positive_examples=[connector]))})
            scheduler.configure(LOCAL_OWNER,definition)
            with patch.object(classifier,"infer",return_value=result(assessment())) as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                self.assertIsNone(poll["error_code"],poll)
                run,=scheduler.live_polls.view("reference",poll["generation"])
                step=next(s for s in run["steps"] if s["phase"]=="classifier")
                self.assertEqual((step["assessed"],step["pending"],step["failed"]),(1,0,0))
                wire=infer.call_args.args[2]
                rubric=next(iter(wire["operator_rubrics"].values()))
                prompt=rubric["rubric"]
                self.assertEqual(rubric["monitoring_reason"],"author-context")
                self.assertNotIn("author-context",prompt)
                self.assertEqual(rubric["discovery_context"],{"owner_note":"Historical endorsement","owner_supplied_excerpt":"Original observation"})
                for text in ("collection-criteria","connector-criteria","author-boundaries",
                             "collection-example","connector-example","author-example"):
                    self.assertEqual(prompt.count(text),1)
                self.assertIn("collection-criteria\n\nconnector-criteria",prompt)

    def test_mixed_policy_batch_omits_unused_dimensions_and_preserves_routing(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=ClassifierSettings(enabled=True,allow_hosted=True,
                defaults=SourcePolicy(admission="automatic",archive="relevant_and_durable",
                    classifier=Rubric(research_interests="Synthetic economic evidence",
                        archival_criteria="ARCHIVAL-ONLY CRITERIA",time_sensitivity_criteria="TIMING-ONLY CRITERIA",
                        positive_examples=[
                            Example(excerpt="ARCHIVAL-ONLY EXAMPLE",archival_value="durable"),
                            Example(excerpt="TIMING-ONLY EXAMPLE",time_sensitivity="time_sensitive",horizon="days"),
                            Example(excerpt="RELEVANCE EXAMPLE",relevance="relevant",archival_value="durable",
                                    time_sensitivity="time_sensitive",horizon="weeks")])))
            classifier.configure(lib,LOCAL_OWNER,"reference",0,config)
            policies=[PolicyOverride(),PolicyOverride(archive="none"),PolicyOverride(delivery_enabled=False),
                      PolicyOverride(archive="none",delivery_enabled=False)]
            def discover(_,ctx):
                return PollResult(tuple(replace(discovery(ctx,str(n),text="Synthetic substantive evidence "+str(n)),
                    resolved_policy=ctx.policy.resolve(override),author_key="fixture-author")
                    for n,override in enumerate(policies)),{},"complete_window")
            scheduler=self.scheduler(lib,FixtureAdapter(discover))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            expected=[("relevance","archival_value","time_sensitivity"),("relevance","time_sensitivity"),
                      ("relevance","archival_value"),("relevance",)]
            feedback=[{"type":"explicit_correction","labels":{"archival_value":"durable"},"excerpt":"ARCHIVAL FEEDBACK"},
                      {"type":"explicit_correction","labels":{"relevance":"relevant","time_sensitivity":"time_sensitive",
                         "archival_value":"durable","horizon":"days"},"excerpt":"MIXED FEEDBACK"}]
            observed=[]
            def judge(_model,system,wire,**kwargs):
                self.assertIn("Assess only the dimensions",system)
                variants=kwargs["output_schema"]["properties"]["results"]["items"]["anyOf"]
                self.assertEqual({frozenset(x["properties"])-{"slot","rationale"} for x in variants},
                                 {frozenset(dims) for dims in expected})
                for variant in variants:
                    props=variant["properties"]
                    slots=props["slot"]["enum"]
                    for slot in slots:
                        self.assertEqual(set(props)-{"slot","rationale"},set(expected[slot]))
                self.assertEqual(len(wire["operator_rubrics"]),4)
                rows=[]
                for item,dims in zip(wire["items"],expected,strict=True):
                    rubric=wire["operator_rubrics"][item["rubric"]]
                    self.assertEqual(tuple(rubric["dimensions"]),dims)
                    self.assertEqual("ARCHIVAL-ONLY CRITERIA" in rubric["rubric"],"archival_value" in dims)
                    self.assertEqual("ARCHIVAL-ONLY EXAMPLE" in rubric["rubric"],"archival_value" in dims)
                    self.assertEqual("TIMING-ONLY CRITERIA" in rubric["rubric"],"time_sensitivity" in dims)
                    self.assertEqual("TIMING-ONLY EXAMPLE" in rubric["rubric"],"time_sensitivity" in dims)
                    self.assertEqual("horizon=" in rubric["rubric"],"time_sensitivity" in dims)
                    self.assertIn("RELEVANCE EXAMPLE",rubric["rubric"])
                    selected=wire["recent_manual_feedback"][item["feedback_key"]]
                    for example in selected:
                        self.assertTrue(set(example["labels"])<=set(dims)|({"horizon"} if "time_sensitivity" in dims else set()))
                    self.assertEqual(any(e["excerpt"]=="ARCHIVAL FEEDBACK" for e in selected),"archival_value" in dims)
                    row=assessment(item["slot"])
                    rows.append({k:v for k,v in row.items() if k in {*dims,"slot","rationale"}})
                    observed.append(dims)
                return result(*rows)
            with patch.object(classifier,"infer",side_effect=judge) as infer, patch.object(classifier,"_recent_feedback",return_value=feedback):
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                self.assertIsNone(poll["error_code"],poll)
                infer.assert_called_once()
                self.assertEqual(observed,expected)
                self.assertEqual(poll["counts"],{"replayed":0,"saved":2,"transient":1,"filtered":1})
            decisions=db.execute("SELECT policy,outcome,proposed,effective FROM admission_decisions").fetchall()
            for row in decisions:
                policy=SourcePolicy.model_validate(json.loads(row["policy"]))
                dims=policy.assessment_dimensions()
                self.assertEqual(set(json.loads(row["proposed"])),set(dims))
                self.assertEqual(set(json.loads(row["effective"])),set(dims))
            self.assertEqual({r["outcome"] for r in decisions},{"archive","delivery_pending","filter"})
            audit=classifier.audit(lib,LOCAL_OWNER,"reference",sort="confidence_desc",now=self.clock())
            self.assertEqual(len(audit["items"]),4)
            self.assertTrue(any(set(a["effective"])=={"relevance"} for a in audit["items"]))

    def test_one_batch_three_independent_dispositions_and_replay(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            scheduler=self.scheduler(lib,self.adapter())
            scheduler.configure(LOCAL_OWNER,self.fixture())
            fake=result(assessment(0),assessment(1,archival="ephemeral"),assessment(2,relevance="irrelevant"))
            with patch.object(classifier,"infer",return_value=fake) as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                self.assertIsNone(poll["error_code"],poll)
                self.assertEqual(poll["counts"],{"replayed":0,"saved":1,"transient":1,"filtered":1})
                self.assertEqual(poll["acceptance"],{"accepted":2,"discovered":3,"unattributed":0,
                    "saved_only":0,"saved_and_forwarded":1,"forwarded_only":1,
                    "discarded":0,"pending_review":0,"set_aside":1,"evicted":0})
                infer.assert_called_once()
                self.assertEqual(len(infer.call_args.args[2]["items"]),3)
                self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["counts"],{"replayed":3})
                infer.assert_called_once()
            from docsrc.core.overview import activity
            pulse=activity(lib,LOCAL_OWNER,"reference",now=fixtures.NOW)
            self.assertEqual(sum(b["classified"] for b in pulse["buckets"]),3)
            self.assertEqual(sum(b["discovered"] for b in pulse["buckets"]),3)
            self.assertEqual(sum(b["accepted"] for b in pulse["buckets"]),2)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER,state="filtered")["items"]),1)
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),0)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_ext_transients WHERE state='owned'").fetchone()[0],1)
            # Audit records do not occupy private custody capacity. The
            # filtered candidate and delivery copy do, despite an empty Inbox.
            capacity=Staging(lib).capacity(LOCAL_OWNER)
            self.assertEqual({k:capacity[k] for k in ("items","inbox_items","set_aside_items","transient_items","other_candidate_items")},
                {"items":2,"inbox_items":0,"set_aside_items":1,"transient_items":1,"other_candidate_items":0})
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit WHERE acted_at IS NOT NULL").fetchone()[0],3)
            decisions=db.execute("SELECT outcome,input_digest,rubric_digest FROM admission_decisions").fetchall()
            self.assertEqual({d["outcome"] for d in decisions},{"archive","filter","delivery_pending"})
            for decision in decisions:
                self.assertEqual(len(decision["input_digest"]),64)
                criteria, prompt = decision["rubric_digest"].split(".")
                self.assertEqual(len(criteria),64)
                self.assertEqual(prompt,classifier.fingerprint(classifier.SYSTEM))
            self.assertEqual(db.execute("SELECT count(*) FROM admission_runs").fetchone()[0],1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_capacity_prefers_oldest_automatic_filter_before_older_inbox(self):
        from test_staging import action,command,packet
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            manual=stage.stage(LOCAL_OWNER,command("manual",packet("manual")))
            stage.review(LOCAL_OWNER,action("keep",manual,"filter"))
            inbox=stage.stage(LOCAL_OWNER,command("inbox",packet("inbox")))
            self.configured(lib)
            scheduler=self.scheduler(lib,self.adapter(("first","second")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(
                    assessment(0,relevance="irrelevant"),assessment(1,relevance="irrelevant"))):
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertEqual(poll["acceptance"]["set_aside"],2)
            first,second=[r[0] for r in db.execute(
                "SELECT id FROM stage_candidates WHERE state='filtered' AND id<>? ORDER BY created_at,id",
                (manual.candidate_id,))]
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=4,max_bytes=1048576)
            stage.stage(LOCAL_OWNER,command("more",packet("more")))
            self.assertEqual(stage.show(LOCAL_OWNER,first)["reason_code"],"capacity_evicted")
            self.assertEqual(stage.show(LOCAL_OWNER,second)["state"],"filtered")
            # Repeat with only the byte limit binding, after restart.
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=10,max_bytes=stage.capacity(LOCAL_OWNER)["bytes"])
        with open_installation(self.state) as (i,db):
            stage=Staging(Library(i,db))
            stage.stage(LOCAL_OWNER,command("tiny",packet("tiny","X")))
            self.assertEqual(stage.show(LOCAL_OWNER,second)["reason_code"],"capacity_evicted")
            self.assertEqual(stage.show(LOCAL_OWNER,manual.candidate_id)["state"],"filtered")
            self.assertEqual(stage.show(LOCAL_OWNER,inbox.candidate_id)["state"],"inbox")
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],2)

    def test_incoming_filter_cannot_displace_inbox_or_block_poll(self):
        from test_staging import command,packet
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1048576)
            inbox=stage.stage(LOCAL_OWNER,command("inbox",packet("inbox")))
            self.configured(lib)
            scheduler=self.scheduler(lib,self.adapter(("irrelevant",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment(0,relevance="irrelevant"))):
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(poll["error_code"])
            self.assertEqual(stage.show(LOCAL_OWNER,inbox.candidate_id)["state"],"inbox")
            self.assertEqual(poll["acceptance"]["evicted"],1)
            self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["counts"],{"replayed":1})
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],1)

    def start_normal_archive(self,scheduler):
        item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",
            settings={"accounts":[{"author_url":"https://x.com/fixture","enabled":False,
                "media":"none","include_thread":False,"initial_archive":{"normal_processing":True}}]}))
        scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)

    def step_archive(self,scheduler):
        self.now+=timedelta(seconds=31)
        scheduler.run_due(LOCAL_OWNER)
        return scheduler.list(LOCAL_OWNER)[0]["authors"][0]["archive"]

    def test_archive_all_keeps_frozen_posts_out_of_inbox_after_classifier_edit(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,archive="all",delivery_enabled=False)
            reply=node(42,replying_to="other",replying_to_status="40")
            scheduler=Scheduler(lib,get=lambda *_:page(reply,node(43)),clock=self.clock)
            self.start_normal_archive(scheduler)
            self.assertEqual(self.step_archive(scheduler)["pending"],2)
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"batch_size":1}))
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer") as infer:
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=lambda *_:self.fail("unexpected request"),clock=self.clock)
            for _ in range(4):
                job=self.step_archive(scheduler)
                if job["status"]!="running":
                    break
            inbox=Staging(lib).list(LOCAL_OWNER,query="sort:captured-newest")
            self.assertEqual([a["reason"] for item in inbox["items"] for a in item["classifications"]],[])
            self.assertEqual(inbox["total"],0)
            self.assertEqual(job["counts"]["saved"],2)
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{"42","43"})
            infer.assert_not_called()
            self.assertFalse(db.execute("SELECT 1 FROM consumer_deliveries").fetchone())

    def test_repair_shared_archive_after_classifier_edit(self):
        from test_twitter_timeline import NOW,node,page
        from tools.repair_x_archive import repair
        from docsrc.core.status import navigation_counts
        self.now=NOW
        source="https://x.com/fixture"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,archive="all",delivery_enabled=False)
            reply=node(42,replying_to="other",replying_to_status="40")
            scheduler=Scheduler(lib,get=lambda *_:page(reply,node(43),node(44),node(45)),clock=self.clock)
            self.start_normal_archive(scheduler)
            self.assertEqual(self.step_archive(scheduler)["pending"],4)
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"batch_size":1}))
            # Recreate the old settlement of previously frozen archive-all items.
            finish=classifier._finish
            def old_finish(*args,**kwargs):
                return finish(*args,**{**kwargs,"reason":"classifier_configuration_changed","stale":True})
            with patch.object(classifier,"_finish",old_finish):
                for _ in range(2):
                    job=self.step_archive(scheduler)
            self.assertEqual(job["counts"]["staged"],2)
            self.assertFalse(lib.list(LOCAL_OWNER))
            state=json.loads(db.execute("SELECT state FROM connector_archives").fetchone()[0])
            state["options"]["normal_processing"]=False
            shared={"begin":(NOW-timedelta(days=180)).isoformat(),"end":state["anchor"]}
            state["shared_backfill"]=shared
            state["prefetched"]=[{**state,"pending":[state["pending"].pop()],"pages":2,"counts":{"skipped":0}}]
            runtime=json.loads(scheduler._row("reference-twitter")["counts"])
            member=runtime["author_schedule"][source]
            member.update(shared_head=state["anchor"],shared_range=shared)
            with db:
                db.execute("UPDATE connector_archives SET state=?",(json.dumps(state),))
                db.execute("UPDATE connector_runtime SET counts=?",(json.dumps(runtime),))
            before=db.total_changes
            plan=repair(lib,"reference",source)
            self.assertEqual(set(plan["save_to_library"]),{"42","43"})
            self.assertEqual(plan["buffered_admissions"],2)
            with self.assertRaisesRegex(CoreError,"plan changed"):
                repair(lib,"reference",source,"outdated")
            self.assertEqual(db.total_changes,before)
            self.assertEqual(Staging(lib).list(LOCAL_OWNER,query="sort:captured-newest")["total"],2)
            # Independent delivery work excludes the post and invalidates the reviewed plan.
            candidate=db.execute("SELECT id FROM stage_candidates LIMIT 1").fetchone()[0]
            with db:
                db.execute("INSERT INTO delivery_waiting_staged VALUES (?,?)",("reference",candidate))
            self.assertEqual(len(repair(lib,"reference",source)["save_to_library"]),1)
            with self.assertRaisesRegex(CoreError,"plan changed"):
                repair(lib,"reference",source,plan["apply_digest"])
            self.assertFalse(lib.list(LOCAL_OWNER))
            with db:
                db.execute("DELETE FROM delivery_waiting_staged WHERE candidate_id=?",(candidate,))
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer") as infer:
            lib=Library(i,db)
            result=repair(lib,"reference",source,plan["apply_digest"])
            self.assertGreater(result["released_bytes"],0)
            self.assertNotIn("apply_digest",repair(lib,"reference",source))
            self.assertEqual(navigation_counts(lib,LOCAL_OWNER),{"library":2,"staging":0})
            usage=Staging(lib).capacity(LOCAL_OWNER)
            self.assertEqual((usage["items"],usage["bytes"]),(0,0))
            self.assertFalse(list(i.staging.iterdir()))
            scheduler=Scheduler(lib,get=lambda *_:self.fail("unexpected request"),clock=self.clock)
            restored=json.loads(scheduler.archives.row("reference-twitter",source)["state"])
            for old,new in zip((state,*state["prefetched"]),(restored,*restored["prefetched"])):
                self.assertEqual(old["cursor"],new["cursor"])
                self.assertEqual(old["pending"][0]["blobs"],new["pending"][0]["blobs"])
                self.assertNotIn("admission",new["pending"][0])
                self.assertNotIn("shared_backfill",new)
            live=json.loads(scheduler._row("reference-twitter")["counts"])["author_schedule"][source]
            self.assertEqual(live["shared_head"],state["anchor"])
            self.assertNotIn("shared_range",live)
            for _ in range(6):
                if self.step_archive(scheduler)["status"]=="completed":
                    break
            self.assertEqual({r["external_id"] for r in lib.list(LOCAL_OWNER)},{"42","43","44","45"})
            self.assertEqual(db.execute("SELECT count(*) FROM admission_decisions").fetchone()[0],2)
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["acceptance"]["pending_review"],0)
            self.assertFalse(db.execute("SELECT 1 FROM consumer_deliveries").fetchone())
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            infer.assert_not_called()

    def test_archive_waits_if_inbox_fills_during_classification(self):
        from test_staging import command,packet,action
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1048576,overflow="oldest-first")
            calls=[]
            def get(url,*_):
                calls.append(url)
                return page(node(42,text="New market trends in consumer products."),bottom="frozen")
            scheduler=Scheduler(lib,get=get,clock=self.clock)
            self.start_normal_archive(scheduler)
            def step():
                return self.step_archive(scheduler)
            def checkpoint():
                state=json.loads(db.execute("SELECT state FROM connector_archives").fetchone()[0])
                return state["cursor"],state["pending"][0]["admission"]["request_id"]
            self.assertEqual(step()["pending"],1)
            frozen=checkpoint()
            inbox=[]
            write=Staging.stage
            def fill_last_slot(staging,*args,**kwargs):
                inbox.append(write(stage,LOCAL_OWNER,command("inbox",packet("inbox"))))
                return write(staging,*args,**kwargs)
            with patch.object(classifier,"infer",return_value=result(assessment(0,relevance="irrelevant"))) as infer:
                with patch.object(Staging,"stage",fill_last_slot):
                    waiting=step()
                self.assertEqual(waiting["wait"]["reason"],"staging_capacity",waiting)
                self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],0)
                self.assertEqual(stage.show(LOCAL_OWNER,inbox[0].candidate_id)["state"],"inbox")
                self.assertFalse(db.execute("SELECT 1 FROM connector_items").fetchone())
                self.assertEqual(checkpoint(),frozen)
                scheduler=Scheduler(lib,get=get,clock=self.clock)
                self.assertEqual(step()["wait"]["reason"],"staging_capacity")
                self.assertEqual(checkpoint(),frozen)
                stage.review(LOCAL_OWNER,action("free-slot",inbox[0],"discard"))
                resumed=step()
                self.assertEqual(resumed["counts"].get("filtered"),1,resumed)
                self.assertEqual(resumed["pending"],0)
                self.assertEqual(len(calls),1)
                self.assertEqual(infer.call_count,1)
                self.assertEqual(stage.capacity(LOCAL_OWNER)["set_aside_items"],1)
                self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],0)

    def test_archive_delivery_copy_does_not_evict_a_filtered_post(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        review=assessment()
        review["archival_value"]={"label":"durable","confidence":.2}
        judgments=[result(assessment(relevance="irrelevant")),result(review)]
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",side_effect=judgments) as infer:
            lib=Library(i,db)
            self.configured(lib)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=2,max_bytes=1048576,overflow="oldest-first")
            payload=page(node(42,text="Market trends in consumer products."),
                         node(43,text="Different economic indicators."))
            scheduler=Scheduler(lib,get=lambda *_:payload,clock=self.clock)
            self.start_normal_archive(scheduler)
            def step():
                return self.step_archive(scheduler)
            self.assertEqual(step()["pending"],2)
            self.assertEqual(step()["pending"],1)
            waiting=step()
            self.assertEqual(waiting["wait"]["reason"],"staging_capacity",waiting)
            usage=stage.capacity(LOCAL_OWNER)
            self.assertEqual((usage["set_aside_items"],usage["inbox_items"],usage["evicted_count"]),(1,1,0))
            self.assertEqual(usage["transient_items"],0)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=3,max_bytes=1048576)
            self.assertEqual(step()["pending"],0)
            usage=stage.capacity(LOCAL_OWNER)
            self.assertEqual((usage["transient_items"],usage["evicted_count"]),(1,0))
            self.assertEqual(infer.call_count,2)

    def _full_twitter_batch(self,lib):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        self.configured(lib,batch_size=2)
        Staging(lib).configure_limits(LOCAL_OWNER,"reference",max_items=2,max_bytes=1048576,overflow="reject")
        def timeline(*_):
            return page(node(42,text="New market trends in consumer products."),
                        node(43,text="Different economic indicators."))
        scheduler=Scheduler(lib,get=timeline,clock=self.clock)
        item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
            settings={"accounts":[{"author_url":"https://x.com/fixture","include_thread":False,"media":"none"}]}))
        return scheduler,item

    def test_forward_only_reuses_staged_slot_and_recovers_on_both_sides_of_commit(self):
        decisions=result(assessment(0,relevance="irrelevant"),assessment(1,archival="ephemeral"))
        def unavailable(*_):
            self.fail("a retained batch must not repeat discovery")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            scheduler,item=self._full_twitter_batch(lib)
            release=Staging._release_forwarded
            def interrupt(stage,*args):
                release(stage,*args)
                raise CoreError("secret input https://example.org/private")
            with patch.object(classifier,"infer",return_value=decisions) as infer,patch.object(Staging,"_release_forwarded",interrupt):
                blocked=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(infer.call_count,1)
            self.assertEqual(blocked["error_code"],"admission_blocked")
            self.assertTrue(blocked["pending_batch"])
            self.assertIsNone(blocked["last_completed_end"])
            error=blocked["last_poll_error"]
            self.assertEqual((error["intake_action"],error["item_index"],error["item_total"]),("delivery",2,2))
            self.assertRegex(error["failure_site"],r"^docsrc\.core\.transient\.\w+:\d+$")
            self.assertNotIn("secret input",scheduler._row(item["id"])["counts"])
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_ext_intakes").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM stage_candidates WHERE state='inbox' AND retrieval='ready'").fetchone()[0],1)
            transient.recover(lib,"reference")
            stage=Staging(lib)
            usage=stage.capacity(LOCAL_OWNER)
            self.assertEqual((usage["items"],usage["set_aside_items"]),(2,1))
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=2,max_bytes=usage["bytes"])
        self.now+=timedelta(minutes=10)
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",side_effect=AssertionError("repeat inference")):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=unavailable,clock=self.clock)
            previous,=scheduler.live_polls.view("reference",item["generation"])
            self.assertEqual(previous["failure_site"],error["failure_site"])
            cleanup=Staging._cleanup
            def stop_after_commit(stage):
                if db.execute("SELECT 1 FROM delivery_ext_intakes").fetchone():
                    raise OSError("interrupted after commit")
                cleanup(stage)
            with patch.object(Staging,"_cleanup",stop_after_commit):
                failed=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertTrue(failed["pending_batch"])
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_waiting").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_ext_intakes").fetchone()[0],1)
        self.now+=timedelta(minutes=10)
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",side_effect=AssertionError("repeat inference")):
            lib=Library(i,db)
            scheduler=Scheduler(lib,get=unavailable,clock=self.clock)
            settled=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(settled["error_code"])
            self.assertFalse(settled["pending_batch"])
            self.assertEqual(settled["last_completed_end"],blocked["window_end"])
            self.assertEqual(settled["intake_totals"],{"filtered":1,"transient":1})
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_waiting").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_ext_intakes").fetchone()[0],1)
            usage=Staging(lib).capacity(LOCAL_OWNER)
            self.assertEqual((usage["items"],usage["set_aside_items"],usage["transient_items"]),(2,1,1))
            self.assertLessEqual(usage["bytes"],usage["max_bytes"])
            self.assertEqual(usage["evicted_count"],0)

    def test_forward_only_still_requires_physical_space_for_the_copy(self):
        from docsrc.core.staging import FREE_RESERVE
        decisions=result(assessment(0,relevance="irrelevant"),assessment(1,archival="ephemeral"))
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",return_value=decisions) as infer:
            lib=Library(i,db)
            scheduler,item=self._full_twitter_batch(lib)
            usage=Staging._usage
            def low_space(stage,collection):
                data=usage(stage,collection)
                if db.execute("SELECT 1 FROM stage_candidates WHERE state='inbox' AND retrieval='ready'").fetchone():
                    data["free_bytes"]=FREE_RESERVE
                return data
            with patch.object(Staging,"_usage",low_space):
                first=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertIn("free disk space",first["last_poll_error"]["detail"])
            self.assertTrue(first["pending_batch"])
            self.assertIsNone(first["last_completed_end"])
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),1)
            self.now+=timedelta(minutes=5)
            done=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(done["intake_totals"],{"filtered":1,"transient":1})
            self.assertEqual(infer.call_count,1)

    def test_forward_with_review_reclaims_an_automatic_filter_at_capacity(self):
        partial=assessment(1)
        partial["archival_value"]={"label":"durable","confidence":.2}
        decisions=result(assessment(0,relevance="irrelevant"),partial)
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",return_value=decisions):
            lib=Library(i,db)
            scheduler,item=self._full_twitter_batch(lib)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=2,max_bytes=1048576,overflow="oldest-first")
            poll=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(poll["error_code"])
            self.assertEqual(poll["acceptance"]["evicted"],1)
            usage=stage.capacity(LOCAL_OWNER)
            self.assertEqual((usage["items"],usage["inbox_items"],usage["transient_items"]),(2,1,1))
            retained,=stage.list(LOCAL_OWNER)["items"]
            self.assertTrue(retained["archival_review_requested"])

    def test_delivery_eviction_rolls_back_with_failed_forward(self):
        partial=assessment(1)
        partial["archival_value"]={"label":"durable","confidence":.2}
        decisions=result(assessment(0,relevance="irrelevant"),partial)
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",return_value=decisions) as infer:
            lib=Library(i,db)
            scheduler,item=self._full_twitter_batch(lib)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=2,max_bytes=1048576,overflow="oldest-first")
            evict=Staging._evict
            def interrupt(staging,collection,victims):
                evict(staging,collection,victims)
                if victims:
                    raise OSError("interrupted before commit")
            with patch.object(Staging,"_evict",interrupt):
                failed=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertTrue(failed["pending_batch"])
            transient.recover(lib,"reference")
            usage=stage.capacity(LOCAL_OWNER)
            self.assertEqual((usage["set_aside_items"],usage["inbox_items"],usage["evicted_count"]),(1,1,0))
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)
            self.now+=timedelta(minutes=5)
            retry=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(retry["error_code"])
            self.assertEqual(infer.call_count,1)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],1)

    def test_forward_with_review_requires_a_separate_slot_and_explains_the_limit(self):
        partial=assessment(1)
        partial["archival_value"]={"label":"durable","confidence":.2}
        decisions=result(assessment(0,relevance="irrelevant"),partial)
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",return_value=decisions) as infer:
            lib=Library(i,db)
            scheduler,item=self._full_twitter_batch(lib)
            first=scheduler.poll(LOCAL_OWNER,item["id"])
            error=first["last_poll_error"]
            self.assertEqual(error["phase"],"admission")
            self.assertIn("2 of 2 items",error["detail"])
            self.assertEqual(first["authors"][0]["last_poll_error"],error)
            self.assertEqual(first["poll_activity"]["buckets"][-1]["errors"][0]["detail"],error["detail"])
            latest,=scheduler.live_polls.view("reference",item["generation"])
            self.assertEqual(latest["detail"],error["detail"])
            self.assertTrue(latest["retained"])
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=3,max_bytes=1048576)
            self.now+=timedelta(minutes=5)
            done=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(done["error_code"])
            self.assertEqual(infer.call_count,1)
            self.assertEqual(stage.capacity(LOCAL_OWNER)["items"],3)
            retained,=stage.list(LOCAL_OWNER)["items"]
            self.assertTrue(retained["archival_review_requested"])
            self.assertTrue(retained["forwarding_approved"])

    def test_popup_lookup_finds_classifier_forwarded_tweet_after_payload_cleanup(self):
        from docsrc.core.models import DocumentIdentity
        from docsrc.server.capture import capture_lookup

        self.now=datetime.now(timezone.utc)
        url="https://x.com/fixture/status/12345"
        alias="https://mobile.twitter.com/other_handle/status/12345/photo/1?s=20"

        def discover(_,ctx):
            item=discovery(ctx,"tweet",text="Synthetic substantive evidence about trade.")
            identity=DocumentIdentity("tweet_status","12345")
            metadata=replace(item.metadata,source_url=url)
            packet=replace(item.input,identity=identity,metadata=metadata)
            return PollResult((replace(item,identity=identity,metadata=metadata,input=packet,
                resolved_policy=ctx.policy,author_key="fixture"),),{},"complete_window")

        with open_installation(self.state) as (installed,db):
            lib=Library(installed,db)
            self.configured(lib)
            scheduler=self.scheduler(lib,FixtureAdapter(discover))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            feed=delivery.create_subscription(lib,LOCAL_OWNER,"reference","test-relevant","from_now",filter="relevant")
            with patch.object(classifier,"infer",return_value=result(assessment(archival="ephemeral"))):
                polled=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(polled["error_code"],polled)
            self.assertEqual(polled["counts"]["transient"],1)
            self.assertEqual(lib.list(LOCAL_OWNER),[])
            match=capture_lookup(lib,LOCAL_OWNER,"reference",alias)
            self.assertEqual((match["seen"],match["saved"],match["forwarding"]),(True,False,"queued"))
            self.assertEqual(match["assessment"]["effective"]["relevance"]["label"],"relevant")
            now=datetime.now(timezone.utc)
            lease=delivery.pull(lib,feed["id"],now=now)
            event=lease["event"]
            delivery.acknowledge(lib,feed["id"],event["id"],lease["lease_id"],"b"*32,
                                 event["event_digest"],event["manifest_digest"],now=now)
            transient.configure(lib,LOCAL_OWNER,"reference",0,0,None)
            transient.maintain(lib,"reference",now=now+timedelta(minutes=1))
            self.assertEqual(db.execute("SELECT state FROM delivery_ext_transients").fetchone()[0],"purged")
            match=capture_lookup(lib,LOCAL_OWNER,"reference",alias)
            self.assertEqual((match["seen"],match["saved"],match["forwarding"]),(True,False,"forwarded"))
            self.assertEqual(match["assessment"]["effective"]["relevance"]["label"],"relevant")
            self.assertEqual(capture_lookup(lib,LOCAL_OWNER,"reference",alias.replace("12345","12346"))["forwarding"],"none")

    def test_sort_staging_and_audit_by_displayed_assessment(self):
        from test_staging import packet
        self.now=datetime.now(timezone.utc)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            keys=("highest","lower","irrelevant","uncertain")
            scheduler=self.scheduler(lib,self.adapter(keys))
            scheduler.configure(LOCAL_OWNER,self.fixture(policy=PolicyOverride(admission="review")))
            weak_archive=assessment(0)
            weak_archive["archival_value"]={"label":"durable","confidence":.3}
            with patch.object(classifier,"infer",return_value=result(weak_archive,
                assessment(1,confidence=.85),assessment(2,relevance="irrelevant",confidence=.97),
                assessment(3,confidence=.2))):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            stage=Staging(lib)
            manual=stage.stage(LOCAL_OWNER,IntakeRequest("manual","reference",AdmissionPolicy.STAGE,
                packet("unclassified",title="Fixture unclassified")))
            orders={
                "relevance_desc":["highest","lower","irrelevant","uncertain"],
                "relevance_asc":["irrelevant","lower","highest","uncertain"],
                "confidence_asc":["uncertain","highest","lower","irrelevant"],
                "confidence_desc":["irrelevant","lower","highest","uncertain"],
            }
            def titles(items):return [x["outputs"][0]["metadata"]["title"].removeprefix("Fixture ") for x in items]
            for sort,expected in orders.items():
                with self.subTest(sort=sort):
                    rows=[]
                    for offset in (0,2,4):
                        page=stage.list(LOCAL_OWNER,limit=2,offset=offset,sort=sort,query="Fixture ")
                        self.assertEqual(page["total"],5)
                        self.assertEqual(page["unclassified_total"],1)
                        rows+=page["items"]
                    self.assertEqual(titles(rows),expected+["unclassified"])
                    self.assertEqual(titles(stage.list(LOCAL_OWNER,sort=sort)["items"]),expected+["unclassified"])
                    self.assertEqual(titles(stage.list(LOCAL_OWNER,sort=sort,author="fixture-author")["items"]),expected)
                    self.assertEqual([x["candidate_id"] for x in stage.list(LOCAL_OWNER,sort=sort,selection=True)["items"]],
                        [x["candidate_id"] for x in rows])
            with self.assertRaises(ValueError):stage.list(LOCAL_OWNER,sort="unknown")
            # Owner dispositions create audit records, preserving the
            # model's original assessment rather than sorting by feedback.
            for row in stage.list(LOCAL_OWNER)["items"]:
                if row["candidate_id"]!=manual.candidate_id:
                    stage.review(LOCAL_OWNER,ReviewCommand("review-"+row["candidate_id"],row["candidate_id"],row["revision"],"discard"))
            self.assertEqual(stage.capacity(LOCAL_OWNER)["items"],1)
            for sort,expected in orders.items():
                with self.subTest(audit_sort=sort):
                    page=classifier.audit(lib,LOCAL_OWNER,"reference",sort=sort,limit=2,author="fixture-author",outcome="rejected")
                    more=classifier.audit(lib,LOCAL_OWNER,"reference",sort=sort,limit=2,offset=page["next_offset"],author="fixture-author",outcome="rejected")
                    self.assertEqual(page["total"],4)
                    self.assertEqual(more["total"],4)
                    self.assertEqual([x["title"].removeprefix("Fixture ") for x in page["items"]+more["items"]],expected)
            with self.assertRaises(ValueError):classifier.audit(lib,LOCAL_OWNER,"reference",sort="unknown")

    def test_automatic_audit_actions_expiry_and_replay(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib,audit_retention_days=10)
            scheduler=self.scheduler(lib,self.adapter(("durable","transient","irrelevant","uncertain","partial")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            partial=assessment(4)
            partial["archival_value"]={"label":"durable","confidence":.2}
            with patch.object(classifier,"infer",return_value=result(
                assessment(0),assessment(1,archival="ephemeral"),assessment(2,relevance="irrelevant"),
                assessment(3,confidence=.2),partial)) as infer:
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
                audit=lambda **opts:classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now,**opts)
                data=audit()
                self.assertEqual(data["retention_days"],10)
                self.assertEqual({a["action"] for a in data["items"]},
                    {"saved","forwarded","filtered","forwarded_review"})
                self.assertEqual(len(data["items"]),4)
                self.assertTrue(all(a["rationale"]=="Synthetic source judgment." for a in data["items"]))
                self.assertTrue(all("Meaningful synthetic source evidence" in a["excerpt"] for a in data["items"]))
                self.assertEqual(len(audit(limit=2)["items"]),2)
                self.assertEqual(audit(limit=2)["next_offset"],2)
                self.assertEqual(len(audit(limit=2,offset=2)["items"]),2)
                self.assertEqual(len(audit(author="fixture-author")["items"]),4)
                self.assertEqual(audit(author="different")["items"],[])
                self.assertEqual(len(audit(query="durable",outcome="saved_only")["items"]),1)
                self.assertEqual(audit(query="no-match-ever")["items"],[])
                with self.assertRaises(CoreError):
                    classifier.audit(lib,Actor("reviewer",frozenset({"reference"}),can_review=True),"reference")
                from docsrc.core.collections import create_collection
                create_collection(db,"other",library=i.library)
                self.assertEqual(classifier.audit(lib,Actor("other-owner",frozenset({"other"}),
                    can_review=True,can_manage_identity=True),"other",now=self.now)["items"],[])
                self.now+=timedelta(days=2)
                self.assertEqual(audit(days=1)["items"],[])
                self.assertEqual(audit(days=1,availability_only=True)["available_types"],[])
                self.assertEqual(len(audit()["items"]),4)
                # Transient payloads and audit snippets have independent lifetimes.
                transient.maintain(lib,"reference",now=self.now)
                self.assertEqual(len(audit()["items"]),4)
                self.now+=timedelta(days=9)
                self.assertEqual(audit()["items"],[])
                transient.maintain(lib,"reference",now=self.now)
                self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0],0)
                self.assertEqual(db.execute("SELECT count(*) FROM admission_decisions").fetchone()[0],5)
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
                infer.assert_called_once()
                self.assertEqual(audit()["items"],[])

    def test_audit_uses_verified_tweet_preview_and_separates_model_context(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        focal=node(42,text="Focal comment about a model.\nSecond line.",replying_to_status="40",
                   replying_to="parent",quote=node(41,author="quoted",text="Quoted benchmark report."))
        parent=node(40,author="parent",text="Exact immediate parent about economics.")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            scheduler=Scheduler(lib,get=lambda *_:page(focal,parent),clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            with patch.object(classifier,"infer",return_value=result(assessment(relevance="irrelevant"))) as infer:
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-twitter")["error_code"])
                item=infer.call_args.args[2]["items"][0]
                self.assertEqual(item["reply_criteria"],"selective")
                source=item["source"]
                self.assertEqual(source["text"],focal["text"])
                self.assertEqual(source["reply_context"],parent["text"])
                self.assertEqual(source["quoted_post"],focal["quote"]["text"])
                self.assertNotIn("tweet_preview",source)
            self.assertEqual(classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now,availability_only=True)["available_types"],["tweet"])
            audit=classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now)["items"][0]
            self.assertEqual(audit["reply_criteria"],"selective")
            candidate=Staging(lib).list(LOCAL_OWNER,state="filtered")["items"][0]
            detail=Staging(lib).show(LOCAL_OWNER,candidate["candidate_id"])
            preview=detail["tweet_preview"]
            generation=db.execute("SELECT generation FROM connector_instances").fetchone()[0]
            binding=[{"generation":generation,"kind":"twitter","author_key":"https://x.com/fixture"}]
            self.assertEqual(candidate["preference_sources"],binding)
            self.assertEqual(detail["preference_sources"],binding)
            self.assertEqual(audit["preference_sources"],binding)
            for part in ("text","quote","reply_to","handle","is_reply"):
                self.assertEqual(audit["tweet_preview"][part],preview[part])
            stored=json.loads(db.execute("SELECT evidence FROM admission_audit").fetchone()[0])
            self.assertNotIn("excerpt",stored)
            # Old unexpired snapshots retain their original content, not invented metadata.
            flattened=classifier._tweet_text(preview)
            with db:
                stored.pop("tweet_preview")
                stored["excerpt"]=flattened
                db.execute("UPDATE admission_audit SET evidence=?",(json.dumps(stored),))
            old=classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now)["items"][0]["tweet_preview"]
            self.assertEqual(old["text"],focal["text"])
            self.assertEqual(old["reply_to"]["post"]["text"],parent["text"])
            self.assertEqual(old["quote"]["text"],focal["quote"]["text"])
            self.assertNotIn("handle",old["quote"])

    def test_low_information_social_text_classifies_without_guessing_missing_parent(self):
        from urllib.parse import urlsplit
        from test_twitter_timeline import NOW,PHOTO,node,page
        self.now=NOW
        missing=node(43,text="Observe",replying_to="unknown")
        useful=node(42,text="Reversed after correcting for repeat visits.",replying_to_status="40",replying_to="parent")
        parent=node(40,author="parent",text="The city transit survey shows a decline in weekly ridership.")
        ambiguous=node(44,text="The transit survey's 20% drop in ridership may cover just one route.",replying_to="unknown")
        endorsement=node(59,text="Worth reading.",replying_to_status="40",replying_to="parent")
        unidentified=node(60,text="It will hit 170 before it falls.",replying_to="unknown")
        short=node(45,text="lol")
        bare=node(46,text="https://example.org/research")
        media={"photos":[{"url":PHOTO}]}
        claim=node(47,text="Trainable policies will close the speed gap.",media=media)
        chart=node(48,text="This chart compares hardware-adjusted throughput on the three benchmark runs.",media=media)
        vague=node(49,author="parent",text="The shipping office seems busy.")
        question=node(50,text="Can you explain?",replying_to_status="49",replying_to="parent")
        ethics=node(51,author="parent",text="Should traders in debt accept sponsorships from brokers?")
        opinion=node(52,text="Debt makes no moral difference.",replying_to_status="51",replying_to="parent")
        prediction=node(53,author="parent",text="Automated tools will replace every analyst soon.")
        agreement=node(54,text="Feels that way.",replying_to_status="53",replying_to="parent")
        linked=node(55,author="parent",text="Great resource https://example.org/rankings")
        omission=node(56,text="Why was this company excluded?",replying_to_status="55",replying_to="parent")
        chart_question=node(57,author="parent",text="Are both charts using the same sample?")
        clarification=node(58,text="Mine excludes small firms. Same story.",replying_to_status="57",replying_to="parent")
        low_value={question["text"]:vague["text"],opinion["text"]:ethics["text"],
                   agreement["text"]:prediction["text"],omission["text"]:linked["text"],
                   clarification["text"]:chart_question["text"],endorsement["text"]:parent["text"]}
        calls=[]
        def get(url,*_):
            path=urlsplit(url).path
            calls.append(path)
            if path.endswith("/statuses"):
                return page(missing,useful,parent,ambiguous,short,bare,claim,chart,vague,question,ethics,opinion,
                            prediction,agreement,linked,omission,chart_question,clarification,endorsement,unidentified)
            # No exact parent is available for these replies. Do not infer
            # one from an adjacent status or a non-matching thread record.
            focal={"43":missing,"44":ambiguous,"60":unidentified}.get(path.rsplit("/",1)[-1])
            if focal is None:raise AssertionError(path)
            return json.dumps({"code":200,"tweet":focal,"status":focal,"thread":[parent]}).encode()

        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib,delivery_enabled=False,batch_size=16)
            scheduler=Scheduler(lib,get=get,clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            def judge(_model,system,wire,*args,**kwargs):
                self.assertIn("collection prompts below in operator_rubrics",system)
                self.assertIn("Choose uncertain only when a concrete contribution is visible",system)
                self.assertIn("falls below the required bar, return irrelevant with high confidence",system)
                self.assertIn("The mere presence of media is insufficient.",system)
                self.assertIn("near 1 (for example, 0.98) for an unmistakable mismatch",system)
                self.assertIn("If the subject is withheld or requires guessing, choose irrelevant with high confidence",system)
                self.assertIn("An implicit subject is enough",system)
                self.assertIn("A bare endorsement or reaction does not inherit",system)
                self.assertIn("Do not turn sarcasm into a literal claim",system)
                self.assertNotIn("A highly useful parent",system)
                self.assertNotRegex(system.lower(), r"\b(finance|trading|ticker|investment|market)\b")
                items=wire["items"]
                self.assertEqual(len(items),13)  # bare URL still lacks usable evidence
                judgments=[]
                for item in items:
                    source=item["source"]
                    if source["text"] in low_value:
                        self.assertEqual(item["reply_criteria"],"selective")
                        self.assertEqual(source["reply_context_status"],"verified")
                        self.assertEqual(source["reply_context"],low_value[source["text"]])
                        label="irrelevant"
                    elif source["text"]==useful["text"]:
                        self.assertEqual(source["reply_context_status"],"verified")
                        self.assertEqual(source["reply_context"],parent["text"])
                        label="relevant"
                    elif source["text"] in ("Observe",unidentified["text"]):
                        self.assertEqual(source["reply_context_status"],"unavailable")
                        self.assertNotIn("reply_context",source)
                        label="irrelevant"
                    elif source["text"]=="lol":
                        self.assertNotIn("reply_context_status",source)
                        label="irrelevant"
                    elif source["text"] in (claim["text"],chart["text"]):
                        self.assertTrue(source["unexamined_media"])
                        label="irrelevant" if source["text"]==claim["text"] else "uncertain"
                    else:
                        self.assertEqual(source["text"],ambiguous["text"])
                        self.assertEqual(source["reply_context_status"],"unavailable")
                        label="uncertain"
                    row=assessment(item["slot"],relevance=label,archival="uncertain" if label=="relevant" else "ephemeral")
                    row.pop("time_sensitivity")
                    judgments.append(row)
                return result(*judgments)

            with patch.object(classifier,"infer",side_effect=judge) as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"],poll)
                infer.assert_called_once()
            stage=Staging(lib)
            rejected={x["tweet_preview"]["url"].split("/")[-1]:x for x in stage.list(LOCAL_OWNER,state="filtered")["items"]}
            self.assertEqual(set(rejected),{"43","45","47","50","52","54","56","58","59","60"})
            self.assertTrue(all(x["classifications"][0]["effective"]["relevance"]["label"]=="irrelevant" for x in rejected.values()))
            inbox={x["tweet_preview"]["url"].split("/")[-1]:x for x in stage.list(LOCAL_OWNER)["items"]}
            self.assertEqual(set(inbox),{"42","44","46","48"})
            self.assertEqual(inbox["42"]["classifications"][0]["effective"]["relevance"]["label"],"relevant")
            self.assertEqual(inbox["44"]["classifications"][0]["effective"]["relevance"]["label"],"uncertain")
            self.assertEqual(inbox["48"]["classifications"][0]["effective"]["relevance"]["label"],"uncertain")
            self.assertEqual(inbox["46"]["classifications"][0]["reason"],"insufficient_evidence")
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)
            self.assertNotIn("/2/thread/43",calls)

    def test_photo_only_posts_are_filtered_locally_with_correctable_receipts(self):
        from test_twitter_timeline import NOW,PHOTO,node,page
        self.now=NOW
        media={"photos":[{"url":PHOTO}]}
        posts=[node(41,text="",media=media),node(42,text="https://t.co/abc",media=media),
               node(43,text="https://example.org/article",media=media),node(44,text="https://t.co/abc"),
               node(45,text="",media={"videos":[{"url":"https://video.twimg.com/v.mp4"}]})]
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            scheduler=Scheduler(lib,get=lambda *_:page(*posts),clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none","include_thread":False}]}))
            with patch.object(classifier,"infer") as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"],poll)
                infer.assert_not_called()
            stage=Staging(lib)
            self.assertEqual({r["tweet_preview"]["url"].split("/")[-1] for r in
                              stage.list(LOCAL_OWNER,state="filtered")["items"]},{"41","42"})
            self.assertEqual(stage.list(LOCAL_OWNER)["total"],3)
            audit=classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now)["items"]
            self.assertEqual(len(audit),2)
            for entry in audit:
                self.assertEqual(entry["reason"],"photo_only")
                self.assertFalse(entry["classified"])
                self.assertIn("save",{o["action"] for o in entry["correction_options"]})
            self.assertEqual(db.execute("SELECT count(*) FROM admission_runs").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],0)

    def test_retry_filters_old_photo_but_keeps_unavailable_article_identifiable(self):
        from test_twitter_timeline import NOW,PHOTO,node,page,ARTICLE_URL
        from docsrc.core.io_steps import run_inline
        from docsrc.acquisition import twex
        from docsrc.core.admission_corrections import correct_steps
        from test_twex import tweet
        self.now=NOW
        photo=twex.post({**tweet("41"),"full_text":"","media":[{"type":"photo","media_url":PHOTO}]})
        wrapper=node(42,text=ARTICLE_URL,media=photo["media"])
        def read(url,*_):
            if url.endswith("/i/status/42"):
                return json.dumps({"code":200,"tweet":wrapper}).encode()
            return page(photo,wrapper)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            scheduler=Scheduler(lib,get=read,clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none","include_thread":False}]}))
            # Simulate the previous classifier, which skipped both records.
            with patch.object(classifier,"_source_text",return_value=None):
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"],poll)
            stage=Staging(lib)
            items=[(i["candidate_id"],i["revision"]) for i in stage.list(LOCAL_OWNER)["items"]]
            self.assertEqual(len(items),2)
            with patch.object(classifier,"infer") as infer:
                batch=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",items))
                infer.assert_not_called()
            self.assertEqual(batch["dispositions"],{"filtered":1})
            self.assertEqual(batch["reasons"],{"photo_only":1,"article_body_unavailable":1})
            results={item["reason"]:item for item in classifier.inbox_results(lib,LOCAL_OWNER,"reference",batch["results"])}
            self.assertEqual(stage.list(LOCAL_OWNER)["total"],1)
            self.assertEqual(results["photo_only"]["audit"]["action"],"filtered")
            self.assertIsNone(results["photo_only"]["current"]["proposed"])
            self.assertTrue(results["photo_only"]["tweet_preview"]["has_media"])
            self.assertEqual(results["article_body_unavailable"]["tweet_preview"]["url"],wrapper["url"])
            self.assertFalse(results["article_body_unavailable"]["tweet_preview"]["article"]["available"])
            receipt=results["photo_only"]["audit"]
            option=next(o for o in receipt["correction_options"] if o["action"]=="save")
            run_inline(correct_steps(lib,LOCAL_OWNER,"reference",receipt["actor"],receipt["request_id"],
                                     "save",option["binding"]))
            self.assertEqual(stage.list(LOCAL_OWNER,state="filtered")["total"],0)
            self.assertEqual(db.execute("SELECT count(*) FROM documents WHERE visibility='active'").fetchone()[0],1)

    def test_retry_classifies_acquired_native_status_without_thread_or_new_fetch(self):
        from test_twitter_timeline import node
        from docsrc.core.io_steps import run_inline
        from docsrc.core.models import AcquisitionRequest
        focal=node(42)
        def transport(url,**kwargs):
            return json.dumps({"code":200,"tweet":focal,"status":focal,"thread":[node(41)]}).encode()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            stage=Staging(lib)
            request=AcquisitionRequest(focal["url"],"tweet",tweet_thread=False,tweet_media="none")
            item=stage.stage(LOCAL_OWNER,IntakeRequest("manual-native","reference",AdmissionPolicy.STAGE,request))
            ready=run_inline(stage.review_steps(LOCAL_OWNER,ReviewCommand("fetch-native",item.candidate_id,
                item.revision,"acquire"),tweet_transport=transport))
            self.assertEqual(ready.retrieval,"ready")
            with patch.object(classifier,"infer",return_value=result(assessment())) as infer:
                batch=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                    [(item.candidate_id,ready.revision)]))
            self.assertEqual(batch["dispositions"],{"staged":1},batch)
            source=infer.call_args.args[2]["items"][0]["source"]
            self.assertEqual(source["text"],focal["text"])
            self.assertNotIn(node(41)["text"],str(source))

    def test_retry_uses_native_article_acquired_directly_from_a_status_url(self):
        from test_twitter_timeline import node,ARTICLE,ARTICLE_URL
        from docsrc.core.io_steps import run_inline
        from docsrc.core.models import AcquisitionRequest
        focal=node(42,text=ARTICLE_URL,article=ARTICLE)
        def transport(url,**kwargs):
            return json.dumps({"code":200,"tweet":focal,"status":focal}).encode()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            stage=Staging(lib)
            request=AcquisitionRequest(focal["url"],"tweet",tweet_thread=False,tweet_media="none")
            item=stage.stage(LOCAL_OWNER,IntakeRequest("article-link","reference",AdmissionPolicy.STAGE,request))
            ready=run_inline(stage.review_steps(LOCAL_OWNER,ReviewCommand("fetch-article",item.candidate_id,
                item.revision,"acquire"),tweet_transport=transport))
            self.assertEqual(ready.retrieval,"ready")
            self.assertEqual(stage.show(LOCAL_OWNER,item.candidate_id)["outputs"][0]["provenance"]["producer"],
                             "native-x-article")
            with patch.object(classifier,"infer",return_value=result(assessment())) as infer:
                batch=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                    [(item.candidate_id,ready.revision)]))
            self.assertEqual(batch["dispositions"],{"staged":1},batch)
            self.assertIn("infrastructure spending",infer.call_args.args[2]["items"][0]["source"]["text"])

    def test_retry_classifies_verified_tweet_text_not_raw_record_size(self):
        from test_twitter_timeline import NOW,PHOTO,node,page
        from docsrc.core.io_steps import run_inline
        self.now=NOW
        large=node(40,text="Falling weekly demand.",media={"photos":[{"url":PHOTO,"metadata":"x"*70000}]})
        long_quote=node(41,text="Agreed.",quote=node(52,author="quoted",text="字"*3000))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,daily_tokens=1024)
            scheduler=Scheduler(lib,get=lambda *_:page(large,long_quote),clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-twitter")["error_code"])
            stage=Staging(lib)
            def retry():
                items=[(i["candidate_id"],i["revision"]) for i in stage.list(LOCAL_OWNER)["items"]]
                with patch.object(classifier,"infer",return_value=result(assessment(relevance="irrelevant"))) as infer:
                    batch=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",items))
                    infer.assert_called_once()
                    return batch,infer.call_args.args[2]["items"][0]["source"]
            config=config.model_copy(update={"daily_tokens":100000000})
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config)
            batch,source=retry()
            self.assertEqual(source["text"],large["text"])
            self.assertEqual(batch["reasons"],{"classifier_text_limit":1})
            skipped=next(r for r in classifier.inbox_results(lib,LOCAL_OWNER,"reference",batch["results"]) if r["action"]=="skipped")
            self.assertEqual(skipped["tweet_preview"]["text"],long_quote["text"])
            classifier.configure(lib,LOCAL_OWNER,"reference",2,config.model_copy(update={"max_item_bytes":16384}))
            batch,source=retry()
            self.assertEqual(source["quoted_post"],long_quote["quote"]["text"])
            self.assertEqual(batch["dispositions"],{"filtered":1})

    def test_unclassified_short_reply_retry_applies_the_same_relevance_rules(self):
        from urllib.parse import urlsplit
        from docsrc.core.io_steps import run_inline
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        focal=node(42,text="Observe",replying_to="unknown")
        def get(url,*_):
            if urlsplit(url).path.endswith("/statuses"):return page(focal)
            return json.dumps({"code":200,"tweet":focal,"status":focal,"thread":[]}).encode()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,daily_tokens=1024)
            scheduler=Scheduler(lib,get=get,clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            with patch.object(classifier,"infer") as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"],poll)
                infer.assert_not_called()
            stage=Staging(lib)
            original=stage.list(LOCAL_OWNER)["items"][0]
            self.assertEqual(original["classifications"][0]["reason"],"daily_budget_exhausted")
            binding=original["preference_sources"]
            self.assertEqual(binding[0]["author_key"],"https://x.com/fixture")
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"daily_tokens":100000000}))
            with patch.object(classifier,"infer",return_value=result(assessment(relevance="irrelevant",archival="ephemeral"))) as infer:
                retried=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                    [(original["candidate_id"],original["revision"])]))
                self.assertEqual(retried["classified"],1)
                self.assertEqual(retried["dispositions"],{"filtered":1})
                source=infer.call_args.args[2]["items"][0]["source"]
                self.assertEqual(source["text"],"Observe")
                self.assertEqual(source["reply_context_status"],"unavailable")
                self.assertNotIn("reply_context",source)
            self.assertEqual(stage.list(LOCAL_OWNER)["total"],0)
            self.assertEqual(stage.list(LOCAL_OWNER,state="filtered")["total"],1)
            self.assertEqual(stage.list(LOCAL_OWNER,state="filtered")["items"][0]["preference_sources"],binding)
            audited=classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now)["items"]
            self.assertTrue(audited)
            self.assertTrue(all(item["preference_sources"]==binding for item in audited))

    def test_reply_modes_classify_combined_context_by_author_and_skip_disabled_replies(self):
        from urllib.parse import urlsplit,parse_qs
        from test_twitter_timeline import NOW,node,page
        from docsrc.connectors.twitter import TwitterAccount
        self.now=NOW
        handles=("selective","normal","disabled")
        calls=[]
        def get(url,*_):
            parsed=urlsplit(url)
            handle=parsed.path.split("/")[-2]
            calls.append((handle,parse_qs(parsed.query)))
            base=100+10*handles.index(handle)
            # Even if the provider ignores the discovery option, a disabled
            # author must not contribute a focal reply to the intake.
            return page(node(base,author=handle,text="Standalone research statement."),
                node(base+1,author=handle,text="Yes.",replying_to_status=str(base+2),replying_to="parent"),
                node(base+2,author="parent",text="Valuable concrete research evidence in the parent."))
        with self.assertRaises(ValidationError):
            TwitterAccount(author_url="https://x.com/fixture",reply_criteria="invalid")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            scheduler=Scheduler(lib,get=get,clock=self.clock)
            definition=ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,policy=PolicyOverride(admission="review"),
                settings={"accounts":[{"author_url":"https://x.com/selective","media":"none"},
                    {"author_url":"https://x.com/normal","media":"none","reply_criteria":"normal"},
                    {"author_url":"https://x.com/disabled","media":"none","include_replies":False}]})
            configured=scheduler.configure(LOCAL_OWNER,definition)
            self.assertEqual([a["reply_mode"] for a in configured["authors"]],list(handles))
            for handle in handles:
                count=1 if handle=="disabled" else 2
                with patch.object(classifier,"infer",return_value=result(*(assessment(j) for j in range(count)))) as infer:
                    poll=scheduler.poll(LOCAL_OWNER,configured["id"],author_url="https://x.com/"+handle)
                    self.assertIsNone(poll["error_code"],poll)
                    self.assertEqual(poll["counts"]["staged"],count)
                    items=infer.call_args.args[2]["items"]
                    self.assertEqual(len(items),count)
                    standalone=next(x for x in items if x["source"]["text"].startswith("Standalone"))
                    self.assertNotIn("reply_criteria",standalone)
                    if handle!="disabled":
                        reply=next(x for x in items if x["source"]["text"]=="Yes.")
                        self.assertEqual(reply["reply_criteria"],handle)
                        self.assertEqual(reply["source"]["reply_context"],"Valuable concrete research evidence in the parent.")
                self.now+=timedelta(seconds=15)
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),5)
            self.assertEqual([("with_replies" in q) for _,q in calls],[True,True,False])

    def test_frozen_reply_keeps_its_original_criteria_when_author_is_edited(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        focal=node(42,text="Agreed.",replying_to_status="40",replying_to="parent")
        parent=node(40,author="parent",text="Material research evidence in the parent.")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            scheduler=Scheduler(lib,get=lambda *_:page(focal,parent),clock=self.clock)
            status=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            with patch.object(scheduler,"_admit_steps",side_effect=CoreError("synthetic interruption before inference")):
                stalled=scheduler.poll(LOCAL_OWNER,status["id"])
            self.assertTrue(stalled["pending_batch"],stalled)
            original=json.loads(db.execute("SELECT plan FROM connector_batches").fetchone()[0])
            self.assertEqual(original["items"][0]["reply_criteria"],"selective")
            definition=stalled["definition"]
            definition["settings"]["accounts"][0]["reply_criteria"]="normal"
            queued=scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(definition),expected_revision=stalled["revision"])
            self.assertIsNotNone(queued["pending_configuration"])
            self.assertEqual(json.loads(db.execute("SELECT plan FROM connector_batches").fetchone()[0]),original)
            with patch.object(classifier,"infer",return_value=result(assessment(relevance="irrelevant"))) as infer:
                settled=scheduler.poll(LOCAL_OWNER,status["id"])
                self.assertIsNone(settled["error_code"],settled)
                self.assertEqual(infer.call_args.args[2]["items"][0]["reply_criteria"],"selective")
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["authors"][0]["reply_mode"],"normal")

    def test_retry_reply_uses_current_author_criteria_not_old_discovery_mode(self):
        from docsrc.core.io_steps import run_inline
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        focal=node(42,text="Agreed.",replying_to_status="40",replying_to="parent")
        parent=node(40,author="parent",text="Materially useful context from the immediate parent.")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);config=self.configured(lib,daily_tokens=1024)
            scheduler=Scheduler(lib,get=lambda *_:page(focal,parent),clock=self.clock)
            status=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            with patch.object(classifier,"infer") as infer:
                self.assertEqual(scheduler.poll(LOCAL_OWNER,status["id"])["counts"]["staged"],1)
                infer.assert_not_called()
            stage=Staging(lib);candidate=stage.list(LOCAL_OWNER)["items"][0]
            self.assertEqual(candidate["classifications"][0]["reason"],"daily_budget_exhausted")
            definition=status["definition"]
            definition["settings"]["accounts"][0]["reply_criteria"]="normal"
            definition["settings"]["accounts"][0]["discovery_context"]={"note":"Current owner observation","excerpt":"Retained endorsement","include_excerpt":False}
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition.model_validate(definition),expected_revision=status["revision"])
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"daily_tokens":100000000}))
            with patch.object(classifier,"infer",return_value=result(assessment(relevance="irrelevant"))) as infer:
                retried=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                    [(candidate["candidate_id"],candidate["revision"])]))
                self.assertEqual(retried["classified"],1)
                self.assertEqual(retried["dispositions"],{"filtered":1})
                rubric=next(iter(infer.call_args.args[2]["operator_rubrics"].values()))
                self.assertEqual(rubric["discovery_context"],{"owner_note":"Current owner observation"})
                item=infer.call_args.args[2]["items"][0]
                self.assertEqual(item["reply_criteria"],"normal")
                self.assertEqual(item["source"]["text"],"Agreed.")
                self.assertEqual(item["source"]["reply_context"],parent["text"])
            audit=classifier.audit(lib,LOCAL_OWNER,"reference")["items"][0]
            self.assertEqual(audit["reply_criteria"],"normal")

    def test_equivalent_tweet_revisions_share_model_input_without_merging_evidence(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        first=node(42,text="Same meaningful focal statement.",quote=node(41,text="Quoted economic information."))
        alternate={**first,"lang":"und"}
        edited={**first,"text":"Edited meaningful focal statement."}
        different=node(43,text=first["text"],quote=first["quote"])
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            scheduler=Scheduler(lib,get=lambda *_:page(first,alternate,edited,different),clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            with patch.object(classifier,"infer",return_value=result(*(assessment(j,relevance="irrelevant") for j in range(3)))) as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"],poll)
                self.assertEqual(poll["counts"]["filtered"],4)
                infer.assert_called_once()
                self.assertEqual(len(infer.call_args.args[2]["items"]),3)
            audit=classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now,limit=4)
            self.assertEqual(audit["total"],4)
            same=[item for item in audit["items"] if item["tweet_preview"]["url"].endswith("/42")]
            self.assertEqual(len(same),3)
            self.assertTrue(all(item["same_post_decisions"]==3 for item in same))
            self.assertEqual(len([item for item in same if item.get("reused_from")]),1)
            self.assertNotIn("same_post_decisions",next(item for item in audit["items"]
                if item["tweet_preview"]["url"].endswith("/43")))
            self.assertEqual(classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now,limit=1)["items"][0].get("same_post_decisions"),
                audit["items"][0].get("same_post_decisions"))
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER,state="filtered")["items"]),4)
            self.assertEqual(db.execute("SELECT count(DISTINCT input_digest) FROM admission_decisions").fetchone()[0],4)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def _repeat_twitter_post(self,lib):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        first=node(42,text="Same meaningful focal statement.")
        pages=iter([page(first,bottom="next"),page({**first,"lang":"und"})])
        scheduler=Scheduler(lib,get=lambda *_:next(pages),clock=self.clock)
        scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
            settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
        initial=scheduler.poll(LOCAL_OWNER,"reference-twitter")
        self.assertEqual(initial["counts"]["filtered"],1)
        self.now+=timedelta(minutes=10)
        return scheduler

    def test_popup_lookup_retained_audit_and_seen_after_expiry(self):
        from docsrc.server.capture import capture_lookup
        from docsrc.core.registry_migration import migrate
        from test_staging import command,packet
        url="https://mobile.twitter.com/renamed/status/42?s=20"
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",
                return_value=result(assessment(relevance="irrelevant"))):
            lib=Library(i,db);self.configured(lib)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1048576)
            self._repeat_twitter_post(lib)
            match=capture_lookup(lib,LOCAL_OWNER,"reference",url)
            self.assertEqual(match["status"],"filtered")
            self.assertEqual(match["assessment"]["rationale"],assessment()["rationale"])
            restricted=Actor("capture-test",frozenset({"reference"}),can_stage=True)
            self.assertEqual(capture_lookup(lib,restricted,"reference",url),
                             {"collection":"reference","seen":True,"saved":False,"forwarding":"none"})
            stage.stage(LOCAL_OWNER,command("inbox",packet("inbox")))
            self.assertIsNone(db.execute("SELECT rationale FROM admission_decisions").fetchone()[0])
            with db:
                from test_registry_migration import schema_v39
                schema_v39(db)
                db.execute("DROP TRIGGER capture_seen_suppress")
                db.execute("DROP TABLE capture_seen")
                db.execute("PRAGMA user_version=38")
        migrate(self.state,apply=True)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            match=capture_lookup(lib,LOCAL_OWNER,"reference",url)
            self.assertTrue(match["seen"])
            self.assertNotIn("status",match)
            self.assertEqual(match["assessment"]["rationale"],assessment()["rationale"])
            with db:
                db.execute("DELETE FROM admission_audit")
            match=capture_lookup(lib,LOCAL_OWNER,"reference",url)
            self.assertTrue(match["seen"])
            self.assertIsNone(match["assessment"]["rationale"])
            self.assertFalse(capture_lookup(lib,LOCAL_OWNER,"reference",url.replace("42","43"))["seen"])
            from docsrc.core.models import DocumentIdentity
            from docsrc.core.retention import identity_digest
            with db:
                db.execute("INSERT INTO suppressed_identities VALUES (?,?,?)",
                    ("reference",identity_digest(DocumentIdentity("tweet_status","42")),"deleted"))
            self.assertFalse(capture_lookup(lib,LOCAL_OWNER,"reference",url)["seen"])

    def test_equivalent_tweet_after_set_aside_eviction_reuses_audit_without_restoring_old_decision(self):
        from test_staging import command,packet
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",
                return_value=result(assessment(relevance="irrelevant"))) as infer:
            lib=Library(i,db);self.configured(lib,daily_requests=1)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1048576)
            scheduler=self._repeat_twitter_post(lib)
            original=db.execute("SELECT actor,request_id FROM admission_decisions").fetchone()
            inbox=stage.stage(LOCAL_OWNER,command("inbox",packet("inbox")))
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],1)
            self.assertIsNone(db.execute("SELECT rationale FROM admission_decisions").fetchone()[0])

            # Leave room for the new revision to produce its own Set aside receipt.
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=2,max_bytes=1048576)
            poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(poll["error_code"],poll["last_poll_error"])
            self.assertFalse(poll["pending_batch"])
            self.assertIsNotNone(poll["last_completed_end"])
            self.assertEqual(stage.show(LOCAL_OWNER,inbox.candidate_id)["state"],"inbox")
            infer.assert_called_once()
            self.assertEqual(db.execute("SELECT count(*) FROM admission_runs").fetchone()[0],1)
            self.assertIsNone(db.execute("SELECT rationale FROM admission_decisions WHERE request_id=?",
                                        (original["request_id"],)).fetchone()[0])
            audit=classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now)["items"]
            self.assertEqual(len(audit),2)
            reused=next(item for item in audit if item.get("reused_from"))
            self.assertEqual(reused["reused_from"],{"actor":original["actor"],"request_id":original["request_id"]})
            self.assertEqual(reused["rationale"],assessment()["rationale"])

    def test_explicit_x_reclassification_bypasses_matching_retained_judgment(self):
        from docsrc.core.io_steps import run_inline
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",side_effect=[
                result(assessment(relevance="irrelevant")),result(assessment(relevance="irrelevant")),
                result(assessment(relevance="uncertain"))]) as infer:
            lib=Library(i,db)
            self.configured(lib)
            self._repeat_twitter_post(lib)
            stage=Staging(lib)
            for expected in ("filtered","staged"):
                [row]=stage.list(LOCAL_OWNER,state="filtered")["items"]
                candidate=row["candidate_id"]
                restored=stage.review(LOCAL_OWNER,ReviewCommand(
                    "restore-"+expected,candidate,row["revision"],"restore"))
                run=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                    [(candidate,restored.revision)],reclassify=True,selected=True))
                self.assertEqual(run["dispositions"],{expected:1})
            self.assertEqual(infer.call_count,3)
            [item]=stage.list(LOCAL_OWNER)["items"]
            self.assertEqual(item["classifications"][0]["effective"]["relevance"]["label"],"uncertain")

    def test_missing_audit_rationale_triggers_fresh_assessment(self):
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",side_effect=[
                result(assessment(relevance="irrelevant")),result(assessment(relevance="uncertain"))]) as infer:
            lib=Library(i,db);self.configured(lib)
            scheduler=self._repeat_twitter_post(lib)
            with db:
                db.execute("UPDATE admission_audit SET evidence=json_remove(evidence,'$.rationale')")
            poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(poll["error_code"],poll["last_poll_error"])
            self.assertEqual(poll["counts"]["staged"],1)
            self.assertEqual(infer.call_count,2)
            self.assertEqual(db.execute("SELECT count(DISTINCT run_id) FROM admission_decisions").fetchone()[0],2)

    def test_incomplete_retained_assessment_obeys_normal_inference_budget(self):
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",
                return_value=result(assessment(relevance="irrelevant"))) as infer:
            lib=Library(i,db);self.configured(lib,daily_requests=1)
            scheduler=self._repeat_twitter_post(lib)
            with db:
                db.execute("UPDATE admission_decisions SET proposed=json_remove(proposed,'$.archival_value')")
            poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
            self.assertIsNone(poll["error_code"],poll["last_poll_error"])
            self.assertFalse(poll["pending_batch"])
            infer.assert_called_once()
            candidate,=Staging(lib).list(LOCAL_OWNER)["items"]
            self.assertEqual(candidate["classifications"][0]["reason"],"daily_budget_exhausted")

    def test_admission_validation_failure_is_local_and_retries_the_retained_page(self):
        with open_installation(self.state) as (i,db):
            scheduler,item=self._full_twitter_batch(Library(i,db))
            with patch.object(classifier,"_model_source",side_effect=ValueError("private source text")):
                blocked=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertTrue(blocked["pending_batch"])
            error=blocked["last_poll_error"]
            self.assertEqual((error["phase"],error["code"]),("admission","admission_blocked"))
            self.assertIn("validation",error["detail"])
            self.assertIn("docsrc.core.admission_classifier.assess_steps:",error["failure_site"])
            latest,=scheduler.live_polls.view("reference",item["generation"])
            self.assertEqual(latest["detail"],error["detail"])
            self.assertNotIn("private source text",json.dumps([latest,blocked]))
        self.now+=timedelta(minutes=10)
        with open_installation(self.state) as (i,db),patch.object(classifier,"infer",
                return_value=result(assessment(0,relevance="irrelevant"),assessment(1,relevance="irrelevant"))):
            scheduler=Scheduler(Library(i,db),get=lambda *_:self.fail("unexpected refetch"),clock=self.clock)
            resumed=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertIsNone(resumed["error_code"],resumed["last_poll_error"])
            self.assertEqual(resumed["counts"]["filtered"],2)
            self.assertFalse(resumed["pending_batch"])

    def test_equivalent_backlog_revisions_reuse_retained_assessment_across_requests(self):
        from test_twitter_timeline import NOW,node,page
        from docsrc.core.io_steps import run_inline
        self.now=NOW
        first=node(42,text="Same meaningful focal statement.")
        alternate={**first,"lang":"und"}
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);config=self.configured(lib,daily_tokens=1024)
            scheduler=Scheduler(lib,get=lambda *_:page(first,alternate),clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            with patch.object(classifier,"infer") as infer:
                self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-twitter")["counts"]["staged"],2)
                infer.assert_not_called()
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"daily_tokens":1000000}))
            stage=Staging(lib)
            candidates=stage.list(LOCAL_OWNER)["items"]
            with patch.object(classifier,"infer",return_value=result(assessment(relevance="irrelevant"))) as infer:
                for item in candidates:
                    output=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                        [(item["candidate_id"],item["revision"])]))
                    self.assertEqual(output["classified"],1)
                    self.assertEqual(output["dispositions"],{"filtered":1})
                infer.assert_called_once()
            audit=classifier.audit(lib,LOCAL_OWNER,"reference")["items"]
            self.assertEqual(len(audit),2)
            self.assertTrue(all(item["same_post_decisions"]==2 for item in audit))
            reused=next(item for item in audit if item.get("reused_from"))
            original=next(item for item in audit if not item.get("reused_from"))
            self.assertEqual(reused["reused_from"],{"actor":original["actor"],"request_id":original["request_id"]})
            self.assertEqual(db.execute("SELECT count(*) FROM admission_runs").fetchone()[0],1)
            self.assertEqual(len(stage.list(LOCAL_OWNER,state="filtered")["items"]),2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_archival_correction_preserves_existing_delivery(self):
        from docsrc.core.admission_corrections import correct_steps
        from docsrc.core.io_steps import run_inline
        from docsrc.core.deletion import withdraw
        self.now=datetime.now(timezone.utc)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            subscriber=delivery.create_subscription(lib,LOCAL_OWNER,"reference","existing","from_now")["id"]
            scheduler=self.scheduler(lib,self.adapter(("saved",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment())):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            item=classifier.audit(lib,LOCAL_OWNER,"reference")["items"][0]
            self.assertEqual({o["action"] for o in item["correction_options"]},
                             {"withdraw_irrelevant","withdraw_ephemeral"})
            offer=delivery.pull(lib,subscriber)
            event=offer["event"]
            before=delivery.read_artifact(lib,subscriber,event["id"],offer["lease_id"],0)
            item=classifier.audit(lib,LOCAL_OWNER,"reference")["items"][0]
            self.assertEqual({o["action"] for o in item["correction_options"]},{"withdraw_irrelevant","withdraw_ephemeral"})
            self.assertEqual(next(o["pending"] for o in item["correction_options"] if o["action"]=="withdraw_irrelevant"),0)
            opt=next(o for o in item["correction_options"] if o["action"]=="withdraw_ephemeral")
            corrected=run_inline(correct_steps(lib,LOCAL_OWNER,"reference",item["actor"],
                item["request_id"],opt["action"],opt["binding"]))
            self.assertEqual(corrected["labels"],{"archival_value":"ephemeral"})
            self.assertEqual(lib.list(LOCAL_OWNER),[])
            with self.assertRaises(CoreError):
                lib.read_markdown(LOCAL_OWNER,event["source_id"])
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events WHERE kind='withdraw'").fetchone()[0],0)
            self.assertEqual(delivery.read_artifact(lib,subscriber,event["id"],offer["lease_id"],0),before)
            from uuid import uuid4
            delivery.acknowledge(lib,subscriber,event["id"],offer["lease_id"],uuid4().hex,
                                 event["event_digest"],event["manifest_digest"])
            later=delivery.create_subscription(lib,LOCAL_OWNER,"reference","later","current")["id"]
            self.assertIsNone(delivery.pull(lib,later)["event"])
            # A later explicit ordinary withdrawal still retracts the existing offer.
            withdraw(lib,LOCAL_OWNER,event["source_id"],event["version_id"])
            self.assertEqual(delivery.pull(lib,subscriber)["event"]["kind"],"withdraw")

    def test_explicit_corrections_change_disposition_and_feed_future_inference(self):
        from docsrc.core.admission_corrections import correct_steps
        from docsrc.core.io_steps import run_inline
        self.now=datetime.now(timezone.utc)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            delivery.create_subscription(lib,LOCAL_OWNER,"reference","consumer","from_now")
            scheduler=self.scheduler(lib,self.adapter(("saved","forwarded","filtered")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment(0),assessment(1,archival="ephemeral"),
                                                                  assessment(2,relevance="irrelevant"))):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            audit=classifier.audit(lib,LOCAL_OWNER,"reference")["items"]
            items={a["action"]:a for a in audit}
            def correct(item,action):
                opt=next(o for o in item["correction_options"] if o["action"]==action)
                return run_inline(correct_steps(lib,LOCAL_OWNER,"reference",item["actor"],
                                               item["request_id"],action,opt["binding"]))
            saved=items["saved"]
            with self.assertRaisesRegex(Conflict,"target changed"):
                run_inline(correct_steps(lib,LOCAL_OWNER,"reference",saved["actor"],saved["request_id"],
                                         "withdraw_irrelevant","0"*64))
            withdrawn=correct(saved,"withdraw_irrelevant")
            self.assertEqual(withdrawn["labels"],{"relevance":"irrelevant"})
            self.assertEqual(correct(saved,"withdraw_irrelevant"),withdrawn)
            self.assertEqual(db.execute("SELECT count(*) FROM documents WHERE visibility='withdrawn'").fetchone()[0],1)
            self.assertEqual(correct(items["forwarded"],"retract_irrelevant")["labels"],{"relevance":"irrelevant"})
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events WHERE kind='withdraw'").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries WHERE state='revoked'").fetchone()[0],2)
            self.assertEqual(correct(items["filtered"],"save")["labels"],{"relevance":"relevant","archival_value":"durable"})
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            audit=classifier.audit(lib,LOCAL_OWNER,"reference")["items"]
            self.assertTrue(all(a.get("correction") and not a["correction_options"] for a in audit))
            self.assertEqual({a["effective"]["relevance"]["label"] for a in audit},{"relevant","irrelevant"})
            self.now+=timedelta(minutes=10)
            again=self.scheduler(lib,self.adapter(("next-similar",)))
            with patch.object(classifier,"infer",return_value=result(assessment())) as infer:
                self.assertIsNone(again.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
                wire=infer.call_args.args[2]
                item=wire["items"][0]
                examples=wire["recent_manual_feedback"][item["feedback_key"]]
                self.assertTrue(examples)
                self.assertTrue(all(e["type"]=="explicit_correction" for e in examples))
                self.assertLessEqual(len(examples),4)

    def test_audit_delivery_outcomes_and_cancellation_preserve_acknowledgements(self):
        from docsrc.core.admission_corrections import correct_steps
        from docsrc.core.io_steps import run_inline
        from uuid import uuid4
        self.now=datetime.now(timezone.utc)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            subscriber=delivery.create_subscription(lib,LOCAL_OWNER,"reference","first","from_now")["id"]
            second=delivery.create_subscription(lib,LOCAL_OWNER,"reference","second","from_now")["id"]
            scheduler=self.scheduler(lib,self.adapter(("saved","forwarded","filtered")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment(0),assessment(1,archival="ephemeral"),
                                                                  assessment(2,relevance="irrelevant"))):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            def audit(outcome="all",**kwargs):
                return classifier.audit(lib,LOCAL_OWNER,"reference",outcome=outcome,**kwargs)
            def actions(outcome):
                return {a["action"] for a in audit(outcome)["items"]}
            self.assertEqual(actions("saved_only"),{"saved"})
            self.assertEqual(actions("pending"),{"saved","forwarded"})
            self.assertEqual(actions("rejected"),{"filtered"})
            self.assertEqual(actions("delivered_only"),set())
            for _ in range(2):
                offer=delivery.pull(lib,subscriber);event=offer["event"]
                delivery.acknowledge(lib,subscriber,event["id"],offer["lease_id"],uuid4().hex,
                                     event["event_digest"],event["manifest_digest"])
            self.assertEqual(actions("saved_only"),set())
            self.assertEqual(actions("saved_and_delivered"),{"saved"})
            self.assertEqual(actions("delivered_only"),{"forwarded"})
            self.assertEqual(actions("pending"),{"saved","forwarded"})
            self.assertEqual(audit("rejected",limit=1)["next_offset"],None)
            item=audit("saved_and_delivered")["items"][0]
            self.assertEqual(item["delivery"],{"delivered":1,"pending":1,"expired":0,"cancelled":0})
            opt=next(o for o in item["correction_options"] if o["action"]=="withdraw_irrelevant")
            self.assertEqual(opt["pending"],1)
            correction=run_inline(correct_steps(lib,LOCAL_OWNER,"reference",item["actor"],item["request_id"],opt["action"],opt["binding"]))
            self.assertEqual(correction["cancelled_pending"],1)
            self.assertEqual(audit("saved_and_delivered")["items"][0]["delivery"],
                             {"delivered":1,"pending":0,"expired":0,"cancelled":1})
            self.assertEqual(actions("pending"),{"forwarded"})
            offer=delivery.pull(lib,second);event=offer["event"]
            delivery.acknowledge(lib,second,event["id"],offer["lease_id"],uuid4().hex,
                                 event["event_digest"],event["manifest_digest"])
            forwarded=audit("delivered_only")["items"][0]
            self.assertEqual(forwarded["delivery"]["delivered"],2)
            self.assertNotIn("retract_irrelevant",{o["action"] for o in forwarded["correction_options"]})
            self.assertIn("feedback_irrelevant",{o["action"] for o in forwarded["correction_options"]})
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events WHERE kind='withdraw'").fetchone()[0],0)

    def test_audit_archival_review_resolves_on_manual_disposition(self):
        from docsrc.core.io_steps import run_inline
        self.now=datetime.now(timezone.utc)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            scheduler=self.scheduler(lib,self.adapter(("archive-after-review","discard-after-review")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            partials=[assessment(0),assessment(1)]
            for partial in partials:partial["archival_value"]={"label":"durable","confidence":.2}
            with patch.object(classifier,"infer",return_value=result(*partials)):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            def audit():return classifier.audit(lib,LOCAL_OWNER,"reference",outcome="archival_review")["items"]
            items=audit()
            self.assertEqual(len(items),2)
            self.assertTrue(all(not item["archival_review_resolved"] for item in items))
            for item in items:
                self.assertEqual(item["proposed"]["archival_value"],{"label":"durable","confidence":.2})
                self.assertEqual(item["effective"]["archival_value"],{"label":"uncertain","confidence":.2})
            for index,item in enumerate(items):
                row=db.execute("""SELECT c.id,c.revision FROM stage_requests r
                    JOIN stage_candidates c ON (c.collection,c.id)=(r.collection,r.candidate_id)
                    WHERE r.collection='reference' AND r.actor=? AND r.id=?""",(item["actor"],item["request_id"])).fetchone()
                if index==0:
                    run_inline(transient.review_steps(lib,LOCAL_OWNER,"reference",row["id"],row["revision"],
                        "manual-save-after-review",disposition="archive_only"))
                else:
                    Staging(lib).review(LOCAL_OWNER,ReviewCommand("manual-discard-after-review",row["id"],row["revision"],"discard"))
            self.assertTrue(all(item["archival_review_resolved"] for item in audit()))
            corrections={item["correction"]["action"]:item["correction"] for item in audit()}
            self.assertEqual(corrections["save"]["labels"],{"relevance":"relevant","archival_value":"durable"})
            self.assertEqual(corrections["dont_archive"]["labels"],{"archival_value":"ephemeral"})

    def test_close_automatic_archival_review_never_readmits_or_reforwards(self):
        self.now=datetime.now(timezone.utc)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            subscriber=delivery.create_subscription(lib,LOCAL_OWNER,"reference","consumer","from_now")["id"]
            scheduler=self.scheduler(lib,self.adapter(("review",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            partial=assessment()
            partial["archival_value"]={"label":"durable","confidence":.2}
            with patch.object(classifier,"infer",return_value=result(partial)):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            stage=Staging(lib)
            candidate=stage.list(LOCAL_OWNER)["items"][0]
            self.assertTrue(candidate["forwarding_approved"])
            self.assertTrue(candidate["archival_review_requested"])
            pending={"delivered":0,"pending":1,"expired":0,"cancelled":0}
            self.assertEqual(candidate["delivery"],pending)
            self.assertEqual(classifier.audit(lib,LOCAL_OWNER,"reference")["items"][0]["delivery"],pending)
            self.assertEqual(stage.list(LOCAL_OWNER)["unclassified_total"],0)
            offer=delivery.pull(lib,subscriber);event=offer["event"]
            from uuid import uuid4
            delivery.acknowledge(lib,subscriber,event["id"],offer["lease_id"],uuid4().hex,
                                 event["event_digest"],event["manifest_digest"])
            delivered={"delivered":1,"pending":0,"expired":0,"cancelled":0}
            self.assertEqual(stage.list(LOCAL_OWNER)["items"][0]["delivery"],delivered)
            self.assertEqual(stage.show(LOCAL_OWNER,candidate["candidate_id"])["delivery"],delivered)
            self.assertEqual(classifier.audit(lib,LOCAL_OWNER,"reference")["items"][0]["delivery"],delivered)
            offers=[tuple(r) for r in db.execute("SELECT * FROM consumer_deliveries")]
            events=[tuple(r) for r in db.execute("SELECT * FROM delivery_events")]
            with self.assertRaisesRegex(Conflict,"previously forwarded"):
                transient.review(lib,LOCAL_OWNER,"reference",candidate["candidate_id"],candidate["revision"],
                    "invalid-label-change",labels={"relevance":"irrelevant"})
            with patch.object(transient,"_admit_packets",side_effect=AssertionError("must not readmit already approved post")):
                receipt=transient.review(lib,LOCAL_OWNER,"reference",candidate["candidate_id"],candidate["revision"],"close-archive-review")
                self.assertTrue(receipt["already_approved"])
                self.assertTrue(receipt["resolved"])
                self.assertEqual(receipt,transient.review(lib,LOCAL_OWNER,"reference",candidate["candidate_id"],
                    candidate["revision"],"close-archive-review"))
            closed=stage.show(LOCAL_OWNER,candidate["candidate_id"])
            self.assertEqual(closed["state"],"forwarded")
            self.assertEqual(closed["delivery"],delivered)
            self.assertTrue(closed["archival_review_resolved"])
            self.assertEqual(stage.list(LOCAL_OWNER)["items"],[])
            self.assertEqual(lib.list(LOCAL_OWNER),[])
            self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM consumer_deliveries")],offers)
            self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM delivery_events")],events)
            audited=classifier.audit(lib,LOCAL_OWNER,"reference")["items"][0]
            self.assertTrue(audited["archival_review_resolved"])
            self.assertEqual(audited["correction"]["labels"],{"archival_value":"ephemeral"})

    def test_saved_and_delivered_corrections_have_distinct_feedback(self):
        from uuid import uuid4
        from docsrc.core.admission_corrections import correct_steps
        from docsrc.core.io_steps import run_inline
        self.now=datetime.now(timezone.utc)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            subscriber=delivery.create_subscription(lib,LOCAL_OWNER,"reference","consumer","from_now")["id"]
            scheduler=self.scheduler(lib,self.adapter(("saved",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment())):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            item=classifier.audit(lib,LOCAL_OWNER,"reference")["items"][0]
            prior=next(o for o in item["correction_options"] if o["action"]=="withdraw_irrelevant")
            offer=delivery.pull(lib,subscriber);event=offer["event"]
            delivery.acknowledge(lib,subscriber,event["id"],offer["lease_id"],uuid4().hex,
                                 event["event_digest"],event["manifest_digest"])
            item=classifier.audit(lib,LOCAL_OWNER,"reference")["items"][0]
            self.assertEqual(item["delivery"]["delivered"],1)
            self.assertEqual({o["action"] for o in item["correction_options"]},{"withdraw_irrelevant","withdraw_ephemeral"})
            self.assertEqual(next(o["pending"] for o in item["correction_options"] if o["action"]=="withdraw_irrelevant"),0)
            with self.assertRaisesRegex(Conflict,"target changed"):
                run_inline(correct_steps(lib,LOCAL_OWNER,"reference",item["actor"],item["request_id"],
                    prior["action"],prior["binding"]))
            opt=next(o for o in item["correction_options"] if o["action"]=="withdraw_irrelevant")
            correction=run_inline(correct_steps(lib,LOCAL_OWNER,"reference",item["actor"],item["request_id"],opt["action"],opt["binding"]))
            self.assertEqual(correction["labels"],{"relevance":"irrelevant"})
            self.assertEqual(classifier.audit(lib,LOCAL_OWNER,"reference")["items"][0]["delivery"]["delivered"],1)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)

    def test_discarded_uncertain_review_is_weak_feedback_not_an_automatic_label(self):
        from test_twitter_timeline import node,page
        self.now=datetime.now(timezone.utc)
        focal=node(42,date=self.now-timedelta(minutes=1),text="Synthetic ambiguous economic observation.")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);config=self.configured(lib)
            scheduler=Scheduler(lib,get=lambda *_:page(focal),clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            with patch.object(classifier,"infer",return_value=result(assessment(confidence=.1))):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-twitter")["error_code"])
            stage=Staging(lib);item=stage.list(LOCAL_OWNER)["items"][0]
            decision=db.execute("SELECT actor,author_key FROM admission_decisions").fetchone()
            def feedback(cfg=config,author=decision["author_key"]):
                return classifier._recent_feedback(db,"reference",decision["actor"],author,cfg,self.now+timedelta(seconds=1))
            self.assertEqual(feedback(),[])
            stage.review(LOCAL_OWNER,ReviewCommand("human-reject",item["candidate_id"],item["revision"],"discard"))
            self.assertEqual(feedback(),[{"type":"manual_discard","labels":{},"excerpt":focal["text"]}])
            audit=classifier.audit(lib,LOCAL_OWNER,"reference",outcome="corrected")["items"]
            self.assertEqual(len(audit),1)
            self.assertEqual(audit[0]["correction"]["action"],"discard")
            self.assertEqual(audit[0]["correction"]["utility"],"negative")
            self.assertTrue(audit[0]["classified"])
            self.assertEqual(audit[0]["effective"]["relevance"]["label"],"uncertain")
            self.assertEqual(feedback(config.model_copy(update={"use_recent_feedback":False})),[])
            self.assertEqual(feedback(author="another-author"),[])

    def test_audit_owner_http_and_cli(self):
        from email.message import Message
        from types import SimpleNamespace
        from docsrc.server.auth import Credentials,Sessions,AuthorizationError
        from docsrc.server.http import Handler
        from docsrc.core.io_steps import run_inline
        self.now=datetime.now(timezone.utc)
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment())):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            credentials=Credentials(db)
            sessions=Sessions(credentials,trusted=True)
            token,session=sessions.start(credentials.trusted_owner())
            app=SimpleNamespace(library=lib,credentials=credentials,sessions=sessions,authentication="trusted")
            def request(headers,body=None):
                h=object.__new__(Handler)
                h.server=SimpleNamespace(app=app,authorities={"127.0.0.1:8765"})
                h.command="POST" if body is not None else "GET"
                h.path="/api/v2/collections/reference/staging/classifier-audit"+("/correct" if body is not None else "?days=1&limit=25&offset=0&query=&author=&kind=&outcome=all&sort=relevance_desc")
                if body is not None:h._buffered_body=json.dumps(body).encode()
                h.headers=Message()
                for key,value in {"Host":"127.0.0.1:8765",**headers}.items():
                    h.headers[key]=value
                response=[]
                h._json=lambda status,value:response.append((status,value))
                run_inline(h._route())
                return response[0]
            with self.assertRaises(AuthorizationError):
                request({"X-Docsrc-Client":"1"})
            code,data=request({"Cookie":"docsrc_session="+token})
            self.assertEqual(code,200)
            self.assertEqual(data["items"][0]["action"],"saved")
            self.assertTrue(data["items"][0]["preview_nodes"])
            item=data["items"][0]
            self.assertEqual({o["action"] for o in item["correction_options"]},{"withdraw_irrelevant","withdraw_ephemeral"})
            self.assertEqual(next(o["pending"] for o in item["correction_options"] if o["action"]=="withdraw_irrelevant"),0)
            option=next(o for o in item["correction_options"] if o["action"]=="withdraw_ephemeral")
            body={"actor":item["actor"],"request_id":item["request_id"],"action":option["action"],"binding":option["binding"]}
            with self.assertRaises(AuthorizationError):
                request({"X-Docsrc-Client":"1"},body)
            code,feedback=request({"Cookie":"docsrc_session="+token,"Origin":"http://127.0.0.1:8765",
                "X-CSRF-Token":session.csrf},body)
            self.assertEqual(code,200)
            self.assertEqual(feedback["action"],"withdraw_ephemeral")
        out=io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--installation",str(self.state),"connectors","classifier-audit","--days","1"]),0)
        self.assertEqual(json.loads(out.getvalue())["items"][0]["action"],"saved")
        self.assertEqual(json.loads(out.getvalue())["items"][0]["correction"]["action"],"withdraw_ephemeral")

    def test_audit_reduced_retention_and_identity_redaction(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.now=datetime.now(timezone.utc)
            config=self.configured(lib)
            scheduler=self.scheduler(lib,self.adapter(("save","reject")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment(0),assessment(1,relevance="irrelevant"))):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            self.assertEqual(len(classifier.audit(lib,LOCAL_OWNER,"reference")["items"]),2)
            row=db.execute("SELECT identity_digests FROM admission_audit WHERE action='saved'").fetchone()
            with db:
                db.execute("INSERT INTO suppressed_identities VALUES ('reference',?,'deleted')",
                    (json.loads(row[0])[0],))
                db.execute("UPDATE admission_audit SET assessed_at=?,acted_at=?",
                    ((self.now-timedelta(days=3)).isoformat(),)*2)
            self.assertEqual(len(classifier.audit(lib,LOCAL_OWNER,"reference")["items"]),1)
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"audit_retention_days":1}))
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_decisions").fetchone()[0],2)

    def test_private_example_suggestions_and_default_expiry(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            scheduler=self.scheduler(lib,self.adapter(("reject","keep","uncertain")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(
                    assessment(0,relevance="irrelevant"),assessment(1,relevance="irrelevant"),
                    assessment(2,confidence=.1))):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-fixture")["error_code"])
            staging=Staging(lib)
            self.assertEqual(transient.retention(db,"reference")["recovery_seconds"],14*86400)
            def examples(author="fixture-author"):
                return staging.rubric_examples(LOCAL_OWNER,"reference",kind="fixture",author_key=author)
            items=examples()
            self.assertEqual(len(items),3)
            self.assertEqual(examples("other-author"),[])
            self.assertEqual(staging.rubric_examples(LOCAL_OWNER,"reference",kind="rss",author_key="fixture-author"),[])
            self.assertEqual({e["classification"] for e in items},{"irrelevant","uncertain"})
            self.assertEqual(len(classifier.settings(db,"reference")[1].defaults.classifier.negative_examples),0)
            with self.assertRaisesRegex(CoreError,"owner access"):
                staging.rubric_examples(Actor("reviewer",frozenset({"reference"}),can_review=True),
                    "reference",kind="fixture",author_key="fixture-author")
            keep=next(e for e in items if "keep" in e["excerpt"])
            candidate=staging.show(LOCAL_OWNER,keep["candidate_id"])
            staging.review(LOCAL_OWNER,ReviewCommand("keep-for-review",candidate["candidate_id"],candidate["revision"],"restore"))
            now=datetime.now(timezone.utc)
            transient.maintain(lib,"reference",now=now+timedelta(days=13))
            self.assertEqual(len(examples()),3)
            transient.maintain(lib,"reference",now=now+timedelta(days=15))
            self.assertEqual([e["candidate_id"] for e in examples()],[keep["candidate_id"]])
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)

    def test_real_connector_evidence_suggested_without_acquisition(self):
        from test_connectors import FEED
        from test_twitter_timeline import NOW, node, page
        self.now=NOW
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib)
            scheduler=Scheduler(lib,get=lambda *_:FEED,clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",initial_mode="available",
                settings={"endpoint":"https://example.org/feed","acquisition":"fetch_link"}))
            with patch.object(classifier,"infer",return_value=result(assessment(0,relevance="irrelevant"))):
                self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-rss")["error_code"])
            staging=Staging(lib)
            binding=[{"generation":db.execute("SELECT generation FROM connector_instances").fetchone()[0],
                      "kind":"rss","author_key":"a","source_key":"https://example.org/feed"}]
            rejected=staging.list(LOCAL_OWNER,state="filtered")["items"][0]
            self.assertEqual(rejected["preference_sources"],binding)
            self.assertEqual(classifier.audit(lib,LOCAL_OWNER,"reference",now=self.now)["items"][0]["preference_sources"],binding)
            rss=staging.author_examples(LOCAL_OWNER,"reference",kind="rss",author=" A ")
            self.assertEqual([e["excerpt"] for e in rss],["First excerpt"])
            self.assertEqual(staging.author_examples(LOCAL_OWNER,"reference",kind="rss",author="B"),[])
            scheduler.get=lambda *_:page(node(123))
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            with patch.object(classifier,"infer",return_value=result(assessment(0,relevance="irrelevant"))):
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"],poll)
            tweets=staging.author_examples(LOCAL_OWNER,"reference",kind="twitter",author="https://twitter.com/Fixture")
            self.assertEqual([e["excerpt"] for e in tweets],["Synthetic post 123"])
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)
        out=io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--installation",str(self.state),"review","examples","--kind","twitter",
                "--author","https://x.com/fixture"]),0)
        self.assertEqual(json.loads(out.getvalue())["items"],tweets)

    def test_rejected_example_picker_includes_manual_discard_and_automatic_rejection_until_expiry(self):
        from test_twitter_timeline import NOW,node,page
        self.now=NOW
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib)
            focal=node(42,text="Synthetic off-topic market joke.")
            short=node(43,text="lol")
            short2=node(44,text="haha")
            scheduler=Scheduler(lib,get=lambda *_:page(focal,short,short2),clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/fixture","media":"none"}]}))
            def judge(_model,_system,wire,*args,**kwargs):
                return result(*(assessment(item["slot"],relevance="irrelevant" if item["source"]["text"]==focal["text"] else "uncertain")
                                for item in wire["items"]))
            with patch.object(classifier,"infer",side_effect=judge):
                poll=scheduler.poll(LOCAL_OWNER,"reference-twitter")
                self.assertIsNone(poll["error_code"],poll)
            stage=Staging(lib)
            args={"kind":"twitter","author":"https://x.com/fixture","state":"rejected"}
            self.assertEqual([e["excerpt"] for e in stage.example_page(LOCAL_OWNER,"reference",**args)["items"]],[focal["text"]])
            for candidate in stage.list(LOCAL_OWNER)["items"]:
                receipt=stage.review(LOCAL_OWNER,ReviewCommand("reject-"+candidate["candidate_id"],candidate["candidate_id"],candidate["revision"],"discard"))
                self.assertEqual(receipt.status,"discarded")
                self.assertEqual(db.execute("SELECT count(*) FROM stage_payloads WHERE candidate_id=?",(candidate["candidate_id"],)).fetchone()[0],0)
            examples=stage.example_page(LOCAL_OWNER,"reference",**args)["items"]
            self.assertEqual({e["excerpt"] for e in examples},{focal["text"],short["text"],short2["text"]})
            self.assertTrue(all(e["state"]=="rejected" and e["format"]=="text" for e in examples))
            self.assertEqual(stage.example_page(LOCAL_OWNER,"reference",kind="twitter",author="https://x.com/other",state="rejected")["items"],[])
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)
            from docsrc.core.checkpoint import create
            with self.assertRaisesRegex(Conflict,"private rejected examples"):
                create(lib)
            # An explicit library deletion must also remove an operational
            # excerpt of that same source, rather than preserve its text.
            from docsrc.acquisition.tweet import tweet
            from docsrc.core.models import Artifact
            from docsrc.core.deletion import plan_delete,delete
            record=Artifact("tweet_record","timeline-content.json","application/json",json.dumps(short).encode())
            packet=tweet(short["url"],record=record,include_thread=False,media_mode="none")
            saved=lib.save(LOCAL_OWNER,IntakeRequest("archive-short","reference",AdmissionPolicy.AUTO_SAVE,packet))
            plan=plan_delete(lib,LOCAL_OWNER,saved.document_id)
            self.assertEqual(len(plan["rejected_examples"]),1)
            delete(lib,LOCAL_OWNER,saved.document_id,plan["digest"])
            self.assertEqual({e["excerpt"] for e in stage.example_page(LOCAL_OWNER,"reference",**args)["items"]},{focal["text"],short2["text"]})
            transient.maintain(lib,"reference",now=datetime.now(timezone.utc)+timedelta(days=15))
            self.assertEqual(stage.example_page(LOCAL_OWNER,"reference",**args)["items"],[])
            self.assertEqual(db.execute("SELECT count(*) FROM stage_rejected_examples").fetchone()[0],0)

    def test_saved_author_examples_with_scope_search_and_pagination(self):
        from test_twitter_timeline import node
        from docsrc.acquisition.tweet import tweet
        from docsrc.core.models import Artifact
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);staging=Staging(lib)
            for sid,author in [(100+idx,"fixture") for idx in range(25)]+[(200,"other")]:
                focal=node(sid,author=author)
                record=Artifact("tweet_record","timeline-content.json","application/json",json.dumps(focal).encode())
                packet=tweet(focal["url"],record=record,include_thread=False,media_mode="none")
                lib.save(LOCAL_OWNER,IntakeRequest("archive-"+str(sid),"reference",AdmissionPolicy.AUTO_SAVE,packet))
            args={"kind":"twitter","author":"https://x.com/fixture","state":"saved"}
            first=staging.example_page(LOCAL_OWNER,"reference",**args)
            second=staging.example_page(LOCAL_OWNER,"reference",offset=first["next_offset"],**args)
            self.assertEqual(len(first["items"]),24)
            self.assertEqual(len(second["items"]),1)
            self.assertIsNone(second["next_offset"])
            self.assertEqual(len({e["document_id"] for e in first["items"]+second["items"]}),25)
            self.assertEqual(len(staging.example_page(LOCAL_OWNER,"reference",query="Synthetic post 122",**args)["items"]),1)
            self.assertEqual(staging.example_page(LOCAL_OWNER,"reference",query="Synthetic post 200",**args)["items"],[])

    def test_saved_rss_author_example(self):
        from test_connectors import FEED
        with open_installation(self.state) as (i,db):
            lib=Library(i,db);self.configured(lib,archive="all")
            scheduler=Scheduler(lib,get=lambda *_:FEED,clock=self.clock)
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",initial_mode="available",
                settings={"endpoint":"https://example.org/feed","acquisition":"provider_record"}))
            self.assertIsNone(scheduler.poll(LOCAL_OWNER,"reference-rss")["error_code"])
            staging=Staging(lib)
            args={"kind":"rss","state":"saved"}
            self.assertTrue(any("First excerpt" in e["excerpt"] for e in staging.example_page(LOCAL_OWNER,"reference",author=" A ",**args)["items"]))
            self.assertEqual(staging.example_page(LOCAL_OWNER,"reference",author="nonexistent",**args)["items"],[])

    def test_archive_all_skips_inference_and_retains_forwarding(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib,archive="all")
            for name,filter in (("all","all_admitted"),("relevant","relevant"),("timely","time_sensitive")):
                delivery.create_subscription(lib,LOCAL_OWNER,"reference",name,"from_now",filter=filter)
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer") as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                infer.assert_not_called()
            self.assertIsNone(poll["error_code"],poll)
            self.assertEqual(poll["counts"],{"replayed":0,"saved":1})
            self.assertEqual(db.execute("SELECT name FROM consumer_subscriptions s JOIN consumer_deliveries d ON d.subscription_id=s.id").fetchall()[0][0],"all")
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT reason FROM admission_decisions").fetchone()[0],"archive_all_bypasses_classifier")
            self.assertEqual(db.execute("SELECT count(*) FROM admission_runs").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0],0)

    def test_completed_reservations_release_unused_budget(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib,batch_size=1,daily_tokens=30000)
            scheduler=self.scheduler(lib,self.adapter(("one","two","three","four","five")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment())) as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                self.assertIsNone(poll["error_code"],poll)
                self.assertEqual(infer.call_count,5)
            usage=classifier._usage(db,"reference",self.clock())
            self.assertEqual(usage["budget_tokens"],1000)
            self.assertGreater(usage["reserved_tokens"],30000)
            with db:
                db.execute("UPDATE admission_runs SET state='uncertain',input_tokens=NULL,output_tokens=NULL WHERE id=(SELECT id FROM admission_runs LIMIT 1)")
            usage=classifier._usage(db,"reference",self.clock())
            held=db.execute("SELECT reserved_tokens FROM admission_runs WHERE state='uncertain'").fetchone()[0]
            self.assertEqual(usage["budget_tokens"],800+held)

    def test_invalid_response_and_budget_recover_as_review(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib,batch_size=1,daily_requests=1)
            scheduler=self.scheduler(lib,self.adapter(("one","two")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",return_value=result(assessment(1))) as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                self.assertIsNone(poll["error_code"],poll)
                self.assertEqual(poll["counts"],{"replayed":0,"staged":2})
                infer.assert_called_once()
            reasons={r[0] for r in db.execute("SELECT reason FROM admission_decisions")}
            self.assertEqual(reasons,{"invalid_classifier_slots","daily_budget_exhausted"})
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0],0)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)

    def test_classifier_validation_errors_are_specific_without_retaining_response(self):
        row=assessment()
        private_marker="PRIVATE-INVALID-RESPONSE-MARKER"
        cases=[
            ("invalid_classifier_slots",result(assessment(1))),
            ("invalid_classifier_dimensions",result({k:v for k,v in row.items() if k!="archival_value"})),
            ("invalid_classifier_horizon",result({**row,"time_sensitivity":{"label":"not_time_sensitive","confidence":.99,"horizon":"days"}})),
            ("invalid_classifier_confidence",result(assessment(confidence=1.1))),
            ("classifier_rationale_too_long",result({**row,"rationale":private_marker*100})),
            ("invalid_classifier_fields",result({**row,"extra":private_marker})),
            ("provider_invalid_usage",Inference({"results":[row]},-1,100,None)),
            ("provider_input_budget",Inference({"results":[row]},32769,100,None)),
            ("provider_output_budget",Inference({"results":[row]},100,4097,None)),
        ]
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib,batch_size=1)
            scheduler=self.scheduler(lib,self.adapter(tuple(str(n) for n in range(len(cases)))))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer",side_effect=[response for _,response in cases]) as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                self.assertIsNone(poll["error_code"],poll)
                self.assertEqual(poll["counts"],{"replayed":0,"staged":len(cases)})
                self.assertEqual(infer.call_count,len(cases))
            rows=db.execute("SELECT reason,proposed,rationale FROM admission_decisions").fetchall()
            self.assertEqual({r["reason"] for r in rows},{code for code,_ in cases})
            self.assertTrue(all(r["proposed"] is None and r["rationale"] is None for r in rows))
            runs=db.execute("SELECT state,error_code,input_tokens,output_tokens FROM admission_runs").fetchall()
            self.assertEqual({r["error_code"] for r in runs},{code for code,_ in cases})
            self.assertTrue(all(r["state"]=="failed" for r in runs))
            self.assertEqual(next(r["input_tokens"] for r in runs if r["error_code"]=="provider_input_budget"),32769)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_audit").fetchone()[0],0)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)
            self.assertEqual(len(classifier.unclassified_candidates(db,"reference")),len(cases))
            # An explicit retry settles a retained candidate with the corrected
            # response; the original failed judgment/usage remains immutable.
            from docsrc.core.io_steps import run_inline
            item=Staging(lib).list(LOCAL_OWNER)["items"][0]
            old_decisions=[tuple(r) for r in db.execute("SELECT * FROM admission_decisions ORDER BY request_id")]
            retry=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                [(item["candidate_id"],item["revision"])],provider=lambda *_a,**_k:result(assessment())))
            self.assertEqual(retry["classified"],1)
            self.assertEqual(len(classifier.unclassified_candidates(db,"reference")),len(cases)-1)
            self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM admission_decisions WHERE actor LIKE 'connector-%' ORDER BY request_id")],old_decisions)

    def test_explicit_staging_retry_uses_budgets_and_service_io_lane(self):
        import time
        from email.message import Message
        from threading import Event
        from types import SimpleNamespace
        from uuid import uuid4
        from docsrc.core.collections import create_named_collection
        from docsrc.server.http import Handler
        from docsrc.server.inbox_classification import InboxClassifications
        from docsrc.server.runtime import WriterDispatch
        from docsrc.core.io_steps import run_inline
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,daily_tokens=1024)
            scheduler=self.scheduler(lib,self.adapter(("one","two","three","four","five")))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer") as infer:
                self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["counts"]["staged"],5)
                infer.assert_not_called()
            original=[tuple(row) for row in db.execute("SELECT * FROM admission_decisions ORDER BY request_id")]
            stage=Staging(lib)
            candidates=stage.list(LOCAL_OWNER)["items"]
            self.assertEqual(stage.list(LOCAL_OWNER,limit=1)["unclassified_total"],5)
            selection=stage.list(LOCAL_OWNER,selection=True)
            self.assertEqual(selection["unclassified_total"],5)
            self.assertTrue(all(item["unclassified"] for item in selection["items"]))
            self.assertEqual(stage.list(LOCAL_OWNER,query="no matching fixture")["unclassified_total"],0)
            items=[(item["candidate_id"],item["revision"]) for item in candidates]
            classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={
                "daily_tokens":1000000000,"daily_requests":100000,"max_input_tokens":1048576,
                "max_output_tokens":65536,"batch_size":4}))
            self.assertEqual(classifier.status(lib,LOCAL_OWNER,"reference")["config"]["daily_tokens"],1000000000)
            jobs=InboxClassifications(lib)
            handler=object.__new__(Handler)
            handler.command="POST";handler.path="/api/v2/collections/reference/staging/classification"
            handler.headers=Message();handler.headers["Host"]="127.0.0.1:8080"
            handler.server=SimpleNamespace(authorities={"127.0.0.1:8080"},app=SimpleNamespace(library=lib,inbox_classifications=jobs))
            handler._auth=lambda:SimpleNamespace(actor=LOCAL_OWNER,role="owner")
            request_id=str(uuid4())
            handler._body=lambda *args:json.dumps({"request_id":request_id}).encode()
            replies=[]
            handler._json=lambda code,data:replies.append((code,data))
            self.assertFalse(handler._network_mutation())
            run_inline(handler._route())
            self.assertEqual(replies[0][0],202)
            self.assertEqual(replies[0][1]["run"]["total"],5)
            self.assertEqual(jobs.start(LOCAL_OWNER,"reference",request_id,reclassify=False,exclude=set(),filters={}),replies[0][1]["run"])
            other=create_named_collection(db,"Parallel fixture",library=i.library)
            other_owner=replace(LOCAL_OWNER,collections=frozenset({other}))
            classifier.configure(lib,other_owner,other,0,config)
            release=Event()
            def first_batch():
                if not release.wait(3):raise RuntimeError("fixture inference did not release")
                return result(assessment(0),assessment(1,relevance="irrelevant"),
                    assessment(2,archival="ephemeral"),assessment(3,confidence=.1))
            last_batch=result({**assessment(0),"archival_value":{"label":"durable","confidence":.1}})
            dispatch=WriterDispatch(db)
            try:
                def finish_batch(future):
                    deadline=time.monotonic()+5
                    while not future.done() and time.monotonic()<deadline:
                        if not dispatch.run_one():time.sleep(.01)
                    self.assertTrue(future.done())
                    future.result()
                with patch.object(classifier,"infer",side_effect=lambda *_a,**_kw:first_batch()) as provider:
                    future=dispatch.submit(jobs.tick,network=True,lane="classification")
                    self.assertTrue(dispatch.run_one())
                    self.assertFalse(future.done())
                    self.assertEqual(jobs.status(LOCAL_OWNER,"reference")["active"],[candidate for candidate,_ in items[:4]])
                    self.assertIsNone(jobs.status(other_owner,other))
                    self.assertEqual(jobs.start(other_owner,other,str(uuid4()),reclassify=False,
                        exclude=set(),filters={})["phase"],"completed")
                    self.assertEqual(jobs.control(LOCAL_OWNER,"reference",request_id,"pause")["phase"],"pausing")
                    release.set()
                    finish_batch(future)
                    provider.assert_called_once()
                paused=jobs.status(LOCAL_OWNER,"reference")
                self.assertEqual((paused["id"],paused["phase"],paused["processed"],paused["active"]),
                                 (request_id,"paused",4,[]))
                self.assertEqual(jobs.results(lib,LOCAL_OWNER,"reference",request_id)["total"],4)
                self.assertEqual(jobs.history(lib,LOCAL_OWNER,"reference")[0]["phase"],"paused")
                restarted=InboxClassifications(lib)
                [partial]=restarted.history(lib,LOCAL_OWNER,"reference")
                self.assertEqual((partial["phase"],partial["processed"]),("interrupted",4))
                self.assertFalse(restarted.has_work())
                self.assertFalse(jobs.has_work())
                self.assertEqual(jobs.control(LOCAL_OWNER,"reference",request_id,"resume")["phase"],"running")
                with patch.object(classifier,"infer",return_value=last_batch) as provider:
                    finish_batch(dispatch.submit(jobs.tick,network=True,lane="classification"))
                    provider.assert_called_once()
                finished=jobs.status(LOCAL_OWNER,"reference")
                self.assertEqual((finished["phase"],finished["classified"]),("completed",5))
                self.assertEqual(finished["dispositions"],{"promoted":1,"filtered":1,"transient":1,"forwarded_review":1,"staged":1})
            finally:
                release.set()
                dispatch.close()
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM admission_decisions WHERE actor LIKE 'connector-%' ORDER BY request_id")],original)
            from docsrc.core.status import navigation_counts
            inbox=stage.list(LOCAL_OWNER)
            current=inbox["items"]
            self.assertEqual(len(current),2)
            self.assertEqual(inbox["total"],2)
            self.assertEqual(inbox["unclassified_total"],0)
            self.assertEqual(stage.list(LOCAL_OWNER,selection=True)["unclassified_total"],0)
            self.assertEqual(navigation_counts(lib,LOCAL_OWNER),{"staging":2,"library":1})
            pending=[current[0]["candidate_id"],current[0]["candidate_id"],
                     stage.list(LOCAL_OWNER,state="filtered")["items"][0]["candidate_id"],
                     stage.list(LOCAL_OWNER,state="forwarded")["items"][0]["candidate_id"],"f"*32]
            self.assertEqual(navigation_counts(lib,LOCAL_OWNER,pending_discards=pending),
                             {"staging":2,"library":1,"pending_inbox":[current[0]["candidate_id"]]})
            # Exercise the real read-only HTTP dispatcher without binding a socket.
            from docsrc.server.http import snapshot_route
            from docsrc.core.installation import open_read_snapshot
            with open_read_snapshot(self.state) as (reader,read_db):
                read=Library(reader,read_db)
                handler.command="GET"
                handler._snapshot_app=SimpleNamespace(library=read,inbox_classifications=jobs)
                def results_page(query=""):
                    handler.path="/api/v2/collections/reference/staging/classification/results?run_id="+request_id+query
                    self.assertTrue(snapshot_route(handler.command,handler.path))
                    run_inline(handler._route())
                    return replies[-1][1]
                first=results_page("&limit=2")
                self.assertEqual((first["total"],first["next_offset"]),(5,2))
                rows=first["items"]+results_page("&offset=2")["items"]
                self.assertEqual([r["action"] for r in rows],["promoted","filtered","transient","staged","forwarded_review"])
                self.assertTrue(all(r["current"]["rationale"] and r["preview_nodes"] for r in rows))
                self.assertEqual(results_page("&action=transient")["items"],[rows[2]])
                with self.assertRaises(ValueError):
                    results_page("&limit=101")
                with self.assertRaises(ValueError):
                    results_page("&action=unknown")
                with self.assertRaises(Conflict):
                    jobs.results(read,other_owner,other,request_id)
                self.assertEqual(jobs.history(read,other_owner,other),[])
                from docsrc.server.auth import AuthorizationError
                with self.assertRaises(AuthorizationError):
                    jobs.history(read,replace(LOCAL_OWNER,can_manage_identity=False),"reference")
                with self.assertRaises(AuthorizationError):
                    jobs.results(read,replace(LOCAL_OWNER,can_manage_identity=False),"reference",request_id)
                del handler._snapshot_app
                handler.command="POST"
            handler.path="/api/v2/collections/reference/navigation-counts"
            handler.headers=Message()
            handler.headers["Host"]="127.0.0.1:8080"
            handler.server=SimpleNamespace(authorities={"127.0.0.1:8080"},app=SimpleNamespace(library=lib))
            handler._auth=lambda:SimpleNamespace(actor=LOCAL_OWNER,role="owner")
            handler._body=lambda *args:json.dumps({"pending_discards":pending}).encode()
            del handler._buffered_body
            replies=[]
            handler._json=lambda code,data:replies.append((code,data))
            self.assertTrue(snapshot_route(handler.command,handler.path))
            run_inline(handler._route())
            self.assertEqual(replies,[(200,{"staging":2,"library":1,"pending_inbox":[current[0]["candidate_id"]]})])
            with self.assertRaises(ValueError):
                navigation_counts(lib,LOCAL_OWNER,pending_discards=["invalid"])
            self.assertTrue(all(item["classifications"][0]["proposed"] for item in current))
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(len(stage.list(LOCAL_OWNER,state="filtered")["items"]),1)
            self.assertEqual(len(stage.list(LOCAL_OWNER,state="forwarded")["items"]),1)
            self.assertEqual(sum(bool(item.get("forwarding_approved")) for item in current),1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],3)
            audit_page=classifier.audit(lib,LOCAL_OWNER,"reference",limit=1)
            self.assertEqual(audit_page["total"],4)
            self.assertEqual(classifier.audit(lib,LOCAL_OWNER,"reference",limit=1,offset=7)["total"],4)
            audit=classifier.audit(lib,LOCAL_OWNER,"reference")["items"]
            self.assertEqual({item["action"] for item in audit},{"saved","filtered","forwarded","forwarded_review"})
            for row,action in zip(rows,("saved","filtered","forwarded",None,"forwarded_review")):
                if not action:
                    self.assertNotIn("audit",row)
                    continue
                receipt=next(item for item in audit if item["action"]==action)
                for key in ("actor","request_id","action","delivery","correction_options"):
                    self.assertEqual(row["audit"][key],receipt[key])
            self.assertTrue(all("preference_sources" not in item for item in audit)) # No unsupported fixture adapter actions.
            self.assertEqual(classifier.audit(lib,LOCAL_OWNER,"reference",kind="tweet")["total"],0)
            saved=next(item for item in audit if item["action"]=="saved")
            self.assertTrue(any(opt["action"]=="withdraw_ephemeral" for opt in saved["correction_options"]))
            self.assertEqual(db.execute("SELECT count(*) FROM admission_runs").fetchone()[0],2)
            # One decision per original intake, not five budget-failed
            # reviews plus five replacement decisions. Connector and global
            # counters must agree after the backlog has been routed.
            expected={"archive":1,"filter":1,"delivery_pending":1,"review":2}
            self.assertEqual(classifier.status(lib,LOCAL_OWNER,"reference")["outcomes"],expected)
            self.assertEqual(scheduler.list(LOCAL_OWNER)[0]["classification"]["outcomes"],expected)
            self.assertNotIn("daily_budget_exhausted",classifier.status(lib,LOCAL_OWNER,"reference")["reasons"])
            with patch.object(classifier,"infer") as infer:
                retry=run_inline(classifier.classify_staged_steps(lib,LOCAL_OWNER,"reference",
                    [(item["candidate_id"],item["revision"]) for item in current]))
                self.assertEqual(retry["classified"],0)
                infer.assert_not_called()
            self.assertEqual(classifier.status(lib,LOCAL_OWNER,"reference")["last_run"]["state"],"succeeded")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            # Reuse the exact correction binding and retain the run's original outcome.
            from docsrc.core.admission_corrections import correct_steps
            receipt=rows[4]["audit"]
            option=next(o for o in receipt["correction_options"] if o["action"]=="retract_irrelevant")
            corrected=run_inline(correct_steps(lib,LOCAL_OWNER,"reference",receipt["actor"],
                receipt["request_id"],option["action"],option["binding"]))
            self.assertTrue(corrected["discarded_review"])
            self.assertEqual(len(stage.list(LOCAL_OWNER)["items"]),1)
            again=jobs.results(lib,LOCAL_OWNER,"reference",request_id,action="forwarded_review")["items"][0]
            self.assertEqual(again["action"],"forwarded_review")
            self.assertEqual(again["audit"]["correction"],corrected)
            self.assertEqual(again["audit"]["correction_options"],[])
            self.assertTrue(again["audit"]["archival_review_resolved"])
            # The service retains receipt IDs only. A later page request
            # cannot restore evidence after audit expiry or source deletion.
            with db:
                db.execute("UPDATE admission_audit SET acted_at='2000-01-01' WHERE action='forwarded'")
            expired=jobs.results(lib,LOCAL_OWNER,"reference",request_id,action="transient")["items"][0]
            self.assertNotIn("audit",expired)
            self.assertNotIn("excerpt",expired)
            self.assertIsNone(expired["current"]["rationale"])
            [document]=lib.list(LOCAL_OWNER)
            selection=((document["document_id"],document["version_id"]),)
            plan=plan_batch_delete(lib,LOCAL_OWNER,selection)
            self.assertEqual(delete_batch(lib,LOCAL_OWNER,selection,plan["digest"])["status"],"completed")
            removed=jobs.results(lib,LOCAL_OWNER,"reference",request_id,action="promoted")["items"][0]
            self.assertNotIn("audit",removed)
            self.assertNotIn("excerpt",removed)
            self.assertNotIn("Synthetic source judgment",json.dumps(removed))

    def test_identical_settings_save_preserves_in_flight_assessment(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,archive="all_relevant")
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            def unchanged(*args,**kwargs):
                classifier.configure(lib,LOCAL_OWNER,"reference",1,config)
                return result(assessment())
            with patch.object(classifier,"infer",side_effect=unchanged) as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                infer.assert_called_once()
            self.assertIsNone(poll["error_code"],poll)
            self.assertEqual(classifier.settings(db,"reference")[0],1)
            self.assertEqual(db.execute("SELECT outcome FROM admission_decisions").fetchone()[0],"archive")

    def test_revision_fence_during_inference(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,archive="all_relevant")
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            def stale(*args,**kwargs):
                classifier.configure(lib,LOCAL_OWNER,"reference",1,config.model_copy(update={"enabled":False}))
                return result(assessment())
            with patch.object(classifier,"infer",side_effect=stale):
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(poll["error_code"],poll)
            self.assertEqual(poll["counts"],{"replayed":0,"staged":1})
            self.assertEqual(db.execute("SELECT reason FROM admission_decisions").fetchone()[0],"classifier_configuration_changed")
            with self.assertRaises(Conflict):
                classifier.configure(lib,LOCAL_OWNER,"reference",1,config)

    def test_blank_research_interests_and_monitoring_reason_skip_inference(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            classifier.configure(lib,LOCAL_OWNER,"reference",0,ClassifierSettings(enabled=True,allow_hosted=True,
                defaults=SourcePolicy(admission="automatic",archive="all_relevant")))
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer") as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                infer.assert_not_called()
            self.assertIsNone(poll["error_code"],poll)
            self.assertEqual(poll["counts"],{"replayed":0,"staged":1})
            self.assertEqual(db.execute("SELECT reason FROM admission_decisions").fetchone()[0],"rubric_not_configured")

    def test_disabled_classifier_keeps_selective_item_in_review(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=ClassifierSettings(defaults=SourcePolicy(admission="automatic",archive="all_relevant"))
            classifier.configure(lib,LOCAL_OWNER,"reference",0,config)
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer") as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                infer.assert_not_called()
            self.assertIsNone(poll["error_code"],poll)
            self.assertEqual(poll["counts"],{"replayed":0,"staged":1})

    def test_delivery_denial_applies_to_archive_and_future_backfill(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.configured(lib,archive="all",delivery_enabled=False)
            delivery.create_subscription(lib,LOCAL_OWNER,"reference","existing","current")
            scheduler=self.scheduler(lib,self.adapter(("one",)))
            scheduler.configure(LOCAL_OWNER,self.fixture())
            with patch.object(classifier,"infer") as infer:
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
                infer.assert_not_called()
            self.assertIsNone(poll["error_code"],poll)
            self.assertEqual(poll["counts"],{"replayed":0,"saved":1})
            delivery.create_subscription(lib,LOCAL_OWNER,"reference","later","current")
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_delivery_blocks").fetchone()[0],1)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)


if __name__=="__main__":
    unittest.main()
