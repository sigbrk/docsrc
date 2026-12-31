"""Explicit offline upgrade of supported historical registries (no corpus writes)."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile

from .commands import Conflict, CoreError, IntegrityError, WriterActive
from .filesystem import fsync_dir
from .installation import Installation, normalized_root, require_migration_ready, writer_lock
from .schema import SCHEMA, SCHEMA_VERSION, SOURCE_RESEARCH_PRIORITY_COLUMN

SOURCE_VERSIONS = (13, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43)
TARGET_VERSION = 44
SOURCE_TIME_OBJECTS = ("source_modifications", "source_revision_time")
INBOX_HISTORY_OBJECTS = ("inbox_classification_runs", "inbox_classification_items", "inbox_classification_outcomes")
CANDIDATE_INDEXES = ("stage_requests_candidate", "review_requests_candidate", "delivery_ext_intakes_candidate")
CAPTURE_LOOKUP_INDEXES = {"versions_capture_url", "delivery_assessments_capture_url"}
BOOKMARK_OBJECTS = {"library_bookmarks", "library_bookmarks_recent", "consumer_deliveries_event_state"}
CAPTURE_FORWARD_LINKS_V32 = """CREATE TABLE capture_forwards (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL,
    capture_id TEXT NOT NULL,
    event_id TEXT,
    coverage TEXT,
    PRIMARY KEY (actor,collection,capture_id),
    FOREIGN KEY (actor,collection,capture_id) REFERENCES capture_requests(actor,collection,capture_id) ON DELETE CASCADE,
    FOREIGN KEY (collection,event_id) REFERENCES delivery_events(collection,id),
    CHECK ((event_id IS NULL)=(coverage IS NULL))
)"""
ARCHIVE_OBJECTS = {"connector_archives", "connector_archives_due", "archive_provider_quota"}
REINDEX_OBJECTS = ("semantic_reindex_results", "semantic_one_pending_reindex",
                   "semantic_reindex_review_removed", "semantic_reindex_job_failed")

# Only the explicit offline upgrade knows the pre-v24 registry names.
# Do not change persisted contract keys, document IDs, or content hashes.
DOCUMENT_NAMES = {"sources": "documents", "aliases": "document_aliases",
    "source_id": "document_id", "deleted_source_id": "deleted_document_id",
    "source_count": "document_count",
    "semantic_source_changed": "semantic_document_changed",
    "semantic_jobs_by_source": "semantic_jobs_by_document",
    "semantic_sections_source": "semantic_sections_document",
    "delivery_events_source": "delivery_events_document",
    "delivery_ext_transient_sources": "delivery_ext_transient_documents"}
RENAMED_TABLES = {"sources": "documents", "aliases": "document_aliases"}
SUMMARY_FTS = "semantic_summary_keywords"


def _v23_sql(sql: str) -> str:
    # The semantic_topics.aliases column is NOT a document alias table.
    reverse = {v:k for k,v in DOCUMENT_NAMES.items()}
    return re.sub(r"\b("+"|".join(reverse)+r")\b", lambda m: reverse[m[0]], sql)


# Explicit upgrade paths, not a compatibility mode. v15 has mandatory
# semantic provenance on projections; v13 predates all semantic objects.
def _objects(db: sqlite3.Connection) -> dict[str, tuple[str, str, str]]:
    shadows = {row[1] for row in db.execute("PRAGMA table_list") if row[2] == "shadow"}
    return {
        name: (kind, table, sql)
        for kind, name, table, sql in db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY rowid"
        )
        if name not in shadows and not name.startswith("sqlite_")
    }


def _schemas() -> tuple[dict[int, dict], dict]:
    if SCHEMA_VERSION != TARGET_VERSION:
        raise CoreError("this registry migration must be reviewed for the new target schema")
    with closing(sqlite3.connect(":memory:")) as fresh:
        fresh.executescript(SCHEMA)
        target = _objects(fresh)
    # Reconstruct the exact previous subscription DDL solely for offline
    # upgrades. The ordinary runtime has one subscription table and contract.
    v43 = {name: obj for name, obj in target.items() if not name.startswith("document_references")}
    v42 = {name: obj for name, obj in v43.items() if name != "consumer_source_opt_out"}
    v41 = {name: obj for name, obj in v42.items() if name not in SOURCE_TIME_OBJECTS}
    v40 = {name: obj for name, obj in v41.items() if name not in INBOX_HISTORY_OBJECTS}
    v39 = {name: obj for name, obj in v40.items() if name not in CANDIDATE_INDEXES}
    v38 = {name: obj for name, obj in v39.items() if not name.startswith("capture_seen")}
    v37 = {name: obj for name, obj in v38.items() if name != "endpoint_profiles"}
    v36 = {name: obj for name, obj in v37.items() if name != "capture_archive_forwards"}
    v35 = {name: obj for name, obj in v36.items() if name != "source_library_bylines"}
    v34 = dict(v35)
    del v34["connector_ready_source"]
    kind,table,sql = v34["connector_batches"]
    v34["connector_batches"] = kind,table,sql.replace("instance_id TEXT NOT NULL","instance_id TEXT PRIMARY KEY").replace(
        "work_id TEXT NOT NULL PRIMARY KEY","work_id TEXT NOT NULL UNIQUE")
    v33 = dict(v34)
    kind, table, sql = target["sources"]
    v33["sources"] = kind, table, sql.replace(", "+SOURCE_RESEARCH_PRIORITY_COLUMN,"")
    v32 = {name: obj for name, obj in v33.items() if name not in CAPTURE_LOOKUP_INDEXES}
    kind, table, sql = v32["capture_requests"]
    v32["capture_requests"] = kind, table, sql.replace("'retain','stage','forward'","'retain','stage'").replace(
        "    delivery_event_id TEXT,\n    delivery_coverage TEXT,\n","").split(",\n    FOREIGN KEY (collection,delivery_event_id)")[0]+"\n)"
    v32["capture_forwards"] = "table", "capture_forwards", CAPTURE_FORWARD_LINKS_V32
    v31 = {name: obj for name, obj in v32.items() if name not in BOOKMARK_OBJECTS | {"capture_forwards"}}
    v30 = {name: obj for name, obj in v31.items() if not name.startswith("delivery_waiting")}
    v29 = {name: obj for name, obj in v30.items() if name != "collection_storage"}
    v28 = {name: obj for name, obj in v29.items() if name != "collection_names"}
    v27 = {name:obj for name,obj in v28.items() if name not in ARCHIVE_OBJECTS}
    v26 = dict(v27)
    kind,table,sql = v26["connector_items"]
    v26["connector_items"] = kind,table,sql.replace("    source_key TEXT,\n", "")
    v25 = dict(v26)
    kind,table,sql = v25["sources"]
    v25["sources"] = kind,table,sql.replace("    monitoring_reason TEXT NOT NULL DEFAULT '',\n", "")
    v24 = {name: obj for name, obj in v25.items()
           if name not in {"sources", "source_endpoints", "source_endpoint_owner"}}
    v23={_v23_sql(name): (kind,_v23_sql(table),_v23_sql(sql))
         for name,(kind,table,sql) in v24.items()}
    v22=dict(v23)
    kind,table,sql=v22["connector_items"]
    v22["connector_items"]=kind,table,sql.replace("    post_type TEXT CHECK (post_type IN ('post','reply')),\n","")
    v21 = {name:obj for name,obj in v22.items() if not name.startswith("admission_audit")}
    v20 = {name:obj for name,obj in v21.items() if not name.startswith("stage_rejected_")}
    v19 = dict(v20)
    kind,table,sql=v19["consumer_subscriptions"]
    sql=sql.replace("    revision INTEGER NOT NULL CHECK (revision > 0),",
        "    profile TEXT NOT NULL CHECK (profile='version-artifacts/v1'),\n    revision INTEGER NOT NULL CHECK (revision > 0),")
    sql=sql.replace("    filter TEXT NOT NULL CHECK (filter IN ('all_admitted','relevant','time_sensitive','archived')),\n"
        "    max_age_seconds INTEGER CHECK (max_age_seconds>0),\n    horizon_seconds TEXT,\n","")
    v19["consumer_subscriptions"]=kind,table,sql
    v19["delivery_ext_subscriptions"]=("table","delivery_ext_subscriptions","""CREATE TABLE delivery_ext_subscriptions (
    collection TEXT NOT NULL,
    subscription_id TEXT PRIMARY KEY,
    filter TEXT NOT NULL CHECK (filter IN ('all_admitted','relevant','time_sensitive','archived')),
    max_age_seconds INTEGER CHECK (max_age_seconds>0),
    horizon_seconds TEXT,
    FOREIGN KEY (collection,subscription_id) REFERENCES consumer_subscriptions(collection,id)
)""")
    v18 = {name: obj for name,obj in v19.items() if not name.startswith("delivery_ext_")}
    kind,table,sql=v18["connector_items"]
    v18["connector_items"]=kind,table,sql.replace(",'transient'","")
    v17 = {name: obj for name,obj in v18.items() if not name.startswith("admission_")}
    v16 = {name: obj for name,obj in v17.items() if name not in REINDEX_OBJECTS}
    kind, table, sql = v16["semantic_review_documents"]
    sql = sql.replace("FOREIGN KEY (collection,source_id) REFERENCES sources(collection,id) ON DELETE CASCADE",
                      "FOREIGN KEY (collection,source_id) REFERENCES semantic_classifications(collection,source_id) ON DELETE CASCADE")
    v16["semantic_review_documents"] = kind, table, sql
    kind, table, sql = v16["semantic_source_changed"]
    sql = sql.replace("    DELETE FROM semantic_review_documents WHERE collection=NEW.collection AND source_id=NEW.id;\n    DELETE FROM semantic_reindex_results WHERE collection=NEW.collection AND source_id=NEW.id AND NEW.visibility<>'active';\n", "")
    v16["semantic_source_changed"] = kind, table, sql
    v15 = dict(v16)
    kind, table, sql = v15["semantic_note_projections"]
    sql = sql.replace("taxonomy_revision INTEGER CHECK", "taxonomy_revision INTEGER NOT NULL CHECK")
    sql = sql.replace("job_id TEXT,", "job_id TEXT NOT NULL,")
    sql = sql.replace(",\n    CHECK ((taxonomy_revision IS NULL) = (job_id IS NULL))", "")
    v15["semantic_note_projections"] = kind, table, sql
    old = {name: obj for name, obj in v15.items() if not name.startswith("semantic_")}
    kind, table, sql = old["service_credentials"]
    sql = sql.replace("role IN ('owner','capture','reader')", "role IN ('owner','capture')")
    sql = sql.replace("role IN ('capture','reader') AND collection IS NOT NULL",
                      "role='capture' AND collection IS NOT NULL")
    old["service_credentials"] = kind, table, sql
    return {13: old, 15: v15, 16: v16, 17: v17, 18: v18, 19: v19, 20: v20, 21: v21, 22: v22, 23: v23, 24: v24, 25: v25, 26: v26, 27: v27, 28: v28, 29: v29, 30: v30, 31: v31, 32: v32, 33: v33, 34: v34, 35: v35, 36: v36, 37: v37, 38: v38, 39: v39, 40: v40, 41: v41, 42: v42, 43: v43}, target


def _check(db: sqlite3.Connection) -> None:
    if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
        raise IntegrityError("registry integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise IntegrityError("registry foreign key check failed")


def _tables(db: sqlite3.Connection) -> dict[str, tuple[int, int]]:
    # Hash physical tables, including FTS shadow data and implicit rowids.
    # Hashing only the visible FTS rows would miss index and rowid changes.
    return {
        name: (ncol, wr)
        for schema, name, kind, ncol, wr, _ in db.execute("PRAGMA table_list")
        if schema == "main" and kind in ("table", "shadow") and name != "sqlite_schema"
    }


def _data_digest(db: sqlite3.Connection, tables: dict[str, tuple[int, int]], *, renamed: bool = False) -> str:
    digest = hashlib.sha256()

    def add(value: object) -> None:
        digest.update(json.dumps(value, ensure_ascii=True, separators=(",", ":"),
                                 default=lambda blob: {"blob": blob.hex()}).encode("ascii"))
        digest.update(b"\n")

    for name, (ncol, without_rowid) in sorted(tables.items()):
        add(name)
        physical = RENAMED_TABLES.get(name,name) if renamed else name
        quoted = '"' + physical.replace('"', '""') + '"'
        if without_rowid:
            order = ",".join(str(i) for i in range(1, ncol + 1))
            query = f"SELECT * FROM {quoted} ORDER BY {order}"
        else:
            query = f"SELECT rowid,* FROM {quoted} ORDER BY rowid"
        for row in db.execute(query):
            add(tuple(row))
    return digest.hexdigest()


def _quiescent(db: sqlite3.Connection, version: int) -> None:
    checks = (
        ("requests WHERE operation_id IS NOT NULL", "unfinished save or cleanup"),
        ("save_intents", "unfinished save intent"),
        ("replacement_cleanup", "unfinished replacement cleanup"),
        ("acquisition_groups WHERE completed_at IS NULL", "unfinished acquisition group"),
        ("stage_payloads WHERE status<>'owned'", "unfinished private payload cleanup"),
        ("stage_candidates WHERE state IN ('promoting','promoted_cleanup','discarding') OR retrieval='acquiring'",
         "unfinished review action"),
        ("review_requests WHERE status='pending'", "unfinished review request"),
        ("deletion_operations WHERE status='pending'", "unfinished deletion"),
        ("connector_batches WHERE state<>'ready'" if version>=33 else "connector_batches", "unfinished connector batch"),
        ("collection_transfers WHERE state IN ('frozen','incoming')", "unfinished collection transfer"),
    )
    if version >= 15:
        checks += (
            ("semantic_note_intents", "unfinished note projection"),
            ("semantic_jobs WHERE state='running'", "unfinished semantic job"),
            ("semantic_schedules WHERE active_job_id IS NOT NULL", "unfinished semantic schedule job"),
        )
    if version >= 19:
        checks += (("delivery_ext_transients WHERE state IN ('writing','cleanup')", "unfinished transient payload operation"),)
        # Upgrades from v36 onward preserve existing tables. Review bindings, staged bytes
        # and delivery receipts remain valid for an authorized retry.
        if version < 36:
            checks += (("delivery_ext_reviews WHERE completed_at IS NULL", "unfinished independent review"),)
    if version >= 18:
        checks += (("admission_runs WHERE state='running'", "unfinished admission inference"),)
    for query, reason in checks:
        if db.execute("SELECT 1 FROM " + query + " LIMIT 1").fetchone():
            raise Conflict(f"{reason}; settle it with the v{version} tool before migration")


def _backup(state: Path, source: Path, tables: dict[str, tuple[int, int]], data_digest: str, version: int) -> Path:
    """Keep a full private SQLite backup, including committed WAL pages and grants."""
    folder = Path(tempfile.mkdtemp(prefix=f"registry-v{version}-backup-", dir=state))
    path = folder / "registry.sqlite3"
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        # The caller holds BEGIN IMMEDIATE and the installation writer lock.
        # Use a separate reader: backing up the write transaction can deadlock.
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
            with closing(sqlite3.connect(path)) as dest:
                reader.backup(dest)
                dest.execute("PRAGMA journal_mode=DELETE")
                _check(dest)
                if (dest.execute("PRAGMA user_version").fetchone()[0] != version
                        or _data_digest(dest, tables) != data_digest):
                    raise IntegrityError("migration backup does not match the approved registry")
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
        fsync_dir(folder)
        fsync_dir(state)
        return path
    except BaseException:
        shutil.rmtree(folder)
        raise


# Tables whose exact data is compared in the new unified representation.
DELIVERY_RESHAPED = {"consumer_subscriptions","delivery_ext_subscriptions","delivery_ext_offers"}


def _delivery_projection(db: sqlite3.Connection, version: int) -> tuple[list[tuple],list[tuple]]:
    """Bind every old subscription/offer to its expected unified data."""
    columns="s.rowid,s.id,s.collection,s.name,s.state,s.backfill,s.revision,s.created_at"
    if version >= 20:
        subscriptions=db.execute(f"SELECT {columns},s.filter,s.max_age_seconds,s.horizon_seconds FROM consumer_subscriptions s ORDER BY s.rowid").fetchall()
    elif version == 19:
        subscriptions=db.execute(f"""SELECT {columns},coalesce(c.filter,'archived'),c.max_age_seconds,c.horizon_seconds
            FROM consumer_subscriptions s LEFT JOIN delivery_ext_subscriptions c ON c.subscription_id=s.id ORDER BY s.rowid""").fetchall()
    else:
        subscriptions=db.execute(f"SELECT {columns},'archived',NULL,NULL FROM consumer_subscriptions s ORDER BY s.rowid").fetchall()
    offers=[]
    if version >= 19:
        offers=db.execute("SELECT collection,subscription_id,event_id,variant,deadline,expiry_rule,expired_at FROM delivery_ext_offers").fetchall()
    if version < 20:
        existing={(row[1],row[2]) for row in offers}
        if version == 19 and db.execute("""SELECT 1 FROM consumer_deliveries d
            JOIN delivery_events e ON e.collection=d.collection AND e.id=d.event_id
            JOIN delivery_ext_transients t ON t.collection=e.collection AND t.event_id=coalesce(e.accepted_event_id,e.id)
            WHERE NOT EXISTS (SELECT 1 FROM delivery_ext_offers o
                WHERE o.subscription_id=d.subscription_id AND o.event_id=d.event_id) LIMIT 1""").fetchone():
            raise IntegrityError("transient delivery is missing its required offer metadata")
        offers.extend((r[0],r[1],r[2],"archive",None,None,None) for r in db.execute(
            "SELECT collection,subscription_id,event_id FROM consumer_deliveries") if (r[1],r[2]) not in existing)
    return [tuple(row) for row in subscriptions],sorted(map(tuple,offers))


def _apply_schema(db: sqlite3.Connection, target: dict[str, tuple[str, str, str]]) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    for name,(_,_,sql) in target.items():
        if version<22 and name.startswith("admission_audit") or version<21 and name.startswith("stage_rejected_"):
            db.execute(sql)
    # Rebuild the receipt table once; explicit projection preserves every
    # original row and request binding, while adding canonical focal type.
    db.execute("ALTER TABLE connector_items RENAME TO connector_items_old")
    db.execute(target["connector_items"][2])
    columns="rowid,instance_id,item_key,binding,request_id,admission,disposition,observed_at"
    db.execute(f"INSERT INTO connector_items({columns}) SELECT {columns} FROM connector_items_old")
    db.execute("DROP TABLE connector_items_old")
    if version>=20:
        return
    mapped, _ = _delivery_projection(db,version)
    if version < 17:
        _apply_semantic_schema(db,target,version)
    # Foreign keys were disabled before taking the exclusive migration
    # transaction; keep the existing child FK SQL targeting the new parent.
    db.execute("PRAGMA legacy_alter_table=ON")
    db.execute("ALTER TABLE consumer_subscriptions RENAME TO old_consumer_subscriptions")
    db.execute(target["consumer_subscriptions"][2])
    db.executemany("""INSERT INTO consumer_subscriptions
        (rowid,id,collection,name,state,backfill,revision,created_at,filter,max_age_seconds,horizon_seconds)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",mapped)
    if version == 19:
        db.execute("DROP TABLE delivery_ext_subscriptions")
    db.execute("DROP TABLE old_consumer_subscriptions")
    db.execute("PRAGMA legacy_alter_table=OFF")
    # Older schemas lack the admission and transient-offer registry objects.
    for name, (_, _, sql) in target.items():
        if version < 19 and name.startswith("delivery_ext_") or version < 18 and name.startswith("admission_") and not name.startswith("admission_audit"):
            db.execute(sql)
    # Every historical queue entry gets an explicit archived representation.
    # Existing offers (including transient deadlines) are never overwritten.
    db.execute("""INSERT OR IGNORE INTO delivery_ext_offers
        SELECT collection,subscription_id,event_id,'archive',NULL,NULL,NULL FROM consumer_deliveries""")


