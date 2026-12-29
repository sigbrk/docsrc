"""Private transient custody. No paths or payloads enter the library tree."""
from __future__ import annotations

from . import file_work

from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, replace
import json
import os
import shutil
from sqlite3 import Row
from typing import Callable
from uuid import uuid4

from .collections import require_collection_writable
from .bookmarks import BOOKMARK_ON_SAVE
from .commands import ActionConflict, Actor, Conflict, CoreError, IntegrityError, IntakeBlocked
from .filesystem import checked_dir, fsync_dir, verify, write_new
from .library import packet_fingerprint
from .models import DocumentPacket, fingerprint
from .prepared import encode_packets
from .retention import identity_digest, require_identity, require_active, require_no_deletion


def _now():
    return datetime.now(timezone.utc)


def _stamp(value):
    return value.astimezone(timezone.utc).isoformat()


def _root(library, *, create=False):
    root=library.installation.state/"transient"
    if create and not os.path.lexists(root):
        root.mkdir(mode=0o700)
        fsync_dir(root.parent)
    if os.path.lexists(root):
        checked_dir(root)
    return root


def _directory(library, version, *, create=False):
    from .delivery import HEX
    if not HEX.fullmatch(version):
        raise IntegrityError("invalid transient version identity")
    return _root(library,create=create)/version


def _packet(plan):
    if plan is None:
        raise Conflict("transient payload expired")
    return json.loads(plan)["packets"][0]


def manifest(row):
    packet=_packet(row["plan"])
    return sorted([{"role":"markdown","name":"document.md","media_type":"text/markdown",**packet["markdown"]},
                   *packet["assets"]],key=lambda a:(a["role"],a["name"]))


def read(library,row,entry):
    if row["state"]!="owned":
        raise Conflict("transient payload unavailable")
    directory=_directory(library,row["version_id"])
    checked_dir(directory)
    return verify(directory/entry["sha256"],entry["sha256"],entry["size"])


def verified_manifest(library,row,*,omitted=frozenset()):
    from .deletion import _stage_entries
    if row["state"]!="owned":
        raise Conflict("transient payload unavailable")
    directory=_directory(library,row["version_id"])
    checked_dir(directory)
    expected=_stage_entries(json.loads(row["plan"]))
    if set(os.listdir(directory))!=set(expected):
        raise IntegrityError("transient payload inventory differs from registered custody")
    for digest,size in expected.items():
        if digest not in omitted:
            file_work.check(directory/digest,digest,size)
    return manifest(row)


def find(db,collection,packet):
    return db.execute("""SELECT * FROM delivery_ext_transients
        WHERE collection=? AND identity_digest=? AND fingerprint=?""",
        (collection,identity_digest(packet.identity),packet_fingerprint(packet))).fetchone()


def reserved_source(db,collection,identity):
    return db.execute("""SELECT document_id FROM delivery_ext_transients
        WHERE collection=? AND identity_digest=? ORDER BY created_at LIMIT 1""",
        (collection,identity_digest(identity))).fetchone()


def recover(library,collection):
    from .io_steps import run_inline
    # Opportunistic recovery during a new intake must never wait for a
    # previous delivery's cleanup. The recurring task drains large payloads.
    run_inline(recover_steps(library, collection, defer_bulk=True))


def recover_steps(library, collection, *, defer_bulk=False):
    """Writing/cleanup intents own only a generated private state directory."""
    require_collection_writable(library.db,collection)
    for row in library.db.execute("""SELECT * FROM delivery_ext_transients
        WHERE collection=? AND state IN ('writing','cleanup')""",(collection,)).fetchall():
        directory=_directory(library,row["version_id"])
        if os.path.lexists(directory):
            checked_dir(directory)
            if row["state"]=="cleanup":
                from .deletion import _stage_entries
                expected=_stage_entries(json.loads(row["plan"]))
                if not set(os.listdir(directory))<=set(expected):
                    raise IntegrityError("unregistered transient payload files")
                batch = file_work.current.get()
                if batch is not None:
                    reads = [(directory/name,name,expected[name]) for name in os.listdir(directory)]
                    if defer_bulk and any(size >= file_work.BULK for _,_,size in reads):
                        continue
                    if (yield from file_work.prove(reads)):
                        require_collection_writable(library.db,collection)
                        if not library.db.execute("""SELECT 1 FROM delivery_ext_transients
                                WHERE version_id=? AND collection=? AND state='cleanup' AND plan=?""",
                                (row["version_id"],collection,row["plan"])).fetchone():
                            continue
                        checked_dir(directory)
                        if not set(os.listdir(directory))<=set(expected):
                            raise IntegrityError("transient inventory changed during cleanup")
                for name in os.listdir(directory):
                    file_work.check(directory/name,name,expected[name])
                for name in os.listdir(directory):
                    (directory/name).unlink()
                fsync_dir(directory)
                directory.rmdir()
            else:
                # Unpublished scratch may be incomplete; only remove the
                # intent's allocated directory, never an unrelated path.
                shutil.rmtree(directory)
            fsync_dir(directory.parent)
        with library.db:
            if row["state"]=="writing":
                library.db.execute("DELETE FROM delivery_ext_transients WHERE version_id=?",(row["version_id"],))
            else:
                library.db.execute("""UPDATE delivery_ext_transients SET state='purged',plan=NULL,byte_size=0
                    WHERE version_id=? AND state='cleanup'""",(row["version_id"],))
                if not library.db.execute("SELECT 1 FROM delivery_ext_archived WHERE event_id=?",(row["event_id"],)).fetchone():
                    from .delivery import purge_context
                    purge_context(library.db,collection,row["event_id"])


