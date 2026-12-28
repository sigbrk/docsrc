"""X publication history for the author inspector and posting cadence."""
from bisect import bisect_right
from datetime import datetime
import json
import sqlite3

from docsrc.acquisition.tweet_identity import live_status_id
from docsrc.core.staging import _status_date
from .scheduler import _routed_intake
from .twitter import TwitterSettings
from . import twitter_coverage, twitter_freshness, watch_schedule
from .twitter_debug import _POST_FIELDS, author_state, _token


def _segments(state, job, parked):
    # Work in publication time. Recovery execution dates and cursor issue
    # times are not evidence of coverage. All boundaries are half-open.
    stamps=set()
    starts={}
    ends={}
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
                starts.setdefault(left,[]).append(label)
                ends.setdefault(right,[]).append(label)

    twitter_freshness.upgrade_tail(state)
    window=state["counts"]["window"] or {}
    backfill=state.get("history_retry") or state.get("backfill_range") or {}
    if window.get("initial_backfill") and state.get("window_begin"):
        backfill=window
    base=state.get("shared_range") or backfill
    head=point(twitter_coverage.head(state))
    target=parked or ({} if job.get("recovery") else job)
    floor=point((target.get("options") or {}).get("begin"))
    if "coverage_intervals" not in state:
        state=state.copy()
        twitter_coverage.reconstruct(state,job,parked)
    intervals=state["coverage_intervals"]
    def saved(method):
        for left,right in intervals.get(method,[]):
            cover(left,right,method)
    for method in ("inferred","pagination","search","live","verified","recovered","fx_scan","twex_scan"):
        saved(method)
    # Exception ranges override a rolling live watermark. Only the part
    # actually repaired by a compatible search can supersede a shortfall.
    for left,right in [(state.get("verify_since"),state.get("verify_until")),*state.get("verify_remaining",[])]:
        cover(left,right,"unverified")
    shortfall=state.get("history_shortfall") or {}
    cover(shortfall.get("begin"),shortfall.get("end"),"unverified")
    if tail:=state.get("verification_tail"):
        frontier=twitter_freshness.gap_end(tail)
        cover(frontier,tail["end"],"verified")
        cover(tail["gap_begin"],frontier,"catchup")
    checked=instant(state.get("last_completed_end"))
    if state.get("window_begin") and not any(window.get(k) for k in
            ("initial_backfill","reconcile","spot_check")):
        cover(max(head,checked or head,instant(state["window_begin"])),state.get("window_end"),"checking")
    # An unfinished manual run is evidence of intent only. Its dates still
    # identify a retryable interval when a job is paused or cancelled.
    recovery=job.get("recovery") if job.get("status") in ("paused","cancelled","running") else None
    if recovery:
        repair_begin=point(recovery["begin"])
        repair_end=point(recovery["end"])
    boundaries=sorted(stamps)
    edges=[]
    rows=[]
    priority=("inferred","pagination","live","verified","unverified","search","recovered","catchup","checking")
    active=[]
    previous=False
    for start,end in zip([None,*boundaries],[*boundaries,None]):
        for label in ends.get(start,()):
            active.remove(label)
            if label in priority:
                previous=True
        active.extend(starts.get(start,()))
        # Scan evidence can split a range, never create coverage on its own.
        status=next((label for label in reversed(priority) if label in active),None)
        if not status:
            if not end:
                status="pending"
            elif not start:
                status="earlier"
            else:
                status="gap" if previous or start>=head else "unexplored"
        row=dict(begin=start.isoformat() if start else None,end=end.isoformat() if end else None,
                 kind=status,posts=0)
        if status in ("search","recovered","verified"):
            row["evidence"]="twexapi"
        elif status in ("live","pagination"):
            row["evidence"]="twexapi" if "twex_scan" in active else "fxtwitter" if "fx_scan" in active else "unknown"
        elif status=="unverified" and "fx_scan" in active and "twex_scan" not in active:
            row["evidence"]="fxtwitter"
        if status=="gap":
            row["reason"]="No completed scan recorded"
        elif status=="unverified":
            row["reason"]="History ended early" if shortfall.get("begin") and instant(shortfall["begin"])<=start<instant(shortfall["end"]) else "Awaiting verification"
        elif status=="inferred":
            row["evidence"]="inferred"
            row["reason"]="Estimated from the last completed live check"
        if status in ("gap","unexplored","unverified") and recovery and repair_begin<=start and end<=repair_end:
            row.update(kind="gap",reason="Date recovery "+job["status"])
        if (rows and start not in (floor,head) and rows[-1].get("method",rows[-1]["kind"])==row["kind"]
                and rows[-1].get("reason")==row.get("reason") and rows[-1].get("evidence")==row.get("evidence")):
            rows[-1]["end"]=row["end"]
            continue
        if status in ("pagination","search"):
            row.update(kind="archive",method=status)
            if status=="pagination" and rows and rows[-1].get("method")=="search":
                row["handoff"]=True
        if start:
            edges.append(start)
        rows.append(row)
    return edges,rows,twitter_coverage.head(state),base.get("begin")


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


