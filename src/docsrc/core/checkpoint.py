"""Offline, verified Git-friendly registry checkpoints.

The active SQLite database remains private and outside the vault. A checkpoint
contains a standalone, credential-stripped SQLite backup and a JSON manifest of
the complete collection trees and managed assets. Git supplies version history;
this command does not commit, synchronize, or replace the live database.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import tempfile
from typing import BinaryIO

from . import corpus_audit
from .author_views import inventory as view_inventory
from .collection_transfer import _check_registry, _owned_files
from .collections import list_collections, storage_keys, validate_collection_id
from .commands import Conflict, CoreError, IntegrityError
from .deletion import _blockers
from .filesystem import checked_dir, fsync_dir, managed_path, read_regular, write_new
from .installation import Installation, marker_bytes, normalized_root, ensure_separate, require_migration_ready
from .library import Library
from .schema import SCHEMA_VERSION

FORMAT = "DocsrcRegistryCheckpoint/v1"
PREFIX = ".docsrc/checkpoints"
REGISTRY = "registry.sqlite3"
MANIFEST = "manifest.json"
MAX_MANIFEST = 256 * 1024**2
HEX = re.compile(r"[0-9a-f]{64}")
ID = re.compile(r"[0-9a-f]{32}")


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("ascii")


def _digest(value) -> str:
    return hashlib.sha256(_json(value)).hexdigest()


def _hash_file(path: Path, *, copy_to: BinaryIO | None = None) -> dict:
    """Stream bytes; reject nonregular files and observed concurrent edits."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise IntegrityError("checkpoint requires a regular file: " + repr(str(path)))
        count = 0
        h = hashlib.sha256()
        while block := stream.read(corpus_audit.BLOCK):
            count += len(block)
            h.update(block)
            if count > before.st_size:
                raise IntegrityError("file grew during checkpoint")
            if copy_to is not None:
                copy_to.write(block)
        corpus_audit._same(before, os.fstat(stream.fileno()), str(path))
        corpus_audit._same(before, path.lstat(), str(path))
        if count != before.st_size:
            raise IntegrityError("file size changed during checkpoint")
    return {"sha256": h.hexdigest(), "size": count}


def _copy_exact(source: Path, destination: Path, expected: dict) -> None:
    if _hash_file(source) != expected:
        raise IntegrityError("checkpoint file differs from manifest: " + repr(str(source)))
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream, destination.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        shutil.copyfileobj(stream, out, corpus_audit.BLOCK)
        out.flush()
        os.fsync(out.fileno())
    if _hash_file(destination) != expected or _hash_file(source) != expected:
        raise IntegrityError("checkpoint file changed during copy: " + repr(str(source)))


def _tree(root: Path, relative: str) -> dict:
    # Reuse the full-corpus scanner. Git cannot preserve empty directories or
    # POSIX permission bits, so this portable checkpoint binds every file,
    # its exact path and bytes, and every symlink's exact target instead.
    base = managed_path(root, relative + "/probe").parent
    entries = {}
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        corpus_audit._walk(fd, ".", entries)
        corpus_audit._same(before, base.lstat(), relative)
    finally:
        os.close(fd)
    return {relative + "/" + path: {k:v for k,v in entry.items() if k != "mode"}
            for path,entry in entries.items() if entry["kind"] != "directory"}


def _collections(db: sqlite3.Connection) -> list[str]:
    values = list_collections(db)
    if not values:
        raise IntegrityError("registry has no collections")
    return [validate_collection_id(v) for v in values]


def _corpus(vault: Path, keys: dict[str, str]) -> dict:
    entries = {}
    for name in keys.values():
        # A fresh collection may have no files after a Git checkout.
        if os.path.lexists(vault / name):
            entries.update(_tree(vault, name))
        prefix = ".docsrc/assets/" + name
        if os.path.lexists(vault / prefix):
            entries.update(_tree(vault, prefix))
    return entries


def _owned(db: sqlite3.Connection, collections: list[str],
           roots: dict[str, Path] | None = None) -> tuple[list[dict], list[dict], list[str]]:
    library, private, stage_dirs = [], [], []
    for name in collections:
        files, dirs = _owned_files(db, name, roots)
        library.extend(e for e in files if e["root"] == "library")
        private.extend(e for e in files if e["root"] == "state")
        stage_dirs.extend(dirs)
    return (sorted(library, key=lambda e:e["path"]), sorted(private, key=lambda e:e["path"]),
            sorted(stage_dirs))


