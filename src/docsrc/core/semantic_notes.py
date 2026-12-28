"""Managed, reversible Obsidian projection of a current accepted Markdown note.

The registry's accepted artifact is always the delivery authority. A visible
projection is a separate, owned file at the original note path. Presentation
does not require classification; semantic enrichment is optional. All file
transitions have durable intents and run under the existing single writer.
"""
from __future__ import annotations

import json
import os
from pathlib import PurePosixPath
import sqlite3
from typing import TYPE_CHECKING
from uuid import uuid4

from .collections import local_collection_actor, require_collection_writable, storage_key
from .commands import Actor, Conflict, CoreError, IntegrityError
from .filesystem import fsync_dir, verify, write_new
from .models import fingerprint, sha256
from .semantic import Classification, Taxonomy, render_enrichment
from .semantic_registry import SemanticRegistry

if TYPE_CHECKING:
    from .library import Library

MAX_ENRICHMENT_GROWTH = 64 * 1024


def _projection(db: sqlite3.Connection, collection: str, document_id: str):
    return db.execute("SELECT * FROM semantic_note_projections WHERE collection=? AND document_id=?",
                      (collection, document_id)).fetchone()


def _accepted(db: sqlite3.Connection, collection: str, document_id: str, version_id: str):
    row = db.execute("""SELECT a.path,a.sha256,a.size FROM artifacts a
        JOIN documents s ON s.current_version_id=a.version_id
        WHERE s.collection=? AND s.id=? AND s.visibility='active' AND a.version_id=?
        AND a.role='markdown' AND a.name='document.md'""",
        (collection, document_id, version_id)).fetchone()
    if row is None:
        raise Conflict("source version is no longer current and active")
    return dict(row)


def _manifest(path: str, data: bytes) -> dict:
    return {"path": path, "sha256": sha256(data), "size": len(data)}


def _entry(row) -> dict:
    return {key: row[key] for key in ("path", "sha256", "size")}


def _verify(library: Library, entry: dict) -> bytes:
    return verify(library._path(entry["path"]), entry["sha256"], entry["size"])


def _ensure_unowned(library: Library, path: str) -> None:
    if (os.path.lexists(library._path(path)) or library.db.execute("""
        SELECT 1 FROM artifacts WHERE path=? UNION ALL
        SELECT 1 FROM observation_artifacts WHERE path=? UNION ALL
        SELECT 1 FROM semantic_note_projections WHERE path=?""", (path, path, path)).fetchone()):
        raise IntegrityError("semantic projection destination is already occupied: " + path)


def _context(library: Library, collection: str, document_id: str, version_id: str,
             accepted: dict, projection) -> tuple[str, str, dict]:
    """The visible and immutable paths must be adjacent, scoped and distinct."""
    visible = projection["path"] if projection else accepted["path"]
    path = PurePosixPath(visible)
    if (not path.parts or path.parts[0] != storage_key(library.db, collection) or path.name.startswith(".")
            or path.suffix.lower() != ".md"):
        raise IntegrityError("unexpected visible source note path")
    hidden = path.with_name(".version-" + version_id + ".md").as_posix()
    if projection:
        if projection["version_id"] != version_id or accepted["path"] != hidden:
            raise IntegrityError("semantic projection no longer matches accepted version")
        old = _entry(projection)
        if library.db.execute("""SELECT 1 FROM artifacts WHERE path=? UNION ALL
            SELECT 1 FROM observation_artifacts WHERE path=?""", (visible, visible)).fetchone():
            raise IntegrityError("semantic visible note has conflicting artifact ownership")
    else:
        old = accepted
        _ensure_unowned(library, hidden)
    return visible, hidden, old


