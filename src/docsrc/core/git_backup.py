"""Installation-local Library publication settings and the single service worker."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import sqlite3
import time

from pydantic import BaseModel, ConfigDict, Field

from docsrc.export.corpus import sx_key
from .catalog import Catalog, Selection
from .collections import local_installation_actor, require_collection_writable, validate_collection_id
from .commands import ActionConflict, CoreError, IntegrityError
from .filesystem import read_regular
from .git_publish import PublishError, publish, validate_remote
from .io_steps import IO
from .installation import Installation
from .library import Library
from .models import fingerprint
from .source_preferences import LIMIT, write_preferences

logger = logging.getLogger(__name__)
MAX_MINUTES = 1440
DEFAULT_MINUTES = 5
SETTINGS = "git-library.json"


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid",strict=True,frozen=True)
    collection: str | None
    author: str | None
    query: str
    remote: str
    interval_minutes: int = Field(ge=1,le=MAX_MINUTES)
    commit: str | None = None
    last_push: str | None = None
    documents: int | None = None
    error: str | None = None

    @property
    def scope(self) -> tuple[str | None, str | None, str]:
        return self.collection,self.author,self.query

    @property
    def key(self) -> str:
        return fingerprint([self.scope,self.remote])


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid",strict=True)
    revision: int = Field(default=0,ge=0)
    targets: list[Target] = Field(default_factory=list)


def settings(state: Path) -> Settings:
    path = state/SETTINGS
    if not os.path.lexists(path):
        return Settings()
    try:
        value = Settings.model_validate_json(read_regular(path,LIMIT))
        for target in value.targets:
            validate_remote(target.remote)
            if target.collection is None and (target.author is not None or target.query):
                raise ValueError
            if target.collection is not None:
                validate_collection_id(target.collection)
            if target.author is not None and (target.author!=sx_key(target.author) or not target.author or target.query):
                raise ValueError
            if target.query and not target.query.strip():
                raise ValueError
        return value
    except (ValueError,CoreError) as exc:
        raise IntegrityError("Cannot load Git Library settings. Check git-library.json in private state.") from exc


def _save(state: Path, value: Settings) -> None:
    data = value.model_dump_json().encode()
    if len(data)>LIMIT:
        raise PublishError("Git Library preferences exceed the host preference size limit. Remove unused destinations.")
    write_preferences(state/SETTINGS,data)


def _check(installation: Installation, target: Target) -> Target:
    try:
        commit, count = publish(installation,target.key,target.remote,target.collection,target.author,target.query)
        return target.model_copy(update=dict(commit=commit,documents=count,
            error=None,last_push=datetime.now(timezone.utc).isoformat() if commit and commit!=target.commit else target.last_push))
    except PublishError as exc:
        message = str(exc)
    except IntegrityError:
        message = "Library verification failed. Check managed files with doc doctor --deep and reconcile the catalog."
    except (CoreError, ValueError, sqlite3.Error):
        message = "Cannot select Library notes. Check the search, collection transfer and unfinished operations."
    except OSError:
        message = "Cannot prepare the Git snapshot. Check private storage space and permissions."
    return target.model_copy(update={"error":message})


class Backups:
    def __init__(self):
        self.running: str | None = None
        self.due: dict[str,float] = {}
        self.checked: dict[str,str] = {}

    def status(self, state: Path) -> dict:
        value = settings(state)
        return {"revision":value.revision,"default_interval_minutes":DEFAULT_MINUTES,
                "max_interval_minutes":MAX_MINUTES,"targets":[
            dict(t.model_dump(),running=t.key==self.running,last_check=self.checked.get(t.key))
            for t in value.targets]}

    def change(self, lib: Library, collection: str | None, author: str | None, action: str,
               *, query: str = "", remote: str | None = None, interval_minutes: int = DEFAULT_MINUTES,
               revision: int | None = None) -> dict:
        state = lib.installation.state
        value = settings(state)
        if revision is not None and revision != value.revision:
            raise ActionConflict("Git destinations changed. Refresh before editing.")
        if author is not None:
            if not Selection(author=(author,)).author or query:
                raise PublishError("Choose one exact author key or a Library search.")
            author = sx_key(author)
        if query and not query.strip():
            raise PublishError("Enter a Library search.")
        query = query.strip()
        if collection is None and (author or query):
            raise PublishError("Choose a collection for a filtered repository.")
        existing = next((t for t in value.targets if t.scope==(collection,author,query)),None)
        if existing and existing.key==self.running:
            raise ActionConflict("A Git check is running for this destination. Retry when it finishes.")
        if action=="configure":
            if not remote:
                raise PublishError("Enter a Git SSH repository.")
            validate_remote(remote)
            if not 1<=interval_minutes<=MAX_MINUTES:
                raise PublishError(f"Choose an interval of 1–{MAX_MINUTES} minutes.")
            if any(t!=existing and t.remote==remote for t in value.targets):
                raise PublishError("Each selection needs a separate Git repository.")
            actor = local_installation_actor(lib.db)
            for name in ([collection] if collection is not None else actor.collections):
                require_collection_writable(lib.db,name)
            if collection and (author or query):
                try:
                    # Validate the same query the worker will execute. Never
                    # broaden an invalid or unresolved filter to all notes.
                    match = Catalog(lib).publication_manifest(actor,collection,author_key=author,query=query).fetchone()
                except (ValueError,CoreError,sqlite3.Error) as exc:
                    raise PublishError("Check the search in Library and reconcile any missing catalog entries.") from exc
                if author and not match and not existing:
                    raise PublishError("Choose a saved author. Use the exact author_key from doc library authors.")
            if existing and existing.remote==remote:
                item = existing.model_copy(update=dict(interval_minutes=interval_minutes))
            else:
                item = Target(collection=collection,author=author,query=query,remote=remote,interval_minutes=interval_minutes)
            value.targets = [t for t in value.targets if t!=existing]+[item]
            self.due.pop(item.key,None)
            self.checked.pop(item.key,None)
        elif not existing:
            raise PublishError("No Git destination is configured for this selection.")
        elif action=="check":
            self.due.pop(existing.key,None)
            self.checked.pop(existing.key,None)
            return self.status(state)
        elif action=="remove":
            value.targets.remove(existing)
        else:
            raise PublishError("Unknown Git setting.")
        value.revision += 1
        _save(state,value)
        if existing:
            self.due.pop(existing.key,None)
            self.checked.pop(existing.key,None)
        return self.status(state)

    def tick(self, lib: Library):
        installation = lib.installation
        if not os.path.lexists(installation.state/SETTINGS):
            return
        for target in settings(installation.state).targets:
            if time.monotonic()<self.due.get(target.key,0):
                continue
            # Every yield gives other writer operations a turn, including
            # changes to other destinations. Recheck before starting each.
            if target not in settings(installation.state).targets:
                continue
            self.running = target.key
            try:
                result = yield IO(lambda: _check(installation,target))
                if result!=target:
                    value = settings(installation.state)
                    if target in value.targets:
                        value.targets[value.targets.index(target)] = result
                        _save(installation.state,value)
                    if result.error:
                        logger.warning("Git Library publication delayed. %s",result.error)
                    elif target.error:
                        logger.info("Git Library publication recovered")
                self.checked[target.key] = datetime.now(timezone.utc).isoformat()
            finally:
                self.due[target.key] = time.monotonic()+target.interval_minutes*60
                self.running = None