def admit(library, actor: Actor, collection: str, packet: DocumentPacket, assessment: dict,
          *, now=None, candidate_id=None, request_id: str | None=None, record_forward=None,
          transfer_request: str|None=None, allow_eviction: bool=True) -> dict:
    """Admission is invoked only by authorized automatic policy or owner review.

    Persist intent before creating files; publish immutable event and queue
    entries in the same transaction as marking verified custody owned. A
    direct Capture records its exact receipt through `record_forward` in
    that transaction.
    """
    return _admit_packets(library,actor,collection,((packet,assessment),),now=now,
        candidate_id=candidate_id,request_id=request_id,record_forward=record_forward,
        transfer_request=transfer_request,allow_eviction=allow_eviction)


@dataclass(frozen=True)
class _TransientCopy:
    packet: DocumentPacket
    assessment: dict
    fingerprint: str
    plan: str
    blobs: dict[str, bytes]
    size: int
    document_id: str
    version_id: str
    archived_version: str | None


@dataclass(frozen=True)
class _ReviewHandoff:
    row: Row
    complete: Callable[[list[dict]], dict]


def _plan_admission(library,collection,packet: DocumentPacket,assessment: dict) -> dict | _TransientCopy:
    db=library.db
    key=packet_fingerprint(packet)
    prior=find(db,collection,packet)
    if prior:
        return {"document_id":prior["document_id"],"version_id":prior["version_id"],
                "event_id":prior["event_id"],"status":prior["state"]}
    source=library._document(collection,packet.identity)
    if source:
        require_active(db,source["id"],collection)
        existing=db.execute("SELECT id FROM versions WHERE document_id=? AND fingerprint=?",(source["id"],key)).fetchone()
        if existing:
            return {"document_id":source["id"],"version_id":existing["id"],"status":"duplicate"}
    if BOOKMARK_ON_SAVE in packet.observation_assets:
        packet=replace(packet,observation_assets=tuple(asset for asset in packet.observation_assets if asset!=BOOKMARK_ON_SAVE))
    reserved=reserved_source(db,collection,packet.identity)
    document_id=source["id"] if source else reserved[0] if reserved else uuid4().hex
    packets,blobs=encode_packets((packet,))
    plan=json.dumps({"kind":"packets","packets":packets},sort_keys=True,separators=(",",":"))
    return _TransientCopy(packet,assessment,key,plan,blobs,
                          sum(map(len,blobs.values())),document_id,uuid4().hex,source["current_version_id"] if source else None)


def _publish_copy(library,actor,collection,copy: _TransientCopy,*,candidate_id,request_id):
    from . import delivery
    from .source_directory import delivery_source_profile

    db=library.db
    packet=copy.packet
    row=db.execute("SELECT * FROM delivery_ext_transients WHERE version_id=?",(copy.version_id,)).fetchone()
    stamp=row["created_at"]
    prior_version=db.execute("""SELECT version_id FROM delivery_ext_transients
        WHERE collection=? AND document_id=? AND state<>'writing' ORDER BY created_at DESC,version_id DESC LIMIT 1""",
        (collection,copy.document_id)).fetchone()
    entries=manifest(row)
    event=delivery._event(library,collection,copy.document_id,copy.version_id,
        prior_version[0] if prior_version else copy.archived_version,"accepted",fingerprint(entries),None,stamp)
    # Include the admitted document attribution, not private classifier context.
    assessment={**copy.assessment,"document":{"title":packet.metadata.title,"authors":list(packet.metadata.authors),
                "source_url":packet.metadata.source_url,"coverage":packet.coverage}}
    profile=delivery_source_profile(db,collection,actor.id,request_id,candidate_id=candidate_id,assessment=assessment)
    if profile:
        assessment["extensions"]={**assessment.get("extensions",{}),"source_profile/v1":profile}
    if thread := delivery.tweet_thread(packet):
        assessment["extensions"] = {**assessment.get("extensions", {}), "tweet_thread/v1": thread}
    delivery.store_assessment(db,collection,event["id"],assessment,manifest=entries,variant="transient")
    db.execute("UPDATE delivery_ext_transients SET state='owned',event_id=? WHERE version_id=?",(event["id"],copy.version_id))
    delivery.offer_matching(db,collection,event["id"],stamp,archived=False,wait=True)
    return {"document_id":copy.document_id,"version_id":copy.version_id,"event_id":event["id"],"status":"admitted"}


def _record_existing_forward(db,collection,result,assessment,stamp,record_forward):
    from . import delivery

    archived=result["status"]=="duplicate"
    if archived:
        event=db.execute("SELECT id FROM delivery_events WHERE collection=? AND version_id=? AND kind='accepted'",
                         (collection,result["version_id"])).fetchone()
        if event is None:
            raise IntegrityError("saved version has no delivery event")
        event_id=event[0]
    else:
        event_id=result["event_id"]
    context=delivery.context_for(db,collection,event_id)
    if delivery.normalize_context(assessment.get("_user_context"))!=(context or {}).get("text"):
        raise IntakeBlocked("This version already has a delivery event with different user context. Existing events keep their original context.")
    if archived:
        delivery.offer_matching(db,collection,event_id,stamp,archived=True,wait=True)
    record_forward(event_id)


