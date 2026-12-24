"""Opt-in automatic semantic indexing under the existing service writer.

One bounded daemon worker makes text-only inference requests. It receives
plain in-memory payloads, never a Library/SQLite connection. The service's
original writer prepares, fences, commits and publishes all results.
"""
from __future__ import annotations

from concurrent.futures import Future
from functools import partial
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Thread
from time import monotonic
from uuid import uuid4

from .catalog import Catalog,Selection
from .collections import local_collection_actor, require_collection_writable, validate_collection_id
from .filesystem import read_regular, fsync_dir
from .commands import Actor, Conflict, CoreError
from . import semantic_pipeline as pipeline
from .semantic_provider import infer, key_for, parse_model, ProviderError
from . import semantic_diagnostics as diagnostics
from .semantic_registry import SemanticRegistry


MANUAL_CONFIG_LIMIT = 64 * 1024


def _manual_config_path(state: Path, collection: str) -> Path:
    return state/("manual-index-"+validate_collection_id(collection)+".json")


def _validate_manual_config(value: object) -> dict:
    if not isinstance(value,dict) or set(value)!={"model","selector","max_input_tokens",
            "max_output_tokens","max_documents","max_sources","max_batches"}:
        raise ValueError("invalid manual indexing configuration")
    parse_model(value["model"])
    selector=value["selector"]
    if not isinstance(selector,dict) or set(selector)!=set(asdict(Selection())):
        raise ValueError("invalid manual indexing selection")
    for name in ("author","tags","kind","topics"):
        if not isinstance(selector[name],(list,tuple)) or any(not isinstance(x,str) for x in selector[name]):
            raise ValueError("invalid manual indexing selection")
    if selector["topics"]:
        raise ValueError("invalid manual indexing selection")
    Selection(**selector)
    for key,low,high in (("max_input_tokens",4000,100000),("max_output_tokens",1024,16384),
                         ("max_documents",1,128),("max_sources",1,2147483647),("max_batches",1,100)):
        n=value[key]
        if n is None and key in {"max_sources","max_batches"}:
            continue
        if type(n) is not int or not low<=n<=high:
            raise ValueError("invalid manual indexing limits")
    return value


def last_manual_config(state: Path, collection: str) -> dict | None:
    """Host-local preferences only: no credentials or permission to start."""
    path=_manual_config_path(state,collection)
    if not os.path.lexists(path):
        return None
    try:
        return _validate_manual_config(json.loads(read_regular(path,MANUAL_CONFIG_LIMIT)))
    except (CoreError,OSError,TypeError,ValueError,KeyError,RecursionError):
        # A damaged optional preference must not hide indexing status.
        return None


def _save_manual_config(state: Path, collection: str, value: dict) -> None:
    data=json.dumps(_validate_manual_config(value),ensure_ascii=True,sort_keys=True,
                    separators=(",",":"),allow_nan=False).encode()
    if len(data)>MANUAL_CONFIG_LIMIT:
        raise ValueError("manual indexing configuration exceeds byte budget")
    target=_manual_config_path(state,collection)
    fd,name=tempfile.mkstemp(prefix=".manual-index-",dir=state)
    temp=Path(name)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(data);stream.flush();os.fsync(stream.fileno())
        os.replace(temp,target)
        fsync_dir(state)
    finally:
        temp.unlink(missing_ok=True)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _write(db: sqlite3.Connection, actor: Actor, collection: str) -> None:
    actor.require(collection, save=True)
    if not actor.can_manage_identity:
        raise CoreError("semantic schedule requires owner access")
    require_collection_writable(db, collection)


def status(db: sqlite3.Connection, actor: Actor, collection: str) -> dict | None:
    actor.require(collection)
    row = db.execute("SELECT * FROM semantic_schedules WHERE collection=?", (collection,)).fetchone()
    if row is None:
        return None
    return {**dict(row), "enabled": bool(row["enabled"]), "selector": json.loads(row["selector"])}


