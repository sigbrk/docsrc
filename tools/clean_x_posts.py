"""Offline cleanup of active tweet titles, generated X footers and optional filenames.

Stop Docsrc and back up both state and Library. Preview with --all-collections,
then add --apply. No new versions, capture timestamps, model calls or deliveries.
Include --rename-files to use @handle — title.md for visible Markdown files.
After an interruption repeat --apply with the same options before restarting.
"""
from __future__ import annotations

import argparse
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import sqlite3
import tempfile
import unicodedata

from docsrc.core import author_views, delivery, semantic_sections
from docsrc.core.collections import collection_names, list_collections, local_collection_actor
from docsrc.core.commands import CoreError
from docsrc.core.filesystem import verify, fsync_dir, read_regular
from docsrc.core.installation import (InstallationNotInitialized, X_CLEANUP_JOURNAL,
                                      default_state, normalized_root, open_installation)
from docsrc.core.library import Library, revision_fingerprint
from docsrc.core.links import resolve_asset_links
from docsrc.core.manual_media import configured
from docsrc.core.models import sha256
from docsrc.core.representation import read_representation
from docsrc.core.retention import identity_digest
from docsrc.core.semantic_pipeline import indexing_body
from docsrc.core.split_storage import _refresh_dossiers
from docsrc.core.storage_layout import note_names, tweet_note_stem, tweet_title


THREAD = b"\n\n> Thread capture: available author thread context; completeness not verified."
TIMELINE = b"\n\n> Timeline capture: focal post and available embedded context; thread completeness not verified."
REPLY = b"\n\n> Partial conversation capture. Includes the verified reply and any available thread context."
MEDIA = (b"\n\n> Some media retained as links according to download policy.",
         b"\n\n> Media archive incomplete. Available attachments are retained.")


def clean_body(body: bytes, url: str, evidence: dict) -> bytes | None:
    """Match only the generated footer before the exact status permalink."""
    before, link, suffix = body.rpartition(f"\n\n[View source]({url})".encode())
    if not link or (suffix != b"\n" and not suffix.startswith(b"\n\n<!-- docsrc:screenshot-evidence -->\n")):
        return None
    if evidence.get("reply_thread_attempted"):
        notice = REPLY
    elif evidence.get("provider") in ("fxtwitter-timeline", "twexapi-timeline"):
        notice = TIMELINE
    elif evidence.get("provider") in ("fxtwitter", "twexapi"):
        notice = THREAD
    else:
        return None
    prefix, match, tail = before.partition(notice)
    if not match or not prefix.strip() or notice in tail:
        return None
    for warning in MEDIA:
        tail = tail.removeprefix(warning)
    if tail and not tail.startswith(b"\n\n## Video transcripts\n\n"):
        return None
    # A retained post map must place the notice outside every author's text.
    for post in evidence.get("thread", {}).get("posts", []):
        if post["end_line"] > prefix.count(b"\n") + 1:
            return None
    return prefix + body[len(prefix) + len(match):]


def _bytes(lib, entry):
    return verify(lib._path(entry["path"]), entry["sha256"], entry["size"])


def _sections(db, collection, doc, version, old, new):
    rows = db.execute("""SELECT * FROM semantic_sections WHERE collection=? AND document_id=?
                         AND version_id=?""", (collection, doc, version)).fetchall()
    if not rows:
        return []
    if not db.execute("""SELECT 1 FROM semantic_classifications
            WHERE collection=? AND document_id=? AND version_id=?""", (collection,doc,version)).fetchone():
        raise CoreError("finish partial section indexing before cleanup")
    before, after = indexing_body(old, "tweet"), indexing_body(new, "tweet")
    if before == after:
        return []
    # Only one contiguous deletion is allowed. Shift offsets after that deletion.
    start = next((i for i,(a,b) in enumerate(zip(before,after)) if a != b), len(after))
    delta = len(before) - len(after)
    if delta <= 0 or before[start+delta:] != after[start:]:
        raise CoreError("cannot verify the section offset change")
    def shift(pos):
        return min(pos, max(start, pos-delta))
    updates = []
    for row in rows:
        if (row["body_sha256"],row["total_chars"]) != (semantic_sections.digest(before),len(before)):
            raise CoreError("existing section digest differs from the indexed body")
        section = semantic_sections.Section(row["mode"],semantic_sections.digest(after),len(after),
                                            shift(row["start_char"]),shift(row["end_char"]))
        updates.append((section.body_sha256,section.total_chars,section.start,section.end,collection,row["job_id"]))
    return updates


