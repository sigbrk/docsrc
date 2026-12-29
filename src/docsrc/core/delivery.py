"""Durable pull delivery over the installation's single writer/registry.

Events contain immutable, path-independent headers only. The accepted
manifest is reconstructed from verified version artifacts and explicitly
approved delivery context, never from capture annotations or observation-only evidence. No consumer runs during
Save; the caller's existing transaction enqueues independent rows.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import secrets
import sqlite3
from typing import TYPE_CHECKING
from uuid import uuid4

from .collections import require_collection_writable
from .commands import Actor, Conflict, CoreError, IntegrityError, IntakeBlocked
from .filesystem import forward_video_limit
from .models import DocumentPacket, fingerprint

if TYPE_CHECKING:
    from .library import Library

PROFILE = "admitted-artifacts/v2"
CONTRACT = "DocsrcDelivery/v2"
FILTERS = {"all_admitted","relevant","time_sensitive","archived"}
DEFAULT_HORIZONS = {"hours":86400,"days":7*86400,"weeks":28*86400}
LEASE_SECONDS = 120
MAX_SUBSCRIPTIONS = 64
MAX_FORWARD_DOCUMENTS = 100
AUDIT_OUTCOMES = {"all", "delivered", "pending", "expired", "cancelled"}
HEX = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_USER_CONTEXT = 16000
CONTEXT_ROLE = "user_context"
CONTEXT_NAME = "user-context.md"
VIDEO_PROJECTIONS = "_delivery_video_projections"
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
HEADER_FIELDS = ("id","collection","sequence","origin_installation","source_id",
                 "version_id","prior_version_id","kind","accepted_event_id","manifest_digest","occurred_at")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _manifest(db: sqlite3.Connection, version: str) -> list[dict]:
    rows = [dict(r) for r in db.execute("""SELECT role,name,media_type,sha256,size
        FROM artifacts WHERE version_id=? ORDER BY role,name""", (version,))]
    if not any(r["role"] == "markdown" and r["name"] == "document.md" for r in rows):
        raise IntegrityError("accepted delivery version has no canonical Markdown")
    return rows


def _without_large_videos(manifest: list[dict], limit: int) -> list[dict]:
    return [entry for entry in manifest
            if not (entry["media_type"].startswith("video/") and entry["size"] > limit)]


def _header(row: sqlite3.Row | dict) -> dict:
    # Preserve the signed DocsrcDelivery/v2 header key and digest.
    header = {k:row["document_id" if k=="source_id" else k] for k in HEADER_FIELDS}
    if fingerprint(header) != row["event_digest"]:
        raise IntegrityError("delivery event header digest mismatch")
    return {**header, "event_digest": row["event_digest"]}


def split_event_digest(row: dict, collection: str) -> str:
    """Bind a verified historical event to the new collection's delivery ledger."""
    header = _header(row)
    header.pop("event_digest")
    header["collection"] = collection
    return fingerprint(header)


def refresh_split_manifest(db: sqlite3.Connection, collection: str, version: str) -> None:
    """Rebind copied delivery content after a vault-link rewrite in an unpublished split."""
    manifest = _manifest(db, version)
    digest = fingerprint(manifest)
    for row in db.execute("SELECT * FROM delivery_events WHERE collection=? AND version_id=?",
                          (collection, version)).fetchall():
        header = _header(row)
        accepted = row["accepted_event_id"] or row["id"]
        promoted = db.execute("SELECT 1 FROM delivery_ext_archived WHERE event_id=?", (accepted,)).fetchone()
        if promoted:
            db.execute("UPDATE delivery_ext_archived SET manifest_digest=? WHERE event_id=?", (digest, accepted))
        else:
            header.pop("event_digest")
            header["manifest_digest"] = digest
            db.execute("UPDATE delivery_events SET manifest_digest=?,event_digest=? WHERE id=?",
                       (digest, fingerprint(header), row["id"]))
        if row["kind"] == "accepted":
            record = _assessment_record(db, collection, accepted)
            context = record.get("_delivery_context")
            archive_manifest = manifest
            if context and "archive" in context["digests"]:
                archive_manifest = _with_context(manifest, context["entry"])
                context["digests"]["archive"] = fingerprint(archive_manifest)
            projections = record.get(VIDEO_PROJECTIONS, {})
            for projection in projections.values():
                if projection["variant"] == "archive":
                    projection["manifest_digest"] = fingerprint(
                        _without_large_videos(archive_manifest, projection["limit"])
                    )
            if context or projections:
                _write_assessment(db, collection, accepted, record)


