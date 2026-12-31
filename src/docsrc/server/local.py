"""Private same-user command routing, never reachable from the HTTP listener."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from threading import BoundedSemaphore, Thread
import base64
import io
import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
import stat
import struct
import sys

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import read_regular
from docsrc.core.installation import normalized_root

DESCRIPTOR = "service.json"
SOCKET = "service.sock"
MAX_COMMAND = 128*1024
MAX_REPLY = 192*1024**2
LOCAL_COMMANDS = {"sources","index","tweet-embed","config","consumers","collections","add","stage","library","review","get","search","status","doctor","withdraw","delete","auth","operations","connectors","poll"}


def _read_exact(sock: socket.socket, n: int) -> bytes:
    out=bytearray()
    while len(out)<n:
        part=sock.recv(min(65536,n-len(out)))
        if not part:
            raise EOFError("incomplete service frame")
        out.extend(part)
    return bytes(out)


def recv_frame(sock: socket.socket, limit: int):
    n=struct.unpack("!I",_read_exact(sock,4))[0]
    if not 0<n<=limit:
        raise ValueError("invalid service frame size")
    return json.loads(_read_exact(sock,n))


def send_frame(sock: socket.socket, value: object, limit: int) -> None:
    data=json.dumps(value,ensure_ascii=True,separators=(",",":")).encode()
    if not 0<len(data)<=limit:
        raise ValueError("service frame exceeds limit")
    sock.sendall(struct.pack("!I",len(data)))
    sock.sendall(data)


def private_file(path: Path, *, socket_file: bool=False) -> None:
    mode=path.lstat()
    if mode.st_uid!=os.getuid() or mode.st_mode&0o077 or not (
        stat.S_ISSOCK(mode.st_mode) if socket_file else stat.S_ISREG(mode.st_mode)
    ):
        raise CoreError("unsafe local service endpoint")


def route_cli(state: Path, argv: list[str], *, listed_urls: list[str] | None = None, default_collection: str | None = None) -> int:
    """Called only after an actual writer-lock conflict. Never fall back."""
    state=normalized_root(state)
    try:
        root=state.stat()
        if root.st_uid!=os.getuid() or root.st_mode&0o077:
            raise CoreError("unsafe local service state")
        descriptor=state/DESCRIPTOR
        private_file(descriptor)
        info=json.loads(read_regular(descriptor,4096))
        if info["protocol"]!=1 or info["socket"]!=SOCKET:
            raise ValueError("unsupported endpoint")
        private_file(state/SOCKET,socket_file=True)
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(str(state/SOCKET))
            payload = {"service_id":info["service_id"],"nonce":info["nonce"],
                       "argv":argv,"cwd":str(Path.cwd())}
            if default_collection is not None:
                payload["default_collection"]=default_collection
            if listed_urls is not None:
                payload["listed_urls"] = listed_urls
            send_frame(sock,payload,MAX_COMMAND)
            sock.settimeout(3600)
            result=recv_frame(sock,MAX_REPLY)
        if result["service_id"]!=info["service_id"] or result["installation_id"]!=info["installation_id"]:
            raise ValueError("local service identity mismatch")
        if type(result["status"]) is not int or result["status"] not in {0,1,2}:
            raise ValueError("invalid local service result")
        stdout=base64.b64decode(result["stdout"],validate=True)
        stderr=base64.b64decode(result["stderr"],validate=True)
    except (OSError,ValueError,KeyError,TypeError,EOFError,CoreError) as exc:
        raise CoreError("writer active; service outcome unavailable or uncertain; no local fallback") from exc
    sys.stdout.buffer.write(stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(stderr)
    sys.stderr.buffer.flush()
    return result["status"]


class LocalParser(argparse.ArgumentParser):
    # The invoking CLI already handles help and syntax errors. Never print
    # malformed socket input to the service's process-wide output streams.
    def _print_message(self, message, file=None):
        pass


def local_arguments(argv, cwd: Path):
    from docsrc.cli import parser
    args=parser(LocalParser).parse_args(argv)
    if args.installation is None:
        # Older local clients may omit their implicit installation.
        from docsrc.core.installation import default_state
        args.installation=default_state()
    # Resolve paths against the caller without changing any worker's cwd.
    for key,value in vars(args).items():
        if isinstance(value,Path):
            setattr(args,key,cwd/value.expanduser())
    if args.command in {"add","stage"}:
        args.inputs=[value if value.lower().startswith(("https://","http://","pmid:","doi:"))
                     else str(cwd/Path(value).expanduser()) for value in args.inputs]
    return args


class LocalHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        from docsrc.cli import execute_steps
        app=self.server.app
        self.request.settimeout(5)
        try:
            request=recv_frame(self.request,MAX_COMMAND)
            required = {"service_id","nonce","argv","cwd"}
            if (not isinstance(request,dict) or not required <= set(request)
                    or set(request) - required - {"listed_urls","default_collection"}
                    or request["service_id"]!=app.service_id or not isinstance(request["nonce"],str)
                    or not secrets.compare_digest(request["nonce"],app.nonce)):
                return
            argv=request["argv"]
            cwd=Path(request["cwd"])
            if not isinstance(argv,list) or len(argv)>10000 or not all(isinstance(a,str) for a in argv) or not cwd.is_absolute() or not cwd.is_dir():
                raise ValueError("invalid local command")
        except (OSError,ValueError,TypeError,KeyError,EOFError):
            return
        out,err=io.BytesIO(),io.BytesIO()
        stdout=io.TextIOWrapper(out,encoding="utf-8",write_through=True)
        stderr=io.TextIOWrapper(err,encoding="utf-8",write_through=True)
        try:
            args=local_arguments(argv,cwd)
            args.default_collection=request.get("default_collection")
            if args.default_collection is not None and not isinstance(args.default_collection,str):
                raise CoreError("invalid default collection")
            git_settings = args.command=="backup" and args.backup_action=="git"
            if (args.command not in LOCAL_COMMANDS and not git_settings) or normalized_root(args.installation)!=app.library.installation.state:
                raise CoreError("command not available through this installation service")
            if "listed_urls" in request:
                from docsrc.acquisition.batch import validate_url_list
                if args.command not in {"add", "stage"} or not args.from_file or args.destination is not None:
                    raise CoreError("unexpected URL-list snapshot")
                args.inputs.extend(validate_url_list(request["listed_urls"]))
            elif args.command in {"add", "stage"} and args.from_file:
                raise CoreError("URL-list inputs must be expanded by the invoking CLI")
            dispatch=self.server.dispatch
            def command():
                return execute_steps(app.library,args,live_polls=app.live_polls,mutate=dispatch.mutate,git_backups=app.git_backups,
                                     cwd=cwd,stdout=stdout,stderr=stderr)
            # Keep ordinary mutations available even when all CLI acquisition
            # workers are busy. Only commands with suspension points need one.
            slow=(args.command in {"add","stage","review","tweet-embed","poll","get"}
                  or args.command=="connectors" and args.connector_action in {"configure","configure-classifier","correct-classifier"}
                  or args.command=="library" and args.action=="resolve-author")
            status=dispatch.call(command,network=slow,lane="poll" if args.command=="poll" else "cli")
        except SystemExit:
            status=2
        except (CoreError,ValueError,OSError) as exc:
            print(f"doc: {exc}",file=stderr)
            status=1
        except Exception:
            print("doc: service command failed; inspect operation state before retry",file=stderr)
            status=1
        stdout.flush()
        stderr.flush()
        try:
            self.request.settimeout(60)
            send_frame(self.request,{"service_id":app.service_id,"installation_id":app.library.installation.id,
                                     "status":status,"stdout":base64.b64encode(out.getvalue()).decode(),
                                     "stderr":base64.b64encode(err.getvalue()).decode()},MAX_REPLY)
        except (OSError,ValueError):
            # The client must treat a lost reply as uncertain.
            return


class LocalServer(socketserver.ThreadingMixIn,socketserver.UnixStreamServer):
    request_queue_size=8

    def __init__(self,path: Path,app,dispatch):
        self.app=app
        self.dispatch=dispatch
        self.slots=BoundedSemaphore(self.request_queue_size+dispatch.capture_width)
        super().__init__(str(path),LocalHandler)
        os.chmod(path,0o600)

    @contextmanager
    def listening(self):
        listener=Thread(target=self.serve_forever,kwargs={"poll_interval":0.1},name="docsrc-cli-listener")
        listener.start()
        try:
            yield
        finally:
            # Stop accepting before closing dispatch. server_close joins the
            # handlers once their outstanding writer futures have settled.
            self.shutdown()
            listener.join()

    def process_request(self,request,client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request,client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self,request,client_address):
        try:
            super().process_request_thread(request,client_address)
        finally:
            self.slots.release()

    def handle_error(self,request,client_address):
        # No request envelopes, credentials or exception bodies in service logs.
        return
