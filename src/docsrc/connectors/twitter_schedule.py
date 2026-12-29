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
from math import ceil

from docsrc.acquisition.tweet_timeline import canonical_author
from docsrc.acquisition.twex import PREFIX as TWEX_PREFIX
from docsrc.core.models import fingerprint
from . import rate_limits, twitter_freshness
from .base import ScheduleDefinition
from .twitter import (TwitterAccount,TwitterSettings,DEFAULT_PAGE_GAP_SECONDS,
                      DEFAULT_BACKOFF_INITIAL_SECONDS,DEFAULT_BACKOFF_MAX_SECONDS,POLL_TIERS,PollTier)

TIMELINE_OVERLAP=timedelta(minutes=10)
from .watch_schedule import (
    RUNTIME_FIELDS, stamp, effective_initial, initial_floor, interval, new_state,
    initial_states, states, schedule_due, choose, priority, update_configuration,
    activity_start, update_rate, interval_bounds,
)


MAX_RETRY_AFTER_SECONDS = 7 * 86400


@dataclass(frozen=True)
class ProviderPacing:
    page_gap_seconds: float
    backoff_initial_seconds: int
    backoff_max_seconds: int

    @property
    def page_budget(self) -> float:
        return 3600/self.page_gap_seconds

    @property
    def regular_budget(self) -> float:
        # Reserve one fifth of the local capacity for continuation/backfill.
        return self.page_budget*0.8


def _gaps(state):
    if not state.get("verify_since"):
        return []
    return [(state["verify_since"],state["verify_until"]),
            *(tuple(pair) for pair in state.get("verify_remaining",[]))]


def _store_gaps(state,gaps,limit):
    split=state.get("verify_split")
    if split and not (gaps and gaps[0][0]<split<gaps[0][1]):
        state.pop("verify_split",None)
    state.pop("verify_remaining",None)
    if not gaps:
        for field in ("verify_since","verify_until","verify_open","verify_due"):
            state.pop(field,None)
        return
    state["verify_since"],state["verify_until"]=gaps[0]
    if len(gaps)>1:
        # Coalesce excess boundaries conservatively rather than lose a gap.
        if len(gaps)>limit+1:
            gaps=gaps[:limit]+[(gaps[limit][0],gaps[-1][1])]
        state["verify_remaining"]=gaps[1:]


def recovered_range(state,begin,end,limit):
    """Subtract verified time only. A middle repair leaves two separate gaps."""
    gaps=_gaps(state)
    remaining=[]
    for a,b in gaps:
        if b<=begin or end<=a:
            remaining.append((a,b))
            continue
        if a<begin:
            remaining.append((a,begin))
        if b>end:
            remaining.append((end,b))
    if remaining!=gaps:
        _store_gaps(state,remaining,limit)


def _queue_history(state,begin,end,limit,cursor=None,reached=None):
    """Return historical dates to ordinary paging, leaving live gaps intact."""
    if begin>=end:
        return
    state["history_retry"]={"begin":begin,"end":end,"pages":0,"cursor":cursor,"counts":{}}
    if cursor and reached and begin<=reached<end:
        state["history_retry"]["reached_at"]=reached
    recovered_range(state,begin,end,limit)


def split_legacy_history(state,limit,*,pending=False):
    """Old terminal FX scans could send the entire initial lookback to search."""
    if (not state.get("last_completed_end") or not state.get("verify_since")
            or state.get("backfill_end") or state.get("history_retry")):
        return
    window=state["counts"]["window"] or {}
    cutoff=state["created_at"]
    if window.get("initial_backfill") and not state.get("window_begin"):
        cutoff=window["end"]
    if state["verify_since"]>=cutoff:
        return
    cursor=json.loads(state["cursor"]) if state.get("cursor") else None
    if not cursor or stamp(datetime.fromisoformat(cursor["floor"]))>=cutoff:
        return
    if state.get("window_begin") and window.get("reconcile"):
        if pending:
            return  # Settle the frozen page first. Never resume its search cursor.
        state.update(window_begin=None,window_end=None,
                     cursor=json.dumps(reset_cursor(cursor)))
    # Later polls overwrite the initial summary. In that case preserve
    # everything since source creation as potentially missing live data.
    state["backfill_end"]=cutoff
    boundary=state.get("history_boundary",{})
    resume=None
    if boundary.get("backend")=="twexapi" and (boundary.get("cursor") or "").startswith(TWEX_PREFIX):
        resume={**reset_cursor(cursor),"pages":1,"cursor":boundary["cursor"],"seen":[fingerprint(None)]}
    _queue_history(state,state["verify_since"],cutoff,limit,resume,boundary.get("oldest"))
    state.pop("verify_due",None)


