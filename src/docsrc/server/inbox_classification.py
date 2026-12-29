"""Collection-owned Inbox runs on the service's existing classification lane."""
from __future__ import annotations

from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging

from docsrc.core import admission_classifier
from docsrc.core.collections import require_collection_writable
from docsrc.core.commands import ActionConflict, Actor
from docsrc.core.library import Library
from docsrc.core.models import fingerprint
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
    criteria: dict
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    selected: bool = False
    phase: str = "running"
    phase_at: str | None = None
    processed: int = 0
    classified: int = 0
    skipped: int = 0
    active: tuple[str, ...] = ()
    reasons: Counter[str] = field(default_factory=Counter)
    dispositions: Counter[str] = field(default_factory=Counter)
    error: str | None = None

    def view(self) -> dict:
        return {
            "id": self.id, "started_at": self.started_at, "phase": self.phase, "phase_at": self.phase_at or self.started_at,
            "total": self.total, "processed": self.processed,
            "classified": self.classified, "skipped": self.skipped, "active": list(self.active),
            "reclassify": self.reclassify, "selected": self.selected, "filters": dict(self.filters), "reasons": dict(self.reasons),
            "dispositions": dict(self.dispositions), "error": self.error,
        }

    def transition(self, phase: str) -> None:
        self.phase = phase
        self.phase_at = datetime.now(timezone.utc).isoformat()

    def finish(self, phase: str) -> None:
        self.transition(phase)
        self.items = ()


