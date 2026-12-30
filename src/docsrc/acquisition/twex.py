"""TwexAPI reads and FxTwitter fallback for the X connector."""
from __future__ import annotations

from math import ceil
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from contextlib import nullcontext
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit

from . import backend_rates, network, pacing, twex_credits as usage
from .twex_credits import status, update as _update, clear as clear_status
from .tweet_identity import repost_text
from .provider_read import request_observer, transport_seconds
from .cookies import CookieAccessError
from .api_keys import api_key
from .tweet_timeline import HOST as FX, MAX_PAGE_BYTES, cursor_value, validate_status, page_metrics, account_created, account_statuses
from .tweet_fetch import LIVE_JSON_TIMEOUT, TweetResponse

HOST = "api.twexapi.io"
BASE = "https://" + HOST
PAGE = BASE + "/twitter/tweets-replies/page"
SEARCH = BASE + "/twitter/advanced_search/page"
THREAD = BASE + "/twitter/tweets/thread_by_id"
LOOKUP = BASE + "/twitter/tweets/lookup"
BALANCE = BASE + "/balance"
BALANCE_BYTES = network.MAX_ERROR_JSON_BYTES
PREFIX = "twexapi:"


# Published account and advanced-search limits in requests per second.
# https://docs.twexapi.io/guides/rate-limits
TIERS = {"starter": (.2, .1), "mini": (1, .2), "lite": (3, .5), "basic": (5, 1),
         "standard": (5, 2), "pro": (10, 2), "business": (20, 5), "scale": (20, 5)}
STARTER_GAP = 5


PLAN_RATES = {
    name: dict(requests_per_hour=int(qps*3600),
               endpoints={"search": int(search*3600)})
    for name,(qps,search) in TIERS.items()
}


def detected_rates(state):
    account = status(state) if state else {}
    tier = account.get("tier")
    rpm = account.get("rate_limit_per_minute")
    normal, search = TIERS.get(tier, TIERS["starter"])
    hourly = int(normal * 3600)
    if rpm:
        hourly = min(hourly, rpm * 60)
    return dict(tier=tier, reported_per_minute=rpm, requests_per_hour=hourly,
                concurrency=backend_rates.initial_width(hourly / 3600), start_spacing=True, presets=PLAN_RATES,
                endpoints={"search": int(search * 3600)})


def endpoint_group(url):
    return "search" if url == SEARCH else None


def _rates(state):
    rate = backend_rates.resolve(state, "twexapi", detected_rates(state))
    rate["interval_seconds"] = 3600 / rate["requests_per_hour"]
    return rate


def configured(state: Path) -> bool:
    try:
        return bool(key(state))
    except (OSError, CookieAccessError):
        return False


def key(state: Path) -> str:
    token = api_key("twexapi", state)
    if not token:
        raise CookieAccessError("Set the TwexAPI key in Settings → Credentials.")
    return token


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


def _error(state: Path, code: int, detail: str) -> str:
    """Return only locally generated explanations, never echoed request fields."""
    # 403 also means protected posts, suspended accounts or missing permission.
    if code == 402 or (code == 403 and re.search(
            r"(insufficient|not enough|no |low |out of|exhausted).{0,30}(credit|balance)"
            r"|(credit|balance).{0,30}(exhausted|insufficient|depleted|too low|run out|not enough)", detail, re.I)):
        _update(state, exhausted=True, credits=None, problem=None)
        return "TwexAPI reported insufficient credits. Top up on the TwexAPI dashboard."
    if code == 401 or (code == 403 and "not authenticated" in detail.lower()):
        _update(state, problem="key")
        if re.search(r"invalid auth_token|could not authenticate you", detail, re.I):
            return ("TwexAPI reported an X authentication failure on a public read. "
                    "This endpoint needs no X cookies. If balance checks succeed, contact TwexAPI with the Ray ID.")
        if re.search(r"api[ _-]?key|bearer", detail, re.I):
            return "TwexAPI rejected the API key. Replace it in Settings → Credentials using the bare dashboard key."
        return ("TwexAPI rejected authentication. Check the key in Settings → Credentials. "
                "If balance checks succeed, report the endpoint and Ray ID to TwexAPI.")
    if code == 403:
        return "TwexAPI denied access. Check endpoint permissions and whether the account is protected."
    if code == 429:
        return "TwexAPI rate limit reached. Wait for the provider cooldown."
    return "TwexAPI could not complete this request."


