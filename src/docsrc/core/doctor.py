"""Read-only scoped library audit. Never repair, retrieve, or delete."""
from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import PurePosixPath
import re
import shutil
import stat

from .catalog import Catalog
from .collections import storage_key
from .commands import Actor, CoreError
from .filesystem import managed_path, read_regular, verify
from .library import Library
from .status import status

TOOLS = ("pdftotext", "pdfinfo", "pdfimages", "mutool", "pandoc", "ebook-convert",
         "mac-ocr", "tesseract", "sips", "ffmpeg", "ffprobe", "mlx_whisper", "yt-dlp", "codex")
MAX_FINDINGS = 10000


def _untracked_metadata(path: PurePosixPath, info: os.stat_result) -> str | None:
    """Classify only known regular bookkeeping files, never managed artifacts.

    Do not blanket-ignore hidden files, raw folders, Git-ignored files or
    legacy directories: these can contain real, unregistered source data.
    """
    if not stat.S_ISREG(info.st_mode):
        return None
    if path.name in {".DS_Store", "._.DS_Store", "Thumbs.db", "desktop.ini"}:
        return "filesystem_metadata"
    if path.name in {".gitkeep", ".keep"} and info.st_size == 0:
        return "empty_directory_marker"
    if path.name == ".ingest-generated" and path.parts[0] == "reference":
        # Legacy book sidecars and document asset directories use this exact
        # marker. Other hidden files and the contents of these folders remain
        # subject to the ordinary audit.
        if ((len(path.parts) >= 4 and path.parts[1] == "books")
                or (len(path.parts) >= 5 and path.parts[1:3] == ("documents", "assets"))):
            return "legacy_generated_marker"
    return None


def _legacy_views(library: Library, collection: str) -> dict[str, tuple[str, int]]:
    """Only the exact derived pages inventoried during verified adoption.

    A newly placed or edited page is not silently treated as disposable.
    Checkpoint restores without the historical inventory are conservative.
    """
    if collection != "reference":
        return {}
    report = library.installation.state / "legacy-adoption-reference.json"
    if not os.path.lexists(report):
        return {}
    data = json.loads(read_regular(report, 256 * 1024**2))
    if not isinstance(data, dict):
        raise ValueError("invalid adoption report")
    if "reference_inventory" not in data:
        return {}
    if data.get("format") != "DocsrcLegacyMigration/v1" or data.get("collection") != collection:
        raise ValueError("invalid adoption report scope")
    views = {}
    retained = data["reference_inventory"]["retained"]
    if not isinstance(retained, list):
        raise ValueError("invalid retained inventory")
    for entry in retained:
        if not isinstance(entry, dict):
            raise ValueError("invalid retained entry")
        if entry.get("classification") != "legacy_generated_view" or entry.get("kind") != "file":
            continue
        path = entry["path"]
        rel = PurePosixPath(path)
        if (rel.as_posix() != path or ".." in rel.parts or rel.suffix.lower() != ".md"
                or not (rel.parts[:2] == ("reference", "views")
                        or rel.parts[:3] == ("reference", "tweets", "authors"))):
            continue
        digest, size = entry["sha256"], entry["bytes"]
        if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(size) is not int or size < 0 or path in views):
            raise ValueError("invalid legacy view manifest entry")
        views[path] = (digest, size)
    return views


