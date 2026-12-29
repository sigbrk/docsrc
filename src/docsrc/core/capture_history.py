"""Collection-local public locator matching without fetching source content."""
from __future__ import annotations

import sqlite3
from urllib.parse import unquote_plus, urlsplit

from .models import DocumentIdentity
from .retention import identity_digest


def lookup_keys(locator: str) -> tuple[set[str], set[DocumentIdentity]]:
    from docsrc.acquisition.identity_hint import reference_identity
    from docsrc.acquisition.network import clean_url
    from docsrc.acquisition.substack import native_host, post_endpoint, SubstackAccessError

    locator=clean_url(locator)
    parts=urlsplit(locator)
    urls={locator}
    lookup=parts if parts.fragment.startswith(("/", "!")) else parts._replace(fragment="")
    urls.add(lookup.geturl())
    query=[]
    for field in lookup.query.split("&"):
        name=unquote_plus(field.partition("=")[0]).lower()
        if not name.startswith("utm_") and name not in {"fbclid","gclid","msclkid"}:
            query.append(field)
    urls.add(lookup._replace(query="&".join(query)).geturl())
    identities=set()
    if native_host(parts.hostname or ""):
        try:
            canonical,_=post_endpoint(locator,parts.hostname)
        except SubstackAccessError:
            pass
        else:
            urls.add(canonical)
            identities.add(DocumentIdentity("substack_post_url",canonical))
    for url in urls:
        try:
            identity=reference_identity(url,"auto",None,None)
        except ValueError:
            identity=None
        if identity:
            identities.add(identity)
        identities.add(DocumentIdentity("bookmark",url))

    return urls, identities


def seen_keys(identity: dict | None, locator: str | None) -> set[str]:
    keys = {identity_digest(DocumentIdentity(**identity))} if identity else set()
    if locator:
        try:
            _, identities = lookup_keys(locator)
        except ValueError:
            # Non-public or non-URL inputs cannot be queried by the popup.
            return keys
        # A native ID covers handle changes and URL variants in a single row.
        native = {i for i in identities if i.namespace not in {"web", "bookmark"}}
        keys.update(identity_digest(i) for i in (native or identities))
    return keys


def plan_keys(plan: dict) -> set[str]:
    if plan["kind"] == "request":
        return seen_keys(None, plan["request"].get("locator"))
    keys = set()
    for packet in plan.get("packets", []):
        if url := packet["metadata"].get("source_url"):
            keys.update(seen_keys(packet["identity"], url))
    return keys


def remember(db: sqlite3.Connection, collection: str, actor: str, request_id: str,
             seen_at: str, keys: set[str]) -> None:
    """Run inside the admission/staging transaction. Never refresh dates on replay."""
    if not keys or any(db.execute("SELECT 1 FROM suppressed_identities WHERE collection=? AND digest=?",
                                  (collection, key)).fetchone() for key in keys):
        return
    db.executemany("""INSERT INTO capture_seen(collection,actor,request_id,digest,seen_at)
        VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING""",
        ((collection, actor, request_id, key, seen_at) for key in keys))