def _apply_semantic_schema(db: sqlite3.Connection,target: dict,version: int) -> None:
    if version == 15:
        # The table has no inbound foreign keys. Preserve its existing
        # semantic provenance, rowids, accepted manifests and visible paths.
        db.execute("ALTER TABLE semantic_note_projections RENAME TO semantic_note_projections_v15")
        db.execute(target["semantic_note_projections"][2])
        columns = "rowid,collection,source_id,version_id,path,sha256,size,taxonomy_revision,job_id"
        db.execute(f"INSERT INTO semantic_note_projections ({columns}) SELECT {columns} FROM semantic_note_projections_v15")
        db.execute("DROP TABLE semantic_note_projections_v15")
    if version in (15, 16):
        # The review queue now also admits an unclassified source awaiting
        # its first explicitly reviewed classification. Preserve all old
        # queue/membership rows and their rowids, and rebuild the same index.
        db.execute("DROP TRIGGER semantic_source_changed")
        db.execute("ALTER TABLE semantic_pending_assignments RENAME TO semantic_pending_assignments_old")
        db.execute("ALTER TABLE semantic_review_documents RENAME TO semantic_review_documents_old")
        for table in ("semantic_review_documents", "semantic_pending_assignments"):
            db.execute(target[table][2])
            # Preserve rowids, including gaps from settled reviews.
            columns = ",".join(row[1] for row in db.execute(f"PRAGMA table_info({table})"))
            db.execute(f"INSERT INTO {table} (rowid,{columns}) SELECT rowid,{columns} FROM {table}_old")
        db.execute("DROP TABLE semantic_pending_assignments_old")
        db.execute("DROP TABLE semantic_review_documents_old")
        db.execute(target["semantic_pending_topic_lookup"][2])
        for name in REINDEX_OBJECTS:
            db.execute(target[name][2])
        db.execute(target["semantic_source_changed"][2])
        return
    # No v13 table references service_credentials. Recreate its CHECK
    # constraints from the target DDL, preserving every grant and rowid.
    db.execute("ALTER TABLE service_credentials RENAME TO service_credentials_v13")
    db.execute(target["service_credentials"][2])
    columns = "rowid,id,role,label,token_digest,created_at,revoked_at,collection"
    db.execute(f"INSERT INTO service_credentials ({columns}) SELECT {columns} FROM service_credentials_v13")
    db.execute("DROP TABLE service_credentials_v13")
    # sqlite_schema order on the fresh target preserves dependency order.
    # Do not use executescript on the live registry: it implicitly commits.
    for name, (_, _, sql) in target.items():
        if name.startswith("semantic_"):
            db.execute(sql)


