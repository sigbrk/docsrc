"""Low-priority historical lane. Each durable step uses at most one provider quota request.

The scheduler owns the writer. Each backend shares turns with live work.
Only bounded, private per-item acquisition evidence may be checkpointed.
Credentials are never persisted there.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import time
from math import ceil
from urllib.error import HTTPError
from uuid import uuid4

from docsrc.core.commands import Actor, Conflict
from docsrc.core import admission_classifier as classifier
from docsrc.core.source_directory import endpoint_source
from docsrc.core.admission_policy import disposition, uncertain
from docsrc.core.io_steps import IO
from docsrc.core.retention import identity_digest
from docsrc.core.staging import Staging, StagingCapacityExceeded
from . import watch_schedule as ws, twitter_schedule as ts, twitter_freshness, twitter_coverage
from .base import ArchiveOptions, PollBudgetExceeded, ScheduleDefinition, history_request_id
from .http_diagnostics import current_http_reference, http_failure
from .substack_archive import SubstackHistory, entry_identities
from docsrc.acquisition import backend_rates, pacing as request_slots, twex
from .registry import backend_lanes
from . import archive_pipeline as pipeline, rate_limits
from .rate_limits import quota, store_quota, retry_after_seconds, cooldown, live_gate
from .twitter_archive import TwitterHistory, TwitterArchiveError, search_window, search_boundary, settle_pagination
from docsrc.acquisition.tweet_timeline import TimelinePaginationStalled

HISTORY_ADAPTERS = {"substack": SubstackHistory, "twitter": TwitterHistory}
PROVIDERS = frozenset(HISTORY_ADAPTERS)
PREFETCH_PROVIDERS = frozenset(adapter.prefetch_backend for adapter in HISTORY_ADAPTERS.values()
                               if hasattr(adapter,"prefetch_backend"))
QUOTA_PROVIDERS = PROVIDERS | PREFETCH_PROVIDERS


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _transient(error: Exception | None) -> bool:
    if isinstance(error, HTTPError):
        return error.code in (408,429) or 500 <= error.code <= 599
    return isinstance(error,OSError)


def _twitter_retry(db, provider, error: Exception, now: datetime, failures: int) -> str:
    pacing=ts.provider_pacing(db,provider)
    delay=min(pacing.backoff_max_seconds,pacing.backoff_initial_seconds*2**(failures-1))
    if isinstance(error,HTTPError):
        delay=max(delay,min(ts.MAX_RETRY_AFTER_SECONDS,retry_after_seconds(error,now)))
    return stamp(now+timedelta(seconds=delay))


def _page_due(state: dict, due: str) -> str:
    """Only delay the job once the retrying cursor is its next work."""
    if state["pending"] or state.get("prefetched") or not (retry:=state.get("prefetch_retry")):
        return due
    return max(due,retry["until"])


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def committed_definition(document):
    """Creation requests survive queued edits, but never replay on future edits."""
    if document["kind"] in PROVIDERS:
        key="accounts" if document["kind"]=="twitter" else "feeds"
        for member in document["settings"][key]:
            member.pop("initial_archive",None)
    return document


def archive_settings(kind, options, now):
    options=ArchiveOptions.model_validate(options or {})
    if kind!="twitter" and any(x is not None for x in (options.backend,options.hybrid_threads,options.method,options.joined_at)):
        raise ValueError("Backend overrides require an X archive.")
    data=options.model_dump(mode="json")
    if options.joined_at is not None:
        if options.joined_at.utcoffset() is None or not "2006-01-01"<=stamp(options.joined_at)<now:
            raise ValueError("The account creation date must be within X history and before the archive starts.")
        data["joined_at"]=stamp(options.joined_at)
    if options.begin is not None:
        if options.begin.utcoffset() is None:
            raise ValueError("Supply a time zone for the archive start date.")
        data["begin"]=stamp(options.begin)
        if data["begin"]>=now or (kind=="twitter" and data["begin"]<"2006-01-01"):
            raise ValueError("Choose a past archive start date within the provider's history.")
    return data


def archive_account(account, options):
    overrides={k:options[k] for k in ("backend","hybrid_threads") if options.get(k) is not None}
    if options.get("method")=="search":
        overrides["backend"]="twexapi"
    return account.model_copy(update=overrides)


def needs_staging(db,row,state,definition,publication):
    """Use the same admission policy as intake, including retained and lookahead pages."""
    if state["pending"]:
        entry=state["pending"][0].get("admission")
        if entry:
            return classifier.may_need_staging(db,row["collection"],"connector-"+row["generation"],
                                               entry,state["admission_plan"])
        # X freezes admission at discovery. Substack resolves the byline after retrieval.
        if definition.kind=="twitter":
            return False
    elif state.get("prefetched") or (state.get("exhausted") and "verify_cursor" not in state):
        # Promote already paid pages locally. Check their frozen head on the next step.
        return False
    return listing_needs_staging(db,row,state,definition,publication)


def listing_needs_staging(db,row,state,definition,publication):
    """A new page uses current rules, which can differ from the frozen head."""
    normal=(state.get("recovery") or state.get("options",{})).get("normal_processing")
    shared=state.get("shared_backfill")
    if not normal:
        if not shared or not publication.enabled:
            return False
        reached=state.get("oldest_at") or state.get("resumed_from")
        if reached and datetime.fromisoformat(reached)<datetime.fromisoformat(shared["begin"]):
            return False
    if definition.kind=="substack" and (publication.author_overrides or publication.author_policies):
        return True
    _,config=classifier.settings(db,row["collection"])
    profile=endpoint_source(db,definition.collection,definition.kind,ws.member_key(publication)) if definition.archive_by_priority else None
    policy=publication.resolve_policy(definition.resolve_policy(config.defaults,profile["research_priority"] if profile else None))
    return disposition(policy,uncertain())!="archive"


def checkpoint(kind, now, options):
    return {"anchor":now, "last_step_at":now, "pending":[], **HISTORY_ADAPTERS[kind].initial_checkpoint(),
            "counts":{"saved":0,"existing":0,"skipped":0}, "options":options}


def finish_recovery(state,status,now,limit):
    state.pop("admission_plan",None)
    if not (recovery:=state.get("recovery")):
        return
    summary={**recovery,"status":status,"finished_at":now,"started_at":state["anchor"],
             "pages":state["pages"],"counts":state["counts"].copy(),"skipped_failed":state.get("skipped_failed",0)}
    state["recovery_history"]=[summary,*state.get("recovery_history",[])][:limit]


def prune_checkpoint(state, kind, source_key, excluded):
    """Remove exact focal matches and return whether entries and the failed focal item were removed."""
    parked_removed = False
    if "paused_archive" in state:
        parked_removed, _ = prune_checkpoint(state["paused_archive"]["state"], kind, source_key, excluded)
    for page in state.get("prefetched",[]):
        changed,_=prune_checkpoint(page,kind,source_key,excluded)
        parked_removed |= changed
    focal = next(iter(state["pending"]), None)
    removed = []
    for queue in ("pending", "buffered"):
        if queue not in state:
            continue
        remaining = []
        for entry in state[queue]:
            keys = ({identity_digest(identity) for identity in entry_identities(source_key, entry)}
                    if kind == "substack" else {entry.get("identity_digest")})
            (removed if keys & excluded else remaining).append(entry)
        state[queue] = remaining
    if not removed:
        return parked_removed, False
    focal_removed = removed[0] is focal
    if focal_removed:
        # The error and skip permission described that focal item.
        for field in ("last_error", "waiting_for_quota", "retry_failures"):
            state.pop(field, None)
    state["counts"]["skipped"] += len(removed)
    oldest = min((entry["date"] for entry in removed), key=datetime.fromisoformat)
    if not state.get("oldest_at") or datetime.fromisoformat(oldest) < datetime.fromisoformat(state["oldest_at"]):
        state["oldest_at"] = oldest
    pipeline.advance_frontier(state)
    return True, focal_removed


def record_backfill(state, lease, plan, counts):
    """Advance only over a contiguous prefix of fully settled X pages."""
    page=plan.get("backfill_page")
    previous=state.get("history_boundary",{})
    current=(lease.cursor or {}).get("cursor")
    account=ws.settings(lease.definition).accounts[0]
    if (not page or page["has_older"] or not account.include_replies
            or previous.get("cursor")!=current or previous.get("closed")
            or (previous and account.include_reposts and not previous.get("include_reposts"))
            or any(n and key not in {"saved","duplicate","suppressed","replayed"} for key,n in counts.items())):
        # Re-read the first mixed page. It may also contain unprocessed posts.
        state.setdefault("history_boundary",{})["closed"]=True
        return
    oldest=min(filter(None,(page["oldest"],previous.get("oldest"))),default=None)
    state["history_boundary"]={"cursor":plan["cursor"]["cursor"],"oldest":oldest,
                               "backend":state.get("last_timeline_backend"),"include_reposts":account.include_reposts,
                               "exhausted":plan["coverage"]!="continuation"}


def history_resume(config,account,member):
    boundary=member.get("history_boundary")
    if not boundary or not boundary.get("oldest") or (account.include_reposts and not boundary.get("include_reposts")):
        return None
    if boundary.get("backend")!=("twexapi" if config.uses_twex(account) else "twitter"):
        return None
    return boundary


def repair_empty_history(state, member):
    """Only old empty pages could overwrite an inherited, still unused position."""
    last=state.get("last_page") or {}
    if (state.get("replay_pause")!="empty_pages" or state.get("search_until") or state.get("oldest_at")
            or state.get("pending") or state.get("prefetched") or state.get("restored_backfill") or state.get("searched_to")
            or last.get("returned")!=0 or "has_more" in last or not state.get("resumed_from")
            or not (state.get("cursor") or "").startswith(twex.PREFIX)):
        return
    saved=member.get("backfill_positions",{}).get("twexapi") or member.get("history_boundary") or {}
    token=saved.get("cursor")
    if (token and token.startswith(twex.PREFIX) and saved.get("oldest")==state["resumed_from"]
            and token!=state["cursor"]):
        state.update(cursor=token,seen=[],restored_backfill=True,exhausted=False)
        state.setdefault("profile_cursors",{})["twexapi"]=token
        state.pop("empty_probe",None)


def stalled_boundary(job):
    """Exclusive end for an explicitly requested continuation of a stalled timeline."""
    if (not job.get("replay_pause") or job.get("recovery") or job.get("dated") or job.get("search_until")
            or job.get("pending") or job.get("queued_pages") or job.get("prefetched")):
        return None
    return search_boundary(job)


def legacy_backfills(db,connector):
    """Dated search is opt-in. Only use this connector's own accepted posts."""
    rows=db.execute("""WITH members AS MATERIALIZED (
        SELECT key, json_extract(value,'$.created_at') AS started
        FROM json_each((SELECT counts FROM connector_runtime WHERE instance_id=?),'$.author_schedule')
    ) SELECT t.author_key, min(json_extract(v.metadata,'$.published_at')) AS oldest
        FROM connector_items ci JOIN requests r ON r.id=ci.request_id
        JOIN versions v ON v.id=r.version_id JOIN tweet_match_index t ON t.document_id=v.document_id
        JOIN documents d ON d.id=t.document_id
        JOIN members m ON m.key='https://x.com/'||t.author_key
        WHERE ci.instance_id=? AND r.collection=? AND r.actor=? AND d.visibility='active'
        AND ci.observed_at>=m.started
        AND ci.disposition IN ('saved','duplicate') GROUP BY t.author_key""",
        (connector["id"],connector["id"],connector["collection"],"connector-"+connector["generation"]))
    return {"https://x.com/"+row["author_key"]:row["oldest"] for row in rows if row["oldest"]}


def _next_live_poll(db, before, provider, *, current, parallel=False):
    """Reserve headroom only for live authors using this backend."""
    earliest=None
    for row in db.execute("""SELECT i.definition,r.counts,r.due_at,r.lease_until FROM connector_runtime r
            JOIN connector_instances i ON i.id=r.instance_id
            WHERE i.enabled=1 AND r.due_at<? AND json_extract(i.definition,'$.kind')='twitter'
            AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)""",(before,)):
        settings=json.loads(row["definition"])["settings"]
        if not parallel and settings.get("verification_scope")!="all" and not any(
                a.get("verification_hours") or (a.get("backend") or settings.get("backend")) in ("twexapi","adaptive")
                for a in settings["accounts"]):
            due=row["due_at"] if provider=="twitter" else None
        else:
            root=json.loads(row["counts"])
            accounts=root["author_schedule"]
            # A claimed poll is not another queued poll. Even at width one
            # its intake may be waiting on a different service entirely.
            active={k for k,lease in root.get("backend_leases",{}).items()
                    if row["lease_until"] and row["lease_until"]>current and lease["until"]>current}
            due=None
            config=ts.TwitterSettings.model_validate(settings)
            definition=ScheduleDefinition.model_validate_json(row["definition"])
            for account in config.accounts:
                if not account.enabled or ws.member_key(account) in active:
                    continue
                state=accounts[ws.member_key(account)]
                if state.get("protected"):
                    continue
                ts.project_route(definition,config,account,state,datetime.fromisoformat(max(current,state["due_at"])))
                if ts.live_provider(config,account,state)!=provider:
                    continue
                due=min(due or state["due_at"],state["due_at"])
        if due and due<before:
            earliest=min(earliest or due,due)
    return earliest


