"""Owner-requested X diagnostics. Project operational fields, never export checkpoints."""
from __future__ import annotations

import json

from docsrc.acquisition.tweet_identity import live_status_id
from docsrc.acquisition.twex import PREFIX
from docsrc.core.models import fingerprint
from docsrc.core.staging import _status_date
from docsrc.version import version_text

from .http_diagnostics import http_failure_cutoff
from .scheduler import _routed_intake
from .twitter import OLDER_PAGE_BOUNDARY


def _pick(mapping, fields):
    return {key:mapping[key] for key in fields.split() if key in mapping}


def _token(value):
    if not value:
        return None
    return {"backend":"twexapi" if value.startswith(PREFIX) else "fxtwitter",
            "id":fingerprint(value)[:16],"length":len(value)}


def _position(state):
    """Match the request/next IDs in timeline telemetry, including parked positions."""
    if not state:
        return None
    position=_pick(state,"""floor pages older_pages empty_retry backend oldest closed exhausted include_reposts
                            begin end reached_at blocked replay_pause recent_pages live_due counts
                            gap_begin live_due_at used paused_at failed manual""")
    cursor=state.get("cursor")
    position["cursor"]=_position(cursor) if isinstance(cursor,dict) else _token(cursor)
    if "seen" in state:
        position.update(seen_count=len(state["seen"]),recent_cursor_ids=[s[:16] for s in state["seen"][-32:]])
    return position


def _failure(error):
    if error:
        return _pick(error,"at code phase response_id failure_site item_index item_total intake_action")


def _checkpoint(state):
    result={**_position(state),**_pick(state,"""anchor last_step_at selected_backend last_backend quota_provider
        quota_endpoint waiting_for_quota waiting_for_staging oldest_at page_newest last_page resumed_from
        search_since search_until searched_to pagination_pause narrowed_search replay_page target_reached retry_page retry_fx cursor_restarted
        fallback_scan verification_retry empty_probe confirm_empty check_profile prefetch_failed prefetch_retry
        paid_retries retry_failures counts options shared_backfill recovery search account_joined needs_join_date""")}
    result["last_error"]=_failure(state.get("last_error"))
    result["profile_cursors"]={name:_token(value) for name,value in state.get("profile_cursors",{}).items()}
    if "verify_cursor" in state:
        result["verify_cursor"]=_token(state["verify_cursor"])
    result["pending"]=[]
    for item in state.get("pending",[]):
        post=_pick(item,"id date post_type repost checked_repost lookup_done request_id")
        if "next_request" in item:
            post["next_request"]=_pick(item["next_request"],"paid_retry operation phase")
        if "admission" in item:
            post["admission"]=_pick(item["admission"],"request_id post_type kind")
        result["pending"].append(post)
    result["prefetched"]=[_checkpoint(page) for page in state.get("prefetched",[])]
    if parked:=state.get("paused_archive"):
        result["paused_archive"]={**_pick(parked,"job_id revision status"),"state":_checkpoint(parked["state"])}
    return result


def _batches(db,instance,key):
    result=[]
    for row in db.execute("""SELECT work_id,plan,size FROM connector_batches
            WHERE instance_id=? AND state='ready' AND
            coalesce(json_extract(plan,'$.buffered_for'),json_extract(plan,'$.author'))=? ORDER BY rowid""",
            (instance,key)):
        plan=json.loads(row["plan"])
        result.append({"work_id":row["work_id"],"bytes":row["size"],"buffered":"buffered_for" in plan,
            **_pick(plan,"coverage backfill_reached backfill_page scanned page_signature replayed"),
            "position":_position(plan.get("cursor")),
            "items":[{"id":item.get("identity",{}).get("external_id"),
                      **_pick(item,"post_type request_id kind")} for item in plan["items"]]})
    return result


# Input payloads can be acquisition requests or already acquired packets.
# Use only the focal post, never the publication date of a parent or quote.
_POST_FIELDS="""CASE WHEN d.id IS NOT NULL THEN d.external_id
                     WHEN json_extract(p.plan,'$.packets[0].identity.namespace')='tweet_status'
                     THEN json_extract(p.plan,'$.packets[0].identity.external_id') END AS post_id,
                CASE WHEN d.id IS NOT NULL THEN json_extract(v.metadata,'$.published_at')
                     WHEN json_extract(p.plan,'$.packets[0].identity.namespace')='tweet_status'
                     THEN json_extract(p.plan,'$.packets[0].metadata.published_at') END AS published_at,
                json_extract(p.plan,'$.request.locator') AS locator"""


