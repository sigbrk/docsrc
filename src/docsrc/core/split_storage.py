"""Relocate a verified, unpublished server split without editing its source vault."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import PurePosixPath
import posixpath
import re
from urllib.parse import quote, unquote

from markdown_it import MarkdownIt

from .commands import IntegrityError
from .delivery import refresh_split_manifest
from .filesystem import MAX_MANAGED_BYTES, checked_dir, fsync_dir, verify, write_new
from .library import Library, revision_fingerprint
from .models import sha256
from .representation import LEGACY_FORMAT, LEGACY_ROLE, read_representation
from .semantic_dossiers import member_digest
from .semantic_sections import Section, digest as section_digest

_MARKDOWN = MarkdownIt("commonmark")
_LINK = re.compile(r"\[\[(?P<wiki>[^\]|\r\n]+)(?:\|[^\]\r\n]*)?\]\]"
                   r"|\]\((?:<(?P<angle>[^>\r\n]+)>|(?P<plain>[^\s()<>]+))(?=[\s)])")
_CONTAINER = r"(?:[ \t]*(?:>|(?:[-+*]|\d{1,9}[.)])[ \t]+))*[ \t]*"
_REFERENCE = re.compile(rf"^{_CONTAINER}\[(?:\\[^\r\n]|[^\\\]\r\n])+\]:[ \t]*"
                        rf"(?:(?:\r\n|\r|\n){_CONTAINER})?")
_TICKS = re.compile(r"`+")


def _relocated_path(path: str, old: str, new: str) -> str:
    parts = PurePosixPath(path).parts
    if parts[0] == old:
        return "/".join((new, *parts[1:]))
    if parts[:3] == (".docsrc", "assets", old):
        return "/".join((*parts[:2], new, *parts[3:]))
    raise IntegrityError("split artifact is outside its original vault folder")


def _target(raw: str, path: str, paths: dict[str, str], wiki: bool) -> str:
    match = re.fullmatch(r"([^#^?]*)(.*)", raw)
    locator, suffix = match.groups()
    name = unquote(locator)
    if not name or name.startswith("/") or "\\" in name or ":" in name:
        return raw
    parent = posixpath.dirname(path)
    relative = posixpath.normpath(posixpath.join(parent, name))
    for candidate, rooted in ((relative, False), (name, True)):
        owned = candidate
        if wiki and candidate not in paths and candidate + ".md" in paths:
            owned += ".md"
        if owned not in paths:
            continue
        keep_rooted = rooted and wiki
        relocated = paths[owned] if keep_rooted else posixpath.relpath(paths[owned], posixpath.dirname(paths[path]))
        if owned != candidate:
            relocated = relocated.removesuffix(".md")
        if relocated == (name if rooted else posixpath.normpath(name)):
            return raw
        if wiki and not rooted and name.startswith("./") and not relocated.startswith("../"):
            relocated = "./" + relocated
        return (relocated if wiki and locator == name else quote(relocated, safe="/.-_~")) + suffix
    return raw


def _escaped(text: str, index: int) -> bool:
    start = index
    while start and text[start - 1] == "\\":
        start -= 1
    return (index - start) % 2 == 1


def _inline_code(text: str) -> list[tuple[int, int]]:
    """Match equal backtick runs once, including spans across wrapped lines."""
    runs = list(_TICKS.finditer(text))
    closing = {}
    next_by_width = {}
    for index, run in reversed(list(enumerate(runs))):
        width = run.end() - run.start()
        if width in next_by_width:
            closing[index] = next_by_width[width]
        next_by_width[width] = index
    spans = []
    index = 0
    while index < len(runs):
        run = runs[index]
        if index in closing and not _escaped(text, run.start()):
            end = closing[index]
            spans.append((run.start(), runs[end].end()))
            index = end + 1
        else:
            index += 1
    return spans


def _rewrite(body: str, target: Callable[[str, bool], str]) -> tuple[str, list[tuple[int, int, int]]]:
    if "[" not in body:
        return body, []
    offsets = [0, *(match.end() for match in re.finditer(r"\r\n|\r|\n", body))]
    if offsets[-1] != len(body):
        offsets.append(len(body))
    env = {}
    replacements = []
    for token in _MARKDOWN.parse(body, env):
        if token.type != "inline" or token.map is None:
            continue
        first, after = token.map
        offset = offsets[first]
        block = body[offset:offsets[after]]
        code = iter(_inline_code(block))
        span = next(code, None)
        for link in _LINK.finditer(block):
            while span and span[1] <= link.start():
                span = next(code, None)
            if (span and span[0] <= link.start()) or _escaped(block, link.start()):
                continue
            start, end = link.span(link.lastgroup)
            raw = link[link.lastgroup]
            value = target(raw, link.lastgroup == "wiki")
            if value != raw:
                replacements.append((offset + start, offset + end, value))
    for reference in env.get("references", {}).values():
        first, after = reference["map"]
        offset = offsets[first]
        block = body[offset:offsets[after]]
        match = _REFERENCE.match(block)
        if not match:
            continue
        start = match.end()
        dest = _MARKDOWN.helpers.parseLinkDestination(block, start, len(block))
        if not dest.ok or _MARKDOWN.normalizeLink(dest.str) != reference["href"]:
            continue
        value = target(dest.str, False)
        if value != dest.str:
            end = dest.pos
            if block[start] == "<":
                start += 1
                end -= 1
            replacements.append((offset + start, offset + end, value))
    pieces, edits = [], []
    cursor = 0
    for start, end, value in sorted(replacements):
        if start < cursor:
            raise IntegrityError("overlapping links in copied Markdown")
        pieces.extend((body[cursor:start], value))
        edits.append((start, end, len(value)))
        cursor = end
    return "".join((*pieces, body[cursor:])), edits


def _note(raw: bytes, path: str, paths: dict[str, str]) -> bytes:
    text = raw.decode("utf-8")
    lines = text.splitlines(keepends=True)
    header_size = 0
    if lines and lines[0].lstrip("\ufeff").rstrip("\r\n") == "---":
        for index, line in enumerate(lines[1:], 1):
            if line.rstrip("\r\n") == "---":
                header_size = index + 1
                break
    header = lines[:header_size]
    if any(line.startswith("docsrc_version_id: ") for line in header):
        for index, line in enumerate(header):
            if not line.startswith("assets: "):
                continue
            assets = json.loads(line[len("assets: "):])
            old_parent, new_parent = (posixpath.dirname(p) for p in (path, paths[path]))
            changed = False
            for asset in assets:
                original = posixpath.normpath(posixpath.join(old_parent, asset["path"]))
                if original in paths:
                    moved = posixpath.relpath(paths[original], new_parent)
                    if moved != asset["path"]:
                        asset["path"] = moved
                        changed = True
            if changed:
                header[index] = "assets: " + json.dumps(assets, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"
    body, _ = _rewrite("".join(lines[header_size:]), lambda raw, wiki: _target(raw, path, paths, wiki))
    return ("".join(header) + body).encode("utf-8")


def _section_updates(db, version: str, kind: str, old: bytes, new: bytes, path: str, paths: dict) -> list[tuple]:
    rows = db.execute("SELECT * FROM semantic_sections WHERE version_id=?", (version,)).fetchall()
    if not rows:
        return []
    from .semantic_pipeline import indexing_body
    before, after = indexing_body(old, kind), indexing_body(new, kind)
    if before == after:
        return []
    rewritten, edits = _rewrite(before, lambda raw, wiki: _target(raw, path, paths, wiki))
    if rewritten != after:
        raise IntegrityError("could not rebase copied semantic section ranges")

    def shifted(index: int) -> int:
        delta = 0
        for start, end, length in edits:
            if index <= start:
                break
            if index < end:
                return start + delta + ((index - start) * length // (end - start))
            delta += length - (end - start)
        return index + delta

    updates = []
    for row in rows:
        if (row["body_sha256"], row["total_chars"]) != (section_digest(before), len(before)):
            raise IntegrityError("copied semantic section is bound to unexpected Markdown")
        section = Section(row["mode"], section_digest(after), len(after),
                          shifted(row["start_char"]), shifted(row["end_char"]))
        updates.append((section.body_sha256, section.total_chars, section.start, section.end,
                        row["collection"], row["job_id"]))
    return updates


def _save_changed(library: Library, path: str, old: bytes, changed: bytes) -> tuple[str, int]:
    if len(changed) > MAX_MANAGED_BYTES:
        raise IntegrityError("relocated Markdown exceeds its managed size limit")
    file = library._path(path)
    verify(file, sha256(old), len(old))
    file.unlink()
    write_new(file, changed)
    return sha256(changed), len(changed)


def relocate(library: Library, collection: str, old: str, new: str, entries: list[dict]) -> None:
    """Move only the verified copy, preserving bytes for all files whose links stay valid."""
    db = library.db
    if db.execute("SELECT 1 FROM consumer_subscriptions").fetchone():
        raise IntegrityError("cannot relocate a split with existing delivery subscriptions")
    paths = {entry["path"]: _relocated_path(entry["path"], old, new)
             for entry in entries if entry["root"] == "library"}
    for parent in (library.installation.library, library.installation.library / ".docsrc" / "assets"):
        if os.path.lexists(parent / old):
            checked_dir(parent / old)
            if os.path.lexists(parent / new):
                raise IntegrityError("copied vault folder already exists")
            os.rename(parent / old, parent / new)
            fsync_dir(parent)

    changes = {}
    proof_updates = []
    section_updates = []
    affected = set()
    notes = db.execute("""SELECT a.*,v.kind FROM artifacts a JOIN versions v ON v.id=a.version_id
                           WHERE a.role='markdown'""").fetchall()
    for note in notes:
        path, version = note["path"], note["version_id"]
        original = verify(library._path(paths[path]), note["sha256"], note["size"])
        changed = _note(original, path, paths)
        if original == changed:
            continue
        section_updates.extend(_section_updates(db, version, note["kind"], original, changed, path, paths))
        changes[path] = _save_changed(library, paths[path], original, changed)
        affected.add(version)
        for proof in db.execute("SELECT * FROM artifacts WHERE version_id=? AND role=?", (version, LEGACY_ROLE)):
            prior = library._path(paths[proof["path"]])
            value = json.loads(verify(prior, proof["sha256"], proof["size"]))
            if not isinstance(value, dict) or value.get("format") != LEGACY_FORMAT:
                raise IntegrityError("invalid copied legacy representation")
            if value.get("markdown_sha256") != note["sha256"]:
                continue
            if not isinstance(value.get("logical_markdown"), str):
                raise IntegrityError("invalid logical Markdown in copied legacy representation")
            value["markdown_sha256"] = changes[path][0]
            value["logical_markdown"], _ = _rewrite(value["logical_markdown"],
                                                    lambda raw, wiki: _target(raw, path, paths, wiki))
            data = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
            digest = sha256(data)
            relative = prior.with_name(digest).relative_to(library.installation.library).as_posix()
            fresh = library._path(relative)
            if not os.path.lexists(fresh):
                write_new(fresh, data)
            verify(fresh, digest, len(data))
            proof_updates.append((relative, digest, len(data), version, proof["name"], paths[proof["path"]]))
    for note in db.execute("SELECT * FROM semantic_note_projections").fetchall():
        path = note["path"]
        original = verify(library._path(paths[path]), note["sha256"], note["size"])
        changed = _note(original, path, paths)
        if original != changed:
            changes[path] = _save_changed(library, paths[path], original, changed)

    accepted = {note["version_id"]: note for note in notes}
    checkpoint_changes = {note["path"]: (note["sha256"], changes[note["path"]][0])
                          for note in notes if note["path"] in changes}
    for projection in db.execute("SELECT version_id,path FROM semantic_note_projections"):
        note = accepted[projection["version_id"]]
        if note["path"] in checkpoint_changes:
            checkpoint_changes[projection["path"]] = checkpoint_changes[note["path"]]
    with db:
        for table in ("artifacts", "observation_artifacts", "semantic_note_projections"):
            rows = db.execute(f"SELECT DISTINCT path,sha256,size FROM {table}").fetchall()
            db.executemany(f"UPDATE {table} SET path=?,sha256=?,size=? WHERE path=?",
                           ((paths[r["path"]], *changes.get(r["path"], (r["sha256"], r["size"])), r["path"]) for r in rows))
        db.executemany("""UPDATE artifacts SET path=?,sha256=?,size=? WHERE version_id=? AND name=?
                           AND path=? AND role='legacy_representation'""",
                       proof_updates)
        db.executemany("""UPDATE semantic_sections SET body_sha256=?,total_chars=?,start_char=?,end_char=?
                           WHERE collection=? AND job_id=?""", section_updates)
        db.execute("UPDATE collection_storage SET storage_key=? WHERE collection=?", (new, collection))
        # Export checkpoints track accepted Markdown hashes, even for visible projections.
        for row in db.execute("SELECT actor,name,state FROM export_checkpoints").fetchall():
            state = {}
            for path, digest in json.loads(row["state"]).items():
                prior, updated = checkpoint_changes.get(path, (digest, digest))
                state[paths[path]] = updated if digest == prior else digest
            db.execute("UPDATE export_checkpoints SET state=? WHERE actor=? AND collection=? AND name=?",
                       (json.dumps(state), row["actor"], collection, row["name"]))
        _refresh_dossiers(db, notes, changes)
        for version in sorted(affected):
            refresh_split_manifest(db, collection, version)
    for prior in {update[-1] for update in proof_updates}:
        if db.execute("""SELECT 1 FROM artifacts WHERE path=? UNION ALL
                         SELECT 1 FROM observation_artifacts WHERE path=?""", (prior, prior)).fetchone() is None:
            file = library._path(prior)
            file.unlink()
            fsync_dir(file.parent)
    for version in sorted(affected):
        document = db.execute("SELECT document_id FROM versions WHERE id=?", (version,)).fetchone()[0]
        row, artifacts, _, _, body = read_representation(library, document, version)
        manifest = [{k: a[k] for k in ("role", "name", "media_type", "sha256", "size")}
                    for a in artifacts if a["role"] != "markdown"]
        with db:
            db.execute("UPDATE versions SET fingerprint=? WHERE id=?",
                       (revision_fingerprint(json.loads(row["metadata"]), row["coverage"], body, manifest), version))


def _refresh_dossiers(db, notes, changes) -> None:
    previous = {note["version_id"]: note["sha256"] for note in notes if note["path"] in changes}
    if not previous:
        return
    for row in db.execute("SELECT collection,job_id,member_digest FROM semantic_dossier_runs").fetchall():
        members = [dict(member) for member in db.execute("""SELECT i.document_id,i.version_id,a.sha256 AS markdown_sha256
            FROM semantic_job_items i JOIN artifacts a ON a.version_id=i.version_id AND a.role='markdown'
            WHERE i.collection=? AND i.job_id=?""", (row["collection"], row["job_id"]))]
        if not any(member["version_id"] in previous for member in members):
            continue
        old = [{**member, "markdown_sha256": previous.get(member["version_id"], member["markdown_sha256"])}
               for member in members]
        if member_digest(old) == row["member_digest"]:
            db.execute("UPDATE semantic_dossier_runs SET member_digest=? WHERE collection=? AND job_id=?",
                       (member_digest(members), row["collection"], row["job_id"]))
