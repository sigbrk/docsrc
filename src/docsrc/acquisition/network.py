"""Bounded public-origin retrieval shared by acquisition and connectors."""
from __future__ import annotations

from contextvars import ContextVar
from hashlib import sha256
from http.client import HTTPConnection, HTTPSConnection, HTTPException, HTTPResponse
import ipaddress
import json
from math import ceil
import os
from ipaddress import ip_address
import re
import select
import socket
import ssl
import time
from typing import Callable
from urllib.parse import unquote_plus, urlsplit, urlunsplit
from urllib.error import HTTPError, URLError

from .tls import tls_context

DEFAULT_TIMEOUT = 8
DEFAULT_READ_SECONDS = 15

PRIVATE_URL_PARAMETERS = frozenset({
    "accesskey", "apikey", "auth", "authorization", "code", "credential", "key", "password",
    "passwd", "secret", "session", "sessionid", "sig", "signature", "token",
})


# The dashboard transports byte budgets as JSON numbers. This is a numerical
# representation boundary, not a resource-policy ceiling.
MAX_EXACT_JSON_INTEGER = (1 << 53) - 1
MAX_ERROR_JSON_BYTES = 16 * 1024
MAX_TIMELINE_CURSOR_BYTES = 4096
_PROVIDER_HEADERS = ("Retry-After", "X-RateLimit-Reset", "X-RateLimit-Reset-At", "Content-Type", "Content-Length", "CF-Ray")


def provider_headers(headers) -> dict[str, str]:
    """Only bounded cooldown and diagnostic fields may cross the worker pipe."""
    return {key: value for key in _PROVIDER_HEADERS if (value := headers.get(key)) and len(value) <= 256}


def rate_limit_details(body: object) -> tuple[str, int]:
    """Extract a provider's message and explicit retry delay in seconds."""
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, RecursionError):
            pass
    data = body if isinstance(body, dict) else {}
    message = body if isinstance(body, str) else next((data[k] for k in ("msg","message","detail","error")
                                                     if isinstance(data.get(k), str) and data[k]), "")
    retry = str(data.get("retry_after", ""))
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?", retry):
        match = re.search(r"retry after\s+([0-9]{1,9}(?:\.[0-9]{1,6})?)\s*(?:seconds?|s)\b", message, re.I)
        retry = match[1] if match else ""
    return message, ceil(float(retry)) if retry else 0


def retry_hint(error: HTTPError) -> int:
    """API error envelopes carry a parsed hint. HTTP errors have a bounded preview."""
    if error.code != 429:
        return 0
    if hasattr(error, "retry_seconds"):
        return error.retry_seconds
    body = getattr(error, "body_json", None) or getattr(error, "body_text", None)
    return rate_limit_details(body)[1] if body else 0


class ProviderBody(bytes):
    """Keep HTTP metadata until an adapter checks the API status inside a 200."""
    headers: dict[str, str]

    def __new__(cls, body: bytes, headers: dict[str, str]):
        data = super().__new__(cls, body)
        data.headers = headers
        return data


# Set only inside a connector I/O step. The child and ordinary callers
# use the same public-address checks, TLS and HTTP parser below.
isolated_read: ContextVar[Callable | None] = ContextVar("isolated_read", default=None)


def configured_mib(variable: str, default_bytes: int) -> int:
    """Positive bounded host-local network budget, in whole MiB."""
    raw = os.environ.get(variable)
    if raw is None:
        return default_bytes
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 10:
        raise ValueError(f"{variable} requires a positive MiB integer")
    value = int(raw) * 1024**2
    if not 0 < value <= MAX_EXACT_JSON_INTEGER:
        raise ValueError(f"{variable} requires a positive representable MiB integer")
    return value


