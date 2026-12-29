"""Collection-owned Inbox runs on the service's existing classification lane."""
from __future__ import annotations

from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging

from docsrc.core import admission_classifier
from docsrc.core.collections import require_collection_writable
from docsrc.core.commands import ActionConflict, Actor
from docsrc.core.library import Library
from docsrc.core.staging import Staging
from .auth import AuthorizationError

logger = logging.getLogger(__name__)


@dataclass
class InboxRun:
    id: str
    collection: str
    actor: Actor
    revision: int
    batch_size: int
    reclassify: bool
    items: tuple[tuple[str, int], ...]
    total: int
    filters: dict[str, str]
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    selected: bool = False
    phase: str = "running"
    processed: int = 0
    classified: int = 0
    skipped: int = 0
    active: tuple[str, ...] = ()
    reasons: Counter[str] = field(default_factory=Counter)
    dispositions: Counter[str] = field(default_factory=Counter)
    results: list[admission_classifier.InboxResult] = field(default_factory=list)
    error: str | None = None

    def view(self) -> dict:
        return {
            "id": self.id, "started_at": self.started_at, "phase": self.phase, "total": self.total, "processed": self.processed,
            "classified": self.classified, "skipped": self.skipped, "active": list(self.active),
            "reclassify": self.reclassify, "selected": self.selected, "filters": dict(self.filters), "reasons": dict(self.reasons),
            "dispositions": dict(self.dispositions), "error": self.error,
        }

    def finish(self, phase: str) -> None:
        self.phase = phase
        self.items = ()


class InboxClassifications:
    """Keep the latest run per collection for the lifetime of the service."""

    def __init__(self, library: Library):
        self.library = library
        self.runs: OrderedDict[str, InboxRun] = OrderedDict()

    @staticmethod
    def _owner(actor: Actor, collection: str) -> None:
        actor.require(collection, save=True)
        if not actor.can_review or not actor.can_manage_identity:
            raise AuthorizationError("Inbox classification requires owner access")

    def status(self, actor: Actor, collection: str) -> dict | None:
        self._owner(actor, collection)
        run = self.runs.get(collection)
        return run.view() if run else None

    def results(self, library: Library, actor: Actor, collection: str, run_id: str, *,
                offset: int = 0, limit: int = 25, action: str = "all") -> dict:
        self._owner(actor, collection)
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("Invalid classification results page.")
        run = self.runs.get(collection)
        if not run or run.id != run_id:
            raise ActionConflict("These results are no longer available. Open the latest run in Staging.")
        if action not in {"all", "skipped", "staged", "filtered", "promoted", "transient", "forwarded_review"}:
            raise ValueError("Invalid classification result action.")
        # Only completed batches are published. The service's writer connection
        # is never used by a read worker.
        results = run.results if action == "all" else [r for r in run.results if r.action == action]
        total = len(results)
        page = results[offset:min(offset+limit, total)]
        return {"items": admission_classifier.inbox_results(library, actor, collection, page),
                "total": total, "next_offset": offset+limit if offset+limit < total else None}

    def start(self, actor: Actor, collection: str, request_id: str, *, reclassify: bool,
              exclude: set[str], filters: dict[str, str], selected: tuple[tuple[str, int], ...] | None = None) -> dict:
        self._owner(actor, collection)
        require_collection_writable(self.library.db, collection)
        previous = self.runs.get(collection)
        if previous:
            if previous.id == request_id:
                return previous.view()
            if previous.phase in {"running", "pausing", "paused"}:
                raise ActionConflict("This collection already has an Inbox classification run. Open Staging to control it.")
        revision, config = admission_classifier.settings(self.library.db, collection)
        if not config.enabled or not config.allow_hosted:
            raise ActionConflict("The admission classifier is off for this collection. Enable it in Classifier settings before starting a run.")
        if selected is None:
            items = Staging(self.library).classification_snapshot(
                actor, collection, reclassify=reclassify, exclude=exclude, **filters)
        else:
            # The checkboxes already bind exact revisions. Never rerun a search or
            # substitute a newer revision. Each batch checks its bindings again.
            if not reclassify or not selected or len(dict(selected)) != len(selected):
                raise ValueError("Select distinct Inbox items to reclassify.")
            eligible = admission_classifier.classification_candidates(self.library.db, collection)
            if any(not eligible.get(candidate) for candidate, _ in selected):
                raise ActionConflict("The selection includes items no longer eligible for reclassification. Refresh Staging and select again.")
            items = selected
        run = InboxRun(request_id, collection, actor, revision, config.batch_size, reclassify, items, len(items), filters,
                       selected=selected is not None)
        if not items:
            run.finish("completed")
        self.runs[collection] = run
        return run.view()

    def control(self, actor: Actor, collection: str, run_id: str, action: str) -> dict:
        self._owner(actor, collection)
        run = self.runs.get(collection)
        if not run or run.id != run_id:
            raise ActionConflict("The Inbox classification run changed. Refresh Staging to see its current status.")
        if action == "pause" and run.phase == "running":
            run.phase = "pausing" if run.active else "paused"
        elif action == "resume" and run.phase == "paused":
            run.phase = "running"
        elif action == "end" and run.phase == "paused":
            run.finish("ended")
        return run.view()

    def has_work(self) -> bool:
        return any(run.phase == "running" for run in self.runs.values())

    def tick(self):
        # Rotate collections after each batch so another Inbox gets a turn.
        run = next((item for item in self.runs.values() if item.phase == "running"), None)
        if run is None:
            return
        self.runs.move_to_end(run.collection)
        batch = list(run.items[run.processed:run.processed + run.batch_size])
        run.active = tuple(candidate for candidate, _ in batch)
        try:
            result = yield from admission_classifier.classify_staged_steps(
                self.library, run.actor, run.collection, batch,
                reclassify=run.reclassify, selected=run.selected, expected_revision=run.revision)
            run.results.extend(result["results"])
            run.classified += result["classified"]
            run.skipped += result["skipped"]
            run.processed += len(batch)
            run.reasons.update(result["reasons"])
            run.dispositions.update(result["dispositions"])
            if run.processed == run.total:
                run.finish("completed")
            elif run.phase == "pausing":
                run.phase = "paused"
        except ActionConflict as exc:
            run.error = str(exc)
            run.finish("failed")
        except Exception as exc:
            logger.warning("Inbox classification failed (exception=%s)", type(exc).__name__)
            run.error = "Docsrc could not finish the batch. Refresh Staging and check the service log before starting another run."
            run.finish("failed")
        finally:
            run.active = ()
