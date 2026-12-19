"""Explicit offline pruning of proven redundant files, without an archive.

Registered artifacts are never pruned. A content match is verified against
the surviving registered bytes, not just the registry's claimed hash.
Preserve referenced files and unknown or divergent content by default.
"""
from __future__ import annotations

from collections import defaultdict, deque
import os
from pathlib import PurePosixPath
import posixpath
import re
import unicodedata
from urllib.parse import unquote

from .author_views import check_inventory, conflict_copy, inventory
from .checkpoint import _hash_file, _quiescent
from .collections import require_collection_writable, storage_key
from .commands import Conflict, CoreError, IntegrityError
from .doctor import _legacy_views, _untracked_metadata
from .filesystem import fsync_dir, managed_path, read_regular
from .legacy_cleanup import _files, _owned
from .link_audit import links
from .models import fingerprint

FORMAT = "DocsrcPrune/v1"
NUMBERED_NOTE = re.compile(r"(.+) (?:[2-9][0-9]*|1[0-9]+)\.md", re.IGNORECASE)


def _norm(path):
    # Conservative on case-insensitive and normalization-insensitive volumes.
    return unicodedata.normalize("NFC", path).casefold()


def _references(root, files, candidates):
    """Keep potential references from retained notes, including personal notes.

    Links between files all scheduled for removal do not require retaining
    them. If any candidate is retained, its outgoing links become relevant.
    For non-Markdown artifacts err on the side of retention, including
    filename mentions in HTML, frontmatter and Obsidian canvas JSON.
    """
    exact=defaultdict(set)
    names=defaultdict(set)
    raw_names={}
    for path in candidates:
        p=PurePosixPath(path)
        exact[_norm(path)].add(path)
        if p.suffix.lower()==".md":
            exact[_norm(path[:-3])].add(path)
            names[_norm(p.name)].add(path)
            names[_norm(p.stem)].add(path)
        else:
            names[_norm(p.name)].add(path)
            raw_names[path]=_norm(p.name)
    incoming=defaultdict(set)
    for note in sorted(files):
        suffix=PurePosixPath(note).suffix.lower()
        if suffix not in {".md",".canvas"}:
            continue
        body=read_regular(managed_path(root,note),128*1024**2).decode("utf-8")
        folded=_norm(unquote(body))
        hits={path for path,name in raw_names.items() if name in folded}
        if suffix==".canvas":
            hits.update(path for path in candidates if _norm(path) in folded)
        else:
            parent=str(PurePosixPath(note).parent)
            for raw,wiki in links(body):
                target=unquote(raw.split("#",1)[0].split("^",1)[0]).strip()
                if not target or "\\" in target or any(ord(c)<32 for c in target):
                    continue
                # Absolute vault-local references can appear in old imports.
                if target.startswith("/"):
                    prefix=str(root)+"/"
                    if target.startswith(prefix):
                        hits.update(exact.get(_norm(target[len(prefix):]),()))
                    continue
                if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:",target):
                    continue
                hits.update(exact.get(_norm(posixpath.normpath(posixpath.join(parent,target))),()))
                if not target.startswith(("./","../")):
                    hits.update(exact.get(_norm(target),()))
                    if wiki:
                        if "/" not in target:
                            hits.update(names.get(_norm(target),()))
                        else:
                            key=_norm(target)
                            for path,entries in exact.items():
                                if path.endswith("/"+key):
                                    hits.update(entries)
        for path in hits-{note}:
            incoming[path].add(note)
    # Propagate references from kept candidates, without keeping mutually
    # referencing old derived pages merely because they reference each other.
    retained={}
    reverse=defaultdict(set)
    queue=deque()
    for path,notes in incoming.items():
        for note in notes:
            reverse[note].add(path)
        outside=notes-set(candidates)
        if outside:
            retained[path]=set(outside)
            queue.append(path)
    while queue:
        note=queue.popleft()
        for path in reverse[note]:
            if path not in retained:
                retained[path]={note}
                queue.append(path)
            else:
                retained[path].add(note)
    return {path:sorted(notes) for path,notes in retained.items()}


