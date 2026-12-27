"""X coverage health and bounded timeline request statistics."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from statistics import median


def routine_error(code: str | None) -> bool:
    return bool(code and (code in {"http_404","http_408","network_dns","network_connection",
                                   "network_timeout","network_io"} or code.startswith("http_5")))


def coverage(authors: list[dict], now: datetime, *, enabled: bool, scheduler_error: bool,
             rate_limited: bool) -> dict:
    """Measure live silence separately from historical page throughput."""
    active=[a for a in authors if enabled and a["enabled"] and not a.get("protected")]
    latest=max((a["timeline_success"] for a in active if a["timeline_success"]),default=None)
    live=[a for a in active if a.get("live_status")!="initial_backfill"]
    checked=max((a["live_checked_at"] for a in live if a.get("live_checked_at")),default=None)
    since=checked or min((a["monitoring_started_at"] for a in live),default=None)
    silent=(now-datetime.fromisoformat(since)).total_seconds() if since else 0
    typical=median(a["interval_seconds"] for a in live) if live else 0
    late=persistent=stuck=retrying=0
    blocked=None
    unresolved=False
    for a in active:
        code=a["error_code"]
        pending=a["pending_batch"]
        phase=(a["last_poll_error"] or {}).get("phase")
        retry=not pending and phase!="admission" and routine_error(code)
        a["provider_retry"]=retry
        retrying+=int(retry)
        if code=="credential_required":
            blocked="credentials"
        elif pending and code and a["intake_failures"]>=3:
            blocked=blocked or "intake"
        elif code and not retry and code!="rate_limited":
            unresolved=True
        # The configured coverage target already includes the normal wait.
        # Allow one more actual polling interval for retries, including for
        # adaptive accounts whose allocated interval differs from the target.
        interval=a["interval_seconds"]
        overdue=a["overdue_seconds"]
        late+=int(overdue>0)
        a["persistent_overdue"]=overdue>=interval
        persistent+=int(a["persistent_overdue"])
        # A short-interval outlier must not set the silence threshold for
        # the whole watch list. An open window remains owed during a retry.
        if (overdue>=2*interval and silent>=2*max(interval,typical)
                and (a["window_end"] or datetime.fromisoformat(a["due_at"])<=now)):
            stuck+=1
    if scheduler_error:
        blocked="scheduler"
    if not active:
        state="paused"
    elif blocked:
        state="blocked"
    elif live and stuck*5>=len(live):
        state="stalled"
    elif live and persistent*5>=len(live):
        state="degraded"
    elif rate_limited or late or unresolved:
        state="recovering"
    else:
        state="healthy"
    return {"state":state,"blocked_by":blocked,"on_schedule":len(live)-late,
            **{key:sum(a.get("freshness",{}).get("status")==key for a in live)
               for key in ("suspected","behind","recovered")},
            "initial_backfills":len(active)-len(live),"live_checked_at":checked,
            "active":len(active),"persistent_overdue":persistent,"retrying":retrying,
            "last_success":latest}


# Current hour plus 23 preceding hours, compared with the preceding seven
# days. Store only four counters per hour, independently of error log pruning.
RECENT_HOURS=24
HISTORY_HOURS=7*24


def record_efficiency(accounting: dict, now: datetime, **values: int) -> None:
    """Short-lived additive counters, independent of older reliability history."""
    hour=int(now.timestamp()//3600)
    bins=accounting.setdefault("timeline_efficiency",{})
    for key in list(bins):
        if not hour-RECENT_HOURS<int(key)<=hour:
            del bins[key]
    counts=bins.setdefault(str(hour),{})
    for name,value in values.items():
        counts[name]=counts.get(name,0)+value


def record_request(accounting: dict, now: datetime, code: str | None, *, continuation: bool|None=None) -> None:
    hour=int(now.timestamp()//3600)
    bins=accounting.setdefault("timeline_requests",{})
    for key in list(bins):
        if not hour-RECENT_HOURS-HISTORY_HOURS<int(key)<=hour:
            del bins[key]
    counts=bins.setdefault(str(hour),[0,0,0,0])
    counts[{None:0,"http_404":1,"http_500":2}.get(code,3)]+=1
    if continuation is not None:
        kind="continuation" if continuation else "first"
        record_efficiency(accounting,now,**{kind:1,kind+"_failed":int(code is not None)})


def reliability(accounting: dict, now: datetime) -> dict:
    hour=int(now.timestamp()//3600)
    recent=[0]*4
    previous=[0]*4
    days=0
    for key,counts in accounting.get("timeline_requests",{}).items():
        age=hour-int(key)
        if 0<=age<RECENT_HOURS+HISTORY_HOURS:
            totals=recent if age<RECENT_HOURS else previous
            days=max(days,age//24)
            for index,value in enumerate(counts):
                totals[index]+=value
    current,baseline=sum(recent),sum(previous)
    trend="learning"
    if current>=30 and baseline>=100:
        # Compare percentage points without rounding at either boundary.
        drop=100*(previous[0]*current-recent[0]*baseline)
        trend="outage" if drop>=40*baseline*current else "elevated" if drop>=15*baseline*current else "normal"
    efficiency=Counter()
    for key,counts in accounting.get("timeline_efficiency",{}).items():
        if 0<=hour-int(key)<RECENT_HOURS:
            efficiency.update(counts)
    return {"requests":current,"ok":recent[0],"http_404":recent[1],"http_500":recent[2],
            **({"efficiency":dict(efficiency),"baseline_days":days} if efficiency else {}),
            "other":recent[3],"baseline_requests":baseline,"baseline_ok":previous[0],"trend":trend}
