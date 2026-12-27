"""Durable X coverage in publication time, independent of provider cursors."""
from datetime import datetime, timedelta

from . import twitter_freshness
from .watch_schedule import stamp


def head(state):
    return state.get("shared_head") or state.get("backfill_end") or state["created_at"]


def record(state,method,begin,end):
    """Union touching half-open windows of the same origin. Never bridge a hole."""
    if not begin or not end:
        return False
    begin,end=(stamp(datetime.fromisoformat(v)) for v in (begin,end))
    if begin>=end:
        return False
    intervals=state.setdefault("coverage_intervals",{})
    spans=intervals.get(method,[])
    if any(a<=begin and end<=b for a,b in spans):
        return False
    merged=[]
    for a,b in sorted([*spans,[begin,end]]):
        if merged and a<=merged[-1][1]:
            merged[-1][1]=max(merged[-1][1],b)
        else:
            merged.append([a,b])
    intervals[method]=merged
    return True


def _scan(state,provider,begin,end):
    # Provider evidence has its own boundaries. A later FxTwitter overlap
    # cannot erase an earlier TwexAPI check of the same dates.
    if provider=="twexapi":
        return record(state,"twex_scan",begin,end)
    if provider in ("twitter","fxtwitter"):
        return record(state,"fx_scan",begin,end)
    return False


def _live_scan(state,begin,end,backend):
    begin=max(head(state),begin,key=datetime.fromisoformat)
    record(state,"live",begin,end)
    _scan(state,backend,begin,end)


def _retained_scans(state,runs,checked):
    """Only a settled, complete chain can identify a past live window."""
    from .twitter import TwitterConnector
    chains={}
    checked=stamp(datetime.fromisoformat(checked))
    for run in reversed(runs):
        if (run.get("outcome")!="complete" or run.get("coverage") not in ("continuation","provider_window")
                or not isinstance(run.get("started_at"),str) or run["started_at"]<state["created_at"]
                or not isinstance(run.get("steps"),list)):
            continue
        steps=[s for s in run["steps"] if isinstance(s,dict)]
        if not any(s.get("phase")=="discovery" and s.get("workload")=="live" for s in steps):
            continue
        listings=[s for s in steps if s.get("phase")=="timeline" and isinstance(s.get("timeline"),dict)
                  and s.get("status")==200 and not s.get("api_status") and not s.get("invalid_response")]
        if len(listings)!=1:
            continue
        page=listings[0]["timeline"]
        provider=TwitterConnector.backend_hosts.get(listings[0].get("host"))
        begin,end=page.get("window_begin"),page.get("window_end")
        if not provider or not begin or not end or page.get("dated_search") or page.get("replayed_page"):
            continue
        try:
            begin,end=stamp(datetime.fromisoformat(begin)),stamp(datetime.fromisoformat(end))
        except (TypeError,ValueError,OverflowError):
            continue
        if end>checked:
            continue
        key=begin,end,provider
        cursor=page.get("request_cursor_id")
        if (cursor and cursor!=chains.get(key)) or (not cursor and page.get("number")!=1):
            continue
        if run["coverage"]=="provider_window":
            _live_scan(state,begin,end,provider)
        elif page.get("next_cursor_id"):
            chains[key]=page["next_cursor_id"]


def settle_window(state,window):
    if window.get("sample_limited"):
        return
    begin,end=window["begin"],window["end"]
    if window.get("initial_backfill"):
        record(state,"pagination",window.get("reached_at"),end)
        _scan(state,window.get("backend"),window.get("reached_at"),end)
    elif window.get("reconcile"):
        record(state,"verified",begin,end)
    elif window.get("spot_check"):
        tail=state.get("verification_tail")
        # The fixed query can extend days before the actual catch-up.
        begin=twitter_freshness.gap_end(tail) if tail else window.get("gap_begin",begin)
        record(state,"verified",begin,end)
    else:
        backend=window.get("backend")
        if not backend:
            trace=state.get("live_trace",{})
            pages=trace.get("pages",[])
            if (trace.get("end")==end and trace.get("begin")==begin and len(pages)==window.get("pages")
                    and pages and all(p.get("backend")==pages[0].get("backend") for p in pages)):
                backend=pages[0].get("backend")
        _live_scan(state,begin,end,backend)