def _stage(journal, collection, version, entry, data, projected=False):
    digest = sha256(data)
    if journal is not None and digest != entry["sha256"]:
        journal.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,NULL)",
            (collection,version,int(projected),entry["path"],entry["sha256"],digest,data))
    return digest,len(data)


def deferred(row, display: str, title: str, counts: Counter) -> bool:
    """Check only when a change is needed, before staging any part of it."""
    if row["pending_since"] is not None:
        reason = "pending reindex proposal"
    elif row["leased"]:
        reason = "consumer lease outstanding"
    else:
        return False
    counts[reason] += 1
    if counts[reason] <= 5:
        preview = " ".join(title.split())[:120]
        when = f" (job started {row['pending_since']})" if row["pending_since"] else ""
        print(f"  Skipped {display} / {preview!r} ({row['id']}): {reason}{when}")
    return True


def correct(lib, collection, row, display, limit, journal, counts, changes, notes):
    db = lib.db
    doc,version = row["id"],row["current_version_id"]
    prior, assets, identity, meta, body = read_representation(lib,doc,version)
    if any(a["role"]=="legacy_representation" for a in assets):
        counts["legacy representation skipped"] += 1
        return
    if (identity.namespace,identity.external_id) != (row["namespace"],row["external_id"]):
        raise CoreError("registered identity differs from note")
    note = next(a for a in assets if a["role"]=="markdown")
    raw = _bytes(lib,note)
    header, physical = raw.split(b"\n---\n\n",1)
    fields = dict(line.split(b": ",1) for line in header.splitlines()[1:])
    if json.loads(fields[b"title"]) != meta.title:
        raise CoreError("registered title differs from note")
    by_key = {(a["role"],a["name"]):a for a in assets}
    status = identity.namespace=="tweet_status"
    title = meta.title
    generic = bool(meta.authors) and title == "Tweet by "+meta.authors[0]
    if meta.authors and (generic or not row["corrected"]):
        primary = by_key.get(("tweet_identity","identity.json") if status else ("screenshot_projection","primary.json"))
        if primary:
            focal = json.loads(_bytes(lib,primary))
            if status and focal.get("status_id") != identity.external_id:
                raise CoreError("focal text belongs to a different X status")
            text = focal.get("text") or ""
            if text.strip():
                # Only replace generic titles or exact output of the old rule.
                if generic or title == tweet_title(text,meta.authors[0],limit=limit,prefer_boundary=False):
                    title = tweet_title(text,meta.authors[0],limit=limit)
            elif generic:
                counts["textless"] += 1
        elif generic:
            counts["missing focal evidence"] += 1
    cleaned = None
    if status and any(marker in body for marker in (THREAD,TIMELINE,REPLY)):
        record = by_key.get(("provenance","observation.json"))
        if record:
            evidence = json.loads(_bytes(lib,record))
            if evidence["status_id"] != identity.external_id:
                raise CoreError("observation belongs to a different X status")
            url = f"https://x.com/{evidence.get('author_key') or 'i'}/status/{identity.external_id}"
            if meta.source_url == url:
                cleaned = clean_body(body,url,evidence)
        if cleaned is None:
            counts["unverified footer left intact"] += 1
    if title == meta.title and cleaned is None:
        return title
    if deferred(row, display, title, counts):
        return
    manifest = [{**{k:a[k] for k in ("role","name","media_type","sha256")},"bytes":a["size"]}
                for a in assets if a["role"]!="markdown"]
    def key(metadata,text):
        return revision_fingerprint(metadata.record(include_origins=False),prior["coverage"],text,manifest)
    if key(meta,body) != prior["fingerprint"]:
        raise CoreError("original revision fingerprint mismatch")
    new_meta = replace(meta,title=title)
    updated = cleaned if cleaned is not None else body
    fingerprint = key(new_meta,updated)
    if db.execute("""SELECT 1 FROM versions WHERE document_id=? AND fingerprint=? AND id<>?
            UNION ALL SELECT 1 FROM delivery_ext_transients
            WHERE collection=? AND identity_digest=? AND fingerprint=? AND version_id<>?""",
            (doc,fingerprint,version,collection,identity_digest(identity),fingerprint,version)).fetchone():
        counts["existing matching revision skipped"] += 1
        print(f"  Skipped {display} / {title[:120]!r} ({doc}): corrected fingerprint already exists")
        return
    if not db.execute("""SELECT 1 FROM library_catalog c JOIN library_keywords k ON k.rowid=c.rowid
            WHERE c.document_id=? AND c.version_id=?""",(doc,version)).fetchone():
        raise CoreError("missing Library search row, reconcile the catalog first")
    for event in db.execute("SELECT * FROM delivery_events WHERE collection=? AND version_id=?",(collection,version)):
        delivery._header(event)
        if event["kind"] == "accepted":
            promoted = db.execute("SELECT manifest_digest FROM delivery_ext_archived WHERE event_id=?",
                                  (event["id"],)).fetchone()
            if delivery.fingerprint(delivery._manifest(db,version)) != (promoted or event)["manifest_digest"]:
                raise CoreError("original delivery manifest mismatch")
    if title != meta.title:
        header = b"\n".join(b"title: "+json.dumps(title).encode() if line.startswith(b"title: ") else line
                             for line in header.split(b"\n"))
    if cleaned is not None:
        parent = str(PurePosixPath(note["path"]).parent)
        paths = {a["sha256"]:posixpath.relpath(a["path"],parent) for a in assets if a["role"]!="markdown"}
        if resolve_asset_links(body.decode(),paths).encode() != physical:
            raise CoreError("ambiguous original attachment links")
        physical = resolve_asset_links(cleaned.decode(),paths).encode()
    new = header+b"\n---\n\n"+physical
    ranges = _sections(db,collection,doc,version,raw,new) if cleaned is not None else []
    projection = db.execute("SELECT * FROM semantic_note_projections WHERE collection=? AND document_id=?",
                            (collection,doc)).fetchone()
    if projection:
        # Preserve the published taxonomy, summary and thread presentation byte for byte.
        # Re-rendering here would also apply unrelated changes to historical notes.
        if projection["version_id"] != version:
            raise CoreError("published note belongs to a different version")
        front, visible = _bytes(lib,projection).split(b"\n---\n\n",1)
        if title != meta.title:
            original = b"\ntitle: " + fields[b"title"] + b"\n"
            if (front+b"\n").count(original) != 1:
                raise CoreError("published title differs from accepted note")
            front = (front+b"\n").replace(original,b"\ntitle: "+json.dumps(title).encode()+b"\n")[:-1]
        if cleaned is not None:
            marker = next(m for m in (THREAD,TIMELINE,REPLY) if body.replace(m,b"",1)==cleaned)
            if visible.count(marker)>1:
                raise CoreError("ambiguous footer in published note")
            visible = visible.replace(marker,b"",1)
        rendered = front+b"\n---\n\n"+visible
        projected = _stage(journal,collection,version,projection,rendered,True)
    digest,size = _stage(journal,collection,version,note,new)
    counts["matching"] += 1
    counts["both" if title!=meta.title and cleaned else "title only" if title!=meta.title else "footer only"] += 1
    if title!=meta.title and counts["both"]+counts["title only"]<=5:
        print(f"  {doc}  {meta.title!r} -> {title!r}")
    if journal is None:
        return title
    db.execute("UPDATE versions SET metadata=json_set(metadata,'$.title',?),fingerprint=? WHERE id=?",
               (title,fingerprint,version))
    db.execute("UPDATE artifacts SET sha256=?,size=? WHERE version_id=? AND role='markdown'",(digest,size,version))
    if projection:
        db.execute("""UPDATE semantic_note_projections SET sha256=?,size=?
                   WHERE collection=? AND document_id=?""",(*projected,collection,doc))
    db.executemany("""UPDATE semantic_sections SET body_sha256=?,total_chars=?,start_char=?,end_char=?
                      WHERE collection=? AND job_id=?""",ranges)
    # Only the two changed FTS columns need rewriting. Leave author keys, tags and dates alone.
    changed = db.execute("""UPDATE library_keywords SET title=?,body=? WHERE rowid=(
        SELECT rowid FROM library_catalog WHERE document_id=? AND version_id=?)""",
        (unicodedata.normalize("NFKC",title).casefold(),unicodedata.normalize("NFKC",indexing_body(new,"tweet")).casefold(),
         doc,version)).rowcount
    if changed != 1:
        raise CoreError("missing Library search row, reconcile the catalog first")
    delivery.refresh_split_manifest(db,collection,version)
    changes[note["path"]] = (note["sha256"],digest)
    if projection:
        changes[projection["path"]] = changes[note["path"]]
    notes.append(note)
    return title