def doctor(library: Library, actor: Actor, collection: str, *, deep: bool = False,
           all_findings: bool = False) -> dict:
    health = status(library, actor, collection)
    db = library.db
    root = library.installation.library
    key = storage_key(db, collection)
    scope = (PurePosixPath(key), PurePosixPath(".docsrc/assets") / key)
    limit = MAX_FINDINGS if all_findings else 100
    findings: list[dict] = []
    counts: Counter = Counter()
    ignored: Counter = Counter()
    acknowledged: Counter = Counter()
    acknowledged_by_note: Counter = Counter()

    def finding(code: str, path: str | None = None, target: str | None = None) -> None:
        counts[code] += 1
        if len(findings) < limit:
            findings.append({"code": code, **({"path": path} if path is not None else {}),
                             **({"target": target[:2048]} if target is not None else {})})

    # Database health is installation-wide; expose only the result, never other
    # collections' rows. All file and catalog findings are collection-scoped.
    if any(row[0] != "ok" for row in db.execute("PRAGMA quick_check")):
        finding("registry_integrity")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        finding("registry_foreign_key")
    if Catalog(library).missing_count(actor, collection):
        finding("missing_catalog_projection")
    if health["recovery_required"]:
        finding("pending_recovery")
    if health["uncertain_vision_attempts"]:
        finding("uncertain_vision_attempt")

    if deep:
        from .transient import verified_manifest
        for transient in db.execute("SELECT * FROM delivery_ext_transients WHERE collection=? AND state='owned'",(collection,)):
            try:
                verified_manifest(library,transient)
            except (CoreError,OSError,ValueError):
                finding("transient_payload_unverified","state:transient/"+transient["version_id"])
    records = db.execute("""
        SELECT a.path,a.sha256,a.size,
               (a.role='markdown' AND s.current_version_id=v.id) AS current_markdown,
               (s.visibility='active' AND s.current_version_id=v.id) AS active_artifact
          FROM artifacts a JOIN versions v ON a.version_id=v.id
          JOIN documents s ON v.document_id=s.id WHERE s.collection=?
        UNION ALL SELECT path,sha256,size,0,0 FROM observation_artifacts WHERE collection=?
        UNION ALL SELECT path,sha256,size,1,0 FROM semantic_note_projections WHERE collection=?
        ORDER BY path
    """, (collection, collection, collection))
    owned: dict[str, tuple[str, int, bool, bool]] = {}
    for row in records:
        path = row["path"]
        value = (row["sha256"], row["size"], bool(row["current_markdown"]), bool(row["active_artifact"]))
        previous = owned.get(path)
        if previous is not None:
            if previous[:2] != value[:2]:
                finding("conflicting_artifact_manifests", path)
            value = (value[0], value[1], value[2] or previous[2], value[3] or previous[3])
        owned[path] = value

    from .author_views import inventory, conflict_copy, author_view_root
    generated = set()
    view_entries = {}
    view_conflicts = Counter()
    try:
        views = inventory(library,collection)
        if views is not None:
            if not views["complete"]:
                finding("author_views_need_refresh")
            for entry in views["files"]:
                owned[entry["path"]]=(entry["sha256"],entry["size"],True,True)
                generated.add(entry["path"])
                view_entries[entry["path"]]=entry
    except (CoreError,OSError,ValueError):
        finding("author_views_manifest_unverified")
    available: set[str] = set()
    verified_notes: list[tuple[str, str, int]] = []
    hashed = 0
    for path, (digest, size, current, active) in owned.items():
        relative = PurePosixPath(path)
        if not any(base in relative.parents for base in scope):
            # Never read outside the selected collection even if the registry is corrupt.
            finding("out_of_scope_artifact", path)
            continue
        try:
            file = managed_path(root, path)
            mode = file.lstat()
            if not stat.S_ISREG(mode.st_mode):
                finding("unsafe_artifact", path)
            elif mode.st_size != size:
                finding("artifact_size_mismatch", path)
            else:
                if deep or current:
                    verify(file, digest, size)
                    hashed += 1
                    # Historic versions remain byte-verified, but dangling
                    # navigation in immutable superseded snapshots is not a
                    # live link defect. Active section Markdown is audited.
                    if active and path.endswith(".md"):
                        verified_notes.append((path,digest,size))
                available.add(path)
        except (CoreError, OSError):
            finding("artifact_missing_or_unverified", path)

    try:
        legacy_views = _legacy_views(library, collection)
    except (CoreError, OSError, ValueError, KeyError, TypeError):
        finding("legacy_adoption_inventory_unverified")
        legacy_views = {}

    # Untracked objects are review candidates, never deletion instructions.
    # Read only known legacy derived files to verify their classification.
    def scan(base: PurePosixPath) -> None:
        directory = root.joinpath(*base.parts)
        if not os.path.lexists(directory):
            return
        try:
            # Validate all ancestors as well as the scan root; do not follow
            # symlinks to another collection or an external directory.
            managed_path(root, (base / "probe").as_posix())
        except (CoreError, OSError):
            finding("unsafe_scan_root", base.as_posix())
            return
        for parent, dirs, files in os.walk(directory, followlinks=False,
                                           onerror=lambda _: finding("directory_unreadable")):
            dirs.sort()
            files.sort()
            for name in dirs[:]:
                path = os.path.join(parent, name)
                if os.path.islink(path):
                    dirs.remove(name)
                    finding("untracked_symlink", os.path.relpath(path, root))
            for name in files:
                path = os.path.relpath(os.path.join(parent, name), root)
                if path not in owned:
                    try:
                        info = (root/path).lstat()
                    except OSError:
                        finding("untracked_file", path)
                        continue
                    reason = _untracked_metadata(PurePosixPath(path), info)
                    if reason is not None:
                        ignored[reason] += 1
                        continue
                    if stat.S_ISREG(info.st_mode) and author_view_root(key,PurePosixPath(path)) is not None:
                        try:
                            copy=conflict_copy(library,collection,path,view_entries)
                        except (CoreError,OSError,ValueError):
                            copy=None
                        if copy:
                            view_conflicts["identical" if copy["identical"] else "divergent"]+=1
                            if copy["identical"]:
                                ignored["generated_view_sync_copy"]+=1
                            else:
                                finding("generated_view_sync_conflict",path,copy["canonical"])
                            continue
                    if path in legacy_views and stat.S_ISREG(info.st_mode):
                        try:
                            verify(managed_path(root, path), *legacy_views[path])
                        except (CoreError, OSError, ValueError):
                            finding("legacy_view_changed_or_unverified", path)
                        else:
                            ignored["legacy_generated_view"] += 1
                            available.add(path)
                            continue
                        available.add(path)
                        continue
                    if stat.S_ISLNK(info.st_mode):
                        finding("untracked_symlink", path)
                    else:
                        finding("untracked_file", path)
                        if stat.S_ISREG(info.st_mode):
                            available.add(path)

    for base in scope:
        scan(base)
    from .link_audit import audit_links, LinkInventory
    link_inventory = LinkInventory(available)
    from .legacy_cleanup import acknowledgements
    try:
        acks=acknowledgements(library) if collection=="reference" else {}
    except (CoreError,OSError,ValueError,KeyError,TypeError):
        finding("legacy_link_acknowledgements_unverified")
        acks={}
    # Generated annual pages repeat canonical tweet content. Do not count
    # an acknowledged unavailable original again in those derived pages.
    # Use only exact vault-root screenshot targets from verified active notes.
    visible_paths={r["accepted_path"]:r["path"] for r in db.execute("""SELECT a.path AS accepted_path,p.path
        FROM semantic_note_projections p JOIN artifacts a ON a.version_id=p.version_id AND a.role='markdown'
        WHERE p.collection=?""",(collection,))}
    active_targets={target for path,digest,size in verified_notes if path not in generated
                    for target in acks.get((visible_paths.get(path,path),digest),set())
                    if visible_paths.get(path,path).startswith("reference/tweets/posts/")
                    and target.startswith("reference/tweets/raw/")}
    for path,digest,size in verified_notes:
        try:
            body=verify(managed_path(root,path),digest,size).decode("utf-8")
            for code,target in audit_links(body,path,link_inventory):
                if code=="unresolved_local_link" and (target in acks.get((visible_paths.get(path,path),digest),set())
                        or path in generated and target in active_targets):
                    acknowledged[code]+=1
                    acknowledged_by_note[path]+=1
                else:
                    finding(code,path,target)
        except (CoreError,OSError,UnicodeError):
            finding("link_audit_unverified_note",path)
    duplicate_groups = db.execute("""
        SELECT count(*) FROM (
            SELECT a.sha256 FROM artifacts a JOIN documents s ON s.current_version_id=a.version_id
            WHERE s.collection=? AND s.visibility='active' AND a.role='original'
            GROUP BY a.sha256 HAVING count(DISTINCT s.id)>1
        )
    """, (collection,)).fetchone()[0]
    return {"collection": collection, "deep": deep, "status": health,
            "registered_files": len(owned), "hashed_files": hashed,
            "dependencies": {tool: shutil.which(tool) is not None for tool in TOOLS},
            "duplicate_original_review_groups": duplicate_groups,
            "generated_view_sync_copies": dict(view_conflicts),
            "ignored_untracked_counts": dict(ignored),
            "acknowledged_legacy_link_counts": dict(acknowledged),
            "acknowledged_legacy_link_notes": dict(acknowledged_by_note),
            "finding_counts": dict(counts), "findings": findings,
            "omitted_findings": sum(counts.values())-len(findings),
            "ok": not counts}
