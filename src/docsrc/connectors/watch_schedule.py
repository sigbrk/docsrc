"""Provider-neutral independent watch-list scheduling and adaptive intervals."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from docsrc.acquisition.tweet_timeline import canonical_author
from .base import ScheduleDefinition
from .reddit import RedditAccount, RedditSettings, account_url
from .twitter import POLL_TIERS, TwitterAccount, TwitterSettings
from . import twitter_activity
from .youtube import YouTubeChannel, YouTubeSettings, channel_key

from .rss import FEED_KINDS, RSSFeed, RSSSettings, feed_endpoint
from .substack import SubstackSettings, publication_feed

WatchAccount = TwitterAccount | YouTubeChannel | RSSFeed | RedditAccount
WatchSettings = TwitterSettings | YouTubeSettings | RSSSettings | RedditSettings
WATCH_KINDS = frozenset({"twitter", "youtube", "reddit"}) | FEED_KINDS
X_TIMELINE_RETRY_ERRORS = frozenset({
    "timeline_pagination_stalled", "invalid_or_incomplete_provider_result", "http_400", "http_404", "http_410", "http_422",
})


def watch_key(url: str, kind: str) -> str:
    if kind == "reddit":
        return account_url(url)
    if kind == "substack":
        return publication_feed(url)
    if kind == "rss":
        return feed_endpoint(url)
    return channel_key(url) if kind == "youtube" else canonical_author(url)


def member_key(account: WatchAccount) -> str:
    if isinstance(account, RedditAccount):
        return account.author_url
    return watch_key(account.author_url, "rss" if isinstance(account, RSSFeed) else
                     "youtube" if isinstance(account, YouTubeChannel) else "twitter")


def settings(definition: ScheduleDefinition) -> WatchSettings:
    model = {"twitter": TwitterSettings, "youtube": YouTubeSettings, "rss": RSSSettings, "substack": SubstackSettings, "reddit": RedditSettings}[definition.kind]
    return model.model_validate(definition.settings)


def select_accounts(config: WatchSettings, accounts: list) -> WatchSettings:
    field = "accounts" if isinstance(config, (TwitterSettings, RedditSettings)) else "feeds" if isinstance(config, RSSSettings) else "channels"
    return config.model_copy(update={field:accounts})


def selected_settings(config: WatchSettings, account: WatchAccount) -> dict:
    return select_accounts(config,[account]).model_dump(mode="json")


RUNTIME_FIELDS=("cursor","due_at","window_begin","window_end","last_completed_end",
                "last_attempt","last_success","failure_count","coverage","error_code")


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def effective_initial(definition: ScheduleDefinition,account: WatchAccount) -> tuple[str,int|None]:
    return ((account.initial_mode,account.backfill_days) if account.initial_mode is not None
            else (definition.initial_mode,definition.backfill_days))


def initial_floor(definition: ScheduleDefinition,account: WatchAccount,created: str) -> datetime:
    mode,days=effective_initial(definition,account)
    lookback=(days or 0) if mode=="backfill" else 1 if mode=="available" else 0
    try:
        return datetime.fromisoformat(created)-timedelta(days=lookback)
    except OverflowError as exc:
        raise ValueError("The requested start date is outside the supported date range. Enter fewer backfill days.") from exc


def interval_bounds(config: WatchSettings, account: WatchAccount) -> tuple[int,int]:
    if isinstance(config, TwitterSettings) and account.tier=="low":
        return config.low_min_interval_seconds,config.low_max_interval_seconds
    return config.min_interval_seconds,config.max_interval_seconds


def batching(config: WatchSettings,account: WatchAccount) -> bool:
    return (isinstance(config,TwitterSettings) and config.adaptive_polling
            and not account.priority and account.poll_interval_seconds is None)


def next_due(config: WatchSettings,account: WatchAccount,seconds: int,
             cutoff: datetime,finished: datetime,gap: int) -> str:
    period=timedelta(seconds=seconds)
    if batching(config,account):
        # Posts can accumulate while pagination or a retry is in progress.
        # The forecast starts at the covered cutoff, not the final page time.
        return stamp(max(cutoff+period,finished+timedelta(seconds=gap)))
    return stamp(finished+(timedelta(seconds=gap) if cutoff<finished-period else period))


def interval(definition: ScheduleDefinition,config: WatchSettings,account: WatchAccount,
             state: dict) -> int:
    if account.poll_interval_seconds is not None:
        return account.poll_interval_seconds
    if isinstance(config, (RSSSettings, RedditSettings)):
        return definition.interval_seconds
    if account.priority:
        return min(config.min_interval_seconds,config.priority_interval_seconds)
    lo,hi=interval_bounds(config,account)
    if not config.adaptive_polling:
        return hi
    if isinstance(config,TwitterSettings):
        return twitter_activity.forecast(definition,config,account,state,lo,hi)
    # Target a shorter interval as observed activity rises. EWMA is based on
    # newly observed statuses in completed, non-overlapping time samples.
    return max(lo,min(hi,round(hi/(1+max(0,state.get("rate_per_day") or 0)/20))))


def new_state(definition: ScheduleDefinition,config: WatchSettings,account: WatchAccount,
              created: str,due: str) -> dict:
    initial_floor(definition,account,created)
    return {"created_at":created,"cursor":None,"due_at":due,"window_begin":None,
            **({"live_totals":{},"coverage_intervals":{},"coverage_providers_seeded":True} if definition.kind=="twitter" else {}),
            "window_end":None,"last_completed_end":None,"last_attempt":None,"last_success":None,
            "failure_count":0,"coverage":None,"error_code":None,"counts":{"page":{},"window":None},
            "rate_per_day":None,"interval_seconds":interval(definition,config,account,{})}


def initial_states(definition: ScheduleDefinition,config: WatchSettings,now: datetime) -> dict:
    groups={}
    for account in config.accounts:
        service=getattr(account,"backend",None) or getattr(config,"backend",None)
        groups.setdefault(service,[]).append(account)
    result={}
    for members in groups.values():
        for index,account in enumerate(members):
            delay=0 if isinstance(config,(RSSSettings, RedditSettings)) or account.priority else index*config.min_interval_seconds/len(members)
            result[member_key(account)]=new_state(definition,config,account,stamp(now),stamp(now+timedelta(seconds=delay)))
    return result


def states(row,config: WatchSettings) -> tuple[dict,str|None]:
    root=json.loads(row["counts"])
    schedules=root["author_schedule"]
    keys={member_key(a) for a in config.accounts}
    if set(schedules)!=keys or set(root["intake_by_author"])!=keys:
        raise ValueError("author schedule does not match configured watch list")
    selected=root["selected_author"]
    if selected is not None and selected not in keys:
        raise ValueError("selected author is not in the watch list")
    return schedules,selected


def schedule_due(config: WatchSettings,accounts: dict,now: datetime,*,pending: set[str]|frozenset[str]=frozenset()) -> str:
    keys=pending.union(member_key(a) for a in config.accounts if a.enabled)
    due=[accounts[key]["due_at"] for key in keys if not accounts[key].get("protected")]
    # Archive-only authors can also be held. Dispatch checks eligibility
    # against the current archive status before issuing a profile request.
    due.extend(s["privacy_due_at"] for s in accounts.values() if s.get("protected") and s.get("privacy_due_at"))
    return min(due,default=stamp(now+timedelta(days=365)))


def choose(config: WatchSettings,accounts: dict,now: datetime,*,manual: bool=False,
           pending: set[str]|frozenset[str]=frozenset(),paced: bool=False) -> str|None:
    # Only an explicit, untargeted Run once prefers a retained page
    # regardless of its retry deadline. Automatic retries compete by due time.
    if manual and pending:
        return min(pending,key=lambda key:(accounts[key]["due_at"],key))
    candidates=pending.union(member_key(a) for a in config.accounts if a.enabled and not paced)
    due=[key for key in candidates if accounts[key]["due_at"]<=stamp(now)]
    if not due:
        return min(candidates,key=lambda k:(accounts[k]["due_at"],k),default=None) if manual else None
    # Prioritize fresh queries; historical continuation work must not
    # monopolize the provider even for a prioritized author.
    return min(due,key=lambda key:priority(config,accounts[key],now,key))


def priority(config: WatchSettings,state: dict,now: datetime,key: str) -> tuple:
    if isinstance(config, (RSSSettings, RedditSettings)):
        return (0, state["due_at"], key)
    # A malformed page, stale cursor or missing timeline can be author-local.
    # Give other due authors a chance after the shared provider backoff.
    historical=not state["last_completed_end"] or (
        state["window_end"] is not None and datetime.fromisoformat(state["window_end"])<
            now-timedelta(seconds=config.max_interval_seconds))
    account=next(a for a in config.accounts if member_key(a)==key)
    if isinstance(config,TwitterSettings):
        due=state["due_at"]
        if state["error_code"] in X_TIMELINE_RETRY_ERRORS:
            return (5,due,key)
        # Aging applies after the ordinary minimum so a continuous stream of
        # High work still gives healthy overdue authors a turn.
        if now-datetime.fromisoformat(due)>=timedelta(seconds=config.min_interval_seconds):
            return (0,due,key)
        if historical and state["window_begin"]:
            return (4,due,key)
        return (1+POLL_TIERS.index(account.tier),due,key)
    urgent=account.priority and (not historical or not state["window_begin"])
    return (0 if urgent else 2 if historical else 1,state["due_at"],key)


def update_configuration(old_definition: ScheduleDefinition,old_config: WatchSettings,
                         definition: ScheduleDefinition,config: WatchSettings,accounts: dict,
                         now: datetime) -> dict:
    before={member_key(a):a for a in old_config.accounts}
    result={}
    for account in config.accounts:
        key=member_key(account)
        if key not in accounts:
            # An explicitly added author is due immediately. The shared
            # provider gate already spaces requests; a large existing list
            # must not impose an artificial first-poll delay.
            result[key]=new_state(definition,config,account,stamp(now),stamp(now))
            continue
        previous=before[key]
        if getattr(account,"initial_archive",None) is not None:
            raise ValueError("Edit historical archival separately for an existing source.")
        state=dict(accounts[key])
        if (effective_initial(old_definition,previous)!=effective_initial(definition,account) or
                getattr(previous,"backfill_uploads",None)!=getattr(account,"backfill_uploads",None)):
            raise ValueError("initial collection is fixed for an existing author; remove and re-add to start a new backfill")
        if getattr(previous, "include_replies", None)!=getattr(account, "include_replies", None) and state["window_begin"]:
            raise ValueError("finish the author's open window before changing reply discovery")
        if isinstance(account, RedditAccount) and previous.content != account.content and state["window_begin"]:
            raise ValueError("finish the Reddit account’s open window before changing which items it polls")
        old_interval=interval(old_definition,old_config,previous,state)
        if isinstance(config,TwitterSettings):
            if previous.include_replies!=account.include_replies or previous.include_reposts!=account.include_reposts:
                state.pop("posting",None)
                state.pop("freshness",None)
                state["rate_per_day"]=None
                state.pop("page_capacity",None)
            if min(old_config.page_size,old_definition.budget.items)!=min(config.page_size,definition.budget.items):
                state.pop("page_capacity",None)
        new_interval=interval(definition,config,account,state)
        # Do not reset capacity-allocated pacing on unrelated policy edits.
        minimum=maximum=new_interval
        tier_changed=isinstance(config,TwitterSettings) and previous.tier!=account.tier
        if not isinstance(config,(RSSSettings,RedditSettings)) and account.poll_interval_seconds is None and not account.priority:
            minimum,maximum=interval_bounds(config,account)
        if old_interval!=new_interval or tier_changed or previous.priority!=account.priority or not minimum<=state["interval_seconds"]<=maximum:
            state["interval_seconds"]=new_interval
            # Recalculate in both directions for completed healthy windows.
            # Open pagination and retry deadlines must remain untouched.
            if not state["window_begin"] and not state["error_code"] and state["last_completed_end"]:
                anchor=datetime.fromisoformat(state["last_success"] or state["last_completed_end"])
                coverage=datetime.fromisoformat(state["last_completed_end"])
                state["due_at"]=next_due(config,account,new_interval,coverage,anchor,getattr(config,"page_gap_seconds",1))
            elif account.priority and not previous.priority and not state["window_begin"] and not state["error_code"]:
                state["due_at"]=min(state["due_at"],stamp(now))
        if account.enabled and not previous.enabled:
            resume_schedule(state,now)
        if isinstance(config,TwitterSettings) and (tail:=state.get("verification_tail")) and not state.get("window_begin"):
            if (config.catchup_limit(account)!=old_config.catchup_limit(previous)
                    or config.verification_delay(account)!=old_config.verification_delay(previous)):
                from .twitter_freshness import catchup_at
                ready=catchup_at(tail,config.verification_delay(account),config.catchup_limit(account))
                if not state.get("error_code"):
                    live=tail.get("live_due_at") or state["due_at"]
                    state["due_at"]=min(live,max(ready,stamp(now))) if ready else live
        if isinstance(config,TwitterSettings):
            schedule_verification(config,account,state,now)
        result[key]=state
    return result


def schedule_verification(config,account,state,now):
    """A long routine poll interval must not postpone a capped recheck."""
    from .twitter_freshness import available, check_at
    maximum=config.verification_limit(account)
    if (not config.verification_capped(account) or state.get("verification_tail") or state.get("error_code")
            or not available(state,False)):
        return
    ready=check_at(state,config.verification_delay(account),maximum)
    if not ready:
        return
    model=state.get("freshness",{})
    # If paid checks would occupy every poll, leave a free retry between
    # checks so FxTwitter can demonstrate recovery and end the episode.
    if (model.get("fx_recovery") and model.get("verified_at")
            and state.get("last_timeline_backend")=="twexapi" and state["due_at"]>=ready):
        last=datetime.fromisoformat(model["verified_at"])
        ready=stamp(last+(datetime.fromisoformat(ready)-last)/2)
    state["due_at"]=min(state["due_at"],max(ready,stamp(now)))


def resume_schedule(state: dict, now: datetime) -> None:
    # Preserve initial staggering and retry deadlines. Provider gates are
    # applied separately when the scheduler selects eligible work.
    if state["last_attempt"] and not state["failure_count"] and not state["error_code"]:
        state["due_at"]=min(state["due_at"],stamp(now))


def activity_start(definition: ScheduleDefinition,account: WatchAccount,state: dict) -> datetime:
    return (datetime.fromisoformat(state["last_completed_end"]) if state["last_completed_end"]
            else initial_floor(definition,account,state["created_at"]))


def update_rate(previous: float|None,count: int,seconds: float) -> float:
    observed=count*86400/max(300,seconds)
    # React faster to increases than to decreases. An incomplete provider
    # window can only estimate activity; interval bounds remain authoritative.
    weight=0.65 if previous is None or observed>previous else 0.25
    return round(observed if previous is None else previous*(1-weight)+observed*weight,3)