def plan_filename(lib, collection, row, display, title, journal, counts, moves, reserved):
    """Change only the visible note, in its existing folder. Hidden evidence stays put."""
    db = lib.db
    doc, version = row["id"], row["current_version_id"]
    entry = db.execute("""SELECT path,sha256,size,version_id FROM semantic_note_projections
        WHERE collection=? AND document_id=?""", (collection, doc)).fetchone()
    projected = entry is not None
    if not projected:
        entry = db.execute("""SELECT path,sha256,size,version_id FROM artifacts
            WHERE version_id=? AND role='markdown'""", (version,)).fetchone()
    if entry["version_id"] != version:
        raise CoreError("published note belongs to another version")
    old = entry["path"]
    source = PurePosixPath(old)
    names = note_names(tweet_note_stem(title, row["author_key"]), doc)
    if source.name in names:
        return False
    if source.name.startswith("."):
        raise CoreError("hidden accepted note has no visible projection")
    if deferred(row, display, title, counts):
        return False
    for name in names:
        target = str(source.with_name(name))
        key = unicodedata.normalize("NFC",target).casefold()
        if key in reserved or os.path.lexists(lib._path(target)):
            continue
        if not db.execute("""SELECT 1 FROM artifacts WHERE path=?
                UNION ALL SELECT 1 FROM observation_artifacts WHERE path=?
                UNION ALL SELECT 1 FROM semantic_note_projections WHERE path=?""",
                (target,target,target)).fetchone():
            break
    else:
        raise CoreError(f"No free filename for {old}. Check conflicting files before retrying.")
    reserved.add(key)
    moves[old] = target
    counts["renamed"] += 1
    if counts["renamed"] <= 5:
        print(f"  File {source.name!r} -> {name!r}")
    # Changed notes were verified and staged by correct(). Unchanged ones
    # only need a path and digest in the journal, never a second body copy.
    if journal is None or not journal.execute(
            "UPDATE files SET target=? WHERE path=?", (target,old)).rowcount:
        _bytes(lib,entry)
        if journal is not None:
            journal.execute("INSERT INTO files VALUES (?,?,?,?,?,?,NULL,?)",
                (collection,version,int(projected),old,entry["sha256"],entry["sha256"],target))
    if journal is not None:
        query = ("""UPDATE semantic_note_projections SET path=? WHERE version_id=? AND path=?"""
                 if projected else """UPDATE artifacts SET path=? WHERE version_id=? AND path=? AND role='markdown'""")
        if db.execute(query,(target,version,old)).rowcount != 1:
            raise CoreError("visible note changed while planning")
    return True