def _admit_packets(library,actor,collection,items,*,now=None,candidate_id=None,request_id=None,
                   record_forward=None,transfer_request=None,handoff: _ReviewHandoff|None=None,allow_eviction=True):
    from . import delivery
    from .staging import Staging, StagingCapacityExceeded, FREE_RESERVE

    actor.require(collection,save=True)
    require_collection_writable(library.db,collection)
    for packet,_ in items:
        require_identity(library.db,collection,packet.identity)
    library.recover()
    require_no_deletion(library.db,collection)
    for packet,_ in items:
        require_identity(library.db,collection,packet.identity)
    recover(library,collection)
    db=library.db
    entries=[_plan_admission(library,collection,packet,assessment) for packet,assessment in items]
    copies=[entry for entry in entries if isinstance(entry,_TransientCopy)]
    staging=Staging(library)
    connector_stage=None
    if copies and transfer_request is not None:
        # Automatic forwarding can claim space only from its exact connector-owned packet.
        connector_stage=db.execute("""SELECT c.*,p.plan,p.byte_size FROM stage_candidates c
            JOIN stage_requests r ON (r.collection,r.candidate_id)=(c.collection,c.id)
            JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=(r.collection,r.actor,r.id)
            JOIN stage_payloads p ON (p.collection,p.candidate_id,p.id)=(c.collection,c.id,c.prepared_payload)
            WHERE c.collection=? AND c.id=? AND r.actor=? AND r.id=? AND d.outcome='delivery_pending'
            AND c.retrieval='ready' AND p.status='owned'""",(collection,candidate_id,actor.id,transfer_request)).fetchone()
        if (len(copies)!=1 or not actor.id.startswith("connector-") or connector_stage is None or
                not staging.connector_owned(connector_stage)
                or candidate_id in library.active_review_acquisitions
                or connector_stage["byte_size"]!=copies[0].size or json.loads(connector_stage["plan"])!=json.loads(copies[0].plan)):
            raise Conflict("forwarding requires the exact staged connector packet")
    bytes_released=connector_stage["byte_size"] if connector_stage is not None else 0
    if handoff is not None:
        # The owner explicitly closes this ready review. Credit only payloads
        # whose custody is released by the very same commit as the offers.
        if (handoff.row["collection"],handoff.row["id"])!=(collection,candidate_id):
            raise IntegrityError("staged forwarding handoff does not match this admission")
        bytes_released=db.execute("""SELECT coalesce(sum(byte_size),0) FROM stage_payloads
            WHERE collection=? AND candidate_id=? AND status='owned'""",(collection,candidate_id)).fetchone()[0]
    slot_released=int(connector_stage is not None or handoff is not None)
    victims=[]
    if copies:
        # Multi-document owner reviews share the same effective routing labels.
        delivery.require_waiting_capacity(db,collection,copies[0].assessment,candidate_id,documents=len(copies))
        size=sum(copy.size for copy in copies)
        direct_capture=record_forward is not None and candidate_id is None
        usage=None if direct_capture else staging._usage(collection)
        if usage is None:
            # Direct Capture owns its copy in delivery custody. It requires
            # physical space for the payload and a durable capture receipt.
            root=_root(library)
            free=shutil.disk_usage(root if root.exists() else root.parent).free
        else:
            free=usage["free_bytes"]
        prepared = sum(file_work.prepared_bytes(copy.blobs) for copy in copies)
        if free<size-prepared+FREE_RESERVE:
            raise StagingCapacityExceeded("Forwarding needs more free disk space on the installation volume.")
        if usage is not None:
            added=size-bytes_released
            count_needed=max(0,usage["items"]+len(copies)-slot_released-usage["max_items"])
            bytes_needed=max(0,usage["bytes"]+added-usage["max_bytes"],
                             usage["installation_bytes"]+added-usage["installation_max_bytes"])
            if count_needed or bytes_needed:
                # Separate connector copies can reclaim eligible Set aside items.
                if allow_eviction and not slot_released and actor.id.startswith("connector-") and usage["overflow_policy"]=="oldest-first":
                    victims=staging._eviction_plan(collection,candidate_id or "",count_needed,bytes_needed,allow_inbox=False)
                if not victims:
                    if count_needed:
                        raise StagingCapacityExceeded(f"Forwarding would exceed the shared staging limit ({usage['items']} of {usage['max_items']} items). "
                                                      "Review staged items or increase Private staging limits in Settings.")
                    if usage["bytes"]+added>usage["max_bytes"]:
                        raise StagingCapacityExceeded("Forwarding would exceed the collection's storage limit. "
                                                      "Review staged items or increase Private staging limits in Settings.")
                    raise StagingCapacityExceeded("Forwarding would exceed the installation's private storage limit. Review staged items and retained forwards across collections.")
        for copy in copies:
            directory=_directory(library,copy.version_id,create=True)
            if os.path.lexists(directory):
                raise IntegrityError("transient path already occupied")
            with db:
                db.execute("""INSERT INTO delivery_ext_transients
                    (collection,version_id,document_id,identity_digest,fingerprint,state,plan,byte_size,created_at,candidate_id)
                    VALUES (?,?,?,?,?,'writing',?,?,?,?)""",
                    (collection,copy.version_id,copy.document_id,identity_digest(copy.packet.identity),copy.fingerprint,
                     copy.plan,copy.size,_stamp(now or _now()),candidate_id))
            directory.mkdir(mode=0o700)
            fsync_dir(directory.parent)
            for digest,content in copy.blobs.items():
                write_new(directory/digest,content)
                verify(directory/digest,digest,len(content))
    with db:
        results=[]
        for entry,(_,assessment) in zip(entries,items,strict=True):
            if isinstance(entry,_TransientCopy):
                admitted=_publish_copy(library,actor,collection,entry,candidate_id=candidate_id,request_id=request_id)
                if record_forward is not None:
                    record_forward(admitted["event_id"])
            else:
                admitted=entry
                if record_forward is not None:
                    _record_existing_forward(db,collection,entry,assessment,_stamp(now or _now()),record_forward)
            results.append(admitted)
        if connector_stage is not None:
            from .admission_classifier import record_automatic_delivery
            record_automatic_delivery(db,actor,collection,transfer_request,[results[0]["version_id"]],candidate_id,False)
            staging._release_forwarded(connector_stage,actor,transfer_request)
            results[0]["transferred"]=True
        result=handoff.complete(results) if handoff is not None else results[0]
        if victims:
            staging._evict(collection,victims)
    if slot_released or victims:
        staging._cleanup()
    return result


