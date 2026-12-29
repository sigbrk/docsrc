"""Collection-owned identity directory for configured discovery endpoints.

Connector definitions remain the authority for scheduling and admission policy.
The directory owns the shared monitoring reason, research priority and endpoint identity.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
import time
from typing import Literal
import unicodedata
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from docsrc.acquisition.tweet_identity import normalize_twitter_author_key
from .collections import require_collection_writable
from .commands import Actor, Conflict, CoreError, IntegrityError
from .models import ResearchPriority, fingerprint

SourceKind = Literal["unknown", "person", "publication", "organization", "search"]
MAX_LABEL = 256
MAX_LABELS = 100
LIBRARY_AUTHOR_PAGE = 50
LIBRARY_BYLINE_ROWS = """FROM documents s
    JOIN library_catalog c ON (c.document_id,c.version_id)=(s.id,s.current_version_id)
    JOIN library_authors u ON u.document_id=s.id
    LEFT JOIN tweet_match_index t ON t.document_id=s.id AND t.status_id IS NOT NULL
        AND t.author_key=u.author_key
    WHERE s.collection=? AND s.visibility='active'"""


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


def endpoint_records(definition: dict) -> tuple[tuple[Endpoint, dict], ...]:
    """Project normalized connector definitions and their request-only fields."""
    kind, settings = definition["kind"], definition["settings"]
    if kind == "twitter":
        from docsrc.acquisition.tweet_timeline import canonical_author
        return tuple((Endpoint(kind, canonical_author(a["author_url"]),
                              "@" + a["author_url"].rsplit("/", 1)[-1],
                              "unknown", a.get("enabled", True)), a)
                     for a in settings["accounts"])
    if kind == "reddit":
        return tuple((Endpoint(kind, a["author_url"], "u/" + a["author_url"].rsplit("/", 1)[-1],
                               "unknown", a.get("enabled", True)), a) for a in settings["accounts"])
    if kind == "youtube":
        from docsrc.connectors.youtube import channel_key
        return tuple((Endpoint(kind, channel_key(a["channel_id"]), a["channel_id"],
                              "unknown", a.get("enabled", True)), a)
                     for a in settings["channels"])
    if kind in {"rss", "substack"}:
        result = []
        for feed in settings["feeds"]:
            locator = feed["endpoint"]
            label = _feed_label(locator)
            result.append((Endpoint(kind, locator, label, "publication", feed.get("enabled", True)), feed))
        return tuple(result)
    if kind == "pubmed":
        query = settings["query"]
        return ((Endpoint(kind, query, "PubMed: " + " ".join(query.split()), "search", True), settings),)
    return ()


def endpoints(definition: dict) -> tuple[Endpoint, ...]:
    return tuple(ep for ep, _ in endpoint_records(definition))


def _reason(value: str) -> str:
    if len(value) > 2048 or any(ord(c)<32 and c not in "\n\r\t" for c in value):
        raise ValueError("monitoring reason must be at most 2,048 characters without control characters")
    return value


def combine_reasons(*reasons: str) -> str:
    value = "\n\n".join(dict.fromkeys(reason for reason in reasons if reason))
    if len(value) > 2048:
        raise Conflict("combined monitoring reasons exceed 2,048 characters; shorten them explicitly before merging")
    return _reason(value)


def _new_source(db: sqlite3.Connection, collection: str, name: str, kind: SourceKind,
                categories: list[str] | None = None, reason: str = "", *, legacy: bool = False) -> str:
    ident = uuid4().hex
    clean = "".join(c if unicodedata.category(c) != "Cc" else " " for c in name).strip()
    name = _label(clean[:MAX_LABEL] or kind.capitalize())
    db.execute("""INSERT INTO sources(id,collection,name,kind,aliases,categories,monitoring_reason,revision)
                  VALUES (?,?,?,?,?,?,?,1)""",
               (ident, collection, name, kind, "[]", _encode(categories or []), _reason(reason)))
    if not legacy:
        db.execute("""INSERT INTO source_modifications VALUES (?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))""",
                   (collection, ident))
    return ident


def endpoint_source(db: sqlite3.Connection, collection: str, platform: str, locator: str):
    return db.execute("""SELECT s.* FROM source_endpoints e JOIN sources s
        ON s.collection=e.collection AND s.id=e.source_id
        WHERE e.collection=? AND e.platform=? AND e.locator=?""", (collection, platform, locator)).fetchone()


def endpoint_priorities(db: sqlite3.Connection, collection: str, platform: str) -> dict[str, str]:
    return dict(db.execute("""SELECT e.locator,s.research_priority FROM source_endpoints e
        JOIN sources s ON (s.collection,s.id)=(e.collection,e.source_id)
        WHERE e.collection=? AND e.platform=?""",(collection,platform)))


def document_research_priorities(db: sqlite3.Connection, collection: str, documents: tuple[str, ...]) -> dict[str, str]:
    """Project current priority using exact known source bindings for a page."""
    if not documents:
        return {}
    return dict(db.execute("""WITH selected(id) AS (SELECT value FROM json_each(?)),
        verified(document_id,source_id) AS (
            SELECT t.document_id,e.source_id FROM selected p JOIN tweet_match_index t ON t.document_id=p.id
                JOIN source_endpoints e ON e.platform='twitter' AND e.locator='https://x.com/'||t.author_key
                WHERE e.collection=? AND t.status_id IS NOT NULL
            UNION ALL
            SELECT a.document_id,e.source_id FROM source_endpoints e
                JOIN document_aliases a ON a.collection=e.collection AND a.namespace='substack_post_url'
                JOIN selected p ON p.id=a.document_id
                WHERE e.collection=? AND e.platform='substack' AND substr(e.locator,-5)='/feed'
                    AND instr(a.external_id,substr(e.locator,1,length(e.locator)-5)||'/p/')=1
        ), bindings(document_id,source_id) AS (
            SELECT document_id,source_id FROM verified
            UNION ALL
            SELECT d.document_id,json_extract(a.assessment,'$.extensions."source_profile/v1".monitored_source_id')
                FROM selected p JOIN delivery_events d ON d.document_id=p.id AND d.collection=?
                JOIN delivery_ext_assessments a ON (a.collection,a.event_id)=(d.collection,d.id)
                WHERE d.kind='accepted' AND NOT EXISTS (SELECT 1 FROM verified WHERE document_id=d.document_id)
        ) SELECT b.document_id,min(s.research_priority)
            FROM bindings b JOIN sources s ON s.id=b.source_id AND s.collection=?
            GROUP BY b.document_id HAVING count(DISTINCT s.id)=1""",
        (json.dumps(documents),collection,collection,collection,collection)))


def delivery_source_profile(db: sqlite3.Connection, collection: str, actor: str | None = None,
                            request_id: str | None = None, *, candidate_id: str | None = None,
                            assessment: dict | None = None) -> dict[str, str] | None:
    """Resolve exact discovery bindings at publication, keeping directory details private."""
    if candidate_id is None and request_id is not None:
        promotion = db.execute("""SELECT c.id FROM acquisition_requests a JOIN stage_candidates c
            ON (c.collection,c.promotion_actor,c.promotion_id)=(a.collection,a.actor,a.parent_id)
            WHERE (a.collection,a.actor,a.id)=(?,?,?)""",(collection,actor,request_id)).fetchone()
        if promotion:
            candidate_id=promotion["id"]
        elif actor and actor.startswith("stage-classifier-"):
            candidate=db.execute("SELECT candidate_id FROM stage_requests WHERE collection=? AND actor=? AND id=?",
                                 (collection,actor,request_id)).fetchone()
            if candidate:
                candidate_id=candidate["candidate_id"]
    bindings=([(row["actor"],row["id"]) for row in db.execute("""SELECT actor,id FROM stage_requests
        WHERE collection=? AND candidate_id=? AND actor GLOB 'connector-*'""",(collection,candidate_id))]
        if candidate_id else [(actor,request_id)] if actor else [])
    profiles={}
    endpoints_seen=set()
    for principal,request in bindings:
        if principal.startswith("connector-"):
            # A PubMed query is part of the generation's immutable discovery scope.
            receipt=db.execute("""SELECT json_extract(i.definition,'$.kind') AS platform,
                coalesce(ci.source_key,CASE WHEN p.value IS NOT NULL THEN coalesce(json_extract(b.plan,'$.buffered_for'),
                        json_extract(b.plan,'$.author')) END,
                    d.author_key,CASE WHEN json_extract(i.definition,'$.kind')='pubmed'
                                      THEN json_extract(i.definition,'$.settings.query') END) AS locator
                FROM connector_instances i
                LEFT JOIN connector_items ci ON ci.instance_id=i.id AND ci.request_id=:request
                LEFT JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=(i.collection,:actor,:request)
                LEFT JOIN connector_batches b ON b.instance_id=i.id AND b.state='ready'
                LEFT JOIN json_each(b.plan,'$.items') p ON json_extract(p.value,'$.request_id')=:request
                WHERE i.collection=:collection AND i.generation=:generation
                  AND (ci.request_id IS NOT NULL OR p.value IS NOT NULL OR d.request_id IS NOT NULL)""",
                {"collection":collection,"request":request,"actor":principal,"generation":principal.removeprefix("connector-")}).fetchone()
        elif principal.startswith("archive-"):
            receipt=db.execute("""SELECT json_extract(i.definition,'$.kind') AS platform,a.source_key AS locator FROM connector_archives a
                JOIN connector_instances i ON i.id=a.instance_id
                WHERE i.collection=? AND a.job_id=?""",(collection,principal.removeprefix("archive-"))).fetchone()
        else:
            continue
        if receipt and receipt["locator"]:
            row=endpoint_source(db,collection,receipt["platform"],receipt["locator"])
            if row:
                endpoints_seen.add((receipt["platform"],receipt["locator"]))
                profiles[row["id"]]=row["research_priority"]
    if len(profiles)!=1:
        return None
    ident,priority=next(iter(profiles.items()))
    if assessment is not None:
        row=db.execute(_PROFILE_SQL+" AND s.id=?", (collection,ident)).fetchone()
        snapshot=dict(_profile(row),polling_priority=None)
        if len(endpoints_seen)==1:
            platform, locator=next(iter(endpoints_seen))
            if platform=="twitter":
                snapshot.update(endpoint=fingerprint(locator),polling_priority=_polling(db,collection,locator).get(locator))
        assessment["_source_context"]=snapshot
    return {"monitored_source_id":ident,"research_priority":priority}


def profile_for_definition(db: sqlite3.Connection, definition: dict, locator: str | None = None) -> tuple[str | None, ResearchPriority | None]:
    """Read reason and research priority together from the bound identity."""
    eps = endpoints(definition)
    if locator is not None and definition["kind"] in {"twitter", "youtube", "rss", "substack", "reddit"}:
        eps = tuple(ep for ep in eps if ep.locator == locator)
    if len(eps) != 1:
        return None, None
    ep = eps[0]
    row = endpoint_source(db, definition["collection"], ep.platform, ep.locator)
    if row is None:
        raise IntegrityError("configured source is missing from the directory")
    return row["monitoring_reason"], row["research_priority"]


def reason_for_definition(db: sqlite3.Connection, definition: dict, locator: str | None = None) -> str | None:
    return profile_for_definition(db, definition, locator)[0]


def project_definition(db: sqlite3.Connection, definition: dict) -> dict:
    """Populate the established connector edit contract from canonical state."""
    for ep, values in endpoint_records(definition):
        row = endpoint_source(db, definition["collection"], ep.platform, ep.locator)
        if row is not None:
            values["monitoring_reason"] = row["monitoring_reason"]
            values["research_priority"] = row["research_priority"]
            values["source_identity"] = {"id": row["id"], "revision": row["revision"]}
    return definition


def strip_definition(definition: dict, *, selection_only: bool = False) -> dict:
    """Do not persist the projected edit fields in schedule definitions."""
    # Work on a copy: callers may retain a frozen model or export the view.
    definition = json.loads(json.dumps(definition))
    for _, values in endpoint_records(definition):
        values.pop("source_identity", None)
        values.pop("research_priority", None)
        if not selection_only:
            values.pop("monitoring_reason", None)
    return definition


def register_definition(db: sqlite3.Connection, definition: dict) -> None:
    """Reserve directory associations and canonical metadata edits transactionally.

    A pending watch-list addition gets an explicitly pending directory entry.
    Existing endpoint bindings can only be regrouped through merge/separate.
    The connector request's source revision fences shared metadata changes.
    """
    collection = definition["collection"]
    changes: dict[str, dict[str, str]] = {}
    linked: set[str] = set()
    for ep, values in endpoint_records(definition):
        row = endpoint_source(db, collection, ep.platform, ep.locator)
        selection = values.get("source_identity")
        reason = _reason(values.get("monitoring_reason", ""))
        priority = values.get("research_priority")
        if row is not None and selection and selection["id"] != row["id"]:
            raise Conflict("endpoint already belongs to another source; merge the source identities instead")
        added = row is None
        if row is None:
            if selection:
                row = db.execute("SELECT * FROM sources WHERE collection=? AND id=?",
                                 (collection,selection["id"])).fetchone()
                if row is None or row["revision"] != selection["revision"]:
                    raise Conflict("selected source changed; refresh before adding the endpoint")
                ident = row["id"]
                linked.add(ident)
            else:
                ident = _new_source(db, collection, ep.label, ep.kind, reason=reason)
                if priority not in (None, "standard"):
                    db.execute("UPDATE sources SET research_priority=? WHERE collection=? AND id=?",
                               (priority, collection, ident))
            db.execute("INSERT INTO source_endpoints VALUES (?,?,?,?)",
                       (collection,ep.platform,ep.locator,ident))
        if row is None:
            continue
        for field, label, value in (
            ("monitoring_reason", "monitoring reason", reason if reason or (selection and not added) else None),
            ("research_priority", "research priority", priority),
        ):
            if value is None or value == row[field]:
                continue
            if not selection:
                raise Conflict(f"select the existing source and its revision before changing its {label}")
            if row["revision"] != selection["revision"]:
                raise Conflict(f"shared {label} changed; refresh the source before saving")
            update = changes.setdefault(row["id"], {})
            if field in update and update[field] != value:
                raise Conflict(f"linked endpoints specify different values for {label}; edit the shared source once")
            update[field] = value
    for ident in sorted(linked|changes.keys()):
        update = changes.get(ident, {})
        db.execute("""UPDATE sources SET monitoring_reason=coalesce(?,monitoring_reason),
                      research_priority=coalesce(?,research_priority),revision=revision+1 WHERE collection=? AND id=?""",
                   (update.get("monitoring_reason"), update.get("research_priority"), collection, ident))


def register_legacy_definition(db: sqlite3.Connection, definition: dict, reasons: dict[str,list[str]]) -> None:
    """Offline-only migration: collect distinct legacy texts without guessing."""
    collection = definition["collection"]
    for ep, values in endpoint_records(definition):
        reason = _reason(values.get("monitoring_reason", ""))
        row = endpoint_source(db, collection, ep.platform, ep.locator)
        if row is None:
            ident = _new_source(db,collection,ep.label,ep.kind,legacy=True)
            db.execute("INSERT INTO source_endpoints VALUES (?,?,?,?)",(collection,ep.platform,ep.locator,ident))
        else:
            ident = row["id"]
        reasons.setdefault(ident,[]).append(reason)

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


def _endpoint_policies(db, definition: dict, defaults):
    """Project only routing/admission fields, using the scheduler's inheritance."""
    from docsrc.connectors.base import ScheduleDefinition
    from docsrc.connectors import watch_schedule
    from docsrc.connectors.rss import RSSFeed
    from .admission_policy import legacy_override

    records = endpoints(definition)
    if not records:
        return
    model = ScheduleDefinition.model_validate(definition)
    connector_policy = model.resolve_policy(defaults)
    priorities = endpoint_priorities(db, model.collection, model.kind) if model.archive_by_priority else {}
    members = ({watch_schedule.member_key(member): member for member in watch_schedule.settings(model).accounts}
               if model.kind in watch_schedule.WATCH_KINDS else None)
    for ep in records:
        parent = model.policy_for_priority(connector_policy, priorities.get(ep.locator))
        member = members[ep.locator] if members is not None else None
        policy = member.resolve_policy(parent) if member is not None else parent
        mixed = False
        if isinstance(member, RSSFeed):
            base = policy.archive != "none", policy.delivery_enabled
            for name in member.author_overrides.keys() | member.author_policies.keys():
                override = member.author_overrides.get(name) or legacy_override(member.author_policies.get(name))
                if override is None:
                    continue
                archive = override.archive if override.archive is not None else policy.archive
                delivery = override.delivery_enabled if override.delivery_enabled is not None else policy.delivery_enabled
                if (archive != "none", delivery) != base:
                    mixed = True
                    break
        yield ep, {"effective_policy":policy.model_dump(exclude={"classifier"}), "routing_mixed":mixed}


