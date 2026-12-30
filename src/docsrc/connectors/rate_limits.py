"""Shared backend budgets, durable adaptive throttling and retry deadlines.

Only the writer changes counters. Rate state lives alongside the originating
connector's runtime, with an installation-wide sequence per backend.
"""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from math import ceil
from pathlib import Path
from urllib.error import HTTPError

from docsrc.acquisition import backend_rates, pacing, twex
from .reddit import retry_reset_seconds
from .watch_schedule import stamp


@dataclass(frozen=True)
class Policy:
    requests_per_hour: int = 3600
    share_percent: int = 0
    interval: float = 0
    concurrency: int = 1
    initial_retry: int = 10
    max_retry: int = 300
    multiplier: int = 2
    recovery_successes: int = 4
    recovery_steps: int = 0
    legacy_hourly: int | None = None
    detect: Callable | None = None
    endpoint_group: Callable | None = None
    reset_hint: Callable[[HTTPError, datetime], int] | None = None


DEFAULT = Policy()
POLICIES = {
    "twitter": Policy(7200, 50, interval=.5, concurrency=4, initial_retry=300, max_retry=1800,
                      legacy_hourly=120),
    "twexapi": Policy(3600 // twex.STARTER_GAP, 10, recovery_steps=4, detect=twex.detected_rates,
                      endpoint_group=twex.endpoint_group),
    "substack": Policy(120, 10, initial_retry=300, max_retry=1800),
    "reddit": Policy(reset_hint=retry_reset_seconds),
    "pubmed": Policy(interval=0.35),
}


def policy(provider):
    return POLICIES.get(provider, DEFAULT)


class Deferred(Exception):
    """An existing gate blocked a request before any provider I/O."""

    def __init__(self, until, provider=None):
        super().__init__(until)
        self.provider = provider


def defer(now, delay, provider=None):
    raise Deferred(stamp(now + timedelta(seconds=delay)), provider)


def state_path(db):
    path = db.execute("PRAGMA database_list").fetchone()[2]
    return Path(path).parent if path else None


def configuration(db, provider, manual=None, *, stored=None):
    state = state_path(db)
    rule = policy(provider)
    defaults = (rule.detect(state) if rule.detect else
                dict(requests_per_hour=rule.requests_per_hour, concurrency=rule.concurrency))
    if manual is None:
        manual = backend_rates.overrides(state, provider)
        if "requests_per_hour" not in manual:
            # Preserve custom hourly caps made before the overrides file existed.
            if stored is None:
                row = db.execute("SELECT requests_per_hour FROM archive_provider_quota WHERE provider=?",
                                 (provider,)).fetchone()
                stored = row[0] if row else rule.requests_per_hour
            if stored not in (rule.requests_per_hour, rule.legacy_hourly):
                manual = dict(manual, requests_per_hour=stored)
    rate = backend_rates.resolve(state, provider, defaults, manual, minimum_gap=rule.interval)
    if provider == "twitter" and not manual.get("concurrency"):
        # Shrinking to one automatic worker must not add response latency
        # to the gap between starts. Manual serial pacing stays unchanged.
        rate["start_spacing"] = True
    rate["dynamic"] = bool(rule.detect)
    rate["interval_seconds"] = max(rule.interval, 3600 / rate["requests_per_hour"] if rule.detect else 0)
    return rate


def repace(data, old_limit, limit):
    # Keep the last charge fixed when switching rates, even through a disabled share.
    if old_limit != limit and data["next_archive_at"]:
        last = datetime.fromisoformat(data["next_archive_at"])
        if old_limit:
            last -= timedelta(seconds=3600 / old_limit)
        data["next_archive_at"] = stamp(last + timedelta(seconds=3600 / limit) if limit else last)