def reset_cursor(cursor):
    cursor=cursor.copy()
    cursor.pop("empty_retry",None)
    return {**cursor,"pages":0,"cursor":None,"seen":[],"older_pages":0}


def repair_backfill(state,limit):
    """Narrow whole-window gaps while the initial scan is still paging."""
    if not state.get("verify_since") or not state.get("window_begin") or state.get("last_completed_end"):
        return
    window=state["counts"]["window"]
    if (not window or not window.get("initial_backfill") or window.get("reconcile")
            or window["begin"]!=state["window_begin"] or window["end"]!=state["window_end"]
            or state["verify_since"]<window["begin"] or state["verify_until"]>window["end"]):
        return
    reached=window.get("reached_at")
    if reached and state["verify_since"]<reached<window["end"]:
        recovered_range(state,window["begin"],reached,limit)
    elif not window["pages"]:
        # Failed discovery did not consume a page. The same frozen window retries.
        recovered_range(state,window["begin"],window["end"],limit)


def note_fallback(state,window,config,*,previous=None,continuation=False,failed=False,cursor=None):
    """Track settled FX spans newest first, preserving any intervening repairs."""
    if not (config.uses_twex(config.accounts[0]) or state.get("timeline_checked",{}).get("twexapi")
            or window.get("backend")=="mixed" or state.get("verify_since")):
        return
    if config.adaptive(config.accounts[0]) and not window.get("initial_backfill"):
        return  # Best effort. Routine FX polls do not trigger paid gap searches.
    begin,end=window["begin"],window["end"]
    if window.get("initial_backfill"):
        if failed:
            return
        # FX starts over at the head on failover. Save the original
        # provider cursor privately before any FX cursor replaces it.
        if cursor and (cursor.get("cursor") or "").startswith(TWEX_PREFIX):
            state.setdefault("twex_resume",{"cursor":cursor,"reached_at":previous})
        if not continuation:
            resume=state.pop("twex_resume",{})
            _queue_history(state,begin,end,config.recovery_history_limit,resume.get("cursor"),resume.get("reached_at"))
            return
        begin=window.get("reached_at",end)
        end=previous or end
    elif state.get("backfill_end"):
        begin=max(begin,state["backfill_end"])
    if begin>=end:
        return
    merged=[]
    for a,b in sorted([*_gaps(state),(begin,end)]):
        if merged and a<=merged[-1][1]:
            merged[-1]=(merged[-1][0],max(b,merged[-1][1]))
        else:
            merged.append((a,b))
    _store_gaps(state,merged,config.recovery_history_limit)


def settle_history_page(state,window,plan,continuation,next_due):
    """Park a provider-specific continuation outside the live checkpoint."""
    retry=state["history_retry"]
    if continuation:
        retry.update(cursor=plan["cursor"],pages=window["pages"],counts=window["counts"],
                     reached_at=window.get("reached_at"))
        if retry["live_due"]<=next_due:
            retry.pop("live_due")
    else:
        state.pop("history_retry")
        # The profile may stop before the requested floor. Show the unconfirmed
        # dates for manual recovery without buying a dated search.
        oldest=window.get("reached_at",window["end"])
        if not plan["backfill_page"]["has_older"] and oldest>window["begin"]:
            state["history_shortfall"]={"begin":window["begin"],"end":oldest}
    return reset_cursor(plan["cursor"])


