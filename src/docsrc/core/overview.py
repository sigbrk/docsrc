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


_ACTIVITY_DAYS=(1,7,30)
_INTAKE_KEYS=("discovered","classified","accepted","saved_only","saved_and_forwarded","forwarded_only",
              "discarded","set_aside","evicted","pending_review","not_admitted","unaccepted")


def _window(end: int,days: int) -> tuple[int,int]:
    return end-days*86400,3600 if days==1 else 86400


def _intake_periods(library: Library,actor: Actor,collection: str,days: tuple[int|str,...],instant: datetime) -> dict:
    actor.require(collection,save=True)
    if not actor.can_manage_identity or not actor.can_review:
        raise ValueError("overview requires owner access")
    if any(day!="lifetime" and (type(day) is not int or day not in _ACTIVITY_DAYS) for day in days):
        raise ValueError("overview period must be 1, 7, 30 days or lifetime")
    # The 7-day buckets are the trailing 7 of the 30-day period at the same cutoff.
    end=int(instant.timestamp())+1
    windows=tuple(_window(end,day) for day in days if day!="lifetime" and not (day==7 and 30 in days))
    connectors=Scheduler(library,clock=lambda:instant).overview_periods(
        actor,collection,end=end,windows=windows,lifetime="lifetime" in days)
    return {day:_connector_pulse(connectors,instant,end,day,month=30 in days) for day in days}


