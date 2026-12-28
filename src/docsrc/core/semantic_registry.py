"""Collection-owned semantic state, with no file writes or provider calls.

The trusted installation writer owns mutations. The later indexing adapter must
verify accepted Markdown and enforce provider consent/budgets before inference.
A running job survives an uncertain restart; it is never implicitly retried.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import sqlite3
from uuid import uuid4

from .collections import require_collection_writable
from .commands import Actor, Conflict, CoreError, IntegrityError
from .semantic import Classification, Taxonomy, Topic, validate_batch
from . import semantic_sections as sections

MAX_BATCH = 128
_ID = re.compile(r"[0-9a-f]{32}\Z")
_FAILURES = frozenset({"provider_error", "invalid_response", "budget_exceeded", "interrupted"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class Batch:
    id: str
    collection: str
    taxonomy_revision: int
    model: str
    version_ids: tuple[str, ...]


def require_unclaimed_sources(db: sqlite3.Connection, collection: str, document_ids: set[str]) -> None:
    if db.execute("""SELECT 1 FROM semantic_jobs j JOIN semantic_job_items i
        ON (i.collection,i.job_id)=(j.collection,j.id)
        WHERE j.collection=? AND j.state='running'
        AND i.document_id IN (SELECT value FROM json_each(?))""",
        (collection,_json(sorted(document_ids)))).fetchone():
        raise Conflict("a running semantic job uses a selected document")


def advance_revision(db: sqlite3.Connection, collection: str, document_id: str,
                     previous: str, current: str, *, tag_only: bool, notice_cleanup: bool) -> int:
    """Retain approved memberships in the Save transaction.

    A changed document keeps the last classification at its original version.
    Only verified cosmetic edits may advance a current summary. Never promote
    a previously stale summary or move section offsets across a body edit.
    """
    if not db.in_transaction:
        raise IntegrityError("revision requires the Save transaction")
    args=(collection,document_id)
    tables=["semantic_classifications","semantic_topic_assignments"]
    if tag_only:
        tables.insert(0,"semantic_sections")
    if (tag_only or notice_cleanup) and not db.execute("""SELECT 1 FROM semantic_reindex_results
            WHERE collection=? AND document_id=? AND state='pending'""",args).fetchone():
        tables.extend(("semantic_review_documents","semantic_pending_assignments"))
    saved=[]
    for table in tables:
        rows=[dict(r) for r in db.execute(f"SELECT * FROM {table} WHERE collection=? AND document_id=?",args)]
        for row in rows:
            if table=="semantic_sections" and row["version_id"]!=previous:
                raise IntegrityError("semantic section belongs to a different source revision")
            if (tag_only or notice_cleanup) and row.get("version_id")==previous:
                row["version_id"]=current
        saved.append((table,rows))
    if tag_only:
        section_topics=[dict(r) for r in db.execute("""SELECT t.* FROM semantic_section_topics t
            JOIN semantic_sections p ON (p.collection,p.job_id)=(t.collection,t.job_id)
            WHERE p.collection=? AND p.document_id=?""",args)]
        saved.insert(1,("semantic_section_topics",section_topics))
    changed=db.execute("UPDATE documents SET current_version_id=? WHERE id=? AND current_version_id=?",
                       (current,document_id,previous)).rowcount
    if changed!=1:
        return changed
    # The source-change trigger cancels jobs and clears derivatives first.
    for table,rows in saved:
        if rows:
            keys=tuple(rows[0])
            sql=f"INSERT INTO {table} ("+",".join(keys)+") VALUES ("+",".join("?" for _ in keys)+")"
            db.executemany(sql,(tuple(row[key] for key in keys) for row in rows))
    # The classification insert trigger also projects its summary. Keep the
    # historical comparison private to review and out of full-text ranking.
    db.execute("""DELETE FROM semantic_summary_keywords WHERE rowid IN (
        SELECT rowid FROM semantic_classifications WHERE collection=? AND document_id=? AND version_id<>?)""",
        (*args,current))
    return changed


class SemanticRegistry:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def _write(self, actor: Actor, collection: str) -> None:
        actor.require(collection, save=True)
        if not actor.can_manage_identity:
            raise CoreError("semantic index management is not authorized")
        require_collection_writable(self.db, collection)
        if self.db.execute("SELECT 1 FROM semantic_note_intents WHERE collection=?",(collection,)).fetchone():
            raise Conflict("recover unfinished semantic note publication first")

    def taxonomy(self, actor: Actor, collection: str, *, include_provisional: bool = False) -> tuple[int, Taxonomy]:
        actor.require(collection)
        if include_provisional and not actor.can_manage_identity:
            raise CoreError("provisional taxonomy requires owner access")
        state = self.db.execute("SELECT revision FROM semantic_taxonomies WHERE collection=?",
                                (collection,)).fetchone()
        topics = tuple(Topic(r["id"], r["path"], r["label"], r["description"], tuple(json.loads(r["aliases"])))
                       for r in self.db.execute("""SELECT t.* FROM semantic_topics t WHERE t.collection=?
                           AND (? OR NOT EXISTS (SELECT 1 FROM semantic_provisional_topics p
                               WHERE (p.collection,p.topic_id)=(t.collection,t.id))) ORDER BY t.path""",
                                                (collection,int(include_provisional))))
        return (state[0] if state else 0), Taxonomy(topics)

    def replace_taxonomy(self, actor: Actor, collection: str, expected_revision: int,
                         taxonomy: Taxonomy, *, merges: dict[str, str] | None = None,
                         proposal_id: str | None = None) -> int:
        """Apply an explicit consolidation without reclassifying retained IDs.

        Every removed topic with assignments needs a declared replacement.
        The writer fences taxonomy changes while a model batch is in flight.
        """
        self._write(actor, collection)
        # Reconstruct from the immutable topic values rather than trusting
        # mutable lookup dictionaries on a caller-supplied Taxonomy instance.
        taxonomy = Taxonomy(tuple(taxonomy.by_id.values()))
        from .semantic_review import require_settled
        require_settled(self.db,collection)
        revision, old = self.taxonomy(actor, collection)
        if revision != expected_revision:
            raise Conflict("taxonomy changed; reload before editing")
        merges = dict(merges or {})
        removed = set(old.by_id) - set(taxonomy.by_id)
        if any(source not in removed or target not in taxonomy.by_id for source, target in merges.items()):
            raise ValueError("merge must map a removed topic to a retained or new topic")
        if revision and old.by_id == taxonomy.by_id and not merges:
            if proposal_id is not None:
                raise Conflict("consolidation proposal has no changes")
            return revision
        if self.db.execute("SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",
                           (collection,)).fetchone():
            raise Conflict("settle the running semantic batch before changing taxonomy")
        for topic_id in removed - set(merges):
            if self.db.execute("""SELECT 1 FROM semantic_topic_assignments WHERE collection=? AND topic_id=?
                UNION ALL SELECT 1 FROM semantic_section_topics WHERE collection=? AND topic_id=? LIMIT 1""",
                (collection, topic_id, collection, topic_id)).fetchone():
                raise Conflict("assigned topic needs an explicit merge target")
        with self.db:
            self.db.execute("""INSERT INTO semantic_taxonomies(collection,revision) VALUES (?,?)
                ON CONFLICT(collection) DO UPDATE SET revision=excluded.revision""", (collection, revision + 1))
            # Temporary paths cannot be valid public topic paths. This permits
            # renames/swaps without deleting or copying retained memberships.
            self.db.execute("UPDATE semantic_topics SET path='__semantic_tmp__/' || id WHERE collection=?",
                            (collection,))
            for topic in taxonomy.by_id.values():
                self.db.execute("""INSERT INTO semantic_topics VALUES (?,?,?,?,?,?)
                    ON CONFLICT(collection,id) DO UPDATE SET path=excluded.path,label=excluded.label,
                    description=excluded.description,aliases=excluded.aliases""",
                    (collection, topic.id, topic.path, topic.label, topic.description, _json(topic.aliases)))
            for source, target in sorted(merges.items()):
                self.db.execute("""INSERT OR IGNORE INTO semantic_topic_assignments(collection,document_id,topic_id)
                    SELECT collection,document_id,? FROM semantic_topic_assignments
                    WHERE collection=? AND topic_id=?""", (target, collection, source))
                self.db.execute("""INSERT OR IGNORE INTO semantic_section_topics(collection,job_id,topic_id)
                    SELECT collection,job_id,? FROM semantic_section_topics
                    WHERE collection=? AND topic_id=?""", (target, collection, source))
            self.db.executemany("DELETE FROM semantic_topics WHERE collection=? AND id=?",
                                ((collection, topic_id) for topic_id in sorted(removed)))
            if proposal_id is not None:
                settled=self.db.execute("""UPDATE semantic_taxonomy_proposals SET state='applied',applied_revision=?
                    WHERE collection=? AND job_id=? AND taxonomy_revision=? AND state='pending'""",
                    (revision+1,collection,proposal_id,revision)).rowcount
                if settled!=1:
                    raise Conflict("consolidation proposal changed during commit")
        return revision + 1

    def claim(self, actor: Actor, collection: str, expected_revision: int,
              version_ids: tuple[str, ...], model: str, *, refresh: bool = False,
              section: sections.Section | None = None,
              schedule: tuple[int, str] | None = None) -> Batch:
        """Durably claim an exact bounded set before any external model call."""
        self._write(actor, collection)
        if (not isinstance(version_ids, tuple) or not 1 <= len(version_ids) <= MAX_BATCH
                or any(not isinstance(v, str) or not _ID.fullmatch(v) for v in version_ids)
                or len(set(version_ids)) != len(version_ids)):
            raise ValueError("invalid semantic batch version selection")
        if (not isinstance(model, str) or not model.strip() or len(model.encode()) > 256
                or any(ord(c) < 32 or ord(c) == 127 for c in model)):
            raise ValueError("invalid model identifier")
        revision, _ = self.taxonomy(actor, collection)
        if not revision or revision != expected_revision:
            raise Conflict("initialize or reload the taxonomy before claiming a batch")
        if self.db.execute("SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",
                           (collection,)).fetchone():
            raise Conflict("a semantic batch is already running; settle it explicitly")
        items = []
        for ordinal, version_id in enumerate(version_ids):
            source = self.db.execute("""SELECT id FROM documents
                WHERE collection=? AND current_version_id=? AND visibility='active'""",
                (collection, version_id)).fetchone()
            if source is None:
                raise Conflict("source version is no longer active in this collection")
            if not refresh and self.db.execute("""SELECT 1 FROM semantic_reindex_results
                WHERE collection=? AND document_id=? AND state='pending'""",(collection,source["id"])).fetchone():
                raise Conflict("pending reindex proposal requires explicit review or reindexing")
            if not refresh and self.db.execute("""SELECT 1 FROM semantic_classifications
                WHERE collection=? AND document_id=? AND version_id=?""",
                (collection, source["id"], version_id)).fetchone():
                raise Conflict("source already indexed; refresh must be explicit")
            items.append((source["id"], version_id, ordinal))
        if section is not None:
            if len(items) != 1 or refresh:
                raise ValueError("section jobs require one unindexed source")
            sections.require_next(sections.progress(self.db, collection, items[0][0], version_ids[0]), section)
        else:
            for document_id, version_id, _ in items:
                if sections.progress(self.db, collection, document_id, version_id):
                    raise Conflict("resume existing section progress rather than reclassifying the document")
        batch = Batch(uuid4().hex, collection, revision, model.strip(), version_ids)
        with self.db:
            self.db.execute("""INSERT INTO semantic_jobs
                (collection,id,taxonomy_revision,model,state,created_at) VALUES (?,?,?,?,'running',?)""",
                (collection, batch.id, revision, batch.model, _now()))
            if schedule is not None:
                schedule_revision,day=schedule
                reserved=self.db.execute("""UPDATE semantic_schedules SET active_job_id=?,last_job_id=?,
                    usage_day=?,attempts_today=CASE WHEN usage_day=? THEN attempts_today+1 ELSE 1 END,last_status='running'
                    WHERE collection=? AND revision=? AND enabled=1 AND model=? AND active_job_id IS NULL
                    AND (usage_day IS NULL OR usage_day<>? OR attempts_today<max_batches_per_day)""",
                    (batch.id,batch.id,day,day,collection,schedule_revision,batch.model,day)).rowcount
                if reserved!=1:
                    raise Conflict("semantic schedule changed or daily batch budget exhausted")
            self.db.executemany("INSERT INTO semantic_job_items VALUES (?,?,?,?,?)",
                                ((collection, batch.id, *item) for item in items))
            if refresh:
                for document_id, _, _ in items:
                    self._start_comparison(collection,document_id,batch.id)
            if section is not None:
                self.db.execute("""INSERT INTO semantic_sections(collection,job_id,document_id,version_id,
                    mode,body_sha256,total_chars,start_char,end_char) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (collection,batch.id,items[0][0],version_ids[0],section.mode,section.body_sha256,
                     section.total_chars,section.start,section.end))
        return batch

    def _start_comparison(self, collection: str, document_id: str, job_id: str) -> None:
        previous=self.db.execute("""SELECT c.summary,j.model FROM semantic_classifications c
            JOIN semantic_jobs j ON (j.collection,j.id)=(c.collection,c.job_id)
            WHERE c.collection=? AND c.document_id=?""",
            (collection,document_id)).fetchone()
        tags=[r[0] for r in self.db.execute("""SELECT t.path FROM semantic_topic_assignments a
            JOIN semantic_topics t ON (t.collection,t.id)=(a.collection,a.topic_id)
            WHERE a.collection=? AND a.document_id=? ORDER BY t.path""",(collection,document_id))]
        self.db.execute("""INSERT INTO semantic_reindex_results
            (collection,job_id,document_id,before_model,before_summary,before_tags,state)
            VALUES (?,?,?,?,?,?,'running')""",(collection,job_id,document_id,
            previous["model"] if previous else None,previous["summary"] if previous else None,_json(tags)))

    def _running(self, collection: str, job_id: str):
        job = self.db.execute("SELECT * FROM semantic_jobs WHERE collection=? AND id=?",
                              (collection, job_id)).fetchone()
        if job is None or job["state"] != "running":
            raise Conflict("semantic batch is not running")
        return job

    def complete(self, actor: Actor, collection: str, job_id: str, response: object, *,
                 additions: tuple[Topic, ...] = (), usage: tuple = (None, None, None)) -> int:
        """Validate the complete response and publish all memberships atomically.

        This commits registry metadata only; accepted artifact hashes, source
        versions, Markdown and consumer delivery are intentionally untouched.
        """
        self._write(actor, collection)
        job = self._running(collection, job_id)
        if job["kind"]!="classify":
            raise Conflict("job is not a source classification")
        from .semantic_review import mode_for, provisional_ids
        revision, taxonomy = self.taxonomy(actor, collection, include_provisional=True)
        mode = mode_for(self.db,collection)
        provisional = provisional_ids(self.db,collection)
        if job["taxonomy_revision"] != revision:
            raise Conflict("taxonomy changed during semantic batch")
        items = self.db.execute("""SELECT i.document_id,i.version_id,s.current_version_id,s.visibility
            FROM semantic_job_items i JOIN documents s ON (s.collection,s.id)=(i.collection,i.document_id)
            WHERE i.collection=? AND i.job_id=? ORDER BY i.ordinal""", (collection, job_id)).fetchall()
        if not items or any(r["visibility"] != "active" or r["current_version_id"] != r["version_id"]
                            for r in items):
            raise Conflict("source changed during semantic batch")
        expected = tuple(r["version_id"] for r in items)
        refresh_ids={r[0] for r in self.db.execute("""SELECT document_id FROM semantic_reindex_results
            WHERE collection=? AND job_id=? AND state='running'""",(collection,job_id))}
        if refresh_ids and refresh_ids!={r["document_id"] for r in items}:
            raise IntegrityError("incomplete reindex claim")
        if refresh_ids:
            mode="review-all"
        if any(t.id in taxonomy.by_id or t.path in taxonomy.by_path for t in additions):
            raise ValueError("invalid semantic taxonomy additions")
        combined = Taxonomy((*taxonomy.by_id.values(), *additions))
        results = validate_batch(response, expected, combined)
        section_row = self.db.execute("SELECT * FROM semantic_sections WHERE collection=? AND job_id=?",
                                      (collection, job_id)).fetchone()
        if section_row is not None:
            if len(items) != 1 or (section_row["document_id"],section_row["version_id"]) != (items[0]["document_id"],expected[0]):
                raise Conflict("semantic section claim does not match source")
            section = sections.Section(section_row["mode"],section_row["body_sha256"],
                        section_row["total_chars"],section_row["start_char"],section_row["end_char"])
            sections.require_next(sections.progress(self.db,collection,items[0]["document_id"],expected[0]),section)
            if section.mode == "final":
                if additions or results[0].topic_ids:
                    raise ValueError("section synthesis must not change topic membership")
                all_topics = sections.memberships(self.db,collection,items[0]["document_id"],expected[0])
                results = (Classification(expected[0],all_topics,results[0].summary),)
        elif any(sections.progress(self.db,collection,item["document_id"],item["version_id"]) for item in items):
            raise Conflict("source has unfinished section progress")
        # One policy boundary for validated AI classifications, including the
        # union of independently classified sections. Keep broader definitions
        # for descendant retrieval. Manual metadata and explicit review edits
        # bypass this boundary and retain exactly the operator's choices.
        results = tuple(Classification(result.version_id,
                        combined.prune_ancestors(result.topic_ids), result.summary)
                        for result in results)
        # In automatic mode an unresolved provisional parent must not become
        # approved implicitly through creation of a descendant.
        proposed_paths = {taxonomy.by_id[tid].path for tid in provisional}
        new_pending = {t.id for t in additions if mode != "automatic" or any(
            t.path.startswith(path + "/") for path in proposed_paths)}
        provisional.update(new_pending)
        with self.db:
            if additions:
                for topic in additions:
                    self.db.execute("INSERT INTO semantic_topics VALUES (?,?,?,?,?,?)",
                                    (collection, topic.id, topic.path, topic.label, topic.description, _json(topic.aliases)))
                self.db.executemany("INSERT INTO semantic_provisional_topics VALUES (?,?)",
                                    ((collection,tid) for tid in sorted(new_pending)))
            # A scheduled or batch indexing run can encounter a revised
            # document too. Keep approved tags until its replacement passes
            # the configured review, even in a mixed batch of new documents.
            if not refresh_ids and (section_row is None or section_row["mode"]=="final"):
                for item,result in zip(items,results,strict=True):
                    if mode!="review-all" and not provisional.intersection(result.topic_ids):
                        continue
                    if self.db.execute("""SELECT 1 FROM semantic_topic_assignments
                            WHERE collection=? AND document_id=?""",(collection,item["document_id"])).fetchone():
                        self._start_comparison(collection,item["document_id"],job_id)
                        refresh_ids.add(item["document_id"])
            if additions or refresh_ids:
                self.db.execute("UPDATE semantic_taxonomies SET revision=? WHERE collection=?",
                                (revision + 1, collection))
                # Adding topics cannot invalidate an unchanged published note.
                self.db.execute("""UPDATE semantic_note_projections SET taxonomy_revision=?
                    WHERE collection=? AND taxonomy_revision=?""", (revision + 1, collection, revision))
            if section_row is not None and section_row["mode"] == "section":
                result = results[0]
                self.db.execute("UPDATE semantic_sections SET summary=? WHERE collection=? AND job_id=?",
                                (result.summary,collection,job_id))
                self.db.executemany("INSERT INTO semantic_section_topics VALUES (?,?,?)",
                                    ((collection,job_id,t) for t in result.topic_ids))
                results = ()
                items = ()
            for item, result in zip(items, results, strict=True):
                document_id = item["document_id"]
                # Only a validated, successfully committed replacement may
                # supersede the current review. Deleting the queue entry
                # marks its old pending reindex snapshot discarded via the
                # existing trigger; a failed retry never reaches this point.
                self.db.execute("DELETE FROM semantic_review_documents WHERE collection=? AND document_id=?",
                                (collection,document_id))
                if document_id in refresh_ids:
                    paths=sorted(combined.by_id[tid].path for tid in result.topic_ids)
                    updated=self.db.execute("""UPDATE semantic_reindex_results
                        SET proposed_summary=?,proposed_tags=?,state='pending'
                        WHERE collection=? AND job_id=? AND document_id=? AND state='running'""",
                        (result.summary,_json(paths),collection,job_id,document_id)).rowcount
                    if updated!=1:
                        raise Conflict("reindex claim changed during commit")
                    self.db.execute("INSERT INTO semantic_review_documents VALUES (?,?,?)",
                                    (collection,document_id,"review-all"))
                    self.db.executemany("INSERT INTO semantic_pending_assignments VALUES (?,?,?)",
                                        ((collection,document_id,tid) for tid in result.topic_ids))
                    continue
                self.db.execute("DELETE FROM semantic_topic_assignments WHERE collection=? AND document_id=?",
                                (collection, document_id))
                self.db.execute("""INSERT INTO semantic_classifications VALUES (?,?,?,?,?)
                    ON CONFLICT(collection,document_id) DO UPDATE SET version_id=excluded.version_id,
                    job_id=excluded.job_id,summary=excluded.summary""",
                    (collection, document_id, result.version_id, job_id, result.summary))
                pending = tuple(tid for tid in result.topic_ids if mode == "review-all" or tid in provisional)
                self.db.executemany("INSERT INTO semantic_topic_assignments VALUES (?,?,?)",
                                    ((collection, document_id, tid) for tid in result.topic_ids if tid not in pending))
                if pending or mode == "review-all":
                    self.db.execute("INSERT INTO semantic_review_documents VALUES (?,?,?)",
                                    (collection,document_id,"review-all" if mode == "review-all" else "review-new"))
                    self.db.executemany("INSERT INTO semantic_pending_assignments VALUES (?,?,?)",
                                        ((collection,document_id,tid) for tid in pending))
            updated = self.db.execute("""UPDATE semantic_jobs SET state='succeeded',finished_at=?,
                input_tokens=?,output_tokens=?,cost=?
                WHERE collection=? AND id=? AND state='running'""", (_now(), *usage, collection, job_id)).rowcount
            if updated != 1:
                raise Conflict("semantic batch changed during commit")
        return len(results)

    def fail(self, actor: Actor, collection: str, job_id: str, code: str, *,
             usage: tuple = (None,None,None)) -> None:
        """Retain bounded error codes and validated usage, never raw output."""
        self._write(actor, collection)
        if code not in _FAILURES:
            raise ValueError("invalid semantic failure code")
        self._running(collection, job_id)
        with self.db:
            self.db.execute("""UPDATE semantic_jobs SET state='failed',finished_at=?,error_code=?,
                input_tokens=?,output_tokens=?,cost=?
                WHERE collection=? AND id=? AND state='running'""", (_now(), code, *usage, collection, job_id))

    def cancel(self, actor: Actor, collection: str, job_id: str) -> None:
        self._write(actor, collection)
        self._running(collection, job_id)
        with self.db:
            self.db.execute("""UPDATE semantic_jobs SET state='cancelled',finished_at=?,error_code='operator_cancelled'
                WHERE collection=? AND id=? AND state='running'""", (_now(), collection, job_id))

    def classification(self, actor: Actor, collection: str, document_id: str, *,
                       include_previous: bool = False) -> Classification | None:
        actor.require(collection)
        result = self.db.execute("""SELECT c.version_id,c.summary FROM semantic_classifications c
            JOIN documents s ON (s.collection,s.id)=(c.collection,c.document_id)
            WHERE c.collection=? AND c.document_id=? AND s.visibility='active' AND (s.current_version_id=c.version_id OR ?)""",
            (collection, document_id, include_previous)).fetchone()
        if result is None:
            return None
        topics = tuple(r[0] for r in self.db.execute("""SELECT topic_id FROM semantic_topic_assignments
            WHERE collection=? AND document_id=? ORDER BY topic_id""", (collection, document_id)))
        return Classification(result["version_id"], topics, result["summary"])

    def members(self, actor: Actor, collection: str, topic_id: str, *,
                descendants: bool = True, limit: int = 100, offset: int = 0) -> list[dict]:
        actor.require(collection)
        if not 1 <= limit <= 1000 or not 0 <= offset <= 1_000_000:
            raise ValueError("invalid semantic result page")
        topic = self.db.execute("""SELECT t.path FROM semantic_topics t WHERE t.collection=? AND t.id=?
            AND NOT EXISTS (SELECT 1 FROM semantic_provisional_topics p
                WHERE (p.collection,p.topic_id)=(t.collection,t.id))""",
                                (collection, topic_id)).fetchone()
        if topic is None:
            raise CoreError("unknown topic")
        # EXISTS avoids duplicate sources when several descendants are assigned.
        path = topic["path"]
        rows = self.db.execute("""SELECT c.document_id,s.current_version_id AS version_id,
            CASE WHEN s.current_version_id=c.version_id THEN c.summary END AS summary
            FROM semantic_classifications c JOIN documents s ON (s.collection,s.id)=(c.collection,c.document_id)
            WHERE c.collection=? AND s.visibility='active'
            AND EXISTS (SELECT 1 FROM semantic_topic_assignments a JOIN semantic_topics t
                ON (a.collection,a.topic_id)=(t.collection,t.id)
                WHERE a.collection=c.collection AND a.document_id=c.document_id
                AND (t.path=? OR (? AND substr(t.path,1,?)=?)))
            ORDER BY c.document_id LIMIT ? OFFSET ?""",
            (collection, path, int(descendants), len(path) + 1, path + "/", limit, offset))
        return [dict(row) for row in rows]

    def status(self, actor: Actor, collection: str) -> dict:
        actor.require(collection)
        revision, taxonomy = self.taxonomy(actor, collection)
        total, indexed, classified = self.db.execute("""SELECT count(*),count(*) FILTER (
            WHERE c.version_id=s.current_version_id),count(c.document_id)
            FROM documents s LEFT JOIN semantic_classifications c
            ON (c.collection,c.document_id)=(s.collection,s.id)
            WHERE s.collection=? AND s.visibility='active' AND s.current_version_id IS NOT NULL""",
            (collection,)).fetchone()
        running = self.db.execute("""SELECT id,model,kind,taxonomy_revision,created_at FROM semantic_jobs
            WHERE collection=? AND state='running'""", (collection,)).fetchone()
        counts = {r["state"]: r["n"] for r in self.db.execute(
            "SELECT state,count(*) AS n FROM semantic_jobs WHERE collection=? GROUP BY state", (collection,))}
        published, current = self.db.execute("""SELECT count(p.document_id),
            coalesce(sum(p.version_id=s.current_version_id AND p.job_id=c.job_id AND p.taxonomy_revision=?),0)
            FROM semantic_note_projections p JOIN documents s ON (s.collection,s.id)=(p.collection,p.document_id)
            LEFT JOIN semantic_classifications c ON (c.collection,c.document_id)=(p.collection,p.document_id)
            WHERE p.collection=? AND s.visibility='active' AND p.job_id IS NOT NULL""",(revision,collection)).fetchone()
        intents = self.db.execute("SELECT count(*) FROM semantic_note_intents WHERE collection=?",(collection,)).fetchone()[0]
        usage = dict(self.db.execute("""SELECT sum(input_tokens) AS input_tokens,sum(output_tokens) AS output_tokens,
            sum(cost) AS reported_cost,count(input_tokens) AS measured_batches,count(cost) AS priced_batches
            FROM semantic_jobs WHERE collection=? AND state='succeeded'""",(collection,)).fetchone())
        pending_proposals=self.db.execute("""SELECT count(*) FROM semantic_taxonomy_proposals
            WHERE collection=? AND state='pending'""",(collection,)).fetchone()[0]
        section_counts = dict(self.db.execute("""SELECT count(*) AS completed_sections,
            count(DISTINCT CASE WHEN c.document_id IS NULL THEN p.document_id END) AS partial_sources
            FROM semantic_sections p JOIN semantic_jobs j ON (j.collection,j.id)=(p.collection,p.job_id)
            LEFT JOIN semantic_classifications c ON (c.collection,c.document_id,c.version_id)=(p.collection,p.document_id,p.version_id)
            WHERE p.collection=? AND p.mode='section' AND j.state='succeeded'""",(collection,)).fetchone())
        from .semantic_schedule import status as schedule_status
        from .semantic_review import review_status
        return {"taxonomy_revision": revision, "topics": len(taxonomy.by_id), **section_counts,
                **review_status(self.db,collection),
                "schedule":schedule_status(self.db,actor,collection),
                "active_sources": total, "indexed": indexed, "unindexed": total - indexed,
                "published": published, "current_projections": current, "stale_projections": published-current,
                "pending_publication": classified-current, "publication_intents": intents,
                "running_job": dict(running) if running else None, "jobs": counts, "usage": usage,
                "pending_taxonomy_proposals":pending_proposals}