def _render(library: Library, collection: str, document_id: str, version_id: str,
            accepted: bytes, *, tweet_presentation: bool=True,
            matched: list[bool] | None = None) -> tuple[bytes, int | None, str | None]:
    rendered = accepted
    if tweet_presentation:
        from .tweet_presentation import render_note
        rendered = render_note(library, version_id, accepted, matched=matched)
    actor = local_collection_actor(library.db, collection)
    reg = SemanticRegistry(library.db)
    result = reg.classification(actor, collection, document_id, include_previous=True)
    if result is None:
        kind = library.db.execute("SELECT kind FROM versions WHERE id=?", (version_id,)).fetchone()
        if kind is None or kind[0] != "tweet":
            raise Conflict("current source version has no semantic classification")
        if len(rendered) > len(accepted) + MAX_ENRICHMENT_GROWTH:
            raise CoreError("note presentation exceeds growth budget")
        return rendered, None, None
    revision, taxonomy = reg.taxonomy(actor, collection)
    job = library.db.execute("""SELECT job_id FROM semantic_classifications
        WHERE collection=? AND document_id=? AND version_id=?""",
        (collection, document_id, result.version_id)).fetchone()[0]
    data = render_enrichment(rendered, result, taxonomy, include_summary=result.version_id==version_id)
    if len(data) > len(accepted) + MAX_ENRICHMENT_GROWTH:
        raise CoreError("semantic frontmatter exceeds enrichment budget")
    return data, revision, job


def _start(library: Library, collection: str, document_id: str, version_id: str,
           accepted: dict, old: dict, hidden: str, new: dict, *,
           mode: str, revision: int | None, job_id: str | None) -> None:
    op = uuid4().hex
    displaced = PurePosixPath(old["path"]).with_name(".semantic-" + op + ".md").as_posix()
    _ensure_unowned(library, displaced)
    plan = {"mode": mode, "accepted": accepted, "old": old, "hidden": hidden,
            "new": new, "displaced": displaced, "taxonomy_revision": revision, "job_id": job_id}
    if mode=="publish":
        from .tweet_presentation import PRESENTATION_VERSION
        plan["tweet_presentation"]=PRESENTATION_VERSION
    with library.db:
        library.db.execute("""INSERT INTO semantic_note_intents
            VALUES (?,?,?,?,?,'pending',?)""",
            (collection, document_id, version_id, op, fingerprint(plan),
             json.dumps(plan, sort_keys=True, ensure_ascii=True)))
    _finish(library, library.db.execute("""SELECT * FROM semantic_note_intents
        WHERE collection=? AND document_id=?""", (collection, document_id)).fetchone())


def _cleanup(library: Library, intent, plan: dict) -> None:
    # The registry already points to the new exact bytes. Never remove a
    # changed displaced file or a newly edited immutable snapshot.
    _verify(library, plan["new"])
    if plan["mode"] == "publish":
        _verify(library, {**plan["accepted"], "path": plan["hidden"]})
    entry = {**plan["old"], "path": plan["displaced"]}
    path = library._path(entry["path"])
    if os.path.lexists(path):
        _verify(library, entry)
        path.unlink()
        fsync_dir(path.parent)
    if plan["mode"] == "restore":
        entry = {**plan["accepted"], "path": plan["hidden"]}
        path = library._path(entry["path"])
        if os.path.lexists(path):
            _verify(library, entry)
            path.unlink()
            fsync_dir(path.parent)
    with library.db:
        library.db.execute("DELETE FROM semantic_note_intents WHERE collection=? AND document_id=? AND id=?",
                           (intent["collection"], intent["document_id"], intent["id"]))


