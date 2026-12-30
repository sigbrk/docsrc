"""Installation-local poll timelines, independent of durable scheduler state."""
from __future__ import annotations

from collections import Counter, OrderedDict, deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
from threading import Lock
import time
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import uuid4

from docsrc.acquisition import backend_rates
from docsrc.acquisition.network import Redirect, failure_detail
from docsrc.acquisition.provider_read import request_observer
from docsrc.core.models import fingerprint
from . import backend_metrics, twitter_samples
from .http_diagnostics import http_failure, http_failure_cutoff, record_http_failure

MAX_INSTANCES = 100


class LivePolls:
    """A reader can take a snapshot even while the writer is blocked in a save.

    Live and manual work can overlap. Finished runs never evict active ones.
    Values published under the lock are replaced, never mutated in place.
    """
    def __init__(self, db=None, clock=lambda: datetime.now(timezone.utc), *, registry=None):
        raw = os.getenv("DOCSRC_LIVE_POLL_HISTORY", "10")
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 3 or not 1 <= int(raw) <= 100:
            raise ValueError("DOCSRC_LIVE_POLL_HISTORY requires an integer from 1 to 100")
        self.limit = int(raw)
        self.db = db
        self.clock = clock
        self.loaded = db is None
        self.lock = Lock()
        self.active: dict[str, LivePoll] = {}
        # The status reader and scheduler share this registry, not their
        # ArchiveManager instances. Keep only the last minute of activity.
        self.events = deque()
        self.totals = {}
        if registry is None:
            from .registry import CONNECTORS
            registry = CONNECTORS
        self.backend_hosts = {k:getattr(adapter,"backend_hosts",{}) for k,adapter in registry.items()}
        self.history: OrderedDict[tuple[str, str], deque] = OrderedDict()
        # Index the same immutable snapshots without growing the runtime
        # row rewritten on every request. Only ship the inspected source.
        self.sources: OrderedDict[tuple[str, str, str], deque] = OrderedDict()

    def _trim(self, now):
        while self.events and self.events[0][0] <= now - timedelta(minutes=1):
            _, key, event = self.events.popleft()
            counts = self.totals[key]
            counts[event] -= 1
            if not counts[event]:
                del counts[event]
            if not counts:
                del self.totals[key]

    def _record(self, key, event):
        now = self.clock()
        self._trim(now)
        self.events.append((now, key, event))
        self.totals.setdefault(key, Counter())[event] += 1

    def archive_post(self, job):
        with self.lock:
            self._record(job, "post")

    def traffic(self, key):
        with self.lock:
            self._trim(self.clock())
            counts = self.totals.get(key, Counter())
            runs = [r for r in self.active.values() if r.traffic_key == key]
            active = Counter(r.in_flight for r in runs if r.in_flight)
            peak = max((n for n in counts if isinstance(n, int)), default=0)
            return dict(in_flight=dict(active), peak_60s=max(peak, active.total()),
                        posts=counts["post"], requests=counts["request"],
                        workers=len(runs), listing=any(r.listing for r in runs))

    def _remember(self, key, run):
        if ref := run.get("source_ref"):
            target = (*key, ref)
            if target not in self.sources:
                if len(self.sources) >= 1000:
                    self.sources.popitem(last=False)
                self.sources[target] = deque(maxlen=self.limit)
            self.sources.move_to_end(target)
            self.sources[target].appendleft(run)

    def source_view(self, collection, generation, ref):
        self.restore()
        cutoff = http_failure_cutoff(self.clock())
        with self.lock:
            return [run for run in self.sources.get((collection,generation,ref), ())
                    if run["finished_at"] > cutoff]

    def now(self):
        return self.clock().astimezone(timezone.utc).isoformat(timespec="microseconds")

    def _bounded(self, runs):
        # A busy backfill can fill the history seconds after a restart. Keep
        # the newest interrupted run within the cap until it ages out.
        kept = list(runs[:self.limit])
        if self.limit > 1 and not any(run.get("restart") for run in kept):
            interrupted = next((run for run in runs[self.limit:] if run.get("restart")), None)
            if interrupted:
                kept[-1] = interrupted
        return deque(kept, maxlen=self.limit)

    def restore(self):
        """Run on the installation writer, before accepting requests."""
        if self.loaded:
            return
        cutoff = http_failure_cutoff(self.clock())
        rows = self.db.execute("""SELECT i.collection,i.generation,json_extract(r.counts,'$.live_polls')
            FROM connector_instances i JOIN connector_runtime r ON i.id=r.instance_id
            WHERE json_valid(r.counts) AND json_type(r.counts,'$.live_polls')='array'""").fetchall()
        for collection, generation, data in rows:
            key = (collection, generation)
            saved = json.loads(data)
            recent = []
            for run in saved:
                # An incomplete diagnostic must not block service startup.
                if not (isinstance(run, dict) and isinstance(run.get("steps"), list)
                        and all(isinstance(run.get(field), str) for field in ("id", "started_at", "updated_at"))):
                    continue
                if "outcome" not in run:
                    # Never claim the poll ran until the time of the restart.
                    run = dict(run, outcome="interrupted", restart=True, finished_at=run["updated_at"])
                if isinstance(run.get("finished_at"), str) and run["finished_at"] > cutoff:
                    recent.append(run)
            self.history[key] = self._bounded(recent)
            for run in reversed(self.history[key]):
                self._remember(key, run)
            if list(self.history[key]) != saved:
                self.persist(key)
        self.loaded = True

    def expire(self):
        cutoff = http_failure_cutoff(self.clock())
        with self.lock:
            for key, runs in list(self.sources.items()):
                self.sources[key] = deque((r for r in runs if r["finished_at"] > cutoff), maxlen=self.limit)
                if not self.sources[key]:
                    del self.sources[key]
        for key in list(self.history):
            with self.lock:
                runs = self.history[key]
                if not any(run["finished_at"] <= cutoff for run in runs):
                    continue
                self.history[key] = deque((run for run in runs if run["finished_at"] > cutoff), maxlen=self.limit)
            self.persist(key)

    def persist(self, key, response=None, attempt=None, timeline=None):
        # Only the writer touches SQLite. Never wait for it holding the reader
        # lock, or commit unrelated work if a caller already has a transaction.
        if self.db is None or self.db.in_transaction:
            return
        runs = self._snapshot(key)
        where = " WHERE instance_id=(SELECT id FROM connector_instances WHERE collection=? AND generation=?)"
        try:
            with self.db:
                if response or attempt or timeline:
                    # Include failed lookups that the adapter handled internally
                    # (e.g. a recovered thread request or archive fallback).
                    row = self.db.execute("SELECT counts FROM connector_runtime" + where, key).fetchone()
                    if row:
                        accounting = json.loads(row[0])
                        if response:
                            record_http_failure(accounting, response, self.clock())
                        if timeline:
                            twitter_samples.record(accounting, *timeline)
                        if attempt:
                            backend_metrics.record(accounting, *attempt)
                        accounting["live_polls"] = runs
                        self.db.execute("UPDATE connector_runtime SET counts=?" + where,
                                        (json.dumps(accounting, separators=(",", ":")), *key))
                else:
                    self.db.execute("UPDATE connector_runtime SET counts=json_set(counts,'$.live_polls',json(?))" + where,
                                    (json.dumps(runs, separators=(",", ":")), *key))
        except sqlite3.Error:
            # Diagnostics must not turn an already committed save into a retry.
            # The next checkpoint includes the entire bounded snapshot.
            pass

    def start(self, collection: str, generation: str, kind: str, source: str | None,
              origin: str, page: int | None = None, *, mutate=lambda work:work()) -> LivePoll:
        self.restore()
        run = LivePoll(self, (collection, generation), kind, source, origin, page, mutate)
        with self.lock:
            self.active[run.id] = run
        return run

    def busy(self, generation, source, *, archive=False, listing=False):
        ref = fingerprint(source)
        with self.lock:
            # A listing only checkpoints evidence. Archive admission and
            # live intake still require exclusive access to this source.
            return any(run.key[1] == generation and run.info.get("source_ref") == ref
                       and (run.info["origin"]=="archive" if listing else archive or not run.listing)
                       for run in self.active.values())

    def view(self, collection: str, generation: str) -> list[dict]:
        self.restore()
        return self._snapshot((collection, generation))

    def _snapshot(self, key):
        cutoff = http_failure_cutoff(self.clock())
        with self.lock:
            return [run.snapshot() for run in self.active.values() if run.key == key] + [
                run for run in self.history.get(key, ()) if run["finished_at"] > cutoff]


