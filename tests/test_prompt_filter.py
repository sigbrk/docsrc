"""Exercise the service's real file lane and simulate a provider response at the I/O boundary."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from docsrc.core import admission_classifier as classifier
from docsrc.core.admission_policy import ClassifierSettings
from docsrc.core.commands import ActionConflict, LOCAL_OWNER
from docsrc.core.file_work import FileIO
from docsrc.core.installation import initialize, open_installation
from docsrc.core.io_steps import IO
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy
from docsrc.core.staging import Staging
from docsrc.server.auth import AuthorizationError
from docsrc.server.prompt_filters import PromptFilters, Start, Stop
from test_staging import action, command, packet


class PromptFilterTest(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        initialize(root/"state",root/"notes")
        i,self.db=self.enterContext(open_installation(root/"state"))
        self.lib=Library(i,self.db)
        self.jobs=PromptFilters(self.lib)
        self.stage=Staging(self.lib)
        self.queue=(LOCAL_OWNER,"reference","staging")
        self.item=self.stage.stage(LOCAL_OWNER,command("a",packet("a","A synthetic test document.")))
        self.config=ClassifierSettings(enabled=True,allow_hosted=True,daily_requests=1)

    def request(self,*items):
        return Start(request_id=uuid4(),revision=1,prompt="Find synthetic documents",
                     items=[(item.candidate_id,item.revision) for item in items])

    def start(self,*items):
        classifier.configure(self.lib,LOCAL_OWNER,"reference",0,self.config)
        return self.jobs.submit(*self.queue,self.request(*items))["id"]

    def prepare(self):
        work=self.jobs.tick()
        read=next(work)
        self.assertIsInstance(read,FileIO)
        self.assertFalse(self.db.in_transaction)
        return work,read.work()

    def pending(self):
        work,records=self.prepare()
        self.assertIsInstance(work.send(records),IO)
        self.assertFalse(self.db.in_transaction)
        return work

    def finish(self,work,*labels):
        results=[{"slot":slot,"label":label} for slot,label in labels]
        with self.assertRaises(StopIteration):
            work.send(classifier.Inference({"results":results},120,16,None))
        self.assertFalse(self.lib.active_stage_classifications)
        return self.jobs.status(self.lib,*self.queue)["run"]

    def test_permission_consent_and_limits(self):
        req=self.request(self.item)
        with self.assertRaises(AuthorizationError):
            self.jobs.submit(replace(LOCAL_OWNER,can_manage_identity=False),"reference","staging",req)
        with self.assertRaises(ActionConflict):
            self.jobs.submit(*self.queue,req)
        first=self.start(self.item)
        self.assertEqual(self.finish(self.pending(),(0,"match"))["phase"],"completed")
        replay=req.model_copy(update={"request_id":UUID(first)})
        with self.assertRaises(ActionConflict):
            PromptFilters(self.lib).submit(*self.queue,replay)
        self.jobs.submit(*self.queue,req)
        work,records=self.prepare()
        with self.assertRaises(StopIteration):
            work.send(records)
        self.assertEqual(self.jobs.status(self.lib,*self.queue)["run"]["error"],"daily_budget_exhausted")
        self.assertEqual(self.db.execute("SELECT count(*) FROM admission_runs").fetchone()[0],1)

    def test_stale_before_and_during_provider_request(self):
        other=self.stage.stage(LOCAL_OWNER,command("b",packet("b","Another synthetic test document.")))
        run=self.start(self.item,other)
        work,records=self.prepare()
        self.stage.review(LOCAL_OWNER,action("a-aside",self.item,"filter"))
        self.assertIsInstance(work.send(records),IO)
        self.stage.review(LOCAL_OWNER,action("b-aside",other,"filter"))
        result=self.finish(work,(0,"match"))
        self.assertEqual(result["counts"],{"skipped":2})
        rows=self.jobs.results(self.lib,*self.queue,run,"skipped")["items"]
        self.assertEqual([r["reason"] for r in rows],["item_changed","item_changed"])
        self.assertEqual(self.jobs.results(self.lib,*self.queue,run,"skipped",refs_only=True)["refs"],[])

    def test_invalid_labels_are_never_applied(self):
        other=self.stage.stage(LOCAL_OWNER,command("b",packet("b","Another synthetic test document.")))
        self.start(self.item,other)
        result=self.finish(self.pending(),(0,"match"),(0,"other"))
        self.assertEqual(result["error"],"invalid_classifier_result")
        self.assertEqual(result["counts"],{})
        self.assertEqual(tuple(self.db.execute("SELECT state,input_tokens FROM admission_runs").fetchone()),("failed",120))

    def test_retained_x_post_and_quote_in_both_queues(self):
        from docsrc.acquisition.dispatch import produce
        from docsrc.acquisition.tweet_timeline import fetch_page
        from test_twitter_timeline import BEGIN,NOW,node,page
        quote=node(41,author="writer",text="A report on factory production.")
        post=node(42,text="So?",quote=quote)
        retained,=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,media="none",include_thread=False,
                             get=lambda *_:page(post)).items
        staged=self.stage.stage(LOCAL_OWNER,command("staged",retained.request))
        self.config=self.config.model_copy(update={"daily_requests":2})
        self.start(staged)
        from docsrc.core.io_steps import run_inline
        result=classifier.Inference({"results":[{"slot":0,"label":"match"}]},100,16,None)
        with patch.object(classifier,"infer",return_value=result) as model:
            run_inline(self.jobs.tick())
            source=model.call_args.args[2]["items"][0]["source"]
            self.assertEqual(source["text"],post["text"])
            self.assertEqual(source["quoted_post"],quote["text"])
            doc=produce(retained.request,tweet_transport=lambda *a,**kw:self.fail("unexpected lookup"))
            saved=self.lib.save(LOCAL_OWNER,command("archived",doc,AdmissionPolicy.AUTO_SAVE))
            self.jobs.submit(LOCAL_OWNER,"reference","library",Start(request_id=uuid4(),revision=1,
                prompt="Find research reports",items=[(saved.document_id,saved.version_id)]))
            run_inline(self.jobs.tick())
            self.assertEqual(model.call_count,2)
            source=model.call_args.args[2]["items"][0]["source"]
            self.assertIn(post["text"],source["text"])
            # The accepted Markdown preserves attribution and escapes punctuation.
            self.assertIn("**Quoting @writer**\n"+quote["text"].replace(".",r"\."),source["text"])
            self.assertNotIn("docsrc-asset:",source["text"])
            self.assertNotIn("response-000.json",source["text"])

    def test_revoked_consent_and_oversized_input(self):
        self.config=self.config.model_copy(update={"max_item_bytes":512})
        large=self.stage.stage(LOCAL_OWNER,command("b",packet("b","x"*520)))
        run=self.start(large,self.item)
        work=self.pending()
        classifier.configure(self.lib,LOCAL_OWNER,"reference",1,ClassifierSettings())
        self.assertEqual(self.finish(work,(0,"match"))["error"],"classifier_configuration_changed")
        self.assertEqual(self.jobs.results(self.lib,*self.queue,run,"match")["total"],0)

    def test_stop_after_current_batch_and_skip_without_spend(self):
        self.config=self.config.model_copy(update={"max_item_bytes":512,"batch_size":1})
        large=self.stage.stage(LOCAL_OWNER,command("b",packet("b","x"*520)))
        other=self.stage.stage(LOCAL_OWNER,command("c",packet("c","Another synthetic test document.")))
        run=self.start(large,self.item,other)
        work,records=self.prepare()
        with self.assertRaises(StopIteration):
            work.send(records)
        self.assertEqual(self.jobs.results(self.lib,*self.queue,run,"skipped")["items"][0]["reason"],"classifier_text_limit")
        self.assertEqual(self.db.execute("SELECT count(*) FROM admission_runs").fetchone()[0],0)
        work=self.pending()
        stopped=self.jobs.submit(*self.queue,Stop(run_id=UUID(run),action="stop"))
        self.assertEqual(stopped["phase"],"stopping")
        result=self.finish(work,(0,"uncertain"))
        self.assertEqual(result["phase"],"stopped")
        self.assertEqual(result["counts"],{"skipped":1,"uncertain":1})
        self.assertFalse(self.jobs.has_work())
