"""Low-priority historical lane. Each durable step uses at most one provider quota request.

The live scheduler owns the writer and always services due live work first.
Only bounded, private per-item acquisition evidence may be checkpointed.
Credentials are never persisted there.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import time
from math import ceil
from urllib.error import HTTPError
from uuid import uuid4

from docsrc.core.commands import Actor, Conflict
from docsrc.core.io_steps import IO
from docsrc.core.retention import identity_digest
from . import watch_schedule as ws, twitter_schedule as ts
from .base import PollBudgetExceeded, history_request_id
from .http_diagnostics import current_http_reference, http_failure
from .substack_archive import SubstackHistory, entry_identities
from docsrc.acquisition.twex import STARTER_GAP
from .twitter_archive import TwitterHistory, TwitterArchiveError
from docsrc.acquisition.tweet_timeline import TimelinePaginationStalled

DEFAULT_REQUESTS_PER_HOUR = 120  # Local safety budget, not a provider quota claim.
DEFAULT_SHARE_PERCENT = 10
HISTORY_ADAPTERS = {"substack": SubstackHistory, "twitter": TwitterHistory}
PROVIDERS = frozenset(HISTORY_ADAPTERS)
QUOTA_PROVIDERS = PROVIDERS | {"twexapi"}


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def prune_checkpoint(state, kind, source_key, excluded):
    """Remove exact focal matches and return whether entries and the failed focal item were removed."""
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
        return False, False
    focal_removed = removed[0] is focal
    if focal_removed:
        # The error and skip permission described that focal item.
        for field in ("last_error", "waiting_for_quota", "retry_failures"):
            state.pop(field, None)
    state["counts"]["skipped"] += len(removed)
    oldest = min((entry["date"] for entry in removed), key=datetime.fromisoformat)
    if not state.get("oldest_at") or datetime.fromisoformat(oldest) < datetime.fromisoformat(state["oldest_at"]):
        state["oldest_at"] = oldest
    return True, focal_removed


def quota(db, provider, now):
    row = db.execute("SELECT * FROM archive_provider_quota WHERE provider=?", (provider,)).fetchone()
    hour = int(now.timestamp() // 3600)
    # Keep the legacy twitter quota row for FxTwitter.
    default_capacity = 3600 // STARTER_GAP if provider == "twexapi" else DEFAULT_REQUESTS_PER_HOUR
    data = dict(row) if row else dict(provider=provider, requests_per_hour=default_capacity,
        share_percent=DEFAULT_SHARE_PERCENT, window_hour=hour, archive_attempts=0, live_attempts=0,
        next_archive_at=None, pause_until=None)
    if data["window_hour"] < hour:
        data.update(window_hour=hour, archive_attempts=0, live_attempts=0)
    return data


def store_quota(db, value):
    db.execute("""INSERT INTO archive_provider_quota VALUES
        (:provider,:requests_per_hour,:share_percent,:window_hour,:archive_attempts,:live_attempts,:next_archive_at,:pause_until)
        ON CONFLICT(provider) DO UPDATE SET requests_per_hour=excluded.requests_per_hour,
        share_percent=excluded.share_percent,window_hour=excluded.window_hour,
        archive_attempts=excluded.archive_attempts,live_attempts=excluded.live_attempts,
        next_archive_at=excluded.next_archive_at,pause_until=excluded.pause_until""", value)


def _next_live_poll(db, before, provider):
    """Reserve headroom only for live authors using this backend."""
    earliest=None
    for row in db.execute("""SELECT i.definition,r.counts,r.due_at FROM connector_runtime r
            JOIN connector_instances i ON i.id=r.instance_id
            WHERE i.enabled=1 AND r.due_at<? AND json_extract(i.definition,'$.kind')='twitter'
            AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)""",(before,)):
        settings=json.loads(row["definition"])["settings"]
        if not any((a.get("backend") or settings.get("backend"))=="twexapi" for a in settings["accounts"]):
            due=row["due_at"] if provider=="twitter" else None
        else:
            accounts=json.loads(row["counts"])["author_schedule"]
            due=None
            config=ts.TwitterSettings.model_validate(settings)
            for account in config.accounts:
                if not account.enabled:
                    continue
                state=accounts[ws.member_key(account)]
                if ts.live_provider(config,account,state)!=provider:
                    continue
                due=min(due or state["due_at"],state["due_at"])
        if due and due<before:
            earliest=min(earliest or due,due)
    return earliest


def quota_view(db, provider, now):
    data = quota(db, provider, now)
    pacing = ts.provider_pacing(db,provider) if provider in ("twitter","twexapi") else None
    pacing_capacity = int(pacing.page_budget) if pacing else 3600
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
    if next_archive and next_archive>current:
        delays.append((next_archive,"archive_pacing"))
    if data["pause_until"] and data["pause_until"]>current:
        delays.append((data["pause_until"],"provider_cooldown"))
    if pacing:
        gate,pause=ts.provider_timing(db,now,provider)
        if gate>current:
            reason=("provider_cooldown" if gate==pause else
                    "provider_backoff" if gate==ts.provider_backoff(db,now,provider) else "provider_pacing")
            delays.append((gate,reason))
        # Leave the next slot to any scheduled live poll due before our
        # request would release the shared provider gate.
        gap = timedelta(seconds=pacing.page_gap_seconds)
        live_due = _next_live_poll(db,stamp(now + gap),provider)
        if live_due:
            reason="live_poll_due" if live_due<=current else "live_poll"
            delays.append((stamp(max(now,datetime.fromisoformat(live_due))+gap),reason))
    used = data["archive_attempts"] + data["live_attempts"]
    if not limit or used >= capacity or data["archive_attempts"] >= limit:
        start = datetime.fromtimestamp(data["window_hour"] * 3600, timezone.utc)
        retry = start + timedelta(hours=1)
        reason="hourly_cutoff" if used>=capacity else "hourly_allocation"
        if (pacing or provider=="twexapi") and limit and used < capacity:
            # Release elapsed live slots one at a time. Live attempts and
            # earlier borrows both count against them, leaving future slots
            # available for polling. The combined hourly cap still applies.
            slots_needed = used - limit + 1
            retry = start + timedelta(microseconds=ceil(slots_needed * 3_600_000_000 / (capacity - limit)))
            reason="live_slots_reserved"
        delays.append((stamp(retry),reason))
    available,reason=max(delays,key=lambda delay:delay[0])
    if not limit:
        reason="allocation_too_small" if data["share_percent"] else "allocation_disabled"
    return {**data, "archive_limit": limit, "effective_requests_per_hour": capacity,
            "provider_pacing_limit": pacing_capacity, "available_at": available, "wait_reason":reason}


def repaced(data, old_limit, limit):
    # Retain the last charged instant, including across a disabled allocation.
    # With zero allocation, next_archive_at holds that instant rather than a
    # deadline. Older disabled rows may hold a future deadline: retain it
    # conservatively, as we do for a clock that moves backwards.
    if old_limit != limit and data["next_archive_at"]:
        last = datetime.fromisoformat(data["next_archive_at"])
        if old_limit:
            last -= timedelta(seconds=3600 / old_limit)
        data["next_archive_at"] = stamp(last + timedelta(seconds=3600 / limit) if limit else last)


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
            repaced(data,old_limit,current["archive_limit"])
            store_quota(db,data)
        wake_waiters(db,provider,now)


def set_quota(db, provider, now, requests_per_hour, share_percent):
    if (provider not in QUOTA_PROVIDERS or type(requests_per_hour) is not int
            or not 1 <= requests_per_hour <= 3600 or type(share_percent) is not int
            or not 0 <= share_percent <= 100):
        raise ValueError("Invalid archive capacity or share.")
    old = quota_view(db, provider, now)
    capacity = min(requests_per_hour, old["provider_pacing_limit"])
    limit = capacity * share_percent // 100
    if share_percent and not limit:
        raise ValueError("Archive allocation is below one request per hour at the current provider pacing limit. Increase capacity or share, or set share to zero.")
    data = quota(db, provider, now)
    repaced(data,old["archive_limit"],limit)
    data.update(requests_per_hour=requests_per_hour, share_percent=share_percent)
    with db:
        store_quota(db, data)
        # Re-evaluate waiters against new settings, without accelerating
        # error retries or discarding completed request accounting.
        wake_waiters(db,provider,now)
    return quota_view(db, provider, now)


def live_attempt(db, provider, now, instance_id=None):
    if provider not in QUOTA_PROVIDERS:
        return
    data = quota(db, provider, now)
    data["live_attempts"] += 1
    with db:
        store_quota(db, data)
        if provider in ("twitter","twexapi") and instance_id is not None:
            ts.note_request(db,instance_id,now,live=True,provider=provider)


def retry_after_seconds(error: Exception, now: datetime) -> int:
    retry = error.headers.get("Retry-After") if isinstance(error, HTTPError) and error.headers else None
    if not isinstance(retry, str) or not retry or len(retry) > 128:
        return 0
    retry = retry.strip()
    try:
        if retry.isascii() and retry.isdecimal():
            return int(retry)
        return max(0, ceil((parsedate_to_datetime(retry) - now).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return 0


def twex_delay(error, now, failures):
    # Respect both the header and JSON hint. Repeated throttling backs off
    # even when the provider omits a retry time.
    delay=min(300,10*2**min(5,max(0,failures-1)))
    return min(ts.MAX_RETRY_AFTER_SECONDS,max(delay,retry_after_seconds(error,now),getattr(error,"twex_retry",0)))


def cooldown(db, provider, now, error, failures=1):
    if ((provider not in QUOTA_PROVIDERS and provider != "reddit") or
            not isinstance(error, HTTPError) or error.code != 429):
        return
    delay = twex_delay(error,now,failures) if provider=="twexapi" else max(300, retry_after_seconds(error, now))
    # This quota is also consulted by live discovery after a restart.
    if provider in ("twitter","twexapi"):
        delay = min(ts.MAX_RETRY_AFTER_SECONDS, delay)
    if provider == "reddit":
        from .reddit import retry_reset_seconds
        delay = max(delay, retry_reset_seconds(error, now))
    try:
        until = stamp(now + timedelta(seconds=delay))
    except OverflowError:
        until = stamp(datetime.max.replace(tzinfo=timezone.utc))
    data = quota(db, provider, now)
    data["pause_until"] = max(until, data["pause_until"] or until)
    with db:
        store_quota(db, data)


def live_gate(db, provider, now):
    if provider not in QUOTA_PROVIDERS and provider != "reddit":
        return stamp(now)
    return max(stamp(now), quota(db, provider, now)["pause_until"] or stamp(now))


def reserve(db, provider, now, instance_id=None):
    data = quota_view(db, provider, now)
    limit = data["archive_limit"]
    if not limit or data["available_at"] > stamp(now):
        return False
    data["archive_attempts"] += 1
    data["next_archive_at"] = stamp(now + timedelta(seconds=3600 / limit))
    with db:
        store_quota(db, data)
        if provider in ("twitter","twexapi") and instance_id is not None:
            ts.note_request(db, instance_id, now, provider=provider)
    return True


class ArchiveManager:
    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.db = scheduler.db
        self.library = scheduler.library
        self.clock = scheduler.clock

    def row(self, instance_id, source_key):
        return self.db.execute("SELECT * FROM connector_archives WHERE instance_id=? AND source_key=?",
                               (instance_id, source_key)).fetchone()

    def _has_intake(self, instance_id, job_id, entry):
        return self.db.execute("""SELECT 1 FROM requests WHERE collection=
            (SELECT collection FROM connector_instances WHERE id=?) AND actor=? AND id=?""",
            (instance_id,"archive-"+job_id,history_request_id(entry))).fetchone() is not None

    def wait(self, instance_id, provider, now):
        active=self.db.execute("""SELECT 1 FROM connector_archives WHERE instance_id=?
            AND status='running' LIMIT 1""",(instance_id,)).fetchone()
        if not active:
            return None
        quota=quota_view(self.db,provider,now)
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

    def view(self, instance_id, source_key, wait=None):
        # Status polling must not load or serialize the private checkpoint's
        # potentially large pending timeline/API bytes on every refresh.
        row = self.db.execute("""SELECT job_id,revision,status,due_at,
            json_extract(state,'$.last_backend') AS last_backend,
            json_extract(state,'$.fallback_reason') AS fallback_reason,
            json_extract(state,'$.fallback_error') AS fallback_error,
            json_extract(state,'$.quota_provider') AS quota_provider,
            json_extract(state,'$.anchor') AS started_at,
            json_extract(state,'$.oldest_at') AS oldest_at,
            json_extract(state,'$.counts') AS counts,
            json_extract(state,'$.last_error') AS last_error,
            json_array_length(state,'$.pending') AS pending,
            json_extract(state,'$.pending[0].id') AS pending_id,
            json_extract(state,'$.pending[0].request_id') AS pending_request_id,
            coalesce(json_extract(state,'$.waiting_for_quota'),0) AS waiting_for_quota,
            coalesce(json_extract(state,'$.pages'),0) AS pages,
            coalesce(json_extract(state,'$.focal_only'),0) AS focal_only,
            coalesce(json_extract(state,'$.skipped_failed'),0) AS skipped_failed
            FROM connector_archives WHERE instance_id=? AND source_key=?""",
            (instance_id,source_key)).fetchone()
        if row is None:
            return None
        fields=dict(row)
        pending_id=fields.pop("pending_id")
        pending_request_id=fields.pop("pending_request_id")
        now=self.clock()
        provider=fields.pop("quota_provider")
        if fields["fallback_error"]:
            fields["fallback_error"]=current_http_reference(json.loads(fields["fallback_error"]),now)
        if (provider=="twexapi" and row["status"]=="running"
                and (not wait or wait["reason"] not in {"live_batch","live_poll_active"})):
            wait=self.wait(instance_id,"twexapi",now)
        # A live lease or batch for this source prevents its archive step. Other waits apply to
        # the first listing or a step that has already tried to reserve quota.
        blocking=wait if wait and row["status"]=="running" and (
            wait["reason"] in {"live_poll_active","live_poll_due","live_batch"} or row["waiting_for_quota"]
            or not row["last_error"] and not row["pages"] and not row["pending"]
        ) else None
        if blocking and provider in ("twitter","twexapi") and blocking["reason"] not in {"live_poll_active","live_batch"}:
            blocking={**blocking,"backend":"twexapi" if provider=="twexapi" else "fxtwitter"}
        if (row["status"]=="running" and row["last_error"] and not row["waiting_for_quota"]
                and row["due_at"]>stamp(now)):
            blocking={"reason":"archive_retry","until":row["due_at"]}
        return {**fields, "counts":json.loads(row["counts"]),
                "last_error":current_http_reference(json.loads(row["last_error"]),now) if row["last_error"] else None,
                "waiting_for_quota":bool(row["waiting_for_quota"]),
                "wait":blocking,
                "can_skip":bool(row["status"]=="paused" and row["last_error"] and pending_id is not None
                                and not self._has_intake(instance_id,row["job_id"],
                                    {"id":pending_id,"request_id":pending_request_id}))}

    def remove_missing(self, instance_id, config):
        keys = {ws.member_key(a) for a in config.accounts}
        for row in self.db.execute("SELECT source_key FROM connector_archives WHERE instance_id=?", (instance_id,)).fetchall():
            if row["source_key"] not in keys:
                self.db.execute("DELETE FROM connector_archives WHERE instance_id=? AND source_key=?",
                                (instance_id, row["source_key"]))

    def control(self, actor, instance_id, source_key, action, revision, generation, archive_revision, job_id):
        connector = self.scheduler._row(instance_id)
        self.scheduler._owner(actor, connector["collection"])
        if connector["config_revision"] != revision or connector["generation"] != generation:
            raise Conflict("Connector changed; refresh before changing archival.")
        if json.loads(connector["definition"])["kind"] not in PROVIDERS:
            raise ValueError("Historical archival is not supported for this source.")
        definition, config, _, _ = self.scheduler._watch_state(connector)
        source_key = ws.watch_key(source_key, definition.kind)
        if definition.kind not in PROVIDERS or source_key not in {ws.member_key(a) for a in config.accounts}:
            raise ValueError("Historical archival is not supported for this source.")
        row = self.row(instance_id, source_key)
        if ((row is None and (archive_revision is not None or job_id is not None)) or
                (row is not None and (row["revision"] != archive_revision or row["job_id"] != job_id))):
            raise Conflict("Archive changed; refresh before changing archival.")
        now = stamp(self.clock())
        with self.db:
            if action == "archive_start":
                if row and row["status"] in {"running", "paused"}:
                    raise Conflict("An archive already exists; resume or cancel it first.")
                state = {"anchor": now, "last_step_at": now, "pending": [], **HISTORY_ADAPTERS[definition.kind].initial_checkpoint(),
                         "counts": {"saved": 0, "existing": 0, "skipped": 0}}
                if definition.kind=="twitter":
                    account=next(a for a in config.accounts if ws.member_key(a)==source_key)
                    state["quota_provider"]="twexapi" if config.uses_twex(account) else "twitter"
                self.db.execute("INSERT OR REPLACE INTO connector_archives VALUES (?,?,?,1,'running',?,?)",
                                (instance_id, source_key, uuid4().hex, now, encoded(state)))
            else:
                transitions = {"archive_pause": ("running", "paused"),
                               "archive_resume": ("paused", "running"),
                               "archive_skip": ("paused", "running"),
                               "archive_cancel": (("running", "paused"), "cancelled")}
                before, after = transitions[action]
                if row is None or row["status"] not in ((before,) if isinstance(before, str) else before):
                    raise Conflict("Archive is not in the required state; refresh.")
                state = json.loads(row["state"])
                if action=="archive_resume" and definition.kind=="twitter":
                    for field in ("balance_checked","retry_fx","fallback_scan"):
                        state.pop(field,None)
                if action=="archive_skip":
                    if not state["pending"] or not state.get("last_error"):
                        raise Conflict("Only a failed pending post can be skipped.")
                    if self._has_intake(instance_id,row["job_id"],state["pending"][0]):
                        raise Conflict("This post has a saved or pending intake. Resolve the intake or identity conflict and resume instead of skipping it.")
                    entry=state["pending"].pop(0)
                    state["counts"]["skipped"]+=1
                    state["skipped_failed"]=state.get("skipped_failed",0)+1
                    oldest=state.get("oldest_at")
                    if oldest is None or datetime.fromisoformat(entry["date"])<datetime.fromisoformat(oldest):
                        state["oldest_at"]=entry["date"]
                if after == "cancelled":
                    state["pending"] = []
                    state.pop("buffered", None)
                if after in {"running","cancelled"}:
                    state.pop("last_error", None)
                    state.pop("waiting_for_quota",None)
                    state.pop("retry_failures",None)
                self.db.execute("""UPDATE connector_archives SET revision=revision+1,status=?,due_at=?,state=?
                    WHERE instance_id=? AND source_key=?""", (after, now, encoded(state), instance_id, source_key))
        return self.scheduler._view(self.scheduler._row(instance_id))

    def run_step(self, actor, *, backend=None, mutate=lambda work:work()):
        if not actor.can_manage_identity or not actor.can_review:
            return None
        # Round robin by oldest last attempted slice, across all collections.
        now = self.clock()
        current = stamp(now)
        # A wait belongs to the specific backend that declined the reservation.
        # Recheck routing before trusting a future deadline, including legacy
        # checkpoints that predate separate backend budgets.
        gates={}
        rows = self.db.execute("""SELECT a.instance_id,a.source_key,i.collection,i.generation,i.config_revision,json_extract(i.definition,'$.kind') AS kind,
            a.due_at, json_extract(a.state,'$.quota_provider') AS quota_provider,
            json_extract(a.state,'$.quota_route') AS quota_route
            FROM connector_archives a JOIN connector_instances i ON i.id=a.instance_id
            WHERE a.status='running' AND i.enabled=1
            AND (a.due_at<=? OR (json_extract(i.definition,'$.kind')='twitter'
                AND json_extract(a.state,'$.waiting_for_quota')=1))
            AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)
            ORDER BY coalesce(json_extract(a.state,'$.last_step_at'),a.due_at),a.instance_id,a.source_key""",
            (current,)).fetchall()
        for candidate in rows:
            if candidate["collection"] not in actor.collections:
                continue
            if backend and self.scheduler.lanes[backend]!=candidate["kind"]:
                continue
            if self.scheduler.live_polls.busy(candidate["generation"],candidate["source_key"]):
                continue
            if self.live_busy(candidate["instance_id"],candidate["source_key"],now):
                continue
            # Read one checkpoint at a time; do not materialize every
            # author's pending evidence merely to find the next due job.
            connector = self.scheduler._row(candidate["instance_id"])
            definition, config, _, _ = self.scheduler._watch_state(connector)
            if definition.kind not in PROVIDERS:
                continue
            publication = next((a for a in config.accounts if ws.member_key(a) == candidate["source_key"]), None)
            if publication is None:
                continue
            if candidate["due_at"]>current:
                provider=candidate["quota_provider"]
                route=TwitterHistory.quota_route(config,publication,self.library.installation.state)
                if candidate["quota_route"]==route and provider in ("twitter","twexapi"):
                    if provider not in gates:
                        gates[provider]=quota_view(self.db,provider,now)["available_at"]
                    if gates[provider]>current:
                        continue
            row={**dict(candidate),**dict(self.row(candidate["instance_id"],candidate["source_key"]))}
            state = json.loads(row["state"])
            scope = row["collection"]
            worker = Actor("archive-" + row["job_id"], frozenset({scope}), can_save=True, can_manage_identity=True)
            live=None
            def start():
                run=self.scheduler.live_polls.start(scope,row["generation"],definition.kind,row["source_key"],"archive",mutate=mutate)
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
                    adapter = HISTORY_ADAPTERS[definition.kind](self.scheduler, publication, definition, worker)
                    task = adapter.prepare(state)
                    service=(task.quota_provider if task else None) or state.get("quota_provider") or definition.kind
                    if backend and backend!=service:
                        continue
                    live=start()
                    fallback=current_http_reference(state.get("fallback_error"),self.clock())
                    if state.get("fallback_reason") and service=="twitter":
                        live.step("fallback",detail=state["fallback_reason"],target=service,failure=fallback)
                    if task is not None:
                        at=self.clock()
                        provider=service
                        if task.provider_request and not reserve(self.db, provider, at, row["instance_id"]):
                            state["quota_provider"]=provider
                            state["waiting_for_quota"]=True
                            quota_info=quota_view(self.db,provider,at)
                            available=quota_info["available_at"]
                            if definition.kind=="twitter":
                                state["quota_route"]=adapter.quota_route(config,publication,self.library.installation.state)
                            with self.db:
                                self.db.execute("UPDATE connector_archives SET due_at=?,state=? WHERE instance_id=? AND source_key=?",
                                    (available,encoded(state),row["instance_id"],row["source_key"]))
                            live.finish("deferred",code="archive_quota",due_at=available,
                                        quota_provider=provider,wait_reason=quota_info["wait_reason"],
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
                            result = yield IO(live.wrap(task.work),deadline=deadline,connector_generation=row["generation"])
                        except Exception as error:
                            provider_failure=task.provider_request
                            if provider_failure and self.matches(row):
                                cooldown(self.db, provider, self.clock(), error, state.get("retry_failures",0)+1)
                            raise
                        if not self.matches(row):
                            return None
                        self.scheduler._owner(actor, scope)
                        self.library.require_promotion_fence(scope)
                        phase="processing"
                        live.step("archive_process")
                        adapter.accept(state, result)
                        if service=="twexapi" and task.provider_request:
                            if live.last_failure and state.get("fallback_reason"):
                                state["fallback_error"]=live.last_failure
                            else:
                                state.pop("fallback_error",None)
                    if not self.matches(row):
                        return None
                    state.pop("last_error", None)
                    state.pop("waiting_for_quota", None)
                    state.pop("quota_route",None)
                    state.pop("retry_failures",None)
                    status = "completed" if state.get("finished") else "running"
                    due = stamp(self.clock())
                except Exception as error:
                    if not self.matches(row):
                        return None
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
                    transient = isinstance(error, (NetworkFailure, OSError)) and not isinstance(error, HTTPError) and not local_io
                    transient = transient or isinstance(error, HTTPError) and (error.code in (408,429) or 500 <= error.code <= 599)
                    status = "running" if transient else "paused"
                    # A 429 already supplied a shared retry time. Mark it as
                    # quota-dependent so a later allocation edit wakes the job.
                    # Other transient errors use bounded backoff, not a possibly
                    # week-long live monitoring interval.
                    if provider_failure and isinstance(error,HTTPError) and error.code==429:
                        if provider=="twexapi":
                            state["retry_failures"]=min(16,state.get("retry_failures",0)+1)
                        state["waiting_for_quota"]=True
                        if definition.kind=="twitter":
                            state["quota_route"]=adapter.quota_route(config,publication,self.library.installation.state)
                        due=quota_view(self.db,provider,instant)["available_at"]
                    elif transient:
                        failures=min(16,state.get("retry_failures",0)+1)
                        state["retry_failures"]=failures
                        if definition.kind=="twitter":
                            pacing=ts.provider_pacing(self.db,state.get("quota_provider"))
                            delay=min(pacing.backoff_max_seconds,pacing.backoff_initial_seconds*2**(failures-1))
                            if isinstance(error,HTTPError) and 500<=error.code<=599:
                                delay=max(delay,min(ts.MAX_RETRY_AFTER_SECONDS,retry_after_seconds(error,instant)))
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
                    state["last_step_at"]=stamp(self.clock())
                    with self.db:
                        if failure:
                            self.scheduler.record_archive_failure(row["instance_id"],row["source_key"],row["job_id"],failure,response,instant)
                        self.db.execute("""UPDATE connector_archives SET status=?,due_at=?,state=?
                            WHERE instance_id=? AND source_key=? AND job_id=? AND revision=?""",
                            (status, due, encoded(state), row["instance_id"], row["source_key"], row["job_id"], row["revision"]))
                    live=live or start()
                    live.finish("failed" if failure else "complete",archive_status=status,
                                counts=dict(state["counts"]),pending=len(state["pending"]),pages=state["pages"],
                                due_at=due if status=="running" else None,
                                **({k:failure.get(k) for k in ("code","phase","detail","response_id")} if failure else {}))
                    return self.scheduler._view(self.scheduler._row(row["instance_id"]))
            finally:
                if live:
                    live.finish("interrupted")
        return None

    def matches(self, row):
        current = self.row(row["instance_id"], row["source_key"])
        if not current or current["job_id"] != row["job_id"] or current["revision"] != row["revision"] or current["status"] != "running":
            return False
        connector = self.scheduler._row(row["instance_id"])
        return (connector["enabled"] and connector["generation"] == row["generation"]
                and connector["config_revision"] == row["config_revision"]
                and not self.live_busy(row["instance_id"],row["source_key"],self.clock()))
