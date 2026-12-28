"""Remove routine thread notices from current Library posts, offline.

Stop Docsrc and back up the installation and library together first. Run from
the checkout with uv run --locked python tools/clean_x_notices.py --all-collections
and add --apply after reviewing the preview. Each change is a recoverable
Library revision, never an in-place edit or a new consumer offer. Previous
versions, pending deliveries, staged captures and withdrawn posts stay intact.
Captured sorting reflects the new revision date. Approved tags and current
summaries are preserved. No providers are contacted.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from docsrc.core.author_views import check_inventory
from docsrc.core.collections import collection_names, list_collections, local_collection_actor
from docsrc.core.commands import CoreError, IntakeRequest
from docsrc.core.filesystem import verify
from docsrc.core.installation import default_state, open_installation
from docsrc.core.library import Library, packet_fingerprint
from docsrc.core.models import AdmissionPolicy, DocumentPacket, Provenance
from docsrc.core.representation import read_packet, read_representation
from docsrc.core.semantic_notes import publish, visible_path
from docsrc.core.semantic_registry import require_unclaimed_sources
from docsrc.core.transient import find as find_transient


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


def correction(lib: Library, collection: str, doc: str, version: str, status: str) -> DocumentPacket | None:
    _, artifacts, identity, meta, body = read_representation(lib, doc, version)
    if not any(marker in body for marker in (THREAD, TIMELINE, REPLY)):
        return None
    if identity.namespace != "tweet_status" or identity.external_id != status:
        raise CoreError("registered X identity differs from the note")
    record = next((a for a in artifacts if (a["role"], a["name"]) == ("provenance", "observation.json")), None)
    if not record:
        print(f"  Skipped {collection}/{doc}: missing native X observation")
        return None
    evidence = json.loads(verify(lib._path(record["path"]), record["sha256"], record["size"]))
    if evidence["status_id"] != status:
        raise CoreError("observation belongs to a different X status")
    url = f"https://x.com/{evidence.get('author_key') or 'i'}/status/{status}"
    cleaned = clean_body(body, url, evidence) if meta.source_url == url else None
    if cleaned is None:
        print(f"  Skipped {collection}/{doc}: cannot verify the generated X footer")
        return None
    note = next(a for a in artifacts if a["role"] == "markdown")
    visible_path(lib, collection, doc, version, note["path"])
    packet = read_packet(lib, doc, version)
    if packet.markdown != body:
        raise CoreError("post changed during inspection")
    updated = replace(packet, markdown=cleaned, provenance=Provenance(
        "x-notice-cleanup", datetime.now(timezone.utc), f"Removed generated notice from {version}"))
    if lib.db.execute("SELECT 1 FROM versions WHERE document_id=? AND fingerprint=?",
                      (doc, packet_fingerprint(updated))).fetchone() or find_transient(lib.db, collection, updated):
        raise CoreError("cleaned content already has a historical or forwarded revision; review before proceeding")
    require_unclaimed_sources(lib.db, collection, {doc})
    if lib.db.execute("""SELECT 1 FROM semantic_reindex_results
            WHERE collection=? AND document_id=? AND state='pending'""",(collection,doc)).fetchone():
        raise CoreError("approve or discard the pending reindex proposal before cleanup")
    if lib.db.execute("""SELECT 1 FROM semantic_sections p JOIN semantic_jobs j
            ON (j.collection,j.id)=(p.collection,p.job_id)
            WHERE p.collection=? AND p.document_id=? AND p.version_id=? AND j.state='succeeded'
            AND NOT EXISTS (SELECT 1 FROM semantic_classifications c
                WHERE (c.collection,c.document_id,c.version_id)=(p.collection,p.document_id,p.version_id))""",
            (collection,doc,version)).fetchone():
        raise CoreError("finish partial section indexing before cleanup")
    return updated


def semantic_state(db: sqlite3.Connection, collection: str, doc: str, version: str) -> tuple:
    """Compare classification provenance, freshness and exact approved memberships."""
    row = db.execute("""SELECT job_id,summary,version_id FROM semantic_classifications
        WHERE collection=? AND document_id=?""",(collection,doc)).fetchone()
    if not row:
        return ()
    topics = tuple(r[0] for r in db.execute("""SELECT topic_id FROM semantic_topic_assignments
        WHERE collection=? AND document_id=? ORDER BY topic_id""",(collection,doc)))
    return row["job_id"],row["summary"],None if row["version_id"]==version else row["version_id"],topics


def run(state: Path, apply: bool) -> None:
    with open_installation(state) as (installation, db):
        lib = Library(installation, db)
        if apply:
            lib.recover()
        else:
            db.execute("PRAGMA query_only=ON")
        print(f"{'APPLY' if apply else 'DRY RUN'}  {installation.state}", flush=True)
        plan = []
        collections = list_collections(db)
        names = collection_names(db, frozenset(collections))
        for collection in collections:
            actor = local_collection_actor(db, collection)
            actor.require(collection, save=True)
            start = len(plan)
            rows = db.execute("""SELECT d.id,d.current_version_id,d.external_id FROM documents d
                JOIN versions v ON v.id=d.current_version_id
                WHERE d.collection=? AND d.visibility='active' AND d.namespace='tweet_status'
                  AND v.kind='tweet' ORDER BY v.accepted_at,d.id""", (collection,))
            for doc, version, status in rows:
                try:
                    if correction(lib, collection, doc, version, status) is not None:
                        plan.append((collection, doc, version, status))
                        print(f"  {collection}  {doc}  X status {status}")
                except (CoreError, OSError, ValueError, KeyError, TypeError) as exc:
                    raise CoreError(f"Checking {collection}/{doc} failed: {exc}. No cleanup revisions started.") from exc
            if len(plan) > start:
                lib.require_promotion_fence(collection)
                check_inventory(lib, collection)
            print(f"{names.get(collection, collection)}: {len(plan) - start} matching posts", flush=True)
        print(f"Total: {len(plan)} matching posts", flush=True)
        if not apply:
            return
        for number, (collection, doc, version, status) in enumerate(plan, 1):
            try:
                actor = local_collection_actor(db, collection)
                current = db.execute("SELECT current_version_id FROM documents WHERE collection=? AND id=? AND visibility='active'",
                                     (collection, doc)).fetchone()
                if not current or current[0] != version:
                    raise CoreError("current revision changed")
                packet = correction(lib, collection, doc, version, status)
                if packet is None:
                    raise CoreError("notice no longer matches")
                request = IntakeRequest(f"clean-x-{version}", collection, AdmissionPolicy.AUTO_SAVE, packet)
                before = semantic_state(db, collection, doc, version)
                projected = db.execute("""SELECT 1 FROM semantic_note_projections
                    WHERE collection=? AND document_id=? AND version_id=?""",(collection,doc,version)).fetchone()
                receipt = lib.save(actor, request, delivery_enabled=False, notice_cleanup_from=version)
                if receipt.status != "saved" or receipt.document_id != doc:
                    raise CoreError("unexpected revision receipt")
                if before != semantic_state(db, collection, doc, receipt.version_id):
                    raise CoreError("saved revision failed semantic tag or summary verification")
                if projected:
                    publish(lib, actor, collection, doc, receipt.version_id)
                expected = packet_fingerprint(packet)
                del packet, request
                if packet_fingerprint(read_packet(lib, doc, receipt.version_id)) != expected:
                    raise CoreError("saved revision failed verification")
                print(f"[{number}/{len(plan)}] Verified {collection}/{doc}  {version} -> {receipt.version_id}", flush=True)
            except (CoreError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                raise CoreError(f"Cleanup stopped at {collection}/{doc}: {exc}. Earlier saves remain committed. "
                                "Verify the installation and repeat the dry run before resuming.") from exc


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--installation", type=Path, default=default_state(), help="Same state directory as doc")
    parser.add_argument("--all-collections", action="store_true", required=True, help="Scan every collection")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    mode.add_argument("--apply", action="store_true", help="Save and verify cleaned revisions")
    args = parser.parse_args()
    try:
        run(args.installation, args.apply)
    except (CoreError, OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Docsrc: {error}\n")
