"""Cancellable connector GETs. Only the transport runs in a fresh interpreter."""
from __future__ import annotations

from contextvars import ContextVar
import json
import signal
import sys
from threading import Event
import time
from typing import Any, Callable, Protocol
from urllib.error import HTTPError

from . import network, pacing


class RequestObserver(Protocol):
    def request(self, url: str, host: str, seconds: float): ...
    def api_error(self, error: HTTPError): ...


request_observer: ContextVar[RequestObserver | None] = ContextVar("connector_request_observer", default=None)

_WORKER = [sys.executable, "-P", "-m", "docsrc.acquisition.provider_read"]
# One ASCII JSON line (including escaped, redacted error JSON and the
# headers consumed by cooldown/diagnostics), then the unencoded body.
_METADATA_BYTES = 8 * network.MAX_ERROR_JSON_BYTES


def _transport_seconds(request: dict) -> float:
    # DNS, connect/TLS, request/headers, then body. This also covers
    # media reads outside the discovery deadline.
    return 3 * request["timeout"] + request["read_seconds"]


class ProviderReads:
    """One step may make several sequential GETs under one poll deadline."""

    def __init__(self, deadline: float | None):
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
        seconds = _transport_seconds(request)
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
            output = bounded_stdout(_WORKER, input_bytes=json.dumps(request).encode("ascii"),
                                    timeout=seconds, limit=request["limit"] + _METADATA_BYTES,
                                    cancelled=self.cancelled)
        except TimeoutError:
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.cancelled.set()
            raise TimeoutError("provider read timed out") from None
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
    request = json.load(sys.stdin.buffer)
    # The parent normally kills and reaps us. Bound orphan lifetime too
    # if the service itself is killed while libc is inside getaddrinfo.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.setitimer(signal.ITIMER_REAL, _transport_seconds(request))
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
    line = json.dumps({**meta, "length": len(body)}).encode("ascii") + b"\n"
    if len(line) > _METADATA_BYTES:
        raise ValueError("invalid provider metadata")
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.write(body)


if __name__ == "__main__":
    main()
