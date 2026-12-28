"""Live X publication evidence, independent of scheduler deadlines and saves."""
from datetime import datetime, timedelta, timezone
from math import ceil
from collections.abc import Iterable

from .watch_schedule import stamp


MAX_SAMPLE=256


def add_history(model: dict, times: Iterable[int]) -> None:
    """Historical publications inform the gap distribution, never the live head."""
    history=sorted(set(model.get("history",())).union(times))
    if history:
        model["sample_start"]=min(model.get("sample_start",history[0]),history[0])
        model["history"]=history[-MAX_SAMPLE:]


def _cadence(model: dict) -> tuple[int,int,int,dict]:
    live=model.get("dates",[])
    history=model.get("history",[])
    dates=sorted(set(live).union(history))[-MAX_SAMPLE:]
    # Remember the observed span even if one prolific day fills the entire buffer.
    span=dates[-1]-min(dates[0],model.get("sample_start",dates[0])) if dates else 0
    # Do not treat a hole between an old archive and the live head as silence.
    gaps=sorted(b-a for a,b in zip(dates,dates[1:])
                if not (history and live and a==history[-1] and b==live[0]))
    limits={}
    if len(gaps)>=20 and span>=86400:
        limits={f"p{p}_seconds":gaps[ceil(p*len(gaps)/100)-1] for p in (50,95,99)}
    return len(dates),len(gaps),span,limits


def _head(state):
    dates=state.get("freshness",{}).get("dates")
    published=state.get("discovery",{}).get("latest_published_at")
    known=int(datetime.fromisoformat(published).timestamp()) if published else None
    return max(dates[-1],known or 0) if dates else known


def profile_total(model):
    if "profile_count" in model:
        return model["profile_count"]+model.get("profile_delta",0)
    return None


def upgrade_recovery(model):
    """Restore unresolved checks from earlier versions without inventing post IDs."""
    # The old flag was set even for a productive check. Only a quiet result
    # counts as the first unsuccessful verification of an existing episode.
    if model.pop("checked_episode",False) and model.get("quiet") and model.get("verified_at"):
        model["quiet_checks"]=1
        model["suspect_since"]=min(model.get("suspect_since",model["verified_at"]),model["verified_at"])
        model.setdefault("reason","unchanged")
        model["verified_count"]=profile_total(model)

    # Old versions dropped the failure reason and quiet-check counter on a
    # stale HTTP 200. Only automatic quiet episodes stored verified_count.
    if (model.get("quiet") and model.get("verified_at") and "verified_count" in model
            and model.get("unchanged") and not model.get("suspect_since")):
        model.update(suspect_since=model["verified_at"],reason="failed_head",
                     quiet_checks=1,fx_recovery="unconfirmed")
    if model.get("suspect_since") and (model.get("reason")=="failed_head" or model.get("quiet_checks")):
        model.setdefault("fx_recovery","failed" if model.get("reason")=="failed_head" else "unconfirmed")


def _recovery(model,window,page,previous,advanced,now):
    """Only a fresh FxTwitter first page can end an active recovery."""
    if window["pages"] or (page.live_page or {}).get("request_cursor_id"):
        return False
    checking=window.get("spot_check")
    if checking and model.get("suspect_since"):
        model.setdefault("fx_recovery","unconfirmed")
    if not model.get("fx_recovery"):
        return False
    latest=max(page.eligible_times,default=None)
    ids=page.eligible_head_ids
    if page.listing_backend=="twexapi":
        # A deleted post may never appear on FxTwitter. Keep discovery
        # monotonic and separately corroborate the currently visible head.
        candidate=model.pop("older_twex_head",None)
        if latest is None or not ids:
            return False
        if previous is None or latest>=previous:
            model["twex_head"]={"at":latest,"ids":list(ids)}
        elif checking:
            head={"at":latest,"ids":sorted(ids),"previous":previous}
            if candidate and candidate["head"]==head:
                if now.timestamp()-candidate["first"]>=3600:
                    candidate["confirmed"]=True
            else:
                candidate={"head":head,"first":now.timestamp()}
            model["older_twex_head"]=candidate
        return False
    if checking or page.listing_backend!="fxtwitter":
        return False
    proof=model.get("twex_head")
    matched=(proof and latest==proof["at"] and latest==previous and set(proof["ids"]).issubset(ids))
    candidate=model.get("older_twex_head")
    if candidate and candidate.get("confirmed") and latest is not None and ids:
        matched=matched or candidate["head"]=={"at":latest,"ids":sorted(ids),"previous":previous}
    if not advanced and not matched:
        model["fx_recovery"]="empty" if latest is None else "stale"
        return False
    model.pop("fx_recovery")
    model.pop("twex_head",None)
    model.pop("older_twex_head",None)
    return True