def _rename_document_registry(db: sqlite3.Connection, old: dict, target: dict) -> None:
    """Rebuild only renamed relations, preserving rowids and exact row values.

    Use ordinary SQLite DDL with foreign keys disabled under the existing
    exclusive offline writer transaction. FTS column names cannot be ALTERed;
    copy its logical rows with exact rowids and validate the rebuilt index.
    """
    tables = _tables(db)
    preserved = {name: info for name,info in tables.items()
                 if not name.startswith(SUMMARY_FTS+"_")}
    digest = _data_digest(db,preserved)
    fts_before = _data_digest(db,{SUMMARY_FTS:(4,0)})
    changed_tables = {name for name,(kind,_,sql) in old.items() if kind=="table"
                      and old[name]!=target[RENAMED_TABLES.get(name,name)]}
    dropped = set()
    for name,(kind,table,sql) in old.items():
        if kind not in ("index","trigger"):
            continue
        new_name=DOCUMENT_NAMES.get(name,name)
        if table in changed_tables or (kind,table,sql)!=target.get(new_name):
            db.execute(f'DROP {kind} "{name}"')
            dropped.add(new_name)
    db.execute("PRAGMA legacy_alter_table=ON")
    for name in sorted(changed_tables):
        dest=RENAMED_TABLES.get(name,name)
        db.execute(f'ALTER TABLE "{name}" RENAME TO "migration_v23_{name}"')
        db.execute(target[dest][2])
        columns=",".join('"'+row[1]+'"' for row in db.execute(f'PRAGMA table_info("{dest}")'))
        db.execute(f'INSERT INTO "{dest}" (rowid,{columns}) SELECT rowid,* FROM "migration_v23_{name}"')
        db.execute(f'DROP TABLE "migration_v23_{name}"')
    db.execute("PRAGMA legacy_alter_table=OFF")
    for name in target:
        if name in dropped:
            db.execute(target[name][2])
    if _data_digest(db,preserved,renamed=True)!=digest:
        raise IntegrityError("document terminology migration changed registry records or rowids")
    if _data_digest(db,{SUMMARY_FTS:(4,0)})!=fts_before:
        raise IntegrityError("document terminology migration changed semantic search rows")
    db.execute(f"INSERT INTO {SUMMARY_FTS}({SUMMARY_FTS}) VALUES ('integrity-check')")
    if _objects(db)!=target:
        raise IntegrityError("migrated registry schema does not match a fresh v24 registry")


