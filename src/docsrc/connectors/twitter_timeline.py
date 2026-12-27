"""X publication history for the author inspector and posting cadence."""
from bisect import bisect_right
from datetime import datetime, timedelta
import json
import sqlite3

from docsrc.acquisition.tweet_identity import live_status_id
from docsrc.core.staging import _status_date
from .scheduler import _routed_intake
from . import twitter_freshness, watch_schedule
from .twitter_debug import _POST_FIELDS, author_state, _token


def _segments(state, job, parked):
    # Work in publication time. Recovery execution dates and cursor issue
    # times are not evidence of coverage. All boundaries are half-open.
    stamps=set()
    spans=[]
    def instant(value):
        return datetime.fromisoformat(value) if isinstance(value,str) else value
    def point(value):
        if value:
            value=instant(value)
            stamps.add(value)
        return value
    def cover(start,end,label):
        if start and end:
            left,right=instant(start),instant(end)
            if right>left:
                stamps.update((left,right))
                spans.append((left,right,label))

    twitter_freshness.upgrade_tail(state)
    window=state["counts"]["window"] or {}
    backfill=state.get("history_retry") or state.get("backfill_range") or {}
    if window.get("initial_backfill") and state.get("window_begin"):
        backfill=window
    base=state.get("shared_range") or backfill
    # A legacy processing window isn't a coverage boundary. Keep the actual
    # pages it contributed, even when the archive has since been extended.
    cover(backfill.get("reached_at"),backfill.get("end"),"pagination")
    head=state.get("shared_head") or state.get("backfill_end") or state["created_at"]
    point(head)
    # The head check is fresh as soon as discovery succeeds. Only settlement
    # closes a window, so keep an in-flight catch-up visibly separate.
    checked=state.get("last_completed_end")
    target=parked or ({} if job.get("recovery") else job)
    floor=point((target.get("options") or {}).get("begin"))
    reached=instant(target.get("searched_to") or target.get("oldest_at") or target.get("resumed_from"))
    anchor=target.get("started_at")
    if reached and anchor:
        # An archive started after monitoring may overlap the live interval.
        # Keep the split at the monitoring watermark.
        left=reached
        right=min(datetime.fromisoformat(anchor),datetime.fromisoformat(head))
        search_end=(target.get("search") or {}).get("end")
        if search_end:
            # This fixed bound survives page advances and window changes.
            # search_boundary includes the last processed second. Attribute
            # that overlap to the known timeline checkpoint just once.
            cut=datetime.fromisoformat(search_end)
            if cut<right:
                for value in (target.get("resumed_from"),backfill.get("reached_at"),target.get("oldest_at")):
                    if value and cut-timedelta(seconds=1)<=datetime.fromisoformat(value)<cut:
                        cut=datetime.fromisoformat(value)
                        break
            cover(left,min(right,cut),"search")
            cover(max(left,cut),right,"pagination")
        elif target.get("dated") and target.get("resumed_from"):
            # Older continuations predate the multi-window search object.
            cut=datetime.fromisoformat(target["resumed_from"])
            cover(left,min(right,cut),"search")
            cover(max(left,cut),right,"pagination")
        else:
            cover(left,right,"pagination")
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
    if tail:=state.get("verification_tail"):
        frontier=twitter_freshness.gap_end(tail)
        cover(frontier,tail["end"],"verified")
        cover(tail["gap_begin"],frontier,"catchup")
    boundaries=sorted(stamps)
    edges=[]
    rows=[]
    for start,end in zip([None,*boundaries],[*boundaries,None]):
        labels=[label for a,b,label in spans if start and end and a<=start and end<=b]
        if labels:
            status=labels[-1]
        elif not end:
            status="pending"
        elif not start:
            status="earlier"
        else:
            status="gap" if any(b<=start for _,b,_ in spans) else "unexplored"
        row=dict(begin=start.isoformat() if start else None,end=end.isoformat() if end else None,
                 kind=status,posts=0)
        if status in ("pagination","search"):
            row.update(kind="archive",method=status)
            # Overlapping older checkpoints must not fragment one continuous
            # method. Coalesce before counting so each status still lands once.
            if rows and rows[-1].get("method")==status and start not in (floor,reached):
                rows[-1]["end"]=row["end"]
                continue
            if status=="pagination" and rows and rows[-1].get("method")=="search":
                row["handoff"]=True
        if start:
            edges.append(start)
        rows.append(row)
    return edges,rows,head,base.get("begin")


def _records(db,row,root,members):
    # Read the full source ledger, not the clipboard's bounded receipt sample.
    # One ID can have multiple revisions and both staged and saved receipts.
    sql,args=_routed_intake(row,root)
    if len(members)==1:
        where="s.author_key=? AND s.observed_at>=?"
        params=next(iter(members.items()))
    else:
        where="s.author_key IN (SELECT key FROM json_each(?))"
        params=(json.dumps(members),)
    return db.execute(sql+f"""
        SELECT {_POST_FIELDS},s.saved AND d.id IS NOT NULL AS saved,s.author_key,s.post_type,s.observed_at,
               s.historical,s.disposition
        FROM routed s
        LEFT JOIN stage_candidates c ON c.id=s.candidate_id AND c.collection=s.collection
        LEFT JOIN stage_payloads p ON p.id=c.input_payload AND p.collection=s.collection AND p.candidate_id=c.id
        LEFT JOIN acquisition_requests q ON q.ordinal=1 AND (q.collection,q.actor,q.parent_id)=
            (s.collection,coalesce(c.promotion_actor,s.actor),coalesce(c.promotion_id,s.request_id))
        LEFT JOIN requests r ON r.status='saved' AND (r.collection,r.actor,r.id)=
            (s.collection,coalesce(c.promotion_actor,s.actor),coalesce(q.id,c.promotion_id,s.request_id))
        LEFT JOIN versions v ON v.id=r.version_id
        LEFT JOIN documents d ON d.id=v.document_id AND d.collection=s.collection
             AND d.visibility='active' AND d.namespace='tweet_status'
        WHERE {where}""",(*args,*params))