def list_transients(library,actor,collection,*,limit=100,offset=0):
    from .delivery import _owner
    _owner(library,actor,collection)
    if not 1<=limit<=100 or not 0<=offset<=1000000:
        raise ValueError("invalid transient page")
    rows=library.db.execute("""SELECT version_id,document_id,event_id,state,byte_size,created_at,settled_at,candidate_id
        FROM delivery_ext_transients WHERE collection=? ORDER BY created_at DESC,version_id DESC LIMIT ? OFFSET ?""",
        (collection,limit+1,offset)).fetchall()
    return {"items":[dict(row) for row in rows[:limit]],"has_more":len(rows)>limit}


def retention(db,collection):
    row=db.execute("SELECT * FROM delivery_ext_retention WHERE collection=?",(collection,)).fetchone()
    return dict(row) if row else {"collection":collection,"revision":0,"grace_seconds":86400,"recovery_seconds":14*86400}


def configure(library,actor,collection,revision,grace_seconds,recovery_seconds):
    actor.require(collection,save=True)
    if not actor.can_review or not actor.can_manage_identity:
        raise CoreError("retention settings require owner access")
    require_collection_writable(library.db,collection)
    if (type(grace_seconds) is not int or not 0<=grace_seconds<=365*86400 or
        recovery_seconds is not None and (type(recovery_seconds) is not int or not 3600<=recovery_seconds<=365*86400)):
        raise ValueError("invalid retention duration")
    if retention(library.db,collection)["revision"]!=revision:
        raise Conflict("retention configuration changed")
    with library.db:
        library.db.execute("""INSERT INTO delivery_ext_retention VALUES (?,?,?,?)
            ON CONFLICT(collection) DO UPDATE SET revision=excluded.revision,
            grace_seconds=excluded.grace_seconds,recovery_seconds=excluded.recovery_seconds""",
            (collection,revision+1,grace_seconds,recovery_seconds))
    return retention(library.db,collection)


def maintain(library,collection,*,now=None):
    from .io_steps import run_inline
    return run_inline(maintain_steps(library, collection, now=now))


def maintain_steps(library,collection,*,now=None):
    """Only terminal deliveries can lose their transient payloads."""
    from .delivery import expire_due
    require_collection_writable(library.db,collection)
    if library.db.execute("SELECT 1 FROM deletion_operations WHERE collection=? AND status='pending'",(collection,)).fetchone():
        return
    yield from recover_steps(library,collection)
    db=library.db
    instant=now or _now()
    from .admission_classifier import prune_audit
    prune_audit(library,collection,instant)
    expire_due(db,collection,_stamp(instant))
    policy=retention(db,collection)
    cutoff=_stamp(instant-timedelta(seconds=policy["grace_seconds"]))
    with db:
        db.execute("""UPDATE delivery_ext_transients SET settled_at=?
            WHERE collection=? AND state='owned' AND settled_at IS NULL AND NOT EXISTS
            (SELECT 1 FROM consumer_deliveries d WHERE d.event_id=delivery_ext_transients.event_id
             AND d.state IN ('pending','leased'))
            AND NOT EXISTS (SELECT 1 FROM delivery_waiting w WHERE w.event_id=delivery_ext_transients.event_id)""",
            (_stamp(instant),collection))
        db.execute("""UPDATE delivery_ext_transients SET state='cleanup'
            WHERE collection=? AND state='owned' AND settled_at<=?
            AND NOT EXISTS (SELECT 1 FROM delivery_waiting w WHERE w.event_id=delivery_ext_transients.event_id)
            AND NOT EXISTS (SELECT 1 FROM stage_candidates c WHERE c.collection=delivery_ext_transients.collection
              AND c.id=delivery_ext_transients.candidate_id AND c.state IN ('inbox','filtered','promoting'))
            AND NOT EXISTS
            (SELECT 1 FROM consumer_deliveries d JOIN delivery_ext_offers o
             ON (o.subscription_id,o.event_id)=(d.subscription_id,d.event_id)
             WHERE d.event_id=delivery_ext_transients.event_id AND o.variant='transient'
             AND d.state IN ('pending','leased'))""",(collection,cutoff))
    yield from recover_steps(library,collection)
    if policy["recovery_seconds"] is not None:
        from .staging import Staging
        from .commands import ReviewCommand
        from .collections import local_collection_actor
        cutoff=_stamp(instant-timedelta(seconds=policy["recovery_seconds"]))
        with db:
            db.execute("DELETE FROM stage_rejected_examples WHERE collection=? AND rejected_at<=?",(collection,cutoff))
        # Only automatically classified candidates without user submissions
        # or any owner review action are subject to the recovery TTL.
        rows=db.execute("""SELECT c.id,c.revision FROM stage_candidates c
            WHERE c.collection=? AND c.state IN ('inbox','filtered') AND c.updated_at<=?
            AND c.retrieval IN ('unacquired','ready','failed')
            AND EXISTS (SELECT 1 FROM stage_requests r JOIN admission_decisions a
              ON (a.collection,a.actor,a.request_id)=(r.collection,r.actor,r.id)
              WHERE r.candidate_id=c.id AND r.collection=c.collection AND a.outcome IN ('filter','review')
              AND json_extract(a.policy,'$.admission')='automatic')
            AND NOT EXISTS (SELECT 1 FROM stage_requests r WHERE r.candidate_id=c.id
                AND r.actor NOT LIKE 'connector-%' AND r.actor NOT LIKE 'stage-classifier-%')
            AND NOT EXISTS (SELECT 1 FROM review_requests r WHERE r.candidate_id=c.id
                AND r.actor NOT LIKE 'connector-%' AND r.actor NOT LIKE 'stage-classifier-%')
            AND NOT EXISTS (SELECT 1 FROM delivery_ext_reviews r WHERE r.candidate_id=c.id)
            AND NOT EXISTS (SELECT 1 FROM delivery_waiting_staged w WHERE w.candidate_id=c.id)
            LIMIT 100""",(collection,cutoff)).fetchall()
        staging=Staging(library)
        owner=local_collection_actor(db,collection)
        actor=Actor("system-recovery-expiry",owner.collections,can_save=True,can_review=True)
        for row in rows:
            staging.review(actor,ReviewCommand("expiry-"+row["id"],row["id"],row["revision"],"discard"),collection)


