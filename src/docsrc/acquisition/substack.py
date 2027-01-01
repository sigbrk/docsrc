"""Opt-in, host-local subscriber acquisition from Substack's unofficial post API.

No browser state, login automation or credential-bearing
configuration. Only explicitly configured publications receive a session cookie.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import unquote_plus, urlencode, urlsplit

from .network import clean_url, fetch, ProviderResponseError, configured_mib
from .render import plain_html
from .cookies import CookieAccessError, CookieMissingError, cookie_directory, read_cookie_snapshot

COOKIES_ENV = "DOCSRC_SUBSTACK_COOKIES_DIR"
DEFAULT_POST_BYTES = 1024 * 1024
SESSION_NAMES = frozenset({"substack.sid", "connect.sid"})
SHARED_COOKIE = "substack.com.cookie"
PAID_AUDIENCES = frozenset({"only_paid", "founding"})
FREE_SUBSCRIBER_AUDIENCES = frozenset({"only_free", "only_subscribers"})
GATED_AUDIENCES = PAID_AUDIENCES | FREE_SUBSCRIBER_AUDIENCES
KNOWN_AUDIENCES = GATED_AUDIENCES | {"everyone"}
ARCHIVE_QUERY = re.compile(r"sort=new(?:&cursor=((?:[A-Za-z0-9_.~+\-]|%[0-9A-F]{2})+))?")


class SubstackAccessError(ProviderResponseError):
    """Only fixed, non-sensitive explanations may be emitted."""


class SubstackCookieError(SubstackAccessError):
    """Local subscriber-session lookup failed before making an HTTP request."""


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


def session_cookie(host: str, *, installation_state: Path | None = None) -> str:
    """Read an exact-host override or explicitly shared native-domain session."""
    header, _, _ = _read_session_cookie(host, installation_state)
    return header


def check_session_cookie(host: str, *, installation_state: Path) -> dict:
    """Check the same local session as acquisition without exposing it or sending it."""
    try:
        _, filename, location = _read_session_cookie(host, installation_state)
    except SubstackCookieError as exc:
        return {"status":"unreadable", "detail":str(exc)}
    return {"status":"readable", "detail":f"Docsrc can read {filename} under {location}. "
            "Retry the failed operation to check subscriber access with Substack."}


def session_directory(state: Path | None):
    override = os.environ.get(COOKIES_ENV)
    return cookie_directory("substack.com", state=state,
                            override=Path(override) if override is not None else None)


def _read_session_cookie(host: str, installation_state: Path | None) -> tuple[str, str, str]:
    if not publication_host(host):
        raise SubstackAccessError("Invalid Substack publication hostname.")
    configured = os.environ.get(COOKIES_ENV)
    if configured == "":
        raise SubstackCookieError(
            "Substack cookie lookup is disabled by an empty DOCSRC_SUBSTACK_COOKIES_DIR override. "
            "Unset it or set an absolute directory in the Docsrc service environment, then restart.")
    location = ("the directory selected by DOCSRC_SUBSTACK_COOKIES_DIR" if configured is not None
                else "cookies/substack.com/ in the selected Docsrc state directory")
    host_file = host + ".cookie"
    expected = (f"{host_file} or {SHARED_COOKIE}" if native_host(host) else host_file)
    filename = expected
    try:
        with session_directory(installation_state) as parent:
            filename = host_file
            try:
                raw, _ = read_cookie_snapshot(filename, 8192, directory=parent)
            except FileNotFoundError:
                # Only native publication subdomains may use the shared session.
                if not native_host(host):
                    raise
                filename = SHARED_COOKIE
                raw, _ = read_cookie_snapshot(filename, 8192, directory=parent)
    except CookieMissingError as exc:
        help_location = ("Check the override in the Docsrc service environment."
                         if configured is not None else
                         "Put cookies/ inside the State directory shown in Settings → Installation. "
                         "For a separate folder, set DOCSRC_SUBSTACK_COOKIES_DIR to the absolute path "
                         "of its substack.com directory in the service environment and restart.")
        raise SubstackCookieError(f"{exc} The running service looked for {expected} under {location}. "
                                  f"{help_location} No request was sent to Substack.") from None
    except CookieAccessError as exc:
        raise SubstackCookieError(f"{exc} Check {filename} under {location}, then retry.") from None
    except OSError:
        raise SubstackCookieError(f"Cannot read {filename} under {location}. Check the server's file permissions and retry.") from None

    return parse_session_cookie(raw, filename, location), filename, location


def parse_session_cookie(raw: bytes, filename: str, location: str) -> str:
    values = {}
    try:
        # Browser exports sometimes end the final pair with a delimiter.
        header = raw.decode("ascii").strip(" \t\r\n").removesuffix(";")
        for pair in header.split(";"):
            name, sep, value = pair.strip(" \t").partition("=")
            # RFC 6265 cookie-octet (no separators, quotes or controls).
            if (not sep or name not in SESSION_NAMES or name in values
                    or not re.fullmatch(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+", value)):
                raise ValueError
            values[name] = value
        if not values:
            raise ValueError
    except ValueError:
        raise SubstackCookieError(
            f"Invalid format in {filename} under {location}. Paste the actual cookie name and value as "
            "substack.sid=VALUE or connect.sid=VALUE (separate both with a semicolon). "
            "Use Settings → Credentials or a local editor. Then retry.") from None
    return "; ".join(f"{name}={value}" for name,value in values.items())


def fetch_post(url: str, size: int, host: str, *, authenticated: bool = True,
               installation_state: Path | None = None) -> bytes:
    # No credentials ever accompany ordinary web/RSS retrieval or redirects.
    if (not publication_host(host) or not re.fullmatch(
            rf"https://{re.escape(host)}/api/v1/posts/[A-Za-z0-9_-]{{1,512}}", url)):
        raise SubstackAccessError("Invalid authenticated Substack endpoint.")
    return _fetch_json(url, size, host, authenticated=authenticated, installation_state=installation_state)


def archive_listing_url(host: str, cursor: str | None) -> str:
    query = {"sort": "new"}
    if cursor is not None:
        if (not isinstance(cursor, str) or not 0 < len(cursor) <= 2048
                or any(ord(c) < 32 or ord(c) == 127 for c in cursor)):
            raise SubstackAccessError("Invalid Substack archive cursor.")
        query["cursor"] = cursor
    return clean_url(f"https://{host}/api/v1/archive?" + urlencode(query))


def fetch_archive(url: str, size: int, host: str, *, authenticated: bool = True,
                  installation_state: Path | None = None) -> bytes:
    # Credentials are scoped to the explicit publication and this exact
    # archive listing route, never to arbitrary links or redirect targets.
    base, _, query = url.partition("?")
    match = ARCHIVE_QUERY.fullmatch(query)
    try:
        if (not publication_host(host) or base != f"https://{host}/api/v1/archive" or not match
                or url != archive_listing_url(host, unquote_plus(match[1], errors="strict") if match[1] else None)):
            raise ValueError
    except ValueError:
        raise SubstackAccessError("Invalid authenticated Substack archive endpoint.") from None
    return _fetch_json(url, size, host, authenticated=authenticated, installation_state=installation_state)


def _fetch_json(url: str, size: int, host: str, *, authenticated: bool,
                installation_state: Path | None) -> bytes:
    cookie = session_cookie(host, installation_state=installation_state) if authenticated else None
    try:
        return fetch(url, size, host, content_type="application/json",
                     accept="application/json", http_errors=True, capture_error_json=True, cookie_header=cookie)
    except HTTPError as exc:
        if authenticated and exc.code in (401, 403):
            error = SubstackAccessError(
                f"Substack rejected the authenticated request (HTTP {exc.code}). Open the post in your signed-in "
                "browser, confirm the subscription permits access, refresh the local session cookie and retry.")
            error.http_response = exc
            raise error from None
        raise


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
    # The RSS post slug is already validated by post_endpoint. Include it in
    # diagnostics, never a URL or field value from the personalized response.
    slug = urlsplit(canonical).path.rsplit("/", 1)[-1]

    def invalid(reason: str) -> SubstackAccessError:
        return SubstackAccessError(f"Substack post validation failed: {reason} (Post: {slug})")

    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise invalid("the API did not return valid JSON. Retry or open the post in your browser.") from None
    if not isinstance(data, dict):
        raise invalid("the API returned an unexpected JSON structure, not a post object. Retry or open the post in your browser.")
    if type(data.get("id")) is not int or data["id"] <= 0:
        raise invalid("missing or invalid post ID (id). The article identity cannot be verified.")
    if data.get("slug") != slug:
        raise invalid("the returned post slug is missing or differs from the RSS post. Check that the publication URL is correct.")
    returned_url = data.get("canonical_url")
    if not isinstance(returned_url, str) or not returned_url:
        raise invalid("the API did not provide a canonical_url. The article identity cannot be verified.")
    try:
        # Normalize only equivalent URLs: never accept a different host or
        # slug, even when the API suggests another publication origin.
        returned_canonical, _ = post_endpoint(returned_url, urlsplit(canonical).netloc)
    except ValueError:
        raise invalid("the API canonical_url does not identify a valid post on this publication. Check the publication's final HTTPS URL in your browser.") from None
    if returned_canonical != canonical:
        raise invalid("the API canonical_url points to a different post than the RSS entry.")
    audience = data.get("audience")
    if audience is None or audience == "":
        raise invalid("the API response has no audience field value. Subscriber access cannot be verified.")
    if not isinstance(audience, str):
        raise invalid("the API audience field is not a string. Subscriber access cannot be verified.")
    if audience not in KNOWN_AUDIENCES:
        raise invalid("the API returned an unrecognized audience field value. Subscriber access cannot be verified.")
    words = data.get("wordcount")
    if type(words) is not int or words <= 0:
        raise invalid("missing or invalid wordcount. The API did not supply a positive article word count to verify retrieval.")
    # Never persist the personalized response object (e.g. account
    # profile, subscription status, tokens); extract just the body.
    html = data.get("body_html")
    if html is None:
        html = ""
    if not isinstance(html, str):
        raise invalid("body_html is not article HTML. Retry or open the post in your browser.")
    try:
        text = plain_html(html)
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise invalid("body_html could not be decoded as article HTML. Retry or open the post in your browser.") from None
    return Post(data["id"], audience, words, text, html)


def verify_body(post: Post, preview: str = "", *, preview_words: int | None = None) -> None:
    count = len(preview.split()) if preview_words is None else preview_words
    if not post.text:
        raise SubstackAccessError("Substack returned no article body. Confirm you can read the post in your signed-in browser, refresh the local session cookie and retry.")
    if post.audience in GATED_AUDIENCES and (
            post.words <= count + (2 if count else 0)
            or " ".join(post.text.split()) == " ".join(preview.split())):
        raise SubstackAccessError("Substack still returned text indistinguishable from the public preview. Confirm subscriber access in your signed-in browser, refresh the local session cookie and retry.")
    if not post.corroborated:
        raise SubstackAccessError(
            f"Substack returned {post.words:,} visible words but reported {post.reported_words:,}. "
            "Full retrieval cannot be verified. Check the article in your signed-in browser; if the full text is visible, "
            "use the Docsrc web extension to save it rather than accepting an unverified preview.")


def probe(locator: str, *, ending: str | None = None, installation_state: Path | None = None) -> dict:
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
    subscriber = parse_post(fetch_post(endpoint, post_limit, host, installation_state=installation_state), canonical)
    if public is not None and (public.id != subscriber.id or public.audience != subscriber.audience):
        raise SubstackAccessError("Public and subscriber responses disagree on post identity.")
    verified = False
    try:
        verify_body(subscriber, public.text if public is not None else "")
        verified = subscriber.audience in GATED_AUDIENCES
    except SubstackAccessError:
        pass
    report = {"audience": subscriber.audience, "public_status": public_status,
            "public_words": public.words if public is not None else 0,
            "subscriber_words": subscriber.words, "reported_words": subscriber.reported_words,
            "subscriber_length_corroborated": subscriber.corroborated,
            "subscriber_body_distinguished": verified}
    if ending is not None:
        normalized = " ".join(ending.split())
        report["ending_matches"] = bool(normalized and " ".join(subscriber.text.split()).endswith(normalized))
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe one subscriber-only Substack article without saving its content.")
    parser.add_argument("post_url")
    parser.add_argument("--installation", type=Path, help="Docsrc private state directory (defaults to the normal installation)")
    parser.add_argument("--check-ending", action="store_true",
                        help="Compare an ending copied locally from your signed-in browser; print only a boolean.")
    args = parser.parse_args()
    try:
        ending = input("Paste the final sentence of the subscriber article: ") if args.check_ending else None
        report = probe(args.post_url, ending=ending, installation_state=args.installation)
        print(json.dumps(report, indent=2))
        return 0 if report["subscriber_body_distinguished"] and report.get("ending_matches", True) else 1
    except HTTPError as error:
        print(f"Substack probe: HTTP {error.code}")
    except SubstackAccessError as error:
        print(f"Substack probe: {error}")
    except (ValueError, OSError):
        print("Substack probe: invalid URL or retrieval failed.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