def _feed_label(locator: str) -> str:
    url = urlsplit(locator)
    return url.netloc + (url.path if url.path not in ("", "/", "/feed", "/feed/") else "")


def _sync_source_name(db: sqlite3.Connection, collection: str, ident: str, previous: str | None = None) -> None:
    # Linking and merging update ownership in place. The oldest surviving row
    # is the best available creation order, independent of lookup completion.
    rows = db.execute("""SELECT e.platform,e.locator,p.display_name FROM source_endpoints e
        LEFT JOIN endpoint_profiles p USING(collection,platform,locator)
        WHERE e.collection=? AND e.source_id=? ORDER BY e.rowid""", (collection, ident)).fetchall()
    name = next((title for _, _, title in rows if title), None)
    if not name:
        return
    current, aliases = db.execute("SELECT name,aliases FROM sources WHERE collection=? AND id=?",
                                  (collection, ident)).fetchone()
    if current == name:
        return
    defaults = {previous}
    for platform, locator, title in rows:
        defaults.update((locator, title))
        if platform in {"rss", "substack"}:
            defaults.add(_feed_label(locator))
        elif platform in {"twitter", "youtube", "reddit"}:
            prefix = {"twitter": "@", "youtube": "", "reddit": "u/"}[platform]
            defaults.add(prefix + locator.rsplit("/", 1)[-1])
    if label_key(current) not in {label_key(v) for v in defaults if v}:
        return
    remaining = [v for v in json.loads(aliases) if label_key(v) != label_key(name)]
    db.execute("""UPDATE sources SET name=?, aliases=?, revision=revision+1
                  WHERE collection=? AND id=?""", (name, _encode(remaining), collection, ident))


