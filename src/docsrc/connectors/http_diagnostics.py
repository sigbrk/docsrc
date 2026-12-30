"""Bounded request and response metadata for connector troubleshooting."""
from __future__ import annotations

from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import uuid4

from docsrc.acquisition.network import retry_hint
from docsrc.acquisition.substack import ARCHIVE_QUERY

HTTP_FAILURE_RETENTION = timedelta(hours=24)
MAX_ACTIVITY_ERRORS = 256


def http_failure_cutoff(now):
    return (now - HTTP_FAILURE_RETENTION).astimezone(timezone.utc).isoformat(timespec="microseconds")


def record_http_failure(accounting, response, now):
    # A transport error may also become the poll/archival error. Keep a
    # single copy of its preview even if the adapter retries or wraps it.
    cutoff = http_failure_cutoff(now)
    recent = [event for event in accounting.get("http_failures", [])
              if event["at"] > cutoff and event["id"] != response["id"]]
    accounting["http_failures"] = [*recent, response][-MAX_ACTIVITY_ERRORS:]


def current_http_reference(error, now):
    if error and error.get("response_id") and error.get("at", "") <= http_failure_cutoff(now):
        return {key:value for key,value in error.items() if key != "response_id"}
    return error


def expire_connector_diagnostics(db, now):
    cutoff = http_failure_cutoff(now)
    with db:
        for path in ("$.http_failures","$.poll_activity.archive_errors"):
            db.execute("""UPDATE connector_runtime AS runtime SET counts=json_set(counts,?,json((
                SELECT json_group_array(json(f.value)) FROM json_each(runtime.counts,?) f
                WHERE json_extract(f.value,'$.at')>?)))
                WHERE EXISTS (SELECT 1 FROM json_each(runtime.counts,?) f
                    WHERE json_extract(f.value,'$.at')<=?)""", (path,path,cutoff,path,cutoff))


def http_failure(error, provider, source_key, lane, at, *, request_url=None, authenticated=None):
    if authenticated is None:
        authenticated = getattr(error, "subscriber_request", None)
    response = error if isinstance(error, HTTPError) else getattr(error, "http_response", None)
    if not isinstance(response, HTTPError) or not (100 <= response.code <= 599 or
            getattr(response,"api_status",None) and urlsplit(response.url).hostname=="api.twexapi.io"):
        return None

    try:
        request = urlsplit(request_url or response.url or "")
    except ValueError:
        request = urlsplit("")
    source = urlsplit(source_key or "")
    if not getattr(response, "response_id", None):
        response.response_id = uuid4().hex
    result = {"id":response.response_id, "at":at, "lane":lane, "status":response.code,
              "host":request.hostname, "source":source.hostname}
    if response.code == 429:
        for name, gap in getattr(response, "dispatch_gaps", {}).items():
            if name == "connection_reused" and type(gap) is bool:
                result[name] = gap
            if (name in ("dispatch_gap_ms", "search_gap_ms", "write_gap_ms", "search_write_gap_ms")
                    and type(gap) is int and gap >= 0):
                result[name] = gap
    if provider == "twitter" and re.fullmatch(r"/[A-Za-z0-9_]{1,15}", source.path):
        result["source"] = "@" + source.path[1:]
    if provider == "reddit" and re.fullmatch(r"/user/[a-z0-9_-]{3,20}", source.path):
        result["source"] = "u/" + source.path.rsplit("/", 1)[-1]
        if request.path in {"/api/posts/search", "/api/comments/search", "/api/posts/ids"}:
            result["endpoint"] = request.path
    if authenticated is not None:
        result["subscriber_request"] = authenticated
    if request.hostname == "api.twexapi.io":
        if getattr(response,"api_status",None):
            result.update(http_status=200,api_status=response.code)
        elif response.code==200:
            result["body_note"]="Invalid TwexAPI response"
        if message := getattr(response,"twex_message",None):
            result["body_text"]=message
        if note := getattr(response,"twex_note",None):
            result["body_note"]=note
        # A credentialed API may echo request fields. Keep only safe metadata.
        if request.path in {"/balance","/twitter/tweets-replies/page","/twitter/advanced_search/page","/twitter/tweets/thread_by_id","/twitter/tweets/lookup"}:
            result["endpoint"]=request.path
    else:
        if body_json := getattr(response, "body_json", None):
            result["body_json"] = body_json
        if note := getattr(response, "body_note", None):
            result["body_note"] = note

    # Paths may contain private article slugs, tokens or opaque cursors.
    # Retain only known route templates and whether a continuation was requested.
    if provider == "twitter" and request.hostname == "api.fxtwitter.com":
        if getattr(response, "api_status", None):
            result.update(http_status=200, api_status=response.code)
        if text := getattr(response, "body_text", None):
            result["body_text"] = text
        if request.path == "/2/search/users":
            result["endpoint"] = "/2/search/users"
        elif re.fullmatch(r"/2/profile/[A-Za-z0-9_]{1,15}", request.path):
            result["endpoint"] = "/2/profile/{handle}"
        elif re.fullmatch(r"/2/profile/[A-Za-z0-9_]{1,15}/statuses", request.path):
            result["endpoint"] = "/2/profile/{handle}/statuses"
            params = request.query.split("&")
            result["continuation"] = any(pair.startswith("cursor=") for pair in params)
            result["with_replies"] = "with_replies=true" in params
            for param in params:
                if re.fullmatch(r"count=(?:[1-9][0-9]?|100)", param):
                    result["page_size"] = int(param[6:])
        elif re.fullmatch(r"/2/thread/[0-9]+", request.path):
            result["endpoint"] = "/2/thread/{id}"
        elif re.fullmatch(r"/[A-Za-z0-9_]{1,15}/status/[0-9]+", request.path):
            result["endpoint"] = "/{handle}/status/{id}"
    elif provider == "substack":
        if request.path == "/api/v1/archive":
            result["endpoint"] = request.path
            query = ARCHIVE_QUERY.fullmatch(request.query)
            if query:
                result.update(sort="new", continuation=query[1] is not None)
        elif request.path.startswith("/api/v1/posts/"):
            result["endpoint"] = "/api/v1/posts/{slug}"
        elif request.path == "/feed":
            result["endpoint"] = "/feed"

    headers = response.headers or {}
    media = headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if media in {"application/json", "application/problem+json", "text/html", "text/plain",
                 "text/xml", "application/xml", "application/rss+xml", "application/atom+xml"}:
        result["content_type"] = media
    size = headers.get("Content-Length", "")
    if re.fullmatch(r"[0-9]{1,15}", size):
        result["content_length"] = int(size)
    retry = headers.get("Retry-After", "")
    if re.fullmatch(r"[0-9]{1,10}", retry):
        result["retry_after_seconds"] = int(retry)
    elif 0 < len(retry) <= 64:
        try:
            retry_at = parsedate_to_datetime(retry)
            if retry_at.utcoffset() is not None:
                result["retry_after_at"] = retry_at.isoformat()
        except (ValueError, OverflowError):
            pass
    if hint := retry_hint(response):
        result["retry_after_seconds"]=max(result.get("retry_after_seconds",0),hint)
    ray = headers.get("CF-Ray", "")
    if re.fullmatch(r"[A-Fa-f0-9]{16}-[A-Z]{3}", ray):
        result["cloudflare_ray"] = ray
    return result
