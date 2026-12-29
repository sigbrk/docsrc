"""Host policy and recoverable cleanup for observation-only manual videos."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING
from uuid import uuid4

from .collections import require_collection_writable, storage_key
from .commands import ActionConflict, IntegrityError
from .filesystem import fsync_dir, read_regular, write_new
from .models import TEMPORARY_VIDEO_ROLE, PURGING_VIDEO_ROLE, fingerprint
from .storage_layout import native_asset_path

if TYPE_CHECKING:
    from .library import Library


DEFAULT_DAYS = None
MAX_DAYS = 365
INVENTORY_PAGE_SIZE = 25
SETTINGS_FILE = "manual-video-retention.json"
_CANDIDATES = """SELECT a.* FROM observation_artifacts a
    JOIN observations o USING (actor,collection,request_id)
    JOIN requests r ON (r.actor,r.collection,r.id)=(a.actor,a.collection,a.request_id)
    WHERE a.media_type LIKE 'video/%' AND r.operation_id IS NULL
    AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=a.collection)
    AND NOT EXISTS (SELECT 1 FROM deletion_operations d WHERE d.collection=a.collection AND d.status='pending')"""

_INVENTORY = """WITH videos AS (
    SELECT a.path,a.size,v.accepted_at AS saved_at,s.collection,json_extract(v.metadata,'$.title') AS title,
        CASE WHEN s.namespace='tweet_status' THEN s.external_id END AS status_id,0 AS custody
    FROM artifacts a JOIN versions v ON v.id=a.version_id JOIN documents s ON s.id=v.document_id
    WHERE a.media_type LIKE 'video/%'
    UNION ALL
    SELECT a.path,a.size,o.observed_at,o.collection,json_extract(v.metadata,'$.title'),
        CASE WHEN o.observed_namespace='tweet_status' THEN o.observed_external_id END,
        CASE WHEN a.role=? THEN 1 ELSE 2 END
    FROM observation_artifacts a JOIN observations o USING (actor,collection,request_id)
    JOIN versions v ON v.id=o.version_id WHERE a.media_type LIKE 'video/%' AND a.role IN (?,?)
), ranked AS (
    SELECT *,row_number() OVER (PARTITION BY path ORDER BY custody,saved_at DESC,title) AS rank FROM videos
)"""


def inventory(db: sqlite3.Connection, *, offset: int = 0) -> dict:
    if not 0 <= offset <= 1000000:
        raise ValueError("invalid video inventory offset")
    args = (TEMPORARY_VIDEO_ROLE,TEMPORARY_VIDEO_ROLE,PURGING_VIDEO_ROLE)
    totals = db.execute(_INVENTORY+""" SELECT count(*) AS files,coalesce(sum(size),0) AS bytes,
        count(*) FILTER (WHERE custody=0) AS archived,count(*) FILTER (WHERE custody=1) AS retained,
        count(*) FILTER (WHERE custody=2) AS queued FROM ranked WHERE rank=1""",args).fetchone()
    rows = db.execute(_INVENTORY+""" SELECT size,saved_at,collection,title,status_id,
        CASE custody WHEN 0 THEN 'archived' WHEN 1 THEN 'retained' ELSE 'queued' END AS custody
        FROM ranked WHERE rank=1 ORDER BY saved_at DESC,path LIMIT ? OFFSET ?""",
        (*args,INVENTORY_PAGE_SIZE+1,offset)).fetchall()
    return {**dict(totals),"items":[dict(row) for row in rows[:INVENTORY_PAGE_SIZE]],
            "previous_offset":max(0,offset-INVENTORY_PAGE_SIZE) if offset else None,
            "next_offset":offset+INVENTORY_PAGE_SIZE if len(rows)>INVENTORY_PAGE_SIZE else None}


def _validate(days: int | None) -> None:
    if days is not None and (type(days) is not int or not 1 <= days <= MAX_DAYS):
        raise ValueError("video retention must be 1–365 days or keep indefinitely")


def settings(state: Path) -> dict:
    try:
        policy = json.loads(read_regular(state / SETTINGS_FILE, 4096))
    except IntegrityError as exc:
        if not isinstance(exc.__cause__, FileNotFoundError):
            raise
        policy = {"days": DEFAULT_DAYS, "revision": 0}
    if (not isinstance(policy, dict) or set(policy) != {"days", "revision"}
            or type(policy["revision"]) is not int or policy["revision"] < 0):
        raise IntegrityError("invalid manual video retention settings")
    _validate(policy["days"])
    return policy


def configure(state: Path, days: int | None, revision: int) -> dict:
    _validate(days)
    if settings(state)["revision"] != revision:
        raise ActionConflict("Video retention changed. Reload Settings before saving.")
    temporary = state / (".video-retention-" + uuid4().hex)
    try:
        write_new(temporary, json.dumps({"days": days, "revision": revision + 1}).encode())
        os.replace(temporary, state / SETTINGS_FILE)
        fsync_dir(state)
    finally:
        temporary.unlink(missing_ok=True)
    return settings(state)


def purge(library: Library, *, confirm: str | None = None) -> dict:
    """Plan an owner-confirmed purge, then queue only the approved observations."""
    db = library.db
    rows = db.execute(_CANDIDATES+" AND a.role=? ORDER BY a.collection,a.actor,a.request_id,a.name",
                      (TEMPORARY_VIDEO_ROLE,)).fetchall()
    digest = fingerprint([dict(row) for row in rows])
    files = {row["path"]: row["size"] for row in rows}
    result = {"files": len(files), "bytes": sum(files.values()), "digest": digest, "queued": False}
    if confirm is None:
        return result
    if confirm != digest:
        raise ActionConflict("The video list changed. Refresh videos and review the purge again.")
    with db:
        db.executemany("""UPDATE observation_artifacts SET role=?
            WHERE (actor,collection,request_id,role,name)=(?,?,?,?,?)""",
            ((PURGING_VIDEO_ROLE,row["actor"],row["collection"],row["request_id"],TEMPORARY_VIDEO_ROLE,row["name"]) for row in rows))
    return {**result,"queued": bool(rows)}


def maintain(library: Library, *, now: datetime) -> bool:
    from .io_steps import run_inline
    return run_inline(maintain_steps(library, now=now))


def maintain_steps(library: Library, *, now: datetime):
    """Release one expired or explicitly queued observation using Save recovery."""
    days = settings(library.installation.state)["days"]
    cutoff = (now.astimezone(timezone.utc) - timedelta(days=days)).isoformat() if days is not None else None
    db = library.db
    row = db.execute(_CANDIDATES+""" AND (a.role=? OR (a.role=? AND o.observed_at<=?))
        ORDER BY a.role=? DESC,o.observed_at,a.collection,a.actor,a.request_id,a.name LIMIT 1""",
        (PURGING_VIDEO_ROLE,TEMPORARY_VIDEO_ROLE,cutoff,PURGING_VIDEO_ROLE)).fetchone()
    if row is None:
        # An interrupted unlink can outlive the last observation in a purge.
        if db.execute("SELECT 1 FROM replacement_cleanup LIMIT 1").fetchone():
            library.recover()
        return False
    require_collection_writable(db, row["collection"])
    if not native_asset_path(storage_key(db,row["collection"]),row["path"],row["sha256"]):
        raise IntegrityError("invalid temporary video path")
    from .file_work import prove
    if (yield from prove([(library._path(row["path"]), row["sha256"], row["size"])])):
        # Recheck retention settings, references and deletion fences.
        return (yield from maintain_steps(library, now=now))
    # Settle outstanding saves first. A pending manifest may acquire this file.
    library.recover()
    request = (row["actor"], row["collection"], row["request_id"])
    operation = uuid4().hex
    with db:
        if not db.execute("""DELETE FROM observation_artifacts
            WHERE (actor,collection,request_id,role,name)=(?,?,?,?,?)""",
            (*request, row["role"], row["name"])).rowcount:
            return True
        shared = db.execute("""SELECT 1 FROM artifacts WHERE path=?
            UNION ALL SELECT 1 FROM observation_artifacts WHERE path=?
            UNION ALL SELECT 1 FROM semantic_note_projections WHERE path=? LIMIT 1""", (row["path"],)*3).fetchone()
        if shared:
            return True
        db.execute("UPDATE requests SET operation_id=? WHERE (actor,collection,id)=(?,?,?)", (operation, *request))
        db.execute("INSERT INTO replacement_cleanup VALUES (?,?,?,?)",
                   (operation, row["path"], row["sha256"], row["size"]))
    library._cleanup(operation)
    return True
