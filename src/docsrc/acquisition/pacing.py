"""Installation-local request slots. Only I/O workers wait here."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from threading import Condition, Lock
import time
from time import sleep

from . import backend_rates


class _Slots:
    def __init__(self):
        self.gate = Condition()
        self.running = 0
        self.last = None


_slots = {}
_lock = Lock()
_active = ContextVar("provider_slot", default=None)


def _wait(delay, on_defer):
    # A newly lowered cap can move the next slot minutes into the future.
    # Hand long waits back to the scheduler instead of parking an I/O worker.
    if delay > 30:
        if on_defer:
            on_defer(delay)
        raise TimeoutError("provider pacing exceeds the request budget")
    sleep(delay)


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


@contextmanager
def request(installation, service, interval, concurrency=1, *, endpoint=None, on_defer=None):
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
            while True:
                rate = interval() if callable(interval) else interval
                if isinstance(rate, dict):
                    start_spacing = rate.get("start_spacing", False)
                    workers = rate.get("workers")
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
    try:
        with backend_rates.measure(installation, service, workers) if workers else nullcontext():
            yield
    finally:
        _active.reset(token)
        with slots.gate:
            slots.running -= 1
            if concurrency == 1 and not start_spacing:
                slots.last = time.monotonic()
            slots.gate.notify_all()