def review(library,actor,collection,candidate_id,revision,request_id,*,disposition="delivery",labels=None,media=None,user_context=None):
    from .io_steps import run_inline
    return run_inline(review_steps(library,actor,collection,candidate_id,revision,request_id,
                                   disposition=disposition,labels=labels,media=media,user_context=user_context))


def review_steps(library,actor,collection,candidate_id,revision,request_id,*,disposition="delivery",labels=None,media=None,record_feedback=True,user_context=None):
    """Resolve review with explicit archive and delivery choices.

    Reuse the durable acquisition receipt for verified timeline posts.
    Hosted vision and other input acquisition require separate approval.
    """
    from .commands import ReviewCommand
    from .staging import Staging, StagingCapacityExceeded, _timeline_preview
    from .retention import require_request
    actor.require(collection,save=True)
    if not actor.can_review:
        raise CoreError("delivery approval requires owner review")
    require_collection_writable(library.db,collection)
    require_no_deletion(library.db,collection)
    ReviewCommand(request_id,candidate_id,revision,"promote")
    require_request(library.db,actor.id,collection,request_id)
    if disposition not in ("delivery","archive_only","save_and_forward"):
        raise ValueError("invalid independent review disposition")
    if media not in (None,"none","all") or media is not None and disposition=="delivery":
        raise ValueError("invalid review media choice")
    from .delivery import normalize_context
    user_context=normalize_context(user_context)
    if user_context and disposition=="archive_only":
        raise ValueError("User context requires Forward or Save & forward")
    labels=labels or {}
    allowed={"relevance":{"relevant","irrelevant","uncertain"},
             "archival_value":{"durable","ephemeral","uncertain"},
             "time_sensitivity":{"time_sensitive","not_time_sensitive","uncertain"},
             "horizon":{"hours","days","weeks","unknown"}}
    if not isinstance(labels,dict) or any(k not in allowed or v not in allowed[k] for k,v in labels.items()):
        raise ValueError("invalid manual classification override")
    db=library.db
    stage=Staging(library)
    yield from file_work.prepare_review(stage, collection, candidate_id)
    acquire=ReviewCommand("forward-acquire-"+fingerprint(request_id),candidate_id,revision,"acquire")
    prior=db.execute("SELECT 1 FROM review_requests WHERE actor=? AND collection=? AND id=?",
                     (actor.id,collection,acquire.request_id)).fetchone()
    previous=db.execute("""SELECT 1 FROM delivery_ext_reviews WHERE actor=? AND collection=? AND request_id=?""",
                        (actor.id,collection,request_id)).fetchone()
    if prior:
        yield from stage.review_steps(actor,acquire,collection,timeline_media=media,approved_thread=True)
        revision+=1
    elif not previous:
        row=stage._row(collection,candidate_id)
        if row["revision"]==revision and row["state"]=="inbox":
            directory,plan=stage._payload(row,"input_payload")
            timeline=(_timeline_preview(directory,plan["request"],detail=False)
                      if plan["kind"]=="request" and not plan["request"].get("vision_model") else None)
            # Closing an already-forwarded review must use the exact packet
            # that was delivered, including approvals from older builds.
            already_forwarded=disposition=="delivery" and db.execute("""SELECT 1 FROM delivery_ext_intakes
                WHERE collection=? AND candidate_id=? LIMIT 1""",(collection,candidate_id)).fetchone()
            upgrade_article=stage.needs_article(row)
            if upgrade_article and (already_forwarded or not (timeline and timeline.get("article",{}).get("available"))):
                raise ActionConflict("The prepared copy only contains the X Article teaser. Use Acquire X Article to retrieve the full text before saving or forwarding.")
            reacquire=(upgrade_article or not already_forwarded and stage.needs_reply_thread(row)
                       or media=="all" and stage.needs_tweet_media(row))
            if media is not None and not timeline:
                if row["retrieval"]!="ready" or any(
                        p.provenance.producer!="native-tweet-fetch" for p in stage._packets(row)):
                    raise CoreError("media choice requires a verified native tweet")
            if reacquire or (timeline and row["retrieval"] in ("unacquired","failed","uncertain")):
                yield from stage.review_steps(actor,acquire,collection,timeline_media=media,approved_thread=True)
                revision+=1
    if disposition=="delivery":
        row=stage._row(collection,candidate_id)
        if row["state"]=="promoted":
            for output in stage._summary(row).get("outputs",[]):
                yield from file_work.prepare_version(library, output["version_id"])
        yield from file_work.prepare_review(stage, collection, candidate_id, destination="delivery")
    require_no_deletion(library.db,collection)
    require_request(library.db,actor.id,collection,request_id)
    from .delivery import WaitingCapacity
    try:
        return (yield from _review_ready(library,actor,collection,candidate_id,revision,request_id,
                             disposition=disposition,labels=labels,media=media,record_feedback=record_feedback,user_context=user_context))
    except (WaitingCapacity,StagingCapacityExceeded):
        with db:
            db.execute("""DELETE FROM delivery_ext_reviews WHERE (collection,actor,request_id)=(?,?,?)
                AND disposition='delivery' AND completed_at IS NULL""", (collection,actor.id,request_id))
        raise