def prune(library, actor, collection, *, confirm=None, discard_generated_conflicts=False):
    actor.require(collection,save=confirm is not None)
    if actor.id!="local-owner" or not actor.can_manage_identity:
        raise CoreError("prune requires the local collection owner")
    require_collection_writable(library.db,collection)
    _quiescent(library,[collection])
    root=library.installation.library
    files=_files(root)
    owned={_norm(p) for p in _owned(library)}
    key=storage_key(library.db,collection)
    scope=(key+"/",".docsrc/assets/"+key+"/")
    rows=list(library.db.execute("""SELECT a.path,a.sha256,a.size,s.id AS document_id,a.role,
             s.current_version_id=v.id AS current
        FROM artifacts a JOIN versions v ON a.version_id=v.id JOIN documents s ON s.id=v.document_id
        WHERE s.collection=?
        UNION ALL SELECT path,sha256,size,NULL,NULL,0 FROM observation_artifacts WHERE collection=?
        UNION ALL SELECT path,sha256,size,document_id,'markdown',1 FROM semantic_note_projections WHERE collection=?""",
        (collection,collection,collection)))
    by_size=defaultdict(list)
    canonical={}
    for row in rows:
        if not row["path"].startswith(scope):
            raise IntegrityError("out-of-scope registered artifact")
        by_size[row["size"]].append(row)
        if row["role"]=="markdown" and row["current"]:
            canonical[_norm(row["path"])]=row["document_id"]
    views=inventory(library,collection)
    current_views={}
    legacy={}
    if views and views["complete"]:
        current_views={e["path"]:e for e in check_inventory(library,collection)}
        # Do not remove old generated views until their new replacements
        # have been generated and the complete manifest is intact.
        if len(current_views)==len(views["files"]) and current_views and not os.path.lexists(root/key/".ingest"):
            legacy={_norm(p):(d,n) for p,(d,n) in _legacy_views(library,collection).items()}
    proposed={}
    retained=[]
    for path in sorted(files):
        if not path.startswith(scope) or _norm(path) in owned:
            continue
        p=PurePosixPath(path)
        file=managed_path(root,path)
        info=file.lstat()
        if _untracked_metadata(p,info):
            continue
        if _norm(path) in legacy:
            digest,size=legacy[_norm(path)]
            expected={"sha256":digest,"size":size}
            if _hash_file(file)==expected:
                proposed[path]={"path":path,**expected,"reason":"superseded_generated_view"}
            else:
                retained.append({"path":path,"reason":"changed legacy generated view"})
            continue
        copy=conflict_copy(library,collection,path,current_views)
        if copy:
            if copy["identical"] or discard_generated_conflicts:
                proposed[path]={"path":path,"sha256":copy["sha256"],"size":copy["size"],
                    "reason":"identical_generated_copy" if copy["identical"] else "explicitly_discarded_generated_conflict",
                    "surviving_path":copy["canonical"],"surviving_sha256":current_views[copy["canonical"]]["sha256"],
                    "surviving_size":current_views[copy["canonical"]]["size"]}
            else:
                retained.append({"path":path,"reason":"divergent generated copy; may contain edits"})
            continue
        # Restrict source-note pruning to numbered copies of a registered
        # sibling, and require an exact match to that source's current or
        # historical Markdown. Do not prune arbitrary unregistered notes.
        match=NUMBERED_NOTE.fullmatch(p.name)
        source=canonical.get(_norm(p.with_name(match[1]+".md").as_posix())) if match else None
        media=not any(x.startswith(".") for x in p.parts[1:]) and p.suffix.lower()!=".md" and any(
            x in {"raw","assets"} for x in p.parts[:-1])
        if not source and not media:
            retained.append({"path":path,"reason":"not proven redundant"})
            continue
        expected=_hash_file(file)
        matches=[row for row in by_size[expected["size"]] if row["sha256"]==expected["sha256"]
                 and (not source or row["document_id"]==source and row["role"]=="markdown")]
        surviving=None
        for row in sorted(matches,key=lambda row:row["path"]):
            try:
                if _hash_file(managed_path(root,row["path"]))==expected:
                    surviving=row["path"]
                    break
            except (CoreError,OSError,ValueError):
                continue
        if surviving is None:
            retained.append({"path":path,"reason":"no verified registered byte-identical copy"})
            continue
        proposed[path]={"path":path,**expected,"reason":"registered_byte_duplicate",
                        "surviving_path":surviving,"surviving_sha256":expected["sha256"],
                        "surviving_size":expected["size"]}
    refs=_references(root,files,proposed) if proposed else {}
    for path,notes in refs.items():
        retained.append({"path":path,"reason":"possibly referenced by retained file","references":notes})
        del proposed[path]
    plan={"format":FORMAT,"installation_id":library.installation.id,"collection":collection,
          "discard_generated_conflicts":discard_generated_conflicts,
          "remove":[proposed[p] for p in sorted(proposed)],
          "retained":sorted(retained,key=lambda e:e["path"])}
    plan["digest"]=fingerprint(plan)
    plan["summary"]={"remove_files":len(plan["remove"]),
                     "remove_bytes":sum(e["size"] for e in plan["remove"]),
                     "retained_files":len(retained)}
    if confirm is None:
        return plan
    if confirm!=plan["digest"]:
        raise Conflict("prune plan changed; inspect a fresh plan")
    # Confirm all targets and survivors before deleting anything. The
    # operator must stop external vault/sync writers during plan/apply.
    for entry in plan["remove"]:
        if _hash_file(managed_path(root,entry["path"]))!={"sha256":entry["sha256"],"size":entry["size"]}:
            raise IntegrityError("prune candidate changed")
        if "surviving_path" in entry and _hash_file(managed_path(root,entry["surviving_path"]))!={
                "sha256":entry["surviving_sha256"],"size":entry["surviving_size"]}:
            raise IntegrityError("surviving copy changed")
    for entry in plan["remove"]:
        path=managed_path(root,entry["path"])
        path.unlink()
        fsync_dir(path.parent)
    return {**plan,"applied":True}
