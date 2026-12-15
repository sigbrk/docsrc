"""Independent Twitter author schedules stored in the connector runtime JSON.

The registry's existing connector lease and one frozen batch remain the sole
write/admission authority. A selected author's state is projected into the
ordinary runtime columns during a poll, and checkpointed atomically with the
batch. No new tables or unscoped collection content are needed.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime,timedelta,timezone
import json

from docsrc.acquisition.tweet_timeline import canonical_author
from .base import ScheduleDefinition
from .twitter import (TwitterAccount,TwitterSettings,DEFAULT_PAGE_GAP_SECONDS,
                      DEFAULT_BACKOFF_INITIAL_SECONDS,DEFAULT_BACKOFF_MAX_SECONDS)

TIMELINE_OVERLAP=timedelta(minutes=10)
RUNTIME_FIELDS=("cursor","due_at","window_begin","window_end","last_completed_end",
                "last_attempt","last_success","failure_count","coverage","error_code")


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def effective_initial(definition: ScheduleDefinition,account: TwitterAccount) -> tuple[str,int|None]:
    return ((account.initial_mode,account.backfill_days) if account.initial_mode is not None
            else (definition.initial_mode,definition.backfill_days))


def initial_floor(definition: ScheduleDefinition,account: TwitterAccount,created: str) -> datetime:
    mode,days=effective_initial(definition,account)
    return datetime.fromisoformat(created)-timedelta(days=(days or 0) if mode=="backfill" else 1 if mode=="available" else 0)


def interval(definition: ScheduleDefinition,config: TwitterSettings,account: TwitterAccount,
             rate: float|None) -> int:
    if account.poll_interval_seconds is not None:
        return account.poll_interval_seconds
    if account.priority:
        return min(config.min_interval_seconds,config.priority_interval_seconds)
    if not config.adaptive_polling:
        return config.max_interval_seconds
    # Target a shorter interval as observed activity rises. EWMA is based on
    # newly observed statuses in completed, non-overlapping time samples.
    lo,hi=config.min_interval_seconds,config.max_interval_seconds
    return max(lo,min(hi,round(hi/(1+max(0,rate or 0)/20))))


def new_state(definition: ScheduleDefinition,config: TwitterSettings,account: TwitterAccount,
              created: str,due: str) -> dict:
    return {"created_at":created,"cursor":None,"due_at":due,"window_begin":None,
            "window_end":None,"last_completed_end":None,"last_attempt":None,"last_success":None,
            "failure_count":0,"coverage":None,"error_code":None,"counts":{"page":{},"window":None},
            "rate_per_day":None,"interval_seconds":interval(definition,config,account,None)}


def initial_states(definition: ScheduleDefinition,config: TwitterSettings,now: datetime) -> dict:
    return {
        canonical_author(account.author_url):new_state(definition,config,account,stamp(now),
            stamp(now+timedelta(seconds=0 if account.priority else index*config.min_interval_seconds/max(1,len(config.accounts)))))
        for index,account in enumerate(config.accounts)
    }


def states(row,config: TwitterSettings) -> tuple[dict,str|None]:
    root=json.loads(row["counts"])
    schedules=root["author_schedule"]
    keys={canonical_author(a.author_url) for a in config.accounts}
    if set(schedules)!=keys or set(root["intake_by_author"])!=keys:
        raise ValueError("author schedule does not match configured watch list")
    selected=root["selected_author"]
    if selected is not None and selected not in keys:
        raise ValueError("selected author is not in the watch list")
    return schedules,selected


def schedule_due(config: TwitterSettings,accounts: dict,now: datetime,*,pending: str|None=None) -> str:
    if pending is not None:
        return accounts[pending]["due_at"]
    due=[accounts[canonical_author(a.author_url)]["due_at"] for a in config.accounts if a.enabled]
    # A paused author has no eligible due date. The scheduler also checks
    # eligibility rather than allowing this sentinel to trigger work.
    return min(due,default=stamp(now+timedelta(days=365)))


def choose(config: TwitterSettings,accounts: dict,now: datetime,*,manual: bool=False,
           pending: str|None=None) -> str|None:
    if pending is not None:
        return pending
    candidates=[canonical_author(a.author_url) for a in config.accounts if a.enabled]
    due=[key for key in candidates if accounts[key]["due_at"]<=stamp(now)]
    if not due:
        return min(candidates,key=lambda k:(accounts[k]["due_at"],k),default=None) if manual else None
    # Prioritize fresh queries; historical continuation work must not
    # monopolize the provider even for a prioritized author.
    return min(due,key=lambda key:priority(config,accounts[key],now,key))


def priority(config: TwitterSettings,state: dict,now: datetime,key: str) -> tuple:
    historical=not state["last_completed_end"] or (
        state["window_end"] is not None and datetime.fromisoformat(state["window_end"])<
            now-timedelta(seconds=config.max_interval_seconds))
    account=next(a for a in config.accounts if canonical_author(a.author_url)==key)
    urgent=account.priority and (not historical or not state["window_begin"])
    return (0 if urgent else 2 if historical else 1,state["due_at"],key)


def update_configuration(old_definition: ScheduleDefinition,old_config: TwitterSettings,
                         definition: ScheduleDefinition,config: TwitterSettings,accounts: dict,
                         now: datetime) -> dict:
    before={canonical_author(a.author_url):a for a in old_config.accounts}
    result={}
    for index,account in enumerate(config.accounts):
        key=canonical_author(account.author_url)
        if key not in accounts:
            # New authors get their own creation cutoff and staggered first
            # run; existing authors' window boundaries are never reset.
            due=stamp(now+timedelta(seconds=0 if account.priority else index*config.min_interval_seconds/max(1,len(config.accounts))))
            result[key]=new_state(definition,config,account,stamp(now),due)
            continue
        previous=before[key]
        state=dict(accounts[key])
        if effective_initial(old_definition,previous)!=effective_initial(definition,account):
            raise ValueError("initial collection is fixed for an existing author; remove and re-add to start a new backfill")
        if previous.include_replies!=account.include_replies and state["window_begin"]:
            raise ValueError("finish the author's open window before changing reply discovery")
        old_interval=interval(old_definition,old_config,previous,state.get("rate_per_day"))
        new_interval=interval(definition,config,account,state.get("rate_per_day"))
        # Do not reset capacity-allocated pacing on unrelated policy edits.
        minimum=maximum=new_interval
        if account.poll_interval_seconds is None and not account.priority:
            minimum,maximum=config.min_interval_seconds,config.max_interval_seconds
        if old_interval!=new_interval or previous.priority!=account.priority or not minimum<=state["interval_seconds"]<=maximum:
            state["interval_seconds"]=new_interval
            # Recalculate in both directions for completed healthy windows.
            # Open pagination and retry deadlines must remain untouched.
            if not state["window_begin"] and not state["error_code"] and state["last_completed_end"]:
                anchor=datetime.fromisoformat(state["last_success"] or state["last_completed_end"])
                coverage=datetime.fromisoformat(state["last_completed_end"])
                delay=config.page_gap_seconds if coverage<anchor-timedelta(seconds=new_interval) else new_interval
                state["due_at"]=stamp(anchor+timedelta(seconds=delay))
            elif account.priority and not previous.priority and not state["window_begin"] and not state["error_code"]:
                state["due_at"]=min(state["due_at"],stamp(now))
        result[key]=state
    return result


def activity_start(definition: ScheduleDefinition,account: TwitterAccount,state: dict) -> datetime:
    return (datetime.fromisoformat(state["last_completed_end"]) if state["last_completed_end"]
            else initial_floor(definition,account,state["created_at"]))


def update_rate(previous: float|None,count: int,seconds: float) -> float:
    observed=count*86400/max(300,seconds)
    # React faster to increases than to decreases. An incomplete provider
    # window can only estimate activity; interval bounds remain authoritative.
    weight=0.65 if previous is None or observed>previous else 0.25
    return round(observed if previous is None else previous*(1-weight)+observed*weight,3)


@dataclass(frozen=True)
class ProviderPacing:
    page_gap_seconds: int
    backoff_initial_seconds: int
    backoff_max_seconds: int

    @property
    def page_budget(self) -> float:
        return 3600/self.page_gap_seconds

    @property
    def regular_budget(self) -> float:
        # Reserve one fifth of the local capacity for continuation/backfill.
        return self.page_budget*0.8


def provider_pacing(db) -> ProviderPacing:
    """Use the strictest configured limits across local X connectors.

    Paused connectors may be polled manually; their limits also participate.
    Fenced/importing collections cannot execute provider requests here.
    """
    row=db.execute("""SELECT
        MAX(coalesce(json_extract(i.definition,'$.settings.page_gap_seconds'),?)),
        MAX(coalesce(json_extract(i.definition,'$.settings.backoff_initial_seconds'),?)),
        MAX(coalesce(json_extract(i.definition,'$.settings.backoff_max_seconds'),?))
        FROM connector_instances i WHERE json_extract(i.definition,'$.kind')='twitter'
        AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)""",
        (DEFAULT_PAGE_GAP_SECONDS,DEFAULT_BACKOFF_INITIAL_SECONDS,DEFAULT_BACKOFF_MAX_SECONDS)).fetchone()
    return ProviderPacing(row[0] if row[0] is not None else DEFAULT_PAGE_GAP_SECONDS,
                          row[1] if row[1] is not None else DEFAULT_BACKOFF_INITIAL_SECONDS,
                          row[2] if row[2] is not None else DEFAULT_BACKOFF_MAX_SECONDS)


def provider_health(db) -> dict:
    """Latest shared provider outcome, persisted with its originating poll."""
    row=db.execute("""SELECT json_extract(r.counts,'$.provider_health') AS health
        FROM connector_runtime r JOIN connector_instances i ON i.id=r.instance_id
        WHERE json_extract(i.definition,'$.kind')='twitter'
        AND json_type(r.counts,'$.provider_health')='object'
        AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)
        ORDER BY json_extract(r.counts,'$.provider_health.at') DESC,
                 json_extract(r.counts,'$.provider_health.sequence') DESC LIMIT 1""").fetchone()
    return json.loads(row["health"]) if row else {"failures":0,"until":None,"sequence":0}


def discovery_outcome(db,now: datetime,success: bool) -> dict:
    health=provider_health(db)
    failures=0 if success else min(16,health["failures"]+1)
    pacing=provider_pacing(db)
    delay=min(pacing.backoff_max_seconds,pacing.backoff_initial_seconds*2**(failures-1)) if failures else 0
    return {"at":stamp(now),"sequence":health["sequence"]+1,"failures":failures,
            "until":stamp(now+timedelta(seconds=delay)) if delay else None}


def provider_backoff(db,now: datetime) -> str|None:
    until=provider_health(db)["until"]
    return until if until and until>stamp(now) else None


def provider_timing(db,now: datetime) -> tuple[str,str|None]:
    """Return the next allowed discovery time and any active rate-limit cooldown."""
    current=stamp(now)
    result=current
    pause=None
    gap=provider_pacing(db).page_gap_seconds
    for row in db.execute("""SELECT r.counts,r.last_attempt FROM connector_runtime r
        JOIN connector_instances i ON i.id=r.instance_id WHERE json_extract(i.definition,'$.kind')='twitter'"""):
        root=json.loads(row["counts"])
        for value in (root.get("provider_next_at"),root.get("provider_pause_until")):
            if value:
                result=max(result,value)
        until=root.get("provider_pause_until")
        if until and until>current:
            pause=max(pause or until,until)
        if row["last_attempt"]:
            result=max(result,stamp(datetime.fromisoformat(row["last_attempt"])+timedelta(seconds=gap)))
    backoff=provider_backoff(db,now)
    return max(result,backoff or current),pause


def provider_gate(db,now: datetime) -> str:
    return provider_timing(db,now)[0]


def demand(db,now: datetime,override: tuple[str,str,float|None]|None=None) -> list[tuple[str,str,int,int]]:
    result=[]
    for row in db.execute("""SELECT i.*,r.* FROM connector_instances i JOIN connector_runtime r
        ON r.instance_id=i.id WHERE i.enabled=1 AND json_extract(i.definition,'$.kind')='twitter'
        AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)"""):
        definition=ScheduleDefinition.model_validate_json(row["definition"])
        config=TwitterSettings.model_validate(definition.settings)
        runtime,_=states(row,config)
        for account in config.accounts:
            if not account.enabled:
                continue
            key=canonical_author(account.author_url)
            rate=override[2] if override and override[:2]==(row["id"],key) else runtime[key].get("rate_per_day")
            desired=interval(definition,config,account,rate)
            maximum=desired if account.priority or account.poll_interval_seconds is not None else config.max_interval_seconds
            result.append((row["id"],key,desired,maximum))
    return result


def allocation(rows: list[tuple[str,str,int,int]],regular_budget: float) -> float:
    # Stretch adaptive intervals proportionally toward their configured maxima
    # when the installation would exceed its local regular-poll budget.
    # Fixed overrides cannot be stretched. Do not invent capacity if even the
    # maxima exceed the budget; the dashboard exposes that overload.
    def load(factor: float) -> float:
        return sum(3600/min(hi,lo*factor) for _,_,lo,hi in rows)
    if load(1)<=regular_budget:
        return 1
    upper=max((hi/lo for _,_,lo,hi in rows),default=1)
    if load(upper)>=regular_budget:
        return upper
    lower=1.0
    for _ in range(24):
        mid=(lower+upper)/2
        if load(mid)>regular_budget:
            lower=mid
        else:
            upper=mid
    return upper


def allocated_interval(db,now: datetime,definition: ScheduleDefinition,config: TwitterSettings,
                       account: TwitterAccount,rate: float|None) -> int:
    base=interval(definition,config,account,rate)
    key=canonical_author(account.author_url)
    rows=demand(db,now,(definition.id,key,rate))
    factor=allocation(rows,provider_pacing(db).regular_budget)
    if account.priority or account.poll_interval_seconds is not None or not any(r[:2]==(definition.id,key) for r in rows):
        return base
    return min(config.max_interval_seconds,max(base,round(base*factor)))


def provider_capacity(db,now: datetime) -> dict:
    rows=demand(db,now)
    minimum=sum(3600/hi for _,_,_,hi in rows)
    requested=sum(3600/lo for _,_,lo,_ in rows)
    pacing=provider_pacing(db)
    factor=allocation(rows,pacing.regular_budget)
    target=sum(3600/min(hi,lo*factor) for _,_,lo,hi in rows)
    capacity=pacing.page_budget
    return {"active_authors":len(rows),"requested_polls_per_hour":round(requested,2),
            "target_polls_per_hour":round(target,2),"minimum_polls_per_hour":round(minimum,2),
            "regular_budget_per_hour":int(pacing.regular_budget),"page_budget_per_hour":int(capacity),
            "page_gap_seconds":pacing.page_gap_seconds,"backoff_initial_seconds":pacing.backoff_initial_seconds,
            "backoff_max_seconds":pacing.backoff_max_seconds,
            "capacity_shortfall":minimum>capacity,"target_exceeds_budget":target>pacing.regular_budget}
