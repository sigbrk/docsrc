"""Private, bounded operator diagnostics for settled semantic jobs.

These logs are installation-local observability, not collection content.
They are excluded from checkpoint/transfer. The registry remains the sole
authority for job identity/state. Never retain raw provider or source text.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import tempfile

from .collections import validate_collection_id, require_collection_writable
from .commands import CoreError
from .filesystem import read_regular, fsync_dir
from .semantic_provider import ProviderError

_LIMIT=256*1024
_KEEP=100
_ID=re.compile(r"[0-9a-f]{32}\Z")
_FAILURES={"provider_error","invalid_response","budget_exceeded","interrupted","operator_cancelled","source_changed"}
_LOCAL_HINTS={
    "prepare_credentials":"Provider configuration or credentials are unavailable. Check the configured model and login.",
    "prepare_context":"The compact taxonomy alone exceeds the configured input-token budget. Increase the budget or consolidate the taxonomy.",
    "prepare_catalog":"Catalog projections need reconciliation before indexing.",
    "prepare_failed":"The batch could not be prepared. Check the selection, taxonomy budget and managed-file integrity.",
    "worker_start_failed":"The service could not launch the inference worker.",
    "writer_interrupted":"The model returned but the result could not be safely committed. Inspect the installation before retrying.",
    "invalid_envelope":"The inference response envelope or usage metadata was invalid.",
    "invalid_discovery_shape":"The classifier returned an invalid result structure or the wrong document count.",
    "invalid_structured_response":"The classifier did not satisfy the required structured output object.",
    "invalid_document_slots":"The classifier omitted required document slots or returned unexpected slots.",
    "invalid_existing_topic_number":"The classifier returned a number outside the known topic table.",
    "invalid_new_topic_document":"A new topic referenced a document outside this batch.",
    "invalid_section_membership":"Final section synthesis attempted to change already validated topic membership.",
    "invalid_new_topic":"A proposed topic had invalid fields, path, definition or aliases.",
    "duplicate_topic":"The classifier proposed a path that already exists or was proposed twice.",
    "missing_parent":"A proposed topic has a missing parent in the taxonomy.",
    "unknown_assignment":"The classifier referenced a topic absent from the existing taxonomy and its new-topic definitions. Retry with fewer documents per batch or a more capable model.",
    "ambiguous_assignment":"A returned topic label, alias or formatted path matches multiple topics. The classifier must use an exact canonical path.",
    "invalid_topic_reference":"The classifier returned an invalid topic reference; assignments must be nonempty strings.",
    "invalid_document_structure":"A classifier document result is missing fields or has an invalid topics list.",
    "unused_topic":"The classifier proposed a topic not used by any supplied document or assigned descendant.",
    "invalid_assignment":"The classifier returned invalid or duplicate assignments.",
    "invalid_version":"The classifier returned an unexpected or duplicate source version.",
    "invalid_summary":"A topic definition or source summary violated the single-line text or size contract.",
    "invalid_classification":"The classification result failed validation.",
    "invalid_consolidation":"The merge proposal failed taxonomy validation.",
    "invalid_dossier":"The dossier response failed structure or source-citation validation.",
    "publication_failed":"The classification committed, but publishing the managed note failed. Retry publication without reindexing.",
}
_DISCOVERY_MESSAGES={
    "invalid semantic discovery response":"invalid_discovery_shape",
    "invalid structured classifier response":"invalid_structured_response",
    "invalid structured document slots":"invalid_document_slots",
    "invalid structured document result":"invalid_document_structure",
    "invalid existing topic number":"invalid_existing_topic_number",
    "invalid structured new topic":"invalid_new_topic",
    "invalid new topic document number":"invalid_new_topic_document",
    "section synthesis must not change topic membership":"invalid_section_membership",
    "invalid proposed topic":"invalid_new_topic",
    "invalid topic ID":"invalid_new_topic",
    "invalid topic path":"invalid_new_topic",
    "invalid topic aliases":"invalid_new_topic",
    "duplicate or existing proposed topic":"duplicate_topic",
    "duplicate topic ID or path":"duplicate_topic",
    "missing parent topic":"missing_parent",
    "invalid semantic document topics":"unknown_assignment",
    "invalid semantic document structure":"invalid_document_structure",
    "invalid semantic topic reference":"invalid_topic_reference",
    "ambiguous semantic topic reference":"ambiguous_assignment",
    "unused proposed topic":"unused_topic",
    "invalid classification batch":"invalid_discovery_shape",
    "invalid classification result":"invalid_assignment",
    "invalid or duplicate topic assignments":"invalid_assignment",
    "unexpected or duplicate source version":"invalid_version",
    "invalid source version ID":"invalid_version",
    "unknown topic assignment":"unknown_assignment",
    "invalid semantic text":"invalid_summary",
    "semantic text must be a single line":"invalid_summary",
}


def local_detail(code: str) -> dict:
    return {"diagnostic_code":code,"diagnostic_hint":_LOCAL_HINTS[code]} if code in _LOCAL_HINTS else {}


def sanitize(value: object) -> dict:
    if not isinstance(value,dict):
        return {}
    detail=ProviderError.sanitize(value)
    code=value.get("diagnostic_code")
    if isinstance(code,str):
        detail.update(local_detail(code))
    return detail


def validation_detail(exc: Exception, stage: str) -> dict:
    # Match exact constant messages from local validators, never copy arbitrary
    # exception text. Other failures retain a safe stage-specific category.
    if stage=="envelope":
        return local_detail("invalid_envelope")
    if stage=="consolidation":
        return local_detail("invalid_consolidation")
    if stage=="dossier":
        return local_detail("invalid_dossier")
    return local_detail(_DISCOVERY_MESSAGES.get(str(exc),"invalid_classification"))


def prepare_detail(exc: Exception, stage: str) -> dict:
    if stage=="credentials":
        return local_detail("prepare_credentials")
    if stage=="publication":
        return local_detail("publication_failed")
    if str(exc)=="taxonomy alone exceeds input budget; consolidate or increase budget":
        return local_detail("prepare_context")
    if str(exc)=="reconcile missing catalog projections before indexing":
        return local_detail("prepare_catalog")
    return local_detail("prepare_failed")


def _path(library,collection: str) -> Path:
    return library.installation.state/("semantic-diagnostics-"+validate_collection_id(collection)+".json")


def _read(library,collection: str) -> dict:
    path=_path(library,collection)
    if not os.path.lexists(path):
        return {}
    try:
        data=json.loads(read_regular(path,_LIMIT))
        if not isinstance(data,dict):
            return {}
        return {job:{"error_code":entry["error_code"],"detail":sanitize(entry.get("detail"))}
                for job,entry in data.items()
                if _ID.fullmatch(job) and isinstance(entry,dict) and
                   isinstance(entry.get("error_code"),str) and entry["error_code"] in _FAILURES}
    except (CoreError,OSError,ValueError,TypeError):
        return {}


def record(library,collection: str,job_id: str,detail: object) -> None:
    """Best-effort diagnostics, written only by the authorized registry writer."""
    safe=sanitize(detail)
    if not safe or not _ID.fullmatch(job_id):
        return
    require_collection_writable(library.db,collection)
    row=library.db.execute("SELECT state,error_code FROM semantic_jobs WHERE collection=? AND id=?",
                           (collection,job_id)).fetchone()
    if not row or row["state"]!="failed" or row["error_code"] not in _FAILURES:
        return
    try:
        values=_read(library,collection)
        values.pop(job_id,None)
        values[job_id]={"error_code":row["error_code"],"detail":safe}
        values=dict(list(values.items())[-_KEEP:])
        blob=json.dumps(values,ensure_ascii=True,separators=(",",":")).encode()
        if len(blob)>_LIMIT:
            raise ValueError("diagnostic budget")
        path=_path(library,collection)
        fd,name=tempfile.mkstemp(prefix=".semantic-diagnostics-",dir=path.parent)
        temp=Path(name)
        try:
            with os.fdopen(fd,"wb") as stream:
                stream.write(blob);stream.flush();os.fsync(stream.fileno())
            os.replace(temp,path)
            fsync_dir(path.parent)
        finally:
            temp.unlink(missing_ok=True)
    except (CoreError,OSError,ValueError,TypeError):
        # A diagnostic write failure must not replay or unsettle a paid job.
        logging.getLogger(__name__).warning("Could not retain semantic job diagnostics")


def _elapsed_seconds(start: str, end: str | None, now: datetime) -> float | None:
    """Registry wall time to settlement, not provider generation time."""
    try:
        seconds=((datetime.fromisoformat(end) if end else now)-datetime.fromisoformat(start)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None
    return round(seconds,3) if seconds>=0 else None


def recent_throughput(jobs: list[dict]) -> list[dict]:
    """Weighted rate across recent successful classification batches, by model.

    Counts use retained registry job items, not the current classification
    projection. A section-only batch consumes time but indexes zero sources.
    """
    models={}
    for job in jobs:
        if job["kind"]!="classify" or job["state"]!="succeeded":
            continue
        elapsed=job["elapsed_seconds"]
        if elapsed is None or elapsed<=0:
            continue
        model=job["model"]
        stats=models.setdefault(model,{"model":model,"batches":0,"indexed":0,"section_batches":0,"elapsed_seconds":0.0})
        stats["batches"]+=1
        stats["indexed"]+=job["indexed_count"]
        stats["section_batches"]+=int(job["section_mode"]=="section")
        stats["elapsed_seconds"]+=elapsed
    for stats in models.values():
        elapsed=stats["elapsed_seconds"]
        stats["documents_per_minute"]=round(60*stats["indexed"]/elapsed,3)
        stats["elapsed_seconds"]=round(elapsed,3)
        stats["average_batch_seconds"]=round(elapsed/stats["batches"],3)
    return list(models.values())


def recent_contract(jobs: list[dict]) -> list[dict]:
    """Protocol adherence among settled classification calls, not topic quality."""
    models={}
    for job in jobs:
        if job["kind"]!="classify" or job["state"] not in {"succeeded","failed"}:
            continue
        stats=models.setdefault(job["model"],{"model":job["model"],"validated":0,
                                               "invalid":0,"other_failed":0})
        if job["state"]=="succeeded":
            stats["validated"]+=1
        elif job.get("error_code")=="invalid_response" or job.get("provider_detail") in {
                "provider_invalid_response","codex_invalid_response"}:
            stats["invalid"]+=1
        else:
            stats["other_failed"]+=1
    for stats in models.values():
        checked=stats["validated"]+stats["invalid"]
        stats["validation_percent"]=round(100*stats["validated"]/checked,1) if checked else None
    return list(models.values())


def recent_jobs(library,actor,collection: str,*,limit: int=20) -> list[dict]:
    actor.require(collection)
    if not actor.can_manage_identity:
        raise CoreError("semantic diagnostics require owner access")
    details=_read(library,collection)
    items=[]
    now=datetime.now(timezone.utc)
    for row in library.db.execute("""SELECT j.id,j.kind,j.model,j.state,j.created_at,j.finished_at,
        j.input_tokens,j.output_tokens,j.cost,j.error_code,
        (SELECT count(*) FROM semantic_job_items i WHERE i.collection=j.collection AND i.job_id=j.id) AS document_count,
        (SELECT count(*) FROM semantic_reindex_results rp WHERE rp.collection=j.collection AND rp.job_id=j.id AND rp.state<>'running') AS reindex_count,
        (SELECT p.mode FROM semantic_sections p WHERE p.collection=j.collection AND p.job_id=j.id) AS section_mode
        FROM semantic_jobs j WHERE j.collection=? ORDER BY j.created_at DESC,j.id LIMIT ?""",(collection,limit)):
        value=dict(row)
        elapsed=_elapsed_seconds(value["created_at"],value["finished_at"],now)
        value["elapsed_seconds"]=elapsed
        count=None
        if value["kind"]=="classify":
            count=(value["document_count"] if value["state"]=="succeeded" and value["section_mode"]!="section" else 0)
        value["indexed_count"]=count
        value["documents_per_minute"]=(round(60*count/elapsed,3)
            if count is not None and value["state"]=="succeeded" and elapsed is not None and elapsed>0 else None)
        extra=details.get(value["id"])
        if extra and value["state"]=="failed" and extra["error_code"]==value["error_code"]:
            value.update(extra["detail"])
        items.append(value)
    return items
