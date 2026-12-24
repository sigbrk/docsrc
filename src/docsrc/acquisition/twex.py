"""TwexAPI reads and FxTwitter fallback for the X connector."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit

from . import network
from .provider_read import request_observer
from .cookies import CookieAccessError
from .api_keys import api_key
from .tweet_timeline import HOST as FX, MAX_PAGE_BYTES, cursor_value, validate_status
from .tweet_fetch import TweetResponse

HOST = "api.twexapi.io"
BASE = "https://" + HOST
PAGE = BASE + "/twitter/tweets-replies/page"
THREAD = BASE + "/twitter/tweets/thread_by_id"
LOOKUP = BASE + "/twitter/tweets/lookup"
BALANCE = BASE + "/balance"
BALANCE_BYTES = network.MAX_ERROR_JSON_BYTES
PREFIX = "twexapi:"
# Schedulers are short-lived. Share the last observation within this service
# process, scoped to the installation that owns the credential.
_status: dict[Path, dict] = {}


# Starter allows one request every five seconds, including adjacent calls
# inside a single poll. The writer owns scheduling, workers wait here.
STARTER_GAP = 5
_pacing_lock = Lock()
_next_request: dict[Path, float] = {}


def _pace(state: Path) -> None:
    with _pacing_lock:
        now = time.monotonic()
        start = max(now, _next_request.get(state, now))
        _next_request[state] = start + STARTER_GAP
    if start > now:
        time.sleep(start - now)


def configured(state: Path) -> bool:
    try:
        return bool(key(state))
    except (OSError, CookieAccessError):
        return False


def status(state: Path) -> dict:
    return _status.get(state, {}).copy()


def _update(state: Path, **values) -> None:
    _status[state] = {**status(state), **values}


def key(state: Path) -> str:
    token = api_key("twexapi", state)
    if not token:
        raise CookieAccessError("Set the TwexAPI key in Settings → Credentials.")
    return token


def clear_status(state: Path) -> None:
    _status.pop(state, None)


def credits(data: object) -> int:
    if isinstance(data, dict):
        unit = str(data.get("currency", "")).upper()
        amount = data.get("credits", data.get("balance"))
        if unit == "USD" and "credits" not in data:
            amount = Decimal(str(amount)) * 100_000
        elif unit not in ("", "CREDIT", "CREDITS") and "credits" not in data:
            raise ValueError
    else:
        amount = data
    value = Decimal(str(amount))
    if not value.is_finite() or value > 2**53 or value < 0:
        raise ValueError
    return int(value)


def _error(state: Path, code: int, detail: str) -> None:
    # 403 also means protected posts, suspended accounts or missing permission.
    if code == 402 or (code == 403 and re.search(
            r"(insufficient|not enough|no |low |out of|exhausted).{0,30}(credit|balance)"
            r"|(credit|balance).{0,30}(exhausted|insufficient|depleted|too low|run out|not enough)", detail, re.I)):
        _update(state, exhausted=True, credits=None, problem=None)
    elif code == 401 or (code == 403 and "not authenticated" in detail.lower()):
        _update(state, problem="key")


def fetch(state: Path, url: str, size: int, host: str, *, payload=None) -> bytes:
    if host != HOST or url not in (PAGE, THREAD, LOOKUP, BALANCE):
        raise ValueError("unexpected TwexAPI endpoint")
    try:
        token = key(state)
    except (OSError, CookieAccessError):
        _update(state, problem="key")
        raise network.ProviderResponseError("Check the TwexAPI key in Settings → Credentials.") from None
    _pace(state)
    observer = request_observer.get()
    if observer is None:
        return _fetch(state, url, size, token, payload)
    # Include envelope validation in the same attempt as the transport.
    with observer.request(url, host, 39):
        reset = request_observer.set(None)
        try:
            return _fetch(state, url, size, token, payload)
        finally:
            request_observer.reset(reset)


def _fetch(state, url, size, token, payload):
    try:
        raw = network.fetch(url, size, HOST, bearer=token, json_body=payload,
                            http_errors=True, capture_error_json=True, accept="application/json")
    except HTTPError as error:
        _error(state, error.code, getattr(error, "body_json", None) or getattr(error, "body_text", None) or "")
        # Never send a credentialed error body to connector diagnostics.
        raise HTTPError(url, error.code, "TwexAPI request failed", error.headers, None) from None
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError
        code = obj.get("code", 200)
        if code != 200:
            code = int(code)
            if not 1 <= code <= 999999:
                raise ValueError
            _error(state, code, str(obj.get("msg") or obj.get("detail") or obj.get("message") or obj.get("error")))
            error = HTTPError(url, code, "TwexAPI request failed", None, None)
            error.api_status = code
            raise error
        if url == BALANCE:
            amount = credits(obj["data"])
            _update(state, credits=amount, checked_at=datetime.now(timezone.utc).isoformat(),
                    exhausted=amount == 0, problem=None)
            return raw
        result = normalize(url, obj, payload)
        _update(state, problem=None, exhausted=False)
        return TweetResponse(raw, url, result)
    except (ValueError, KeyError, AttributeError, TypeError, InvalidOperation, OverflowError, RecursionError):
        error = network.ProviderResponseError("Invalid TwexAPI response.")
        error.http_response = HTTPError(url, 200, "Invalid TwexAPI response", None, None)
        raise error from None


def post(item: dict, *, quoted: bool = False) -> dict:
    user = item["user"]
    handle = user["screen_name"]
    sid = str(item.get("tweet_id") or item["id"])
    if item.get("id") and str(item["id"]) != sid:
        raise ValueError
    node = {"id": sid, "url": f"https://x.com/{handle}/status/{sid}",
            "author": {k: user[k] for k in ("id", "screen_name", "name") if user.get(k)},
            "text": item.get("full_text") or item.get("text"),
            "created_at": item.get("created_at") or item.get("created_at_datetime")}
    if item.get("lang"):
        node["lang"] = item["lang"]
    if item.get("in_reply_to") or item.get("in_reply_to_screen_name"):
        node.update(replying_to_status=str(item.get("in_reply_to") or ""),
                    replying_to=item.get("in_reply_to_screen_name") or "")
    for link in item.get("urls") or []:
        if isinstance(link, str) and re.fullmatch(r"https://(?:x|twitter)\.com/i/article/\d+", link):
            if link not in node["text"]:
                node["text"] += " " + link
    if not quoted and isinstance(item.get("quote"), dict):
        node["quote"] = post(item["quote"], quoted=True)
    for media in item.get("media") or []:
        kind = media["type"]
        if kind == "photo":
            asset = {"url": media["media_url"]}
            group = "photos"
        elif kind in ("video", "animated_gif"):
            variants = (media.get("video_info") or {}).get("variants") or media.get("streams") or []
            videos = [v for v in variants if v.get("url") and
                      (v.get("content_type") == "video/mp4" or ".mp4" in v["url"])]
            if not videos:
                raise ValueError
            asset = {"url": max(videos, key=lambda v: int(v.get("bitrate") or 0))["url"]}
            group = "videos"
        else:
            raise ValueError
        node.setdefault("media", {}).setdefault(group, []).append(asset)
    return validate_status(node)


def normalize(url: str, obj: dict, payload: dict | list) -> dict:
    rows = obj["data"]
    if not isinstance(rows, list):
        raise ValueError
    nodes = [post(row) for row in rows if row is not None and not row.get("retweeted_tweet")]
    if url == PAGE:
        more = obj["has_next_page"]
        cursor = cursor_value(obj.get("next_cursor"))
        if type(more) is not bool or (more and not cursor):
            raise ValueError
        return {"code": 200, "results": nodes, "cursor": {"bottom": cursor_value(PREFIX + cursor) if more else None}}
    sid = payload["tweet_id"] if url == THREAD else payload[0]
    focal = next((n for n in nodes if n["id"] == sid), None)
    if not focal:
        raise ValueError
    from .x_article import focal_article_id
    if focal_article_id(focal):
        # Only FxTwitter supplies the article body required by the producer.
        raise ValueError
    if url == THREAD:
        return {"code": 200, "status": focal, "thread": nodes}
    return {"code": 200, "tweet": focal}


def tweet_transport(state: Path, live_http, *, on_attempt=None, on_error=None):
    """Use the same thread and status routing in scheduled and reviewed saves."""
    def transport(url, *, media=False, retries=2, limit=None):
        if media:
            return live_http(url, media=True, retries=retries, limit=limit)

        def read(endpoint, size, host, **options):
            if host != HOST:
                return live_http(endpoint, retries=retries, limit=size,
                                 on_attempt=on_attempt, on_error=on_error)
            if on_attempt:
                on_attempt(endpoint)
            try:
                return fetch(state, endpoint, size, host, **options)
            except (OSError, ValueError) as error:
                if on_error:
                    on_error(endpoint, error)
                raise

        return route(state, True, read)(url, limit, urlsplit(url).hostname)
    return transport


class RetryFx(Exception):
    """History must reserve another request slot before trying FxTwitter."""


def refresh(get) -> None:
    try:
        get(BALANCE, BALANCE_BYTES, HOST)
    except (OSError, network.ProviderResponseError) as error:
        if isinstance(error, HTTPError) and error.code == 429:
            raise


def supports_lookup(url: str) -> bool:
    parts = urlsplit(url)
    return parts.hostname == FX and bool(re.fullmatch(r"/(2/thread|i/status)/(\d+)", parts.path))


def route(state: Path, enabled: bool, get, *, history: bool = False, check_balance: bool = False):
    """Route shared fetcher requests. A continuation always belongs to one provider."""
    def request(url: str, size: int, host: str) -> bytes:
        parts = urlsplit(url)
        if host != FX or parts.hostname != FX:
            return get(url, size, host)
        timeline = re.fullmatch(r"/2/profile/(\w+)/statuses", parts.path)
        lookup = re.fullmatch(r"/(2/thread|i/status)/(\d+)", parts.path)
        if timeline:
            query = parse_qs(parts.query)
            cursor = query.get("cursor", [""])[0]
            if cursor and not cursor.startswith(PREFIX):
                return get(url, size, host)
            if enabled and check_balance and not cursor:
                refresh(get)
            endpoint = PAGE
            payload = {"screen_name": timeline[1]}
            if cursor:
                payload["next_cursor"] = cursor[len(PREFIX):]
                # On failover replay from the head, never leak a foreign cursor.
                query.pop("cursor")
                url = parts._replace(query=urlencode(query, doseq=True)).geturl()
        elif lookup:
            endpoint = THREAD if lookup[1] == "2/thread" else LOOKUP
            payload = {"tweet_id": lookup[2]} if endpoint == THREAD else [lookup[2]]
        else:
            return get(url, size, host)
        retry_balance = bool(timeline and not cursor and not history and not check_balance)
        if enabled and (history or retry_balance or not status(state).get("exhausted")):
            try:
                return get(endpoint, size, HOST, payload=payload)
            except (OSError, network.ProviderResponseError) as error:
                if isinstance(error, HTTPError) and error.code == 429:
                    raise
                if observe := getattr(request_observer.get(), "fallback", None):
                    observe("TwexAPI request failed", "twitter")
                if history:
                    if status(state).get("exhausted"):
                        reason = "TwexAPI credits exhausted"
                    elif isinstance(error, HTTPError):
                        reason = f"TwexAPI {error.code} inside HTTP 200" if getattr(error,"api_status",None) else f"TwexAPI HTTP {error.code}"
                    elif isinstance(error, OSError):
                        reason = "TwexAPI network error"
                    else:
                        reason = "TwexAPI response could not be used"
                    raise RetryFx(reason) from None
        elif enabled:
            if observe := getattr(request_observer.get(), "fallback", None):
                observe("TwexAPI credits exhausted", "twitter")
        return get(url, size, host)
    return request
