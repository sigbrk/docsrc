"""Rebuildable current-version catalog and bounded lexical search."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import calendar
from email.utils import parsedate_to_datetime
import json
import re
import sqlite3
import unicodedata
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit

from docsrc.acquisition.dispatch import FILE_PROFILES
from docsrc.export.corpus import SX_KINDS, clean_tweet_body, strip_markdown_frontmatter, sx_date, sx_key, sx_terms
from .author_aliases import load_rules, project_authors, search_aliases
from .commands import ActionConflict, Actor, Conflict, CoreError, IntegrityError
from .collections import require_collection_writable
from .metadata import normalize_user_tag, normalize_path_tag_component, build_path_tag_trie, tags_from_relpath
from .models import DocumentPacket

if TYPE_CHECKING:
    from pathlib import Path
    from .library import Library
    from .source_filter import SourceFilter

KINDS = SX_KINDS
FILE_TYPES = tuple(sorted(FILE_PROFILES))
FILTER_KINDS = (*KINDS, *(f"file:{suffix}" for suffix in FILE_TYPES))
TAG_ORIGINS = frozenset({"all", "manual", "automated", "semantic"})
_AUTOMATED_TAG = "EXISTS (SELECT 1 FROM json_each(v.metadata,'$.automated_tags') WHERE value=t.tag)"
WEBSITE_LABELS = {"youtube.com": "YouTube", "substack.com": "Substack", "x.com": "X / Twitter", "reddit.com": "Reddit"}
WEBSITE_ALIASES = {"youtu.be": "youtube.com", "youtube-nocookie.com": "youtube.com",
                   "twitter.com": "x.com", "redd.it": "reddit.com"}
WEBSITE_IDENTITIES = {"youtube_video": "youtube.com", "substack_post": "substack.com",
                      "substack_post_url": "substack.com", "tweet_status": "x.com", "tweet_screenshot": "x.com",
                      "reddit_post": "reddit.com", "reddit_comment": "reddit.com"}
WEBSITE_SQL = """CASE WHEN s.id IN (
    SELECT document_id FROM document_aliases WHERE collection=? AND namespace IN ('substack_post','substack_post_url')
    UNION ALL SELECT version.document_id FROM observations o JOIN versions version ON version.id=o.version_id
    WHERE o.collection=? AND o.producer IN ('substack-subscriber','substack-archive','substack-public')
) THEN 'substack.com' ELSE docsrc_website(s.namespace,json_extract(v.metadata,'$.source_url')) END"""


def _website(namespace: str | None, locator: str | None) -> str | None:
    """Return the document's site, or its exact host when no namespace is supplied."""
    if namespace in WEBSITE_IDENTITIES:
        return WEBSITE_IDENTITIES[namespace]
    try:
        parsed = urlsplit(locator if isinstance(locator,str) else "")
    except ValueError:
        return None
    if parsed.scheme not in {"http","https"} or not parsed.hostname:
        return None
    host = parsed.hostname.rstrip(".")
    if namespace is None:
        return host
    host = host.removeprefix("www.")
    if host in WEBSITE_ALIASES:
        return WEBSITE_ALIASES[host]
    return next((site for site in WEBSITE_LABELS if host == site or host.endswith("."+site)), host)


def classify_packet(packet: DocumentPacket, namespace: str) -> str:
    return classify_metadata(namespace,packet.coverage,packet.provenance.producer)


def classify_metadata(namespace: str, coverage: str, producer: str) -> str:
    """Shared document category, including metadata-only staged packet plans."""
    if namespace in {"tweet_status", "tweet_screenshot"}:
        return "tweet"
    legacy_kind=producer.removeprefix("legacy-ingest-")
    if producer.startswith("legacy-ingest-") and legacy_kind in {"website","document","book","clipping","image","transcript"}:
        return legacy_kind
    if namespace in {"web", "reddit_post", "reddit_comment"} or producer=="browser-x-article":
        return "website"
    if namespace in {"pubmed", "doi"}:
        return "publication"
    if namespace == "feed_item":
        return "transcript" if coverage == "transcript" else "feed"
    if coverage == "bookmark":
        return "bookmark"
    if coverage == "transcript":
        return "transcript"
    if producer in {"native-pdf-book", "native-epub", "native-calibre-ebook"}:
        return "book"
    if producer == "native-clipping":
        return "clipping"
    if producer == "native-local-ocr" or coverage == "image":
        return "image"
    if namespace == "file":
        return "document"
    return "other"


def date_bounds(value: str | None) -> tuple[str, str | None, str | None]:
    """Preserve known precision; unknown dates never become acquisition dates."""
    if not isinstance(value, str):
        return "", None, None
    value = value.strip()
    try:
        if re.fullmatch(r"\d{4}", value) and value != "9999":
            year = int(value)
            return value, date(year,1,1).isoformat(), date(year,12,31).isoformat()
        if re.fullmatch(r"\d{4}-\d{2}", value) and not value.startswith("9999-"):
            year, month = map(int,value.split("-"))
            return value, date(year,month,1).isoformat(), date(year,month,calendar.monthrange(year,month)[1]).isoformat()
    except ValueError:
        return "", None, None
    key = sx_date(value)
    if not key:
        try:
            parsed = parsedate_to_datetime(value)
            key = parsed.date().isoformat()
        except (ValueError, TypeError, OverflowError):
            return "", None, None
    return key, key[:10], key[:10]


def publication_order(db: sqlite3.Connection, expression: str, sort: str, fallback: str) -> str:
    """Order source timestamps by instant, preserving precision and undated rows."""
    from docsrc.export.corpus import publication_stamp

    def stamp(value: str | None) -> str | None:
        key = date_bounds(value)[0]
        return publication_stamp(value,key)[0] if key else None

    db.create_function("docsrc_published",1,stamp,deterministic=True)
    direction = "ASC" if sort=="oldest" else "DESC"
    return f"docsrc_published({expression}) {direction} NULLS LAST,{fallback}"


@dataclass(frozen=True)
class Selection:
    author: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    kind: tuple[str, ...] = ()
    since: str | None = None
    until: str | None = None
    topics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if any(k not in FILTER_KINDS for k in self.kind):
            raise ValueError("unknown library kind")
        for values in (self.author, self.tags, self.topics):
            if len(values) > 32 or any(not isinstance(v,str) or not v.strip() or len(v.encode()) > 512
                                       or any(ord(c) < 32 for c in v) for v in values):
                raise ValueError("invalid library filter")
        object.__setattr__(self,"author",tuple(sorted(set(sx_key(v) for v in self.author if sx_key(v)))))
        object.__setattr__(self,"tags",tuple(sorted(set(normalize_user_tag(v) for v in self.tags if normalize_user_tag(v)))))
        object.__setattr__(self,"kind",tuple(sorted(set(self.kind))))
        object.__setattr__(self,"topics",tuple(sorted(set(v.strip() for v in self.topics))))
        for name in ("since","until"):
            value = getattr(self,name)
            if value is not None:
                if not re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?",value):
                    raise ValueError("date filter must be YYYY, YYYY-MM or YYYY-MM-DD")
                _, start, end = date_bounds(value)
                if start is None:
                    raise ValueError("invalid date filter")
                object.__setattr__(self,name,start if name=="since" else end)
        if self.since and self.until and self.since > self.until:
            raise ValueError("since must not be after until")