def configure(db: sqlite3.Connection, actor: Actor, collection: str, expected_revision: int,
              selection: Selection, model: str, *, all_sources: bool = False,
              interval_seconds: int = 60, max_input_tokens: int = 40000,
              max_output_tokens: int = 16384, max_documents: int = 64,
              max_batches_per_day: int = 10) -> dict:
    _write(db, actor, collection)
    parse_model(model)
    if (selection == Selection()) != all_sources:
        raise ValueError("explicitly select --all or at least one source filter, not both")
    for value, low, high in ((interval_seconds, 10, 86400), (max_input_tokens, 4000, 100000),
                             (max_output_tokens, 1024, 16384), (max_documents, 1, 128),
                             (max_batches_per_day, 1, 100)):
        if type(value) is not int or not low <= value <= high:
            raise ValueError("invalid semantic schedule limits")
    prior = status(db, actor, collection)
    revision = prior["revision"] if prior else 0
    if expected_revision != revision or prior and prior["enabled"]:
        raise Conflict("pause and reload semantic schedule before configuring")
    selector = json.dumps(asdict(selection), sort_keys=True, ensure_ascii=True)
    with db:
        db.execute("""INSERT INTO semantic_schedules
            (collection,revision,enabled,model,selector,interval_seconds,max_input_tokens,
             max_output_tokens,max_documents,max_batches_per_day,last_status)
            VALUES (?,?,0,?,?,?,?,?,?,?,'configured')
            ON CONFLICT(collection) DO UPDATE SET revision=excluded.revision,model=excluded.model,
            selector=excluded.selector,interval_seconds=excluded.interval_seconds,
            max_input_tokens=excluded.max_input_tokens,max_output_tokens=excluded.max_output_tokens,
            max_documents=excluded.max_documents,max_batches_per_day=excluded.max_batches_per_day,
            last_status='configured'""",
            (collection, revision+1, model, selector, interval_seconds, max_input_tokens,
             max_output_tokens, max_documents, max_batches_per_day))
    return status(db, actor, collection)


def control(db: sqlite3.Connection, actor: Actor, collection: str, expected_revision: int, *,
            enable: bool, allow_hosted: bool = False, now: datetime | None = None,
            installation_state: Path | None = None) -> dict:
    _write(db, actor, collection)
    row = status(db, actor, collection)
    if row is None or row["revision"] != expected_revision:
        raise Conflict("semantic schedule changed; reload before controlling")
    if enable and not allow_hosted:
        raise CoreError("resuming automatic indexing requires explicit hosted consent")
    if row["enabled"] == enable:
        return row
    if enable:
        if db.execute("SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",
                      (collection,)).fetchone():
            raise Conflict("settle the existing semantic job before resuming")
        key_for(row["model"], installation_state)
        with db:
            db.execute("""UPDATE semantic_schedules SET enabled=1,revision=revision+1,
                due_at=?,last_status='ready' WHERE collection=?""", (_stamp(now or _now()), collection))
    else:
        with db:
            # The HTTP request may already have been sent. Fence its result;
            # do not claim the provider call itself was cancelled/refunded.
            if row["active_job_id"]:
                db.execute("""UPDATE semantic_jobs SET state='cancelled',error_code='operator_cancelled',finished_at=?
                    WHERE collection=? AND id=? AND state='running'""",
                    (_stamp(now or _now()), collection, row["active_job_id"]))
            db.execute("""UPDATE semantic_schedules SET enabled=0,revision=revision+1,
                due_at=NULL,active_job_id=NULL,last_status='paused' WHERE collection=?""", (collection,))
    return status(db, actor, collection)


