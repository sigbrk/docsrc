"""Per-user local CLI selection. No credentials or collection display names."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile

from .collections import collection_names, list_collections, validate_collection_id
from .commands import CoreError
from .filesystem import fsync_dir, read_regular


def path() -> Path:
    root = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    if not root.is_absolute():
        root = Path.home() / ".config"
    return root / "docsrc" / "config.json"


def read() -> dict | None:
    target = path()
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise CoreError(f"Unsafe Docsrc defaults at {target}. Check owner and permissions.")
    try:
        data = json.loads(read_regular(target, 16384))
        if (not isinstance(data, dict) or not Path(data["state"]).is_absolute()
                or not isinstance(data["installation_id"], str) or not data["installation_id"]):
            raise ValueError
        if data.get("collection") is not None:
            validate_collection_id(data["collection"])
        return data
    except (KeyError, TypeError, ValueError, CoreError) as exc:
        raise CoreError(f"Invalid defaults at {target}. Run doc config clear-defaults or select an "
                        "existing installation with doc --installation PATH config use.") from exc


def verify(data: dict, *, timeout: float = 2) -> None:
    # Check identity before any command, including init, migration and cleanup
    # recovery. Those cannot require the current schema or a normal snapshot.
    state = Path(data["state"])
    registry = state / "registry.sqlite3"
    try:
        if state.is_symlink() or registry.is_symlink() or not registry.is_file():
            raise ValueError("missing registry or unexpected symlink")
        with closing(sqlite3.connect(registry.as_uri()+"?mode=ro", uri=True, timeout=timeout)) as db:
            row = db.execute("SELECT id FROM installation WHERE singleton=1 AND bound=1").fetchone()
            if not row or row[0] != data["installation_id"]:
                raise ValueError("installation ID mismatch")
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise CoreError(f"Cannot verify saved installation at {state} ({exc}). "
                        "Check the path or run doc --installation PATH config use.") from exc


def save(installation, collection: str | None, *, first=False) -> dict:
    target = path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = {"installation_id": installation.id, "state": str(installation.state), "collection": collection}
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".defaults-")
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as stream:
            json.dump(data,stream,indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if first:
            try:
                os.link(name,target)
            except FileExistsError:
                return data
        else:
            os.replace(name,target)
        fsync_dir(target.parent)
    finally:
        Path(name).unlink(missing_ok=True)
    return data


def use(state: Path, collection: str | None, *, first=False) -> dict:
    from .installation import open_read_snapshot
    if not (state.expanduser() / "registry.sqlite3").is_file():
        raise CoreError(f"No registry at {state}. Copy State directory from Settings → Credentials → "
                        "Installation → Paths and installation ID, then run doc --installation PATH config use.")
    with open_read_snapshot(state) as (installation, db):
        ids = frozenset(list_collections(db))
        if collection is None:
            collection = next(iter(ids)) if len(ids)==1 else None
        elif collection not in ids:
            matches = [key for key,name in collection_names(db,ids).items()
                       if name.casefold()==collection.casefold()]
            if len(matches)!=1:
                raise CoreError("Unknown or ambiguous default collection. Choose an ID from doc collections list.")
            collection = matches[0]
        return save(installation, collection, first=first)