def observe(state, window, page, profile_count, now, *, late):
    """Commit a validated live page with its ready batch. Never sample archive work."""
    model=state.setdefault("freshness",{})
    upgrade_recovery(model)
    dates=model.get("dates",[])
    previous=_head(state)
    dates=sorted(set(dates).union(page.eligible_times))
    if dates:
        model["sample_start"]=min(model.get("sample_start",dates[0]),dates[0])
    model["dates"]=dates[-MAX_SAMPLE:]
    advanced=bool(dates and (previous is None or dates[-1]>previous))
    checking=window.get("spot_check")
    recovered=_recovery(model,window,page,previous,advanced,now)
    if advanced or recovered or (checking and late):
        if not model.get("fx_recovery"):
            model.pop("suspect_since",None)
            model.pop("reason",None)
        for key in ("quiet_checks","verified_count","profile_rise","profile_delta","quiet","empty","unchanged"):
            model.pop(key,None)
        if profile_count is not None:
            model["profile_count"]=profile_count
    if profile_count is not None:
        base=model.setdefault("profile_count",profile_count)
        model["profile_delta"]=max(0,profile_count-base)
        if profile_count<base:
            model["profile_count"]=profile_count
        if model.get("quiet_checks"):
            if model.get("verified_count") is None:
                model["verified_count"]=profile_count
            elif profile_count>model["verified_count"]:
                model["profile_rise"]=True
    if window["pages"]:
        return
    # IDs, unlike revisions, survive edits and provider-specific normalization.
    ids=[item.provider_item_id for item in page.items]
    model["recent_ids"]=list(dict.fromkeys([*ids,*model.get("recent_ids",[])]))[:128]
    empty=not page.scanned and not page.filtered_page
    if empty and state.get("last_timeline_backend")=="twitter":
        model.setdefault("empty_since",window["begin"])
    elif page.eligible_times and not page.live_page.get("sample_limited"):
        model.pop("empty_since",None)
    if checking:
        model.update(verified_at=stamp(now),missed=late,quiet=not late and not advanced,
                     inconclusive=not page.eligible_times)
        if model["quiet"] and model.get("suspect_since"):
            model["quiet_checks"]=min(3,model.get("quiet_checks",0)+1)
            model["verified_count"]=profile_total(model)
            model.pop("profile_rise",None)
        return
    if advanced or recovered or model.get("fx_recovery"):
        return
    model["unchanged"]=model.get("unchanged",0)+1
    model["empty"]=model.get("empty",0)+1 if empty else 0
    head=_head(state)
    age=max(0,int(now.timestamp())-head) if head is not None else None
    _,_,_,limits=_cadence(model)
    reason=None
    if model["empty"]>=2 and (dates or state.get("discovery",{}).get("latest_published_at")):
        reason="empty"
    elif age and limits and age>max(4*3600,limits["p99_seconds"]):
        reason="silence"
    elif model.get("profile_delta") and model["unchanged"]>=2 and (age is None or age>=4*3600):
        reason="profile"
    if reason:
        model.setdefault("suspect_since",stamp(now))
        model["reason"]=reason
    elif not model.get("quiet_checks"):
        model.pop("suspect_since",None)
        model.pop("reason",None)


def observe_catchup(state,page,late):
    """Older pages contribute dates and late posts, never a new head check."""
    model=state.setdefault("freshness",{})
    model["dates"]=sorted(set(model.get("dates",())).union(page.eligible_times))[-MAX_SAMPLE:]
    model["missed"]=model.get("missed",0)+late


def fail_catchup(state,now,rejected):
    tail=state["verification_tail"]
    # A rejected position is not evidence of coverage. Keep the gap and
    # token for an explicit retry rather than buying the head again.
    tail.update(blocked=bool(rejected or tail.get("failed")),failed=True,paused_at=stamp(now))


def upgrade_tail(state):
    """Split an old paid continuation from its previously shared live floor."""
    tail=state.get("verification_tail")
    if not tail or "gap_begin" in tail:
        return False
    tail["gap_begin"]=tail["begin"]
    tail["live_due_at"]=state["due_at"]
    state["last_completed_end"]=max(state.get("last_completed_end") or "",tail["end"])
    # The old free retry path can otherwise push the next head scan back
    # behind the just-verified interval.
    state.get("freshness",{}).pop("empty_since",None)
    return True


def gap_end(tail):
    reached=tail.get("reached_at")
    if reached and datetime.fromisoformat(reached)>datetime.fromisoformat(tail["gap_begin"]):
        return min(tail["end"],stamp(datetime.fromisoformat(reached)))
    return tail["end"]


def at_limit(tail,limit):
    return limit>0 and tail["used"]>=limit


def available(state, pending, *, retry_head=False):
    window=state["counts"]["window"] or {}
    retry=retry_head and window.get("failed_head") and not window["pages"] and state.get("error_code")
    return bool(state.get("last_completed_end") and not (pending or state.get("protected")
        or (state.get("window_begin") and not retry) or state.get("verify_due") or state.get("history_retry")
        or state.get("fallback_pending")))


def catchup_at(tail,delay,limit):
    """Automatic batches wait at least one verification interval at the limit."""
    if limit<0 or tail.get("blocked") or not (delay or tail.get("manual")):
        return None
    if tail.get("failed") or at_limit(tail,limit):
        if not delay:
            return None
        return stamp(datetime.fromisoformat(tail.get("paused_at") or tail["at"])+timedelta(hours=delay))
    return tail["at"]


