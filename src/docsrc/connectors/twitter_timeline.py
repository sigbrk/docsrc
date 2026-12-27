"""Date segments and cursor markers for the open X author inspector only."""
from bisect import bisect_right
from datetime import datetime
import json

from docsrc.acquisition.tweet_identity import live_status_id
from docsrc.core.staging import _status_date
from .scheduler import _routed_intake
from .twitter_debug import author_state, _token


def _segments(state, job, parked):
    # Work in publication time. Recovery execution dates and cursor issue
    # times are not evidence of coverage. All boundaries are half-open.
    stamps=set()
    spans=[]
    def point(value):
        if value:
            value=datetime.fromisoformat(value)
            stamps.add(value)
        return value
    def cover(start,end,label):
        if start and end:
            left,right=point(start),point(end)
            if right>left:
                spans.append((left,right,label))

    window=state["counts"]["window"] or {}
    backfill=state.get("history_retry") or state.get("backfill_range") or {}
    if window.get("initial_backfill") and state.get("window_begin"):
        backfill=window
    base=state.get("shared_range") or backfill
    point(base.get("begin"))
    cover(backfill.get("reached_at"),backfill.get("end"),"backfill")
    head=state.get("shared_head") or state.get("backfill_end") or state["created_at"]
    point(head)
    # The head check is fresh as soon as discovery succeeds. Only settlement
    # closes a window, so keep an in-flight catch-up visibly separate.
    checked=state.get("last_completed_end")
    target=parked or ({} if job.get("recovery") else job)
    point((target.get("options") or {}).get("begin"))
    reached=target.get("searched_to") or target.get("oldest_at") or target.get("resumed_from")
    anchor=target.get("started_at")
    if reached and anchor:
        # An archive started after monitoring may overlap the live interval.
        # Keep the split at the monitoring watermark.
        cover(reached,min(anchor,head,key=datetime.fromisoformat),"archive")
    if checked and datetime.fromisoformat(checked)>datetime.fromisoformat(head):
        cover(head,checked,"live")
    if state.get("window_begin") and not (window.get("initial_backfill") or window.get("reconcile")):
        cover(max(head,checked or head,state["window_begin"],key=datetime.fromisoformat),state.get("window_end"),"checking")
    for recovery in job.get("recovery_history",[]):
        if recovery.get("status")=="completed":
            cover(recovery["begin"],recovery["end"],"recovered")
    for left,right in [(state.get("verify_since"),state.get("verify_until")),*state.get("verify_remaining",[])]:
        cover(left,right,"unverified")
    shortfall=state.get("history_shortfall") or {}
    cover(shortfall.get("begin"),shortfall.get("end"),"unverified")
    edges=sorted(stamps)
    rows=[]
    for start,end in zip([None,*edges],[*edges,None]):
        labels=[label for a,b,label in spans if start and end and a<=start and end<=b]
        if labels:
            status=labels[-1]
        elif not end:
            status="pending"
        elif not start:
            status="earlier"
        else:
            status="gap" if any(b<=start for _,b,_ in spans) else "unexplored"
        rows.append(dict(begin=start.isoformat() if start else None,end=end.isoformat() if end else None,
                         kind=status,posts=0))
    return edges,rows,head,base.get("begin")


def _count_posts(db,row,root,key,since,edges,rows):
    # Read the full source ledger, not the clipboard's bounded receipt sample.
    # One ID can have multiple revisions and both staged and saved receipts.
    sql,args=_routed_intake(row,root)
    records=db.execute(sql+"""
        SELECT d.external_id,CASE WHEN d.id IS NOT NULL THEN json_extract(v.metadata,'$.published_at') END,
               json_extract(p.plan,'$.request.locator')
        FROM routed s
        LEFT JOIN stage_candidates c ON c.id=s.candidate_id AND c.collection=s.collection
        LEFT JOIN stage_payloads p ON p.id=c.input_payload AND p.collection=s.collection AND p.candidate_id=c.id
        LEFT JOIN requests r ON (r.collection,r.actor,r.id)=(s.collection,s.actor,s.request_id)
        LEFT JOIN requests promoted ON (promoted.collection,promoted.actor,promoted.id)=
                                       (c.collection,c.promotion_actor,c.promotion_id)
        LEFT JOIN versions v ON v.id=coalesce(r.version_id,promoted.version_id)
        LEFT JOIN documents d ON d.id=v.document_id AND d.collection=s.collection
             AND d.visibility='active' AND d.namespace='tweet_status'
        WHERE s.author_key=? AND s.observed_at>=?""",(*args,key,since))
    missing=0
    seen=set()
    for ident,published,locator in records:
        try:
            if not ident:
                ident=live_status_id(locator)
            if ident in seen:
                continue
            date=published or _status_date("https://x.com/i/web/status/"+ident)
            instant=datetime.fromisoformat(date)
            index=bisect_right(edges,instant)
        except (ValueError,TypeError,OverflowError):
            missing+=1
            continue
        seen.add(ident)
        rows[index]["posts"]+=1
    return missing


