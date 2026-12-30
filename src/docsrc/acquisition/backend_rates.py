"""Installation-local rate overrides shared by the writer and acquisition workers."""
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import json
from math import ceil
import os
from threading import Event, RLock
from time import perf_counter
from typing import NamedTuple
from urllib.error import HTTPError
from uuid import uuid4

from docsrc.core.commands import IntegrityError
from docsrc.core.filesystem import fsync_dir, read_regular, write_new

MAX_WORKERS = 64
DEFAULT_CEILING = 32
# One request budget and one trusted HTTPS origin per provider. Publisher
# feeds and subscriber sessions must never train a cross-origin pace.
API_HOSTS = {
    "twitter": "api.fxtwitter.com",
    "twexapi": "api.twexapi.io",
    "pubmed": "eutils.ncbi.nlm.nih.gov",
    "reddit": "arctic-shift.photon-reddit.com",
    "youtube": "www.youtube.com",
}
ADAPTIVE = ("twitter", "twexapi")
MAX_HOURLY = 72_000
MAX_PROBE_MINUTES = 240
MAX_WINDOW_MINUTES = 60
MAX_PROBE_SAMPLES = 512
PROBE_DEFAULTS = dict(probe_window_minutes=2, probe_samples=48, probe_resume_percent=5, probe_pause_percent=8)
MAX_FIRST_RETRY_SECONDS = 10
_FILE = "backend-rates.json"
_lock = RLock()
_cache = {}


def worker_limit(provider: str) -> int:
    return MAX_WORKERS if provider in ADAPTIVE else 4


class _Start(NamedTuple):
    at: float
    interval: float
    idle_since: float | None