def _connector_pulse(records: list[dict],instant: datetime,end: int,days: int|str,*,month: bool) -> dict:
    lifetime=days=="lifetime"
    start,step=(end,86400) if lifetime else _window(end,days)
    intake=[Counter() for _ in range((end-start)//step)]
    connectors=[]
    lifetime_counts={key:Counter() for key in ("intake_totals","intake_progress","acceptance")}
    for record in records:
        connector={k:v for k,v in record.items() if k not in {"activity","lifetime"}}
        connectors.append(connector)
        if lifetime:
            counts=record["lifetime"]
            for key,values in lifetime_counts.items():
                values.update({k:v for k,v in counts[key].items() if type(v) is int})
            connector["totals"]={key:counts["acceptance"][key] for key in ("discovered","accepted","unattributed")}
            continue
        buckets=record["activity"][_window(end,30)][-7:] if days==7 and month else record["activity"][start,step]
        totals=Counter()
        for total,bucket in zip(intake,buckets,strict=True):
            totals.update(bucket)
            total.update(bucket)
        connector["totals"]=dict(totals)
    buckets=[{"start":datetime.fromtimestamp(start+i*step,timezone.utc).isoformat(),
              **{key:bucket[key] for key in _INTAKE_KEYS}} for i,bucket in enumerate(intake)]
    result={"as_of":instant.isoformat(),"days":days,"bucket_seconds":step if not lifetime else None,
            "buckets":buckets,"connectors":connectors}
    if lifetime:
        result["lifetime"]={
            "intake_totals":dict(lifetime_counts["intake_totals"]),
            "intake_progress":{key:lifetime_counts["intake_progress"][key] for key in
                               ("discovered","settled","pending","waiting_captions")},
            "acceptance":{key:lifetime_counts["acceptance"][key] for key in
                          ("accepted","discovered","unattributed","saved_only","saved_and_forwarded",
                           "forwarded_only","discarded","pending_review","set_aside","evicted")}}
    return result


def connector_activity(library: Library,actor: Actor,collection: str,*,days: int|str=1,
                       now: datetime|None=None) -> dict:
    """The collection-only intake projection; no delivery or semantic queries."""
    return _intake_periods(library,actor,collection,(days,),now or datetime.now(timezone.utc))[days]


def connector_activity_periods(library: Library,actor: Actor,collection: str,*,now: datetime|None=None) -> dict:
    return _intake_periods(library,actor,collection,(*_ACTIVITY_DAYS,"lifetime"),now or datetime.now(timezone.utc))


def indexing_activity(library: Library,actor: Actor,collection: str,*,days: int=1,
                      now: datetime|None=None) -> dict:
    """Bounded retained whole-document indexing activity shared by both pages."""
    return _indexing_periods(library,actor,collection,(days,),now or datetime.now(timezone.utc))[days]


def indexing_activity_periods(library: Library,actor: Actor,collection: str,*,now: datetime|None=None) -> dict:
    return _indexing_periods(library,actor,collection,_ACTIVITY_DAYS,now or datetime.now(timezone.utc))


def _indexing_periods(library: Library,actor: Actor,collection: str,days: tuple[int,...],instant: datetime) -> dict:
    actor.require(collection,save=True)
    if not actor.can_manage_identity or not actor.can_review:
        raise ValueError("indexing activity requires owner access")
    if any(type(day) is not int or day not in _ACTIVITY_DAYS for day in days):
        raise ValueError("indexing activity period must be 1, 7 or 30 days")
    end=int(instant.timestamp())+1
    db=library.db
    last_batch=db.execute("""SELECT max(finished_at) FROM semantic_jobs
        WHERE collection=? AND kind='classify' AND state='succeeded'""",(collection,)).fetchone()[0]
    periods={}
    for day in days:
        if day==7 and 30 in days:
            continue
        start,step=_window(end,day)
        periods[day]={"as_of":instant.isoformat(),"days":day,"bucket_seconds":step,
                      "buckets":_index_buckets(db,collection,start,end,step),"last_indexed_batch":last_batch}
    if 7 in days and 30 in days:
        periods[7]={**periods[30],"days":7,"buckets":[dict(b) for b in periods[30]["buckets"][-7:]]}
    return periods


def _index_buckets(db,collection: str,start: int,end: int,step: int) -> list[dict]:
    # Successful whole-document classification batches, excluding section-only
    # work and reindex proposals (which do not replace active indexing).
    indexed=[0]*((end-start)//step)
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
    return [{"start":datetime.fromtimestamp(start+i*step,timezone.utc).isoformat(),"indexed":n}
            for i,n in enumerate(indexed)]


def activity(library: Library,actor: Actor,collection: str,*,days: int=1,
             lifetime_intake: bool=False,
             now: datetime|None=None) -> dict:
    """Overview status with optional lifetime intake and rolling subsystem charts."""
    instant=now or datetime.now(timezone.utc)
    if type(days) is not int or days not in _ACTIVITY_DAYS:
        raise ValueError("overview period must be 1, 7 or 30 days")
    indexing=_indexing_periods(library,actor,collection,(days,),instant)
    if lifetime_intake:
        lifetime=connector_activity(library,actor,collection,days="lifetime",now=instant)
        intake={days:{**indexing[days],"connectors":lifetime["connectors"],"lifetime":lifetime["lifetime"]}}
    else:
        intake=_intake_periods(library,actor,collection,(days,),instant)
    return _complete_overview(library,actor,collection,intake,indexing,instant)[days]


def activity_periods(library: Library,actor: Actor,collection: str,*,now: datetime|None=None) -> dict:
    instant=now or datetime.now(timezone.utc)
    intake=connector_activity_periods(library,actor,collection,now=instant)
    lifetime=intake.pop("lifetime")
    indexing=indexing_activity_periods(library,actor,collection,now=instant)
    return {"periods":_complete_overview(library,actor,collection,intake,indexing,instant),
            "lifetime_intake":lifetime}


def _complete_overview(library: Library,actor: Actor,collection: str,intake: dict,indexing: dict,instant: datetime) -> dict:
    end=int(instant.timestamp())+1
    db=library.db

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
        consumers.append({"id":item["id"],"name":item["name"],"state":item["state"],"counts":item["counts"],
                          "last_ack_at":detail.get("last_ack_at"),
                          "oldest_due_at":detail.get("oldest_due_at")})

    classifier=admission_classifier.status(library,actor,collection)
    classifier_view={"enabled":classifier["config"]["enabled"],"daily_requests":classifier["config"]["daily_requests"],
                     "daily_tokens":classifier["config"]["daily_tokens"],"usage":classifier["usage"],
                     "last_run":classifier["last_run"]}
    for day,pulse in intake.items():
        start,step=_window(end,day)
        acked,by_consumer=_ack_activity(db,collection,start,end,step)
        index=indexing[day]
        for bucket,ack_count,index_bucket in zip(pulse["buckets"],acked,index["buckets"],strict=True):
            bucket.update(acknowledged=ack_count,indexed=index_bucket["indexed"])
        pulse.update(consumers=[{**{k:v for k,v in c.items() if k!="id"},"acknowledged":by_consumer[c["id"]]}
                                 for c in consumers],last_indexed_batch=index["last_indexed_batch"],
                     classifier=classifier_view)
    return intake


def _ack_activity(db,collection: str,start: int,end: int,step: int) -> tuple[list[int],Counter]:
    # Keep ACKs of accepted content and revocation notices; both confirm receipt.
    acked=[0]*((end-start)//step)
    by_consumer=Counter()
    for row in db.execute("""SELECT subscription_id,(unixepoch(acked_at)-?)/? AS bucket,count(*) AS n
        FROM consumer_deliveries WHERE collection=? AND state='acked'
        AND unixepoch(acked_at)>=? AND unixepoch(acked_at)<? GROUP BY subscription_id,bucket""",
        (start,step,collection,start,end)):
        acked[row["bucket"]]+=row["n"]
        by_consumer[row["subscription_id"]]+=row["n"]
    return acked,by_consumer