def _assert_owned(entries: dict, files: list[dict]) -> None:
    for file in files:
        expected = {"kind":"file", "bytes":file["size"], "sha256":file["sha256"]}
        if entries.get(file["path"]) != expected:
            raise IntegrityError("managed file missing or changed: " + repr(file["path"]))


def _assert_views(entries: dict, views: dict, keys: dict[str, str]) -> None:
    from .author_views import author_view_root
    from .topic_views import is_topic_page
    for name,value in views.items():
        if name not in keys:
            raise IntegrityError("unknown author view collection")
        key = keys[name]
        if (not isinstance(value,dict) or set(value)!={"complete","files"} or
                value["complete"] is not True or not isinstance(value["files"],list)):
            raise IntegrityError("refresh incomplete author views before checkpointing")
        seen=set()
        for item in value["files"]:
            p=PurePosixPath(item["path"])
            if (p.is_absolute() or p.as_posix()!=item["path"] or ".." in p.parts
                    or (author_view_root(key,p) is None and not is_topic_page(key,item["path"]))
                    or p.suffix!=".md" or item["path"] in seen):
                raise IntegrityError("invalid author view checkpoint path")
            seen.add(item["path"])
            if entries.get(item["path"])!={"kind":"file","sha256":item["sha256"],"bytes":item["size"]}:
                raise IntegrityError("generated author view missing or changed: "+repr(item["path"]))


def _private_settings(collections: list[str]) -> dict:
    """Only these private collection files may accompany staging bytes."""
    from .staging import overflow_policy, overflow_policy_path
    from .author_aliases import load_rules, rule_path, LIMIT as AUTHOR_RULE_LIMIT
    paths={}
    for collection in collections:
        paths[overflow_policy_path(Path("."),collection).name]=(collection,overflow_policy,1024)
        paths[rule_path(Path("."),collection).name]=(collection,load_rules,AUTHOR_RULE_LIMIT)
    return paths


def _validate_private_manifest(files: list[dict], registered: list[dict], collections: list[str]) -> None:
    settings=_private_settings(collections)
    payloads=[]
    seen=set()
    for file in files:
        if (not isinstance(file,dict) or set(file)!={"root","path","sha256","size"}
                or file["root"]!="state" or not isinstance(file["path"],str)
                or file["path"] in seen or not isinstance(file["sha256"],str) or not HEX.fullmatch(file["sha256"])
                or type(file["size"]) is not int or file["size"]<0):
            raise IntegrityError("invalid checkpoint private-file manifest")
        seen.add(file["path"])
        if file["path"] in settings:
            if not 0<file["size"]<=settings[file["path"]][2]:
                raise IntegrityError("invalid private collection setting size")
        else:
            payloads.append(file)
    if payloads!=registered or files!=sorted(files,key=lambda f:f["path"]):
        raise IntegrityError("checkpoint private-payload manifest differs from database")


def _private_files(root: Path, files: list[dict], dirs: list[str], collections: list[str]) -> None:
    expected={d:set() for d in dirs}
    settings=_private_settings(collections)
    for file in files:
        path=PurePosixPath(file["path"])
        if file["path"] in settings:
            collection,load,_=settings[file["path"]]
            load(root,collection)
        elif path.parent.as_posix() in expected:
            expected[path.parent.as_posix()].add(path.name)
        else:
            raise IntegrityError("private payload outside registered staging directory")
        if _hash_file(managed_path(root,file["path"]))!={"sha256":file["sha256"],"size":file["size"]}:
            raise IntegrityError("private file missing or changed: "+repr(file["path"]))
    for directory,names in expected.items():
        path=managed_path(root,directory+"/probe").parent
        checked_dir(path)
        if set(os.listdir(path))!=names:
            raise IntegrityError("private staged payload has unregistered files: "+repr(directory))


