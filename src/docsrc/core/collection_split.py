"""Offline, nondestructive preparation of a standalone collection for transfer."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Callable
from uuid import uuid4

from docsrc.acquisition.identity_hint import reference_identity

from . import author_views
from .author_aliases import load_rules, project_authors, rule_path, search_aliases
from .catalog import Catalog
from .collection_transfer import (
    SCOPE, _check_quiescent, _check_registry, _check_tables, _copy_files,
    _owned_files, _roots, _verify_files,
)
from .collections import (
    collection_name, default_vault_folder, local_collection_actor, normalize_collection_name, rename_collection,
    storage_key, validate_vault_folder,
)
from .commands import Actor, Conflict, CoreError, IntegrityError
from .deletion import _blockers
from .filesystem import checked_dir, fsync_dir, write_new
from .installation import (
    Installation, connect, ensure_separate, marker_bytes, normalized_root,
    open_read_snapshot, prevent_nested_libraries, require_migration_ready, writer_lock,
)
from .library import Library
from .metadata import normalize_path_tag_component
from .models import DocumentIdentity, fingerprint
from .prepared import decode_request
from .retention import identity_digest


LEGACY_DOCUMENTS = """SELECT v.document_id FROM versions v JOIN artifacts a ON a.version_id=v.id
    WHERE a.role IN ('legacy_registry','legacy_representation','legacy_note')
    UNION
    SELECT v.document_id FROM observations o JOIN versions v ON v.id=o.version_id
    WHERE o.collection=? AND o.producer LIKE 'legacy-ingest-%'"""

MAX_AUTHORS = 32
SERVER_WORKSPACES = "server-transfers"


def _inventory(library: Library, actor: Actor, collection: str,
               include_native: bool, include_legacy: bool, authors: tuple[str, ...],
               new_name: str | None, server_transfer: bool, vault_folder: str | None) -> tuple[dict, list[str]]:
    actor.require(collection, save=True)
    if not actor.can_manage_identity:
        raise CoreError("collection split requires an owner")
    if len(authors) > MAX_AUTHORS or any(not key.strip() or len(key) > 512 for key in authors):
        raise ValueError("choose up to 32 author identities")
    author_keys = set(authors)
    choices: dict[str, str] = {}
    variants: dict[str, set[str]] = {}
    handles: set[str] = set()
    selected: list[tuple[str, str, str]] = []
    ignored: list[str] = []
    legacy_count = 0
    db = library.db
    rules = load_rules(library.installation.state, collection)

    # Look through accepted history. Tag edits, metadata repairs, indexing and
    # reacquisition cannot erase the original legacy evidence.
    for row in db.execute(f"""WITH legacy(id) AS ({LEGACY_DOCUMENTS})
        SELECT d.id,d.current_version_id,d.visibility,d.namespace,v.kind,v.metadata,t.author_key,
               (l.id IS NOT NULL OR d.namespace='legacy_ingest') AS legacy
        FROM documents d LEFT JOIN versions v ON v.id=d.current_version_id
        LEFT JOIN tweet_match_index t ON t.document_id=d.id LEFT JOIN legacy l ON l.id=d.id
        WHERE d.collection=? ORDER BY d.id""", (collection, collection)):
        matches = False
        if row["legacy"] and row["metadata"]:
            projected = project_authors(json.loads(row["metadata"]), row["kind"], row["author_key"],
                                        rules if row["namespace"] == "tweet_screenshot" else None)
            for key, label in projected:
                choices.setdefault(key, label)
                names = variants.setdefault(key, set())
                names.add(label)
                suffix = " (@" + key + ")"
                if row["kind"] == "tweet" and (label.casefold() == "@" + key or label.casefold().endswith(suffix)):
                    handles.add(key)
                    if label.casefold().endswith(suffix):
                        names.add(label[:-len(suffix)])
                matches |= key in author_keys
        take = (include_legacy or matches) if row["legacy"] else include_native
        if take:
            selected.append((row["id"], row["current_version_id"], row["visibility"]))
            legacy_count += int(row["legacy"])
        else:
            ignored.append(row["id"])
    if author_keys - choices.keys():
        raise ValueError("choose a known author identity from the legacy archive")

    selected_ids = json.dumps([row[0] for row in selected])
    count = db.execute("""SELECT count(*) FROM semantic_classifications s
        WHERE s.collection=? AND s.document_id IN (SELECT value FROM json_each(?))""",
                       (collection, selected_ids)).fetchone()[0]
    library_bytes = db.execute("""WITH chosen(id) AS (SELECT value FROM json_each(?)),
        chosen_versions AS (SELECT id FROM versions WHERE document_id IN chosen),
        files AS (
            SELECT path,size FROM artifacts WHERE version_id IN chosen_versions
            UNION SELECT a.path,a.size FROM observation_artifacts a
                JOIN observations o USING(collection,actor,request_id) WHERE o.version_id IN chosen_versions
            UNION SELECT path,size FROM semantic_note_projections WHERE document_id IN chosen
        ) SELECT coalesce(sum(size),0) FROM files""", (selected_ids,)).fetchone()[0]
    sources = db.execute("SELECT count(*) FROM sources WHERE collection=?", (collection,)).fetchone()[0]
    # The offline copy holds the source writer lock and leaves its registry
    # intact. A recorded worker lease is not portable. Durable batches still
    # block both the preview and the copy via _blockers.
    blockers = _blockers(library, collection) + _check_quiescent(db, collection, require_paused=False,
                                                               copy_subscriptions=not server_transfer,
                                                               check_connector_leases=False)
    if not selected:
        blockers.append("Select at least one document.")
    if any(row[1] is None for row in selected):
        blockers.append("Settle documents without a current version.")
    if db.execute("SELECT 1 FROM collection_transfers WHERE collection=? AND state<>'retired'",
                  (collection,)).fetchone():
        blockers.append("Finish or abort the existing collection transfer.")
    selection = {
        "installation_id": library.installation.id, "collection": collection, "include_native": include_native,
        "include_legacy": include_legacy, "authors": sorted(author_keys),
    }
    name = normalize_collection_name(new_name) if new_name is not None else None
    display_name = name if name is not None else collection_name(db, actor, collection)["display_name"]
    selection.update(new_name=name, display_name=display_name)
    if server_transfer:
        selection["server_transfer"] = True
        selection["vault_folder"] = (validate_vault_folder(vault_folder) if vault_folder is not None else
                                    default_vault_folder(display_name, storage_key(db, collection)))
    elif vault_folder is not None:
        raise ValueError("Choose Server transfer bundle to set a vault folder.")
    report = {**selection, "documents": len(selected), "legacy_documents": legacy_count,
              "archive_only_documents": len(ignored), "indexed": count, "sources": sources,
              "library_bytes": library_bytes, "blockers": list(dict.fromkeys(blockers))}
    report["digest"] = fingerprint([selection, selected, ignored, legacy_count])
    aliases = search_aliases(library, actor, collection, {key: key for key in choices}, variants, handles)
    report["legacy_authors"] = [
        {"key": key, "label": label, "aliases": [name for name in aliases.get(key, ()) if name.casefold() != label.casefold()]}
        for key, label in sorted(choices.items(), key=lambda item: (item[1].casefold(), item[0]))
    ]
    return report, ignored


def preview(library: Library, actor: Actor, collection: str, *,
            include_native: bool = True, include_legacy: bool = False,
            authors: tuple[str, ...] = (), new_name: str | None = None, server_transfer: bool = False,
            vault_folder: str | None = None) -> dict:
    report, ignored = _inventory(library, actor, collection, include_native, include_legacy, authors,
                                 new_name, server_transfer, vault_folder)
    db = library.db
    # Project into temporary tables on the existing snapshot. The savepoint
    # discards even a partial projection before the connection can be reused.
    query_only = db.execute("PRAGMA query_only").fetchone()[0]
    db.execute("PRAGMA query_only=OFF")
    try:
        db.execute("SAVEPOINT split_preview")
        try:
            _index_exclusions(library, collection, ignored)
            new_paths, _ = _new_vocabulary_paths(db, collection)
            _add_tallies(report, db, collection, new_paths)
        finally:
            db.execute("ROLLBACK TO split_preview")
            db.execute("RELEASE split_preview")
    finally:
        if query_only:
            db.execute("PRAGMA query_only=ON")
    if server_transfer:
        # Opening a new preview creates a new preparation, even when the
        # document selection is identical. The same command can still resume.
        report["workspace"] = uuid4().hex
    return report


# Every table in the transfer inventory needs an explicit policy here. Even
# tables without foreign keys can contain document-scoped data and receipts.
WHOLE_COLLECTION = {
    "collections", "collection_names", "collection_storage", "collection_lineage", "path_tag_vocabulary", "staging_limits",
    "sources", "source_modifications", "source_endpoints", "endpoint_profiles", "source_library_bylines", "connector_instances", "connector_runtime", "connector_items",
    "semantic_taxonomies", "semantic_topics", "semantic_jobs", "semantic_schedules",
    "semantic_taxonomy_proposals", "semantic_review_settings", "semantic_provisional_topics",
    "admission_settings", "admission_runs", "consumer_subscriptions", "consumer_source_opt_out", "delivery_ext_retention", "delivery_waiting_limits",
    "suppressed_identities", "suppressed_acquisitions", "revoked_requests", "deletion_operations",
}

KEPT_DOCUMENT = "document_id NOT IN (SELECT id FROM excluded_documents)"
KEPT_VERSION = "version_id NOT IN (SELECT id FROM excluded_versions)"
KEPT_CANDIDATE = "candidate_id NOT IN (SELECT id FROM excluded_candidates)"
KEPT_EVENT = "event_id IN (SELECT id FROM retained_events)"
KEPT_JOB_DOSSIER = "job_id NOT IN (SELECT job_id FROM excluded_dossiers)"
KEPT_OFFER = KEPT_EVENT + """
    AND (subscription_id,event_id) NOT IN (
        SELECT o.subscription_id,o.event_id FROM delivery_ext_offers o
        JOIN delivery_events e ON e.id=o.event_id
        WHERE o.variant='transient' AND e.version_id IN (SELECT id FROM excluded_transients))"""

PROJECTED_ROWS = {
    "documents": "id NOT IN (SELECT id FROM excluded_documents)",
    "library_bookmarks": KEPT_DOCUMENT,
    "versions": KEPT_DOCUMENT,
    "artifacts": KEPT_VERSION,
    "document_aliases": KEPT_DOCUMENT,
    "document_references": """NOT EXISTS (SELECT 1 FROM excluded_candidates WHERE id IN (source_candidate,target_candidate))
        AND NOT EXISTS (SELECT 1 FROM documents d JOIN excluded_documents x ON d.id=x.id
            WHERE d.collection=document_references.collection AND
            ((d.namespace,d.external_id)=(source_namespace,source_key) OR
             (d.namespace,d.external_id)=(target_namespace,target_key)))""",
    "tweet_match_index": KEPT_DOCUMENT,
    "lifecycle_events": KEPT_DOCUMENT,
    "semantic_job_items": KEPT_DOCUMENT,
    "semantic_classifications": KEPT_DOCUMENT,
    "semantic_topic_assignments": KEPT_DOCUMENT,
    "semantic_sections": KEPT_DOCUMENT,
    "semantic_section_topics": "job_id NOT IN (SELECT job_id FROM excluded_sections)",
    "semantic_review_documents": KEPT_DOCUMENT,
    "semantic_pending_assignments": KEPT_DOCUMENT,
    "semantic_reindex_results": KEPT_DOCUMENT,
    "semantic_note_projections": KEPT_DOCUMENT,
    "semantic_dossier_runs": KEPT_JOB_DOSSIER,
    "requests": KEPT_VERSION,
    "observations": KEPT_VERSION,
    "observation_artifacts": "(actor, request_id) NOT IN (SELECT actor, id FROM excluded_requests)",
    "acquisition_requests": "(actor, id) NOT IN (SELECT actor, id FROM excluded_requests)",
    "acquisition_groups": "(actor, id) NOT IN (SELECT actor, id FROM excluded_requests)",
    "capture_seen": "digest NOT IN (SELECT digest FROM excluded_identities) AND "
                    "(actor, request_id) NOT IN (SELECT actor, id FROM excluded_requests UNION "
                    "SELECT actor,id FROM excluded_audit)",
    "capture_requests": "(actor, core_id) NOT IN (SELECT actor, id FROM excluded_requests) "
                        "AND (delivery_event_id IS NULL OR delivery_event_id IN (SELECT id FROM retained_events))",
    "capture_archive_forwards": "(actor,capture_id) IN (SELECT actor,capture_id FROM capture_requests "
                                "WHERE collection=capture_archive_forwards.collection AND (actor,core_id) "
                                "NOT IN (SELECT actor,id FROM excluded_requests)) "
                                "AND (event_id IS NULL OR event_id IN (SELECT id FROM retained_events))",
    "stage_candidates": "id NOT IN (SELECT id FROM excluded_candidates)",
    "stage_payloads": KEPT_CANDIDATE,
    "stage_requests": KEPT_CANDIDATE,
    "stage_rejected_examples": KEPT_CANDIDATE + " AND identity_digest NOT IN (SELECT digest FROM excluded_identities)",
    "review_requests": KEPT_CANDIDATE,
    "delivery_ext_reviews": KEPT_CANDIDATE,
    "delivery_ext_intakes": f"(candidate_id IS NULL OR {KEPT_CANDIDATE}) AND "
                            "(actor, request_id) NOT IN (SELECT actor, id FROM excluded_requests UNION "
                            "SELECT actor,id FROM excluded_audit)",
    "delivery_events": "id IN (SELECT id FROM retained_events)",
    "consumer_deliveries": KEPT_OFFER,
    "delivery_ext_offers": KEPT_OFFER,
    "delivery_ext_assessments": KEPT_EVENT,
    "delivery_ext_archived": KEPT_EVENT,
    "delivery_waiting": KEPT_EVENT,
    "delivery_waiting_staged": KEPT_CANDIDATE,
    "delivery_ext_transients": "version_id NOT IN (SELECT id FROM excluded_transients)",
    "admission_decisions": "(actor, request_id) NOT IN (SELECT actor, id FROM excluded_requests UNION "
                           "SELECT actor,id FROM excluded_audit)",
    "admission_audit": "(actor, request_id) NOT IN (SELECT actor, id FROM excluded_requests UNION "
                       "SELECT actor,id FROM excluded_audit)",
    "admission_delivery_blocks": KEPT_VERSION,
    "inbox_classification_runs": "id NOT IN (SELECT run_id FROM excluded_inbox_runs)",
    "inbox_classification_items": "run_id NOT IN (SELECT run_id FROM excluded_inbox_runs)",
    "connector_archives": "1",  # Excluded pending inputs are removed during projection.
    "export_checkpoints": "1",  # Paths are projected to the retained file manifest.
}

UNFINISHED = {
    "deletion_files": "unfinished deletion",
    "connector_batches": "unfinished connector batch",
    "save_intents": "unfinished save",
    "replacement_cleanup": "unfinished save cleanup",
    "semantic_note_intents": "unfinished semantic note publication",
}
SERVER_ARCHIVE_ONLY = {"collection_storage", "collection_lineage", "consumer_subscriptions", "consumer_source_opt_out",
                       "consumer_deliveries", "delivery_ext_offers"}


def _excluded_candidates(library: Library, collection: str, identities: set[DocumentIdentity],
                         urls: set[str], originals: set[str], *, verify_payloads: bool) -> None:
    """Keep independent queue items and omit an entire inseparable mixed input."""
    db = library.db
    db.execute("""INSERT OR IGNORE INTO excluded_candidates
        SELECT id FROM stage_candidates WHERE collection=? AND
        ((promotion_actor,promotion_id) IN (SELECT actor,id FROM excluded_requests)
         OR EXISTS (SELECT 1 FROM json_each(baseline) b
                    WHERE json_extract(b.value,'$[0]') IN (SELECT id FROM excluded_documents)))""", (collection,))
    for row in db.execute("""SELECT id,candidate_id,plan FROM stage_payloads WHERE collection=?
        AND candidate_id NOT IN (SELECT id FROM excluded_candidates)""", (collection,)):
        plan = json.loads(row["plan"])
        if plan["kind"] == "packets":
            exclude = any(DocumentIdentity(**p["identity"]) in identities
                          or (p["metadata"].get("source_url") or "") in urls
                          for p in plan["packets"])
        elif plan["kind"] == "request":
            request = plan["request"]
            if verify_payloads:
                decode_request(library.installation.staging / row["id"], request)
            original = request["file"]
            locator = request["locator"]
            # Some failed requests have no valid native locator to resolve.
            try:
                hint = reference_identity(locator, request["profile"], original["name"] if original else None,
                                          original["sha256"] if original else None)
            except (CoreError, ValueError):
                hint = None
            exclude = (hint in identities or locator in urls
                       or (hint is None and original is not None and original["sha256"] in originals))
        else:
            continue  # Auxiliary preview image. Its candidate determines ownership.
        if exclude:
            db.execute("INSERT OR IGNORE INTO excluded_candidates VALUES (?)", (row["candidate_id"],))


def _exclude_linked_reviews(db: sqlite3.Connection, collection: str) -> None:
    """Keep forwarding decisions with all of their frozen outputs."""
    db.execute("""CREATE TEMP TABLE excluded_transients(id TEXT PRIMARY KEY) WITHOUT ROWID""")
    db.execute("""INSERT INTO excluded_transients SELECT version_id FROM delivery_ext_transients
        WHERE collection=? AND (document_id IN (SELECT id FROM excluded_documents)
            OR identity_digest IN (SELECT digest FROM excluded_identities))""", (collection,))
    db.execute("""CREATE TEMP TABLE split_review_omissions AS
        WITH RECURSIVE outputs(candidate,version) AS (
            SELECT r.candidate_id,json_extract(j.value,'$.version_id')
            FROM delivery_ext_reviews r,json_each(r.result,'$.items') j WHERE r.collection=:collection
            UNION
            SELECT r.candidate_id,json_extract(j.value,'$.version_id')
            FROM delivery_ext_reviews r,json_each(r.result,'$.outputs') j WHERE r.collection=:collection
        ), custody(candidate,version) AS (
            SELECT candidate_id,version_id FROM delivery_ext_transients
            WHERE collection=:collection AND candidate_id IS NOT NULL
        ), omitted(kind,id) AS (
            SELECT 'candidate',id FROM excluded_candidates
            UNION SELECT 'transient',id FROM excluded_transients
            UNION SELECT 'candidate',candidate FROM outputs WHERE version IN (SELECT id FROM excluded_versions)
            UNION SELECT 'candidate',o.candidate FROM omitted x JOIN outputs o ON x.id=o.version
                WHERE x.kind='transient'
            UNION SELECT 'candidate',c.candidate FROM omitted x JOIN custody c ON x.id=c.version
                WHERE x.kind='transient'
            UNION SELECT 'transient',c.version FROM omitted x JOIN custody c ON x.id=c.candidate
                WHERE x.kind='candidate'
        ) SELECT kind,id FROM omitted""", {"collection": collection})
    db.execute("""INSERT OR IGNORE INTO excluded_candidates
        SELECT id FROM split_review_omissions WHERE kind='candidate'""")
    db.execute("""INSERT OR IGNORE INTO excluded_transients
        SELECT id FROM split_review_omissions WHERE kind='transient'""")


def _index_exclusions(library: Library, collection: str, ignored: list[str], *,
                      verify_payloads: bool = False) -> set[str]:
    db = library.db
    # The source connection is opened with mode=ro. Temp tables never enter
    # the live registry and let both sparse and very large selections join by key.
    db.execute("CREATE TEMP TABLE excluded_documents(id TEXT PRIMARY KEY) WITHOUT ROWID")
    db.executemany("INSERT INTO excluded_documents VALUES (?)", ((key,) for key in ignored))
    db.execute("CREATE TEMP TABLE excluded_versions(id TEXT PRIMARY KEY) WITHOUT ROWID")
    db.execute("""INSERT INTO excluded_versions
        SELECT id FROM versions WHERE document_id IN (SELECT id FROM excluded_documents)""")
    db.execute("CREATE TEMP TABLE excluded_requests(actor TEXT,id TEXT,PRIMARY KEY(actor,id)) WITHOUT ROWID")
    db.execute("CREATE TEMP TABLE excluded_candidates(id TEXT PRIMARY KEY) WITHOUT ROWID")
    db.execute("CREATE TEMP TABLE excluded_identities(digest TEXT PRIMARY KEY) WITHOUT ROWID")
    db.execute("""INSERT INTO excluded_requests
        SELECT actor,id FROM requests WHERE collection=? AND version_id IN (SELECT id FROM excluded_versions)""", (collection,))
    db.execute("""INSERT OR IGNORE INTO excluded_requests
        SELECT a.actor,a.parent_id FROM acquisition_requests a
        JOIN excluded_requests e USING(actor,id) WHERE a.collection=? AND a.parent_id IS NOT NULL""", (collection,))
    # Work in bulk across the accepted history. Only verified feed records
    # need per-document work to resolve a possible Substack archive alias.
    from docsrc.connectors.substack_archive import verified_deleted_post_urls

    by_document: dict[str, set[DocumentIdentity]] = {}
    for row in db.execute("""SELECT d.id,d.namespace,d.external_id
        FROM documents d WHERE d.id IN (SELECT id FROM excluded_documents)
        UNION ALL SELECT document_id,namespace,external_id FROM document_aliases
        WHERE document_id IN (SELECT id FROM excluded_documents)
        UNION ALL SELECT v.document_id,o.observed_namespace,o.observed_external_id
        FROM observations o JOIN versions v ON v.id=o.version_id
        WHERE o.collection=? AND v.id IN (SELECT id FROM excluded_versions)""", (collection,)):
        by_document.setdefault(row[0], set()).add(DocumentIdentity(row[1], row[2]))
    identities = set()
    for doc_id, known in by_document.items():
        if any(identity.namespace == "feed_item" for identity in known):
            row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            known.update(verified_deleted_post_urls(library, row, known))
        identities.update(known)
    digests = {identity_digest(identity) for identity in identities}
    db.executemany("INSERT INTO excluded_identities VALUES (?)", ((key,) for key in digests))
    originals = {r[0] for r in db.execute("""SELECT DISTINCT sha256 FROM artifacts WHERE role='original'
        AND version_id IN (SELECT id FROM excluded_versions)""")}
    urls = {r[0] for r in db.execute("""SELECT DISTINCT json_extract(metadata,'$.source_url')
        FROM versions WHERE id IN (SELECT id FROM excluded_versions)""") if r[0]}
    if ignored:
        _excluded_candidates(library, collection, identities, urls, originals, verify_payloads=verify_payloads)
    _exclude_linked_reviews(db, collection)
    db.execute("""INSERT OR IGNORE INTO excluded_requests SELECT actor,id FROM stage_requests WHERE collection=?
        AND candidate_id IN (SELECT id FROM excluded_candidates)""", (collection,))
    db.execute("""INSERT OR IGNORE INTO excluded_requests SELECT actor,request_id FROM delivery_ext_intakes
        WHERE collection=? AND candidate_id IN (SELECT id FROM excluded_candidates)""", (collection,))
    # Mixed model evidence is indivisible. Keep normal acquisition receipts
    # even if the separate audit and classifier decision must stay behind.
    db.execute("CREATE TEMP TABLE excluded_audit(actor TEXT,id TEXT,PRIMARY KEY(actor,id)) WITHOUT ROWID")
    db.execute("""INSERT INTO excluded_audit
        SELECT a.actor,a.request_id FROM admission_audit a WHERE a.collection=? AND (
            EXISTS (SELECT 1 FROM json_each(a.identity_digests) j WHERE j.value IN (SELECT digest FROM excluded_identities))
            OR EXISTS (SELECT 1 FROM json_each(a.evidence,'$.delivery_versions') j
                       WHERE j.value IN (SELECT id FROM excluded_versions UNION SELECT id FROM excluded_transients)))""",
               (collection,))
    # A run's totals describe its complete selection. Keep it only when the
    # split includes all of its candidates and both sides of each comparison.
    db.execute("""CREATE TEMP TABLE excluded_inbox_runs AS
        WITH excluded(actor,id) AS (SELECT actor,id FROM excluded_requests UNION SELECT actor,id FROM excluded_audit)
        SELECT DISTINCT run_id FROM inbox_classification_items WHERE collection=? AND (
            candidate IN (SELECT id FROM excluded_candidates)
            OR (previous_actor,previous_request) IN (SELECT actor,id FROM excluded)
            OR (attempt_actor,attempt_request) IN (SELECT actor,id FROM excluded))""", (collection,))
    db.execute("""CREATE TEMP TABLE retained_events(id TEXT PRIMARY KEY) WITHOUT ROWID""")
    db.execute("""INSERT INTO retained_events SELECT e.id FROM delivery_events e WHERE e.collection=?
        AND e.document_id NOT IN (SELECT id FROM excluded_documents)
        AND (e.version_id NOT IN (SELECT id FROM excluded_transients)
             OR EXISTS (SELECT 1 FROM versions v WHERE v.id=e.version_id AND v.document_id=e.document_id))""", (collection,))
    db.execute("""CREATE TEMP TABLE excluded_sections AS
        SELECT job_id FROM semantic_sections WHERE collection=?
        AND document_id IN (SELECT id FROM excluded_documents)""", (collection,))
    db.execute("""CREATE TEMP TABLE excluded_dossiers AS
        SELECT d.job_id FROM semantic_dossier_runs d LEFT JOIN semantic_job_items i USING(collection,job_id)
        WHERE d.collection=? GROUP BY d.job_id
        HAVING sum(i.document_id NOT IN (SELECT id FROM excluded_documents)) IS NOT d.document_count""", (collection,))
    return digests


def _copy_archival_checkpoint(row: dict, excluded: set[str], kind: str) -> None:
    """Keep the checkpoint and remove verified excluded focal inputs."""
    from docsrc.connectors.archive import prune_checkpoint

    state = json.loads(row["state"])
    removed, focal_removed = prune_checkpoint(state, kind, row["source_key"], excluded)
    if not removed:
        return
    if focal_removed:
        row["due_at"] = state["last_step_at"]
    row["revision"] += 1
    row["state"] = json.dumps(state)


def _rekey_row(table: str, row: dict, collection: str, instances: dict[str, str]) -> None:
    if table == "delivery_events":
        from .delivery import split_event_digest
        row["event_digest"] = split_event_digest(row, collection)
    if "collection" in row:
        row["collection"] = collection
    if "instance_id" in row:
        row["instance_id"] = instances[row["instance_id"]]
    if table == "collections":
        row["id"] = collection
    elif table == "connector_instances":
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.registry import discovery_scope, validate
        old, adapter, config = validate(ScheduleDefinition.model_validate_json(row["definition"]))
        if row["id"] != old.id or row["scope_digest"] != discovery_scope(old, adapter, config):
            raise IntegrityError("connector configuration changed identity before the split")
        definition = json.loads(row["definition"])
        definition["collection"] = collection
        new = ScheduleDefinition.model_validate(definition)
        row.update(id=new.id, definition=json.dumps(definition), scope_digest=discovery_scope(new, adapter, config))
    elif table == "connector_runtime":
        counts = json.loads(row["counts"])
        if pending := counts.get("pending_configuration"):
            pending["definition"]["collection"] = collection
            row["counts"] = json.dumps(counts)


def _copy_registry(source: sqlite3.Connection, target: sqlite3.Connection, collection: str,
                   digests: set[str], destination: str) -> None:
    if set(SCOPE) != WHOLE_COLLECTION | PROJECTED_ROWS.keys() | UNFINISHED.keys():
        raise IntegrityError("registry has unclassified split tables")
    kinds = {r["id"]: json.loads(r["definition"])["kind"] for r in source.execute(
        "SELECT id,definition FROM connector_instances WHERE collection=?", (collection,))}
    fork = collection != destination
    instances = {ident: f"{destination}-{kind}" for ident, kind in kinds.items()}
    with target:
        target.execute("PRAGMA defer_foreign_keys=ON")
        for table, scope in SCOPE.items():
            if fork and table in SERVER_ARCHIVE_ONLY:
                continue
            if table in UNFINISHED:
                if source.execute(f"SELECT 1 FROM {table} WHERE {scope} LIMIT 1", (collection,)).fetchone():
                    raise Conflict(f"Resolve the {UNFINISHED[table]} before splitting the collection.")
                continue
            policy = PROJECTED_ROWS.get(table, "1")
            rows = source.execute(f"SELECT * FROM {table} WHERE ({scope}) AND ({policy})", (collection,))
            for record in rows:
                row = dict(record)
                if table == "connector_archives" and digests:
                    _copy_archival_checkpoint(row, digests, kinds[row["instance_id"]])
                elif table == "acquisition_requests" and row["parent_id"] is not None:
                    if source.execute("SELECT 1 FROM excluded_requests WHERE actor=? AND id=?",
                                      (row["actor"], row["parent_id"])).fetchone():
                        row.update(parent_id=None, ordinal=None)
                if fork:
                    _rekey_row(table, row, destination, instances)
                target.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
        if fork:
            target.execute("INSERT INTO collection_storage VALUES (?,?)",
                           (destination, storage_key(source, collection)))
        target.execute("UPDATE connector_instances SET enabled=0")
        # A stopped poll can leave a lease in the archive. Preserve its window
        # and checkpoint while releasing the lease in the independent copy.
        target.execute("""UPDATE connector_runtime SET lease_until=NULL,lease_epoch=lease_epoch+1,
            counts=json_remove(counts,'$.lease_configuration_revision') WHERE lease_until IS NOT NULL""")
        target.execute("UPDATE consumer_subscriptions SET state='paused' WHERE state='active'")
        target.execute("""UPDATE semantic_schedules SET enabled=0,due_at=NULL,active_job_id=NULL,
            revision=revision+1,last_status='paused' WHERE enabled=1""")
        if target.execute("PRAGMA foreign_key_check").fetchone():
            raise IntegrityError("split has incomplete registry references")


def _new_vocabulary_paths(db: sqlite3.Connection, collection: str) -> tuple[list[str], list[str]]:
    """Plan usable manual paths that would otherwise lose their only assignment."""
    approved = {r[0] for r in db.execute("SELECT tag FROM path_tag_vocabulary WHERE collection=?", (collection,))}
    def key(tag: str) -> tuple[str, ...]:
        return tuple(normalize_path_tag_component(part) for part in tag.split("/"))
    reserved = {key(tag) for tag in approved}
    additions, unavailable = [], []
    for row in db.execute("""SELECT DISTINCT t.tag FROM library_tags t JOIN documents d ON d.id=t.document_id
        WHERE d.collection=? AND d.id IN (SELECT id FROM excluded_documents)
        AND NOT EXISTS (SELECT 1 FROM library_tags t2 JOIN documents d2 ON d2.id=t2.document_id
            WHERE d2.collection=d.collection AND t2.tag=t.tag
            AND d2.id NOT IN (SELECT id FROM excluded_documents))
        ORDER BY t.tag""", (collection,)):
        tag = row["tag"]
        if tag in approved:
            continue
        normalized = key(tag)
        if not all(normalized) or normalized in reserved:
            unavailable.append(tag)
            continue
        additions.append(tag)
        reserved.add(normalized)
    return additions, unavailable


def _add_tallies(report: dict, db: sqlite3.Connection, collection: str, new_paths: list[str]) -> None:
    manual = set(new_paths)
    manual.update(r[0] for r in db.execute(f"""SELECT t.tag FROM library_tags t JOIN documents d ON d.id=t.document_id
        WHERE d.collection=? AND {KEPT_DOCUMENT}
        UNION SELECT tag FROM path_tag_vocabulary WHERE collection=?""", (collection, collection)))
    semantic = db.execute("SELECT count(*) FROM semantic_topics WHERE collection=?", (collection,)).fetchone()[0]
    staging = db.execute(f"""SELECT count(*) AS staging_items,
        count(*) FILTER (WHERE state='inbox') AS staging_inbox,
        count(*) FILTER (WHERE state='filtered') AS staging_set_aside
        FROM stage_candidates WHERE collection=? AND {PROJECTED_ROWS['stage_candidates']}""", (collection,)).fetchone()
    pending = db.execute(f"""SELECT count(*) FROM consumer_deliveries
        WHERE collection=? AND state='pending' AND {KEPT_OFFER}""", (collection,)).fetchone()[0]
    audit = db.execute(f"""SELECT count(*) FROM admission_audit
        WHERE collection=? AND {PROJECTED_ROWS['admission_audit']}""", (collection,)).fetchone()[0]
    report.update(manual_tags=len(manual), semantic_tags=semantic, **dict(staging), audit_records=audit,
                  pending_deliveries=0 if report.get("server_transfer") else pending)
    if report.get("server_transfer"):
        report["archive_pending_deliveries"] = db.execute("""SELECT count(*) FROM consumer_deliveries
            WHERE collection=? AND state='pending'""", (collection,)).fetchone()[0]


def _split_destination_conflict(output: Path) -> Conflict:
    """Describe a collision already reported by the filesystem."""
    detail = f"split destination {str(output)!r} already exists."
    alias = None
    try:
        for sibling in output.parent.iterdir():
            if sibling.name == output.name:
                alias = None
                break
            if sibling.name.casefold() == output.name.casefold() and sibling.samefile(output):
                alias = sibling
    except OSError:
        pass  # A lookup failure cannot make an occupied path safe to use.
    if alias is not None:
        detail += f" The filesystem resolves this spelling to {str(alias)!r}."
    return Conflict(detail + " Choose an unused name inside an existing folder and let Docsrc create it.")


def create_split(state: Path, collection_name: str | None, output: Path, *,
                 include_native: bool = True, include_legacy: bool = False, authors: tuple[str, ...] = (),
                 new_name: str | None = None, confirmed: str | None = None, progress: Callable[[str], None] | None = None,
                 server_collection: str | None = None, workspace: str | None = None, vault_folder: str | None = None) -> dict:
    from .collections import local_installation_actor, select_collection

    state, output = normalized_root(state), normalized_root(output)
    server_transfer = server_collection is not None
    with writer_lock(state), open_read_snapshot(state) as (source, db):
        require_migration_ready(source)
        ensure_separate(source.library, output)
        if server_transfer:
            if not workspace or output != state / SERVER_WORKSPACES / workspace / "split":
                raise IntegrityError("invalid private server-transfer workspace")
        else:
            ensure_separate(source.state, output)
        checked_dir(output.parent)
        if os.path.lexists(output):
            raise _split_destination_conflict(output)
        if not server_transfer:
            for parent in output.parents:
                if os.path.lexists(parent / ".docsrc/installation.json") or os.path.lexists(parent / "registry.sqlite3"):
                    raise Conflict("split output cannot be inside an existing installation or managed library")
        collection = select_collection(local_installation_actor(db).collections, collection_name,
                                       library=source.library, cwd=Path.cwd(), db=db)
        actor = local_collection_actor(db, collection)
        destination = server_collection or collection
        folder_key = storage_key(db, collection)
        library = Library(source, db)
        report, ignored = _inventory(library, actor, collection, include_native, include_legacy, authors,
                                     new_name, server_transfer, vault_folder)
        vault_folder = report.get("vault_folder")
        if confirmed is not None and confirmed != report["digest"]:
            raise Conflict("split selection changed; preview it again before creating the copy")
        if report["blockers"]:
            raise Conflict("cannot split collection: " + "; ".join(report["blockers"]))

        def announce(message: str) -> None:
            if progress is not None:
                progress(message)

        announce("Checking collection ownership and preparing the registry")
        _check_tables(db)
        _owned_files(db, collection)
        # Use temporary tables on a read-only connection. All migrations,
        # reconciliation and any database mutations below apply to the target.
        db.execute("PRAGMA query_only=OFF")
        digests = _index_exclusions(library, collection, ignored, verify_payloads=True)
        new_paths, unavailable = _new_vocabulary_paths(db, collection)
        _add_tallies(report, db, collection, new_paths)
        with tempfile.TemporaryDirectory(prefix=".docsrc-split-", dir=output.parent) as folder:
            staged = Path(folder)
            target = Installation(uuid4().hex, staged / "state", staged / "library")
            for directory in (target.state, target.library, target.work, target.staging,
                              target.library / ".docsrc", target.library / folder_key):
                checked_dir(directory, create=True)
            prevent_nested_libraries(target.library)
            write_new(target.marker, marker_bytes(target.id))
            with closing(connect(target.state, create=True)) as dest_db:
                _copy_registry(db, dest_db, collection, digests, destination)
                target_actor = local_collection_actor(dest_db, destination)
                if server_transfer or report["new_name"] is not None:
                    rename_collection(dest_db, target_actor, destination, report["display_name"])
                with dest_db:
                    dest_db.executemany("INSERT INTO path_tag_vocabulary VALUES (?,?)",
                                        ((destination, tag) for tag in new_paths))
                if dest_db.execute("""SELECT 1 FROM versions v WHERE NOT EXISTS (
                    SELECT 1 FROM artifacts a WHERE a.version_id=v.id
                    AND a.role='markdown' AND a.name='document.md') LIMIT 1""").fetchone():
                    raise IntegrityError("split has an incomplete historical Markdown manifest")
                entries, dirs = _owned_files(dest_db, destination, _roots(library), settings_collection=collection)
                paths = {e["path"] for e in entries if e["root"] == "library"}
                with dest_db:
                    for row in dest_db.execute("SELECT actor,name,state FROM export_checkpoints"):
                        checkpoint = {p: d for p, d in json.loads(row["state"]).items() if p in paths}
                        dest_db.execute("UPDATE export_checkpoints SET state=? WHERE actor=? AND collection=? AND name=?",
                                        (json.dumps(checkpoint), row["actor"], destination, row["name"]))
                announce("Copying and verifying registered library and private queue files")
                manifest = {"files": entries, "stage_directories": dirs}
                copy = Library(target, dest_db)
                from .staging import overflow_policy_path
                settings_paths = {("state", setting(source.state, collection).name): setting(target.state, destination).name
                                  for setting in (rule_path, overflow_policy_path)}
                _copy_files(_roots(library), _roots(copy), manifest, destination_paths=settings_paths)
                # Include settings and independently registered semantic notes
                # in the same ownership and exact-byte checks used by transfer.
                copied = sorted(({**entry, "path": settings_paths.get((entry["root"], entry["path"]), entry["path"])}
                                 for entry in entries), key=lambda entry: (entry["root"], entry["path"]))
                if _owned_files(dest_db, destination, _roots(copy)) != (copied, dirs):
                    raise IntegrityError("split file inventory differs from the source selection")
                if vault_folder is not None and vault_folder != folder_key:
                    from .split_storage import relocate
                    announce("Relocating the copied vault folder and its managed links")
                    relocate(copy, destination, folder_key, vault_folder, copied)
                    folder_key = vault_folder
                    copied, dirs = _owned_files(dest_db, destination, _roots(copy))
                announce("Rebuilding search and verifying the standalone collection")
                result = Catalog(copy).rebuild(target_actor, destination)
                if result["issues"]:
                    raise IntegrityError("split catalog verification failed")
                if author_views.inventory(library, collection) is not None:
                    author_views.refresh(copy, destination, enable=True)
                _verify_files(_roots(copy), copied, dirs)
                blockers = _check_quiescent(dest_db, destination) + _blockers(copy, destination)
                if blockers:
                    raise IntegrityError("split is not ready for offline transfer: " + "; ".join(blockers))
                with dest_db:
                    dest_db.execute("INSERT INTO installation VALUES (1,?,?,1)",
                                    (target.id, str(output / "library")))
                _check_registry(dest_db)
                dest_db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                report["staging_items"] = dest_db.execute("SELECT count(*) FROM stage_candidates").fetchone()[0]
                report["audit_records"] = dest_db.execute("SELECT count(*) FROM admission_audit").fetchone()[0]
            fsync_dir(staged)
            try:
                output.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise _split_destination_conflict(output) from exc
            try:
                os.rename(staged, output)
            except BaseException:
                output.rmdir()
                raise
            fsync_dir(output.parent)
    report.pop("legacy_authors")
    return {**report, "collection": destination, "storage_key": folder_key, "status": "ready", "installation_id": target.id,
            "source_installation_id": source.id, "state": str(output / "state"),
            "library": str(output / "library"), "manual_paths_left_in_archive": unavailable}
