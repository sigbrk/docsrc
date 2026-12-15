"""One foreground local service holds the installation lock for its lifetime."""
from __future__ import annotations

from dataclasses import dataclass,field
from datetime import datetime,timezone
from concurrent.futures import Future
from queue import Queue,Empty,Full
from threading import Thread,Lock
import json
import os
from pathlib import Path
import secrets
import selectors
import shutil
import signal
import sqlite3
import time
from uuid import uuid4

from docsrc.core.commands import CoreError,Conflict
from docsrc.acquisition.model_download import model_download_consent
from docsrc.core.collections import local_installation_actor
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.filesystem import fsync_dir,write_new
from docsrc.core.installation import open_installation, require_migration_ready
from docsrc.core.library import Library
from .auth import Credentials,Sessions
from .local import DESCRIPTOR,SOCKET,LocalServer,private_file
from .http import HttpServer
from .capture import acquire_pending_capture
from .address import listener_address


class WriterDispatch:
    """Bounded handoff to the service's original writer/main thread.

    Reader request threads never execute a write or share its connection.
    Queued jobs are rejected on shutdown without acquiring a second writer.
    """
    def __init__(self):
        self.queue=Queue(maxsize=8)
        self.guard=Lock()
        self.closed=False

    def call(self,work):
        future=Future()
        with self.guard:
            if self.closed:
                raise Conflict("service stopping")
            try:
                self.queue.put_nowait((work,future))
            except Full as exc:
                raise Conflict("writer queue busy") from exc
        return future.result()

    def run_one(self):
        try:
            work,future=self.queue.get_nowait()
        except Empty:
            return False
        try:
            future.set_result(work())
        except BaseException as exc:
            future.set_exception(exc)
        return True

    def close(self):
        with self.guard:
            self.closed=True
            while True:
                try:
                    _,future=self.queue.get_nowait()
                except Empty:
                    break
                future.set_exception(Conflict("service stopping"))


class SchedulerHeartbeat:
    """Service-local snapshot of actual recurring scheduler checks."""
    def __init__(self):
        self._state=(None,None,None,False,None)

    def begin(self) -> None:
        _,finished,_,_,error=self._state
        self._state=(datetime.now(timezone.utc).isoformat(),finished,time.monotonic(),True,error)

    def finish(self,failed: bool=False) -> None:
        started,_,tick,_,_=self._state
        self._state=(started,datetime.now(timezone.utc).isoformat(),tick,False,
                     "scheduler_check_failed" if failed else None)

    def view(self) -> dict:
        started,finished,tick,checking,error=self._state
        delayed=tick is not None and time.monotonic()-tick>=60
        return {"last_check":started,"last_completed_check":finished,"checking":checking,
                "delayed":delayed,"error_code":error}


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
        lib=Library(installation,db)
        # An interrupted provider attempt is uncertain, never requeued.
        if db.execute("SELECT 1 FROM stage_candidates WHERE retrieval='acquiring' LIMIT 1").fetchone():
            from docsrc.core.staging import Staging
            Staging(lib).recover()
        # Only explicitly enabled connectors are due. No new provider work
        # occurs merely because an installation exists.
        scheduler=Scheduler(lib)
        from docsrc.core.semantic_schedule import Scheduler as SemanticScheduler,recover_interrupted
        recover_interrupted(db)
        semantic_scheduler=SemanticScheduler(lib)
        credentials=Credentials(db)
        app=Application(lib,credentials,Sessions(credentials,trusted=authentication=="trusted"),
                        uuid4().hex,secrets.token_urlsafe(32),authentication,semantic_scheduler)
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
        dispatch=WriterDispatch()
        local=None
        published=False
        stop=False
        def shutdown(signum,frame):
            nonlocal stop
            stop=True
        previous={sig:signal.signal(sig,shutdown) for sig in (signal.SIGTERM,signal.SIGINT)}
        try:
            http=HttpServer((bind,port),app,dispatch=dispatch)
            local=LocalServer(socket_path,app)
            info={"protocol":1,"service_id":app.service_id,"installation_id":installation.id,
                  "http_origin":http.origin,"socket":SOCKET,"nonce":app.nonce}
            write_new(descriptor,json.dumps(info,sort_keys=True).encode())
            published=True
            listener=Thread(target=http.serve_forever,kwargs={"poll_interval":0.1},
                            name="docsrc-http-listener",daemon=True)
            listener.start()
            if lan is not None:
                print("WARNING: LAN HTTP is unencrypted; use only a trusted private network. Do not forward this port.",flush=True)
            if lan is not None and authentication=="trusted":
                print("WARNING: authentication disabled; every reachable private-network peer is trusted with full library and owner access.",flush=True)
            print("Docsrc service: "+http.origin+" (authentication: "+authentication+")",flush=True)
            with selectors.DefaultSelector() as selector:
                selector.register(local,selectors.EVENT_READ)
                next_poll=0.0
                while not stop:
                    # One writer retains lifecycle/recovery semantics. HTTP
                    # metadata readers use independent committed WAL snapshots.
                    worked=dispatch.run_one()
                    for key,_ in selector.select(0 if worked else 0.05):
                        if stop:
                            break
                        key.fileobj.handle_request()
                    if not stop and time.monotonic()>=next_poll:
                        app.connector_heartbeat.begin()
                        failed=False
                        try:
                            scheduler.run_due(local_installation_actor(db),limit=1)
                        except (CoreError,OSError,ValueError,sqlite3.Error):
                            # A scheduler failure is distinct from the provider
                            # errors recorded within each connector.
                            failed=True
                        finally:
                            app.connector_heartbeat.finish(failed)
                        try:
                            acquire_pending_capture(lib)
                        except (CoreError,OSError,ValueError,sqlite3.Error):
                            # Durable staging state remains available for
                            # explicit recovery; never start an uncertain attempt.
                            pass
                        try:
                            semantic_scheduler.tick()
                        except (CoreError,OSError,ValueError,sqlite3.Error):
                            # The durable job/schedule remains visible; never
                            # repeat an uncertain hosted call.
                            pass
                        next_poll=time.monotonic()+1
        finally:
            dispatch.close()
            if listener is not None and listener.is_alive():
                http.shutdown()
                listener.join()
            if http is not None:
                http.server_close()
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
