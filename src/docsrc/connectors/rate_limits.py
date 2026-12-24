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
from urllib.error import HTTPError

from docsrc.acquisition.twex import STARTER_GAP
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
    reset_hint: Callable[[HTTPError, datetime], int] | None = None


DEFAULT = Policy()
POLICIES = {
    "twitter": Policy(120, 10, initial_retry=300, max_retry=1800),
    "twexapi": Policy(3600 // STARTER_GAP, 10, interval=STARTER_GAP),
    "substack": Policy(120, 10, initial_retry=300, max_retry=1800),
    "reddit": Policy(reset_hint=retry_reset_seconds),
    "pubmed": Policy(interval=0.35),
}


def policy(provider):
    return POLICIES.get(provider, DEFAULT)


class Deferred(Exception):
    """An existing gate blocked a request before any provider I/O."""


def quota(db, provider, now):
    row = db.execute("SELECT * FROM archive_provider_quota WHERE provider=?", (provider,)).fetchone()
    hour = int(now.timestamp() // 3600)
    defaults = policy(provider)
    data = dict(row) if row else dict(provider=provider, requests_per_hour=defaults.requests_per_hour,
        share_percent=defaults.share_percent, window_hour=hour, archive_attempts=0, live_attempts=0,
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


def retry_delay(provider, error, now, level):
    rule = policy(provider)
    delay = min(rule.max_retry, rule.initial_retry * rule.multiplier ** min(8, max(0,level-1)))
    hint = rule.reset_hint(error, now) if rule.reset_hint else 0
    return min(7*86400, max(delay, hint, retry_after_seconds(error, now), getattr(error,"retry_seconds",0)))


def _interval(rule, data, level):
    if not level:
        return rule.interval
    base = max(rule.interval, 3600 / data["requests_per_hour"])
    return max(rule.interval, min(rule.max_retry, base * rule.multiplier ** level))


def observe(db, provider, now, instance_id, error=None):
    """One outcome per attempted request, including failures recovered by fallback."""
    rule = policy(provider)
    state = _state(db, provider)
    limited = isinstance(error, HTTPError) and error.code == 429
    if not limited and not state["level"] and not rule.interval:
        return
    data = quota(db, provider, now)
    if limited:
        state.update(level=min(6,state["level"]+1), successes=0)
        delay = retry_delay(provider, error, now, state["level"])
        error.backoff_seconds = delay
        until = stamp(now + timedelta(seconds=delay))
        data["pause_until"] = max(until, data["pause_until"] or until)
    elif error is not None:
        state["successes"] = 0
    elif state["level"]:
        state["successes"] += 1
        if state["successes"] >= rule.recovery_successes:
            state.update(level=state["level"]-1, successes=0)
    state.update(sequence=state["sequence"]+1, finished=stamp(now))
    with db:
        if limited:
            store_quota(db, data)
        if instance_id:
            db.execute("""UPDATE connector_runtime SET counts=json_set(counts,?,json(?))
                WHERE instance_id=?""", ('$.rate_limits."' + provider + '"',json.dumps(state),instance_id))


def limits(db, provider, now):
    data = quota(db,provider,now)
    state = _state(db,provider)
    rule = policy(provider)
    current = stamp(now)
    interval = _interval(rule,data,state["level"])
    pause = data["pause_until"]
    blocked = pause if pause and pause > current else None
    reason = "cooldown" if blocked else None
    if data["live_attempts"] + data["archive_attempts"] >= data["requests_per_hour"]:
        reset = stamp(datetime.fromtimestamp((data["window_hour"]+1)*3600, timezone.utc))
        if not blocked or reset>blocked:
            blocked,reason=reset,"hourly_cutoff"
    gate = blocked or current
    if interval and state.get("finished"):
        gate=max(gate,stamp(datetime.fromisoformat(state["finished"])+timedelta(seconds=interval)))
    configured = data["requests_per_hour"]
    effective = min(configured,3600/interval) if interval else configured
    return dict(configured_per_hour=configured, effective_per_hour=0 if blocked else round(effective,2),
                interval_seconds=interval, configured_interval_seconds=rule.interval, concurrency=rule.concurrency,
                attempts=data["live_attempts"]+data["archive_attempts"],
                reason=reason or ("adaptive_backoff" if state["level"] else None),
                level=state["level"], successes=state["successes"], recovery_successes=rule.recovery_successes,
                next_at=gate, blocked_until=blocked, pause_until=pause if pause and pause>current else None)


def worker_gap(rate,now):
    # An earlier poll may have already waited out the entire interval.
    # The monotonic slot itself subtracts time since the last response.
    return rate["interval_seconds"] if rate["next_at"]>stamp(now) else rate["configured_interval_seconds"]


def live_gate(db, provider, now):
    return limits(db,provider,now)["next_at"]


def cooldown(db, provider, now, error):
    if isinstance(error, HTTPError) and error.code==429:
        observe(db,provider,now,None,error)