def _publication(ident,published,locator):
    ident=ident or live_status_id(locator)
    instant=datetime.fromisoformat(published or _status_date("https://x.com/i/web/status/"+ident))
    if instant.utcoffset() is None:
        raise ValueError("Undated publication")
    return ident,instant


def _upgrade_limits(definition):
    settings=definition["settings"]
    if "catchup_version" in settings:
        return False
    changed=False
    for config in [settings,*settings["accounts"]]:
        if config.get("catchup_pages")==0:
            config["catchup_pages"]=-1
            changed=True
    if changed:
        settings["catchup_version"]=2
    return changed


def seed_freshness(db: sqlite3.Connection) -> None:
    """Upgrade paid positions and reuse dated receipts once per membership."""
    for row in db.execute("""SELECT i.*,r.counts FROM connector_instances i
            JOIN connector_runtime r ON r.instance_id=i.id
            WHERE json_extract(i.definition,'$.kind')='twitter' AND json_valid(r.counts)
              AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)"""):
        root=json.loads(row["counts"])
        states=root.get("author_schedule",{})
        definition=json.loads(row["definition"])
        if _upgrade_limits(definition):
            db.execute("UPDATE connector_instances SET definition=? WHERE id=?",
                       (json.dumps(definition,separators=(",",":")),row["id"]))
        changed=False
        if pending:=root.get("pending_configuration"):
            changed=_upgrade_limits(pending["definition"])
        for state in states.values():
            if twitter_freshness.upgrade_tail(state):
                changed=True
        seed_totals={key for key,s in states.items() if "live_totals" not in s}
        members={key:s["created_at"] for key,s in states.items()
                 if key in seed_totals or not s.get("freshness",{}).get("history_seeded")}
        if not members and not changed:
            continue
        accounts=definition["settings"]["accounts"]
        skip_replies={watch_schedule.watch_key(a["author_url"],"twitter") for a in accounts
                      if a.get("include_replies") is False}
        batches={key:set() for key in members}
        for key in seed_totals:
            # Older versions kept replay counts only for the latest window.
            window=states[key]["counts"]["window"] or {}
            known=0 if window.get("initial_backfill") or window.get("reconcile") else window.get("counts",{}).get("replayed",0)
            states[key]["live_totals"]={"estimated":True,"replayed":known}
        records=_records(db,row,root,members) if members else ()
        for ident,published,locator,_,key,kind,observed,historical,outcome in records:
            if observed<members[key]:
                continue
            try:
                instant=_publication(ident,published,locator)[1]
            except (ValueError,TypeError,OverflowError,OSError):
                continue
            state=states[key]
            if key in seed_totals and not historical and instant>=datetime.fromisoformat(
                    state.get("shared_head") or state.get("backfill_end") or members[key]):
                totals=state["live_totals"]
                totals[outcome]=totals.get(outcome,0)+1
            if kind=="reply" and key in skip_replies:
                continue
            batches[key].add(int(instant.timestamp()))
            if len(batches[key])>=twitter_freshness.MAX_SAMPLE:
                twitter_freshness.add_history(states[key].setdefault("freshness",{}),batches[key])
                batches[key].clear()
        for key,batch in batches.items():
            model=states[key].setdefault("freshness",{})
            twitter_freshness.add_history(model,batch)
            model["history_seeded"]=True
        db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
                   (json.dumps(root,separators=(",",":")),row["id"]))


def _count_posts(db,row,root,key,since,edges,rows):
    missing=0
    seen=set()
    latest_saved=None
    for ident,published,locator,saved,*_ in _records(db,row,root,{key:since}):
        try:
            ident,instant=_publication(ident,published,locator)
            index=bisect_right(edges,instant)
        except (ValueError,TypeError,OverflowError):
            missing+=1
            continue
        # A staged receipt can precede the save of the same status. The
        # newest publication is independent of receipt order and intake time.
        if saved and (latest_saved is None or instant>latest_saved):
            latest_saved=instant
        if ident in seen:
            continue
        seen.add(ident)
        rows[index]["posts"]+=1
    return missing,latest_saved.isoformat() if latest_saved else None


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
        json_extract(state,'$.paused_archive.state.search.end') AS parked_search_end,
        json_extract(state,'$.paused_archive.state.search_until') IS NOT NULL AS parked_dated,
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
                        resumed_from=record["resumed"],searched_to=record["searched"],
                        dated=record["parked_dated"],search={"end":record["parked_search_end"]})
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
    if tail:=state.get("verification_tail"):
        mark("TwexAPI catch-up",tail["cursor"]["cursor"],tail.get("reached_at"))
    edges,segments,head,target=_segments(state,job,parked)
    missing,latest_saved=_count_posts(scheduler.db,row,root,key,scope["started_at"],edges,segments)
    return dict(segments=segments,undated_receipts=missing,cursors=cursors,trace=state.get("live_trace"),
                latest_saved_published_at=latest_saved,
                full_history=bool(parked and not parked["options"]["begin"]),
                archive_target=parked.get("options",{}).get("begin") if parked else None,
                archive_reached=parked.get("searched_to") or parked.get("oldest_at") or parked.get("resumed_from"),
                empty_retry=bool(position.get("empty_retry")),last_step=record["last_step"] if record else None,
                head=head,target=target)