def _upgrade_source_reasons(db: sqlite3.Connection, version: int, target: dict) -> None:
    """Preserve every old row except the explicitly relocated reason fields."""
    from .source_directory import combine_reasons, register_legacy_definition, strip_definition
    def relocate(original):
        rss=original["kind"]=="rss" and "endpoint" in original["settings"]
        projected={**original,"settings":{"feeds":[original["settings"]]}} if rss else original
        register_legacy_definition(db,projected,reasons)
        cleaned=strip_definition(projected)
        if rss:cleaned["settings"]=cleaned["settings"]["feeds"][0]
        return cleaned
    preserved = {name:info for name,info in _tables(db).items()
                 if name not in {"sources","source_endpoints","connector_instances","connector_runtime"}}
    digest = _data_digest(db,preserved)
    old_sources = []
    old_endpoints = []
    if version < 25:
        for name in ("sources","source_endpoints","source_endpoint_owner"):
            db.execute(target[name][2])
    else:
        columns = "id,collection,name,kind,aliases,categories,revision"
        old_sources = db.execute(f"SELECT rowid,{columns} FROM sources ORDER BY rowid").fetchall()
        old_endpoints = db.execute("SELECT rowid,* FROM source_endpoints ORDER BY rowid").fetchall()
        db.execute("PRAGMA legacy_alter_table=ON")
        db.execute("ALTER TABLE sources RENAME TO migration_v25_sources")
        db.execute(target["sources"][2])
        db.execute(f"INSERT INTO sources(rowid,{columns}) SELECT rowid,{columns} FROM migration_v25_sources")
        db.execute("DROP TABLE migration_v25_sources")
        db.execute("PRAGMA legacy_alter_table=OFF")
    # Record expected complete rows after moving only reason fields. Preserve
    # original JSON bytes whenever no relocation is necessary.
    instance_columns = [r[1] for r in db.execute("PRAGMA table_info(connector_instances)")]
    runtime_columns = [r[1] for r in db.execute("PRAGMA table_info(connector_runtime)")]
    instances = [list(r) for r in db.execute("SELECT rowid,* FROM connector_instances ORDER BY rowid")]
    runtimes = [list(r) for r in db.execute("SELECT rowid,* FROM connector_runtime ORDER BY rowid")]
    at = lambda cols,name:cols.index(name)+1
    reasons = {}
    db.row_factory = sqlite3.Row
    try:
        for row in instances:
            ident = row[at(instance_columns,"id")]
            collection = row[at(instance_columns,"collection")]
            original = json.loads(row[at(instance_columns,"definition")])
            if original["collection"] != collection:
                raise IntegrityError("connector definition collection mismatch")
            cleaned = relocate(original)
            if cleaned != original:
                text = json.dumps(cleaned,ensure_ascii=True,separators=(",",":"),sort_keys=True)
                db.execute("UPDATE connector_instances SET definition=? WHERE id=?",(text,ident))
                row[at(instance_columns,"definition")] = text
        for row in runtimes:
            accounting = json.loads(row[at(runtime_columns,"counts")])
            pending = accounting.get("pending_configuration")
            if not pending:
                continue
            original = pending["definition"]
            instance = next(i for i in instances if i[at(instance_columns,"id")]==row[at(runtime_columns,"instance_id")])
            if original["collection"] != instance[at(instance_columns,"collection")]:
                raise IntegrityError("pending connector definition collection mismatch")
            cleaned = relocate(original)
            if cleaned != original:
                pending["definition"] = cleaned
                text = json.dumps(accounting,ensure_ascii=True,separators=(",",":"),sort_keys=True)
                db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(text,row[at(runtime_columns,"instance_id")]))
                row[at(runtime_columns,"counts")] = text
        for ident,values in reasons.items():
            try:
                reason = combine_reasons(*values)
            except Conflict as exc:
                raise Conflict(f"source {ident}: {exc}; reconcile the connector reasons with the previous version before migrating") from exc
            db.execute("UPDATE sources SET monitoring_reason=? WHERE id=?",(reason,ident))
    finally:
        db.row_factory = None
    if ([tuple(r) for r in instances] != db.execute("SELECT rowid,* FROM connector_instances ORDER BY rowid").fetchall()
            or [tuple(r) for r in runtimes] != db.execute("SELECT rowid,* FROM connector_runtime ORDER BY rowid").fetchall()
            or _data_digest(db,preserved) != digest):
        raise IntegrityError("source reason migration changed unrelated registry data")
    if version >= 25:
        if (old_sources != db.execute(f"SELECT rowid,{columns} FROM sources WHERE rowid IN ("+
                ",".join(str(row[0]) for row in old_sources)+") ORDER BY rowid").fetchall()
                or old_endpoints != db.execute("SELECT rowid,* FROM source_endpoints WHERE rowid IN ("+
                ",".join(str(row[0]) for row in old_endpoints)+") ORDER BY rowid").fetchall()):
            raise IntegrityError("source reason migration changed existing identity metadata")