def _archived_dates(db,instance,key):
    # Project dates and summaries only. An archive can contain several pages
    # of private, buffered media, including another parked checkpoint.
    fields=("anchor","oldest_at","resumed_from","searched_to","search","search_until","last_page",
            "options","target_reached","skipped_failed","recovery","recovery_history")
    paths=[prefix+"."+k for prefix in ("$","$.paused_archive.state") for k in fields]
    row=db.execute("""SELECT json_extract(state,"""+",".join("?" for _ in paths)+"""),
        json_array_length(state,'$.pending'),json_array_length(state,'$.paused_archive.state.pending'),
        json_type(state,'$.verify_cursor'),json_type(state,'$.paused_archive.state.verify_cursor'),
        json_type(state,'$.profile_cursors.twexapi')='text' OR json_type(state,'$.profile_cursors.twitter')='text',
        json_type(state,'$.paused_archive.state.profile_cursors.twexapi')='text'
            OR json_type(state,'$.paused_archive.state.profile_cursors.twitter')='text',status
        FROM connector_archives WHERE instance_id=? AND source_key=?""",(*paths,instance,key)).fetchone()
    if not row:
        return {},{}
    values=json.loads(row[0])
    job,parked=(dict(zip(fields,values[i:i+len(fields)])) for i in (0,len(fields)))
    job.update(pending=row[1],verification_pending=row[3]=="text",has_profile_cursor=row[5],status=row[7])
    parked.update(pending=row[2],verification_pending=row[4]=="text",has_profile_cursor=row[6])
    return job,parked if parked["anchor"] else {}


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
        accounts=definition["settings"]["accounts"]
        by_key={watch_schedule.watch_key(a["author_url"],"twitter"):a for a in accounts}
        recovery_config=None
        for key,state in states.items():
            if state.get("protected") and not state.get("privacy_due_at"):
                # Previously held indefinitely. Queue one free profile check.
                state["privacy_due_at"]=state["created_at"]
                db.execute("UPDATE connector_runtime SET due_at=min(due_at,?) WHERE instance_id=?",
                           (state["privacy_due_at"],row["id"]))
                changed=True
            model=state.get("freshness",{})
            if model and not model.get("fx_recovery"):
                twitter_freshness.upgrade_recovery(model)
                if model.get("fx_recovery") and key in by_key:
                    changed=True
                    # A cleared episode may have left a slow routine poll in
                    # the queue. Restore the earlier deadline without a fetch.
                    if recovery_config is None:
                        recovery_config=TwitterSettings.model_validate(definition["settings"])
                    account=next(a for a in recovery_config.accounts if watch_schedule.member_key(a)==key)
                    if account.enabled and model.get("verified_at"):
                        previous=state["due_at"]
                        watch_schedule.schedule_verification(recovery_config,account,state,
                            datetime.fromisoformat(model["verified_at"]))
                        if state["due_at"]<previous:
                            db.execute("UPDATE connector_runtime SET due_at=min(due_at,?) WHERE instance_id=?",
                                       (state["due_at"],row["id"]))
            if twitter_freshness.upgrade_tail(state):
                changed=True
            if "coverage_intervals" not in state or not state.get("coverage_providers_seeded"):
                job,parked=_archived_dates(db,row["id"],key)
                runs=[r for r in root.get("live_polls",()) if isinstance(r,dict) and r.get("source")==key]
                twitter_coverage.reconstruct(state,job,parked,by_key.get(key),runs)
                changed=True
        seed_totals={key for key,s in states.items() if "live_totals" not in s}
        members={key:s["created_at"] for key,s in states.items()
                 if key in seed_totals or s.get("freshness",{}).get("history_seeded")!=2}
        if not members and not changed:
            continue
        skip_replies={watch_schedule.watch_key(a["author_url"],"twitter") for a in accounts
                      if a.get("include_replies") is False}
        # Rebuild the hourly sample once from the ledger, including records
        # older than the 256 most recent publication times.
        for key in members:
            model=states[key].setdefault("freshness",{})
            model["hourly_days"]={}
            twitter_freshness._record_hours(model,set(model.get("history",()))|set(model.get("dates",())))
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
            model["history_seeded"]=2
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
