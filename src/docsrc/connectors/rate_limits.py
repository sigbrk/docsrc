"""Shared backend budgets, durable adaptive throttling and retry deadlines.

Only the writer changes counters. Rate state lives alongside the originating
connector's runtime, with an installation-wide sequence per backend.
"""
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from math import ceil, sqrt
from pathlib import Path
from urllib.error import HTTPError

from docsrc.acquisition import backend_rates, pacing, twex
from docsrc.acquisition.network import retry_hint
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
    spacing_step_ms: int = 0
    probe_successes: int = 32
    fine_steps: int = 16
    burst_steps: int = 1
    first_retry_seconds: int | None = None
    legacy_hourly: int | None = None
    detect: Callable | None = None
    endpoint_group: Callable | None = None
    max_probe_windows: int = 8

    def minimum(self, hourly: int) -> float:
        # An hourly cutoff is not necessarily a per-second limit.
        return max(self.interval, 3600 / hourly) if self.detect else self.interval


DEFAULT = Policy()
POLICIES = {
    "twitter": Policy(7200, 50, interval=.5, concurrency=4, legacy_hourly=120),
    "twexapi": Policy(3600 // twex.STARTER_GAP, 10, detect=twex.detected_rates,
                      endpoint_group=twex.endpoint_group),
    "substack": Policy(120, 10, initial_retry=300, max_retry=1800),
    "pubmed": Policy(interval=0.35),
}
for _provider in backend_rates.API_HOSTS:
    POLICIES[_provider] = replace(POLICIES.get(_provider, DEFAULT), spacing_step_ms=5,
                                  burst_steps=6, first_retry_seconds=1)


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
    if rule.spacing_step_ms:
        defaults = dict(defaults, first_retry_seconds=rule.first_retry_seconds, probe_minutes=None,
                        **backend_rates.PROBE_DEFAULTS)
    rate = backend_rates.resolve(state, provider, defaults, manual, minimum_gap=rule.interval)
    if rule.spacing_step_ms and manual.get("concurrency") != 1:
        # Even a single automatic worker counts response time toward the gap.
        rate["start_spacing"] = True
    rate["dynamic"] = bool(rule.detect)
    rate["interval_seconds"] = rule.minimum(rate["requests_per_hour"])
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


def retry_reset_seconds(error: HTTPError, now: datetime) -> int:
    """Read relative seconds, Unix timestamps and explicit reset dates."""
    headers = error.headers or {}
    delays = [0]
    for key in ("X-RateLimit-Reset", "X-RateLimit-Reset-At"):
        value = headers.get(key, "")
        if not isinstance(value, str) or not 0 < len(value) <= 64:
            continue
        value = value.strip()
        if value.isascii() and value.isdecimal() and len(value) <= 13:
            seconds = int(value)
            # Reset-At is absolute. Reset is also used for delay seconds
            # (e.g. Arctic Shift) and for Unix seconds or milliseconds.
            if key == "X-RateLimit-Reset-At" or len(value) in (10, 13):
                if len(value) == 13:
                    seconds /= 1000
                seconds -= now.timestamp()
            delays.append(ceil(seconds))
        elif key == "X-RateLimit-Reset-At":
            try:
                reset = datetime.fromisoformat(value)
                if reset.utcoffset() is not None:
                    delays.append(ceil((reset - now).total_seconds()))
            except (ValueError, OverflowError):
                pass
    return max(delays)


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
    if instance_id and (share or policy(provider).spacing_step_ms or policy(provider).interval or endpoint):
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


def retry_delay(provider: str, error: HTTPError, now: datetime, level: int, *,
                first_retry_seconds: int | None = None) -> int:
    rule = policy(provider)
    first = first_retry_seconds or rule.first_retry_seconds
    if first and level <= 1:
        delay = first
    else:
        exponent = level - (2 if first else 1)
        delay = min(rule.max_retry, rule.initial_retry * rule.multiplier ** min(8, max(0, exponent)))
    if rule.spacing_step_ms:
        delay = max(delay, retry_reset_seconds(error, now), retry_hint(error))
    return min(7*86400, max(delay, retry_after_seconds(error, now)))


def _probe_window(settings: dict, interval: float) -> int:
    # At long intervals even a saturated queue needs more time to fill the window.
    return max(60 * settings["probe_window_minutes"], ceil(1.5 * interval * settings["probe_samples"]))