class LivePoll:
    def __init__(self, owner: LivePolls, key: tuple[str, str], kind: str, source: str | None,
                 origin: str, page: int | None, mutate: Callable):
        self.owner = owner
        self.key = key
        self.id = uuid4().hex
        self.kind = kind
        self.mutate = mutate
        # Match runs to configured sources without retaining feed paths.
        source_ref = fingerprint(source) if source else None
        # Never retain a feed path, cursor, query, provider body or request headers.
        if source and kind in {"rss", "substack"}:
            source = urlsplit(source).hostname
        self.info = dict(id=self.id, source=source, origin=origin, page=page, started_at=owner.now())
        if source_ref:
            self.info["source_ref"] = source_ref
        self.steps: dict[str | tuple, dict] = {}
        self.services = owner.backend_hosts.get(kind, {})
        self.last_failure = None
        self.throttle = None
        self.listing = False
        self.archive_job = None
        self.in_flight = None

    @property
    def traffic_key(self):
        return self.archive_job or (self.key[1], self.info.get("source_ref"))

    @contextmanager
    def transport(self, provider):
        key = self.traffic_key
        with self.owner.lock:
            self.in_flight = provider
            self.owner._record(key, "request")
        try:
            yield
        finally:
            with self.owner.lock:
                # Measure just before each completion. A long-running request
                # can overlap this window even if it started before it.
                peak = sum(1 for r in self.owner.active.values() if r.in_flight and r.traffic_key == key)
                self.owner._record(key, peak)
                self.in_flight = None

    def fallback(self, reason, target):
        self.mutate(lambda: self.step("fallback", detail=reason, target=target, failure=self.last_failure))

    def snapshot(self) -> dict:
        updated = max((s.get("ended_at", s["at"]) for s in self.steps.values()), default=self.info["started_at"])
        return {**self.info, "steps": list(self.steps.values()), "updated_at": updated}

    def step(self, name: str, **fields) -> None:
        # Coalesce item progress and repeated requests of the same kind.
        # One bounded slot per phase and service, regardless of item count.
        with self.owner.lock:
            if self.id not in self.owner.active:
                return
            self.steps[name] = dict(phase=name, at=self.owner.now(), **fields)
        if name != "intake" or fields.get("action") not in (None, "processing"):
            self.owner.persist(self.key)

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
            finished = dict(self.snapshot(), outcome=outcome, finished_at=self.owner.now(), **fields)
            self.owner._remember(self.key, finished)
            history[self.key] = self.owner._bounded([finished, *history[self.key]])
        self.owner.persist(self.key)

    def classification(self, size: int, *, failed: bool | None = None) -> None:
        last = self.steps.get("classifier", {})
        self.step("classifier", pending=size if failed is None else 0,
                  assessed=last.get("assessed", 0)+(size if failed is False else 0),
                  failed=last.get("failed", 0)+(size if failed else 0))

    def wrap(self, work: Callable) -> Callable:
        # Install the observer only on the worker for this specific step.
        # A suspended generator must never leak context to another poll.
        def observed(*args, **kwargs):
            token = request_observer.set(self)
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
            phase = ("timeline" if path.endswith("/statuses") or path in ("/twitter/tweets-replies/page","/twitter/advanced_search/page") else
                     "profile" if path.startswith("/2/profile/") or path=="/2/search/users" else
                     "request" if path=="/balance" else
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
            slot = (phase,self.services.get(host))
            previous = self.steps.get(slot, {})
            entry = dict(id=uuid4().hex, phase=phase, at=self.owner.now(), host=host, seconds=seconds, number=previous.get("number", 0)+1)
            if self.kind=="twitter":
                if path=="/balance":
                    entry["operation"]="balance"
                elif path=="/twitter/advanced_search/page":
                    entry["operation"]="dated_search"
                elif path=="/twitter/tweets/lookup" or path.startswith("/i/status/"):
                    entry["operation"]="status"
            if previous:
                failed = previous.get("status", 0) >= 400 or "api_status" in previous or "error" in previous
                entry["failed"] = previous.get("failed", 0) + int(failed)
                if entry["failed"]:
                    entry["last_response_id"] = previous.get("response_id" if failed else "last_response_id")
                    entry["last_failed_at"] = previous.get("ended_at" if failed else "last_failed_at")
                if last := previous.get("error") or previous.get("last_failure"):
                    entry["last_failure"] = last
                if previous.get("status", 0) >= 400:
                    entry["last_failure"] = f'HTTP {previous["status"]}'
                if "api_status" in previous:
                    entry["last_failure"] = f'{host} API {previous["api_status"]}'
            if self.id in self.owner.active:
                self.steps[slot] = entry
        self.mutate(lambda: self.owner.persist(self.key))
        try:
            yield
        except HTTPError as exc:
            backend_rates.failed(exc)
            if exc.code==429:
                self.throttle=exc
            response = self._diagnostic(exc)
            self._response(entry, started, response=response, status=200 if getattr(exc,"api_status",None) else exc.code,
                           **({"api_status":exc.code} if getattr(exc,"api_status",None) else {}),
                           response_id=response["id"] if response else None)
            raise
        except Redirect:
            self._response(entry, started, redirected=True)
            raise
        except Exception as exc:
            backend_rates.failed(exc)
            detail = failure_detail(exc) if isinstance(exc, (OSError, ValueError)) else "Request failed"
            response = self._diagnostic(exc)
            if response:
                detail = response.get("body_note") or detail
            elif host in self.services:
                # A transport failure has no HTTP status or provider body.
                response = dict(id=uuid4().hex, at=self.owner.now(), host=host, status=None,
                                source=self.info["source"], body_note=detail,
                                lane="archive" if self.info["origin"]=="archive" else "poll")
            self._response(entry, started, error=detail, response=response,
                           invalid_response=bool(response and response["status"]==200),
                           response_id=response["id"] if response else None)
            raise
        else:
            self._response(entry, started, status=200)

    def _diagnostic(self, error):
        return http_failure(error, self.kind, self.info["source"],
                            "archive" if self.info["origin"] == "archive" else "poll", self.owner.now())

    def api_error(self, error: HTTPError):
        # The transport succeeded. Annotate that exact request with the
        # provider's embedded status without inventing a second HTTP call.
        backend_rates.failed(error)
        if error.code==429:
            self.throttle=error
        response = self._diagnostic(error)
        with self.owner.lock:
            if self.id not in self.owner.active:
                return
            path = urlsplit(error.url).path
            phase = "timeline" if path.endswith("/statuses") else "profile" if path.startswith("/2/profile/") or path=="/2/search/users" else "thread"
            slot = (phase,self.services.get(urlsplit(error.url).hostname))
            if step := self.steps.get(slot):
                self.steps[slot] = dict(step, api_status=error.code, response_id=response["id"])
            attempt = self._attempt(self.steps[slot], True) if step else None
        self.mutate(lambda: self.owner.persist(self.key, response, attempt))

    def timeline_page(self, url, number, metrics):
        # The decoder runs after the HTTP observer closes. Enrich that same
        # attempt by ID, without counting a second request or storing a cursor.
        host = urlsplit(url).hostname
        with self.owner.lock:
            slot = ("timeline", self.services.get(host))
            entry = self.steps.get(slot)
            if self.id not in self.owner.active or self.kind != "twitter":
                return
            # A custom transport can provide decoded pages without HTTP diagnostics.
            attempt = None
            if entry:
                if entry["host"] != host or entry.get("status") != 200 or entry.get("api_status"):
                    return
                self.steps[slot] = dict(entry, timeline=dict(metrics, number=number))
                attempt = self._attempt(self.steps[slot], True)
            timeline = (self.info["source"], metrics)
        self.mutate(lambda: self.owner.persist(self.key, attempt=attempt, timeline=timeline))

    def _attempt(self, entry, correction=False):
        service = self.services.get(entry["host"], self.kind if not self.services else None)
        if not service:
            return None
        status = entry.get("status")
        error = ("API " + str(entry["api_status"]) if entry.get("api_status") else
                 "Invalid response" if entry.get("invalid_response") else
                 "Transport" if entry.get("error") else
                 "HTTP " + str(status) if status and status >= 400 else None)
        switch = self.steps.get("fallback")
        attempt = dict(id=entry["id"], at=entry["ended_at"], phase=entry["phase"],
                       lane="archive" if self.info["origin"] == "archive" else "live",
                       source=self.info["source"], source_ref=self.info.get("source_ref"),
                       duration_ms=entry["duration_ms"], error=error,
                       response_id=entry.get("response_id"), status=status,
                       fallback=bool(entry["phase"]!="profile" and switch and switch.get("target") == service))
        if "timeline" in entry:
            attempt["timeline"] = entry["timeline"]
        return service, attempt, correction

    def _response(self, entry: dict, started: float, response=None, **fields) -> None:
        with self.owner.lock:
            slot = (entry["phase"],self.services.get(entry["host"]))
            if self.id not in self.owner.active or self.steps.get(slot) is not entry:
                return
            self.last_failure = dict(response_id=response["id"], at=response["at"]) if response else None
            elapsed = time.monotonic()-started
            backend_rates.measured_latency(elapsed)
            self.steps[slot] = dict(entry, ended_at=self.owner.now(),
                duration_ms=round(elapsed*1000), **fields)
            attempt = self._attempt(self.steps[slot])
        self.mutate(lambda: self.owner.persist(self.key, response, attempt))
