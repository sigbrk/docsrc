"""Explicit owner corrections to retained automatic admission actions.

Resolve exact receipts, never a fuzzy author/title match or an expired excerpt.
Original model judgments remain immutable; correction feedback expires with
the audit snapshot and is private to its collection.
"""
from __future__ import annotations

from datetime import datetime,timedelta,timezone
import json

from .collections import require_collection_writable
from .commands import ActionConflict,Actor,CoreError,ReviewCommand
from .models import fingerprint


def _stage(db,collection,principal,request):
    row=db.execute("""SELECT c.id,c.state,c.revision,c.retrieval FROM stage_requests r
        JOIN stage_candidates c ON (c.collection,c.id)=(r.collection,r.candidate_id)
        WHERE r.collection=? AND r.actor=? AND r.id=?""",(collection,principal,request)).fetchone()
    return dict(row) if row else None


def _saved(db,collection,principal,request):
    rows=db.execute("""SELECT DISTINCT s.id AS document_id,v.id AS version_id,s.visibility,s.current_version_id
        FROM requests r JOIN versions v ON v.id=r.version_id JOIN documents s ON s.id=v.document_id
        LEFT JOIN acquisition_requests a ON (a.collection,a.actor,a.id)=(r.collection,r.actor,r.id)
        WHERE r.collection=? AND r.actor=? AND (r.id=? OR a.parent_id=? OR EXISTS (
            SELECT 1 FROM stage_requests sr JOIN stage_candidates c
            ON (c.collection,c.id)=(sr.collection,sr.candidate_id)
            WHERE sr.collection=r.collection AND sr.actor=r.actor AND sr.id=?
            AND c.promotion_actor=r.actor AND c.promotion_id=a.parent_id AND sr.actor LIKE 'stage-classifier-%'))
        AND s.collection=r.collection AND r.status='saved'""",
        (collection,principal,request,request,request)).fetchall()
    if len(rows)!=1:return None
    row=dict(rows[0])
    if row["visibility"]!="active" or row["version_id"]!=row["current_version_id"]:
        return None
    # Withdrawal affects the entire source. Do not withdraw a later or
    # independently retained historical revision as a side effect.
    if db.execute("SELECT count(*) FROM versions WHERE document_id=?",(row["document_id"],)).fetchone()[0]!=1:
        return None
    return row


def _forwarded(db,collection,principal,request,evidence):
    versions=evidence.get("delivery_versions",[])
    if not versions:
        # Earlier audit snapshots can only be joined exactly when custody
        # intentionally kept the same staging candidate for archival review.
        versions=[r[0] for r in db.execute("""SELECT t.version_id FROM delivery_ext_intakes i
            JOIN delivery_ext_transients t ON (t.collection,t.candidate_id)=(i.collection,i.candidate_id)
            WHERE i.collection=? AND i.actor=? AND i.request_id=? AND i.keep_review=1""",
            (collection,principal,request))]
    if len(versions)!=1:return None
    row=db.execute("""SELECT t.version_id,t.document_id,t.event_id,t.state,
        EXISTS (SELECT 1 FROM delivery_events e WHERE e.accepted_event_id=t.event_id AND e.kind IN ('withdraw','delete')) AS revoked,
        EXISTS (SELECT 1 FROM versions v WHERE v.id=t.version_id) AS archived
        FROM delivery_ext_transients t WHERE t.collection=? AND t.version_id=?""",
        (collection,versions[0])).fetchone()
    return dict(row) if row and row["event_id"] and not row["archived"] and not row["revoked"] else None


def _targets(db,collection,item):
    if item.get("correction"):return {}
    from .delivery import pending_offers, waiting_for_version
    principal,request=item["actor"],item["request_id"]
    target={}
    if item["action"]=="filtered":
        stage=_stage(db,collection,principal,request)
        if stage and stage["state"] in {"inbox","filtered"} and stage["retrieval"] in {"ready","unacquired","failed","uncertain"}:
            for action in ("save","forward","save_and_forward"):target[action]=stage
    elif item["action"]=="saved":
        saved=_saved(db,collection,principal,request)
        if saved:
            target["withdraw_irrelevant"]={**saved,"pending":pending_offers(db,collection,saved["version_id"])}
            target["withdraw_ephemeral"]=saved
    elif item["action"] in {"forwarded","forwarded_review"}:
        forwarded=_forwarded(db,collection,principal,request,item)
        if forwarded:
            stage=_stage(db,collection,principal,request) if item["action"]=="forwarded_review" else None
            if stage and stage["state"] not in {"inbox","filtered"}:stage=None
            pending=pending_offers(db,collection,forwarded["version_id"])
            waiting=waiting_for_version(db,collection,forwarded["version_id"])
            if pending or stage or waiting:
                target["retract_irrelevant"]={**forwarded,"stage":stage,"pending":pending,"waiting":waiting}
            else:
                target["feedback_irrelevant"]={}
            if forwarded["state"]=="owned" and not stage:
                target["archive_transient"]=forwarded
            elif stage and stage["retrieval"]=="ready":
                target["save"]=stage
    if not target:
        # A bounded audit excerpt is never substituted for the full source.
        target["feedback_relevant" if item["action"]=="filtered" else "feedback_irrelevant"]={}
        if item["action"]=="saved":target["feedback_ephemeral"]={}
    return target