def _receipts(db,row,root,key,since):
    # Cover both edges of the intake ledger without growing the clipboard with
    # the account. Discarded entries may have no surviving document or payload.
    sql,args=_routed_intake(row,root)
    rows=db.execute(sql+f""", ranked AS (
        SELECT *,row_number() OVER (ORDER BY observed_at DESC,request_id,actor) AS n,
               count(*) OVER () AS total
        FROM routed WHERE author_key=? AND observed_at>=?
    )
    SELECT s.total,s.observed_at,s.request_id,s.disposition,s.outcome,s.post_type,
           s.historical AS archive_only,c.state AS staging,
           {_POST_FIELDS}
    FROM ranked s
    LEFT JOIN requests r ON (r.collection,r.actor,r.id)=(s.collection,s.actor,s.request_id)
    LEFT JOIN versions v ON v.id=r.version_id
    LEFT JOIN documents d ON d.id=v.document_id AND d.collection=s.collection
         AND d.visibility='active' AND d.namespace='tweet_status'
    LEFT JOIN stage_candidates c ON c.id=s.candidate_id AND c.collection=s.collection
    LEFT JOIN stage_payloads p ON p.id=c.input_payload AND p.collection=s.collection AND p.candidate_id=c.id
    WHERE s.n<=100 OR s.total-s.n<25 ORDER BY s.n""",(*args,key,since))
    posts=[]
    total=0
    for receipt in rows:
        post=dict(receipt)
        total=post.pop("total")
        locator=post.pop("locator")
        ident=post.pop("post_id")
        if not ident and locator:
            try:
                ident=live_status_id(locator)
            except ValueError:
                pass
        post["id"]=ident if ident and ident.isdigit() else None
        if not post["published_at"] and post["id"]:
            post["inferred_at"]=_status_date("https://x.com/i/web/status/"+post["id"])
        posts.append(post)
    return {"total":total,"omitted":total-len(posts),"order":"By intake time, newest 100 and earliest 25",
            "posts":posts}


def _runs(polls,collection,generation,ref,since):
    recent={}
    for run in polls.view(collection,generation)+polls.source_view(collection,generation,ref):
        if run.get("source_ref")!=ref or run["started_at"]<since:
            continue
        result=_pick(run,"""id origin page started_at updated_at finished_at outcome archive_status replay_pause narrowed_search
                            pending pages counts coverage due_at wait_reason phase code response_id restart
                            failure_site item_index item_total intake_action failure_count retained buffered
                            quota_provider quota_endpoint request_limit queued_pages""")
        result["steps"]=[_pick(step,"""id phase at ended_at workload lookahead during_live_intake thread_policy
            boundary_check host seconds number duration_ms status api_status timeline resumed total replayed
            processed index action counts pending assessed failed backend target response_id code due_at""")
            for step in run["steps"]]
        recent[run["id"]]=result
    return sorted(recent.values(),key=lambda r:r["started_at"],reverse=True)


def author_state(scheduler,actor,collection,*,generation,source_ref,started_at):
    """Read one membership in the caller's collection at the metadata snapshot."""
    scheduler._owner(actor,collection)
    row=scheduler._row(f"{collection}-twitter")
    root=json.loads(row["counts"])
    key=next((k for k,v in root["author_schedule"].items()
              if fingerprint(k)==source_ref and v["created_at"]==started_at),None)
    if row["collection"]!=collection or row["generation"]!=generation or key is None:
        raise ValueError("This author or connector changed. Refresh and reopen the author card.")
    return row,root,key,root["author_schedule"][key]


