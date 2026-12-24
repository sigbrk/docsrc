"""Owner-only search preferences stored atomically in private installation state."""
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


def preferences(lib, actor, collection: str, update: Save | None = None) -> dict:
    actor.require(collection)
    if not actor.can_manage_identity or not actor.can_review:
        raise AuthorizationError("Saved searches require owner access")
    path = lib.installation.state / ("saved-searches-"+validate_collection_id(collection)+".json")
    data = read_regular(path,LIMIT) if os.path.lexists(path) else b"[]"
    if update is not None:
        require_collection_writable(lib.db,collection)
        if update.revision != hashlib.sha256(data).hexdigest():
            raise Conflict("Saved searches changed. Reload and try again.")
        names = set()
        for view in update.views:
            params = parse_qs(view.hash.removeprefix("#"),keep_blank_values=True)
            if (not view.hash.startswith("#") or params.get("collection") != [collection]
                    or params.get("page") not in (["library-page"],["staging-page"])
                    or not view.name.strip() or view.name.casefold() in names):
                raise ValueError("Invalid collection, page or duplicate search name")
            names.add(view.name.casefold())
        data = json.dumps([v.model_dump() for v in update.views],ensure_ascii=False).encode()
        if len(data)>LIMIT:
            raise ValueError("Saved searches exceed the collection preference size limit")
        if update.views:
            write_preferences(path,data)
        elif os.path.lexists(path):
            path.unlink()
            fsync_dir(path.parent)
    return {"revision":hashlib.sha256(data).hexdigest(),"views":json.loads(data)}