def _forward_result(db,collection,candidate_id,revision,items):
    events=[item["event_id"] for item in items if item.get("event_id")]
    subscriptions=db.execute("""SELECT COUNT(DISTINCT subscription_id) FROM consumer_deliveries
        WHERE collection=? AND event_id IN (SELECT value FROM json_each(?))""",
        (collection,json.dumps(events))).fetchone()[0]
    waiting=db.execute("""SELECT count(*) FROM delivery_waiting WHERE collection=?
        AND event_id IN (SELECT value FROM json_each(?))""", (collection,json.dumps(events))).fetchone()[0]
    return {"status":"delivery_approved","candidate_id":candidate_id,"revision":revision,
            "items":items,"matched_subscriptions":subscriptions,**({"waiting_for_consumer":waiting} if waiting else {})}


def _complete_forward_review(staging,actor,row,request_id,effective,items,*,record_feedback,already_approved=False):
    from .admission_classifier import record_manual_feedback
    from .commands import wire_document_fields

    db=staging.db
    collection,candidate_id,revision=row["collection"],row["id"],row["revision"]
    changed=db.execute("""UPDATE stage_candidates SET revision=revision+1
        WHERE collection=? AND id=? AND revision=? AND state='inbox' AND retrieval='ready'""",
        (collection,candidate_id,revision)).rowcount
    if changed!=1:
        raise ActionConflict("This item changed before forwarding approval. Refresh the item in Staging and review it before trying again.")
    result=_forward_result(db,collection,candidate_id,revision+1,items)
    result["resolved"]=True
    if already_approved:
        result["already_approved"]=True
    if record_feedback:
        record_manual_feedback(staging.library,actor,row,"dont_archive" if already_approved else "forward",
            versions=None if already_approved else [item["version_id"] for item in items])
    staging._release(row,"discarding")
    db.execute("""UPDATE delivery_ext_reviews SET completed_at=?,result=?,assessment=?
        WHERE collection=? AND actor=? AND request_id=?""",
        (_stamp(_now()),json.dumps(wire_document_fields(result),sort_keys=True),json.dumps(effective,sort_keys=True),
         collection,actor.id,request_id))
    return result