def _quiescent(library: Library, collections: list[str]) -> None:
    if library.db.in_transaction:
        raise Conflict("checkpoint requires a settled registry transaction")
    issues=[]
    for name in collections:
        issues.extend(name+": "+s for s in _blockers(library,name))
    for sql,message in (
        ("SELECT 1 FROM save_intents", "unfinished save intent"),
        ("SELECT 1 FROM replacement_cleanup", "unfinished replacement cleanup"),
        ("SELECT 1 FROM review_requests WHERE status='pending'", "unfinished review"),
        ("SELECT 1 FROM admission_runs WHERE state='running'", "settle running admission batches before checkpoint"),
        ("SELECT 1 FROM semantic_jobs WHERE state='running'", "settle running semantic batches before checkpoint"),
        ("SELECT 1 FROM semantic_schedules WHERE active_job_id IS NOT NULL", "settle automatic semantic publication before checkpoint"),
        ("SELECT 1 FROM documents WHERE visibility='deleting'", "unfinished source deletion"),
        ("SELECT 1 FROM collection_transfers", "collection transfer state cannot be cloned into a checkpoint"),
        ("SELECT 1 FROM connector_batches", "unfinished connector batch"),
        ("SELECT 1 FROM connector_runtime WHERE lease_until IS NOT NULL", "unfinished connector lease"),
        ("SELECT 1 FROM consumer_deliveries WHERE state='leased'", "finish or release outstanding consumer leases"),
    ):
        if library.db.execute(sql).fetchone():
            issues.append(message)
    if issues:
        raise Conflict("settle operations before checkpoint: "+"; ".join(sorted(set(issues))))
    require_migration_ready(library.installation)


def _sqlite_copy(db: sqlite3.Connection, path: Path) -> None:
    # SQLite's online backup API includes committed WAL contents. Never copy
    # registry.sqlite3 directly or checkpoint/truncate the live WAL ourselves.
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as target:
        db.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
        target.execute("PRAGMA foreign_keys=ON")
        target.execute("PRAGMA secure_delete=ON")
        with target:
            target.execute("DELETE FROM service_credentials")
            target.execute("DELETE FROM consumer_credentials")
        # Rebuild pages so deleted credential hashes are not retained in the
        # published backup's free pages. No live DB credentials are changed.
        # VACUUM can renumber implicit rowids; FTS5 rows are associated with
        # the catalog's rowid, so retain the source-ID join before vacuum.
        target.execute("""CREATE TEMP TABLE checkpoint_keywords AS
            SELECT c.document_id,k.title,k.authors,k.tags,k.body
            FROM library_catalog c JOIN library_keywords k ON k.rowid=c.rowid""")
        if (target.execute("SELECT count(*) FROM checkpoint_keywords").fetchone()[0]
                !=target.execute("SELECT count(*) FROM library_catalog").fetchone()[0]
                or target.execute("SELECT count(*) FROM checkpoint_keywords").fetchone()[0]
                !=target.execute("SELECT count(*) FROM library_keywords").fetchone()[0]):
            raise IntegrityError("catalog keyword projection is incomplete; reconcile before checkpointing")
        target.execute("VACUUM")
        with target:
            target.execute("DELETE FROM library_keywords")
            target.execute("""INSERT INTO library_keywords(rowid,title,authors,tags,body)
                SELECT c.rowid,k.title,k.authors,k.tags,k.body
                FROM library_catalog c JOIN checkpoint_keywords k ON k.document_id=c.document_id""")
            # Semantic summaries are authoritative in semantic_classifications.
            # Rebuild their disposable FTS projection after rowid renumbering.
            target.execute("DELETE FROM semantic_summary_keywords")
            target.execute("""INSERT INTO semantic_summary_keywords(rowid,summary,collection,document_id,version_id)
                SELECT sc.rowid,sc.summary,sc.collection,sc.document_id,sc.version_id FROM semantic_classifications sc
                JOIN documents d ON (d.collection,d.id,d.current_version_id)=(sc.collection,sc.document_id,sc.version_id)""")
        target.execute("DROP TABLE checkpoint_keywords")
        _check_registry(target)
    for suffix in ("-wal","-shm","-journal"):
        if os.path.lexists(Path(str(path)+suffix)):
            raise IntegrityError("checkpoint database has unexpected SQLite sidecars")
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def _read_manifest(path: Path) -> dict:
    value=json.loads(read_regular(path,MAX_MANIFEST))
    fields={"format","schema_version","installation_id","created_at","collections","registry",
            "corpus","private_files","stage_directories","author_views","legacy_adopted","digest"}
    if (not isinstance(value,dict) or not fields<=set(value) or set(value)-fields-{"legacy_link_acknowledgements"} or value["format"]!=FORMAT
            or value["schema_version"]!=SCHEMA_VERSION
            or not isinstance(value["installation_id"],str) or not ID.fullmatch(value["installation_id"])
            or type(value["legacy_adopted"]) is not bool
            or not isinstance(value["corpus"],dict) or not isinstance(value["author_views"],dict)
            or not isinstance(value["private_files"],list) or not isinstance(value["stage_directories"],list)
            or not isinstance(value["collections"],list) or not isinstance(value["created_at"],str)
            or value["digest"]!=_digest({k:v for k,v in value.items() if k!="digest"})):
        raise IntegrityError("invalid or altered registry checkpoint manifest")
    if (not value["collections"] or sorted(set(value["collections"]))!=value["collections"]
            or any(validate_collection_id(c)!=c for c in value["collections"])
            or set(value["author_views"])-set(value["collections"])):
        raise IntegrityError("invalid checkpoint collection scope")
    r=value["registry"]
    if (not isinstance(r,dict) or set(r)!={"sha256","size"}
            or not isinstance(r["sha256"],str) or not HEX.fullmatch(r["sha256"])
            or type(r["size"]) is not int or r["size"]<=0):
        raise IntegrityError("invalid checkpoint database hash")
    return value


