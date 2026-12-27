"""Live X publication evidence, independent of scheduler deadlines and saves."""
from datetime import datetime, timedelta, timezone
from math import ceil

from .watch_schedule import stamp


def _cadence(dates, now):
    age=max(0,int(now.timestamp())-dates[-1]) if dates else None
    # A single burst says little about the author's normal overnight gap.
    if len(dates)<21 or dates[-1]-dates[0]<86400:
        return age,{}
    gaps=sorted(b-a for a,b in zip(dates,dates[1:]))
    return age,{f"p{p}_seconds":gaps[ceil(p*len(gaps)/100)-1] for p in (50,95,99)}


def observe(state, window, page, profile_count, now, *, late):
    """Commit a validated live page with its ready batch. Never sample archive work."""
    model=state.setdefault("freshness",{})
    dates=model.get("dates",[])
    previous=dates[-1] if dates else None
    dates=sorted(set(dates).union(page.eligible_times))[-256:]
    model["dates"]=dates
    advanced=bool(dates and dates[-1]!=previous)
    if advanced:
        for key in ("suspect_since","reason","checked_episode","profile_delta","quiet","empty","unchanged"):
            model.pop(key,None)
        if profile_count is not None:
            model["profile_count"]=profile_count
    if profile_count is not None:
        base=model.setdefault("profile_count",profile_count)
        model["profile_delta"]=max(0,profile_count-base)
        if profile_count<base:
            model["profile_count"]=profile_count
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
    if window.get("spot_check"):
        model.update(verified_at=stamp(now),missed=late,quiet=not late and not advanced,
                     inconclusive=not page.eligible_times,checked_episode=True)
        model.pop("suspect_since",None)
        model.pop("reason",None)
        return
    if advanced:
        return
    model["unchanged"]=model.get("unchanged",0)+1
    model["empty"]=model.get("empty",0)+1 if empty else 0
    age,limits=_cadence(dates,now)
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
    else:
        model.pop("suspect_since",None)
        model.pop("reason",None)


def available(state, pending):
    return bool(state.get("last_completed_end") and not (pending or state.get("protected")
        or state.get("window_begin") or state.get("verify_due") or state.get("history_retry")
        or state.get("freshness_catchup") or state.get("fallback_pending")))


def check_at(state, config):
    model=state.get("freshness",{})
    since=model.get("suspect_since")
    if not since or not config.verification_hours or model.get("checked_episode"):
        return None
    # A legacy shorter interval must never reduce the observation period.
    start=max(since,model.get("attempted_at",""),state.get("routing",{}).get("check_start",""))
    return stamp(datetime.fromisoformat(start)+timedelta(hours=max(24,config.verification_hours)))


def describe(state, now):
    model=state.get("freshness",{})
    dates=model.get("dates",[])
    age,limits=_cadence(dates,now)
    status="normal" if limits else "learning"
    if limits and age>max(4*3600,limits["p95_seconds"]):
        status="quiet"
    recent=model.get("verified_at") and now-datetime.fromisoformat(model["verified_at"])<timedelta(days=1)
    if model.get("quiet") and recent:
        status="inconclusive" if model.get("inconclusive") else "verified"
    if model.get("suspect_since") and not recent:
        status="suspected"
    if model.get("missed") and recent:
        status="recovered"
    if state.get("freshness_catchup"):
        status="behind"
    if state.get("protected"):
        status="protected"
    return dict(status=status,samples=len(dates),age_seconds=age,
                latest_at=stamp(datetime.fromtimestamp(dates[-1],timezone.utc)) if dates else None,
                **limits,**{key:model[key] for key in ("reason","suspect_since","profile_delta","verified_at","empty_since",
                    "attempted_at","missed","inconclusive") if key in model})