def fetch(state: Path, url: str, size: int, host: str, *, payload=None, include_reposts=False, lane="live") -> bytes:
    if host != HOST or url not in (PAGE, SEARCH, THREAD, LOOKUP, BALANCE):
        raise ValueError("unexpected TwexAPI endpoint")
    try:
        token = key(state)
    except (OSError, CookieAccessError):
        _update(state, problem="key")
        raise network.ProviderResponseError("Check the TwexAPI key in Settings → Credentials.") from None
    with pacing.request(state, "twexapi", lambda: _rates(state), endpoint=endpoint_group(url)):
        if url != BALANCE and status(state).get("exhausted"):
            raise network.ProviderResponseError("TwexAPI credits exhausted. Check balance after topping up.")
        response = _observed_fetch(state, url, size, token, payload, include_reposts)
        if url != BALANCE:
            endpoint = "page" if url == PAGE else "search" if url == SEARCH else "lookup"
            usage.record(state, lane, endpoint, response.parsed.get("billable_rows", 1))
        return response


def _timeouts(url: str) -> dict[str, int]:
    # Dated searches can spend most of the request waiting for headers.
    # Give them the same socket budget as other X JSON reads.
    return {"timeout": LIVE_JSON_TIMEOUT} if url == SEARCH else {}


def _observed_fetch(state, url, size, token, payload, include_reposts):
    observer = request_observer.get()
    if observer is None:
        return _fetch(state, url, size, token, payload, include_reposts)
    # Include envelope validation in the same attempt as the transport.
    with observer.request(url, HOST, transport_seconds(_timeouts(url))):
        reset = request_observer.set(None)
        try:
            return _fetch(state, url, size, token, payload, include_reposts)
        finally:
            request_observer.reset(reset)


def _rate_limit(error, body, token, payload):
    """Keep the throttle explanation and retry hint only, never the full body."""
    if error.code != 429:
        return
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, RecursionError):
            pass
    data = body if isinstance(body, dict) else {}
    message = body if isinstance(body, str) else next((data[k] for k in ("msg","message","detail","error")
                                                     if isinstance(data.get(k), str) and data[k]), "")
    if message:
        cursor = payload.get("next_cursor") if isinstance(payload,dict) else None
        safe = network.error_json_preview(message.replace(token, "[redacted]"), urlencode({"cursor":cursor}) if cursor else "")
        if safe:
            error.twex_message = " ".join(json.loads(safe).split())[:512]
    retry = str(data.get("retry_after", ""))
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?", retry):
        match = re.search(r"retry after\s+([0-9]{1,9}(?:\.[0-9]{1,6})?)\s*(?:seconds?|s)\b", message, re.I)
        retry = match[1] if match else ""
    if retry:
        error.retry_seconds = ceil(float(retry))


