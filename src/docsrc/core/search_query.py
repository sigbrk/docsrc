"""Shared Library and Staging query syntax. Bound values never become SQL."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
from urllib.parse import urlsplit

from .commands import Actor

ALIASES = {"author":"from", "website":"site", "after":"since", "before":"until", "to":"until", "kind":"type"}
PLATFORM_SITES = {"x":"x.com", "substack":"substack.com", "youtube":"youtube.com", "reddit":"reddit.com"}
FIELDS = {"from","tag","type","site","platform","source","origin","is","has","indexed","sort","since","until","added"}
TOKEN = re.compile(r'(-?)(?:([a-zA-Z]+):(?!//))?("(?:\\.|[^"\\])*"|[^\s"]+)(?=\s|$)')


def parse(query: str, *, stage: bool = False) -> dict[str, list[str]]:
    fields = defaultdict(list)
    if len(query.encode()) > 4096:
        raise ValueError("Search exceeds 4096 bytes")
    pos = 0
    while pos < len(query):
        if query[pos].isspace():
            pos += 1
            continue
        match = TOKEN.match(query, pos)
        if not match:
            if query[pos]=='"':
                fields["text"].append(query[pos:])
                break
            raise ValueError("Finish the quoted search value")
        pos = match.end()
        sign, name, raw = match.groups()
        name = (name or "").lower()
        name = ALIASES.get(name, name)
        value = json.loads(raw) if raw.startswith('"') else raw
        if not value.strip() or (not name and re.fullmatch(r"[a-zA-Z]+:", value)):
            raise ValueError("Supply a search value")
        if name and name not in ({"from","tag","type","sort","source"} if stage else FIELDS):
            raise ValueError("Unknown filter for this view: "+name)
        if name in {"sort","origin","since","until","added","indexed"}:
            if sign:
                raise ValueError("Use an explicit value for "+name)
            fields[name].clear()
        if name in {"site","platform"}:
            platform = value.lower()
            value = PLATFORM_SITES.get("x" if platform == "twitter" else platform, value)
            value = urlsplit(value if "://" in value else "//"+value).hostname or ""
            if not re.fullmatch(r"[a-zA-Z0-9.:-]{1,253}", value):
                raise ValueError("Use a valid website host")
            name = "site"
        if name == "from" and not stage:
            value = value.removeprefix("@")
        if name == "from" and value.startswith("-"):
            sign, value = "-", value[1:]
        if not value:
            raise ValueError("Missing filter value")
        if name == "indexed" and value not in ("true","false"):
            raise ValueError("Use indexed:true or indexed:false")
        if name == "is" and value not in ("bookmarked","repost"):
            raise ValueError("Use is:bookmarked or is:repost")
        if name == "has" and value not in ("video","image","audio"):
            raise ValueError("Use has:video, has:image or has:audio")
        if name in {"since","until","added"}:
            op = value[0] if name == "added" and value[0] in "<>" else ""
            value = value[len(op):]
            if name=="added" and not op and value in ("today","yesterday"):
                op = "="
            relative = re.fullmatch(r"(\d{1,4})([dwmy])", value)
            if relative or value in ("today","yesterday"):
                days = (int(relative[1])*dict(d=1,w=7,m=30,y=365)[relative[2]]
                        if relative else int(value=="yesterday"))
                value = (datetime.now(timezone.utc).date()-timedelta(days=days)).isoformat()
            value = op + datetime.strptime(value, "%Y-%m-%d").date().isoformat()
        key = sign + (name or "text")
        if value not in fields[key]:
            fields[key].append(value)
        # Positive Library text compiles to one bound FTS query. Limit the
        # clauses that expand into separate predicates, including exclusions.
        if sum(len(items) for key,items in fields.items() if stage or key!="text") > 32:
            raise ValueError("Use up to 32 search clauses")
    return fields


def _sources(db: sqlite3.Connection, collection: str) -> list[dict]:
    from .source_directory import endpoint_search_terms
    terms = endpoint_search_terms(db, collection)
    return [{"value": ident, "label": name, "aliases": list(dict.fromkeys([*json.loads(aliases), *terms.get(ident, [])]))}
            for ident, name, aliases in db.execute("SELECT id,name,aliases FROM sources WHERE collection=? ORDER BY name",
                                                   (collection,))]


def source_id(db: sqlite3.Connection, collection: str, value: str) -> str:
    from .source_directory import label_key
    if db.execute("SELECT 1 FROM sources WHERE collection=? AND id=?", (collection, value)).fetchone():
        return value
    key = label_key(value)
    matches = [item["value"] for item in _sources(db, collection)
               if any(label_key(term) == key for term in (item["label"], *item["aliases"]))]
    if len(matches) != 1:
        raise ValueError("Choose one matching monitored source")
    return matches[0]


def sources(db: sqlite3.Connection, actor: Actor, collection: str) -> list[dict]:
    actor.require(collection)
    if not actor.can_manage_identity or not actor.can_review:
        return []
    return _sources(db, collection)
