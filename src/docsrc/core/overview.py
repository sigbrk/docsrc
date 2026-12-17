"""Read-only operational activity from the existing collection registries.

History is a projection of retained receipts; it does not promise a complete
historical event log after a connector is deleted or evidence is purged.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from docsrc.connectors.scheduler import Scheduler
from . import admission_classifier, delivery
from .commands import Actor
from .library import Library


def activity(library: Library,actor: Actor,collection: str,*,days: int=1,
             now: datetime|None=None) -> dict:
    """Bounded rolling activity and current subsystem status, without writes."""
    actor.require(collection,save=True)
    if not actor.can_manage_identity or not actor.can_review:
        raise ValueError("overview requires owner access")
    if type(days) is not int or days not in {1,7,30}:
        raise ValueError("overview period must be 1, 7 or 30 days")
    instant=now or datetime.now(timezone.utc)
    # Include the current second; all charts share the same exact rolling window.
    end=int(instant.timestamp())+1
    start=end-days*86400
    step=3600 if days==1 else 86400
    size=(end-start)//step
    db=library.db
    connectors=Scheduler(library,clock=lambda:instant).overview(actor,collection,start=start,end=end,step=step)
    intake=[Counter() for _ in range(size)]
    for connector in connectors:
        buckets=connector.pop("activity")
        totals=Counter()
        for bucket in buckets:
            totals.update(bucket)
        connector["totals"]=dict(totals)
        for total,bucket in zip(intake,buckets,strict=True):
            total.update(bucket)

    # Subscription receipts are separate from authorization for delivery.
    # Keep ACKs of accepted content and revocation notices; both confirm receipt.
    acked=[0]*size
    by_consumer=Counter()
    for row in db.execute("""SELECT subscription_id,(unixepoch(acked_at)-?)/? AS bucket,count(*) AS n
        FROM consumer_deliveries WHERE collection=? AND state='acked'
        AND unixepoch(acked_at)>=? AND unixepoch(acked_at)<? GROUP BY subscription_id,bucket""",
        (start,step,collection,start,end)):
        acked[row["bucket"]]+=row["n"]
        by_consumer[row["subscription_id"]]+=row["n"]

    # A pending receipt deferred by retry/expiry or an outstanding live lease
    # is not past due. An expired lease becomes eligible again at lease expiry.
    queue={row["subscription_id"]:dict(row) for row in db.execute("""
        SELECT d.subscription_id,max(d.acked_at) AS last_ack_at,
            min(CASE WHEN (o.expired_at IS NULL AND (o.deadline IS NULL OR unixepoch(o.deadline)>=?))
                THEN CASE WHEN d.state='pending' AND unixepoch(d.due_at)<?
                    THEN d.due_at WHEN d.state='leased' AND unixepoch(d.lease_until)<?
                    THEN d.lease_until END END) AS oldest_due_at
        FROM consumer_deliveries d LEFT JOIN delivery_ext_offers o
          ON (o.subscription_id,o.event_id)=(d.subscription_id,d.event_id)
        WHERE d.collection=? GROUP BY d.subscription_id""",(end,end,end,collection))}
    consumers=[]
    for item in delivery.list_subscriptions(library,actor,collection):
        detail=queue.get(item["id"],{})
        consumers.append({"name":item["name"],"state":item["state"],"counts":item["counts"],
                          "acknowledged":by_consumer[item["id"]],
                          "last_ack_at":detail.get("last_ack_at"),
                          "oldest_due_at":detail.get("oldest_due_at")})

    # Successful whole-document classification batches, excluding section-only
    # work and reindex proposals (which do not replace active indexing).
    indexed=[0]*size
    for row in db.execute("""SELECT (unixepoch(j.finished_at)-?)/? AS bucket,count(*) AS n
        FROM semantic_jobs j JOIN semantic_job_items i ON (i.collection,i.job_id)=(j.collection,j.id)
        WHERE j.collection=? AND j.kind='classify' AND j.state='succeeded'
        AND unixepoch(j.finished_at)>=? AND unixepoch(j.finished_at)<?
        AND NOT EXISTS (SELECT 1 FROM semantic_sections p WHERE (p.collection,p.job_id)=(j.collection,j.id)
            AND p.mode='section')
        AND NOT EXISTS (SELECT 1 FROM semantic_reindex_results p
            WHERE (p.collection,p.job_id,p.document_id)=(i.collection,i.job_id,i.document_id))
        GROUP BY bucket""",(start,step,collection,start,end)):
        indexed[row["bucket"]]=row["n"]
    last_indexed_batch=db.execute("""SELECT max(finished_at) FROM semantic_jobs
        WHERE collection=? AND kind='classify' AND state='succeeded'""",(collection,)).fetchone()[0]

    keys=("discovered","classified","accepted","saved_only","saved_and_forwarded","forwarded_only",
          "discarded","set_aside","evicted","pending_review","not_admitted","unaccepted")
    buckets=[{"start":datetime.fromtimestamp(start+i*step,timezone.utc).isoformat(),
              **{key:bucket[key] for key in keys},"acknowledged":acked[i],"indexed":indexed[i]}
             for i,bucket in enumerate(intake)]
    classifier=admission_classifier.status(library,actor,collection)
    return {"as_of":instant.isoformat(),"days":days,"bucket_seconds":step,"buckets":buckets,
            "connectors":connectors,"consumers":consumers,"last_indexed_batch":last_indexed_batch,
            "classifier":{"enabled":classifier["config"]["enabled"],
                          "daily_requests":classifier["config"]["daily_requests"],
                          "daily_tokens":classifier["config"]["daily_tokens"],
                          "usage":classifier["usage"],"last_run":classifier["last_run"]}}
