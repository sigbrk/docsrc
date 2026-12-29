"""Publish a verified Library selection. Git never opens the live vault."""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Annotated, BinaryIO
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from docsrc.acquisition.render import markdown_text
from docsrc.export.corpus import publication_stamp, strip_markdown_frontmatter, sx_line, sx_render_entry
from docsrc.export.service import ExportOptions
from .catalog import Catalog, Selection
from .checkpoint import _hash_file
from .collections import local_installation_actor, storage_keys, require_collection_writable
from .commands import CoreError, IntegrityError
from .filesystem import checked_dir, fsync_dir, managed_path, read_regular, verify
from .installation import Installation, open_read_snapshot
from .library import Library
from .links import restore_asset_links, resolve_asset_links
from .models import fingerprint
from .retention import require_no_deletion
from .source_preferences import write_preferences


class PublishError(CoreError):
    """Only fixed, operator-safe explanations may cross this boundary."""


Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid",strict=True)
    destination: Digest
    head: str = Field(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")
    digest: Digest
    documents: int = Field(ge=0)
    files: dict[str,Digest]
    references: dict[str,list[str]]

    @classmethod
    def load(cls, path: Path, key: str) -> Receipt | None:
        if not os.path.lexists(path):
            return None
        try:
            record = cls.model_validate_json(read_regular(path,None))
            if record.destination != key:
                raise ValueError("receipt belongs to another destination")
            return record
        except (ValueError,IntegrityError) as exc:
            raise PublishError("Invalid Git publication receipt. Check the private backup repository or choose a new empty destination.") from exc


def validate_remote(remote: str) -> None:
    # Only SSH repository names. No options, protocol helpers, passwords,
    # command syntax, local files or URL escapes passed on to Git/SSH.
    host = r"(?:[\w.][\w.-]*@)?[a-zA-Z0-9][a-zA-Z0-9._-]*"
    match = re.fullmatch(rf"(?:ssh://{host}(?::([0-9]{{1,5}}))?/|{host}:/?)([\w.][\w./-]*)", remote, re.ASCII)
    if (not match or not 1 <= int(match[1] or 22) <= 65535
            or any(part in ("", ".", "..") for part in match[2].split("/"))):
        raise PublishError("Use git@host:owner/repo.git or ssh://git@host:port/path.git without credentials.")


def _git(repo: Path, *args: str, source: BinaryIO | None = None) -> str:
    timeout = os.environ.get("DOCSRC_GIT_TIMEOUT_SECONDS", "120")
    if not timeout.isdecimal() or len(timeout)>4 or not 1<=int(timeout)<=3600:
        raise PublishError("Set DOCSRC_GIT_TIMEOUT_SECONDS to 1–3600 seconds and restart the service.")
    env = {k:os.environ[k] for k in ("HOME","PATH","SSH_AUTH_SOCK","LANG","TMPDIR") if k in os.environ}
    env.update(GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM="1",GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="ssh",GIT_SSH_VARIANT="ssh",
               GIT_SSH_COMMAND="ssh -oBatchMode=yes -oStrictHostKeyChecking=yes -oForwardAgent=no -oClearAllForwardings=yes")
    # Fast-import reuses objects in existing packs. Keep even small imports
    # packed so a later larger import won't duplicate their loose objects.
    command = ["git","-c","core.hooksPath="+os.devnull,"-c","fastimport.unpackLimit=0",
               "-c","gc.autoDetach=false",*args]
    try:
        with subprocess.Popen(command, cwd=repo, env=env,
                start_new_session=True, stdin=source or subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL) as process:
            try:
                output,_ = process.communicate(timeout=int(timeout))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise PublishError(f"Git {args[0]} timed out after {timeout}s. Check SSH connectivity or increase DOCSRC_GIT_TIMEOUT_SECONDS.") from None
    except FileNotFoundError:
        raise PublishError("Install Git and OpenSSH on the service host and check its PATH.") from None
    if process.returncode:
        if args[0] in ("push","ls-remote"):
            raise PublishError(f"Git {args[0]} failed. Check the SSH host key, service account access, remote file limits and main branch history. No force push will be attempted.")
        raise PublishError(f"Git {args[0]} failed. Check free space and permissions in private state.")
    return output.decode("ascii").strip()


@dataclass
class Snapshot:
    digest: str
    notes: list[dict]
    assets: dict[str,list[dict]]


def snapshot(installation: Installation, collection: str | None, author: str | None, query: str,
             previous: str | None) -> Snapshot | None:
    # Close the read-only WAL snapshot before touching content or starting Git.
    with open_read_snapshot(installation.state) as (bound, db):
        if installation != bound:
            raise IntegrityError("installation binding changed")
        actor = local_installation_actor(db)
        catalog = Catalog(Library(bound, db))
        keys = storage_keys(db)
        notes = []
        for name in ([collection] if collection is not None else keys):
            require_collection_writable(db,name)
            require_no_deletion(db,name)
            for row in catalog.publication_manifest(actor,name,query=query,author_key=author):
                path = PurePosixPath(row["path"])
                if not path.parts or path.parts[0] != keys[name] or path.name.startswith(".") or path.suffix.lower()!=".md":
                    raise IntegrityError("invalid visible note path")
                notes.append(dict(row, folder=keys[name]))
        digest = fingerprint(notes)
        if digest == previous:
            return None
        assets: dict[str,list[dict]] = {}
        versions = json.dumps([n["version_id"] for n in notes])
        for row in db.execute("""SELECT version_id,path,sha256,size FROM artifacts
                WHERE version_id IN (SELECT value FROM json_each(?))
                AND (role IN ('media','caption','section') OR
                     (role='original' AND (media_type LIKE 'image/%' OR media_type LIKE 'audio/%' OR media_type LIKE 'video/%')))
                ORDER BY version_id,role,name""", (versions,)):
            assets.setdefault(row["version_id"],[]).append(dict(row))
        return Snapshot(digest, notes, assets)


def _quoted(path: str) -> bytes:
    parts = PurePosixPath(path)
    if (parts.is_absolute() or parts.as_posix()!=path or "\\" in path or any(ord(c)<32 for c in path)
            or any(p.casefold() in ("..",".git",".gitmodules",".gitattributes") for p in parts.parts)):
        raise IntegrityError("unsafe Git path")
    return json.dumps(path,ensure_ascii=False).encode()


def _contents(stream: BinaryIO, installation: Installation, selection: Snapshot, author: str | None,
              previous: Receipt | None) -> tuple[dict[str,str],dict[str,list[str]]]:
    """Write only changed files to fast-import. Never traverse user links or raw evidence."""
    files: dict[str,str] = {}
    references: dict[str,list[str]] = {}
    old_files = previous.files if previous else {}
    old_references = previous.references if previous else {}
    vault = installation.library
    media = {}
    options = ExportOptions(Selection(author=(author,)),timeline=True,raw=True) if author else None
    with tempfile.TemporaryFile(dir=installation.work) as timeline:
        if options:
            for note in selection.notes:
                note["order"],note["publication_display"] = publication_stamp(note["published_at"], note["date_key"])
            selection.notes.sort(key=lambda n:(n["order"],n["path"]))
            timeline.write(("# Author corpus: "+options.author[0]+" — timeline\n\n").encode())
        for note in selection.notes:
            path = note["path"]
            if path in files:
                raise IntegrityError("duplicate publication path")
            files[path] = note["sha256"]
            assets = selection.assets.get(note["version_id"],[])
            if not options and old_files.get(path)==files[path]:
                # The confirmed parent already holds these verified bytes.
                # Keep only the media still referenced by surviving notes.
                if path in old_references:
                    references[path] = old_references[path]
                    for asset in assets:
                        if asset["path"] in references[path]:
                            media[asset["path"]] = asset
                continue
            data = verify(managed_path(vault,path),note["sha256"],note["size"])
            if old_files.get(path)!=files[path]:
                _inline(stream,path,len(data))
                stream.write(data+b"\n")
            if not options and not assets:
                continue
            body = strip_markdown_frontmatter(data.decode("utf-8-sig").replace("\r\n","\n"))
            base = posixpath.dirname(path)
            linked = set()
            paths = {posixpath.relpath(a["path"],base):a["sha256"] for a in assets}
            logical = restore_asset_links(body, paths, linked=linked)
            for asset in assets:
                target = asset["path"]
                if posixpath.relpath(target,base) not in linked:
                    continue
                parts = PurePosixPath(target).parts
                if not (parts[0]==note["folder"] or parts[:3]==(".docsrc","assets",note["folder"])):
                    raise IntegrityError("out-of-scope asset")
                if media.setdefault(target,asset)!=asset:
                    raise IntegrityError("conflicting asset manifest")
                references.setdefault(path,[]).append(target)
            if options:
                entry = dict(note, title=markdown_text(sx_line(note["title"])), author=author,
                             body=resolve_asset_links(logical,{a["sha256"]:a["path"] for a in assets
                                 if posixpath.relpath(a["path"],base) in linked}))
                timeline.write(sx_render_entry(entry,options).encode())
        if options and selection.notes:
            _inline(stream,"all.md",timeline.tell())
            timeline.seek(0)
            shutil.copyfileobj(timeline,stream)
            stream.write(b"\n")
            files["all.md"] = selection.digest
    for path,asset in media.items():
        if path in files:
            raise IntegrityError("asset overlaps note")
        files[path] = asset["sha256"]
        if old_files.get(path)!=files[path]:
            _inline(stream,path,asset["size"])
            measured = _hash_file(managed_path(vault,path),copy_to=stream)
            if any(measured[k]!=asset[k] for k in measured):
                raise IntegrityError("changed Library attachment")
            stream.write(b"\n")
    for removed in old_files.keys()-files.keys():
        stream.write(b"D "+_quoted(removed)+b"\n")
    return files, references


def _inline(stream: BinaryIO, path: str, size: int) -> None:
    stream.write(b"M 100644 inline "+_quoted(path)+b"\ndata "+str(size).encode()+b"\n")


def publish(installation: Installation, key: str, remote: str, collection: str | None,
            author: str | None, query: str) -> tuple[str | None,int]:
    """Share objects in one private bare repo. Only this destination's confirmed tip can be a parent."""
    validate_remote(remote)
    if not re.fullmatch("[0-9a-f]{64}",key):
        raise IntegrityError("invalid Git destination key")
    repo = installation.state / "git-library.git"
    checked_dir(repo,create=True)
    receipts = repo/"receipts"
    checked_dir(receipts,create=True)
    receipt = receipts/(key+".json")
    pending = receipts/(key+".pending.json")
    branch = "refs/heads/library/"+key
    staging = "refs/docsrc/pending/"+key

    def confirm(commit: str) -> None:
        # Keep the candidate reachable until its own branch holds it. If
        # interrupted, the pending receipt lets us repeat this on restart.
        _git(repo,"update-ref",branch,commit)
        _git(repo,"update-ref","-d",staging)
        os.replace(pending,receipt)
        fsync_dir(receipts)

    previous = Receipt.load(receipt,key)
    head = previous.head if previous else None
    candidate = Receipt.load(pending,key)
    # The receipt, not the dashboard's last reported outcome, is the
    # durable cursor. A crash may leave the two one push apart.
    selection = snapshot(installation,collection,author,query,
                         previous.digest if previous and not candidate else None)
    if selection is None:
        return head,previous.documents
    if not head and not selection.notes and not candidate:
        return None,0
    if not (repo/"HEAD").exists():
        _git(repo,"init","--quiet","--bare","--template=","-b","main")
    if head or candidate:
        # Reusing a deleted or replaced branch could expose all prior
        # commits to a different audience. Require the exact confirmed tip.
        ref = _git(repo,"ls-remote","--refs",remote,"refs/heads/main").split()
        actual = ref[0] if ref else None
        # SSH might have disconnected after the server updated the ref.
        # Never publish a failed intermediate selection on a later retry.
        if candidate and actual == candidate.head:
            confirm(candidate.head)
            previous,head = candidate,actual
        elif actual != head:
            raise PublishError("Remote main changed independently. Choose a dedicated empty repository.")
        elif candidate:
            _git(repo,"update-ref","-d",staging)
            pending.unlink()
            fsync_dir(receipts)
    if (previous and previous.digest==selection.digest) or (not head and not selection.notes):
        return head,len(selection.notes)
    # A crash before writing the pending receipt can leave an orphan ref.
    # Never let fast-import infer a parent from an earlier attempt.
    _git(repo,"update-ref","-d",staging)
    with tempfile.TemporaryFile(dir=repo) as stream:
        # Two filters may start with identical trees in the same second.
        # Give each root a distinct identity without disclosing the filter.
        message = "Update Library" if head else "Update Library\n\nPublication-ID: "+uuid4().hex
        stream.write((f"commit {staging}\ncommitter Docsrc <library@docsrc.invalid> "
                      f"{int(time.time())} +0000\ndata <<END\n{message}\nEND\n").encode())
        if head:
            stream.write(b"from "+head.encode()+b"\n")
        files, references = _contents(stream, installation, selection, author, previous)
        stream.write(b"\ndone\n")
        stream.seek(0)
        _git(repo,"fast-import","--quiet","--done",source=stream)
    commit = _git(repo,"rev-parse",staging)
    # A withdrawal or a tighter filter during file preparation must not
    # publish stale bytes. This second pass reads only catalog metadata.
    if snapshot(installation,collection,author,query,selection.digest) is not None:
        _git(repo,"update-ref","-d",staging)
        raise PublishError("The Library selection changed during preparation. The next check will use the latest notes.")
    record = Receipt(destination=key,head=commit,files=files,references=references,
                     documents=len(selection.notes),digest=selection.digest)
    write_preferences(pending,record.model_dump_json().encode())
    _git(repo,"push","--quiet","--no-follow-tags",remote,commit+":refs/heads/main")
    confirm(commit)
    # Let Git decide when the shared packs need consolidation. Maintenance
    # runs on the same worker and cannot undo a confirmed publication.
    try:
        _git(repo,"gc","--auto","--quiet")
    except (PublishError,OSError) as exc:
        logging.getLogger(__name__).warning("Library pushed. Git maintenance failed. %s",
            str(exc) if isinstance(exc,PublishError) else "Check private storage space and permissions.")
    return commit,len(selection.notes)