def backfill_source_names(db: sqlite3.Connection) -> None:
    """Apply profiles already saved before source-name backfill was introduced."""
    with db:
        for collection, ident in db.execute("""SELECT DISTINCT e.collection,e.source_id
                FROM source_endpoints e JOIN endpoint_profiles p USING(collection,platform,locator)
                WHERE e.collection NOT IN (SELECT collection FROM collection_transfers)"""):
            require_collection_writable(db, collection)
            _sync_source_name(db, collection, ident)


def save_endpoint_profile(db: sqlite3.Connection, collection: str, platform: str, locator: str,
                          profile: dict, *, from_feed: bool = False) -> None:
    """Write on the existing writer, inside the caller's transaction. Never recreate a deleted endpoint."""
    require_collection_writable(db, collection)
    name = "".join(c for c in profile.get("display_name", "") if unicodedata.category(c) != "Cc").strip()[:MAX_LABEL]
    if not name:
        return
    binding = db.execute("""SELECT e.source_id,p.display_name FROM source_endpoints e
        LEFT JOIN endpoint_profiles p USING(collection,platform,locator)
        WHERE e.collection=? AND e.platform=? AND e.locator=?""", (collection, platform, locator)).fetchone()
    if not binding or (from_feed and binding[1] == name):
        return
    url = profile.get("profile_url") if platform == "youtube" else None
    # A handle alone is useful on first lookup but must never displace a title.
    fallback = platform == "youtube" and url and name.startswith("@") and not from_feed
    db.execute("""INSERT INTO endpoint_profiles(collection,platform,locator,display_name,profile_url,checked_at)
        SELECT collection,platform,locator,?,?,? FROM source_endpoints
        WHERE collection=? AND platform=? AND locator=?
        ON CONFLICT(collection,platform,locator) DO UPDATE SET
            display_name=CASE WHEN ? AND display_name NOT LIKE '@%' THEN display_name ELSE excluded.display_name END,
            profile_url=coalesce(excluded.profile_url,profile_url),
            checked_at=coalesce(nullif(excluded.checked_at,0),checked_at)
        WHERE display_name!=excluded.display_name OR excluded.checked_at!=0""",
        (name, url, 0 if from_feed else int(time.time()), collection, platform, locator, bool(fallback)))
    if binding[1] != name:
        _sync_source_name(db, collection, binding[0], binding[1])