class InboxClassifications:
    """Schedule live work in memory and publish completed batches to the registry."""

    def __init__(self, library: Library):
        from .prompt_filters import PromptFilters
        self.filters=PromptFilters(library)
        self._filter_next=True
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

    def _publish(self, run: InboxRun, batch: list[admission_classifier.InboxResult]) -> None:
        if not run.processed:
            return
        db = self.library.db
        require_collection_writable(db, run.collection)
        # No search terms, source text, credentials, errors or executable work
        # survive in history. Only the existing receipts can supply evidence.
        view = run.view()
        summary = {key: view[key] for key in ("phase", "phase_at", "total", "processed", "classified", "skipped",
                                              "reclassify", "selected", "reasons", "dispositions")}
        summary["criteria"] = run.criteria
        start = run.processed - len(batch)
        with db:
            db.execute("""INSERT INTO inbox_classification_runs(collection,id,started_at,summary)
                VALUES (?,?,?,?) ON CONFLICT(collection,id) DO UPDATE SET summary=excluded.summary""",
                (run.collection, run.id, run.started_at, json.dumps(summary, separators=(",", ":"))))
            db.executemany("""INSERT INTO inbox_classification_items
                (collection,run_id,position,candidate,previous_actor,previous_request,attempt_actor,attempt_request,action,reason)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (
                (run.collection, run.id, pos, item.candidate, *(item.previous or (None, None)),
                 *(item.attempt or (None, None)), item.action, item.reason or (item.hold if item.action == "staged" else None))
                for pos, item in enumerate(batch, start)))
            if start == 0:
                _, config = admission_classifier.settings(db, run.collection)
                admission_classifier.prune_inbox_history(db, run.collection, config.inbox_history_runs)

    def history(self, library: Library, actor: Actor, collection: str) -> list[dict]:
        self._owner(actor, collection)
        live = self.runs.get(collection)
        runs = []
        for row in library.db.execute("""SELECT id,started_at,summary FROM inbox_classification_runs
                WHERE collection=? ORDER BY started_at DESC,id DESC""", (collection,)):
            run = dict(json.loads(row["summary"]), id=row["id"], started_at=row["started_at"])
            # A restart retains settled batches, never resumes paid work.
            if run["phase"] in {"running", "pausing", "paused"}:
                if live and live.id == run["id"]:
                    run.update(phase=live.phase, phase_at=live.phase_at or live.started_at)
                else:
                    run.update(phase="interrupted", phase_at=None)
            runs.append(run)
        return runs

    def results(self, library: Library, actor: Actor, collection: str, run_id: str, *,
                offset: int = 0, limit: int = 25, action: str = "all") -> dict:
        self._owner(actor, collection)
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("Invalid classification results page.")
        if action not in {"all", "skipped", "staged", "filtered", "promoted", "transient", "forwarded_review"}:
            raise ValueError("Invalid classification result action.")
        row = library.db.execute("""SELECT summary FROM inbox_classification_runs
            WHERE collection=? AND id=?""", (collection, run_id)).fetchone()
        if not row:
            raise ActionConflict("This run is no longer available. Reopen Reclassification results to see recent runs.")
        summary = json.loads(row["summary"])
        total = (summary["processed"] if action == "all" else summary["skipped"] if action == "skipped"
                 else summary["dispositions"].get(action, 0))
        query = "SELECT * FROM inbox_classification_items WHERE collection=? AND run_id=?"
        params = [collection, run_id]
        if action != "all":
            query += " AND action=?"
            params.append(action)
        page = [admission_classifier.InboxResult(
            item["candidate"],
            (item["previous_actor"], item["previous_request"]) if item["previous_actor"] else None,
            (item["attempt_actor"], item["attempt_request"]) if item["attempt_actor"] else None,
            item["action"], item["reason"])
            for item in library.db.execute(query + " ORDER BY position LIMIT ? OFFSET ?", (*params, limit, offset))]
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
        for prior in self.history(self.library, actor, collection):
            if prior["id"] == request_id:
                return dict(prior, active=[], filters={}, error=None)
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
        criteria = {"revision": revision, "model": config.model, "thresholds": config.thresholds.model_dump(),
                    "system": fingerprint(admission_classifier.SYSTEM),
                    "collection": fingerprint(config.defaults.classifier.model_dump(mode="json"))}
        run = InboxRun(request_id, collection, actor, revision, config.batch_size, reclassify, items, len(items), filters, criteria,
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
            run.transition("pausing" if run.active else "paused")
        elif action == "resume" and run.phase == "paused":
            run.transition("running")
        elif action == "end" and run.phase == "paused":
            run.finish("ended")
            self._publish(run, [])
        return run.view()

    def has_work(self) -> bool:
        return self.filters.has_work() or any(run.phase == "running" for run in self.runs.values())

    def tick(self):
        # Rotate collections after each batch so another Inbox gets a turn.
        run = next((item for item in self.runs.values() if item.phase == "running"), None)
        if self.filters.has_work() and (self._filter_next or run is None):
            self._filter_next=False
            yield from self.filters.tick()
            return
        self._filter_next=True
        if run is None:
            return
        self.runs.move_to_end(run.collection)
        batch = list(run.items[run.processed:run.processed + run.batch_size])
        run.active = tuple(candidate for candidate, _ in batch)
        try:
            result = yield from admission_classifier.classify_staged_steps(
                self.library, run.actor, run.collection, batch,
                reclassify=run.reclassify, selected=run.selected, expected_revision=run.revision)
            run.classified += result["classified"]
            run.skipped += result["skipped"]
            run.processed += len(batch)
            run.reasons.update(result["reasons"])
            run.dispositions.update(result["dispositions"])
            if run.processed == run.total:
                run.finish("completed")
            elif run.phase == "pausing":
                run.transition("paused")
        except ActionConflict as exc:
            run.error = str(exc)
            run.finish("failed")
        except Exception as exc:
            logger.warning("Inbox classification failed (exception=%s)", type(exc).__name__)
            run.error = "Docsrc could not finish the batch. Refresh Staging and check the service log before starting another run."
            run.finish("failed")
        finally:
            run.active = ()
        try:
            self._publish(run, [] if run.phase == "failed" else result["results"])
        except Exception as exc:
            logger.warning("Inbox results publication failed (exception=%s)", type(exc).__name__)
            run.error = "Docsrc could not record the latest results. Check Staging and Classifier audit before retrying."
            run.finish("failed")
