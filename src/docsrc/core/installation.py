"""Private installation binding and one local writer authority."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from typing import Iterator
from uuid import uuid4

from .commands import Conflict, CoreError, IntegrityError, WriterActive
from .collections import validate_collection_id
from .filesystem import checked_dir, fsync_dir, read_regular, write_new
from .schema import SCHEMA, SCHEMA_VERSION
from .manual_media import installation_media


class InstallationNotInitialized(CoreError):
    def __init__(self):
        super().__init__("installation is not initialized; run doc init")


class RegistryVersionMismatch(CoreError):
    """Safe for service logs. Only include schema numbers and fixed guidance."""

    def __init__(self, version: int):
        if version > SCHEMA_VERSION:
            remedy = "Update the service executable to match the newer registry."
        elif version in (0, 14) or version < 13:
            remedy = "Verify the installation and registry backup before upgrading."
        else:
            remedy = ("Stop the service and run doc migrate --plan then doc migrate --apply "
                      "with the same installation and service account.")
        super().__init__(f"unsupported registry schema version {version} (expected {SCHEMA_VERSION}). {remedy}")


def default_state() -> Path:
    return local_defaults()[0]


def local_defaults(explicit: Path | None = None, *, timeout: float = 2) -> tuple[Path, str | None]:
    from . import defaults
    override = explicit or os.environ.get("DOCSRC_INSTALLATION")
    selected = Path(override).expanduser() if override else None
    saved = defaults.read()
    if saved and (selected is None or normalized_root(selected) == Path(saved["state"])):
        defaults.verify(saved, timeout=timeout)
        return Path(saved["state"]), saved.get("collection")
    return selected or platform_state(), None


def platform_state() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Docsrc"
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "docsrc"


def default_library() -> Path:
    return Path.home() / "Documents/Docsrc"


def normalized_root(path: Path) -> Path:
    path = path.expanduser()
    if path.is_symlink():
        raise Conflict("installation and library roots cannot be symlinks")
    return path.resolve()


def ensure_separate(state: Path, library: Path) -> None:
    if state == library or state in library.parents or library in state.parents:
        raise Conflict("state and library roots must not overlap")


@contextmanager
def writer_lock(state: Path) -> Iterator[None]:
    checked_dir(state)
    if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise CoreError("state directory must be private and owned by the current user")
    fd = os.open(state / "instance.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise IntegrityError("invalid installation lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WriterActive("installation writer is active; no competing local write") from exc
        yield
    finally:
        os.close(fd)


def connect(state: Path, *, create: bool = False) -> sqlite3.Connection:
    path = state / "registry.sqlite3"
    if create and not path.exists():
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
            fsync_dir(state)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise IntegrityError("registry is not a regular file")
    except FileNotFoundError as exc:
        raise InstallationNotInitialized() from exc
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if create and version == 0:
            db.executescript(SCHEMA)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            db.commit()
        elif version != SCHEMA_VERSION:
            raise RegistryVersionMismatch(version)
        return db
    except BaseException:
        db.close()
        raise


@dataclass(frozen=True)
class Installation:
    id: str
    state: Path
    library: Path

    @property
    def work(self) -> Path:
        return self.state / "work"

    @property
    def staging(self) -> Path:
        return self.state / "staging"

    @property
    def marker(self) -> Path:
        return self.library / ".docsrc/installation.json"

    def verify_binding(self) -> None:
        ensure_separate(self.state, self.library)
        checked_dir(self.library)
        checked_dir(self.library / ".docsrc")
        checked_dir(self.work)
        checked_dir(self.staging)
        if read_regular(self.marker, 4096) != marker_bytes(self.id):
            raise Conflict("library belongs to another installation")


def require_migration_ready(installation: Installation) -> None:
    """Fence ordinary CLI/service activity until vault adoption is verified."""
    pending = installation.state / "legacy-adoption-pending.json"
    complete = installation.state / "legacy-adoption-reference.json"
    legacy = installation.library / "reference/.ingest/index.sqlite"
    if os.path.lexists(pending) or (os.path.lexists(legacy) and not os.path.lexists(complete)):
        raise Conflict("legacy vault adoption is incomplete; use migrate-legacy --in-place")


def marker_bytes(id: str) -> bytes:
    return (json.dumps({"installation_id": id}, sort_keys=True) + "\n").encode()


def prevent_nested_libraries(library: Path) -> None:
    for parent in library.parents:
        if os.path.lexists(parent / ".docsrc/installation.json"):
            raise Conflict("library overlaps an existing managed root")
    for directory, dirs, _ in os.walk(library, followlinks=False):
        if Path(directory) != library and os.path.lexists(Path(directory) / ".docsrc/installation.json"):
            raise Conflict("library contains another managed root")
        dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(directory) / d).is_symlink()]


def initialize(state: Path, library: Path | None = None, *, collection: str | None = None) -> Installation:
    if collection is not None:
        validate_collection_id(collection)
    state = normalized_root(state)
    if library is not None:
        ensure_separate(state, normalized_root(library))
    for parent in state.parents:
        if os.path.lexists(parent / ".docsrc/installation.json"):
            raise Conflict("state directory cannot be inside a managed library")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with writer_lock(state):
        db = connect(state, create=True)
        try:
            row = db.execute("SELECT id, library, bound FROM installation WHERE singleton=1").fetchone()
            if row:
                chosen = normalized_root(Path(row["library"]))
                if library is not None and normalized_root(library) != chosen:
                    raise Conflict("installation already has a different library")
                installation = Installation(row["id"], state, chosen)
                if collection is not None and not db.execute("SELECT 1 FROM collections WHERE id=?", (collection,)).fetchone():
                    raise Conflict("installation already initialized; use collections create")
                if row["bound"]:
                    installation.verify_binding()
                    return installation
            else:
                chosen = normalized_root(library or default_library())
                ensure_separate(state, chosen)
                chosen.mkdir(parents=True, exist_ok=True)
                checked_dir(chosen)
                prevent_nested_libraries(chosen)
                if os.path.lexists(chosen / ".docsrc/installation.json"):
                    raise Conflict("library already belongs to an installation")
                installation = Installation(uuid4().hex, state, chosen)
                with db:
                    db.execute("INSERT INTO installation (singleton,id,library) VALUES (1, ?, ?)",
                               (installation.id, str(chosen)))
                    db.execute("INSERT INTO collections VALUES (?)", (collection or "reference",))
            ensure_separate(state, installation.library)
            checked_dir(installation.library)
            checked_dir(installation.library / ".docsrc", create=True)
            checked_dir(installation.work, create=True)
            checked_dir(installation.staging, create=True)
            if not os.path.lexists(installation.marker):
                try:
                    write_new(installation.marker, marker_bytes(installation.id))
                except FileExistsError:
                    pass
            installation.verify_binding()
            # Create the initial empty managed subtree as well as its registry
            # row, so cwd inference works even before the first accepted note.
            for initial in db.execute("SELECT id FROM collections"):
                checked_dir(installation.library / initial[0], create=True)
            with db:
                db.execute("UPDATE installation SET bound=1 WHERE singleton=1")
            return installation
        finally:
            db.close()


X_CLEANUP_JOURNAL = "x-cleanup.pending"


def _check_cleanup(state: Path) -> None:
    if os.path.lexists(state / X_CLEANUP_JOURNAL):
        raise Conflict("Interrupted X maintenance. Resume tools/clean_x_notices.py --all-collections --apply before starting Docsrc.")


@contextmanager
def open_installation(state: Path, *, resume_x_cleanup: bool = False) -> Iterator[tuple[Installation, sqlite3.Connection]]:
    state = normalized_root(state)
    if not state.is_dir():
        raise InstallationNotInitialized()
    with writer_lock(state):
        if not resume_x_cleanup:
            _check_cleanup(state)
        db = connect(state)
        try:
            row = db.execute("SELECT id, library, bound FROM installation WHERE singleton=1").fetchone()
            if row is None or not row["bound"]:
                raise InstallationNotInitialized()
            installation = Installation(row["id"], state, Path(row["library"]))
            installation.verify_binding()
            with installation_media(state):
                yield installation, db
        finally:
            db.close()


@contextmanager
def open_read_snapshot(state: Path) -> Iterator[tuple[Installation, sqlite3.Connection]]:
    """Read committed WAL metadata without acquiring or competing for the writer.

    No immutable mode (it would omit WAL commits), recovery, file mutation,
    registry initialization, or sharing of SQLite connections across threads.
    Callers must restrict themselves to read-only commands and not treat
    this as a consistent snapshot of concurrently replaced corpus files.
    """
    state=normalized_root(state)
    checked_dir(state)
    _check_cleanup(state)
    path=state/"registry.sqlite3"
    if state.stat().st_uid!=os.getuid() or state.stat().st_mode&0o077:
        raise CoreError("state directory must be private and owned by the current user")
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
        raise IntegrityError("registry must be a private regular file")
    db=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=2)
    db.row_factory=sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=2000")
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise RegistryVersionMismatch(version)
        row=db.execute("SELECT id,library,bound FROM installation WHERE singleton=1").fetchone()
        if row is None or not row["bound"]:
            raise InstallationNotInitialized()
        installation=Installation(row["id"],state,Path(row["library"]))
        installation.verify_binding()
        with installation_media(state):
            yield installation,db
    finally:
        db.close()
