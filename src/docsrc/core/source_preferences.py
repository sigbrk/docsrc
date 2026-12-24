"""Private host-local preferences for an explicitly selected collection.

Named roots are input selections, never alternate persistence destinations.
Settings contain no credentials and never follow an offline collection transfer.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile

from .collections import validate_collection_id, require_collection_writable
from .commands import CoreError
from .filesystem import fsync_dir, read_regular
from .models import vision_models

LIMIT = 128 * 1024
DEFAULTS = {"roots": {}, "vision_model": None, "author_model": None,
            "youtube_audio_fallback": False, "keep_failed": False}
BOOLEAN_KEYS = {"youtube_audio_fallback","keep_failed"}
MODEL_KEYS = {"vision_model","author_model"}


def _path(library, collection: str) -> Path:
    return library.installation.state / ("source-preferences-" + validate_collection_id(collection) + ".json")


def _root_name(name: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}",name):
        raise ValueError("invalid named import root")
    return name


def load(library, collection: str) -> dict:
    path = _path(library,collection)
    if not os.path.lexists(path):
        return {**DEFAULTS,"roots":{}}
    value=json.loads(read_regular(path,LIMIT))
    if (not isinstance(value,dict) or set(value)!=set(DEFAULTS) or not isinstance(value["roots"],dict)
            or len(value["roots"])>64 or any(type(value[k]) is not bool for k in BOOLEAN_KEYS)):
        raise CoreError("invalid source preference configuration")
    for key in MODEL_KEYS:
        if value[key] is not None:
            if not isinstance(value[key],str):
                raise ValueError("invalid model preference")
            models=vision_models(value[key])
            if key=="author_model" and len(models)!=1:
                raise ValueError("author resolution requires one selected model")
    for name,root in value["roots"].items():
        _root_name(name)
        if not isinstance(root,str) or not Path(root).is_absolute():
            raise ValueError("invalid import root path")
    return value


def _save(library, collection: str, value: dict) -> dict:
    require_collection_writable(library.db,collection)
    path = _path(library,collection)
    data=json.dumps(value,ensure_ascii=True,sort_keys=True,indent=2).encode()+b"\n"
    if len(data)>LIMIT:
        raise ValueError("source preference configuration exceeds byte limit")
    write_preferences(path,data)
    return value


def write_preferences(path: Path, data: bytes) -> None:
    """Atomically publish private installation preferences under the writer lock."""
    fd,name=tempfile.mkstemp(prefix="."+path.name+"-",dir=path.parent)
    tmp=Path(name)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp,path)
        fsync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def set_value(library,collection: str,key: str,raw: str) -> dict:
    value=load(library,collection)
    key=key.replace("-","_")
    if key in BOOLEAN_KEYS:
        if raw not in {"on","off"}:
            raise ValueError("boolean preference must be on or off")
        value[key]=raw=="on"
    elif key in MODEL_KEYS:
        if raw=="off":
            value[key]=None
        else:
            models=vision_models(raw)
            if key=="author_model" and len(models)!=1:
                raise ValueError("author resolution requires one selected model")
            value[key]=raw
    else:
        raise ValueError("unknown source preference")
    return _save(library,collection,value)


def set_root(library,collection: str,name: str,path: Path | None) -> dict:
    value=load(library,collection)
    name=_root_name(name)
    if path is None:
        value["roots"].pop(name,None)
    else:
        raw=path.expanduser().absolute()
        if raw.resolve()!=raw or not raw.is_dir():
            raise ValueError("import root must be an existing nonsymlink directory")
        forbidden=(library.installation.state,library.installation.library)
        if any(raw==p or raw in p.parents or p in raw.parents for p in forbidden):
            raise ValueError("import root may not overlap managed state or library")
        if len(value["roots"])>=64 and name not in value["roots"]:
            raise ValueError("too many named roots")
        value["roots"][name]=str(raw)
    return _save(library,collection,value)
