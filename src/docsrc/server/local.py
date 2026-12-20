"""Private same-user command routing, never reachable from the HTTP listener."""
from __future__ import annotations

from contextlib import chdir, redirect_stdout, redirect_stderr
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


def route_cli(state: Path, argv: list[str], *, listed_urls: list[str] | None = None) -> int:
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


class LocalHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        from docsrc.cli import parser, execute
        app=self.server.app
        self.request.settimeout(5)
        try:
            request=recv_frame(self.request,MAX_COMMAND)
            required = {"service_id","nonce","argv","cwd"}
            if (not isinstance(request,dict) or not required <= set(request)
                    or set(request) - required - {"listed_urls"}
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
        with redirect_stdout(stdout),redirect_stderr(stderr),chdir(cwd):
            try:
                args=parser().parse_args(argv)
                if args.command not in LOCAL_COMMANDS or normalized_root(args.installation)!=app.library.installation.state:
                    raise CoreError("command not available through this installation service")
                if "listed_urls" in request:
                    from docsrc.acquisition.batch import validate_url_list
                    if args.command not in {"add", "stage"} or not args.from_file or args.destination is not None:
                        raise CoreError("unexpected URL-list snapshot")
                    args.inputs.extend(validate_url_list(request["listed_urls"]))
                elif args.command in {"add", "stage"} and args.from_file:
                    raise CoreError("URL-list inputs must be expanded by the invoking CLI")
                status=execute(app.library,args,live_polls=app.live_polls)
            except SystemExit:
                status=2
            except (CoreError,ValueError,OSError) as exc:
                print(f"doc: {exc}",file=sys.stderr)
                status=1
            except Exception:
                print("doc: service command failed; inspect operation state before retry",file=sys.stderr)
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


class LocalServer(socketserver.UnixStreamServer):
    request_queue_size=8

    def __init__(self,path: Path,app):
        self.app=app
        super().__init__(str(path),LocalHandler)
        os.chmod(path,0o600)

    def handle_error(self,request,client_address):
        # No request envelopes, credentials or exception bodies in service logs.
        return
