"""Recover typed representations from exact registered version bytes.

Legacy adoption retains the original Markdown at its existing path. A verified
logical representation records the identity and owned-link projection without
injecting Docsrc frontmatter into those bytes. Later revisions use native
headers at the same canonical path.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import PurePosixPath
import posixpath
import sqlite3
from typing import TYPE_CHECKING

from .commands import CoreError, IntegrityError
from .filesystem import MAX_ARTIFACT_BYTES, MAX_PACKET_BYTES, verify
from .models import Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, sha256

if TYPE_CHECKING:
    from .library import Library

LEGACY_ROLE="legacy_representation"
LEGACY_FORMAT="DocsrcAdoptedMarkdown/v1"


def legacy_projection(library: Library, artifacts, markdown: bytes) -> dict | None:
    """Match the exact adopted revision, not a later native version."""
    digest=sha256(markdown)
    found=[]
    for a in artifacts:
        if a["role"]!=LEGACY_ROLE:
            continue
        try:
            value=json.loads(verify(library._path(a["path"]),a["sha256"],a["size"]))
            if not isinstance(value,dict) or value.get("format")!=LEGACY_FORMAT:
                raise ValueError("unknown legacy representation")
            if value.get("markdown_sha256")!=digest:
                continue
            if (set(value)!={"format","identity","markdown_sha256","logical_markdown","legacy_path"}
                    or not isinstance(value["logical_markdown"],str) or not value["logical_markdown"].strip()):
                raise ValueError("invalid adopted representation")
            DocumentIdentity(**value["identity"])
            found.append(value)
        except (ValueError,TypeError,KeyError) as exc:
            raise IntegrityError("invalid legacy Markdown representation") from exc
    if len(found)>1 and any(x!=found[0] for x in found):
        raise IntegrityError("conflicting adopted Markdown representations")
    return found[0] if found else None


def logical_body(library: Library, version_id: str, markdown: bytes, markdown_path: str) -> str:
    """Verified logical body for generated views/exports/Obsidian embeds.

    Callers have already authorized the version and read its exact Markdown.
    No bulk attachment reads are needed to rebase links.
    """
    artifacts=library._artifacts(version_id)
    legacy=legacy_projection(library,artifacts,markdown)
    if legacy is not None:
        return legacy["logical_markdown"]
    from docsrc.export.corpus import strip_markdown_frontmatter
    from .links import restore_asset_links
    base=str(PurePosixPath(markdown_path).parent)
    paths={posixpath.relpath(a["path"],base):a["sha256"] for a in artifacts if a["role"]!="markdown"}
    return restore_asset_links(strip_markdown_frontmatter(markdown.decode("utf-8")),paths)


def read_representation(library: Library, document_id: str, version_id: str) -> tuple[sqlite3.Row,list[sqlite3.Row],DocumentIdentity,DocumentMetadata,bytes]:
    """Read the verified logical note and manifests without loading its originals."""
    row = library.db.execute("SELECT * FROM versions WHERE document_id=? AND id=?",
                             (document_id, version_id)).fetchone()
    if row is None:
        raise CoreError("unknown source version")
    artifacts = library._artifacts(version_id)
    note = next((a for a in artifacts if a["role"] == "markdown"), None)
    if note is None:
        raise IntegrityError("accepted version has no canonical Markdown")
    data = verify(library._path(note["path"]), note["sha256"], note["size"])
    legacy=legacy_projection(library,artifacts,data)
    if legacy is not None:
        identity=DocumentIdentity(**legacy["identity"])
        body=legacy["logical_markdown"]
    else:
        content=data.decode("utf-8")
        if not content.startswith("---\n") or "\n---\n\n" not in content:
            raise IntegrityError("managed version lacks its canonical metadata header")
        header, body = content.split("\n---\n\n", 1)
        try:
            fields = {key: json.loads(value) for line in header.splitlines()[1:]
                      for key, value in [line.split(": ", 1)]}
            identity = DocumentIdentity(fields["source_namespace"], fields["source_external_id"])
            if fields["docsrc_source_id"] != document_id or fields["docsrc_version_id"] != version_id:
                raise IntegrityError("managed version identity mismatch")
        except (KeyError, ValueError) as exc:
            raise IntegrityError("invalid managed version header") from exc
        base = str(PurePosixPath(note["path"]).parent)
        paths = {posixpath.relpath(a["path"], base): a["sha256"] for a in artifacts if a["role"] != "markdown"}
        from .links import restore_asset_links
        body = restore_asset_links(body,paths)
    metadata = json.loads(row["metadata"])
    meta=DocumentMetadata(**{**metadata,"authors":tuple(metadata["authors"]),"tags":tuple(metadata["tags"])})
    return row,artifacts,identity,meta,body.encode()


def read_packet(library: Library, document_id: str, version_id: str) -> DocumentPacket:
    """Internal boundary; callers must authorize the collection first."""
    row,artifacts,identity,metadata,body=read_representation(library,document_id,version_id)
    assets = tuple(Artifact(a["role"], a["name"], a["media_type"],
                            verify(library._path(a["path"]), a["sha256"], a["size"]))
                   for a in artifacts if a["role"] != "markdown")
    # These bytes were already verified against the registered manifest. A
    # metadata revision must be able to carry forward an admitted large capture.
    large_media = identity.namespace in {"tweet_status","youtube_video"} and (
        any(len(a.data)>MAX_ARTIFACT_BYTES for a in assets)
        or len(body)+sum(len(a.data) for a in assets)>MAX_PACKET_BYTES)
    return DocumentPacket(identity,metadata,body,assets,row["coverage"],
                          Provenance("registered-version",datetime.now(timezone.utc)), large_media_override=large_media)


def body_preview(data: bytes) -> dict:
    """Read-only body from the verified accepted note, excluding YAML header.

    Match whole delimiter lines like semantic note publication. Fail closed on
    an unclosed leading header rather than displaying metadata accidentally.
    Bound the body, not the metadata-inclusive input.
    """
    text=data.decode("utf-8-sig").replace("\r\n","\n")
    lines=text.splitlines(keepends=True)
    if lines and lines[0].rstrip("\n")=="---":
        end=next((i for i in range(1,len(lines)) if lines[i].rstrip("\n") in {"---","..."}),None)
        if end is None:
            raise ValueError("unclosed frontmatter")
        text="".join(lines[end+1:]).lstrip("\n")
    raw=text.encode("utf-8")
    return {"text":raw[:65536].decode("utf-8","ignore"),"truncated":len(raw)>65536}
