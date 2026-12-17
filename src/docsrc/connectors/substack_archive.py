"""One-page/one-article Substack history adapter, using the live body validator."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
import xml.etree.ElementTree as ET

from docsrc.acquisition.substack import (
    GATED_AUDIENCES, KNOWN_AUDIENCES, SubstackAccessError, parse_post, post_endpoint, verify_body,
)
from docsrc.core.commands import Actor, IntakeRequest
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentIdentity, DocumentMetadata, fingerprint
from docsrc.core.retention import identity_digest
from .base import PollLimits, scoped_fetch
from .rss import _details, feed_item_identity, item_key
from .substack import LIKELY_PAID_PREVIEW, _terminal_preview, article_packet


def url_identity(canonical):
    return DocumentIdentity("substack_post_url", canonical)


def native_identity(host, post_id):
    return DocumentIdentity("substack_post", fingerprint([host, post_id]))


def suppressed(db, collection, identities):
    return any(db.execute("SELECT 1 FROM suppressed_identities WHERE collection=? AND digest=?",
                          (collection, identity_digest(identity))).fetchone() for identity in identities)


def has_article(db, source):
    return bool(db.execute("SELECT 1 FROM artifacts WHERE version_id=? AND role='original' AND name='substack-post.html'",
                           (source["current_version_id"],)).fetchone())


def canonical_or_none(url, host):
    try:
        return post_endpoint(url, host)[0]
    except (ValueError, TypeError, AttributeError):
        return None


def parse_page(raw, host, limit):
    """The web archive currently uses offset pagination; reject ambiguous rows.

    Only the validated listing fields survive the response. Never save the
    publisher's entire response, user data, or a public preview.
    """
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            value = value.get("posts")
        if not isinstance(value, list) or len(value) > limit:
            raise ValueError
        result = []
        for entry in value:
            if not isinstance(entry, dict):
                raise ValueError
            post_id, url, slug, audience, date, title = (entry.get(k) for k in
                ("id", "canonical_url", "slug", "audience", "post_date", "title"))
            if type(post_id) is not int or not 0 < post_id <= 2**53-1 or audience not in KNOWN_AUDIENCES:
                raise ValueError
            canonical = post_endpoint(url, host)[0]
            if slug != urlsplit(canonical).path.rsplit("/", 1)[-1]:
                raise ValueError
            published = datetime.fromisoformat(date.replace("Z", "+00:00"))
            if published.utcoffset() is None:
                raise ValueError
            bylines = entry.get("publishedBylines") or []
            if not isinstance(bylines, list):
                raise ValueError
            authors = tuple(dict.fromkeys(b["name"] for b in bylines if isinstance(b, dict)
                                          and isinstance(b.get("name"), str) and b["name"].strip()))
            metadata = DocumentMetadata(title, canonical, authors, published.isoformat())
            result.append(dict(id=post_id, url=canonical, audience=audience, date=metadata.published_at,
                               title=metadata.title, authors=list(metadata.authors)))
        if len({e["id"] for e in result}) != len(result) or len({e["url"] for e in result}) != len(result):
            raise ValueError
        if any(datetime.fromisoformat(a["date"]) < datetime.fromisoformat(b["date"])
               for a, b in zip(result, result[1:])):
            raise ValueError
        return result
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        raise SubstackAccessError("Substack archive listing format or post identity could not be verified. "
                                  "Check the publication URL; the archive checkpoint has not advanced.") from None


class SubstackHistory:
    def __init__(self, scheduler, publication, definition, actor):
        self.scheduler = scheduler
        self.lib = scheduler.library
        self.db = scheduler.db
        self.publication = publication
        self.definition = definition
        self.actor = actor
        self.collection = definition.collection
        self.host = urlsplit(publication.endpoint).hostname
        self.limit = min(publication.max_article_bytes, definition.budget.bytes)
        # Provider page size is bounded by the existing configurable item
        # budget. One extra record verifies continuity of the offset cursor.
        self.page_size = min(100, definition.budget.items + 1)

    @staticmethod
    def initial_checkpoint():
        return {"offset": 0, "overlap": None}

    def fetch(self, url, size, *, authenticated=False, listing=False):
        limits = PollLimits(**self.definition.budget.model_dump())
        transport = (self.scheduler.subscriber_archive_get if listing else self.scheduler.subscriber_get) if authenticated else self.scheduler.get
        get = scoped_fetch(frozenset({self.host}), transport, limits, time.monotonic()+limits.seconds)
        return get(url, size, self.host)

    def identities(self, entry):
        return (native_identity(self.host, entry["id"]), url_identity(entry["url"]),
                feed_item_identity(self.publication.endpoint, entry["url"]),
                feed_item_identity(self.publication.endpoint, entry["url"] + "/"))

    def find(self, entry):
        ids = self.identities(entry)
        candidates = {r["id"]: r for identity in ids
                      if (r := self.lib._document(self.collection, identity)) is not None}
        # RSS GUIDs are not necessarily URLs. Match only exact canonical URL
        # plus verified feed identity evidence from the registered XML record.
        for r in self.db.execute("""SELECT d.*,v.metadata FROM documents d JOIN versions v
            ON v.id=d.current_version_id WHERE d.collection=? AND d.namespace='feed_item'
            AND (json_extract(v.metadata,'$.source_url')=? OR
                 substr(json_extract(v.metadata,'$.source_url'),1,?)=?)""",
            (self.collection, entry["url"], len(entry["url"]), entry["url"])).fetchall():
            if canonical_or_none(json.loads(r["metadata"]).get("source_url"), self.host) != entry["url"]:
                continue
            if r["visibility"] != "active":
                candidates[r["id"]] = r
                continue
            if not self.db.execute("SELECT 1 FROM artifacts WHERE version_id=? AND role='provider_record' AND name='item.xml'",
                                   (r["current_version_id"],)).fetchone():
                continue
            node = ET.fromstring(self.lib.read_artifact(self.actor, r["id"], r["current_version_id"],
                                                       "provider_record", "item.xml", self.collection))
            expected = feed_item_identity(self.publication.endpoint, item_key(node))
            if (self.lib._document(self.collection, expected) is not None
                    and self.lib._document(self.collection, expected)["id"] == r["id"]
                    and canonical_or_none(_details(node)[0].source_url, self.host) == entry["url"]):
                candidates[r["id"]] = r
        if len(candidates) > 1:
            raise SubstackAccessError("Multiple saved sources match the archive post. Resolve the duplicate source identities before resuming.")
        return next(iter(candidates.values()), None)

    def bind(self, source, entry):
        for identity in self.identities(entry)[:3]:
            self.lib.add_alias(self.actor, source["id"], identity,
                               "Verified same-publication Substack post ID and canonical URL.", self.collection)

    def verify_saved(self, source, entry):
        # A slug can be reused. A previously acquired body must establish
        # the same provider ID, not just the same publication URL. Include
        # metadata-only revisions reusing exactly the original HTML asset.
        rows = self.db.execute("""SELECT o.detail FROM observations o JOIN versions v ON v.id=o.version_id
            JOIN artifacts a ON a.version_id=v.id AND a.role='original' AND a.name='substack-post.html'
            JOIN artifacts current ON current.version_id=? AND current.role='original' AND current.name=a.name
              AND current.sha256=a.sha256
            WHERE v.document_id=? AND o.producer IN ('substack-subscriber','substack-archive')""",
            (source["current_version_id"],source["id"])).fetchall()
        ids = {int(m[1]) for row in rows if (m:=re.search(r"\bpost_id=(\d+);",row["detail"]))}
        if ids != {entry["id"]}:
            raise SubstackAccessError("The saved Substack article and archive listing do not establish the same post ID. "
                                      "Inspect the saved source before resuming.")
        self.bind(source, entry)

    def settle(self, state, outcome):
        entry = state["pending"].pop(0)
        state["counts"][outcome] += 1
        state["oldest_at"] = entry["date"]

    def prepare(self, state):
        if not state["pending"]:
            url = "https://" + self.host + "/api/v1/archive?" + urlencode(
                {"sort": "new", "offset": state["offset"], "limit": self.page_size})
            return lambda: ("page", self.fetch(url,
                min(self.publication.max_feed_bytes, self.definition.budget.bytes),
                authenticated=self.publication.acquisition == "subscriber", listing=True))
        entry = state["pending"][0]
        ids = self.identities(entry)
        request_id = "post-" + fingerprint([entry["id"]])
        if suppressed(self.db, self.collection, ids) or self.db.execute(
                "SELECT 1 FROM revoked_requests WHERE collection=? AND actor=? AND id=?",
                (self.collection, self.actor.id, request_id)).fetchone():
            self.settle(state, "skipped")
            return None
        source = self.find(entry)
        if source is not None and source["visibility"] != "active":
            self.settle(state, "skipped")
            return None
        if self.db.execute("SELECT 1 FROM requests WHERE collection=? AND actor=? AND id=?",
                           (self.collection, self.actor.id, request_id)).fetchone():
            receipt = self.lib.receipt(self.actor, self.collection, request_id)
            self.bind({"id": receipt.document_id}, entry)
            self.settle(state, "saved" if receipt.status == "saved" else "existing")
            return None
        if source is not None and has_article(self.db, source):
            self.verify_saved(source, entry)
            self.settle(state, "existing")
            return None
        gated = entry["audience"] in GATED_AUDIENCES
        if gated and self.publication.acquisition != "subscriber":
            self.settle(state, "skipped")
            return None
        _, endpoint = post_endpoint(entry["url"], self.host)
        authenticated = gated and "preview_words" in entry
        def get():
            try:
                raw = self.fetch(endpoint, self.limit, authenticated=authenticated)
            except HTTPError as error:
                if gated and not authenticated and error.code in (401, 403):
                    return ("preview", None)
                raise
            return ("body" if authenticated or not gated else "preview", raw)
        return get

    def accept(self, state, result):
        phase, raw = result
        if phase == "page":
            page = parse_page(raw, self.host, self.page_size)
            overlap = state["overlap"]
            overlap_index = next((i for i,e in enumerate(page) if e["id"]==overlap), None)
            if overlap is not None:
                # A newly published post can shift the previous last row
                # farther into this page. Resume after the verified marker.
                # If the marker disappears, do not silently skip posts.
                if overlap_index is None:
                    raise SubstackAccessError("Publication archive changed during pagination. Cancel and start archival again; "
                                              "already saved articles will be reused.")
            new = page[overlap_index+1:] if overlap is not None else page
            if not new:
                if overlap_index is not None and overlap_index > 0:
                    state["offset"] += overlap_index
                    return
                state["finished"] = True
                return
            state["pending"] = [e for e in new if datetime.fromisoformat(e["date"]) <= datetime.fromisoformat(state["anchor"])]
            state["offset"] += len(page) - 1
            state["overlap"] = page[-1]["id"]
            return
        entry = state["pending"][0]
        if phase == "preview" and raw is None:
            entry["preview_words"] = 0
            return
        post = parse_post(raw, entry["url"])
        if post.id != entry["id"] or post.audience != entry["audience"]:
            raise SubstackAccessError("Substack archive listing and article response disagree on identity or audience. "
                                      "Cancel and restart archival to refresh the listing.")
        if phase == "preview":
            entry["preview_words"] = post.words
            return
        verify_body(post, preview_words=entry.get("preview_words", 0))
        if post.audience in GATED_AUDIENCES and _terminal_preview(post.html, entry["url"]):
            raise SubstackAccessError("Subscriber body still contains the public preview marker. Refresh the local cookie and resume.")
        ids = self.identities(entry)
        if suppressed(self.db, self.collection, ids):
            self.settle(state, "skipped")
            return
        source = self.find(entry)
        assets = ()
        tags = ()
        if source is not None:
            if source["visibility"] != "active":
                self.settle(state, "skipped")
                return
            if has_article(self.db, source):
                self.verify_saved(source, entry)
                self.settle(state, "existing")
                return
            old = self.db.execute("SELECT metadata FROM versions WHERE id=?", (source["current_version_id"],)).fetchone()
            tags = tuple(t for t in json.loads(old["metadata"])["tags"] if t != LIKELY_PAID_PREVIEW)
            for a in self.db.execute("SELECT role,name,media_type FROM artifacts WHERE version_id=? AND role='provider_record'",
                                     (source["current_version_id"],)).fetchall():
                assets += (Artifact(a["role"], a["name"], a["media_type"], self.lib.read_artifact(
                    self.actor, source["id"], source["current_version_id"], a["role"], a["name"], self.collection)),)
            self.bind(source, entry)
        metadata = DocumentMetadata(entry["title"], entry["url"], tuple(entry["authors"]), entry["date"], tags)
        evidence = Artifact("provider_record", "substack-archive-record.json", "application/json",
                            json.dumps({k: v for k, v in entry.items() if k != "preview_words"},
                                       ensure_ascii=True, sort_keys=True).encode())
        packet, article_tags = article_packet(ids[2], metadata, post, self.scheduler.clock(),
                                               (*assets, evidence), producer="substack-archive")
        packet = replace(packet, metadata=replace(metadata, tags=(*tags, *article_tags)))
        receipt = self.lib.save(self.actor, IntakeRequest("post-" + fingerprint([entry["id"]]),
            self.collection, AdmissionPolicy.AUTO_SAVE, packet), delivery_enabled=False)
        self.bind({"id": receipt.document_id}, entry)
        self.settle(state, "saved" if receipt.status == "saved" else "existing")


def reconcile_live(scheduler, lease, result):
    """Keep an archived article from being replaced by a subsequent RSS preview."""
    host = urlsplit(lease.author_key).hostname
    collection = lease.definition.collection
    actor = Actor("connector-" + lease.generation, frozenset({collection}), can_save=True, can_manage_identity=True)
    items = []
    for item in result.items:
        canonical = canonical_or_none(item.metadata.source_url, host)
        if canonical is None or item.change != "upsert":
            items.append(item)
            continue
        identity = url_identity(canonical)
        source = scheduler.library._document(collection, identity)
        if source is None:
            # Preserve deletion fences for a later feed GUID/canonical alias.
            if suppressed(scheduler.db, collection, [identity]):
                continue
            items.append(item)
            continue
        if source["visibility"] != "active" or suppressed(scheduler.db, collection, [item.identity]):
            continue
        scheduler.library.add_alias(actor, source["id"], item.identity,
                                    "Verified same-publication archive and RSS post URL.", collection)
        if not has_article(scheduler.db, source):
            items.append(item)
    return replace(result, items=tuple(items))
