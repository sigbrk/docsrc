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


def settle_window(state,window):
    if window.get("sample_limited"):
        return
    begin,end=window["begin"],window["end"]
    if window.get("initial_backfill"):
        record(state,"pagination",window.get("reached_at"),end)
    elif window.get("reconcile"):
        record(state,"verified",begin,end)
    elif window.get("spot_check"):
        tail=state.get("verification_tail")
        # The fixed query can extend days before the actual catch-up.
        begin=twitter_freshness.gap_end(tail) if tail else window.get("gap_begin",begin)
        record(state,"verified",begin,end)
    else:
        record(state,"live",max(head(state),begin,key=datetime.fromisoformat),end)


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
    return record(state,"pagination",reached,right)


def reconstruct(state,job,parked=None,account=None):
    """Import retained checkpoints once. Post timestamps alone prove no interval."""
    state["coverage_intervals"]={}
    window=state["counts"]["window"] or {}
    for span in (state.get("backfill_range"),state.get("history_retry"),
                 window if window.get("initial_backfill") else None):
        if span:
            record(state,"pagination",span.get("reached_at"),span.get("end"))
    boundary=state.get("history_boundary") or {}
    record(state,"pagination",boundary.get("oldest"),state.get("backfill_end") or state.get("shared_head"))
    for position in state.get("backfill_positions",{}).values():
        if position.get("cursor") or position.get("exhausted"):
            record(state,"pagination",position.get("oldest"),state.get("backfill_end") or state.get("shared_head"))
    checked=state.get("last_completed_end")
    if checked:
        # Older schedulers kept one rolling watermark. Distinguish this
        # inference from the last window whose exact bounds are still known.
        record(state,"inferred",head(state),checked)
        if (window.get("end")==checked and window.get("pages") and not state.get("window_begin")
                and not window.get("initial_backfill") and not window.get("reconcile")):
            settle_window(state,window)
    if tail:=state.get("verification_tail"):
        record(state,"verified",twitter_freshness.gap_end(tail),tail["end"])
    settle_archive(state,parked or job)
    account=account or {}
    runs=list(job.get("recovery_history") or [])
    if job.get("recovery") and job.get("status")=="completed" and not job.get("skipped_failed"):
        runs.append(dict(job["recovery"],status="completed"))
    for run in runs:
        if (run.get("status")=="completed" and not run.get("skipped_failed")
                and (run.get("include_replies",True) or not account.get("include_replies",True))
                and (run.get("include_reposts") or not account.get("include_reposts"))):
            record(state,"recovered",run["begin"],run["end"])