def publish_note(source, target, original, digest, data):
    if source == target:
        return publish(source,original,digest,data)
    if source.parent != target.parent:
        raise CoreError("cleanup cannot move a note between directories")
    if os.path.lexists(source):
        if data is not None:
            publish(source,original,digest,data)
        elif sha256(read_regular(source)) != digest:
            raise CoreError(f"External edit detected at {source}")
        # Atomic create without overwrite. A crash can leave both names
        # pointing to the same inode. On replay only that case is safe.
        try:
            os.link(source,target,follow_symlinks=False)
        except FileExistsError:
            if target.is_symlink() or not source.samefile(target):
                raise CoreError(f"Filename occupied during cleanup: {target}. Move the conflicting file aside.")
        fsync_dir(target.parent)
        if sha256(read_regular(target)) != digest or not source.samefile(target):
            raise CoreError(f"Cannot verify renamed note at {target}")
        source.unlink()
    elif sha256(read_regular(target)) != digest:
        raise CoreError(f"Renamed note differs from its registered content at {target}")
    fsync_dir(target.parent)


def scan(lib, journal, rename_files=False):
    db=lib.db
    limit=configured().tweet_title_chars
    collections=list_collections(db)
    names=collection_names(db,frozenset(collections))
    total=0
    notes=[]
    changes={}
    moves={}
    reserved=set()
    for collection in collections:
        local_collection_actor(db,collection).require(collection,save=True)
        lib.require_promotion_fence(collection)
        display = names.get(collection, collection)
        counts=Counter()
        rows=db.execute("""SELECT d.id,d.current_version_id,d.namespace,d.external_id,t.author_key,
            d.current_version_id IN (SELECT version_id FROM observations
                WHERE collection=? AND producer='metadata-reconcile') AS corrected,
            EXISTS (SELECT 1 FROM delivery_events e JOIN consumer_deliveries c
                ON c.collection=e.collection AND c.event_id=e.id
                WHERE e.collection=d.collection AND e.version_id=d.current_version_id
                AND e.kind='accepted' AND c.state='leased') AS leased,
            (SELECT j.created_at FROM semantic_reindex_results r
                JOIN semantic_jobs j ON j.collection=r.collection AND j.id=r.job_id
                WHERE r.collection=d.collection
                AND r.document_id=d.id AND r.state='pending') AS pending_since
            FROM documents d JOIN versions v ON v.id=d.current_version_id
            LEFT JOIN tweet_match_index t ON t.document_id=d.id
            WHERE d.collection=? AND d.visibility='active' AND d.namespace IN ('tweet_status','tweet_screenshot')
            AND v.kind='tweet' ORDER BY d.id""",(collection,collection)).fetchall()
        if db.execute("SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",(collection,)).fetchone():
            raise CoreError(f"Finish running indexing jobs in {collection} before cleanup")
        for n,row in enumerate(rows,1):
            try:
                before = counts["matching"]
                title = correct(lib,collection,row,display,limit,journal,counts,changes,notes)
                if rename_files and title is not None:
                    moved = plan_filename(lib,collection,row,display,title,journal,counts,moves,reserved)
                    if moved and counts["matching"] == before:
                        counts["matching"] += 1
            except (CoreError,OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:
                raise CoreError(f"Checking {display} ({collection})/{row['id']} failed: {exc}") from exc
            if n%1000==0:
                print(f"  Checked {n}/{len(rows)}",flush=True)
        if counts["matching"]:
            author_views.check_inventory(lib,collection)
        total+=counts["matching"]
        print(f"{display}: {len(rows)} checked, {dict(counts)}",flush=True)
        if counts["pending reindex proposal"]:
            print("  Skipped posts keep their current tags, summaries and pending proposals. "
                  "Approve or discard in Semantic review → Reindex proposals, then rerun cleanup.")
        if counts["consumer lease outstanding"]:
            print("  Retry leased posts after consumer acknowledgement.")
    if journal is not None and total:
        _refresh_dossiers(db,notes,changes)
        for row in db.execute("SELECT actor,collection,name,state FROM export_checkpoints").fetchall():
            state=json.loads(row["state"])
            for path,digest in state.items():
                if path in changes and digest==changes[path][0]:
                    state[path]=changes[path][1]
            for old in moves.keys() & state.keys():
                if moves[old] in state:
                    raise CoreError("export checkpoint already contains rename target")
                state[moves[old]] = state.pop(old)
            db.execute("UPDATE export_checkpoints SET state=? WHERE actor=? AND collection=? AND name=?",
                       (json.dumps(state),row["actor"],row["collection"],row["name"]))
    print(f"Total: {total} matching posts",flush=True)
    return total


def publish(path, original, digest, data):
    if sha256(data)!=digest:
        raise CoreError("damaged cleanup journal")
    actual=sha256(read_regular(path))
    if actual==digest:
        return
    if actual!=original:
        raise CoreError(f"External edit detected at {path}. Preserve it and restore the backed-up file before retrying.")
    fd,name=tempfile.mkstemp(dir=path.parent,prefix=".docsrc-title-")
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name,path)
        fsync_dir(path.parent)
        verify(path,digest,len(data))
    finally:
        Path(name).unlink(missing_ok=True)