def clean_url(value: str, *, provider_request: bool = False) -> str:
    if len(value) > 2048:
        # Only the generated FxTwitter continuation can exceed the reference
        # URL limit. Each byte of its opaque cursor may take three characters.
        if not provider_request or len(value) > 128 + 3 * MAX_TIMELINE_CURSOR_BYTES:
            raise ValueError("invalid reference URL")
        continuation = re.fullmatch(
            r"https://api\.fxtwitter\.com/2/profile/[A-Za-z0-9_]{1,15}/statuses\?count=(?:[1-9][0-9]?|100)"
            r"(?:&with_replies=true)?&cursor=((?:[A-Za-z0-9_.~+\-]|%[A-Fa-f0-9]{2})+)", value)
        if not continuation or len(unquote_plus(continuation[1],errors="strict").encode()) > MAX_TIMELINE_CURSOR_BYTES:
            raise ValueError("invalid reference URL")
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value:
        raise ValueError("invalid reference URL")
    url = urlsplit(value)
    if url.scheme.lower() not in {"https", "http"} or not url.hostname or url.username is not None:
        raise ValueError("expected a public HTTP(S) reference URL")
    for component in (url.query, url.fragment):
        for field in re.split(r"[?&;]", component):
            name, separator, _ = field.partition("=")
            if separator:
                key = re.sub(r"[^a-z0-9]", "", unquote_plus(name).lower())
                if key in PRIVATE_URL_PARAMETERS or key.endswith(("token", "signature", "credential", "secret")):
                    raise ValueError("credential-bearing URL parameters are not accepted")
    host = url.hostname.lower().rstrip(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or host.endswith((".local", ".localhost", ".internal")):
            raise ValueError("internal reference URL")
        host = host.encode("idna").decode("ascii")
        if not all(label and label.replace("-", "").isalnum() for label in host.split(".")):
            raise ValueError("invalid reference hostname")
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("internal reference URL")
        if address.version == 6:
            host = f"[{host}]"
    port = url.port
    if port is not None and (url.scheme.lower(), port) not in {("https", 443), ("http", 80)}:
        host += f":{port}"
    return urlunsplit((url.scheme.lower(), host, url.path or "/", url.query, url.fragment))


class UnsupportedMedia(ValueError):
    pass


class Redirect(ValueError):
    def __init__(self, location):
        super().__init__("public page redirected")
        self.location = location


class NetworkFailure(OSError):
    """Safe diagnosis: never include a provider body, URL query, or credential."""


class ProviderResponseError(ValueError):
    """A fixed, locally generated response-validation error."""


def failure_detail(exc: Exception) -> str:
    if isinstance(exc, (NetworkFailure, ProviderResponseError)):
        return str(exc)
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "TLS certificate verification failed (check the operating system's trusted certificates)"
    if isinstance(exc, ssl.SSLError):
        return "TLS negotiation failed"
    if isinstance(exc, socket.gaierror):
        return "DNS resolution failed"
    if isinstance(exc, TimeoutError):
        return "network or processing timeout"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    if isinstance(exc, ConnectionResetError):
        return "connection reset by peer"
    if isinstance(exc, URLError):
        reason = exc.reason
        return failure_detail(reason) if isinstance(reason, Exception) and reason is not exc else "URL transport failed"
    if isinstance(exc, HTTPException):
        return "invalid or interrupted HTTP response"
    if isinstance(exc, OSError):
        return f"I/O failure (errno {exc.errno})" if isinstance(exc.errno, int) else "I/O failure"
    if isinstance(exc, ValueError):
        return "invalid or rejected provider response"
    return type(exc).__name__


def public_addresses(host: str, port: int = 443) -> tuple:
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    # Validate the ENTIRE set before any connection, and use the validated
    # socket addresses directly (no second DNS lookup or proxy bypass).
    if not answers or any(
        not ip_address(row[4][0]).is_global or ip_address(row[4][0]).is_multicast
        for row in answers
    ):
        raise ValueError("non-public connector address")
    return tuple(dict.fromkeys(answers))


def connect_public(host: str, *, port: int, timeout: float, tls: bool) -> socket.socket:
    try:
        addresses = public_addresses(host, port)
    except OSError as exc:
        raise NetworkFailure(f"{host}: {failure_detail(exc)}") from exc
    context = tls_context() if tls else None
    deadline = time.monotonic() + timeout
    failures = []
    last_error: OSError | None = None
    for index, (family, kind, protocol, _, addr) in enumerate(addresses):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            failures.append("connection timeout")
            break
        # Reserve time for later DNS answers; do not let a dead IPv6/IPv4
        # address consume the entire connection budget.
        slice_seconds = min(remaining, max(0.5, remaining / (len(addresses)-index)))
        attempt_deadline = time.monotonic() + slice_seconds
        sock = None
        try:
            sock = socket.socket(family, kind, protocol)
            sock.settimeout(slice_seconds)
            sock.connect(addr)
            if context is not None:
                sock.settimeout(max(0.001, attempt_deadline-time.monotonic()))
                sock = context.wrap_socket(sock, server_hostname=host)
            sock.settimeout(timeout)
            return sock
        except OSError as exc:
            last_error = exc
            failures.append(failure_detail(exc))
            if sock is not None:
                sock.close()
            # A bad certificate is an operator-visible failure, not a
            # reason to disable verification or trust a different origin.
            if isinstance(exc, ssl.SSLCertVerificationError):
                break
        except BaseException:
            if sock is not None:
                sock.close()
            raise
    detail = "; ".join(dict.fromkeys(failures)) or "connection timeout"
    raise NetworkFailure(f"{host}: {detail}") from last_error


def _read_body(response: HTTPResponse, connection: socket.socket, host: str, limit: int,
               timeout: float, read_seconds: float) -> bytes:
    declared = response.getheader("Content-Length")
    if declared is not None and (not declared.isdecimal() or int(declared) > limit):
        raise ProviderResponseError(f"{host}: invalid or excessive provider response length (limit {limit} bytes)")
    result = bytearray()
    until = time.monotonic() + read_seconds
    while len(result) <= limit:
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("provider read deadline")
        # A Connection: close response can close the socket at end of body.
        if response.isclosed():
            part = b""
        else:
            connection.settimeout(min(timeout, remaining))
            part = response.read1(min(16384, limit + 1 - len(result)))
        if not part:
            if declared is not None and len(result) != int(declared):
                raise ProviderResponseError(f"{host}: incomplete provider response")
            return bytes(result)
        result.extend(part)
    raise ProviderResponseError(f"{host}: provider response exceeds byte limit ({limit} bytes)")


def _redact_error_json(value: object, secrets: tuple[str, ...]) -> object:
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[redacted]")
        # Errors sometimes echo a complete request or an authorization value
        # in the message itself, not just in structured fields.
        value = re.sub(r"(?i)https?://[^\s<>]+|(?<!\w)/(?:[^\s/]+/)+[^\s]*", "[redacted]", value)
        value = re.sub(r"(?i)\b(?:bearer|basic)\s+\S+", "[redacted]", value)
        value = re.sub(r"(?i)\b(?:cookie|authorization)\s*:\s*[^\r\n]+", "[redacted]", value)
        return re.sub(r"(?i)\b(?:cursor|cookie|(?:access[_-]?|refresh[_-]?)?token|secret|password|api[_-]?key|authorization)\s*[:=]\s*\S+",
                      "[redacted]", value)
    if isinstance(value, list):
        return [_redact_error_json(item, secrets) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = re.sub(r"[^a-z0-9]", "", key.lower())
            sensitive = (name in PRIVATE_URL_PARAMETERS or name in {"headers","cookies","request","url","path"} or
                         name.endswith(("token","signature","credential","secret","password","apikey","cookie","cursor")))
            if name == "code" and type(item) is int and 100 <= item <= 599:
                sensitive = False
            result[_redact_error_json(key, secrets)] = "[redacted]" if sensitive else _redact_error_json(item, secrets)
        return result
    return value


def _error_secrets(query: str, cookie_header: str | None) -> tuple[str, ...]:
    secrets = {value.strip() for part in (cookie_header or "").split(";")
               if (value := part.partition("=")[2]).strip()}
    for part in query.split("&"):
        key, _, value = part.partition("=")
        name = re.sub(r"[^a-z0-9]", "", unquote_plus(key).lower())
        if value and (name in PRIVATE_URL_PARAMETERS or name.endswith(("cursor","token","signature"))):
            secrets.update((value, unquote_plus(value)))
    return tuple(sorted(secrets, key=len, reverse=True))


def error_json_preview(value: object, query: str, cookie_header: str | None = None) -> str | None:
    try:
        clean = _redact_error_json(value, _error_secrets(query, cookie_header))
        pretty = json.dumps(clean, indent=2, allow_nan=False)
        return pretty if len(pretty) <= MAX_ERROR_JSON_BYTES else None
    except (ValueError, RecursionError):
        return None


def _capture_error(error: HTTPError, response: HTTPResponse, connection: socket.socket, host: str, limit: int,
                   timeout: float, read_seconds: float, cookie_header: str | None, query: str) -> None:
    error.body_json = None
    media = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
    plain = host in ("api.fxtwitter.com", "api.twexapi.io") and media in {"", "text/plain"}
    if response.getheader("Content-Encoding", "identity").lower() != "identity":
        error.body_note = "Encoded error response."
        return
    if not (media == "application/json" or media.endswith("+json") or plain):
        error.body_note = "Response type excluded from error previews."
        return
    try:
        body = _read_body(response, connection, host, min(limit, MAX_ERROR_JSON_BYTES),
                          timeout, min(timeout, read_seconds))
        if not body.strip():
            error.body_note = "Provider sent an empty error response."
            return
        if plain and not body.lstrip().startswith((b"{", b"[", b'"')):
            text = body.decode("utf-8").strip()
            if "<" not in text and all(c.isprintable() or c.isspace() for c in text):
                safe = _redact_error_json(text, _error_secrets(query, cookie_header))
                if len(json.dumps(safe)) <= MAX_ERROR_JSON_BYTES:
                    error.body_text = safe
                    return
            error.body_note = "No safe plain-text preview."
            return
        error.body_json = error_json_preview(json.loads(body), query, cookie_header)
        if not error.body_json:
            error.body_note = "Invalid or oversized JSON preview."
    except (ValueError, RecursionError):
        error.body_note = "Invalid or oversized error response."
    except (OSError, HTTPException):
        error.body_note = "Could not finish reading the error response."


def reusable(*, url, allowed_host, bearer, content_type, cookie_header, allow_redirects, **kwargs) -> bool:
    from .backend_rates import API_HOSTS
    return (allowed_host in API_HOSTS.values() and not allow_redirects and cookie_header is None
            and not isinstance(content_type, tuple) and urlsplit(url).scheme == "https"
            and (allowed_host != API_HOSTS["twexapi"] or bool(bearer))
            and (allowed_host != API_HOSTS["youtube"] or urlsplit(url).path == "/feeds/videos.xml"))


def session_key(host: str, bearer: str | None) -> tuple[str, bytes]:
    return host, sha256((bearer or "").encode()).digest()


class ProviderSession:
    """One verified HTTPS connection, owned exclusively by one isolated worker."""
    connection: HTTPSConnection | None = None
    timing: dict | None = None

    key: tuple[str, bytes] | None = None

    def take(self, timeout: float, key: tuple[str, bytes]) -> HTTPSConnection | None:
        if self.key is not None and self.key != key:
            self.close()
            raise ValueError("provider session origin or credential changed")
        self.key = key
        conn, self.connection = self.connection, None
        if conn is not None:
            sock = conn.sock
            # Idle connections should have no unread bytes. Retire on EOF,
            # unexpected data or TLS shutdown before attempting a new write.
            if sock is not None and not select.select([sock], [], [], 0)[0]:
                sock.settimeout(timeout)
                return conn
            conn.close()
        return None

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None


def fetch(url: str, limit: int, allowed_host: str, *, content_type: str | tuple[str, ...] | None = None,
          allow_redirects: bool = False, http_errors: bool = False,
          capture_error_json: bool = False,
          user_agent: str = "Docsrc/0.1", accept: str = "*/*",
          timeout: float = DEFAULT_TIMEOUT, read_seconds: float = DEFAULT_READ_SECONDS,
          cookie_header: str | None = None, bearer: str | None = None,
          json_body: dict | list | None = None, _session: ProviderSession | None = None) -> bytes | tuple[str, bytes]:
    if limit <= 0 or not 0 < timeout <= 60 or not 0 < read_seconds <= 180:
        raise ValueError("invalid response budget")
    target = urlsplit(url)
    plain_http = target.scheme == "http" and isinstance(content_type, tuple)
    if (
        (target.scheme != "https" and not plain_http)
        or target.hostname != allowed_host
        or target.username is not None
        or target.password is not None
        or target.port not in (None, 80 if plain_http else 443)
        or target.fragment
    ):
        raise ValueError("connector origin not allowed")
    if cookie_header is not None and (target.scheme != "https" or allow_redirects
            or isinstance(content_type, tuple) or not re.fullmatch(r"[ -~]{1,8192}", cookie_header)):
        raise ValueError("invalid credentialed request")
    if _session is not None and not reusable(url=url, allowed_host=allowed_host, bearer=bearer,
            content_type=content_type, cookie_header=cookie_header, allow_redirects=allow_redirects):
        raise ValueError("invalid provider session")
    if bearer is not None or json_body is not None:
        if (allowed_host != "api.twexapi.io" or target.scheme != "https" or allow_redirects
                or isinstance(content_type, tuple) or cookie_header is not None
                or not re.fullmatch(r"[!-~]{1,8192}", bearer or "")):
            raise ValueError("invalid authenticated API request")
    from . import backend_rates, pacing
    if read := isolated_read.get():
        with backend_rates.transport():
            return read(url=url, limit=limit, allowed_host=allowed_host, content_type=content_type,
                        allow_redirects=allow_redirects, http_errors=http_errors, capture_error_json=capture_error_json,
                        user_agent=user_agent, accept=accept, timeout=timeout, read_seconds=read_seconds,
                        cookie_header=cookie_header, bearer=bearer, json_body=json_body)
    with backend_rates.transport():
        conn = _session.take(timeout, session_key(allowed_host, bearer)) if _session else None
        if _session:
            _session.timing = {"connection_reused": conn is not None}
        if conn is None:
            conn = (HTTPConnection if plain_http else HTTPSConnection)(allowed_host, timeout=timeout)
            # Never allow http.client to reconnect outside public-address validation.
            conn.auto_open = False
            conn.sock = connect_public(allowed_host, port=80 if plain_http else 443,
                                       timeout=timeout, tls=not plain_http)
        secured = conn.sock
        try:
            with pacing.sending() as gaps:
                if _session:
                    _session.timing.update(gaps)
                conn.request(
                    "POST" if json_body is not None else "GET",
                    (target.path or "/") + ("?" + target.query if target.query else ""),
                    body=json.dumps(json_body).encode() if json_body is not None else None,
                    headers={
                        **({"Authorization": "Bearer " + bearer} if bearer else {}),
                        **({"Content-Type": "application/json"} if json_body is not None else {}),
                        "Accept-Encoding": "identity",
                        "User-Agent": user_agent,
                        "Accept": accept,
                        **({} if _session else {"Connection": "close"}),
                        **({"Cookie": cookie_header} if cookie_header is not None else {}),
                    },
                )
            try:
                res = conn.getresponse()
            except TimeoutError as exc:
                raise NetworkFailure(f"{allowed_host}: timeout waiting for response headers") from exc
            if (allow_redirects or isinstance(content_type, tuple)) and res.status in {301, 302, 303, 307, 308}:
                location = res.getheader("Location")
                if location:
                    raise Redirect(location)
            if http_errors and res.status != 200:
                error = HTTPError(url, res.status, "provider HTTP error", res.headers, None)
                if capture_error_json and 400 <= res.status <= 599:
                    _capture_error(error, res, secured, allowed_host, limit, timeout, read_seconds,
                                   "key=" + bearer if bearer else cookie_header, target.query)
                raise error
            if res.status != 200:
                raise ProviderResponseError(f"{allowed_host}: HTTP {res.status}")
            if res.getheader("Content-Encoding", "identity").lower() != "identity":
                raise ProviderResponseError(f"{allowed_host}: unsupported response encoding")
            media = res.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            typed = isinstance(content_type, tuple)
            allowed = content_type if typed else (content_type,)
            if content_type and media not in allowed:
                raise UnsupportedMedia("unsupported provider media type")
            body = _read_body(res, secured, allowed_host, limit, timeout, read_seconds)
            if (_session and conn.sock is not None and not res.will_close and res.isclosed()
                    and (res.chunked or res.length == 0)):
                _session.connection = conn
            if capture_error_json and allowed_host in ("api.fxtwitter.com", "api.twexapi.io") and not typed:
                return ProviderBody(body, provider_headers(res.headers))
            return (media, body) if typed else body
        except (HTTPError, NetworkFailure):
            raise
        except (OSError, HTTPException) as exc:
            raise NetworkFailure(f"{allowed_host}: {failure_detail(exc)}") from exc
        finally:
            if not _session or _session.connection is not conn:
                conn.close()
