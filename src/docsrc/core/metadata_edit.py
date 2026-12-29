"""Explicit metadata-only corrections using the normal version lifecycle."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING
import posixpath
from pathlib import PurePosixPath

from .catalog import date_bounds
from .commands import Actor, Conflict, CoreError, IntakeRequest, Receipt
from .library import packet_fingerprint, revision_fingerprint
from .models import AdmissionPolicy, DocumentPacket, Provenance
from .representation import read_packet, read_representation

if TYPE_CHECKING:
    from .library import Library


@dataclass(frozen=True)
class MetadataEdit:
    document_id: str
    expected_version: str
    request_id: str
    title: str | None = None
    authors: tuple[str, ...] | None = None
    tags: tuple[str, ...] | None = None
    published_at: str | None = None
    clear_date: bool = False
    automated_tags: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.clear_date and self.published_at is not None:
            raise ValueError("choose a publication date or clear it")
        if self.published_at is not None and not date_bounds(self.published_at)[0]:
            raise ValueError("publication date must have a known valid year, month or day")
        if all(v is None for v in (self.title,self.authors,self.tags,self.published_at)) and not self.clear_date:
            raise ValueError("no metadata changes supplied")


def _check_tag_sections(library: Library, collection: str, edit: MetadataEdit, markdown: bytes) -> None:
    db=library.db
    from .semantic_registry import require_unclaimed_sources
    require_unclaimed_sources(db,collection,{edit.document_id})
    ranges=db.execute("""SELECT DISTINCT body_sha256,total_chars FROM semantic_sections
        WHERE collection=? AND document_id=? AND version_id=?""",
        (collection,edit.document_id,edit.expected_version)).fetchall()
    if not ranges:
        return
    from .semantic_pipeline import normalize_indexing_body
    from .links import resolve_asset_links
    from .semantic_sections import digest
    entries=library._artifacts(edit.expected_version)
    note=next(a for a in entries if a["role"]=="markdown")
    parent=str(PurePosixPath(note["path"]).parent)
    paths={a["sha256"]:posixpath.relpath(a["path"],parent) for a in entries if a["role"]!="markdown"}
    kind=db.execute("SELECT kind FROM versions WHERE id=?",(edit.expected_version,)).fetchone()[0]
    rendered=resolve_asset_links(markdown.decode("utf-8"),paths)
    body=normalize_indexing_body(rendered.replace("\r\n","\n"),kind)
    if any((r["body_sha256"],r["total_chars"])!=(digest(body),len(body)) for r in ranges):
        raise Conflict("tag correction would change a classified section's exact body; resolve its indexing separately")


def preview_tag_revision(library: Library, actor: Actor, edit: MetadataEdit, collection: str) -> None:
    """Check metadata and exact section text using manifests, not bulk media."""
    actor.require(collection,save=True)
    if not actor.can_manage_identity or edit.tags is None:
        raise CoreError("tag management is not authorized")
    if any(v is not None for v in (edit.title,edit.authors,edit.published_at)) or edit.clear_date:
        raise ValueError("tag preview accepts only tag edits")
    source=library.db.execute("SELECT current_version_id FROM documents WHERE collection=? AND id=? AND visibility='active'",
                              (collection,edit.document_id)).fetchone()
    if source is None or source[0]!=edit.expected_version:
        raise Conflict("current source version changed; preview again")
    row,entries,_,metadata,body=read_representation(library,edit.document_id,edit.expected_version)
    updated=replace(metadata,tags=edit.tags)
    digest=revision_fingerprint(updated.record(include_origins=False),row["coverage"],body,
        [{**{key:a[key] for key in ("role","name","media_type","sha256")},"bytes":a["size"]}
         for a in entries if a["role"]!="markdown"])
    match=library.db.execute("SELECT id FROM versions WHERE document_id=? AND fingerprint=?",
                              (edit.document_id,digest)).fetchone()
    if match and match["id"]!=edit.expected_version:
        raise Conflict("correction matches a historical version; explicit version restoration is not supported")
    _check_tag_sections(library,collection,edit,body)


def prepare_metadata_edit(library: Library, actor: Actor, edit: MetadataEdit,
                          collection: str = "reference") -> tuple[DocumentPacket,bool]:
    """Verify a correction without writing or invoking a model."""
    actor.require(collection,save=True)
    if not actor.can_manage_identity:
        raise CoreError("metadata management is not authorized")
    library.require_promotion_fence(collection)
    source = library.db.execute("SELECT * FROM documents WHERE id=? AND collection=?",
                                (edit.document_id,collection)).fetchone()
    if source is None or source["visibility"]!="active":
        raise CoreError("source unavailable or withdrawn")
    prior = library.db.execute("SELECT 1 FROM requests WHERE actor=? AND collection=? AND id=?",
                               (actor.id,collection,edit.request_id)).fetchone()
    if not prior and source["current_version_id"] != edit.expected_version:
        raise Conflict("current version changed; inspect before correcting metadata")
    packet = read_packet(library,edit.document_id,edit.expected_version)
    changes = {key:value for key,value in (("title",edit.title),("authors",edit.authors),("tags",edit.tags),
               ("published_at",edit.published_at)) if value is not None}
    if edit.clear_date:
        changes["published_at"]=None
    if edit.automated_tags is not None:
        changes["automated_tags"]=edit.automated_tags
    updated=replace(packet.metadata,**changes)
    tag_only=edit.tags is not None and replace(updated,tags=packet.metadata.tags,
        automated_tags=packet.metadata.automated_tags)==packet.metadata
    packet = replace(packet,metadata=updated,
                     provenance=Provenance("metadata-reconcile",datetime.now(timezone.utc),
                                           "explicit correction of "+edit.expected_version))
    if not prior:
        match = library.db.execute("SELECT id FROM versions WHERE document_id=? AND fingerprint=?",
                                   (edit.document_id,packet_fingerprint(packet))).fetchone()
        if match and match["id"] != edit.expected_version:
            raise Conflict("correction matches a historical version; explicit version restoration is not supported")
    if tag_only and not prior:
        _check_tag_sections(library,collection,edit,packet.markdown)
    return packet,tag_only


def _carry_tag_link_acknowledgements(library: Library, actor: Actor, collection: str,
                                    edit: MetadataEdit, receipt: Receipt) -> None:
    """Carry only already acknowledged, unchanged link tokens to a new hash."""
    if collection!="reference" or receipt.version_id==edit.expected_version:
        return
    from .legacy_cleanup import acknowledgements, _write_acknowledgements
    from .link_audit import links
    db=library.db
    acks=acknowledgements(library)
    if not acks:
        return
    old=db.execute("SELECT path,sha256 FROM artifacts WHERE version_id=? AND role='markdown'",
                   (edit.expected_version,)).fetchone()
    new=db.execute("SELECT path,sha256 FROM artifacts WHERE version_id=? AND role='markdown'",
                   (receipt.version_id,)).fetchone()
    # The current path is unchanged by a metadata revision. A prior visible
    # projection owned this path while its accepted bytes were adjacent.
    known=acks.get((receipt.markdown_path,old["sha256"]),set())|acks.get((old["path"],old["sha256"]),set())
    if not known:
        return
    raw=library.read_markdown(actor,receipt.document_id,collection,version_id=receipt.version_id)
    retained=known&{target for target,_ in links(raw.decode("utf-8"))}
    key=(receipt.markdown_path,new["sha256"])
    if retained-acks.get(key,set()):
        acks[key]=acks.get(key,set())|retained
        _write_acknowledgements(library,acks)


def correct_metadata(library: Library, actor: Actor, edit: MetadataEdit,
                     collection: str = "reference", *, defer_views: bool=False) -> Receipt:
    from .io_steps import run_inline
    return run_inline(correct_metadata_steps(library,actor,edit,collection,defer_views=defer_views))


def correct_metadata_steps(library,actor,edit,collection,*,defer_views=False):
    from .file_work import prepare_version
    actor.require(collection,save=True)
    if not actor.can_manage_identity:
        raise CoreError("metadata management is not authorized")
    library.require_promotion_fence(collection)
    yield from prepare_version(library, edit.expected_version)
    library.recover()
    packet,tag_only=prepare_metadata_edit(library,actor,edit,collection)
    # The same request binds the exact base version, fields and artifact
    # digests, and is replayable even after later accepted revisions.
    receipt=yield from library.save_steps(actor,IntakeRequest(edit.request_id,collection,AdmissionPolicy.AUTO_SAVE,packet),
                         tag_only=tag_only,defer_views=defer_views)
    if tag_only:
        _carry_tag_link_acknowledgements(library,actor,collection,edit,receipt)
    if tag_only and not defer_views:
        row=library.db.execute("""SELECT v.kind,c.document_id FROM documents s JOIN versions v ON v.id=s.current_version_id
            LEFT JOIN semantic_classifications c ON (c.collection,c.document_id)=(s.collection,s.id)
            WHERE s.collection=? AND s.id=? AND s.current_version_id=?""",
            (collection,receipt.document_id,receipt.version_id)).fetchone()
        if row and (row["kind"]=="tweet" or row["document_id"] is not None):
            from .semantic_notes import publish
            try:
                publish(library,actor,collection,receipt.document_id,receipt.version_id)
            except (CoreError,OSError,ValueError):
                # Accepted metadata has committed; use ordinary publication recovery.
                import logging
                logging.getLogger(__name__).warning("Tag revision needs note publication; run doc library views")
    return receipt