def _finish(library: Library, intent) -> None:
    collection, document_id, version_id = (intent[k] for k in ("collection", "document_id", "version_id"))
    require_collection_writable(library.db, collection)
    plan = json.loads(intent["plan"])
    if fingerprint(plan) != intent["digest"]:
        raise IntegrityError("semantic projection intent digest mismatch")
    if intent["phase"] == "cleanup":
        _cleanup(library, intent, plan)
        return
    accepted = _accepted(library.db, collection, document_id, version_id)
    if accepted != plan["accepted"]:
        raise IntegrityError("accepted manifest changed during semantic publication")
    hidden = library._path(plan["hidden"])
    visible = library._path(plan["old"]["path"])
    displaced = library._path(plan["displaced"])
    snapshot = {**accepted, "path": plan["hidden"]}
    old_at_displaced = {**plan["old"], "path": plan["displaced"]}
    if not os.path.lexists(hidden):
        if accepted["path"] != plan["old"]["path"] or os.path.lexists(displaced):
            raise IntegrityError("semantic operation lost accepted snapshot")
        write_new(hidden, _verify(library, accepted))
    original = _verify(library, snapshot)
    if plan["mode"] == "publish":
        # Pre-upgrade pending intents must recover with their original
        # renderer, rather than fail because the presentation changed.
        from .tweet_presentation import PRESENTATION_VERSION
        data, revision, job = _render(library, collection, document_id, version_id, original,
            tweet_presentation=plan.get("tweet_presentation")==PRESENTATION_VERSION)
        if (revision, job) != (plan["taxonomy_revision"], plan["job_id"]):
            raise IntegrityError("semantic classification changed during publication")
    elif plan["mode"] == "restore":
        data = original
    else:
        raise IntegrityError("invalid semantic note intent mode")
    if _manifest(plan["new"]["path"], data) != plan["new"]:
        raise IntegrityError("semantic note output no longer matches intent")
    if not os.path.lexists(displaced):
        _verify(library, plan["old"])
        # Preserve the old inode rather than overwriting unknown external
        # edits. As in Library._archive_previous, verify after the move.
        os.rename(visible, displaced)
        fsync_dir(visible.parent)
    _verify(library, old_at_displaced)
    if not os.path.lexists(visible):
        write_new(visible, data)
    _verify(library, plan["new"])
    _verify(library, snapshot)
    db = library.db
    with db:
        if plan["mode"] == "publish":
            changed = db.execute("""UPDATE artifacts SET path=?
                WHERE version_id=? AND role='markdown' AND name='document.md'
                AND path=? AND sha256=? AND size=?""",
                (plan["hidden"], version_id, accepted["path"], accepted["sha256"], accepted["size"])).rowcount
            if changed != 1:
                raise IntegrityError("semantic publication lost accepted artifact")
            db.execute("""INSERT INTO semantic_note_projections VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(collection,document_id) DO UPDATE SET version_id=excluded.version_id,
                path=excluded.path,sha256=excluded.sha256,size=excluded.size,
                taxonomy_revision=excluded.taxonomy_revision,job_id=excluded.job_id""",
                (collection, document_id, version_id, plan["new"]["path"], plan["new"]["sha256"],
                 plan["new"]["size"], plan["taxonomy_revision"], plan["job_id"]))
        else:
            changed = db.execute("""UPDATE artifacts SET path=?
                WHERE version_id=? AND role='markdown' AND name='document.md'
                AND path=? AND sha256=? AND size=?""",
                (plan["new"]["path"], version_id, accepted["path"], accepted["sha256"], accepted["size"])).rowcount
            if changed != 1:
                raise IntegrityError("semantic restoration lost accepted artifact")
            db.execute("DELETE FROM semantic_note_projections WHERE collection=? AND document_id=?",
                       (collection, document_id))
        db.execute("UPDATE semantic_note_intents SET phase='cleanup' WHERE collection=? AND document_id=?",
                   (collection, document_id))
    _cleanup(library, intent, plan)


def check_publishable(library: Library, actor: Actor, collection: str, document_id: str,
                      version_id: str, *, raw: bytes | None = None) -> None:
    """Read-only verification of the local prerequisites for enrichment.

    No claim, model call, recovery or file mutation. For an unclassified
    source, use a synthetic summary solely to exercise the real renderer.
    Actual model-generated content is still validated at commit/publication.
    """
    actor.require(collection, save=True)
    if not actor.can_manage_identity:
        raise CoreError("semantic note publication is not authorized")
    accepted = _accepted(library.db, collection, document_id, version_id)
    projection = _projection(library.db, collection, document_id)
    _, _, old = _context(library, collection, document_id, version_id, accepted, projection)
    if raw is None:
        raw = _verify(library, accepted)
    elif len(raw) != accepted["size"] or sha256(raw) != accepted["sha256"]:
        raise IntegrityError("accepted Markdown changed before publication check")
    if projection:
        _verify(library, old)
    if library.db.execute("""SELECT 1 FROM semantic_classifications
            WHERE collection=? AND document_id=? AND version_id=?""",
            (collection, document_id, version_id)).fetchone():
        _render(library, collection, document_id, version_id, raw)
        return
    # Exercise the same presentation and frontmatter code used at publication.
    from .tweet_presentation import render_note
    rendered = render_enrichment(render_note(library, version_id, raw),
                                 Classification(version_id, (), "Publication preflight."), Taxonomy(()))
    if len(rendered) > len(raw) + MAX_ENRICHMENT_GROWTH:
        raise CoreError("semantic frontmatter exceeds enrichment budget")


