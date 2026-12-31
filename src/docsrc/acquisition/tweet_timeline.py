"""Bounded FxTwitter v2 author discovery. No database or library writes here.

Only the requested author's own statuses are admitted. Retweets and unrelated
rows are excluded. Retain a canonical per-status provider record and page
digest as private observation evidence, not the entire out-of-window page.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import re
import time
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import urlencode

from docsrc.core.storage_layout import tweet_title
from docsrc.core.models import AcquisitionRequest, Artifact, DocumentMetadata, DocumentIdentity, fingerprint, sha256
from .tweet_fetch import live_http,LiveTweetFetcher,TweetResponse,MAX_QUOTE_DEPTH
from .author_urls import TWITTER_HOSTS, TWITTER_TABS, profile_route
from .network import MAX_TIMELINE_CURSOR_BYTES, ProviderResponseError
from .provider_read import request_observer
from .tweet_identity import repost_text
from .tweet_identity import live_status_id, live_node_id, live_date_fields, normalize_twitter_author_key

HOST = "api.fxtwitter.com"
MAX_PAGE_BYTES = 4*1024*1024
MAX_RECORD_BYTES = 1024*1024
MAX_CURSOR_BYTES = MAX_TIMELINE_CURSOR_BYTES
MAX_PAGE_SIZE = 100
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
RESERVED = {"home","explore","search","settings","messages","notifications","compose","intent","i","login","logout","signup","tos","privacy","share"}
Fetcher = Callable[[str,int,str],bytes]


def _profile_handle(url: str) -> str:
    try:
        handle, = profile_route(url, hosts=TWITTER_HOSTS, tabs=TWITTER_TABS)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("expected an X/Twitter author profile URL") from exc
    if not HANDLE.fullmatch(handle) or handle.lower() in RESERVED:
        raise ValueError("expected an author profile, not a post or special page")
    return handle


def author_handle(url: str) -> str:
    """Case-insensitive account identity, not a provider request path."""
    return _profile_handle(url).lower()


def _profile_lookup(url: str, get: Fetcher) -> tuple[dict | None, bool]:
    """Return an exact match and whether access was denied or the handle missing."""
    handle = _profile_handle(url)
    try:
        raw = get(f"https://{HOST}/2/profile/{handle}", 128 * 1024, HOST)
        response = json.loads(raw)
    except HTTPError as error:
        return None, error.code in (403, 404)
    except (ValueError, OSError, RecursionError):
        return None, False
    if not isinstance(response, dict) or response.get("code") != 200:
        return None, isinstance(response, dict) and response.get("code") in (403, 404)
    user = response.get("user")
    if not isinstance(user, dict) or not isinstance(user.get("screen_name"), str):
        return None, False
    return (user if user["screen_name"].lower() == handle.lower() else None), False


def matching_profile(url: str, get: Fetcher) -> dict | None:
    return _profile_lookup(url, get)[0]


def profile_protected(url: str, get: Fetcher) -> tuple[bool | None, bool]:
    user, denied = _profile_lookup(url, get)
    protected = (user or {}).get("protected")
    return (protected if type(protected) is bool else None), denied


def search_protected(url: str, get: Fetcher) -> bool | None:
    """A search hit can confirm protection, never release an existing hold."""
    handle = _profile_handle(url)
    query = urlencode({"q": handle, "count": 5})
    try:
        response = json.loads(get(f"https://{HOST}/2/search/users?{query}", 128 * 1024, HOST))
    except (ValueError, OSError, RecursionError):
        return None
    if not isinstance(response, dict) or response.get("code") != 200:
        return None
    users = response.get("results")
    if not isinstance(users, list):
        return None
    matches = [user for user in users if isinstance(user, dict)
               and isinstance(user.get("screen_name"), str)
               and user["screen_name"].lower() == handle.lower()]
    return True if len(matches) == 1 and matches[0].get("protected") is True else None


def twitter_display_name(value: object, handle: str) -> str:
    """Reject placeholder bylines that would prevent a real name from being found."""
    if not isinstance(value, str):
        return ""
    name = " ".join(value.split())[:256]
    if name.casefold().lstrip("@") in {handle.casefold(), "unknown", "unknown author", "anonymous"}:
        return ""
    return name


def account_statuses(user: dict) -> int | None:
    """Public lifetime post count, including reposts. Zero is valid on a profile."""
    for key in ("statuses","statuses_count"):
        value=user.get(key)
        if type(value) is int and 0<=value<=2**53-1:
            return value
    return None


def account_created(user: dict, *, before: datetime | None = None) -> str | None:
    """Read a matched user's creation time. A post's own date is never a substitute."""
    for key in ("joined","joined_at","created_at","created_at_datetime","created_at_timestamp"):
        value=user.get(key)
        if type(value) in (int,float) or isinstance(value,str) and value.isascii() and value.isdigit():
            try:
                epoch=int(value)
                date=datetime.fromtimestamp(epoch/1000 if epoch>=10**12 else epoch,timezone.utc)
            except (ValueError,OverflowError,OSError):
                continue
        else:
            if isinstance(value,str) and re.fullmatch(r"\d{4}-\d\d-\d\d",value):
                value+="T00:00:00Z"
            _,iso=live_date_fields(value,True)
            if not iso:
                continue
            date=datetime.fromisoformat(iso).astimezone(timezone.utc)
        if date.year>=2006 and date<=(before or datetime.now(timezone.utc)):
            return date.isoformat(timespec="microseconds")
    return None


def canonical_author(url: str) -> str:
    return "https://x.com/"+author_handle(url)


def provider_author_url(url: str) -> str:
    """Normalize the host while retaining the supplied handle spelling.

    FxTwitter's timeline lookup can return 404 for a lowercased mixed-case
    handle. Keep transport spelling separate from logical account identity.
    """
    return "https://x.com/"+_profile_handle(url)


def is_author_url(url: str) -> bool:
    try:
        author_handle(url)
    except ValueError:
        return False
    return True


def timeline_options_requested(args: object) -> bool:
    """Defaults are supplied by author dispatch, not argparse, so explicitly
    supplied timeline options cannot be silently ignored on ordinary saves."""
    return (any(getattr(args,key,None) is not None for key in
                ("since","until","page_size","max_pages","cursor","media","image_max_mib","video_max_mib"))
            or any(bool(getattr(args,key,False)) for key in ("focal_only","include_replies")))


def cursor_value(value: object) -> str | None:
    if value is None or value=="":
        return None
    if (not isinstance(value,str) or len(value.encode())>MAX_CURSOR_BYTES
            or any(ord(c)<32 or ord(c)==127 for c in value)):
        raise ValueError("invalid timeline cursor")
    return value


def bound_date(value: str | None, *, default: datetime) -> datetime:
    if value is None:
        return default
    try:
        if re.fullmatch(r"\d{4}-\d\d-\d\d",value):
            return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
        instant=datetime.fromisoformat(value.replace("Z","+00:00"))
        if instant.utcoffset() is None:
            raise ValueError("timestamp requires a timezone")
        return instant.astimezone(timezone.utc)
    except (TypeError,ValueError,OverflowError) as exc:
        raise ValueError("expected UTC date or timezone-qualified ISO timestamp") from exc


def status_time(node: dict) -> datetime:
    _, iso=live_date_fields(node.get("created_at"),True)
    if iso is None:
        raise ValueError("timeline status has no verified creation time")
    return datetime.fromisoformat(iso).astimezone(timezone.utc)


def validate_status(node: object, *, expected_id: str | None=None) -> dict:
    if not isinstance(node,dict):
        raise ValueError("invalid timeline status")
    sid=live_node_id(node)
    if not sid or str(node.get("id"))!=sid or (expected_id is not None and expected_id!=sid):
        raise ValueError("invalid timeline status identity")
    if live_status_id(node.get("url"))!=sid:
        raise ValueError("timeline status URL does not match native ID")
    author=node.get("author")
    if not isinstance(author,dict) or not normalize_twitter_author_key(author.get("screen_name")):
        raise ValueError("missing timeline author identity")
    if not isinstance(node.get("text"),str):
        raise ValueError("missing timeline status text")
    status_time(node)
    return node


def reply_reference(node: dict) -> dict | None:
    """The exact immediate parent, never an arbitrary ancestor or reply."""
    parent,handle=LiveTweetFetcher.parent(node)
    if not re.fullmatch(r"\d{1,25}",parent) or parent==live_node_id(node):
        return None
    key=normalize_twitter_author_key(handle)
    return {"id":parent,"handle":key,"url":f"https://x.com/{key or 'i'}/status/{parent}"}


def validate_reply_parent(value: object,reference: dict) -> dict:
    node=validate_status(value,expected_id=reference["id"])
    actual=normalize_twitter_author_key(node["author"]["screen_name"])
    if reference.get("handle") and actual!=reference["handle"]:
        raise ValueError("replied-to post author does not match retained reference")
    return node


def _status_json(path: str, get: Fetcher | None=None) -> dict:
    url=f"https://{HOST}/{path}"
    raw=get(url,MAX_RECORD_BYTES,HOST) if get is not None else live_http(url,limit=MAX_RECORD_BYTES,retries=1)
    if not isinstance(raw,bytes) or not raw or len(raw)>MAX_RECORD_BYTES:
        raise ValueError("invalid status response size")
    response=raw.parsed if isinstance(raw,TweetResponse) else json.loads(raw)
    if not isinstance(response,dict) or response.get("code")!=200:
        raise ValueError("status unavailable")
    return response


def fetch_public_status(locator: str, get: Fetcher | None=None) -> dict:
    sid=live_status_id(locator)
    return validate_status(_status_json("i/status/"+sid,get).get("tweet"),expected_id=sid)


def fetch_reply_parent(reference: dict, get: Fetcher | None=None) -> dict:
    """One bounded public status lookup; no media."""
    sid=reference["id"]
    if not isinstance(sid,str) or not re.fullmatch(r"\d{1,25}",sid):
        raise ValueError("invalid replied-to status identity")
    return validate_reply_parent(_status_json("i/status/"+sid,get).get("tweet"),reference)


def _resolved_reference(focal: dict, observed: dict | None=None) -> dict | None:
    """A supplemental focal record may supply an ID omitted by the timeline.
    Never substitute a different focal post or guess from thread order.
    """
    direct=reply_reference(focal)
    if direct is not None or observed is None:
        return direct
    try:
        original=validate_status(focal)
        fresh=validate_status(observed,expected_id=live_node_id(original))
        handle=normalize_twitter_author_key(original["author"]["screen_name"])
        if normalize_twitter_author_key(fresh["author"]["screen_name"])!=handle:
            return None
        ref=reply_reference(fresh)
        _,parent_handle=LiveTweetFetcher.parent(original)
        expected=normalize_twitter_author_key(parent_handle)
        if ref is not None and (not expected or not ref["handle"] or expected==ref["handle"]):
            if expected and not ref["handle"]:
                ref={**ref,"handle":expected,"url":f"https://x.com/{expected}/status/{ref['id']}"}
            return ref
    except (ValueError,TypeError,AttributeError,OverflowError):
        pass
    return None


def retained_reply_context(focal: dict, observations: dict[str,bytes]) -> tuple[dict|None,dict|None]:
    """Read the exact verified parent from the existing observation manifest."""
    def decode(name):
        raw=observations.get(name)
        if raw is not None and 0<len(raw)<=MAX_RECORD_BYTES:
            try:return json.loads(raw)
            except (ValueError,UnicodeError):pass
        return None
    reference=_resolved_reference(focal,decode("reply-focal.json"))
    if reference is None:
        return None,None
    for candidate in (focal.get("quote"),decode("reply-parent.json")):
        try:return reference,validate_reply_parent(candidate,reference)
        except (ValueError,TypeError,AttributeError,OverflowError):pass
    return reference,None


def resolve_reply_context(focal: dict, *, get: Fetcher | None=None,
                          reference: dict|None=None, cache: dict|None=None) -> tuple[dict,dict,dict|None]:
    """Resolve the immediate parent before approval, even for handle-only replies.
    Only a parent identified by the focal or exact status response is eligible.
    Thread retrieval belongs to an approved Save or Forward.
    """
    reference=reference or reply_reference(focal)
    observed=None
    if reference is None:
        sid=live_node_id(focal)
        if not sid or not re.fullmatch(r"\d{1,25}",sid):
            raise ValueError("missing focal status identity")
        observed=_status_json("i/status/"+sid,get).get("tweet")
        reference=_resolved_reference(focal,observed)
        if reference is None:
            raise ValueError("provider did not identify the immediate parent")
    try:
        parent=validate_reply_parent(focal.get("quote"),reference)
    except (ValueError,TypeError,AttributeError,OverflowError):
        parent=None
    key=(reference["id"],reference["handle"])
    if parent is None and cache is not None:
        parent=cache.get(key)
    if parent is None:
        parent=fetch_reply_parent(reference,get)
    if cache is not None:cache[key]=parent
    return reference,parent,observed


def enrich_reply_observation(request: AcquisitionRequest, get: Fetcher, cache: dict) -> AcquisitionRequest:
    """Enrich one new frozen discovery without changing its canonical revision.
    Context remains private observation evidence, not an independent source.
    """
    record=next((a for a in request.evidence if a.role=="tweet_record" and a.name=="timeline-content.json"),None)
    if record is None:
        return request
    focal=validate_status(json.loads(record.data))
    if not any(LiveTweetFetcher.parent(focal)):
        return request
    assets={a.name:a.data for a in request.observation_assets if a.role=="provider_record"}
    reference,parent=retained_reply_context(focal,assets)
    if parent is not None:
        return request
    _,parent,observed=resolve_reply_context(focal,get=get,reference=reference,cache=cache)
    extra=[Artifact("provider_record","reply-parent.json","application/json",_json(_content(parent)))]
    if observed is not None:
        extra.append(Artifact("provider_record","reply-focal.json","application/json",_json(_content(observed))))
    if any(len(a.data)>MAX_RECORD_BYTES for a in extra):
        raise ValueError("reply observation exceeds byte budget")
    names={a.name for a in extra}
    return replace(request,observation_assets=tuple(a for a in request.observation_assets
        if not (a.role=="provider_record" and a.name in names))+tuple(extra))



def enrich_article_observation(request: AcquisitionRequest, get: Fetcher, cache: dict) -> AcquisitionRequest:
    from .x_article import ARTICLE_OBSERVATION, ArticleBodyUnavailable, focal_article, focal_article_id, retrieve_article_status

    record = next((asset for asset in request.evidence if asset.role=="tweet_record"),None)
    if record is None:
        return request
    focal = json.loads(record.data)
    expected = focal_article_id(focal)
    if expected is None or focal_article(focal,expected):
        return request
    key = (focal["id"], expected)
    if key not in cache:
        try:
            cache[key] = Artifact("provider_record", ARTICLE_OBSERVATION,"application/json",
                                 _json(_content(retrieve_article_status(focal,get))))
        except ArticleBodyUnavailable as exc:
            cache[key] = None
            if isinstance(exc.__cause__,HTTPError) and exc.__cause__.code==429:
                raise exc.__cause__
    asset = cache[key]
    return replace(request,observation_assets=(*request.observation_assets,asset)) if asset else request

def _json(value: object) -> bytes:
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()


def _content(node: dict, depth: int=0) -> dict:
    """Only fields used by the shared renderer/identity, not mutable counters."""
    keys=("id","url","text","created_at","lang","media","community_note",
          "replying_to","replying_to_status")
    value={k:node[k] for k in keys if k in node}
    author=node.get("author") or {}
    value["author"]={k:author[k] for k in ("id","name","screen_name") if k in author}
    if isinstance(node.get("article"),dict):
        article=node["article"]
        value["article"]={k:article[k] for k in ("id","title","content","cover_media","media_entities") if k in article}
    if isinstance(node.get("quote"),dict) and depth<MAX_QUOTE_DEPTH:
        value["quote"]=_content(node["quote"],depth+1)
    return value


@dataclass(frozen=True)
class TimelineItem:
    identity: DocumentIdentity
    metadata: DocumentMetadata
    request: AcquisitionRequest
    revision: str
    published_at: datetime
    is_reply: bool = False
    is_repost: bool = False


class TimelineReplay(ProviderResponseError):
    """An identical historical page came back with more work advertised."""

    def __init__(self, metrics):
        self.metrics = metrics
        self.signature = metrics["signature"]
        super().__init__(f"Repeated timeline page #{self.signature}. Historical pagination paused.")


def remember_page(state, signature):
    if signature:
        # Bounded per historical traversal, independent of opaque cursor TTL.
        state["recent_pages"] = [*state.get("recent_pages", [])[-1023:], signature]


class TimelinePaginationStalled(ProviderResponseError):
    """The provider returned a nonterminal page without a usable continuation."""

    def __init__(self,message,*,page=None):
        super().__init__(message)
        self.page=page


@dataclass(frozen=True)
class TimelinePage:
    items: tuple[TimelineItem,...]
    next_cursor: str | None
    scanned: int
    skipped_other_author: int
    skipped_outside_window: int
    page_digest: str
    all_before_window: bool = False
    # Distinct eligible focal statuses, including those outside the time window.
    usable: int = 0
    has_older: bool = False
    filtered_page: bool = False
    billable_rows: int = 0
    signature: str | None = None
    newest: str | None = None
    metrics: dict | None = None
    eligible_times: tuple[int,...] = ()
    eligible_head_ids: tuple[str,...] = ()
    display_name: str = ""
    # Provider order is not guaranteed (e.g. pinned posts), so do not claim
    # complete history or stop solely because an old date appeared.

    def finish_at_repeated_cursor(self) -> TimelinePage:
        """Exhausted exposed results are not a network or polling failure.

        Only an empty result array or a validated page wholly older than the
        window can terminate a nonadvancing cursor normally. Never infer
        inactivity from an ambiguous, filtered or still-in-window page.
        """
        if self.scanned==0 or self.all_before_window:
            return replace(self,next_cursor=None)
        raise TimelinePaginationStalled("Timeline pagination stalled; collection window incomplete.",page=self)


def page_metrics(rows, include_reposts, *, credits=0):
    """Describe the raw page before author, window and duplicate filters."""
    ids, dates = [], []
    reposts = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = row.get("tweet_id") or row.get("id")
        if isinstance(sid, (str, int)) and str(sid).isdigit():
            ids.append(str(sid))
        if row.get("retweeted_tweet") or repost_text(row.get("full_text") or row.get("text")):
            reposts += 1
        try:
            dates.append(status_time({"created_at": row.get("created_at") or row.get("created_at_datetime")}))
        except (ValueError, OverflowError):
            continue
    metrics = dict(returned=len(rows), reposts=reposts,
                   filtered_reposts=0 if include_reposts else reposts, estimated_credits=credits)
    if ids:
        metrics["signature"] = fingerprint(sorted(ids))[:12]
    if dates:
        metrics.update(oldest=min(dates).isoformat(), newest=max(dates).isoformat())
    return metrics


def fetch_page(author_url: str, *, begin: datetime, end: datetime,
               count: int=20, cursor: str | None=None, include_replies: bool=False, include_thread: bool=True,
               include_reposts: bool=False, page_number: int=1, previous_pages=(),
               media: str="images", image_max_bytes: int=8*1024**2,
               video_max_bytes: int=25*1024**2, caption_language: str | None=None, get: Fetcher | None=None,
               max_page_bytes: int=MAX_PAGE_BYTES, max_results: int=MAX_PAGE_SIZE,
               retry_not_found: bool=True, retry_deadline: float|None=None) -> TimelinePage:
    provider_handle=_profile_handle(author_url)
    handle=provider_handle.lower()
    if type(include_thread) is not bool or media not in {"none","images","videos","all"} or any(
            type(n) is not int or not 1<=n<=25*1024**2 for n in (image_max_bytes,video_max_bytes)):
        raise ValueError("invalid timeline media/thread options")
    if begin.utcoffset() is None or end.utcoffset() is None or begin>=end:
        raise ValueError("invalid timeline date interval")
    if type(count) is not int or not 1<=count<=MAX_PAGE_SIZE or type(include_replies) is not bool or type(include_reposts) is not bool:
        raise ValueError("invalid timeline page options")
    if type(max_page_bytes) is not int or not 1<=max_page_bytes<=MAX_PAGE_BYTES:
        raise ValueError("invalid timeline page budget")
    if type(max_results) is not int or not count<=max_results<=MAX_PAGE_SIZE:
        raise ValueError("invalid timeline result budget")
    cursor=cursor_value(cursor)
    params={"count":count}
    if include_replies:
        params["with_replies"]="true"
    if cursor:
        params["cursor"]=cursor
    # Do not send 'since': the provider's 204 shortcut is based on a single
    # page and may hide relevant results. Filter exact UTC bounds ourselves.
    endpoint=f"https://{HOST}/2/profile/{provider_handle}/statuses?"+urlencode(params)
    def request() -> bytes:
        return (get(endpoint,max_page_bytes,HOST) if get is not None else
                live_http(endpoint,limit=max_page_bytes,retries=1))

    try:
        raw=request()
    except HTTPError as exc:
        delay=5 if get is not None else 1
        if (exc.code!=404 or not retry_not_found or
                (retry_deadline is not None and time.monotonic()+delay>=retry_deadline)):
            raise
        # FxTwitter also returns 404 for missing upstream timeline
        # instructions, and invalidates its cached handle mapping in that
        # case. Retry exactly this page once; a second 404 remains a failure,
        # never an empty successful window. Scoped fetch counts both calls.
        time.sleep(delay)
        raw=request()
    if not isinstance(raw,bytes) or not raw or len(raw)>max_page_bytes:
        raise ProviderResponseError("timeline response exceeds byte budget or is empty")
    try:
        response=raw.parsed if isinstance(raw,TweetResponse) else json.loads(raw)
    except (ValueError,UnicodeError):
        raise ProviderResponseError("timeline provider returned invalid JSON") from None
    if not isinstance(response,dict):
        raise ProviderResponseError("invalid timeline response object")
    if response.get("code")!=200:
        code=response.get("code")
        if code==429:
            raise HTTPError(endpoint,429,"rate limited",None,None)
        detail=f" (API code {code})" if type(code) is int and 100<=code<=599 else ""
        raise ProviderResponseError("timeline provider did not return a successful page"+detail)
    results=response.get("results")
    # FxTwitter #2011: the upstream count is advisory. Its opaque bottom
    # cursor covers the entire returned page. Never truncate and skip posts.
    if not isinstance(results,list):
        raise ProviderResponseError("timeline results are not an array")
    metrics = response.get("page_metrics") if isinstance(raw, TweetResponse) else None
    metrics = metrics or page_metrics(results, include_reposts)
    try:
        return _decode_page(raw, response, metrics, handle=handle, begin=begin, end=end,
            cursor=cursor, previous_pages=previous_pages, max_results=max_results,
            include_replies=include_replies, include_reposts=include_reposts,
            tweet_options=dict(tweet_thread=include_thread, tweet_media=media, tweet_image_max_bytes=image_max_bytes,
                               tweet_video_max_bytes=video_max_bytes, tweet_caption_language=caption_language))
    finally:
        # Record the raw charge even on replay or validation failure. Successful
        # pages include the local exclusions in that same request observation.
        if observe := getattr(request_observer.get(), "timeline_page", None):
            observe(raw.origin if isinstance(raw, TweetResponse) else endpoint, page_number, metrics)


def _decode_page(raw: bytes, response: dict, metrics: dict, *, handle: str, begin: datetime, end: datetime,
                 cursor: str | None, previous_pages, max_results: int, include_replies: bool,
                 include_reposts: bool, tweet_options: dict) -> TimelinePage:
    results=response["results"]
    if len(results)>max_results:
        raise ProviderResponseError(f"timeline returned {len(results)} results; exceeds the {max_results}-result safety budget")
    pagination=response.get("cursor")
    if pagination is not None and not isinstance(pagination,dict):
        raise ProviderResponseError("invalid timeline pagination")
    bottom=cursor_value((pagination or {}).get("bottom"))
    provider="twexapi" if isinstance(raw,TweetResponse) else "fxtwitter"
    # A TwexAPI continuation falls back to the FxTwitter head. Never label
    # that fresh request with the parked paid cursor.
    from .twex import PREFIX
    actual=None if cursor and cursor.startswith(PREFIX) and provider=="fxtwitter" else cursor
    metrics.update(listing_backend=provider,window_begin=begin.isoformat(), window_end=end.isoformat(),
                   request_cursor_id=fingerprint(actual)[:16] if actual else None,
                   next_cursor_id=fingerprint(bottom)[:16] if bottom else None)
    # A failover may legitimately cover the same IDs at the other service.
    # Allow FxTwitter's deliberate free head retry after a rejected cursor.
    signature=provider+":"+metrics["signature"] if metrics.get("signature") else None
    if bottom and signature and signature in previous_pages and (cursor or provider=="twexapi"):
        metrics["replayed_page"]=True
        raise TimelineReplay(metrics)
    page_digest=sha256(raw)
    entries=[]
    entry_nodes=[]
    other=outside=duplicates=before=0
    oldest_eligible=None
    eligible_times=set()
    eligible_head_ids=set()
    newest_eligible=None
    newest_named=None
    display_name=""
    # TwexAPI normalization already removed disabled reposts and null rows.
    # FxTwitter rows pass through these filters in the loop below.
    filtered=metrics["filtered_reposts"] if isinstance(raw,TweetResponse) else 0
    unavailable=metrics["returned"]-filtered-len(results)
    has_older=False
    dates=[]
    page_nodes={}
    page_revisions={}
    usable=set()
    # TwexAPI filters reposts during normalization. Its embedded user model
    # can supply a total even when the entire result page was filtered.
    if isinstance(raw,TweetResponse) and (total:=response.get("profile_counts",{}).get(handle)):
        metrics["statuses_count"]=total
    for raw_node in results:
        if not isinstance(raw_node,dict):
            raise ProviderResponseError("invalid timeline result")
        if "statuses_count" not in metrics and isinstance(owner:=raw_node.get("author"),dict):
            name=owner.get("screen_name")
            if isinstance(name,str) and name.lower()==handle and (total:=account_statuses(owner)):
                metrics["statuses_count"]=total
        repost=bool(raw_node.get("retweeted_tweet")) or repost_text(raw_node.get("text"))
        if repost and not include_reposts:
            filtered+=1
            continue
        if raw_node.get("type")=="tombstone":
            # Unavailable/deleted posts are not new content. A missing status
            # is never a deletion command.
            unavailable+=1
            continue
        try:
            node=validate_status(raw_node)
        except (ValueError,TypeError,AttributeError,OverflowError):
            raise ProviderResponseError("timeline contains an invalid status identity, author, text or creation time") from None
        sid=live_node_id(node)
        author=node["author"]
        published=status_time(node)
        # A native ID may occur several times (pinned results, conversation
        # context, or differing provider snapshots). Validate immutable
        # identity, coalesce exact content, and retain distinct valid
        # revisions through the existing revision ledger rather than
        # poisoning the entire page or choosing one text arbitrarily.
        content=_json(_content(node))
        revision=sha256(content)
        prior=page_nodes.setdefault(sid,[])
        if prior:
            first=prior[0]
            first_author=first["author"]
            if (normalize_twitter_author_key(first_author["screen_name"])!=normalize_twitter_author_key(author["screen_name"])
                    or status_time(first)!=published
                    or (first_author.get("id") and author.get("id") and str(first_author["id"])!=str(author["id"]))):
                raise ProviderResponseError("duplicate status ID has conflicting native identity")
        revisions=page_revisions.setdefault(sid,set())
        if revision in revisions:
            duplicates+=1
            continue
        revisions.add(revision)
        prior.append(node)
        dates.append(published)
        if normalize_twitter_author_key(author["screen_name"])!=handle:
            other+=1
            continue
        if not repost and (newest_named is None or published > newest_named):
            if candidate := twitter_display_name(author.get("name"), handle):
                newest_named, display_name = published, candidate
        if "account_joined" not in metrics and (joined:=account_created(author,before=published)):
            metrics["account_joined"]=joined
        if include_replies or not any(LiveTweetFetcher.parent(node)):
            usable.add(sid)
            if published<end:
                eligible_times.add(int(published.timestamp()))
                # Compare the newest eligible IDs even outside the intake window.
                # A pinned post or a repost must not stand in for the author’s head.
                if newest_eligible is None or published>newest_eligible:
                    newest_eligible=published
                    eligible_head_ids.clear()
                if published==newest_eligible:
                    eligible_head_ids.add(sid)
            if published<end and (oldest_eligible is None or published<oldest_eligible):
                oldest_eligible=published
        if published<begin:
            before+=1
            has_older=True
        if not begin<=published<end:
            outside+=1
            continue
        evidence=_json(node)
        if len(content)>MAX_RECORD_BYTES or len(evidence)>MAX_RECORD_BYTES:
            raise ProviderResponseError("timeline status exceeds per-record byte budget")
        record=Artifact("tweet_record","timeline-content.json","application/json",content)
        observations=(Artifact("provider_record","timeline-status.json","application/json",evidence),
                      Artifact("provenance","timeline-page.json","application/json",
                               _json({"provider":provider,"author":handle,"page_sha256":page_digest})))
        url=f"https://x.com/{handle}/status/{sid}"
        # Stable semantic revision ignores engagement counters, policy choices
        # and page digest. Full parsed provider object remains private evidence.
        request=AcquisitionRequest(url,"tweet",evidence=(record,),observation_assets=observations,**tweet_options)
        metadata=DocumentMetadata(tweet_title(node["text"], "@"+handle),source_url=url,authors=("@"+handle,),
                                  published_at=published.isoformat())
        entries.append(TimelineItem(DocumentIdentity("tweet_status",sid),metadata,request,record.digest,published,any(LiveTweetFetcher.parent(node)),repost))
        entry_nodes.append(node)
    # If the provider already returned the exact immediate parent, retain
    # just that observation. Context outside the window is not a discovery,
    # and never enters the focal post's canonical revision fingerprint.
    for index,item in enumerate(entries):
        focal=entry_nodes[index]
        reference=reply_reference(focal)
        if reference is None:
            continue
        parents=page_nodes.get(reference["id"],[])
        # Multiple valid revisions of the parent have no authoritative
        # order. Use the existing bounded parent lookup instead of guessing.
        if len(parents)!=1:
            continue
        try:
            parent=validate_reply_parent(parents[0],reference)
            raw_parent=_json(parent)
            if len(raw_parent)>MAX_RECORD_BYTES:
                continue
            asset=Artifact("provider_record","reply-parent.json","application/json",raw_parent)
        except (ValueError,TypeError,AttributeError,OverflowError):
            continue
        request=replace(item.request,observation_assets=(*item.request.observation_assets,asset))
        entries[index]=replace(item,request=request)
    metrics.update(filtered_reposts=filtered, other_authors=other, outside_window=outside,
                   page_duplicates=duplicates, unavailable=unavailable)
    if not include_replies:
        metrics["filtered_replies"]=sum(item.is_reply for item in entries)
    if oldest_eligible is not None:
        metrics["oldest_eligible"]=oldest_eligible.isoformat()
    if metrics.get("dated_search") and any(a.published_at<b.published_at for a,b in zip(entries,entries[1:])):
        metrics["out_of_order"]=True
    all_before=bool(dates) and all(date<begin for date in dates)
    metrics.update(before_window=before,at_or_after_end=outside-before,all_before_window=all_before)
    page=TimelinePage(tuple(entries),bottom,len(results),other,outside,page_digest,
                      all_before,len(usable),has_older,
                      signature=signature, newest=metrics.get("newest"), metrics=metrics,
                      display_name=display_name, eligible_times=tuple(sorted(eligible_times)),eligible_head_ids=tuple(sorted(eligible_head_ids)),
                      filtered_page=provider=="twexapi" and response.get("filtered_page") is True,
                      billable_rows=response.get("billable_rows",0) if provider=="twexapi" else 0)
    if bottom is not None and bottom==cursor:
        return page.finish_at_repeated_cursor()
    return page
