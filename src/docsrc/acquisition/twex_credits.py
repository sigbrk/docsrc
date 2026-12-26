"""Installation-wide TwexAPI credit state. Persist only aggregate usage, never keys or queries."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from threading import RLock
from uuid import uuid4

from docsrc.core.commands import IntegrityError
from docsrc.core.filesystem import fsync_dir, read_regular, write_new

_FILE = "twexapi-usage.json"
_lock = RLock()
_cache: dict[Path, dict] = {}


def now() -> datetime:
    return datetime.now(timezone.utc)


def _read(state: Path) -> dict:
    if state not in _cache:
        try:
            data = json.loads(read_regular(state / _FILE, 128 * 1024))
        except IntegrityError as exc:
            if not isinstance(exc.__cause__, FileNotFoundError):
                raise
            data = {}
        _cache[state] = data
    return _cache[state]


def _save(state: Path, data: dict) -> None:
    tmp = state / (".twexapi-" + uuid4().hex)
    try:
        write_new(tmp, json.dumps(data, separators=(",", ":")).encode())
        os.replace(tmp, state / _FILE)
        fsync_dir(state)
        _cache[state] = data
    finally:
        tmp.unlink(missing_ok=True)


def clear(state: Path) -> None:
    with _lock:
        (state / _FILE).unlink(missing_ok=True)
        _cache.pop(state, None)


def status(state: Path) -> dict:
    with _lock:
        data = _read(state)
        return {k: data[k] for k in ("credits", "checked_at", "exhausted", "problem",
                "next_check", "check_error", "tier", "rate_limit_per_minute") if k in data}


def update(state: Path, **values) -> None:
    with _lock:
        data = {**_read(state), **values}
        if "credits" in values:
            data["spent"] = 0
        if values.get("exhausted"):
            data["next_check"] = (now() + timedelta(days=1)).isoformat(timespec="microseconds")
            if values.get("credits") is None:
                data.pop("checked_at", None)
        elif values.get("exhausted") is False:
            data.pop("next_check", None)
        if "checked_at" in values:
            data.pop("check_error", None)
        _save(state, data)


def estimate(endpoint: str, units: int) -> int:
    return max(1, units) * (15 if endpoint == "search" else 5)


def record(state: Path, lane: str, endpoint: str, units: int = 1) -> None:
    """One estimated charge per successful response, including filtered rows."""
    instant = now()
    hour = int(instant.timestamp() // 3600)
    cost = estimate(endpoint, units)
    with _lock:
        data = dict(_read(state))
        data.setdefault("started", instant.timestamp())
        hours = {k: v for k, v in data.get("hours", {}).items() if hour-168 < int(k) <= hour}
        bucket = Counter(hours.get(str(hour), {}))
        if endpoint == "free":
            bucket["avoided"] += cost
        else:
            bucket[lane] += cost
            bucket[endpoint + "_calls"] += 1
            bucket[endpoint + "_cost"] += cost
            data["spent"] = data.get("spent", 0) + cost
        hours[str(hour)] = dict(bucket)
        data["hours"] = hours
        _save(state, data)


def summary(state: Path) -> dict:
    with _lock:
        data = _read(state)
        result = status(state)
    instant = now().timestamp()
    hour = int(instant // 3600)
    totals = Counter()
    for k, bucket in data.get("hours", {}).items():
        if hour-168 < int(k) <= hour:
            totals.update(bucket)
    days = min(7, max(1, (instant-data.get("started", instant))/86400))
    balance = data.get("credits")
    if balance is None and not data.get("exhausted"):
        return result
    left = 0 if data.get("exhausted") else max(0, balance - data.get("spent", 0))
    live = totals["live"] + totals["adaptive"]
    usage = {"paid_live": live + totals["avoided"], "adaptive": totals["adaptive"],
             "live": live, "combined": live + totals["history"]}
    page_count = totals["page_calls"]
    page = totals["page_cost"] / page_count if page_count else 100
    with_lookups = page + (totals["lookup_cost"] / page_count if page_count else 0)
    result["forecast"] = {
        "remaining": left, "days_sampled": round(days, 1), "page_samples": page_count,
        "pages": int(left / page), "pages_with_lookups": int(left / with_lookups) if page_count else None,
        "lookups": left // 5, "search_results": left // 15,
        "daily": {k: round(v / days, 2) for k,v in usage.items()},
        "days": {k: round(left * days / v, 2) if v else None for k,v in usage.items()},
    }
    return result