def endpoint_profiles(db: sqlite3.Connection, collection: str) -> list[dict]:
    return [{"platform": platform, "locator": locator, "display_name": name,
             **({"profile_url": url} if url else {})}
            for platform, locator, name, url in db.execute(
                "SELECT platform,locator,display_name,profile_url FROM endpoint_profiles WHERE collection=?",
                (collection,))]


def endpoint_search_terms(db: sqlite3.Connection, collection: str) -> dict[str, list[str]]:
    """Derive search terms from every linked endpoint without filling the editable alias list."""
    terms: dict[str, list[str]] = {}
    for ident, platform, locator, name, url in db.execute("""SELECT e.source_id,e.platform,e.locator,
            p.display_name,p.profile_url FROM source_endpoints e LEFT JOIN endpoint_profiles p
            USING(collection,platform,locator) WHERE e.collection=? ORDER BY e.rowid""", (collection,)):
        values = terms.setdefault(ident, [])
        values.append(locator)
        if name:
            values.append(name)
        if platform == "twitter":
            handle = locator.rsplit("/", 1)[-1]
            values.extend((handle, "@" + handle))
        elif platform == "youtube":
            values.append(locator.rsplit("/", 1)[-1])
            if url:
                handle = unquote(url.rsplit("/", 1)[-1])
                values.extend((url, handle, handle.lstrip("@")))
        elif platform in {"substack", "rss"}:
            values.append(_feed_label(locator))
            host = urlsplit(locator).hostname or ""
            if host.endswith(".substack.com"):
                slug = host.removesuffix(".substack.com")
                values.extend((slug, "@" + slug))
        elif platform == "reddit":
            handle = locator.rstrip("/").rsplit("/", 1)[-1]
            values.extend((handle, "u/" + handle))
    return {key: list(dict.fromkeys(values)) for key, values in terms.items()}