def _upgrade_rss_watches(db: sqlite3.Connection, target: dict) -> None:
    """Convert established singleton feeds without losing their checkpoint or receipts."""
    from collections import Counter
    from docsrc.connectors.base import ScheduleDefinition
    from docsrc.connectors.registry import validate
    from docsrc.connectors.rss import receipt_key
    from docsrc.connectors import watch_schedule as ws
    from docsrc.core.models import fingerprint
    from docsrc.core.source_directory import strip_definition

    tables = _tables(db)
    preserved = {name:info for name,info in tables.items()
                 if name not in {"connector_instances","connector_runtime","connector_items"}}
    digest = _data_digest(db,preserved)
    db.execute("ALTER TABLE connector_items RENAME TO connector_items_v26")
    db.execute(target["connector_items"][2])
    cols="rowid,instance_id,item_key,binding,request_id,admission,disposition,observed_at,post_type"
    db.execute(f"INSERT INTO connector_items({cols}) SELECT {cols} FROM connector_items_v26")
    encode=lambda v:json.dumps(v,ensure_ascii=True,separators=(",",":"),sort_keys=True)
    db.row_factory=sqlite3.Row
    try:
        for row in db.execute("""SELECT i.*,r.cursor,r.due_at,r.window_begin,r.window_end,
            r.last_completed_end,r.last_attempt,r.last_success,r.failure_count,r.coverage,r.error_code,r.counts
            FROM connector_instances i JOIN connector_runtime r ON r.instance_id=i.id
            WHERE json_extract(i.definition,'$.kind')='rss'""").fetchall():
            definition,adapter,config=validate(ScheduleDefinition.model_validate_json(row["definition"]))
            if len(config.feeds)!=1:
                raise IntegrityError("expected a singleton RSS definition")
            feed=config.feeds[0]
            endpoint=feed.endpoint
            state=ws.new_state(definition,config,feed,row["created_at"],row["due_at"])
            state.update({k:row[k] for k in ws.RUNTIME_FIELDS})
            root=json.loads(row["counts"])
            root.setdefault("page",{})
            root.setdefault("window",None)
            state["counts"]={k:root[k] for k in ("page","window")}
            totals=Counter()
            for item in db.execute("SELECT rowid,item_key,disposition FROM connector_items WHERE instance_id=?",
                                   (row["id"],)).fetchall():
                totals[item["disposition"]]+=1
                db.execute("UPDATE connector_items SET item_key=?,source_key=? WHERE rowid=?",
                           (receipt_key(endpoint,item["item_key"]),endpoint,item["rowid"]))
            root.update(author_schedule={endpoint:state},selected_author=endpoint if row["last_attempt"] else None,
                        intake_by_author={endpoint:dict(totals)})
            if pending:=root.get("pending_configuration"):
                desired,_,desired_config=validate(ScheduleDefinition.model_validate(pending["definition"]))
                if len(desired_config.feeds)!=1 or desired_config.feeds[0].endpoint!=endpoint:
                    raise IntegrityError("pending RSS definition has changed discovery scope")
                pending["definition"]=strip_definition(desired.model_dump(mode="json"))
            scope=fingerprint([definition.collection,"rss",adapter.identity_scope(config),None,None,adapter.contract_version])
            db.execute("UPDATE connector_instances SET definition=?,scope_digest=? WHERE id=?",
                       (encode(strip_definition(definition.model_dump(mode="json"))),scope,row["id"]))
            db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(encode(root),row["id"]))
        # Every original receipt, including its request ID and binding, has
        # the same rowid and disposition; only RSS replay keys are namespaced.
        stable="instance_id,binding,request_id,admission,disposition,observed_at,post_type"
        before=db.execute(f"SELECT rowid,{stable} FROM connector_items_v26 ORDER BY rowid").fetchall()
        after=db.execute(f"SELECT rowid,{stable} FROM connector_items ORDER BY rowid").fetchall()
        if before!=after:
            raise IntegrityError("RSS upgrade changed receipt bindings")
    finally:
        db.row_factory=None
    db.execute("DROP TABLE connector_items_v26")
    if _data_digest(db,preserved)!=digest:
        raise IntegrityError("RSS upgrade changed unrelated registry data")

