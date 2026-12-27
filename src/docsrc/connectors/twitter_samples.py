"""Estimate the mix of posts from existing X timeline reads, independent of intake."""
from __future__ import annotations

from docsrc.acquisition import twex_credits

MAX_PAGES = 64
# Keep only page fingerprints and counts. Legacy zero filtered counts may
# mean reposts were included, so distinguish them from measured zeroes.
Page = tuple[str, int, int | None]


def _page(metrics: dict) -> Page | None:
    signature = metrics.get("signature")
    returned = metrics.get("returned")
    if not isinstance(signature, str) or not signature or type(returned) is not int or returned <= 0:
        return None
    reposts = metrics.get("reposts", metrics.get("filtered_reposts"))
    if metrics.get("dated_search") or type(reposts) is not int or not 0 <= reposts <= returned:
        return None
    if "reposts" not in metrics:
        # Legacy search and profile reads shared the same telemetry phase.
        if metrics.get("estimated_credits") not in (0, twex_credits.estimate("page", returned)):
            return None
        return signature, returned, reposts or None
    return signature, returned, reposts


def _retained(root: dict, key: str, member: dict) -> list[Page]:
    """Bootstrap from both bounded histories on upgrade, within this membership."""
    if "timeline_sample" in member:
        return member["timeline_sample"]
    entries = [(attempt["at"], attempt["timeline"])
               for service in root.get("backend_metrics", {}).values()
               for attempt in service.get("recent", ())
               if attempt.get("source") == key and attempt.get("timeline") and not attempt.get("error")]
    entries.extend((run["started_at"], step["timeline"])
                   for run in root.get("live_polls", ()) if run.get("source") == key
                   for step in run.get("steps", ()) if step.get("timeline"))
    pages = {}
    for at, metrics in sorted(entries, key=lambda entry: entry[0]):
        if at >= member["created_at"] and (page := _page(metrics)):
            pages[page[0]] = page
    return list(pages.values())[-MAX_PAGES:]


def record(root: dict, key: str, metrics: dict) -> None:
    member = root.get("author_schedule", {}).get(key)
    if member and metrics.get("account_joined"):
        member["account_joined"]=metrics["account_joined"]
    # Search rows cannot measure repost share, but their matched author
    # metadata can fill a missing total. Prefer a live head over older pages.
    if member and metrics.get("statuses_count"):
        if metrics.get("dated_search") or metrics.get("request_cursor_id"):
            member.setdefault("statuses_count",metrics["statuses_count"])
        else:
            member["statuses_count"]=metrics["statuses_count"]
    if not member or not (page := _page(metrics)):
        return
    pages = _retained(root, key, member)
    # Repeated head polls, retries and provider switches can return the same IDs.
    recent = [p for p in pages if p[0] != page[0]]
    recent.append(page)
    member["timeline_sample"] = recent[-MAX_PAGES:]


def summary(root: dict, key: str, archive: dict | None, include_reposts: bool) -> dict:
    member = root["author_schedule"][key]
    pages = _retained(root, key, member)
    # An older paused job can outlive both request logs.
    if archive and not archive.get("recovery") and not archive.get("dated") and len(pages) < MAX_PAGES:
        last = _page(archive.get("last_page") or {})
        if last and all(p[0] != last[0] for p in pages):
            pages = [*pages, last]
    known = [p for p in pages if p[2] is not None or not include_reposts]
    return dict(pages=len(known), returned=sum(p[1] for p in known), reposts=sum(p[2] or 0 for p in known))