def list_sources(db: sqlite3.Connection, actor: Actor, collection: str) -> dict:
    _owner(db, actor, collection)
    from .admission_classifier import settings
    _, config = settings(db, collection)
    current = {}
    pending = {}
    for row in db.execute("""SELECT i.definition,i.enabled,i.id,i.generation,r.counts
        FROM connector_instances i JOIN connector_runtime r ON r.instance_id=i.id WHERE i.collection=?""", (collection,)):
        counts=json.loads(row["counts"])
        for ep, policy in _endpoint_policies(db, json.loads(row["definition"]), config.defaults):
            protected=ep.platform=="twitter" and counts.get("author_schedule",{}).get(ep.locator,{}).get("protected")
            current[ep.platform, ep.locator] = {
                "label": ep.label, "status": "monitoring" if row["enabled"] and ep.enabled and not protected else "paused",
                **({"protected": True} if protected else {}),
                "connector_id": row["id"], "generation": row["generation"], **policy,
            }
        queued = counts.get("pending_configuration")
        if queued:
            for ep, policy in _endpoint_policies(db, queued["definition"], config.defaults):
                pending[ep.platform,ep.locator] = {"label":ep.label,"status":"pending",
                    "connector_id":row["id"],"generation":row["generation"],**policy}
    items = {}
    for row in db.execute("SELECT * FROM sources WHERE collection=?", (collection,)):
        categories = json.loads(row["categories"])
        items[row["id"]] = {"id": row["id"], "name": row["name"], "kind": row["kind"],
                            "revision": row["revision"], "aliases": json.loads(row["aliases"]),
                            "monitoring_reason":row["monitoring_reason"],
                            "research_priority":row["research_priority"],
                            "categories": categories, "category_keys": [label_key(c) for c in categories], "endpoints": []}
    for row in db.execute("""SELECT * FROM source_endpoints WHERE collection=? ORDER BY platform,locator""", (collection,)):
        platform, locator = row["platform"], row["locator"]
        live = current.pop((platform, locator), None) or pending.get((platform,locator))
        items[row["source_id"]]["endpoints"].append({"platform": platform, "locator": locator,
            "monitoring_reason":items[row["source_id"]]["monitoring_reason"],
            **(live or {"label": locator, "status": "removed", "connector_id": None, "generation": None,
                      "effective_policy": None, "routing_mixed": False})})
    if current:
        raise IntegrityError("committed connector endpoint missing from the source directory")
    for ident, terms in endpoint_search_terms(db, collection).items():
        items[ident]["search_terms"] = terms
    ordered = sorted(items.values(), key=lambda s: (label_key(s["name"]), s["id"]))
    groups: dict[str,list[tuple[str,int]]] = {}
    for item in ordered:
        for key in item["category_keys"]:
            groups.setdefault(key,[]).append((item["id"],item["revision"]))
    return {"items":ordered,"profiles":endpoint_profiles(db, collection),"category_revisions":{key:fingerprint(sorted(members)) for key,members in groups.items()}}


