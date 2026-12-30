"""Cancellable connector reads. Only the transport runs in an isolated interpreter."""
from __future__ import annotations

from contextvars import ContextVar
import json
import signal
import socket
from struct import Struct
import subprocess
import sys
from threading import Condition, Event, Thread
import time
from typing import Any, Callable, Protocol
from urllib.error import HTTPError

from . import backend_rates, network, pacing


class RequestObserver(Protocol):
    def request(self, url: str, host: str, seconds: float): ...
    def api_error(self, error: HTTPError): ...


request_observer: ContextVar[RequestObserver | None] = ContextVar("connector_request_observer", default=None)

_WORKER = [sys.executable, "-P", "-m", "docsrc.acquisition.provider_read"]
# One ASCII JSON line (including escaped, redacted error JSON and the
# headers consumed by cooldown/diagnostics), then the unencoded body.
_METADATA_BYTES = 8 * network.MAX_ERROR_JSON_BYTES


def transport_seconds(request: dict) -> float:
    # DNS, connect/TLS, request/headers, then body. This also covers
    # media reads outside the discovery deadline.
    return 3 * request.get("timeout", network.DEFAULT_TIMEOUT) + request.get("read_seconds", network.DEFAULT_READ_SECONDS)


_FRAME = Struct("!Q")


class _ProviderWorker:
    """A private, sequential request channel. Only the child owns a TLS socket."""

    def __init__(self, key: tuple[str, bytes]):
        self.key = key
        self.channel, child = socket.socketpair()
        try:
            with child:
                self.process = subprocess.Popen(_WORKER, stdin=child, stdout=child, stderr=subprocess.DEVNULL,
                                                start_new_session=True)
        except BaseException:
            self.channel.close()
            raise

    def close(self) -> None:
        self.channel.close()
        self.process.kill()
        self.process.wait()

    def exchange(self, request: dict, deadline: float, cancelled: Event) -> bytes:
        def transfer(data: bytes | bytearray, *, reading: bool):
            pending = memoryview(data)
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or cancelled.is_set():
                    raise TimeoutError
                self.channel.settimeout(min(.25, remaining))
                try:
                    count = self.channel.recv_into(pending) if reading else self.channel.send(pending)
                except TimeoutError:
                    continue
                if not count:
                    raise OSError("provider worker disconnected")
                pending = pending[count:]

        transfer(json.dumps(dict(request, keep_alive=True)).encode("ascii") + b"\n", reading=False)
        prefix = bytearray(_FRAME.size)
        transfer(prefix, reading=True)
        length, = _FRAME.unpack(prefix)
        if length > request["limit"] + _METADATA_BYTES:
            raise OSError("oversized provider response")
        output = bytearray(length)
        transfer(output, reading=True)
        return bytes(output)


class ProviderPool:
    """Per writer or offline command. Reuse only idle workers of the same origin and credential."""

    def __init__(self):
        self.condition = Condition()
        self.idle: list[tuple[float, _ProviderWorker]] = []
        self.reaper: Thread | None = None
        self.closed = False

    def read(self, request: dict, seconds: float, cancelled: Event) -> bytes | tuple[str, bytes]:
        deadline = time.monotonic() + seconds
        key = network.session_key(request["allowed_host"], request["bearer"])
        worker = None
        with self.condition:
            for index in reversed(range(len(self.idle))):
                if self.idle[index][1].key[0] == key[0]:
                    expires, worker = self.idle.pop(index)
                    break
        if worker and (worker.key != key or expires <= time.monotonic()
                       or worker.process.poll() is not None):
            worker.close()
            worker = None
        if worker is None:
            worker = _ProviderWorker(key)
        try:
            output = worker.exchange(request, deadline, cancelled)
            result = _response(output, request["url"], request["limit"])
        except BaseException:
            # The provider may already have charged this request. Never replay it.
            worker.close()
            raise
        with self.condition:
            # Bound idle lifetime by the transport's own socket timeout. The
            # caller's existing provider slots bound parallel connections.
            self.idle.append((time.monotonic() + request["timeout"], worker))
            if self.reaper is None:
                self.reaper = Thread(target=self._reap, name="docsrc-provider-idle", daemon=True)
                self.reaper.start()
            self.condition.notify()
        return result

    def _reap(self) -> None:
        while True:
            with self.condition:
                if not self.idle:
                    if self.closed:
                        return
                    self.condition.wait()
                    continue
                expires, worker = min(self.idle, key=lambda pair: pair[0])
                if not self.closed and (delay := expires - time.monotonic()) > 0:
                    self.condition.wait(delay)
                    continue
                self.idle.remove((expires, worker))
            worker.close()

    def close(self) -> None:
        # Called after all active reads have returned or been cancelled.
        with self.condition:
            self.closed = True
            self.condition.notify()
        if self.reaper:
            self.reaper.join()


