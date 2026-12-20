"""Experimental account discovery from the public Arctic Shift API."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from math import ceil
import re
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import urlencode

from pydantic import Field, field_validator, model_validator

from docsrc.acquisition.author_urls import profile_route
from docsrc.acquisition.network import clean_url, ProviderResponseError
from docsrc.acquisition.render import markdown_text
from docsrc.acquisition.providers import REDDIT_HOSTS, REDDIT_ID, canonical_reddit_url
from docsrc.core.admission_policy import PolicyOverride, SourcePolicy, legacy_override
from docsrc.core.models import (
    AdmissionPolicy, Artifact, DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance,
)
from .base import Config, Discovery, PollBudgetExceeded, PollContext, PollResult, SourceMetadata

HOST = "arctic-shift.photon-reddit.com"
REDDIT = "https://www.reddit.com"
USERNAME = re.compile(r"[A-Za-z0-9_-]{3,20}")
PROFILE_PREFIXES = frozenset({"u", "user"})
PROFILE_TABS = frozenset({"overview", "submitted", "posts", "comments", "about"})
SUBREDDIT = re.compile(r"[A-Za-z0-9_]{1,64}")
UNAVAILABLE = {"[deleted]", "[removed]", "[unavailable]"}
POST_FIELDS = "id,author,created_utc,subreddit,title,selftext,over_18,url"
COMMENT_FIELDS = "id,author,created_utc,subreddit,body,link_id,parent_id"
PARENT_FIELDS = "id,author,subreddit,title,selftext,over_18"
STREAMS = ("posts", "comments")


def retry_reset_seconds(error: HTTPError, now: datetime) -> int:
    headers = error.headers or {}
    delays = [0]
    for key in ("X-RateLimit-Reset", "X-RateLimit-Reset-At"):
        value = headers.get(key, "")
        if re.fullmatch(r"[0-9]{1,13}", value):
            seconds = int(value)
            if key == "X-RateLimit-Reset-At":
                # Some API deployments serialize Unix milliseconds.
                if len(value) == 13:
                    seconds /= 1000
                seconds -= now.timestamp()
            delays.append(ceil(seconds))
        elif key == "X-RateLimit-Reset-At" and 0 < len(value) <= 64:
            try:
                reset = datetime.fromisoformat(value)
                if reset.utcoffset() is not None:
                    delays.append(ceil((reset - now).total_seconds()))
            except (ValueError, OverflowError):
                pass
    return min(604800, max(delays))


def account_url(value: str) -> str:
    value = value.strip()
    if len(value) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("invalid Reddit profile URL")
    username = value[2:] if value[:2].lower() == "u/" else value
    if not USERNAME.fullmatch(username):
        # Profile queries and fragments are never used for lookup or storage.
        address = re.split(r"[?#]", value, maxsplit=1)[0]
        try:
            address = clean_url(address if "://" in address else "https://" + address)
            _, username = profile_route(address, hosts=REDDIT_HOSTS, tabs=PROFILE_TABS,
                                        prefixes=PROFILE_PREFIXES, case_insensitive_routes=True)
        except ValueError as exc:
            raise ValueError("enter a Reddit username or profile URL") from exc
        if not USERNAME.fullmatch(username):
            raise ValueError("enter a Reddit username or profile URL")
    return f"{REDDIT}/user/{username.lower()}"


class RedditAccount(SourceMetadata):
    author_url: str = Field(max_length=2048)
    content: Literal["posts", "comments", "both"] = "posts"
    enabled: bool = True
    admission: AdmissionPolicy | None = None
    policy: PolicyOverride | None = None
    initial_mode: Literal["from_now", "backfill"] | None = None
    backfill_days: int | None = Field(default=None, ge=1, le=90)
    poll_interval_seconds: int | None = Field(default=None, ge=300, le=604800)

    @field_validator("author_url")
    @classmethod
    def normalize(cls, value: str) -> str:
        return account_url(value)

    @model_validator(mode="after")
    def initial_window(self) -> RedditAccount:
        if (self.initial_mode == "backfill") != (self.backfill_days is not None):
            raise ValueError("backfill requires an explicit day count")
        return self

    @property
    def priority(self) -> bool:
        return False

    def resolve_policy(self, parent: SourcePolicy) -> SourcePolicy:
        return parent.resolve(self.policy if self.policy is not None else legacy_override(self.admission))


class RedditSettings(Config):
    accounts: list[RedditAccount] = Field(min_length=1, max_length=100)
    overlap_hours: int = Field(default=48, ge=1, le=168)
    # A full page reserves its last second to avoid skipping timestamp ties.
    page_size: int = Field(default=20, ge=2, le=100)

    @model_validator(mode="after")
    def unique(self) -> RedditSettings:
        if len({account.author_url for account in self.accounts}) != len(self.accounts):
            raise ValueError("duplicate watched Reddit account")
        return self


def _invalid() -> ProviderResponseError:
    return ProviderResponseError("Arctic Shift returned an invalid or incomplete Reddit page.")


def _records(context: PollContext, path: str, params: dict, limit: int, byte_limit: int) -> tuple[list[dict], int]:
    raw = context.fetch(f"https://{HOST}/api/{path}?{urlencode(params)}", byte_limit, HOST)
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise _invalid() from exc
    if not isinstance(value, dict) or any(key in value for key in ("error", "errors", "message")):
        raise _invalid()
    data = value.get("data")
    if not isinstance(data, list) or len(data) > limit or any(not isinstance(record, dict) for record in data):
        raise _invalid()
    return data, len(raw)


def _id(value: object) -> str:
    if not isinstance(value, str) or not REDDIT_ID.fullmatch(value):
        raise _invalid()
    return value


def _fullname(value: object, prefix: str) -> str:
    if not isinstance(value, str) or not value.startswith(prefix):
        raise _invalid()
    return prefix + _id(value[len(prefix):])


def _subreddit(record: dict) -> str:
    value = record.get("subreddit")
    if not isinstance(value, str) or not SUBREDDIT.fullmatch(value):
        raise _invalid()
    return value


def _text(value: object, *, title: bool = False) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise _invalid()
    if title:
        value = " ".join(value.split())
        if len(value.encode()) > 4096:
            raise _invalid()
    return value.strip()


def _unavailable(value: object) -> bool:
    return isinstance(value, str) and value.strip().casefold() in UNAVAILABLE


def _restricted(record: dict) -> bool:
    return (record.get("over_18") is True or record.get("quarantine") is True or
            record.get("subreddit_type") in ("private", "premium_only") or bool(record.get("removed_by_category")))


def _public_post(record: dict) -> bool:
    # Comments do not carry an NSFW flag. Require an affirmative non-NSFW
    # parent record before saving either its text or any associated comments.
    author = record.get("author")
    return (record.get("over_18") is False and not _restricted(record) and
            isinstance(author, str) and USERNAME.fullmatch(author) is not None and
            not _unavailable(record.get("selftext")) and not _unavailable(record.get("title")) and
            isinstance(record.get("title"), str) and bool(record["title"].strip()))


def _comment_references(record: dict) -> tuple[str, str]:
    link = _fullname(record.get("link_id"), "t3_")
    parent = record.get("parent_id")
    if parent != link:
        parent = _fullname(parent, "t1_")
        if parent[3:] == record["id"]:
            raise _invalid()
    return link, parent


def _discovery(record: dict, stream: str, account: RedditAccount, context: PollContext) -> Discovery:
    ident = record["id"]
    subreddit = _subreddit(record)
    author = account.author_url.rsplit("/", 1)[-1]
    stamp = datetime.fromtimestamp(record["created_utc"], timezone.utc).isoformat()
    post = stream == "posts"
    if post:
        title = _text(record["title"], title=True)
        body = _text(record["selftext"]) if record.get("selftext") is not None else ""
        origin = canonical_reddit_url(f"{REDDIT}/comments/{ident}/")
        evidence = {"title": title, "selftext": body}
        # Retain the outbound URL as text evidence without retrieving it.
        if isinstance(url := record.get("url"), str) and len(url.encode()) <= 2048:
            try:
                url = clean_url(url)
            except ValueError:
                pass
            else:
                evidence["url"] = url
        lines = [markdown_text(body)] if body else ["No self-text supplied."]
        if "url" in evidence:
            lines.append("Post link: " + markdown_text(evidence["url"]))
    else:
        link, parent = _comment_references(record)
        body = _text(record["body"])
        title = f"Reddit comment by u/{author} in r/{subreddit}"
        origin = f"{REDDIT}/r/{subreddit}/comments/{link[3:]}/_/{ident}/"
        evidence = {"body": body, "link_id": link, "parent_id": parent}
        lines = [markdown_text(body), "", f"Parent: `{parent}`"]
    evidence.update(id=ident, author=author, subreddit=subreddit, created_utc=record["created_utc"])
    identity = DocumentIdentity("reddit_post" if post else "reddit_comment", ident)
    metadata = DocumentMetadata(title, origin, ("u/" + author,), stamp)
    markdown = "\n".join([
        "# " + markdown_text(title), "", f"u/{author} · r/{subreddit}", f"[View on Reddit]({origin})",
        "", *lines, "", "Coverage: archival text only. Linked media and discussion were not fetched.", "",
    ]).encode()
    assets = (Artifact("provider_record", "reddit-account-record.json", "application/json",
                       json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode()),)
    packet = DocumentPacket(identity, metadata, markdown, assets, "partial",
                            Provenance("arctic-shift", context.started_at, origin))
    policy = account.resolve_policy(context.policy) if context.policy else None
    revision = assets[0].digest
    return Discovery(("t3_" if post else "t1_") + ident, revision, context.started_at, identity, metadata,
                     account.admission or context.admission_default, packet, revision_evidence=revision,
                     resolved_policy=policy, author_key=account.author_url, post_type="post" if post else "reply")


class RedditConnector:
    kind = "reddit"
    label = "Reddit accounts"
    config_model = RedditSettings
    contract_version = 1
    start_modes = ("from_now", "backfill")

    def hosts(self, config: RedditSettings) -> frozenset[str]:
        return frozenset({HOST})

    def identity_scope(self, config: RedditSettings) -> str:
        return "arctic-shift-account-watch-list-v1"

    def poll(self, config: RedditSettings, context: PollContext) -> PollResult:
        if len(config.accounts) != 1:
            raise ValueError("each Reddit poll requires one selected account")
        account = config.accounts[0]
        streams = STREAMS if account.content == "both" else (account.content,)
        begin, end = ceil(context.begin.timestamp()), ceil(context.end.timestamp())
        state = context.cursor
        if state is None:
            floor, stream, lower = begin, streams[0], begin
        elif (isinstance(state, dict) and set(state) == {"floor", "stream", "lower"} and
              type(state["floor"]) is int and 0 <= state["floor"] <= end):
            floor = state["floor"]
            begin = max(begin, floor)
            stream, lower = state["stream"], state["lower"]
            if stream is None and lower is None:
                stream, lower = streams[0], begin
            elif stream not in streams or type(lower) is not int or not begin <= lower <= end:
                raise ValueError("invalid Reddit continuation")
        else:
            raise ValueError("invalid Reddit checkpoint")
        if lower >= end:
            return PollResult((), {"floor": floor, "stream": None, "lower": None}, "provider_window")

        limit = min(config.page_size, context.limits.items + 1)
        username = account.author_url.rsplit("/", 1)[-1]
        params = {"author": username, "sort": "asc", "limit": limit, "after": lower - 1,
                  "before": end, "fields": POST_FIELDS if stream == "posts" else COMMENT_FIELDS}
        if stream == "posts":
            params["over_18"] = "false"
        records, size = _records(context, stream + "/search", params, limit, context.limits.bytes)
        previous = lower - 1
        seen: set[str] = set()
        for record in records:
            ident = _id(record.get("id"))
            created, author = record.get("created_utc"), record.get("author")
            if (ident in seen or type(created) is not int or not lower - 1 <= created <= end or created < previous or
                    not isinstance(author, str) or (not _unavailable(author) and author.lower() != username)):
                raise _invalid()
            _subreddit(record)
            previous = created
            seen.add(ident)

        # A provider page can split records with the same created_utc. Admit
        # only strictly earlier seconds and request the whole boundary second
        # on the next page. A saturated second cannot be paged without an ID
        # cursor; surface it instead of pretending the window is complete.
        full = len(records) == limit and previous < end
        if full and (previous <= lower or records[0]["created_utc"] == previous):
            raise ProviderResponseError(
                "Arctic Shift reached the page limit at a timestamp boundary. Increase the Reddit page size and poll item limit."
            )
        upper = previous if full else end
        records = [record for record in records if lower <= record["created_utc"] < upper]
        if stream == "posts":
            eligible = [record for record in records if _public_post(record)]
        else:
            candidates = [record for record in records if not _restricted(record) and
                          not _unavailable(record["author"]) and record.get("body") is not None and
                          not _unavailable(record["body"])]
            candidates = [record for record in candidates if _text(record["body"])]
            eligible = []
            if candidates:
                links = {_comment_references(record)[0][3:] for record in candidates}
                remaining = context.limits.bytes - size
                if context.limits.requests < 2 or remaining < 1:
                    raise PollBudgetExceeded("Reddit comment discovery requires a parent post lookup")
                parents, _ = _records(context, "posts/ids", {"ids": ",".join(sorted(links)), "fields": PARENT_FIELDS},
                                      len(links), remaining)
                public = {}
                seen_parents: set[str] = set()
                for parent in parents:
                    ident = _id(parent.get("id"))
                    if ident not in links or ident in seen_parents:
                        raise _invalid()
                    seen_parents.add(ident)
                    if _public_post(parent):
                        public[ident] = _subreddit(parent).lower()
                for record in candidates:
                    link = record["link_id"][3:]
                    if link in public:
                        if public[link] != record["subreddit"].lower():
                            raise _invalid()
                        eligible.append(record)
        items = tuple(_discovery(record, stream, account, context) for record in eligible)
        if full:
            return PollResult(items, {"floor": floor, "stream": stream, "lower": previous}, "continuation")
        index = streams.index(stream) + 1
        if index < len(streams):
            return PollResult(items, {"floor": floor, "stream": streams[index], "lower": begin}, "continuation")
        return PollResult(items, {"floor": floor, "stream": None, "lower": None}, "provider_window")
