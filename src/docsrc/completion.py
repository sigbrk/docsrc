"""Shell registration and bounded, local-only completion data.

Never open the writer, run recovery, initialize an installation or call
a network provider during a completion request.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from os import environ
from pathlib import Path
import re
import sqlite3
import stat
import time

from argcomplete import ChoicesCompleter, DirectoriesCompleter, FilesCompleter
from argcomplete import autocomplete as _autocomplete, shellcode as _shellcode
from argcomplete.completers import SuppressCompleter

from .core.commands import CoreError
from .core.collections import select_collection
from .core.filesystem import read_regular
from .core.installation import default_state, local_defaults
from .core.schema import SCHEMA_VERSION

MAX_RESULTS = 100
MAX_REMOTE_STATE = 16 * 1024**2
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


files = FilesCompleter()
directories = DirectoriesCompleter()
choices = ChoicesCompleter


def autocomplete(parser: argparse.ArgumentParser) -> None:
    # Free-form strings, tokens, IDs and queries are not filenames. Only
    # explicitly designated path arguments invoke a file completer.
    _autocomplete(parser, default_completer=SuppressCompleter())


def shellcode(shell: str) -> str:
    return _shellcode(["doc"], shell=shell, use_defaults=False)


def _private_path(path: Path, *, directory: bool = False) -> bool:
    mode = path.lstat()
    predicate = stat.S_ISDIR if directory else stat.S_ISREG
    return (predicate(mode.st_mode) and mode.st_uid == os.getuid()
            and not mode.st_mode & 0o077)


def _state(args: argparse.Namespace) -> Path:
    return Path(getattr(args, "installation", None) or default_state()).expanduser().absolute()


def _profiles(args: argparse.Namespace) -> dict:
    root = _state(args)
    path = root / "remote-clients.json"
    if not _private_path(root, directory=True) or not _private_path(path):
        return {}
    value = json.loads(read_regular(path, MAX_REMOTE_STATE))
    profiles = value.get("profiles") if isinstance(value, dict) else None
    return profiles if isinstance(profiles, dict) else {}


def _matching(values, prefix: str) -> list[str]:
    return sorted({v for v in values if isinstance(v, str)
                   and v.startswith(prefix) and 0 < len(v.encode("utf-8")) <= 512
                   and all(ord(c) >= 32 and ord(c) != 127 for c in v)})[:MAX_RESULTS]


def destinations(prefix: str, parsed_args: argparse.Namespace, **_) -> list[str]:
    try:
        return _matching((k for k in _profiles(parsed_args) if _NAME.fullmatch(k)), prefix)
    except (CoreError, OSError, ValueError, TypeError):
        return []


def _query(args: argparse.Namespace, prefix: str, field: str) -> list[str]:
    # Remote commands must never consult an unrelated local registry.
    if getattr(args, "destination", None):
        if field != "collection":
            return []
        try:
            profile = _profiles(args).get(args.destination, {})
            value = profile.get("collection") if isinstance(profile, dict) else None
            return _matching([value], prefix)
        except (CoreError, OSError, ValueError, TypeError):
            return []
    try:
        root, fallback = ((_state(args),None) if getattr(args,"installation",None) else local_defaults(timeout=0.05))
        root = root.absolute()
        path = root / "registry.sqlite3"
        if not _private_path(root, directory=True) or not _private_path(path):
            return []
        deadline = time.monotonic() + 0.10
        # mode=ro sees committed WAL data; never use immutable=1 to bypass WAL.
        # SQLite can maintain its ordinary WAL read-side coordination files.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                return []
            if field == "collection":
                rows = db.execute(
                    "SELECT id FROM collections WHERE substr(id,1,length(?))=? ORDER BY id LIMIT ?",
                    (prefix, prefix, MAX_RESULTS))
                return _matching((r[0] for r in rows), prefix)
            bound = db.execute("SELECT library FROM installation WHERE singleton=1 AND bound=1").fetchone()
            if bound is None:
                return []
            allowed = frozenset(r[0] for r in db.execute("SELECT id FROM collections"))
            selected = select_collection(allowed, getattr(args, "collection", None),
                                         library=Path(bound[0]), cwd=Path.cwd(), db=db, fallback=fallback)
            if field == "author":
                sql = """SELECT DISTINCT a.author_key FROM library_authors a JOIN documents s ON s.id=a.document_id
                         WHERE s.collection=? AND s.visibility='active'
                           AND substr(a.author_key,1,length(?))=? ORDER BY a.author_key LIMIT ?"""
                # Author keys omit leading @. Support both common spellings.
                stem = prefix.removeprefix("@")
                rows = db.execute(sql, (selected, stem, stem, MAX_RESULTS))
                return _matching((("@" if prefix.startswith("@") else "")+r[0] for r in rows), prefix)
            if field == "tag":
                # The index and configured vocabulary are both useful when
                # adding documents. SQL parameters are data, never code.
                sql = """SELECT tag FROM (
                         SELECT t.tag FROM library_tags t JOIN documents s ON s.id=t.document_id
                         WHERE s.collection=? AND s.visibility='active'
                         UNION SELECT tag FROM path_tag_vocabulary WHERE collection=?)
                         WHERE substr(tag,1,length(?))=? ORDER BY tag LIMIT ?"""
                rows = db.execute(sql,(selected, selected, prefix, prefix, MAX_RESULTS))
                return _matching((r[0] for r in rows), prefix)
    except (CoreError, OSError, sqlite3.Error, ValueError, TypeError):
        # A fresh or locked installation must not break normal tab completion.
        return []
    return []


def collections(prefix: str, parsed_args: argparse.Namespace, **_) -> list[str]:
    return _query(parsed_args, prefix, "collection")


def authors(prefix: str, parsed_args: argparse.Namespace, **_) -> list[str]:
    return _query(parsed_args, prefix, "author")


def tags(prefix: str, parsed_args: argparse.Namespace, **_) -> list[str]:
    return _query(parsed_args, prefix, "tag")