def source_choices(db: sqlite3.Connection, collection: str) -> list[dict]:
    choices = {r["id"]:{"id":r["id"],"name":r["name"],"revision":r["revision"],
        "monitoring_reason":r["monitoring_reason"],"research_priority":r["research_priority"],
        "aliases":json.loads(r["aliases"]),"endpoints":[]}
        for r in db.execute("SELECT * FROM sources WHERE collection=? ORDER BY name COLLATE NOCASE,id",(collection,))}
    for row in db.execute("SELECT source_id,locator FROM source_endpoints WHERE collection=? ORDER BY platform,locator",(collection,)):
        choices[row["source_id"]]["endpoints"].append(row["locator"])
    for ident, terms in endpoint_search_terms(db, collection).items():
        choices[ident]["search_terms"] = terms
    return list(choices.values())


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AddLibraryAuthorInput(Input):
    author_key: str = Field(min_length=1, max_length=4096)
    verified_handle: bool


def library_authors(db: sqlite3.Connection, actor: Actor, collection: str,
                    query: str = "", offset: int = 0) -> dict:
    _owner(db, actor, collection)
    if len(query) > MAX_LABEL or not 0 <= offset <= 1_000_000:
        raise ValueError("invalid library author search")
    needle = query.strip().casefold()
    rows = db.execute(f"""WITH bylines AS (
        SELECT u.author_key, min(u.display) AS display, t.author_key AS handle,
            count(*) AS document_count
        {LIBRARY_BYLINE_ROWS}
        GROUP BY u.author_key,t.author_key
        HAVING ?='' OR max(instr(lower(u.display),lower(?)))>0
            OR instr(lower(u.author_key),lower(ltrim(?,'@')))>0
    )
    SELECT b.*,coalesce(e.source_id,l.source_id) AS source_id FROM bylines b
        LEFT JOIN source_endpoints e ON e.collection=? AND e.platform='twitter'
            AND e.locator='https://x.com/'||b.handle
        LEFT JOIN source_library_bylines l ON l.collection=? AND l.author_key=b.author_key
            AND b.handle IS NULL
        ORDER BY b.document_count DESC,b.display COLLATE NOCASE,b.author_key,b.handle
        LIMIT ? OFFSET ?""", (collection, needle, needle, needle, collection, collection,
                              LIBRARY_AUTHOR_PAGE + 1, offset)).fetchall()
    return {"items": [dict(row) for row in rows[:LIBRARY_AUTHOR_PAGE]],
            "previous_offset": max(0, offset - LIBRARY_AUTHOR_PAGE) if offset else None,
            "next_offset": offset + LIBRARY_AUTHOR_PAGE if len(rows) > LIBRARY_AUTHOR_PAGE else None}


def add_library_author(db: sqlite3.Connection, actor: Actor, collection: str,
                       model: AddLibraryAuthorInput) -> dict:
    _owner(db, actor, collection, write=True)
    with db:
        row = db.execute(f"""SELECT u.display {LIBRARY_BYLINE_ROWS}
            AND u.author_key=? AND (t.author_key IS NOT NULL)=?
            ORDER BY u.display LIMIT 1""", (collection, model.author_key, model.verified_handle)).fetchone()
        if row is None:
            raise Conflict("This byline is no longer in the library. Refresh the list and try again.")
        if model.verified_handle:
            handle = normalize_twitter_author_key(model.author_key)
            if not handle or handle != model.author_key:
                raise IntegrityError("invalid verified library handle")
            locator = "https://x.com/" + handle
            source = endpoint_source(db, collection, "twitter", locator)
            if source:
                return {"source_id": source["id"]}
            ident = _new_source(db, collection, row["display"], "person")
            db.execute("""INSERT INTO source_endpoints(collection,platform,locator,source_id)
                          VALUES (?,'twitter',?,?)""", (collection, locator, ident))
        else:
            link = db.execute("""SELECT source_id FROM source_library_bylines
                WHERE collection=? AND author_key=?""", (collection, model.author_key)).fetchone()
            if link:
                return {"source_id": link["source_id"]}
            ident = _new_source(db, collection, row["display"], "unknown")
            db.execute("""INSERT INTO source_library_bylines(collection,author_key,source_id)
                          VALUES (?,?,?)""", (collection, model.author_key, ident))
    return {"source_id": ident}


