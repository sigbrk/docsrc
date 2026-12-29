"""Read-only installation health for local and service adapters."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from docsrc.connectors.http_diagnostics import current_http_reference, http_failure_cutoff
from . import capture_diagnostics
from .commands import Actor
from .library import Library
from .models import fingerprint
from .staging import QUEUE_MEMBER, Staging


def library_sequence(library: Library, collection: str) -> int:
    """Use the collection's publication sequence to detect saves at a constant count."""
    return library.db.execute("SELECT coalesce(max(sequence),0) FROM delivery_events WHERE collection=?",
                              (collection,)).fetchone()[0]


def staging_snapshot(library: Library, collection: str, view: str) -> str:
    """Detect changes to queue membership and revisions without reading payloads."""
    query = """SELECT id,state,retrieval,revision,updated_at FROM stage_candidates c
               WHERE collection=? AND """+QUEUE_MEMBER
    args: tuple[str, ...] = (collection,)
    if view != "all":
        query += " AND state=?"
        args = (collection,view)
    return fingerprint([tuple(row) for row in library.db.execute(query+" ORDER BY id",args)])


def navigation_counts(library: Library, actor: Actor, collection: str = "reference",
                      *, pending_discards: list[str] | None = None) -> dict[str,int | list[str]]:
    """Actual sidebar counts plus exact pending Inbox membership when requested."""
    actor.require(collection,save=True)
    if not actor.can_review or not actor.can_manage_identity:
        raise ValueError("navigation counts require owner access")
    db=library.db
    if pending_discards is not None:
        if len(pending_discards)>10000 or any(not isinstance(i,str) or not re.fullmatch("[0-9a-f]{32}",i) for i in pending_discards):
            raise ValueError("invalid pending discards")
        # Count actual Inbox and matching IDs in the same read. An item
        # which left Inbox independently must not be subtracted a second time.
        row=db.execute("""SELECT count(*) AS total,
            json_group_array(c.id) FILTER (WHERE p.value IS NOT NULL) AS pending
            FROM stage_candidates c LEFT JOIN (SELECT DISTINCT value FROM json_each(?)) p ON p.value=c.id
            WHERE c.collection=? AND c.state='inbox' AND """+QUEUE_MEMBER,(json.dumps(pending_discards),collection)).fetchone()
        result={"staging":row["total"],"pending_inbox":json.loads(row["pending"])}
    else:
        result={"staging":db.execute("SELECT count(*) FROM stage_candidates c WHERE collection=? AND state='inbox' AND "+QUEUE_MEMBER,(collection,)).fetchone()[0]}
    result["library"]=db.execute("""SELECT count(*) FROM documents WHERE collection=? AND visibility='active'
                                   AND current_version_id IS NOT NULL""",(collection,)).fetchone()[0]
    return result


