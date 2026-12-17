"""Explicit, verified post-adoption cleanup. Never delete source evidence.

Archive only unchanged, unowned legacy raw/media files with no detected
Markdown references. Repair recoverable book links through ordinary durable
versioning; retain original Markdown in version history. Remaining known
legacy link defects are acknowledged by exact note hash and target, not by
global ignore patterns.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack
from dataclasses import asdict, replace
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import unicodedata
from urllib.parse import unquote
import zipfile

from .checkpoint import _copy_exact, _hash_file, _quiescent
from .commands import Conflict, CoreError, IntakeRequest, IntegrityError
from .collections import list_collections, require_collection_writable
from .filesystem import checked_dir, fsync_dir, managed_path, read_regular, verify, write_new
from .installation import ensure_separate, normalized_root, require_migration_ready
from .library import packet_fingerprint
from .link_audit import audit_links, LinkInventory
from .models import AdmissionPolicy, Artifact, Provenance, fingerprint, sha256
from .representation import legacy_projection, read_packet

FORMAT = "DocsrcLegacyCleanup/v1"
ACK_FORMAT = "DocsrcLegacyLinkAcknowledgements/v1"
ACK_FILE = "legacy-link-acknowledgements.json"
HEX = re.compile(r"[0-9a-f]{64}")
IMAGE_TYPES = {".png":"image/png", ".jpg":"image/jpeg", ".jpeg":"image/jpeg",
               ".gif":"image/gif", ".webp":"image/webp", ".bmp":"image/bmp",
               ".tif":"image/tiff", ".tiff":"image/tiff"}
MAX_MEMBER = 25*1024**2
MAX_RECOVERED = 256*1024**2
MAX_ZIP_MEMBERS = 20000
MAX_REPORT = 256*1024**2

def _normalized(text):
    return unicodedata.normalize("NFC", unquote(text)).casefold()

def _json(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, indent=2)+"\n").encode()

def _adoption(library):
    file = library.installation.state/"legacy-adoption-reference.json"
    if not os.path.lexists(file):
        raise Conflict("legacy cleanup requires completed in-place adoption")
    value = json.loads(read_regular(file, MAX_REPORT))
    if (not isinstance(value,dict) or value.get("format")!="DocsrcLegacyMigration/v1"
            or value.get("collection")!="reference" or not isinstance(value.get("reference_inventory",{}).get("retained"),list)):
        raise Conflict("legacy cleanup requires the original verified adoption inventory")
    return value

def acknowledgements(library):
    path = library.installation.state/ACK_FILE
    if not os.path.lexists(path):
        return {}
    value=json.loads(read_regular(path,MAX_REPORT))
    if (not isinstance(value,dict) or value.get("format")!=ACK_FORMAT
            or value.get("installation_id")!=library.installation.id or not isinstance(value.get("notes"),list)):
        raise IntegrityError("invalid legacy link acknowledgements")
    result={}
    for entry in value["notes"]:
        path=entry["path"]
        p=PurePosixPath(path)
        digest=entry["sha256"]
        targets=entry["targets"]
        if (p.is_absolute() or p.as_posix()!=path or ".." in p.parts
                or p.parts[:1]!=("reference",) or p.suffix!=".md"
                or not isinstance(digest,str) or not HEX.fullmatch(digest)
                or not isinstance(targets,list) or any(not isinstance(t,str) or not t for t in targets)
                or (path,digest) in result):
            raise IntegrityError("invalid acknowledged legacy note")
        result[(path,digest)]=set(targets)
    return result

def _write_acknowledgements(library,notes):
    import tempfile
    target=library.installation.state/ACK_FILE
    value={"format":ACK_FORMAT,"installation_id":library.installation.id,
           "notes":[{"path":path,"sha256":digest,"targets":sorted(targets)}
                    for (path,digest),targets in sorted(notes.items()) if targets]}
    data=_json(value)
    if len(data)>MAX_REPORT:
        raise CoreError("legacy acknowledgement inventory exceeds limit")
    with tempfile.TemporaryDirectory(prefix="legacy-acks-",dir=target.parent) as folder:
        temp=Path(folder)/ACK_FILE
        write_new(temp,data)
        os.replace(temp,target)
        fsync_dir(target.parent)

def _owned(library):
    paths={r[0] for r in library.db.execute("SELECT path FROM artifacts UNION SELECT path FROM observation_artifacts UNION SELECT path FROM semantic_note_projections")}
    from .author_views import inventory
    for collection in list_collections(library.db):
        view=inventory(library,collection)
        if view:
            paths.update(e["path"] for e in view["files"])
    return paths

def _files(vault):
    """Inventory paths across the vault, never follow symbolic directories."""
    def fail(exc):
        raise exc
    files=set()
    for parent,dirs,names in os.walk(vault,followlinks=False,onerror=fail):
        base=Path(parent)
        dirs[:]=sorted(d for d in dirs if not (base/d).is_symlink()
                       and not (base==vault and d in {".git",".obsidian"})
                       and base/d!=vault/"reference/.ingest")
        for name in sorted(names):
            p=base/name
            if stat.S_ISREG(p.lstat().st_mode):
                files.add(p.relative_to(vault).as_posix())
            elif p.suffix.casefold()==".md" and p.is_symlink():
                # No assumptions about links through unreadable external notes.
                raise Conflict("symbolic Markdown prevents safe archive scan: "+str(p))
    return files

def _references(vault, files, candidates):
    """Conservative basename scan, including encoded links and frontmatter.

    False positives retain a file; a link is never rewritten on the basis of
    filename similarity. Scan ordinary personal notes as well as managed notes.
    """
    matches=defaultdict(list)
    keys={p:_normalized(PurePosixPath(p).name) for p in candidates}
    for path in sorted(files):
        if PurePosixPath(path).suffix.casefold()!=".md":
            continue
        body=_normalized(read_regular(managed_path(vault,path),128*1024**2).decode("utf-8"))
        for candidate,key in keys.items():
            if key in body and candidate!=path:
                matches[candidate].append(path)
    return dict(matches)

def _archive_candidates(library, adoption, files, archive):
    vault=library.installation.library
    owned={_normalized(p) for p in _owned(library)}
    candidates=[]
    kept=[]
    for entry in adoption["reference_inventory"]["retained"]:
        if entry.get("classification") not in {"retained_unassociated_raw_or_sidecar","retained_evidence_copy_or_duplicate"} or entry.get("kind")!="file":
            continue
        path=entry["path"]
        p=PurePosixPath(path)
        if (p.is_absolute() or p.as_posix()!=path or ".." in p.parts or p.parts[:1]!=("reference",)
                or not any(part in {"raw","assets"} for part in p.parts[1:-1])
                or any(part.startswith(".") for part in p.parts[1:]) or p.suffix.lower()==".md"):
            continue
        if path not in files or _normalized(path) in owned:
            continue
        expected={"sha256":entry["sha256"],"size":entry["bytes"]}
        if _hash_file(managed_path(vault,path))!=expected:
            kept.append({"path":path,"reason":"changed since verified adoption"})
            continue
        candidates.append({"path":path,**expected})
    refs=_references(vault,files,[e["path"] for e in candidates]) if candidates else {}
    selected=[]
    for entry in candidates:
        path=entry["path"]
        if path in refs:
            kept.append({"path":path,"reason":"possible existing Markdown reference","notes":refs[path]})
            continue
        if os.path.lexists(archive/path) and _hash_file(managed_path(archive,path))!={"sha256":entry["sha256"],"size":entry["size"]}:
            kept.append({"path":path,"reason":"archive destination contains different bytes"})
            continue
        selected.append(entry)
    return sorted(selected,key=lambda x:x["path"]),sorted(kept,key=lambda x:x["path"])

def _current_notes(library, document_id: str | None = None):
    sql = """SELECT s.id AS document_id,v.id AS version_id,v.kind,a.path,a.sha256,a.size
        FROM documents s JOIN versions v ON v.id=s.current_version_id
        JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
        WHERE s.collection='reference' AND s.visibility='active'"""
    return list(library.db.execute(sql+(" AND s.id=?" if document_id is not None else "")+" ORDER BY a.path",
                                   (document_id,) if document_id is not None else ()))

def _target(raw):
    value=unquote(raw.strip())
    if (not value or "#" in value or "^" in value or "\\" in value
            or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:",value)
            or value.startswith("/") or any(ord(c)<32 for c in value)):
        return None
    return value

def _replace_links(markdown, replacements):
    """Replace exact link destinations outside fenced/inline code, not prose."""
    pattern=re.compile(r"(\[\[)([^\]\|\n]+)((?:\|[^\]\n]*)?\]\])|(\]\()(?:<([^>\n]+)>|([^\s()]+))((?:\s+[^)\n]*)?\))")
    used=set()
    fence=None
    out=[]
    for line in markdown.splitlines(keepends=True):
        marker=re.match(r"^\s*(\x60{3,}|~{3,})",line)
        if marker:
            token=marker[1]
            if fence is None:
                fence=token
            elif token[0]==fence[0] and len(token)>=len(fence):
                fence=None
            out.append(line)
            continue
        if fence is not None:
            out.append(line)
            continue
        def sub(match):
            raw=match[2] if match[1] else match[5] or match[6]
            if raw not in replacements or (match[4] and match[7]!=")"):
                # Native digest links currently support plain destinations;
                # don't rewrite a titled link into a dangling logical URI.
                return match[0]
            used.add(raw)
            dest="docsrc-asset:"+replacements[raw]["sha256"]
            return match[1]+dest+match[3] if match[1] else match[4]+dest+match[7]
        # Preserve inline code byte-for-byte.
        parts=re.split(r"(\x60+[^\x60\n]*\x60+)",line)
        out.append("".join(part if i%2 else pattern.sub(sub,part) for i,part in enumerate(parts)))
    return "".join(out),used

def _repair_book(library,row,targets):
    packet=read_packet(library,row["document_id"],row["version_id"])
    by_digest={a.digest:a for a in packet.assets}
    evidence=next((json.loads(a.data) for a in packet.assets if a.role=="legacy_registry"),{})
    vault=library.installation.library
    proposed={}
    new_assets={}
    with ExitStack() as stack:
        books=[]
        for asset in packet.assets:
            if asset.role!="original" or PurePosixPath(asset.name).suffix.casefold()!=".epub":
                continue
            try:
                z=stack.enter_context(zipfile.ZipFile(io.BytesIO(asset.data)))
                members=z.infolist()
                if len(members)>MAX_ZIP_MEMBERS:
                    continue
                books.append((asset,z,[(m,unicodedata.normalize("NFC",m.filename))
                    for m in members if not m.is_dir() and not m.filename.startswith("/")
                    and ".." not in PurePosixPath(m.filename).parts
                    and not stat.S_ISLNK(m.external_attr>>16)]))
            except (OSError,ValueError,zipfile.BadZipFile):
                continue
        total=0
        for raw in sorted(set(targets)):
            value=_target(raw)
            if not value:
                continue
            # An exact historical hash recovery already verified at adoption
            # is more authoritative than guessing another file by basename.
            recovered=[]
            for item in evidence.get("recovered_evidence",[]):
                old=Path(item["recorded_path"])
                try:
                    rel=old.relative_to(vault).as_posix()
                except ValueError:
                    continue
                if (value==rel or value==os.path.relpath(old,vault/PurePosixPath(row["path"]).parent)) and item["sha256"] in by_digest:
                    recovered.append(item["sha256"])
            if len(set(recovered))==1:
                proposed[raw]={"sha256":recovered[0],"method":"verified_relocated_original"}
                continue
            if len(set(recovered))>1:
                continue
            suffix=PurePosixPath(value).suffix.casefold()
            if suffix not in IMAGE_TYPES:
                continue
            # Only a unique member of an owned EPUB can supply an image.
            # Exact relative/member paths win over suffix lookup. No global
            # basename guess, no extractall, no network access.
            v=unicodedata.normalize("NFC",value.removeprefix("./"))
            exact=[]
            fallback=[]
            for asset,z,members in books:
                for member,name in members:
                    if name==v:
                        exact.append((asset,z,member))
                    elif name.endswith("/"+v):
                        fallback.append((asset,z,member))
            choices=exact or fallback
            if len(choices)!=1:
                continue
            asset,z,member=choices[0]
            if (member.file_size<=0 or member.file_size>MAX_MEMBER
                    or total+member.file_size>MAX_RECOVERED):
                continue
            try:
                with z.open(member) as stream:
                    data=stream.read(member.file_size+1)
            except (OSError,RuntimeError,ValueError,zipfile.BadZipFile,NotImplementedError):
                continue
            if len(data)!=member.file_size:
                continue
            digest=sha256(data)
            if digest not in by_digest and digest not in new_assets:
                new_assets[digest]=Artifact("media",digest+suffix,IMAGE_TYPES[suffix],data)
                total+=len(data)
            proposed[raw]={"sha256":digest,"method":"epub_member","original_sha256":asset.digest,
                           "member":member.filename}
    text,used=_replace_links(packet.markdown.decode("utf-8"),proposed)
    if not used:
        return None,None
    repairs=[{"target":raw,**proposed[raw]} for raw in sorted(used)]
    referenced={proposed[t]["sha256"] for t in used}
    additions=tuple(a for d,a in sorted(new_assets.items()) if d in referenced)
    record={"format":FORMAT,"base_version":row["version_id"],"repairs":repairs}
    provenance=Provenance("legacy-ingest-book",datetime.now(timezone.utc),
                         "explicit link repair of "+row["version_id"])
    revised=replace(packet,markdown=text.encode(),assets=(*packet.assets,*additions,
                    Artifact("legacy_link_repair",row["version_id"]+".json","application/json",_json(record))),
                    provenance=provenance)
    plan={"path":row["path"],"source_id":row["document_id"],"base_version":row["version_id"],
          "base_sha256":row["sha256"],"repairs":repairs,"new_media":len(additions),
          "fingerprint":packet_fingerprint(revised)}
    return plan,revised

def cleanup(library, actor, collection, *, archive: Path, apply=False, confirm=None):
    actor.require(collection,save=apply)
    if actor.id!="local-owner" or not actor.can_manage_identity or collection!="reference":
        raise CoreError("legacy cleanup requires the local reference collection owner")
    if apply!=bool(confirm):
        raise ValueError("--apply requires --confirm with the plan digest")
    require_migration_ready(library.installation)
    require_collection_writable(library.db,collection)
    _quiescent(library,[collection])
    if library.db.execute("SELECT 1 FROM semantic_note_projections WHERE collection=?",(collection,)).fetchone():
        raise Conflict("restore semantic note projections before legacy link repair")
    vault=library.installation.library
    archive=normalized_root(archive)
    ensure_separate(archive,vault)
    ensure_separate(archive,library.installation.state)
    adoption=_adoption(library)
    files=_files(vault)
    archives,kept=_archive_candidates(library,adoption,files,archive)
    available=LinkInventory({p for p in files if p.startswith(("reference/",".docsrc/assets/reference/"))})
    notes=_current_notes(library)
    repairs=[]
    remaining=[]
    prior=acknowledgements(library)
    for row in notes:
        markdown=verify(managed_path(vault,row["path"]),row["sha256"],row["size"])
        unresolved={target for code,target in audit_links(markdown.decode("utf-8"),row["path"],available)
                    if code=="unresolved_local_link"}
        if not unresolved:
            continue
        # Only exact adopted notes are eligible for legacy reconciliation.
        # Previously confirmed acknowledgements may survive a link repair.
        if not legacy_projection(library,library._artifacts(row["version_id"]),markdown):
            unresolved &= prior.get((row["path"],row["sha256"]),set())
            if not unresolved:
                continue
        elif row["kind"]=="book":
            plan,_=_repair_book(library,row,unresolved)
            if plan:
                repairs.append(plan)
                unresolved -= {r["target"] for r in plan["repairs"]}
        if unresolved:
            remaining.append({"path":row["path"],"sha256":row["sha256"],
                              "targets":sorted(unresolved)})
    plan={"format":FORMAT,"installation_id":library.installation.id,"archive":str(archive),
          "archives":archives,"retained":kept,"repairs":repairs,
          "acknowledged_legacy_links":remaining}
    plan["digest"]=fingerprint(plan)
    plan["summary"]={"archive_files":len(archives),"archive_bytes":sum(e["size"] for e in archives),
                     "retained_files":len(kept),"repaired_notes":len(repairs),
                     "repaired_links":sum(len(e["repairs"]) for e in repairs),
                     "remaining_legacy_links":sum(len(e["targets"]) for e in remaining)}
    if not apply:
        return plan
    if confirm!=plan["digest"]:
        raise Conflict("cleanup plan changed; inspect a new plan before applying")
    # All copies must exist and verify before removing even one source path.
    # A crash before removal leaves an extra safe copy, not lost data.
    archive.mkdir(mode=0o700,parents=True,exist_ok=True)
    checked_dir(archive)
    if archive.stat().st_uid!=os.getuid() or archive.stat().st_mode&0o077:
        raise Conflict("legacy archive directory must be private (mode 0700)")
    for item in archives:
        source=managed_path(vault,item["path"])
        dest=managed_path(archive,item["path"],create_parents=True)
        expected={"sha256":item["sha256"],"size":item["size"]}
        if os.path.lexists(dest):
            if _hash_file(dest)!=expected:
                raise Conflict("archive copy differs from confirmed plan")
        else:
            _copy_exact(source,dest,expected)
        fsync_dir(dest.parent)
    if archives:
        latest=_files(vault)
        if _references(vault,latest,[e["path"] for e in archives]):
            raise Conflict("a Markdown reference appeared during archive preparation")
        owned={_normalized(p) for p in _owned(library)}
        for item in archives:
            if _normalized(item["path"]) in owned:
                raise Conflict("archive candidate is now registered")
            expected={"sha256":item["sha256"],"size":item["size"]}
            for root in (vault,archive):
                if _hash_file(managed_path(root,item["path"]))!=expected:
                    raise Conflict("archive candidate changed")
        for item in archives:
            source=managed_path(vault,item["path"])
            source.unlink()
            fsync_dir(source.parent)
    receipts=[]
    for repair in repairs:
        rows=_current_notes(library,repair["source_id"])
        if len(rows)!=1 or rows[0]["version_id"]!=repair["base_version"]:
            raise Conflict("book changed since confirmed plan")
        row=rows[0]
        current,packet=_repair_book(library,row,[r["target"] for r in repair["repairs"]])
        if current!=repair:
            raise Conflict("book repair changed since confirmed plan")
        receipt=library.save(actor,IntakeRequest("legacy-link-repair-"+fingerprint(repair),
                    collection,AdmissionPolicy.AUTO_SAVE,packet))
        if receipt.document_id!=repair["source_id"] or receipt.markdown_path!=repair["path"]:
            raise IntegrityError("book repair changed source identity or path")
        library._verify_version(receipt.version_id)
        library._verify_version(repair["base_version"])
        receipts.append(asdict(receipt))
    # Bind remaining acknowledged defects to exact current Markdown bytes.
    # A newly broken link or edited note is not covered by this acknowledgement.
    available=LinkInventory({p for p in _files(vault) if p.startswith(("reference/",".docsrc/assets/reference/"))})
    allowed={e["path"]:set(e["targets"]) for e in remaining}
    ack={}
    for row in _current_notes(library):
        if row["path"] not in allowed:
            continue
        raw=verify(managed_path(vault,row["path"]),row["sha256"],row["size"])
        targets={t for c,t in audit_links(raw.decode("utf-8"),row["path"],available)
                 if c=="unresolved_local_link"} & allowed[row["path"]]
        if targets:
            ack[(row["path"],row["sha256"])]=targets
    _write_acknowledgements(library,ack)
    result={**plan,"applied":True,"receipts":receipts,"acknowledged_links":sum(map(len,ack.values()))}
    # Archive manifest is independent of the live state and survives a move.
    report_path=archive/("cleanup-"+plan["digest"]+".json")
    if not os.path.lexists(report_path):
        write_new(report_path,_json(result))
    return result