def quota_view(db, provider, now, *, endpoint=None, idle_slot=False):
    config = rate_limits.configuration(db,provider)
    data = quota(db, provider, now, config=config)
    pacing = ts.provider_pacing(db,provider) if provider in ("twitter","twexapi") else None
    # Fx profile spacing only applies to discovery. Lookups share the
    # aggregate hourly counter and cooldown without spending page slots.
    pacing_capacity = (int(pacing.page_budget) if provider=="twexapi" else
                       int(3600/config["interval_seconds"]) if config["interval_seconds"] else backend_rates.MAX_HOURLY)
    capacity = min(data["requests_per_hour"], pacing_capacity)
    limit = capacity * data["share_percent"] // 100
    next_archive = data["next_archive_at"]
    if pacing and limit and next_archive:
        # Keep the persisted deadline in its original base-share units so
        # existing reservations and quota edits still recover the last attempt.
        last = datetime.fromisoformat(next_archive) - timedelta(seconds=3600 / limit)
        next_archive = stamp(last + timedelta(seconds=3600 / capacity))
    current=stamp(now)
    delays=[(current,None)]
    if endpoint:
        gate=rate_limits.limits(db,provider,now)["endpoint_next_at"].get(endpoint)
        if gate and gate>current:
            delays.append((gate,"provider_pacing"))
    if next_archive and next_archive>current:
        delays.append((next_archive,"archive_pacing"))
    if data["pause_until"] and data["pause_until"]>current:
        delays.append((data["pause_until"],"provider_cooldown"))
    if not pacing:
        gate=live_gate(db,provider,now)
        if gate>current:
            delays.append((gate,"provider_pacing"))
    if pacing:
        if provider=="twitter" and endpoint=="lookup":
            rate=rate_limits.limits(db,provider,now)
            gate,pause=rate["next_at"],rate["pause_until"]
        else:
            gate,pause=ts.provider_timing(db,now,provider)
        if gate>current:
            reason=("provider_cooldown" if gate==pause else
                    "provider_backoff" if gate==ts.provider_backoff(db,now,provider) else "provider_pacing")
            delays.append((gate,reason))
        # Protect imminent polls. Once polls are overdue, yield the gate
        # on earned turns or sustained catch-up can postpone history forever.
        gap = timedelta(seconds=3600/capacity if endpoint=="lookup" else pacing.page_gap_seconds)
        # If every poll worker is occupied with intake, a queued poll
        # cannot use this idle slot. All actual rate gates still apply.
        live_due = None if idle_slot else _next_live_poll(
            db,stamp(now + gap),provider,current=current,parallel=config["concurrency"]>1)
        # A queued Fx profile cannot use the short lookup slot if its
        # separate page gap extends past that slot.
        if (live_due and provider=="twitter" and endpoint=="lookup"
                and ts.provider_timing(db,now,provider)[0]>=stamp(now+gap)):
            live_due=None
        if live_due and not (live_due<=current and rate_limits.archive_turn(db,provider,now,data=data)):
            reason="live_poll_due" if live_due<=current else "live_poll"
            delays.append((stamp(max(now,datetime.fromisoformat(live_due))+gap),reason))
    used = data["archive_attempts"] + data["live_attempts"]
    if not limit or used >= capacity or data["archive_attempts"] >= limit:
        start = datetime.fromtimestamp(data["window_hour"] * 3600, timezone.utc)
        retry = start + timedelta(hours=1)
        reason="hourly_cutoff" if used>=capacity else "hourly_allocation"
        if pacing and limit and used < capacity:
            # Release elapsed live slots one at a time. Live attempts and
            # earlier borrows both count against them, leaving future slots
            # available for polling. The combined hourly cap still applies.
            slots_needed = used - limit + 1
            retry = start + timedelta(microseconds=ceil(slots_needed * 3_600_000_000 / (capacity - limit)))
            reason="live_slots_reserved"
        delays.append((stamp(retry),reason))
    available,reason=max(delays,key=lambda delay:(delay[0],delay[1]=="hourly_cutoff"))
    if not limit:
        reason="allocation_too_small" if data["share_percent"] else "allocation_disabled"
    return {**data, "rate": config, "contested_max_percent": rate_limits.turn_increment(provider,100),
            "archive_limit": limit, "effective_requests_per_hour": capacity,
            "provider_pacing_limit": pacing_capacity, "available_at": available, "wait_reason":reason}



def wake_waiters(db, provider, now):
    # Installation settings must never mutate a frozen collection snapshot.
    db.execute("""UPDATE connector_archives SET due_at=? WHERE status='running'
        AND json_extract(state,'$.waiting_for_quota')=1 AND coalesce(json_extract(state,'$.quota_provider'),?)=? AND instance_id IN
        (SELECT i.id FROM connector_instances i WHERE json_extract(i.definition,'$.kind')=?
         AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection))""",
        (stamp(now),provider,provider,"twitter" if provider=="twexapi" else provider))


def pacing_changed(db, provider, old_limit, now):
    """Recompute an existing allocation after provider settings or fences change.

    Called in the same transaction as the change in effective capacity.
    """
    current=quota_view(db,provider,now)
    if current["archive_limit"]!=old_limit:
        data=quota(db,provider,now)
        if data["next_archive_at"]:
            rate_limits.repace(data,old_limit,current["archive_limit"])
            store_quota(db,data)
    wake_waiters(db,provider,now)


def set_quota(db, provider, now, requests_per_hour, share_percent, *, concurrency=None, endpoints=None, worker_ceiling=None,
              plan: str | None=None, probe_minutes: int | None=None, first_retry_seconds: int | None=None,
              probe_window_minutes: int | None=None, probe_samples: int | None=None,
              probe_resume_percent: int | None=None, probe_pause_percent: int | None=None):
    if plan is not None:
        if provider!="twexapi" or not isinstance(plan,str) or plan not in twex.PLAN_RATES:
            raise ValueError("Choose a valid TwexAPI plan.")
        preset=twex.PLAN_RATES[plan]
        requests_per_hour=preset["requests_per_hour"]
        endpoints=preset["endpoints"].copy()

    def valid(value, maximum):
        return value is None or type(value) is int and 1 <= value <= maximum
    if (provider not in backend_lanes() or (provider not in QUOTA_PROVIDERS and share_percent)
            or not valid(requests_per_hour, backend_rates.MAX_HOURLY)
            or (worker_ceiling is not None and (provider not in backend_rates.ADAPTIVE
                or not valid(worker_ceiling, backend_rates.MAX_WORKERS)))
            or not valid(concurrency, backend_rates.worker_limit(provider))
            or type(share_percent) is not int or not 0 <= share_percent <= 100):
        raise ValueError("Invalid request capacity, concurrency or archive share.")
    old = quota_view(db, provider, now)
    allowed = old["rate"]["automatic"].get("endpoints", {})
    if endpoints is not None and (not isinstance(endpoints, dict) or any(
            k not in allowed or not valid(v, backend_rates.MAX_HOURLY) for k,v in endpoints.items())):
        raise ValueError("Invalid endpoint limit.")
    manual = dict(requests_per_hour=requests_per_hour, concurrency=concurrency, endpoints=endpoints or {})
    if plan is not None:
        manual["plan"]=plan
    for key,value,maximum in (("probe_minutes",probe_minutes,backend_rates.MAX_PROBE_MINUTES),
                              ("probe_window_minutes",probe_window_minutes,backend_rates.MAX_WINDOW_MINUTES),
                              ("probe_samples",probe_samples,backend_rates.MAX_PROBE_SAMPLES),
                              ("probe_resume_percent",probe_resume_percent,100),
                              ("probe_pause_percent",probe_pause_percent,100),
                              ("first_retry_seconds",first_retry_seconds,backend_rates.MAX_FIRST_RETRY_SECONDS)):
        if value is not None:
            if key not in old["rate"]["automatic"] or not valid(value,maximum):
                raise ValueError("Invalid backend retry or probe interval.")
            manual[key]=value
    thresholds = backend_rates.PROBE_DEFAULTS | manual
    if thresholds["probe_resume_percent"] >= thresholds["probe_pause_percent"]:
        raise ValueError("Resume probing below a lower error rate than the pause threshold.")
    if worker_ceiling is not None:
        manual["worker_ceiling"] = worker_ceiling
    config = rate_limits.configuration(db, provider, manual)
    hourly = config["requests_per_hour"]
    capacity = hourly if config["dynamic"] else min(hourly, old["provider_pacing_limit"])
    limit = capacity * share_percent // 100
    if share_percent and not limit:
        raise ValueError("Archive allocation is below one request per hour at the current provider pacing limit. Increase capacity or share, or set share to zero.")
    data = quota(db, provider, now)
    rate_limits.repace(data,old["archive_limit"],limit)
    data.update(requests_per_hour=hourly, share_percent=share_percent)
    with db:
        store_quota(db, data, settings_change=True)
        wake_waiters(db,provider,now)
        backend_rates.save(rate_limits.state_path(db), provider, manual)
    return quota_view(db, provider, now)


def live_attempt(db, provider, now, instance_id=None, endpoint=None, *, lookup=False, track_window=True):
    data = quota(db, provider, now)
    data["live_attempts"] += 1
    with db:
        store_quota(db, data)
        rate_limits.note_start(db,provider,instance_id,now,endpoint,share=data["share_percent"])
        if track_window and provider in ("twitter","twexapi") and instance_id is not None:
            ts.note_request(db,instance_id,now,live=True,provider=provider,lookup=lookup)


def reserve(db, provider, now, instance_id=None, endpoint=None, *, idle_slot=False):
    data = quota_view(db, provider, now, endpoint=endpoint, idle_slot=idle_slot)
    limit = data["archive_limit"]
    if not limit or data["available_at"] > stamp(now):
        return False
    data["archive_attempts"] += 1
    data["next_archive_at"] = stamp(now + timedelta(seconds=3600 / limit))
    with db:
        store_quota(db, data)
        rate_limits.note_start(db,provider,instance_id,now,endpoint,archive=True,share=data["share_percent"])
        if provider in ("twitter","twexapi") and instance_id is not None and endpoint!="lookup":
            ts.note_request(db, instance_id, now, provider=provider)
    return True