def complete_scan(state,window):
    """Coverage is committed only after the final page's intake settles."""
    backend=window.get("backend")
    if window.get("initial_backfill"):
        state["backfill_end"]=window["end"]
        state.pop("twex_resume",None)
    if backend in ("twitter","twexapi"):
        checked=state.setdefault("timeline_checked",{})
        checked[backend]=max(window["end"],checked.get(backend,""))
    if window.get("reconcile"):
        state.pop("verify_split",None)
        state.pop("verify_due",None)
        if window["end"]<state["verify_until"]:
            state["verify_since"]=window["end"]
        elif rest:=state.get("verify_remaining"):
            state["verify_since"],state["verify_until"]=rest.pop(0)
            if not rest:
                state.pop("verify_remaining")
        else:
            state.pop("verify_since")
            state.pop("verify_until")
    elif state.get("verify_since"):
        # A fresh successful profile pass already covered the new end.
        # Do not extend the paid search through that pass.
        if backend=="twexapi":
            state.pop("verify_open",None)
        state["verify_due"]=backend=="twexapi"


def project_route(definition,config,account,state,now,*,live_only=False):
    """Make scheduler selection and transport use the same per-author decision."""
    twitter_freshness.upgrade_tail(state)
    adaptive=config.adaptive(account)
    routing=state.setdefault("routing",{})
    routing.pop("check_at",None)
    state.pop("freshness_due",None)
    state.pop("catchup_due",None)
    delay=config.verification_delay(account)
    if tail:=state.get("verification_tail"):
        due=twitter_freshness.catchup_at(tail,delay,config.catchup_limit(account))
        if due and twitter_freshness.available(state,False,retry_head=True):
            routing["check_at"]=due
            # Give the head its own deadline even during a whole-gap run.
            # A failed first page may yield to paid recovery on its next turn.
            head_due=tail.get("live_due_at")
            if not live_only and due<=stamp(now) and (not head_due or head_due>stamp(now) or state.get("error_code")):
                state["catchup_due"]=True
    elif (due:=twitter_freshness.check_at(state,delay,config.verification_limit(account))) and twitter_freshness.available(state,False,retry_head=not adaptive):
        routing["check_at"]=due
        # A free retry after Adaptive's author cooldown goes first. A stale
        # cooldown from a former route cannot suppress FxTwitter-only checks.
        if due<=stamp(now) and not (adaptive and routing.get("until")):
            state["freshness_due"]=True
    if not adaptive:
        state.pop("adaptive_paid",None)
        return
    window=state["counts"]["window"] or {}
    initial=not state.get("last_completed_end") and not state.get("shared_head") and effective_initial(definition,account)[0]=="backfill"
    if state.get("window_begin"):
        initial=window.get("initial_backfill") or window.get("reconcile")
    state["adaptive_paid"]=bool(initial or routing.get("until","")>stamp(now)
        or state.get("freshness_due") or state.get("catchup_due")
        or (state.get("history_retry") and not state["history_retry"].get("blocked"))
        or state.get("verify_due"))


def adaptive_failure(state,now):
    route=state.setdefault("routing",{})
    route["failures"]=min(4,route.get("failures",0)+1)
    delay=(15,60,360,1440)[route["failures"]-1]
    route["until"]=stamp(now+timedelta(minutes=delay))
    route["fallbacks"]=route.get("fallbacks",0)+1


def adaptive_success(state,window,now):
    route=state.setdefault("routing",{})
    if window.get("backend")=="twexapi":
        route["check_start"]=stamp(now)
        if window.get("spot_check"):
            route["checks"]=route.get("checks",0)+1
            route["missed"]=route.get("missed",0)+window.get("late_discoveries",0)
    elif window.get("backend")=="twitter" and not window.get("initial_backfill") and not state.get("adaptive_paid"):
        route.pop("until",None)
        route["failures"]=0


def resume_paid_backfill(state):
    """Restore a displaced paid continuation only when claiming its next page."""
    saved=state.pop("twex_resume")["cursor"]
    current=json.loads(state["cursor"]) if state.get("cursor") else None
    token=(current or {}).get("cursor")
    if token and token.startswith(TWEX_PREFIX):
        # A previous version may already have paged past this checkpoint.
        if (token==saved["cursor"] or fingerprint(saved["cursor"]) in current["seen"]
                or current["pages"]>saved["pages"]):
            return
    elif token:
        state.setdefault("backfill_positions",{})["twitter"]={
            "cursor":token,"oldest":state["counts"]["window"].get("reached_at")}
    state["cursor"]=json.dumps(saved,separators=(",",":"))


