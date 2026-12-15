"""Durable pull delivery over the installation's single writer/registry.

Events contain immutable, path-independent headers only. The accepted
manifest is reconstructed from verified version artifacts, never from
capture annotations or observation-only evidence. No consumer runs during
Save; the caller's existing transaction enqueues independent rows.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
import secrets
import sqlite3
from typing import TYPE_CHECKING
from uuid import uuid4

from .collections import require_collection_writable
from .commands import Actor, Conflict, CoreError, IntegrityError
from .models import fingerprint

if TYPE_CHECKING:
    from .library import Library

PROFILE = "version-artifacts/v1"
CONTRACT = "DocsrcDelivery/v1"
LEASE_SECONDS = 120
MAX_SUBSCRIPTIONS = 64
HEX = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")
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


def _header(row: sqlite3.Row | dict) -> dict:
    header = {k:row[k] for k in HEADER_FIELDS}
    if fingerprint(header) != row["event_digest"]:
        raise IntegrityError("delivery event header digest mismatch")
    return {**header, "event_digest": row["event_digest"]}


def _event(library: Library, collection: str, source: str, version: str, prior_version: str | None,
           kind: str, manifest_digest: str, accepted_event_id: str | None, occurred_at: str) -> dict:
    db = library.db
    sequence = db.execute("SELECT coalesce(max(sequence),0)+1 FROM delivery_events WHERE collection=?",
                          (collection,)).fetchone()[0]
    header = dict(zip(HEADER_FIELDS, (uuid4().hex, collection, sequence, library.installation.id,
                   source, version, prior_version, kind, accepted_event_id, manifest_digest, occurred_at), strict=True))
    digest = fingerprint(header)
    db.execute("""INSERT INTO delivery_events
        (id,collection,sequence,origin_installation,source_id,version_id,prior_version_id,kind,
         accepted_event_id,manifest_digest,occurred_at,event_digest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (*header.values(), digest))
    return {**header, "event_digest":digest}


def _enqueue(db: sqlite3.Connection, collection: str, subscription: str, event: str, due: str) -> None:
    db.execute("""INSERT OR IGNORE INTO consumer_deliveries
        (collection,subscription_id,event_id,state,due_at) VALUES (?,?,?,'pending',?)""",
        (collection, subscription, event, due))


def register_accepted(library: Library, collection: str, source: str, version: str,
                      prior_version: str | None, accepted_at: str, *, delivery_enabled: bool=True) -> None:
    """Called only inside the accepted-version publication transaction."""
    db = library.db
    if not db.in_transaction:
        raise IntegrityError("delivery event requires publication transaction")
    event = _event(library, collection, source, version, prior_version, "accepted",
                   fingerprint(_manifest(db,version)), None, accepted_at)
    # Keep the stable header for lifecycle/revocation even when no content
    # offers are authorized. Current backfill must honor the same denial.
    if not delivery_enabled:
        db.execute("INSERT INTO admission_delivery_blocks VALUES (?,?)",(collection,version))
        return
    for r in db.execute("SELECT id FROM consumer_subscriptions WHERE collection=? AND state<>'revoked'",
                        (collection,)).fetchall():
        _enqueue(db, collection, r[0], event["id"], accepted_at)


def register_revocation(library: Library, collection: str, source: str, version: str, kind: str) -> None:
    """Called inside the visibility/deletion fence transaction, before purge."""
    db = library.db
    if not db.in_transaction or kind not in {"withdraw","delete"}:
        raise IntegrityError("invalid revocation transaction")
    accepted = db.execute("""SELECT * FROM delivery_events WHERE collection=? AND version_id=?
                             AND source_id=? AND kind='accepted'""", (collection,version,source)).fetchone()
    if accepted is None:
        raise IntegrityError("missing accepted delivery header")
    original = _header(accepted)
    if db.execute("SELECT 1 FROM delivery_events WHERE collection=? AND version_id=? AND kind=?",
                  (collection,version,kind)).fetchone():
        return
    now = _stamp(_now())
    event = _event(library,collection,source,version,original["prior_version_id"],
                   kind,original["manifest_digest"],original["id"],now)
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
        _enqueue(db,collection,row[0],event["id"],now)


