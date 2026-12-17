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
from .watch_schedule import (
    RUNTIME_FIELDS, stamp, effective_initial, initial_floor, interval, new_state,
    initial_states, states, schedule_due, choose, priority, update_configuration,
    activity_start, update_rate,
)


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
    shared=db.execute("SELECT pause_until FROM archive_provider_quota WHERE provider='twitter'").fetchone()
    if shared and shared[0] and shared[0]>current:
        pause=max(pause or shared[0],shared[0])
        result=max(result,shared[0])
    backoff=provider_backoff(db,now)
    return max(result,backoff or current),pause


def note_request(db, instance_id: str, now: datetime) -> None:
    """Persist a shared provider pacing reservation in the caller's transaction."""
    row=db.execute("SELECT counts FROM connector_runtime WHERE instance_id=?",(instance_id,)).fetchone()
    root=json.loads(row["counts"])
    root["provider_next_at"]=stamp(now+timedelta(seconds=provider_pacing(db).page_gap_seconds))
    db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
               (json.dumps(root,sort_keys=True,separators=(",",":")),instance_id))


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