def recover_interrupted(db: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """Only called on service startup. Never retry a possibly paid request."""
    stamp = _stamp(now or _now())
    rows = db.execute("""SELECT collection,active_job_id FROM semantic_schedules
        WHERE active_job_id IS NOT NULL""").fetchall()
    for row in rows:
        require_collection_writable(db, row["collection"])
        with db:
            db.execute("""UPDATE semantic_jobs SET state='failed',error_code='interrupted',finished_at=?
                WHERE collection=? AND id=? AND state='running'""",
                (stamp,row["collection"],row["active_job_id"]))
            db.execute("""UPDATE semantic_schedules SET enabled=0,revision=revision+1,
                due_at=NULL,active_job_id=NULL,last_status='interrupted' WHERE collection=?""", (row["collection"],))
    return len(rows)


@dataclass
class Flight:
    collection: str
    revision: int | None
    job_id: str
    result: Future
    kind: str = "classify"
    max_documents: int = 64


@dataclass
class ManualRun:
    """Service-lifetime plan; actual model jobs remain durable in SQLite."""
    id: str
    collection: str
    model: str
    selection: Selection
    versions: set[str]
    selected: int
    max_batches: int | None
    max_documents: int
    max_input_tokens: int
    max_output_tokens: int
    started_at: str
    started_monotonic: float
    attempted: int = 0
    completed: int = 0
    indexed: int = 0
    section_batches: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    input_measured_batches: int = 0
    output_measured_batches: int = 0
    job_id: str | None = None
    last_job_id: str | None = None
    stop_requested: bool = False
    refresh: bool = False


@dataclass(frozen=True)
class FailedInference:
    detail: dict


def _infer(future: Future, provider, model: str, payload: dict, max_output_tokens: int, system: str) -> None:
    # The worker receives no DB or service handle. Only the provider reads its key.
    try:
        value = provider(model, system, payload, max_output_tokens=max_output_tokens)
        future.set_result(asdict(value))
    except ProviderError as exc:
        future.set_result(FailedInference(exc.detail() or ProviderError("inference failed",detail_code="provider_internal_error").detail()))
    except Exception:
        future.set_result(FailedInference(ProviderError("inference failed",detail_code="provider_internal_error").detail()))


class Scheduler:
    def __init__(self, library, *, provider=None, clock=_now, elapsed_clock=monotonic):
        self.library = library
        self.db = library.db
        self.provider = provider
        self.clock = clock
        self.elapsed_clock = elapsed_clock
        self.flight: Flight | None = None
        self.manual_flight: Flight | None = None
        self.manual_run: ManualRun | None = None
        # Replace whole public snapshots under the writer. HTTP snapshot
        # readers may copy these dictionaries, but never touch the writer DB.
        self._manual_reports: dict[str,dict] = {}

    def _manual_snapshot(self, report: dict) -> dict:
        # HTTP readers never access the writer connection or mutable ManualRun.
        # Only the monotonic clock advances between published batch reports.
        value=dict(report)
        started=value.pop("_started_monotonic")
        active=value["state"] in {"running","stopping"}
        elapsed=max(0.0,self.elapsed_clock()-started) if active else value["elapsed_seconds"]
        value["elapsed_seconds"]=round(elapsed,3)
        value["documents_per_minute"]=round(60*value["indexed"]/elapsed,3) if elapsed>0 else None
        value["estimated_remaining_seconds"]=None
        # With a call limit or requested stop, the full scope may not complete.
        if (active and value["state"]=="running" and value["max_batches"] is None
                and 0<value["indexed"]<value["selected"] and elapsed>0):
            value["estimated_remaining_seconds"]=round(elapsed*(value["selected"]-value["indexed"])/value["indexed"],1)
        return value

    def manual_status(self, actor: Actor, collection: str) -> dict | None:
        actor.require(collection)
        report=self._manual_reports.get(collection)
        return self._manual_snapshot(report) if report is not None else None

    def _report_manual(self, run: ManualRun, state: str, reason: str | None=None, *, detail: dict | None=None) -> dict:
        active=state in {"running","stopping"}
        report={"run_id":run.id,"state":state,"reason":reason,"model":run.model,
                "selected":run.selected,"indexed":run.indexed,"refresh":run.refresh,"attempted_batches":run.attempted,
                "completed_batches":run.completed,"section_batches":run.section_batches,"max_batches":run.max_batches,
                "max_documents":run.max_documents,"job_id":run.job_id,"last_job_id":run.last_job_id,
                "started_at":run.started_at,"finished_at":None if active else _stamp(self.clock()),
                "_started_monotonic":run.started_monotonic,
                "elapsed_seconds":max(0.0,self.elapsed_clock()-run.started_monotonic),
                "input_tokens":run.input_tokens if run.input_measured_batches else None,
                "output_tokens":run.output_tokens if run.output_measured_batches else None,
                "input_measured_batches":run.input_measured_batches,
                "output_measured_batches":run.output_measured_batches,
                "stop_requested":run.stop_requested,**diagnostics.sanitize(detail)}
        self._manual_reports[run.collection]=report
        if not active:
            self.manual_run=None
        return self._manual_snapshot(report)

    def stop_manual(self, actor: Actor, collection: str, run_id: str, *, cancel_current: bool=False) -> dict:
        """Stop this exact run, optionally discarding its in-flight result.

        The writer binds cancellation to the run rather than a job ID that
        could change while the operator is confirming the action.
        """
        _write(self.db,actor,collection)
        run=self.manual_run
        if run is None or (run.collection,run.id)!=(collection,run_id):
            raise Conflict("manual indexing run changed; refresh status")
        if cancel_current and run.job_id is not None:
            row=self.db.execute("SELECT state FROM semantic_jobs WHERE collection=? AND id=?",
                                (collection,run.job_id)).fetchone()
            if row is not None and row["state"]=="running":
                SemanticRegistry(self.db).cancel(actor,collection,run.job_id)
        run.stop_requested=True
        reason="operator_cancelled" if cancel_current else "operator_stop"
        if run.job_id is None:
            return self._report_manual(run,"stopped",reason)
        return self._report_manual(run,"stopping",reason)

    def _next_manual(self, run: ManualRun, actor: Actor) -> dict:
        if run.stop_requested:
            return self._report_manual(run,"stopped","operator_stop")
        if run.max_batches is not None and run.attempted>=run.max_batches:
            return self._report_manual(run,"completed","batch_limit")
        if not run.versions:
            return self._report_manual(run,"completed","scope_exhausted")
        prepared=None
        stage="credentials"
        try:
            # Credentials and the actual source version are rechecked for each
            # call. New captures or revisions are excluded by the snapshot.
            key_for(run.model, self.library.installation.state)
            stage="publication"
            if SemanticRegistry(self.db).status(actor,run.collection)["pending_publication"]:
                publication=pipeline.publish_pending(self.library,actor,run.collection,limit=128)
                if publication["failures"]:
                    return self._report_manual(run,"failed","publication_failed",
                                               detail=diagnostics.local_detail("publication_failed"))
                if publication["pending"]:
                    # Drain bounded local work on subsequent ticks before
                    # authorizing another model call.
                    return self._report_manual(run,"running")
            stage="prepare"
            prepared=pipeline.prepare(self.library,actor,run.collection,run.selection,run.model,
                max_input_tokens=run.max_input_tokens,max_documents=run.max_documents,
                version_ids=tuple(sorted(run.versions)),refresh=run.refresh)
        except (CoreError,ValueError,OSError) as exc:
            return self._report_manual(run,"failed","publication_failed" if stage=="publication" else "prepare_failed",
                                       detail=diagnostics.prepare_detail(exc,stage))
        if prepared["batch"] is None:
            blocked=bool(prepared["oversized"] or prepared["scan_limited"])
            state="blocked" if blocked or run.refresh else "completed"
            reason="blocked_sources" if blocked else "snapshot_changed"
            report=self._report_manual(run,state,reason)
            # Keep blocked-source diagnostics visible to status polling even
            # after the in-memory manual run has settled.
            self._manual_reports[run.collection].update(oversized=prepared["oversized"],
                                                        scan_limited=prepared["scan_limited"])
            return {**report,"oversized":prepared["oversized"],"scan_limited":prepared["scan_limited"]}
        run.attempted+=1
        run.job_id=prepared["batch"]["id"]
        run.last_job_id=run.job_id
        self._launch(run.collection,None,run.job_id,"classify",run.model,prepared["payload"],
                     pipeline.SYSTEM,run.max_output_tokens,run.max_documents)
        return {**self._report_manual(run,"running"),"kind":"classify",
                "estimated_input_tokens":prepared["estimated_input_tokens"]}

    def _launch(self, collection: str, revision: int|None, job_id: str, kind: str,
                model: str, payload: dict, system: str, max_output_tokens: int, max_documents: int) -> None:
        manual=revision is None
        if (self.manual_flight if manual else self.flight) is not None:
            raise Conflict("semantic service worker is busy")
        future=Future()
        flight=Flight(collection,revision,job_id,future,kind,max_documents)
        if manual:
            self.manual_flight=flight
        else:
            self.flight=flight
        try:
            invoke=partial(infer,installation_state=self.library.installation.state)
            provider=self.provider if self.provider is not None else (
                partial(pipeline.infer_classification,provider=invoke) if kind=="classify" else invoke)
            Thread(target=_infer,args=(future,provider,model,payload,max_output_tokens,system),
                   daemon=True,name="docsrc-semantic-inference").start()
        except RuntimeError:
            future.set_result(FailedInference(diagnostics.local_detail("worker_start_failed")))

    def start_manual(self, actor: Actor, collection: str, kind: str, model: str, *,
                     max_input_tokens: int, max_output_tokens: int, max_documents: int=64,
                     selection: Selection=Selection(),topic: str|None=None,author: str|None=None,
                     max_batches: int|None=1,max_sources: int|None=None,
                     selected_versions: tuple[tuple[str,str],...] | None=None) -> dict:
        """Explicit owner-triggered job with its own bounded inference slot."""
        from . import semantic_consolidation as consolidation,semantic_dossiers as dossiers
        actor.require(collection,save=True)
        if not actor.can_manage_identity:
            raise CoreError("manual semantic jobs require owner access")
        require_collection_writable(self.db,collection)
        if self.manual_flight is not None or self.manual_run is not None:
            raise Conflict("semantic service worker is busy; inspect indexing status")
        if not 1024<=max_output_tokens<=16384:
            raise ValueError("invalid output budget")
        if selected_versions is not None and kind!="classify":
            raise ValueError("selected versions require a classification job")
        if kind=="classify":
            parse_model(model)
            if (max_batches is not None and (type(max_batches) is not int or not 1<=max_batches<=100)
                    or type(max_documents) is not int or not 1<=max_documents<=128
                    or type(max_input_tokens) is not int or not 4000<=max_input_tokens<=100000):
                raise ValueError("invalid manual indexing limits")
            # Do not reserve a second inference run while this collection has
            # an external CLI job or a resumed recurring schedule.
            if self.db.execute("SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",(collection,)).fetchone():
                raise Conflict("settle the running semantic job before starting another")
            configured=status(self.db,actor,collection)
            if configured and configured["enabled"]:
                raise Conflict("pause recurring indexing before starting a manual run")
            started_at,started_monotonic=_stamp(self.clock()),self.elapsed_clock()
            catalog=Catalog(self.library)
            refresh=selected_versions is not None
            if refresh:
                # Bind exactly the selected current versions. Do not change
                # the saved ordinary indexing model or scope.
                if (selection!=Selection() or max_sources is not None or max_batches is not None
                        or not 1<=len(selected_versions)<=100
                        or len({sid for sid,_ in selected_versions})!=len(selected_versions)
                        or len({vid for _,vid in selected_versions})!=len(selected_versions)):
                    raise ValueError("select 1–100 distinct source versions for reindexing")
                versions={vid for _,vid in selected_versions}
                rows=catalog.rows(actor,Selection(),collection,limit=len(versions),
                                  version_ids=tuple(sorted(versions)))
                if {(r["document_id"],r["version_id"]) for r in rows}!=set(selected_versions):
                    raise Conflict("selected source versions changed or are unavailable; refresh Library")
                # Explicit refresh can supersede an earlier pending result.
                # Leave that result in place until a validated replacement
                # commits, so a failed or cancelled retry loses no review.
                indexed=sum(r["semantic_summary"] is not None for r in rows)
                scope={"matched":len(rows),"indexed":indexed,"unindexed":len(rows)-indexed,
                       "catalog_missing":catalog.missing_count(actor,collection)}
            else:
                scope=catalog.indexing_scope(actor,selection,collection,snapshot=True,max_sources=max_sources)
                versions=set(scope.pop("versions"))
            if scope["catalog_missing"]:
                raise CoreError("reconcile missing catalog projections before indexing")
            if not refresh:
                _save_manual_config(self.library.installation.state,collection,{
                    "model":model,"selector":asdict(selection),"max_input_tokens":max_input_tokens,
                    "max_output_tokens":max_output_tokens,"max_documents":max_documents,
                    "max_sources":max_sources,"max_batches":max_batches})
            if not versions:
                # All classifications may already exist after a crash
                # between commit and publication. No inference is needed.
                if SemanticRegistry(self.db).status(actor,collection)["pending_publication"]:
                    publication=pipeline.publish_pending(self.library,actor,collection,limit=128)
                    if publication["failures"] or publication["pending"]:
                        return {"state":"failed" if publication["failures"] else "idle",
                                "reason":"publication_failed" if publication["failures"] else "publication_pending",
                                "scope":scope,"publication":publication,"oversized":[],"scan_limited":False}
                return {"state":"idle","reason":"no_matching_sources" if not scope["matched"] else "already_indexed",
                        "scope":scope,"oversized":[],"scan_limited":False}
            run=ManualRun(uuid4().hex,collection,model,selection,versions,len(versions),max_batches,
                          max_documents,max_input_tokens,max_output_tokens,started_at,started_monotonic,refresh=refresh)
            self.manual_run=run
            return {**self._next_manual(run,actor),"scope":scope}
        elif kind=="consolidate":
            key_for(model, self.library.installation.state)
            prepared=consolidation.prepare(self.library,actor,collection,model,max_input_tokens=max_input_tokens)
            job_id=prepared["job_id"]
            if job_id is None:
                return {"state":"idle","reason":prepared["reason"]}
            system=consolidation.SYSTEM
        elif kind=="dossier":
            prepared=dossiers.prepare(self.library,actor,collection,topic,author,model,
                max_input_tokens=max_input_tokens,max_output_tokens=max_output_tokens)
            if prepared["state"]=="cached":
                # Do not return private source text or the prepared prompt.
                return {k:v for k,v in prepared.items() if k not in {"payload","synthesis"}}
            job_id=prepared["job_id"]
            system=dossiers.SYSTEM
            try:
                key_for(model, self.library.installation.state)
            except CoreError:
                SemanticRegistry(self.db).fail(actor,collection,job_id,"provider_error")
                detail=ProviderError("configuration unavailable",detail_code="provider_configuration").detail()
                diagnostics.record(self.library,collection,job_id,detail)
                return {"state":"failed","job_id":job_id,"error_code":"provider_error",**detail}
        else:
            raise ValueError("unknown manual semantic job kind")
        self._launch(collection,None,job_id,kind,model,prepared["payload"],system,max_output_tokens,max_documents)
        return {"state":"running","job_id":job_id,"kind":kind,
                "estimated_input_tokens":prepared["estimated_input_tokens"]}

    def _finish_manual(self, flight: Flight) -> None:
        row=self.db.execute("SELECT state,error_code FROM semantic_jobs WHERE collection=? AND id=?",
                            (flight.collection,flight.job_id)).fetchone()
        run=self.manual_run
        if run is not None and (run.collection,run.job_id)!=(flight.collection,flight.job_id):
            raise Conflict("manual run and active flight disagree")
        if row is None or row["state"]!="running":
            self.manual_flight=None
            if run is not None:
                run.job_id=None
                self._report_manual(run,"stopped" if row and row["state"]=="cancelled" else "failed",
                                    row["error_code"] if row else "interrupted")
            return
        require_collection_writable(self.db,flight.collection)
        actor=local_collection_actor(self.db,flight.collection)
        value=flight.result.result()
        failure=isinstance(value,FailedInference)
        code="provider_error" if failure else "interrupted"
        detail=value.detail if failure else diagnostics.local_detail("writer_interrupted")
        publication_failed=False
        indexed=0
        try:
            if not failure:
                if flight.kind=="classify":
                    answer=pipeline.complete(self.library,actor,flight.collection,flight.job_id,value)
                    if answer["state"]=="succeeded":
                        indexed=answer["indexed"]
                        if indexed and not (run and run.refresh):
                            publication=pipeline.publish_pending(self.library,actor,flight.collection,limit=flight.max_documents)
                            publication_failed=bool(publication["failures"])
                elif flight.kind=="consolidate":
                    from .semantic_consolidation import complete
                    complete(self.library,actor,flight.collection,flight.job_id,value)
                elif flight.kind=="dossier":
                    from .semantic_dossiers import complete
                    complete(self.library,actor,flight.collection,flight.job_id,value)
        except (CoreError,OSError,ValueError):
            # Never repeat a paid request after a writer or publication failure.
            publication_failed=True
        with self.db:
            failed=self.db.execute("""UPDATE semantic_jobs SET state='failed',error_code=?,finished_at=?
                WHERE collection=? AND id=? AND state='running'""",
                (code,_stamp(self.clock()),flight.collection,flight.job_id)).rowcount
        if failed:
            diagnostics.record(self.library,flight.collection,flight.job_id,detail)
        self.manual_flight=None
        if run is None:
            return
        run.job_id=None
        settled=self.db.execute("SELECT state,error_code,input_tokens,output_tokens FROM semantic_jobs WHERE collection=? AND id=?",
                               (flight.collection,flight.job_id)).fetchone()
        if settled is None or settled["state"]!="succeeded":
            self._report_manual(run,"failed",settled["error_code"] if settled else "interrupted",
                                detail=detail if failed else None)
            return
        run.completed+=1
        run.indexed+=indexed
        run.section_batches+=int(indexed==0)
        if settled["input_tokens"] is not None:
            run.input_tokens+=settled["input_tokens"]
            run.input_measured_batches+=1
        if settled["output_tokens"] is not None:
            run.output_tokens+=settled["output_tokens"]
            run.output_measured_batches+=1
        # Section-only batches are successful paid attempts, but their
        # source version stays in the finite plan until final classification.
        if indexed:
            committed={r[0] for r in self.db.execute(
                """SELECT version_id FROM semantic_job_items WHERE collection=? AND job_id=?"""
                if run.refresh else """SELECT version_id FROM semantic_classifications WHERE collection=? AND job_id=?""",
                (flight.collection,flight.job_id))}
            run.versions.difference_update(committed)
        if publication_failed:
            self._report_manual(run,"failed","publication_failed",detail=diagnostics.local_detail("publication_failed"))
        elif run.stop_requested:
            self._report_manual(run,"stopped","operator_stop")
        elif not run.versions:
            self._report_manual(run,"completed","scope_exhausted")
        elif run.max_batches is not None and run.attempted>=run.max_batches:
            self._report_manual(run,"completed","batch_limit")
        else:
            # The next writer tick may launch another call; a stop request
            # can settle the run in the gap without spending another call.
            self._report_manual(run,"running")

    def _advance(self, row, code: str, *, pause: bool = False, tomorrow: bool = False) -> None:
        require_collection_writable(self.db,row["collection"])
        now = self.clock().astimezone(timezone.utc)
        due = (now.replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)
               if tomorrow else now+timedelta(seconds=row["interval_seconds"]))
        with self.db:
            self.db.execute("""UPDATE semantic_schedules SET enabled=?,due_at=?,active_job_id=NULL,
                last_status=?,revision=revision+? WHERE collection=? AND revision=?""",
                (0 if pause else 1,None if pause else _stamp(due),code,int(pause),
                 row["collection"],row["revision"]))

    def _settle_failure(self, row, job_id: str, code: str, *, detail: dict|None=None) -> None:
        # Even if note publication/recovery is fenced, stopping paid work
        # must remain possible. Do not disturb an already settled job.
        require_collection_writable(self.db,row["collection"])
        with self.db:
            failed=self.db.execute("""UPDATE semantic_jobs SET state='failed',error_code=?,finished_at=?
                WHERE collection=? AND id=? AND state='running'""",
                (code,_stamp(self.clock()),row["collection"],job_id)).rowcount
        if failed and detail:
            diagnostics.record(self.library,row["collection"],job_id,detail)
        self._advance(row,code,pause=True)

    def _finish(self) -> None:
        flight = self.flight
        if flight is None or not flight.result.done():
            return
        # Keep the completed future available until the writer settles it;
        # transient DB failures do not trigger another provider request.
        row = self.db.execute("SELECT * FROM semantic_schedules WHERE collection=?",
                              (flight.collection,)).fetchone()
        if (row is None or not row["enabled"] or row["revision"] != flight.revision
                or row["active_job_id"] != flight.job_id):
            self.flight = None
            return
        require_collection_writable(self.db,flight.collection)
        actor = local_collection_actor(self.db,flight.collection)
        job = self.db.execute("SELECT state,error_code FROM semantic_jobs WHERE collection=? AND id=?",
                              (flight.collection,flight.job_id)).fetchone()
        if job is None:
            self._advance(row,"interrupted",pause=True)
        elif job["state"]=="cancelled":
            changed = job["error_code"]=="source_changed"
            self._advance(row,"source_changed" if changed else "paused",pause=not changed)
        elif job["state"]=="failed":
            code="budget_exhausted" if job["error_code"]=="budget_exceeded" else job["error_code"]
            self._advance(row,code,pause=True)
        elif isinstance(flight.result.result(),FailedInference):
            self._settle_failure(row,flight.job_id,"provider_error",detail=flight.result.result().detail)
        else:
            try:
                if job["state"]=="running":
                    result=pipeline.complete(self.library,actor,flight.collection,flight.job_id,flight.result.result())
                    if result["state"]!="succeeded":
                        self._advance(row,"invalid_response",pause=True)
                        self.flight=None
                        return
                # Also handles a retry of the writer settlement after a
                # committed result but before publication/advance.
                publication=pipeline.publish_pending(self.library,actor,flight.collection,limit=row["max_documents"])
                if publication["failures"]:
                    self._advance(row,"publication_failed",pause=True)
                else:
                    self._advance(row,"succeeded")
            except (CoreError,ValueError,OSError):
                state=self.db.execute("SELECT state FROM semantic_jobs WHERE collection=? AND id=?",
                                      (flight.collection,flight.job_id)).fetchone()
                if state and state[0]=="running":
                    self._settle_failure(row,flight.job_id,"interrupted",detail=diagnostics.local_detail("writer_interrupted"))
                else:
                    self._advance(row,"publication_failed",pause=True)
        self.flight=None

    def tick(self) -> bool:
        """Run one bounded writer step. Never wait for network inference."""
        if self.manual_flight is not None and self.manual_flight.result.done():
            self._finish_manual(self.manual_flight)
            return True
        if self.flight is not None and self.flight.result.done():
            self._finish()
            return True
        if self.manual_run is not None and self.manual_flight is None:
            run=self.manual_run
            actor=local_collection_actor(self.db,run.collection)
            self._next_manual(run,actor)
            return True
        if self.flight is not None:
            return True
        now=self.clock().astimezone(timezone.utc)
        row=self.db.execute("""SELECT * FROM semantic_schedules
            WHERE enabled=1 AND due_at<=? AND collection NOT IN (SELECT collection FROM collection_transfers)
            AND collection<>? ORDER BY due_at,collection LIMIT 1""",
            (_stamp(now),self.manual_run.collection if self.manual_run else "")).fetchone()
        if row is None:
            return False
        collection=row["collection"]
        actor=local_collection_actor(self.db,collection)
        if row["active_job_id"]:
            # A launch failed after the durable reservation, or the service
            # stopped at that boundary. Do not attempt another external call.
            self._settle_failure(row,row["active_job_id"],"interrupted")
            return True
        day=now.date().isoformat()
        if row["usage_day"]==day and row["attempts_today"]>=row["max_batches_per_day"]:
            self._advance(row,"budget_exhausted",tomorrow=True)
            return True
        if self.db.execute("SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",(collection,)).fetchone():
            self._advance(row,"manual_job")
            return True
        try:
            key_for(row["model"], self.library.installation.state)
        except CoreError:
            self._advance(row,"missing_credential",pause=True)
            return True
        try:
            # Finish already-committed publication without another model call.
            if SemanticRegistry(self.db).status(actor,collection)["pending_publication"]:
                report=pipeline.publish_pending(self.library,actor,collection,limit=row["max_documents"])
                if report["failures"]:
                    self._advance(row,"publication_failed",pause=True)
                    return True
                if report["pending"]:
                    self._advance(row,"publication_pending")
                    return True
            prepared=pipeline.prepare(self.library,actor,collection,Selection(**json.loads(row["selector"])),
                row["model"],max_input_tokens=row["max_input_tokens"],max_documents=row["max_documents"],
                schedule=(row["revision"],day))
        except (CoreError,ValueError,OSError):
            self._advance(row,"prepare_failed",pause=True)
            return True
        if prepared["batch"] is None:
            blocked=bool(prepared["oversized"] or prepared["scan_limited"])
            self._advance(row,"blocked_sources" if blocked else "idle",pause=blocked)
            return True
        job_id=prepared["batch"]["id"]
        self._launch(collection,row["revision"],job_id,"classify",row["model"],prepared["payload"],
                     pipeline.SYSTEM,row["max_output_tokens"],row["max_documents"])
        return True