def _directory(vault: Path, *, create=False) -> Path:
    folder=managed_path(vault,PREFIX+"/probe",create_parents=create).parent
    checked_dir(folder)
    return folder


def _checkpoint_folder(vault: Path, checkpoint_dir: Path|None, *, create=False) -> Path:
    if checkpoint_dir is None:
        return _directory(vault,create=create)
    root=normalized_root(checkpoint_dir)
    ensure_separate(root,vault)
    checked_dir(root,create=create)
    info=root.stat()
    if info.st_uid!=os.getuid() or info.st_mode & 0o077:
        raise Conflict("private checkpoint directory must be owned by the current user and mode 0700")
    return root


def _registry_check(path: Path, value: dict):
    # Never open the vault snapshot as a writable SQLite database. The hash
    # must match the manifest and immutable mode ignores host SQLite sidecars.
    for suffix in ("-wal","-shm","-journal"):
        if os.path.lexists(Path(str(path)+suffix)):
            raise IntegrityError("checkpoint database must not have SQLite sidecars")
    if _hash_file(path)!=value["registry"]:
        raise IntegrityError("checkpoint database hash mismatch; restore the matching manifest from Git")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        _check_registry(db)
        row=db.execute("SELECT id,bound FROM installation WHERE singleton=1").fetchone()
        if (not row or row["id"]!=value["installation_id"] or row["bound"]!=1
                or _collections(db)!=value["collections"]):
            raise IntegrityError("checkpoint database binding differs from manifest")
        if any(db.execute("SELECT 1 FROM "+t).fetchone() for t in
               ("service_credentials","consumer_credentials","collection_transfers")):
            raise IntegrityError("checkpoint database contains credentials or active transfer state")
        if db.execute("SELECT 1 FROM connector_batches").fetchone():
            raise IntegrityError("checkpoint cannot restore unfinished connector batch inputs")
        owned,private,dirs=_owned(db,value["collections"])
        _validate_private_manifest(value["private_files"],private,value["collections"])
        if dirs!=value["stage_directories"]:
            raise IntegrityError("checkpoint staging directories differ from database")
        _assert_owned(value["corpus"],owned)
        keys = storage_keys(db)
        _assert_views(value["corpus"],value["author_views"],keys)
        acknowledgements=value.get("legacy_link_acknowledgements",[])
        if not isinstance(acknowledgements,list):
            raise IntegrityError("invalid checkpoint legacy link acknowledgements")
        seen=set()
        for entry in acknowledgements:
            if (not isinstance(entry,dict) or set(entry)!={"path","sha256","targets"}
                    or not isinstance(entry["path"],str) or entry["path"] in seen
                    or not isinstance(entry["sha256"],str) or not HEX.fullmatch(entry["sha256"])
                    or not isinstance(entry["targets"],list) or not entry["targets"]
                    or any(not isinstance(t,str) or not t for t in entry["targets"])):
                raise IntegrityError("invalid checkpoint legacy link acknowledgement")
            if not db.execute("""SELECT 1 FROM documents s JOIN artifacts a ON a.version_id=s.current_version_id
                LEFT JOIN semantic_note_projections p ON (p.collection,p.document_id,p.version_id)=(s.collection,s.id,s.current_version_id)
                WHERE s.collection='reference' AND s.visibility='active' AND a.role='markdown'
                AND coalesce(p.path,a.path)=? AND a.sha256=?""",(entry["path"],entry["sha256"])).fetchone():
                raise IntegrityError("legacy acknowledgement is not bound to current registered note")
            seen.add(entry["path"])
        missing=db.execute("""SELECT count(*) FROM documents s
            LEFT JOIN library_catalog c ON c.document_id=s.id AND c.version_id=s.current_version_id
            WHERE s.visibility='active' AND c.document_id IS NULL""").fetchone()[0]
        if missing:
            raise IntegrityError("checkpoint has missing catalog projections")
        counts={"documents":db.execute("SELECT count(*) FROM documents").fetchone()[0],
                "versions":db.execute("SELECT count(*) FROM versions").fetchone()[0]}
    if _hash_file(path)!=value["registry"]:
        raise IntegrityError("checkpoint database changed during verification")
    return counts, keys


