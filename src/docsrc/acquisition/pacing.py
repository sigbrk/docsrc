"""Installation-local request slots. Only I/O workers wait here."""
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import fcntl
from struct import Struct
from tempfile import NamedTemporaryFile
from threading import Condition, Lock
import time
from time import sleep

from . import backend_rates


@dataclass(frozen=True)
class Sample:
    """The admitted interval and transport measurements for this request."""
    interval_seconds: float
    gaps: dict
    throttle_epoch: int | None = None

    @property
    def gap_ms(self) -> int | None:
        return self.gaps.get("write_gap_ms", self.gaps.get("dispatch_gap_ms"))

    @property
    def overrun(self) -> float:
        """Extra seconds spent between starts, at transport measurement precision."""
        return max(0, (self.gap_ms or 0) - round(self.interval_seconds * 1000)) / 1000

    def near_interval(self, *, slack_ms: int | None = None) -> bool:
        gap = self.gap_ms
        target = self.interval_seconds * 1000
        return (gap is not None and round(target) <= gap <= target * 1.1 and
                (slack_ms is None or gap <= round(target) + slack_ms))


class _Slots:
    def __init__(self):
        self.gate = Condition()
        self.running = 0
        self.last = None
        self.dispatch = Lock()
        self.sent = None
        self.clock_file = None

    def send_limit(self, gap: float) -> tuple[str, float]:
        # Created under the dispatch lock. Only a monotonic timestamp crosses
        # between isolated HTTP workers. The parent owns the file lifetime.
        if self.clock_file is None:
            self.clock_file = NamedTemporaryFile(prefix="docsrc-pacing-")
        return self.clock_file.name, gap


_slots = {}
_lock = Lock()
_active = ContextVar("provider_slot", default=None)
send_limits = ContextVar("http_send_limits", default=())
_timestamp = Struct("d")


@contextmanager
def sending():
    """Space HTTP writes after connection setup. Never lock the response wait."""
    limits = send_limits.get()
    if not limits:
        yield {}
        return
    with ExitStack() as stack:
        clocks = []
        previous_writes = {}
        # Take the endpoint first. A waiting search must not block threads.
        for path, gap in limits:
            clock = stack.enter_context(open(path, "r+b", buffering=0))
            fcntl.flock(clock, fcntl.LOCK_EX)
            if previous := clock.read(_timestamp.size):
                last, = _timestamp.unpack(previous)
                name = "write_gap_ms" if path == limits[-1][0] else "search_write_gap_ms"
                previous_writes[name] = last
                delay = last + gap - time.monotonic()
                if delay > 0:
                    _wait(delay, None)
            clocks.append(clock)
        try:
            now = time.monotonic()
            yield {key: round((now - last) * 1000) for key, last in previous_writes.items()}
        finally:
            # Timestamp the completed write. A process can be descheduled
            # between permission to send and the socket write itself.
            sent = _timestamp.pack(time.monotonic())
            for clock in clocks:
                clock.seek(0)
                clock.write(sent)


def _wait(delay, on_defer):
    # A newly lowered cap can move the next slot minutes into the future.
    # Hand long waits back to the scheduler instead of parking an I/O worker.
    if delay > 30:
        if on_defer:
            on_defer(delay)
        raise TimeoutError("provider pacing exceeds the request budget")
    sleep(delay)


def endpoint_wait(installation, service: str, endpoint: str, gap: float) -> float:
    """Nonblocking scheduling hint. Dispatch still enforces the interval."""
    with _lock:
        group = _slots.get((installation, service, endpoint))
    sent = group.sent if group else None
    return max(0.0, sent + gap - time.monotonic()) if sent is not None else 0.0


def has_capacity(installation, service, concurrency):
    """Nonblocking hint for speculative work. request() still owns admission."""
    with _lock:
        slots = _slots.get((installation, service))
    if slots is None:
        return True
    # A worker holding the condition may itself be waiting for the writer.
    if not slots.gate.acquire(blocking=False):
        return False
    try:
        return slots.running < concurrency
    finally:
        slots.gate.release()


def _space_dispatch(slots, group, gap, endpoint_gap, on_defer):
    # The writer, credential checks and diagnostics can take different amounts
    # of time after admission. Space actual transport submissions too. Never
    # hold the global dispatch lock during an endpoint wait or a network read.
    with group.dispatch if group else nullcontext():
        if group and group.sent is not None:
            delay = group.sent + endpoint_gap - time.monotonic()
            if delay > 0:
                _wait(delay, on_defer)
        with slots.dispatch:
            if slots.sent is not None:
                delay = slots.sent + gap - time.monotonic()
                if delay > 0:
                    _wait(delay, on_defer)
            limits = [group.send_limit(endpoint_gap)] if group and endpoint_gap else []
            if gap:
                limits.append(slots.send_limit(gap))
            send_limits.set(tuple(limits))
            sent = time.monotonic()
            gaps = {}
            if slots.sent is not None:
                gaps["dispatch_gap_ms"] = round((sent - slots.sent) * 1000)
            slots.sent = sent
            if group:
                if endpoint_gap and group.sent is not None:
                    gaps["search_gap_ms"] = round((sent - group.sent) * 1000)
                group.sent = sent
            return gaps


@contextmanager
def request(installation, service, interval, concurrency=1, *, endpoint=None, on_defer=None, activity=None):
    key = (installation, service)
    # Standalone acquisition can enter the same guard as its calling poll.
    if _active.get() == key:
        yield
        return
    with _lock:
        slots = _slots.setdefault(key, _Slots())
        group = _slots.setdefault((*key, endpoint), _Slots()) if endpoint else None

    # Queue slower endpoints separately, without monopolizing a provider slot.
    with group.gate if group else nullcontext():
        if group and group.last is not None:
            rate = interval() if callable(interval) else interval
            hourly = rate["endpoints"].get(endpoint)
            if hourly and (delay := group.last + 3600 / hourly - time.monotonic()) > 0:
                _wait(delay, on_defer)
        with slots.gate:
            start_spacing = False
            workers = None
            epoch = None
            endpoint_gap = 0
            while True:
                rate = interval() if callable(interval) else interval
                if isinstance(rate, dict):
                    start_spacing = rate.get("start_spacing", False)
                    workers = rate.get("workers")
                    epoch = rate.get("throttle_epoch")
                    if group and (hourly := rate["endpoints"].get(endpoint)):
                        endpoint_gap = 3600 / hourly
                    concurrency = rate["concurrency"]
                    rate = rate["interval_seconds"]
                if slots.running < concurrency:
                    break
                slots.gate.wait()
            now = time.monotonic()
            if slots.last is not None and (delay := slots.last + rate - now) > 0:
                _wait(delay, on_defer)
            slots.last = time.monotonic()
            if group:
                group.last = slots.last
            slots.running += 1
    token = _active.set(key)
    limits_token = send_limits.set(())
    try:
        def dispatch():
            return _space_dispatch(slots, group, rate, endpoint_gap, on_defer)
        measured = workers or (epoch is not None and service in backend_rates.API_HOSTS)
        measurement = (backend_rates.measure(installation, service, workers, dispatch, activity, interval=rate)
                       if measured else nullcontext())
        with measurement as gaps:
            yield Sample(rate, gaps, epoch) if gaps is not None else None
    finally:
        send_limits.reset(limits_token)
        _active.reset(token)
        with slots.gate:
            slots.running -= 1
            if concurrency == 1 and not start_spacing:
                slots.last = time.monotonic()
            slots.gate.notify_all()
