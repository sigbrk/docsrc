"""Owner-confirmed author grouping for display-name-only tweet screenshots.

These rules organize the collection's derived author catalog. They do not
assert provider identity, modify accepted source versions or enable tweet
identity reconciliation. The private rule file travels with the collection.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unicodedata
from urllib.parse import urlsplit

from docsrc.acquisition.tweet_identity import normalize_twitter_author_key
from docsrc.export.corpus import sx_key, sx_meta_authors
from .collections import require_collection_writable, validate_collection_id
from .commands import Actor, Conflict, CoreError, IntegrityError
from .filesystem import fsync_dir, read_regular
from .models import fingerprint

LIMIT=512*1024
MAX_RULES=2000


def rule_path(state: Path, collection: str) -> Path:
    return state/("author-aliases-"+validate_collection_id(collection)+".json")


def alias_key(label: str) -> str:
    if not isinstance(label,str) or len(label.encode())>512 or "@" in label or any(ord(c)<32 or ord(c)==127 for c in label):
        return ""
    key=sx_key(label)
    return "" if key in {"", "unknown", "unknown author", "anonymous"} or len(key.encode())>512 else key


def load_rules(state: Path, collection: str) -> dict:
    path=rule_path(state,collection)
    if not os.path.lexists(path):
        return {}
    try:
        value=json.loads(read_regular(path,LIMIT))
        if not isinstance(value,dict) or len(value)>MAX_RULES:
            raise ValueError("invalid author rule count")
        for key,rule in value.items():
            if (not key or key!=alias_key(key) or not isinstance(rule,dict) or set(rule)!={"handle","display"}
                    or not isinstance(rule["handle"],str) or not rule["handle"]
                    or normalize_twitter_author_key(rule["handle"])!=rule["handle"]
                    or not isinstance(rule["display"],str) or len(rule["display"].encode())>1024
                    or any(ord(c)<32 or ord(c)==127 for c in rule["display"])
                    or not (rule["display"]=="@"+rule["handle"] or rule["display"].casefold().endswith(" (@"+rule["handle"]+")"))):
                raise ValueError("invalid author rule")
        return value
    except (CoreError,OSError,TypeError,ValueError) as exc:
        raise IntegrityError("invalid collection author alias configuration") from exc


def _save_rules(state: Path, collection: str, rules: dict) -> None:
    path=rule_path(state,collection)
    data=json.dumps(rules,ensure_ascii=True,sort_keys=True,separators=(",",":")).encode()
    if len(rules)>MAX_RULES or len(data)>LIMIT:
        raise CoreError("author rule limit reached")
    fd,name=tempfile.mkstemp(prefix=".author-aliases-",dir=state)
    temp=Path(name)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp,path)
        fsync_dir(state)
    finally:
        temp.unlink(missing_ok=True)


def unresolved_label(metadata: dict) -> str | None:
    labels=metadata.get("authors") or []
    if len(labels)==1 and alias_key(labels[0]):
        return labels[0].strip()
    return None


def verified_display(metadata: dict, handle: str) -> str:
    labels=metadata.get("authors") or []
    suffix=" (@"+handle+")"
    label=next((v for v in labels if v.casefold().endswith(suffix)),None)
    if label is None and len(labels)==1 and sx_key(labels[0])!=handle and alias_key(labels[0]):
        label=labels[0].strip()+suffix
    return label if label and not any(ord(c)<32 or ord(c)==127 for c in label) else "@"+handle


def search_aliases(library, actor: Actor, collection: str, choices: dict[str, str],
                   variants: dict[str, set[str]], handles: set[str],
                   profile_names: dict[str, str] | None = None) -> dict[str, list[str]]:
    """Decorate existing search values with their evidenced and owner-assigned names."""
    if not choices:
        return {}
    aliases={key:set(variants.get(key,())) for key in choices}
    for name,rule in load_rules(library.installation.state,collection).items():
        if rule["handle"] in handles:
            aliases[rule["handle"]].add(name)
    for handle in handles.intersection(profile_names or {}):
        aliases[handle].add(profile_names[handle])
    if actor.can_manage_identity and actor.can_review:
        sources={}
        for row in library.db.execute("""SELECT s.id,s.name,s.aliases,e.platform,e.locator
            FROM sources s LEFT JOIN source_endpoints e ON (e.collection,e.source_id)=(s.collection,s.id)
            WHERE s.collection=?""",(collection,)):
            if row["id"] not in sources:
                sources[row["id"]]=({row["name"],*json.loads(row["aliases"])},set())
            names,linked=sources[row["id"]]
            if row["platform"]=="twitter":
                linked.add(row["locator"].rsplit("/",1)[-1].casefold())
            elif row["platform"]=="substack":
                host=urlsplit(row["locator"]).hostname or ""
                if host.endswith(".substack.com"):
                    names.add(host.removesuffix(".substack.com"))
        named=choices.keys()-handles
        for names,linked in sources.values():
            # Explicit endpoint identity takes precedence for X. For other
            # authors, use the owner's exact registered names and aliases.
            keys=(linked&handles)|({sx_key(name) for name in names}&named)
            for key in keys:
                aliases[key].update(names)
    result={}
    for key,value in choices.items():
        other={}
        for label in sorted(aliases[key],key=lambda name:(name.casefold(),name)):
            if label.strip() and label.casefold()!=value.casefold():
                other.setdefault(label.casefold(),label)
        if other:
            result[value]=list(other.values())
    return result


def project_authors(metadata: dict, kind: str, tweet_handle: str | None,
                    rules: dict | None = None) -> tuple[tuple[str,str],...]:
    # Only the caller's screenshot namespace can supply rules. Explicit
    # handles always take precedence over a display-name mapping.
    handle=normalize_twitter_author_key(tweet_handle) if kind=="tweet" else ""
    if handle:
        return ((handle,verified_display(metadata,handle)),)
    if kind=="tweet" and not tweet_handle and rules:
        label=unresolved_label(metadata)
        rule=rules.get(alias_key(label)) if label else None
        if rule:
            return ((rule["handle"],rule["display"]),)
    authors={}
    for label in metadata.get("authors") or []:
        for key in sx_meta_authors({"authors":[label]}):
            authors[key]=label
    return tuple(sorted(authors.items()))


def repair_tweet_author_projections(library, collection: str) -> int:
    """Repair only derived current tweet author rows, using recorded evidence.

    Called on explicit view regeneration; no source changes, model calls or
    reconstruction of missing catalog/FTS rows.
    """
    db=library.db
    require_collection_writable(db,collection)
    rules=load_rules(library.installation.state,collection)
    rows=db.execute("""SELECT s.id AS document_id,s.namespace,v.metadata,t.author_key,c.rowid AS catalog_rowid
        FROM documents s JOIN versions v ON v.id=s.current_version_id
        JOIN library_catalog c ON c.document_id=s.id AND c.version_id=v.id
        JOIN library_keywords f ON f.rowid=c.rowid
        LEFT JOIN tweet_match_index t ON t.document_id=s.id
        WHERE s.collection=? AND s.visibility='active' AND v.kind='tweet'
        ORDER BY s.id""",(collection,)).fetchall()
    old={}
    for row in db.execute("""SELECT u.document_id,u.author_key,u.display FROM library_authors u
        JOIN library_catalog c ON c.document_id=u.document_id JOIN documents s ON s.id=c.document_id
        WHERE s.collection=? AND s.visibility='active' AND c.kind='tweet'
        ORDER BY u.document_id,u.author_key""",(collection,)):
        old.setdefault(row["document_id"],[]).append((row["author_key"],row["display"]))
    changes=0
    with db:
        for row in rows:
            source=row["document_id"]
            pairs=project_authors(json.loads(row["metadata"]),"tweet",row["author_key"],
                                  rules if row["namespace"]=="tweet_screenshot" else None)
            if tuple(old.get(source,[]))==pairs:
                continue
            db.execute("DELETE FROM library_authors WHERE document_id=?",(source,))
            db.executemany("INSERT INTO library_authors VALUES (?,?,?)",((source,k,v) for k,v in pairs))
            author_text=unicodedata.normalize("NFKC"," ".join(v for _,v in pairs)).casefold()
            db.execute("UPDATE library_keywords SET authors=? WHERE rowid=?",(author_text,row["catalog_rowid"]))
            changes+=1
    return changes


def _scan(library, collection: str, rules: dict) -> tuple[dict,dict]:
    groups={}
    accounts={}
    # Only current active registered metadata is read; no document text,
    # model request or provider lookup. Unverified handles are never targets.
    for row in library.db.execute("""SELECT s.id AS document_id,v.id AS version_id,s.namespace,
        v.metadata,t.author_key FROM documents s JOIN versions v ON v.id=s.current_version_id
        LEFT JOIN tweet_match_index t ON t.document_id=s.id
        WHERE s.collection=? AND s.visibility='active' AND v.kind='tweet'
        ORDER BY s.id""",(collection,)):
        meta=json.loads(row["metadata"])
        handle=normalize_twitter_author_key(row["author_key"])
        sample={"document_id":row["document_id"],"version_id":row["version_id"]}
        if handle:
            label=verified_display(meta,handle)
            account=accounts.setdefault(handle,{"handle":handle,"display":label,"sources":0,"names":set(),"sample":sample})
            account["sources"]+=1
            if label!="@"+handle:
                # Retain all evidenced name variants for matching; prefer
                # a deterministic full label over a handle-only display.
                account["names"].add(alias_key(label[:-len(" (@"+handle+")")]))
                if account["display"]=="@"+handle or label<account["display"]:
                    account["display"]=label
                    account["sample"]=sample
            continue
        if row["namespace"]!="tweet_screenshot" or row["author_key"]:
            continue
        label=unresolved_label(meta)
        if not label:
            continue
        key=alias_key(label)
        group=groups.setdefault(key,{"alias":key,"display":label,"members":[],"sample":sample})
        group["members"].append((row["document_id"],row["version_id"],label))
    for key in rules:
        groups.setdefault(key,{"alias":key,"display":key,"members":[],"sample":None})
    by_name={}
    for account in accounts.values():
        for name in account["names"]:
            if name:
                by_name.setdefault(name,[]).append(account["handle"])
    for key,group in groups.items():
        group["mapping"]=rules.get(key)
        group["candidates"]=sorted(by_name.get(key,[]))
        group["digest"]=fingerprint({"alias":key,"members":group["members"],
            "mapping":group["mapping"],"candidates":group["candidates"]})
    return groups,accounts


def review(library, actor: Actor, collection: str, *, limit: int=25, offset: int=0,
           view: str="unresolved", query: str="") -> dict:
    actor.require(collection)
    if not actor.can_manage_identity:
        raise CoreError("author review requires owner access")
    if not 1<=limit<=100 or not 0<=offset<=1000000 or view not in {"unresolved","mapped","all"} or len(query.encode())>512:
        raise ValueError("invalid author review page")
    groups,accounts=_scan(library,collection,load_rules(library.installation.state,collection))
    q=sx_key(query)
    candidates=sorted((g for g in groups.values() if
        (view=="all" or (view=="mapped")==bool(g["mapping"])) and
        (not q or q in g["alias"] or any(q in h for h in g["candidates"]) or
         (g["mapping"] and q in g["mapping"]["handle"]))),
        key=lambda g:(not bool(g["candidates"]),g["alias"]))
    items=[]
    for group in candidates[offset:offset+limit]:
        matches=[]
        for handle in group["candidates"][:10]:
            a=accounts[handle]
            matches.append({k:v for k,v in a.items() if k!="names"})
        items.append({k:v for k,v in group.items() if k not in {"members","candidates"}}|
                     {"sources":len(group["members"]),"candidate_count":len(group["candidates"]),"candidates":matches})
    return {"items":items,"total":len(candidates),"next_offset":offset+limit if len(candidates)>offset+limit else None,
            "unresolved":sum(not g["mapping"] for g in groups.values()),
            "mapped":sum(bool(g["mapping"]) for g in groups.values()),"known_accounts":len(accounts)}


def resolve(library, actor: Actor, collection: str, *, alias: str, digest: str,
            handle: str | None) -> dict:
    actor.require(collection,save=True)
    require_collection_writable(library.db,collection)
    if not actor.can_manage_identity:
        raise CoreError("author review requires owner access")
    if not alias or alias_key(alias)!=alias:
        raise ValueError("select an exact author review alias")
    library.recover()
    db=library.db
    if db.execute("SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",(collection,)).fetchone():
        raise Conflict("settle the current semantic job before changing author groups")
    rules=load_rules(library.installation.state,collection)
    groups,accounts=_scan(library,collection,rules)
    group=groups.get(alias)
    if group is None or digest!=group["digest"]:
        raise Conflict("author review changed; scan again before applying")
    if handle is None:
        if alias not in rules:
            raise Conflict("no approved author mapping to remove")
        rules.pop(alias)
    else:
        handle=normalize_twitter_author_key(handle)
        if not handle or handle not in accounts or not group["members"]:
            raise ValueError("select an existing evidenced Twitter handle and a nonempty screenshot group")
        rules[alias]={"handle":handle,"display":accounts[handle]["display"]}
    # These are derived catalog writes, not source edits. Invalidate
    # generated views before changing membership; the next refresh uses the
    # same canonical author keys. No tweet_match_index or version changes.
    from .author_views import invalidate, refresh_enabled
    invalidate(library,collection)
    updated=missing=0
    with db:
        for document_id,version_id,label in group["members"]:
            row=db.execute("""SELECT c.rowid FROM library_catalog c JOIN library_keywords f ON f.rowid=c.rowid
                JOIN documents s ON s.id=c.document_id AND s.current_version_id=c.version_id
                WHERE c.document_id=? AND c.version_id=? AND s.collection=? AND s.visibility='active'""",
                (document_id,version_id,collection)).fetchone()
            if row is None:
                missing+=1
                continue
            pairs=project_authors({"authors":[label]},"tweet",None,rules)
            db.execute("DELETE FROM library_authors WHERE document_id=?",(document_id,))
            db.executemany("INSERT INTO library_authors VALUES (?,?,?)",((document_id,k,v) for k,v in pairs))
            author_text=unicodedata.normalize("NFKC"," ".join(v for _,v in pairs)).casefold()
            db.execute("UPDATE library_keywords SET authors=? WHERE rowid=?",(author_text,row["rowid"]))
            updated+=1
        # The rule is durable desired state, and catalog projections are
        # disposable. If interrupted between file publication and DB commit,
        # applying the current rule again or library reconcile repairs them.
        _save_rules(library.installation.state,collection,rules)
    refresh_enabled(library,collection)
    return {"alias":alias,"mapping":rules.get(alias),"updated":updated,"catalog_missing":missing}