class ArchiveManager:
    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.db = scheduler.db
        self.library = scheduler.library
        self.clock = scheduler.clock
        self.save_seconds = {}
        self.flights = {}  # writer-only claims, never persisted as progress
        self.active_rows = {}  # borrowed by the writer to extend a running scan

    def _accept(self, adapter, state, result, provider):
        if provider not in backend_rates.ADAPTIVE or result[0] not in ("packet", "focal_packet"):
            return adapter.accept(state, result)
        start = time.monotonic()
        packet = adapter.accept(state, result)
        self.save_seconds[provider] = time.monotonic() - start
        return packet

    def row(self, instance_id, source_key):
        return self.db.execute("SELECT * FROM connector_archives WHERE instance_id=? AND source_key=?",
                               (instance_id, source_key)).fetchone()

    def recovering(self,instance_id,source_key):
        return self.db.execute("""SELECT 1 FROM connector_archives WHERE instance_id=? AND source_key=?
            AND status='running' AND json_type(state,'$.recovery')='object'""",(instance_id,source_key)).fetchone() is not None

    def _has_intake(self, instance_id, job_id, entry):
        if rid:=entry.get("admission",{}).get("request_id"):
            connector=self.scheduler._row(instance_id)
            params=("connector-"+connector["generation"],connector["collection"],rid)
            return self.db.execute("""SELECT 1 FROM requests WHERE actor=? AND collection=? AND id=?
                UNION ALL SELECT 1 FROM stage_requests WHERE actor=? AND collection=? AND id=?
                UNION ALL SELECT 1 FROM delivery_ext_intakes WHERE actor=? AND collection=? AND request_id=?""",
                params*3).fetchone() is not None
        return self.db.execute("""SELECT 1 FROM requests WHERE collection=
            (SELECT collection FROM connector_instances WHERE id=?) AND actor=? AND id=?""",
            (instance_id,"archive-"+job_id,history_request_id(entry))).fetchone() is not None

    def wait(self, instance_id, provider, now, endpoint=None):
        active=self.db.execute("""SELECT 1 FROM connector_archives WHERE instance_id=?
            AND status='running' LIMIT 1""",(instance_id,)).fetchone()
        if not active:
            return None
        quota=quota_view(self.db,provider,now,endpoint=endpoint)
        reason=quota["wait_reason"]
        if reason:
            # An overdue live poll must go first. Its dispatch and runtime
            # are unknown, so the sliding quota recheck is not an ETA.
            until=None if reason in {"live_poll_due","allocation_disabled","allocation_too_small"} else quota["available_at"]
            return {"reason":reason,"until":until}
        return None

    def live_busy(self, instance_id: str, source_key: str, now: datetime) -> bool:
        return self.db.execute("""SELECT 1 FROM connector_runtime r WHERE r.instance_id=?
            AND ((json_type(r.counts,'$.backend_leases') IS NULL AND coalesce(json_extract(r.counts,'$.selected_author'),?)=? AND r.lease_until>?)
                 OR EXISTS (SELECT 1 FROM json_each(r.counts,'$.backend_leases') l WHERE l.key=?
                     AND r.lease_until IS NOT NULL AND json_extract(l.value,'$.until')>?)
                 OR EXISTS (SELECT 1 FROM connector_batches b WHERE b.instance_id=r.instance_id
                    AND b.state IN ('writing','ready') AND json_extract(b.plan,'$.author')=?))""",
            (instance_id,source_key,source_key,stamp(now),source_key,stamp(now),source_key)).fetchone() is not None

    def _join_history(self,connector,definition,config,account,state):
        """Transfer the open backfill to the full scan before its first listing.

        Only the owner of a settled page may move its continuation. Never
        reassign a retained batch or mutate the checkpoint of a live lease.
        """
        if (state.get("joined") or state.get("search_until") or not account.enabled
                or ws.effective_initial(definition,account)[0]!="backfill"):
            return False
        key=ws.member_key(account)
        if self.live_busy(connector["id"],key,self.clock()):
            return False
        root=json.loads(connector["counts"])
        member=root["author_schedule"][key]
        ts.repair_backfill(member,config.recovery_history_limit)
        ts.split_legacy_history(member,config.recovery_history_limit,pending=True)
        window=member["counts"]["window"] or {}
        if member.get("window_begin") and window.get("reconcile"):
            return False
        retry=member.get("history_retry")
        initial=not member["last_completed_end"] and not member.get("shared_head")
        provider="twexapi" if config.uses_twex(account) else "twitter"
        positions=dict(member.get("backfill_positions",{}))
        if saved:=state.get("cursor"):
            owner="twexapi" if saved.startswith(twex.PREFIX) else "twitter"
            state.setdefault("profile_cursors",{})[owner]=saved
        # Old installations only have the last contiguous saved boundary.
        boundary=history_resume(config,account,member)
        if boundary and not state.get("restart_full"):
            positions.setdefault(provider,boundary)
        if retry or initial:
            begin=retry["begin"] if retry else stamp(ws.initial_floor(definition,account,member["created_at"]))
            end=retry["end"] if retry else member.get("window_end") or stamp(self.clock())
            # Transfer the listing position and live cutoff independently of
            # admission. An explicit archive-only job owns every remaining post.
            if state.get("explicit_processing") and not state["options"]["normal_processing"]:
                member.pop("shared_range",None)
            else:
                state["shared_backfill"]={"begin":begin,"end":end}
                member["shared_range"]=state["shared_backfill"]
            # Keep newer posts in live intake even if a full archive joins later.
            if not state["pages"]:
                state["anchor"]=end
            state["recent_pages"]=list(dict.fromkeys([*state.get("recent_pages",[]),*member.get("recent_pages",[])]))[-1024:]
            if retry:
                member.pop("history_retry")
                if member.get("window_begin") and window.get("history_retry"):
                    member.update(window_begin=None,window_end=None,cursor=encoded(ts.reset_cursor(json.loads(member["cursor"]))))
                if retry.get("cursor"):
                    name="twitter" if retry.get("free_resume") else "twexapi"
                    positions[name]={"cursor":retry["cursor"]["cursor"],"oldest":retry.get("reached_at")}
            if initial:
                cursor=json.loads(member["cursor"]) if member.get("cursor") else None
                if cursor and cursor.get("cursor"):
                    name="twexapi" if cursor["cursor"].startswith(twex.PREFIX) else "twitter"
                    positions[name]={"cursor":cursor["cursor"],"oldest":window.get("reached_at")}
                if resume:=member.pop("twex_resume",None):
                    positions["twexapi"]={"cursor":resume["cursor"]["cursor"],"oldest":resume.get("reached_at")}
                member.update(shared_head=end,backfill_end=end,window_begin=None,window_end=None,
                              due_at=stamp(self.clock()),
                              cursor=encoded(ts.reset_cursor(cursor)) if cursor else None)
                ts.recovered_range(member,begin,end,config.recovery_history_limit)
            member["backfill_positions"]=positions
            due=ws.schedule_due(config,root["author_schedule"],self.clock(),
                                pending=self.scheduler._pending_sources(connector["id"]))
            self.db.execute("UPDATE connector_runtime SET counts=?,due_at=? WHERE instance_id=?",
                            (encoded(root),due,connector["id"]))
        elif member.get("shared_range") and not state.get("explicit_processing"):
            # A cancelled scan can be started again with the original cutoff.
            state["shared_backfill"]=member["shared_range"]
        if not state.get("restart_full"):
            for name,position in positions.items():
                token=position.get("cursor")
                oldest=position.get("oldest")
                progress=state.get("oldest_at") or state.get("resumed_from")
                if name in state.get("profile_cursors",{}) and (not oldest or not progress
                        or datetime.fromisoformat(progress)<=datetime.fromisoformat(oldest)):
                    continue
                if token:
                    state.setdefault("profile_cursors",{})[name]=token
                if provider==name and (token or (position.get("exhausted") and oldest)):
                    # The transferred Twex frontier supersedes an older
                    # verification checkpoint left by an Fx fallback.
                    if name=="twexapi":
                        state.pop("verify_cursor",None)
                        state.pop("fallback_scan",None)
                    state.update(cursor=token,seen=[],exhausted=not token,resumed_from=oldest)
        state["joined"]=True
        return True

    def migrate_history(self,connector):
        """Hand off old X windows only at settled boundaries on the service writer."""
        definition,config,members,_=self.scheduler._watch_state(connector)
        now=stamp(self.clock())
        for account in config.accounts:
            key=ws.member_key(account)
            member=members[key]
            retry=member.get("history_retry")
            if (not account.enabled or member.get("protected") or
                    ws.effective_initial(definition,account)[0]!="backfill" or
                    not retry and (not member["window_begin"] or member["last_completed_end"] or member.get("shared_head"))):
                continue
            row=self.row(definition.id,key)
            existing=json.loads(row["state"]) if row else {}
            if existing.get("search_until") and row["status"] in ("running","paused"):
                continue
            if row and row["status"] in ("running","paused"):
                if existing.get("joined") or existing["pending"] or existing.get("prefetched"):
                    continue
                state=existing
            else:
                state=checkpoint(definition.kind,now,{})
                state["recovery_history"]=existing.get("recovery_history",[])
                state["quota_provider"]="twexapi" if config.uses_twex(account) else "twitter"
            if row and any(job[0]==row["job_id"] for job in self.flights):
                continue
            with self.db:
                if not self._join_history(self.scheduler._row(definition.id),definition,config,account,state):
                    continue
                status="running" if state is not existing else row["status"]
                if retry and retry.get("replay_pause"):
                    status="paused"
                    state["replay_pause"]=retry["replay_pause"]
                if state is existing:
                    self.db.execute("""UPDATE connector_archives SET state=?,status=?,revision=revision+1
                        WHERE instance_id=? AND source_key=?""",(encoded(state),status,definition.id,key))
                else:
                    state["options"]={"begin":state["shared_backfill"]["begin"],"normal_processing":True}
                    self.db.execute("INSERT OR REPLACE INTO connector_archives VALUES (?,?,?,1,?,?,?)",
                                    (definition.id,key,uuid4().hex,status,now,encoded(state)))

    def _restore_paused(self, row, state, now):
        """Finish a date range without advancing or restarting the suspended full archive."""
        parked = state["paused_archive"]
        checkpoint = parked["state"]
        checkpoint["recovery_history"] = state["recovery_history"]
        run=state["recovery"]
        if run.get("continue_history") and state.get("finished"):
            # Keep the opaque timeline positions untouched. A later search
            # starts before this interval even if it contained no posts.
            checkpoint["searched_to"]=run["begin"]
            for key,count in state["counts"].items():
                checkpoint["counts"][key]=checkpoint["counts"].get(key,0)+count
            if state.get("oldest_at"):
                checkpoint["oldest_at"]=min(filter(None,(checkpoint.get("oldest_at"),state["oldest_at"])),
                                            key=datetime.fromisoformat)
            if checkpoint.get("options",{}).get("begin")==run["begin"]:
                checkpoint.update(target_reached=True,finished=True)
                parked["status"]="completed"
        self.db.execute("""UPDATE connector_archives SET job_id=?,revision=?,status=?,due_at=?,state=?
            WHERE instance_id=? AND source_key=? AND job_id=? AND revision=?""",
            (parked["job_id"], parked["revision"] + 1, parked.get("status","paused"), now, encoded(checkpoint),
             row["instance_id"], row["source_key"], row["job_id"], row["revision"]))

    def _search_buffer(self, instance_id, fields, config, account, budget, now, blocked):
        """Project the independent listing position without exposing buffered evidence."""
        begin,end,exhausted,probe,size=(fields.pop(key) for key in
            ("tail_begin","tail_end","tail_end_of_window","tail_probe","queued_bytes"))
        retry=fields.pop("prefetch_retry")
        run=fields["search"]
        if not run or not config:
            return
        publication=archive_account(account,fields["options"])
        limit=config.archive_buffer_pages
        queued=fields["queued_pages"]
        enabled=config.uses_twex(publication) and publication.include_thread and limit>1
        if not (enabled or queued):
            return
        used=int(bool(fields["pending"]))+queued
        buffer=fields["search_buffer"]={"used":used,"limit":limit,"window_begin":begin,"window_end":end}
        if fields["status"]!="running":
            reason=fields["status"]
        elif fields["pagination_pause"]:
            reason="pagination_paused"
        elif fields["throughput"]["listing"]:
            reason="fetching"
        elif not enabled or fields["prefetch_failed"] or fields["needs_join_date"]:
            reason="draining"
        elif retry and retry>stamp(now):
            reason="waiting"
            buffer["wait"]={"reason":"archive_retry","until":retry,"backend":"twexapi","endpoint":"search"}
        elif exhausted and datetime.fromisoformat(begin or run["window_begin"])<=datetime.fromisoformat(run["begin"]):
            reason="target"
        elif blocked and blocked["reason"]=="staging_capacity":
            reason="staging_capacity"
        elif not fields["pending"]:
            reason="processing" if used else "next"
        elif used-int(bool(probe))>=limit:
            reason="full"
        elif not config.can_buffer(publication,used-int(bool(probe)),size or 0,budget,archive=True):
            reason="byte_limit"
        elif (route:=TwitterHistory.quota_route(config,publication,self.library.installation.state))!="twexapi":
            reason=route
        elif pause:=self.wait(instance_id,"twexapi",now,"search"):
            reason="waiting"
            buffer["wait"]=pause
        else:
            reason="confirm" if probe else "ready"
        buffer["state"]=reason

    def view(self, instance_id, source_key, wait=None, *, config=None, account=None, budget=None):
        # Status polling must not load or serialize the private checkpoint's
        # potentially large pending timeline/API bytes on every refresh.
        row = self.db.execute("""SELECT job_id,revision,status,due_at,
            json_extract(state,'$.last_backend') AS last_backend,
            json_extract(state,'$.fallback_reason') AS fallback_reason,
            json_extract(state,'$.fallback_error') AS fallback_error,
            json_extract(state,'$.quota_provider') AS quota_provider,
            json_extract(state,'$.quota_endpoint') AS quota_endpoint,
            json_extract(state,'$.anchor') AS started_at,
            json_extract(state,'$.last_step_at') AS last_step_at,
            json_extract(state,'$.last_control') AS last_control,
            json_extract(state,'$.paused_at') AS paused_at,
            json_type(state,'$.cursor')='text' AS has_cursor,
            json_extract(state,'$.checkpoint_retained') AS checkpoint_retained,
            json_extract(state,'$.oldest_at') AS oldest_at,
            json_extract(state,'$.last_page') AS last_page,
            json_extract(state,'$.resumed_from') AS resumed_from,
            json_extract(state,'$.searched_to') AS searched_to,
            json_extract(state,'$.restored_backfill') AS restored_backfill,
            json_extract(state,'$.replay_pause') AS replay_pause,
            json_extract(state,'$.replay_page') AS replay_page,
            json_extract(state,'$.pagination_pause') AS pagination_pause,
            json_extract(state,'$.narrowed_search') AS narrowed_search,
            json_extract(state,'$.options') AS options,
            json_extract(state,'$.target_reached') AS target_reached,
            json_extract(state,'$.search_until') IS NOT NULL AS dated,
            json_extract(state,'$.shared_backfill') AS shared_backfill,
            json_extract(state,'$.recovery') AS recovery,
            json_extract(state,'$.search') AS search,
            coalesce(json_extract(state,'$.account_joined'),json_extract(state,'$.paused_archive.state.account_joined'),
                     json_extract(state,'$.paused_archive.state.options.joined_at')) AS account_joined,
            coalesce(json_extract(state,'$.join_estimated'),json_extract(state,'$.paused_archive.state.join_estimated'),0) AS join_estimated,
            json_extract(state,'$.needs_join_date') AS needs_join_date,
            json_type(state,'$.paused_archive') IS NOT NULL AS has_paused_archive,
            json_extract(state,'$.recovery_history') AS recovery_history,
            json_type(state,'$.verify_cursor') IS NOT NULL AS verification_pending,
            json_extract(state,'$.cursor_restarted') AS cursor_restarted,
            json_extract(state,'$.counts') AS counts,
            json_extract(state,'$.last_error') AS last_error,
            json_array_length(state,'$.pending') AS pending,
            coalesce(json_array_length(state,'$.prefetched'),0) AS queued_pages,
            (SELECT coalesce(sum(json_array_length(state,p.fullkey||'.pending')),0)
                FROM json_each(state,'$.prefetched') p) AS queued_items,
            json_extract(state,'$.prefetched[#-1].search.window_begin') AS tail_begin,
            json_extract(state,'$.prefetched[#-1].search.window_end') AS tail_end,
            coalesce(json_extract(state,'$.prefetched[#-1].exhausted'),json_extract(state,'$.exhausted')) AS tail_end_of_window,
            json_extract(state,'$.prefetched[#-1].empty_probe') AS tail_probe,
            CASE WHEN json_type(state,'$.search')='object' THEN length(json_extract(state,'$.prefetched')) END AS queued_bytes,
            json_extract(state,'$.prefetch_failed') AS prefetch_failed,
            json_extract(state,'$.prefetch_retry.until') AS prefetch_retry,
            coalesce(json_extract(state,'$.paid_retries'),0) AS paid_retries,
            json_extract(state,'$.pending[0].id') AS pending_id,
            json_extract(state,'$.pending[0].request_id') AS pending_request_id,
            json_extract(state,'$.pending[0].admission.request_id') AS pending_admission_id,
            json_extract(state,'$.waiting_for_staging') AS waiting_for_staging,
            coalesce(json_extract(state,'$.waiting_for_quota'),0) AS waiting_for_quota,
            coalesce(json_extract(state,'$.pages'),0) AS pages,
            coalesce(json_extract(state,'$.focal_only'),0) AS focal_only,
            coalesce(json_extract(state,'$.skipped_failed'),0) AS skipped_failed
            FROM connector_archives WHERE instance_id=? AND source_key=?""",
            (instance_id,source_key)).fetchone()
        if row is None:
            return None
        fields=dict(row)
        fields["last_control"]=json.loads(fields["last_control"] or "null")
        fields["has_cursor"]=bool(fields["has_cursor"])
        fields["can_restore"]=(row["status"]=="cancelled" and not row["recovery"] and
                               instance_id.endswith("-twitter") and (not row["dated"] or bool(row["search"])))
        if row["status"]=="paused" and not fields["paused_at"]:
            fields["paused_at"]=fields["last_step_at"] if row["replay_pause"] or row["last_error"] else None
        fields["options"]=json.loads(fields["options"] or "{}")
        fields["last_page"]=json.loads(fields["last_page"]) if fields["last_page"] else None
        fields["replay_page"]=json.loads(fields["replay_page"]) if fields["replay_page"] else None
        for key in ("pagination_pause","narrowed_search"):
            fields[key]=json.loads(fields[key]) if fields[key] else None
        if fields["target_reached"]:
            fields["pending"]=0
            fields["queued_items"]=0
        fields["shared_backfill"]=json.loads(fields["shared_backfill"]) if fields["shared_backfill"] else None
        fields["recovery"]=json.loads(fields["recovery"]) if fields["recovery"] else None
        fields["search"]=json.loads(fields["search"]) if fields["search"] else None
        if fields["pagination_pause"] and config and account:
            publication=archive_account(account,fields["options"])
            if fields["recovery"]:
                publication=publication.model_copy(update={"backend":"twexapi"})
            fields["pagination_pause"]["thread_policy"]=config.lookup_policy(publication)
        fields["recovery_history"]=json.loads(fields["recovery_history"] or "[]")
        if row["status"]=="paused" and fields["replay_pause"] and fields["options"].get("method")!="search":
            fields["search_before"]=stalled_boundary(fields)
        pending_id=fields.pop("pending_id")
        pending_request_id=fields.pop("pending_request_id")
        pending_admission_id=fields.pop("pending_admission_id")
        if (fields["recovery"] or fields["options"].get("method")=="search") and not row["pending"] and wait and wait["reason"] in {"live_poll_active","live_batch"}:
            wait=None
        now=self.clock()
        provider=fields.pop("quota_provider")
        endpoint=fields.pop("quota_endpoint")
        if not fields["waiting_for_quota"]:
            endpoint=None
        if fields["fallback_error"]:
            fields["fallback_error"]=current_http_reference(json.loads(fields["fallback_error"]),now)
        if (fields["search"] and row["pending"] and not fields["waiting_for_quota"] and
                (not wait or wait["reason"] not in {"live_batch","live_poll_active"})):
            # The previous backend may be idle while a post is being saved.
            wait=None
        elif ((provider=="twexapi" or endpoint) and row["status"]=="running"
                and (not wait or wait["reason"] not in {"live_batch","live_poll_active"})):
            wait=self.wait(instance_id,provider,now,endpoint)
        # A live lease or batch for this source prevents its archive step. Other waits apply to
        # the first listing or a step that has already tried to reserve quota.
        blocking=wait if wait and row["status"]=="running" and (
            wait["reason"] in {"live_poll_active","live_poll_due","live_batch"} or row["waiting_for_quota"]
            or not row["last_error"] and not row["pages"] and not row["pending"]
        ) else None
        if blocking and provider in ("twitter","twexapi") and blocking["reason"] not in {"live_poll_active","live_batch"}:
            blocking={**blocking,"backend":"twexapi" if provider=="twexapi" else "fxtwitter"}
            if endpoint:
                blocking["endpoint"]=endpoint
        if (row["status"]=="running" and row["last_error"] and not row["waiting_for_quota"]
                and row["due_at"]>stamp(now)):
            blocking={"reason":"archive_retry","until":row["due_at"]}
        if (row["status"]=="running" and not blocking and not row["pending"] and not row["queued_pages"]
                and (row["prefetch_retry"] or "")>stamp(now)):
            blocking={"reason":"archive_retry","until":row["prefetch_retry"]}
        if (capacity:=fields.pop("waiting_for_staging")) and row["status"]=="running":
            blocking={"reason":"staging_capacity","until":row["due_at"]}
            if isinstance(capacity,str):  # Older checkpoints stored only a flag.
                blocking["capacity"]=json.loads(capacity)
        if instance_id.endswith("-twitter"):
            fields["throughput"]=self.scheduler.live_polls.traffic(row["job_id"])
        self._search_buffer(instance_id,fields,config,account,budget,now,blocking)
        error=current_http_reference(json.loads(row["last_error"]),now) if row["last_error"] else None
        if (error and error.get("code")=="budget_exceeded" and
                (error.get("detail") or "").startswith(("Archive page limit reached (","Historical publication page limit reached."))):
            error={**error,"code":"legacy_archive_limit","detail":"Resume archive to continue from the saved cursor."}
        if error and error.get("code")=="budget_exceeded" and (error.get("detail") or "").startswith("Historical tweet request limit reached."):
            error={**error,"code":"legacy_lookup_limit","detail":"Resume archive to continue with the saved responses."}
        return {**fields, "counts":json.loads(row["counts"]),
                "last_error":error,
                "waiting_for_quota":bool(row["waiting_for_quota"]),
                "wait":blocking,
                "can_skip":bool(row["status"]=="paused" and row["last_error"] and pending_id is not None
                                and not self._has_intake(instance_id,row["job_id"],
                                    {"id":pending_id,"request_id":pending_request_id,"admission":{"request_id":pending_admission_id}}))}

    def remove_missing(self, instance_id, config):
        keys = {ws.member_key(a) for a in config.accounts}
        for row in self.db.execute("SELECT source_key FROM connector_archives WHERE instance_id=?", (instance_id,)).fetchall():
            if row["source_key"] not in keys:
                self.db.execute("DELETE FROM connector_archives WHERE instance_id=? AND source_key=?",
                                (instance_id, row["source_key"]))

    def new_settings(self,kind,options,now):
        settings=archive_settings(kind,options,now)
        if kind=="twitter":
            ready=twex.configured(self.library.installation.state)
            settings.setdefault("method","search" if ready and not settings["backend"] else "timeline")
            if settings["method"]=="search" and not ready:
                raise Conflict("Add a TwexAPI key in Settings → Credentials or choose timeline pagination.")
        return settings

    def start_new(self, definition, config, existing, now):
        """Called in the configuration transaction, only for newly added sources."""
        for account in config.accounts:
            key=ws.member_key(account)
            if key in existing or account.initial_archive is None:
                continue
            options=self.new_settings(definition.kind,account.initial_archive,now)
            state=checkpoint(definition.kind,now,options)
            if definition.kind=="twitter":
                state.update(joined=True,quota_provider="twexapi" if config.uses_twex(
                    archive_account(account,options)) else "twitter")
            self.db.execute("INSERT INTO connector_archives VALUES (?,?,?,1,'running',?,?)",
                            (definition.id,key,uuid4().hex,now,encoded(state)))

    def _update(self,row,kind,options,now):
        if not row or row["status"] not in ("running","paused","completed") or options is None:
            raise Conflict("Select an existing historical archive to edit.")
        state=json.loads(row["state"])
        if state.get("recovery") or (state.get("search_until") and not state.get("search")):
            raise Conflict("A dated search has a fixed range.")
        previous=state.get("options",{})
        old_method=previous.get("method","timeline")
        options=ArchiveOptions.model_validate(options)
        if options.method=="search" and old_method=="timeline":
            # A method-only switch keeps the original scope, routing and processing.
            options={**previous,**options.model_dump(exclude_unset=True)}
        settings=archive_settings(kind,options,state["anchor"])
        if kind=="twitter":
            settings.setdefault("method",old_method)
        switching=settings.get("method",old_method)!=old_method
        if switching:
            if row["status"]=="running":
                raise Conflict("Pause the archive before switching to dated search.")
            if old_method=="search":
                raise Conflict("A search cursor cannot resume timeline pagination. Keep this archive on dated search.")
            if not twex.configured(self.library.installation.state):
                raise Conflict("Add a TwexAPI key in Settings → Credentials before switching to search.")
            state["quota_provider"]="twexapi"
            for key in ("replay_pause","replay_page","pagination_pause","waiting_for_quota","quota_route","quota_endpoint","empty_probe",
                        "confirm_empty","retry_fx","fallback_scan","fallback_reason","fallback_error","check_profile",
                        "retry_page","balance_checked","cursor_restarted","verification_retry","prefetch_failed","prefetch_retry"):
                state.pop(key,None)
        if previous.get("joined_at"):
            settings["joined_at"]=previous["joined_at"]
        begin=settings["begin"]
        floor=previous.get("begin")
        if state.get("needs_join_date"):
            floor=state["search"]["begin"]
        if begin and not floor and kind=="twitter":
            if row["status"]=="running":
                raise Conflict("Pause the archive before changing the full history target.")
            # The old backfill dates control processing, not the archive target.
            # Preserve the current paid search query and any retained items.
            edges=[state.get("oldest_at"),state.get("resumed_from"),state.get("searched_to"),
                   (state.get("search") or {}).get("window_begin")]
            if ahead:=state.get("prefetched"):
                edges.append((ahead[-1].get("search") or {}).get("window_begin"))
            if any(edge and datetime.fromisoformat(begin)>datetime.fromisoformat(edge) for edge in edges):
                raise Conflict("Choose an archive start on or before the saved position and all retained search windows.")
        elif begin and (not floor or begin>floor):
            raise Conflict("An archive can only be extended to an earlier date or all history.")
        if settings["normal_processing"]!=previous.get("normal_processing",False):
            raise Conflict("Processing is fixed for this archive. Start a new archive to change it.")
        status=row["status"]
        if state.get("search") and (begin!=floor or state.get("needs_join_date")):
            if status=="running":
                raise Conflict("Pause the search before extending its date range.")
            if begin or settings.get("joined_at") or state.get("account_joined"):
                state["search"]["begin"]=begin or settings.get("joined_at") or state["account_joined"]
                state.pop("needs_join_date",None)
            else:
                state["needs_join_date"]=True
        if status=="completed":
            # An exhausted provider can stop well before the chosen date.
            exhausted=switching and not state.get("target_reached") and (state.get("oldest_at") or state.get("resumed_from"))
            if not exhausted and (not state.get("target_reached") or begin==floor):
                raise Conflict("This archive has no earlier continuation to resume.")
            state.pop("target_reached",None)
            state.pop("finished",None)
            status="paused"
        state["options"]=settings
        state["last_control"]={"action":"archive_update","at":now}
        # A routing change can release a quota wait. Editing a date must
        # not wake a running job early from an unrelated failure backoff.
        due=row["due_at"]
        if state.get("waiting_for_quota") and any(
                settings.get(key)!=previous.get(key) for key in ("backend","hybrid_threads")):
            for field in ("waiting_for_quota","quota_route","quota_endpoint"):
                state.pop(field,None)
            due=now
        self.db.execute("""UPDATE connector_archives SET revision=revision+1,status=?,due_at=?,state=?
            WHERE instance_id=? AND source_key=?""",(status,due,encoded(state),row["instance_id"],row["source_key"]))
        return settings

    def control(self, actor, instance_id, source_key, action, revision, generation, archive_revision, job_id, *, archive_range=None, archive_options=None):
        connector = self.scheduler._row(instance_id)
        self.scheduler._owner(actor, connector["collection"])
        if connector["config_revision"] != revision or connector["generation"] != generation:
            raise Conflict("Connector changed; refresh before changing archival.")
        if json.loads(connector["definition"])["kind"] not in PROVIDERS:
            raise ValueError("Historical archival is not supported for this source.")
        definition, config, members, _ = self.scheduler._watch_state(connector)
        source_key = ws.watch_key(source_key, definition.kind)
        if definition.kind not in PROVIDERS or source_key not in {ws.member_key(a) for a in config.accounts}:
            raise ValueError("Historical archival is not supported for this source.")
        row = self.row(instance_id, source_key)
        if ((row is None and (archive_revision is not None or job_id is not None)) or
                (row is not None and (row["revision"] != archive_revision or row["job_id"] != job_id))):
            raise Conflict("Archive changed; refresh before changing archival.")
        now = stamp(self.clock())
        if (definition.kind=="twitter" and members[source_key].get("protected")
                and action not in ("archive_cancel","archive_pause","archive_restore")):
            raise Conflict("Protected account. Use Poll now to check for public access first.")
        if (archive_range is not None)!=(action=="archive_start_range") or (archive_range and definition.kind!="twitter"):
            raise ValueError("Date ranges require a new X archive.")
        if action=="archive_resume" and archive_options is not None and definition.kind!="twitter":
            raise ValueError("Only an X archive can resume with an account creation date.")
        with self.db:
            if action=="archive_update":
                settings=self._update(row,definition.kind,archive_options,now)
            elif action=="archive_resume_backfill" and definition.kind=="twitter":
                root=json.loads(connector["counts"])
                member=root["author_schedule"][source_key]
                retry=member.get("history_retry",{})
                signature=retry.pop("replay_pause",None)
                if not signature or self.live_busy(instance_id,source_key,self.clock()):
                    raise Conflict("Wait for the current poll to finish or refresh the backfill.")
                retry.pop("blocked",None)
                member["recent_pages"]=[s for s in member.get("recent_pages",[]) if not s.endswith(":"+signature)]
                member["due_at"]=now
                self.db.execute("UPDATE connector_runtime SET counts=?,due_at=? WHERE instance_id=?",
                                (encoded(root),now,instance_id))
            elif action == "archive_start" or (action in ("archive_start_full","archive_start_older","archive_start_range") and definition.kind=="twitter"):
                previous = json.loads(row["state"]) if row else {}
                suspend = (action == "archive_start_range" and row and (row["status"] in {"paused","cancelled"} or
                           row["status"]=="completed" and previous.get("target_reached"))
                           and not previous.get("recovery") and "paused_archive" not in previous)
                if row and row["status"] in {"running", "paused"} and not suspend:
                    raise Conflict("An archive already exists; resume or cancel it first.")
                options=(self.new_settings(definition.kind,archive_options,now)
                         if action in ("archive_start","archive_start_full") else archive_settings(definition.kind,None,now))
                state=checkpoint(definition.kind,now,options)
                state["last_control"]={"action":action,"at":now}
                if definition.kind=="twitter":
                    state["explicit_processing"]=archive_options is not None and (
                        "normal_processing" in ArchiveOptions.model_validate(archive_options).model_fields_set)
                    account=next(a for a in config.accounts if ws.member_key(a)==source_key)
                    account=archive_account(account,options)
                    state["quota_provider"]="twexapi" if config.uses_twex(account) else "twitter"
                    member=members[source_key]
                    resume=history_resume(config,account,member)
                    if options.get("method")=="search" and action=="archive_start":
                        # Search consumes a date, never a foreign timeline token.
                        boundary=member.get("history_boundary") or {}
                        if boundary.get("oldest") and (not account.include_reposts or boundary.get("include_reposts")):
                            state["resumed_from"]=boundary["oldest"]
                        elif ("history_boundary" not in member and member.get("last_completed_end")
                              and ws.effective_initial(definition,account)[0]=="backfill"):
                            state["resumed_from"]=legacy_backfills(self.db,connector).get(source_key)
                    if row:
                        state["recovery_history"]=previous.pop("recovery_history",[])[:config.recovery_history_limit]
                    if suspend:
                        state["paused_archive"] = {"job_id": row["job_id"], "revision": row["revision"],
                                                   "state": previous, "status":row["status"]}
                    if action=="archive_start_range":
                        if not twex.configured(self.library.installation.state):
                            raise Conflict("Add a TwexAPI key in Settings → Credentials before starting a dated archive.")
                        try:
                            begin,end=(datetime.fromisoformat(archive_range[k]) for k in ("begin","end"))
                            if begin.utcoffset() is None or end.utcoffset() is None:
                                raise ValueError
                            begin,end=stamp(begin),min(now,stamp(end))
                        except (ValueError,OverflowError) as exc:
                            raise ValueError("Enter valid start and end dates with a time zone.") from exc
                        if begin>=end or begin<"2006-01-01":
                            raise ValueError("Choose a past range beginning in 2006 or later.")
                        state.update(quota_provider="twexapi",search_until=ceil(datetime.fromisoformat(end).timestamp()),
                            search_since=int(datetime.fromisoformat(begin).timestamp()),search_reposts=archive_range["include_reposts"],
                            recovery={**archive_range,"begin":begin,"end":end,"scanned":0,"estimated_credits":0})
                        if archive_range.get("continue_history"):
                            if not suspend or row["status"]!="paused" or end!=stalled_boundary(previous):
                                raise Conflict("The stalled archive position changed. Refresh the source and try again.")
                            original=previous.get("options",{})
                            if original.get("begin") and begin<original["begin"]:
                                raise Conflict("Choose a date inside this archive or extend the archive first.")
                            if (archive_range.get("normal_processing",False)!=original.get("normal_processing",False)
                                    or archive_range["include_reposts"]!=account.include_reposts
                                    or not archive_range["include_replies"]):
                                raise Conflict("The source or archive settings changed. Refresh before continuing.")
                            state["options"]["hybrid_threads"]=original.get("hybrid_threads")
                            if previous.get("shared_backfill"):
                                state["shared_backfill"]=previous["shared_backfill"]
                                state["recovery"]["by_date"]=not original.get("normal_processing",False)
                            state["recovery"].update(empty_ends=0,reused_intervals=0,source_replies=account.include_replies)
                            search_window(state,datetime.fromisoformat(end))
                    if action=="archive_start_older":
                        member=members[source_key]
                        oldest=legacy_backfills(self.db,connector).get(source_key)
                        if (not oldest or not config.uses_twex(account) or "history_boundary" in member
                                or not member["last_completed_end"]
                                or ws.effective_initial(definition,account)[0]!="backfill"):
                            raise Conflict("No saved X backfill is available for dated search.")
                        # Include the boundary second to cover timestamps shared by multiple statuses.
                        state.update(search_until=int(datetime.fromisoformat(oldest).timestamp())+1,
                                     search_reposts=account.include_reposts,
                                     resumed_from=oldest)
                    if action=="archive_start_full":
                        state["restart_full"]=True
                    if resume and action=="archive_start":
                        state.update(cursor=resume["cursor"],exhausted=resume["exhausted"],
                                     resumed_from=resume["oldest"])
                    self._join_history(connector,definition,config,account,state)
                self.db.execute("INSERT OR REPLACE INTO connector_archives VALUES (?,?,?,1,'running',?,?)",
                                (instance_id, source_key, uuid4().hex, now, encoded(state)))
            else:
                transitions = {"archive_pause": ("running", "paused"),
                               "archive_resume": ("paused", "running"),
                               "archive_restore": ("cancelled", "paused"),
                               "archive_skip": ("paused", "running"),
                               "archive_cancel": (("running", "paused"), "cancelled")}
                before, after = transitions[action]
                if row is None or row["status"] not in ((before,) if isinstance(before, str) else before):
                    raise Conflict("Archive is not in the required state; refresh.")
                state = json.loads(row["state"])
                # A regular X archive owns its cursor and already paid pages.
                # Ending a date recovery instead returns to the parked archive.
                retainable=definition.kind=="twitter" and not state.get("recovery") and (
                    "search_until" not in state or state.get("search"))
                if action=="archive_restore" and not retainable:
                    raise Conflict("Only a cancelled X archive can restore its checkpoint.")
                if retainable and action=="archive_cancel" and row["status"]!="running":
                    raise Conflict("This archive has already paused. Its checkpoint is unchanged.")
                state["last_control"]={"action":"archive_retry" if action=="archive_resume" and
                                       state.get("replay_pause") and not state.get("search_until") else action,"at":now}
                if action=="archive_pause":
                    state["paused_at"]=now
                if after=="running":
                    state.pop("paused_at",None)
                if action=="archive_resume" and definition.kind=="twitter":
                    if archive_options is not None:
                        hint=ArchiveOptions.model_validate(archive_options)
                        settings=state.get("options",{})
                        if (hint.model_fields_set!={"joined_at"} or not hint.joined_at or settings.get("begin") or state.get("recovery")
                                or settings.get("method")!="search" or settings.get("joined_at")
                                or state.get("search") and not state.get("needs_join_date")):
                            raise Conflict("Only a missing creation date can be supplied on resume.")
                        settings["joined_at"]=archive_settings("twitter",hint,state["anchor"])["joined_at"]
                    account=next(a for a in config.accounts if ws.member_key(a)==source_key)
                    account=archive_account(account,state.get("options",{}))
                    self._join_history(connector,definition,config,account,state)
                    if config.uses_twex(account):
                        repair_empty_history(state,members[source_key])
                    if state.get("last_error"):
                        state.pop("empty_probe",None)
                    # A manual pause during a drain must not release the failed
                    # cursor when the operator resumes the buffered work.
                    signature=None
                    if state.get("replay_pause") and settle_pagination(state,now)=="paused":
                        signature=state.pop("replay_pause",None)
                        state.pop("replay_page",None)
                        state.pop("pagination_pause",None)
                    # Retry the same dated query with its duplicate guard intact,
                    # even if the provider rotates the advertised continuation.
                    if (signature and signature not in ("empty_pages","cursor_rejected")
                            and not state.get("search") and not state.get("recovery")):
                        state["recent_pages"]=[s for s in state.get("recent_pages",[]) if not s.endswith(":"+signature)]
                    for field in ("balance_checked","retry_fx","fallback_scan","cursor_restarted"):
                        state.pop(field,None)
                if action in {"archive_skip","archive_cancel"}:
                    affected=state["pending"][:1] if action=="archive_skip" else [
                        e for p in (state,*state.get("prefetched",())) for e in p["pending"]]
                    ids=[entry["admission"]["request_id"] for entry in affected if entry.get("admission")]
                    if ids:
                        classifier.cancel_pending(self.db,definition.collection,"connector-"+generation,self.clock(),request_ids=ids)
                if action=="archive_skip":
                    if not state["pending"] or not state.get("last_error"):
                        raise Conflict("Only a failed pending post can be skipped.")
                    if self._has_intake(instance_id,row["job_id"],state["pending"][0]):
                        raise Conflict("This post has a saved or pending intake. Resolve the intake or identity conflict and resume instead of skipping it.")
                    entry=state["pending"].pop(0)
                    pipeline.advance_frontier(state)
                    state["counts"]["skipped"]+=1
                    state["skipped_failed"]=state.get("skipped_failed",0)+1
                    oldest=state.get("oldest_at")
                    if oldest is None or datetime.fromisoformat(entry["date"])<datetime.fromisoformat(oldest):
                        state["oldest_at"]=entry["date"]
                if after == "cancelled":
                    if state.get("recovery"):
                        finish_recovery(state,after,now,config.recovery_history_limit)
                    if retainable:
                        # Revision fencing stops workers. Keep the bounded queue
                        # with its cursor so restoring cannot skip paid items.
                        state["checkpoint_retained"]=True
                    else:
                        state["pending"] = []
                        state.pop("buffered", None)
                        state.pop("prefetched",None)
                        state.pop("prefetch_failed",None)
                        state.pop("prefetch_retry",None)
                if after in {"running","cancelled"}:
                    state.pop("last_error", None)
                    state.pop("waiting_for_quota",None)
                    state.pop("waiting_for_staging",None)
                    state.pop("retry_failures",None)
                if after == "cancelled" and "paused_archive" in state:
                    self._restore_paused(row, state, now)
                else:
                    self.db.execute("""UPDATE connector_archives SET revision=revision+1,status=?,due_at=?,state=?
                        WHERE instance_id=? AND source_key=?""", (after, now, encoded(state), instance_id, source_key))
        if action=="archive_update":
            # A date extension or routing edit does not invalidate a paid
            # response in flight. Carry only its exact prior revision over
            # the edit. Pause, cancellation and removal remain hard fences.
            for active in self.active_rows.values():
                if active["job_id"]==job_id and active["revision"]==archive_revision:
                    active["revision"]+=1
                    active["updated_options"]=settings
        return self.scheduler._view(self.scheduler._row(instance_id))

    def _record_history(self,row,state):
        root=json.loads(self.scheduler._row(row["instance_id"])["counts"])
        member=root["author_schedule"][row["source_key"]]
        if twitter_coverage.settle_archive(member,state):
            self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(encoded(root),row["instance_id"]))

    def _apply_coverage(self,row,state,config):
        run=state["recovery"]
        account=next(a for a in config.accounts if ws.member_key(a)==row["source_key"])
        if (state.get("skipped_failed") or (account.include_replies and not run["include_replies"])
                or (account.include_reposts and not run["include_reposts"])):
            return
        root=json.loads(self.scheduler._row(row["instance_id"])["counts"])
        member=root["author_schedule"][row["source_key"]]
        twitter_coverage.record(member,"recovered",run["begin"],run["end"])
        if run.get("continue_history"):
            self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(encoded(root),row["instance_id"]))
            return
        ts.repair_backfill(member,config.recovery_history_limit)
        shortfall=member.get("history_shortfall")
        if shortfall and run["begin"]<=shortfall["begin"] and run["end"]>=shortfall["end"]:
            member.pop("history_shortfall")
        if member.get("verify_since") and not (member.get("window_begin") and member["counts"]["window"].get("reconcile")):
            ts.recovered_range(member,run["begin"],run["end"],config.recovery_history_limit)
        self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(encoded(root),row["instance_id"]))

    def _record_cadence(self,row,adapter):
        if not isinstance(adapter,TwitterHistory) or not adapter.sample_times:
            return
        root=json.loads(self.scheduler._row(row["instance_id"])["counts"])
        member=root["author_schedule"][row["source_key"]]
        twitter_freshness.add_history(member.setdefault("freshness",{}),adapter.sample_times)
        self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(encoded(root),row["instance_id"]))

    def _background(self, row, adapter, slot, result, live, error=None, settled=None):
        # No writer suspension between re-reading the checkpoint and committing.
        current=self.row(row["instance_id"],row["source_key"])
        latest=json.loads(current["state"])
        if slot==pipeline.PAGE:
            prior=latest.pop("prefetch_retry",{})
            if result is not None:
                adapter.accept(latest,result)
            elif _transient(error):
                # A throttle already set the shared provider cooldown. Other
                # failures delay just this cursor, leaving paid posts runnable.
                if not (isinstance(error,HTTPError) and error.code==429):
                    failures=min(16,prior.get("failures",0)+1)
                    until=_twitter_retry(self.db,adapter.prefetch_backend,error,self.clock(),failures)
                    latest["prefetch_retry"]=dict(until=until,failures=failures)
            else:
                latest["prefetch_failed"]=(f"HTTP {error.code}" if isinstance(error,HTTPError) else
                                           "invalid timeline response" if isinstance(error,ValueError) else
                                           "Lookahead interrupted. Retrying in order.")
        else:
            pipeline.accept_lookup(adapter,latest,slot,result,live.last_failure,settled)
            if settled:
                self.scheduler.live_polls.archive_post(row["job_id"])
        latest["last_step_at"]=stamp(self.clock())
        status=current["status"]
        prior_retry=latest.get("narrowed_search")
        if status=="running" and latest.get("replay_pause"):
            status=settle_pagination(latest,latest["last_step_at"])
        if status=="paused":
            latest.setdefault("paused_at",latest["last_step_at"])
        with self.db:
            self._record_cadence(row,adapter)
            # A lookup can finish saving the last item after its buffered
            # page becomes current. Commit its progress with the saved count.
            if settled and pipeline.advance_frontier(latest):
                self._record_history(row,latest)
            self.db.execute("""UPDATE connector_archives SET status=?,due_at=?,state=?
                WHERE instance_id=? AND source_key=? AND job_id=? AND revision=?""",
                (status,_page_due(latest,current["due_at"]),encoded(latest),
                 row["instance_id"],row["source_key"],row["job_id"],row["revision"]))
        diagnostic={}
        if error:
            from .scheduler import _poll_error_code
            diagnostic=dict(code=_poll_error_code(error),phase="request",
                            detail="Archive lookahead failed. The pending item will retry in order.",
                            **(live.last_failure or {}))
        if slot==pipeline.PAGE:
            if error and _transient(error):
                diagnostic["detail"]="Page fetch failed. Retained posts can continue while the same page waits for retry."
                if retry:=latest.get("prefetch_retry"):
                    diagnostic["due_at"]=retry["until"]
            if latest.get("replay_pause"):
                diagnostic["replay_pause"]=latest["replay_pause"]
            elif latest.get("narrowed_search")!=prior_retry:
                diagnostic["narrowed_search"]=latest["narrowed_search"]
            elif result and result[0]=="prefetch" and not latest.get("prefetch_failed"):
                diagnostic["buffered"]=True
                diagnostic["queued_pages"]=len(latest["prefetched"])
        live.finish("complete" if result else "failed",archive_status=status,**diagnostic,
                    pending=len(latest["pending"]),pages=latest["pages"],counts=latest["counts"])
        return row["instance_id"]

    def _wait_for_staging(self,row,live,usage):
        # Update only the scheduling fields. Preserve paid pages, cursors,
        # frozen decisions and any parallel work already checkpointed.
        due=stamp(self.clock()+timedelta(seconds=30))
        capacity={k:usage[k] for k in ("capacity_reasons","items","max_items","inbox_items",
                                       "set_aside_items","transient_items","other_candidate_items")}
        with self.db:
            self.db.execute("""UPDATE connector_archives SET due_at=?,
                state=json_set(json_remove(state,'$.waiting_for_quota'),'$.waiting_for_staging',json(?))
                WHERE job_id=? AND revision=? AND status='running'""",
                (due,encoded(capacity),row["job_id"],row["revision"]))
        if live:
            live.finish("deferred",code="staging_capacity",wait_reason="staging_capacity",due_at=due)

    def run_step(self, actor, *, backend=None, mutate=lambda work:work(), contended=False, lookahead_only=False,
                 include_view: bool=True):
        instance_id=yield from self._advance(actor,backend,mutate,contended,lookahead_only)
        if instance_id is not None:
            return self.scheduler.step_result(instance_id,include_view)

    def _advance(self,actor,backend,mutate,contended,lookahead_only):
        if not actor.can_manage_identity or not actor.can_review:
            return None
        # Round robin by oldest last attempted slice, across all collections.
        now = self.clock()
        current = stamp(now)
        # A wait belongs to the specific backend that declined the reservation.
        # Recheck routing before trusting a future deadline, including legacy
        # checkpoints that predate separate backend budgets.
        if lookahead_only and backend not in PREFETCH_PROVIDERS:
            return None
        width=rate_limits.configuration(self.db,backend)["concurrency"] if backend else 1
        capacity=not lookahead_only or request_slots.has_capacity(self.library.installation.state,backend,width)
        if not capacity and not self.flights:
            return None
        gates={}
        rows = self.db.execute("""SELECT a.instance_id,a.source_key,a.job_id,a.revision,i.collection,i.generation,i.config_revision,json_extract(i.definition,'$.kind') AS kind,
            a.due_at, a.status, json_extract(a.state,'$.options') AS options, json_extract(a.state,'$.quota_provider') AS quota_provider,
            json_type(a.state,'$.search')='object' AS search_active,
            json_extract(a.state,'$.waiting_for_quota') AS quota_wait,
            json_extract(a.state,'$.quota_route') AS quota_route,
            json_extract(a.state,'$.quota_endpoint') AS quota_endpoint,
            ((json_type(a.state,'$.recovery')='object' OR json_extract(a.state,'$.options.method')='search')
             AND json_array_length(a.state,'$.pending')=0 AND coalesce(json_array_length(a.state,'$.prefetched'),0)=0
             AND (json_extract(a.state,'$.exhausted')=0 OR json_extract(a.state,'$.options.method')='search')) AS range_listing
            FROM connector_archives a JOIN connector_instances i ON i.id=a.instance_id
            WHERE i.enabled=1 AND ((a.status='running'
            AND (a.due_at<=? OR (json_extract(i.definition,'$.kind')='twitter' AND
                (quota_wait=1 OR (?='twexapi' AND search_active AND quota_provider='twitter'
                 AND json_array_length(a.state,'$.pending')>0 AND json_type(a.state,'$.last_error')='object'
                 AND json_type(a.state,'$.waiting_for_staging') IS NULL)))))
            OR (a.status='paused' AND json_extract(i.definition,'$.kind')='twitter'
                AND json_type(a.state,'$.replay_pause')='text' AND json_type(a.state,'$.pagination_pause') IS NULL
                AND json_extract(a.state,'$.last_error') IS NULL
                AND coalesce(json_extract(a.state,'$.last_control.action'),'') NOT IN ('archive_pause','archive_restore')
                AND (search_active OR json_type(a.state,'$.recovery')='object'
                     OR json_array_length(a.state,'$.pending')>0 OR json_array_length(a.state,'$.prefetched')>0)))
            AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)
            ORDER BY coalesce(json_extract(a.state,'$.last_step_at'),a.due_at),a.instance_id,a.source_key""",
            (current,backend)).fetchall()
        if contended and rows:
            # The inline scheduler can serve several backends. Only
            # preempt a due poll for the service that earned a turn.
            services=(backend,) if backend else QUOTA_PROVIDERS
            turns={s for s in services if rate_limits.archive_turn(self.db,s,now)}
            if not turns:
                return None
        for candidate in rows:
            if candidate["collection"] not in actor.collections:
                continue
            if backend and self.scheduler.lanes[backend]!=candidate["kind"]:
                continue
            if contended and not any(self.scheduler.lanes.get(s)==candidate["kind"] for s in turns):
                continue
            job=(candidate["job_id"],candidate["revision"],candidate["config_revision"])
            if any(k[0]==job[0] and k!=job for k in self.flights):
                continue
            active=self.flights.get(job,{})
            # A frozen dated query needs no live timeline position. Only the
            # listing can overlap here. Intake still requires exclusive access.
            busy=self.live_busy(candidate["instance_id"],candidate["source_key"],now)
            overlap=busy and not candidate["range_listing"]
            # The spare lane can prepare a sibling of an active archive
            # item. It must never take over the head or race live intake.
            listings_only=lookahead_only and (busy or not active)
            if listings_only and not capacity:
                continue
            if overlap and (backend not in PREFETCH_PROVIDERS or (not candidate["search_active"] and
                    candidate["source_key"] not in self.scheduler._pending_sources(candidate["instance_id"]))):
                continue
            if not active and self.scheduler.live_polls.busy(candidate["generation"],candidate["source_key"],
                    archive=True,listing=busy or candidate["range_listing"]):
                continue
            # Read one checkpoint at a time; do not materialize every
            # author's pending evidence merely to find the next due job.
            connector = self.scheduler._row(candidate["instance_id"])
            # A free backend slot can serve any eligible archive. Only a
            # source with unfinished live work needs its own active lease.
            if busy and (overlap or listings_only) and candidate["source_key"] not in self.scheduler._leases(connector,current):
                continue
            definition, config, members, _ = self.scheduler._watch_state(connector)
            if members.get(candidate["source_key"],{}).get("protected"):
                continue
            if definition.kind not in PROVIDERS:
                continue
            publication = next((a for a in config.accounts if ws.member_key(a) == candidate["source_key"]), None)
            if publication is None:
                continue
            publication=archive_account(publication,json.loads(candidate["options"] or "{}"))
            lookahead=(definition.kind=="twitter" and backend=="twexapi" and config.hybrid(publication)
                       and candidate["quota_provider"]=="twitter")
            free_work=(definition.kind=="twitter" and backend=="twitter" and config.hybrid(publication)
                       and candidate["quota_provider"]=="twexapi" and candidate["quota_wait"])
            if candidate["status"]=="running" and candidate["due_at"]>current and not (lookahead or free_work):
                if not candidate["quota_wait"]:
                    continue
                provider=candidate["quota_provider"]
                route=TwitterHistory.quota_route(config,publication,self.library.installation.state)
                if candidate["quota_route"]==route and provider in ("twitter","twexapi"):
                    endpoint=candidate["quota_endpoint"]
                    if (provider,endpoint) not in gates:
                        gates[provider,endpoint]=quota_view(self.db,provider,now,endpoint=endpoint,
                            idle_slot=listings_only and provider==backend)["available_at"]
                    if gates[provider,endpoint]>current:
                        continue
            row={**dict(candidate),**dict(self.row(candidate["instance_id"],candidate["source_key"]))}
            state = json.loads(row["state"])
            if row["status"]=="paused":
                # Adopt a legacy replay pause once on the writer. Only this
                # local transition runs here. Actual work uses normal quotas,
                # capacity checks, ownership checks and revision fences.
                if active:
                    continue
                self.scheduler._owner(actor,row["collection"])
                status=settle_pagination(state,current)
                if status=="running":
                    state.pop("paused_at",None)
                with self.db:
                    self.db.execute("""UPDATE connector_archives SET revision=revision+1,status=?,due_at=?,state=?
                        WHERE job_id=? AND revision=? AND status='paused'""",
                        (status,current,encoded(state),row["job_id"],row["revision"]))
                return row["instance_id"]
            if (definition.kind=="twitter" and not state.get("account_joined") and
                    (joined:=members[row["source_key"]].get("account_joined")) and joined<state["anchor"]):
                state["account_joined"]=joined
            if overlap and not state.get("joined") and publication.enabled and ws.effective_initial(
                    definition,publication)[0]=="backfill":
                # Never move a legacy live cursor until its page settles.
                continue
            if pipeline.at_target(state):
                if not active:
                    state.update(finished=True,target_reached=True)
                    with self.db:
                        if definition.kind=="twitter":
                            self._record_history(row,state)
                        self.db.execute("""UPDATE connector_archives SET status='completed',state=?
                            WHERE job_id=? AND revision=?""",(encoded(state),row["job_id"],row["revision"]))
                    return row["instance_id"]
                continue
            recovery=state.get("recovery")
            previous_search=state.get("searched_to")
            paid_run=recovery or state.get("search")
            prior_credits=paid_run["estimated_credits"] if paid_run else 0
            parallel=hasattr(HISTORY_ADAPTERS[definition.kind],"prepare_lookup")
            original=history_request_id(state["pending"][0]) if parallel and state["pending"] else None
            baseline=state["counts"].copy()
            prior_focal=state.get("focal_only",0)
            if active and not backend:
                continue
            if active and not original:
                # With the old page drained, prepare() can promote the next
                # page synchronously. Its lookup claims follow their request
                # IDs across promotion. A tail fetch appends to the latest
                # queue, but an empty-page confirmation replaces its tail.
                if (not state.get("prefetched") or state.get("check_profile") or pipeline.HEAD in active
                        or (pipeline.PAGE in active and state["prefetched"][0].get("empty_probe"))):
                    continue
            page_wait=state.get("prefetch_retry",{}).get("until","")>current
            if not original and not state.get("prefetched"):
                if page_wait:
                    continue
                if retry:=state.pop("prefetch_retry",None):
                    # The same cursor now belongs to the ordered worker.
                    state["retry_failures"]=retry["failures"]
            if not active and definition.kind=="twitter" and not state.get("joined") and not state.get("search_until"):
                with self.db:
                    if self._join_history(connector,definition,config,publication,state):
                        self.db.execute("UPDATE connector_archives SET state=? WHERE instance_id=? AND source_key=?",
                                        (encoded(state),row["instance_id"],row["source_key"]))
            scope = row["collection"]
            worker = Actor("archive-" + row["job_id"], frozenset({scope}), can_save=True, can_manage_identity=True)
            live=slot=adapter=None
            def start():
                run=self.scheduler.live_polls.start(scope,row["generation"],definition.kind,row["source_key"],"archive",mutate=mutate)
                run.listing=row.get("listing",False)
                run.archive_job=row["job_id"]
                if definition.kind=="twitter":
                    run.step("archive_prepare",workload="recovery" if recovery else "archive",
                             lookahead=slot==pipeline.PAGE,during_live_intake=overlap,
                             thread_policy=config.lookup_policy(publication))
                else:
                    run.step("archive_prepare")
                return run
            try:
                provider_failure=False
                response=failure=None
                phase="preparation"
                try:
                    self.scheduler._owner(actor, scope)
                    self.library.recover()
                    self.library.require_promotion_fence(scope)
                    check_capacity=needs_staging(self.db,row,state,definition,publication)
                    if check_capacity and (usage:=Staging(self.library).capacity(actor,scope))["backpressure"]:
                        if not active:
                            # Publish one ladder entry on transition, not on
                            # every local check while the queue remains full.
                            self._wait_for_staging(row,None if state.get("waiting_for_staging") else start(),usage)
                        continue
                    state.pop("waiting_for_staging",None)
                    if recovery:
                        publication=publication.model_copy(update={"backend":"twexapi",
                            "include_reposts":recovery["include_reposts"],"include_replies":recovery["include_replies"]})
                    elif paid_run:
                        publication=publication.model_copy(update={"include_reposts":paid_run["include_reposts"],
                            "include_replies":paid_run["source_replies"]})
                    adapter = HISTORY_ADAPTERS[definition.kind](self.scheduler, publication, definition, worker)
                    phase="lookahead"
                    ahead=None
                    request_slot=capacity and sum(service==backend for service in active.values())<width
                    if not request_slot and not lookahead_only:
                        continue
                    if (request_slot and backend and not page_wait and pipeline.PAGE not in active
                            and getattr(adapter,"prefetch_backend",None)==backend):
                        # Paid lookups share the listing slots. Start the head
                        # first and keep serving lookups when search is paced.
                        shared=definition.kind=="twitter" and not config.hybrid(publication)
                        if not shared or active or overlap or listings_only:
                            ahead=adapter.prefetch(state)
                        if shared and ahead and quota_view(self.db,backend,now,endpoint=ahead.endpoint,
                                idle_slot=listings_only)["available_at"]>current:
                            ahead=None
                    if (ahead and not check_capacity and listing_needs_staging(self.db,row,state,definition,publication)
                            and Staging(self.library).capacity(actor,scope)["backpressure"]):
                        # Let the direct save finish without paying for a page we cannot process.
                        ahead=None
                    if lookahead and candidate["due_at"]>current and not ahead:
                        continue
                    if (overlap or listings_only) and state["pending"] and not ahead:
                        # Even preparing the head can settle an existing item.
                        continue
                    if ahead:
                        key,task=pipeline.PAGE,ahead
                    elif pipeline.HEAD in active or original in active or (
                            free_work and original and candidate["due_at"]>current
                            and state["pending"][0].get("next_request",{}).get("paid_retry")):
                        choice=pipeline.choose_lookup(adapter,state,active,backend)
                        if not choice:
                            continue
                        key,task=choice
                        page,entry=next((p,e) for p,e in pipeline.entries(state) if history_request_id(e)==key)
                        if (entry.get("admission") and not check_capacity and
                                needs_staging(self.db,row,{**page,"pending":[entry]},definition,publication)
                                and Staging(self.library).capacity(actor,scope)["backpressure"]):
                            continue
                    else:
                        if lookahead_only and state["pending"]:
                            continue
                        phase="preparation"
                        key,task=pipeline.HEAD,adapter.prepare(state)
                    service=(task.quota_provider if task else None) or (backend if key!=pipeline.HEAD else
                             state.get("quota_provider") or definition.kind)
                    if backend and backend!=service:
                        continue
                    row["listing"]=bool(task and task.listing) or bool(row["range_listing"])
                    if (overlap or lookahead_only and key==pipeline.HEAD) and not row["listing"]:
                        continue
                    if task and task.provider_request and not request_slot:
                        continue
                    if contended and service not in turns:
                        continue
                    if (contended or listings_only or key!=pipeline.HEAD) and task and task.provider_request and quota_view(
                            self.db,service,now,endpoint=task.endpoint,idle_slot=listings_only)["available_at"]>current:
                        continue
                    slot=key
                    # Claims protect item identity through render/save, but
                    # only provider I/O consumes a concurrent request slot.
                    self.flights.setdefault(job,{})[slot]=service if task and task.provider_request else None
                    self.active_rows[job,slot]=row
                    live=start()
                    fallback=current_http_reference(state.get("fallback_error"),self.clock())
                    if slot==pipeline.HEAD and state.get("fallback_reason") and (service=="twitter" or
                            state["pending"] and state["pending"][0].get("next_request",{}).get("paid_retry")):
                        live.step("fallback",detail=state["fallback_reason"],target=service,failure=fallback)
                    if task is not None:
                        at=self.clock()
                        provider=service
                        if task.provider_request and not reserve(self.db, provider, at, row["instance_id"],task.endpoint,
                                                                 idle_slot=listings_only):
                            if slot!=pipeline.HEAD:
                                continue
                            state["quota_provider"]=provider
                            state["waiting_for_quota"]=True
                            state["quota_endpoint"]=task.endpoint
                            quota_info=quota_view(self.db,provider,at,endpoint=task.endpoint)
                            available=quota_info["available_at"]
                            if definition.kind=="twitter":
                                state["quota_route"]=adapter.quota_route(config,publication,self.library.installation.state)
                            with self.db:
                                self.db.execute("UPDATE connector_archives SET due_at=?,state=? WHERE instance_id=? AND source_key=?",
                                    (available,encoded(state),row["instance_id"],row["source_key"]))
                            live.finish("deferred",code="archive_quota",due_at=available,
                                        quota_provider=provider,quota_endpoint=task.endpoint,wait_reason=quota_info["wait_reason"],
                                        request_limit=quota_info["effective_requests_per_hour"],
                                        fallback_reason=state.get("fallback_reason"),fallback_error=fallback)
                            continue
                        if task.provider_request and definition.kind=="twitter":
                            state["last_backend"]="twexapi" if provider=="twexapi" else "fxtwitter"
                            state["quota_provider"]=provider
                        # Bounded provider requests or shared producer rendering
                        # run off the writer; subscriber credentials stay local.
                        try:
                            phase="request"
                            deadline=time.monotonic()+definition.budget.seconds if task.provider_request else None
                            live.step("archive_request" if task.provider_request else "archive_render")
                            work=task.work
                            sample=None
                            if task.provider_request:
                                def check():
                                    instant=self.clock()
                                    rate=rate_limits.limits(self.db,provider,instant)
                                    # This slice already owns its hourly reservation.
                                    # Recheck a cooldown learned while queued, including
                                    # when a different worker consumed the last slot.
                                    if rate["pause_until"]:
                                        raise rate_limits.Deferred(rate["pause_until"])
                                    # A delayed transport may have started after its reservation.
                                    if rate["start_spacing"] or rate["spacing"]:
                                        return rate
                                    return dict(rate,interval_seconds=rate["configured_interval_seconds"])
                                def work():
                                    nonlocal sample
                                    with request_slots.request(self.library.installation.state,provider,
                                                               lambda:mutate(check),endpoint=task.endpoint,activity=live.transport,
                                                               on_defer=lambda delay:rate_limits.defer(self.clock(),delay)) as sample:
                                        mutate(check)
                                        return task.work()
                            result = yield IO(live.wrap(work),deadline=deadline,connector_generation=row["generation"],
                                              archive_checkpoint=task.provider_request)
                        except rate_limits.Deferred as wait:
                            if slot!=pipeline.HEAD:
                                live.finish("deferred",code="archive_quota",due_at=wait.args[0],quota_provider=provider)
                                continue
                            if self.matches(row):
                                with self.db:
                                    self.db.execute("UPDATE connector_archives SET due_at=? WHERE instance_id=? AND source_key=?",
                                                    (wait.args[0],row["instance_id"],row["source_key"]))
                                live.finish("deferred",code="archive_quota",due_at=wait.args[0],
                                            quota_provider=provider,wait_reason="provider_cooldown")
                            continue
                        except Exception as error:
                            provider_failure=task.provider_request
                            if provider_failure and self.matches(row,background=slot!=pipeline.HEAD):
                                rate_limits.observe(self.db,provider,self.clock(),row["instance_id"],error,sample=sample)
                            raise
                        if result[0] in ("packet", "focal_packet"):
                            from docsrc.core.file_work import current as file_work, prepare_save
                            yield from prepare_save(self.library, scope, result[1])
                            # Only the service can dispatch a sibling while this
                            # claim is suspended. Recheck ownership after any wait.
                            if (backend in backend_rates.ADAPTIVE and file_work.get() is not None and not task.provider_request
                                    and publication.include_thread and (len(state["pending"]) > 1
                                        or any(page["pending"] for page in state.get("prefetched",())))
                                    and (duration := self.save_seconds.get(backend))):
                                rate = rate_limits.limits(self.db, backend, self.clock())
                                wait = backend_rates.before_save(self.library.installation.state, backend, rate, duration)
                                if wait:
                                    yield IO(wait, connector_generation=row["generation"])
                        if not self.matches(row,background=slot!=pipeline.HEAD):
                            return None
                        self.scheduler._owner(actor, scope)
                        self.library.require_promotion_fence(scope)
                        if task.provider_request:
                            # A handled failure can return a fallback checkpoint.
                            rate_limits.observe(self.db,provider,self.clock(),row["instance_id"],
                                                live.throttle or live.last_failure,sample=sample)
                        phase="processing"
                        if "updated_options" in row:
                            state["options"]=row["updated_options"]
                        live.step("archive_process")
                        if slot!=pipeline.HEAD:
                            settled=None
                            if slot!=pipeline.PAGE and result[0] in ("packet","focal_packet"):
                                settled={**page,"pending":[entry],"counts":{},"focal_only":0}
                                phase="request"  # failures retry in order, never skip a sibling
                                if entry.get("admission"):
                                    yield from self.scheduler.admit_recovered(row,settled,adapter,result,live,mutate)
                                else:
                                    self._accept(adapter,settled,result,provider)
                                if not self.matches(row,background=True):
                                    return None
                                phase="archive_process"
                            return self._background(row,adapter,slot,result,live,settled=settled)
                        if paid_run and task.provider_request and provider=="twexapi" and result[0]=="response":
                            paid_run["estimated_credits"]+=5
                        if (result[0] in ("packet","focal_packet") and state["pending"]
                                and state["pending"][0].get("admission")):
                            yield from self.scheduler.admit_recovered(row,state,adapter,result,live,mutate)
                        else:
                            packet=self._accept(adapter,state,result,provider)
                            if definition.kind=="substack" and packet is not None:
                                yield from self.scheduler.admit_recovered(row,state,adapter,("packet",packet),live,mutate)
                            if definition.kind=="twitter" and result[0]=="profile" and result[1] is None:
                                live.step("profile_check",detail="FxTwitter could not confirm account privacy. Archive checks continue.")
                        if task.provider_request and (service=="twexapi" or result[0]=="retry_paid"):
                            if live.last_failure and state.get("fallback_reason"):
                                state["fallback_error"]=live.last_failure
                            else:
                                state.pop("fallback_error",None)
                    if not self.matches(row):
                        return None
                    state.pop("last_error", None)
                    state.pop("waiting_for_quota", None)
                    state.pop("quota_route",None)
                    state.pop("quota_endpoint",None)
                    state.pop("retry_failures",None)
                    status = "completed" if state.get("finished") else "running"
                    due = stamp(self.clock())
                    if status=="completed" and recovery:
                        finish_recovery(state,status,due,config.recovery_history_limit)
                    if state.pop("waiting_for_credits",False):
                        due=stamp(self.clock()+timedelta(seconds=config.backoff_max_seconds))
                except Exception as error:
                    if phase=="lookahead" or slot and slot!=pipeline.HEAD:
                        # A sibling never owns pause, skip, or the page cursor.
                        if phase!="request":
                            raise
                        if self.matches(row,background=True):
                            return self._background(row,adapter,slot,None,live,error)
                        return None
                    if not self.matches(row):
                        return None
                    if (isinstance(error,StagingCapacityExceeded)
                            and (usage:=Staging(self.library).capacity(actor,scope))["backpressure"]):
                        # A live poll can fill the last slot while the classifier
                        # runs. No new stage receipt was created in this case.
                        self._wait_for_staging(row,live,usage)
                        continue
                    from .scheduler import _poll_error_code, _poll_error_detail
                    from docsrc.acquisition.network import NetworkFailure
                    # Local corpus/registry I/O problems require operator repair,
                    # not endless network retries. Never include private paths.
                    local_io=isinstance(error,OSError) and not isinstance(error,(NetworkFailure,HTTPError)) and not provider_failure
                    code = "archive_storage_io" if local_io else _poll_error_code(error)
                    advice = ("Increase the relevant item, response-size or time budget in connector/publication settings, then resume."
                              if code=="budget_exceeded" else
                              "Resolve any pending save, deletion, promotion or identity conflict, then resume."
                              if code in {"conflict","reconciliation_required","admission_blocked"} else
                              "Archive could not safely continue. Check the source and resume.")
                    instant=self.clock()
                    if code == "substack_cookie_lookup_failed":
                        phase = "credentials"
                    failure = {"at":stamp(instant), "code":code, "phase":phase,
                               "detail":_poll_error_detail(error) or (str(error) if isinstance(error, (PollBudgetExceeded, TwitterArchiveError, TimelinePaginationStalled)) else advice)}
                    if provider_failure:
                        response=http_failure(error,definition.kind,row["source_key"],"archive",stamp(instant))
                        if response:
                            failure["response_id"]=response["id"]
                    state["last_error"]=failure
                    state.pop("waiting_for_quota",None)
                    transient = _transient(error) and not local_io
                    if definition.kind=="twitter" and (provider_failure or isinstance(error,TimelinePaginationStalled)):
                        recovery=adapter.recover_page(state,error)
                        if recovery:
                            failure["detail"]+=" "+recovery
                            transient=True
                    status = "running" if transient else "paused"
                    # A 429 already supplied a shared retry time. Mark it as
                    # quota-dependent so a later allocation edit wakes the job.
                    # Other transient errors use bounded backoff, not a possibly
                    # week-long live monitoring interval.
                    if provider_failure and isinstance(error,HTTPError) and error.code==429:
                        state["waiting_for_quota"]=True
                        if definition.kind=="twitter":
                            state["quota_route"]=adapter.quota_route(config,publication,self.library.installation.state)
                        due=quota_view(self.db,provider,instant)["available_at"]
                    elif transient:
                        failures=min(16,state.get("retry_failures",0)+1)
                        state["retry_failures"]=failures
                        if definition.kind=="twitter":
                            due=_twitter_retry(self.db,state.get("quota_provider"),error,instant,failures)
                        else:
                            # Reuse the existing live retry base and the
                            # configured polling interval as the retry ceiling.
                            delay=min(definition.interval_seconds,30*2**(failures-1))
                            due=stamp(instant+timedelta(seconds=delay))
                    else:
                        due=stamp(instant)
                # A control/configuration change invalidates the entire old step.
                # Quota reservations remain charged even when results are discarded.
                if self.matches(row):
                    if "updated_options" in row:
                        state["options"]=row["updated_options"]
                    if original:
                        latest=json.loads(self.row(row["instance_id"],row["source_key"])["state"])
                        if state["counts"]!=baseline:
                            self.scheduler.live_polls.archive_post(row["job_id"])
                        pipeline.merge_head(state,latest,original,baseline)
                        if "focal_only" in latest:
                            state["focal_only"]=state.get("focal_only",0)+latest["focal_only"]-prior_focal
                        if paid_run:
                            paid_run["estimated_credits"]+=(latest.get("recovery") or latest["search"])["estimated_credits"]-prior_credits
                            if state.get("search"):
                                paid_run["scanned"]=latest["search"]["scanned"]
                    pipeline.advance_frontier(state)
                    due=_page_due(state,due)
                    state["last_step_at"]=stamp(self.clock())
                    pagination={}
                    if state.get("replay_pause") and not failure:
                        prior_retry=state.get("narrowed_search")
                        draining="pagination_pause" in state
                        status=settle_pagination(state,state["last_step_at"])
                        if state.get("narrowed_search")!=prior_retry:
                            pagination["narrowed_search"]=state["narrowed_search"]
                        elif status=="paused" or not draining:
                            pagination["replay_pause"]=state["replay_pause"]
                    if status=="paused":
                        state.setdefault("paused_at",state["last_step_at"])
                    protected=definition.kind=="twitter" and state.pop("profile_protected",False)
                    with self.db:
                        if not failure:
                            self._record_cadence(row,adapter)
                        if protected:
                            self.scheduler.record_protection(row["instance_id"],row["source_key"],True)
                        if status=="completed" and recovery:
                            self._apply_coverage(row,state,config)
                        elif (definition.kind=="twitter" and not failure and not recovery
                              and (not state["pending"] or previous_search!=state.get("searched_to"))):
                            self._record_history(row,state)
                        if failure:
                            self.scheduler.record_archive_failure(row["instance_id"],row["source_key"],row["job_id"],failure,response,instant)
                        if status == "completed" and "paused_archive" in state:
                            self._restore_paused(row, state, due)
                        else:
                            self.db.execute("""UPDATE connector_archives SET status=?,due_at=?,state=?
                                WHERE instance_id=? AND source_key=? AND job_id=? AND revision=?""",
                                (status, due, encoded(state), row["instance_id"], row["source_key"], row["job_id"], row["revision"]))
                    live=live or start()
                    if protected:
                        live.finish("failed",code="protected_account",phase="discovery",
                                    detail="X profile is protected. Polling and archival paused.")
                    else:
                        live.finish("failed" if failure else "complete",archive_status=status,**pagination,
                                counts=dict(state["counts"]),pending=len(state["pending"]),pages=state["pages"],
                                due_at=due if status=="running" else None,
                                **({k:failure.get(k) for k in ("code","phase","detail","response_id")} if failure else {}))
                    return row["instance_id"]
            finally:
                if slot:
                    self.active_rows.pop((job,slot))
                    self.flights[job].pop(slot)
                    if not self.flights[job]:
                        del self.flights[job]
                if live:
                    live.finish("interrupted")
        return None

    def matches(self, row, *, background=False):
        current = self.row(row["instance_id"], row["source_key"])
        # A head or a prefetch may pause while a sibling is still in flight.
        # Merge already requested work. Operator controls advance revision,
        # fencing all old workers even if the job is paused again.
        if (not current or current["job_id"] != row["job_id"] or current["revision"] != row["revision"]
                or current["status"]!="running" and not (current["status"]=="paused" and
                    (background or json.loads(current["state"]).get("replay_pause")))):
            return False
        connector = self.scheduler._row(row["instance_id"])
        return (connector["enabled"] and connector["generation"] == row["generation"]
                and connector["config_revision"] == row["config_revision"]
                and (row.get("listing") or not self.live_busy(row["instance_id"],row["source_key"],self.clock())))