def live_provider(config,account,state):
    if state.get("fallback_pending"):
        return "twitter"
    cursor=(json.loads(state["cursor"]) or {}).get("cursor") if state.get("cursor") else None
    if not cursor and (state.get("catchup_due") or state.get("freshness_due") and config.verification_delay(account)):
        return "twexapi"
    if config.uses_twex(account) and state.get("twex_resume") and state.get("window_begin"):
        return "twexapi"
    if config.adaptive(account) and not cursor and not state.get("adaptive_paid"):
        return "twitter"
    if config.uses_twex(account) and (not cursor or cursor.startswith(TWEX_PREFIX)):
        return "twexapi"
    return "twitter"


def provider_pacing(db,provider="twitter") -> ProviderPacing:
    """Use the strictest configured limits across local X connectors.

    Paused connectors may be polled manually; their limits also participate.
    Fenced/importing collections cannot execute provider requests here.
    """
    if provider=="twexapi":
        return ProviderPacing(rate_limits.configuration(db,provider)["interval_seconds"],DEFAULT_BACKOFF_INITIAL_SECONDS,DEFAULT_BACKOFF_MAX_SECONDS)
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


def health_key(provider):
    return "twex_health" if provider=="twexapi" else "provider_health"


def provider_health(db,provider="twitter") -> dict:
    """Latest shared provider outcome, persisted with its originating poll."""
    key=health_key(provider)
    row=db.execute(f"""SELECT json_extract(r.counts,'$.{key}') AS health
        FROM connector_runtime r JOIN connector_instances i ON i.id=r.instance_id
        WHERE json_extract(i.definition,'$.kind')='twitter'
        AND json_type(r.counts,'$.{key}')='object'
        AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)
        ORDER BY json_extract(r.counts,'$.{key}.at') DESC,
                 json_extract(r.counts,'$.{key}.sequence') DESC LIMIT 1""").fetchone()
    return json.loads(row["health"]) if row else {"failures":0,"until":None,"sequence":0}


def discovery_outcome(db,now: datetime,success: bool,author: str,provider="twitter") -> dict:
    health=provider_health(db,provider)
    pacing=provider_pacing(db,provider)
    # Keep the shared gate independent of one broken account, even when the
    # same handle is watched in more than one collection. Old observations
    # cannot corroborate a fresh outage after a long idle period.
    key=fingerprint(canonical_author(author))
    failures=0
    if not success:
        failures=1
        if (health.get("last_source") and health["last_source"]!=key
                and now-datetime.fromisoformat(health["at"])<=timedelta(seconds=max(600,2*pacing.backoff_max_seconds))):
            failures=min(16,health["failures"]+1)
    delay=min(pacing.backoff_max_seconds,pacing.backoff_initial_seconds*2**(failures-2)) if failures>=2 else 0
    return {"at":stamp(now),"sequence":health["sequence"]+1,"failures":failures,"last_source":None if success else key,
            "until":stamp(now+timedelta(seconds=delay)) if delay else None}


def provider_backoff(db,now: datetime,provider="twitter") -> str|None:
    until=provider_health(db,provider)["until"]
    return until if until and until>stamp(now) else None


