"""Obsidian adapter: one registry, canonical saved bytes and transient previews."""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path, PurePosixPath
import os
import posixpath
import re

from docsrc.acquisition.tweet import tweet
from docsrc.acquisition.tweet_identity import live_status_id
from .io_steps import IO, run_inline
from docsrc.core.commands import Actor, Conflict, CoreError, IntakeRequest, Receipt, StageReceipt
from docsrc.core.intake import acquire_steps
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy
from docsrc.core.links import restore_asset_links, resolve_asset_links
from docsrc.export.corpus import strip_markdown_frontmatter

MAX_PREVIEW = 2 * 1024**2


def public_preview(locator: str, *, media: str = "all") -> dict:
    sid=live_status_id(locator)
    if media not in {"none","images","all"}:
        raise ValueError("invalid preview media policy")
    # A preview must never acquire/persist original attachments or a source.
    packet=tweet(locator,media_mode=media,preview=True)
    if packet.identity.external_id!=sid or len(packet.markdown)>MAX_PREVIEW:
        raise CoreError("unexpected or oversized tweet preview")
    return {"schema":"DocsrcTweetEmbed/v1","status":"preview","status_id":sid,
            "metadata":packet.metadata.record(),"coverage":packet.coverage,
            "markdown":packet.markdown.decode("utf-8")}


def local_embed(library, actor: Actor, collection: str, locator: str, **options) -> dict:
    return run_inline(local_embed_steps(library,actor,collection,locator,**options))


def local_embed_steps(library, actor: Actor, collection: str, locator: str, *,
                action: str, request_id: str | None, expected_installation: str | None,
                media: str, vault: Path | None = None, note: str | None = None):
    actor.require(collection,save=action=="save")
    if expected_installation is not None and library.installation.id!=expected_installation:
        raise Conflict("selected installation changed; resolve pending plugin capture")
    sid=live_status_id(locator)
    if action=="preview":
        return (yield IO(lambda:public_preview(locator,media=media)))
    if action not in {"save","stage"} or not request_id or not expected_installation:
        raise ValueError("save/stage require a request ID and expected installation")
    if media not in {"none","images","all"}:
        raise ValueError("invalid tweet media policy")
    root=None
    containing=None
    if vault is not None:
        root=vault.expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("invalid Obsidian vault")
        if note is not None:
            rel=PurePosixPath(note)
            if rel.is_absolute() or ".." in rel.parts or not rel.parts or "\\" in note:
                raise ValueError("invalid vault-relative note")
            containing=(root/rel).resolve(strict=False)
            if root not in containing.parents:
                raise ValueError("note escapes vault")
    if note is not None and root is None:
        raise ValueError("note context requires a vault")
    # Native status identity and the standard intake lifecycle, with no local
    # plugin-owned archive or direct SQLite modifications.
    request=AcquisitionRequest(locator,profile="tweet",tweet_media=media)
    result=yield from acquire_steps(library,actor,IntakeRequest(request_id,collection,
                   AdmissionPolicy.AUTO_SAVE if action=="save" else AdmissionPolicy.STAGE,request))
    if isinstance(result,StageReceipt):
        return {"schema":"DocsrcTweetEmbed/v1","status":result.status,"status_id":sid,
                "receipt":asdict(result)}
    if not isinstance(result,Receipt):
        raise CoreError("unexpected single tweet receipt")
    # A cache hit may refer to an older accepted revision. Return its exact
    # verified text and path, without claiming that it is the current version.
    verified=library.read_markdown(actor,result.document_id,collection,version_id=result.version_id)
    row=library.db.execute("""SELECT v.metadata,v.coverage FROM versions v JOIN documents s ON s.id=v.document_id
        WHERE v.id=? AND s.id=? AND s.collection=? AND s.visibility='active'""",
        (result.version_id,result.document_id,collection)).fetchone()
    if row is None:
        raise CoreError("saved tweet version is not available")
    import json
    from .representation import logical_body
    assets=[a for a in library._artifacts(result.version_id) if a["role"]!="markdown"]
    logical=logical_body(library,result.version_id,verified,result.markdown_path)
    base=containing.parent if containing else root
    path=None
    if root is not None and (library.installation.library==root or root in library.installation.library.parents):
        # Return the exact verified revision's path, not an unverified current note.
        from .semantic_notes import visible_path
        note_path=visible_path(library,collection,result.document_id,result.version_id,result.markdown_path)
        path=(library.installation.library/note_path).relative_to(root).as_posix()
        new={a["sha256"]:Path(os.path.relpath(library.installation.library/a["path"],base)).as_posix() for a in assets}
        logical=resolve_asset_links(logical,new)
    else:
        # Archive is still saved when a desktop uses a different vault.
        # Do not invent usable local asset paths outside that vault.
        logical=re.sub(r"!?\[\[docsrc-asset:[0-9a-f]{64}(?:\|[^\]\n]*)?\]\]",
                       "[Archived attachment in Docsrc]",logical)
        logical=re.sub(r"!?\[[^\]\n]*\]\(docsrc-asset:[0-9a-f]{64}\)",
                       "[Archived attachment in Docsrc]",logical)
    if len(logical.encode())>MAX_PREVIEW:
        logical="[Full saved tweet exceeds inline preview budget.]"
    return {"schema":"DocsrcTweetEmbed/v1","status":result.status,"status_id":sid,
            "receipt":asdict(result),"metadata":json.loads(row["metadata"]),
            "coverage":row["coverage"],"vault_path":path,"markdown":logical}
