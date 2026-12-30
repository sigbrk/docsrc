"""One foreground local service holds the installation lock for its lifetime."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass,field
from datetime import datetime,timezone
from concurrent.futures import Future,ThreadPoolExecutor
from contextvars import copy_context
from queue import Queue,Empty
from threading import Thread,Lock,Event,get_ident
from types import GeneratorType
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import signal
import sqlite3
import time
from uuid import uuid4

from docsrc.core.commands import CoreError,Conflict
from docsrc.acquisition.model_download import model_download_consent
from docsrc.connectors.registry import backend_lanes
from docsrc.connectors import archive, rate_limits
from docsrc.acquisition.backend_rates import MAX_WORKERS, worker_limit
from docsrc.acquisition.provider_read import ProviderReads, TwexPool
from docsrc.core.collections import local_installation_actor
from docsrc.connectors.scheduler import Scheduler,LeaseLost,recover_interrupted_polls
from docsrc.connectors.live import LivePolls
from docsrc.connectors.http_diagnostics import expire_connector_diagnostics
from docsrc.core.filesystem import fsync_dir,write_new
from docsrc.core.installation import open_installation, require_migration_ready
from docsrc.core.library import Library
from docsrc.core.io_steps import IO
from docsrc.core.git_backup import Backups
from docsrc.core.server_transfer import expire_workspaces
from .auth import Credentials,Sessions
from .local import DESCRIPTOR,SOCKET,LocalServer,private_file
from .http import HttpServer
from .tool_health import ToolHealth
from .capture import acquire_pending_capture_steps
from .address import listener_address
from .inbox_classification import InboxClassifications
from .source_profiles import SourceProfileCache

logger = logging.getLogger(__name__)


def backend_lane(service, index):
    return "backend:"+service+(f":{index}" if index else "")


def backend_workers(service):
    # One listing-only worker can use a free provider slot while the live
    # worker is doing intake on another provider. Network concurrency is
    # still enforced at the shared request slot, including paid fallbacks.
    width=worker_limit(service)
    return (*range(width),MAX_WORKERS) if service in archive.PREFETCH_PROVIDERS else range(width)


def backend_ready(service, index, width, active):
    if index==MAX_WORKERS:
        return all(backend_lane(service,i) in active for i in range(width))
    return index<width and (not index or backend_lane(service,index-1) in active)


def backend_steps(scheduler, actor, service, index, mutate):
    if index==MAX_WORKERS:
        return scheduler.archives.run_step(actor,backend=service,mutate=mutate,listings_only=True,include_view=False)
    return scheduler.run_due_steps(actor,backend=service,limit=1,mutate=mutate,include_view=False)


class WriterDispatch:
    """Bounded I/O lanes sharing one mutation thread.

    Polls and classifier batches reserve their own slots so a slow provider
    cannot exhaust dashboard request capacity. Only an IO callable runs off
    the writer; reservations and continuations use the same SQLite connection.
    """
    def __init__(self,db=None):
        self.ready=Event()
        self.queue=Queue()
        services=backend_lanes()
        self.network_queues={lane:Queue() for lane in ("interactive","manual-media","poll","backfill","classification","recurring","capture","cli","git-library")}
        # Workers share a FIFO within each class. A busy worker never owns
        # the next item, and an idle one can take it immediately.
        width=os.environ.get("DOCSRC_CAPTURE_WORKERS","4")
        if width not in {str(n) for n in range(1,9)}:
            raise ValueError("DOCSRC_CAPTURE_WORKERS must be between 1 and 8")
        self.capture_width=int(width)
        for lane in ("interactive","manual-media","cli","capture"):
            for index in range(1,self.capture_width):
                # Pending captures claim distinct staged rows on the writer.
                self.network_queues[f"{lane}:{index}"]=Queue() if lane=="capture" else self.network_queues[lane]
        self.network_queues.update({backend_lane(b,i):Queue() for b in services for i in backend_workers(b)})
        # Manual sweeps submit one request per service. Let the next free
        # slot take the next poll, with the same bounded input queue.
        width=max(list(services.values()).count(kind) for kind in set(services.values()))
        for index in range(1,width):
            self.network_queues[f"poll:{index}"]=self.network_queues["poll"]
        # Even a local command can yield for bulk file preparation. Give it
        # a bounded slot without tying up the short mutation queue.
        self.disk_lanes = [f"disk:{i}" for i in range(self.capture_width)]
        self.network_queues.update({lane: Queue() for lane in self.disk_lanes})
        self.bookkeeping=Queue()
        # Give every ready continuation a turn even under continuous
        # dashboard traffic. Short worker bookkeeping still goes first.
        self.turns=deque([(None,self.queue),*self.network_queues.items()])
        self.guard=Lock()
        self.closed=False
        self.owner=get_ident()
        self.db=db
        self.active={}
        self.checkpoints=set()
        self.stopping=False
        # One spare for an adapter stalled outside the HTTP transport.
        # Stalled provider reads are killed and reaped in their own lane.
        self.draining=None
        self.twex_pool=TwexPool()
        self.executor=ThreadPoolExecutor(max_workers=len(self.network_queues)+1,thread_name_prefix="docsrc-io")

    def submit(self,work,*,network=False,lane="interactive"):
        future=Future()
        queue=self.network_queues[lane] if network else self.queue
        with self.guard:
            if self.closed:
                raise Conflict("service stopping")
            if queue.qsize()>=8:
                raise Conflict("writer queue busy")
            queue.put_nowait((work,future))
            self.ready.set()
        return future

    def call(self,work,*,network=False,lane="interactive"):
        return self.submit(work,network=network,lane=lane).result()

    def mutate(self,work):
        """Short, fenced bookkeeping requested by an I/O worker."""
        if get_ident()==self.owner:
            return work()
        future=Future()
        with self.guard:
            if self.closed:
                raise Conflict("service stopping")
            self.bookkeeping.put_nowait((work,future))
            self.ready.set()
        return future.result()

    def _advance(self,steps,reply,*,lane,completed=None):
        from docsrc.core.file_work import current, FileWork, FileIO
        if completed is None:
            reply.files = FileWork()
            reply.add_done_callback(lambda future: future.files.close())
        try:
            token = current.set(reply.files)
            try:
                pending = self._resume(steps, completed)
            finally:
                current.reset(token)
            if self.stopping:
                raise Conflict("service stopping")
            if (lane is None or lane in self.disk_lanes) and not isinstance(pending, FileIO):
                raise RuntimeError("unexpected I/O suspension")
            if lane is None:
                lane = next((key for key in self.disk_lanes if key not in self.active), None)
                if lane is None:
                    raise Conflict("file workers busy")
            if lane in self.active or not isinstance(pending,IO):
                raise RuntimeError("unexpected I/O suspension")
            if self.db is not None and self.db.in_transaction:
                raise RuntimeError("cannot suspend an open mutation transaction")
            reads=None
            context=copy_context()
            if pending.deadline is not None or lane in ("poll","recurring") or lane.startswith(("backend:","poll:")):
                reads=ProviderReads(pending.deadline,self.twex_pool)
                future=self.executor.submit(context.run,reads.run,pending.work)
            else:
                future=self.executor.submit(context.run,pending.work)
            future.add_done_callback(lambda _:self.ready.set())
            self.active[lane]=(steps,reply,future,reads,pending.connector_generation)
            if pending.archive_checkpoint:
                self.checkpoints.add(lane)
        except StopIteration as done:
            reply.set_result(done.value)
        except BaseException as exc:
            steps.close()
            reply.set_exception(exc)

    @staticmethod
    def _resume(steps, completed):
        if completed is None:
            return next(steps)
        try:
            value = completed.result()
        except BaseException as exc:
            return steps.throw(exc)
        return steps.send(value)

    def _start(self,work,reply,*,lane=None):
        try:
            value=work()
            if isinstance(value,GeneratorType):
                self._advance(value,reply,lane=lane)
            else:
                reply.set_result(value)
        except BaseException as exc:
            reply.set_exception(exc)

    def cancel_connector(self,generation):
        """Reap an active read or detach a fenced worker using the bounded spare."""
        for lane,(steps,reply,completed,reads,owner) in list(self.active.items()):
            if owner!=generation or completed.done():
                continue
            if reads is not None:
                reads.cancelled.set()
                if reads.in_transport.is_set():
                    continue
            if completed.cancel() or self.draining is None:
                if not completed.cancelled():
                    self.draining=completed
                interrupted=Future()
                interrupted.set_exception(LeaseLost("connector was removed"))
                self.active[lane]=(steps,reply,interrupted,reads,owner)

    def tick(self, wake_at: float) -> None:
        self.ready.clear()
        if not self.run_one() and (remaining:=wake_at-time.monotonic())>0:
            self.ready.wait(remaining)

    def run_one(self):
        if self.draining is not None and self.draining.done():
            self.draining=None
        try:
            work,reply=self.bookkeeping.get_nowait()
        except Empty:
            pass
        else:
            self._start(work,reply)
            return True
        for _ in range(len(self.turns)):
            lane,queue=self.turns[0]
            self.turns.rotate(-1)
            active=self.active.get(lane)
            if active is not None:
                steps,reply,completed,reads,_=active
                if (reads is not None and reads.deadline is not None
                        and time.monotonic()>=reads.deadline and not completed.done()):
                    # Always cancel the GET, even while another adapter is
                    # draining. Let the worker record the failed request and
                    # reap its child before resuming the writer.
                    if reads.in_transport.is_set():
                        reads.cancelled.set()
                    elif not reads.cancelled.is_set() and self.draining is None:
                        reads.cancelled.set()
                        self.draining=completed
                        completed=Future()
                        completed.set_exception(TimeoutError("provider read exceeded poll budget"))
                if completed.done():
                    del self.active[lane]
                    self.checkpoints.discard(lane)
                    self._advance(steps,reply,lane=lane,completed=completed)
                    return True
                continue
            try:
                work,reply=queue.get_nowait()
            except Empty:
                continue
            self._start(work,reply,lane=lane)
            return True
        return False

    def _flush_checkpoints(self):
        """Finish returned archive reads without starting any more jobs.

        A worker may still be waiting on the writer to record its HTTP
        outcome. Give those continuations a bounded grace period. Unfinished
        reads leave the old durable cursor and pending entry untouched.
        """
        self.stopping=True
        until=time.monotonic()+1
        while self.checkpoints:
            for lane in list(self.checkpoints):
                steps,reply,future,_,_=self.active[lane]
                if future.done():
                    del self.active[lane]
                    self.checkpoints.remove(lane)
                    self._advance(steps,reply,lane=lane,completed=future)
            if not self.checkpoints or time.monotonic()>=until:
                break
            try:
                work,reply=self.bookkeeping.get(timeout=.01)
            except Empty:
                continue
            self._start(work,reply)

    def close(self):
        self._flush_checkpoints()
        with self.guard:
            self.closed=True
            for queue in (self.queue,self.bookkeeping,*self.network_queues.values()):
                while True:
                    try:
                        _,future=queue.get_nowait()
                    except Empty:
                        break
                    future.set_exception(Conflict("service stopping"))
        for _,_,_,reads,_ in self.active.values():
            if reads is not None:
                reads.cancelled.set()
        # File workers must finish before their workflow releases scratch.
        self.executor.shutdown(wait=True,cancel_futures=True)
        self.twex_pool.close()
        for steps,reply,_,_,_ in self.active.values():
            steps.close()
            reply.set_exception(Conflict("service stopping; inspect interrupted operation"))
        self.active.clear()
        self.checkpoints.clear()


class SchedulerHeartbeat:
    """Service-local snapshot of actual recurring scheduler checks."""
    def __init__(self):
        self._state=(None,None,None,False,None)
        self._paused=False
        self._running={}
        self._failed=set()

    def begin(self,lane="recurring") -> None:
        self._paused=False
        _,finished,_,_,error=self._state
        self._running[lane]=time.monotonic()
        self._state=(datetime.now(timezone.utc).isoformat(),finished,min(self._running.values()),True,error)

    def finish(self,failed: bool=False,lane="recurring") -> None:
        if self._paused:
            return
        started,_,_,_,_=self._state
        self._running.pop(lane,None)
        if failed:
            self._failed.add(lane)
        else:
            self._failed.discard(lane)
        self._state=(started,datetime.now(timezone.utc).isoformat(),min(self._running.values(),default=time.monotonic()),
                     bool(self._running),"scheduler_check_failed" if self._failed else None)

    def inactive(self,lane):
        if lane in self._failed:
            self.finish(False,lane)

    def pause(self) -> None:
        started,finished,_,_,_=self._state
        self._state=(started,finished,None,False,None)
        self._paused=True
        self._running.clear()
        self._failed.clear()

    def view(self, *, empty_collection: bool = False) -> dict:
        started,finished,tick,checking,error=self._state
        paused=self._paused or empty_collection
        delayed=not paused and tick is not None and time.monotonic()-tick>=60
        return {"last_check":started,"last_completed_check":finished,"checking":checking and not paused,
                "delayed":delayed,"error_code":None if paused else error,"paused":paused}


@dataclass
class Application:
    library: Library
    credentials: Credentials
    sessions: Sessions
    service_id: str
    nonce: str
    authentication: str
    semantic_scheduler: object | None = None
    connector_heartbeat: SchedulerHeartbeat=field(default_factory=SchedulerHeartbeat)
    source_profiles: SourceProfileCache=field(default_factory=SourceProfileCache)
    live_polls: LivePolls=field(default_factory=LivePolls)
    inbox_classifications: InboxClassifications | None = None
    next_video_cleanup: float = 0.0
    video_cleanup_error: str | None = None
    tool_health: ToolHealth = field(default_factory=ToolHealth)
    connector_scheduler: Scheduler | None = None
    git_backups: Backups = field(default_factory=Backups)


def serve(state: Path,port: int=8765, *, lan: str | None=None, authentication: str | None=None,
          auto_download_models: bool = True) -> None:
    bind=listener_address(lan)
    authentication=authentication or ("required" if lan is not None else "trusted")
    if authentication not in {"trusted","required"}:
        raise ValueError("invalid authentication mode")
    if not 0<=port<=65535:
        raise ValueError("invalid service port")
    # Service-side provisioning is authorized by the service operator, only
    # when an explicit transcription acquisition actually needs the model.
    # Avoid downloading weights on an unsupported/unconfigured backend.
    def approve_model() -> bool:
        return auto_download_models and shutil.which("mlx_whisper") is not None

    with model_download_consent(approve_model), open_installation(state) as (installation,db):
        require_migration_ready(installation)
        from docsrc.core.file_work import recover_scratch
        recover_scratch(installation)
        lib=Library(installation,db)
        # An interrupted provider attempt is uncertain, never requeued.
        if (db.execute("SELECT 1 FROM stage_candidates WHERE retrieval='acquiring' LIMIT 1").fetchone()
            or db.execute("SELECT 1 FROM admission_runs WHERE state='running' AND actor LIKE 'stage-classifier-%' LIMIT 1").fetchone()):
            from docsrc.core.staging import Staging
            Staging(lib).recover()
        # Only explicitly enabled connectors are due. No new provider work
        # occurs merely because an installation exists.
        recover_interrupted_polls(db)
        scheduler=Scheduler(lib)
        scheduler.live_polls.restore()
        # Recover interrupted deletions and adopt settled queued edits before
        # publishing the first connector view.
        try:
            # Finish any interrupted publication before opening the writer
            # queue. Recovery can need bytes from a previous process.
            lib.recover()
            scheduler.settle_pending_configurations(local_installation_actor(db))
        except (CoreError, OSError, ValueError, sqlite3.Error) as exc:
            logger.warning("Pending connector work needs recovery (exception=%s)",type(exc).__name__)
        from docsrc.core.semantic_schedule import Scheduler as SemanticScheduler,recover_interrupted
        recover_interrupted(db)
        semantic_scheduler=SemanticScheduler(lib)
        from docsrc.core.source_directory import backfill_source_names
        backfill_source_names(db)
        credentials=Credentials(db)
        inbox_classifications=InboxClassifications(lib)
        app=Application(lib,credentials,Sessions(credentials,trusted=authentication=="trusted"),
                        uuid4().hex,secrets.token_urlsafe(32),authentication,semantic_scheduler,
                        source_profiles=SourceProfileCache(installation),
                        live_polls=scheduler.live_polls,inbox_classifications=inbox_classifications,connector_scheduler=scheduler)
        scheduler.twitter_counts=app.source_profiles.twitter_counts
        descriptor=installation.state/DESCRIPTOR
        socket_path=installation.state/SOCKET
        for path,is_socket in ((descriptor,False),(socket_path,True)):
            if os.path.lexists(path):
                private_file(path,socket_file=is_socket)
                path.unlink()
                fsync_dir(path.parent)
        # The operating-system writer lock proves no old service is active.
        http=None
        listener=None
        dispatch=WriterDispatch(db)
        local=None
        published=False
        stop=False
        def shutdown(signum,frame):
            nonlocal stop
            stop=True
        previous={sig:signal.signal(sig,shutdown) for sig in (signal.SIGTERM,signal.SIGINT)}
        transfer_cleanup=ThreadPoolExecutor(max_workers=1,thread_name_prefix="docsrc-transfer-expiry")
        try:
            http=HttpServer((bind,port),app,dispatch=dispatch)
            local=LocalServer(socket_path,app,dispatch)
            info={"protocol":1,"service_id":app.service_id,"installation_id":installation.id,
                  "http_origin":http.origin,"socket":SOCKET,"nonce":app.nonce}
            write_new(descriptor,json.dumps(info,sort_keys=True).encode())
            published=True
            listener=Thread(target=http.serve_forever,kwargs={"poll_interval":0.1},
                            name="docsrc-http-listener",daemon=True)
            listener.start()
            if lan is not None:
                logger.warning("LAN HTTP is unencrypted; use only a trusted private network")
            if lan is not None and authentication=="trusted":
                logger.warning("Every reachable peer has trusted owner access")
            logger.info("Listening on port %d (authentication=%s)",http.server_port,authentication)
            next_maintenance=0.0
            failed_lanes: set[str] = set()

            def report_lane(lane: str, error: BaseException | None) -> None:
                if error is not None and lane not in failed_lanes:
                    failed_lanes.add(lane)
                    logger.warning("Background work delayed (lane=%s exception=%s)",lane,type(error).__name__)
                elif error is None and lane in failed_lanes:
                    failed_lanes.remove(lane)
                    logger.info("Background work resumed (lane=%s)",lane)
            def recurring():
                nonlocal next_maintenance
                if time.monotonic()>=next_maintenance:
                    from docsrc.core.transient import maintain_steps
                    try:
                        expire_connector_diagnostics(db,scheduler.clock())
                        scheduler.live_polls.expire()
                    except sqlite3.Error:
                        pass  # Reads enforce expiry even if maintenance must retry.
                    for row in db.execute("SELECT id FROM collections").fetchall():
                        try:
                            yield from maintain_steps(lib,row[0])
                        except (CoreError,OSError,ValueError,sqlite3.Error):
                            pass
                    next_maintenance=time.monotonic()+60
                if time.monotonic()>=app.next_video_cleanup:
                    from docsrc.core.video_retention import maintain_steps as maintain_videos
                    app.next_video_cleanup=time.monotonic()+60
                    try:
                        # At most one copy per scheduler turn, yielding to user requests.
                        if (yield from maintain_videos(lib,now=scheduler.clock())):
                            app.next_video_cleanup=0
                        app.video_cleanup_error=None
                        report_lane("video retention",None)
                    except (CoreError,OSError,ValueError,sqlite3.Error) as exc:
                        app.video_cleanup_error=(f"Video cleanup paused ({type(exc).__name__}). Check Library integrity "
                            "and write permissions. Review Operations for unfinished saves. Retrying in one minute.")
                        report_lane("video retention",exc)
                if not db.execute("SELECT 1 FROM connector_instances LIMIT 1").fetchone():
                    app.connector_heartbeat.pause()
                    return
                app.connector_heartbeat.begin()
                scheduler.settle_pending_configurations(local_installation_actor(db))

            def backend_job(backend,kind,lane,index):
                if not db.execute("""SELECT 1 FROM connector_instances WHERE json_extract(definition,'$.kind')=? LIMIT 1""",(kind,)).fetchone():
                    app.connector_heartbeat.inactive(lane)
                    return
                app.connector_heartbeat.begin(lane)
                failed=True
                try:
                    results=yield from backend_steps(scheduler,local_installation_actor(db),backend,index,dispatch.mutate)
                    failed=False
                    if results:
                        return 0
                    # A short gate may have prevented dispatch even with more
                    # work due. Wake at that deadline instead of rounding to 1s.
                    instant=scheduler.clock()
                    gate=rate_limits.live_gate(db,backend,instant)
                    if backend=="twitter" and scheduler.archives.flights:
                        slot=archive.quota_view(db,backend,instant,endpoint="lookup")["available_at"]
                        if gate<=instant.isoformat() and slot>instant.isoformat():
                            gate=slot
                    delay=(datetime.fromisoformat(gate)-instant).total_seconds()
                    return min(1,delay) if delay>0 else 1
                except LeaseLost:
                    # An owner can pause while discovery/inference is on
                    # the I/O worker. The stale continuation is expected to
                    # be fenced, not reported as a scheduler failure.
                    failed=False
                except (CoreError,OSError,ValueError,sqlite3.Error) as exc:
                    report_lane("connector "+backend,exc)
                finally:
                    if not failed:
                        report_lane("connector "+backend,None)
                    app.connector_heartbeat.finish(failed,lane)

            with local.listening():
                next_semantic=0.0
                # One outstanding job per lane. Browser retrieval can wait
                # on an unrelated provider without delaying the next poll.
                jobs={"recurring":recurring,
                      "git-library":lambda:app.git_backups.tick(lib),
                      "backfill":lambda:scheduler.backfill_steps(local_installation_actor(db),mutate=dispatch.mutate),
                      "capture":lambda:acquire_pending_capture_steps(lib),
                      "classification":inbox_classifications.tick}
                for index in range(1,dispatch.capture_width):
                    jobs[f"capture:{index}"]=jobs["capture"]
                backend_slots={}
                for service,kind in scheduler.lanes.items():
                    for index in backend_workers(service):
                        lane=backend_lane(service,index)
                        backend_slots[lane]=(service,index)
                        jobs[lane]=lambda b=service,k=kind,l=lane,n=index:backend_job(b,k,l,n)
                next_limits=0
                next_run=dict.fromkeys(jobs,0.0)
                running={}
                next_transfer_cleanup=0.0
                transfer_cleanup_job=None
                wake_at=0.0
                while not stop:
                    dispatch.tick(wake_at)
                    if stop:
                        break
                    now=time.monotonic()
                    # Keep periodic maintenance responsive, but wake sooner for
                    # a paced request or the next step of a completed job.
                    wake_at=now+0.05
                    if now>=next_transfer_cleanup and (transfer_cleanup_job is None or transfer_cleanup_job.done()):
                        if transfer_cleanup_job is not None:
                            report_lane("transfer cleanup",transfer_cleanup_job.exception())
                        transfer_cleanup_job=transfer_cleanup.submit(expire_workspaces,installation.state,installation.id)
                        next_transfer_cleanup=now+60
                    if now>=next_limits:
                        try:
                            app.source_profiles.maintain(db)
                        except (CoreError, sqlite3.Error, ValueError) as exc:
                            report_lane("source profiles", exc)
                        rates={b:rate_limits.configuration(db,b) for b in scheduler.lanes}
                        next_limits=now+1
                    for lane,work in jobs.items():
                        job=running.get(lane)
                        if job is not None:
                            if job.done():
                                del running[lane]
                                error=job.exception()
                                report_lane(lane,error)
                                if lane=="recurring":
                                    app.connector_heartbeat.finish(error is not None)
                                next_run[lane]=now+1
                                if lane in backend_slots and not error and job.result() is not None:
                                    next_run[lane]=now+job.result()
                                    if job.result()==0 and backend_slots[lane][0] in ("twitter","twexapi"):
                                        # A new page or settled post may unblock either hybrid lane.
                                        for peer,(service,_) in backend_slots.items():
                                            if service in ("twitter","twexapi") and peer not in running:
                                                next_run[peer]=now
                        elif now>=next_run[lane]:
                            if lane in backend_slots:
                                service,index=backend_slots[lane]
                                rate=rates[service]
                                if not backend_ready(service,index,rate["concurrency"],dispatch.active):
                                    app.connector_heartbeat.inactive(lane)
                                    continue
                            if lane.startswith("capture:") and not any(
                                    key=="capture" or key.startswith("capture:") for key in dispatch.active):
                                continue
                            if lane=="classification" and not inbox_classifications.has_work():
                                continue
                            try:
                                running[lane]=dispatch.submit(work,network=True,lane=lane)
                            except Conflict:
                                next_run[lane]=now+1
                        if lane not in running:
                            wake_at=min(wake_at,next_run[lane])
                    if now>=next_semantic:
                        try:
                            semantic_scheduler.tick()
                        except (CoreError,OSError,ValueError,sqlite3.Error) as exc:
                            report_lane("semantic",exc)
                        else:
                            report_lane("semantic",None)
                        next_semantic=time.monotonic()+1
        finally:
            if published:
                logger.info("Stopping service")
            dispatch.close()
            transfer_cleanup.shutdown()
            if listener is not None and listener.is_alive():
                http.shutdown()
                listener.join()
            if http is not None:
                http.server_close()
            app.source_profiles.close()
            try:
                app.source_profiles.flush(db)
            except (CoreError, sqlite3.Error) as exc:
                logger.warning("Could not save source names before shutdown (exception=%s)", type(exc).__name__)
            app.tool_health.close()
            if local is not None:
                local.server_close()
                private_file(socket_path,socket_file=True)
                socket_path.unlink()
            if published:
                private_file(descriptor)
                descriptor.unlink()
            fsync_dir(installation.state)
            for sig,handler in previous.items():
                signal.signal(sig,handler)