def provider_timing(db,now: datetime,provider: str="twitter") -> tuple[str,str|None]:
    """Return the next allowed discovery time and any active rate-limit cooldown."""
    current=stamp(now)
    rate=rate_limits.limits(db,provider,now)
    result=rate["next_at"]
    pause=rate["pause_until"]
    if provider=="twexapi":
        last=db.execute("""SELECT max(json_extract(counts,'$.twex_request_at')) FROM connector_runtime""").fetchone()[0]
        gate=stamp(datetime.fromisoformat(last)+timedelta(seconds=rate["interval_seconds"])) if last else current
        return max(result,gate,pause or current,provider_backoff(db,now,provider) or current),pause
    gap=provider_pacing(db).page_gap_seconds
    for row in db.execute("""SELECT r.counts FROM connector_runtime r
        JOIN connector_instances i ON i.id=r.instance_id WHERE json_extract(i.definition,'$.kind')='twitter'"""):
        root=json.loads(row["counts"])
        for value in (root.get("provider_next_at"),root.get("provider_pause_until")):
            if value:
                result=max(result,value)
        until=root.get("provider_pause_until")
        if until and until>current:
            pause=max(pause or until,until)
        # Reapply a changed gap to the last real request. Claiming a
        # retained page for local admission must not consume another slot.
        if root.get("provider_request_at"):
            result=max(result,stamp(datetime.fromisoformat(root["provider_request_at"])+timedelta(seconds=gap)))
    backoff=provider_backoff(db,now)
    return max(result,backoff or current),pause


def note_request(db, instance_id: str, now: datetime, *, live: bool=False, provider: str="twitter",
                 lookup: bool=False) -> None:
    """Persist a shared provider pacing reservation in the caller's transaction."""
    row=db.execute("SELECT counts FROM connector_runtime WHERE instance_id=?",(instance_id,)).fetchone()
    root=json.loads(row["counts"])
    if provider=="twexapi":
        root["twex_request_at"]=stamp(now)
    elif not lookup:
        root["provider_request_at"]=stamp(now)
        root["provider_next_at"]=stamp(now+timedelta(seconds=provider_pacing(db).page_gap_seconds))
    if live:
        window=root["window"]
        member=root["author_schedule"][root["selected_author"]]["counts"]["window"]
        member["request_attempts"]=window["request_attempts"]=window.get("request_attempts",0)+1
        # Only Fx profile pages spend a profile slot. Every Twex request
        # spends a Twex slot, including lookups that fall back from Fx.
        slots=window.setdefault("backend_slots",{})
        if provider=="twexapi" or not lookup:
            slots[provider]=slots.get(provider,0)+1
        member["backend_slots"]=slots
    db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
               (json.dumps(root,sort_keys=True,separators=(",",":")),instance_id))


def provider_gate(db,now: datetime) -> str:
    return provider_timing(db,now)[0]


def learn_demand(state, window, seconds):
    """Estimate recurring use per polling interval, even after a long outage."""
    if not window.get("request_attempts") or not window.get("backend_slots"):
        return
    fraction=min(1, state["interval_seconds"]/max(1,seconds))
    previous=state.get("poll_cost",{})
    samples=dict(window["backend_slots"],total=window["request_attempts"],pages=window["pages"])
    cost={}
    for name,value in samples.items():
        sample=max(1,value*fraction)
        cost[name]=0.75*previous.get(name,sample)+0.25*sample
    state["poll_cost"]=cost
    state.pop("requests_per_poll",None)


@dataclass(frozen=True)
class PollDemand:
    instance_id: str
    author: str
    tier: PollTier
    desired: int
    maximum: int
    requests: float=1
    provider: str="twitter"
    total: float=1
    pages: float=1


def demand(db,override: tuple[str,str,dict]|None=None) -> list[PollDemand]:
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
            state=override[2] if override and override[:2]==(row["id"],key) else runtime[key]
            if state.get("protected"):
                continue
            desired=interval(definition,config,account,state)
            # The longer batching ceilings must never stretch a High author.
            maximum=desired if account.priority or account.poll_interval_seconds is not None else interval_bounds(config,account)[1]
            provider="twexapi" if config.uses_twex(account) else "twitter"
            cost=state.get("poll_cost",{})
            result.append(PollDemand(row["id"],key,account.tier,desired,maximum,cost.get(provider,1),
                                     provider,cost.get("total",1),cost.get("pages",1)))
    return result