def settle_verification(state,window,plan,now,limit):
    """Advance a private paid position only after the associated intake settles."""
    page=plan.get("live_page",{})
    prior=state.get("verification_tail")
    state.pop("freshness_catchup",None)
    if prior:
        window["live_due_at"]=prior.get("live_due_at")
        if not page.get("returned") and (page.get("has_more") or page.get("next_cursor_id") or page.get("sample_limited")):
            fail_catchup(state,now,True)
            page["decision"]="catchup_stalled"
            return
        state.pop("verification_tail")
    if not page.get("sample_limited"):
        return
    # The verification sample looks farther back than the gap we need
    # to close. It may already span the previous head and its overlap.
    start=prior["gap_begin"] if prior else window.get("gap_begin",window.get("catchup_start",window["begin"]))
    if (limit>=0 and page.get("oldest_eligible")
            and datetime.fromisoformat(page["oldest_eligible"])<=datetime.fromisoformat(start)):
        page.pop("sample_limited")
        page["decision"]="crossed_window"
        return
    if not window.get("catchup") and not plan["items"]:
        window["sample_limited"]=True
        return
    cursor=plan["cursor"]
    if limit<0 or not cursor.get("cursor") or not page.get("returned"):
        # No continuation budget, including upgraded one-page samples.
        # Ordinary live polling and future verifications remain eligible.
        window["sample_limited"]=True
        state["freshness_catchup"]=window.get("catchup_start",window["begin"])
        return
    used=window.get("catchup_used",0)
    reached=page.get("oldest_eligible") or page.get("oldest")
    if prior and prior.get("reached_at"):
        reached=min(prior["reached_at"],reached or prior["reached_at"],key=datetime.fromisoformat)
    # This settlement advances the live head and records its exact exception
    # together. The private cursor always uses the original fixed query bounds.
    state.get("freshness",{}).pop("empty_since",None)
    tail=state["verification_tail"]={
        "cursor":cursor,"begin":window.get("catchup_start",window["begin"]),"end":window["end"],
        "at":stamp(now),"used":used,"manual":window.get("manual_check",False),
        "gap_begin":start,"reached_at":reached,
        "recent_pages":(prior or {}).get("recent_pages",[])[-31:]+[plan["page_signature"]]}
    if at_limit(tail,limit):
        tail["paused_at"]=tail["at"]
    page["decision"]="catchup_limit" if at_limit(tail,limit) else "catchup"


def catchup_info(state,config,account):
    limit=config.catchup_limit(account)
    info={"catchup_pages":limit}
    if tail:=state.get("verification_tail"):
        next_at=catchup_at(tail,config.verification_delay(account),limit)
        info["catchup"]={"used":tail["used"],"pages":tail["cursor"]["pages"],
            "begin":tail["begin"],"end":tail["end"],"reached_at":tail.get("reached_at"),
            "gap_begin":tail["gap_begin"],"gap_end":gap_end(tail),"blocked":bool(tail.get("blocked")),
            "paused":bool(tail.get("failed") or at_limit(tail,limit)),"failed":bool(tail.get("failed")),
            "next_at":next_at}
    return info


def check_at(state, delay: int, maximum: int = 168):
    model=state.get("freshness",{})
    upgrade_recovery(model)
    since=model.get("suspect_since")
    if not since or not delay:
        return None
    # Profile growth is a hint, not permission to bypass the configured minimum.
    step=0 if model.get("profile_rise") else model.get("quiet_checks",0)
    hours=min(maximum,delay*2**step)
    start=max(since,model.get("attempted_at",""),model.get("verified_at",""),state.get("routing",{}).get("check_start",""))
    return stamp(datetime.fromisoformat(start)+timedelta(hours=hours))


def describe(state, now):
    model=state.get("freshness",{})
    upgrade_recovery(model)
    head=_head(state)
    age=max(0,int(now.timestamp())-head) if head is not None else None
    count,intervals,span,limits=_cadence(model)
    status="learning" if not limits else "waiting" if head is None else "normal"
    if limits and age is not None and age>max(4*3600,limits["p95_seconds"]):
        status="quiet"
    recent=model.get("verified_at") and now-datetime.fromisoformat(model["verified_at"])<timedelta(days=1)
    if model.get("quiet") and recent:
        status="inconclusive" if model.get("inconclusive") else "verified"
    if model.get("suspect_since") and not recent:
        status="suspected"
    if model.get("missed") and recent:
        status="recovered"
    if state.get("freshness_catchup") or state.get("verification_tail"):
        status="behind"
    if state.get("protected"):
        status="protected"
    return dict(status=status,samples=count,intervals=intervals,span_seconds=span,age_seconds=age,
                latest_at=stamp(datetime.fromtimestamp(head,timezone.utc)) if head is not None else None,
                **limits,**{key:model[key] for key in ("fx_recovery","reason","suspect_since","profile_delta","verified_at","empty_since",
                    "attempted_at","missed","inconclusive") if key in model})
