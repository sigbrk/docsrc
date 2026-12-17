"""Collection-owned identity directory for configured discovery endpoints.

Connector definitions remain the authority for monitoring settings; the
directory never rewrites a provider identity, document author or poll cursor.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Literal
import unicodedata
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .collections import require_collection_writable
from .commands import Actor, Conflict, CoreError, IntegrityError

SourceKind = Literal["unknown", "person", "publication", "organization", "search"]
MAX_LABEL = 256
MAX_LABELS = 100


def label_key(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


def _label(value: str) -> str:
    value = unicodedata.normalize("NFC", value).strip()
    if not value or len(value) > MAX_LABEL or any(unicodedata.category(c) == "Cc" for c in value):
        raise ValueError("source names, aliases and categories must be nonempty single-line labels of at most 256 characters")
    return value


def _labels(values: list[str], *, exclude: str = "") -> list[str]:
    result = {}
    for value in values:
        value = _label(value)
        key = label_key(value)
        if key != label_key(exclude):
            result.setdefault(key, value)
    if len(result) > MAX_LABELS:
        raise ValueError("at most 100 aliases or categories per source")
    return [result[key] for key in sorted(result)]


def _encode(values: list[str]) -> str:
    return json.dumps(values, ensure_ascii=True, separators=(",", ":"))


@dataclass(frozen=True)
class Endpoint:
    platform: str
    locator: str
    label: str
    kind: SourceKind
    enabled: bool
    monitoring_reason: str = ""


def endpoints(definition: dict) -> tuple[Endpoint, ...]:
    """Project normalized, committed connector definitions; no network I/O."""
    kind, settings = definition["kind"], definition["settings"]
    if kind == "twitter":
        from docsrc.acquisition.tweet_timeline import canonical_author
        return tuple(Endpoint(kind, canonical_author(a["author_url"]),
                              "@" + a["author_url"].rsplit("/", 1)[-1],
                              "unknown", a.get("enabled", True), a.get("monitoring_reason", ""))
                     for a in settings["accounts"])
    if kind == "youtube":
        from docsrc.connectors.youtube import channel_key
        return tuple(Endpoint(kind, channel_key(a["channel_id"]), a["channel_id"],
                              "unknown", a.get("enabled", True), a.get("monitoring_reason", ""))
                     for a in settings["channels"])
    if kind == "rss":
        locator = settings["endpoint"]
        url = urlsplit(locator)
        label = url.netloc + (url.path if url.path not in ("", "/", "/feed", "/feed/") else "")
        return (Endpoint(kind, locator, label, "publication", True),)
    if kind == "pubmed":
        query = settings["query"]
        return (Endpoint(kind, query, "PubMed: " + " ".join(query.split()), "search", True),)
    # Custom/test adapters are not a supported source-directory platform.
    return ()


def _new_source(db: sqlite3.Connection, collection: str, name: str, kind: SourceKind,
                categories: list[str] | None = None) -> str:
    ident = uuid4().hex
    # A provider locator may be longer than an editable display name.
    clean = "".join(c if unicodedata.category(c) != "Cc" else " " for c in name).strip()
    name = _label(clean[:MAX_LABEL] or kind.capitalize())
    db.execute("INSERT INTO sources VALUES (?,?,?,?,?,?,1)",
               (ident, collection, name, kind, "[]", _encode(categories or [])))
    return ident


def register_definition(db: sqlite3.Connection, definition: dict) -> None:
    """Called inside the same transaction that commits connector configuration.

    Keep removed endpoint identities for later re-addition. A GET never
    creates rows. Pending definitions are registered only when applied.
    """
    collection = definition["collection"]
    for ep in endpoints(definition):
        if db.execute("SELECT 1 FROM source_endpoints WHERE collection=? AND platform=? AND locator=?",
                      (collection, ep.platform, ep.locator)).fetchone():
            continue
        ident = _new_source(db, collection, ep.label, ep.kind)
        db.execute("INSERT INTO source_endpoints VALUES (?,?,?,?)",
                   (collection, ep.platform, ep.locator, ident))


def _owner(db: sqlite3.Connection, actor: Actor, collection: str, *, write: bool = False) -> None:
    actor.require(collection, save=write)
    if not actor.can_manage_identity or not actor.can_review:
        raise CoreError("source directory requires owner access")
    if write:
        require_collection_writable(db, collection)


def _entry(db: sqlite3.Connection, collection: str, ident: str, revision: int):
    row = db.execute("SELECT * FROM sources WHERE collection=? AND id=?", (collection, ident)).fetchone()
    if row is None or row["revision"] != revision:
        raise Conflict("source changed; refresh the directory before editing")
    return row


def list_sources(db: sqlite3.Connection, actor: Actor, collection: str) -> dict:
    _owner(db, actor, collection)
    current = {}
    for row in db.execute("SELECT definition,enabled,id,generation FROM connector_instances WHERE collection=?", (collection,)):
        for ep in endpoints(json.loads(row["definition"])):
            current[ep.platform, ep.locator] = {
                "label": ep.label, "status": "monitoring" if row["enabled"] and ep.enabled else "paused",
                "monitoring_reason": ep.monitoring_reason, "connector_id": row["id"], "generation": row["generation"],
            }
    items = {}
    for row in db.execute("SELECT * FROM sources WHERE collection=?", (collection,)):
        categories = json.loads(row["categories"])
        items[row["id"]] = {"id": row["id"], "name": row["name"], "kind": row["kind"],
                            "revision": row["revision"], "aliases": json.loads(row["aliases"]),
                            "categories": categories, "category_keys": [label_key(c) for c in categories], "endpoints": []}
    for row in db.execute("""SELECT * FROM source_endpoints WHERE collection=? ORDER BY platform,locator""", (collection,)):
        platform, locator = row["platform"], row["locator"]
        live = current.pop((platform, locator), None)
        items[row["source_id"]]["endpoints"].append({"platform": platform, "locator": locator,
            **(live or {"label": locator, "status": "removed", "monitoring_reason": "", "connector_id": None, "generation": None})})
    if current:
        raise IntegrityError("committed connector endpoint missing from the source directory")
    return {"items": sorted(items.values(), key=lambda s: (label_key(s["name"]), s["id"]))}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class EditInput(Input):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=MAX_LABEL)
    kind: SourceKind
    aliases: list[str] = Field(max_length=MAX_LABELS)
    categories: list[str] = Field(max_length=MAX_LABELS)


class MergeInput(Input):
    target_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    target_revision: int = Field(ge=1)
    other_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    other_revision: int = Field(ge=1)


class SeparateInput(Input):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    revision: int = Field(ge=1)
    platform: Literal["twitter", "youtube", "rss", "pubmed"]
    locator: str = Field(min_length=1, max_length=2048)


def edit(db: sqlite3.Connection, actor: Actor, collection: str, model: EditInput) -> dict:
    _owner(db, actor, collection, write=True)
    name = _label(model.name)
    aliases = _labels(model.aliases, exclude=name)
    categories = _labels(model.categories)
    with db:
        row = _entry(db, collection, model.id, model.revision)
        if (name, model.kind, _encode(aliases), _encode(categories)) != (
                row["name"], row["kind"], row["aliases"], row["categories"]):
            db.execute("""UPDATE sources SET name=?,kind=?,aliases=?,categories=?,revision=revision+1
                          WHERE collection=? AND id=?""",
                       (name, model.kind, _encode(aliases), _encode(categories), collection, model.id))
    return list_sources(db, actor, collection)


def merge(db: sqlite3.Connection, actor: Actor, collection: str, model: MergeInput) -> dict:
    _owner(db, actor, collection, write=True)
    if model.target_id == model.other_id:
        raise ValueError("select two different sources")
    with db:
        target = _entry(db, collection, model.target_id, model.target_revision)
        other = _entry(db, collection, model.other_id, model.other_revision)
        aliases = _labels([*json.loads(target["aliases"]), other["name"], *json.loads(other["aliases"])],
                          exclude=target["name"])
        categories = _labels([*json.loads(target["categories"]), *json.loads(other["categories"])])
        kind = other["kind"] if target["kind"] == "unknown" else target["kind"]
        db.execute("UPDATE source_endpoints SET source_id=? WHERE collection=? AND source_id=?",
                   (model.target_id, collection, model.other_id))
        db.execute("UPDATE sources SET kind=?,aliases=?,categories=?,revision=revision+1 WHERE collection=? AND id=?",
                   (kind, _encode(aliases), _encode(categories), collection, model.target_id))
        db.execute("DELETE FROM sources WHERE collection=? AND id=?", (collection, model.other_id))
    return list_sources(db, actor, collection)


def separate(db: sqlite3.Connection, actor: Actor, collection: str, model: SeparateInput) -> dict:
    """Move one endpoint into a new editable source to correct a merge."""
    _owner(db, actor, collection, write=True)
    with db:
        row = _entry(db, collection, model.id, model.revision)
        owned = db.execute("SELECT platform,locator FROM source_endpoints WHERE collection=? AND source_id=?",
                           (collection, model.id)).fetchall()
        if len(owned) < 2 or (model.platform, model.locator) not in {tuple(ep) for ep in owned}:
            raise Conflict("select an endpoint from a source with multiple endpoints")
        label, kind = model.locator, "unknown"
        for instance in db.execute("SELECT definition FROM connector_instances WHERE collection=?", (collection,)):
            for ep in endpoints(json.loads(instance["definition"])):
                if (ep.platform, ep.locator) == (model.platform, model.locator):
                    label, kind = ep.label, ep.kind
        # The existing canonical identity retains its labels; the new source
        # gets its endpoint label and a copy of the categories for organization.
        ident = _new_source(db, collection, label, kind, json.loads(row["categories"]))
        db.execute("""UPDATE source_endpoints SET source_id=? WHERE collection=? AND platform=? AND locator=?""",
                   (ident, collection, model.platform, model.locator))
        db.execute("UPDATE sources SET revision=revision+1 WHERE collection=? AND id=?", (collection, model.id))
    return list_sources(db, actor, collection)
