"""Installation-local request slots. Only I/O workers wait here."""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import BoundedSemaphore, Lock
import time
from time import sleep


class _Slots:
    def __init__(self, concurrency):
        self.free = BoundedSemaphore(concurrency)
        self.lock = Lock()
        self.finished = None


_slots = {}
_lock = Lock()
_active = ContextVar("provider_slot", default=None)


@contextmanager
def request(installation, service, interval, concurrency=1):
    key = (installation, service)
    # Standalone acquisition can enter the same guard as its calling poll.
    if _active.get() == key:
        yield
        return
    with _lock:
        if key not in _slots:
            _slots[key] = _Slots(concurrency)
        slots = _slots[key]
    with slots.free:
        # A preceding worker may have just changed the adaptive rate.
        if callable(interval):
            interval = interval()
        with slots.lock:
            now = time.monotonic()
            if slots.finished is not None:
                delay = slots.finished + interval - now
                if delay > 0:
                    sleep(delay)
            slots.finished = time.monotonic()
        token = _active.set(key)
        try:
            yield
        finally:
            _active.reset(token)
            with slots.lock:
                slots.finished = time.monotonic()
