"""Opt-in, host-local subscriber acquisition from Substack's unofficial post API.

No browser state, login automation, archive enumeration or credential-bearing
configuration. Only explicitly configured publications receive a session cookie.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .network import clean_url, fetch, ProviderResponseError, configured_mib
from .render import plain_html

COOKIES_ENV = "DOCSRC_SUBSTACK_COOKIES_DIR"
DEFAULT_POST_BYTES = 1024 * 1024
SESSION_NAMES = frozenset({"substack.sid", "connect.sid"})
SHARED_COOKIE = "substack.com.cookie"
PAID_AUDIENCES = frozenset({"only_paid", "founding"})


class SubstackAccessError(ProviderResponseError):
    """Only fixed, non-sensitive explanations may be emitted."""


def default_post_bytes() -> int:
    return configured_mib("DOCSRC_SUBSTACK_MAX_POST_MIB", DEFAULT_POST_BYTES)


def native_host(host: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]*\.substack\.com", host)) and host != "www.substack.com"


def publication_host(host: str) -> bool:
    """Native publication or exact custom DNS hostname, not a root account host."""
    if host == "substack.com" or host.endswith(".substack.com"):
        return native_host(host)
    return len(host) <= 253 and bool(re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", host))


def post_endpoint(locator: str, host: str) -> tuple[str, str]:
    url = urlsplit(clean_url(locator))
    if (not publication_host(host) or url.scheme != "https" or url.netloc != host
            or not re.fullmatch(r"/p/[A-Za-z0-9_-]{1,512}/?", url.path)):
        raise SubstackAccessError("Authenticated Substack needs a same-publication HTTPS post URL.")
    path = url.path.rstrip("/")
    return f"https://{host}{path}", f"https://{host}/api/v1/posts/{path[3:]}"


def session_cookie(host: str) -> str:
    """Read an exact-host override or explicitly shared native-domain session."""
    try:
        if not publication_host(host):
            raise ValueError
        directory = Path(os.environ.get(COOKIES_ENV, ""))
        if not directory.is_absolute():
            raise ValueError
        parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(parent)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                fd = os.open(host + ".cookie", flags, dir_fd=parent)
            except FileNotFoundError:
                # Only an explicitly shared .substack.com session may be
                # sent to other native publication subdomains. A missing
                # custom-domain cookie never falls back to this file.
                if not native_host(host):
                    raise
                fd = os.open(SHARED_COOKIE, flags, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or not 0 < info.st_size <= 8192):
                raise ValueError
            raw = stream.read(8193)
        if len(raw) != info.st_size:
            raise ValueError
        values = {}
        for pair in raw.decode("ascii").strip("\n").split(";"):
            name, sep, value = pair.strip(" ").partition("=")
            # RFC 6265 cookie-octet (no separators, quotes or controls).
            if (not sep or name not in SESSION_NAMES or name in values
                    or not re.fullmatch(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+", value)):
                raise ValueError
            values[name] = value
        if not values:
            raise ValueError
        return "; ".join(f"{name}={value}" for name,value in values.items())
    except (OSError, ValueError):
        raise SubstackAccessError(
            "Configure a private local Substack session file (DOCSRC_SUBSTACK_COOKIES_DIR); see the connector guide."
        ) from None


def fetch_post(url: str, size: int, host: str, *, authenticated: bool = True) -> bytes:
    # No credentials ever accompany ordinary web/RSS retrieval or redirects.
    if (not publication_host(host) or not re.fullmatch(
            rf"https://{re.escape(host)}/api/v1/posts/[A-Za-z0-9_-]{{1,512}}", url)):
        raise SubstackAccessError("Invalid authenticated Substack endpoint.")
    cookie = session_cookie(host) if authenticated else None
    return fetch(url, size, host, content_type="application/json",
                 accept="application/json", http_errors=True, cookie_header=cookie)


@dataclass(frozen=True)
class Post:
    id: int
    audience: str
    reported_words: int
    text: str
    html: str

    @property
    def words(self) -> int:
        return len(self.text.split())

    @property
    def corroborated(self) -> bool:
        # Provider count is an independent sanity check, not a completeness
        # guarantee. Different HTML/word conventions can yield discrepancies.
        return self.reported_words > 0 and 0.9 <= self.words / self.reported_words <= 1.15


def parse_post(raw: bytes, canonical: str) -> Post:
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        if (type(data.get("id")) is not int or data["id"] <= 0
                or data.get("canonical_url") != canonical
                or data.get("slug") != canonical.rsplit("/", 1)[1]
                or data.get("audience") not in {"everyone", *PAID_AUDIENCES}
                or type(data.get("wordcount")) is not int or data["wordcount"] <= 0):
            raise ValueError
        # Never persist the personalized response object (e.g. account
        # profile, subscription status, tokens); extract just the body.
        html = data.get("body_html") or ""
        if not isinstance(html, str):
            raise ValueError
        text = plain_html(html)
        return Post(data["id"], data["audience"], data["wordcount"], text, html)
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise SubstackAccessError("Substack post response has an unsupported structure or mismatched identity.") from None


def verify_body(post: Post, preview: str) -> None:
    if not post.text or not post.corroborated:
        raise SubstackAccessError("Substack did not return a body consistent with the reported article length.")
    if post.audience in PAID_AUDIENCES and (
            post.words <= len(preview.split()) + (2 if preview else 0)
            or " ".join(post.text.split()) == " ".join(preview.split())):
        raise SubstackAccessError("Subscriber body could not be distinguished from the public preview; refresh the session or check access.")


def probe(locator: str, *, ending: str | None = None) -> dict:
    """Two bounded same-post requests; no registry, files or article output."""
    host = urlsplit(clean_url(locator)).hostname or ""
    canonical, endpoint = post_endpoint(locator, host)
    public_status = 200
    post_limit = default_post_bytes()
    try:
        public = parse_post(fetch_post(endpoint, post_limit, host, authenticated=False), canonical)
    except HTTPError as error:
        if error.code not in {401, 403}:
            raise
        public_status, public = error.code, None
    subscriber = parse_post(fetch_post(endpoint, post_limit, host), canonical)
    if public is not None and (public.id != subscriber.id or public.audience != subscriber.audience):
        raise SubstackAccessError("Public and subscriber responses disagree on post identity.")
    verified = False
    try:
        verify_body(subscriber, public.text if public is not None else "")
        verified = subscriber.audience in PAID_AUDIENCES
    except SubstackAccessError:
        pass
    report = {"audience": subscriber.audience, "public_status": public_status,
            "public_words": public.words if public is not None else 0,
            "subscriber_words": subscriber.words, "reported_words": subscriber.reported_words,
            "subscriber_length_corroborated": subscriber.corroborated,
            "paid_body_distinguished": verified}
    if ending is not None:
        normalized = " ".join(ending.split())
        report["ending_matches"] = bool(normalized and " ".join(subscriber.text.split()).endswith(normalized))
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe one paid Substack article without saving its content.")
    parser.add_argument("post_url")
    parser.add_argument("--check-ending", action="store_true",
                        help="Compare an ending copied locally from your signed-in browser; print only a boolean.")
    args = parser.parse_args()
    try:
        ending = input("Paste the final sentence of the paid article: ") if args.check_ending else None
        report = probe(args.post_url, ending=ending)
        print(json.dumps(report, indent=2))
        return 0 if report["paid_body_distinguished"] and report.get("ending_matches", True) else 1
    except HTTPError as error:
        print(f"Substack probe: HTTP {error.code}")
    except SubstackAccessError as error:
        print(f"Substack probe: {error}")
    except (ValueError, OSError):
        print("Substack probe: invalid URL or retrieval failed.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
