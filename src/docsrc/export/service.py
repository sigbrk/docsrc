"""Scope, verified reads and durable checkpoints for the native corpus renderer."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import re
import os
import posixpath
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from docsrc.acquisition.render import markdown_text
from docsrc.core.catalog import Catalog, Selection
from docsrc.core.commands import Actor, Conflict, CoreError, IntegrityError
from docsrc.core.models import fingerprint
from .corpus import assemble_export, clean_tweet_body, publication_stamp, strip_markdown_frontmatter, sx_line, sx_terms, sx_tokens

if TYPE_CHECKING:
    from docsrc.core.library import Library

MAX_EXPORT_SOURCES=10000
MAX_EXPORT_BYTES=128*1024*1024
_NAME=re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")


@dataclass(frozen=True)
class ExportOptions:
    selection: Selection = Selection()
    timeline: bool = False
    query: str | None = None
    tokens: int | None = None
    raw: bool = False
    no_citations: bool = False
    new_since: str | None = None
    checkpoint: str | None = None
    output_path: Path | None = None

    @property
    def author(self) -> tuple[str,...]:
        return tuple(markdown_text(a) for a in self.selection.author)

    def __post_init__(self) -> None:
        if self.timeline and self.query is not None:
            raise ValueError("timeline and query choose different ordering")
        if self.query is not None and (self.new_since or self.checkpoint):
            raise ValueError("ranked passages cannot establish or advance complete-note checkpoints")
        if self.query is not None and (len(self.query.encode())>4096 or not 1<=len(sx_terms(self.query))<=32):
            raise ValueError("query needs 1–32 searchable terms")
        if self.tokens is not None and not 100<=self.tokens<=10_000_000:
            raise ValueError("token budget must be 100–10000000")
        for name in (self.new_since,self.checkpoint):
            if name is not None and not _NAME.fullmatch(name):
                raise ValueError("invalid export checkpoint name")


@dataclass(frozen=True)
class ExportResult:
    markdown: str
    sources: int
    excerpts: int
    estimated_tokens: int
    omitted: int
    removed: int
    semantic_coverage: dict | None = None
    candidate_sources: int | None = None
    omitted_sources: int | None = None


def _selector(options: ExportOptions) -> str:
    selection=asdict(options.selection)
    # Keep pre-semantic checkpoint identities stable for ordinary exports.
    if not selection["topics"]:
        del selection["topics"]
    return json.dumps({"selection":selection,"raw":options.raw,
                       "citations":not options.no_citations,"timeline":options.timeline},sort_keys=True)


@dataclass(frozen=True)
class CheckpointUpdate:
    name: str
    selector: str
    state: dict[str,str]
    previous: str | None


def prepare_export(library: Library, actor: Actor, options: ExportOptions,
                   collection: str = "reference") -> tuple[ExportResult, CheckpointUpdate | None]:
    actor.require(collection,save=bool(options.checkpoint))
    if options.checkpoint:
        from docsrc.core.collections import require_collection_writable
        require_collection_writable(library.db,collection)
    catalog=Catalog(library)
    if catalog.missing_count(actor,collection):
        raise IntegrityError("catalog has unverified or missing sources; reconcile before exporting")
    selector=_selector(options)
    previous={}
    def lookup(name: str):
        return library.db.execute("SELECT selector,state FROM export_checkpoints WHERE actor=? AND collection=? AND name=?",
                                  (actor.id,collection,name)).fetchone()
    if options.new_since:
        row=lookup(options.new_since)
        if row is None or row["selector"]!=selector:
            raise Conflict("unknown checkpoint or different selection")
        previous=json.loads(row["state"])
    target=lookup(options.checkpoint) if options.checkpoint else None
    if target is not None and options.checkpoint!=options.new_since:
        raise Conflict("checkpoint exists; advance with --new-since and --checkpoint using the same name")
    # Before semantic indexing, retain the ordinary full-scope BM25 export.
    # After indexing, retrieve the union of topics, summary FTS and source FTS
    # in SQLite before opening any candidate Markdown files.
    coverage=catalog.semantic_coverage(actor,options.selection,collection)
    hybrid=bool(options.query is not None and coverage["indexed"])
    semantic=hybrid or bool(options.selection.topics) or bool(
        catalog.semantic_tag_filters(actor,options.selection,collection))
    records=catalog.rows(actor,options.selection,collection,
                         query=options.query if hybrid else None,limit=MAX_EXPORT_SOURCES+1)
    matched_ids=set()
    if hybrid:
        from docsrc.core.semantic_registry import SemanticRegistry
        _,taxonomy=SemanticRegistry(library.db).taxonomy(actor,collection)
        matched_ids={child for tid in taxonomy.query_topics(options.query) for child in taxonomy.descendants(tid)}
        for value in options.selection.topics:
            for tid in taxonomy.exact(value):
                matched_ids.update(taxonomy.descendants(tid))
    if len(records)>MAX_EXPORT_SOURCES:
        raise CoreError("export selection exceeds source budget; narrow the filters")
    rows=[]
    total=0
    for row in records:
        raw=library.read_markdown(actor,row["document_id"],collection,version_id=row["version_id"])
        total+=len(raw)
        if total>MAX_EXPORT_BYTES:
            raise CoreError("export selection exceeds byte budget; narrow the filters")
        if options.output_path is not None:
            from docsrc.core.links import resolve_asset_links
            from docsrc.core.representation import logical_body
            assets=[a for a in library._artifacts(row["version_id"]) if a["role"]!="markdown"]
            new={a["sha256"]:Path(os.path.relpath(library.installation.library/a["path"],options.output_path.parent)).as_posix() for a in assets}
            body=resolve_asset_links(logical_body(library,row["version_id"],raw,row["markdown_path"]),new).strip()
        else:
            body=strip_markdown_frontmatter(raw.decode("utf-8-sig").replace("\r\n","\n")).strip()
        if row["kind"]=="tweet" and not options.raw:
            body=clean_tweet_body(body)
        meta=row["metadata"]
        publication_order,publication_display=publication_stamp(meta.get("published_at"),row["date_key"])
        semantic_match=bool(hybrid and (row["topic_match"] or row["summary_match"] or options.selection.topics))
        section_ranges=None
        if semantic_match:
            from docsrc.core import semantic_sections as sections
            parts=sections.progress(library.db,collection,row["document_id"],row["version_id"])
            if parts and parts[-1]["end_char"]==len(body) and parts[0]["body_sha256"]==sections.digest(body):
                by_job={}
                for item in library.db.execute("""SELECT a.job_id,a.topic_id FROM semantic_section_topics a
                    JOIN semantic_sections p ON (p.collection,p.job_id)=(a.collection,a.job_id)
                    WHERE p.collection=? AND p.document_id=? AND p.version_id=?""",
                    (collection,row["document_id"],row["version_id"])):
                    by_job.setdefault(item["job_id"],set()).add(item["topic_id"])
                terms=set(sx_terms(options.query))
                section_ranges=[(p["start_char"],p["end_char"],
                    bool(matched_ids.intersection(by_job.get(p["job_id"],set())) or terms.intersection(sx_terms(p["summary"]))))
                    for p in parts]
        rows.append(dict(path=row["visible_markdown_path"],kind=row["kind"],title=markdown_text(sx_line(meta["title"])),
                         date=row["date_key"],display_date=row["date_key"] or "Unknown date",
                         publication_order=publication_order,publication_display=publication_display,
                         author=markdown_text(sx_line(", ".join(meta["authors"]))),
                         url=meta["source_url"] or "",body=body,fingerprint=row["markdown_sha256"],
                         coverage=row["coverage"],version_id=row["version_id"],
                         semantic_evidence=semantic,semantic_match=semantic_match,
                         topic_match=row["topic_match"],summary_match=row["summary_match"],section_ranges=section_ranges))
    markdown,current,delivered,omitted,removed,excerpts=assemble_export(
        rows,options,previous,semantic_coverage=coverage if semantic else None,hybrid=hybrid)
    result=ExportResult(markdown,len(delivered),excerpts if options.query else 0,
                        sx_tokens(markdown),omitted,len(removed),
                        coverage if semantic or options.query is not None else None,
                        len(records) if semantic else None,
                        sum(previous.get(path)!=digest and path not in delivered for path,digest in current.items()) if semantic else None)
    if not options.checkpoint:
        return result,None
    state={k:v for k,v in previous.items() if k in current}
    state.update(delivered)
    return result,CheckpointUpdate(options.checkpoint,selector,state,
                                   fingerprint([target["selector"],target["state"]]) if target else None)


def commit_checkpoint(library: Library, actor: Actor, update: CheckpointUpdate,
                      collection: str = "reference") -> None:
    """Explicitly called by a trusted adapter only after successful output."""
    actor.require(collection,save=True)
    from docsrc.core.collections import require_collection_writable
    require_collection_writable(library.db,collection)
    with library.db:
        row=library.db.execute("SELECT selector,state FROM export_checkpoints WHERE actor=? AND collection=? AND name=?",
                               (actor.id,collection,update.name)).fetchone()
        current=fingerprint([row["selector"],row["state"]]) if row else None
        if current!=update.previous:
            raise Conflict("export checkpoint changed")
        library.db.execute("""INSERT INTO export_checkpoints VALUES (?,?,?,?,?,?)
            ON CONFLICT(actor,collection,name) DO UPDATE SET selector=excluded.selector,state=excluded.state,
            updated_at=excluded.updated_at""",(actor.id,collection,update.name,update.selector,
            json.dumps(update.state,sort_keys=True),datetime.now(timezone.utc).isoformat()))
