"""Owner-only dashboard controls for semantic indexing.

The HTTP adapter accepts typed parameters, never filesystem paths, model
responses, credentials or arbitrary commands. The shared service worker
handles inference outside the registry writer.
"""
from __future__ import annotations

from pydantic import BaseModel,ConfigDict,Field
from typing import Literal

from docsrc.core import author_aliases,author_views,semantic_consolidation,semantic_dossiers,semantic_schedule,semantic_pipeline,semantic_review
from docsrc.core.catalog import Catalog,Selection
from docsrc.core.commands import CoreError,Conflict
from docsrc.core.semantic_registry import SemanticRegistry
from docsrc.core.semantic_provider import parse_model


class Strict(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)


class ModelInput(Strict):
    model: str=Field(min_length=1,max_length=256)
    max_input_tokens: int=Field(default=40000,ge=4000,le=100000)
    max_output_tokens: int=Field(default=16384,ge=1024,le=16384)
    allow_hosted: bool=False


class ScopeInput(Strict):
    author: list[str]=Field(default_factory=list,max_length=32)
    tags: list[str]=Field(default_factory=list,max_length=32)
    kind: list[str]=Field(default_factory=list,max_length=32)
    since: str|None=Field(default=None,max_length=10)
    until: str|None=Field(default=None,max_length=10)
    all_sources: bool=False
    def selection(self) -> Selection:
        selection=Selection(tuple(self.author),tuple(self.tags),tuple(self.kind),self.since,self.until)
        if (selection==Selection())!=self.all_sources:
            raise ValueError("explicitly select all sources or at least one filter, not both")
        return selection


class BatchInput(ModelInput,ScopeInput):
    max_documents: int=Field(default=64,ge=1,le=128)


class BuildInput(BatchInput):
    # Null document limit captures all currently matching unindexed versions.
    # The independent optional call budget includes section-only batches.
    max_sources: int|None=Field(default=None,ge=1,le=2147483647)
    max_batches: int|None=Field(default=1,ge=1,le=100)


class ReindexItem(Strict):
    document_id: str=Field(validation_alias="source_id",pattern=r"^[0-9a-f]{32}$")
    version_id: str=Field(pattern=r"^[0-9a-f]{32}$")


class ReindexInput(ModelInput):
    items: list[ReindexItem]=Field(min_length=1,max_length=100)
    max_documents: int=Field(default=64,ge=1,le=128)


class AuthorMergeInput(Strict):
    alias: str=Field(min_length=1,max_length=512)
    digest: str=Field(pattern=r"^[0-9a-f]{64}$")
    handle: str|None=Field(default=None,max_length=16)


class StopRunInput(Strict):
    run_id: str=Field(pattern=r"^[0-9a-f]{32}$")
    cancel_current: bool=False


class ScheduleInput(BatchInput):
    revision: int=Field(default=0,ge=0)
    interval_seconds: int=Field(default=60,ge=10,le=86400)
    max_batches_per_day: int=Field(default=10,ge=1,le=100)


class ControlInput(Strict):
    revision: int=Field(ge=1)
    action: Literal["pause","resume"]
    allow_hosted: bool=False


class DossierInput(ModelInput):
    topic: str=Field(min_length=1,max_length=512)
    author: str|None=Field(default=None,max_length=512)
    max_input_tokens: int=Field(default=100000,ge=4000,le=100000)
    max_output_tokens: int=Field(default=8192,ge=1024,le=16384)


class ProposalInput(Strict):
    proposal_id: str=Field(pattern=r"^[0-9a-f]{32}$")
    digest: str=Field(pattern=r"^[0-9a-f]{64}$")
    action: Literal["apply","discard"]


class CancelInput(Strict):
    job_id: str=Field(pattern=r"^[0-9a-f]{32}$")


class PublishInput(Strict):
    limit: int=Field(default=128,ge=1,le=1000)


class ReviewModeInput(Strict):
    revision: int=Field(ge=0)
    mode: Literal["automatic","review-new","review-all"]


