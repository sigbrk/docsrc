"""One-time offline repair for an X archive that inherited normal backfill processing.

Stop Docsrc and back up its state and Library. Preview with
uv run --locked python tools/repair_x_archive.py --collection ID --author https://x.com/HANDLE
Review the post IDs and processing change, then repeat with --apply PLAN_DIGEST.
Only use this when the entire remaining archive should be Archive only.
No provider calls, classification, feedback or delivery. Retire this tool once
affected installations have converted their retained jobs and saved the backlog.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from docsrc.acquisition.tweet_identity import twitter_key_from_url
from docsrc.acquisition.tweet_timeline import author_handle, canonical_author
from docsrc.connectors.archive import encoded
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.collections import local_collection_actor
from docsrc.core.commands import CoreError
from docsrc.core.installation import default_state, open_installation
from docsrc.core.io_steps import run_inline
from docsrc.core.library import Library, packet_fingerprint
from docsrc.core.models import fingerprint
from docsrc.core.staging import Staging
from docsrc.core.transient import review_steps


def pending_saves(lib: Library, collection: str, job: sqlite3.Row, state: dict) -> list[dict]:
    """Only untouched, prepared historical packets diverted by a settings change."""
    stage = Staging(lib)
    source = job["source_key"]
    shared = state["shared_backfill"]
    begin, end = (datetime.fromisoformat(shared[k]) for k in ("begin", "end"))
    rows = lib.db.execute("""SELECT c.*, r.id AS request_id, i.post_type
        FROM stage_candidates c
        JOIN stage_requests r ON (r.collection,r.candidate_id)=(c.collection,c.id)
        JOIN admission_decisions a ON (a.collection,a.actor,a.request_id)=(r.collection,r.actor,r.id)
        JOIN connector_items i ON i.instance_id=? AND i.request_id=r.id
        WHERE c.collection=? AND r.actor=? AND a.author_key=?
          AND c.state='inbox' AND c.revision=1 AND c.retrieval='ready'
          AND c.input_payload=c.prepared_payload AND i.disposition='staged' AND i.observed_at>=?
          AND a.outcome='review' AND a.reason='classifier_configuration_changed'
          AND json_extract(a.policy,'$.admission')='automatic'
          AND json_extract(a.policy,'$.archive')='all'
          AND json_extract(a.policy,'$.delivery_enabled')=0
          AND (SELECT count(*) FROM stage_requests x WHERE x.candidate_id=c.id)=1
          AND NOT EXISTS (SELECT 1 FROM review_requests x WHERE x.candidate_id=c.id)
          AND NOT EXISTS (SELECT 1 FROM delivery_waiting_staged x WHERE x.candidate_id=c.id)
          AND NOT EXISTS (SELECT 1 FROM delivery_ext_intakes x WHERE x.candidate_id=c.id)
          AND NOT EXISTS (SELECT 1 FROM delivery_ext_reviews x WHERE x.candidate_id=c.id)
        ORDER BY c.id""", (job["instance_id"], collection, "connector-"+job["generation"], source, state["anchor"]))
    saves = []
    for row in rows:
        packets = stage._packets(row)
        if len(packets) != 1:
            continue
        packet = packets[0]
        if (packet.identity.namespace != "tweet_status" or packet.provenance.producer != "native-tweet-fetch"
                or not packet.provenance.detail.endswith(f"; type={row['post_type']}")
                or twitter_key_from_url(packet.metadata.source_url) != author_handle(source)
                or lib._document(collection, packet.identity) is not None):
            continue
        date = packet.metadata.published_at
        if not date or not begin <= datetime.fromisoformat(date) < end:
            continue
        saves.append(dict(candidate=row["id"], request=row["request_id"], revision=row["revision"],
                          status=packet.identity.external_id, content=packet_fingerprint(packet),
                          payload=row["fingerprint"]))
    counts = Counter(item["status"] for item in saves)
    return [item for item in saves if counts[item["status"]] == 1]


def repair(lib: Library, collection: str, author: str, apply: str | None = None) -> dict:
    db = lib.db
    owner = local_collection_actor(db, collection)
    lib.require_promotion_fence(collection)
    source = canonical_author(author)
    job = db.execute("""SELECT a.*,i.generation,r.counts FROM connector_archives a
        JOIN connector_instances i ON i.id=a.instance_id JOIN connector_runtime r ON r.instance_id=i.id
        WHERE i.collection=? AND a.source_key=? AND json_extract(i.definition,'$.kind')='twitter'""",
        (collection, source)).fetchone()
    if job is None:
        raise CoreError("No X archive for this collection and author.")
    state = json.loads(job["state"])
    if state.get("recovery") or state.get("options", {}).get("normal_processing") is not False:
        raise CoreError("Select a full X archive with normal processing disabled.")
    shared = state.get("shared_backfill")
    saves = pending_saves(lib, collection, job, state) if shared else []
    report = dict(collection=collection, author=source, inherited_range=shared,
                  historical_staged=state["counts"].get("staged", 0),
                  save_to_library=[item["status"] for item in saves], buffered_admissions=0)
    if not shared:
        return report
    runtime = json.loads(job["counts"])
    member = runtime["author_schedule"][source]
    if member.get("shared_range", shared) != shared:
        raise CoreError("The live backfill range differs from the archive. Check the author checkpoint.")
    manager = Scheduler(lib).archives
    for page in (state, *state.get("prefetched", [])):
        for entry in page["pending"]:
            if not (admission := entry.get("admission")):
                continue
            if manager._has_intake(job["instance_id"], job["job_id"], entry) or db.execute(
                    "SELECT 1 FROM admission_decisions WHERE collection=? AND actor=? AND request_id=?",
                    (collection, "connector-"+job["generation"], admission["request_id"])).fetchone():
                raise CoreError("A buffered post already started intake. Let it settle and preview again.")
            report["buffered_admissions"] += 1
            del entry["admission"]
            entry.pop("item_key", None)
        page.pop("admission_plan", None)
        page.pop("shared_backfill", None)
    member.pop("shared_range", None)
    state["explicit_processing"] = True
    state.pop("waiting_for_staging", None)
    report["remaining_processing"] = "Archive only"
    digest = fingerprint([lib.installation.id, collection, source, job["generation"], job["job_id"],
                          job["revision"], job["state"], saves])
    if apply is None:
        return {**report, "apply_digest": digest}
    if apply != digest:
        raise CoreError("The plan changed. Preview again before applying.")
    # All I/O happens outside the checkpoint transaction. An interruption leaves
    # completed promotions durable and the remaining items eligible for a new plan.
    stage = Staging(lib)
    before = stage.capacity(owner, collection)
    for item in saves:
        result = run_inline(review_steps(lib, owner, collection, item["candidate"], item["revision"],
            "repair-"+fingerprint(item), disposition="archive_only", record_feedback=False))
        outputs = result["outputs"]
        if result["status"] != "promoted" or len(outputs) != 1:
            raise CoreError("Unexpected Save result. Check Operations and preview again.")
        version = outputs[0]["version_id"]
        lib._verify_version(version)
        if not db.execute("""SELECT 1 FROM versions v JOIN documents d ON d.current_version_id=v.id
                WHERE v.id=? AND v.fingerprint=? AND d.collection=? AND d.namespace='tweet_status'
                AND d.external_id=? AND d.visibility='active'""",
                (version, item["content"], collection, item["status"])).fetchone():
            raise CoreError("Saved X revision differs from the preview. Check the Library before continuing.")
    after = stage.capacity(owner, collection)
    if before["items"] - after["items"] != len(saves) or any(
            db.execute("SELECT 1 FROM stage_payloads WHERE collection=? AND candidate_id=?",
                       (collection, item["candidate"])).fetchone() for item in saves):
        raise CoreError("Unexpected Staging usage after Save. Check Operations before continuing.")
    lib.require_promotion_fence(collection)
    with db:
        changed = db.execute("""UPDATE connector_archives SET state=?,revision=revision+1
            WHERE instance_id=? AND source_key=? AND job_id=? AND revision=? AND state=?""",
            (encoded(state), job["instance_id"], source, job["job_id"], job["revision"], job["state"]))
        live = db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=? AND counts=?",
                          (encoded(runtime), job["instance_id"], job["counts"]))
        if changed.rowcount != 1 or live.rowcount != 1:
            raise CoreError("Archive changed. Preview again before continuing.")
    return {**report, "applied": True, "released_bytes": before["bytes"] - after["bytes"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--installation", type=Path)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--author", required=True)
    parser.add_argument("--apply", metavar="PLAN_DIGEST")
    args = parser.parse_args()
    try:
        if args.installation is None:
            args.installation = default_state()
        with open_installation(args.installation) as (installation, db):
            print(json.dumps(repair(Library(installation, db), args.collection, args.author, args.apply), indent=2))
    except (CoreError, ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"Docsrc: {error}\n")