@dataclass
class _PaceEvidence:
    """Recent on-pace successes, including the run before the first throttle."""
    hourly: int
    interval: float = 0
    matches: list[int] = field(default_factory=list)
    verified: int | None = None
    verified_at: int = 0

    def record(self, rule: Policy, interval: float, sample: pacing.Sample, now: int,
               window: int, error: Exception | None) -> None:
        # Rechecking the configured minimum needs two recovery runs.
        # Trust a learned speed for a jump only after a full trial.
        # Delayed searches and cooldown gaps cannot establish headroom.
        if self.interval != interval or error is not None:
            self.matches = []
        self.interval = interval
        if error is not None or not sample.near_interval(slack_ms=2 * rule.spacing_step_ms):
            return
        count = 2 * rule.recovery_successes if interval == rule.minimum(self.hourly) else rule.probe_successes
        self.matches = [t for t in self.matches if now - window < t <= now]
        self.matches.append(now)
        self.matches = self.matches[-count:]
        steps = round((interval - rule.minimum(self.hourly)) * 1000 / rule.spacing_step_ms)
        if len(self.matches) == count and (self.verified is None or steps <= self.verified):
            self.verified = steps
            self.verified_at = now


def _evidence(state: dict, hourly: int, now: int, window: int) -> _PaceEvidence:
    stored = state.get("pace_evidence")
    if not stored or stored["hourly"] != hourly:
        return _PaceEvidence(hourly)
    evidence = _PaceEvidence(**stored)
    if not now - window < evidence.verified_at <= now:
        evidence.verified = None
    return evidence