def finish(lib, path, concurrency):
    """Roll forward only after SQLite committed the new digests as one unit."""
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as journal:
        if journal.execute("SELECT id FROM owner").fetchone()!=(lib.installation.id,):
            raise CoreError("Cleanup journal belongs to a different installation")
        # Older interrupted cleanups only have in-place writes.
        target = "coalesce(target,path)" if any(r[1]=="target" for r in journal.execute("PRAGMA table_info(files)")) else "path"
        rows = journal.execute(f"SELECT collection,version,projected,path,original,digest,data,{target} FROM files")
        collection,version,projected,source,old,new,_,destination = rows.fetchone()
        query = ("""SELECT path,sha256 FROM semantic_note_projections WHERE collection=? AND version_id=?"""
                 if projected else """SELECT path,sha256 FROM artifacts WHERE version_id=? AND role='markdown'""")
        registered=lib.db.execute(query,(collection,version) if projected else (version,)).fetchone()
        if registered and tuple(registered)==(source,old):
            print("Prior transaction rolled back. No notes changed.")
        else:
            if not registered or tuple(registered)!=(destination,new):
                raise CoreError("Registry does not match cleanup journal")
            collections=set()
            total=journal.execute("SELECT count(*) FROM files").fetchone()[0]
            # SQLite and the installation lock stay on the main thread. Overlap
            # independent fsyncs, bounding the number of Markdown files in flight.
            with ThreadPoolExecutor(max_workers=concurrency) as workers:
                pending = deque()
                for n,(collection,version,projected,source,original,digest,data,relative) in enumerate(
                        journal.execute(f"SELECT collection,version,projected,path,original,digest,data,{target} FROM files"),1):
                    query = ("""SELECT sha256 FROM semantic_note_projections
                                WHERE collection=? AND version_id=? AND path=?""" if projected else
                             """SELECT a.sha256 FROM artifacts a JOIN versions v ON v.id=a.version_id
                                JOIN documents d ON d.id=v.document_id AND d.current_version_id=v.id
                                WHERE d.collection=? AND v.id=? AND a.path=? AND a.role='markdown'""")
                    record=lib.db.execute(query,(collection,version,relative)).fetchone()
                    if not record or record[0]!=digest:
                        raise CoreError(f"Journal path or digest differs for {collection}/{version}")
                    pending.append(workers.submit(publish_note,lib._path(source),lib._path(relative),original,digest,data))
                    collections.add(collection)
                    if len(pending)>=concurrency:
                        pending.popleft().result()
                    if n%1000==0 or n==total:
                        while pending:
                            pending.popleft().result()
                        print(f"[{n}/{total}] Verified note files",flush=True)
            for collection in collections:
                author_views.refresh(lib,collection)
    path.unlink()
    fsync_dir(path.parent)