@dataclass(frozen=True)
class Projection:
    document_id: str
    version_id: str
    kind: str
    date_key: str
    date_start: str | None
    date_end: str | None
    title: str
    authors: tuple[tuple[str,str], ...]
    tags: tuple[str, ...]
    body: str


def make_projection(document_id: str, version_id: str, kind: str, metadata: dict,
                    markdown: bytes, *, tweet_handle: str | None = None,
                    author_rules: dict | None = None) -> Projection:
    key,start,end = date_bounds(metadata.get("published_at"))
    authors=project_authors(metadata,kind,tweet_handle,author_rules)
    tags = tuple(sorted(set(normalize_user_tag(t) for t in metadata.get("tags",[]) if normalize_user_tag(t))))
    body = strip_markdown_frontmatter(markdown.decode("utf-8"))
    if kind == "tweet":
        body = clean_tweet_body(body)
    return Projection(document_id,version_id,kind,key,start,end,metadata["title"],authors,tags,body)


def clear_projection(db: sqlite3.Connection, document_id: str) -> None:
    db.execute("DELETE FROM library_catalog WHERE document_id=?", (document_id,))


def write_projection(db: sqlite3.Connection, p: Projection) -> None:
    """Caller owns the transaction. Replace only a rebuildable projection."""
    clear_projection(db,p.document_id)
    cursor=db.execute("INSERT INTO library_catalog VALUES (?,?,?,?,?,?,?)",
               (p.document_id,p.version_id,p.kind,p.date_key,p.date_start,p.date_end,p.date_key[:4] or "unknown"))
    db.executemany("INSERT INTO library_authors VALUES (?,?,?)",
                   ((p.document_id,key,label) for key,label in p.authors))
    db.executemany("INSERT INTO library_tags VALUES (?,?)",((p.document_id,t) for t in p.tags))
    def normalized(text: str) -> str:
        return unicodedata.normalize("NFKC",text).casefold()
    db.execute("INSERT INTO library_keywords(rowid,title,authors,tags,body) VALUES (?,?,?,?,?)",
               (cursor.lastrowid,normalized(p.title),normalized(" ".join(label for _,label in p.authors)),
                normalized(" ".join(p.tags)),normalized(p.body)))


# Resolve notes through the same receipts as capture_status. A reviewed
# capture uses the reviewer's promotion request, potentially with child outputs.
_CAPTURE_NOTES = """
WITH receipts AS (
    SELECT c.collection, c.note, c.received_at,
           coalesce(sc.promotion_actor,c.actor) AS actor,
           coalesce(sc.promotion_id,c.core_id) AS id
    FROM capture_requests c
    LEFT JOIN stage_requests sr ON (sr.actor,sr.collection,sr.id)=(c.actor,c.collection,c.core_id)
    LEFT JOIN stage_candidates sc ON (sc.collection,sc.id)=(sr.collection,sr.candidate_id)
    WHERE c.collection=? AND c.note IS NOT NULL AND trim(c.note,char(9,10,13,32))!=''
      AND (sr.id IS NULL OR sc.state='promoted')
)
SELECT v.document_id,v.id AS version_id,n.note AS text,n.received_at AS created_at,'capture' AS kind
FROM receipts n
LEFT JOIN acquisition_groups g ON (g.actor,g.collection,g.id)=(n.actor,n.collection,n.id)
LEFT JOIN acquisition_requests a ON (a.actor,a.collection,a.parent_id)=(g.actor,g.collection,g.id)
JOIN requests r ON (r.actor,r.collection,r.id)=(n.actor,n.collection,coalesce(a.id,n.id))
JOIN versions v ON v.id=r.version_id
WHERE g.id IS NULL OR g.completed_at IS NOT NULL
"""
_DELIVERY_NOTES = """
SELECT e.document_id,e.version_id,json_extract(a.assessment,'$._delivery_context.text') AS text,
       e.occurred_at AS created_at,'forward' AS kind
FROM delivery_events e JOIN delivery_ext_assessments a ON (a.collection,a.event_id)=(e.collection,e.id)
WHERE e.collection=? AND e.kind='accepted' AND json_extract(a.assessment,'$._delivery_context.text') IS NOT NULL
"""