def status(library: Library, actor: Actor, collection: str = "reference") -> dict:
    actor.require(collection,save=True)
    if not actor.can_review or not actor.can_manage_identity:
        raise ValueError("installation status requires owner access")
    installation,db=library.installation,library.db
    def count(sql: str) -> int:
        return db.execute(sql,(collection,)).fetchone()[0]

    pending = count("SELECT count(*) FROM save_intents i JOIN requests r ON r.operation_id=i.id WHERE r.collection=?")
    deletions = count("SELECT count(*) FROM deletion_operations WHERE collection=? AND status='pending'")
    cleanup = count("SELECT count(*) FROM requests WHERE collection=? AND status IN ('saved','duplicate') AND operation_id IS NOT NULL")
    groups = count("SELECT count(*) FROM acquisition_groups WHERE collection=? AND completed_at IS NULL")
    uncertain_vision = count(
        """SELECT count(*) FROM acquisition_requests a WHERE a.collection=? AND a.vision_attempted=1
           AND NOT EXISTS (SELECT 1 FROM acquisition_groups g
           WHERE (g.actor,g.collection,g.id)=(a.actor,a.collection,a.id))"""
    )
    batches = count("SELECT count(*) FROM connector_batches b JOIN connector_instances i ON i.id=b.instance_id WHERE i.collection=?")
    stage_cleanup = count("SELECT count(*) FROM stage_payloads WHERE collection=? AND status IN ('writing','cleanup')")
    reviews = count("SELECT count(*) FROM review_requests WHERE collection=? AND status='pending'")
    transient_cleanup=count("SELECT count(*) FROM delivery_ext_transients WHERE collection=? AND state IN ('writing','cleanup')")
    independent_reviews=count("SELECT count(*) FROM delivery_ext_reviews WHERE collection=? AND completed_at IS NULL")
    semantic_intents = count("SELECT count(*) FROM semantic_note_intents WHERE collection=?")
    transfer=db.execute("SELECT state,transfer_id FROM collection_transfers WHERE collection=?",(collection,)).fetchone()
    return {"installation_id": installation.id, "library": str(installation.library), "collection":collection,
          "transfer":dict(transfer) if transfer else None,
          "documents": count("SELECT count(*) FROM documents WHERE collection=? AND visibility='active'"),
          "withdrawn_documents": count("SELECT count(*) FROM documents WHERE collection=? AND visibility='withdrawn'"),
          "pending_deletions": deletions,
          "versions": count("SELECT count(*) FROM versions v JOIN documents s ON s.id=v.document_id WHERE s.collection=?"),
          "pending_saves": pending, "pending_save_cleanup": cleanup, "pending_acquisition_groups": groups,
          "uncertain_vision_attempts": uncertain_vision,
          "connectors": count("SELECT count(*) FROM connector_instances WHERE collection=?"),
          "enabled_connectors": count("SELECT count(*) FROM connector_instances WHERE collection=? AND enabled=1"),
          "pending_connector_batches": batches,
          "staging": Staging(library).capacity(actor,collection),
          "pending_stage_payload_cleanup": stage_cleanup, "pending_transient_cleanup":transient_cleanup,
          "pending_independent_reviews":independent_reviews,
          "expired_deliveries":count("SELECT count(*) FROM delivery_ext_offers WHERE collection=? AND expired_at IS NOT NULL"),
          "pending_reviews": reviews, "pending_semantic_note_intents": semantic_intents,
          "consumer_subscriptions": count("SELECT count(*) FROM consumer_subscriptions WHERE collection=? AND state<>'revoked'"),
          "pending_deliveries": count("SELECT count(*) FROM consumer_deliveries WHERE collection=? AND state IN ('pending','leased')"),
          "waiting_for_consumer": count("SELECT count(*) FROM delivery_waiting WHERE collection=?"),
          "waiting_for_consumer_in_staging": count("SELECT count(*) FROM delivery_waiting_staged WHERE collection=?"),
          "acknowledged_deliveries": count("SELECT count(*) FROM consumer_deliveries WHERE collection=? AND state='acked'"),
          "recovery_required": pending + cleanup + groups + deletions + batches + reviews + stage_cleanup + semantic_intents + transient_cleanup + independent_reviews > 0}


def _http_failures(db, collection: str, cutoff: str, response_id: str | None = None) -> list[dict]:
    return [{"kind":row["kind"],**json.loads(row["failure"])} for row in db.execute("""
        SELECT json_extract(i.definition,'$.kind') AS kind, f.value AS failure
        FROM connector_instances i JOIN connector_runtime r ON r.instance_id=i.id
        JOIN json_each(r.counts,'$.http_failures') f
        WHERE i.collection=? AND json_extract(f.value,'$.at')>?
          AND (? IS NULL OR json_extract(f.value,'$.id')=?)
        ORDER BY json_extract(f.value,'$.at') DESC, json_extract(f.value,'$.id') DESC LIMIT ?
        """, (collection,cutoff,response_id,response_id,1 if response_id else 50))]


def connector_http_failure(library: Library, actor: Actor, collection: str, response_id: str) -> dict | None:
    actor.require(collection,save=True)
    if not actor.can_review or not actor.can_manage_identity:
        raise ValueError("connector error details require owner access")
    records=_http_failures(library.db,collection,http_failure_cutoff(datetime.now(timezone.utc)),response_id)
    return records[0] if records else None