def run(state: Path, apply: bool, concurrency: int = 4, rename_files: bool = False) -> None:
    state = normalized_root(state)
    # Avoid creating instance.lock in an unrelated directory during discovery.
    if not (state / "registry.sqlite3").exists():
        raise InstallationNotInitialized()
    with open_installation(state,resume_x_cleanup=apply) as (installation,db):
        lib=Library(installation,db)
        path=installation.state/X_CLEANUP_JOURNAL
        print(f"{'APPLY' if apply else 'DRY RUN'}  {installation.state}",flush=True)
        if path.exists():
            finish(lib,path,concurrency)
        if not apply:
            db.execute("PRAGMA query_only=ON")
            scan(lib,None,rename_files)
            return
        lib.recover()
        # First build a private disk-backed redo journal and validate every collection.
        # No file is replaced during planning. Publish the journal durably BEFORE
        # committing the registry, so both sides of the commit are recoverable.
        fd,name=tempfile.mkstemp(prefix=".x-cleanup-",dir=installation.state)
        os.close(fd)
        try:
            with closing(sqlite3.connect(name)) as journal:
                journal.execute("CREATE TABLE owner(id TEXT)")
                journal.execute("CREATE TABLE files(collection TEXT,version TEXT,projected INTEGER,path TEXT UNIQUE,original TEXT,digest TEXT,data BLOB,target TEXT UNIQUE)")
                journal.execute("INSERT INTO owner VALUES (?)",(installation.id,))
                db.execute("BEGIN IMMEDIATE")
                if not scan(lib,journal,rename_files):
                    db.rollback()
                    return
                journal.commit()
            os.replace(name,path)
            fsync_dir(path.parent)
            db.commit()
            finish(lib,path,concurrency)
        except (CoreError,OSError,ValueError,sqlite3.Error) as exc:
            db.rollback()
            remedy=("Keep Docsrc stopped. Resolve the error and repeat --apply to resume."
                    if path.exists() else "Cleanup rolled back before replacing any notes.")
            raise CoreError(f"{exc}. {remedy}") from exc
        finally:
            Path(name).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--installation", type=Path, help="Server state directory containing registry.sqlite3 (uses doc defaults)")
    parser.add_argument("--all-collections", action="store_true", required=True, help="Scan every collection")
    parser.add_argument("--rename-files", action="store_true", help="Also rename visible tweet Markdown files to @handle — title.md")
    parser.add_argument("--workers", type=int, choices=range(1,17), default=4, metavar="1-16",
                        help="Concurrent Markdown file writes (default 4)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    mode.add_argument("--apply", action="store_true", help="Rewrite and verify existing notes")
    args = parser.parse_args()
    try:
        if args.installation is None:
            args.installation = default_state()
        run(args.installation, args.apply, args.workers, args.rename_files)
    except InstallationNotInitialized:
        parser.exit(1, f"Docsrc: No initialized installation at {args.installation.expanduser().absolute()}. "
                    "In Settings → Credentials → Installation → Paths and installation ID, copy State directory. "
                    "Stop the server and rerun as the service user with --installation pointing to that directory "
                    "(contains registry.sqlite3). The Library path is separate.\n")
    except (CoreError, OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Docsrc: {error}\n")