def _event(library: Library, collection: str, source: str, version: str, prior_version: str | None,
           kind: str, manifest_digest: str, accepted_event_id: str | None, occurred_at: str) -> dict:
    db = library.db
    sequence = db.execute("SELECT coalesce(max(sequence),0)+1 FROM delivery_events WHERE collection=?",
                          (collection,)).fetchone()[0]
    header = dict(zip(HEADER_FIELDS, (uuid4().hex, collection, sequence, library.installation.id,
                   source, version, prior_version, kind, accepted_event_id, manifest_digest, occurred_at), strict=True))
    digest = fingerprint(header)
    db.execute("""INSERT INTO delivery_events
        (id,collection,sequence,origin_installation,document_id,version_id,prior_version_id,kind,
         accepted_event_id,manifest_digest,occurred_at,event_digest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (*header.values(), digest))
    return {**header, "event_digest":digest}


def normalize_context(value):
    if value is None:
        return None
    if not isinstance(value,str) or len(value)>MAX_USER_CONTEXT or "\x00" in value:
        raise ValueError("User context must be at most 16,000 characters of Markdown")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError("User context must be valid Unicode") from None
    return value if value.strip() else None


def context_bytes(text):
    return ("# User context\n\n"+text+"\n").encode("utf-8")


def tweet_thread(packet: DocumentPacket) -> dict | None:
    """Project only the native renderer's public post map, never raw observation data."""
    if packet.identity.namespace != "tweet_status" or packet.provenance.producer != "native-tweet-fetch":
        return None
    for asset in packet.assets:
        if (asset.role, asset.name) == ("provenance", "observation.json"):
            thread = json.loads(asset.data).get("thread")
            if thread and thread["focal_id"] == packet.identity.external_id:
                keys = ("id", "author", "line", "end_line", "reply_to", "quote_id", "published_at")
                return {"focal_id": thread["focal_id"],
                        "posts": [{k: post[k] for k in keys} for post in thread["posts"]]}
    return None


def _assessment_record(db,collection,event):
    row=db.execute("SELECT assessment FROM delivery_ext_assessments WHERE collection=? AND event_id=?",
                   (collection,event)).fetchone()
    return json.loads(row[0]) if row else {}


def _write_assessment(db,collection,event,assessment):
    db.execute("""INSERT INTO delivery_ext_assessments VALUES (?,?,?)
        ON CONFLICT(event_id) DO UPDATE SET assessment=excluded.assessment""",
        (collection,event,json.dumps(assessment,sort_keys=True,separators=(",",":"))))


def _with_context(manifest,entry):
    if any(a["role"]==CONTEXT_ROLE for a in manifest):
        raise IntegrityError("reserved delivery context role")
    return sorted([*manifest,entry],key=lambda a:(a["role"],a["name"]))


def store_assessment(db,collection,event,assessment,*,manifest=None,variant=None):
    # Explicit forwarding supplies this internal key. Keep the note out of
    # public assessment/status headers; it is a registered, leased artifact.
    assessment=dict(assessment)
    text=normalize_context(assessment.pop("_user_context",None))
    if text:
        if manifest is None or variant not in ("archive","transient"):
            raise IntegrityError("user context requires a registered delivery representation")
        data=context_bytes(text)
        entry={"role":CONTEXT_ROLE,"name":CONTEXT_NAME,"media_type":"text/markdown",
               "sha256":hashlib.sha256(data).hexdigest(),"size":len(data)}
        assessment["_delivery_context"]={"text":text,"entry":entry,
            "digests":{variant:fingerprint(_with_context(manifest,entry))}}
    db.execute("INSERT INTO delivery_ext_assessments VALUES (?,?,?)",
               (collection,event,json.dumps(assessment,sort_keys=True,separators=(",",":"))))


def assessment_for(db,collection,event):
    record=_assessment_record(db,collection,event)
    record.pop("_source_context",None)
    record.pop("_delivery_context",None)
    record.pop(VIDEO_PROJECTIONS,None)
    return record


def context_for(db,collection,event):
    return _assessment_record(db,collection,event).get("_delivery_context")


def purge_context(db,collection,event):
    # Retain the registered entry and representation digests for ACKs,
    # but not the owner's actual private note.
    record=_assessment_record(db,collection,event)
    context=record.get("_delivery_context")
    private=record.pop("_source_context",None)
    if context and "text" in context:
        del context["text"]
    if private or context:
        _write_assessment(db,collection,event,record)


def _context_data(context):
    if not context or "text" not in context:
        raise IntegrityError("registered user context unavailable")
    data=context_bytes(context["text"])
    entry=context["entry"]
    if len(data)!=entry["size"] or hashlib.sha256(data).hexdigest()!=entry["sha256"]:
        raise IntegrityError("registered user context changed")
    return data


def _deadline(config,assessment,due):
    candidates=[]
    if config["max_age_seconds"] is not None:
        candidates.append((_stamp(datetime.fromisoformat(due)+timedelta(seconds=config["max_age_seconds"])),"queue_age"))
    horizon=assessment.get("effective",{}).get("time_sensitivity",{})
    if config["horizon_seconds"] and horizon.get("label")=="time_sensitive":
        seconds=json.loads(config["horizon_seconds"]).get(horizon.get("horizon"))
        try:
            published=datetime.fromisoformat(assessment.get("published_at") or "")
            if seconds and published.tzinfo is not None:
                candidates.append((_stamp(published+timedelta(seconds=seconds)),"information_horizon"))
        except (ValueError,TypeError,OverflowError):
            pass
    return min(candidates) if candidates else (None,None)


def _enqueue(db,collection,subscription,event,due,*,variant="archive",content=True):
    changed=db.execute("""INSERT OR IGNORE INTO consumer_deliveries
        (collection,subscription_id,event_id,state,due_at) VALUES (?,?,?,'pending',?)""",
        (collection,subscription,event,due)).rowcount
    if changed:
        deadline,rule=_deadline(_subscription(db,subscription,collection),assessment_for(db,collection,event),due) if content else (None,None)
        db.execute("INSERT INTO delivery_ext_offers VALUES (?,?,?,?,?,?,NULL)",
                   (collection,subscription,event,variant,deadline,rule))
        if content:
            db.execute("DELETE FROM delivery_waiting WHERE collection=? AND event_id=?", (collection,event))
    return bool(changed)


def _matches_filter(selection,assessment,*,archived):
    effective=assessment.get("effective",{})
    relevance=effective.get("relevance",{}).get("label")
    sensitivity=effective.get("time_sensitivity",{}).get("label")
    return (selection=="all_admitted" or selection=="archived" and archived or
            relevance=="relevant" and (selection=="relevant" or
                                       selection=="time_sensitive" and sensitivity=="time_sensitive"))


def _subscriptions(db,collection):
    return db.execute("SELECT id,filter FROM consumer_subscriptions WHERE collection=? AND state<>'revoked'",
                      (collection,)).fetchall()


class WaitingCapacity(Conflict):
    """Temporary custody for unrouted forwards has reached its configured limit."""


def waiting_limit(db,collection):
    row=db.execute("SELECT revision,max_items FROM delivery_waiting_limits WHERE collection=?", (collection,)).fetchone()
    return dict(row) if row else {"revision":0,"max_items":100}


def require_waiting_capacity(db,collection,assessment,candidate_id=None,*,documents=1):
    if any(_matches_filter(s["filter"],assessment,archived=False) for s in _subscriptions(db,collection)):
        return
    count=db.execute("SELECT count(*) FROM delivery_waiting WHERE collection=? AND variant='transient'",
                     (collection,)).fetchone()[0]
    if count+documents>waiting_limit(db,collection)["max_items"]:
        if candidate_id:
            protect_waiting_candidate(db,collection,candidate_id)
        raise WaitingCapacity("Waiting for consumer is full. Route or dismiss waiting forwards, or raise the limit in Consumers.")


def protect_waiting_candidate(db,collection,candidate_id):
    with db:
        db.execute("""INSERT OR IGNORE INTO delivery_waiting_staged
            SELECT collection,id FROM stage_candidates WHERE collection=? AND id=? AND state='inbox'""",
                   (collection,candidate_id))


def offer_matching(db,collection,event,due,*,archived,wait=False,only_subscription=None):
    if db.execute("SELECT 1 FROM delivery_events WHERE collection=? AND accepted_event_id=? AND kind IN ('withdraw','delete')",(collection,event)).fetchone():
        return
    # Held forwards have their own explicit owner routing, including after
    # promotion to the library. Archived backfill does not consume that hold.
    if db.execute("SELECT 1 FROM delivery_waiting WHERE collection=? AND event_id=?", (collection,event)).fetchone():
        return
    assessment=assessment_for(db,collection,event)
    subscriptions=_subscriptions(db,collection)
    matched=False
    for sub in subscriptions:
        sid=sub[0]
        if only_subscription is not None and sid!=only_subscription:
            continue
        if _matches_filter(sub["filter"],assessment,archived=archived):
            matched=True
            _enqueue(db,collection,sid,event,due,variant="archive" if archived else "transient")
    if wait and not matched and not db.execute("SELECT 1 FROM consumer_deliveries WHERE collection=? AND event_id=?", (collection,event)).fetchone():
        db.execute("INSERT INTO delivery_waiting VALUES (?,?,?,?,?)",
                   (collection,event,due,"archive" if archived else "transient",
                    "no_matching_subscription" if subscriptions else "no_subscription"))


def check_archive_forward(db,collection,version,context):
    if context is None:
        return
    event=db.execute("SELECT id FROM delivery_events WHERE collection=? AND version_id=? AND kind='accepted'",
                     (collection,version)).fetchone()
    if event and (context_for(db,collection,event["id"]) or {}).get("text")!=context:
        raise IntakeBlocked("This version already has a delivery event with different user context. Existing events keep their original context.")


def record_archive_forward(db,actor,collection,request_id,capture_id,version,*,duplicate):
    event=db.execute("SELECT id FROM delivery_events WHERE collection=? AND version_id=? AND kind='accepted'",
                     (collection,version)).fetchone()
    if event is None:
        raise IntegrityError("saved capture has no accepted delivery event")
    changed=db.execute("""UPDATE capture_archive_forwards SET event_id=?
        WHERE (actor,collection,capture_id)=(?,?,?) AND event_id IS NULL AND EXISTS
        (SELECT 1 FROM capture_requests c WHERE (c.actor,c.collection,c.capture_id)=
         (capture_archive_forwards.actor,capture_archive_forwards.collection,capture_archive_forwards.capture_id)
         AND c.core_id=? AND c.handling='retain')""",(event["id"],actor,collection,capture_id,request_id)).rowcount
    if changed!=1:
        raise IntegrityError("saved capture has no matching Save & forward consent")
    if duplicate:
        db.execute("DELETE FROM admission_delivery_blocks WHERE collection=? AND version_id=?",(collection,version))
        offer_matching(db,collection,event["id"],_stamp(_now()),archived=True,wait=True)


def register_accepted(library: Library, collection: str, source: str, version: str,
                      prior_version: str | None, accepted_at: str, *, delivery_enabled: bool=True,
                      assessment: dict|None=None, wait: bool=False) -> None:
    """Called only inside the accepted-version publication transaction."""
    db=library.db
    if not db.in_transaction:
        raise IntegrityError("delivery event requires publication transaction")
    manifest=_manifest(db,version)
    digest=fingerprint(manifest)
    existing=db.execute("SELECT * FROM delivery_events WHERE collection=? AND version_id=? AND kind='accepted'",
                        (collection,version)).fetchone()
    if existing:
        if existing["document_id"]!=source or not db.execute(
                "SELECT 1 FROM delivery_ext_transients WHERE collection=? AND version_id=?",(collection,version)).fetchone():
            raise IntegrityError("duplicate accepted event identity")
        # A promotion has one logical version/event. Its archived canonical
        # bytes use the existing v1 representation; prior transient offers
        # retain their immutable manifest and profile-specific header.
        db.execute("INSERT INTO delivery_ext_archived VALUES (?,?,?)",(collection,existing["id"],digest))
        event=_header(existing)
        record=_assessment_record(db,collection,event["id"])
        context=record.get("_delivery_context")
        if context and "text" in context:
            _context_data(context)
            context["digests"]["archive"]=fingerprint(_with_context(manifest,context["entry"]))
            _write_assessment(db,collection,event["id"],record)
    else:
        event=_event(library,collection,source,version,prior_version,"accepted",digest,None,accepted_at)
        if assessment:
            store_assessment(db,collection,event["id"],assessment,manifest=manifest,variant="archive")
    if not delivery_enabled:
        db.execute("INSERT OR IGNORE INTO admission_delivery_blocks VALUES (?,?)",(collection,version))
        return
    offer_matching(db,collection,event["id"],accepted_at,archived=True,wait=wait)


def pending_offers(db,collection,version,*,now=None) -> int:
    """Count Unleased offers still eligible for cancellation."""
    return db.execute("""SELECT count(*) FROM consumer_deliveries d
        JOIN delivery_events e ON e.id=d.event_id AND e.collection=d.collection
        JOIN delivery_ext_offers o ON o.subscription_id=d.subscription_id AND o.event_id=d.event_id
        WHERE e.collection=? AND e.version_id=? AND e.kind='accepted' AND d.state='pending'
        AND (o.deadline IS NULL OR o.deadline>?)""",(collection,version,_stamp(now or _now()))).fetchone()[0]


def waiting_for_version(db,collection,version):
    return db.execute("""SELECT 1 FROM delivery_waiting w JOIN delivery_events e ON e.id=w.event_id
        WHERE w.collection=? AND e.version_id=?""", (collection,version)).fetchone() is not None


def cancel_pending_offers(db,collection,version,*,now=None) -> int:
    """Cancel unleased offers; neither active leases nor ACKs are recalled."""
    if not db.in_transaction:
        raise IntegrityError("delivery cancellation requires a transaction")
    db.execute("""DELETE FROM delivery_waiting WHERE collection=? AND event_id IN (
        SELECT id FROM delivery_events WHERE collection=? AND version_id=?)""", (collection,collection,version))
    return db.execute("""UPDATE consumer_deliveries SET state='revoked',lease_id=NULL,lease_until=NULL
        WHERE collection=? AND state='pending' AND event_id IN (
            SELECT id FROM delivery_events WHERE collection=? AND version_id=? AND kind='accepted')
        AND EXISTS (SELECT 1 FROM delivery_ext_offers o WHERE o.subscription_id=consumer_deliveries.subscription_id
            AND o.event_id=consumer_deliveries.event_id AND (o.deadline IS NULL OR o.deadline>?))""",
        (collection,collection,version,_stamp(now or _now()))).rowcount


def register_revocation(library: Library, collection: str, source: str, version: str, kind: str) -> None:
    """Called inside the visibility/deletion fence transaction, before purge."""
    db = library.db
    if not db.in_transaction or kind not in {"withdraw","delete"}:
        raise IntegrityError("invalid revocation transaction")
    accepted = db.execute("""SELECT * FROM delivery_events WHERE collection=? AND version_id=?
                             AND document_id=? AND kind='accepted'""", (collection,version,source)).fetchone()
    if accepted is None:
        raise IntegrityError("missing accepted delivery header")
    original = _header(accepted)
    if db.execute("SELECT 1 FROM delivery_events WHERE collection=? AND version_id=? AND kind=?",
                  (collection,version,kind)).fetchone():
        return
    now = _stamp(_now())
    event = _event(library,collection,source,version,original["prior_version_id"],
                   kind,original["manifest_digest"],original["id"],now)
    db.execute("DELETE FROM delivery_waiting WHERE collection=? AND event_id=?", (collection,original["id"]))
    purge_context(db,collection,original["id"])
    # An ACK is immutable history; unacknowledged content becomes unavailable
    # immediately. Even a consumer that merely received a lease may have copied
    # content, so all subscriptions that were offered the version get a notice.
    db.execute("""UPDATE consumer_deliveries SET state='revoked',lease_id=NULL,lease_until=NULL
        WHERE collection=? AND event_id=? AND state IN ('pending','leased')""",
        (collection,original["id"]))
    for row in db.execute("""SELECT d.subscription_id FROM consumer_deliveries d
        JOIN consumer_subscriptions s ON s.id=d.subscription_id
        WHERE d.collection=? AND d.event_id=? AND s.state<>'revoked'""",
        (collection,original["id"])).fetchall():
        variant=db.execute("SELECT variant FROM delivery_ext_offers WHERE subscription_id=? AND event_id=?",
                           (row[0],original["id"])).fetchone()
        if variant is None:
            raise IntegrityError("missing recorded delivery offer")
        _enqueue(db,collection,row[0],event["id"],now,variant=variant[0],content=False)


def deletion_inventory(db: sqlite3.Connection, collection: str, source: str) -> list[dict]:
    """Stable non-content inventory binds a deletion confirmation to queue state."""
    return [dict(row) for row in db.execute("""SELECT d.subscription_id,d.event_id,d.state,d.attempts,
        d.lease_id,d.ack_id,e.kind FROM consumer_deliveries d
        JOIN delivery_events e ON e.id=d.event_id AND e.collection=d.collection
        WHERE e.collection=? AND e.document_id=? ORDER BY d.subscription_id,e.sequence""",
        (collection,source))]


def _owner(library: Library, actor: Actor, collection: str, *, write: bool=False) -> None:
    actor.require(collection,save=write)
    if not actor.can_manage_identity or not actor.can_review:
        raise CoreError("consumer management requires owner access")
    if write:
        require_collection_writable(library.db,collection)


def _subscription(db: sqlite3.Connection, subscription: str, collection: str | None=None) -> sqlite3.Row:
    if not isinstance(subscription,str) or not HEX.fullmatch(subscription):
        raise CoreError("invalid consumer subscription")
    row=db.execute("SELECT * FROM consumer_subscriptions WHERE id=?", (subscription,)).fetchone()
    if row is None or (collection is not None and row["collection"]!=collection):
        raise CoreError("unknown consumer subscription")
    return row


_WAITING_ROWS = """FROM delivery_waiting w
    JOIN delivery_events e ON (e.collection,e.id)=(w.collection,w.event_id)
    LEFT JOIN versions v ON v.id=e.version_id
    LEFT JOIN documents d ON (d.collection,d.id)=(e.collection,e.document_id)
    LEFT JOIN delivery_ext_transients t ON (t.collection,t.event_id)=(w.collection,w.event_id)
    WHERE w.collection=?"""


def list_waiting(library: Library, actor: Actor, collection: str, *, limit=50, offset=0) -> dict:
    _owner(library,actor,collection)
    if not 1<=limit<=100 or offset<0:
        raise ValueError("invalid waiting forwards page")
    db=library.db
    rows=db.execute("""SELECT w.event_id,w.approved_at,w.reason,e.version_id,w.variant='archive' AS archived,
        json_extract(v.metadata,'$.title') AS saved_title
        """+_WAITING_ROWS+""" ORDER BY w.approved_at,e.sequence LIMIT ? OFFSET ?""",
        (collection,limit,offset)).fetchall()
    items=[]
    for row in rows:
        document=assessment_for(db,collection,row["event_id"]).get("document",{})
        item=dict(row)
        title=item.pop("saved_title")
        items.append({**item,"title":title or document.get("title"),"source_url":document.get("source_url")})
    counts=db.execute("""SELECT count(*),count(*) FILTER (WHERE variant='transient') FROM delivery_waiting WHERE collection=?""",
                      (collection,)).fetchone()
    blocked=db.execute("SELECT count(*) FROM delivery_waiting_staged WHERE collection=?", (collection,)).fetchone()[0]
    return {"items":items,"total":counts[0],"transient_items":counts[1],"blocked_staging":blocked,
            **waiting_limit(db,collection)}


def configure_waiting(library: Library, actor: Actor, collection: str, revision: int, max_items: int) -> dict:
    _owner(library,actor,collection,write=True)
    if type(max_items) is not int or not 1<=max_items<=100000:
        raise ValueError("waiting forward limit must be between 1 and 100000")
    db=library.db
    with db:
        if waiting_limit(db,collection)["revision"]!=revision:
            raise Conflict("waiting forward limit changed; reload Consumers")
        db.execute("""INSERT INTO delivery_waiting_limits VALUES (?,?,?)
            ON CONFLICT(collection) DO UPDATE SET revision=excluded.revision,max_items=excluded.max_items""",
            (collection,revision+1,max_items))
    return waiting_limit(db,collection)


def resolve_waiting(library: Library, actor: Actor, collection: str, events: tuple[str,...], *,
                    subscription: str|None=None, revision: int|None=None) -> dict:
    """Route exact held events to one selected subscription, or dismiss them."""
    _owner(library,actor,collection,write=True)
    if not 1<=len(events)<=100 or len(set(events))!=len(events) or any(not HEX.fullmatch(key) for key in events):
        raise ValueError("invalid waiting forward selection")
    if subscription is None and (revision is not None or not actor.can_delete):
        raise CoreError("dismissing waiting forwards requires owner deletion authority")
    db=library.db
    now=_stamp(_now())
    result={"queued":0,"dismissed":0,"filtered":0,"expired":0,"unavailable":0,"already_queued":0}
    with db:
        feed=_subscription(db,subscription,collection) if subscription is not None else None
        if feed and (revision!=feed["revision"] or feed["state"]=="revoked"):
            raise Conflict("consumer changed or revoked; select the feed again")
        for event in events:
            if feed and db.execute("""SELECT 1 FROM consumer_deliveries
                WHERE collection=? AND subscription_id=? AND event_id=?""", (collection,subscription,event)).fetchone():
                result["already_queued"]+=1
                continue
            row=db.execute("""SELECT w.variant='archive' AS archived,v.id AS saved,d.visibility,t.state """+_WAITING_ROWS
                           +" AND w.event_id=?", (collection,event)).fetchone()
            if row is None:
                result["unavailable"]+=1
            elif feed is None:
                db.execute("DELETE FROM delivery_waiting WHERE collection=? AND event_id=?", (collection,event))
                result["dismissed"]+=1
            elif (row["archived"] and (not row["saved"] or row["visibility"] not in ("active","withdrawn"))
                  or not row["archived"] and (row["state"]!="owned" or row["visibility"]=="deleting")):
                result["unavailable"]+=1
            else:
                assessment=assessment_for(db,collection,event)
                if not _matches_filter(feed["filter"],assessment,archived=bool(row["archived"])):
                    result["filtered"]+=1
                elif (deadline:=_deadline(feed,assessment,now)[0]) is not None and deadline<=now:
                    result["expired"]+=1
                elif _enqueue(db,collection,subscription,event,now,variant="archive" if row["archived"] else "transient"):
                    result["queued"]+=1
    return result


def _view(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    counts={r[0]:r[1] for r in db.execute("""SELECT state,count(*) FROM consumer_deliveries
        WHERE subscription_id=? GROUP BY state""",(row["id"],))}
    expired=db.execute("SELECT count(*) FROM delivery_ext_offers WHERE subscription_id=? AND expired_at IS NOT NULL",(row["id"],)).fetchone()[0]
    if expired:
        counts["expired"]=expired
        counts["revoked"]=max(0,counts.get("revoked",0)-expired)
    return {**dict(row),"profile":PROFILE,"share_source_metadata":shares_sources(db,row["id"]),
            "horizon_seconds":json.loads(row["horizon_seconds"]) if row["horizon_seconds"] else None,
            "counts":counts,"credential_configured":bool(db.execute(
        "SELECT 1 FROM consumer_credentials WHERE subscription_id=?",(row["id"],)).fetchone())}


def list_subscriptions(library: Library, actor: Actor, collection: str) -> list[dict]:
    _owner(library,actor,collection)
    return [_view(library.db,row) for row in library.db.execute(
        "SELECT * FROM consumer_subscriptions WHERE collection=? ORDER BY name",(collection,))]


def _validate_filter(filter,max_age_seconds,horizon_seconds):
    if filter not in FILTERS:
        raise ValueError("invalid delivery filter")
    if max_age_seconds is not None and (type(max_age_seconds) is not int or not 1<=max_age_seconds<=365*86400):
        raise ValueError("invalid delivery expiry")
    if horizon_seconds is not None and (not isinstance(horizon_seconds,dict) or set(horizon_seconds)!=set(DEFAULT_HORIZONS)
            or any(type(x) is not int or not 1<=x<=365*86400 for x in horizon_seconds.values())):
        raise ValueError("invalid horizon expiry mapping")


def create_subscription(library: Library, actor: Actor, collection: str, name: str,
                        backfill: str, *, filter: str="all_admitted", max_age_seconds: int|None=None, horizon_seconds: dict|None=None,
                        share_source_metadata: bool=True) -> dict:
    _owner(library,actor,collection,write=True)
    if type(share_source_metadata) is not bool:
        raise ValueError("invalid source metadata setting")
    if not isinstance(name,str) or not NAME.fullmatch(name) or backfill not in {"from_now","current"}:
        raise ValueError("invalid consumer name or backfill policy")
    _validate_filter(filter,max_age_seconds,horizon_seconds)
    db=library.db
    prior=db.execute("SELECT * FROM consumer_subscriptions WHERE collection=? AND name=?",
                     (collection,name)).fetchone()
    if prior:
        if (shares_sources(db,prior["id"])!=share_source_metadata or prior["backfill"]!=backfill or prior["state"]=="revoked" or
                prior["filter"]!=filter or prior["max_age_seconds"]!=max_age_seconds or
                (json.loads(prior["horizon_seconds"]) if prior["horizon_seconds"] else None)!=horizon_seconds):
            raise Conflict("consumer name already bound; use a new name")
        return _view(db,prior)
    if db.execute("SELECT count(*) FROM consumer_subscriptions WHERE collection=?",(collection,)).fetchone()[0]>=MAX_SUBSCRIPTIONS:
        raise CoreError("consumer subscription limit reached")
    id, now=uuid4().hex,_stamp(_now())
    with db:
        db.execute("""INSERT INTO consumer_subscriptions
            (id,collection,name,state,backfill,revision,created_at,filter,max_age_seconds,horizon_seconds)
            VALUES (?,?,?,?,?,1,?,?,?,?)""",(id,collection,name,"active",backfill,now,
                filter,max_age_seconds,json.dumps(horizon_seconds,sort_keys=True) if horizon_seconds else None))
        _set_source_sharing(db,collection,id,share_source_metadata)
        if backfill=="current":
            for row in db.execute("""SELECT e.id FROM delivery_events e
                JOIN documents s ON s.collection=e.collection AND s.id=e.document_id
                WHERE e.collection=? AND e.kind='accepted' AND s.visibility='active'
                AND s.current_version_id=e.version_id
                AND NOT EXISTS (SELECT 1 FROM delivery_events r WHERE r.accepted_event_id=e.id AND r.kind IN ('withdraw','delete'))
                AND NOT EXISTS (SELECT 1 FROM admission_delivery_blocks b
                    WHERE b.collection=e.collection AND b.version_id=e.version_id)""",(collection,)).fetchall():
                offer_matching(db,collection,row[0],now,archived=True,only_subscription=id)
    return _view(db,_subscription(db,id,collection))


def configure_subscription(library,actor,collection,subscription,revision,*,filter,max_age_seconds=None,horizon_seconds=None,
                           share_source_metadata: bool|None=None):
    """Prospective delivery configuration; previously recorded offers are immutable."""
    _owner(library,actor,collection,write=True)
    _validate_filter(filter,max_age_seconds,horizon_seconds)
    db=library.db
    row=_subscription(db,subscription,collection)
    if row["revision"]!=revision or row["state"]=="revoked":
        raise Conflict("subscription revision changed or revoked")
    with db:
        db.execute("""UPDATE consumer_subscriptions SET filter=?,max_age_seconds=?,horizon_seconds=?,revision=revision+1
            WHERE id=? AND collection=?""",(filter,max_age_seconds,
            json.dumps(horizon_seconds,sort_keys=True) if horizon_seconds else None,subscription,collection))
        if share_source_metadata is not None:
            _set_source_sharing(db,collection,subscription,share_source_metadata)
    return _view(db,_subscription(db,subscription,collection))


def control_subscription(library: Library, actor: Actor, collection: str, subscription: str,
                         revision: int, action: str) -> dict:
    _owner(library,actor,collection,write=True)
    db=library.db
    row=_subscription(db,subscription,collection)
    if type(revision) is not int or row["revision"]!=revision or row["state"]=="revoked":
        raise Conflict("consumer revision changed or grant revoked")
    if action not in {"pause","resume","revoke"}:
        raise ValueError("invalid consumer control")
    state={"pause":"paused","resume":"active","revoke":"revoked"}[action]
    with db:
        db.execute("UPDATE consumer_subscriptions SET state=?,revision=revision+1 WHERE id=?",
                   (state,subscription))
        if action=="revoke":
            db.execute("""UPDATE consumer_deliveries SET state='revoked',lease_id=NULL,lease_until=NULL
                WHERE subscription_id=? AND state IN ('leased','pending')""",(subscription,))
            db.execute("DELETE FROM consumer_credentials WHERE subscription_id=?",(subscription,))
        elif action=="pause":
            db.execute("""UPDATE consumer_deliveries SET state='pending',lease_id=NULL,lease_until=NULL
                WHERE subscription_id=? AND state='leased'""",(subscription,))
    return _view(db,_subscription(db,subscription,collection))


def delete_subscription(library: Library, actor: Actor, collection: str, subscription: str,
                        revision: int) -> dict:
    """Remove a feed, its credentials and its per-feed delivery history."""
    _owner(library,actor,collection,write=True)
    db=library.db
    with db:
        row=_subscription(db,subscription,collection)
        if type(revision) is not int or row["revision"]!=revision:
            raise Conflict("subscription revision changed")
        for result in db.execute("""SELECT a.event_id,a.assessment
            FROM consumer_deliveries d JOIN delivery_ext_assessments a ON a.event_id=d.event_id
            WHERE d.subscription_id=? AND json_type(a.assessment, ?)='object'""",
            (subscription, f"$.{VIDEO_PROJECTIONS}")).fetchall():
            record = json.loads(result["assessment"])
            projections = record[VIDEO_PROJECTIONS]
            if projections.pop(subscription, None) is not None:
                if not projections:
                    del record[VIDEO_PROJECTIONS]
                _write_assessment(db, collection, result["event_id"], record)
        for table in ("consumer_credentials","delivery_ext_offers","consumer_deliveries"):
            db.execute(f"DELETE FROM {table} WHERE subscription_id=?",(subscription,))
        db.execute("DELETE FROM consumer_subscriptions WHERE collection=? AND id=?",(collection,subscription))
    return {"subscription_id":subscription,"status":"deleted"}


def forward_archived(library: Library, actor: Actor, collection: str,
                     documents: tuple[tuple[str,str],...], targets: tuple[tuple[str,int],...] | None=None, *,
                     override_filters: bool=False) -> dict[str,int]:
    """Offer the current versions to matching feeds or explicitly selected targets."""
    _owner(library,actor,collection,write=True)
    if (type(override_filters) is not bool or not 1<=len(documents)<=MAX_FORWARD_DOCUMENTS or len({key for key,_ in documents})!=len(documents)
            or targets is None and override_filters
            or targets is not None and (not 1<=len(targets)<=MAX_SUBSCRIPTIONS or len({key for key,_ in targets})!=len(targets))
            or any(not HEX.fullmatch(key) or not HEX.fullmatch(version) for key,version in documents)):
        raise ValueError("invalid library forwarding selection")
    db=library.db
    now=_stamp(_now())
    counts={"queued":0,"already_offered":0,"filtered":0,"expired":0,
            "already_pending":0,"already_delivered":0,"already_expired":0,"already_cancelled":0}
    with db:
        if targets is None:
            counts["waiting_for_consumer"]=0
            feeds=db.execute("SELECT * FROM consumer_subscriptions WHERE collection=? AND state<>'revoked'",
                             (collection,)).fetchall()
        else:
            feeds=[]
            for sid,revision in targets:
                feed=_subscription(db,sid,collection)
                if type(revision) is not int or feed["revision"]!=revision or feed["state"]=="revoked":
                    raise Conflict("consumer changed or revoked; select the feed again")
                feeds.append(feed)
        for document,version in documents:
            event=db.execute("""SELECT e.id FROM documents s JOIN delivery_events e
                ON (e.collection,e.document_id,e.version_id)=(s.collection,s.id,s.current_version_id)
                WHERE s.collection=? AND s.id=? AND s.current_version_id=? AND s.visibility='active'
                  AND e.kind='accepted' AND NOT EXISTS (SELECT 1 FROM delivery_events r
                    WHERE r.collection=e.collection AND r.accepted_event_id=e.id AND r.kind IN ('withdraw','delete'))""",
                (collection,document,version)).fetchone()
            if event is None:
                raise Conflict("saved document changed or is unavailable; select its current version again")
            event_id=event["id"]
            assessment=assessment_for(db,collection,event_id)
            offered=dict(db.execute(f"""SELECT d.subscription_id,{OFFER_DISPOSITION_SQL}
                FROM consumer_deliveries d LEFT JOIN delivery_ext_offers o
                ON (o.subscription_id,o.event_id)=(d.subscription_id,d.event_id)
                WHERE d.collection=? AND d.event_id=?""",(now,collection,event_id)))
            unmatched=0
            for feed in feeds:
                if feed["id"] in offered:
                    counts["already_offered"]+=1
                    counts["already_"+offered[feed["id"]]]+=1
                elif not override_filters and not _matches_filter(feed["filter"],assessment,archived=True):
                    counts["filtered"]+=1
                    unmatched+=1
                elif (deadline:=_deadline(feed,assessment,now)[0]) is not None and deadline<=now:
                    counts["expired"]+=1
                elif _enqueue(db,collection,feed["id"],event_id,now):
                    counts["queued"]+=1
            # Revoking an unacknowledged offer leaves an audit row but no route.
            if targets is None and unmatched==len(feeds) and all(state=="cancelled" for state in offered.values()):
                db.execute("INSERT OR IGNORE INTO delivery_waiting VALUES (?,?,?,?,?)",
                           (collection,event_id,now,"archive","no_matching_subscription" if feeds else "no_subscription"))
                counts["waiting_for_consumer"]+=1
    return counts


def issue_token(library: Library, actor: Actor, collection: str, subscription: str) -> dict:
    _owner(library,actor,collection,write=True)
    db=library.db
    row=_subscription(db,subscription,collection)
    if row["state"]=="revoked":
        raise Conflict("consumer revoked")
    token=secrets.token_urlsafe(32)
    with db:
        db.execute("""INSERT INTO consumer_credentials VALUES (?,?,?)
            ON CONFLICT(subscription_id) DO UPDATE SET token_digest=excluded.token_digest,
            created_at=excluded.created_at""",(subscription,hashlib.sha256(token.encode("ascii")).hexdigest(),_stamp(_now())))
        db.execute("""UPDATE consumer_deliveries SET state='pending',lease_id=NULL,lease_until=NULL
            WHERE subscription_id=? AND state='leased'""",(subscription,))
    return {"subscription_id":subscription,"collection":collection,"token":token}


def authorize_consumer(db: sqlite3.Connection, subscription: str, *, trusted: bool, token: str | None) -> sqlite3.Row:
    # The URL names a configured subscription, not an arbitrary collection.
    # In trusted mode the peer is deliberately trusted to claim this identity.
    from docsrc.server.auth import AuthenticationError
    try:
        row=_subscription(db,subscription)
    except CoreError as exc:
        raise AuthenticationError("consumer authorization required") from exc
    if row["state"]=="revoked":
        raise AuthenticationError("consumer authorization required")
    if token is None:
        if not trusted:
            raise AuthenticationError("consumer authorization required")
    else:
        if not TOKEN.fullmatch(token):
            raise AuthenticationError("consumer authorization required")
        credential=db.execute("SELECT token_digest FROM consumer_credentials WHERE subscription_id=?",
                              (subscription,)).fetchone()
        if credential is None or not secrets.compare_digest(credential[0],hashlib.sha256(token.encode("ascii")).hexdigest()):
            raise AuthenticationError("consumer authorization required")
    return row


def capabilities(library: Library, subscription: str) -> dict:
    row=_subscription(library.db,subscription)
    return {"schema":CONTRACT,"installation_id":library.installation.id,
            "subscription_id":subscription,"collection":row["collection"],
            "state":row["state"],"profile":PROFILE,"lease_seconds":LEASE_SECONDS}


def _active(library: Library, subscription: str) -> sqlite3.Row:
    row=_subscription(library.db,subscription)
    require_collection_writable(library.db,row["collection"])
    if row["state"]!="active":
        raise Conflict("consumer is paused or revoked")
    return row


def _delivery(db: sqlite3.Connection, subscription: str, event: str) -> sqlite3.Row:
    if not isinstance(event,str) or not HEX.fullmatch(event):
        raise CoreError("unknown delivery event")
    row=db.execute("""SELECT e.*,d.subscription_id,d.state,d.attempts,d.due_at,d.lease_id,
        d.lease_until,d.ack_id,d.acked_at,d.ack_lease_id,
        o.variant AS variant,o.deadline,o.expiry_rule,o.expired_at
        FROM consumer_deliveries d JOIN delivery_events e ON e.id=d.event_id AND e.collection=d.collection
        JOIN delivery_ext_offers o ON o.subscription_id=d.subscription_id AND o.event_id=d.event_id
        WHERE d.subscription_id=? AND d.event_id=?""",(subscription,event)).fetchone()
    if row is None:
        raise CoreError("unknown delivery event")
    return row


def _video_projection(db, row):
    original = row["accepted_event_id"] or row["id"]
    record = _assessment_record(db, row["collection"], original)
    return record.get(VIDEO_PROJECTIONS, {}).get(row["subscription_id"])


def _offer_header(db,row,*,include_video_projection=True):
    header=_header(row)
    original=row["accepted_event_id"] or row["id"]
    if row["variant"]=="archive":
        promoted=db.execute("SELECT manifest_digest FROM delivery_ext_archived WHERE event_id=?",(original,)).fetchone()
        if promoted:
            header["manifest_digest"]=promoted[0]
    context=context_for(db,row["collection"],original)
    if context and row["variant"] in context["digests"]:
        header["manifest_digest"]=context["digests"][row["variant"]]
    projection = _video_projection(db,row) if include_video_projection else None
    if projection:
        header["manifest_digest"] = projection["manifest_digest"]
    if row["kind"]=="accepted":
        header["assessment"]=assessment_for(db,row["collection"],row["id"])
        if projection:
            extensions = header["assessment"].setdefault("extensions", {})
            extensions["delivery_media/v1"] = {
                "omitted_large_videos": projection["omitted"],
                "max_video_bytes": projection["limit"],
            }
    header.pop("event_digest")
    return {**header,"event_digest":fingerprint(header)}


def _verified_manifest(library,row,*,new_projection=None,prepare_reads=None):
    if row["kind"]!="accepted":
        return []
    db=library.db
    source=db.execute("SELECT visibility FROM documents WHERE id=? AND collection=?",
                      (row["document_id"],row["collection"])).fetchone()
    if db.execute("""SELECT 1 FROM delivery_events WHERE accepted_event_id=? AND kind IN ('withdraw','delete')""",
                  (row["id"],)).fetchone():
        raise Conflict("version withdrawn or deleted")
    if row["variant"]=="transient":
        from . import transient
        record=db.execute("SELECT * FROM delivery_ext_transients WHERE collection=? AND version_id=?",
                          (row["collection"],row["version_id"])).fetchone()
        if record is None or record["state"]!="owned":
            raise Conflict("transient payload expired")
        manifest=transient.manifest(record)
    else:
        # Archival withdrawal need not revoke an already authorized offer.
        # Explicit delivery revocations above still fence every content read.
        if source is None or source["visibility"] not in ("active","withdrawn"):
            raise Conflict("version withdrawn or deleted")
        manifest=_manifest(db,row["version_id"])
    context=context_for(db,row["collection"],row["id"])
    if context and row["variant"] in context["digests"]:
        manifest=_with_context(manifest,context["entry"])
    if fingerprint(manifest)!=_offer_header(db,row,include_video_projection=False)["manifest_digest"]:
        raise IntegrityError("accepted delivery manifest changed")
    projection = _video_projection(db,row)
    selected = manifest
    if projection is not None:
        selected = _without_large_videos(manifest, projection["limit"])
        if fingerprint(selected) != projection["manifest_digest"]:
            raise IntegrityError("projected delivery manifest changed")
    elif new_projection is not None:
        limit = forward_video_limit()
        selected = _without_large_videos(manifest, limit)
        if len(selected) != len(manifest):
            new_projection.update(limit=limit, manifest_digest=fingerprint(selected),
                                  omitted=len(manifest) - len(selected), variant=row["variant"])
    if prepare_reads is not None:
        from .file_work import version_files, payload_files
        if row["variant"] == "transient":
            directory = transient._directory(library, row["version_id"])
            reads = payload_files(directory, json.loads(record["plan"]))
        else:
            reads = version_files(library, row["version_id"])
        excluded = {a["sha256"] for a in manifest} - {a["sha256"] for a in selected}
        prepare_reads.extend(file for file in reads if file[1] not in excluded)
        return selected
    if row["variant"] == "transient":
        omitted = {entry["sha256"] for entry in manifest} - {entry["sha256"] for entry in selected}
        transient.verified_manifest(library,record,omitted=omitted)
    elif len(selected) == len(manifest):
        library._verify_version(row["version_id"])
    else:
        from .file_work import check
        keys = {(entry["role"], entry["name"]) for entry in selected}
        for artifact in library._artifacts(row["version_id"]):
            if (artifact["role"], artifact["name"]) in keys:
                check(library._path(artifact["path"]), artifact["sha256"], artifact["size"])
    if context and row["variant"] in context["digests"]:
        _context_data(context)
    return selected


def expire_due(db,collection,stamp):
    require_collection_writable(db,collection)
    with db:
        for row in db.execute("""SELECT o.subscription_id,o.event_id FROM delivery_ext_offers o
            JOIN consumer_deliveries d ON (d.subscription_id,d.event_id)=(o.subscription_id,o.event_id)
            WHERE o.collection=? AND o.expired_at IS NULL AND o.deadline<=?
            AND d.state IN ('pending','leased')""",(collection,stamp)).fetchall():
            db.execute("""UPDATE consumer_deliveries SET state='revoked',lease_id=NULL,lease_until=NULL
                WHERE subscription_id=? AND event_id=?""",tuple(row))
            db.execute("UPDATE delivery_ext_offers SET expired_at=? WHERE subscription_id=? AND event_id=?",
                       (stamp,*tuple(row)))


def event_status(library,subscription,event,*,snapshot=False):
    sub=_active(library,subscription)
    if not snapshot:
        library.recover()
        expire_due(library.db,sub["collection"],_stamp(_now()))
    row=_delivery(library.db,subscription,event)
    header=_offer_header(library.db,row)
    revoked=row["kind"]!="accepted" or bool(library.db.execute(
        "SELECT 1 FROM delivery_events WHERE accepted_event_id=? AND kind IN ('withdraw','delete')",(event,)).fetchone())
    # Snapshot readers report expiry immediately without mutating the lease.
    expired=bool(row["expired_at"] or (snapshot and row["state"] in ("pending","leased")
                 and row["deadline"] and row["deadline"]<=_stamp(_now())))
    purged=row["variant"]=="transient" and not library.db.execute(
        "SELECT 1 FROM delivery_ext_transients WHERE version_id=? AND state='owned'",(row["version_id"],)).fetchone()
    access="revoked" if revoked or row["state"]=="revoked" and not expired else "expired" if expired or purged else "available"
    if access=="available":
        _verified_manifest(library,row)
    return {"schema":CONTRACT,"event":header,"access_state":access,
            "delivery_state":"expired" if expired else row["state"],
            "deadline":row["deadline"],"expiry_rule":row["expiry_rule"]}


def _leased_view(db,row,manifest):
    return {"schema":CONTRACT,"event":_offer_header(db,row),"artifacts":manifest,
            "lease_id":row["lease_id"],"lease_until":row["lease_until"],"attempt":row["attempts"],
            "deadline":row["deadline"],"expiry_rule":row["expiry_rule"],"representation":row["variant"]}


def pull(library: Library, subscription: str, *, now: datetime | None=None) -> dict:
    from .io_steps import run_inline
    return run_inline(pull_steps(library, subscription, now=now))


def pull_steps(library, subscription, *, now=None, authorize=None):
    from . import file_work
    if authorize:
        authorize()
    sub=_active(library,subscription)
    # Finish a crashed publication before reading its historical paths.
    library.recover()
    db=library.db
    instant=now or _now()
    stamp=_stamp(instant)
    expire_due(db,sub["collection"],stamp)
    with db:
        db.execute("""UPDATE consumer_deliveries SET state='pending',lease_id=NULL,lease_until=NULL
            WHERE subscription_id=? AND state='leased' AND lease_until<=?""",(subscription,stamp))
    row=db.execute("""SELECT event_id FROM consumer_deliveries
        WHERE subscription_id=? AND state='leased'""",(subscription,)).fetchone()
    if row:
        leased = _delivery(db,subscription,row[0])
    else:
        # Revocations take priority. Preserve event order within each class.
        next_row=db.execute("""SELECT d.event_id,d.due_at FROM consumer_deliveries d
            JOIN delivery_events e ON e.id=d.event_id
            WHERE d.subscription_id=? AND d.state='pending'
            ORDER BY (e.kind='accepted'),e.sequence LIMIT 1""",(subscription,)).fetchone()
        if next_row is None or next_row["due_at"]>stamp:
            return {"schema":CONTRACT,"event":None,
                    "next_due_at":next_row["due_at"] if next_row else None}
        leased = _delivery(db,subscription,next_row["event_id"])
    if file_work.current.get() is not None:
        reads = []
        _verified_manifest(library, leased, new_projection={}, prepare_reads=reads)
        if (yield from file_work.prove(reads)):
            # Revocation, expiry, another pull or a new projection may have
            # changed the head. Start selection again with a fresh clock.
            return (yield from pull_steps(library, subscription, now=now, authorize=authorize))
    projection = {}
    manifest = _verified_manifest(library,leased,new_projection=projection)
    if row and not projection:
        return _leased_view(db,leased,manifest)
    event = leased["id"]
    with db:
        if projection:
            # Persist before publishing the lease. Existing full-video leases
            # need a new ID so acknowledgments cannot cross representations.
            record = _assessment_record(db,leased["collection"],event)
            record.setdefault(VIDEO_PROJECTIONS, {})[subscription] = projection
            _write_assessment(db,leased["collection"],event,record)
        db.execute("""UPDATE consumer_deliveries SET state='leased',attempts=attempts+1,
            lease_id=?,lease_until=? WHERE subscription_id=? AND event_id=? AND state IN ('pending','leased')""",
            (uuid4().hex,_stamp(instant+timedelta(seconds=LEASE_SECONDS)),subscription,event))
    return _leased_view(db,_delivery(db,subscription,event),manifest)


def _require_lease(row: sqlite3.Row, lease: str, instant: datetime) -> None:
    if row["state"]!="leased" or row["lease_id"]!=lease or row["lease_until"]<=_stamp(instant) or (row["deadline"] and row["deadline"]<=_stamp(instant)):
        raise Conflict("delivery lease is no longer valid")


def read_artifact(library: Library, subscription: str, event: str, lease: str, index: int,
                  *, now: datetime | None=None, snapshot: bool=False) -> bytes:
    _active(library,subscription)
    if not snapshot:
        library.recover()
    row=_delivery(library.db,subscription,event)
    _require_lease(row,lease,now or _now())
    if row["kind"]!="accepted":
        raise CoreError("revocation has no content")
    manifest=_verified_manifest(library,row)
    if type(index) is not int or not 0<=index<len(manifest):
        raise CoreError("unknown delivery artifact")
    entry=manifest[index]
    if (_video_projection(library.db,row) is None and entry["media_type"].startswith("video/")
            and entry["size"] > forward_video_limit()):
        raise Conflict("Video exceeds the forwarding limit. Pull again for a renewed delivery lease.")
    context=context_for(library.db,row["collection"],row["id"])
    if context and entry==context["entry"]:
        return _context_data(context)
    if row["variant"]=="transient":
        from . import transient
        record=library.db.execute("SELECT * FROM delivery_ext_transients WHERE version_id=? AND collection=?",
                                   (row["version_id"],row["collection"])).fetchone()
        return transient.read(library,record,entry)
    # This is the exact immutable archived offer, checked above against
    # the live lease, revocations, source and manifest. Do not reopen the
    # withdrawn version to normal library readers or new subscriptions.
    from .filesystem import verify
    artifact=library.db.execute("""SELECT a.path,a.sha256,a.size FROM artifacts a
        JOIN versions v ON v.id=a.version_id JOIN documents s ON s.id=v.document_id
        WHERE s.collection=? AND s.id=? AND v.id=? AND a.role=? AND a.name=?""",
        (row["collection"],row["document_id"],row["version_id"],entry["role"],entry["name"])).fetchone()
    if artifact is None:raise IntegrityError("accepted delivery artifact unavailable")
    return verify(library._path(artifact["path"]),artifact["sha256"],artifact["size"])


def acknowledge(library: Library, subscription: str, event: str, lease: str, ack: str,
                digest: str, manifest_digest: str, *, now: datetime | None=None) -> dict:
    from .io_steps import run_inline
    return run_inline(acknowledge_steps(library, subscription, event, lease, ack, digest, manifest_digest, now=now))


def acknowledge_steps(library, subscription, event, lease, ack, digest, manifest_digest, *, now=None, authorize=None):
    from . import file_work
    if authorize:
        authorize()
    _active(library,subscription)
    library.recover()
    if not isinstance(ack,str) or not HEX.fullmatch(ack):
        raise ValueError("invalid acknowledgment ID")
    db=library.db
    instant=now or _now()
    row=_delivery(db,subscription,event)
    header=_offer_header(db,row)
    if digest!=header["event_digest"] or manifest_digest!=header["manifest_digest"]:
        raise Conflict("acknowledgment digest differs from immutable event")
    if row["state"]=="acked":
        if row["ack_id"]!=ack or row["ack_lease_id"]!=lease:
            raise Conflict("event already acknowledged with a different receipt")
        return {"event_id":event,"ack_id":ack,"acked_at":row["acked_at"],"status":"acked"}
    _require_lease(row,lease,instant)
    if file_work.current.get() is not None:
        reads = []
        _verified_manifest(library, row, prepare_reads=reads)
        if (yield from file_work.prove(reads)):
            return (yield from acknowledge_steps(library, subscription, event, lease, ack,
                                                 digest, manifest_digest, now=now, authorize=authorize))
    _verified_manifest(library,row)
    if db.execute("SELECT 1 FROM consumer_deliveries WHERE subscription_id=? AND ack_id=?",
                  (subscription,ack)).fetchone():
        raise Conflict("acknowledgment ID already bound")
    stamp=_stamp(instant)
    with db:
        db.execute("""UPDATE consumer_deliveries SET state='acked',lease_id=NULL,lease_until=NULL,
            ack_id=?,acked_at=?,ack_lease_id=? WHERE subscription_id=? AND event_id=?""",
            (ack,stamp,lease,subscription,event))
    return {"event_id":event,"ack_id":ack,"acked_at":stamp,"status":"acked"}


def retry(library: Library, subscription: str, event: str, lease: str,
          *, now: datetime | None=None) -> dict:
    _active(library,subscription)
    db=library.db
    instant=now or _now()
    row=_delivery(db,subscription,event)
    _require_lease(row,lease,instant)
    due=_stamp(instant+timedelta(seconds=min(3600,2**min(12,row["attempts"]))))
    with db:
        db.execute("""UPDATE consumer_deliveries SET state='pending',lease_id=NULL,lease_until=NULL,due_at=?
            WHERE subscription_id=? AND event_id=?""",(due,subscription,event))
    return {"event_id":event,"status":"pending","due_at":due}

# Both admission audit and staging use the same disposition precedence.
# The aliases d/o refer to consumer_deliveries/delivery_ext_offers.
OFFER_DISPOSITION_SQL = """CASE WHEN d.state='acked' THEN 'delivered'
    WHEN o.expired_at IS NOT NULL OR (d.state IN ('pending','leased') AND o.deadline<=?) THEN 'expired'
    WHEN d.state IN ('pending','leased') THEN 'pending'
    WHEN d.state='revoked' THEN 'cancelled' END"""
OFFER_COUNTS_SQL = ", ".join(f"count(CASE WHEN disposition='{key}' THEN 1 END) AS {key}"
                            for key in ("delivered","pending","expired","cancelled"))


def delivery_audit(library: Library, actor: Actor, collection: str, *, days: int=7,
                   subscription: str|None=None, outcome: str="all", limit: int=25, offset: int=0) -> dict:
    """Bounded activity from the actual per-feed delivery ledger."""
    _owner(library,actor,collection)
    if not (1<=days<=365 and 1<=limit<=100 and 0<=offset<=1000000 and outcome in AUDIT_OUTCOMES):
        raise ValueError("invalid delivery audit range")
    db=library.db
    if subscription is not None:
        _subscription(db,subscription,collection)
    now=_now()
    items=[dict(row) for row in db.execute(f"""WITH offers AS (
        SELECT d.subscription_id,s.name AS consumer,e.id AS event_id,e.document_id,e.version_id,o.variant,d.attempts,
               {OFFER_DISPOSITION_SQL} AS status,
               CASE WHEN d.state='acked' THEN d.acked_at
                    WHEN o.expired_at IS NOT NULL THEN o.expired_at
                    WHEN d.state IN ('pending','leased') AND o.deadline<=? THEN o.deadline
                    ELSE d.due_at END AS at
        FROM consumer_subscriptions s JOIN consumer_deliveries d ON (d.collection,d.subscription_id)=(s.collection,s.id)
        JOIN delivery_ext_offers o ON (o.subscription_id,o.event_id)=(d.subscription_id,d.event_id)
        JOIN delivery_events e ON (e.collection,e.id)=(d.collection,d.event_id)
        WHERE s.collection=? AND (? IS NULL OR s.id=?) AND e.kind='accepted'
    ), page AS (
        SELECT * FROM offers WHERE at>=? AND (?='all' OR status=?)
        ORDER BY at DESC,subscription_id,event_id LIMIT ? OFFSET ?
    ) SELECT page.*, (v.id IS NOT NULL) AS library_available,
        coalesce(json_extract(v.metadata,'$.title'),json_extract(a.assessment,'$.document.title')) AS title
    FROM page LEFT JOIN documents doc ON doc.id=page.document_id AND doc.collection=? AND doc.visibility='active'
    LEFT JOIN versions v ON v.id=page.version_id AND v.document_id=doc.id
    LEFT JOIN delivery_ext_transients t ON t.event_id=page.event_id AND t.state='owned'
    LEFT JOIN delivery_ext_assessments a ON a.event_id=page.event_id AND t.event_id IS NOT NULL
    ORDER BY page.at DESC,page.subscription_id,page.event_id""",
        (_stamp(now),_stamp(now),collection,subscription,subscription,_stamp(now-timedelta(days=days)),
         outcome,outcome,limit+1,offset,collection))]
    return {"items":items[:limit],"next_offset":offset+limit if len(items)>limit else None}


def candidate_delivery_counts(db: sqlite3.Connection, collection: str, candidate_id: str,
                              *, now: datetime|None=None) -> dict|None:
    """Actual consumer receipt states of exact delivery/promotion bindings.

    Durable transient custody, review results, and promotion receipts survive
    audit expiry. Audit bindings also cover deduplicated transient intakes.
    No guessed source/title matches and no payload reads.
    """
    row=db.execute("""WITH candidate AS (
        SELECT * FROM stage_candidates WHERE collection=? AND id=?
    ), bound AS (
        SELECT t.version_id FROM candidate c JOIN delivery_ext_transients t
        ON (t.collection,t.candidate_id)=(c.collection,c.id)
        UNION
        SELECT json_extract(j.value,'$.version_id') FROM candidate c JOIN delivery_ext_reviews r
        ON (r.collection,r.candidate_id)=(c.collection,c.id),json_each(r.result,'$.items') j
        WHERE r.completed_at IS NOT NULL
        UNION
        SELECT j.value FROM candidate c JOIN delivery_ext_intakes i
        ON (i.collection,i.candidate_id)=(c.collection,c.id)
        JOIN admission_audit a ON (a.collection,a.actor,a.request_id)=(i.collection,i.actor,i.request_id),json_each(a.evidence,'$.delivery_versions') j
        UNION
        SELECT j.value FROM candidate c JOIN stage_requests r
        ON (r.collection,r.candidate_id)=(c.collection,c.id)
        JOIN admission_audit a ON (a.collection,a.actor,a.request_id)=(r.collection,r.actor,r.id),
        json_each(a.evidence,'$.delivery_versions') j
        UNION
        SELECT r.version_id FROM candidate c JOIN acquisition_requests q
        ON (q.collection,q.actor,q.parent_id)=(c.collection,c.promotion_actor,c.promotion_id)
        JOIN requests r ON (r.collection,r.actor,r.id)=(q.collection,q.actor,q.id)
        WHERE r.version_id IS NOT NULL
    ), states AS (
        SELECT w.event_id AS waiting,"""+OFFER_DISPOSITION_SQL+""" AS disposition FROM bound b
        LEFT JOIN delivery_events e ON e.collection=? AND e.version_id=b.version_id AND e.kind='accepted'
        LEFT JOIN consumer_deliveries d ON (d.collection,d.event_id)=(e.collection,e.id)
        LEFT JOIN delivery_ext_offers o ON (o.subscription_id,o.event_id)=(d.subscription_id,d.event_id)
        LEFT JOIN delivery_waiting w ON (w.collection,w.event_id)=(e.collection,e.id)
        WHERE b.version_id IS NOT NULL
    ) SELECT count(*) AS bound,count(DISTINCT waiting) AS waiting,"""+OFFER_COUNTS_SQL+""" FROM states""",
        (collection,candidate_id,(now or _now()).astimezone(timezone.utc).isoformat(timespec="microseconds"),collection)).fetchone()
    if not row["bound"]:
        return None
    return {k:row[k] for k in ("delivered","pending","expired","cancelled")} | ({"waiting":row["waiting"]} if row["waiting"] else {})


def version_delivery_state(db: sqlite3.Connection, collection: str, versions: tuple[str,...]) -> str:
    """Aggregate only delivery states for the exact accepted revisions."""
    states=set()
    for version in versions:
        states.update(row[0] for row in db.execute("""SELECT d.state FROM consumer_deliveries d
            JOIN delivery_events e ON e.id=d.event_id
            WHERE e.collection=? AND e.version_id=? AND e.kind='accepted'""",(collection,version)))
    if states & {"pending","leased"}:
        return "pending"
    if states and states=={"acked"}:
        return "acknowledged"
    if states:
        return "revoked"
    if versions and all(db.execute("SELECT 1 FROM admission_delivery_blocks WHERE collection=? AND version_id=?",
                                   (collection,version)).fetchone() for version in versions):
        return "not_released"
    return "not_configured"


def shares_sources(db: sqlite3.Connection, subscription: str) -> bool:
    return db.execute("""SELECT 1 FROM consumer_subscriptions s WHERE id=? AND NOT EXISTS
        (SELECT 1 FROM consumer_source_opt_out WHERE subscription_id=s.id)""", (subscription,)).fetchone() is not None


def _set_source_sharing(db, collection, subscription, enabled):
    if type(enabled) is not bool:
        raise ValueError("invalid source metadata setting")
    if enabled:
        db.execute("DELETE FROM consumer_source_opt_out WHERE collection=? AND subscription_id=?",
                   (collection,subscription))
    else:
        db.execute("INSERT INTO consumer_source_opt_out VALUES (?,?) ON CONFLICT(subscription_id) DO NOTHING",
                   (collection,subscription))


def source_directory(library, subscription):
    from .source_directory import consumer_directory

    if not shares_sources(library.db,subscription):
        raise Conflict("source directory unavailable")
    collection = _active(library, subscription)["collection"]
    items = consumer_directory(library.db, collection)
    return {"schema": "SourceDirectory/v1", "collection": collection,
            "subscription_id": subscription, "installation_id": library.installation.id,
            "digest": fingerprint(items), "items": items}


def source_context(library, subscription, result):
    event = result.get("event")
    if not shares_sources(library.db,subscription) or not event or event["kind"] != "accepted":
        return None
    collection = _active(library, subscription)["collection"]
    return _assessment_record(library.db, collection, event["id"]).get("_source_context")