def _binding(collection,item,action,target):
    return fingerprint({"collection":collection,"actor":item["actor"],"request":item["request_id"],
                        "acted_at":item["acted_at"],"action":action,"target":target})


def options(db,collection,item):
    return [{"action":action,"binding":_binding(collection,item,action,target),
             **({"pending":target["pending"]} if "pending" in target else {}),
             **({"discard_review":bool(target["stage"])} if "stage" in target else {})}
            for action,target in _targets(db,collection,item).items()]


def correct_steps(library,actor: Actor,collection: str,principal: str,request: str,action: str,binding: str):
    from .admission_classifier import settings,_stamp
    from . import transient,delivery
    from .staging import Staging
    from .deletion import withdraw
    actor.require(collection,save=True)
    if not actor.can_review or not actor.can_manage_identity:
        raise CoreError("classifier correction requires owner access")
    require_collection_writable(library.db,collection)
    db=library.db
    now=datetime.now(timezone.utc)
    days=settings(db,collection)[1].audit_retention_days
    row=db.execute("""SELECT * FROM admission_audit WHERE collection=? AND actor=? AND request_id=?
        AND acted_at>?""",(collection,principal,request,_stamp(now-timedelta(days=days)))).fetchone()
    if row is None:raise ActionConflict("This classifier audit entry expired or is no longer available. Refresh Classifier audit.")
    evidence=json.loads(row["evidence"])
    item={**dict(row),**evidence}
    if evidence.get("correction"):
        previous=evidence["correction"]
        if previous["action"]==action and previous.get("binding")==binding:return previous
        raise ActionConflict("This entry already has a different correction. Refresh Classifier audit to see the recorded decision.")
    target=_targets(db,collection,item).get(action)
    if target is None or _binding(collection,item,action,target)!=binding:
        raise ActionConflict("The correction target changed. Refresh Classifier audit and choose an available correction.")
    key="audit-"+fingerprint({"collection":collection,"actor":principal,"request":request,"action":action})
    stage=Staging(library)
    labels={"relevance":"relevant"}
    if action in {"save","save_and_forward","archive_transient"}:labels["archival_value"]="durable"
    if action in {"withdraw_irrelevant","retract_irrelevant","feedback_irrelevant"}:
        labels={"relevance":"irrelevant"}
    if action in {"withdraw_ephemeral","feedback_ephemeral"}:labels={"archival_value":"ephemeral"}
    if action in {"withdraw_irrelevant","withdraw_ephemeral"}:
        withdraw(library,actor,target["document_id"],target["version_id"],collection,
                 delivery_policy="cancel_pending" if action=="withdraw_irrelevant" else "preserve")
    elif action=="retract_irrelevant":
        if not actor.can_delete:raise CoreError("delivery cancellation requires owner authority")
        with db:
            if not db.in_transaction:db.execute("BEGIN IMMEDIATE")
            delivery.cancel_pending_offers(db,collection,target["version_id"])
        if target["stage"]:
            candidate=target["stage"]
            yield from stage.review_steps(actor,ReviewCommand(key+"-discard",candidate["id"],candidate["revision"],"discard"),collection,record_feedback=False)
    elif action=="archive_transient":
        yield from transient.promote_steps(library,actor,collection,target["version_id"],key)
    elif action in {"save","forward","save_and_forward"}:
        candidate,revision=target["id"],target["revision"]
        if target["state"]=="filtered":
            restored=yield from stage.review_steps(actor,ReviewCommand(key+"-restore",candidate,revision,"restore"),collection)
            revision=restored.revision
        # Explicit approval may acquire missing non-tweet evidence, never
        # hosted vision. Verified tweets use the existing native review path.
        current=stage._row(collection,candidate)
        if current["retrieval"]!="ready":
            detail=stage.show(actor,candidate,collection)
            if not detail.get("tweet_preview"):
                acquired=yield from stage.review_steps(actor,ReviewCommand(key+"-acquire",candidate,revision,"acquire"),collection)
                revision=acquired.revision
        result=yield from transient.review_steps(library,actor,collection,candidate,revision,key,
            disposition={"save":"archive_only","forward":"delivery","save_and_forward":"save_and_forward"}[action],
            labels=labels,record_feedback=False)
        if result.get("status") not in {"promoted","delivery_approved","saved_and_forwarded"}:
            raise ActionConflict("The correction started, but its outcome could not be confirmed. Check the item in Staging before retrying.")
    # Feedback is recorded only after a successful lifecycle operation, or
    # an explicitly labeled feedback-only action when custody is unavailable.
    require_collection_writable(db,collection)
    correction={"action":action,"labels":labels,"corrected_at":_stamp(datetime.now(timezone.utc)),"binding":binding,
                **({"cancelled_pending":target["pending"]} if "pending" in target else {}),
                **({"discarded_review":bool(target["stage"])} if "stage" in target else {})}
    evidence["correction"]=correction
    with db:
        changed=db.execute("""UPDATE admission_audit SET evidence=? WHERE collection=? AND actor=? AND request_id=?
            AND json_extract(evidence,'$.correction') IS NULL""",
            (json.dumps(evidence,ensure_ascii=True,sort_keys=True,separators=(",",":")),collection,principal,request)).rowcount
        if changed!=1:
            raise ActionConflict("The action ran, but the audit entry changed before the correction could be recorded. Refresh Classifier audit and check the item's current outcome.")
    return correction