class EditInput(Input):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=MAX_LABEL)
    kind: SourceKind
    aliases: list[str] = Field(max_length=MAX_LABELS)
    categories: list[str] = Field(max_length=MAX_LABELS)
    monitoring_reason: str | None = Field(default=None,max_length=2048)
    research_priority: ResearchPriority | None = None


class RenameCategoryInput(Input):
    key: str = Field(min_length=1,max_length=1024)
    name: str = Field(min_length=1,max_length=MAX_LABEL)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class DeleteInput(Input):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    revision: int = Field(ge=1)
    check_only: bool = False


class MergeInput(Input):
    target_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    target_revision: int = Field(ge=1)
    other_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    other_revision: int = Field(ge=1)


class SeparateInput(Input):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    revision: int = Field(ge=1)
    platform: Literal["twitter", "youtube", "rss", "substack", "pubmed", "reddit"]
    locator: str = Field(min_length=1, max_length=2048)


def edit(db: sqlite3.Connection, actor: Actor, collection: str, model: EditInput) -> dict:
    _owner(db, actor, collection, write=True)
    name = _label(model.name)
    aliases = _labels(model.aliases, exclude=name)
    categories = _labels(model.categories)
    with db:
        row = _entry(db, collection, model.id, model.revision)
        reason = row["monitoring_reason"] if model.monitoring_reason is None else _reason(model.monitoring_reason)
        priority = model.research_priority or row["research_priority"]
        if (name, model.kind, _encode(aliases), _encode(categories), reason, priority) != (
                row["name"], row["kind"], row["aliases"], row["categories"], row["monitoring_reason"],row["research_priority"]):
            db.execute("""UPDATE sources SET name=?,kind=?,aliases=?,categories=?,monitoring_reason=?,research_priority=?,revision=revision+1
                          WHERE collection=? AND id=?""",
                       (name, model.kind, _encode(aliases), _encode(categories), reason, priority, collection, model.id))
    return list_sources(db, actor, collection)


class SourceDeleteBlocked(Conflict):
    """An otherwise current source still has dependent records."""


def _has_documents(db: sqlite3.Connection, actor: Actor, collection: str, ident: str) -> bool:
    from .author_aliases import project_authors
    from docsrc.export.corpus import sx_key
    from .source_filter import load_source_filter

    source = load_source_filter(db, actor, collection, ident)
    match, args = source.document(collection)
    if db.execute(f"""SELECT 1 FROM documents s
        LEFT JOIN library_catalog c ON c.document_id=s.id
        WHERE s.collection=? AND s.visibility IN ('active','withdrawn')
        AND ({match} OR EXISTS (
            SELECT 1 FROM delivery_events e JOIN delivery_ext_assessments a ON a.event_id=e.id
            WHERE e.collection=s.collection AND e.document_id=s.id AND e.kind='accepted'
            AND json_extract(a.assessment,'$.extensions."source_profile/v1".monitored_source_id')=?
        )) LIMIT 1""", (collection, *args, ident)).fetchone():
        return True
    # Withdrawal clears the searchable byline projection. Retained metadata
    # still has the authors the Library would use if the document were active.
    if source.names:
        names = set(source.names)
        for row in db.execute("""SELECT v.metadata FROM versions v
            JOIN documents s ON s.current_version_id=v.id
            LEFT JOIN library_catalog c ON c.document_id=s.id
            WHERE s.collection=? AND s.visibility IN ('active','withdrawn')
            AND c.document_id IS NULL AND s.namespace NOT IN ('tweet_status','tweet_screenshot')""", (collection,)):
            if any(sx_key(name) in names for name in json.loads(row["metadata"]).get("authors", [])):
                return True
    if source.library_bylines:
        keys = set(source.library_bylines)
        for row in db.execute("""SELECT v.metadata,v.kind,t.author_key FROM documents s
            JOIN versions v ON v.id=s.current_version_id
            LEFT JOIN tweet_match_index t ON t.document_id=s.id
            WHERE s.collection=? AND s.visibility='withdrawn' AND t.status_id IS NULL""", (collection,)):
            if any(key in keys for key, _ in project_authors(json.loads(row["metadata"]),row["kind"],row["author_key"])):
                return True
    return False