def author_timeline(scheduler,actor,collection,**scope):
    row,root,key,state=author_state(scheduler,actor,collection,**scope)
    job=scheduler.archives.view(row["id"],key) or {}
    # Private checkpoints can hold media. Project only cursor positions and
    # dates, including any full archive parked during a manual recovery.
    record=scheduler.db.execute("""SELECT json_extract(state,'$.cursor') AS cursor,
        json_extract(state,'$.profile_cursors') AS profiles,
        json_extract(state,'$.verify_cursor') AS verify,
        json_extract(state,'$.prefetched[#-1].cursor') AS ahead,
        json_extract(state,'$.prefetched[#-1].last_page.oldest') AS ahead_date,
        json_extract(state,'$.last_step_at') AS last_step,
        json_extract(state,'$.paused_archive.state.cursor') AS parked,
        json_extract(state,'$.paused_archive.state.anchor') AS anchor,
        json_extract(state,'$.paused_archive.state.options.begin') AS parked_begin,
        json_extract(state,'$.paused_archive.state.oldest_at') AS oldest,
        json_extract(state,'$.paused_archive.state.resumed_from') AS resumed,
        json_extract(state,'$.paused_archive.state.searched_to') AS searched
        FROM connector_archives WHERE instance_id=? AND source_key=?""",(row["id"],key)).fetchone()
    parked={}
    cursors=[]
    def mark(role,token,at=None):
        if token:
            cursor=_token(token)
            if not any(c["id"]==cursor["id"] and c["role"]==role for c in cursors):
                cursors.append(dict(role=role,at=at,**cursor))
    if record:
        if record["anchor"]:
            parked=dict(started_at=record["anchor"],options={"begin":record["parked_begin"]},oldest_at=record["oldest"],
                        resumed_from=record["resumed"],searched_to=record["searched"])
            mark("Paused archive",record["parked"],record["oldest"] or record["resumed"])
        last=job.get("last_page") or {}
        mark("Search" if job.get("dated") else "Archive",record["cursor"],
             last.get("oldest_eligible") or last.get("oldest") or (job.get("resumed_from") if not job.get("pages") else None))
        mark("Buffer tail",record["ahead"],record["ahead_date"])
        mark("Verification",record["verify"])
        for token in json.loads(record["profiles"] or "{}").values():
            if token!=record["cursor"]:
                mark("Parked",token)
    for pos in [*state.get("backfill_positions",{}).values(),state.get("history_boundary") or {}]:
        mark("Backfill",pos.get("cursor"),pos.get("oldest"))
    for name in ("history_retry","twex_resume"):
        retry=state.get(name) or {}
        mark("Backfill retry",(retry.get("cursor") or {}).get("cursor"),retry.get("reached_at"))
    position=json.loads(state["cursor"] or "null") or {}
    window=state["counts"]["window"] or {}
    active="Backfill" if window.get("initial_backfill") else "Gap check" if window.get("reconcile") else "Live"
    cursor=position.get("cursor")
    at=window.get("reached_at")
    if cursor and active=="Live":
        for page in reversed(state.get("live_trace",{}).get("pages",[])):
            if page.get("next_cursor_id")==_token(cursor)["id"]:
                at=page.get("oldest_eligible") or page.get("oldest")
                break
    mark(active,cursor,at)
    edges,segments,head,target=_segments(state,job,parked)
    missing=_count_posts(scheduler.db,row,root,key,scope["started_at"],edges,segments)
    return dict(segments=segments,undated_receipts=missing,cursors=cursors,trace=state.get("live_trace"),
                full_history=bool(parked and not parked["options"]["begin"]),
                archive_reached=parked.get("searched_to") or parked.get("oldest_at") or parked.get("resumed_from"),
                empty_retry=bool(position.get("empty_retry")),last_step=record["last_step"] if record else None,
                head=head,target=target)