def _report(folder: Path,value: dict,counts: dict,*,private_verified: bool) -> dict:
    return {"ok":True,"digest":value["digest"],"installation_id":value["installation_id"],
            "registry":str(folder/REGISTRY),"manifest":str(folder/MANIFEST),
            "collections":value["collections"],"corpus_files":len(value["corpus"]),**counts,
            "private_payload_files":len(value["private_files"]),
            "private_payload_directories":len(value["stage_directories"]),
            "private_payloads_verified":private_verified,
            "credentials_included":False,
            "restore_ready":private_verified or not (value["stage_directories"] or value["private_files"])}


def create(library: Library, *, checkpoint_dir: Path|None=None) -> dict:
    """Caller holds the installation writer authority; no recovery side effects."""
    installation=library.installation
    installation.verify_binding()
    collections=_collections(library.db)
    _quiescent(library,collections)
    _check_registry(library.db)
    vault=installation.library
    # Once operational delivery state exists, a Git-friendly vault registry
    # would leak its metadata even though the payload blobs stay private.
    if checkpoint_dir is None and library.db.execute("SELECT 1 FROM delivery_ext_transients LIMIT 1").fetchone():
        raise Conflict("transient delivery state requires backup --checkpoint-dir PRIVATE_DIRECTORY outside the vault")
    if checkpoint_dir is None and library.db.execute("SELECT 1 FROM stage_rejected_examples LIMIT 1").fetchone():
        raise Conflict("private rejected examples require backup --checkpoint-dir PRIVATE_DIRECTORY outside the vault")
    if checkpoint_dir is not None:
        root=normalized_root(checkpoint_dir)
        if root==installation.state or root in installation.state.parents:
            raise Conflict("checkpoint directory would overlap the live registry")
        ensure_separate(root,vault)
    # The DB and complete corpus inventory are bound under the same writer
    # authority; two scans detect edits by Obsidian/sync outside that authority.
    keys=storage_keys(library.db)
    before=_corpus(vault,keys)
    owned,private,dirs=_owned(library.db,collections,{"state":installation.state,"library":vault})
    _assert_owned(before,owned)
    _private_files(installation.state,private,dirs,collections)
    views={}
    for name in collections:
        value=view_inventory(library,name)
        if value is not None:
            views[name]=value
    _assert_views(before,views,keys)
    with tempfile.TemporaryDirectory(prefix="registry-checkpoint-",dir=installation.state) as private_tmp:
        temp=Path(private_tmp)
        dbpath=temp/REGISTRY
        _sqlite_copy(library.db,dbpath)
        value={"format":FORMAT,"schema_version":SCHEMA_VERSION,"installation_id":installation.id,
               "created_at":datetime.now(timezone.utc).isoformat(),"collections":collections,
               "registry":_hash_file(dbpath),"corpus":before,"private_files":private,
               "stage_directories":dirs,"author_views":views,
               "legacy_adopted":os.path.lexists(installation.state/"legacy-adoption-reference.json")}
        from .legacy_cleanup import acknowledgements
        active={(r["path"],r["sha256"]) for r in library.db.execute("""SELECT coalesce(p.path,a.path) AS path,a.sha256
            FROM documents s JOIN artifacts a ON a.version_id=s.current_version_id
            LEFT JOIN semantic_note_projections p ON (p.collection,p.document_id,p.version_id)=(s.collection,s.id,s.current_version_id)
            WHERE s.collection='reference' AND s.visibility='active' AND a.role='markdown'""")}
        acks=[{"path":path,"sha256":digest,"targets":sorted(targets)}
              for (path,digest),targets in sorted(acknowledgements(library).items())
              if (path,digest) in active and targets]
        if acks:
            value["legacy_link_acknowledgements"]=acks
        value["digest"]=_digest(value)
        counts,_=_registry_check(dbpath,value)
        if _corpus(vault,keys)!=before:
            raise Conflict("corpus changed during checkpoint; stop Obsidian and sync, then retry")
        _private_files(installation.state,private,dirs,collections)
        folder=_checkpoint_folder(vault,checkpoint_dir,create=True)
        existing=[os.path.lexists(folder/name) for name in (REGISTRY,MANIFEST)]
        for suffix in ("-wal","-shm","-journal"):
            if os.path.lexists(folder/(REGISTRY+suffix)):
                raise Conflict("checkpoint SQLite sidecar exists; close readers and inspect it before retrying")
        if any(existing):
            if not all(existing):
                raise Conflict("incomplete existing checkpoint; move it aside before retrying")
            prior=_read_manifest(folder/MANIFEST)
            if prior["installation_id"]!=installation.id or _hash_file(folder/REGISTRY)!=prior["registry"]:
                raise Conflict("existing checkpoint is inconsistent or belongs to another installation; preserve it separately")
        # Prepare both flushed files before replacing either one. Manifest
        # published last is the commit record. A crash between replacements
        # is detected by its exact DB hash; Git retains prior committed pairs.
        with tempfile.TemporaryDirectory(prefix=".checkpoint-",dir=folder) as publish:
            stage=Path(publish)
            _copy_exact(dbpath,stage/REGISTRY,value["registry"])
            data=json.dumps(value,ensure_ascii=True,sort_keys=True,indent=2).encode()+b"\n"
            if len(data)>MAX_MANIFEST:
                raise CoreError("checkpoint manifest exceeds size limit")
            write_new(stage/MANIFEST,data)
            fsync_dir(stage)
            os.replace(stage/REGISTRY,folder/REGISTRY)
            fsync_dir(folder)
            os.replace(stage/MANIFEST,folder/MANIFEST)
            fsync_dir(folder)
        # Validate the actual published pair, not just the temporary files.
        if _read_manifest(folder/MANIFEST)!=value:
            raise IntegrityError("published checkpoint manifest changed")
        if _hash_file(folder/REGISTRY)!=value["registry"]:
            raise IntegrityError("published checkpoint database changed")
    return _report(folder,value,counts,private_verified=True)


