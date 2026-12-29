"""Collection-scoped, review-only prompt filters on the classification lane."""
from __future__ import annotations

from collections import Counter, OrderedDict
from dataclasses import dataclass,field
from datetime import datetime,timezone
import logging
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, UUID4

from docsrc.core import admission_classifier as admission, prompt_filter as filtering
from docsrc.core.collections import require_collection_writable
from docsrc.core.commands import ActionConflict, Actor
from docsrc.core.library import Library
from .auth import AuthorizationError
from .capture import Strict
from .markdown_preview import markdown_nodes

logger=logging.getLogger(__name__)
Id=Annotated[str,Field(pattern=r"^[0-9a-f]{32}$")]


class Start(Strict):
    request_id: UUID4
    revision: int
    prompt: str=Field(min_length=1,max_length=4096)
    items: list[tuple[Id,Id|int]]=Field(min_length=1,max_length=10000)


class Stop(Strict):
    run_id: UUID4
    action: Literal["stop"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _principal(run_id: UUID) -> str:
    return "stage-classifier-filter-"+run_id.hex


@dataclass
class Run:
    id: str
    collection: str
    area: str
    prompt: str
    revision: int
    refs: tuple[filtering.Reference,...]
    model: str
    started_at: str=field(default_factory=_now)
    phase: str="running"
    finished_at: str | None=None
    error: str | None=None
    outcomes: tuple[filtering.Outcome,...]=()
    busy: bool=False

    def view(self) -> dict:
        outcomes=self.outcomes
        return {"id":self.id,"phase":self.phase,"started_at":self.started_at,"finished_at":self.finished_at,
                "model":self.model,"prompt":self.prompt,"processed":len(outcomes),"total":len(self.refs),
                "counts":dict(Counter(label for _,label,_ in outcomes)),"error":self.error}

    def finish(self, phase: str, error: str | None=None):
        self.finished_at=_now()
        self.error=error
        self.phase=phase


class PromptFilters:
    """Only the latest run per queue survives navigation. Never resume provider work after restart."""
    def __init__(self,library: Library):
        self.library=library
        self.runs: OrderedDict[tuple[str,str],Run]=OrderedDict()

    @staticmethod
    def _owner(actor: Actor,collection: str) -> None:
        actor.require(collection,save=True)
        if not actor.can_review or not actor.can_manage_identity:
            raise AuthorizationError("Prompt filtering requires owner access")

    def status(self,lib: Library,actor: Actor,collection: str,area: str) -> dict:
        self._owner(actor,collection)
        revision,config=admission.settings(lib.db,collection)
        run=self.runs.get((collection,area))
        return {"revision":revision,"enabled":config.enabled and config.allow_hosted,"model":config.model,
                "batch_size":config.batch_size,"max_item_bytes":config.max_item_bytes,"run":run.view() if run else None}

    def submit(self,actor: Actor,collection: str,area: str,request: Start | Stop) -> dict:
        self._owner(actor,collection)
        require_collection_writable(self.library.db,collection)
        key=(collection,area)
        prior=self.runs.get(key)
        if isinstance(request,Stop):
            if not prior or prior.id!=str(request.run_id):
                raise ActionConflict("This filter run changed. Reopen Filter with AI.")
            if prior.phase=="running":
                if prior.busy:prior.phase="stopping"
                else:prior.finish("stopped")
            return prior.view()
        refs=tuple(request.items)
        prompt=request.prompt.strip()
        if not prompt or len({r[0] for r in refs})!=len(refs) or any(
                (type(v) is not int or v<1) if area=="staging" else not isinstance(v,str) for _,v in refs):
            raise ValueError("Enter a criterion and choose distinct items from this queue.")
        if prior and prior.id==str(request.request_id):
            if (prior.prompt,prior.revision,prior.refs)!=(prompt,request.revision,refs):
                raise ActionConflict("This filter request was already used for a different selection.")
            return prior.view()
        if prior and prior.phase in {"running","stopping"}:
            raise ActionConflict("A filter is already running here. Wait for it or stop after the current batch.")
        # An old request must not spend again after restart or replacement of its in-memory results.
        if self.library.db.execute("SELECT 1 FROM admission_runs WHERE collection=? AND actor=? LIMIT 1",
                                   (collection,_principal(request.request_id))).fetchone():
            raise ActionConflict("This filter already ran. Start a new run to repeat it.")
        revision,config=admission.settings(self.library.db,collection)
        if not config.enabled or not config.allow_hosted:
            raise ActionConflict("Enable the classifier and allow hosted text in Classifier settings first.")
        if revision!=request.revision:
            raise ActionConflict("Classifier settings changed. Reopen Filter with AI before starting.")
        run=Run(str(request.request_id),collection,area,prompt,revision,refs,config.model)
        self.runs[key]=run
        return run.view()

    def results(self,lib: Library,actor: Actor,collection: str,area: str,run_id: str,label: str,
                offset: int=0,refs_only: bool=False) -> dict:
        self._owner(actor,collection)
        run=self.runs.get((collection,area))
        if not run or run.id!=run_id:
            raise ActionConflict("Filter results are no longer available. Reopen Filter with AI.")
        if label not in (*filtering.LABELS,"skipped") or offset<0:
            raise ValueError("Invalid filter results page.")
        rows=[row for row in run.outcomes if row[1]==label]
        if refs_only:
            return {"refs":[ref for ref,_,_ in rows if filtering.current(lib,collection,area,ref)]}
        items=[]
        for ref,_,reason in rows[offset:offset+25]:
            source,problem=filtering.evidence(lib,collection,area,ref,65536)
            item={"ref":ref,"reason":"item_changed" if problem=="item_changed" else reason or problem}
            if source:
                item.update(title=source["title"],authors=source["authors"])
                if source.get("tweet_preview"):
                    item["tweet_preview"],item["truncated"]=admission._bounded_tweet_preview(source["tweet_preview"])
                else:
                    item["excerpt"]=source["text"][:admission.AUDIT_EXCERPT_CHARS]
                    item["truncated"]=len(source["text"])>len(item["excerpt"])
                    item["preview_nodes"]=markdown_nodes(item["excerpt"])
            items.append(item)
        return {"total":len(rows),"items":items}

    def has_work(self) -> bool:
        return any(r.phase=="running" for r in self.runs.values())

    def tick(self):
        run=next((r for r in self.runs.values() if r.phase=="running"),None)
        if run is None:return
        self.runs.move_to_end((run.collection,run.area))
        run.busy=True
        principal=_principal(UUID(run.id))
        lib=self.library
        # Participate in crash recovery without locking candidates for disposition.
        lib.active_stage_classifications[principal]=set()
        try:
            _,config=admission.settings(lib.db,run.collection)
            offset=len(run.outcomes)
            batch=run.refs[offset:offset+config.batch_size]
            results,error=yield from filtering.batch_steps(lib,run.collection,run.area,principal,
                                                         run.revision,config,run.prompt,batch)
            if error:
                run.finish("failed",error)
                return
            run.outcomes+=tuple(results)
            if len(run.outcomes)==len(run.refs):run.finish("completed")
            elif run.phase=="stopping":run.finish("stopped")
        except Exception as exc:
            logger.warning("Prompt filter batch failed (exception=%s)",type(exc).__name__)
            run.finish("failed","filter_batch_failed")
        finally:
            run.busy=False
            lib.active_stage_classifications.pop(principal,None)