def delete(db: sqlite3.Connection, actor: Actor, collection: str, model: DeleteInput) -> dict:
    """Forget a source only when it has neither monitoring nor saved documents."""
    _owner(db, actor, collection, write=True)
    with db:
        _entry(db, collection, model.id, model.revision)
        bound = {tuple(row) for row in db.execute(
            "SELECT platform,locator FROM source_endpoints WHERE collection=? AND source_id=?",
            (collection, model.id),
        )}
        for row in db.execute("""SELECT i.definition,r.counts FROM connector_instances i
            JOIN connector_runtime r ON r.instance_id=i.id WHERE i.collection=?""", (collection,)):
            definitions = [json.loads(row["definition"])]
            pending = json.loads(row["counts"]).get("pending_configuration")
            if pending:
                definitions.append(pending["definition"])
            if any((ep.platform, ep.locator) in bound for definition in definitions for ep in endpoints(definition)):
                raise SourceDeleteBlocked("Remove configured and pending connector endpoints before deleting this source.")
        if _has_documents(db, actor, collection, model.id):
            raise SourceDeleteBlocked("This source has saved or withdrawn documents and will stay in the directory.")
        if model.check_only:
            return {"deletable": True}
        db.execute("DELETE FROM source_endpoints WHERE collection=? AND source_id=?", (collection, model.id))
        db.execute("DELETE FROM sources WHERE collection=? AND id=?", (collection, model.id))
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
        db.execute("UPDATE source_library_bylines SET source_id=? WHERE collection=? AND source_id=?",
                   (model.target_id, collection, model.other_id))
        reason = combine_reasons(target["monitoring_reason"], other["monitoring_reason"])
        db.execute("UPDATE sources SET kind=?,aliases=?,categories=?,monitoring_reason=?,revision=revision+1 WHERE collection=? AND id=?",
                   (kind, _encode(aliases), _encode(categories), reason, collection, model.target_id))
        db.execute("DELETE FROM sources WHERE collection=? AND id=?", (collection, model.other_id))
        _sync_source_name(db, collection, model.target_id)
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
        ident = _new_source(db, collection, label, kind, json.loads(row["categories"]),row["monitoring_reason"])
        db.execute("""UPDATE source_endpoints SET source_id=? WHERE collection=? AND platform=? AND locator=?""",
                   (ident, collection, model.platform, model.locator))
        db.execute("UPDATE sources SET revision=revision+1 WHERE collection=? AND id=?", (collection, model.id))
        _sync_source_name(db, collection, ident)
        prior = db.execute("""SELECT display_name FROM endpoint_profiles
            WHERE collection=? AND platform=? AND locator=?""", (collection, model.platform, model.locator)).fetchone()
        _sync_source_name(db, collection, model.id, prior[0] if prior else None)
    return list_sources(db, actor, collection)


def rename_category(db: sqlite3.Connection, actor: Actor, collection: str, model: RenameCategoryInput) -> dict:
    """Rename one category across all identities, including removed endpoints."""
    _owner(db,actor,collection,write=True)
    name = _label(model.name)
    new_key = label_key(name)
    with db:
        rows = [(r,json.loads(r["categories"])) for r in db.execute("SELECT * FROM sources WHERE collection=?",(collection,))]
        members = [(r,tags) for r,tags in rows if model.key in {label_key(t) for t in tags}]
        if not members or fingerprint(sorted((r["id"],r["revision"]) for r,_ in members)) != model.revision:
            raise Conflict("category membership changed; refresh before renaming")
        if new_key != model.key and any(new_key in {label_key(t) for t in tags} for _,tags in rows):
            raise Conflict("a category with this name already exists")
        for row,tags in members:
            renamed = _labels([name if label_key(t)==model.key else t for t in tags])
            if _encode(renamed)!=row["categories"]:
                db.execute("UPDATE sources SET categories=?,revision=revision+1 WHERE collection=? AND id=?",
                           (_encode(renamed),collection,row["id"]))
    return list_sources(db,actor,collection)


def _polling(db, collection, locator=None):
    """Only committed X schedules have an explicit polling tier."""
    from docsrc.connectors.twitter import TwitterAccount

    tiers = {}
    for (raw,) in db.execute("""SELECT definition FROM connector_instances
            WHERE collection=? AND json_extract(definition,'$.kind')='twitter'""", (collection,)):
        for ep, values in endpoint_records(json.loads(raw)):
            if locator is None or ep.locator == locator:
                tiers[ep.locator] = TwitterAccount.model_validate(values).tier
    return tiers


_PROFILE_SQL = """SELECT s.*,m.modified_at FROM sources s LEFT JOIN source_modifications m
    ON m.collection=s.collection AND m.source_id=s.id WHERE s.collection=?"""


def _profile(row):
    return {"modified_at": row["modified_at"], "monitored_source_id": row["id"], "name": row["name"], "kind": row["kind"],
            "aliases": json.loads(row["aliases"]), "categories": json.loads(row["categories"]),
            "monitoring_reason": row["monitoring_reason"], "revision": row["revision"],
            "research_priority": row["research_priority"]}


def consumer_directory(db, collection):
    items = {row["id"]: dict(_profile(row), polling_priorities={})
             for row in db.execute(_PROFILE_SQL, (collection,))}
    tiers = _polling(db, collection)
    for ident, locator in db.execute("""SELECT source_id,locator FROM source_endpoints
            WHERE collection=? AND platform='twitter'""", (collection,)):
        if locator in tiers:
            items[ident]["polling_priorities"][fingerprint(locator)] = tiers[locator]
    return items
