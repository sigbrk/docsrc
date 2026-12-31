"""Collection selection for the trusted local operator.

The local OS user owns the installation. Never use local_collection_actor
to elevate an HTTP or consumer credential; those require explicit grants.
"""
from __future__ import annotations

from dataclasses import replace
import errno
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import TYPE_CHECKING
from unicodedata import category, normalize
from uuid import UUID, uuid4

from .commands import Actor, Conflict, CoreError, IntegrityError, LOCAL_OWNER
from .filesystem import checked_dir, fsync_dir

if TYPE_CHECKING:
    from .library import Library

_COLLECTION_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def list_collections(db: sqlite3.Connection) -> list[str]:
    """Only for the installation owner, not untrusted API clients."""
    return [row[0] for row in db.execute("SELECT id FROM collections ORDER BY id")]


COLLECTION_NAME_LIMIT = 128


def normalize_collection_name(value: str) -> str:
    name = value.strip()
    if (not 1 <= len(name) <= COLLECTION_NAME_LIMIT
            or any(category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in name)):
        raise ValueError(f"Enter a single-line collection name of 1 to {COLLECTION_NAME_LIMIT} characters.")
    return name


def collection_names(db: sqlite3.Connection, allowed: frozenset[str]) -> dict[str, str]:
    """Explicit display names, scoped to the caller's collection IDs."""
    return {row[0]: row[1] for row in db.execute("SELECT collection,display_name FROM collection_names ORDER BY collection")
            if row[0] in allowed}


def collection_name(db: sqlite3.Connection, actor: Actor, collection: str) -> dict:
    actor.require(collection)
    row = db.execute("SELECT display_name,revision FROM collection_names WHERE collection=?", (collection,)).fetchone()
    return {"id": collection, "display_name": row[0] if row else collection, "revision": row[1] if row else 0}


def rename_collection(db: sqlite3.Connection, actor: Actor, collection: str, display_name: str, *,
                      expected_revision: int | None = None) -> dict:
    """Change a label under the installation writer without rekeying anything."""
    actor.require(collection, save=True)
    if not actor.can_manage_identity:
        raise CoreError("collection rename requires an owner")
    name = normalize_collection_name(display_name)
    with db:
        require_collection_writable(db, collection)
        current = collection_name(db, actor, collection)
        if expected_revision is not None and current["revision"] != expected_revision:
            raise Conflict("The collection name changed. Reopen Rename collection to load the current name.")
        if name == current["display_name"]:
            return current
        revision = current["revision"] + 1
        db.execute("""INSERT INTO collection_names VALUES (?,?,?)
            ON CONFLICT(collection) DO UPDATE SET display_name=excluded.display_name,revision=excluded.revision""",
                   (collection, name, revision))
    return {"id": collection, "display_name": name, "revision": revision}


def validate_collection_id(collection: str) -> str:
    if not _COLLECTION_ID.fullmatch(collection):
        raise CoreError("collection ID must be 1-64 lowercase ASCII letters, digits, underscores or hyphens, starting with a letter or digit")
    return collection


def validate_vault_folder(name: str) -> str:
    if not _COLLECTION_ID.fullmatch(name):
        raise ValueError("Use a vault folder name of 1–64 lowercase letters, digits, underscores or hyphens, starting with a letter or digit.")
    return name


def default_vault_folder(display_name: str, fallback: str) -> str:
    ascii_name = normalize("NFKD", display_name.casefold()).encode("ascii", "ignore").decode("ascii")
    folder = re.sub(r"[^a-z0-9_-]+", "-", ascii_name).strip("-_")[:64].rstrip("-_")
    return folder or fallback


def storage_key(db: sqlite3.Connection, collection: str) -> str:
    row = db.execute("SELECT storage_key FROM collection_storage WHERE collection=?", (collection,)).fetchone()
    return validate_collection_id(row[0] if row else collection)


def storage_keys(db: sqlite3.Connection) -> dict[str, str]:
    keys = {row[0]: validate_collection_id(row[1]) for row in db.execute("""SELECT c.id,coalesce(s.storage_key,c.id)
        FROM collections c LEFT JOIN collection_storage s ON s.collection=c.id ORDER BY c.id""")}
    if len(set(keys.values())) != len(keys):
        raise IntegrityError("collections have overlapping managed storage keys")
    return keys


