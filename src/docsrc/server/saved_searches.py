"""Owner-only searches and filter prompts stored atomically in private installation state."""
import hashlib
import json
import os
from urllib.parse import parse_qs

from pydantic import Field

from docsrc.core.collections import require_collection_writable, validate_collection_id
from .auth import AuthorizationError
from docsrc.core.commands import Conflict
from docsrc.core.filesystem import fsync_dir, read_regular
from docsrc.core.source_preferences import LIMIT, write_preferences
from .capture import Strict


class View(Strict):
    name: str = Field(min_length=1,max_length=60)
    hash: str


class Save(Strict):
    revision: str
    views: list[View]


class Prompt(Strict):
    name: str = Field(min_length=1,max_length=60)
    prompt: str = Field(min_length=1,max_length=4096)


class SavePrompts(Strict):
    revision: str
    prompts: list[Prompt]


def preferences(lib, actor, collection: str, update: Save | SavePrompts | None = None, *, prompts=False) -> dict:
    actor.require(collection)
    kind,key=("prompts","prompts") if prompts else ("searches","views")
    if not actor.can_manage_identity or not actor.can_review:
        raise AuthorizationError(f"Saved {kind} require owner access")
    path = lib.installation.state / ("saved-"+kind+"-"+validate_collection_id(collection)+".json")
    data = read_regular(path,LIMIT) if os.path.lexists(path) else b"[]"
    if update is not None:
        require_collection_writable(lib.db,collection)
        if update.revision != hashlib.sha256(data).hexdigest():
            raise Conflict(f"Saved {kind} changed. Reload and try again.")
        names = set()
        entries=getattr(update,key)
        for entry in entries:
            if isinstance(entry,View):
                params = parse_qs(entry.hash.removeprefix("#"),keep_blank_values=True)
                if (not entry.hash.startswith("#") or params.get("collection") != [collection]
                        or params.get("page") not in (["library-page"],["staging-page"])):
                    raise ValueError("Invalid saved search collection or page")
            elif not entry.prompt.strip():
                raise ValueError("Enter a filter prompt")
            name=entry.name.strip().casefold()
            if not name or name in names:
                raise ValueError(f"Saved {kind} require unique, nonempty names")
            names.add(name)
        data = json.dumps([v.model_dump() for v in entries],ensure_ascii=False).encode()
        if len(data)>LIMIT:
            raise ValueError(f"Saved {kind} exceed the collection preference size limit")
        if entries:
            write_preferences(path,data)
        elif os.path.lexists(path):
            path.unlink()
            fsync_dir(path.parent)
    return {"revision":hashlib.sha256(data).hexdigest(),key:json.loads(data)}