def publish(library: Library, actor: Actor, collection: str, document_id: str,
            expected_version: str) -> dict:
    actor.require(collection, save=True)
    if not actor.can_manage_identity:
        raise CoreError("semantic note publication is not authorized")
    library.recover()
    return _publish_settled(library, actor, collection, document_id, expected_version)


def republish_revision(library: Library, collection: str, document_id: str, version_id: str) -> None:
    """Best effort after Save. The regular publication queue owns retries."""
    import logging
    try:
        _publish_settled(library,local_collection_actor(library.db,collection),collection,document_id,version_id)
    except (CoreError,OSError,ValueError) as exc:
        logging.getLogger(__name__).warning(
            "Document %s saved with tags retained in Library. Note publication failed (%s). "
            "Retry pending publication in Indexing.", document_id, exc)


def _publish_settled(library: Library, actor: Actor, collection: str, document_id: str,
                     expected_version: str) -> dict:
    """Publish deterministic presentation and optional classification metadata.

    Explicit trusted operation; not part of Save, delivery or model execution.
    """
    actor.require(collection, save=True)
    if not actor.can_manage_identity:
        raise CoreError("semantic note publication is not authorized")
    library.require_promotion_fence(collection)
    accepted = _accepted(library.db, collection, document_id, expected_version)
    projection = _projection(library.db, collection, document_id)
    visible, hidden, old = _context(library, collection, document_id, expected_version, accepted, projection)
    raw = _verify(library, accepted)
    _verify(library, old)
    matched: list[bool] = []
    data, revision, job = _render(library, collection, document_id, expected_version, raw, matched=matched)
    result = {"document_id": document_id, "version_id": expected_version, "path": visible,
              "presentation_matched": bool(matched)}
    new = _manifest(visible, data)
    # No presentation change and no classification: do not create a redundant
    # hidden snapshot or a projection that merely duplicates accepted bytes.
    if not projection and revision is None and raw == data:
        return {**result, "changed": False}
    if projection and old == new:
        # Taxonomy definitions and unrelated memberships may have changed;
        # do not touch already identical bytes or emit redundant filesystem work.
        with library.db:
            library.db.execute("""UPDATE semantic_note_projections SET taxonomy_revision=?,job_id=?
                WHERE collection=? AND document_id=?""", (revision, job, collection, document_id))
        return {**result, "changed": False}
    _start(library, collection, document_id, expected_version, accepted, old, hidden, new,
           mode="publish", revision=revision, job_id=job)
    return {**result, "changed": True}


def restore_current(library: Library, collection: str, document_id: str, expected_version: str) -> bool:
    """Internal lifecycle helper; caller already holds authorized writer scope.

    Restore the accepted note at its original path before a source revision or
    withdrawal. This is not a new source revision and does not affect delivery.
    """
    projection = _projection(library.db, collection, document_id)
    if projection is None:
        return False
    require_collection_writable(library.db, collection)
    accepted = _accepted(library.db, collection, document_id, expected_version)
    visible, hidden, old = _context(library, collection, document_id, expected_version, accepted, projection)
    raw = _verify(library, accepted)
    _verify(library, old)
    _start(library, collection, document_id, expected_version, accepted, old, hidden,
           _manifest(visible, raw), mode="restore", revision=None, job_id=None)
    return True


def recover(library: Library) -> None:
    for intent in library.db.execute("SELECT * FROM semantic_note_intents ORDER BY id").fetchall():
        _finish(library, intent)


def visible_path(library: Library, collection: str, document_id: str, version_id: str,
                 accepted_path: str) -> str:
    """Resolve the user-facing note path without confusing its digest with evidence."""
    row = library.db.execute("""SELECT p.path,p.sha256,p.size
        FROM semantic_note_projections p JOIN documents s ON (s.collection,s.id)=(p.collection,p.document_id)
        WHERE p.collection=? AND p.document_id=? AND p.version_id=?
        AND s.current_version_id=p.version_id AND s.visibility='active'""",
        (collection, document_id, version_id)).fetchone()
    if row is None:
        return accepted_path
    _verify(library, _entry(row))
    return row["path"]