def select_collection(allowed: frozenset[str], explicit: str | None = None, *,
                      library: Path | None = None, cwd: Path | None = None,
                      db: sqlite3.Connection | None = None, fallback: str | None = None) -> str:
    """Resolve a destination without guessing between authorized collections."""
    if explicit is not None:
        if explicit not in allowed:
            raise CoreError("unknown or unauthorized collection")
        return explicit
    if library is not None and cwd is not None:
        # Resolve actual paths rather than infer from a similarly named
        # directory outside the bound library (including symlink aliases).
        try:
            parts = cwd.resolve(strict=True).relative_to(library.resolve(strict=True)).parts
        except (ValueError, OSError):
            parts = ()
        if parts:
            keys = storage_keys(db) if db is not None else {key: key for key in allowed}
            for collection in allowed:
                if keys.get(collection) == parts[0]:
                    return collection
    if fallback is not None:
        if fallback not in allowed:
            raise CoreError("Saved collection is unavailable. Choose another with doc --collection ID config use.")
        return fallback
    if len(allowed) == 1:
        return next(iter(allowed))
    raise CoreError("select a collection explicitly; available: " + ", ".join(sorted(allowed)))


def local_installation_actor(db: sqlite3.Connection) -> Actor:
    """All registered collections, for trusted installation-wide operations."""
    return replace(LOCAL_OWNER, collections=frozenset(list_collections(db)))


def create_collection(db: sqlite3.Connection, collection: str, *, library: Path | None = None) -> str:
    """Idempotently create an empty domain collection under writer authority."""
    validate_collection_id(collection)
    keys = storage_keys(db)
    if collection not in keys and collection in keys.values():
        raise Conflict("another collection already owns that managed folder")
    if library is not None:
        checked_dir(library / keys.get(collection, collection), create=True)
    with db:
        db.execute("INSERT INTO collections(id) VALUES (?) ON CONFLICT(id) DO NOTHING", (collection,))
    return collection


def create_named_collection(db: sqlite3.Connection, display_name: str, *, library: Path,
                            request_id: UUID | None = None) -> str:
    """Register a dashboard collection with a stable ID and a separate vault folder."""
    name = normalize_collection_name(display_name)
    ident = str(request_id or uuid4())
    existing = db.execute("""SELECT n.display_name FROM collections c
        LEFT JOIN collection_names n ON n.collection=c.id WHERE c.id=?""", (ident,)).fetchone()
    if existing:
        if existing[0] != name:
            raise Conflict("This collection ID is already registered under a different name.")
        return ident

    keys = storage_keys(db)
    folder = default_vault_folder(name, ident)
    if folder in keys.values() or (library / folder).exists() or (library / folder).is_symlink():
        folder = ident
    if folder in keys.values():
        raise Conflict("Another collection already owns that managed folder.")
    checked_dir(library / folder, create=True)
    with db:
        db.execute("INSERT INTO collections(id) VALUES (?)", (ident,))
        db.execute("INSERT INTO collection_names VALUES (?,?,1)", (ident, name))
        db.execute("INSERT INTO collection_storage VALUES (?,?)", (ident, folder))
    return ident


def local_collection_actor(db: sqlite3.Connection, collection: str) -> Actor:
    """Select exactly one existing collection for trusted local CLI execution."""
    if not _COLLECTION_ID.fullmatch(collection) or not db.execute(
        "SELECT 1 FROM collections WHERE id=?", (collection,)
    ).fetchone():
        raise CoreError("unknown or invalid collection")
    return replace(LOCAL_OWNER, collections=frozenset({collection}))


def require_collection_writable(db: sqlite3.Connection, collection: str) -> None:
    """Fail before provider calls, file writes or lifecycle changes."""
    row = db.execute("""SELECT t.state FROM collections c LEFT JOIN collection_transfers t ON t.collection=c.id
        WHERE c.id=?""", (collection,)).fetchone()
    if row is None:
        raise Conflict("collection no longer exists")
    if row[0] is not None:
        raise Conflict("collection is read-only during or after transfer")


class CollectionDeleteBlocked(Conflict):
    """A collection has dependent state or changed before deletion."""