class ReviewTopicInput(Strict):
    revision: int=Field(ge=0)
    topic_id: str=Field(pattern=r"^[0-9a-f]{32}$")
    action: Literal["edit","approve","merge","reject"]
    path: str|None=Field(default=None,min_length=1,max_length=240)
    label: str|None=Field(default=None,min_length=1,max_length=160)
    description: str|None=Field(default=None,min_length=1,max_length=1024)
    aliases: list[str]|None=Field(default=None,max_length=32)
    target_id: str|None=Field(default=None,pattern=r"^[0-9a-f]{32}$")


class SeedTopicsInput(Strict):
    revision: int=Field(ge=0)
    paths: list[str]


class ReviewDocumentInput(Strict):
    document_id: str=Field(validation_alias="source_id",pattern=r"^[0-9a-f]{32}$")
    version_id: str=Field(pattern=r"^[0-9a-f]{32}$")
    job_id: str=Field(pattern=r"^[0-9a-f]{32}$")
    tags: list[str]
    action: Literal["approve","discard"]="approve"
    summary: str|None=Field(default=None,min_length=1,max_length=1024)


class ReviewDocumentsInput(Strict):
    revision: int=Field(ge=0)
    edits: list[ReviewDocumentInput]=Field(min_length=1,max_length=128)


def body_preview(data: bytes) -> dict:
    """Read-only body from the verified accepted note, excluding YAML header.

    Match whole delimiter lines like semantic note publication. Fail closed on
    an unclosed leading header rather than displaying metadata accidentally.
    Bound the body, not the metadata-inclusive input.
    """
    text=data.decode("utf-8-sig").replace("\r\n","\n")
    lines=text.splitlines(keepends=True)
    if lines and lines[0].rstrip("\n")=="---":
        end=next((i for i in range(1,len(lines)) if lines[i].rstrip("\n") in {"---","..."}),None)
        if end is None:
            raise ValueError("unclosed frontmatter")
        text="".join(lines[end+1:]).lstrip("\n")
    raw=text.encode("utf-8")
    return {"text":raw[:65536].decode("utf-8","ignore"),"truncated":len(raw)>65536}


def status(library,actor,collection: str,worker=None) -> dict:
    value=SemanticRegistry(library.db).status(actor,collection)
    from docsrc.core.semantic_diagnostics import recent_jobs,recent_throughput,recent_contract
    recent=recent_jobs(library,actor,collection)
    inventory=author_views.inventory(library,collection)
    return {**value,"collection":collection,"recent_jobs":recent,
            "recent_throughput":recent_throughput(recent),"recent_contract":recent_contract(recent),
            "manual_run":worker.manual_status(actor,collection) if worker is not None else None,
            "manual_config":semantic_schedule.last_manual_config(library.installation.state,collection),
            "views":{"enabled":inventory is not None,"complete":bool(inventory and inventory["complete"])},
            "catalog_missing":Catalog(library).missing_count(actor,collection)}


def topics(library,actor,collection: str) -> dict:
    return semantic_review.topics(library,actor,collection)


def authors(library,actor,collection: str,*,limit: int=50,offset: int=0) -> dict:
    actor.require(collection)
    if not 1<=limit<=100 or not 0<=offset<=1000000:
        raise ValueError("invalid author coverage page")
    rows=[dict(r) for r in library.db.execute("""SELECT u.author_key,min(u.display) AS display,
        count(*) AS sources,count(*) FILTER (WHERE c.version_id=s.current_version_id) AS indexed,
        coalesce(sum(c.version_id IS NOT s.current_version_id AND EXISTS (
            SELECT 1 FROM semantic_job_items ji JOIN semantic_jobs j
                ON (j.collection,j.id)=(ji.collection,ji.job_id)
            WHERE ji.collection=s.collection AND ji.document_id=s.id AND ji.version_id=s.current_version_id
                AND j.kind='classify' AND j.state='failed')),0) AS failed_unindexed,
        coalesce(sum(p.job_id IS NOT NULL AND (p.version_id IS NOT s.current_version_id OR
             p.job_id IS NOT c.job_id OR p.taxonomy_revision IS NOT t.revision OR c.document_id IS NULL)),0) AS stale_projections
        FROM library_authors u JOIN documents s ON s.id=u.document_id
        JOIN library_catalog lc ON lc.document_id=s.id AND lc.version_id=s.current_version_id
        LEFT JOIN semantic_classifications c ON (c.collection,c.document_id)=(s.collection,s.id)
        LEFT JOIN semantic_note_projections p ON (p.collection,p.document_id)=(s.collection,s.id)
        LEFT JOIN semantic_taxonomies t ON t.collection=s.collection
        WHERE s.collection=? AND s.visibility='active'
        GROUP BY u.author_key ORDER BY u.author_key LIMIT ? OFFSET ?""",(collection,limit+1,offset))]
    for row in rows:
        row["unindexed"]=row["sources"]-row["indexed"]
    return {"items":rows[:limit],"next_offset":offset+limit if len(rows)>limit else None}