def _fetch(state, url, size, token, payload, include_reposts):
    try:
        raw = network.fetch(url, size, HOST, bearer=token, json_body=payload,
                            http_errors=True, capture_error_json=True, accept="application/json", **_timeouts(url))
    except HTTPError as error:
        note = _error(state, error.code, getattr(error, "body_json", None) or getattr(error, "body_text", None) or "")
        # Never send a credentialed error body to connector diagnostics.
        failure = HTTPError(url, error.code, "TwexAPI request failed", error.headers, None)
        failure.twex_note = note
        _rate_limit(failure, getattr(error, "body_json", None) or getattr(error, "body_text", None), token, payload)
        raise failure from None
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError
        code = obj.get("code", 200)
        if code != 200:
            code = int(code)
            if not 1 <= code <= 999999:
                raise ValueError
            note = _error(state, code, str(obj.get("msg") or obj.get("detail") or obj.get("message") or obj.get("error")))
            error = HTTPError(url, code, "TwexAPI request failed", None, None)
            error.api_status = code
            error.twex_note = note
            _rate_limit(error, obj, token, payload)
            raise error
        if url == BALANCE:
            amount = credits(obj["data"])
            data = obj["data"] if isinstance(obj["data"], dict) else {}
            tier = str(data.get("tier") or data.get("plan") or "").strip().lower()
            rpm = data.get("rate_limit_per_minute")
            if isinstance(rpm, str) and re.fullmatch(r"[0-9]{1,7}", rpm):
                rpm = int(rpm)
            _update(state, credits=amount, checked_at=usage.now().isoformat(),
                    tier=tier if tier in TIERS else None,
                    rate_limit_per_minute=rpm if type(rpm) is int and 0 < rpm <= 1_000_000 else None,
                    exhausted=amount == 0, problem=None)
            return raw
        result = normalize(url, obj, payload, include_reposts=include_reposts)
        if status(state).get("problem"):
            _update(state, problem=None)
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
            # An explicitly empty caption is valid. Missing text still fails validation.
            "text": item.get("full_text") or item.get("text",item.get("full_text")),
            "created_at": item.get("created_at") or item.get("created_at_datetime")}
    if joined:=account_created(user):
        node["author"]["joined_at"]=joined
    if item.get("lang"):
        node["lang"] = item["lang"]
    if item.get("in_reply_to") or item.get("in_reply_to_screen_name"):
        node.update(replying_to_status=str(item.get("in_reply_to") or ""),
                    replying_to=item.get("in_reply_to_screen_name") or "")
    for link in item.get("urls") or []:
        if isinstance(link, dict):
            link = link.get("expanded_url")
        if isinstance(link, str) and re.fullmatch(r"https://(?:x|twitter)\.com/i/(?:article/\d+|broadcasts/[A-Za-z0-9_]{1,64})", link):
            if link not in node["text"]:
                node["text"] += " " + link
    if not quoted and isinstance(item.get("quote"), dict):
        node["quote"] = post(item["quote"], quoted=True)
    for media in item.get("media") or []:
        kind = media["type"]
        if kind == "photo":
            asset = {"url": media["media_url"], "type": "photo"}
            group = "photos"
        elif kind in ("video", "animated_gif"):
            variants = (media.get("video_info") or {}).get("variants") or media.get("streams") or []
            videos = [v for v in variants if v.get("url") and
                      (v.get("content_type") == "video/mp4" or ".mp4" in v["url"])]
            if not videos:
                raise ValueError
            asset = {"url": max(videos, key=lambda v: int(v.get("bitrate") or 0))["url"]}
            # Preserve the focal attachment order and public subtitle master
            # independently of the MP4 selected for optional media downloads.
            asset["type"] = kind
            identity = media.get("id_str") or media.get("media_key") or media.get("id")
            if identity:
                asset["id"] = str(identity)
            asset["formats"] = [{"url": v["url"]} for v in variants
                                if isinstance(v.get("url"), str) and ".m3u8" in v["url"]]
            group = "videos"
        else:
            raise ValueError
        node.setdefault("media", {}).setdefault(group, []).append(asset)
        node["media"].setdefault("all", []).append(asset)
    return validate_status(node)


def normalize(url: str, obj: dict, payload: dict | list, *, include_reposts=False) -> dict:
    rows = obj["data"]
    if not isinstance(rows, list):
        raise ValueError
    nodes = []
    profile_counts = {}
    for row in rows:
        if row is None:
            continue
        structured = bool(row.get("retweeted_tweet"))
        if url in (PAGE, SEARCH):
            user = row.get("user")
            # Zero is the provider's default for missing metadata on posts.
            if (isinstance(user,dict) and isinstance(handle:=user.get("screen_name"),str)
                    and (count:=account_statuses(user))):
                profile_counts.setdefault(handle.lower(),count)
            if not include_reposts and (structured or repost_text(row.get("full_text") or row.get("text"))):
                continue
        elif structured and url == THREAD and str(row.get("tweet_id") or row.get("id")) != payload["tweet_id"]:
            # An explicitly requested repost can be the focal status. Other
            # reposts in the conversation are not author-written thread posts.
            continue
        node = post(row)
        if structured:
            node["retweeted_tweet"] = True
        nodes.append(node)
    if url in (PAGE, SEARCH):
        more = obj["has_next_page"]
        cursor = cursor_value(obj.get("next_cursor"))
        if type(more) is not bool or (more and not cursor):
            raise ValueError
        cost = usage.estimate("page" if url == PAGE else "search", len(rows))
        metrics=page_metrics(rows,include_reposts,credits=cost)
        if url == SEARCH:
            metrics["dated_search"] = True
        if not rows:
            metrics["has_more"]=more
        return {"code": 200, "results": nodes, "page_metrics": metrics,
                "profile_counts": profile_counts,
                "filtered_page": bool(rows) and not nodes, "billable_rows": len(rows),
                "cursor": {"bottom": cursor_value(PREFIX + cursor) if more else None}}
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