def verify_checkpoint(vault: Path, *, private_state: Path|None=None, checkpoint_dir: Path|None=None) -> tuple[dict,dict]:
    """Read only, independent of the live installation or original vault path."""
    vault=normalized_root(vault)
    folder=_checkpoint_folder(vault,checkpoint_dir)
    value=_read_manifest(folder/MANIFEST)
    if read_regular(managed_path(vault,".docsrc/installation.json"),4096)!=marker_bytes(value["installation_id"]):
        raise IntegrityError("vault installation marker differs from checkpoint")
    counts,keys=_registry_check(folder/REGISTRY,value)
    actual=_corpus(vault,keys)
    expected=value["corpus"]
    missing=sorted(expected.keys()-actual.keys())
    added=sorted(actual.keys()-expected.keys())
    changed=sorted(p for p in expected.keys()&actual.keys() if expected[p]!=actual[p])
    private_verified=not (value["stage_directories"] or value["private_files"])
    if private_state is not None:
        root=normalized_root(private_state)
        ensure_separate(root,vault)
        _private_files(root,value["private_files"],value["stage_directories"],value["collections"])
        private_verified=True
    # A concurrent checkpoint must not be confused with the inspected pair.
    if _read_manifest(folder/MANIFEST)!=value or _hash_file(folder/REGISTRY)!=value["registry"]:
        raise IntegrityError("checkpoint changed during verification")
    report=_report(folder,value,counts,private_verified=private_verified)
    report.update(ok=not (missing or added or changed),missing=missing,added=added,modified=changed,
                  counts={"missing":len(missing),"added":len(added),"modified":len(changed)})
    report["restore_ready"]=report["ok"] and report["restore_ready"]
    return report,value


