"""One-page/one-article Substack history adapter, using the live body validator."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from docsrc.acquisition.render import plain_html
from docsrc.acquisition.substack import (
    GATED_AUDIENCES, KNOWN_AUDIENCES, SubstackAccessError, archive_listing_url, parse_post, post_endpoint, verify_body,
)
from docsrc.core.commands import Actor, CoreError, IntakeRequest
from docsrc.core.filesystem import verify
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentIdentity, DocumentMetadata, fingerprint
from docsrc.core.retention import suppressed
from .base import HistoricalStep, PollBudgetExceeded, PollLimits, history_request_id, scoped_fetch
from .rss import CONTENT, _details, _text, feed_item_identity, item_key, publication_date
from .substack import LIKELY_PAID_PREVIEW, _terminal_preview, article_packet, publication_feed


def url_identity(canonical):
    return DocumentIdentity("substack_post_url", canonical)


def native_identity(host, post_id):
    return DocumentIdentity("substack_post", fingerprint([host, post_id]))


def entry_identities(endpoint, entry):
    """Exact identities shared by historical acquisition and deletion."""
    return (native_identity(urlsplit(endpoint).hostname, entry["id"]), url_identity(entry["url"]),
            feed_item_identity(endpoint, entry["url"]),
            feed_item_identity(endpoint, entry["url"] + "/"))


def has_article(db, source):
    return bool(db.execute("SELECT 1 FROM artifacts WHERE version_id=? AND role='original' AND name='substack-post.html'",
                           (source["current_version_id"],)).fetchone())


def article_post_ids(db, source):
    """IDs corroborated by observations of the current exact HTML body."""
    rows = db.execute("""SELECT o.detail FROM observations o JOIN versions v ON v.id=o.version_id
            JOIN artifacts a ON a.version_id=v.id AND a.role='original' AND a.name='substack-post.html'
            JOIN artifacts current ON current.version_id=? AND current.role='original' AND current.name=a.name
              AND current.sha256=a.sha256
            WHERE v.document_id=? AND o.producer IN ('substack-subscriber','substack-archive','substack-public')""",
            (source["current_version_id"],source["id"])).fetchall()
    return {int(m[1]) for row in rows if (m:=re.search(r"\bpost_id=(\d+);",row["detail"]))}

def canonical_or_none(url, host):
    try:
        return post_endpoint(url, host)[0]
    except (ValueError, TypeError, AttributeError):
        return None


def verified_deleted_post_urls(library, source, identities):
    """Derive the stable archive URL from exact accepted RSS item evidence.

    An arbitrary document URL is not sufficient: the serialized item must
    reproduce a known feed-scoped identity for this source. This also covers
    withdrawn previews and earlier revisions without mutating their aliases.
    """
    result=set()
    if not any(identity.namespace=="feed_item" for identity in identities):
        return result
    for row in library.db.execute("""SELECT a.path,a.sha256,a.size FROM artifacts a
        JOIN versions v ON a.version_id=v.id WHERE v.document_id=?
        AND a.role='provider_record' AND a.name='item.xml'""",(source["id"],)):
        try:
            node=ET.fromstring(verify(library._path(row["path"]),row["sha256"],row["size"]))
            metadata,_,_=_details(node)
            host=urlsplit(metadata.source_url or "").hostname or ""
            canonical=canonical_or_none(metadata.source_url,host)
            if canonical is None:
                continue
            feed=publication_feed("https://"+host+"/feed")
            if feed_item_identity(feed,item_key(node)) not in identities:
                continue
            alias=url_identity(canonical)
            existing=library._document(source["collection"],alias)
            if (existing is None or existing["id"]==source["id"]) and not suppressed(library.db,source["collection"],[alias]):
                result.add(alias)
        except (CoreError,OSError,ValueError,TypeError,ET.ParseError):
            # The ordinary deletion manifest still detects corrupt/missing
            # registered bytes. Never infer an alias from unverifiable XML.
            continue
    return result


def parse_page(raw, host):
    """Read a cursor-paginated web archive page and reject ambiguous rows.

    Only the validated listing fields survive the response. Never save the
    publisher's entire response, user data, or a public preview.
    """
    try:
        envelope = json.loads(raw)
        if not isinstance(envelope, dict):
            raise ValueError
        value, cursor = envelope.get("posts"), envelope.get("nextCursor")
        archive_listing_url(host, cursor)
        # Bound validation work even if the provider changes its default.
        if not isinstance(value, list) or len(value) > 50:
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
        return result, cursor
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

    @staticmethod
    def initial_checkpoint():
        return {"cursor": None, "seen": [], "pages": 0}

    def queue_batch(self, state):
        remaining = state.pop("buffered", [])
        size = self.definition.budget.items
        state["pending"] = remaining[:size]
        if len(remaining) > size:
            state["buffered"] = remaining[size:]
        if not remaining and state.get("exhausted"):
            state["finished"] = True

    def fetch(self, url, size, *, authenticated=False, listing=False):
        limits = PollLimits(**self.definition.budget.model_dump())
        transport = (self.scheduler.subscriber_archive_get if listing else self.scheduler.subscriber_get) if authenticated else self.scheduler.get
        get = scoped_fetch(frozenset({self.host}), transport, limits, time.monotonic()+limits.seconds)
        try:
            return get(url, size, self.host)
        except (HTTPError, SubstackAccessError) as error:
            error.subscriber_request = authenticated
            raise

    def identities(self, entry):
        return entry_identities(self.publication.endpoint, entry)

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
            # Withdrawal hides the source from ordinary reads, but the same
            # exact feed evidence is required before it can suppress a post.
            artifact = self.db.execute("""SELECT path,sha256,size FROM artifacts WHERE version_id=?
                AND role='provider_record' AND name='item.xml'""", (r["current_version_id"],)).fetchone()
            if artifact is None:
                continue
            node = ET.fromstring(verify(self.lib._path(artifact["path"]),artifact["sha256"],artifact["size"]))
            expected = feed_item_identity(self.publication.endpoint, item_key(node))
            match = self.lib._document(self.collection, expected)
            if (match is not None and match["id"] == r["id"]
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
        ids = article_post_ids(self.db, source)
        if ids != {entry["id"]}:
            raise SubstackAccessError("The saved Substack article and archive listing do not establish the same post ID. "
                                      "Inspect the saved source before resuming.")
        self.lib._verify_version(source["current_version_id"])
        self.bind(source, entry)

    def settle(self, state, outcome):
        entry = state["pending"].pop(0)
        state["counts"][outcome] += 1
        previous=state.get("oldest_at")
        if previous is None or datetime.fromisoformat(entry["date"])<datetime.fromisoformat(previous):
            state["oldest_at"] = entry["date"]

    def prepare(self, state):
        if not state["pending"]:
            if state.get("buffered") or state.get("exhausted"):
                self.queue_batch(state)
                return None
            if state.get("pages",0)>=self.publication.archive_max_pages:
                raise PollBudgetExceeded("Historical publication page limit reached. Increase the maximum archive pages and resume.")
            if "offset" in state:
                # Older jobs discarded nextCursor. Replay listings to find
                # the last consumed row without repeating any article intake.
                state.update(cursor=None, seen=[], resume_after=state.pop("overlap", None))
                state.pop("offset")
                state.pop("empty_overlap", None)
            url = archive_listing_url(self.host, state["cursor"])
            return HistoricalStep(lambda: ("page", self.fetch(url,
                min(self.publication.max_feed_bytes, self.definition.budget.bytes),
                authenticated=self.publication.acquisition == "subscriber", listing=True)))
        entry = state["pending"][0]
        ids = self.identities(entry)
        request_id = history_request_id(entry)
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
        return HistoricalStep(get)

    def accept(self, state, result):
        phase, raw = result
        if phase == "page":
            page, cursor = parse_page(raw, self.host)
            seen = [*state["seen"], fingerprint(state["cursor"])]
            identity = fingerprint([entry["id"] for entry in page])
            if ((cursor is not None and (not page or fingerprint(cursor) in seen))
                    or (page and identity == state.get("last_listing"))):
                raise SubstackAccessError("Publication archive pagination did not advance. Resume to retry, or cancel and start again.")
            if (marker := state.get("resume_after")) is not None:
                match = next((index for index, entry in enumerate(page) if entry["id"] == marker), None)
                if match is not None:
                    page = page[match + 1:]
                    state.pop("resume_after")
                elif cursor is None:
                    raise SubstackAccessError("The saved archive checkpoint could not be found. Cancel and start archival again to reuse already saved articles.")
                else:
                    page = []
            pages = state["pages"] + 1
            anchor = datetime.fromisoformat(state["anchor"])
            state.update(cursor=cursor, seen=seen, last_listing=identity, pages=pages, exhausted=cursor is None,
                         buffered=[{**entry,"request_id":history_request_id(entry,pages,index)}
                                   for index,entry in enumerate(page) if datetime.fromisoformat(entry["date"]) <= anchor])
            self.queue_batch(state)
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
                            json.dumps({k: v for k, v in entry.items() if k not in {"preview_words","request_id"}},
                                       ensure_ascii=True, sort_keys=True).encode())
        packet, article_tags = article_packet(ids[2], metadata, post, self.scheduler.clock(),
                                               (*assets, evidence), producer="substack-archive")
        packet = replace(packet, metadata=replace(metadata, tags=(*tags, *article_tags)))
        receipt = self.lib.save(self.actor, IntakeRequest(history_request_id(entry),
            self.collection, AdmissionPolicy.AUTO_SAVE, packet), delivery_enabled=False)
        self.bind({"id": receipt.document_id}, entry)
        self.settle(state, "saved" if receipt.status == "saved" else "existing")


def _provider_metadata(metadata):
    return (metadata.title,metadata.authors,metadata.published_at)


def _same_publication_time(before: str | None, after: str) -> bool:
    old_date, new_date = publication_date(before or ""), publication_date(after)
    if old_date is None or new_date is None:
        return before == after
    # RSS dates can have second precision while the archive has milliseconds.
    if not old_date.microsecond or not new_date.microsecond:
        return old_date.replace(microsecond=0) == new_date.replace(microsecond=0)
    return old_date == new_date


def _metadata_changed(before, after) -> bool:
    title, authors, date = before
    new_title, new_authors, new_date = after
    return (new_title != title or bool(new_authors and new_authors != authors)
            or bool(new_date and not _same_publication_time(date, new_date)))


def _archive_metadata(record):
    return (record["title"], tuple(record["authors"]), record["date"])


def _preview_text(node, canonical):
    metadata,text,_=_details(node)
    text=" ".join(text.split())
    html=_text(node,CONTENT+"encoded","description")
    preview=_terminal_preview(html,canonical)
    if preview and text.casefold().endswith("read more"):
        text=text[:-len("read more")].rstrip()
    # The access marker itself may change even when the visible words do not.
    return _provider_metadata(metadata),text,preview


def _previous_feed_item(scheduler,actor,source,collection):
    if scheduler.db.execute("""SELECT 1 FROM artifacts WHERE version_id=?
        AND role='provider_record' AND name='item.xml'""",(source["current_version_id"],)).fetchone():
        return ET.fromstring(scheduler.library.read_artifact(actor,source["id"],source["current_version_id"],
                              "provider_record","item.xml",collection))
    return None


def _previous_archive_record(scheduler,actor,source,collection):
    if scheduler.db.execute("""SELECT 1 FROM artifacts WHERE version_id=?
        AND role='provider_record' AND name='substack-archive-record.json'""",(source["current_version_id"],)).fetchone():
        return json.loads(scheduler.library.read_artifact(actor,source["id"],source["current_version_id"],
                          "provider_record","substack-archive-record.json",collection))
    return None


def _changed_preview(scheduler,actor,source,item,canonical,collection):
    # A new RSS GUID or tracking link alone is not an article change.
    current=next((asset for asset in item.input.assets
                  if asset.role=="provider_record" and asset.name=="item.xml"),None)
    if current is None:
        return False
    latest=_preview_text(ET.fromstring(current.data),canonical)
    previous=_previous_feed_item(scheduler,actor,source,collection)
    if previous is not None:
        return latest!=_preview_text(previous,canonical)
    # Archive-only article: compare the available public prefix with the
    # already verified full body, never manufacture an RSS revision from
    # the different retrieval format.
    full=scheduler.library.read_artifact(actor,source["id"],source["current_version_id"],
                "original","substack-post.html",collection).decode()
    record=_previous_archive_record(scheduler,actor,source,collection)
    old=json.loads(scheduler.db.execute("SELECT metadata FROM versions WHERE id=?",
                        (source["current_version_id"],)).fetchone()[0])
    before=_archive_metadata(record) if record is not None else (old["title"],tuple(old["authors"]),old["published_at"])
    gated=(record["audience"] in GATED_AUDIENCES if record is not None else
           "substack/subscriber-acquired" in old["tags"])
    text=" ".join(plain_html(full).split())
    # A shortened public article is a real revision, not a gated preview.
    # When a gated article has no marker, revalidate once rather than
    # assuming the public prefix still represents a subscriber-only post.
    changed=(not latest[2] or not text.startswith(latest[1])) if gated else (latest[2] or latest[1]!=text)
    return _metadata_changed(before,latest[0]) or changed


def _changed_article_metadata(scheduler,actor,source,item,collection):
    # Compare provider metadata, not a user-corrected title or the different
    # metadata format of an archive-only article's first live observation.
    old=json.loads(scheduler.db.execute("SELECT metadata FROM versions WHERE id=?",
        (source["current_version_id"],)).fetchone()[0])
    previous=_previous_feed_item(scheduler,actor,source,collection)
    if previous is not None:
        before=_details(previous)[0]
        if _metadata_changed((before.title,before.authors or tuple(old["authors"]),
                              before.published_at or old["published_at"]),_provider_metadata(item.metadata)):
            return True
    else:
        record=_previous_archive_record(scheduler,actor,source,collection)
        if record is not None and _metadata_changed(_archive_metadata(record),_provider_metadata(item.metadata)):
            return True
    labels={"substack/subscriber-acquired","substack/paid"}
    return labels.intersection(old["tags"])!=labels.intersection(item.intake_tags)


def _article_source(scheduler,lease,canonical):
    collection=lease.definition.collection
    source=scheduler.library._document(collection,url_identity(canonical))
    if source is None:
        # Save can commit before separate archive alias bookkeeping.
        source=scheduler.library._document(collection,feed_item_identity(lease.author_key,canonical))
        if source is not None and not has_article(scheduler.db,source):
            source=None
    return source


def _noop_key(source,item):
    return fingerprint([source["id"],source["current_version_id"],item.provider_item_id,item.revision_key])


def _source_noops(root,source_key):
    stored=root.get("archive_rss_noops",{})
    # Earlier branch versions used one bounded list per connector.
    return stored if isinstance(stored,list) else stored.get(source_key,[])


def _remember_noops(scheduler,lease,noops):
    if not noops:
        return
    root=json.loads(scheduler._row(lease.instance_id)["counts"])
    previous=_source_noops(root,lease.author_key)
    stored=root.get("archive_rss_noops",{})
    if isinstance(stored,list):
        stored={}
    # Keep each publication independently bounded. Edits/removal must not
    # allow unrelated members to evict its receipts on every poll.
    root["archive_rss_noops"]={key:value for key,value in stored.items()
                               if key in root["author_schedule"]}
    root["archive_rss_noops"][lease.author_key]=list(dict.fromkeys(
        [*previous,*noops]))[-lease.definition.budget.items:]
    with scheduler.db:
        scheduler._fence(lease)
        scheduler.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
                             (json.dumps(root,sort_keys=True,separators=(",",":")),lease.instance_id))


def reconcile_live(scheduler, lease, result):
    """Keep archived bodies safe while permitting verified live revisions.

    Public-only Substack feeds can revalidate changed archived articles
    anonymously. Generic RSS and explicit link/bookmark modes never
    acquire an unexpected Substack API body.
    """
    host = urlsplit(lease.author_key).hostname
    collection = lease.definition.collection
    actor = Actor("connector-" + lease.generation, frozenset({collection}), can_save=True, can_manage_identity=True)
    mode=lease.definition.settings["feeds"][0]["acquisition"] if lease.definition.kind=="substack" else None
    runtime=json.loads(scheduler._row(lease.instance_id)["counts"])
    noops=set(_source_noops(runtime,lease.author_key))
    items=[]
    public_updates=[]
    for item in result.items:
        canonical = canonical_or_none(item.metadata.source_url, host)
        if canonical is None or item.change != "upsert":
            items.append(item)
            continue
        identity = url_identity(canonical)
        if suppressed(scheduler.db,collection,[identity,item.identity]):
            continue
        source = _article_source(scheduler,lease,canonical)
        if source is None:
            items.append(item)
            continue
        if source["visibility"] != "active":
            continue
        if not has_article(scheduler.db, source):
            scheduler.library.add_alias(actor, source["id"], item.identity,
                                        "Verified same-publication archive and RSS post URL.", collection)
            items.append(item)
        elif (mode in {"subscriber","provider_record"} and _noop_key(source,item) not in noops
              and _changed_preview(scheduler,actor,source,item,canonical,collection)):
            # Verify the newly retrieved native ID before binding a new GUID.
            if mode=="provider_record":
                public_updates.append(len(items))
            items.append(item)
        else:
            scheduler.library.add_alias(actor,source["id"],identity,
                                        "Verified same-publication article and canonical URL.",collection)
    return replace(result,items=tuple(items)),tuple(public_updates)


def reconcile_article_update(scheduler,lease,result,unavailable=()):
    """Fence a live update against the native ID of an existing article."""
    host=urlsplit(lease.author_key).hostname
    collection=lease.definition.collection
    actor=Actor("connector-"+lease.generation,frozenset({collection}),can_save=True,can_manage_identity=True)
    items=[]
    noops=[]
    for item in unavailable:
        canonical=canonical_or_none(item.metadata.source_url,host)
        source=_article_source(scheduler,lease,canonical) if canonical else None
        if source is not None and source["visibility"]=="active" and has_article(scheduler.db,source):
            noops.append(_noop_key(source,item))
    for item in result.items:
        if item.change!="upsert" or getattr(getattr(item.input,"provenance",None),"producer",None) not in {"substack-subscriber","substack-public"}:
            items.append(item)
            continue
        canonical=canonical_or_none(item.metadata.source_url,host)
        if canonical is None:
            items.append(item)
            continue
        source=_article_source(scheduler,lease,canonical)
        if source is None or source["visibility"]!="active" or not has_article(scheduler.db,source):
            items.append(item)
            continue
        post=re.search(r"\bpost_id=(\d+);",item.input.provenance.detail)
        if post is None or article_post_ids(scheduler.db,source)!={int(post[1])}:
            raise SubstackAccessError("The Substack response's native post identity differs from the previously archived article. Check the publication before retrying; the saved article was not replaced.")
        for identity in (item.identity,url_identity(canonical),native_identity(host,int(post[1]))):
            scheduler.library.add_alias(actor,source["id"],identity,
                                        "Verified same-publication subscriber post ID and canonical URL.",collection)
        current=scheduler.db.execute("""SELECT sha256 FROM artifacts WHERE version_id=?
            AND role='original' AND name='substack-post.html'""",(source["current_version_id"],)).fetchone()
        body=next((a for a in item.input.assets if a.role=="original" and a.name=="substack-post.html"),None)
        if (body is not None and body.digest==current["sha256"]
                and not _changed_article_metadata(scheduler,actor,source,item,collection)):
            scheduler.library._verify_version(source["current_version_id"])
            noops.append(_noop_key(source,item))
        else:
            # RSS may omit a byline or publication date present in the
            # archive listing or earlier verified revision. Retain known
            # metadata on the packet; keep discovery/receipt evidence exact.
            old=json.loads(scheduler.db.execute("SELECT metadata FROM versions WHERE id=?",
                    (source["current_version_id"],)).fetchone()[0])
            metadata=item.input.metadata
            items.append(replace(item,intake_metadata=replace(metadata,
                authors=metadata.authors or tuple(old["authors"]),
                published_at=metadata.published_at or old["published_at"])))
    _remember_noops(scheduler,lease,noops)
    return replace(result,items=tuple(items))
