"""Bounded, writer-owned lookahead for independent archive items.

Claims only protect active I/O. The durable queue stays intact until the
writer has merged the response, so an interrupted claim needs no recovery.
"""
from datetime import datetime

from .base import history_request_id
from docsrc.acquisition.backend_rates import MAX_WORKERS

HEAD = "head"
PAGE = "page"


def before_target(state, entry):
    begin=state.get("options",{}).get("begin")
    return bool(begin and datetime.fromisoformat(entry["date"])<datetime.fromisoformat(begin))


def at_target(state):
    """Leave the boundary page and its continuation intact for an extension."""
    if state.get("search"):
        # Each paid query already enforces both dates. Advance only after the
        # entire window settles, even if a provider returns an old pinned post.
        return False
    if state["pending"]:
        return before_target(state,state["pending"][0])
    newest=state.get("page_newest")
    return bool(newest and before_target(state,{"date":newest}))


def choose_lookup(adapter, state, active, backend, width):
    """An adapter may prepare an independent read, never a Save or cursor change."""
    if not hasattr(adapter, "prepare_lookup") or width < 2:
        return None
    # Limit retained evidence as well as simultaneous requests. Do not
    # speculate past another occurrence of an identity on the same page.
    seen = set()
    for index, entry in enumerate(state["pending"][:min(width, MAX_WORKERS)]):
        key = history_request_id(entry)
        if before_target(state,entry):
            break
        if entry["id"] in seen:
            continue
        seen.add(entry["id"])
        if not index or key in active or entry.get("lookup_done"):
            continue
        task = adapter.prepare_lookup(state, entry, backend)
        if task:
            return key, task
    return None


def merge_head(state, latest, original):
    """Only the head may settle an item. Siblings own their independent bytes."""
    updates = {history_request_id(e): e for e in latest["pending"]}
    state["pending"] = [e if history_request_id(e) == original else updates[history_request_id(e)]
                        for e in state["pending"]]
    # A lookahead may have paused the job while the head was in flight.
    for field in ("prefetched", "prefetch_failed", "recent_pages", "replay_pause", "replay_page", "paused_at",
                  "pagination_pause"):
        if field in latest:
            state[field] = latest[field]


def accept_lookup(adapter, state, key, result, failure):
    """Re-find a moving queue entry by durable occurrence, never by index."""
    entry = next((e for e in state["pending"] if history_request_id(e) == key), None)
    if entry is None:
        return
    if result is None:
        # The ordinary head path handles retries, pause and skip for this
        # item. A speculative failure must never skip a different item.
        entry["lookup_done"] = True
    else:
        adapter.accept_lookup(state, entry, result, failure)