@dataclass
class _Spacing:
    """A bracket above the configured minimum, in whole steps.

    Keep successful probes in descending order so a later rejection can
    undo even a previously accepted speed increase. The coarse search
    shrinks the remaining range geometrically, bounding the history.
    """
    hourly: int
    rejected: int | None = 0
    throttles: int = 0
    working: list[int] = field(default_factory=list)
    probe: int | None = None
    rechecking: bool = False
    revisit: bool = False
    revisit_remaining: int = 0
    steady: int = 0
    probe_delay: int = 1
    retry_samples: int = 0
    probe_windows: int = 1
    accelerated: bool = False
    exploring: bool = False
    window: list[list[int]] = field(default_factory=list)
    eligible: bool | None = None
    margin: int = 0
    baseline_loss: float = 0
    trial_loss: float = 0
    misses: list[int] = field(default_factory=list)
    burst_bound: int | None = None
    close_gaps: list[list[int]] = field(default_factory=list)
    widening: int = 0

    def check_jitter(self, rule: Policy, settings: dict, now: int, health: dict,
                     sample: pacing.Sample, limited: bool) -> int:
        """Infer timing pressure from inconsistent outcomes at similar write gaps.

        We cannot see one-way network delay. A single throttle, a run of
        failures without successes, and slow or idle starts cannot measure it.
        """
        if self.widening or not sample.near_interval(slack_ms=2 * rule.spacing_step_ms):
            return 0
        gap = sample.gap_ms
        spread = rule.burst_steps * rule.spacing_step_ms
        cutoff = now - health["window_seconds"]
        self.close_gaps = [b for b in self.close_gaps if cutoff < b[0] <= now and abs(b[1] - gap) <= spread]
        self.close_gaps.append([now, gap, int(limited)])
        self.close_gaps = self.close_gaps[-settings["probe_samples"]:]
        # A failed jump can hold the entire untested range for a retest.
        # Only a burst or a confirmed widening has already paid for jitter.
        protected = self.margin if self.burst_bound is not None else 0
        if not limited or not self.settled or self.eligible or protected >= rule.burst_steps:
            return 0
        count = len(self.close_gaps)
        throttles = sum(b[2] for b in self.close_gaps)
        if min(throttles, count - throttles) < rule.recovery_successes:
            return 0
        # A short unlucky run after a pace change can be misleading.
        # Require excess throttling both at nearby gaps and across the
        # health window. Use two binomial standard deviations as a noise
        # filter, not as a confidence guarantee for correlated requests.
        pause = settings["probe_pause_percent"] / 100
        resume = settings["probe_resume_percent"] / 100
        # When a trial has already failed and probing is on hold, compare
        # a full trial of close gaps with the healthy rate. Both groups
        # must still meet the pause threshold on throttles alone.
        cautious = self.eligible is False and self.probe_windows > 1 and count >= rule.probe_successes
        p = resume if cautious else pause
        for n, hits in ((count, throttles), (health["samples"], health["throttles"])):
            if hits < max(n * pause, n * p + 2 * sqrt(n * p * (1 - p))):
                return 0
        # Budget a fraction of the missed slots above the healthy rate.
        # Spend at most one fine range, including any existing burst margin.
        lost_ms = gap * (throttles / count - resume)
        steps = ceil(lost_ms / (rule.recovery_successes * rule.spacing_step_ms))
        # A confirmed adjustment leaves at least a full burst margin
        # below the new speed. Never stack another on the same bound.
        return min(rule.fine_steps - protected, max(rule.burst_steps + 1, steps))

    def confirm_wider(self, rule: Policy) -> None:
        self.rejected = self.working.pop()
        steps = self.rejected + self.widening
        self.working = [s for s in self.working if s > steps] + [steps]
        self.margin = self.widening - 1
        # A fine retest can replace the immediate rejection and consume
        # the margin. Keep the measured boundary through that change.
        self.burst_bound = self.rejected
        self.widening = self.steady = self.revisit_remaining = 0
        self.baseline_loss = 0
        self.probe_windows = rule.max_probe_windows

    def health(self, now: datetime, settings: dict, interval: float, *, status: int | None = None) -> dict:
        """Keep at most 24 time buckets per backend. Reading telemetry never adds a sample."""
        minimum = settings["probe_samples"]
        seconds = _probe_window(settings, interval)
        instant = int(now.timestamp())
        self.window = [b for b in self.window if instant - seconds < b[0] <= instant]
        if not self.window:
            self.eligible = None
        if status is not None:
            if not self.window or instant - self.window[-1][0] >= ceil(seconds / 24):
                # The width can change when the operator edits the window.
                self.window = self.window[-23:] + [[instant, 0, 0, 0]]
            bucket = self.window[-1]
            bucket[1] += 1
            bucket[2] += status == 429
            bucket[3] += status >= 500
        count = sum(b[1] for b in self.window)
        throttles = sum(b[2] for b in self.window)
        unavailable = sum(b[3] for b in self.window)
        failures = throttles + unavailable
        if count >= minimum:
            if 100 * failures >= settings["probe_pause_percent"] * count:
                self.eligible = False
            elif 100 * failures < settings["probe_resume_percent"] * count:
                self.eligible = True
        elif self.eligible:
            self.eligible = None
        return dict(samples=count, minimum=minimum, throttles=throttles, unavailable=unavailable,
                    window_seconds=seconds, eligible=self.eligible)

    def has_room(self, rule: Policy, interval: float) -> bool:
        # At most two thirds of the configured capacity is in use, even with
        # a saturated queue. This suggests room but cannot prove it.
        return interval >= 1.5 * max(rule.minimum(self.hourly), 3600 / self.hourly)

    def tolerate(self, rule: Policy, interval: float, successes: int, delay: int) -> bool:
        """Compare seconds per success, including slots lost to throttling.

        Estimate the background loss from the last steady run. Allow one
        ordinary missed slot of uncertainty in a full trial. A costly hint,
        clustered failures or a third miss must fall back immediately.
        """
        loss = max(interval, delay)
        if self.settled:
            if self.working[-1]:
                self.baseline_loss += loss
            return False
        if self.probe is None or self.revisit or self.throttles or len(self.misses) >= 2:
            return False
        step = self.working[-1] - self.probe
        if step > rule.fine_steps or _recovery_goal(rule, self) < rule.probe_successes:
            return False
        # As room shrinks, an early miss on a large exploratory step
        # outweighs any allowance for background errors at the old pace.
        if successes < 2 and (not self.baseline_loss or
                              (self.exploring and step > 1 and not self.has_room(rule, interval))):
            return False
        previous = self.seconds(rule, self.working[-1])
        budget = rule.probe_successes * (previous - interval) + self.baseline_loss
        if self.misses:
            if successes - self.misses[-1] < 2:
                return False
            # Don't let a large theoretical saving buy a second early
            # throttle when the new pace has little room for jitter.
            if step > 1 and successes < rule.probe_successes // 2 and not self.has_room(rule, interval):
                return False
        if (self.trial_loss + loss > budget + max(interval, rule.first_retry_seconds or 0)
                or self.trial_loss + loss >= rule.max_probe_windows * budget):
            return False
        self.misses.append(successes)
        self.trial_loss += loss
        return True

    @property
    def lower_bound(self) -> int | None:
        return None if self.rejected is None else self.rejected + self.margin

    @property
    def settled(self) -> bool:
        return bool(self.working and self.probe is None and not self.revisit and
                    (not self.working[-1] or self.lower_bound == self.working[-1] - 1))

    def faster_target(self, rule: Policy, verified: int | None) -> int | None:
        # Only reclaim a material loss of pace. Leave the same margin
        # used for jitter following a burst, even at a proven speed.
        if (self.eligible and self.probe_windows == self.probe_delay == 1
                and verified is not None and self.working and self.working[-1] - verified > rule.fine_steps):
            return verified + rule.burst_steps
        return None

    def exploration_step(self, rule: Policy, interval: float) -> int:
        if (not self.has_room(rule, interval) or self.probe_windows > 1 or self.probe_delay > 1
                or self.burst_bound is not None or self.revisit_remaining):
            return 1
        # Aim to save one request slot over a full trial, on the fine grid.
        steps = ceil(interval * 1000 / (rule.probe_successes * rule.spacing_step_ms))
        if self.margin:
            # Split the untested gap and leave room above the rejection.
            steps = min(steps, (self.margin + 1) // 2)
        return min(rule.fine_steps, steps, self.working[-1])

    def retest_goal(self, rule: Policy, interval: float, minutes: int | None, target: int | None = None) -> int:
        if target is not None and not minutes:
            return max(rule.recovery_successes, self.retry_samples)
        # The same successes repay the failed trial and establish stability.
        # An operator's minimum duration remains an independent lower bound.
        return max(rule.probe_successes * max(self.probe_delay, self.probe_windows), self.retry_samples,
                   ceil(60 * (minutes or 0) * self.probe_delay / interval))

    def earned_retest(self, rule: Policy, interval: float, settings: dict) -> bool:
        """Expire old trial costs only under sustained load with apparent headroom."""
        if (not self.eligible or not self.has_room(rule, interval)
                or self.burst_bound is not None or self.revisit_remaining):
            return False
        # Inside a failed jump require enough room for a burst margin
        # on both sides of the midpoint.
        if self.margin and self.margin + 1 < 2 * rule.burst_steps:
            return False
        # A cautious fallback needs a second window. Check both the recent
        # wire gaps and the cost of throttling over the whole steady run.
        windows = 2 if self.probe_windows > 1 else 1
        return (self.steady >= windows * rule.probe_successes
                and len(self.close_gaps) >= min(rule.probe_successes, settings["probe_samples"])
                and 100 * self.baseline_loss < settings["probe_pause_percent"] * self.steady * interval)

    def retest(self, rule: Policy, interval: float, minutes: int | None, overrun: float = 0,
               verified: int | None = None, *, settings: dict | None = None) -> None:
        # Count time actually exercised at this pace. Idle hours, cooldowns
        # and slower search-only traffic cannot trigger a faster test.
        if self.revisit_remaining:
            self.revisit_remaining -= 1
        if not self.working[-1]:
            return
        self.steady += 1
        self.baseline_loss += overrun
        if not minutes and settings and self.earned_retest(rule, interval, settings):
            # Drop both waits together. Keep the working and rejected bounds
            # until the ordinary confirmation and profitability checks pass.
            self.probe_delay = self.probe_windows = 1
            self.retry_samples = 0
        target = None if minutes else self.faster_target(rule, verified)
        if self.eligible and self.steady >= self.retest_goal(rule, interval, minutes, target):
            # Normalize losses to one probe window and bound the influence
            # of a past outage on future trials.
            self.baseline_loss = min(2 * interval, self.baseline_loss * rule.probe_successes / self.steady)
            self.steady = self.retry_samples = 0
            self.accelerated = target is not None
            step = self.exploration_step(rule, interval) if target is None and not minutes else 1
            self.exploring = step > 1
            self.probe = target if target is not None else self.working[-1] - step
            # A healthy run and a profitable test each undo one doubling.
            self.probe_windows = max(1, self.probe_windows // 2)

    def seconds(self, rule: Policy, steps: int) -> float:
        return rule.minimum(self.hourly) + steps * rule.spacing_step_ms / 1000

    def reject(self, rule: Policy, interval: float, sample: pacing.Sample | None, *,
               loss: float = 0, successes: int = 0) -> None:
        if self.working:
            # During a temporary rollback the displaced speed isn't being
            # exercised. Allow the fallback its own short confirmation run
            # before discarding both bounds. Cooldowns still escalate.
            if (self.revisit and self.probe is None and self.throttles <= rule.recovery_successes
                    and self.working[-1] - self.rejected > rule.burst_steps):
                self.rechecking = True
                return
            if self.throttles == 1 and (self.probe is None or self.revisit):
                # A single rejection is weak evidence against a known speed.
                self.rechecking = True
                return
            if interval and sample and not sample.near_interval():
                # A delayed retry still extends the cooldown. It cannot
                # disprove a spacing that the request didn't exercise.
                return
        self.rechecking = False
        repeated = self.revisit_remaining > 0 or self.revisit
        retest = (self.probe is not None and self.lower_bound is not None and
                  self.probe <= self.lower_bound and not self.revisit)
        # Jumping across an old rejection doesn't invalidate it on failure.
        bound = self.lower_bound if self.accelerated or self.exploring else None
        self.accelerated = False
        if self.probe is not None and not self.revisit:
            # Once a range reopens, large steps can resume even after a
            # health pause ended exploration. Require the full caution
            # period on an early failure or repeated misses at that speed.
            early = successes < rule.recovery_successes
            large = self.working[-1] - self.probe > rule.burst_steps
            if self.rejected is None and (self.exploring or large) and (self.misses or early):
                self.probe_windows = rule.max_probe_windows
            elif (self.exploring and early) or self.rejected is None or self.probe_windows > 1:
                self.probe_windows = min(rule.max_probe_windows, 4 * self.probe_windows)
            # Charge a failed test in successful starts at the previous pace.
            # Larger losses take longer to repay. Discount background throttling.
            saving = self.seconds(rule, self.working[-1]) - interval
            excess = self.trial_loss + loss - self.baseline_loss - saving * successes
            # An isolated 429 in an otherwise healthy window is weaker
            # evidence than multiple misses or a long explicit cooldown.
            if self.eligible and not self.misses and loss <= max(interval, rule.first_retry_seconds or 0):
                saving = max(saving, 4 * rule.spacing_step_ms / 1000)
            self.retry_samples = min(rule.max_probe_windows * rule.probe_successes, ceil(max(0, excess) / saving))
            # A fast rejection or clustered misses on a speculative step
            # are fresh evidence against jumping across this region again.
            if self.exploring and (successes < 2 or (self.misses and early)):
                self.burst_bound = self.probe
        self.exploring = False
        self.trial_loss = 0
        self.misses.clear()
        if self.widening:
            # The wider trial also failed. Don't fall back to a faster
            # interval or immediately revisit the displaced speed.
            self.rejected = self.working[-1] + self.widening
            self.working = [s for s in self.working if s > self.rejected]
            self.widening = 0
        elif self.probe is not None:
            if retest:
                self.probe_delay = min(self.probe_delay * 2, rule.max_probe_windows)
            self.revisit = False
            self.rejected = max(self.probe, self.rejected) if bound is not None else self.probe
            self.probe = None
        elif self.working:
            # A burst can force a temporary rollback. Give a displaced
            # learned speed one recheck after the slower pace recovers.
            self.revisit = (self.settled or self.eligible is False) and not self.revisit_remaining
            self.rejected = self.working.pop()
        else:
            self.revisit = self.revisit and not interval
            # The first exponential retry may itself be too fast. Keep it
            # below the next probe even when it falls between grid points.
            excess_us = round((interval - rule.minimum(self.hourly)) * 1_000_000)
            self.rejected = max(self.rejected, excess_us // (rule.spacing_step_ms * 1000))
        # Keep the safety margin distinct from the actual rejected spacing.
        self.margin = max(0, bound - self.rejected) if bound is not None else 0
        # If even the entire fine range cannot repay a cooldown in one
        # trial, leave some room for jitter above the rejected pace.
        savings = rule.probe_successes * rule.fine_steps * rule.spacing_step_ms / 1000
        cooldown = rule.first_retry_seconds or rule.initial_retry
        expensive = cooldown > savings
        if repeated or (expensive and interval and not self.revisit):
            self.burst_bound = self.rejected
            self.margin = rule.burst_steps - 1
            if self.working:
                # Keep the last working interval on a failed retest.
                # Otherwise avoid adjacent fallbacks after costly bursts.
                costly = cooldown > rule.probe_successes * interval
                while not retest and (repeated or costly) and len(self.working) > 1:
                    if self.working[-1] >= self.rejected + rule.burst_steps:
                        break
                    self.working.pop()
                self.margin = min(self.margin, self.working[-1] - self.rejected - 1)
        if self.probe_windows > 1 and self.working:
            distance = self.working[-1] - self.rejected
            if distance > rule.fine_steps:
                # The fallback is outside the region where the test failed.
                self.probe_windows = 1
            elif not self.revisit:
                # Keep the proven interval until retest instead of immediately
                # walking back towards the same rejection in fine steps.
                self.margin = distance - 1
        if not self.revisit:
            self.steady = self.revisit_remaining = 0
            self.baseline_loss = 0

    def advance(self, rule: Policy, interval: float, successes: int, verified: int | None) -> None:
        stride = 8 if self.rejected is None else 4
        confirmed = self.probe is not None and not self.revisit
        if confirmed:
            # Compare time per successful request under the same background
            # availability. A marginal 5 ms win must pay for missed slots and
            # cooldowns, even if we reached the confirmation sample cap.
            previous = self.seconds(rule, self.working[-1]) + self.baseline_loss / rule.probe_successes
            if round(interval + self.trial_loss / successes, 9) >= round(previous, 9):
                self.reject(rule, interval, None, successes=successes)
                return
            # A profitable full stride can reclaim up to a quarter of the
            # remaining gap. Stay within the fine range unless far above plan.
            if interval > 2 * rule.minimum(self.hourly):
                stride = max(stride, self.probe // 4)
                # Require a full stride and a window without throttles
                # before a speculative search can jump past the fine range.
                if self.exploring and (self.working[-1] - self.probe < rule.fine_steps
                                       or any(b[2] for b in self.window)):
                    stride = min(stride, rule.fine_steps)
            elif self.working[-1] - self.probe >= stride:
                stride = max(stride, min(rule.fine_steps, self.probe // 4))
        # A profitable exploratory step can absorb isolated background
        # misses while there is still room. Near the limit, move one step.
        marginal = self.misses and self.trial_loss > self.baseline_loss
        if (self.accelerated or self.probe_windows > 1
                or (marginal and not (self.exploring and self.has_room(rule, interval)))):
            stride = 1
        if self.exploring and not self.has_room(rule, interval):
            # The first successful jump can itself consume the apparent
            # headroom. Keep the next trial within the burst margin, even
            # when better slot utilization made the jump profitable.
            stride = min(stride, 1 if self.misses else rule.burst_steps)
        self.accelerated = False
        if confirmed:
            self.probe_windows = max(1, self.probe_windows // 2)
            # One lucky trial shouldn't erase the measured background cost.
            # Discount it by a quarter with each confirmed improvement.
            measured = self.trial_loss * rule.probe_successes / successes
            self.baseline_loss = max(self.baseline_loss * .75, measured)
        self.misses.clear()
        self.trial_loss = 0
        if not self.working:
            # Establish a conservative upper bound after exponential backoff.
            excess = (interval - rule.minimum(self.hourly)) * 1000
            self.working.append(max(self.lower_bound + 1, ceil(excess / rule.spacing_step_ms)))
        elif self.probe is not None:
            if self.revisit:
                self.working.append(self.probe)
                self.rejected = self.probe - 1 if self.probe else None
                self.margin = 0
                # A narrow fallback costs little compared to another burst.
                # Retain it for a full trial when it is within the fine range.
                nearby = self.working[-2] - self.probe <= rule.fine_steps
                self.revisit_remaining = rule.probe_successes if nearby else rule.recovery_successes
                self.revisit = False
                self.probe = None
                return
            if self.lower_bound is not None and self.probe <= self.lower_bound:
                # Only a confirmed improvement can reopen a rejected range.
                self.rejected = None
                self.margin = 0
                self.probe_delay = 1
            self.working.append(self.probe)
        if self.revisit:
            self.probe = self.rejected
            return
        if self.rejected is None:
            # Keep a bounded history of nearby fallbacks, including the
            # ones learned before the previous rejection expired.
            self.working = self.working[-rule.probe_successes:]
            # A burst near this pace is stronger evidence than one failed
            # probe. Reclaim that range in fine steps until we clear it.
            if self.burst_bound is not None:
                if (self.working[-1] <= self.burst_bound - rule.burst_steps or
                        (stride >= 8 and self.eligible and not any(b[2] for b in self.window))):
                    self.burst_bound = None
                elif self.working[-1] - self.burst_bound <= rule.fine_steps:
                    stride = 1
            self.probe = max(0, self.working[-1] - stride) if self.working[-1] else None
            if self.probe is None:
                self.exploring = False
            return
        distance = self.working[-1] - self.lower_bound
        if distance <= 1:
            self.probe = None
        elif distance <= rule.fine_steps:
            self.probe = self.working[-1] - 1
        else:
            self.probe = self.lower_bound + ceil(distance / 4)
        target = self.faster_target(rule, verified)
        if target is not None and self.probe is not None and target < self.probe:
            self.probe = target
            self.accelerated = True

    def view(self, rule: Policy) -> dict:
        status = ("rechecking" if self.rechecking or (self.revisit and self.probe is not None) else
                  "learned" if self.settled else "testing" if self.probe is not None else
                  "restoring" if self.working else "backoff")
        return dict(status=status, working_seconds=self.seconds(rule, self.working[-1]) if self.working else None,
                    rejected_seconds=self.seconds(rule, self.rejected) if self.rejected is not None else None)


def _spacing(state: dict, hourly: int) -> _Spacing | None:
    value = state.get("spacing")
    if value and value["hourly"] == hourly:
        return _Spacing(**value)
    return None


def _recovery_goal(rule: Policy, spacing: _Spacing | None) -> int:
    # Confirm fine adjustments and large jumps into the fine range.
    # A large jump has no nearby fallback if we accept it too soon.
    if spacing and not spacing.revisit and spacing.probe is not None:
        step = spacing.working[-1] - spacing.probe
        bound = spacing.lower_bound
        if (spacing.accelerated or spacing.exploring or step == 1 or bound is None
                or (step > rule.fine_steps and spacing.probe - bound <= rule.fine_steps)):
            # Keep successes after an isolated rejection. Give a marginal
            # gain up to eight windows to pay for the lost time.
            saving = step * rule.spacing_step_ms / 1000 + spacing.baseline_loss / rule.probe_successes
            goal = rule.probe_successes * spacing.probe_windows
            if spacing.misses and saving:
                needed = int(spacing.trial_loss / saving) + 1
                return max(goal, min(rule.max_probe_windows * rule.probe_successes, needed))
            return goal
    return rule.recovery_successes


def _interval(rule, data, state, interval, spacing):
    if spacing and spacing.working:
        if spacing.widening:
            return spacing.seconds(rule, spacing.working[-1] + spacing.widening)
        return spacing.seconds(rule, spacing.probe if spacing.probe is not None else spacing.working[-1])
    if not state["level"]:
        return interval
    # Where the provider has a per-request floor, back off from that
    # spacing. The hourly cutoff is enforced independently.
    base = interval if spacing and interval else max(interval, 3600 / data["requests_per_hour"])
    gap = max(interval, min(rule.max_retry, base * rule.multiplier ** state["level"]))
    if spacing:
        gap = max(gap, spacing.seconds(rule, spacing.lower_bound + 1))
    return gap


def _recover(rule: Policy, state: dict, spacing: _Spacing | None, interval: float,
             sample: pacing.Sample | None, verified: int | None) -> None:
    # Sparse polls and searches waiting on a separate endpoint limit don't
    # demonstrate that a faster account-wide interval is sustainable.
    if spacing and spacing.widening and (not sample or not sample.near_interval()):
        return
    if spacing and (spacing.accelerated or spacing.exploring) and sample is None:
        return
    if interval and spacing and spacing.probe is not None and sample:
        # Near the lower bound, writer delay can hide an unsustainable target.
        fine = _recovery_goal(rule, spacing) >= rule.probe_successes
        if not sample.near_interval(slack_ms=2 * rule.spacing_step_ms if fine else None):
            return
        if fine:
            spacing.trial_loss += sample.overrun
    state["successes"] += 1
    if state["successes"] < _recovery_goal(rule, spacing):
        return
    successes = state["successes"]
    state["successes"] = 0
    if spacing:
        if spacing.rechecking:
            if spacing.widening:
                spacing.confirm_wider(rule)
            spacing.rechecking = False
            spacing.throttles = 0
            if spacing.settled:
                return
        # The first successful backoff interval brackets the search. Do
        # not step down through any intervening levels that already failed.
        state["level"] = 0
        spacing.advance(rule, interval, successes, verified)
    else:
        state["level"] -= 1


def observe(db, provider, now, instance_id, error=None, *, sample: pacing.Sample | None = None):
    """One outcome per attempted request, including failures recovered by fallback."""
    rule = policy(provider)
    state = _state(db, provider)
    limited = isinstance(error, HTTPError) and error.code == 429
    unavailable = isinstance(error, HTTPError) and 500 <= error.code < 600
    # A 503 signals service unavailability. Other server errors can be
    # specific to one resource, whose scheduler handles its own retry.
    instructed = 0
    if rule.spacing_step_ms and unavailable and error.code == 503:
        instructed = min(7*86400, retry_after_seconds(error, now))
    if not limited and not instructed and not state["level"] and not state.get("spacing") and not rule.interval and not rule.detect:
        return
    config = configuration(db, provider)
    data = quota(db, provider, now, config=config)
    hourly = data["requests_per_hour"]
    spacing = _spacing(state, hourly)
    interval = _interval(rule, data, state, config["interval_seconds"], spacing)
    # An overlapping response may belong to an earlier test or a different
    # plan. Always honor its cooldown, but don't judge the new speed by it.
    epoch = state.get("throttle_epoch", 0)
    current = not rule.spacing_step_ms or sample is None or (
        sample.interval_seconds == interval and sample.throttle_epoch in (None, epoch))
    cooling = rule.spacing_step_ms and (data["pause_until"] or "") > stamp(now)
    verified = None
    if current and rule.spacing_step_ms:
        settings = config["automatic"] | config["overrides"]
        if settings.get("probe_minutes") or not interval:
            state.pop("pace_evidence", None)
        elif sample and not cooling:
            instant = int(now.timestamp())
            window = _probe_window(settings, interval)
            evidence = _evidence(state, hourly, instant, window)
            if not unavailable:
                evidence.record(rule, interval, sample, instant, window, error)
            if limited and spacing and spacing.probe is not None and not spacing.revisit:
                evidence.verified = None
            state["pace_evidence"] = vars(evidence)
            verified = evidence.verified
            if limited and not spacing and verified == 0:
                # A proven configured interval gets the usual recheck
                # after an isolated 429, just like a learned interval.
                spacing = _Spacing(hourly, working=[0], rejected=None)
    if current and rule.spacing_step_ms and limited and not spacing:
        # Recheck an hourly-only provider's unpaced setting directly.
        spacing = _Spacing(hourly, revisit=not interval)
    widening = 0
    if (current and rule.spacing_step_ms and not cooling and spacing and sample
            and (limited or unavailable or error is None)):
        health = spacing.health(now, settings, interval, status=error.code if error else 200)
        if interval and not unavailable:
            widening = spacing.check_jitter(rule, settings, int(now.timestamp()), health, sample, limited)
    if limited:
        # Charge the cooldown even if the observation belongs to an older
        # experiment. Only the active trial can change the learned pace.
        if current and rule.spacing_step_ms:
            if spacing.rechecking and spacing.settled and state["successes"] >= 2:
                spacing.throttles = 0
            state["throttle_epoch"] = epoch + 1
        level = spacing.throttles if spacing else state["level"]
        if current:
            level = level + 1 if spacing else min(6, level + 1)
        delay = retry_delay(provider, error, now, level,
                            first_retry_seconds=config["overrides"].get("first_retry_seconds"))
        if current:
            keep_trial = False
            if spacing:
                if sample and sample.near_interval():
                    keep_trial = spacing.tolerate(rule, interval, state["successes"], delay)
                spacing.throttles = level
                # A burst still takes the normal rollback path. Only
                # interspersed rejections qualify for a measured widening.
                if widening and level == 1:
                    spacing.close_gaps.clear()
                    spacing.widening = widening
                    spacing.rechecking = True
                elif not keep_trial:
                    spacing.reject(rule, interval, sample, loss=max(delay, interval), successes=state["successes"])
            if not spacing or not spacing.working:
                state["level"] = min(6, state["level"] + 1)
            if not keep_trial:
                state["successes"] = 0
        error.backoff_seconds = delay
        instructed = delay
    elif current and error is not None:
        # A transient outage is a worker/availability signal. It is not
        # evidence that an otherwise successful interval was too short.
        if not (spacing and unavailable):
            state["successes"] = 0
    elif current and not cooling:
        if spacing and not spacing.rechecking:
            spacing.throttles = 0
        if spacing and spacing.settled and not spacing.rechecking:
            if not interval or (sample and sample.near_interval()):
                close = interval and sample.near_interval(slack_ms=2 * rule.spacing_step_ms)
                spacing.retest(rule, interval, settings.get("probe_minutes"), sample.overrun if close else 0,
                               verified, settings=settings if close else None)
        elif state["level"] or spacing:
            # A health hold suspends new tests. Recovery at the fallback
            # and validation of a displaced working speed must still finish.
            if not spacing or spacing.eligible is not False or not spacing.working or spacing.rechecking or spacing.revisit:
                _recover(rule, state, spacing, interval, sample, verified)
    if current and spacing and spacing.eligible is False and spacing.probe is not None and not spacing.revisit:
        # Suspend exploration at the last proven interval. A service outage
        # alone does not establish a new rejected bound.
        spacing.probe = None
        spacing.exploring = spacing.accelerated = False
        spacing.trial_loss = 0
        spacing.misses.clear()
        state["successes"] = 0
    if instructed:
        until = stamp(now + timedelta(seconds=instructed))
        data["pause_until"] = max(until, data["pause_until"] or until)
    if rule.spacing_step_ms:
        for key in ("ramp", "holds", "recovered_at", "spacing"):
            state.pop(key, None)
        if spacing:
            state["spacing"] = vars(spacing)
    state["finished"] = stamp(now)
    with db:
        if instructed:
            store_quota(db, data)
        if instance_id:
            _record(db, provider, instance_id, state)


def limits(db, provider, now):
    config = configuration(db, provider)
    data = quota(db,provider,now,config=config)
    state = _state(db,provider)
    rule = policy(provider)
    current = stamp(now)
    spacing = _spacing(state, data["requests_per_hour"])
    interval = _interval(rule,data,state,config["interval_seconds"],spacing)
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
    probe = None
    if spacing:
        settings = config["automatic"] | config["overrides"]
        probe = spacing.health(now, settings, interval)
        evidence = _evidence(state, configured, int(now.timestamp()), probe["window_seconds"])
        target = spacing.faster_target(rule, evidence.verified) if not settings.get("probe_minutes") else None
        probe["accelerated"] = spacing.accelerated or (spacing.settled and not spacing.rechecking and target is not None)
        probe["exploring"] = spacing.exploring
        probe["confirmation_windows"] = spacing.probe_windows
        probe["jitter_margin_ms"] = spacing.widening * rule.spacing_step_ms
        if spacing.settled and spacing.working[-1] and not spacing.widening:
            goal = spacing.retest_goal(rule, interval, settings.get("probe_minutes"), target)
            probe.update(steady=spacing.steady, retest_successes=goal)
    return dict(configured_per_hour=configured, effective_per_hour=0 if blocked else round(effective,2),
                interval_seconds=interval, configured_interval_seconds=config["interval_seconds"], concurrency=config["concurrency"],
                start_spacing=config["start_spacing"], workers=config.get("workers"),
                automatic=config["automatic"], overrides=config["overrides"], endpoints=config["endpoints"],
                endpoint_next_at=endpoint_next_at, attempts=data["live_attempts"]+data["archive_attempts"],
                reason=reason or ("adaptive_backoff" if state["level"] else None),
                level=state["level"], successes=state["successes"], recovery_successes=_recovery_goal(rule, spacing),
                probe=probe,
                spacing=spacing.view(rule) if spacing else None, throttle_epoch=state.get("throttle_epoch", 0),
                next_at=gate, blocked_until=blocked, pause_until=pause if pause and pause>current else None)


def worker_gap(rate,now):
    # Preserve the full recovery gap at dispatch, even if the writer
    # reservation and the actual request started at different times.
    if rate["start_spacing"] or rate.get("spacing"):
        return rate["interval_seconds"]
    # An earlier poll may have already waited out the entire interval.
    return rate["interval_seconds"] if rate["next_at"]>stamp(now) else rate["configured_interval_seconds"]


def live_gate(db, provider, now):
    return limits(db,provider,now)["next_at"]


def cooldown(db, provider, now, error):
    if isinstance(error, HTTPError) and error.code==429:
        observe(db,provider,now,None,error)