def restore(vault: Path,state: Path,*,confirm: str,private_state: Path|None=None,checkpoint_dir: Path|None=None) -> dict:
    """Restore to a NEW private state directory; never overwrite a live registry."""
    vault=normalized_root(vault)
    state=normalized_root(state)
    ensure_separate(state,vault)
    if os.path.lexists(state):
        raise Conflict("restore requires a new, nonexistent private installation directory")
    if private_state is not None:
        previous=normalized_root(private_state)
        ensure_separate(previous,state)
    report,value=verify_checkpoint(vault,private_state=private_state,checkpoint_dir=checkpoint_dir)
    if not report["restore_ready"]:
        raise Conflict("checkpoint or required private files are incomplete; verify before restore")
    if confirm!=value["digest"]:
        raise Conflict("restore confirmation does not match verified checkpoint digest")
    state.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".docsrc-restore-",dir=state.parent) as folder:
        staged=Path(folder)
        for name in ("work","staging"):
            (staged/name).mkdir(mode=0o700)
        for directory in value["stage_directories"]:
            checked_dir(managed_path(staged,directory+"/probe",create_parents=True).parent)
        for file in value["private_files"]:
            _copy_exact(managed_path(normalized_root(private_state),file["path"]),
                        managed_path(staged,file["path"],create_parents=True),
                        {"sha256":file["sha256"],"size":file["size"]})
        _copy_exact(_checkpoint_folder(vault,checkpoint_dir)/REGISTRY,staged/"registry.sqlite3",value["registry"])
        with closing(sqlite3.connect(staged/"registry.sqlite3")) as db:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("UPDATE installation SET library=? WHERE singleton=1",(str(vault),))
                # Restoring a previous checkpoint must not silently restart
                # external side effects. Reissue credentials and resume explicitly.
                db.execute("UPDATE connector_instances SET enabled=0")
                db.execute("""UPDATE semantic_schedules SET enabled=0,due_at=NULL,active_job_id=NULL,
                    revision=revision+1,last_status='paused' WHERE enabled=1""")
                db.execute("UPDATE consumer_subscriptions SET state='paused' WHERE state='active'")
            _check_registry(db)
            keys = storage_keys(db)
        for name,views in value["author_views"].items():
            write_new(staged/("author-views-"+name+".json"),_json(views))
        if value.get("legacy_link_acknowledgements"):
            from .legacy_cleanup import ACK_FILE, ACK_FORMAT
            write_new(staged/ACK_FILE,_json({"format":ACK_FORMAT,"installation_id":value["installation_id"],
                                           "notes":value["legacy_link_acknowledgements"]}))
        if value["legacy_adopted"]:
            write_new(staged/"legacy-adoption-reference.json",
                      _json({"format":"DocsrcRestoredLegacyAdoption/v1","checkpoint_digest":value["digest"]}))
        if read_regular(managed_path(vault,".docsrc/installation.json"),4096)!=marker_bytes(value["installation_id"]):
            raise Conflict("vault binding changed during restore")
        # Recheck the same corpus and pair immediately before publication.
        check,_=verify_checkpoint(vault,private_state=private_state,checkpoint_dir=checkpoint_dir)
        if not check["restore_ready"] or check["digest"]!=confirm:
            raise Conflict("checkpoint or corpus changed during restore")
        fsync_dir(staged)
        # Reserve a new destination. The staged directory is on the same
        # filesystem; publication replaces only our own empty reservation.
        state.mkdir(mode=0o700)
        try:
            os.rename(staged,state)
        except BaseException:
            state.rmdir()
            raise
        fsync_dir(state.parent)
    installation=Installation(value["installation_id"],state,vault)
    installation.verify_binding()
    # Git does not retain empty collection directories. Recreate these
    # harmless infrastructure directories only after the verified restore.
    for name in keys.values():
        checked_dir(vault/name,create=True)
    require_migration_ready(installation)
    return {**report,"restored":True,"state":str(state),"connectors_paused":True,
            "credentials_require_reissue":True}
