"""Admission classifier contract and frozen-poll integration (no hosted calls)."""
from dataclasses import replace
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from pydantic import ValidationError
from docsrc.core import admission_classifier as classifier, delivery
from docsrc.core.admission_policy import (
    BatchJudgments, ClassifierSettings, Judgment, PolicyOverride, Rubric, RubricOverride,
    SourcePolicy, Thresholds, disposition, legacy_override, uncertain,
)
from docsrc.core.commands import LOCAL_OWNER, Conflict
from docsrc.core.installation import open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy
from docsrc.core.semantic_provider import Inference
from docsrc.core.staging import Staging
from docsrc.connectors.base import PollResult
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
    def test_inheritance_and_legacy_mapping(self):
        parent=SourcePolicy(admission="automatic",archive="all_relevant",
                            classifier=Rubric(research_interests="Economic history",archival_criteria="Keep evidence"))
        connector=parent.resolve(PolicyOverride(archive="relevant_and_durable",
                                  classifier=RubricOverride(relevance_boundaries="No gossip")))
        author=connector.resolve(PolicyOverride(delivery_enabled=False,
                               classifier=RubricOverride(research_interests="Credit cycles",positive_examples=[])))
        self.assertEqual(author.archive,"relevant_and_durable")
        self.assertFalse(author.delivery_enabled)
        self.assertEqual(author.classifier.relevance_boundaries,"No gossip")
        self.assertEqual(author.classifier.archival_criteria,"Keep evidence")
        self.assertEqual(parent.classifier.research_interests,"Economic history")
        self.assertEqual(parent.resolve(legacy_override(AdmissionPolicy.AUTO_SAVE)).archive,"all")
        self.assertEqual(parent.resolve(legacy_override(AdmissionPolicy.CLASSIFY)).admission,"review")
        self.assertEqual(SourcePolicy().admission,"review")
        with self.assertRaises(ValidationError):
            ClassifierSettings(enabled=True)
        with self.assertRaises(ValidationError):
            ClassifierSettings(daily_cost_usd=1)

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
                infer.assert_called_once()
                self.assertEqual(len(infer.call_args.args[2]["items"]),3)
                self.assertEqual(scheduler.poll(LOCAL_OWNER,"reference-fixture")["counts"],{"replayed":3})
                infer.assert_called_once()
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER,state="filtered")["items"]),1)
            self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]),0)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_ext_transients WHERE state='owned'").fetchone()[0],1)
            decisions=db.execute("SELECT outcome,input_digest,rubric_digest FROM admission_decisions").fetchall()
            self.assertEqual({d["outcome"] for d in decisions},{"archive","filter","delivery_pending"})
            self.assertTrue(all(len(d["input_digest"])==64 and len(d["rubric_digest"])==64 for d in decisions))
            self.assertEqual(db.execute("SELECT count(*) FROM admission_runs").fetchone()[0],1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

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
            self.assertEqual(reasons,{"invalid_classifier_result","daily_budget_exhausted"})
            self.assertEqual(len(lib.list(LOCAL_OWNER)),0)

    def test_revision_fence_during_inference(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            config=self.configured(lib,archive="all")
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
            with patch.object(classifier,"infer",return_value=result(assessment())):
                poll=scheduler.poll(LOCAL_OWNER,"reference-fixture")
            self.assertIsNone(poll["error_code"],poll)
            self.assertEqual(poll["counts"],{"replayed":0,"saved":1})
            delivery.create_subscription(lib,LOCAL_OWNER,"reference","later","current")
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM admission_delivery_blocks").fetchone()[0],1)
            self.assertEqual(len(lib.list(LOCAL_OWNER)),1)


if __name__=="__main__":
    unittest.main()
