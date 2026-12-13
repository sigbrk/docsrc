"""Independent Twitter author schedules stored in the connector runtime JSON.

The registry's existing connector lease and one frozen batch remain the sole
write/admission authority. A selected author's state is projected into the
ordinary runtime columns during a poll, and checkpointed atomically with the
batch. No new tables or unscoped collection content are needed.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime,timedelta,timezone
import json
import re

from docsrc.acquisition.tweet_identity import live_status_id, twitter_key_from_url
from docsrc.acquisition.tweet_timeline import canonical_author
from docsrc.core.models import fingerprint
from .base import ScheduleDefinition
from .twitter import TwitterAccount,TwitterSettings

# Conservative local pacing, not a claim about FxTwitter's public quota.
PAGE_GAP_SECONDS=5
TIMELINE_OVERLAP=timedelta(minutes=10)
# Reserve one fifth of discovery slots for continuations/backfill.
REGULAR_BUDGET=3600/PAGE_GAP_SECONDS*0.8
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


def legacy_scope(definition: ScheduleDefinition,config: TwitterSettings,contract_version: int) -> str:
    return fingerprint([definition.collection,definition.kind,
        [(canonical_author(a.author_url),a.include_replies) for a in config.accounts],
        definition.initial_mode,definition.backfill_days,contract_version])


def states(row,definition: ScheduleDefinition,config: TwitterSettings,now: datetime) -> tuple[dict,str|None]:
    raw=json.loads(row["counts"])
    if "author_schedule" in raw:
        result=raw["author_schedule"]
        # Some earlier conversions retained connector-wide counts in the
        # selected author's incomplete window. They are not author statistics.
        for state in result.values():
            summary=state["counts"]["window"]
            if (state.get("legacy_index") is not None and summary and not summary.get("from_start")
                    and not summary.get("author_scoped") and len(config.accounts)>1):
                state["counts"]={"page":{},"window":None}
        return result,raw.get("selected_author")
    # Previous runtime represented a fixed window across the account list.
    # Accounts before its active index completed that window; those after it
    # retain the previous common watermark. Preserve the exact active cursor.
    cursor=json.loads(row["cursor"]) if row["cursor"] is not None else None
    selected_index=(cursor or {}).get("account",0) if isinstance(cursor,dict) or cursor is None else 0
    if not isinstance(selected_index,int) or not 0<=selected_index<len(config.accounts):
        raise ValueError("invalid existing author checkpoint")
    result={}
    for index,account in enumerate(config.accounts):
        key=canonical_author(account.author_url)
        due=stamp(now+timedelta(seconds=index*config.min_interval_seconds/max(1,len(config.accounts))))
        state=new_state(definition,config,account,row["created_at"],due)
        if row["last_completed_end"] or row["window_begin"]:
            floor=(cursor or {}).get("floor") if isinstance(cursor,dict) else None
            floor=floor or initial_floor(definition,account,row["created_at"]).isoformat()
            state["cursor"]=json.dumps({"floor":floor,"account":0,"pages":0,"cursor":None,"seen":[],"older_pages":0},
                                       sort_keys=True,separators=(",",":"))
        if row["last_completed_end"]:
            state.update(last_completed_end=row["last_completed_end"],last_success=row["last_success"],
                         coverage="provider_window")
        if row["window_begin"]:
            if index<selected_index:
                state.update(last_completed_end=row["window_end"],last_success=row["last_success"],
                             coverage="provider_window")
            elif index==selected_index:
                state.update({field:row[field] for field in RUNTIME_FIELDS})
                if isinstance(cursor,dict):
                    state["cursor"]=json.dumps({**cursor,"account":0},sort_keys=True,separators=(",",":"))
                state["legacy_index"]=selected_index
                state["counts"]={"page":raw.get("page",raw if "window" not in raw else {}),
                                 "window":raw.get("window")}
                if len(config.accounts)>1:
                    # The old window/page counters were connector-wide, not
                    # author-specific. Never attribute them to this author.
                    state["counts"]={"page":{},"window":None}
                elif (summary:=state["counts"]["window"]) and summary.get("initial_backfill") and summary.get("from_start"):
                    summary.setdefault("activity_count",sum(v for k,v in summary["counts"].items() if k!="replayed"))
        if index==0 and not row["window_begin"]:
            state["due_at"]=min(row["due_at"],stamp(now))
            if len(config.accounts)==1:
                state.update(last_attempt=row["last_attempt"],last_success=row["last_success"],
                             failure_count=row["failure_count"],error_code=row["error_code"],
                             coverage=row["coverage"])
                state["counts"]={"page":raw.get("page",raw if "window" not in raw else {}),
                                 "window":raw.get("window")}
                summary=state["counts"]["window"]
                # A completed single-author initial backfill with full
                # recorded totals provides a conservative seed. Older mixed
                # or incomplete windows cannot establish an author rate.
                if summary and summary.get("initial_backfill") and summary.get("from_start"):
                    seconds=(datetime.fromisoformat(summary["end"])-datetime.fromisoformat(summary["begin"])).total_seconds()
                    if seconds>0:
                        count=summary.get("activity_count",sum(v for k,v in summary["counts"].items() if k!="replayed"))
                        state["rate_per_day"]=update_rate(None,count,seconds)
                        state["interval_seconds"]=interval(definition,config,account,state["rate_per_day"])
        result[key]=state
    return result,canonical_author(config.accounts[selected_index].author_url) if row["window_begin"] else None


def intake_by_author(db,row,definition: ScheduleDefinition,config: TwitterSettings,
                     totals: dict[str,int]|None=None) -> dict[str,dict[str,int]]:
    """Author attribution of durable intake dispositions, never stage state.

    Existing schedules lack explicit author counters. Recover only from the
    immutable single-author scope or the exact retained request/source
    associations; ambiguous/deleted older rows remain unattributed. Writers
    persist this baseline before adding to it in the ledger transaction.
    """
    root=json.loads(row["counts"])
    keys={canonical_author(a.author_url) for a in config.accounts}
    if "intake_by_author" in root:
        return {key:dict(root["intake_by_author"].get(key,{})) for key in keys}
    result={key:Counter() for key in keys}
    if len(keys)==1 and row["scope_digest"]==legacy_scope(definition,config,1):
        if totals is None:
            totals={r["disposition"]:r["n"] for r in db.execute(
                "SELECT disposition,count(*) AS n FROM connector_items WHERE instance_id=? GROUP BY disposition",(row["id"],))}
        return {next(iter(keys)):dict(totals)}
    # Legacy observations are joined by their exact collection/request IDs.
    # This also handles old connector generations consolidated into a watch
    # list. Promotion may have removed the staging payload, so use its
    # retained accepted version if present. Do not read arbitrary files or
    # infer author from mutable aliases/display names.
    claims=defaultdict(set)
    dispositions={}
    for record in db.execute("""WITH ledger AS MATERIALIZED (
          SELECT item_key,request_id,disposition FROM connector_items WHERE instance_id=?
        ), staged AS MATERIALIZED (
          SELECT l.*,r.actor,c.id,c.input_payload,c.promotion_actor,c.promotion_id,c.collection
          FROM ledger l JOIN stage_requests r ON r.collection=? AND r.id=l.request_id
          JOIN stage_candidates c ON (c.collection,c.id)=(r.collection,r.candidate_id)
          WHERE r.actor GLOB 'connector-*'
        )
        SELECT l.item_key,l.request_id,l.disposition,l.actor,json_extract(p.plan,'$.request.locator') AS locator,
               NULL AS external_id
        FROM staged l JOIN stage_payloads p ON p.id=l.input_payload AND p.collection=l.collection
          AND p.candidate_id=l.id AND p.status='owned'
        UNION ALL
        SELECT l.item_key,l.request_id,l.disposition,r.actor,json_extract(v.metadata,'$.source_url'),s.external_id
        FROM ledger l JOIN requests r ON r.collection=? AND r.id=l.request_id
        JOIN versions v ON v.id=r.version_id JOIN sources s ON s.id=v.source_id AND s.collection=r.collection
        WHERE r.actor GLOB 'connector-*' AND s.namespace='tweet_status'
        UNION ALL
        SELECT l.item_key,l.request_id,l.disposition,l.actor,json_extract(v.metadata,'$.source_url'),s.external_id
        FROM staged l JOIN acquisition_requests a
          ON (a.actor,a.collection,a.parent_id)=(l.promotion_actor,l.collection,l.promotion_id)
        JOIN requests r ON (r.actor,r.collection,r.id)=(a.actor,a.collection,a.id)
        JOIN versions v ON v.id=r.version_id JOIN sources s ON s.id=v.source_id AND s.collection=r.collection
        WHERE s.namespace='tweet_status'""",(row["id"],row["collection"],row["collection"])):
        generation=record["actor"].removeprefix("connector-")
        if not re.fullmatch(r"[0-9a-f]{32}",generation) or record["request_id"]!="poll-"+fingerprint([generation,record["item_key"]]):
            continue
        locator=record["locator"]
        try:
            status_id=live_status_id(locator)
        except (ValueError,TypeError):
            continue
        if record["external_id"] is not None and status_id!=record["external_id"]:
            continue
        handle=twitter_key_from_url(locator)
        if handle:
            claims[record["item_key"]].add("https://x.com/"+handle)
            dispositions[record["item_key"]]=record["disposition"]
    for item,authors in claims.items():
        if len(authors)==1 and (key:=next(iter(authors))) in result:
            result[key][dispositions[item]]+=1
    return {key:dict(counts) for key,counts in result.items()}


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
    # A due regular monitor takes precedence over initial/historical scans.
    # Among equal priority, service the earliest deadline, then stable handle.
    return min(due,key=lambda key:priority(config,accounts[key],now,key))


def priority(config: TwitterSettings,state: dict,now: datetime,key: str) -> tuple:
    historical=not state["last_completed_end"] or (
        state["window_end"] is not None and datetime.fromisoformat(state["window_end"])<
            now-timedelta(seconds=config.max_interval_seconds))
    return (historical,state["due_at"],key)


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
            due=stamp(now+timedelta(seconds=index*config.min_interval_seconds/max(1,len(config.accounts))))
            result[key]=new_state(definition,config,account,stamp(now),due)
            continue
        previous=before[key]
        state=dict(accounts[key])
        if effective_initial(old_definition,previous)!=effective_initial(definition,account):
            raise ValueError("initial collection is fixed for an existing author; remove and re-add to start a new backfill")
        if previous.include_replies!=account.include_replies and state["window_begin"]:
            raise ValueError("finish the author's open window before changing reply discovery")
        state["interval_seconds"]=interval(definition,config,account,state.get("rate_per_day"))
        if not state["window_begin"] and not state["error_code"] and state["last_completed_end"]:
            state["due_at"]=min(state["due_at"],stamp(datetime.fromisoformat(state["last_completed_end"])+
                              timedelta(seconds=state["interval_seconds"])))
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


def provider_gate(db,now: datetime) -> str:
    result=stamp(now)
    for row in db.execute("""SELECT r.counts,r.last_attempt FROM connector_runtime r
        JOIN connector_instances i ON i.id=r.instance_id WHERE json_extract(i.definition,'$.kind')='twitter'"""):
        root=json.loads(row["counts"])
        for value in (root.get("provider_next_at"),root.get("provider_pause_until")):
            if value:
                result=max(result,value)
        if row["last_attempt"]:
            result=max(result,stamp(datetime.fromisoformat(row["last_attempt"])+timedelta(seconds=PAGE_GAP_SECONDS)))
    return result


def demand(db,now: datetime,override: tuple[str,str,float|None]|None=None) -> list[tuple[str,str,int,int]]:
    result=[]
    for row in db.execute("""SELECT i.*,r.* FROM connector_instances i JOIN connector_runtime r
        ON r.instance_id=i.id WHERE i.enabled=1 AND json_extract(i.definition,'$.kind')='twitter'
        AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)"""):
        definition=ScheduleDefinition.model_validate_json(row["definition"])
        config=TwitterSettings.model_validate(definition.settings)
        runtime,_=states(row,definition,config,now)
        for account in config.accounts:
            if not account.enabled:
                continue
            key=canonical_author(account.author_url)
            rate=override[2] if override and override[:2]==(row["id"],key) else runtime[key].get("rate_per_day")
            desired=interval(definition,config,account,rate)
            maximum=account.poll_interval_seconds or config.max_interval_seconds
            result.append((row["id"],key,desired,maximum))
    return result


def allocation(rows: list[tuple[str,str,int,int]]) -> float:
    # Stretch adaptive intervals proportionally toward their configured maxima
    # when the installation would exceed its local regular-poll budget.
    # Fixed overrides cannot be stretched. Do not invent capacity if even the
    # maxima exceed the budget; the dashboard exposes that overload.
    def load(factor: float) -> float:
        return sum(3600/min(hi,lo*factor) for _,_,lo,hi in rows)
    if load(1)<=REGULAR_BUDGET:
        return 1
    upper=max((hi/lo for _,_,lo,hi in rows),default=1)
    if load(upper)>=REGULAR_BUDGET:
        return upper
    lower=1.0
    for _ in range(24):
        mid=(lower+upper)/2
        if load(mid)>REGULAR_BUDGET:
            lower=mid
        else:
            upper=mid
    return upper


def allocated_interval(db,now: datetime,definition: ScheduleDefinition,config: TwitterSettings,
                       account: TwitterAccount,rate: float|None) -> int:
    base=interval(definition,config,account,rate)
    key=canonical_author(account.author_url)
    rows=demand(db,now,(definition.id,key,rate))
    factor=allocation(rows)
    if account.poll_interval_seconds is not None or not any(r[:2]==(definition.id,key) for r in rows):
        return base
    return min(config.max_interval_seconds,max(base,round(base*factor)))


def provider_capacity(db,now: datetime) -> dict:
    rows=demand(db,now)
    minimum=sum(3600/hi for _,_,_,hi in rows)
    requested=sum(3600/lo for _,_,lo,_ in rows)
    factor=allocation(rows)
    target=sum(3600/min(hi,lo*factor) for _,_,lo,hi in rows)
    capacity=3600/PAGE_GAP_SECONDS
    return {"active_authors":len(rows),"requested_polls_per_hour":round(requested,2),
            "target_polls_per_hour":round(target,2),"minimum_polls_per_hour":round(minimum,2),
            "regular_budget_per_hour":int(REGULAR_BUDGET),"page_budget_per_hour":int(capacity),
            "capacity_shortfall":minimum>capacity,"target_exceeds_budget":target>REGULAR_BUDGET}
