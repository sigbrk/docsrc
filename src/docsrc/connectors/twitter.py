"""Recurring public author timelines, scoped by the existing scheduler."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import time
from typing import Literal

from pydantic import Field, model_validator

from docsrc.acquisition.media_native import CAPTION_LANGUAGE
from docsrc.acquisition.tweet_timeline import HOST, MAX_PAGE_BYTES, canonical_author, provider_author_url, cursor_value, fetch_page
from docsrc.core.follow_context import AuthorDiscoveryContext
from docsrc.core.models import AdmissionPolicy, fingerprint
from docsrc.core.admission_policy import PolicyOverride,ReplyCriteria,ResolvedSourcePolicy,SourcePolicy,legacy_override
from .base import ArchiveOptions, Config, SourceMetadata, Discovery, PollContext, PollResult, PollBudgetExceeded

# Each page is a separate bounded, durable scheduler poll. This ceiling
# bounds opaque cursor history; exceeding it is an explicit failure, not
# a completed window. 900 SHA-256 strings fit the scheduler cursor budget.
MAX_SCAN_PAGES = 900
OLDER_PAGE_BOUNDARY = 2
DEFAULT_PRIORITY_AUTHOR_LIMIT = 5
DEFAULT_PRIORITY_INTERVAL_SECONDS = 600
DEFAULT_PAGE_GAP_SECONDS = 15
DEFAULT_BACKOFF_INITIAL_SECONDS = 30
DEFAULT_BACKOFF_MAX_SECONDS = 300
DEFAULT_VERIFICATION_MAX_HOURS = 168
Backend = Literal["fxtwitter", "twexapi", "adaptive"]
PollTier = Literal["high", "standard", "low"]
POLL_TIERS = ("high", "standard", "low")


@dataclass(frozen=True)
class TwitterPage(PollResult):
    usable: int
    capacity_sample: int | None
    has_older: bool = False
    scanned: int = 0
    signature: str | None = None
    filtered_page: bool = False
    live_page: dict | None = None
    eligible_times: tuple[int,...] = ()
    listing_backend: str | None = None
    eligible_head_ids: tuple[str,...] = ()
    display_name: str = ""


class TwitterAccount(SourceMetadata):
    initial_archive: ArchiveOptions | None = Field(default=None, exclude_if=lambda value: value is None)
    backend: Backend | None = None
    hybrid_threads: bool | None = None
    verification_max_hours: int | None = Field(default=None,ge=1,le=168,strict=True)
    verification_hours: int | None = Field(default=None,ge=0,le=168,strict=True)
    catchup_pages: int | None = Field(default=None,ge=-1,strict=True)
    author_url: str = Field(max_length=2048)
    media: Literal["none","images","videos","all"] | None = None
    image_max_bytes: int = Field(default=8*1024**2,ge=1,le=25*1024**2)
    video_max_bytes: int = Field(default=25*1024**2,ge=1,le=25*1024**2)
    caption_language: str | None = Field(default=None, max_length=32)
    include_thread: bool = True
    download_articles: bool = Field(default=False, strict=True)
    include_replies: bool = True
    include_reposts: bool = False
    reply_criteria: ReplyCriteria = "selective"
    admission: AdmissionPolicy | None = None
    policy: PolicyOverride | None = None
    enabled: bool = True
    priority: bool = False
    poll_tier: PollTier | None = None
    discovery_context: AuthorDiscoveryContext | None = None
    initial_mode: Literal["from_now","backfill"] | None = None
    backfill_days: int | None = Field(default=None,ge=1)
    poll_interval_seconds: int | None = Field(default=None,ge=300,le=604800)

    @property
    def tier(self) -> PollTier:
        return self.poll_tier or ("high" if self.priority else "standard")

    @property
    def reply_mode(self) -> Literal["disabled","selective","normal"]:
        return self.reply_criteria if self.include_replies else "disabled"

    def resolve_policy(self,parent: SourcePolicy) -> ResolvedSourcePolicy:
        return parent.resolve(self.policy if self.policy is not None else legacy_override(self.admission))

    @model_validator(mode="after")
    def valid(self) -> TwitterAccount:
        self.author_url=provider_author_url(self.author_url)
        self.priority=self.tier=="high"
        if self.caption_language is not None and not CAPTION_LANGUAGE.fullmatch(self.caption_language):
            raise ValueError("invalid X caption language")
        if (self.initial_mode=="backfill")!=(self.backfill_days is not None):
            raise ValueError("author backfill requires an explicit day count")
        return self


class TwitterSettings(Config):
    backend: Backend = "fxtwitter"
    hybrid_threads: bool = False
    verification_max_hours: int = Field(default=DEFAULT_VERIFICATION_MAX_HOURS,ge=1,le=168,strict=True)
    verification_hours: int = Field(default=24,ge=0,le=168,strict=True)
    # Old persisted settings used zero for Off. Version newly saved settings
    # so startup can safely distinguish those from an explicit full gap.
    catchup_version: Literal[2] = 2
    catchup_pages: int = Field(default=2,ge=-1,strict=True)
    # Preserve the billing policy of installations that already store a
    # default verification delay, even when all live sources use FxTwitter.
    verification_scope: Literal["adaptive","all"] = "adaptive"
    archive_buffer_pages: int = Field(default=5,ge=1,le=10,strict=True)

    accounts: list[TwitterAccount] = Field(min_length=1,max_length=100)
    adaptive_polling: bool = True
    default_media: Literal["none","images","videos","all"] = "images"
    min_interval_seconds: int = Field(default=900,ge=300,le=604800)
    max_interval_seconds: int = Field(default=14400,ge=300,le=604800)
    target_page_percent: int = Field(default=40,ge=1,le=100,strict=True)
    priority_interval_seconds: int = Field(default=DEFAULT_PRIORITY_INTERVAL_SECONDS,ge=300,le=3600)
    priority_author_limit: int = Field(default=DEFAULT_PRIORITY_AUTHOR_LIMIT,ge=0,le=20)
    low_min_interval_seconds: int = Field(default=3600,ge=300,le=604800)
    low_max_interval_seconds: int = Field(default=43200,ge=300,le=604800)
    low_target_page_percent: int = Field(default=70,ge=1,le=100,strict=True)
    page_gap_seconds: int = Field(default=DEFAULT_PAGE_GAP_SECONDS,ge=10,le=300)
    backoff_initial_seconds: int = Field(default=DEFAULT_BACKOFF_INITIAL_SECONDS,ge=15,le=300)
    backoff_max_seconds: int = Field(default=DEFAULT_BACKOFF_MAX_SECONDS,ge=60,le=1800)
    page_size: int = Field(default=20,ge=1,le=100)
    recovery_history_limit: int = Field(default=20,ge=1,le=100,strict=True)
    # Accept old connector definitions without imposing a lifetime archive limit.
    archive_max_pages: int | None = Field(default=None,exclude=True)

    def uses_twex(self, account: TwitterAccount) -> bool:
        return (account.backend or self.backend) in ("twexapi","adaptive")

    def adaptive(self,account: TwitterAccount) -> bool:
        return (account.backend or self.backend)=="adaptive"

    def catchup_limit(self,account: TwitterAccount) -> int:
        return self.catchup_pages if account.catchup_pages is None else account.catchup_pages

    def verification_delay(self,account: TwitterAccount) -> int:
        if (account.backend or self.backend)=="twexapi":
            return 0  # Already polling the paid timeline.
        hours=account.verification_hours
        if hours is None:
            if self.verification_scope=="adaptive" and not self.adaptive(account):
                return 0
            hours=self.verification_hours
        return hours

    def verification_limit(self,account: TwitterAccount) -> int:
        # An inherited ceiling must never make an author's first check earlier.
        return max(self.verification_delay(account),account.verification_max_hours or self.verification_max_hours)

    def verification_capped(self,account: TwitterAccount) -> bool:
        return bool(self.verification_delay(account) and self.verification_limit(account)<DEFAULT_VERIFICATION_MAX_HOURS)

    def lookup_policy(self,account: TwitterAccount,*,free_timeline=False) -> str:
        if not account.include_thread:
            return "off"
        if not self.uses_twex(account):
            return "free"
        return "free_first" if self.hybrid(account) or free_timeline else "paid_first"

    def hybrid(self,account: TwitterAccount) -> bool:
        return self.uses_twex(account) and (self.hybrid_threads if account.hybrid_threads is None else account.hybrid_threads)

    def can_buffer(self,account: TwitterAccount,pages: int,size: int,budget: int,*,archive: bool=False) -> bool:
        """Both historical paths count the active page and bound queued evidence."""
        return ((self.uses_twex(account) if archive else self.hybrid(account)) and account.include_thread and pages<self.archive_buffer_pages
                and size<min(8*1024**2,budget))

    @property
    def priority_count(self) -> int:
        return sum(a.priority for a in self.accounts)

    @model_validator(mode="after")
    def valid(self) -> TwitterSettings:
        if len({canonical_author(a.author_url) for a in self.accounts})!=len(self.accounts):
            raise ValueError("duplicate watched author")
        if self.min_interval_seconds>self.max_interval_seconds:
            raise ValueError("minimum polling interval exceeds maximum")
        if self.low_min_interval_seconds>self.low_max_interval_seconds:
            raise ValueError("minimum Low polling interval exceeds maximum")
        if self.priority_count>self.priority_author_limit:
            raise ValueError(f"at most {self.priority_author_limit} priority authors per connector")
        if self.backoff_initial_seconds>self.backoff_max_seconds:
            raise ValueError("initial provider backoff must not exceed maximum backoff")
        if any(a.poll_interval_seconds is not None and not
               self.min_interval_seconds<=a.poll_interval_seconds<=self.max_interval_seconds for a in self.accounts):
            raise ValueError("author polling override must be within connector interval bounds")
        return self


class TwitterConnector:
    newest_first=True
    kind="twitter"
    label="X / Twitter author timelines"
    backends={"twitter":"FxTwitter","twexapi":"TwexAPI"}
    backend_aliases={"fxtwitter":"twitter"}
    backend_hosts={"api.twexapi.io":"twexapi","api.fxtwitter.com":"twitter"}

    contract_version=1
    config_model=TwitterSettings
    start_modes=("from_now","backfill")

    @staticmethod
    def backend_selector(config,installation):
        from .twitter_schedule import live_provider
        from docsrc.acquisition import twex
        # Resolve credentials once per selection pass, even on large lists.
        ready=(any(config.uses_twex(a) or config.verification_delay(a) or config.catchup_limit(a)>=0 for a in config.accounts) and twex.configured(installation)
               and not twex.status(installation).get("exhausted"))
        return lambda account,state: live_provider(config,account,state) if ready else "twitter"

    def hosts(self,config: TwitterSettings) -> frozenset[str]:
        from docsrc.acquisition.twex import HOST as TWEX_HOST
        return frozenset({HOST, TWEX_HOST}) if any(map(config.uses_twex, config.accounts)) else frozenset({HOST})

    def identity_scope(self,config: TwitterSettings):
        # The collection owns one watch list. The scheduler binds each
        # account's independent checkpoint to its canonical handle.
        return "author-watch-list-v2"

    def poll(self,config: TwitterSettings,context: PollContext) -> PollResult:
        if len(config.accounts)!=1:
            raise ValueError("each timeline poll requires one selected author")
        state=context.cursor
        if state is None:
            state={"floor":context.begin.isoformat(),"pages":0,"cursor":None,"seen":[],"older_pages":0}
        if (not isinstance(state,dict) or set(state)-{"empty_retry"}!={"floor","pages","cursor","seen","older_pages"}
                or type(state.get("empty_retry",False)) is not bool):
            raise ValueError("invalid author timeline checkpoint")
        older=state["older_pages"]
        floor=datetime.fromisoformat(state["floor"])
        if floor.utcoffset() is None:
            raise ValueError("invalid author cutoff")
        pages=state["pages"]
        seen=state["seen"]
        # Paid gap recovery can be arbitrarily long. Keep the same bounded
        # cursor history, independently of the absolute page number.
        if (type(pages) is not int or pages<0 or not isinstance(seen,list)
                or len(seen)!=(min(pages,MAX_SCAN_PAGES) if context.head_sample else pages)
                or any(not isinstance(x,str) or len(x)!=64 for x in seen)
                or type(older) is not int or not 0<=older<OLDER_PAGE_BOUNDARY or older>pages):
            raise ValueError("invalid author pagination checkpoint")
        current=cursor_value(state["cursor"])
        if (pages==0)!=(current is None):
            raise ValueError("invalid author pagination cursor")
        begin=max(floor,context.begin)
        reset={"floor":floor.isoformat(),"pages":0,"cursor":None,"seen":[],"older_pages":0}
        if begin>=context.end:
            return PollResult((),reset,"provider_window")
        if pages>=MAX_SCAN_PAGES and not context.head_sample:
            raise PollBudgetExceeded("timeline scan safety ceiling reached before the window boundary")
        account=config.accounts[0]
        requested=min(config.page_size,context.limits.items)
        page=fetch_page(account.author_url,begin=begin,end=context.end,
            count=requested,cursor=current,page_number=pages+1,previous_pages=context.previous_pages,
            include_reposts=account.include_reposts,
            include_replies=account.include_replies,include_thread=account.include_thread,media=account.media or config.default_media,
            image_max_bytes=account.image_max_bytes,video_max_bytes=account.video_max_bytes,caption_language=account.caption_language,
            get=context.fetch,max_page_bytes=min(MAX_PAGE_BYTES,context.limits.bytes),
            max_results=min(100,context.limits.items),
            retry_not_found=not context.head_sample and context.previous_error!="http_404" and context.limits.requests>1,
            retry_deadline=time.monotonic()+context.limits.seconds)
        policy=account.resolve_policy(context.policy) if context.policy else None
        discoveries=tuple(Discovery(
            item.identity.external_id,item.revision,context.started_at,item.identity,item.metadata,
            account.admission or context.admission_default,item.request,
            revision_evidence=item.revision,resolved_policy=policy,
            monitoring_reason=account.monitoring_reason,author_key=canonical_author(account.author_url),
            post_type="reply" if item.is_reply else "post",
            discovery_context=account.discovery_context.classifier_context() if account.discovery_context else None) for item in page.items
            if account.include_replies or not item.is_reply)
        # Every page settles in the common durable scheduler before cursor
        # advance. Coverage is provider_window, never complete history.
        pages+=1
        current_digest=fingerprint(current)
        history=[*seen,current_digest]
        if page.next_cursor is not None and fingerprint(page.next_cursor) in history:
            page=page.finish_at_repeated_cursor()
        if context.head_sample:
            history=history[-MAX_SCAN_PAGES:]
        # Historical scans keep the two-page guard for pins and context.
        # In live windows finish intake of the whole crossing page first.
        older=older+1 if page.all_before_window else 0
        # Sparse terminal pages and older continuation pages are not evidence
        # of a smaller first page. FxTwitter may also exceed the count hint.
        sample=page.usable if current is None and page.usable and (
            page.next_cursor is not None or page.scanned>=requested) else None
        summary=None
        more=page.next_cursor is not None and older<OLDER_PAGE_BOUNDARY
        next_cursor={**reset,"pages":pages,"cursor":page.next_cursor,"seen":history,"older_pages":older}
        if context.live_window:
            summary=dict(page.metrics or {},number=pages)
            oldest=summary.get("oldest_eligible")
            if summary.get("returned")==0:
                # Ignore any advertised successor. One paced retry of this
                # exact position survives a shutdown or intervening throttle.
                more=page.next_cursor is not None and not state.get("empty_retry")
                if more:
                    next_cursor={**state,"empty_retry":True}
                summary["decision"]="retry_empty" if more else "empty_end"
            elif page.all_before_window or (oldest and datetime.fromisoformat(oldest)<begin):
                more=False
                summary["decision"]="crossed_window"
            else:
                summary["decision"]="continue" if more else "end"
            if context.head_sample and (more or not page.eligible_times and not current):
                # Freeze the actual paid continuation with intake. Only the
                # scheduler knows whether these were previously unseen posts.
                summary.update(sample_limited=True,decision="sample_limit")
                if not summary.get("returned"):
                    more=False
        return TwitterPage(discoveries,next_cursor if more else reset,"continuation" if more else "provider_window",
                           page.usable,sample,page.has_older,page.scanned,page.signature,page.filtered_page,summary,
                           page.eligible_times,(page.metrics or {}).get("listing_backend"),page.eligible_head_ids,
                           display_name=page.display_name)