class _Load:
    """Process-local observations. Never hold this lock while waiting for a slot."""
    def __init__(self):
        self.starts: deque[_Start] = deque()
        self.prior = None
        self.in_flight = 0
        self.idle_since = None
        self.on_start = None
        self.latencies = deque(maxlen=32)
        self.active = self.peak = self.completed = self.recovery = 0
        self.generation = 0
        self.recovery_cause = None
        self.width = None
        self.last = None

    def target(self, qps: float) -> int:
        if len(self.latencies) < 4:
            return initial_width(qps)
        # Cover recurring slow responses without scaling to a single outlier.
        mean = sum(self.latencies) / len(self.latencies)
        tail = sorted(self.latencies)[-2]
        return max(1, ceil(qps * max(1.2 * mean, tail)))

    def trim(self, now: float):
        while self.starts and self.starts[0].at <= now - 60:
            self.prior = self.starts.popleft()

    def snapshot(self, qps: float, ceiling: int, manual: int | None) -> dict:
        now = perf_counter()
        self.trim(now)
        if not self.active and self.last is not None and now - self.last > 300:
            self.__init__()
        mean = sum(self.latencies) / len(self.latencies) if self.latencies else None
        target = self.target(qps)
        width = min(ceiling, self.width or target)
        reason = ("manual" if manual else "provider_recovery" if self.recovery else
                  "resource_ceiling" if target > ceiling and width == ceiling else
                  "learning" if len(self.latencies) < 4 else
                  "limited_demand" if target > width and self.peak < width else
                  "adjusting" if target != width else "latency")
        return dict(active=self.active, starts_60s=len(self.starts),
                    recovery_remaining=self.recovery, recovery_cause=self.recovery_cause,
                    starts_per_second=round(len(self.starts)/60, 3),
                    latency_ms=round(mean*1000) if mean is not None else None,
                    samples=len(self.latencies), ceiling=ceiling, automatic=width,
                    target=target, reason=reason, qps=qps)

    def finish(self, settings: dict, started: float, error: BaseException | None,
               duration: float | None):
        self.last = perf_counter()
        width = self.width or settings["automatic"]
        if error is not None:
            # The learner accounts for 429s at the shared start gate. Reducing
            # width as well prevents overlapping slow reads at that pace.
            # Missing/private posts are not evidence of provider overload.
            if isinstance(error, HTTPError) and error.code < 500:
                return
            if isinstance(error, OSError):
                # Only requests dispatched after this reduction can judge it.
                self.generation += 1
                self.recovery_cause = (error.code if isinstance(error, HTTPError) else "transport")
                self.width = max(1, width // 2)
                self.recovery = 8
                self.completed = self.peak = 0
            return
        self.latencies.append(self.last - started if duration is None else duration)
        self.completed += 1
        self.recovery = max(0, self.recovery - 1)
        if not self.recovery:
            self.recovery_cause = None
        if self.completed < 4:
            return
        target = self.target(settings["qps"])
        if target < width:
            width -= 1
        elif target > width and self.peak >= width and not self.recovery:
            width += 1
        self.width = min(width, settings["ceiling"])
        self.completed = 0
        self.peak = self.active


def initial_width(qps: float) -> int:
    return min(MAX_WORKERS, max(1, ceil(1.5 * qps)))


_loads = defaultdict(_Load)
_attempt = ContextVar("backend_attempt", default=None)


def start_timing(state, provider: str, interval: float) -> dict:
    """Summarize the rolling rate window outside the admission path."""
    with _lock:
        load = _loads[state, provider]
        now = perf_counter()
        load.trim(now)
        starts = tuple(load.starts)
        previous = load.prior
        end = _Start(now, interval, load.idle_since)
    timing = dict(starts=len(starts))
    if len(starts) >= 2:
        timing["mean_ms"] = round((starts[-1].at - starts[0].at) * 1000 / (len(starts) - 1))
    # A cooldown can span the window boundary or still be in progress.
    # Include only its overlap. Don't infer activity before the first start.
    if previous is None and not starts:
        return timing
    longest = excess = idle = 0.
    for current in (*starts, end):
        if previous is not None:
            longest = max(longest, current.at - max(now - 60, previous.at))
            # Each dispatch can have a different target. Use the current
            # target for the open gap, never for past pairs.
            late = max(0., current.at - max(now - 60, previous.at + current.interval))
            excess += late
            if current.idle_since is not None:
                idle += min(late, current.at - current.idle_since)
        previous = current
    timing.update(longest_ms=round(longest*1000), excess_ms=round(excess*1000), idle_excess_ms=round(idle*1000))
    return timing


def before_save(state, provider: str, rate: dict, duration: float) -> Callable[[], bool] | None:
    """Yield the writer if this save is likely to block the next start."""
    interval = rate["interval_seconds"]
    with _lock:
        load = _loads[state, provider]
        if not load.starts or load.active >= rate["concurrency"] or rate["blocked_until"]:
            return None
        remaining = load.starts[-1].at + interval - perf_counter()
        # Another writer operation may just have crossed the deadline.
        # Give a ready sibling a turn before adding a second save to the gap.
        if not -interval < remaining < duration:
            return None
        if load.on_start is None:
            load.on_start = Event()
        event = load.on_start
    # A competing request might be cancelled or lose its quota. Don't
    # wait more than a save's cost, or longer than one pacing interval.
    return lambda: event.wait(min(duration, interval))


def dispatched():
    """Count transport starts, excluding slots rejected by the writer's final check."""
    if (attempt := _attempt.get()) is not None:
        with _lock:
            load = attempt["load"]
            started = perf_counter()
            load.trim(started)
            load.starts.append(_Start(started, attempt["interval"], load.idle_since))
            load.idle_since = None
            if "started" not in attempt:
                load.in_flight += 1
            if load.on_start is not None:
                load.on_start.set()
                load.on_start = None
            attempt.update(started=started, generation=load.generation)
            load.peak = max(load.peak, load.active)


@contextmanager
def transport():
    """Track provider I/O only, excluding slot waits and processing after a read."""
    attempt = _attempt.get()
    if attempt is None:
        yield
        return
    if dispatch := attempt["dispatch"]:
        attempt["gaps"].update(dispatch())
    dispatched()
    activity = attempt["activity"]
    with activity(attempt["provider"]) if activity else nullcontext():
        try:
            yield
        finally:
            # The outer observer also includes pacing and writer time.
            attempt["duration"] = perf_counter() - attempt["started"]


def measured_write(timing: dict) -> None:
    """Keep child socket timing alongside the earlier parent dispatch."""
    if (attempt := _attempt.get()) is not None:
        attempt.setdefault("gaps", {}).update(timing)


def measured_latency(seconds: float):
    # Prefer transport timing over the whole slot, which includes writer work.
    if (attempt := _attempt.get()) is not None:
        attempt.setdefault("duration", seconds)


def failed(error: BaseException):
    # The adapter may handle a failed response and return a fallback plan.
    if (attempt := _attempt.get()) is not None:
        attempt["error"] = error
        if isinstance(error, HTTPError) and error.code == 429:
            error.dispatch_gaps = attempt.get("gaps", {})


@contextmanager
def measure(state, provider, settings, dispatch=None, activity=None, *, interval=0.):
    with _lock:
        load = _loads[state, provider]
        load.active += 1
    attempt = dict(load=load, provider=provider, dispatch=dispatch, activity=activity, gaps={}, interval=interval)
    token = _attempt.set(attempt)
    try:
        yield attempt["gaps"]
    except BaseException as exc:
        attempt.setdefault("error", exc)
        raise
    finally:
        _attempt.reset(token)
        with _lock:
            load.active -= 1
            if "started" in attempt:
                load.in_flight -= 1
                if not load.in_flight:
                    load.idle_since = perf_counter()
            if settings and attempt.get("generation") == load.generation:
                load.finish(settings, attempt["started"], attempt.get("error"), attempt.get("duration"))


def overrides(state, provider):
    if state is None:
        return {}
    with _lock:
        if state not in _cache:
            try:
                _cache[state] = json.loads(read_regular(state / _FILE, 65536))
            except IntegrityError as exc:
                if not isinstance(exc.__cause__, FileNotFoundError):
                    raise
                _cache[state] = {}
        return _cache[state].get(provider, {})


def save(state, provider, settings):
    with _lock:
        overrides(state, provider)
        data = {**_cache[state], provider: settings}
        tmp = state / (".rates-" + uuid4().hex)
        try:
            write_new(tmp, json.dumps(data).encode())
            os.replace(tmp, state / _FILE)
            fsync_dir(state)
            _cache[state] = data
        finally:
            tmp.unlink(missing_ok=True)


def resolve(state, provider, defaults, manual=None, *, minimum_gap=0):
    """Resolve a provider's detected limits and optional per-endpoint ceilings."""
    if manual is None:
        manual = overrides(state, provider)
    hourly = manual.get("requests_per_hour") or defaults["requests_per_hour"]
    width = manual.get("concurrency") or defaults.get("concurrency", 1)
    extra = {}
    if provider in ADAPTIVE:
        ceiling = manual.get("worker_ceiling") or DEFAULT_CEILING
        qps = 1 / max(3600 / hourly, minimum_gap)
        with _lock:
            workers = _loads[state, provider].snapshot(qps, ceiling, manual.get("concurrency"))
        width = manual.get("concurrency") or workers["automatic"]
        defaults = dict(defaults, concurrency=workers["automatic"])
        extra["workers"] = dict(workers, maximum=MAX_WORKERS, default_ceiling=DEFAULT_CEILING)
    endpoints = {name: min(hourly, manual.get("endpoints", {}).get(name) or limit)
                 for name, limit in defaults.get("endpoints", {}).items()}
    return dict(requests_per_hour=hourly, concurrency=width, endpoints=endpoints,
                automatic=defaults, overrides=manual, **extra, start_spacing=defaults.get("start_spacing", False))
