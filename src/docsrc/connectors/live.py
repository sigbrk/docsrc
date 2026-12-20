"""Installation-local poll timelines, independent of durable scheduler state."""
from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import contextmanager
from datetime import datetime, timezone
import os
from threading import Lock
import time
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import uuid4

from docsrc.acquisition.network import Redirect, failure_detail
from docsrc.acquisition.provider_read import request_observer

MAX_INSTANCES = 100


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class LivePolls:
    """A reader can take a snapshot even while the writer is blocked in a save.

    Live and manual work can overlap. Finished runs never evict active ones.
    Values published under the lock are replaced, never mutated in place.
    """
    def __init__(self):
        raw = os.getenv("DOCSRC_LIVE_POLL_HISTORY", "8")
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 3 or not 1 <= int(raw) <= 100:
            raise ValueError("DOCSRC_LIVE_POLL_HISTORY requires an integer from 1 to 100")
        self.limit = int(raw)
        self.lock = Lock()
        self.active: dict[str, LivePoll] = {}
        self.history: OrderedDict[tuple[str, str], deque] = OrderedDict()

    def start(self, collection: str, generation: str, kind: str, source: str | None,
              origin: str, page: int | None = None) -> LivePoll:
        run = LivePoll(self, (collection, generation), kind, source, origin, page)
        with self.lock:
            self.active[run.id] = run
        return run

    def view(self, collection: str, generation: str) -> list[dict]:
        key = (collection, generation)
        with self.lock:
            return [run.snapshot() for run in self.active.values() if run.key == key] + list(self.history.get(key, ()))


class LivePoll:
    def __init__(self, owner: LivePolls, key: tuple[str, str], kind: str, source: str | None,
                 origin: str, page: int | None):
        self.owner = owner
        self.key = key
        self.id = uuid4().hex
        self.kind = kind
        # Never retain a feed path, cursor, query, provider body or request headers.
        if source and kind in {"rss", "substack"}:
            source = urlsplit(source).hostname
        self.info = dict(id=self.id, source=source, origin=origin, page=page, started_at=_now())
        self.steps: dict[str, dict] = {}

    def snapshot(self) -> dict:
        return {**self.info, "steps": list(self.steps.values())}

    def step(self, name: str, **fields) -> None:
        # Coalesce item progress and repeated requests of the same kind.
        # One bounded slot per phase, regardless of the number of items.
        with self.owner.lock:
            if self.id in self.owner.active:
                self.steps[name] = dict(phase=name, at=_now(), **fields)

    def finish(self, outcome: str, **fields) -> None:
        with self.owner.lock:
            if self.owner.active.pop(self.id, None) is None:
                return
            history = self.owner.history
            if self.key not in history:
                if len(history) >= MAX_INSTANCES:
                    history.popitem(last=False)
                history[self.key] = deque(maxlen=self.owner.limit)
            history.move_to_end(self.key)
            history[self.key].appendleft(dict(self.snapshot(), outcome=outcome, finished_at=_now(), **fields))

    def classification(self, size: int, *, failed: bool | None = None) -> None:
        last = self.steps.get("classifier", {})
        self.step("classifier", pending=size if failed is None else 0,
                  assessed=last.get("assessed", 0)+(size if failed is False else 0),
                  failed=last.get("failed", 0)+(size if failed else 0))

    def wrap(self, work: Callable) -> Callable:
        # Install the observer only on the worker for this specific step.
        # A suspended generator must never leak context to another poll.
        def observed(*args, **kwargs):
            token = request_observer.set(self.request)
            try:
                return work(*args, **kwargs)
            finally:
                request_observer.reset(token)
        return observed

    @contextmanager
    def request(self, url: str, host: str, seconds: float):
        path = urlsplit(url).path
        phase = "request"
        if self.kind == "twitter":
            phase = ("timeline" if path.endswith("/statuses") else
                     "media" if host.endswith(".twimg.com") else "thread")
        elif self.kind == "substack":
            phase = "article" if path.startswith("/api/v1/posts/") else "listing" if path.endswith("/archive") else "feed"
        elif self.kind == "rss" or self.kind == "youtube" and path.endswith("/videos.xml"):
            phase = "feed"
        elif self.kind == "reddit":
            phase = {"/api/posts/search": "posts", "/api/comments/search": "comments",
                     "/api/posts/ids": "parents"}.get(path, "request")
        elif self.kind == "pubmed":
            phase = "search" if path.endswith("/esearch.fcgi") else "records"
        started = time.monotonic()
        with self.owner.lock:
            previous = self.steps.get(phase, {})
            entry = dict(phase=phase, at=_now(), host=host, seconds=seconds, number=previous.get("number", 0)+1)
            if previous:
                entry["failed"] = previous.get("failed", 0) + int(
                    previous.get("status", 0) >= 400 or "error" in previous)
                if last := previous.get("error") or previous.get("last_failure"):
                    entry["last_failure"] = last
                if previous.get("status", 0) >= 400:
                    entry["last_failure"] = f'HTTP {previous["status"]}'
            if self.id in self.owner.active:
                self.steps[phase] = entry
        try:
            yield
        except HTTPError as exc:
            self._response(entry, started, status=exc.code)
            raise
        except Redirect:
            self._response(entry, started, redirected=True)
            raise
        except Exception as exc:
            detail = failure_detail(exc) if isinstance(exc, (OSError, ValueError)) else "Request failed"
            self._response(entry, started, error=detail)
            raise
        else:
            self._response(entry, started, status=200)

    def _response(self, entry: dict, started: float, **fields) -> None:
        with self.owner.lock:
            if self.id in self.owner.active and self.steps.get(entry["phase"]) is entry:
                self.steps[entry["phase"]] = dict(entry, ended_at=_now(),
                    duration_ms=round((time.monotonic()-started)*1000), **fields)