class ProviderReads:
    """One step may make several sequential requests under one poll deadline."""

    def __init__(self, deadline: float | None, pool: ProviderPool | None = None):
        self.pool = pool
        self.deadline = deadline
        self.cancelled = Event()
        self.in_transport = Event()

    def run(self, work: Callable[[], Any]) -> Any:
        token = network.isolated_read.set(self.fetch)
        try:
            result = work()
            # An adapter may have treated an enrichment failure as optional.
            # Never accept its result after the enclosing poll expired.
            if self.deadline is not None and (self.cancelled.is_set() or time.monotonic() >= self.deadline):
                raise TimeoutError("provider read exceeded poll budget")
            return result
        finally:
            network.isolated_read.reset(token)

    def fetch(self, **request: Any) -> bytes | tuple[str, bytes]:
        seconds = transport_seconds(request)
        if self.deadline is not None:
            seconds = min(seconds, self.deadline - time.monotonic())
        if seconds <= 0 or self.cancelled.is_set():
            raise TimeoutError("provider read cancelled")
        if observe := request_observer.get():
            with observe.request(request["url"], request["allowed_host"], seconds):
                return self._read(request, seconds)
        return self._read(request, seconds)

    def _read(self, request: dict, seconds: float) -> bytes | tuple[str, bytes]:
        from docsrc.core.commands import CoreError
        from .native_io import bounded_stdout

        if limits := pacing.send_limits.get():
            request = dict(request, send_limits=limits)
        self.in_transport.set()
        try:
            if self.pool and network.reusable(**request):
                return self.pool.read(request, seconds, self.cancelled)
            output = bounded_stdout(_WORKER, input_bytes=json.dumps(request).encode("ascii"),
                                    timeout=seconds, limit=request["limit"] + _METADATA_BYTES,
                                    cancelled=self.cancelled)
        except TimeoutError:
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.cancelled.set()
            raise TimeoutError("provider read timed out") from None
        except (HTTPError, network.NetworkFailure):
            raise
        except (CoreError, OSError):
            raise network.NetworkFailure("provider read worker failed") from None
        finally:
            self.in_transport.clear()
        return _response(output, request["url"], request["limit"])


def _response(output: bytes, url: str, limit: int) -> bytes | tuple[str, bytes]:
    try:
        end = output.index(b"\n", 0, _METADATA_BYTES)
        meta = json.loads(output[:end])
        if not isinstance(meta, dict) or len(output) - end - 1 != meta.get("length") or meta["length"] > limit:
            raise ValueError
    except (ValueError, RecursionError):
        raise network.NetworkFailure("invalid provider read worker response") from None
    if timing := meta.get("timing"):
        backend_rates.measured_write(timing)
    kind = meta.get("kind")
    if kind == "ok":
        body = output[end + 1:]
        if "headers" in meta:
            return network.ProviderBody(body, meta["headers"])
        return (meta["media"], body) if "media" in meta else body
    if kind == "http":
        error = HTTPError(url, meta["code"], "provider HTTP error", meta["headers"], None)
        error.body_json = meta["body_json"]
        error.body_text = meta.get("body_text")
        error.body_note = meta.get("body_note")
        raise error
    if kind == "redirect":
        raise network.Redirect(meta["location"])
    if kind == "media":
        raise network.UnsupportedMedia("unsupported provider media type")
    if kind == "response":
        raise network.ProviderResponseError(meta["detail"])
    if kind == "network":
        raise network.NetworkFailure(meta["detail"])
    if kind == "invalid":
        raise ValueError("invalid or rejected provider response")
    raise network.NetworkFailure("invalid provider read worker response")


def main() -> None:
    """Private pipe protocol. No request, cookie or provider output in argv or logs."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    session = None
    try:
        for line in sys.stdin.buffer:
            request = json.loads(line)
            # Bound orphan lifetime even while libc is inside getaddrinfo.
            signal.setitimer(signal.ITIMER_REAL, transport_seconds(request))
            if request.pop("keep_alive", False):
                if session is None:
                    session = network.ProviderSession()
                request["_session"] = session
            _serve(request)
            del request, line
            sys.stdout.buffer.flush()
            signal.setitimer(signal.ITIMER_REAL, 0)
            if session is None:
                break
    finally:
        if session:
            session.close()


def _serve(request: dict) -> None:
    if isinstance(request["content_type"], list):
        request["content_type"] = tuple(request["content_type"])
    body = b""
    token = pacing.send_limits.set(request.pop("send_limits", ()))
    try:
        result = network.fetch(**request)
    except HTTPError as error:
        headers = error.headers or {}
        meta = {"kind": "http", "code": error.code, "body_json": getattr(error, "body_json", None),
                "body_text": getattr(error, "body_text", None), "body_note": getattr(error, "body_note", None),
                "headers": network.provider_headers(headers)}
    except network.Redirect as error:
        meta = {"kind": "redirect", "location": error.location}
    except network.UnsupportedMedia:
        meta = {"kind": "media"}
    except network.ProviderResponseError as error:
        meta = {"kind": "response", "detail": str(error)}
    except network.NetworkFailure as error:
        meta = {"kind": "network", "detail": str(error)}
    except ValueError:
        meta = {"kind": "invalid"}
    else:
        meta = {"kind": "ok"}
        if isinstance(result, tuple):
            meta["media"], body = result
        else:
            body = result
            if isinstance(result, network.ProviderBody):
                meta["headers"] = result.headers
    finally:
        pacing.send_limits.reset(token)
    if session := request.get("_session"):
        meta["timing"] = session.timing
    line = json.dumps({**meta, "length": len(body)}).encode("ascii") + b"\n"
    if len(line) > _METADATA_BYTES:
        raise ValueError("invalid provider metadata")
    if "_session" in request:
        sys.stdout.buffer.write(_FRAME.pack(len(line) + len(body)))
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.write(body)


if __name__ == "__main__":
    main()
