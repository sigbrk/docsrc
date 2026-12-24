"""Bounded, per-service request history. No request URLs, headers or provider bodies."""
from collections import Counter
from datetime import datetime


def record(root, service, attempt, correction=False):
    hour = int(datetime.fromisoformat(attempt["at"]).timestamp() // 3600)
    data = root.setdefault("backend_metrics", {}).setdefault(service, {})
    buckets = data.setdefault("hours", {})
    for key in list(buckets):
        if int(key) <= hour - 192:
            del buckets[key]
    counts = Counter(buckets.get(str(hour), {}))
    if not correction:
        counts["requests"] += 1
        counts["ms"] += attempt["duration_ms"]
        counts[attempt["lane"]] += 1
        if attempt["fallback"]:
            counts["fallbacks"] += 1
    if attempt["error"]:
        counts["failed"] += 1
        counts["error/" + attempt["error"]] += 1
        if attempt["fallback"]:
            counts["fallback_failed"] += 1
    buckets[str(hour)] = dict(counts)
    data["recent"] = [attempt] + [old for old in data.get("recent", [])
        if old["id"] != attempt["id"] and hour - int(datetime.fromisoformat(old["at"]).timestamp() // 3600) < 24][:19]


def summary(root, service, now):
    data = root.get("backend_metrics", {}).get(service, {})
    hour = int(now.timestamp() // 3600)
    buckets = data.get("hours", {})
    today, baseline = Counter(), Counter()
    for key, counts in buckets.items():
        age = hour - int(key)
        if 0 <= age < 192:
            (today if age < 24 else baseline).update(counts)
    recent = [item for item in data.get("recent", [])
              if now.timestamp() - datetime.fromisoformat(item["at"]).timestamp() < 86400]
    return dict(counts=today, baseline=baseline,
                hourly=[buckets.get(str(h), {}) for h in range(hour-23, hour+1)],
                recent=recent)