def operations(library: Library, actor: Actor, collection: str = "reference") -> dict:
    """Bounded summaries of durable work; never expose prepared payloads."""
    health=status(library,actor,collection)
    db=library.db
    queries={
        "semantic_notes": """SELECT id AS operation_id,document_id,version_id,phase FROM semantic_note_intents
            WHERE collection=? ORDER BY id LIMIT 50""",
        "deliveries": """SELECT d.subscription_id,d.event_id,e.kind,d.state,d.attempts,d.due_at,d.lease_until
            FROM consumer_deliveries d JOIN delivery_events e ON e.id=d.event_id
            WHERE d.collection=? AND d.state IN ('pending','leased') ORDER BY e.sequence,d.subscription_id LIMIT 50""",
        "connectors": """SELECT i.id,json_extract(i.definition,'$.kind') AS kind,i.enabled,r.due_at,r.last_attempt,r.last_success,r.lease_until,r.failure_count,r.coverage,r.error_code,
            json_extract(r.counts,'$.last_poll_error') AS recorded_error FROM connector_instances i JOIN connector_runtime r ON i.id=r.instance_id WHERE i.collection=? ORDER BY i.id LIMIT 50""",
        "saves": """SELECT actor,id AS request_id,status,operation_id FROM requests
                     WHERE collection=? AND operation_id IS NOT NULL ORDER BY id LIMIT 50""",
        "acquisitions": """SELECT actor,id AS request_id FROM acquisition_groups
                           WHERE collection=? AND completed_at IS NULL ORDER BY id LIMIT 50""",
        "deletions": """SELECT id AS operation_id,document_id,digest FROM deletion_operations
                        WHERE collection=? AND status='pending' ORDER BY id LIMIT 50""",
        "reviews": """SELECT r.actor,r.id AS request_id,r.candidate_id,r.action,r.status,
                      c.revision,c.state FROM review_requests r JOIN stage_candidates c ON c.id=r.candidate_id
                      WHERE r.collection=? AND r.status IN ('pending','failed','uncertain')
                      ORDER BY c.updated_at DESC,r.id LIMIT 50""",
        "independent_reviews": """SELECT r.request_id,r.candidate_id,r.disposition AS action,
                      c.revision,c.state,c.retrieval
                      FROM delivery_ext_reviews r JOIN stage_candidates c
                      ON (c.collection,c.id)=(r.collection,r.candidate_id)
                      WHERE r.collection=? AND r.completed_at IS NULL
                      ORDER BY c.updated_at DESC,r.request_id LIMIT 50""",
    }
    pending={name:[dict(row) for row in db.execute(sql,(collection,))]
             for name,sql in queries.items()}
    now=datetime.now(timezone.utc)
    cutoff=http_failure_cutoff(now)
    pending["capture_diagnostics"]=capture_diagnostics.recent(library.installation.state,collection)
    pending["http_failures"]=_http_failures(db,collection,cutoff)
    from docsrc.connectors.substack import SubstackCookieDiagnostics
    cookie_diagnostics=SubstackCookieDiagnostics(library.installation.state)
    for item in pending["connectors"]:
        recorded=item.pop("recorded_error",None)
        if item["kind"]=="substack" and recorded and item["error_code"]:
            failure=json.loads(recorded)
            if item["error_code"]==failure.get("code"):
                current=cookie_diagnostics.current(failure)
                item["error_code"]=current["code"] if current else None
                if current is None:
                    item["failure_count"]=0
    archive_failures=[]
    for row in db.execute("""SELECT json_extract(i.definition,'$.kind') AS kind,
            a.job_id,a.source_key,a.status,json_extract(a.state,'$.last_error') AS failure
        FROM connector_archives a JOIN connector_instances i ON i.id=a.instance_id
        WHERE i.collection=? AND a.status IN ('running','paused')
          AND json_type(a.state,'$.last_error')='object'
        ORDER BY a.due_at DESC,a.job_id LIMIT 50""",(collection,)):
        error=current_http_reference(json.loads(row["failure"]),now)
        if row["kind"]=="substack":
            error=cookie_diagnostics.current(error,row["source_key"])
        if error is not None:
            archive_failures.append({**error,"kind":row["kind"],"job_id":row["job_id"],
                "author_key":row["source_key"],"state":row["status"]})
    pending["archive_failures"]=archive_failures
    return {**health,"operations":pending,"page_limit":50}


def recover_operations(library: Library, actor: Actor, collection: str = "reference") -> dict:
    """Resume existing file intents/cleanup only, never initiate retrieval."""
    status(library,actor,collection)
    Staging(library).recover()
    from .transient import recover
    recover(library,collection)
    return operations(library,actor,collection)