def _review_ready(library,actor,collection,candidate_id,revision,request_id,*,disposition,labels,media=None,record_feedback=True,user_context=None):
    """Explicit independent owner disposition of a frozen representation."""
    from dataclasses import asdict
    from .commands import ReviewCommand, read_document_fields, wire_document_fields
    from .staging import Staging
    from .admission_classifier import candidate_assessments,record_manual_feedback
    from .admission_policy import uncertain
    db=library.db
    require_collection_writable(db,collection)
    binding=fingerprint([candidate_id,revision,disposition,labels] + ([media] if media is not None else [])
                        + ([{"user_context":user_context}] if user_context else []))
    automatic_approval=db.execute("""SELECT 1 FROM delivery_ext_intakes WHERE collection=? AND candidate_id=?
        LIMIT 1""",(collection,candidate_id)).fetchone() is not None
    old=db.execute("""SELECT * FROM delivery_ext_reviews WHERE collection=? AND actor=? AND request_id=?""",
                   (collection,actor.id,request_id)).fetchone()
    if old:
        if old["binding"]!=binding:
            raise ActionConflict("This request was already used for a different review action or item revision. Refresh the item in Staging and choose the action again.")
        if old["completed_at"]:
            return read_document_fields(json.loads(old["result"]))
        effective=json.loads(old["assessment"])
        effective.pop("_user_context",None)
    else:
        staging=Staging(library)
        row=staging._row(collection,candidate_id)
        is_archived=row["state"]=="promoted" and disposition=="delivery"
        if row["revision"]!=revision:
            raise ActionConflict("This item changed after the review action was requested. Refresh the item in Staging and review it before trying again.")
        if not (is_archived or row["state"]=="inbox" and row["retrieval"]=="ready"):
            raise ActionConflict("This item is no longer ready to save or forward. Refresh Staging and check its review and acquisition status.")
        if user_context:
            if is_archived or automatic_approval or db.execute("""SELECT 1 FROM delivery_ext_reviews
                    WHERE collection=? AND candidate_id=? AND disposition='delivery' AND completed_at IS NOT NULL""",
                    (collection,candidate_id)).fetchone():
                raise Conflict("User context requires a new forwarding approval")
            packets=staging._packets(row)
            if len(packets)!=1:
                raise Conflict("User context requires a single document")
            packet=packets[0]
            from .tweet_reconciliation import choose_source, combine
            source=library._document(collection,packet.identity)
            prior=find(db,collection,packet)
            if disposition=="save_and_forward":
                source,match,_=choose_source(library,collection,packet,source)
                if source is not None and match is not None:
                    packet,_=combine(library,source,packet,match)
            if prior or source and db.execute(
                    "SELECT 1 FROM versions WHERE document_id=? AND fingerprint=?",
                    (source["id"],packet_fingerprint(packet))).fetchone():
                raise Conflict("Cannot attach user context to an already admitted version")
        if not is_archived and disposition=="delivery" and labels and (automatic_approval or db.execute("""
                SELECT 1 FROM delivery_ext_reviews WHERE collection=? AND candidate_id=?
                AND disposition='delivery' AND completed_at IS NOT NULL""",(collection,candidate_id)).fetchone()):
            raise Conflict("cannot change a previously forwarded classification")
        if is_archived:
            # A later delivery approval is independent of a completed archive-only
            # decision. It cannot revise an assessment already exposed to a consumer.
            from .delivery import assessment_for
            outputs=staging._summary(row).get("outputs",[])
            events=[db.execute("SELECT id FROM delivery_events WHERE collection=? AND version_id=? AND kind='accepted'",
                               (collection,output["version_id"])).fetchone() for output in outputs]
            if not events or any(event is None or db.execute("SELECT 1 FROM delivery_events WHERE accepted_event_id=? AND kind IN ('withdraw','delete')",(event[0],)).fetchone() for event in events):
                raise Conflict("archived candidate has no active accepted versions")
            if labels and any(db.execute("SELECT 1 FROM consumer_deliveries WHERE event_id=?",(event[0],)).fetchone() for event in events):
                raise Conflict("cannot change a previously offered classification")
            effective=assessment_for(db,collection,events[0][0]).get("effective",uncertain())
        else:
            assessments=candidate_assessments(db,collection,candidate_id)
            effective=assessments[0]["effective"] if assessments else uncertain()
        effective_labels=dict(labels)
        if record_feedback and not is_archived and not automatic_approval:
            effective_labels.setdefault("relevance","relevant")
            if disposition in ("archive_only","save_and_forward"):
                effective_labels.setdefault("archival_value","durable")
        for key,value in effective_labels.items():
            if key=="horizon":
                continue
            effective[key]={"label":value,"confidence":None,"owner_override":True}
        if "horizon" in labels:
            effective.setdefault("time_sensitivity",uncertain()["time_sensitivity"])
            if effective["time_sensitivity"]["label"]!="time_sensitive" and labels["horizon"]!="unknown":
                raise ValueError("known horizon requires time-sensitive label")
            effective["time_sensitivity"]["horizon"]=labels["horizon"]
        elif "time_sensitivity" in labels:
            effective["time_sensitivity"]["horizon"]="unknown"
        with db:
            db.execute("""INSERT INTO delivery_ext_reviews
                (collection,candidate_id,actor,request_id,binding,assessment,disposition,result)
                VALUES (?,?,?,?,?,?,?,?)""",(collection,candidate_id,actor.id,request_id,binding,
                json.dumps({**effective,**({"_user_context":user_context} if user_context and disposition=="save_and_forward" else {})},sort_keys=True),
                "archive_only" if disposition=="save_and_forward" else disposition,
                json.dumps({"save_and_forward":True}) if disposition=="save_and_forward" else None))
    staging=Staging(library)
    row=staging._row(collection,candidate_id)
    if disposition in ("archive_only","save_and_forward"):
        receipt=yield from staging.review_steps(actor,ReviewCommand("archive-only-"+fingerprint(request_id),
            candidate_id,revision,"promote"),collection,timeline_media=media,record_feedback=record_feedback)
        result=asdict(receipt)
        result["outputs"]=staging._summary(staging._row(collection,candidate_id)).get("outputs",[])
        if disposition=="save_and_forward":
            # The persisted combined intent authorizes offers during publication.
            # Also handle a deduplicated Save against an existing accepted version.
            from . import delivery
            stamp=_stamp(_now())
            items=[]
            with db:
                for output in result["outputs"]:
                    event=db.execute("SELECT id FROM delivery_events WHERE collection=? AND version_id=? AND kind='accepted'",
                                     (collection,output["version_id"])).fetchone()
                    if event is None:
                        raise Conflict("saved version has no delivery event")
                    if user_context:
                        context=delivery.context_for(db,collection,event[0])
                        if not context or context.get("text")!=user_context:
                            raise Conflict("Saved version cannot receive the requested user context")
                    db.execute("DELETE FROM admission_delivery_blocks WHERE collection=? AND version_id=?",
                               (collection,output["version_id"]))
                    delivery.offer_matching(db,collection,event[0],stamp,archived=True,wait=True)
                    items.append({**output,"event_id":event[0]})
                result.update(_forward_result(db,collection,candidate_id,receipt.revision,items),
                              status="saved_and_forwarded",save_and_forward=True)
    else:
        if row["revision"]!=revision:
            raise ActionConflict("This item changed before forwarding approval. Refresh the item in Staging and review it before trying again.")
        if row["state"]=="promoted":
            from . import delivery
            results=[]
            stamp=_stamp(_now())
            outputs=staging._summary(row).get("outputs",[])
            if not outputs:
                raise Conflict("archived candidate no longer has active versions")
            for output in outputs:
                library._verify_version(output["version_id"])
            with db:
                for output in outputs:
                    version=output["version_id"]
                    event=db.execute("SELECT * FROM delivery_events WHERE collection=? AND version_id=? AND kind='accepted'",
                                     (collection,version)).fetchone()
                    if not event or db.execute("SELECT 1 FROM delivery_events WHERE accepted_event_id=? AND kind IN ('withdraw','delete')",(event["id"],)).fetchone():
                        raise Conflict("archived version unavailable or revoked")
                    if labels and db.execute("SELECT 1 FROM consumer_deliveries WHERE event_id=?",(event["id"],)).fetchone():
                        raise Conflict("cannot change a previously offered classification")
                    if labels:
                        public=delivery._assessment_record(db,collection,event["id"])
                        public.update(effective=effective,owner_review=True,assessed_at=stamp)
                        db.execute("""INSERT INTO delivery_ext_assessments VALUES (?,?,?)
                            ON CONFLICT(event_id) DO UPDATE SET assessment=excluded.assessment""",
                            (collection,event["id"],json.dumps(public,sort_keys=True,separators=(",",":"))))
                    # Removing the original block is now an explicitly audited
                    # owner authorization, and these offers only use vault bytes.
                    db.execute("DELETE FROM admission_delivery_blocks WHERE collection=? AND version_id=?",(collection,version))
                    delivery.offer_matching(db,collection,event["id"],stamp,archived=True,wait=True)
                    results.append({"document_id":output["document_id"],"version_id":version,"event_id":event["id"],"status":"admitted"})
                result=_forward_result(db,collection,candidate_id,revision+1,results)
                db.execute("UPDATE stage_candidates SET revision=revision+1 WHERE collection=? AND id=? AND revision=?",
                           (collection,candidate_id,revision))
                if record_feedback:
                    record_manual_feedback(library,actor,row,"save_and_forward",versions=[item["version_id"] for item in results])
                db.execute("""UPDATE delivery_ext_reviews SET completed_at=?,result=?
                    WHERE collection=? AND actor=? AND request_id=?""",
                    (stamp,json.dumps(wire_document_fields(result),sort_keys=True),collection,actor.id,request_id))
            return result
        if row["state"]!="inbox" or row["retrieval"]!="ready":
            raise ActionConflict("This item is no longer ready for forwarding approval. Refresh Staging and check its review and acquisition status.")
        previous=db.execute("""SELECT result FROM delivery_ext_reviews WHERE collection=? AND candidate_id=?
            AND disposition='delivery' AND completed_at IS NOT NULL ORDER BY rowid DESC LIMIT 1""",
            (collection,candidate_id)).fetchone()
        if previous:
            if labels:
                raise Conflict("cannot change a previously forwarded classification")
            results=read_document_fields(json.loads(previous["result"]))["items"]
        elif automatic_approval:
            # The classifier already made a durable forwarding approval.
            # Closing its remaining archival review must never offer again
            # or reacquire transient custody, even if the payload expired.
            if labels:
                raise Conflict("cannot change a previously forwarded classification")
            results=[]
            for packet in staging._packets(row):
                prior=find(db,collection,packet)
                if prior:
                    results.append({**{k:prior[k] for k in ("document_id","version_id","event_id")},
                                    "status":prior["state"]})
                else:
                    # Automatic intake can also have found an already saved
                    # exact version. Report that duplicate without offering it.
                    source=library._document(collection,packet.identity)
                    existing=db.execute("SELECT id FROM versions WHERE document_id=? AND fingerprint=?",
                        (source["id"],packet_fingerprint(packet))).fetchone() if source else None
                    if existing:
                        results.append({"document_id":source["id"],"version_id":existing["id"],"status":"duplicate"})
        else:
            items=[]
            for packet in staging._packets(row):
                assessment={"effective":effective,"published_at":packet.metadata.published_at,
                            "observed_at":packet.provenance.observed_at.isoformat(),"assessed_at":_stamp(_now()),
                            "owner_review":True}
                if user_context:
                    assessment["_user_context"]=user_context
                items.append((packet,assessment))

            def complete(results):
                if user_context:
                    from .delivery import context_for
                    context=context_for(db,collection,results[0].get("event_id"))
                    if not context or context.get("text")!=user_context:
                        raise Conflict("Admitted version cannot receive the requested user context")
                return _complete_forward_review(staging,actor,row,request_id,effective,results,
                                                record_feedback=record_feedback)

            return _admit_packets(library,actor,collection,items,candidate_id=candidate_id,
                                  handoff=_ReviewHandoff(row,complete))
        with db:
            result=_complete_forward_review(staging,actor,row,request_id,effective,results,
                                            record_feedback=record_feedback,already_approved=True)
        staging._cleanup()
        return result
    with db:
        if record_feedback and disposition=="save_and_forward":
            record_manual_feedback(library,actor,row,"save_and_forward",versions=[item["version_id"] for item in result["items"]])
        db.execute("""UPDATE delivery_ext_reviews SET completed_at=?,result=?,assessment=?
            WHERE collection=? AND actor=? AND request_id=?""",
            (_stamp(_now()),json.dumps(wire_document_fields(result),sort_keys=True),json.dumps(effective,sort_keys=True),collection,actor.id,request_id))
    return result