def _merge_capture_delivery_links(db: sqlite3.Connection, version: int, target: dict) -> None:
    """Preserve capture identity, rowids and the link to shared delivery history."""
    handling="c.handling"
    event=coverage="NULL"
    links=""
    if version==32:
        handling="CASE WHEN f.actor IS NOT NULL THEN 'forward' ELSE c.handling END"
        event,coverage="f.event_id","f.coverage"
        links="LEFT JOIN capture_forwards f USING (actor,collection,capture_id)"
    db.execute(f"""CREATE TEMP TABLE capture_upgrade AS
        SELECT c.rowid AS original_rowid,c.actor,c.collection,c.capture_id,c.core_id,c.binding,c.client_item_id,
            {handling} AS handling,c.accepted_scope,c.retrieval,c.confidence,c.note,c.rationale,c.received_at,
            {event} AS delivery_event_id,{coverage} AS delivery_coverage
        FROM capture_requests c {links}""")
    if version==32:
        db.execute("DROP TABLE capture_forwards")
    db.execute("DROP TABLE capture_requests")
    db.execute(target["capture_requests"][2])
    db.execute("INSERT INTO capture_requests(rowid,actor,collection,capture_id,core_id,binding,client_item_id,handling,"
               "accepted_scope,retrieval,confidence,note,rationale,received_at,delivery_event_id,delivery_coverage) "
               "SELECT * FROM capture_upgrade")
    if (db.execute("SELECT count(*) FROM capture_requests").fetchone()!=db.execute("SELECT count(*) FROM capture_upgrade").fetchone()
            or db.execute("SELECT * FROM capture_upgrade EXCEPT SELECT rowid,* FROM capture_requests LIMIT 1").fetchone()):
        raise IntegrityError("capture upgrade changed request or delivery bindings")
    db.execute("DROP TABLE capture_upgrade")


def _ready_schedules(db: sqlite3.Connection) -> list[tuple[str,str]]:
    """Single-batch registries used only the retained source's retry time as the connector due time."""
    from datetime import datetime
    from docsrc.connectors.base import ScheduleDefinition
    from docsrc.connectors import watch_schedule as ws

    updates=[]
    for instance,raw,due,counts,source in db.execute("""SELECT b.instance_id,i.definition,r.due_at,r.counts,
            json_extract(b.plan,'$.author') FROM connector_batches b
            JOIN connector_instances i ON i.id=b.instance_id JOIN connector_runtime r ON r.instance_id=b.instance_id"""):
        definition=ScheduleDefinition.model_validate_json(raw)
        if definition.kind in ws.WATCH_KINDS:
            config=ws.settings(definition)
            accounts,selected=ws.states({"counts":counts},config)
            if not source or source!=selected:
                raise IntegrityError("retained connector page does not match the selected source")
            earliest=ws.schedule_due(config,accounts,datetime.fromisoformat(due),pending={source})
            if earliest<due:
                updates.append((earliest,instance))
    return updates


def _backfill_seen(db: sqlite3.Connection) -> None:
    """Stream retained registry metadata once. No scratch files or provider reads."""
    from .capture_history import plan_keys, remember, seen_keys

    for collection, actor, request, stamp, hashes, url in db.execute("""
            SELECT collection,actor,request_id,assessed_at,identity_digests,
                   json_extract(evidence,'$.source_url') FROM admission_audit"""):
        remember(db, collection, actor, request, stamp, set(json.loads(hashes)) | seen_keys(None, url))
    # A saved request can outlive the private audit. Match only the exact
    # intake (including acquisition children), never a title or author.
    for collection, actor, request, stamp, namespace, external_id, url in db.execute("""
            SELECT d.collection,d.actor,d.request_id,d.created_at,m.namespace,m.external_id,
                   json_extract(v.metadata,'$.source_url')
            FROM requests r JOIN versions v ON v.id=r.version_id
            JOIN documents m ON m.collection=r.collection AND m.id=v.document_id
            LEFT JOIN acquisition_requests q ON (q.actor,q.collection,q.id)=(r.actor,r.collection,r.id)
            JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=
                (r.collection,r.actor,coalesce(q.parent_id,r.id))
            WHERE m.visibility='active' AND d.proposed IS NOT NULL"""):
        remember(db, collection, actor, request, stamp,
                 seen_keys({"namespace":namespace, "external_id":external_id}, url))
    for collection, actor, request, stamp, plan in db.execute("""
            SELECT r.collection,r.actor,r.id,c.created_at,p.plan FROM stage_requests r
            JOIN stage_candidates c ON (c.collection,c.id)=(r.collection,r.candidate_id)
            JOIN stage_payloads p ON p.id IN (c.input_payload,c.prepared_payload)
                AND p.collection=c.collection AND p.candidate_id=c.id AND p.status='owned'"""):
        remember(db, collection, actor, request, stamp, plan_keys(json.loads(plan)))
    for collection, actor, request, stamp, digest in db.execute("""
            SELECT r.collection,r.actor,r.id,e.rejected_at,e.identity_digest
            FROM stage_requests r JOIN stage_rejected_examples e USING(collection,candidate_id)"""):
        remember(db, collection, actor, request, stamp, {digest})