def deletion_inventory(db: sqlite3.Connection, collection: str, source: str) -> list[dict]:
    """Stable non-content inventory binds a deletion confirmation to queue state."""
    return [dict(row) for row in db.execute("""SELECT d.subscription_id,d.event_id,d.state,d.attempts,
        d.lease_id,d.ack_id,e.kind FROM consumer_deliveries d
        JOIN delivery_events e ON e.id=d.event_id AND e.collection=d.collection
        WHERE e.collection=? AND e.source_id=? ORDER BY d.subscription_id,e.sequence""",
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


def _view(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    counts={r[0]:r[1] for r in db.execute("""SELECT state,count(*) FROM consumer_deliveries
        WHERE subscription_id=? GROUP BY state""",(row["id"],))}
    return {**dict(row),"counts":counts,"credential_configured":bool(db.execute(
        "SELECT 1 FROM consumer_credentials WHERE subscription_id=?",(row["id"],)).fetchone())}


def list_subscriptions(library: Library, actor: Actor, collection: str) -> list[dict]:
    _owner(library,actor,collection)
    return [_view(library.db,row) for row in library.db.execute(
        "SELECT * FROM consumer_subscriptions WHERE collection=? ORDER BY name",(collection,))]


def create_subscription(library: Library, actor: Actor, collection: str, name: str,
                        backfill: str) -> dict:
    _owner(library,actor,collection,write=True)
    if not isinstance(name,str) or not NAME.fullmatch(name) or backfill not in {"from_now","current"}:
        raise ValueError("invalid consumer name or backfill policy")
    db=library.db
    prior=db.execute("SELECT * FROM consumer_subscriptions WHERE collection=? AND name=?",
                     (collection,name)).fetchone()
    if prior:
        if prior["backfill"]!=backfill or prior["state"]=="revoked":
            raise Conflict("consumer name already bound; use a new name")
        return _view(db,prior)
    if db.execute("SELECT count(*) FROM consumer_subscriptions WHERE collection=?",(collection,)).fetchone()[0]>=MAX_SUBSCRIPTIONS:
        raise CoreError("consumer subscription limit reached")
    id, now=uuid4().hex,_stamp(_now())
    with db:
        db.execute("INSERT INTO consumer_subscriptions VALUES (?,?,?,'paused',?,?,1,?)",
                   (id,collection,name,backfill,PROFILE,now))
        if backfill=="current":
            db.execute("""INSERT INTO consumer_deliveries
                (collection,subscription_id,event_id,state,due_at)
                SELECT e.collection,?,e.id,'pending',? FROM delivery_events e
                JOIN sources s ON s.collection=e.collection AND s.id=e.source_id
                WHERE e.collection=? AND e.kind='accepted' AND s.visibility='active'
                AND s.current_version_id=e.version_id
                AND NOT EXISTS (SELECT 1 FROM admission_delivery_blocks b
                    WHERE b.collection=e.collection AND b.version_id=e.version_id)""",(id,now,collection))
    return _view(db,_subscription(db,id,collection))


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
            "state":row["state"],"profile":row["profile"],"lease_seconds":LEASE_SECONDS}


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
        d.lease_until,d.ack_id,d.acked_at,d.ack_lease_id
        FROM consumer_deliveries d JOIN delivery_events e ON e.id=d.event_id AND e.collection=d.collection
        WHERE d.subscription_id=? AND d.event_id=?""",(subscription,event)).fetchone()
    if row is None:
        raise CoreError("unknown delivery event")
    return row


def _verified_manifest(library: Library, row: sqlite3.Row) -> list[dict]:
    if row["kind"]!="accepted":
        return []
    source=library.db.execute("SELECT visibility FROM sources WHERE id=? AND collection=?",
                              (row["source_id"],row["collection"])).fetchone()
    if source is None or source["visibility"]!="active":
        raise Conflict("version withdrawn or deleted")
    manifest=_manifest(library.db,row["version_id"])
    if fingerprint(manifest)!=row["manifest_digest"]:
        raise IntegrityError("accepted delivery manifest changed")
    library._verify_version(row["version_id"])
    return manifest


def event_status(library: Library, subscription: str, event: str) -> dict:
    """Recheck current authority/visibility without claiming or changing a lease."""
    _active(library,subscription)
    library.recover()
    row=_delivery(library.db,subscription,event)
    header=_header(row)
    source=library.db.execute("SELECT visibility FROM sources WHERE id=? AND collection=?",
                              (row["source_id"],row["collection"])).fetchone()
    available=(row["kind"]=="accepted" and row["state"]!="revoked" and
               source is not None and source["visibility"]=="active")
    if available:
        _verified_manifest(library,row)
    return {"schema":CONTRACT,"event":header,"access_state":"available" if available else "revoked",
            "delivery_state":row["state"]}


def _leased_view(row: sqlite3.Row, manifest: list[dict]) -> dict:
    return {"schema":CONTRACT,"event":_header(row),"artifacts":manifest,
            "lease_id":row["lease_id"],"lease_until":row["lease_until"],"attempt":row["attempts"]}


def pull(library: Library, subscription: str, *, now: datetime | None=None) -> dict:
    _active(library,subscription)
    # Finish a crashed publication before reading its historical paths.
    library.recover()
    db=library.db
    instant=now or _now()
    stamp=_stamp(instant)
    with db:
        db.execute("""UPDATE consumer_deliveries SET state='pending',lease_id=NULL,lease_until=NULL
            WHERE subscription_id=? AND state='leased' AND lease_until<=?""",(subscription,stamp))
    row=db.execute("""SELECT event_id FROM consumer_deliveries
        WHERE subscription_id=? AND state='leased'""",(subscription,)).fetchone()
    if row:
        leased=_delivery(db,subscription,row[0])
        return _leased_view(leased,_verified_manifest(library,leased))
    # Revocations take priority over pending acceptance, which may be backed
    # off. Within each class, preserve event order, including historical versions.
    next_row=db.execute("""SELECT d.event_id,d.due_at FROM consumer_deliveries d
        JOIN delivery_events e ON e.id=d.event_id
        WHERE d.subscription_id=? AND d.state='pending'
        ORDER BY (e.kind='accepted'),e.sequence LIMIT 1""",(subscription,)).fetchone()
    if next_row is None or next_row["due_at"]>stamp:
        return {"schema":CONTRACT,"event":None,
                "next_due_at":next_row["due_at"] if next_row else None}
    event=next_row["event_id"]
    row=_delivery(db,subscription,event)
    manifest=_verified_manifest(library,row)
    _header(row)
    with db:
        db.execute("""UPDATE consumer_deliveries SET state='leased',attempts=attempts+1,
            lease_id=?,lease_until=? WHERE subscription_id=? AND event_id=? AND state='pending'""",
            (uuid4().hex,_stamp(instant+timedelta(seconds=LEASE_SECONDS)),subscription,event))
    return _leased_view(_delivery(db,subscription,event),manifest)


def _require_lease(row: sqlite3.Row, lease: str, instant: datetime) -> None:
    if row["state"]!="leased" or row["lease_id"]!=lease or row["lease_until"]<=_stamp(instant):
        raise Conflict("delivery lease is no longer valid")


def read_artifact(library: Library, subscription: str, event: str, lease: str, index: int,
                  *, now: datetime | None=None) -> bytes:
    _active(library,subscription)
    library.recover()
    row=_delivery(library.db,subscription,event)
    _require_lease(row,lease,now or _now())
    if row["kind"]!="accepted":
        raise CoreError("revocation has no content")
    manifest=_verified_manifest(library,row)
    if type(index) is not int or not 0<=index<len(manifest):
        raise CoreError("unknown delivery artifact")
    entry=manifest[index]
    actor=Actor("consumer-"+subscription,frozenset({row["collection"]}))
    return library.read_artifact(actor,row["source_id"],row["version_id"],entry["role"],entry["name"],row["collection"])


def acknowledge(library: Library, subscription: str, event: str, lease: str, ack: str,
                digest: str, manifest_digest: str, *, now: datetime | None=None) -> dict:
    _active(library,subscription)
    library.recover()
    if not isinstance(ack,str) or not HEX.fullmatch(ack):
        raise ValueError("invalid acknowledgment ID")
    db=library.db
    instant=now or _now()
    row=_delivery(db,subscription,event)
    header=_header(row)
    if digest!=header["event_digest"] or manifest_digest!=header["manifest_digest"]:
        raise Conflict("acknowledgment digest differs from immutable event")
    if row["state"]=="acked":
        if row["ack_id"]!=ack or row["ack_lease_id"]!=lease:
            raise Conflict("event already acknowledged with a different receipt")
        return {"event_id":event,"ack_id":ack,"acked_at":row["acked_at"],"status":"acked"}
    _require_lease(row,lease,instant)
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
    return "revoked" if states else "not_configured"