def allocation(rows: list[PollDemand],regular_budget: float) -> dict[PollDemand,int]:
    plan={row:row.desired for row in rows}
    total=sum(3600*row.requests/row.desired for row in rows)
    for tier in reversed(POLL_TIERS):
        if total<=regular_budget:
            break
        group=[row for row in rows if row.tier==tier and row.maximum>row.desired]
        if not group:
            continue
        remaining=regular_budget-(total-sum(3600*row.requests/row.desired for row in group))
        upper=max(row.maximum/row.desired for row in group)
        lower=1.0
        if remaining>sum(3600*row.requests/row.maximum for row in group):
            for _ in range(24):
                mid=(lower+upper)/2
                load=sum(3600*row.requests/min(row.maximum,row.desired*mid) for row in group)
                if load>remaining:
                    lower=mid
                else:
                    upper=mid
        for row in group:
            plan[row]=min(row.maximum,ceil(row.desired*upper))
        total=sum(3600*row.requests/seconds for row,seconds in plan.items())
    return plan


def regular_budget(db,now: datetime,pacing: ProviderPacing,provider: str="twitter") -> float:
    # Leave room for an enabled archive when all adaptive monitors can fit.
    # Its requests still yield at dispatch to eligible live work.
    from .archive import quota
    active=db.execute("""SELECT 1 FROM connector_archives a JOIN connector_instances i ON i.id=a.instance_id
        WHERE a.status='running' AND i.enabled=1 AND json_extract(i.definition,'$.kind')='twitter'
        AND coalesce(json_extract(a.state,'$.quota_provider'),'twitter')=?
        AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection) LIMIT 1""",(provider,)).fetchone()
    if active:
        settings=quota(db,provider,now)
        # Fx lookup traffic shares the hourly allowance, not the much
        # smaller profile-page budget. Reserve against the correct pool.
        capacity=settings["requests_per_hour"]
        if provider!="twitter":
            capacity=min(capacity,int(pacing.page_budget))
        reserved=capacity*settings["share_percent"]//100
        if reserved:
            return min(pacing.regular_budget,capacity-reserved)
    return pacing.regular_budget


def allocated_interval(db,now: datetime,definition: ScheduleDefinition,config: TwitterSettings,
                       account: TwitterAccount,state: dict) -> int:
    key=canonical_author(account.author_url)
    provider="twexapi" if config.uses_twex(account) else "twitter"
    rows=[row for row in demand(db,(definition.id,key,state)) if row.provider==provider]
    pacing=provider_pacing(db,provider)
    plan=allocation(rows,regular_budget(db,now,pacing,provider))
    return next((seconds for row,seconds in plan.items() if (row.instance_id,row.author)==(definition.id,key)),
                interval(definition,config,account,state))


def provider_capacity(db,now: datetime) -> dict:
    rows=demand(db)
    minimum=sum(3600/row.maximum for row in rows)
    requested=sum(3600/row.desired for row in rows)
    pacing=provider_pacing(db)
    budget=capacity=0
    plan={}
    shortfall=over=False
    for provider in {row.provider for row in rows} or {"twitter"}:
        group=[row for row in rows if row.provider==provider]
        limits=pacing if provider=="twitter" else provider_pacing(db,provider)
        available=regular_budget(db,now,limits,provider)
        assigned=allocation(group,available)
        budget+=available
        capacity+=limits.page_budget
        shortfall|=sum(3600*row.requests/row.maximum for row in group)>limits.page_budget
        over|=sum(3600*row.requests/seconds for row,seconds in assigned.items())>available+1e-6
        plan.update(assigned)
    target=sum(3600/seconds for seconds in plan.values())
    requests=sum(3600*row.total/seconds for row,seconds in plan.items())
    pages=sum(3600*row.pages/seconds for row,seconds in plan.items())
    return {"active_authors":len(rows),"requested_polls_per_hour":round(requested,2),
            "target_polls_per_hour":round(target,2),"minimum_polls_per_hour":round(minimum,2),
            "target_requests_per_hour":round(requests,2),"target_pages_per_hour":round(pages,2),
            "regular_budget_per_hour":int(budget),"page_budget_per_hour":int(capacity),
            "page_gap_seconds":pacing.page_gap_seconds,"backoff_initial_seconds":pacing.backoff_initial_seconds,
            "backoff_max_seconds":pacing.backoff_max_seconds,
            "capacity_shortfall":shortfall,"target_exceeds_budget":over}