def _archive_scan(state,job,reached,right):
    page=job.get("last_page") or {}
    if not reached or not page.get("returned") or page.get("dated_search"):
        return False
    provider=page.get("listing_backend")
    if not provider and type(page.get("estimated_credits")) is int:
        # Legacy raw timeline metrics always recorded zero for FxTwitter,
        # and a per-result charge for TwexAPI. Ignore the last thread host.
        provider="twexapi" if page["estimated_credits"] else "twitter"
    # A continuation with no surviving predecessor only proves its own
    # page span. Never project its provider across the whole archive.
    start=page.get("oldest_eligible") or page.get("oldest")
    first="request_cursor_id" in page and page["request_cursor_id"] is None
    end=page.get("listing_end") or (right if first else page.get("newest"))
    if not start or not end:
        return False
    return _scan(state,provider,max(reached,start,key=datetime.fromisoformat),min(end,right,key=datetime.fromisoformat))


def settle_archive(state,job):
    """Only drained pages and finished search windows are checkpoints."""
    if not job or job.get("recovery") or job.get("skipped_failed"):
        return False
    anchor=job.get("anchor") or job.get("started_at")
    if not anchor:
        return False
    right=min(anchor,head(state),key=datetime.fromisoformat)
    search=job.get("search") or {}
    if search or job.get("dated") or job.get("search_until") or job.get("searched_to"):
        cut=search.get("end") or job.get("resumed_from") or right
        # Dated search re-reads the boundary second of a timeline handoff.
        instant=datetime.fromisoformat(cut)
        if instant<datetime.fromisoformat(right):
            for value in (job.get("resumed_from"),(state.get("backfill_range") or {}).get("reached_at"),
                          job.get("oldest_at")):
                if value and instant-timedelta(seconds=1)<=datetime.fromisoformat(value)<instant:
                    cut=value
                    break
        changed=record(state,"search",job.get("searched_to"),min(cut,right,key=datetime.fromisoformat))
        # Some installations parked their original profile position before
        # the first search. An arbitrary date-only resume is insufficient.
        if job.get("has_profile_cursor") or any(p.get("oldest")==cut and (p.get("cursor") or p.get("exhausted"))
                                               for p in state.get("backfill_positions",{}).values()):
            changed=record(state,"pagination",cut,right) or changed
        return changed
    if (job.get("pending") and not job.get("target_reached")) or job.get("verify_cursor") or job.get("verification_pending"):
        return False
    reached=job.get("oldest_at")
    if job.get("target_reached"):
        reached=(job.get("options") or {}).get("begin") or reached
    changed=record(state,"pagination",reached,right)
    return _archive_scan(state,job,reached,right) or changed


def reconstruct(state,job,parked=None,account=None,runs=()):
    """Upgrade original checkpoints and earlier provider-neutral interval ledgers."""
    legacy="coverage_intervals" not in state
    state.setdefault("coverage_intervals",{})
    window=state["counts"]["window"] or {}
    for span in (state.get("backfill_range"),state.get("history_retry"),
                 window if window.get("initial_backfill") else None):
        if span:
            record(state,"pagination",span.get("reached_at"),span.get("end"))
    boundary=state.get("history_boundary") or {}
    upper=state.get("backfill_end") or state.get("shared_head")
    record(state,"pagination",boundary.get("oldest"),upper)
    _scan(state,boundary.get("backend"),boundary.get("oldest"),upper)
    for position in state.get("backfill_positions",{}).values():
        if position.get("cursor") or position.get("exhausted"):
            record(state,"pagination",position.get("oldest"),upper)
    if window.get("initial_backfill"):
        _scan(state,window.get("backend"),window.get("reached_at"),window.get("end"))
    checked=state.get("last_completed_end")
    if checked:
        # Older schedulers kept one rolling watermark. Distinguish this
        # inference from the last window whose exact bounds are still known.
        if legacy:
            record(state,"inferred",head(state),checked)
        if (window.get("end")==checked and window.get("pages") and not state.get("window_begin")
                and not window.get("initial_backfill") and not window.get("reconcile")):
            settle_window(state,window)
        _retained_scans(state,runs,checked)
    if tail:=state.get("verification_tail"):
        record(state,"verified",twitter_freshness.gap_end(tail),tail["end"])
    settle_archive(state,parked or job)
    account=account or {}
    recoveries=list(job.get("recovery_history") or [])
    if job.get("recovery") and job.get("status")=="completed" and not job.get("skipped_failed"):
        recoveries.append(dict(job["recovery"],status="completed"))
    for run in recoveries:
        if (run.get("status")=="completed" and not run.get("skipped_failed")
                and (run.get("include_replies",True) or not account.get("include_replies",True))
                and (run.get("include_reposts") or not account.get("include_reposts"))):
            record(state,"recovered",run["begin"],run["end"])
    state["coverage_providers_seeded"]=True
