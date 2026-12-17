"""One-time, offline, non-destructive migration of the original ingest-source vault.

No legacy runtime dependency, provider calls, writes to the old DB/vault, or
direct INSERTs into the new registry. Import accepted packets through Save.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import tempfile
import unicodedata
from urllib.parse import unquote, urlsplit

from docsrc.acquisition.attribution import parse_frontmatter_text, supplied_metadata, first_meta_string
from docsrc.acquisition.media_native import video_id
from docsrc.acquisition.network import clean_url
from docsrc.acquisition.tweet_identity import (live_status_id, normalize_twitter_author_key,
    validated_screenshot_timestamp, tweet_note_match_timestamp)
from .catalog import date_bounds
from .collections import require_collection_writable
from .commands import Conflict, CoreError, IntegrityError, IntakeRequest, Actor
from .filesystem import artifact_limit, read_regular
from .library import AdoptedPaths, legacy_owned_path, packet_fingerprint
from .representation import LEGACY_FORMAT, LEGACY_ROLE
from . import corpus_audit
from .filesystem import fsync_dir, write_new, verify
from .models import AcquisitionRequest, Artifact, DocumentMetadata, DocumentPacket, DocumentIdentity, Provenance, AdmissionPolicy, fingerprint, sha256
from .retention import require_identity, require_active

FORMAT="DocsrcLegacyMigration/v1"
DIGEST=re.compile(r"[0-9a-f]{64}")
STATUS=re.compile(r"[0-9]{1,25}")
TABLES=("ingest_files","tweets","tweet_sources","tweet_catalog","tweet_note_index",
        "tweet_screenshot_duplicates","author_source_index","note_tags","raw_source_index",
        "tweet_live_captures","tweet_note_fingerprints","tweet_capture_refs","tweet_source_links",
        "tweet_aliases","tweet_evidence","tweet_registry_meta")
NOTE_TABLES=("tweet_catalog","tweet_note_index","tweet_screenshot_duplicates","author_source_index",
             "note_tags","tweet_note_fingerprints","tweet_capture_refs","tweet_source_links","tweet_evidence")
RAW_DIR={"book":"books/raw","document":"documents/raw","tweet_screenshot":"tweets/raw",
         "clipping_image":"clippings/raw","generic_image":"images/raw","audio":"transcripts/raw",
         "video":"transcripts/raw","vtt":"transcripts/raw","subtitles":"transcripts/raw",
         "transcript":"transcripts/raw","tweet":"tweets/raw","clipping":"clippings/raw","image":"images/raw"}
KIND_MAP={"tweet_screenshot":"tweet","clipping_image":"clipping","generic_image":"image",
          "audio":"transcript","video":"transcript","vtt":"transcript","subtitles":"transcript",
          "youtube":"transcript"}
DIRECT={"documents":"document","books":"book","clippings":"clipping","images":"image"}
TREES={"tweets/posts":"tweet","websites":"website",
       **{"transcripts/"+k:"transcript" for k in ("youtube","audio","video","subtitles","spotify")}}
WIKI=re.compile(r"(!?)\[\[([^\]\n|]+)(\|[^\]\n]*)?\]\]")
MD=re.compile(r"(!?\[[^\]\n]*\]\()\s*(?:<([^>\n]+)>|([^\s()\n]+))(\))")


def _under(path: Path, root: Path) -> bool:
    return path==root or root in path.parents


def _relative(value: str) -> PurePosixPath:
    # Legacy plugin filenames can contain interior line breaks, tabs and
    # Unicode (including decomposed macOS names). These are legal POSIX
    # filenames. Do not strip or sanitize source paths; keep traversal,
    # absolute paths, NUL and ambiguous path spellings forbidden.
    if not isinstance(value,str) or "\x00" in value:
        raise ValueError("unsafe legacy relative path: "+repr(value))
    p=PurePosixPath(value)
    if (p.is_absolute() or not p.parts or p.as_posix()!=value or ".." in p.parts
            or "\\" in value):
        raise ValueError("unsafe legacy relative path: "+repr(value))
    return p


def _safe_file(path: Path, roots: tuple[Path,...]) -> Path:
    path=path.expanduser().absolute()
    if not any(_under(path,root) for root in roots) or path.resolve(strict=True)!=path:
        raise ValueError("file outside approved roots or symbolic path: "+str(path))
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("legacy path is not a regular file: "+str(path))
    return path


def _clean(value, max_bytes=512) -> str:
    return " ".join(str(value or "").split()).encode()[:max_bytes].decode("utf-8","ignore")


def _url(value) -> str | None:
    try:
        return clean_url(str(value)) if value else None
    except ValueError:
        return None


def _json(value) -> bytes:
    return json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(",",":"),allow_nan=False).encode()


def _time(value) -> datetime:
    try:
        dt=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        if dt.utcoffset() is not None:
            return dt
    except (ValueError,TypeError):
        pass
    return datetime.now(timezone.utc)


def _db_snapshot(source: Path, target: Path) -> str:
    """Copy a stopped, checkpointed database; SQLite never opens the original.

    A WAL or rollback journal can contain uncommitted/uncopied state. Do not
    silently omit it or checkpoint the source on the user's behalf.
    """
    def quiescent():
        for suffix in ("-wal","-journal"):
            side=Path(str(source)+suffix)
            if os.path.lexists(side) and (side.is_symlink() or side.stat().st_size):
                raise CoreError("stop/checkpoint legacy SQLite first; nonempty WAL/journal present")
    quiescent()
    fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    digest=hashlib.sha256()
    with os.fdopen(fd,"rb") as stream,target.open("xb") as output:
        before=os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("legacy database must be a regular file")
        count=0
        while block:=stream.read(1024*1024):
            output.write(block);digest.update(block);count+=len(block)
        after=os.fstat(stream.fileno())
        sig=lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        if count!=before.st_size or sig(before)!=sig(after) or sig(after)!=sig(source.lstat()):
            raise Conflict("legacy database changed during snapshot")
    quiescent()
    return digest.hexdigest()


@contextmanager
def snapshot(source: Path):
    with tempfile.TemporaryDirectory(prefix="docsrc-legacy-") as folder:
        copy=Path(folder)/"legacy.sqlite"
        digest=_db_snapshot(source,copy)
        db=sqlite3.connect(copy.as_uri()+"?mode=ro",uri=True)
        db.row_factory=sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            if any(r[0]!="ok" for r in db.execute("PRAGMA quick_check")):
                raise CoreError("legacy SQLite integrity check failed")
            names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing=set(TABLES)-names
            if missing:
                raise CoreError("legacy database does not match supplied schema; missing "+", ".join(sorted(missing)))
            rows={name:[dict(r) for r in db.execute("SELECT * FROM "+name)] for name in TABLES}
            for values in rows.values():
                values.sort(key=_json)
            yield digest,rows
        finally:
            db.close()


class MissingLegacyEvidence(Conflict):
    """An exact expected original is genuinely absent, not corrupt."""
    def __init__(self,path: Path,digest: str):
        self.path=str(path)
        self.sha256=digest
        super().__init__("missing legacy evidence: "+repr(self.path)+"; sha256="+digest+
                         "; no exact copy in inventoried vault raw/assets/backups")


class Inventory:
    def __init__(self,vault: Path,rows: dict,external: dict[str,Path],reference_snapshot=None,
                 *,reconcile_stale=False):
        self.vault=vault
        self.reconcile_stale=reconcile_stale
        self.shared_file_representations={}
        self.reference_snapshot=reference_snapshot
        self.actual_paths=defaultdict(list)
        self.evidence_by_hash=defaultdict(list)
        if reference_snapshot is not None:
            for rel,entry in reference_snapshot["entries"].items():
                if entry["kind"]=="file":
                    value="reference/"+rel
                    self.actual_paths[unicodedata.normalize("NFC",value).casefold()].append(value)
                    parts=PurePosixPath(rel).parts
                    # Never search private notes, canonical source Markdown,
                    # configuration or arbitrary historical cache records.
                    # Verified raw/media files and historical backup copies
                    # may supply exact bytes for a stale evidence locator.
                    if (parts[:2]==(".ingest","backups") or
                            parts[0]!=".ingest" and any(x in {"raw","assets","media"} for x in parts[:-1])):
                        self.evidence_by_hash[entry["sha256"]].append(value)
        self.rows=rows
        self.external=external
        self.roots=(vault,*external.values())
        self.aliases={}
        self.invalid_aliases=set()
        self.issues=[]
        self.groups=defaultdict(lambda:defaultdict(list))
        self.kinds={}
        self.raw_by_hash=defaultdict(list)
        self.ledger_by_hash=defaultdict(list)
        self.tweets_by_fp={r["fingerprint"]:r for r in rows["tweets"]}
        self.sources_by_fp=defaultdict(list)
        self.captures_by_status=defaultdict(list)
        for row in rows["raw_source_index"]:
            self.raw_by_hash[row["sha256"]].append(row)
        for row in rows["ingest_files"]:
            self.ledger_by_hash[row["sha256"]].append(row)
        for row in rows["tweet_sources"]:
            self.sources_by_fp[row["fingerprint"]].append(row)
        for row in rows["tweet_live_captures"]:
            self.captures_by_status[row["status_id"]].append(row)
        # Build aliases first, validating each edge independently so a bad
        # registry row never aborts the rest of a large corpus inventory.
        for row in rows["tweet_aliases"]:
            alias=row["alias_path"]
            try:
                alias=self.note_relative(alias)
                target=self.note_relative(row["canonical_path"])
                if alias in self.aliases and self.aliases[alias]!=target:
                    raise Conflict("multiple legacy alias targets")
                self.aliases[alias]=target
            except (CoreError,ValueError,OSError,TypeError) as exc:
                if isinstance(alias,str):
                    self.invalid_aliases.add(alias)
                self.issue("tweet_aliases",row["alias_path"],exc)
        for table in NOTE_TABLES:
            for row in rows[table]:
                self.associate(table,row,"note_path")
        for row in rows["tweet_aliases"]:
            # Do not admit a malformed edge as evidence for a valid target.
            try:
                alias=self.note_relative(row["alias_path"])
                if alias in self.aliases and alias not in self.invalid_aliases:
                    self.associate("tweet_aliases",row,"canonical_path")
            except (CoreError,ValueError,OSError,TypeError):
                pass  # Already reported during edge validation.
        for row in rows["ingest_files"]:
            if row.get("output_path"):
                self.associate("ingest_files",row,"output_path")
        self.scan()
        for path in self.groups:
            self.kinds.setdefault(path,self.kind(path,self.groups[path]))

    def issue(self,table,value,exc):
        item={"table":table,"note":value,"reason":str(exc)}
        if item not in self.issues:
            self.issues.append(item)

    def note_relative(self,value: str,*,catalog=False) -> str:
        p=_relative(value)
        if not value.startswith("reference/"):
            raise ValueError("legacy note outside reference: "+repr(value))
        if catalog:
            # Original refresh_tweet_catalog stores r["rel"], obtained
            # with Path.with_suffix(""). Append, never replace, the .md
            # suffix: stems often contain dots. Accept full legacy paths
            # too, but never guess when both candidate notes exist.
            if not value.startswith("reference/tweets/posts/"):
                raise ValueError("legacy tweet catalog path outside posts: "+repr(value))
            extended=value+".md"
            if p.suffix.lower()!=".md":
                value=extended
            else:
                exact=os.path.lexists(self.vault/value)
                appended=os.path.lexists(self.vault/extended)
                if exact and appended:
                    raise Conflict("ambiguous legacy tweet catalog path: "+repr(value))
                if appended:
                    value=extended
        if PurePosixPath(value).suffix.lower()!=".md":
            raise ValueError("legacy indexed note is not Markdown: "+repr(value))
        return self.actual_reference_path(value)

    def actual_reference_path(self,value: str) -> str:
        if self.reference_snapshot is None or not value.startswith("reference/"):
            return value
        exact=self.reference_snapshot["entries"].get(value[len("reference/"):])
        if exact is not None and exact["kind"]=="file":
            return value
        candidates=self.actual_paths.get(unicodedata.normalize("NFC",value).casefold(),[])
        if len(candidates)>1:
            raise Conflict("ambiguous case/Unicode legacy locator: "+repr(value))
        return candidates[0] if candidates else value

    def canonical(self,value: str,*,catalog=False) -> str:
        value=self.note_relative(value,catalog=catalog)
        seen=set()
        while True:
            if value in self.invalid_aliases:
                raise Conflict("invalid legacy tweet alias: "+repr(value))
            if value not in self.aliases:
                return value
            if value in seen:
                raise Conflict("cycle in legacy tweet_aliases: "+repr(value))
            seen.add(value)
            value=self.aliases[value]

    def associate(self,table,row,key):
        try:
            self.groups[self.canonical(row[key],catalog=table=="tweet_catalog")][table].append(row)
        except (CoreError,ValueError,OSError,TypeError,KeyError) as exc:
            self.issue(table,row.get(key),exc)

    def scan(self):
        def add(path,kind):
            rel=path.relative_to(self.vault).as_posix()
            try:
                self.kinds[self.canonical(rel)]=kind
            except (CoreError,ValueError,OSError,TypeError) as exc:
                self.issue("filesystem",rel,exc)
        def base_for(folder):
            base=self.vault/"reference"/folder
            if not os.path.lexists(base):
                return None
            if base.resolve(strict=True)!=base or not base.is_dir():
                raise ValueError("legacy source directory is not a real directory: "+repr(str(base)))
            return base
        def walk_error(exc):
            self.issue("filesystem",str(exc.filename),exc)
        for folder,kind in DIRECT.items():
            try:
                base=base_for(folder)
                if base is not None:
                    # iterdir raises permission errors rather than silently
                    # suppressing them (as glob may do on newer Python).
                    for path in sorted(base.iterdir()):
                        if path.suffix.lower()==".md":
                            add(path,kind)
            except (OSError,ValueError) as exc:
                self.issue("filesystem","reference/"+folder,exc)
        for folder,kind in TREES.items():
            try:
                base=base_for(folder)
                if base is None:
                    continue
                for directory,dirs,files in os.walk(base,followlinks=False,onerror=walk_error):
                    parent=Path(directory)
                    dirs[:]=sorted(d for d in dirs if not d.startswith(".") and d not in {"raw","assets","chapters"}
                                   and not (parent/d).is_symlink())
                    for name in sorted(files):
                        if name.startswith(".") or not name.lower().endswith(".md"):
                            continue
                        add(parent/name,kind)
            except (OSError,ValueError) as exc:
                self.issue("filesystem","reference/"+folder,exc)

    def kind(self,path,group):
        if any(group.get(t) for t in ("tweet_note_index","tweet_catalog","tweet_aliases","tweet_evidence",
                                      "tweet_note_fingerprints","tweet_source_links")):
            return "tweet"
        kinds={KIND_MAP.get(r["kind"],r["kind"]) for r in group.get("ingest_files",[])}
        if len(kinds)==1:
            return next(iter(kinds))
        for row in group.get("author_source_index",[]):
            if row.get("source_kind") in {"website","document","book","clipping","image","transcript"}:
                return row["source_kind"]
        for folder,kind in {**DIRECT,**TREES}.items():
            if path.startswith("reference/"+folder+"/"):
                return kind
        return "document"

    def evidence_file(self,path,expected=None,recovered=None):
        path=path.expanduser().absolute()
        if ".." in path.parts or not any(_under(path,root) for root in self.roots):
            raise ValueError("evidence path outside approved roots: "+repr(str(path)))
        original=path
        if _under(path,self.vault/"reference"):
            path=self.vault/self.actual_reference_path(path.relative_to(self.vault).as_posix())
        try:
            return _safe_file(path,self.roots)
        except FileNotFoundError as exc:
            # A missing file is different from a hash mismatch or unsafe
            # symbolic path. Never mask either with an alternative copy.
            if not self.reference_snapshot or not isinstance(expected,str) or not DIGEST.fullmatch(expected):
                raise
            for parent in (path,*path.parents):
                if parent.is_symlink():
                    raise ValueError("symbolic evidence locator: "+repr(str(original))) from exc
            candidates=self.evidence_by_hash.get(expected,[])
            # Prefer existing active raw/asset paths over historical backups.
            # Every candidate has the same SHA-256; verify its bytes again.
            choices=sorted(set(candidates),key=lambda x: (x.startswith("reference/.ingest/"),
                       Path(x).suffix.casefold()!=original.suffix.casefold(),x))
            if not choices:
                raise MissingLegacyEvidence(original,expected) from exc
            result=_safe_file(self.vault/choices[0],self.roots)
            if sha256(read_regular(result,artifact_limit()))!=expected:
                raise Conflict("recovered evidence changed after inventory: "+str(result))
            if recovered is not None:
                item={"recorded_path":str(original),"resolved_path":str(result),"sha256":expected}
                if item not in recovered:
                    recovered.append(item)
            return result

    def read_evidence(self,path):
        # iCloud hydration can change inode timestamps during the first
        # access to an external original. Retry bounded, stable reads, never
        # accept a partial read or waive a later exact-hash check.
        external=not _under(path,self.vault)
        for attempt in range(3 if external else 1):
            try:
                return read_regular(_safe_file(path,self.roots),artifact_limit())
            except IntegrityError as exc:
                if not external or attempt==2:
                    raise IntegrityError("cannot stably read legacy evidence "+repr(str(path))+": "+str(exc)) from exc

    def missing_note(self,rel):
        # Only a known source path absent both in the approved inventory and
        # on disk is a stale note. Unsafe paths, symlinks and unreadable files
        # are not deletions.
        if not self.reconcile_stale or not legacy_owned_path("reference",rel):
            return False
        if rel[len("reference/"):] in self.reference_snapshot["entries"]:
            return False
        path=self.vault/_relative(rel)
        return not os.path.lexists(path) and not any(p.is_symlink() for p in (path,*path.parents))

    def logical_raw(self,kind,name,rel,expected=None,recovered=None):
        if name=="vault":
            sub=RAW_DIR.get({"books":"book","documents":"document"}.get(kind,kind))
            if not sub:
                raise ValueError("unknown legacy raw category: "+str(kind))
            base=self.vault/"reference"/sub
        else:
            base=self.external.get(name)
            if base is None:
                raise ValueError("configure external raw root: "+str(name))
        return self.evidence_file(base/_relative(rel),expected,recovered)

    def raw_path(self,kind,row,recovered=None):
        if row.get("raw_root") and row.get("raw_relpath"):
            return self.logical_raw(kind,row["raw_root"],row["raw_relpath"],row.get("sha256"),recovered)
        value=row.get("raw_path")
        if not value:
            raise ValueError("missing raw locator")
        if re.match(r"^https?://",value,re.I):
            return None
        if ":" in value and not value.startswith("/"):
            name,rel=value.split(":",1)
            return self.logical_raw(kind,name,rel,row.get("sha256"),recovered)
        p=Path(value).expanduser()
        return self.evidence_file(p if p.is_absolute() else self.vault/_relative(value),row.get("sha256"),recovered)

    def note_file(self,rel):
        p=_safe_file(self.vault/_relative(self.actual_reference_path(rel)),(self.vault,))
        if p.suffix.lower()!=".md" or not rel.startswith("reference/"):
            raise ValueError("legacy indexed note is outside reference Markdown: "+rel)
        return p

    def group(self,rel,meta):
        group={k:list(v) for k,v in self.groups.get(rel,{}).items()}
        fp={r["fingerprint"] for r in group.get("tweet_note_fingerprints",[])}
        if meta.get("ingest_fingerprint"):
            fp.add(first_meta_string(meta["ingest_fingerprint"]))
        for value in sorted(fp):
            if value in self.tweets_by_fp:
                group.setdefault("tweets",[]).append(self.tweets_by_fp[value])
            group.setdefault("tweet_sources",[]).extend(self.sources_by_fp.get(value,[]))
        ids={str(r["status_id"]) for r in group.get("tweet_note_index",[]) if r.get("status_id")}
        for value in [meta.get("tweet_url"),*(r.get("tweet_url") for r in group.get("tweet_catalog",[])+group.get("tweet_note_index",[]))]:
            if value:
                ids.add(live_status_id(first_meta_string(value)))
        if self.kinds[rel]=="tweet" and (len(ids)>1 or any(not STATUS.fullmatch(x) for x in ids)):
            raise Conflict("legacy note has conflicting status IDs")
        for sid in ids:
            group.setdefault("tweet_live_captures",[]).extend(self.captures_by_status.get(sid,[]))
        hashes={r["screenshot_sha256"] for t in ("tweet_sources","tweet_source_links","tweet_screenshot_duplicates")
                for r in group.get(t,[])}
        hashes.update(r["source_id"] for r in group.get("tweet_evidence",[]) if r.get("source_kind")=="screenshot")
        for digest in hashes:
            group.setdefault("ingest_files",[]).extend(self.ledger_by_hash.get(digest,[]))
        for row in group.get("ingest_files",[]):
            group.setdefault("raw_source_index",[]).extend(self.raw_by_hash.get(row["sha256"],[]))
        # Derived tables can repeat associations; keep exact unique rows.
        group={k:[json.loads(x) for x in sorted({_json(r) for r in values})] for k,values in group.items() if values}
        return group,next(iter(ids),None),fp

    def build(self,rel):
        note=self.note_file(rel)
        original_note=read_regular(note,artifact_limit())
        text=original_note.decode("utf-8-sig").replace("\r\n","\n")
        if text.startswith("---\n") and not re.search(r"^---[ \t]*$",text[4:],re.M):
            raise ValueError("unclosed legacy frontmatter")
        meta,body=parse_frontmatter_text(text)
        if not body.strip():
            raise ValueError("empty legacy canonical note")
        kind=self.kinds[rel]
        group,sid,fps=self.group(rel,meta)
        assets=[]
        by_path={}
        known={}
        warnings=[]
        raw_originals=set()
        file_manifest=[]
        recovered=[]
        missing=[]
        def record_missing(exc,role):
            if not self.reconcile_stale or role not in {"original","legacy_capture","media"}:
                raise exc
            item={"recorded_path":exc.path,"sha256":exc.sha256,"role":role}
            if item not in missing:
                missing.append(item)
                warnings.append("archived missing "+role+": "+exc.path)
            # Preserve the old ledger's deduplication identity, but never
            # manufacture a byte artifact or claim the original was verified.
            if role=="original":
                raw_originals.add(exc.sha256)

        def add(path,role,expected=None):
            try:
                path=self.evidence_file(path,expected,recovered)
            except MissingLegacyEvidence as exc:
                record_missing(exc,role)
                return None
            if path in by_path:
                digest=by_path[path]
                if expected and digest!=expected:
                    raise Conflict("legacy file hash differs from registry: "+str(path))
                return digest
            raw=self.read_evidence(path)
            digest=sha256(raw)
            if expected and (not DIGEST.fullmatch(expected) or digest!=expected):
                raise Conflict("legacy file hash differs from registry: "+str(path))
            media=mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if path.suffix.lower()==".md":media="text/markdown"
            name=path.name
            if name.startswith(".") or len(name.encode())>150 or any(ord(c)<32 or ord(c)==127 or c in "\\/" for c in name):
                suffix=path.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}",path.suffix) else ""
                name=digest+suffix
            if (role,name) in known and known[(role,name)]!=digest:
                name=digest+"-"+name.encode()[:100].decode("utf-8","ignore")
            if (role,digest) not in {(a.role,a.digest) for a in assets}:
                assets.append(Artifact(role,name,media,raw))
                known[(role,name)]=digest
            by_path[path]=digest
            file_manifest.append({"path":str(path),"sha256":digest,"bytes":len(raw),"role":role})
            if role=="original":raw_originals.add(digest)
            return digest
        add(note,"legacy_note",sha256(original_note))
        for alias in group.get("tweet_aliases",[]):
            path=alias["alias_path"]
            if path!=rel:
                try:add(self.note_file(path),"legacy_alias")
                except (OSError,ValueError,CoreError) as exc:warnings.append("alias note unavailable: "+path)
        for row in group.get("ingest_files",[]):
            try:
                path=self.raw_path(row["kind"],row,recovered)
            except MissingLegacyEvidence as exc:
                record_missing(exc,"original")
                path=None
            if path is not None:
                add(path,"original",row["sha256"])
            # Preserve cached extraction even if the original screenshot
            # was deleted. Cached content is not a replacement original.
            if row["kind"] in {"tweet_screenshot","clipping_image"}:
                cache=self.vault/"reference"/".ingest"/"cache"/("tweets" if row["kind"]=="tweet_screenshot" else "clippings")/(row["sha256"]+".json")
                if cache.exists():add(cache,"legacy_extraction")
        for row in group.get("raw_source_index",[]):
            try:
                path=self.logical_raw(row["category"],row["root_name"],row["relpath"],row["sha256"],recovered)
                add(path,"original",row["sha256"])
            except MissingLegacyEvidence as exc:
                if self.reconcile_stale:
                    record_missing(exc,"original")
                else:
                    warnings.append("secondary raw index path unavailable: "+row["root_name"]+":"+row["relpath"])
            except (OSError,CoreError,ValueError) as exc:
                # A secondary inventory path is not necessarily the retained
                # original (it may have been moved). Report rather than guess.
                warnings.append("secondary raw index path unavailable: "+row["root_name"]+":"+row["relpath"]+": "+str(exc))
        for table in ("tweet_sources","tweet_source_links","tweet_evidence"):
            for row in group.get(table,[]):
                if not row.get("source_path"):
                    continue
                path=self.vault/_relative(row["source_path"])
                digest=row.get("screenshot_sha256") or row.get("source_id")
                role="legacy_capture" if path.suffix.lower()==".json" else "original"
                add(path,role,digest if digest and DIGEST.fullmatch(digest) else None)
        captures={r["source_path"]:r["sha256"] for r in group.get("tweet_live_captures",[])}
        names=[r["name"] for r in group.get("tweet_capture_refs",[])]
        refs=meta.get("tweet_captures") or []
        names.extend(refs if isinstance(refs,list) else [refs])
        if isinstance(meta.get("raw_relpath"),str) and meta["raw_relpath"].endswith(".json") and kind=="tweet":
            names.append(meta["raw_relpath"])
        for name in names:
            match=re.fullmatch(r"(?:live|legacy)-([0-9]{1,25})-([0-9a-f]{64})\.json",name or "")
            if not match or sid and match[1]!=sid:
                raise Conflict("invalid or mismatched legacy live capture reference")
            captures["reference/tweets/raw/"+name]=match[2]
        for relcap,digest in sorted(captures.items()):
            try:
                path=self.evidence_file(self.vault/_relative(relcap),digest,recovered)
            except MissingLegacyEvidence as exc:
                record_missing(exc,"legacy_capture")
                continue
            if add(path,"legacy_capture",digest) is None:
                continue
            payload=json.loads(self.read_evidence(path))
            if not isinstance(payload,dict) or payload.get("schema_version")!=1 or not isinstance(payload.get("normalized"),dict):
                raise ValueError("invalid legacy live capture object")
            capid=str(payload.get("status_id"))
            if sid is None:
                sid=capid
            if capid!=sid or live_status_id(payload.get("tweet_url"))!=sid or live_status_id(payload["normalized"].get("url"))!=sid:
                raise Conflict("legacy live capture has inconsistent status identity")
            for media in (payload.get("capture") or {}).get("media",[]):
                if isinstance(media,dict) and media.get("local_path"):
                    pathvalue=str(media["local_path"])
                    try:
                        path=self.vault/_relative(pathvalue)
                        expected=media.get("sha256")
                        add(path,"media",expected if isinstance(expected,str) and DIGEST.fullmatch(expected) else None)
                    except (OSError,CoreError,ValueError):
                        warnings.append("capture attachment unavailable: "+pathvalue)
        # The legacy generator marks its owned sidecar directory. Preserve
        # even sections not directly linked from the canonical Markdown.
        sidecar=None
        if kind=="book" and note.parent==self.vault/"reference"/"books":
            sidecar=note.with_suffix("")
        elif kind=="document" and note.parent==self.vault/"reference"/"documents":
            sidecar=note.parent/"assets"/note.stem
        if sidecar is not None and (sidecar/".ingest-generated").is_file():
            _safe_file(sidecar/".ingest-generated",self.roots)
            for folder,dirs,files in os.walk(sidecar,followlinks=False):
                dirs[:]=sorted(d for d in dirs if not d.startswith(".") and not (Path(folder)/d).is_symlink())
                for name in sorted(files):
                    if name.startswith("."):
                        continue
                    path=Path(folder)/name
                    if path.is_symlink():
                        warnings.append("symbolic generated attachment skipped: "+str(path))
                        continue
                    media=mimetypes.guess_type(name)[0] or ""
                    role="section" if path.suffix.lower()==".md" else "media" if media.startswith(("image/","audio/","video/")) else "legacy_attachment"
                    add(path,role)
            warnings.append("retained marked legacy generated sidecar; nested links may need reconciliation: "+str(sidecar))
        # Source notes often refer to raw paths, local media and generated
        # chapters. Copy direct owned attachments; never copy arbitrary linked
        # personal notes, private config, or whole directories.
        def resolve_link(target,embed):
            target=unquote(target.strip())
            if not target or target.startswith(("#","^")) or target.startswith(("https://","http://")):
                return None
            if "#" in target or "^" in target:
                warnings.append("link with subheading/anchor left unchanged: "+target)
                return None
            candidates=[]
            if target.startswith("file://"):
                u=urlsplit(target)
                if not u.netloc:candidates=[Path(unquote(u.path))]
            elif re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:",target):
                return None
            else:
                value=target.lstrip("/")
                candidates=[self.vault/value,note.parent/value]
                if not value.lower().endswith(".md"):
                    candidates += [p.with_name(p.name+".md") for p in list(candidates)]
            matches=set()
            for candidate in candidates:
                try:matches.add(_safe_file(Path(os.path.abspath(candidate)),self.roots))
                except (OSError,ValueError):pass
            if len(matches)!=1:
                warnings.append("unresolved/ambiguous local link: "+target)
                return None
            path=next(iter(matches))
            if path in by_path:
                return by_path[path]
            if _under(path,self.vault/".obsidian") or _under(path,self.vault/"reference"/".ingest"):
                warnings.append("private/internal link left unchanged: "+target);return None
            if not _under(path,self.vault/"reference") and not any(_under(path,r) for r in self.external.values()):
                warnings.append("non-corpus link left unchanged: "+target);return None
            if path.suffix.lower()==".md":
                if not {"chapters","sections","assets"}.intersection(path.parts):
                    warnings.append("cross-note link left unchanged: "+target);return None
                role="section"
                warnings.append("retained legacy section; internal links may need reconciliation: "+target)
            else:
                media=mimetypes.guess_type(path.name)[0] or ""
                if not embed and not any(part in {"raw","assets","media","Media"} for part in path.parts) and not any(_under(path,r) for r in self.external.values()):
                    warnings.append("unclassified local link left unchanged: "+target);return None
                role="media" if media.startswith(("image/","video/","audio/")) else "legacy_attachment"
            return add(path,role)
        def wiki(match):
            digest=resolve_link(match[2],bool(match[1]))
            return match[1]+"[[docsrc-asset:"+digest+(match[3] or "")+"]]" if digest else match[0]
        def md(match):
            digest=resolve_link(match[2] or match[3],match[1].startswith("!"))
            return match[1]+"docsrc-asset:"+digest+match[4] if digest else match[0]
        body=WIKI.sub(wiki,body)
        body=MD.sub(md,body)
        # The exact old frontmatter and DB evidence remain independently owned.
        supplied=supplied_metadata(note.name,meta,body)
        authors=list(supplied.authors)
        index=group.get("author_source_index",[])
        if not authors:
            authors=[_clean(r.get("author_display") or r.get("author_handle")) for r in index]
        tags=list(supplied.tags)+[r["tag"] for r in group.get("note_tags",[])]
        date=first_meta_string(meta.get("published_at") or meta.get("published") or meta.get("date") or meta.get("tweet_date_iso"))
        if not date_bounds(date)[0]:
            date=next((r["source_date"] for r in index if date_bounds(r.get("source_date"))[0]),None)
        url=supplied.source_url or _url(first_meta_string(meta.get("tweet_url"))) or next((_url(r.get("source_url")) for r in index if _url(r.get("source_url"))),None)
        identity=None
        if kind=="tweet":
            note_rows=group.get("tweet_note_index",[])+group.get("tweet_catalog",[])
            tweet_rows=group.get("tweets",[])
            evidence=note_rows+tweet_rows+group.get("tweet_live_captures",[])
            handles={normalize_twitter_author_key(r.get("handle") or r.get("author_key")) for r in evidence if r.get("handle") or r.get("author_key")}
            handles.discard("")
            handles.discard(None)
            if len(handles)>1:
                raise Conflict("legacy tweet evidence has conflicting handles")
            handle=next(iter(handles),normalize_twitter_author_key(first_meta_string(meta.get("author_screen_name") or meta.get("author_key"))) or "")
            display=next((_clean(r.get("author")) for r in evidence if r.get("author")),"") or (authors[0] if authors else "")
            if handle:
                label=display if ("@"+handle).casefold() in display.casefold() else (display+" (@"+handle+")" if display else "@"+handle)
                authors=[_clean(label)]
            elif display:authors=[display]
            focal=next((r.get("text") for r in note_rows+tweet_rows if isinstance(r.get("text"),str) and r.get("text")),"")
            if sid is not None:
                if not STATUS.fullmatch(sid):raise ValueError("invalid legacy status ID")
                identity=DocumentIdentity("tweet_status",sid)
                url="https://x.com/i/status/"+sid
                minute,tdate=tweet_note_match_timestamp({"tweet_date_iso":date or "", "tweet_date":first_meta_string(meta.get("tweet_date"))})
                if not tdate:
                    tdate=next((r.get("timestamp_date") for r in note_rows if date_bounds(r.get("timestamp_date"))[0]),None)
            else:
                if len(fps)>1:
                    raise Conflict("legacy note maps to several screenshot fingerprints")
                oldfp=next(iter(fps),None)
                identity=DocumentIdentity("tweet_screenshot",oldfp if oldfp and DIGEST.fullmatch(oldfp) else fingerprint({"legacy_note":rel}))
                valid=[validated_screenshot_timestamp(r.get("timestamp_iso"),r.get("timestamp_raw")) for r in tweet_rows]
                valid=[x for x in valid if x]
                date=valid[0] if valid and len(set(valid))==1 else None
                if not date and (meta.get("tweet_date_iso") or any(r.get("timestamp_iso") for r in tweet_rows)):
                    warnings.append("screenshot absolute date lacks matching visible year; left undated")
                minute=date[:16] if date and len(date)>=16 else None
                tdate=date[:10] if date else None
            if not date_bounds(date)[0] and tdate:date=tdate
            match={"status_id":sid,"author_key":handle,"timestamp_minute":minute,"timestamp_date":tdate,"text":focal}
            assets.append(Artifact("legacy_tweet_identity","identity.json","application/json",_json(match)))
        elif kind=="website" and url:
            identity=DocumentIdentity("web",url.split("#",1)[0])
        elif kind=="transcript":
            ledger_ids={str(r["source_id"])[8:] for r in group.get("ingest_files",[])
                        if r.get("kind")=="youtube" and str(r.get("source_id") or "").startswith("youtube:")}
            if url:
                try:ledger_ids.add(video_id(url))
                except ValueError:pass
            if ledger_ids:
                if len(ledger_ids)!=1 or not re.fullmatch(r"[A-Za-z0-9_-]{11}",next(iter(ledger_ids))):
                    raise Conflict("legacy YouTube identity differs across note/ledger")
                vid=next(iter(ledger_ids));identity=DocumentIdentity("youtube_video",vid)
                url="https://www.youtube.com/watch?v="+vid
        if identity is None:
            identity=DocumentIdentity("file",next(iter(raw_originals))) if len(raw_originals)==1 else DocumentIdentity("legacy_ingest",fingerprint({"note":rel}))
        shared_identity=self.shared_file_representations.get(rel)
        if shared_identity is not None:
            if asdict(identity)!=shared_identity:
                raise Conflict("shared file identity changed during reconciliation")
            identity=DocumentIdentity("legacy_ingest",fingerprint({"note":rel}))
            warnings.append("retained additional legacy representation of file "+shared_identity["external_id"])
        title=supplied.title
        if not meta.get("title"):
            heading=re.search(r"(?m)^# ([^\n]+)$",body)
            if heading:title=_clean(heading[1],4096)
        metadata=DocumentMetadata(title,source_url=url,authors=tuple(dict.fromkeys(x for x in map(_clean,authors) if x)),
                                  published_at=date if date_bounds(date)[0] else None,tags=tuple(dict.fromkeys(tags)))
        evidence={"format":FORMAT,"legacy_note":rel,"legacy_kind":kind,"rows":group,
                  "files":sorted(file_manifest,key=lambda r:r["path"]),"warnings":sorted(set(warnings)),
                  **({"recovered_evidence":sorted(recovered,key=_json)} if recovered else {}),
                  **({"missing_evidence":sorted(missing,key=_json)} if missing else {}),
                  **({"shared_file_identity":shared_identity} if shared_identity else {})}
        assets.append(Artifact("legacy_registry","legacy-evidence.json","application/json",_json(evidence)))
        packet=DocumentPacket(identity,metadata,body.encode("utf-8"),tuple(assets),
                              "transcript" if kind=="transcript" else "image" if kind=="image" else "excerpt" if kind=="clipping" else "partial",
                              Provenance("legacy-ingest-"+kind,_time(meta.get("saved_at") or meta.get("ingested")),"legacy note: "+rel[:2000]))
        packet_fingerprint(packet)
        return packet,evidence

    def prepare(self,rel,*,in_place=False):
        packet,evidence=self.build(rel)
        if not in_place:
            return packet,evidence,None
        if not legacy_owned_path("reference",rel):
            raise Conflict("legacy canonical path is outside the approved source layout: "+repr(rel))
        original=[a for a in packet.assets if a.role=="legacy_note"]
        if len(original)!=1:
            raise Conflict("missing exact legacy canonical note")
        note=original[0]
        # Exact existing canonical bytes are the first registered Markdown,
        # so no redundant legacy_note copy is necessary. A small logical
        # projection permits normal native re-versioning and link rebasing.
        projection={"format":LEGACY_FORMAT,"identity":asdict(packet.identity),
                    "markdown_sha256":note.digest,"logical_markdown":packet.markdown.decode("utf-8"),
                    "legacy_path":rel}
        assets=tuple(a for a in packet.assets if a.role!="legacy_note")
        assets=(*assets,Artifact(LEGACY_ROLE,"representation.json","application/json",_json(projection)))
        packet=replace(packet,assets=assets)
        candidates=defaultdict(list)
        for file in evidence["files"]:
            path=Path(file["path"])
            if not _under(path,self.vault/"reference"):
                continue
            relative=self.actual_reference_path(path.relative_to(self.vault).as_posix())
            if (not legacy_owned_path("reference",relative) or relative in self.kinds
                    or any(c in relative for c in "[]|")):
                continue
            candidates[(file["role"],file["sha256"],file["bytes"])].append(relative)
        mapping={}
        for asset in packet.assets:
            paths=candidates.get((asset.role,asset.digest,len(asset.data)),[])
            if paths:
                mapping[(asset.role,asset.name)]=sorted(set(paths))[0]
        return packet,evidence,AdoptedPaths(rel,note.data,mapping)


def failed_request(inventory: Inventory,row: dict,vision_model: str | None):
    """Freeze a retry candidate without running the old or new extractor."""
    from dataclasses import replace
    from docsrc.acquisition.batch import file_request
    from docsrc.acquisition.dispatch import validate_request, request_fingerprint
    kind=row["kind"]
    profile={"tweet_screenshot":"tweet-screenshot","clipping_image":"clipping",
             "generic_image":"image","vtt":"subtitles"}.get(kind,kind)
    path=inventory.raw_path(kind,row)
    legacy=Artifact("legacy_registry","legacy-failure.json","application/json",_json(row))
    if path is None:
        request=AcquisitionRequest(row["raw_path"],profile=profile,observation_assets=(legacy,))
    else:
        request=file_request(path,profile,(),False,vision_model=vision_model if profile in {"tweet-screenshot","clipping"} else None)
        if request.file.digest!=row["sha256"]:
            raise Conflict("failed legacy input no longer matches its digest")
        request=replace(request,observation_assets=(legacy,))
    resolved=validate_request(request)
    return request,request_fingerprint(request,resolved)


def external_roots(values: list[str]) -> dict[str,Path]:
    result={}
    for value in values:
        name,sep,path=value.partition("=")
        if not sep or name=="vault" or name in result or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",name):
            raise ValueError("external root syntax is NAME=/absolute/directory")
        p=Path(path).expanduser().absolute()
        if p.resolve(strict=True)!=p or not p.is_dir():
            raise ValueError("external root must be an existing nonsymlink directory")
        result[name]=p
    return result


def _adoption_manifest(adoption: AdoptedPaths|None):
    if adoption is None:
        return None
    return {"markdown_path":adoption.markdown_path,"markdown_sha256":sha256(adoption.markdown),
            "assets":[{"role":role,"name":name,"path":path}
                      for (role,name),path in sorted(adoption.assets.items())]}


def _reference_inventory(before,entries):
    """Account for the complete tree, even files that are not source objects."""
    claimed={e["note"] for e in entries}
    claimed.update(a["path"] for e in entries for a in e["adoption"]["assets"])
    evidence={f["path"] for e in entries for f in e["files"]}
    vault=Path(before["vault"])
    retained=[]
    counts=defaultdict(int)
    bytes_by_kind=defaultdict(int)
    for rel,value in sorted(before["entries"].items()):
        if value["kind"]=="directory":
            continue
        path="reference/"+rel
        parts=PurePosixPath(rel).parts
        if path in claimed:
            reason="registered_in_place"
        elif parts[0]==".ingest":
            reason="legacy_state"
        elif parts[0]=="views" or parts[:2]==("tweets","authors"):
            reason="legacy_generated_view"
        elif str(vault/path) in evidence:
            reason="retained_evidence_copy_or_duplicate"
        elif "raw" in parts[:-1] or "assets" in parts[:-1] or "sections" in parts[:-1] or "chapters" in parts[:-1]:
            reason="retained_unassociated_raw_or_sidecar"
        elif PurePosixPath(rel).name.startswith("."):
            reason="retained_infrastructure"
        else:
            reason="retained_unassociated"
        counts[reason]+=1
        bytes_by_kind[reason]+=value.get("bytes",0)
        if reason!="registered_in_place":
            retained.append({"path":path,"classification":reason,**value})
    return {"digest":before["digest"],"summary":corpus_audit.summary(before),
            "counts":dict(counts),"bytes_by_classification":dict(bytes_by_kind),"retained":retained}


def _archive_registry(library,source: Path,dbhash: str):
    """A second exact private copy of the old index, independent of .ingest."""
    target=library.installation.state/"legacy-reference-index.sqlite"
    if os.path.lexists(target):
        if sha256(read_regular(target,None))!=dbhash:
            raise Conflict("private legacy database archive already contains a different snapshot")
    else:
        with tempfile.TemporaryDirectory(prefix="legacy-registry-",dir=library.installation.state) as folder:
            copy=Path(folder)/"index.sqlite"
            if _db_snapshot(source,copy)!=dbhash:
                raise Conflict("legacy registry changed before final verification")
            write_new(target,read_regular(copy,None))
    verify(target,dbhash,target.stat().st_size)
    return {"path":str(target),"sha256":dbhash,"bytes":target.stat().st_size}


def migrate(library,actor: Actor,collection: str,*,vault: Path,db_path: Path|None=None,
            roots: list[str]|None=None,apply: bool=False,confirm: str|None=None,
            allow_partial: bool=False, stage_failed: bool=False,
            vision_model: str|None=None,in_place: bool=False,reconcile_stale: bool=False) -> dict:
    actor.require(collection,save=apply)
    if not actor.can_manage_identity:
        raise CoreError("migration requires local owner permission")
    vault=vault.expanduser().absolute()
    if not vault.is_dir() or vault.resolve()!=vault:
        raise ValueError("select the old vault directory, not a symbolic link")
    source=_safe_file(db_path.expanduser().absolute() if db_path else vault/"reference"/".ingest"/"index.sqlite",
                      (vault,db_path.expanduser().absolute().parent) if db_path else (vault,))
    ext=external_roots(roots or [])
    if in_place and (collection!="reference" or library.installation.library!=vault):
        raise CoreError("in-place migration requires the existing vault as library root and collection reference")
    targets=(library.installation.state,) if in_place else (library.installation.state,library.installation.library)
    for target in targets:
        if _under(vault,target) or _under(target,vault/"reference") or any(_under(target,r) or _under(r,target)
                for r in (vault/"reference",vault/".obsidian",source,*ext.values())):
            raise CoreError("target overlaps legacy data; use a separate private state and the correct library root")
    if in_place and any(_under(r,vault/".docsrc") or _under(vault/".docsrc",r) for r in ext.values()):
        raise CoreError("external raw roots must not overlap Docsrc infrastructure")
    if in_place and allow_partial:
        raise CoreError("in-place adoption requires a complete plan; partial copy imports are separate")
    if reconcile_stale and not in_place:
        raise CoreError("--reconcile-stale requires --in-place")
    if apply and not confirm:
        raise ValueError("--apply requires the exact dry-run digest")
    if not apply and confirm:
        raise ValueError("--confirm requires --apply")
    reference_before=corpus_audit.snapshot(vault) if in_place else None
    if in_place:
        from .author_views import inventory as author_inventory
        if author_inventory(library,collection) is not None:
            raise Conflict("disable generated Docsrc author views before in-place adoption")
    with snapshot(source) as (dbhash,rows):
        inventory=Inventory(vault,rows,ext,reference_before,reconcile_stale=reconcile_stale)
        entries=[]
        issues=list(inventory.issues)
        seen=defaultdict(list)
        covered_by_note={}
        covered=defaultdict(set)
        reconciliation={"missing_notes":[],"shared_file_identities":[],"missing_evidence":[],
                        "archived_unmapped_accepted":{}}
        def prepare_entry(rel):
            packet,evidence,adoption=inventory.prepare(rel,in_place=in_place)
            identity=asdict(packet.identity)
            key=("adopt-" if in_place else "legacy-")+fingerprint({"vault":str(vault),"note":rel})
            entry={"note":rel,"identity":identity,"request_id":key,"fingerprint":packet_fingerprint(packet),
                   "files":evidence["files"],"warnings":evidence["warnings"],"kind":inventory.kinds[rel],
                   "assets":len(packet.assets),
                   **({"adoption":_adoption_manifest(adoption)} if in_place else {})}
            for field in ("recovered_evidence","missing_evidence","shared_file_identity"):
                if field in evidence:
                    entry[field]=evidence[field]
            if in_place:
                if reference_before["entries"].get(rel[len("reference/"):],{}).get("sha256")!=sha256(adoption.markdown):
                    raise Conflict("canonical note differs from full corpus snapshot")
                for file in evidence["files"]:
                    fp=Path(file["path"])
                    if _under(fp,vault/"reference"):
                        original=reference_before["entries"].get(fp.relative_to(vault/"reference").as_posix())
                        if not original or (original.get("sha256"),original.get("bytes"))!=(file["sha256"],file["bytes"]):
                            raise Conflict("evidence differs from full corpus snapshot: "+str(fp))
            covered_by_note[rel]={table:{_json(r) for r in values}
                                  for table,values in evidence["rows"].items()}
            return entry

        for rel in sorted(inventory.kinds):
            try:
                if inventory.missing_note(rel):
                    reconciliation["missing_notes"].append({"note":rel,
                        "archived_rows":{k:len(v) for k,v in inventory.groups.get(rel,{}).items()}})
                    continue
                entry=prepare_entry(rel)
                entries.append(entry)
                identity=entry["identity"]
                seen[(identity["namespace"],identity["external_id"])].append(rel)
            except (CoreError,ValueError,OSError,TypeError,KeyError,UnicodeError) as exc:
                issues.append({"note":rel,"reason":str(exc)})
        by_note={e["note"]:e for e in entries}
        duplicates=set()
        for (namespace,external_id),values in sorted(seen.items()):
            if len(values)<2:
                continue
            if reconcile_stale and namespace=="file" and DIGEST.fullmatch(external_id):
                # Keep one native digest owner, preferring the document
                # representation over a book reclassification. Every other
                # note keeps its exact path and becomes a distinct legacy
                # representation of the same recorded file.
                ordered=sorted(values,key=lambda rel:(inventory.kinds[rel]!="document",rel))
                identity={"namespace":namespace,"external_id":external_id}
                reconciliation["shared_file_identities"].append({"identity":identity,
                    "primary":ordered[0],"additional":ordered[1:]})
                for rel in ordered[1:]:
                    inventory.shared_file_representations[rel]=identity
                    try:
                        by_note[rel]=prepare_entry(rel)
                    except (CoreError,ValueError,OSError,TypeError,KeyError,UnicodeError) as exc:
                        issues.append({"note":rel,"reason":str(exc)})
                        duplicates.add(rel)
            else:
                duplicates.update(values)
                for rel in sorted(values):
                    issues.append({"note":rel,"reason":"several unaliased legacy notes claim the same native identity; review before import"})
        entries=[by_note[rel] for rel in sorted(by_note) if rel not in duplicates]
        final_seen=set()
        for e in entries:
            key=(e["identity"]["namespace"],e["identity"]["external_id"])
            if key in final_seen:
                issues.append({"note":e["note"],"reason":"reconciled identity collision"})
            final_seen.add(key)
            reconciliation["missing_evidence"].extend({"note":e["note"],**item}
                                                       for item in e.get("missing_evidence",[]))
        for entry in entries:
            for table,values in covered_by_note[entry["note"]].items():
                covered[table].update(values)
        # Do not invent notes for dangling legacy ledger/tweet records. Preserve
        # complete row details in the dry-run report and leave source DB intact.
        unmapped={t:[r for r in rows[t] if _json(r) not in covered[t]]
                  for t in TABLES if t!="tweet_registry_meta"}
        orphan_tweets=unmapped["tweets"]
        orphan_captures=unmapped["tweet_live_captures"]
        orphan_success=[r for r in unmapped["ingest_files"] if r.get("processed_at") and not r.get("error")]
        if orphan_tweets or orphan_captures or orphan_success:
            counts={"tweets":len(orphan_tweets),"live_captures":len(orphan_captures),
                    "processed_inputs":len(orphan_success)}
            if reconcile_stale:
                # Exact rows remain in the report and the independently
                # verified private archive of the old database. Do not
                # create new notes for already-deleted sources.
                reconciliation["archived_unmapped_accepted"]=counts
            else:
                issues.append({"reason":"unmapped accepted legacy records require review",**counts})
        failed_entries=[]
        if stage_failed:
            for row in unmapped["ingest_files"]:
                if not row.get("error"):
                    continue
                try:
                    request,request_fp=failed_request(inventory,row,vision_model)
                    failed_entries.append({"kind":row["kind"],"sha256":row["sha256"],
                        "request_id":"legacy-failed-"+fingerprint({"vault":str(vault),"kind":row["kind"],"sha256":row["sha256"]}),
                        "fingerprint":request_fp,"row":row})
                except (CoreError,ValueError,OSError,TypeError,KeyError) as exc:
                    issues.append({"failed_input":row["sha256"],"reason":str(exc)})
        ref_inventory=_reference_inventory(reference_before,entries) if in_place else None
        if in_place and ref_inventory["counts"].get("retained_unassociated",0):
            # Everything is accounted for, but not every arbitrary file
            # is necessarily a canonical source. Unassociated active notes
            # must be reconciled before calling adoption complete.
            unclaimed=[x["path"] for x in ref_inventory["retained"] if x["classification"]=="retained_unassociated"
                       and PurePosixPath(x["path"]).suffix.lower()==".md"]
            if unclaimed:
                issues.append({"reason":"unassociated Markdown outside recognized source/sidecar layout",
                               "paths":unclaimed})
        content={"format":FORMAT,"legacy_db_sha256":dbhash,"vault":str(vault),"db":str(source),
                 "mode":"in_place" if in_place else "copy",
                 **({"reference_inventory":ref_inventory} if in_place else {}),
                 **({"reconcile_stale":True,"reconciliation":reconciliation} if reconcile_stale else {}),
                 "raw_roots":{k:str(v) for k,v in sorted(ext.items())},
                 "target_installation":library.installation.id,"collection":collection,"allow_partial":allow_partial,
                 "entries":entries,"issues":issues,"legacy_counts":{k:len(v) for k,v in rows.items()},
                 "stage_failed":stage_failed,"vision_model":vision_model,"failed_entries":failed_entries,
                 "unmapped":unmapped,"legacy_registry_meta":rows["tweet_registry_meta"]}
        digest=fingerprint(content)
        conflicts=[]
        if in_place:
            planned={e["request_id"] for e in entries}
            for row in library.db.execute("""SELECT s.id,r.id AS request_id FROM documents s
                LEFT JOIN requests r ON r.version_id=s.current_version_id AND r.actor=?
                AND r.id LIKE 'adopt-%' WHERE s.collection=?""",(actor.id,collection)):
                if row["request_id"] not in planned:
                    conflicts.append({"document_id":row["id"],"reason":"existing non-adoption source or revised adopted note; use a fresh dedicated installation"})
            if library.db.execute("SELECT 1 FROM connector_instances WHERE collection=? AND enabled=1",(collection,)).fetchone():
                conflicts.append({"reason":"pause active connectors before adoption"})
            if library.db.execute("SELECT 1 FROM consumer_subscriptions WHERE collection=? AND state<>'revoked'",(collection,)).fetchone():
                conflicts.append({"reason":"use an installation without active consumer subscriptions for adoption"})
        for e in entries:
            try:
                identity=DocumentIdentity(**e["identity"])
                require_identity(library.db,collection,identity)
                old=library._document(collection,identity)
                prior=library.db.execute("SELECT version_id FROM requests WHERE actor=? AND collection=? AND id=?",
                                         (actor.id,collection,e["request_id"])).fetchone()
                if in_place:
                    path=e["adoption"]["markdown_path"]
                    owner=library.db.execute("""SELECT a.role,v.document_id FROM artifacts a JOIN versions v ON v.id=a.version_id
                        WHERE a.path=?""",(path,)).fetchall()
                    if any(not old or x["document_id"]!=old["id"] or x["role"]!="markdown" for x in owner):
                        raise Conflict("canonical path already belongs to another registered artifact")
                    for asset in e["adoption"]["assets"]:
                        if library.db.execute("SELECT 1 FROM artifacts WHERE path=? AND role='markdown'",(asset["path"],)).fetchone():
                            raise Conflict("legacy attachment is another source's canonical note")
                if old is not None:
                    require_active(library.db,old["id"],collection)
                    if not prior or not prior["version_id"]:
                        raise Conflict("identity already exists outside this migration; refusing overwrite")
                    version=library.db.execute("SELECT document_id,fingerprint FROM versions WHERE id=?",(prior["version_id"],)).fetchone()
                    if version is None or version["document_id"]!=old["id"] or version["fingerprint"]!=e["fingerprint"]:
                        raise Conflict("previous migration receipt differs from this source snapshot")
            except CoreError as exc:
                conflicts.append({"note":e["note"],"reason":str(exc)})
        report={**content,"digest":digest,"target_conflicts":conflicts,
                "can_apply":not conflicts and (allow_partial or not issues),"imported":[],"staged_failures":[]}
        if not apply:
            return report
        if digest!=confirm:
            raise Conflict("migration plan changed; generate and inspect a new dry run")
        if not report["can_apply"]:
            raise Conflict("migration has unresolved conflicts or missing records; inspect dry run")
        require_collection_writable(library.db,collection)
        pending=library.installation.state/"legacy-adoption-pending.json"
        if in_place:
            payload=_json({"format":FORMAT,"migration_digest":digest,"collection":collection})
            if os.path.lexists(pending):
                if read_regular(pending,None)!=payload:
                    raise Conflict("unfinished adoption belongs to another confirmed plan")
            else:
                write_new(pending,payload)
        elif os.path.lexists(pending):
            raise Conflict("finish the pending in-place adoption first")
        # Plan is recomputed on apply, then each item is rebuilt and checked
        # immediately before its ordinary durable Save. A failed run is
        # resumable with the same request IDs; no legacy file is changed.
        for e in entries:
            packet,ev,adoption=inventory.prepare(e["note"],in_place=in_place)
            if (packet_fingerprint(packet)!=e["fingerprint"] or ev["files"]!=e["files"]
                    or in_place and _adoption_manifest(adoption)!=e["adoption"]):
                raise Conflict("legacy file changed during migration: "+e["note"])
            receipt=library.save(actor,IntakeRequest(e["request_id"],collection,AdmissionPolicy.AUTO_SAVE,packet),
                                 adoption=adoption)
            if in_place and (receipt.markdown_path!=e["note"] or receipt.markdown_sha256!=e["adoption"]["markdown_sha256"]):
                raise Conflict("adopted note receipt differs from its original path or bytes")
            library._verify_version(receipt.version_id)
            report["imported"].append({"legacy_note":e["note"],**asdict(receipt)})
        if failed_entries:
            from .staging import Staging
            staging=Staging(library)
            for e in failed_entries:
                request,request_fp=failed_request(inventory,e["row"],vision_model)
                if request_fp!=e["fingerprint"]:
                    raise Conflict("failed legacy input changed during migration")
                receipt=staging.stage(actor,IntakeRequest(e["request_id"],collection,AdmissionPolicy.STAGE,request))
                report["staged_failures"].append({"legacy_sha256":e["sha256"],**asdict(receipt)})
        if in_place:
            if any(r[0]!="ok" for r in library.db.execute("PRAGMA quick_check")) or library.db.execute("PRAGMA foreign_key_check").fetchone():
                raise Conflict("new registry integrity verification failed")
            indexed=library.db.execute("""SELECT count(*) FROM library_catalog c JOIN documents s ON s.id=c.document_id
                WHERE s.collection=? AND s.current_version_id=c.version_id AND s.visibility='active'""",(collection,)).fetchone()[0]
            total=library.db.execute("SELECT count(*) FROM documents WHERE collection=? AND visibility='active'",(collection,)).fetchone()[0]
            if indexed!=len(entries) or total!=len(entries) or len(report["imported"])!=len(entries):
                raise Conflict("adopted registry/catalog count does not match the confirmed inventory")
            legacy_paths=[r[0] for r in library.db.execute("""SELECT DISTINCT a.path FROM artifacts a JOIN versions v ON v.id=a.version_id
                JOIN documents s ON s.id=v.document_id WHERE s.collection=? AND a.path LIKE 'reference/.ingest/%'
                UNION SELECT path FROM observation_artifacts WHERE collection=? AND path LIKE 'reference/.ingest/%'""",(collection,collection))]
            if legacy_paths:
                raise Conflict("managed artifacts still depend on legacy .ingest paths")
            report["legacy_database_archive"]=_archive_registry(library,source,dbhash)
            report["verification"]={"active_sources":total,"catalog_entries":indexed,
                                    "verified_receipts":len(report["imported"]),"legacy_state_artifact_paths":legacy_paths}
            if not corpus_audit.compare(reference_before,corpus_audit.snapshot(vault))["ok"]:
                raise Conflict("reference tree changed during in-place adoption; service remains fenced")
            report["migration_complete"]=True
            # Preserve exact full-tree report (including unowned legacy files)
            # privately so later health checks have a pre-cutover inventory.
            target=library.installation.state/"legacy-adoption-reference.json"
            payload=_json({"format":FORMAT,"migration_digest":digest,"collection":collection,
                           "reference_inventory":ref_inventory,"verification":report["verification"],
                           "legacy_database_archive":report["legacy_database_archive"],
                           **({"reconciliation":reconciliation} if reconcile_stale else {})})
            if os.path.lexists(target):
                if read_regular(target,None)!=payload:
                    raise Conflict("existing adoption inventory differs from confirmed migration")
            else:
                write_new(target,payload)
            pending.unlink()
            fsync_dir(pending.parent)
        return report