def tweet_transport(state: Path, live_http, *, request_scope=None, prefer_fx=False, lane="live"):
    """Use the same thread and status routing in scheduled and reviewed saves."""
    def transport(url, *, media=False, retries=2, limit=None):
        if media:
            return live_http(url, media=True, retries=retries, limit=limit)

        def read(endpoint, size, host, **options):
            if host != HOST:
                return live_http(endpoint, retries=retries, limit=size,
                                 request_scope=request_scope)
            with request_scope(endpoint) if request_scope else nullcontext():
                return fetch(state, endpoint, size, host, lane=lane, **options)

        return route(state, True, read, prefer_fx=prefer_fx)(url, limit, urlsplit(url).hostname)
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


def route(state: Path, enabled: bool, get, *, history: bool = False, check_balance: bool = False,
          fx_lookup_failed: bool = False,
          require_twex: bool = False, prefer_fx: bool = False, search_until: int | None = None, search_since: int | None = None, include_reposts: bool = False):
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
                if require_twex or search_since is not None:
                    raise network.ProviderResponseError("Unexpected FxTwitter cursor during TwexAPI gap check")
                return get(url, size, host)
            if enabled and check_balance and not cursor and not status(state).get("exhausted"):
                refresh(get)
            endpoint = PAGE
            payload = {"screen_name": timeline[1]}
            if search_until is not None:
                endpoint = SEARCH
                query_text = f"from:{timeline[1]} until_time:{search_until}"
                if search_since is not None:
                    query_text += f" since_time:{search_since}"
                if not include_reposts:
                    query_text += " -filter:retweets"
                payload = {"searchTerms": [query_text], "sortBy": "Latest"}
            if cursor:
                payload["next_cursor"] = cursor[len(PREFIX):]
                # On failover replay from the head, never leak a foreign cursor.
                query.pop("cursor")
                url = parts._replace(query=urlencode(query, doseq=True)).geturl()
        elif lookup:
            endpoint = THREAD if lookup[1] == "2/thread" else LOOKUP
            payload = {"tweet_id": lookup[2]} if endpoint == THREAD else [lookup[2]]
            if prefer_fx:
                try:
                    return get(url, size, host)
                except (OSError, network.ProviderResponseError):
                    if status(state).get("exhausted"):
                        raise
                    if observe := getattr(request_observer.get(), "fallback", None):
                        observe("FxTwitter lookup failed", "twexapi")
                    return get(endpoint, size, HOST, payload=payload)
        else:
            return get(url, size, host)
        # A reconciliation page must come from the dated search. A timeline
        # fallback could mark the very same missing posts as verified.
        if timeline and (require_twex or search_since is not None) and status(state).get("exhausted"):
            raise network.ProviderResponseError("TwexAPI credits exhausted. Check balance after topping up.")
        if timeline and require_twex and not enabled:
            raise network.ProviderResponseError("TwexAPI unavailable for historical pagination")
        if timeline and (require_twex or search_since is not None):
            if not enabled:
                raise network.ProviderResponseError("TwexAPI unavailable for timeline reconciliation")
            return get(endpoint, size, HOST, payload=payload)
        if enabled and not status(state).get("exhausted"):
            try:
                return get(endpoint, size, HOST, payload=payload)
            except (OSError, network.ProviderResponseError) as error:
                if isinstance(error, HTTPError) and (error.code == 429 or
                        # Preserve terminal status for historical focal replay.
                        (history and lookup and fx_lookup_failed and error.code in (404, 410)) or
                        (timeline and cursor and error.code in (400,404,410,422))):
                    raise
                if status(state).get("exhausted"):
                    reason = "TwexAPI credits exhausted"
                elif isinstance(error, HTTPError):
                    reason = f"TwexAPI {error.code} inside HTTP 200" if getattr(error,"api_status",None) else f"TwexAPI HTTP {error.code}"
                elif isinstance(error, OSError):
                    reason = "TwexAPI network error"
                else:
                    reason = "TwexAPI response could not be used"
                if observe := getattr(request_observer.get(), "fallback", None):
                    observe(reason, "twitter")
                if history:
                    raise RetryFx(reason) from None
        elif enabled:
            if history:
                raise RetryFx("TwexAPI credits exhausted")
            if observe := getattr(request_observer.get(), "fallback", None):
                observe("TwexAPI credits exhausted", "twitter")
        return get(url, size, host)
    return request