def _convert(data, hourly):
    share = data["share_percent"]
    repace(data, data["requests_per_hour"] * share // 100, hourly * share // 100)
    data["requests_per_hour"] = hourly


def quota(db, provider, now, *, config=None):
    row = db.execute("SELECT * FROM archive_provider_quota WHERE provider=?", (provider,)).fetchone()
    hour = int(now.timestamp() // 3600)
    defaults = policy(provider)
    data = dict(row) if row else dict(provider=provider, requests_per_hour=defaults.requests_per_hour,
        share_percent=defaults.share_percent, window_hour=hour, archive_attempts=0, live_attempts=0,
        next_archive_at=None, pause_until=None)
    if defaults.detect or defaults.legacy_hourly:
        config = config or configuration(db, provider, stored=data["requests_per_hour"])
        _convert(data, config["requests_per_hour"])
        if (provider=="twitter" and data["share_percent"]==10 and
                not backend_rates.overrides(state_path(db),provider)):
            # Explicit rate-editor saves always write an override record.
            repace(data,data["requests_per_hour"]//10,data["requests_per_hour"]//2)
            data["share_percent"]=50
    if data["window_hour"] < hour:
        data.update(window_hour=hour, archive_attempts=0, live_attempts=0)
    return data


def store_quota(db, value, *, settings_change=False):
    rule = policy(value["provider"])
    if rule.detect:
        # Automatic plans keep deadlines in stable default units on disk.
        # Changing the plan never resets counters or reinterprets an old wait.
        stored = db.execute("SELECT requests_per_hour FROM archive_provider_quota WHERE provider=?",
                            (value["provider"],)).fetchone()
        if settings_change or not stored or stored[0] == rule.requests_per_hour:
            value = dict(value)
            _convert(value, rule.requests_per_hour)
    db.execute("""INSERT INTO archive_provider_quota VALUES
        (:provider,:requests_per_hour,:share_percent,:window_hour,:archive_attempts,:live_attempts,:next_archive_at,:pause_until)
        ON CONFLICT(provider) DO UPDATE SET requests_per_hour=excluded.requests_per_hour,
        share_percent=excluded.share_percent,window_hour=excluded.window_hour,
        archive_attempts=excluded.archive_attempts,live_attempts=excluded.live_attempts,
        next_archive_at=excluded.next_archive_at,pause_until=excluded.pause_until""", value)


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


def _state(db, provider):
    path = '$.rate_limits."' + provider + '"'
    row = db.execute("""SELECT json_extract(counts, ?) FROM connector_runtime r
        JOIN connector_instances i ON i.id=r.instance_id
        WHERE json_valid(counts) AND json_type(counts, ?)='object'
        AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)
        ORDER BY json_extract(counts, ?) DESC LIMIT 1""", (path,path,path+".sequence")).fetchone()
    return json.loads(row[0]) if row else dict(level=0, successes=0, sequence=0)


def _record(db, provider, instance_id, state):
    state["sequence"] += 1
    db.execute("""UPDATE connector_runtime SET counts=json_set(counts,?,json(?))
        WHERE instance_id=?""", ('$.rate_limits."' + provider + '"',json.dumps(state),instance_id))


def turn_increment(provider,share):
    # Fx's high lookup allowance must not take half the scarce live
    # profile turns. At saturation retain the original 9:1 priority.
    return min(share,10 if provider=="twitter" else 50)


def archive_turn(db, provider, now, *, data=None):
    """An earned turn changes ordering only. Normal reservations still apply."""
    if data is None:
        data = quota(db, provider, now)
    share = data["share_percent"]
    if not share or data["requests_per_hour"] * share < 100:
        return False
    state = _state(db, provider)
    return (state.get("archive_share") == share and
            state.get("archive_weight", 0) >= 100 - turn_increment(provider,share))


def note_start(db, provider, instance_id, now, endpoint, *, archive=False, share=0):
    """Persist start spacing across lanes, restarts and plan changes."""
    if instance_id and (share or policy(provider).detect or policy(provider).interval or endpoint):
        state = _state(db,provider)
        # Weighted turns are backend-wide, even across collections and
        # restarts. Never bank an idle hour's worth of archive priority.
        # At 10%, nine live starts earn one archive start. A failed request
        # counts on either side, just like the provider's hourly accounting.
        if share:
            weight = state.get("archive_weight", 0) if state.get("archive_share") == share else 0
            state["archive_share"] = share
            # A high hourly allowance can use idle capacity, but history
            # never preempts two live requests in a row under contention.
            increment = turn_increment(provider,share)
            cost = 100 - increment
            if archive:
                weight = max(0, weight - cost)
            elif weight < cost:
                weight += increment
            state["archive_weight"] = weight
        else:
            state.pop("archive_share", None)
            state.pop("archive_weight", None)
        state["started"] = stamp(now)
        if endpoint:
            state.setdefault("endpoint_starts", {})[endpoint] = stamp(now)
        _record(db, provider, instance_id, state)


def retry_delay(provider, error, now, level):
    rule = policy(provider)
    delay = min(rule.max_retry, rule.initial_retry * rule.multiplier ** min(8, max(0,level-1)))
    hint = rule.reset_hint(error, now) if rule.reset_hint else 0
    return min(7*86400, max(delay, hint, retry_after_seconds(error, now), getattr(error,"retry_seconds",0)))


def _recovery_goal(rule: Policy, state: dict) -> int:
    if not rule.recovery_steps or state["level"] != 1:
        return rule.recovery_successes
    step = state.get("ramp", 0)
    holds = state.get("holds", {}).get(str(step), 0)
    return rule.recovery_successes * rule.multiplier ** (step + holds)


def _throttled(rule: Policy, state: dict, now: datetime) -> None:
    # A failed probe is a new throttle. Count consecutive failures during
    # the slower exponential backoff separately from those probes.
    if rule.recovery_steps:
        step = state.pop("ramp", 0)
        recovered = state.pop("recovered_at", None)
        if recovered:
            if now - datetime.fromisoformat(recovered) <= timedelta(seconds=rule.max_retry):
                step = rule.recovery_steps + 1
            else:
                state.pop("holds", None)
        if step:
            # Double the required successes at the last stable rate only.
            holds = state.setdefault("holds", {})
            last = str(step - 1)
            holds[last] = min(rule.recovery_steps, holds.get(last, 0) + 1)
            state["level"] = 0
    state.update(level=min(6, state["level"] + 1), successes=0)


def _interval(rule, data, state, interval):
    if not state["level"]:
        return interval
    base = max(interval, 3600 / data["requests_per_hour"])
    factor = rule.multiplier ** state["level"]
    if step := state.get("ramp"):
        # Reduce the excess gap progressively, relative to the current plan.
        factor = 1 + 1 / (rule.recovery_successes * rule.multiplier ** (step - 1))
    return max(interval, min(rule.max_retry, base * factor))


def observe(db, provider, now, instance_id, error=None):
    """One outcome per attempted request, including failures recovered by fallback."""
    rule = policy(provider)
    state = _state(db, provider)
    limited = isinstance(error, HTTPError) and error.code == 429
    if not limited and not state["level"] and not rule.interval and not rule.detect:
        return
    data = quota(db, provider, now)
    if limited:
        _throttled(rule, state, now)
        delay = retry_delay(provider, error, now, state["level"])
        error.backoff_seconds = delay
        until = stamp(now + timedelta(seconds=delay))
        data["pause_until"] = max(until, data["pause_until"] or until)
    elif error is not None:
        state["successes"] = 0
    elif state["level"] and not (rule.recovery_steps and (data["pause_until"] or "") > stamp(now)):
        # A sibling can finish during cooldown. It never tested the new pace.
        state["successes"] += 1
        if state["successes"] >= _recovery_goal(rule, state):
            state["successes"] = 0
            if state["level"] == 1 and state.get("ramp", 0) < rule.recovery_steps:
                state["ramp"] = state.get("ramp", 0) + 1
            else:
                state["level"] -= 1
                if state.pop("ramp", None):
                    state["recovered_at"] = stamp(now)
    state["finished"] = stamp(now)
    with db:
        if limited:
            store_quota(db, data)
        if instance_id:
            _record(db, provider, instance_id, state)


def limits(db, provider, now):
    config = configuration(db, provider)
    data = quota(db,provider,now,config=config)
    state = _state(db,provider)
    rule = policy(provider)
    current = stamp(now)
    interval = _interval(rule,data,state,config["interval_seconds"])
    pause = data["pause_until"]
    blocked = pause if pause and pause > current else None
    reason = "cooldown" if blocked else None
    if data["live_attempts"] + data["archive_attempts"] >= data["requests_per_hour"]:
        reset = stamp(datetime.fromtimestamp((data["window_hour"]+1)*3600, timezone.utc))
        if not blocked or reset>blocked:
            blocked,reason=reset,"hourly_cutoff"
    gate = blocked or current
    if interval and state.get("started"):
        gate=max(gate,stamp(datetime.fromisoformat(state["started"])+timedelta(seconds=interval)))
    # A throttle lengthens the interval between starts. A start-paced
    # backend has already spent the response time inside that interval.
    if interval and state.get("finished") and not config["start_spacing"] and (state["level"] or config["concurrency"] == 1):
        gate=max(gate,stamp(datetime.fromisoformat(state["finished"])+timedelta(seconds=interval)))
    # The durable reservation can precede dispatch. Don't spend a shared
    # worker waiting for a search when an ordinary lookup could start now.
    endpoint_next_at = {}
    for name,hourly in config["endpoints"].items():
        gap = 3600/hourly
        if start:=state.get("endpoint_starts",{}).get(name):
            endpoint_next_at[name]=stamp(datetime.fromisoformat(start)+timedelta(seconds=gap))
        if remaining:=pacing.endpoint_wait(state_path(db),provider,name,gap):
            endpoint_next_at[name]=max(endpoint_next_at.get(name,""),stamp(now+timedelta(seconds=remaining)))
    configured = data["requests_per_hour"]
    effective = min(configured,3600/interval) if interval else configured
    return dict(configured_per_hour=configured, effective_per_hour=0 if blocked else round(effective,2),
                interval_seconds=interval, configured_interval_seconds=config["interval_seconds"], concurrency=config["concurrency"],
                start_spacing=config["start_spacing"], workers=config.get("workers"),
                automatic=config["automatic"], overrides=config["overrides"], endpoints=config["endpoints"],
                endpoint_next_at=endpoint_next_at, attempts=data["live_attempts"]+data["archive_attempts"],
                reason=reason or ("adaptive_backoff" if state["level"] else None),
                level=state["level"], successes=state["successes"], recovery_successes=_recovery_goal(rule, state),
                next_at=gate, blocked_until=blocked, pause_until=pause if pause and pause>current else None)


def worker_gap(rate,now):
    # Preserve the full recovery gap at dispatch, even if the writer
    # reservation and the actual request started at different times.
    if rate["start_spacing"]:
        return rate["interval_seconds"]
    # An earlier poll may have already waited out the entire interval.
    return rate["interval_seconds"] if rate["next_at"]>stamp(now) else rate["configured_interval_seconds"]


def live_gate(db, provider, now):
    return limits(db,provider,now)["next_at"]


def cooldown(db, provider, now, error):
    if isinstance(error, HTTPError) and error.code==429:
        observe(db,provider,now,None,error)