def _delete_blocker(library: Library, collection: str, keys: dict[str, str], transfer: str | None) -> str | None:
    from .author_aliases import rule_path
    from .author_views import _manifest_path
    from .collection_transfer import DIRECT
    from .semantic_diagnostics import _path as diagnostics_path
    from .semantic_schedule import _manual_config_path
    from .source_preferences import _path as preferences_path
    from .staging import overflow_policy_path

    if transfer:
        return "This collection has a transfer record."
    if len(keys) == 1:
        return "Keep at least one collection in this installation."
    named_blockers = {
        "documents": "This collection has saved or withdrawn documents.",
        "stage_candidates": "This collection has staging items or history.",
        "connector_instances": "This collection has configured connectors.",
        "consumer_subscriptions": "This collection has consumer subscriptions.",
        "delivery_events": "This collection has delivery history.",
        "service_credentials": "This collection has capture or reader credentials.",
    }
    for table in (*named_blockers, *DIRECT):
        if table in {"collection_names", "collection_storage"}:
            continue
        if library.db.execute(f"SELECT 1 FROM {table} WHERE collection=? LIMIT 1", (collection,)).fetchone():
            return named_blockers.get(table, "This collection has retained history or settings.")

    state = library.installation.state
    root = library.installation.library
    folder = root / keys[collection]
    from .git_backup import settings as git_settings
    if any(target.collection==collection for target in git_settings(state).targets):
        return "Remove this collection’s Git destinations in Settings → Storage first."
    if os.path.lexists(state / ("saved-searches-"+collection+".json")):
        return "Delete this collection's saved searches before removing the collection."
    if os.path.lexists(state / ("saved-prompts-"+collection+".json")):
        return "Delete this collection's saved filter prompts before removing the collection."
    for path in (rule_path(state, collection), _manifest_path(library, collection),
                 diagnostics_path(library, collection), _manual_config_path(state, collection),
                 preferences_path(library, collection), overflow_policy_path(state, collection),
                 root / ".docsrc" / "assets" / keys[collection]):
        if os.path.lexists(path):
            return "This collection has retained files or settings."
    try:
        folder_info = folder.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(folder_info.st_mode):
        return "The collection's vault path is not a regular folder."
    with os.scandir(folder) as entries:
        if next(entries, None) is not None:
            return "The collection's vault folder still contains files or folders."
    for key in keys.values():
        if key == keys[collection]:
            continue
        try:
            if os.path.samestat(folder_info, (root / key).stat()):
                return "Another collection shares this vault folder."
        except FileNotFoundError:
            continue
    return None


def collection_inventory(library: Library, actor: Actor) -> list[dict]:
    from .collection_transfer import _check_tables
    from .status import navigation_counts

    db = library.db
    _check_tables(db)
    keys = storage_keys(db)
    transfers = dict(db.execute("SELECT collection,state FROM collection_transfers"))
    return [{**collection_name(db, actor, ident), **navigation_counts(library, actor, ident),
             "vault_folder": keys[ident], "transfer_state": transfers.get(ident),
             "delete_blocker": _delete_blocker(library, ident, keys, transfers.get(ident))}
            for ident in sorted(actor.collections)]


def delete_empty_collection(library: Library, actor: Actor, collection: str, *, revision: int) -> None:
    from .collection_transfer import _check_tables

    actor.require(collection, save=True)
    if not actor.can_manage_identity or not actor.can_review:
        raise CoreError("collection deletion requires an owner")
    db = library.db
    removed = False
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            _check_tables(db)
            if collection_name(db, actor, collection)["revision"] != revision:
                raise CollectionDeleteBlocked("The collection name changed. Refresh the collection list and try again.")
            keys = storage_keys(db)
            if collection not in keys:
                raise CollectionDeleteBlocked("The collection no longer exists.")
            transfer = db.execute("SELECT state FROM collection_transfers WHERE collection=?", (collection,)).fetchone()
            if blocker := _delete_blocker(library, collection, keys, transfer[0] if transfer else None):
                raise CollectionDeleteBlocked(blocker)
            require_collection_writable(db, collection)
            for table in ("collection_names", "collection_storage"):
                db.execute(f"DELETE FROM {table} WHERE collection=?", (collection,))
            db.execute("DELETE FROM collections WHERE id=?", (collection,))
            folder = library.installation.library / keys[collection]
            try:
                folder.rmdir()
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    raise CollectionDeleteBlocked("The collection's vault folder now contains files or folders.") from exc
                raise
            else:
                removed = True
                fsync_dir(folder.parent)
    except Exception:
        if removed:
            checked_dir(folder, create=True)
        raise
