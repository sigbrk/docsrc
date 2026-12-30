"""Installation-local rate overrides shared by the writer and acquisition workers."""
import json
import os
from threading import RLock
from uuid import uuid4

from docsrc.core.commands import IntegrityError
from docsrc.core.filesystem import fsync_dir, read_regular, write_new

MAX_WORKERS = 8
MAX_HOURLY = 72_000
_FILE = "backend-rates.json"
_lock = RLock()
_cache = {}


def worker_limit(provider: str) -> int:
    return MAX_WORKERS if provider in ("twitter", "twexapi") else 4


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


def resolve(state, provider, defaults, manual=None):
    """Resolve a provider's detected limits and optional per-endpoint ceilings."""
    if manual is None:
        manual = overrides(state, provider)
    hourly = manual.get("requests_per_hour") or defaults["requests_per_hour"]
    width = manual.get("concurrency") or defaults.get("concurrency", 1)
    endpoints = {name: min(hourly, manual.get("endpoints", {}).get(name) or limit)
                 for name, limit in defaults.get("endpoints", {}).items()}
    return dict(requests_per_hour=hourly, concurrency=width, endpoints=endpoints,
                automatic=defaults, overrides=manual, start_spacing=defaults.get("start_spacing", False))
