"""Bounded, writer-owned lookahead for independent archive items.

Claims only protect active I/O. The durable queue stays intact until the
writer has merged the response, so an interrupted claim needs no recovery.
"""
from datetime import datetime

from .base import history_request_id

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


def entries(state):
    for page in (state,*state.get("prefetched",())):
        for entry in page["pending"]:
            if before_target(state,entry):
                return
            yield page,entry


def choose_lookup(adapter, state, active, backend):
    """The caller checks provider capacity once the next task is known."""
    if not hasattr(adapter,"prepare_lookup"):
        return None
    seen=set()
    for index,(page,entry) in enumerate(entries(state)):
        if entry["id"] in seen:
            continue
        seen.add(entry["id"])
        key=history_request_id(entry)
        if not index or key in active or entry.get("lookup_done"):
            continue
        task=adapter.prepare_lookup(state,entry,backend)
        if task:
            return key,task
    return None


def merge_head(state, latest, original, baseline):
    # Preserve siblings that finished while the head was suspended, including
    # removals. Only the ordered head owns the cursor and the date frontier.
    head=[e for e in state["pending"] if history_request_id(e)==original]
    state["pending"]=head+[e for e in latest["pending"] if history_request_id(e)!=original]
    for key,value in latest["counts"].items():
        state["counts"][key]=state["counts"].get(key,0)+value-baseline.get(key,0)
    # A returning page can both set and clear its own retry while the
    # head is suspended. Never resurrect a satisfied wait from the head.
    state.pop("prefetch_retry",None)
    for field in ("prefetched", "prefetch_failed", "prefetch_retry", "recent_pages", "replay_pause", "replay_page", "paused_at",
                  "pagination_pause","settled_oldest"):
        if field in latest:
            state[field]=latest[field]


def accept_lookup(adapter,state,key,result,failure,settled=None):
    for page,entry in entries(state):
        if history_request_id(entry)!=key:
            continue
        if settled:
            page["pending"].remove(entry)
            for outcome,count in settled["counts"].items():
                state["counts"][outcome]=state["counts"].get(outcome,0)+count
            if settled.get("focal_only"):
                state["focal_only"]=state.get("focal_only",0)+1
            page["settled_oldest"]=min(entry["date"],page.get("settled_oldest",entry["date"]),
                                       key=datetime.fromisoformat)
        elif result is None:
            entry["lookup_done"]=True
        else:
            adapter.accept_lookup(state,entry,result,failure)
        return


def advance_frontier(state) -> bool:
    if not state["pending"] and (oldest:=state.pop("settled_oldest",None)):
        state["oldest_at"]=min(oldest,state.get("oldest_at") or oldest,key=datetime.fromisoformat)
        return True
    return False
