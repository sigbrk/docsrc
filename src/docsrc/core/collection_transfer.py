"""Offline, owner-operated, same-schema collection transfer.

A bundle is not a running installation. It contains only an explicit
relational closure and manifest-owned files. The source is durably frozen
before export, and an imported installation is fenced until the owner
commits the handoff on the source. No host credentials travel with data.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
from typing import Iterator
from uuid import uuid4

from .catalog import Catalog
from .collections import local_collection_actor, storage_key, storage_keys, validate_collection_id
from .commands import Conflict, CoreError, IntegrityError
from .deletion import _blockers, _stage_entries
from .filesystem import checked_dir, fsync_dir, managed_path, read_regular, verify, write_new
from .installation import (
    Installation, connect, ensure_separate, marker_bytes, normalized_root, open_read_snapshot, prevent_nested_libraries,
)
from .library import Library
from .models import fingerprint
from .schema import SCHEMA, SCHEMA_VERSION

FORMAT = "DocsrcCollectionTransfer/v1"
MAX_MANIFEST = 64 * 1024**2
HEX_ID = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")

# Explicit ownership rules, including children whose scope is indirect.
# Every new authoritative table must be classified before export can run.
DIRECT = (
    "collection_names", "collection_storage", "collection_lineage", "documents", "document_aliases", "path_tag_vocabulary",
    "export_checkpoints", "requests", "acquisition_requests",
    "acquisition_groups", "observations", "observation_artifacts",
    "document_references", "staging_limits", "stage_payloads", "stage_candidates", "stage_requests", "capture_seen",
    "review_requests", "stage_rejected_examples", "lifecycle_events", "suppressed_identities",
    "suppressed_acquisitions", "revoked_requests", "deletion_operations",
    "capture_requests", "capture_archive_forwards", "library_bookmarks", "connector_instances", "sources", "source_modifications", "source_endpoints", "endpoint_profiles", "source_library_bylines", "delivery_events",
    "consumer_subscriptions", "consumer_source_opt_out", "consumer_deliveries",
    "semantic_taxonomies", "semantic_topics", "semantic_jobs", "semantic_job_items",
    "semantic_taxonomy_proposals", "semantic_schedules", "semantic_dossier_runs",
    "semantic_classifications", "semantic_topic_assignments", "semantic_sections", "semantic_section_topics",
    "semantic_note_projections", "semantic_note_intents",
    "semantic_review_settings", "semantic_provisional_topics",
    "semantic_review_documents", "semantic_pending_assignments", "semantic_reindex_results",
    "admission_settings", "admission_runs", "admission_decisions", "admission_audit", "admission_delivery_blocks",
    "inbox_classification_runs", "inbox_classification_items",
    "delivery_ext_assessments", "delivery_ext_offers", "delivery_ext_archived",
    "delivery_ext_transients", "delivery_ext_retention", "delivery_ext_reviews", "delivery_ext_intakes",
    "delivery_waiting", "delivery_waiting_limits", "delivery_waiting_staged",
)
SCOPE = {
    "collections": "id=?",
    **{name: "collection=?" for name in DIRECT},
    "versions": "document_id IN (SELECT id FROM documents WHERE collection=?)",
    "artifacts": """version_id IN (SELECT v.id FROM versions v
        JOIN documents s ON s.id=v.document_id WHERE s.collection=?)""",
    "tweet_match_index": "document_id IN (SELECT id FROM documents WHERE collection=?)",
    "deletion_files": "operation_id IN (SELECT id FROM deletion_operations WHERE collection=?)",
    **{name: "instance_id IN (SELECT id FROM connector_instances WHERE collection=?)"
       for name in ("connector_runtime", "connector_items", "connector_batches", "connector_archives")},
    "save_intents": "id IN (SELECT operation_id FROM requests WHERE collection=?)",
    "replacement_cleanup": "operation_id IN (SELECT operation_id FROM requests WHERE collection=?)",
}
EXCLUDED = {
    "installation", "service_credentials", "collection_transfers", "consumer_credentials",
    "archive_provider_quota",
    "library_catalog", "library_authors", "library_tags", "library_keywords", "semantic_summary_keywords",
}


def _json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _state(db: sqlite3.Connection, collection: str):
    return db.execute("SELECT * FROM collection_transfers WHERE collection=?",
                      (collection,)).fetchone()


def _check_tables(db: sqlite3.Connection) -> None:
    tables = {r[1] for r in db.execute("PRAGMA table_list")
              if r[0] == "main" and r[2] in ("table", "virtual") and not r[1].startswith("sqlite_")}
    if tables != set(SCOPE) | EXCLUDED:
        raise IntegrityError("registry has unclassified transfer tables")


def _rows(db: sqlite3.Connection, table: str, collection: str):
    # Names are fixed by SCOPE. Primary keys give stable ordering independent
    # of rowid, insertion order and host. All stored values are JSON scalars.
    keys = sorted((r[5], r[1]) for r in db.execute(f"PRAGMA table_info({table})") if r[5])
    order = ",".join('"' + name.replace('"', '""') + '"' for _, name in keys)
    if not order:
        raise IntegrityError("transfer table is missing a stable key")
    return db.execute(f"SELECT * FROM {table} WHERE {SCOPE[table]} ORDER BY {order}", (collection,))


def _row_manifest(db: sqlite3.Connection, collection: str) -> dict:
    _check_tables(db)
    result = {}
    for table in sorted(SCOPE):
        digest = hashlib.sha256()
        count = 0
        for row in _rows(db, table, collection):
            digest.update(_json(dict(row)) + b"\n")
            count += 1
        result[table] = {"count": count, "sha256": digest.hexdigest()}
    if result["collections"]["count"] != 1:
        raise CoreError("unknown collection")
    return result


def _check_quiescent(db: sqlite3.Connection, collection: str, *, require_paused: bool = True,
                     copy_subscriptions: bool = True, check_connector_leases: bool = True) -> list[str]:
    # Additional blockers beyond the existing lifecycle checks.
    checks = [
        ("""SELECT 1 FROM connector_batches b JOIN connector_instances i ON i.id=b.instance_id
            WHERE i.collection=?""", "settle the unfinished connector batch before copying this collection"),
        ("SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",
         "settle running semantic batch before transfer"),
        ("SELECT 1 FROM delivery_ext_reviews WHERE collection=? AND completed_at IS NULL",
         "unfinished independent review approval"),
        ("SELECT 1 FROM delivery_ext_transients WHERE collection=? AND state IN ('writing','cleanup')",
         "unfinished transient payload operation"),
        ("SELECT 1 FROM admission_runs WHERE collection=? AND state='running'",
         "settle interrupted admission classifier batch before transfer"),
        ("SELECT 1 FROM review_requests WHERE collection=? AND status='pending'",
         "unfinished review request"),
        ("SELECT 1 FROM documents WHERE collection=? AND visibility='deleting'",
         "unfinished source deletion"),
    ]
    if copy_subscriptions:
        checks.insert(0, ("SELECT 1 FROM consumer_deliveries WHERE collection=? AND state='leased'",
                          "clear consumer leases before transfer"))
    if check_connector_leases:
        checks.insert(0, ("""SELECT 1 FROM connector_runtime r JOIN connector_instances i ON i.id=r.instance_id
                              WHERE i.collection=? AND r.lease_until IS NOT NULL""",
                          "connector lease must be cleared"))
    if require_paused:
        checks[:0] = [
            ("SELECT 1 FROM connector_instances WHERE collection=? AND enabled=1",
             "pause all collection connectors before transfer"),
            ("SELECT 1 FROM consumer_subscriptions WHERE collection=? AND state='active'",
             "pause all consumer subscriptions before transfer"),
            ("SELECT 1 FROM semantic_schedules WHERE collection=? AND enabled=1",
             "pause automatic semantic indexing before transfer"),
        ]
    return [message for sql, message in checks if db.execute(sql, (collection,)).fetchone()]


def _owned_files(db: sqlite3.Connection, collection: str, roots: dict[str, Path] | None = None, *,
                 settings_collection: str | None = None) -> tuple[list[dict], list[str]]:
    """Registry-owned files, plus collection settings when actual roots exist.

    Offline checkpoint registry verification can reconstruct the database
    ownership without private files; their separate manifest is verified
    against the operator's private backup before restoration.
    """
    entries: dict[tuple[str, str], dict] = {}
    stage_dirs: list[str] = []
    key = storage_key(db, collection)

    def add(root: str, path: str, sha256: str, size: int) -> None:
        parts = PurePosixPath(path).parts
        if (not parts or PurePosixPath(path).is_absolute() or
                PurePosixPath(path).as_posix() != path or "\\" in path or
                any(p in {".", ".."} for p in parts) or
                not DIGEST.fullmatch(sha256) or type(size) is not int or size < 0):
            raise IntegrityError("invalid transfer file manifest")
        if root == "library" and not (parts[0] == key or
                parts[:3] == (".docsrc", "assets", key)):
            raise IntegrityError("artifact path crosses collection boundary")
        entry = {"root": root, "path": path, "sha256": sha256, "size": size}
        location = (root, path)
        if location in entries and entries[location] != entry:
            raise IntegrityError("conflicting transfer artifact ownership")
        entries[location] = entry

    for table in ("artifacts", "observation_artifacts"):
        for row in _rows(db, table, collection):
            add("library", row["path"], row["sha256"], row["size"])
    for row in _rows(db, "semantic_note_projections", collection):
        visible = PurePosixPath(row["path"])
        accepted = db.execute("""SELECT a.path FROM documents s JOIN artifacts a ON a.version_id=s.current_version_id
            WHERE s.collection=? AND s.id=? AND s.visibility='active'
            AND a.version_id=? AND a.role='markdown' AND a.name='document.md'""",
            (collection,row["document_id"],row["version_id"])).fetchone()
        if (("library",row["path"]) in entries or not visible.parts or visible.parts[0]!=key
                or visible.name.startswith(".") or visible.suffix.lower()!=".md" or accepted is None
                or accepted["path"]!=visible.with_name(".version-"+row["version_id"]+".md").as_posix()):
            raise IntegrityError("invalid semantic projection ownership in collection")
        add("library",row["path"],row["sha256"],row["size"])
    # Refuse a corrupt registry claiming another collection's file even if
    # the selected collection's path prefix looks correct.
    for row in db.execute("""SELECT a.path FROM artifacts a JOIN versions v ON v.id=a.version_id
        JOIN documents s ON s.id=v.document_id WHERE s.collection<>?
        UNION ALL SELECT path FROM observation_artifacts WHERE collection<>?
        UNION ALL SELECT path FROM semantic_note_projections WHERE collection<>?""",
        (collection, collection, collection)):
        if ("library", row["path"]) in entries:
            raise IntegrityError("cross-collection artifact ownership")

    for row in _rows(db, "stage_payloads", collection):
        if row["status"] != "owned" or not HEX_ID.fullmatch(row["id"]):
            raise IntegrityError("unsettled or invalid staged payload")
        plan=json.loads(row["plan"])
        owner = db.execute("""SELECT 1 FROM stage_candidates WHERE collection=? AND id=?
            AND (input_payload=? OR prepared_payload=? OR (? AND state IN ('inbox','filtered')))""",
            (collection,row["candidate_id"],row["id"],row["id"],plan["kind"]=="preview_image")).fetchone()
        if owner is None:
            raise IntegrityError("staged payload has no authorized owner")
        blobs = _stage_entries(plan)
        if sum(blobs.values()) != row["byte_size"]:
            raise IntegrityError("staged payload size mismatch")
        directory = "staging/" + row["id"]
        stage_dirs.append(directory)
        for digest, size in blobs.items():
            add("state", directory + "/" + digest, digest, size)
    for row in _rows(db,"delivery_ext_transients",collection):
        if row["state"]=="purged":
            continue
        if row["state"]!="owned" or not HEX_ID.fullmatch(row["version_id"]):
            raise IntegrityError("unsettled transient payload")
        blobs=_stage_entries(json.loads(row["plan"]))
        if sum(blobs.values())!=row["byte_size"]:
            raise IntegrityError("transient payload size mismatch")
        directory="transient/"+row["version_id"]
        stage_dirs.append(directory)
        for digest,size in blobs.items():
            add("state",directory+"/"+digest,digest,size)
    if roots is not None:
        # Explicit collection settings are authoritative portable state.
        from .staging import overflow_policy, overflow_policy_path
        from .author_aliases import load_rules, rule_path, LIMIT as AUTHOR_RULE_LIMIT
        settings_id = settings_collection if settings_collection is not None else collection
        policy=overflow_policy_path(roots["state"],settings_id)
        if os.path.lexists(policy):
            overflow_policy(roots["state"],settings_id)
            data=read_regular(policy,1024)
            add("state",policy.name,hashlib.sha256(data).hexdigest(),len(data))
        rules=rule_path(roots["state"],settings_id)
        if os.path.lexists(rules):
            load_rules(roots["state"],settings_id)
            data=read_regular(rules,AUTHOR_RULE_LIMIT)
            add("state",rules.name,hashlib.sha256(data).hexdigest(),len(data))
    return [entries[key] for key in sorted(entries)], sorted(stage_dirs)


def _file(root: Path, path: str, *, create: bool = False) -> Path:
    return managed_path(root, path, create_parents=create)


def _verify_files(roots: dict[str, Path], files: list[dict], dirs: list[str]) -> None:
    for directory in dirs:
        checked_dir(_file(roots["state"], directory))
    for entry in files:
        verify(_file(roots[entry["root"]], entry["path"]), entry["sha256"], entry["size"])


def _snapshot(db: sqlite3.Connection, collection: str, roots: dict[str, Path]) -> dict:
    tables = _row_manifest(db, collection)
    files, dirs = _owned_files(db, collection, roots)
    _verify_files(roots, files, dirs)
    value = {"collection": collection, "schema_version": SCHEMA_VERSION,
             "tables": tables, "files": files, "stage_directories": dirs}
    return {**value, "snapshot_digest": fingerprint(value)}


def _roots(library: Library) -> dict[str, Path]:
    return {"library": library.installation.library, "state": library.installation.state}


def plan_transfer(library: Library, collection: str) -> dict:
    validate_collection_id(collection)
    if not library.db.execute("SELECT 1 FROM collections WHERE id=?", (collection,)).fetchone():
        raise CoreError("unknown collection")
    state = _state(library.db, collection)
    blockers = _blockers(library, collection) + _check_quiescent(library.db, collection)
    if state is not None and state["state"] != "frozen":
        blockers.append("collection already retired or awaiting activation")
    result = {"collection": collection, "state": state["state"] if state else "active",
              "can_export": not blockers, "blockers": blockers}
    if not blockers:
        snapshot = _snapshot(library.db, collection, _roots(library))
        result.update(snapshot_digest=snapshot["snapshot_digest"],
                      files=len(snapshot["files"]), bytes=sum(e["size"] for e in snapshot["files"]),
                      tables={k: v["count"] for k, v in snapshot["tables"].items()})
    return result


def _copy_rows(source: sqlite3.Connection, target: sqlite3.Connection, collection: str) -> None:
    _check_tables(source)
    _check_tables(target)
    with target:
        target.execute("PRAGMA defer_foreign_keys=ON")
        for table in SCOPE:
            # Preserve relative endpoint creation order for automatic source naming.
            rows = (source.execute("SELECT * FROM source_endpoints WHERE collection=? ORDER BY rowid", (collection,))
                    if table == "source_endpoints" else _rows(source, table, collection))
            for row in rows:
                target.execute(f"INSERT INTO {table} VALUES (" + ",".join("?" for _ in row) + ")",
                               tuple(row))
        if target.execute("PRAGMA foreign_key_check").fetchone():
            raise IntegrityError("transfer registry has missing or cross-collection references")


def _check_registry(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        raise CoreError("unsupported collection bundle schema")
    _check_tables(db)
    storage_keys(db)
    if [r[0] for r in db.execute("PRAGMA integrity_check")] != ["ok"]:
        raise IntegrityError("transfer registry integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise IntegrityError("transfer registry has invalid foreign keys")


def _registry_digest(path: Path) -> dict:
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        before = os.fstat(file.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise IntegrityError("bundle registry is not a regular file")
        size = 0
        while block := file.read(1024**2):
            digest.update(block)
            size += len(block)
        after = os.fstat(file.fileno())
        if size != before.st_size or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise IntegrityError("bundle registry changed during verification")
    return {"sha256": digest.hexdigest(), "size": size}


def _copy_files(source: dict[str, Path], target: dict[str, Path], snapshot: dict, *,
                destination_paths: dict[tuple[str, str], str] | None = None) -> None:
    paths = destination_paths or {}
    for root in target.values():
        checked_dir(root)
    for directory in snapshot["stage_directories"]:
        checked_dir(_file(target["state"], directory, create=True), create=True)
    for entry in snapshot["files"]:
        data = verify(_file(source[entry["root"]], entry["path"]), entry["sha256"], entry["size"])
        relative = paths.get((entry["root"], entry["path"]), entry["path"])
        path = _file(target[entry["root"]], relative, create=True)
        write_new(path, data)
        verify(path, entry["sha256"], entry["size"])


def _new_bundle_registry(path: Path, source: sqlite3.Connection, collection: str) -> None:
    # A freshly created SQLite database: no deleted pages, old WAL or
    # unselected rows from the live installation ever enter the bundle.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as target:
        target.row_factory = sqlite3.Row
        target.execute("PRAGMA foreign_keys=ON")
        target.execute("PRAGMA synchronous=FULL")
        target.executescript(SCHEMA)
        target.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        target.commit()
        _copy_rows(source, target, collection)
        # Classification triggers build summary FTS on insertion. Like the
        # ordinary catalog, this is a disposable projection, not bundle data.
        with target:
            target.execute("DELETE FROM semantic_summary_keywords")
        _check_registry(target)
    fsync_dir(path.parent)


def export_transfer(library: Library, collection: str, bundle: Path, confirmed: str) -> dict:
    bundle = normalized_root(bundle)
    for root in _roots(library).values():
        ensure_separate(root, bundle)
    if os.path.lexists(bundle):
        raise Conflict("choose a new, nonexistent bundle directory")
    checked_dir(bundle.parent)
    plan = plan_transfer(library, collection)
    if not plan["can_export"] or plan.get("snapshot_digest") != confirmed:
        raise Conflict("transfer plan is stale or blocked; inspect a fresh plan")
    db = library.db
    state = _state(db, collection)
    if state is None:
        secret = secrets.token_hex(32)
        from docsrc.connectors import archive
        now=datetime.now(timezone.utc)
        old_limit=archive.quota_view(db,"twitter",now)["archive_limit"]
        with db:
            db.execute("INSERT INTO collection_transfers VALUES (?,?,'frozen',?,NULL,?,?,?)",
                       (collection, uuid4().hex, library.installation.id, confirmed,
                        hashlib.sha256(secret.encode("ascii")).hexdigest(), secret))
            archive.pacing_changed(db,"twitter",old_limit,now)
        state = _state(db, collection)
    elif state["snapshot_digest"] != confirmed:
        raise Conflict("frozen snapshot changed; abort or restore exact bytes")
    # Once frozen, a failed export remains frozen. Retry into a new
    # directory, or explicitly abort before cutover.
    snapshot = _snapshot(db, collection, _roots(library))
    if snapshot["snapshot_digest"] != confirmed:
        raise IntegrityError("collection changed after freeze")
    bundle.mkdir(mode=0o700)
    fsync_dir(bundle.parent)
    roots = {"library": bundle / "library", "state": bundle / "state"}
    for root in roots.values():
        checked_dir(root, create=True)
    registry = bundle / "registry.sqlite3"
    _new_bundle_registry(registry, db, collection)
    _copy_files(_roots(library), roots, snapshot)
    if _snapshot(db, collection, _roots(library)) != snapshot:
        raise IntegrityError("collection changed during export")
    manifest = {"format": FORMAT, "transfer_id": state["transfer_id"],
                "source_installation": state["source_installation"],
                "commitment": state["commitment"], "registry": _registry_digest(registry),
                **snapshot}
    encoded = _json(manifest)
    if len(encoded) > MAX_MANIFEST:
        raise CoreError("transfer manifest exceeds limit")
    write_new(bundle / "manifest.json", encoded)
    # Verify the exact published bundle before reporting completion.
    with _open_bundle(bundle) as (_, checked):
        if checked != manifest:
            raise IntegrityError("published bundle differs from its manifest")
    return {"status": "frozen", "transfer_id": state["transfer_id"],
            "snapshot_digest": confirmed, "bundle": str(bundle)}


@contextmanager
def _open_bundle(bundle: Path) -> Iterator[tuple[sqlite3.Connection, dict]]:
    checked_dir(bundle)
    manifest = json.loads(read_regular(bundle / "manifest.json", MAX_MANIFEST))
    fields = {"format", "transfer_id", "source_installation", "commitment", "registry",
              "collection", "schema_version", "tables", "files", "stage_directories", "snapshot_digest"}
    if (not isinstance(manifest, dict) or set(manifest) != fields or manifest.get("format") != FORMAT or
            manifest.get("schema_version") != SCHEMA_VERSION or
            not all(isinstance(manifest.get(k), str) for k in
                    ("collection", "transfer_id", "source_installation", "commitment", "snapshot_digest"))):
        raise CoreError("invalid or incompatible collection bundle")
    collection = validate_collection_id(manifest["collection"])
    if not HEX_ID.fullmatch(manifest["transfer_id"]) or not HEX_ID.fullmatch(manifest["source_installation"]) or not DIGEST.fullmatch(manifest["commitment"]) or not DIGEST.fullmatch(manifest["snapshot_digest"]):
        raise IntegrityError("invalid collection transfer identity")
    registry = bundle / "registry.sqlite3"
    if _registry_digest(registry) != manifest["registry"]:
        raise IntegrityError("collection bundle registry digest mismatch")
    # Immutable, read-only connection: no journal replay or source mutation.
    with closing(sqlite3.connect(registry.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        _check_registry(db)
        # Compare actual table/trigger/index definitions to the known schema.
        # Never execute schema or SQL supplied by a bundle during import.
        with closing(sqlite3.connect(":memory:")) as expected:
            expected.executescript(SCHEMA)
            sql = "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
            if [tuple(r) for r in db.execute(sql)] != [tuple(r) for r in expected.execute(sql)]:
                raise IntegrityError("collection bundle schema differs from current schema")
        for table in EXCLUDED:
            if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise IntegrityError("bundle contains excluded installation or derived state")
        roots = {"library": bundle / "library", "state": bundle / "state"}
        for root in roots.values():
            checked_dir(root)
        snapshot = _snapshot(db, collection, roots)
        if any(manifest.get(k) != v for k, v in snapshot.items()):
            raise IntegrityError("collection bundle snapshot mismatch")
        for table in SCOPE:
            if db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] != snapshot["tables"][table]["count"]:
                raise IntegrityError("bundle contains extra or missing rows")
        # Validate quiescence independent of the manifest. A bundle has no
        # outstanding filesystem operations, enabled collectors or leases.
        fake = Library(Installation(manifest["source_installation"], roots["state"], roots["library"]), db)
        if _blockers(fake, collection) or _check_quiescent(db, collection):
            raise IntegrityError("bundle contains unsettled work")
        if _registry_digest(registry) != manifest["registry"]:
            raise IntegrityError("bundle registry changed")
        yield db, manifest


def _handoff(manifest: dict, target_id: str) -> dict:
    return {k: manifest[k] for k in ("collection", "transfer_id", "source_installation", "snapshot_digest", "commitment")} | {
        "target_installation": target_id}


def _import_result(target: Path, handoff: dict) -> dict:
    return {"status": "incoming", "state": str(target / "state"), "library": str(target / "library"),
            "handoff": handoff}


def import_transfer(bundle: Path, target: Path) -> dict:
    bundle, target = normalized_root(bundle), normalized_root(target)
    ensure_separate(bundle, target)
    existing = os.path.lexists(target)
    if existing and not (target / "state" / "registry.sqlite3").is_file():
        raise Conflict("collection import requires a nonexistent target root")
    checked_dir(target.parent)
    for parent in target.parents:
        if os.path.lexists(parent / ".docsrc/installation.json") or os.path.lexists(parent / "registry.sqlite3"):
            raise Conflict("target cannot be inside an existing installation or managed library")
    with _open_bundle(bundle) as (source, manifest):
        collection = manifest["collection"]
        if existing:
            # Recover the exact handoff if publication succeeded but its receipt was lost.
            with open_read_snapshot(target / "state") as (installation, db):
                row = _state(db, collection)
                if installation.library != target / "library" or row is None or row["state"] != "incoming":
                    raise Conflict("target already exists and is not an incoming copy of this transfer")
                handoff = _handoff(manifest, installation.id)
                _matching_handoff(row, handoff)
                roots = {"state": installation.state, "library": installation.library}
                if _snapshot(db, collection, roots)["snapshot_digest"] != manifest["snapshot_digest"]:
                    raise IntegrityError("imported snapshot changed; cannot recover the handoff")
                return _import_result(target, handoff)
        id = uuid4().hex
        # Build an isolated tree, then publish the complete installation
        # with one rename. Until publication it cannot be used as a service.
        temporary = Path(tempfile.mkdtemp(prefix=".docsrc-import-", dir=target.parent))
        try:
            state, library = temporary / "state", temporary / "library"
            for root in (state, library):
                checked_dir(root, create=True)
            for directory in (state / "work", state / "staging", library / ".docsrc", library / storage_key(source, collection)):
                checked_dir(directory, create=True)
            prevent_nested_libraries(library)
            installation = Installation(id, state, library)
            write_new(installation.marker, marker_bytes(id))
            with closing(connect(state, create=True)) as db:
                _copy_rows(source, db, collection)
                _copy_files({"library": bundle / "library", "state": bundle / "state"},
                            {"library": library, "state": state}, manifest)
                if _snapshot(db, collection, {"library": library, "state": state})["snapshot_digest"] != manifest["snapshot_digest"]:
                    raise IntegrityError("restored collection differs from bundle")
                lib = Library(installation, db)
                result = Catalog(lib).rebuild(local_collection_actor(db, collection), collection)
                if result["issues"]:
                    raise IntegrityError("restored catalog verification failed")
                with db:
                    db.execute("INSERT INTO installation VALUES (1,?,?,1)", (id, str(target / "library")))
                    db.execute("INSERT INTO collection_transfers VALUES (?,?,'incoming',?,?,?,?,NULL)",
                               (collection, manifest["transfer_id"], manifest["source_installation"],
                                id, manifest["snapshot_digest"], manifest["commitment"]))
                _check_registry(db)
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if os.path.lexists(target):
                raise Conflict("target root appeared during import")
            os.rename(temporary, target)
            fsync_dir(target.parent)
        finally:
            # Only this invocation's private temporary tree is owned here.
            if temporary.exists():
                shutil.rmtree(temporary)
                fsync_dir(temporary.parent)
    return _import_result(target, _handoff(manifest, id))


def _matching_handoff(row, handoff: dict) -> None:
    if not isinstance(handoff, dict) or not isinstance(handoff.get("target_installation"), str):
        raise Conflict("invalid handoff")
    expected = _handoff(dict(row), handoff["target_installation"])
    if (handoff != expected or not HEX_ID.fullmatch(expected["target_installation"]) or
            expected["target_installation"] == row["source_installation"] or
            (row["target_installation"] is not None and row["target_installation"] != expected["target_installation"])):
        raise Conflict("handoff does not match this collection transfer")


def commit_transfer(library: Library, collection: str, handoff: dict) -> dict:
    db = library.db
    row = _state(db, collection)
    if row is None or row["state"] not in ("frozen", "retired"):
        raise Conflict("no source transfer to commit")
    _matching_handoff(row, handoff)
    if row["source_installation"] != library.installation.id or row["secret"] is None:
        raise IntegrityError("transfer source authority mismatch")
    if row["state"] == "frozen":
        if _snapshot(db, collection, _roots(library))["snapshot_digest"] != row["snapshot_digest"]:
            raise Conflict("source snapshot changed; cannot retire")
        with db:
            db.execute("UPDATE collection_transfers SET state='retired',target_installation=? WHERE collection=?",
                       (handoff["target_installation"], collection))
    # The receipt is returned only after durable retirement; repeat the
    # exact request after a lost reply. A different target is rejected.
    return {**handoff, "secret": row["secret"]}


def activate_transfer(library: Library, collection: str, approval: dict) -> dict:
    db = library.db
    row = _state(db, collection)
    handoff = {k: v for k, v in approval.items() if k != "secret"}
    if row is None:
        prior = db.execute("SELECT * FROM collection_lineage WHERE collection=? AND transfer_id=?",
                           (collection, handoff.get("transfer_id"))).fetchone()
        if prior and all(handoff.get(k) == prior[k] for k in
                         ("collection", "transfer_id", "source_installation", "target_installation", "snapshot_digest")):
            return {"status": "active", "transfer_id": prior["transfer_id"]}
        raise Conflict("no incoming transfer to activate")
    if row["state"] != "incoming":
        raise Conflict("only an imported collection can activate")
    _matching_handoff(row, handoff)
    secret = approval.get("secret")
    if (library.installation.id != row["target_installation"] or not isinstance(secret, str) or
            not DIGEST.fullmatch(secret) or not secrets.compare_digest(
                hashlib.sha256(secret.encode("ascii")).hexdigest(), row["commitment"])):
        raise Conflict("source cutover authorization is missing or invalid")
    if _snapshot(db, collection, _roots(library))["snapshot_digest"] != row["snapshot_digest"]:
        raise Conflict("imported snapshot changed; cannot activate")
    from docsrc.connectors import archive
    now=datetime.now(timezone.utc)
    old_limit=archive.quota_view(db,"twitter",now)["archive_limit"]
    with db:
        db.execute("INSERT INTO collection_lineage VALUES (?,?,?,?,?)",
                   (collection, row["transfer_id"], row["source_installation"], row["target_installation"], row["snapshot_digest"]))
        db.execute("DELETE FROM collection_transfers WHERE collection=?", (collection,))
        archive.pacing_changed(db,"twitter",old_limit,now)
        for provider in archive.PROVIDERS:
            archive.wake_waiters(db,provider,now)
    return {"status": "active", "transfer_id": row["transfer_id"]}


def abort_transfer(library: Library, collection: str, transfer_id: str) -> dict:
    db = library.db
    row = _state(db, collection)
    if row is None or row["state"] != "frozen" or row["transfer_id"] != transfer_id:
        raise Conflict("only the matching uncommitted source transfer can be aborted")
    from docsrc.connectors import archive
    now=datetime.now(timezone.utc)
    old_limit=archive.quota_view(db,"twitter",now)["archive_limit"]
    with db:
        db.execute("DELETE FROM collection_transfers WHERE collection=?", (collection,))
        archive.pacing_changed(db,"twitter",old_limit,now)
        for provider in archive.PROVIDERS:
            archive.wake_waiters(db,provider,now)
    return {"status": "active", "aborted_transfer": transfer_id}