def configure(library,actor,collection: str,m: ScheduleInput) -> dict:
    # Saving configuration does not authorize any external call.
    if m.allow_hosted:
        raise ValueError("configure a paused schedule, then explicitly resume")
    return semantic_schedule.configure(library.db,actor,collection,m.revision,m.selection(),m.model,
        all_sources=m.all_sources,interval_seconds=m.interval_seconds,max_input_tokens=m.max_input_tokens,
        max_output_tokens=m.max_output_tokens,max_documents=m.max_documents,max_batches_per_day=m.max_batches_per_day)


def control(library,actor,collection: str,m: ControlInput) -> dict:
    return semantic_schedule.control(library.db,actor,collection,m.revision,installation_state=library.installation.state,
        enable=m.action=="resume",allow_hosted=m.allow_hosted)


def start(worker,actor,collection: str,kind: str,m: ModelInput) -> dict:
    if not m.allow_hosted:
        raise CoreError("explicit hosted model authorization required")
    if worker is None:
        raise Conflict("semantic worker not available")
    parse_model(m.model)
    options={"max_input_tokens":m.max_input_tokens,"max_output_tokens":m.max_output_tokens}
    if kind=="reindex":
        kind="classify"
        options.update(selected_versions=tuple((item.document_id,item.version_id) for item in m.items),
                       max_documents=m.max_documents,max_batches=None)
    elif kind=="classify":
        options.update(selection=m.selection(),max_documents=m.max_documents,max_batches=m.max_batches,
                       max_sources=m.max_sources)
    elif kind=="dossier":
        options.update(topic=m.topic,author=m.author)
    return worker.start_manual(actor,collection,kind,m.model,**options)


def cancel(library,actor,collection: str,m: CancelInput) -> dict:
    # Cancellation fences a result, not a promise that an already transmitted
    # request stopped or was free. Pause a scheduled flight to stop scheduling.
    SemanticRegistry(library.db).cancel(actor,collection,m.job_id)
    return {"job_id":m.job_id,"state":"cancelled"}


def dossier_detail(library,actor,collection: str,job_id: str) -> dict:
    actor.require(collection)
    db=library.db
    row=db.execute("""SELECT d.*,j.model,j.finished_at FROM semantic_dossier_runs d
        JOIN semantic_jobs j ON (j.collection,j.id)=(d.collection,d.job_id)
        WHERE d.collection=? AND d.job_id=? AND d.result IS NOT NULL AND j.state='succeeded'""",
        (collection,job_id)).fetchone()
    if row is None:
        raise CoreError("unknown cached dossier")
    _,taxonomy=SemanticRegistry(db).taxonomy(actor,collection)
    members=semantic_dossiers._members(library,actor,collection,row["topic_id"],row["author_key"])
    info=semantic_dossiers.cache_info(db,row,semantic_dossiers.topic_digest(taxonomy,row["topic_id"]),members)
    if not info["usable"]:
        return {"cache":info,"synthesis":None,"sources":[]}
    import json
    versions={r[0] for r in db.execute("SELECT version_id FROM semantic_job_items WHERE collection=? AND job_id=?",
                                        (collection,job_id))}
    sources=[]
    for member in members:
        if member["version_id"] in versions:
            library.read_markdown(actor,member["document_id"],collection,version_id=member["version_id"])
            sources.append({"document_id":member["document_id"],"version_id":member["version_id"],
                            "title":member["metadata"]["title"],"date":member["date_key"]})
    return {"cache":info,"sources":sources,
            "synthesis":semantic_dossiers.validate_result(json.loads(row["result"]),versions)}