def promote_steps(library,actor,collection,version,request_id):
    from .prepared import decode_packet
    actor.require(collection,save=True)
    if not actor.can_review:
        raise CoreError("transient archival requires owner review")
    row=library.db.execute("SELECT plan FROM delivery_ext_transients WHERE collection=? AND version_id=? AND state='owned'",
                           (collection,version)).fetchone()
    if row and file_work.current.get() is not None:
        directory = _directory(library, version)
        yield from file_work.prepare(library, reads=file_work.payload_files(directory,json.loads(row["plan"])), roles=())
        yield from file_work.prepare_save(library, collection, decode_packet(directory, _packet(row["plan"])))
    return promote(library,actor,collection,version,request_id)


def promote(library,actor,collection,version,request_id):
    """Explicitly archive a retained transient representation in the normal Save lifecycle."""
    from .prepared import decode_packet
    from .commands import IntakeRequest
    from .models import AdmissionPolicy
    actor.require(collection,save=True)
    if not actor.can_review:
        raise CoreError("transient archival requires owner review")
    require_collection_writable(library.db,collection)
    row=library.db.execute("SELECT * FROM delivery_ext_transients WHERE collection=? AND version_id=?",
                           (collection,version)).fetchone()
    if row is None or row["state"]!="owned":
        raise Conflict("transient payload is no longer retained")
    if library.db.execute("SELECT 1 FROM delivery_events WHERE accepted_event_id=? AND kind IN ('withdraw','delete')",(row["event_id"],)).fetchone():
        raise Conflict("transient version has been revoked")
    packet=decode_packet(_directory(library,version),_packet(row["plan"]))
    return library.save(actor,IntakeRequest(request_id,collection,AdmissionPolicy.AUTO_SAVE,packet))


def revoke(library,actor,collection,version):
    """Explicit owner withdrawal of a transient version; expiry is not revocation."""
    from .delivery import register_revocation
    actor.require(collection,save=True)
    if not actor.can_review or not actor.can_delete:
        raise CoreError("transient revocation requires owner authority")
    require_collection_writable(library.db,collection)
    row=library.db.execute("SELECT * FROM delivery_ext_transients WHERE collection=? AND version_id=?",
                           (collection,version)).fetchone()
    if row is None or row["event_id"] is None:
        raise Conflict("unknown transient version")
    if library.db.execute("SELECT 1 FROM versions WHERE id=?",(version,)).fetchone():
        raise Conflict("archived version must be withdrawn using its existing source lifecycle")
    with library.db:
        if not library.db.in_transaction:
            library.db.execute("BEGIN IMMEDIATE")
        register_revocation(library,collection,row["document_id"],version,"withdraw")
    return {"version_id":version,"status":"withdrawn"}