def migrate(state: Path, *, apply: bool = False) -> dict:
    state = normalized_root(state)
    try:
        with writer_lock(state):
            path = state / "registry.sqlite3"
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise IntegrityError("registry must be a private regular file")
            mode = "rw" if apply else "ro"
            with closing(sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True, timeout=5)) as db:
                # The single offline writer rebuilds the parent subscription
                # table. Validate all foreign keys before and after migration.
                db.execute("PRAGMA foreign_keys="+("OFF" if apply else "ON"))
                if apply:
                    db.execute("PRAGMA synchronous=FULL")
                else:
                    db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
                try:
                    return _migrate(db, state, path, apply=apply)
                finally:
                    if db.in_transaction:
                        db.rollback()
    except WriterActive as exc:
        raise Conflict("stop the installation service and other writers before registry migration") from exc


def _migrate(db: sqlite3.Connection, state: Path, path: Path, *,
             apply: bool) -> dict:
    old, target = _schemas()
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (*SOURCE_VERSIONS, TARGET_VERSION):
        raise CoreError(f"unsupported registry migration: v{version} to v{TARGET_VERSION}; supported versions: {SOURCE_VERSIONS}")
    # Main and the polling branch both shipped a v34, with different
    # changes to v33. Only the two exact historical schemas are accepted.
    actual=_objects(db)
    polling_v34=version==34 and actual=={**old[35],"sources":old[33]["sources"]}
    if not polling_v34 and actual != (target if version == TARGET_VERSION else old[version]):
        raise IntegrityError("registry schema does not match the expected version; refusing migration")
    row = db.execute("SELECT id,library,bound FROM installation WHERE singleton=1").fetchone()
    if row is None or not row[2]:
        raise CoreError("installation is not initialized")
    installation = Installation(row[0], state, Path(row[1]))
    installation.verify_binding()
    require_migration_ready(installation)
    report = {"installation_id": installation.id, "state": str(state), "library": str(installation.library),
              "from_version": version, "to_version": TARGET_VERSION}
    if version == TARGET_VERSION:
        return {**report, "status": "up_to_date"}
    _check(db)
    _quiescent(db, version)
    add_priority=version<34 or polling_v34
    upgrade_batches=version<35 and not polling_v34
    ready_schedules=_ready_schedules(db) if version>=33 and upgrade_batches else []
    tables = _tables(db)
    data_digest = _data_digest(db, tables)
    unaffected={name:info for name,info in tables.items() if name not in DELIVERY_RESHAPED|{"connector_items"}}
    receipt_columns="rowid,instance_id,item_key,binding,request_id,admission,disposition,observed_at"
    def receipt_digest():
        digest=hashlib.sha256()
        for receipt in db.execute(f"SELECT {receipt_columns} FROM connector_items ORDER BY rowid"):
            digest.update(json.dumps(receipt,ensure_ascii=True,separators=(",",":")).encode())
            digest.update(b"\n")
        return digest.hexdigest()
    receipts_before=receipt_digest()
    from .post_type_recovery import recover
    if version<23:
        post_types,type_report=recover(db,installation,version)
        report["x_post_types"]=type_report
    retained_digest=_data_digest(db,unaffected)
    delivery_before=_delivery_projection(db,version)
    report["changes"] = (["create semantic registry objects", "extend service credential roles to reader", "allow presentation-only note projections"]
                         if version == 13 else ["allow presentation-only note projections"] if version == 15 else [])
    if version<17:
        report["changes"].append("retain reindex comparisons and review replacement classifications before approval")
    if version < 18:
        report["changes"].append("add opt-in admission classifier configuration, usage and decision receipts; preserve existing policies and bytes")
    if version<19:
        report["changes"].append("add private transient custody and delivery settings")
    if version<20:
        report["changes"].append("unify consumer subscriptions and offers; preserve existing filters, events and ACK records")
    if version<21:
        report["changes"].append("retain bounded rejected-post excerpts for classification examples")
    if version<22:report["changes"].append("add expiring private classifier audit snapshots; preserve durable decisions")
    if version<23:
        report["changes"].append("recover and persist focal X post/reply types from retained exact source evidence")
    if version < 24:
        report["changes"].append("rename internal document registry tables and columns; preserve document identities and serialized contracts")
    if version<25:
        report["changes"].append("create monitored source directory from configured endpoints")
    if version<26:
        report["changes"].append("consolidate existing monitoring reasons into shared source identities without changing connector settings, cursors or frozen judgments")
    if version<27:
        report["changes"].append("upgrade singleton RSS feeds to independent watch-list checkpoints and scope existing replay keys")
    if version < 28:
        report["changes"].append("add independent historical archive checkpoints and installation-local provider quota accounting")
    if version < 29:
        report["changes"].append("add editable collection display names without changing identities or paths")
    if version < 30:
        report["changes"].append("separate collection storage keys from identities without moving files")
    if version < 31:
        report["changes"].append("protect approved forwards waiting for a matching consumer")
    if version < 32:
        report["changes"].append("store private Library bookmarks")
    if version == 32:
        report["changes"].append("move delivery links into capture requests and remove the capture_forwards table")
    if version < 33:
        report["changes"].append("index document URLs for capture status lookup")
    if add_priority:
        report["changes"].append("add Standard research priority to monitored sources without rewriting delivery events")
    if upgrade_batches:
        report["changes"].append("isolate retained connector batches by watched source")
    if version<36:
        report["changes"].append("store explicit source links for library bylines")
    if version < 43:
        report["changes"].append("share source metadata by default with per-subscription settings")
    report["changes"].append("index external links from retained tweet identity text without downloading articles")
    if version < 42:
        report["changes"].append("record future monitored source revision times")
    if version < 41:
        report["changes"].append("retain recent Inbox classification results per collection")
    if version < 40:
        report["changes"].append("index staging requests, reviews and delivery intakes by candidate")
    if version < 39:
        report["changes"].append("index retained staged and classified identities for Firefox lookup")
    if version < 38:
        report["changes"].append("store last known platform names by collection and endpoint")
    if version < 37:
        report["changes"].append("record browser capture Save & forward consent and delivery receipts")
    outstanding=db.execute("SELECT count(*) FROM consumer_deliveries WHERE state='leased'").fetchone()[0] if version<23 else 0
    if outstanding:
        report["changes"].append("return outstanding consumer leases to the pending queue without changing subscriptions")
    report["leases_requeued"]=outstanding
    if version >= 36:
        pending = dict(db.execute("""SELECT CASE
            WHEN disposition='delivery' THEN 'forward'
            WHEN json_extract(result,'$.save_and_forward')=1 THEN 'save_and_forward'
            ELSE 'save' END AS action, count(*)
            FROM delivery_ext_reviews WHERE completed_at IS NULL GROUP BY action"""))
        if pending:
            report["preserved_pending_reviews"] = pending
            report["changes"].append(
                "preserve unfinished Staging actions without replaying them. "
                "Inspect independent_reviews in doc operations after upgrading.")
    plan_digest = hashlib.sha256(json.dumps({
        **report, "registry_data": data_digest, "target_schema": target,
    }, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
    report["plan_digest"] = plan_digest
    if not apply:
        return {**report, "status": "planned"}
    backup = _backup(state, path, tables, data_digest, version)
    try:
        if version < 24:
            if version<23:
                _apply_schema(db, old[23])
                db.executemany("UPDATE connector_items SET post_type=? WHERE rowid=?",post_types)
            if _objects(db) != old[23]:
                raise IntegrityError("migrated registry schema does not match a fresh v23 registry")
            if receipt_digest()!=receipts_before:
                raise IntegrityError("migration changed existing connector receipt bindings")
            if _data_digest(db, unaffected) != retained_digest or _delivery_projection(db,23)!=delivery_before:
                raise IntegrityError("migration changed existing registry records")
            # The offline writer lock fences every service that could issue or
            # acknowledge a lease. Verify the schema upgrade preserved all records
            # first, then release only unacknowledged leases in the same transaction.
            # Keep attempts, deadlines, event identities, ACKs and subscriptions.
            if outstanding:
                changed=db.execute("""UPDATE consumer_deliveries SET state='pending',
                    lease_id=NULL,lease_until=NULL WHERE state='leased'""").rowcount
                if changed!=outstanding:
                    raise IntegrityError("outstanding consumer lease count changed during migration")
            _rename_document_registry(db,old[23],old[24])
        if version<26:
            _upgrade_source_reasons(db,version,old[26])
        if version<27:
            _upgrade_rss_watches(db,old[27])
        # For the table-only upgrade reuse the preflight digest and check
        # all original tables once, after the final DDL.
        table_only = version >= 36
        if not table_only:
            preserved_tables = _tables(db)
            preserved_digest = _data_digest(db, preserved_tables)
        if version < 28:
            for name, (_, _, sql) in old[28].items():
                if name in ARCHIVE_OBJECTS:
                    db.execute(sql)
        if version < 29:
            if _objects(db) != old[28]:
                raise IntegrityError("migrated registry schema does not match a fresh v28 registry")
            db.execute(old[29]["collection_names"][2])
        if version < 30:
            db.execute(old[30]["collection_storage"][2])
        for name, (_, _, sql) in target.items():
            if (version < 33 and name in CAPTURE_LOOKUP_INDEXES or version < 32 and name in BOOKMARK_OBJECTS
                    or version < 31 and name.startswith("delivery_waiting")):
                db.execute(sql)
        if upgrade_batches:
            # Ready batches already bind their source in the frozen plan.
            # Keep the exact rowids, inputs, scratch identities and digests.
            db.execute("ALTER TABLE connector_batches RENAME TO connector_batches_v33")
            db.execute(target["connector_batches"][2])
            db.execute("INSERT INTO connector_batches(rowid,instance_id,work_id,state,plan,size) SELECT rowid,* FROM connector_batches_v33")
            db.execute("DROP TABLE connector_batches_v33")
            db.execute(target["connector_ready_source"][2])
        if not table_only and _data_digest(db, preserved_tables) != preserved_digest:
            raise IntegrityError("additive registry migration changed existing records")
        db.executemany("UPDATE connector_runtime SET due_at=? WHERE instance_id=?",ready_schedules)
        if version < 33:
            _merge_capture_delivery_links(db,version,target)
        if add_priority:
            db.execute("ALTER TABLE sources ADD COLUMN "+SOURCE_RESEARCH_PRIORITY_COLUMN)
        if version<36:
            db.execute(target["source_library_bylines"][2])
        if version < 37:
            db.execute(target["capture_archive_forwards"][2])
        if version < 38:
            db.execute(target["endpoint_profiles"][2])
        if version < 40:
            for name in CANDIDATE_INDEXES:
                db.execute(target[name][2])
        if version < 41:
            for name in INBOX_HISTORY_OBJECTS:
                db.execute(target[name][2])
        if version < 42:
            for name in SOURCE_TIME_OBJECTS:
                db.execute(target[name][2])
        if version < 43:
            db.execute(target["consumer_source_opt_out"][2])
        for name in ("document_references", "document_references_target", "document_references_locator",
                     "document_references_discard", "document_references_delete"):
            db.execute(target[name][2])
        from .linked_articles import index_post
        for collection,sid,text in db.execute("""SELECT d.collection,t.status_id,t.text FROM tweet_match_index t
                JOIN documents d ON d.id=t.document_id WHERE d.namespace='tweet_status' AND d.visibility='active'"""):
            index_post(db,collection,sid,text)
        if version < 39:
            for name, (_, _, sql) in target.items():
                if name.startswith("capture_seen"):
                    db.execute(sql)
            _backfill_seen(db)
        # A retained transient was already explicitly approved for delivery.
        # The audit excerpt alone never creates a hold or reconstructs payloads.
        if version < 31:
            db.execute("""INSERT INTO delivery_waiting
            SELECT t.collection,t.event_id,e.occurred_at,'transient',
                CASE WHEN EXISTS (SELECT 1 FROM consumer_subscriptions s
                    WHERE s.collection=t.collection AND s.state<>'revoked')
                    THEN 'no_matching_subscription' ELSE 'no_subscription' END
            FROM delivery_ext_transients t
            JOIN delivery_events e ON (e.collection,e.id)=(t.collection,t.event_id)
            WHERE t.state='owned' AND e.kind='accepted'
              AND NOT EXISTS (SELECT 1 FROM consumer_deliveries d WHERE d.event_id=t.event_id)
              AND NOT EXISTS (SELECT 1 FROM delivery_events r WHERE r.accepted_event_id=t.event_id)
              AND NOT EXISTS (SELECT 1 FROM admission_delivery_blocks b
                  WHERE (b.collection,b.version_id)=(t.collection,t.version_id))""")
            db.execute("""UPDATE delivery_ext_transients SET settled_at=NULL
                WHERE event_id IN (SELECT event_id FROM delivery_waiting)""")
        if table_only and _data_digest(db, tables) != data_digest:
            raise IntegrityError("capture table migration changed existing records")
        if _objects(db) != target:
            raise IntegrityError(f"migrated registry schema does not match a fresh v{TARGET_VERSION} registry")
        _check(db)
        db.execute(f"PRAGMA user_version={TARGET_VERSION}")
        db.commit()
    except Exception as exc:
        # The caller rolls back the transaction; keep the verified backup.
        raise CoreError(f"registry migration failed; private pre-upgrade backup: {backup}; {exc}") from exc
    return {**report, "status": "migrated", "backup": str(backup)}