def author_debug(scheduler,actor,collection,*,generation,source_ref,started_at):
    row,root,key,state=author_state(scheduler,actor,collection,generation=generation,source_ref=source_ref,started_at=started_at)
    view=scheduler._view(row)
    source=next(s for s in view["authors"] if s["source_ref"]==source_ref)
    settings=view["definition"]["settings"]
    account=next(a for a in settings["accounts"] if a["author_url"]==source["author_url"])
    job=scheduler.db.execute("SELECT state FROM connector_archives WHERE instance_id=? AND source_key=?",
                             (row["id"],key)).fetchone()
    archive=source.get("archive")
    if archive:
        archive=_pick(archive,"""job_id revision status due_at last_backend fallback_reason started_at oldest_at
            last_control last_step_at paused_at can_restore has_cursor checkpoint_retained
            last_page resumed_from searched_to restored_backfill replay_pause replay_page options target_reached dated
            shared_backfill search search_buffer account_joined join_estimated recovery has_paused_archive recovery_history verification_pending cursor_restarted
            counts pending queued_pages queued_items pagination_pause narrowed_search paid_retries waiting_for_quota pages focal_only skipped_failed wait
            can_skip search_before throughput""")
        archive["fallback_error"]=_failure(source["archive"].get("fallback_error"))
        archive["checkpoint"]=_checkpoint(json.loads(job["state"]))
    backends={}
    for service in view["backend_telemetry"]:
        info=_pick(service,"label active next_at pause_until backoff_until rate quota")
        info["requests"]=[_pick(r,"id at phase lane duration_ms response_id status fallback timeline")
            for r in service["recent"] if r.get("source_ref")==source_ref and r["at"]>=started_at]
        backends[service["id"]]=info
    handle="@"+key.rsplit("/",1)[1]
    cutoff=max(started_at,http_failure_cutoff(scheduler.clock()))
    errors=[_pick(e,"id at lane host endpoint status http_status api_status cf_ray content_type content_length dispatch_gap_ms search_gap_ms write_gap_ms search_write_gap_ms connection_reused retry_after_seconds")
            for e in root.get("http_failures",[])
            if (e.get("source") or "").lower()==handle and e["at"]>=cutoff]
    return {
        "schema":"docsrc-x-author-debug-v1","build":version_text(),"captured_at":view["status_at"],
        "connector":{**_pick(view,"id generation revision enabled due_at lease_until classifier_revision"),
                     "configuration_pending":bool(view.get("pending_configuration")),
                     "source_lease":root.get("backend_leases",{}).get(key)},
        "author":_pick(source,"""author_url source_ref monitoring_started_at account_joined statuses_count enabled protected privacy_unknown privacy_due_at priority
            initial_mode backfill_days poll_tier reply_mode backend_override configured_backend effective_backend
            thread_policy last_backend backend_active"""),
        "settings":{k:v for k,v in settings.items() if k!="accounts" and isinstance(v,(int,bool,str))},
        "overrides":_pick(account,"""research_priority backend hybrid_threads verification_hours verification_max_hours catchup_pages media image_max_bytes video_max_bytes include_thread
            include_replies include_reposts reply_criteria poll_interval_seconds"""),
        "policy":_pick(source["effective_policy"],"admission archive delivery_enabled"),
        "live":{**_pick(source,"""live_checked_at live_due_at live_status coverage_target_seconds coverage_anchor
            overdue_seconds coverage_lag_seconds coverage due_at provider_next_at provider_pause_until
            last_attempt last_success last_completed_end error_code failure_count window_begin window_end
            window_summary counts page intake_failures timeline_checked timeline_success discovery pending_batch
            batch_digest backfill_queued_pages batching rate_per_day interval_seconds freshness live_totals live_requests"""),
            **_pick(state,"""last_timeline_backend adaptive_paid fallback_pending routing posting
                page_capacity poll_cost shared_head backfill_end freshness_catchup"""),
            "last_error":_failure(source.get("last_poll_error")),
            "older_page_limit":1,"historical_older_page_limit":OLDER_PAGE_BOUNDARY,
            "trace":state.get("live_trace"),
            "position":_position(json.loads(state["cursor"])) if state.get("cursor") else None,
            "verification_position":_position(state.get("verification_tail")),
            "batches":_batches(scheduler.db,row["id"],key)},
        "history":{**_pick(source,"""backfill_range verify_since verify_until verify_remaining
            history_shortfall archive_resume_at archive_search_before archive_exhausted historical_saved"""),
            **_pick(state,"verify_due verify_open verify_split recent_pages shared_range coverage_intervals"),
            **{k:_position(state[k]) for k in ("history_boundary","history_retry","twex_resume") if k in state},
            "backfill_positions":{k:_position(v) for k,v in state.get("backfill_positions",{}).items()}},
        "archive":archive,
        "intake":{**_pick(source,"intake_totals intake_progress acceptance"),
                  "classification":source["classification"]["outcomes"]},
        "timeline_sample":source["timeline_sample"],"sample_pages":state.get("timeline_sample",[]),
        "receipts":_receipts(scheduler.db,row,root,key,started_at),
        "backends":backends,
        "twexapi":_pick(view.get("twexapi",{}),"credits checked_at exhausted problem tier rate_limit_per_minute"),
        "http_failures":errors,
        "recent_runs":_runs(scheduler.live_polls,collection,generation,source_ref,started_at),
    }