class Catalog:
    def __init__(self, library: Library):
        self.library=library
        self.db=library.db

    def set_bookmark(self, actor: Actor, collection: str, document: str, marked: bool) -> dict:
        actor.require(collection,save=True)
        require_collection_writable(self.db,collection)
        with self.db:
            if not self.db.execute("""SELECT 1 FROM documents
                WHERE collection=? AND id=? AND visibility='active'""",(collection,document)).fetchone():
                raise Conflict("Document is no longer available.")
            if marked:
                from .bookmarks import mark_bookmark
                mark_bookmark(self.db, collection, document)
            else:
                self.db.execute("DELETE FROM library_bookmarks WHERE collection=? AND document_id=?",
                                (collection,document))
        return {"bookmarked":marked}

    def dashboard_notes(self, actor: Actor, collection: str, documents: tuple[str,...]) -> dict[str,list[dict]]:
        actor.require(collection)
        if not documents or not (actor.can_manage_identity and actor.can_review):
            return {}
        ids=json.dumps(documents)
        sql=f"""SELECT * FROM ({_CAPTURE_NOTES}) WHERE document_id IN (SELECT value FROM json_each(?))
            UNION ALL {_DELIVERY_NOTES} AND e.document_id IN (SELECT value FROM json_each(?))
            ORDER BY created_at DESC,version_id,kind,text"""
        notes: dict[str,list[dict]]={}
        for row in self.db.execute(sql,(collection,ids,collection,ids)):
            notes.setdefault(row["document_id"],[]).append(dict(row))
        return notes

    def recent_bookmarks(self, actor: Actor, collection: str, limit: int) -> list[dict]:
        actor.require(collection)
        return [dict(row) for row in self.db.execute("""SELECT b.document_id,json_extract(v.metadata,'$.title') AS title
            FROM library_bookmarks b JOIN documents s ON (s.collection,s.id)=(b.collection,b.document_id)
            JOIN versions v ON v.id=s.current_version_id
            WHERE b.collection=? AND s.visibility='active'
            ORDER BY b.marked_at DESC,b.document_id LIMIT ?""",(collection,limit))]

    def bookmark_count(self, actor: Actor, collection: str) -> int:
        actor.require(collection)
        return self.db.execute("""SELECT count(*) FROM library_bookmarks b
            JOIN documents d ON (d.collection,d.id)=(b.collection,b.document_id)
            WHERE b.collection=? AND d.visibility='active' AND d.current_version_id IS NOT NULL""",
            (collection,)).fetchone()[0]

    def dashboard_state(self, collection: str, document: str) -> dict:
        from .delivery import OFFER_DISPOSITION_SQL
        row=self.db.execute(f"""SELECT EXISTS(SELECT 1 FROM library_bookmarks b
            WHERE (b.collection,b.document_id)=(?,?)) AS bookmarked,
            coalesce((SELECT max(CASE WHEN disposition='pending' THEN 3 WHEN waiting THEN 2
                WHEN disposition='delivered' THEN 1 ELSE 0 END) FROM (
                SELECT {OFFER_DISPOSITION_SQL} AS disposition,w.event_id IS NOT NULL AS waiting
                FROM delivery_events e
                LEFT JOIN consumer_deliveries d ON (d.collection,d.event_id)=(e.collection,e.id)
                LEFT JOIN delivery_ext_offers o ON (o.subscription_id,o.event_id)=(d.subscription_id,d.event_id)
                LEFT JOIN delivery_waiting w ON w.event_id=e.id
                WHERE (e.collection,e.document_id)=(?,?) AND e.kind='accepted')),0) AS delivery
            """,(collection,document,datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                 collection,document)).fetchone()
        return {"bookmarked":bool(row["bookmarked"]),
                "forwarding_state":("unforwarded","forwarded","waiting","queued")[row["delivery"]]}

    def missing_count(self, actor: Actor, collection: str) -> int:
        actor.require(collection)
        return self.db.execute("""SELECT count(*) FROM documents s LEFT JOIN library_catalog c
            ON c.document_id=s.id AND c.version_id=s.current_version_id
            LEFT JOIN library_keywords f ON f.rowid=c.rowid
            WHERE s.collection=? AND s.visibility='active' AND s.current_version_id IS NOT NULL AND (c.document_id IS NULL OR f.rowid IS NULL)""",
            (collection,)).fetchone()[0]

    def semantic_tag_filters(self, actor: Actor, selection: Selection, collection: str = "reference") -> frozenset[str]:
        """Identify tag filters that also select semantic topics in this collection."""
        actor.require(collection)
        return self._semantic_tag_filters(selection,collection)

    def _semantic_tag_filters(self, selection: Selection, collection: str) -> frozenset[str]:
        if not selection.tags:
            return frozenset()
        # All taxonomy ancestors have definitions, so an exact path also
        # identifies any semantic subtree. No reserved tag namespace.
        return frozenset(r[0] for r in self.db.execute(
            """SELECT t.path FROM semantic_topics t WHERE t.collection=?
               AND t.path IN (SELECT value FROM json_each(?))
               AND NOT EXISTS (SELECT 1 FROM semantic_provisional_topics p
                   WHERE (p.collection,p.topic_id)=(t.collection,t.id))""",
            (collection,json.dumps(selection.tags))))

    def _scope(self, selection: Selection, collection: str, *, coverage: bool = False, tag_origin: str = "all",
               source_filter: SourceFilter | None = None, website: str = ""):
        if tag_origin not in TAG_ORIGINS:
            raise ValueError("invalid tag origin")
        conditions=["s.collection=?","s.visibility='active'"]
        args: list[Any]=[collection]
        if source_filter is not None:
            clause, params=source_filter.document(collection)
            conditions.append(clause); args.extend(params)
        if website:
            if not isinstance(website,str) or not re.fullmatch(r"[a-zA-Z0-9.:-]{1,253}",website):
                raise ValueError("invalid website filter")
            self.db.create_function("docsrc_website",2,_website,deterministic=True)
            conditions.append(WEBSITE_SQL+"=?")
            args.extend((collection,collection,website.lower()))
        if selection.author:
            # Preserve exact display-name and full-label selections for
            # verified tweet accounts, without making those aliases authors.
            # Ambiguous display names remain separate account keys.
            keys=set(selection.author)
            for alias,rule in load_rules(self.library.installation.state,collection).items():
                if alias in selection.author:
                    keys.add(rule["handle"])
            for row in self.db.execute("""SELECT DISTINCT u.author_key,u.display
                FROM library_authors u JOIN tweet_match_index t ON t.document_id=u.document_id
                JOIN library_catalog c ON c.document_id=u.document_id
                JOIN documents s ON s.id=c.document_id AND s.current_version_id=c.version_id
                WHERE s.collection=? AND s.visibility='active' AND c.kind='tweet' AND u.author_key=t.author_key""",(collection,)):
                label=row["display"]
                suffix=" (@"+row["author_key"]+")"
                aliases={sx_key(label)}
                if label.casefold().endswith(suffix):
                    aliases.add(sx_key(label[:-len(suffix)]))
                if aliases.intersection(selection.author):
                    keys.add(row["author_key"])
            conditions.append("EXISTS (SELECT 1 FROM library_authors u WHERE u.document_id=s.id AND u.author_key IN (SELECT value FROM json_each(?)))")
            args.append(json.dumps(sorted(keys)))
        semantic_tags = self._semantic_tag_filters(selection,collection) if coverage and tag_origin=="all" else frozenset()
        # With an explicit origin and no path, browse every source carrying
        # an assignment of that origin. The default all-source view is unchanged.
        tags = selection.tags or ((None,) if tag_origin!="all" else ())
        for tag in tags:
            if coverage and (tag_origin=="semantic" or tag in semantic_tags):
                continue
            alternatives=[]
            if tag_origin!="semantic":
                assigned="EXISTS (SELECT 1 FROM library_tags t WHERE t.document_id=s.id"
                if tag_origin in {"manual", "automated"}:
                    assigned+=" AND "+("NOT " if tag_origin=="manual" else "")+_AUTOMATED_TAG
                if tag is not None:
                    assigned+=" AND (t.tag=? OR substr(t.tag,1,?)=?)"
                    args.extend((tag,len(tag)+1,tag+"/"))
                alternatives.append(assigned+")")
            if tag_origin in {"all", "semantic"}:
                semantic="""EXISTS (SELECT 1 FROM semantic_topic_assignments a
                    JOIN semantic_topics t ON (t.collection,t.id)=(a.collection,a.topic_id)
                    WHERE a.collection=s.collection AND a.document_id=s.id"""
                if tag is not None:
                    semantic+=" AND (t.path=? OR substr(t.path,1,?)=?)"
                    args.extend((tag,len(tag)+1,tag+"/"))
                alternatives.append(semantic+")")
            conditions.append("("+" OR ".join(alternatives)+")")
        if selection.kind:
            kinds=[k for k in selection.kind if k in KINDS]
            suffixes=[k.removeprefix("file:") for k in selection.kind if k.startswith("file:")]
            alternatives=[]
            if kinds:
                alternatives.append("c.kind IN (SELECT value FROM json_each(?))")
                args.append(json.dumps(kinds))
            if suffixes:
                alternatives.append("""EXISTS (SELECT 1 FROM artifacts a JOIN json_each(?) ext
                    ON substr(lower(a.name),-length(ext.value))=ext.value
                    WHERE a.version_id=v.id AND a.role='original')""")
                args.append(json.dumps(suffixes))
            conditions.append("("+ " OR ".join(alternatives)+")")
        if selection.since:
            conditions.append("c.date_end>=?")
            args.append(selection.since)
        if selection.until:
            conditions.append("c.date_start<=?")
            args.append(selection.until)
        return conditions,args

    def semantic_coverage(self, actor: Actor, selection: Selection, collection: str = "reference",
                          *, tag_origin: str = "all", source_filter: SourceFilter | None = None, website: str = "") -> dict:
        """Coverage before semantic topic filters, which otherwise hide unindexed sources."""
        actor.require(collection)
        conditions,args=self._scope(selection,collection,coverage=True,tag_origin=tag_origin,source_filter=source_filter,website=website)
        row=self.db.execute("""SELECT count(*) AS sources,count(sc.document_id) AS indexed,
            count(sk.rowid) AS searchable_summaries,
            coalesce(sum(sc.document_id IS NULL AND EXISTS (
                SELECT 1 FROM semantic_sections p JOIN semantic_jobs j
                ON (p.collection,p.job_id)=(j.collection,j.id)
                WHERE p.collection=s.collection AND p.document_id=s.id AND p.version_id=v.id
                AND p.mode='section' AND j.state='succeeded')),0) AS partial
            FROM documents s JOIN versions v ON v.id=s.current_version_id
            JOIN library_catalog c ON c.document_id=s.id AND c.version_id=v.id
            LEFT JOIN semantic_classifications sc ON (sc.collection,sc.document_id,sc.version_id)=(s.collection,s.id,v.id)
            LEFT JOIN semantic_summary_keywords sk ON sk.rowid=sc.rowid AND sk.collection=sc.collection
                AND sk.document_id=sc.document_id AND sk.version_id=sc.version_id
            WHERE """+" AND ".join(conditions),args).fetchone()
        return {**dict(row),"unindexed":row["sources"]-row["indexed"]}

    def indexing_scope(self, actor: Actor, selection: Selection, collection: str = "reference",
                       *, snapshot: bool = False, max_sources: int | None = None) -> dict:
        """Exact indexing selection (not research coverage's pre-topic denominator).

        Optionally capture only the currently eligible version IDs for a finite
        manual run. Later saves/revisions must never expand that authorization.
        """
        actor.require(collection)
        if selection.topics:
            raise ValueError("indexing selection does not support topic filters")
        if max_sources is not None and (not snapshot or type(max_sources) is not int or not 1<=max_sources<=2147483647):
            raise ValueError("invalid run document limit")
        conditions,args=self._scope(selection,collection)
        source_sql=""" FROM documents s JOIN versions v ON v.id=s.current_version_id
            JOIN library_catalog c ON c.document_id=s.id AND c.version_id=v.id
            JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
            LEFT JOIN semantic_classifications sc
              ON (sc.collection,sc.document_id,sc.version_id)=(s.collection,s.id,v.id)
            WHERE """+" AND ".join(conditions)
        pending_reindex="""EXISTS (SELECT 1 FROM semantic_reindex_results rp
            WHERE rp.collection=s.collection AND rp.document_id=s.id AND rp.state='pending')"""
        row=self.db.execute("SELECT count(*) AS matched,count(sc.document_id) AS indexed,"
            "coalesce(sum(sc.document_id IS NULL AND "+pending_reindex+"),0) AS awaiting_reindex_review"+source_sql,args).fetchone()
        result={**dict(row),"unindexed":row["matched"]-row["indexed"]-row["awaiting_reindex_review"],
                "catalog_missing":self.missing_count(actor,collection)}
        if snapshot:
            result["versions"]=tuple(r[0] for r in self.db.execute(
                "SELECT v.id"+source_sql+" AND sc.document_id IS NULL AND NOT "+pending_reindex+" ORDER BY v.accepted_at DESC,s.id LIMIT ?",
                (*args,max_sources if max_sources is not None else -1)))
        return result

    def _query_conditions(self, actor: Actor, collection: str, fields: dict[str,list[str]],
                          origin: str) -> tuple[list[str],list[Any]]:
        """OR alternatives in a facet, AND independent clauses, veto exclusions."""
        from .source_filter import load_source_filter
        from .search_query import source_id
        predicates, params = [], []
        for field, values in fields.items():
            key = field.lstrip("-")
            exclude = field.startswith("-")
            alternatives = []
            # Resolve all author aliases in one pass, even for many exclusions.
            groups = [tuple(values)] if key in ("from","type") else [(v,) for v in values]
            for group in groups:
                value = group[0]
                if key in ("from","tag","type"):
                    prop = {"from":"author","tag":"tags","type":"kind"}[key]
                    selection = Selection(**{prop:group})
                    if not getattr(selection, prop):
                        raise ValueError("Invalid "+key+" filter")
                    clauses, args = self._scope(selection, collection, tag_origin=origin if key=="tag" else "all")
                    clause = " AND ".join(clauses[2:])
                    params.extend(args[1:])
                elif key == "source":
                    source = load_source_filter(self.db, actor, collection, source_id(self.db,collection,value))
                    clause, args = source.document(collection)
                    params.extend(args)
                elif key == "site":
                    self.db.create_function("docsrc_website",2,_website,deterministic=True)
                    host = WEBSITE_ALIASES.get(value.removeprefix("www."),value.removeprefix("www."))
                    clause = """EXISTS (SELECT 1 FROM (SELECT """+WEBSITE_SQL+""" AS site,
                        docsrc_website(NULL,json_extract(v.metadata,'$.source_url')) AS host)
                        WHERE site=? OR site LIKE ? OR host=? OR host LIKE ?)"""
                    params.extend((collection,collection,host,"%."+host,host,"%."+host))
                elif key == "has":
                    clause = "EXISTS (SELECT 1 FROM artifacts f WHERE f.version_id=v.id AND f.media_type LIKE ?)"
                    params.append(value+"/%")
                elif key == "is" and value == "bookmarked":
                    clause = "EXISTS (SELECT 1 FROM library_bookmarks b WHERE b.collection=s.collection AND b.document_id=s.id)"
                elif key == "is":
                    from docsrc.acquisition.tweet_identity import repost_text
                    self.db.create_function("docsrc_repost",1,repost_text,deterministic=True)
                    clause = """s.namespace='tweet_status' AND EXISTS (
                        SELECT 1 FROM tweet_match_index rt WHERE rt.document_id=s.id
                        AND rt.status_id=s.external_id AND docsrc_repost(rt.text))"""
                elif key == "added":
                    op = value[0] if value[0] in "<>=" else ">="
                    clause = "substr(v.accepted_at,1,10) "+op+" ?"
                    params.append(value.lstrip("<>="))
                elif field == "-text":
                    phrase = '"'+value.replace('"','""')+'"'
                    clause = """c.rowid IN (SELECT rowid FROM library_keywords WHERE library_keywords MATCH ?)
                        OR sc.rowid IN (SELECT rowid FROM semantic_summary_keywords WHERE semantic_summary_keywords MATCH ?)"""
                    params.extend((phrase,phrase))
                else:
                    continue
                alternatives.append("("+clause+")")
            if alternatives:
                join = " AND " if key in ("tag","has","is") and not exclude else " OR "
                expr = join.join(alternatives)
                predicates.append(("NOT coalesce(("+expr+"),0)") if exclude else "("+expr+")")
        return predicates, params

    def _rows_sql(self, actor: Actor, selection: Selection, collection: str = "reference",
             *, query: str | None = None, limit: int = 100, offset: int = 0,
             semantic_unindexed: bool = False,
             version_ids: tuple[str, ...] | None = None, tag_origin: str = "all", source_filter: SourceFilter | None = None,
             bookmarked: bool = False, noted: bool = False, website: str = "", indexed: bool | None = None, sort: str = "default", reposts: bool = False, fields=None,
             references_only: bool = False, manifest: bool = False, author_key: str | None = None):
        actor.require(collection)
        if not 1 <= limit <= 10001 or not 0 <= offset <= 1_000_000:
            raise ValueError("invalid library page")
        conditions,args=self._scope(selection,collection,tag_origin=tag_origin,source_filter=source_filter,website=website)
        if author_key is not None:
            # Publication to an author's repository must never expand a
            # display label into other accounts with the same name.
            conditions.append("EXISTS (SELECT 1 FROM library_authors u WHERE u.document_id=s.id AND u.author_key=?)")
            args.append(author_key)
        if fields:
            predicates, params = self._query_conditions(actor, collection, fields, tag_origin)
            conditions.extend(predicates)
            args.extend(params)
        if reposts:
            from docsrc.acquisition.tweet_identity import repost_text
            self.db.create_function("docsrc_repost",1,repost_text,deterministic=True)
            conditions.append("""s.namespace='tweet_status' AND EXISTS (
                SELECT 1 FROM tweet_match_index rt WHERE rt.document_id=s.id
                AND rt.status_id=s.external_id AND docsrc_repost(rt.text))""")
        if indexed is not None:
            conditions.append("sc.document_id IS NOT NULL" if indexed else "sc.document_id IS NULL")
        if semantic_unindexed:
            conditions.append("""sc.document_id IS NULL AND NOT EXISTS (SELECT 1 FROM semantic_reindex_results rp
                WHERE rp.collection=s.collection AND rp.document_id=s.id AND rp.state='pending')""")
        if version_ids is not None:
            conditions.append("v.id IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(version_ids))
        # unicode61 drops standalone symbols. Preserve those clauses as
        # literal constraints on the same current, scoped search projection.
        phrases = []
        if fields and query is not None:
            literals = []
            for value in fields["text"]:
                normalized = unicodedata.normalize("NFKC",value).casefold()
                (phrases if sx_terms(normalized) else literals).append(normalized)
            if literals:
                conditions.append("""EXISTS (SELECT 1 FROM library_keywords k WHERE k.rowid=c.rowid
                    AND NOT EXISTS (SELECT 1 FROM json_each(?) term WHERE
                        instr(k.title,term.value)=0 AND instr(k.authors,term.value)=0
                        AND instr(k.tags,term.value)=0 AND instr(k.body,term.value)=0
                        AND instr(coalesce(sc.summary,''),term.value)=0))""")
                args.append(json.dumps(literals))
                query = " ".join(phrases) or None
        from .semantic_registry import SemanticRegistry
        taxonomy=None
        if selection.topics or query is not None:
            _,taxonomy=SemanticRegistry(self.db).taxonomy(actor,collection)
        for value in selection.topics:
            ids=taxonomy.exact(value)
            if len(ids)!=1:
                raise CoreError("unknown or ambiguous topic filter: "+value)
            conditions.append("""EXISTS (SELECT 1 FROM semantic_topic_assignments a
                WHERE a.collection=s.collection AND a.document_id=s.id
                AND a.topic_id IN (SELECT value FROM json_each(?)))""")
            args.append(json.dumps(taxonomy.descendants(ids[0])))
        prefix=""
        leading=[]
        joins=""
        order="v.accepted_at DESC,s.id"
        signals="NULL AS score,0 AS topic_match,0 AS summary_match,0 AS lexical_match"
        if query is not None:
            if not isinstance(query,str) or len(query.encode())>4096:
                raise ValueError("invalid search query")
            terms=tuple(sx_terms(query))
            if phrases:
                match=" AND ".join('"'+v.replace('"','""')+'"' for v in phrases)
            else:
                if not 1<=len(terms)<=32:
                    raise ValueError("query needs 1–32 searchable terms")
                match=" OR ".join('"'+t+'"' for t in terms)
            # A partial topic match must not bypass a multi-term conjunction.
            if fields and len(terms)>1:
                topics = taxonomy.exact(query) if len(query.encode())<=512 else ()
            else:
                topics = taxonomy.query_topics(query)
            ids=sorted({child for tid in topics for child in taxonomy.descendants(tid)})
            # Separate materialized hit sets allow the FTS virtual tables to
            # use MATCH and BM25 directly, without an unsupported outer OR.
            # Source identity/scope and current-version joins are checked
            # before the union, and again in the final scoped selection.
            prefix="""WITH lexical AS MATERIALIZED (
                SELECT c.document_id,bm25(library_keywords,4,2,2,1) AS rank,
                    CASE WHEN library_keywords.title=? THEN 3
                         WHEN library_keywords.rowid IN
                            (SELECT rowid FROM library_keywords WHERE library_keywords MATCH ?)
                         THEN CASE WHEN instr(library_keywords.title,?)=1 THEN 2 ELSE 1 END
                         ELSE 0 END AS title_rank
                FROM library_keywords JOIN library_catalog c ON c.rowid=library_keywords.rowid
                JOIN documents s ON s.id=c.document_id AND s.current_version_id=c.version_id
                WHERE library_keywords MATCH ? AND s.collection=? AND s.visibility='active'
            ), summaries AS MATERIALIZED (
                SELECT sc.document_id,bm25(semantic_summary_keywords) AS rank
                FROM semantic_summary_keywords JOIN semantic_classifications sc
                    ON sc.rowid=semantic_summary_keywords.rowid
                    AND sc.collection=semantic_summary_keywords.collection
                    AND sc.document_id=semantic_summary_keywords.document_id
                    AND sc.version_id=semantic_summary_keywords.version_id
                JOIN documents s ON (s.collection,s.id,s.current_version_id)=(sc.collection,sc.document_id,sc.version_id)
                WHERE semantic_summary_keywords MATCH ? AND sc.collection=? AND s.visibility='active'
            ), topics AS MATERIALIZED (
                SELECT DISTINCT a.document_id FROM semantic_topic_assignments a
                JOIN semantic_classifications sc ON (sc.collection,sc.document_id)=(a.collection,a.document_id)
                JOIN documents s ON (s.collection,s.id)=(sc.collection,sc.document_id)
                WHERE a.collection=? AND s.visibility='active' AND a.topic_id IN (SELECT value FROM json_each(?))
            ) """
            # FTS normalizes scores by the whole document length. A long
            # article can otherwise rank below every short mention of its title.
            normalized_title=unicodedata.normalize("NFKC",query).casefold()
            leading=[normalized_title,"title : ("+match+")",normalized_title,
                     match,collection,match,collection,collection,json.dumps(ids)]
            joins=""" LEFT JOIN lexical l ON l.document_id=s.id
                LEFT JOIN summaries m ON m.document_id=s.id LEFT JOIN topics t ON t.document_id=s.id"""
            signals="""coalesce(l.rank,0)+coalesce(m.rank,0) AS score,
                (t.document_id IS NOT NULL) AS topic_match,(m.document_id IS NOT NULL) AS summary_match,
                (l.document_id IS NOT NULL) AS lexical_match"""
            hits = ["l.document_id IS NOT NULL","m.document_id IS NOT NULL","t.document_id IS NOT NULL"]
            # Tweet rendering strips the generated source link from the text
            # index. A single status locator can also match its native identity.
            if len(phrases)==1 and (phrases[0].isdecimal() or "://" in phrases[0]):
                from docsrc.acquisition.tweet_identity import live_node_id
                from .models import DocumentIdentity
                locator=phrases[0]
                status_id=live_node_id({"id":locator,"url":locator})
                if status_id:
                    document=self.library._document(collection,DocumentIdentity("tweet_status",status_id))
                    if document:
                        hits.append("s.id=?")
                        args.append(document["id"])
            conditions.append("("+" OR ".join(hits)+")")
            # Rank exact, leading and other title hits first, then
            # combine independent evidence and BM25 within each group.
            order="coalesce(l.title_rank,0) DESC,(2*topic_match+summary_match+lexical_match) DESC,score,s.id"
        if noted:
            if not (actor.can_manage_identity and actor.can_review):
                raise CoreError("library notes require owner access")
            conditions.append(f"""s.id IN (SELECT document_id FROM ({_CAPTURE_NOTES}
                UNION ALL {_DELIVERY_NOTES}))""")
            args.extend((collection,collection))
        if bookmarked:
            joins+=" JOIN library_bookmarks b ON (b.collection,b.document_id)=(s.collection,s.id)"
            order="b.marked_at DESC,s.id"
        if sort in ("newest","oldest") or (sort=="default" and fields is not None and query is None and not bookmarked):
            fallback = "v.accepted_at,s.id" if sort=="oldest" else "v.accepted_at DESC,s.id"
            order = publication_order(self.db,"json_extract(v.metadata,'$.published_at')",sort,fallback)
        orders={"default":order,"newest":order,"oldest":order,
                "captured-newest":"v.accepted_at DESC,s.id","captured-oldest":"v.accepted_at,s.id",
                "title":"json_extract(v.metadata,'$.title') COLLATE NOCASE,s.id"}
        if sort not in orders:
            raise ValueError("invalid library sort")
        order=orders[sort]
        columns="""SELECT s.id AS document_id,s.namespace,s.external_id,v.id AS version_id,
                  v.coverage,v.metadata,v.accepted_at,c.kind,c.date_key,c.year,a.path AS markdown_path,
                  a.sha256 AS markdown_sha256,coalesce(p.path,a.path) AS visible_markdown_path,
                  sc.summary AS semantic_summary,
                  (sc.document_id IS NULL AND EXISTS (SELECT 1 FROM semantic_classifications prior
                     WHERE prior.collection=s.collection AND prior.document_id=s.id)) AS reindex_recommended,
                  (SELECT json_group_array(path) FROM (SELECT st.path AS path
                    FROM semantic_topic_assignments sta JOIN semantic_topics st
                    ON (st.collection,st.id)=(sta.collection,sta.topic_id)
                    WHERE sta.collection=s.collection AND sta.document_id=s.id
                    ORDER BY st.path)) AS semantic_tags,"""+signals+"""
        """
        if references_only:
            columns="SELECT s.id,v.id,"+signals
        source=""" FROM documents s JOIN versions v ON v.id=s.current_version_id
               JOIN library_catalog c ON c.document_id=s.id AND c.version_id=v.id
               JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
               LEFT JOIN semantic_note_projections p ON (p.collection,p.document_id,p.version_id)=(s.collection,s.id,v.id)
               LEFT JOIN semantic_classifications sc ON (sc.collection,sc.document_id,sc.version_id)=(s.collection,s.id,v.id)"""+joins+"""
               WHERE """+" AND ".join(conditions)
        if manifest:
            columns="""SELECT v.id AS version_id,c.kind,c.date_key,
                      json_extract(v.metadata,'$.published_at') AS published_at,
                      json_extract(v.metadata,'$.title') AS title,json_extract(v.metadata,'$.source_url') AS url,
                      coalesce(p.path,a.path) AS path,coalesce(p.sha256,a.sha256) AS sha256,
                      coalesce(p.size,a.size) AS size"""
            return prefix+columns+source+" ORDER BY s.id", (*leading,*args)
        return (prefix+columns+source+" ORDER BY "+order+" LIMIT ? OFFSET ?",
                (*leading,*args,limit,offset),prefix+"SELECT count(*)"+source,(*leading,*args))

    def rows(self, actor: Actor, selection: Selection, collection: str = "reference",
             *, query: str | None = None, limit: int = 100, offset: int = 0,
             semantic_unindexed: bool = False,
             version_ids: tuple[str, ...] | None = None, tag_origin: str = "all") -> list[dict]:
        sql,args,_,_=self._rows_sql(actor,selection,collection,query=query,limit=limit,offset=offset,
            semantic_unindexed=semantic_unindexed,version_ids=version_ids,tag_origin=tag_origin)
        return self._page_rows(sql,args)

    def _page_rows(self,sql,args) -> list[dict]:
        return [{**dict(r),"reindex_recommended":bool(r["reindex_recommended"]),
                 "metadata":json.loads(r["metadata"]),"semantic_tags":json.loads(r["semantic_tags"])}
                for r in self.db.execute(sql,args)]

    def _search_filters(self, actor: Actor, selection: Selection, collection: str, query: str | None,
                        tag_origin: str, sort: str, indexed: bool | None):
        from .search_query import parse
        actor.require(collection)
        fields = parse(query or "")
        if ("source" in fields or "-source" in fields) and not (actor.can_manage_identity and actor.can_review):
            raise CoreError("source directory requires owner access")
        query = " ".join(fields.get("text",[])) or None
        if "origin" in fields:
            tag_origin = fields["origin"][0]
        if "sort" in fields:
            sort = fields["sort"][0]
        if "indexed" in fields:
            indexed = fields["indexed"][0]=="true"
        # Keep explicit API restrictions independent of the query. Fold
        # ordinary positive facets into the existing indexed selection.
        authors = selection.author or tuple(fields.pop("from",()))
        kinds = selection.kind or tuple(fields.pop("type",()))
        tags = selection.tags + tuple(fields.pop("tag",()))
        since = max(filter(None,(selection.since,*fields.get("since",()))),default=None)
        until = min(filter(None,(selection.until,*fields.get("until",()))),default=None)
        selection = Selection(authors,tags,kinds,since,until,selection.topics)
        if (authors and not selection.author) or (tags and not selection.tags):
            raise ValueError("Invalid author or tag")
        return selection, query, fields, tag_origin, sort, indexed

    def publication_manifest(self, actor: Actor, collection: str, *, query: str = "",
                             author_key: str | None = None) -> sqlite3.Cursor:
        """All visible notes for one snapshot, independent of interactive pagination."""
        if self.missing_count(actor,collection):
            raise IntegrityError("Reconcile the Library catalog before publishing.")
        selection, text, fields, origin, sort, indexed = self._search_filters(
            actor, Selection(), collection, query, "all", "default", None)
        sql, args = self._rows_sql(actor,selection,collection,query=text,fields=fields,
            tag_origin=origin,sort=sort,indexed=indexed,manifest=True,author_key=author_key)
        return self.db.execute(sql,args)

    def search(self, actor: Actor, selection: Selection = Selection(), collection: str = "reference",
               *, query: str | None = None, limit: int = 50, offset: int = 0,
               dashboard_preview: Callable[[bytes,str,list[dict[str,str]]],dict] | None = None,
               tag_origin: str = "all", monitored_source: str = "",
               bookmarked: bool = False, noted: bool = False, website: str = "", include_source_priority: bool = False,
               indexed: bool | None = None, sort: str = "default", reposts: bool = False,
               references_only: bool = False) -> dict:
        if not 1<=limit<=100:
            raise ValueError("search limit must be 1–100")
        from .source_filter import load_source_filter
        source_filter=load_source_filter(self.db,actor,collection,monitored_source) if monitored_source else None
        selection,query,fields,tag_origin,sort,indexed=self._search_filters(
            actor,selection,collection,query,tag_origin,sort,indexed)
        sql,args,count_sql,count_args=self._rows_sql(actor,selection,collection,query=query,fields=fields,
            limit=10001 if references_only else limit+1,offset=0 if references_only else offset,
            references_only=references_only,tag_origin=tag_origin,source_filter=source_filter,bookmarked=bookmarked,noted=noted,website=website,
            indexed=indexed,sort=sort,reposts=reposts)
        if references_only:
            refs=[(r[0],r[1]) for r in self.db.execute(sql,args)]
            if len(refs)>10000:
                raise ActionConflict("More than 10,000 documents match. Narrow the search or select a batch.")
            return {"refs":refs}
        rows=self._page_rows(sql,args)
        total=len(rows) if not offset and len(rows)<=limit else self.db.execute(count_sql,count_args).fetchone()[0]
        images={}
        temporary_videos={}
        if dashboard_preview is not None:
            notes=self.dashboard_notes(actor,collection,tuple(row["document_id"] for row in rows[:limit]))
            preview_versions=tuple(row["version_id"] for row in rows[:limit] if row["kind"]!="book")
            images=self.library.saved_images(actor,collection,preview_versions)
            temporary_videos=self.library.temporary_videos(actor,collection,preview_versions)
        priorities={}
        if dashboard_preview is not None or include_source_priority:
            from .source_directory import document_research_priorities
            priorities=document_research_priorities(self.db,collection,tuple(row["document_id"] for row in rows[:limit]))
        for row in rows[:limit]:
            if row["document_id"] in priorities:
                row["research_priority"]=priorities[row["document_id"]]
            if dashboard_preview is not None:
                row["notes"]=notes.get(row["document_id"],[])
                row.update(self.dashboard_state(collection,row["document_id"]))
                row["temporary_videos"]=temporary_videos.get(row["version_id"],[])
                row["version_count"]=self.db.execute(
                    "SELECT count(*) FROM versions WHERE document_id=?",(row["document_id"],)).fetchone()[0]
                # Book cards show title and type only. Their exact artifacts
                # remain available on demand; no full-book read to list them.
                if row["kind"]=="book":
                    continue
            verified=self.library.read_markdown(actor,row["document_id"],collection,version_id=row["version_id"])
            if dashboard_preview is not None:
                row["preview"]=dashboard_preview(verified,row["kind"],images.get(row["version_id"],[]))
                if row["namespace"] in ("web","tweet_status"):
                    from .linked_articles import references
                    from .models import DocumentIdentity
                    from .representation import body_preview
                    row["references"]=references(self.library,collection,DocumentIdentity(row["namespace"],row["external_id"]),
                                                 body_preview(verified)["text"])
        return {"items":rows[:limit],"next_offset":offset+limit if len(rows)>limit else None,
                **({"source_endpoint_count":source_filter.endpoint_count,
                    "source_x_handles":list(source_filter.handles)} if source_filter else {}),
                "total":total,"unindexed":0 if bookmarked else self.missing_count(actor,collection),
                "semantic_coverage":None if bookmarked else self.semantic_coverage(actor,selection,collection,
                    tag_origin=tag_origin,source_filter=source_filter,website=website)}

    def rebuild(self, actor: Actor, collection: str = "reference") -> dict:
        actor.require(collection,save=True)
        self.library.recover()
        from .author_views import invalidate, refresh_enabled
        invalidate(self.library,collection)
        result={"indexed":0,"issues":[]}
        rules=load_rules(self.library.installation.state,collection)
        rows=self.db.execute("""SELECT s.id AS document_id,v.id AS version_id,v.kind,v.metadata,s.namespace,
                              t.author_key FROM documents s JOIN versions v ON v.id=s.current_version_id
                              LEFT JOIN tweet_match_index t ON t.document_id=s.id
                              WHERE s.collection=? AND s.visibility='active' ORDER BY s.id""",(collection,)).fetchall()
        for row in rows:
            try:
                data=self.library.read_markdown(actor,row["document_id"],collection,version_id=row["version_id"])
                projection=make_projection(row["document_id"],row["version_id"],row["kind"],json.loads(row["metadata"]),
                                           data,tweet_handle=row["author_key"],
                                           author_rules=rules if row["namespace"]=="tweet_screenshot" else None)
            except (IntegrityError,CoreError,ValueError) as exc:
                with self.db:
                    clear_projection(self.db,row["document_id"])
                result["issues"].append({"document_id":row["document_id"],"version_id":row["version_id"],"error":str(exc)})
                continue
            with self.db:
                write_projection(self.db,projection)
            result["indexed"]+=1
        with self.db:
            self.db.execute("DELETE FROM semantic_summary_keywords WHERE collection=?",(collection,))
            self.db.execute("""INSERT INTO semantic_summary_keywords(rowid,summary,collection,document_id,version_id)
                SELECT sc.rowid,sc.summary,sc.collection,sc.document_id,sc.version_id FROM semantic_classifications sc
                JOIN documents d ON (d.collection,d.id,d.current_version_id)=(sc.collection,sc.document_id,sc.version_id)
                WHERE sc.collection=?""",(collection,))
        refresh_enabled(self.library,collection)
        return result

    def authors(self, actor: Actor, collection: str = "reference") -> dict:
        actor.require(collection)
        rows=self.db.execute("""SELECT u.author_key,min(u.display) AS display,c.year,count(*) AS sources
                                FROM library_authors u JOIN library_catalog c ON c.document_id=u.document_id
                                JOIN documents s ON s.id=c.document_id AND s.current_version_id=c.version_id
                                WHERE s.collection=? AND s.visibility='active' GROUP BY u.author_key,c.year ORDER BY u.author_key,c.year""",
                             (collection,))
        return {"items":[dict(row) for row in rows],"unindexed":self.missing_count(actor,collection)}

    def suggestions(self, actor: Actor, collection: str = "reference", *,
                    profile_names: dict[str, str] | None = None) -> dict:
        """Collection-scoped autocomplete for library search."""
        actor.require(collection)
        # Select a single current display per author identity, not one per
        # year or historical spelling. Prefer the most recently accepted.
        choices={};variants={};handles=set()
        for row in self.db.execute("""SELECT u.author_key,u.display,c.kind
            FROM library_authors u JOIN library_catalog c ON c.document_id=u.document_id
            JOIN documents s ON s.id=c.document_id AND s.current_version_id=c.version_id
            JOIN versions v ON v.id=c.version_id
            WHERE s.collection=? AND s.visibility='active'
            GROUP BY u.author_key,u.display,c.kind ORDER BY max(v.accepted_at) DESC,min(s.id)""",(collection,)):
            key,label=row["author_key"],row["display"]
            choices.setdefault(key,label)
            variants.setdefault(key,set()).add(label)
            suffix=" (@"+key+")"
            if row["kind"]=="tweet" and (label.casefold()==("@"+key) or label.casefold().endswith(suffix)):
                handles.add(key)
                variants[key].add("@"+key)
                if label.casefold().endswith(suffix):
                    variants[key].add(label[:-len(suffix)])
        authors=sorted(set(choices.values()),key=str.casefold)
        aliases=search_aliases(self.library,actor,collection,choices,variants,handles,profile_names)
        values={choices[key]:"@"+key for key in handles}
        tags=self.tag_suggestions(actor,collection)
        available_kinds=[r[0] for r in self.db.execute("""SELECT DISTINCT c.kind FROM library_catalog c
            JOIN documents s ON s.id=c.document_id AND s.current_version_id=c.version_id
            WHERE s.collection=? AND s.visibility='active'""",(collection,))]
        available_files=[r[0] for r in self.db.execute("""SELECT DISTINCT ext.value FROM documents s
            JOIN library_catalog c ON c.document_id=s.id AND c.version_id=s.current_version_id
            JOIN artifacts a ON a.version_id=s.current_version_id AND a.role='original'
            JOIN json_each(?) ext ON substr(lower(a.name),-length(ext.value))=ext.value
            WHERE s.collection=? AND s.visibility='active'""",(json.dumps(FILE_TYPES),collection))]
        self.db.create_function("docsrc_website",2,_website,deterministic=True)
        sites: dict[str,set[str]] = {}
        for site,host in self.db.execute(f"""SELECT DISTINCT {WEBSITE_SQL},
            docsrc_website(NULL,json_extract(v.metadata,'$.source_url'))
            FROM documents s JOIN versions v ON v.id=s.current_version_id
            JOIN library_catalog c ON c.document_id=s.id AND c.version_id=v.id
            WHERE s.collection=? AND s.visibility='active'""",(collection,collection,collection)):
            if site is not None:
                hosts=sites.setdefault(site,set())
                if host and host!=site:
                    hosts.add(host)
        for alias,site in WEBSITE_ALIASES.items():
            if site in sites:
                sites[site].add(alias)
        websites=[{"value":site,"label":WEBSITE_LABELS.get(site,site),"aliases":sorted(sites[site])}
                  for site in sorted(sites,key=lambda key:WEBSITE_LABELS.get(key,key).casefold())]
        from .search_query import PLATFORM_SITES, sources
        options=sources(self.db,actor,collection)
        return {**({"sources":options} if options else {}),"authors":authors,"tags":sorted(tags,key=str.casefold),"kinds":list(KINDS),"file_types":list(FILE_TYPES),
                "available_kinds":available_kinds,"available_file_types":available_files,"websites":websites,"platforms":PLATFORM_SITES,
                **({"author_aliases":aliases} if aliases else {}),**({"author_values":values} if values else {})}

    def tags(self, actor: Actor, collection: str = "reference", *, tag_origin: str = "all",
             include_descendants: bool = False) -> dict:
        """Count direct assignments, or distinct sources per populated subtree."""
        actor.require(collection)
        if tag_origin not in TAG_ORIGINS:
            raise ValueError("invalid tag origin")
        assigned_filter = {"manual":" AND NOT "+_AUTOMATED_TAG, "automated":" AND "+_AUTOMATED_TAG}.get(tag_origin,"")
        sql="""WITH RECURSIVE tags AS (
            SELECT t.document_id,t.tag FROM library_tags t JOIN library_catalog c ON c.document_id=t.document_id
                JOIN documents s ON s.id=c.document_id AND s.current_version_id=c.version_id
                JOIN versions v ON v.id=c.version_id
                WHERE s.collection=? AND s.visibility='active' AND ?<>'semantic'"""+assigned_filter+"""
            UNION SELECT a.document_id,t.path FROM semantic_topic_assignments a
                JOIN semantic_topics t ON (t.collection,t.id)=(a.collection,a.topic_id)
                JOIN semantic_classifications sc ON (sc.collection,sc.document_id)=(a.collection,a.document_id)
                JOIN documents s ON (s.collection,s.id)=(sc.collection,sc.document_id)
                JOIN library_catalog c ON c.document_id=s.id AND c.version_id=s.current_version_id
                WHERE s.collection=? AND s.visibility='active' AND ? IN ('all','semantic')
        )"""
        if include_descendants:
            # Expand each membership into its path prefixes in one query.
            # DISTINCT removes overlap between siblings, direct ancestor
            # assignments, and the same manual/semantic assignment.
            sql+=""", branches(document_id,path,rest) AS (
                SELECT document_id,'',tag||'/' FROM tags
                UNION ALL
                SELECT document_id,path||substr(rest,1,instr(rest,'/')),
                       substr(rest,instr(rest,'/')+1)
                FROM branches WHERE rest<>''
            ) SELECT substr(path,1,length(path)-1) AS tag,count(DISTINCT document_id) AS sources
              FROM branches WHERE path<>'' GROUP BY path"""
        else:
            sql+=" SELECT tag,count(*) AS sources FROM tags GROUP BY tag"
        # A root is a source filter, not the sum of its overlapping branches.
        # The all-origin root includes untagged current sources; explicit
        # origins count the distinct sources with that assignment origin.
        sql+=""" UNION ALL SELECT NULL AS tag,
            CASE WHEN ?='all' THEN (
                SELECT count(*) FROM library_catalog c
                JOIN documents s ON s.id=c.document_id AND s.current_version_id=c.version_id
                JOIN artifacts m ON m.version_id=c.version_id AND m.role='markdown'
                WHERE s.collection=? AND s.visibility='active'
            ) ELSE count(DISTINCT document_id) END AS sources FROM tags ORDER BY tag"""
        rows=list(self.db.execute(sql,(collection,tag_origin,collection,tag_origin,tag_origin,collection)))
        return {"items":[dict(row) for row in rows if row["tag"] is not None],
                "document_count":next(row["sources"] for row in rows if row["tag"] is None),
                "unindexed":self.missing_count(actor,collection)}

    def tag_suggestions(self, actor: Actor, collection: str, *, vocabulary_only: bool = False) -> list[str]:
        """Names only; no source counts, document identities or unscoped tags."""
        tags=set(self.vocabulary(actor,collection))
        if not vocabulary_only:
            tags.update(row[0] for row in self.db.execute("""SELECT DISTINCT t.tag
                FROM library_tags t JOIN library_catalog c ON c.document_id=t.document_id
                JOIN documents s ON s.id=c.document_id AND s.current_version_id=c.version_id
                WHERE s.collection=? AND s.visibility='active'""",(collection,)))
            tags.update(row[0] for row in self.db.execute("SELECT path FROM semantic_topics WHERE collection=?",(collection,)))
        tags.update("/".join(parts[:i]) for tag in tuple(tags) for parts in [tag.split("/")] for i in range(1,len(parts)))
        return sorted(tags,key=lambda tag:(tag.casefold(),tag))

    def vocabulary(self, actor: Actor, collection: str = "reference") -> tuple[str, ...]:
        actor.require(collection)
        return tuple(row[0] for row in self.db.execute("SELECT tag FROM path_tag_vocabulary WHERE collection=? ORDER BY tag",(collection,)))

    def configure_vocabulary(self, actor: Actor, tags: tuple[str,...], *, remove: bool = False,
                             collection: str = "reference") -> tuple[str,...]:
        actor.require(collection,save=True)
        if not actor.can_manage_identity:
            raise CoreError("metadata management is not authorized")
        from .collections import require_collection_writable
        require_collection_writable(self.db,collection)
        normalized=Selection(tags=tags).tags
        with self.db:
            if remove:
                self.db.executemany("DELETE FROM path_tag_vocabulary WHERE collection=? AND tag=?",((collection,t) for t in normalized))
            else:
                combined=set(self.vocabulary(actor,collection)) | set(normalized)
                keys={}
                for tag in sorted(combined):
                    key=tuple(normalize_path_tag_component(p) for p in tag.split("/"))
                    if not all(key) or (key in keys and keys[key]!=tag):
                        raise ValueError("path tag vocabulary has invalid or ambiguous normalized components")
                    keys[key]=tag
                self.db.executemany("INSERT OR IGNORE INTO path_tag_vocabulary VALUES (?,?)",((collection,t) for t in normalized))
        return self.vocabulary(actor,collection)

    def path_tags(self, actor: Actor, relative: Path | None, collection: str = "reference") -> list[str]:
        trie, depth, _=build_path_tag_trie(self.vocabulary(actor,collection))
        return tags_from_relpath(relative,trie,depth,known_only=True)
