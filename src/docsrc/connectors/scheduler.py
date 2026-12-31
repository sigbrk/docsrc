"""The one scheduler: typed configuration, durable frozen batches and shared intake.

The caller owns the installation writer lock. No adapter runs inside a DB
transaction. Frozen inputs use the existing prepared-packet codec; the
ordinary Save/Stage lifecycle owns accepted content, not this scheduler.
"""
from __future__ import annotations

from docsrc.core import file_work

from contextlib import contextmanager
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import logging
from math import gcd
import json
import os
import random
import re
import shutil
import sqlite3
import time
from threading import Event
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import uuid4

from docsrc.acquisition.dispatch import MULTI_PROFILES, acquisition_cache_key, validate_request
from docsrc.acquisition.identity_hint import acquisition_identity
from docsrc.acquisition.media_native import NoCaptionTrack, YouTubeReplayPending, YouTubeAcquisitionError, YouTubeOutputLimit
from docsrc.acquisition.network import fetch, failure_detail, NetworkFailure, ProviderResponseError
from docsrc.acquisition.substack import (fetch_post as substack_fetch_post, fetch_archive as substack_fetch_archive,
    SubstackAccessError, SubstackCookieError)
from docsrc.core import source_directory as directory
from docsrc.core.commands import ActionConflict, Actor, Conflict, CoreError, IntegrityError, IntakeBlocked, IntakeRequest, ReviewCommand
from docsrc.core.filesystem import MAX_PACKET_BYTES, checked_dir, fsync_dir, write_new
from docsrc.core.intake import acquire_steps
from docsrc.core import admission_classifier as classifier
from docsrc.core.delivery import WaitingCapacity, protect_waiting_candidate
from docsrc.core.admission_policy import ClassifierSettings,legacy_override
from docsrc.core.staging import Staging, EVICTION_ACTOR, StagingCapacityExceeded
from docsrc.core.io_steps import IO, run_inline
from docsrc.core.library import Library, packet_fingerprint
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, DocumentPacket, DocumentIdentity, ResearchPriority, fingerprint
from docsrc.core.prepared import encode_packets, encode_request, decode_packet, decode_request
from docsrc.core.retention import identity_digest, request_revoked, require_no_deletion, suppressed
from docsrc.acquisition import backend_rates, pacing, twex
from . import twitter_bulk
from .base import Discovery, Fetcher, PollContext, PollLimits, PollResult, PollBudgetExceeded, ScheduleDefinition, SourceConnector, scoped_fetch
from .http_diagnostics import current_http_reference, http_failure, record_http_failure, MAX_ACTIVITY_ERRORS
from . import rate_limits
from .reddit import RedditSettings
from . import backend_metrics
from .registry import CONNECTORS, backends, backend_lanes, discovery_scope, validate
from .live import LivePoll, LivePolls, MAX_INSTANCES
from . import twitter_schedule as ts
from . import twitter_activity, twitter_coverage, twitter_freshness, twitter_health, twitter_samples
from . import watch_schedule as ws
from .youtube import caption_queue
from .rss import receipt_key as rss_receipt_key, publication_date as rss_publication_date
from .twitter import PollTier, TwitterPage, TwitterSettings
from .substack import SubstackCookieDiagnostics, subscriber_revision
from . import archive
from .substack_archive import SubstackArchiveCheckpointError, reconcile_live, reconcile_article_update
from docsrc.acquisition.tweet_timeline import canonical_author, profile_protected, search_protected, TimelinePaginationStalled, TimelineReplay, remember_page, enrich_article_observation, enrich_reply_observation
from docsrc.acquisition.tweet_fetch import check_api_retryable_status

MAX_CONFIG_BYTES=512*1024
MAX_CURSOR_BYTES=65536
MAX_BATCH_BYTES=MAX_PACKET_BYTES
OVERLAP=timedelta(days=1)
# Sparse five-minute counters keep the rolling day bounded even during
# a busy backfill; aggregate into 24 hourly columns for display.
ACTIVITY_SECONDS=300
ACTIVITY_BUCKETS=86400//ACTIVITY_SECONDS
ACTIVITY_PER_HOUR=3600//ACTIVITY_SECONDS


def _json(value: object) -> str:
    return json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(",",":"),allow_nan=False)


def _poll_counts(value: str) -> dict:
    """Keep the public per-page counts while retaining window accounting."""
    stored=json.loads(value)
    if not isinstance(stored.get("page"),dict) or "window" not in stored:
        raise IntegrityError("invalid connector accounting")
    return stored


def _stamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("scheduler clock must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _activity_end(now: datetime) -> int:
    return int(now.timestamp()//ACTIVITY_SECONDS)+1


def _activity_error_key(error: dict) -> tuple:
    return tuple(error.get(k) for k in ("scope","author_key","author_url","code","detail","phase","job_id","video_id"))


def _record_activity(accounting: dict,now: datetime,*,ok: int=0,failed: int=0,poll_errors: int=0,archive_errors: int=0,
                     error: dict|None=None,elapsed_ms: int|None=None) -> None:
    end=_activity_end(now)
    history=accounting.setdefault("poll_activity",{"since":_stamp(now),"bins":{}})
    bins_key="archive_bins" if archive_errors else "bins"
    errors_key="archive_errors" if archive_errors else "errors"
    bins={key:counts for key,counts in history.get(bins_key,{}).items() if end-ACTIVITY_BUCKETS<=int(key)<end}
    key=str(end-1)
    if archive_errors:
        bins[key]=bins.get(key,0)+archive_errors
    else:
        # Older discovery buckets contain only the three outcome counters.
        before=bins.get(key,[])
        before=before+[0]*(6-len(before))
        bins[key]=[before[0]+ok,before[1]+failed,before[2]+poll_errors,
                   before[3]+int(elapsed_ms is not None),before[4]+(elapsed_ms or 0),
                   max(before[5],elapsed_ms or 0)]
    history[bins_key]=bins
    # Preserve the exact aggregate counts even if the bounded detail log
    # overflows. Group repeated identical diagnostics within a five-minute bin.
    details=[e for e in history.get(errors_key,[]) if end-ACTIVITY_BUCKETS<=e["bin"]<end]
    if error is not None:
        match=next((e for e in details if e["bin"]==end-1 and
                    _activity_error_key(e)==_activity_error_key(error)),None)
        count=1
        if match is not None:
            count+=match["count"]
            details.remove(match)
        details.append({**error,"bin":end-1,"at":_stamp(now),"count":count})
    history[errors_key]=details[-MAX_ACTIVITY_ERRORS:]


def _activity_view(accounting: dict,now: datetime) -> dict:
    history=accounting.get("poll_activity",{})
    end=_activity_end(now)
    bins=history.get("bins",{})
    archive_bins=history.get("archive_bins",{})
    events=[*history.get("errors",[]),*history.get("archive_errors",[])]
    hours=[]
    for start in range(end-ACTIVITY_BUCKETS,end,ACTIVITY_PER_HOUR):
        counts=[0]*6
        archived=0
        for index in range(start,start+ACTIVITY_PER_HOUR):
            for column,n in enumerate(bins.get(str(index),())):
                counts[column]=max(counts[column],n) if column==5 else counts[column]+n
            archived+=archive_bins.get(str(index),0)
        grouped={}
        for event in events:
            if start<=event["bin"]<start+ACTIVITY_PER_HOUR:
                key=_activity_error_key(event)
                item=current_http_reference({k:v for k,v in event.items() if k!="bin"},now)
                if key in grouped:
                    item["count"]+=grouped[key]["count"]
                grouped[key]=item
        errors=sorted(grouped.values(),key=lambda e:e["at"],reverse=True)
        hours.append({"start":_stamp(datetime.fromtimestamp(start*ACTIVITY_SECONDS,timezone.utc)),
                      "ok":counts[0],"failed":counts[1],"poll_errors":counts[2],"archive_errors":archived,
                      "latency_samples":counts[3],"latency_total_ms":counts[4],
                      "latency_max_ms":counts[5] if counts[3] else None,
                      "errors":errors,"unlisted_errors":max(0,counts[1]+counts[2]+archived-sum(e["count"] for e in errors))})
    return {"since":history.get("since"),"buckets":hours}


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _coverage_lag(completed: str|None,now: datetime) -> int|None:
    return max(0,int((now-_parse(completed)).total_seconds())) if completed else None


def _live_monitoring(state: dict, window: dict|None, now: datetime, target: int, *,
                     enabled: bool, backfill: bool) -> dict:
    """Project freshness independently of page settlement and publication time."""
    window=window or {}
    completed=state["last_completed_end"]
    started=state["created_at"]
    # Older installations only have the completed window watermark. A long
    # initial import may have completed slices entirely before monitoring began.
    checked=max((t for t in (state.get("live_checked_at"),completed) if t and t>=started),default=None)
    initial=not checked and not state.get("shared_head") and (backfill or window.get("initial_backfill"))
    anchor=checked or state.get("shared_head") or started
    active=enabled and not state.get("protected")
    late=max(0,_coverage_lag(anchor,now)-target) if active and not initial else 0
    status=("protected" if state.get("protected") else "paused" if not enabled else
            "initial_backfill" if initial else "overdue" if late else "current" if checked else "awaiting")
    # due_at is the next unit of work. It may be a continuation, an intake
    # retry or a gap search instead of the next live check.
    due=state["due_at"]
    if tail:=state.get("verification_tail"):
        due=tail.get("live_due_at") or due
    if not active or initial:
        due=None
    elif (saved:=state.get("history_retry",{}).get("live_due")):
        due=saved
    elif (state.get("window_begin") and not window.get("catchup")) or state.get("verify_due"):
        due=None
    return {"live_checked_at":checked,"live_due_at":due,"live_status":status,
            "coverage_target_seconds":target,"coverage_anchor":None if initial else anchor,
            "overdue_seconds":late}


def _intake_progress(totals: dict,progress: dict|None,waiting_captions: int=0) -> dict:
    # Count durable item revisions, not unknown upstream posts or replays.
    settled=sum(totals.values())
    pending=max(0,progress["total"]-progress["completed"]) if progress and progress.get("total") is not None else 0
    return {"discovered":settled+pending+waiting_captions,"settled":settled,"pending":pending,
            **({"waiting_captions":waiting_captions} if waiting_captions else {})}


# These are disjoint intake outcomes. Forwarded means durable admission or
# authorization for delivery, not that a particular consumer has ACKed it.
_ACCEPTANCE_KEYS=("saved_only","saved_and_forwarded","forwarded_only")
_REVIEW_KEYS=("discarded","pending_review","set_aside","evicted")


def _outcome_counts(counts) -> dict:
    result={key:counts[key] for key in _ACCEPTANCE_KEYS}
    return {"accepted":sum(result.values()),**result,**{key:counts[key] for key in _REVIEW_KEYS}}


def _archived_delivery(collection: str,actor: str,root: str) -> str:
    """SQL predicate for forwarding authorization on an accepted representation.

    Only called with constant, internal SQL column references. Supports both
    direct packet saves and grouped acquisition/promotion outputs.
    """
    return f"""({root} IS NOT NULL AND EXISTS (
        SELECT 1 FROM requests r
        JOIN delivery_events e ON e.collection=r.collection AND e.version_id=r.version_id AND e.kind='accepted'
        WHERE r.collection={collection} AND r.actor={actor}
        AND r.id IN (SELECT {root} UNION ALL SELECT a.id FROM acquisition_requests a
            WHERE a.collection={collection} AND a.actor={actor} AND a.parent_id={root})
        AND NOT EXISTS (SELECT 1 FROM admission_delivery_blocks b
            WHERE b.collection=r.collection AND b.version_id=r.version_id)
    ))"""


def _candidate_delivery() -> str:
    return f"""(c.id IS NOT NULL AND (
        EXISTS (SELECT 1 FROM delivery_ext_reviews dr WHERE dr.collection=c.collection
            AND dr.candidate_id=c.id AND dr.completed_at IS NOT NULL
            AND (dr.disposition='delivery' OR json_extract(dr.result,'$.save_and_forward')=1))
        OR ({_archived_delivery("c.collection","c.promotion_actor","c.promotion_id")}
            AND NOT EXISTS (SELECT 1 FROM delivery_ext_reviews ar WHERE ar.collection=c.collection
                AND ar.candidate_id=c.id AND ar.disposition='archive_only' AND ar.completed_at IS NOT NULL
                AND coalesce(json_extract(ar.result,'$.save_and_forward'),0)=0))
    ))"""


def _historical_intake(kind: str, window: tuple[int,int] | None) -> tuple[str, tuple]:
    # Confirmed archive Saves already have immutable, scoped receipts.
    # Their saved URLs were verified against the watched author/publication
    # and remain available after the job is replaced or cancelled.
    if kind not in archive.PROVIDERS:
        return "", ()
    locator="json_extract(v.metadata,'$.source_url')"
    boundary="/status/" if kind=="twitter" else "/p/"
    suffix="" if kind=="twitter" else "/feed"
    producer="native-tweet-fetch" if kind=="twitter" else "substack-archive"
    author=f"lower(substr({locator},1,instr({locator},'{boundary}')-1))||'{suffix}'"
    post_type="""CASE WHEN o.detail LIKE '%; type=post' THEN 'post'
                       WHEN o.detail LIKE '%; type=reply' THEN 'reply' ELSE 'unknown' END""" if kind=="twitter" else "'unknown'"
    within="AND unixepoch(o.observed_at)>=? AND unixepoch(o.observed_at)<?" if window else ""
    # Start with the indexed archive actor prefix before joining receipt data.
    return f"""UNION ALL
        SELECT x.collection,r.actor,r.id,NULL,o.observed_at,'saved','unaccepted',
            {author},{post_type},1,0,1
        FROM requests r CROSS JOIN scope x
        CROSS JOIN observations o ON (o.actor,o.collection,o.request_id)=(r.actor,r.collection,r.id)
        CROSS JOIN versions v ON v.id=r.version_id
        WHERE r.collection=x.collection AND r.actor GLOB 'archive-*' AND r.status='saved'
            AND o.producer=? AND instr({locator},'{boundary}')>0
            AND julianday(o.observed_at)>=julianday(x.created_at)
        {within}""", (producer,*(window or ()))


def _routed_intake(row,accounting: dict,window: tuple[int,int]|None=None) -> tuple[str,tuple]:
    """Canonical disposition projection, optionally limited to observed revisions in a time window."""
    cohort=accounting.get("review_cohort",{}).get("candidates",[])
    within="WHERE unixepoch(ci.observed_at)>=? AND unixepoch(ci.observed_at)<?" if window else ""
    historical,historical_args=_historical_intake(json.loads(row["definition"])["kind"],window)
    sql=f"""WITH scope AS (
        SELECT ? AS collection,? AS actor,? AS instance_id,? AS eviction_actor,? AS created_at
    ), cohort AS MATERIALIZED (
        SELECT json_extract(value,'$[0]') AS candidate_id,json_extract(value,'$[1]') AS author_key
        FROM json_each(?)
    ), promoted AS (
        SELECT candidate_id FROM review_requests WHERE collection=(SELECT collection FROM scope)
            AND action='promote' AND status='done'
    ), automatically_forwarded AS (
        SELECT candidate_id FROM delivery_ext_intakes WHERE collection=(SELECT collection FROM scope)
            AND candidate_id IS NOT NULL
    ), evicted AS (
        SELECT rr.candidate_id FROM review_requests rr JOIN scope x
        ON (rr.actor,rr.collection)=(x.eviction_actor,x.collection)
        WHERE rr.action='discard' AND rr.status='done'
    ), items AS (
        SELECT x.collection,x.actor,ci.request_id,c.id AS candidate_id,ci.observed_at,ci.disposition,
            CASE WHEN c.state='filtered' THEN 'set_aside'
                WHEN c.state IN ('inbox','promoting','promoted_cleanup','discarding') THEN 'pending_review'
                WHEN c.state='discarded' OR ci.disposition='discarded' THEN
                    CASE WHEN c.id IN (SELECT candidate_id FROM evicted)
                    THEN 'evicted' ELSE 'discarded' END
                ELSE 'unaccepted' END AS review_outcome,
            CASE WHEN ci.source_key IS NOT NULL THEN ci.source_key
                WHEN substr(ci.request_id,1,5)='poll-' AND length(ci.request_id)>76 AND substr(ci.request_id,-71,7)='-reply-'
                THEN 'https://x.com/'||substr(ci.request_id,6,length(ci.request_id)-76)
                WHEN substr(ci.request_id,1,5)='poll-' AND length(ci.request_id)>75 AND substr(ci.request_id,-70,6)='-post-'
                THEN 'https://x.com/'||substr(ci.request_id,6,length(ci.request_id)-75)
                WHEN length(ci.request_id)>70 AND substr(ci.request_id,1,5)='poll-' AND substr(ci.request_id,-65,1)='-'
                THEN CASE WHEN x.instance_id LIKE '%-youtube' THEN 'https://www.youtube.com/channel/' ELSE 'https://x.com/' END||substr(ci.request_id,6,length(ci.request_id)-70)
                ELSE co.author_key END AS author_key,
            coalesce(ci.post_type,'unknown') AS post_type,
            (ci.disposition IN ('saved','promoted') OR c.state='promoted' OR c.id IN (SELECT candidate_id FROM promoted)) AS saved,
            (ci.disposition='transient' OR EXISTS (
                SELECT 1 FROM delivery_ext_intakes di WHERE (di.collection,di.actor,di.request_id)=
                    (x.collection,x.actor,ci.request_id))
             OR c.id IN (SELECT candidate_id FROM automatically_forwarded)
             OR {_candidate_delivery()}
             OR (ci.disposition IN ('saved','promoted') AND
                    {_archived_delivery("x.collection","x.actor","ci.request_id")})) AS forwarded,
            0 AS historical
        FROM scope x JOIN connector_items ci ON ci.instance_id=x.instance_id
        LEFT JOIN stage_requests sr ON (sr.collection,sr.actor,sr.id)=(x.collection,x.actor,ci.request_id)
        LEFT JOIN stage_candidates c ON (c.collection,c.id)=(sr.collection,sr.candidate_id)
        LEFT JOIN cohort co ON co.candidate_id=c.id
        {within}
        {historical}
    ), routed AS (
        SELECT *, CASE WHEN disposition IN ('duplicate','suppressed') THEN 'not_admitted'
            WHEN saved AND forwarded THEN 'saved_and_forwarded'
            WHEN saved THEN 'saved_only' WHEN forwarded THEN 'forwarded_only' ELSE review_outcome END AS outcome
        FROM items
    ) """
    return sql,(row["collection"],"connector-"+row["generation"],row["id"],EVICTION_ACTOR,row["created_at"],
                _json(cohort),*(window or ()),*historical_args)


def _intake_activity(db,row,accounting: dict,end: int,windows: tuple[tuple[int,int],...]) -> dict:
    """Current outcomes of settled discoveries, not a log of disposition transitions.

    Count a retained model assessment once per item, including an assessed staging retry.
    Never infer a classification from an automatic archive or an unattempted/failed call.
    Outstanding frozen items and deferred captions are reported separately as live work.
    """
    if not windows:
        return {}
    # The hourly and daily charts share a cutoff. Resolve each item's
    # disposition once, then distribute the grouped counts across charts.
    start=min(first for first,_ in windows)
    step=gcd(*(size for _,size in windows))
    charts={(first,size):[Counter() for _ in range((end-first)//size)] for first,size in windows}
    sql,args=_routed_intake(row,accounting,(start,end))
    # Build the collection's retry membership set once. A correlated scan of
    # stage requests for each observation makes longer periods grow quadratically.
    for result in db.execute(sql+""", classified_retries AS (
        SELECT r.candidate_id FROM stage_requests r JOIN admission_decisions d
            ON (d.collection,d.actor,d.request_id)=(r.collection,r.actor,r.id)
        WHERE d.collection=(SELECT collection FROM scope)
            AND d.actor LIKE 'stage-classifier-%' AND d.proposed IS NOT NULL AND d.outcome IS NOT NULL
    ) SELECT (unixepoch(s.observed_at)-?)/? AS bucket,s.outcome,count(*) AS n,
        sum(NOT s.historical AND (EXISTS (SELECT 1 FROM admission_decisions d WHERE (d.collection,d.actor,d.request_id)=
                (s.collection,s.actor,s.request_id) AND d.proposed IS NOT NULL AND d.outcome IS NOT NULL)
            OR (s.candidate_id IS NOT NULL AND s.candidate_id IN (SELECT candidate_id FROM classified_retries)))) AS classified
        FROM routed s GROUP BY bucket,s.outcome""",(*args,start,step)):
        stamp=start+result["bucket"]*step
        for (first,size),buckets in charts.items():
            if stamp>=first:
                bucket=buckets[(stamp-first)//size]
                bucket[result["outcome"]]+=result["n"]
                bucket["classified"]+=result["classified"]
    return {window:[{**_outcome_counts(b),"classified":b["classified"],"not_admitted":b["not_admitted"],
                     "unaccepted":b["unaccepted"],"discovered":sum(n for k,n in b.items() if k!="classified")}
                    for b in buckets] for window,buckets in charts.items()}


def _pending_total(pages: dict) -> dict:
    return {"total":sum(page["total"]-page["completed"] for page in pages.values()),"completed":0}


def _acceptance(db,row,accounting: dict,totals: dict,pages: dict) -> tuple[dict,dict,int,Counter]:
    """Count each discovered item revision once, independent of review sample size."""
    # Legacy review cohort evidence is only used for missing author attribution.
    memberships={key:state["created_at"] for key,state in accounting.get("author_schedule",{}).items()}
    sql,args=_routed_intake(row,accounting)
    groups=db.execute(sql+""", memberships AS MATERIALIZED (
        SELECT key,value FROM json_each(?)
    ), attributed AS (
        SELECT s.*,CASE WHEN s.historical THEN julianday(s.observed_at)>=julianday(m.value)
                       ELSE s.observed_at>=m.value END AS current_member
        FROM routed s LEFT JOIN memberships m ON m.key=s.author_key
    ) SELECT author_key,outcome,post_type,count(*) AS total,sum(historical) AS archived,
        count(*) FILTER (WHERE current_member) AS current_count,
        count(*) FILTER (WHERE current_member AND historical) AS current_archived,
        count(*) FILTER (WHERE current_member AND NOT historical AND disposition IN ('saved','promoted')) AS current_direct_saved,
        count(*) FILTER (WHERE current_member AND disposition='transient') AS current_direct_forwarded
    FROM attributed GROUP BY author_key,outcome,post_type""",(*args,_json(memberships))).fetchall()
    all_counts=Counter()
    recorded={}
    typed=Counter()
    typed_authors={}
    archived=0
    author_archived=Counter()
    for group in groups:
        outcome=group["outcome"]
        all_counts[outcome]+=group["total"]
        kind=group["post_type"]
        typed[kind,"discovered"]+=group["total"]
        own=typed_authors.setdefault(group["author_key"],Counter())
        own[kind,"discovered"]+=group["current_count"]
        if outcome in _ACCEPTANCE_KEYS:
            typed[kind,"accepted"]+=group["total"]
            own[kind,"accepted"]+=group["current_count"]
        current=recorded.setdefault(group["author_key"],Counter())
        current[outcome]+=group["current_count"]
        current["direct_saved"]+=group["current_direct_saved"]
        current["direct_forwarded"]+=group["current_direct_forwarded"]
        archived+=group["archived"]
        author_archived[group["author_key"]]+=group["current_archived"]
    aggregate={**_outcome_counts(all_counts),"discovered":_intake_progress(totals,_pending_total(pages))["discovered"]+archived,"unattributed":0}
    # Outstanding frozen entries are discovered but not accepted yet.
    for progress in pages.values():
        for kind,number in progress.get("pending_types",{}).items():
            typed[kind,"discovered"]+=number
            typed_authors.setdefault(progress.get("author_key"),Counter())[kind,"discovered"]+=number
    twitter=json.loads(row["definition"])["kind"]=="twitter"
    if twitter:
        aggregate["by_post_type"]=_post_type_counts(typed,aggregate["discovered"],aggregate["accepted"])
    authors={}
    attribution=accounting.get("intake_by_author",{})
    for key in memberships.keys()|attribution.keys():
        counts=attribution.get(key,{})
        current=recorded.get(key,Counter())
        # Older direct items may lack an item-level author key. Their original
        # intake totals still identify the minimum accepted counts. Their
        # additional forwarding/promotion history cannot safely be attributed.
        missing_saved=max(0,counts.get("saved",0)+counts.get("promoted",0)-current["direct_saved"])
        missing_forwarded=max(0,counts.get("transient",0)-current["direct_forwarded"])
        expected=sum(counts.get(k,0) for k in ("saved","promoted","transient","staged","filtered","discarded"))
        known=sum(current[k] for k in (*_ACCEPTANCE_KEYS,*_REVIEW_KEYS,"unaccepted"))-author_archived[key]
        current["saved_only"]+=missing_saved
        current["forwarded_only"]+=missing_forwarded
        authors[key]={**_outcome_counts(current),"unattributed":max(0,expected-known)}
        if twitter:
            discovered=_intake_progress(counts,pages.get(key))["discovered"]
            authors[key]["by_post_type"]=_post_type_counts(typed_authors.get(key,Counter()),discovered+author_archived[key],authors[key]["accepted"])
    return aggregate,authors,archived,author_archived


def _post_type_counts(counts,discovered: int,accepted: int) -> dict:
    result={kind:{key:counts[kind,key] for key in ("discovered","accepted")} for kind in ("post","reply")}
    result["unknown"]={key:max(0,total-sum(v[key] for v in result.values()))
                       for key,total in (("discovered",discovered),("accepted",accepted))}
    return result


def _fetch(url: str,size: int,host: str) -> bytes:
    # Match the working manual tweet transport's request headers and read
    # deadlines, without relaxing the connector's scoped-origin policy.
    options={"user_agent":"ingest-source/1.0 (local tweet archive)","accept":"application/json",
             "timeout":15,"read_seconds":45} if host=="api.fxtwitter.com" else {}
    data=fetch(url,size,host,http_errors=True,capture_error_json=True,**options)
    if not isinstance(data,bytes):
        raise ValueError("unexpected connector fetch result")
    return data


def _poll_error_code(exc: Exception,*,admitting: bool=False) -> str:
    code="temporary"
    if isinstance(exc,HTTPError):
        if exc.code==429:
            code="rate_limited"
        elif exc.code in (401,403):
            code="credential_required"
        elif 100<=exc.code<=599:
            code=f"http_{exc.code}"
    elif isinstance(exc,(NetworkFailure,OSError)):
        detail=failure_detail(exc).lower()
        code=("network_dns" if "dns resolution" in detail else
              "network_tls" if "tls" in detail else
              "network_timeout" if "timeout" in detail or "deadline" in detail else
              "network_connection" if "connection" in detail else "network_io")
    elif isinstance(exc,(BudgetExceeded,PollBudgetExceeded)):
        code="budget_exceeded"
    elif isinstance(exc,Conflict):
        code="conflict"
    elif isinstance(exc,IntegrityError):
        code="reconciliation_required"
    elif isinstance(exc,YouTubeOutputLimit):
        code="youtube_output_limit"
    elif isinstance(exc,YouTubeAcquisitionError):
        code="youtube_auth_required" if exc.authentication_required else "youtube_retrieval_failed"
    elif isinstance(exc,SubstackCookieError):
        code="substack_cookie_lookup_failed"
    elif isinstance(exc,SubstackArchiveCheckpointError):
        code="substack_archive_checkpoint_incompatible"
    elif isinstance(exc,SubstackAccessError):
        code="substack_session_rejected" if isinstance(getattr(exc,"http_response",None),HTTPError) else "substack_access_unverified"
    elif isinstance(exc,TimelinePaginationStalled):
        code="timeline_pagination_stalled"
    elif admitting and isinstance(exc,ValueError) and not isinstance(exc,ProviderResponseError):
        code="admission_blocked"
    elif isinstance(exc,ValueError):
        code="invalid_or_incomplete_provider_result"
    elif isinstance(exc,CoreError):
        code="admission_blocked"
    return code


def _poll_error_detail(exc: Exception) -> str|None:
    if getattr(exc,"api_status",None):
        name="TwexAPI" if urlsplit(exc.url).hostname==twex.HOST else "FxTwitter API"
        return f"{name} {exc.api_status} inside HTTP 200."
    if isinstance(exc,(YouTubeAcquisitionError,SubstackAccessError,StagingCapacityExceeded,IntakeBlocked,WaitingCapacity)):
        return str(exc)  # Fixed locally generated diagnostics, never raw downloader output.
    return failure_detail(exc)[:512] if isinstance(exc,(HTTPError,NetworkFailure,ProviderResponseError,OSError)) else None


_ADMISSION_REASONS={
    "tweet has no readable content or archived media":"The post contained no readable text or archivable media.",
    "tweet acquisition budget exhausted":"The post exceeded the acquisition time, request or download budget.",
    "tweet response exceeds budget or is empty":"The post response was empty or exceeded the download budget.",
    "tweet artifact count exceeds budget":"The post exceeded the attachment count limit.",
    "artifact exceeds configured storage limit (DOCSRC_MAX_ARTIFACT_MIB)":"An attachment exceeded DOCSRC_MAX_ARTIFACT_MIB.",
    "packet exceeds configured storage limit (DOCSRC_MAX_PACKET_MIB)":"The document exceeded DOCSRC_MAX_PACKET_MIB.",
    "packet exceeds size or artifact count limit":"The document exceeded the size or attachment count limit.",
    "automatic filtering requires a settled admission decision":"Filtering needs a completed classifier decision.",
    "connector item has not reached a durable disposition":"The item has no completed intake receipt yet.",
    "source unavailable or withdrawn":"The source is unavailable or withdrawn.",
}


def _admission_context(live: LivePoll|None,exc: Exception) -> dict:
    """Persist operation identifiers and safe local diagnostics for a retained item."""
    fields={}
    if live:
        step=live.steps.get("intake",{})
        if step.get("index"):
            fields.update(item_index=step["index"],item_total=live.steps["page"]["total"],
                          intake_action=step.get("action"))
    frame=exc.__traceback__
    if isinstance(exc,YouTubeOutputLimit):
        fields.update(step=exc.step,video_id=exc.video_id,next_action=exc.next_action)
        if exc.__cause__ is not None:
            frame=exc.__cause__.__traceback__
    while frame:
        module=frame.tb_frame.f_globals.get("__name__","")
        if module.startswith("docsrc.") or module == "dardatech_platform.native_io":
            fields["failure_site"]=f"{module}.{frame.tb_frame.f_code.co_name}:{frame.tb_lineno}"[:144]
        frame=frame.tb_next
    return fields


def _retry_delay(failures: int) -> int:
    return min(3600,30*2**min(failures-1,7))


class FallbackDeferred(Exception):
    """The fallback provider has no timeline slot yet."""


class LeaseLost(Conflict):
    pass


class PollTierConflict(Conflict):
    """A polling tier edit cannot be applied to the current watch list."""


class BudgetExceeded(CoreError):
    pass


@dataclass(frozen=True)
class RecoveryAdmission:
    instance_id: str
    generation: str
    definition: ScheduleDefinition
    author_key: str
    monitoring_reason: str | None = None
    live: LivePoll | None = None


@dataclass(frozen=True)
class Lease:
    instance_id: str
    generation: str
    revision: int
    epoch: int
    deadline: datetime
    begin: datetime
    end: datetime
    cursor: Any
    definition: ScheduleDefinition
    author_key: str | None = None
    monitoring_reason: str | None = None
    page: int = 1
    reconcile: bool = False
    history_retry: bool = False
    free_timeline: bool = False
    spot_check: bool = False
    catchup: bool = False
    usage_lane: str = "live"
    live: LivePoll | None = None
    research_priority: ResearchPriority | None = None


def suppressed_entry(entry: dict) -> dict:
    """Keep only the bookkeeping needed to settle a suppressed revision."""
    fields=("item_key","binding","request_id","admission","observed_at","post_type","source_key")
    return {"kind":"suppressed",**{key:entry[key] for key in fields if key in entry}}


def recover_interrupted_polls(db: sqlite3.Connection) -> None:
    """Fence the previous writer's polls once, before starting any new work.

    The installation lock proves the old writer is gone. Normal recovery and
    Scheduler construction can also happen during a live poll, so neither may
    release leases. Leave due times, provider limits and batch state intact.
    """
    with db:
        db.execute("""UPDATE connector_runtime SET lease_until=NULL,lease_epoch=lease_epoch+1,
            counts=CASE WHEN json_valid(counts) THEN json_remove(counts,'$.lease_configuration_revision','$.backend_leases')
                        ELSE counts END
            WHERE lease_until IS NOT NULL AND instance_id IN (
                SELECT i.id FROM connector_instances i WHERE NOT EXISTS (
                    SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection))""")
        from .twitter_timeline import seed_freshness
        seed_freshness(db)


def recover_batches(library: Library, *, instance_id: str | None = None, now: datetime | None = None) -> None:
    """Only remove scratch explicitly allocated by a durable intent.

    A writing batch has never admitted an item. A cleanup batch has been
    checkpointed or explicitly discarded. Recovery leaves ready batches intact.
    """
    for row in library.db.execute("""SELECT * FROM connector_batches WHERE state IN ('writing','cleanup')
        AND (? IS NULL OR instance_id=?)""",(instance_id,instance_id)).fetchall():
        if not re.fullmatch(r"connector-[0-9a-f]{32}",row["work_id"]):
            raise IntegrityError("invalid connector work identity")
        path=library.installation.work/row["work_id"]
        if os.path.lexists(path):
            checked_dir(path)
            shutil.rmtree(path)
            fsync_dir(path.parent)
        with library.db:
            library.db.execute("DELETE FROM connector_batches WHERE work_id=? AND state=?",
                               (row["work_id"],row["state"]))
    db=library.db
    for row in db.execute("""SELECT i.id,json_extract(i.definition,'$.kind') AS kind
        FROM connector_instances i JOIN connector_runtime r ON r.instance_id=i.id
        WHERE (CASE WHEN json_valid(r.counts) THEN json_extract(r.counts,'$.deletion_pending') END)=1
        AND (? IS NULL OR i.id=?)""",
        (instance_id,instance_id)).fetchall():
        pacing_at=now or datetime.now(timezone.utc)
        with db:
            old_limit=archive.quota_view(db,"twitter",pacing_at)["archive_limit"] if row["kind"]=="twitter" else None
            db.execute("DELETE FROM connector_archives WHERE instance_id=?",(row["id"],))
            db.execute("DELETE FROM connector_items WHERE instance_id=?",(row["id"],))
            db.execute("DELETE FROM connector_runtime WHERE instance_id=?",(row["id"],))
            db.execute("DELETE FROM connector_instances WHERE id=?",(row["id"],))
            if old_limit is not None:
                archive.pacing_changed(db,"twitter",old_limit,pacing_at)


class Scheduler:
    def __init__(self, library: Library, *, registry: Mapping[str,SourceConnector[Any]]=CONNECTORS,
                 get: Fetcher=_fetch, clock: Callable[[],datetime]=lambda: datetime.now(timezone.utc),
                 subscriber_get: Fetcher | None=None, subscriber_archive_get: Fetcher | None=None,
                 live_polls: LivePolls | None=None):
        self.library=library
        self.live_polls=live_polls or LivePolls(library.db,clock,registry=registry)
        self.db=library.db
        self.registry=registry
        self.lanes=backend_lanes(registry)
        self.twitter_counts=None
        self.get=get
        self.subscriber_get=subscriber_get if subscriber_get is not None else (
            lambda url,size,host:substack_fetch_post(url,size,host,installation_state=library.installation.state))
        self.subscriber_archive_get=subscriber_archive_get if subscriber_archive_get is not None else (
            lambda url,size,host:substack_fetch_archive(url,size,host,installation_state=library.installation.state))
        self.clock=clock
        self.archives=archive.ArchiveManager(self)
        # Only the writer touches these registrations. The durable queue is
        # the ordinary frozen batches, linked by predecessor work ID.
        self._backfills: dict[str,Lease]={}
        self._fetching: dict[str,Event]={}

    def _owner(self,actor: Actor,collection: str) -> None:
        actor.require(collection,save=True)
        from docsrc.core.collections import require_collection_writable
        require_collection_writable(self.db,collection)
        if not actor.can_manage_identity or not actor.can_review:
            raise CoreError("connector management is not authorized")

    def catalogue(self) -> list[dict]:
        return [{"kind":kind,"label":adapter.label,"contract_version":adapter.contract_version,
                 "start_modes":adapter.start_modes,"settings_schema":adapter.config_model.model_json_schema(),
                 "historical_archive":kind in archive.PROVIDERS,"backends":backends(adapter)}
                for kind,adapter in sorted(self.registry.items())]

    def _row(self,instance_id: str):
        row=self.db.execute("""SELECT i.*,r.cursor,r.due_at,r.window_begin,r.window_end,r.last_completed_end,
            r.last_attempt,r.last_success,r.lease_epoch,r.lease_until,r.failure_count,r.coverage,r.counts,r.error_code
            FROM connector_instances i JOIN connector_runtime r ON r.instance_id=i.id WHERE i.id=?""",
                            (instance_id,)).fetchone()
        if row is None:
            raise CoreError("unknown connector instance")
        return row

    def _watch_state(self,row,*,live_only=False):
        definition=ScheduleDefinition.model_validate_json(row["definition"])
        config=ws.settings(definition)
        accounts,selected=ws.states(row,config)
        if definition.kind=="twitter":
            exhausted=twex.status(self.library.installation.state).get("exhausted")
            for account in config.accounts:
                member=accounts[ws.member_key(account)]
                ts.repair_backfill(member,config.recovery_history_limit)
                ts.split_legacy_history(member,config.recovery_history_limit,pending=True)
                ts.project_route(definition,config,account,member,self.clock(),live_only=live_only)
                if exhausted and config.adaptive(account):
                    member["adaptive_paid"]=False
        return definition,config,accounts,selected

    def _pending_sources(self,instance_id: str) -> set[str]:
        return {r[0] for r in self.db.execute("""SELECT coalesce(json_extract(plan,'$.author'),'') FROM connector_batches
            WHERE instance_id=? AND state='ready' AND json_extract(plan,'$.buffered_for') IS NULL""",(instance_id,))}

    def _batch(self,lease: Lease):
        return self.db.execute("""SELECT * FROM connector_batches WHERE instance_id=? AND state='ready'
            AND coalesce(json_extract(plan,'$.author'),'')=?""",(lease.instance_id,lease.author_key or "")).fetchone()

    def step_result(self,instance_id: str,include_view: bool) -> dict:
        # The service only needs to know whether work ran. Keep the collection
        # and author rollups off the writer unless a caller needs the report.
        return self._view(self._row(instance_id)) if include_view else {"id":instance_id}

    def _view(self,row) -> dict:
        definition=directory.project_definition(self.db,json.loads(row["definition"]))
        accounting=_poll_counts(row["counts"])
        pending=accounting.get("pending_configuration")
        if pending:
            pending={**pending,"definition":directory.project_definition(self.db,pending["definition"])}
        # The durable disposition ledger is authoritative even for connectors
        # that finished a scan before window accounting was introduced.
        totals={item["disposition"]:item["n"] for item in self.db.execute(
            "SELECT disposition,count(*) AS n FROM connector_items WHERE instance_id=? GROUP BY disposition",
            (row["id"],))}
        now=self.clock()
        active=bool(row["lease_until"] and row["lease_until"]>_stamp(now))
        selected=accounting.get("selected_author")
        if active and (active_sources:=self._leases(row,_stamp(now))) and selected not in active_sources:
            selected=next(iter(active_sources))
        pages={}
        digests={}
        caption_cursors={}
        for batch in self.db.execute("""SELECT plan FROM connector_batches
                WHERE instance_id=? AND state='ready' AND json_extract(plan,'$.buffered_for') IS NULL ORDER BY rowid""",(row["id"],)):
            plan=json.loads(batch["plan"])
            source=plan.get("author")
            digests[source]=fingerprint(plan)
            progress=pages[source]={"phase":"admitting" if active and selected==source else "retry_pending"}
            if definition["kind"]=="youtube":
                caption_cursors[source]=plan["cursor"]
            keys=[entry["item_key"] for entry in plan["items"]]
            counts=Counter(replayed=plan["replayed"])
            if keys:
                settled=set()
                for item in self.db.execute("SELECT item_key,disposition FROM connector_items WHERE instance_id=? AND item_key IN ("+
                        ",".join("?" for _ in keys)+")",(row["id"],*keys)):
                    counts[item["disposition"]]+=1
                    settled.add(item["item_key"])
                progress["pending_types"]=dict(Counter(entry.get("post_type") or "unknown"
                    for entry in plan["items"] if entry["item_key"] not in settled))
                if definition["kind"]=="youtube":
                    progress["pending_items"]=[{"title":entry["metadata"]["title"],
                        "url":"https://www.youtube.com/watch?v="+entry["identity"]["external_id"]}
                        for entry in plan["items"] if entry["item_key"] not in settled and entry["kind"]!="suppressed"]
            progress.update(completed=sum(counts.values()),total=len(keys)+plan["replayed"],counts=dict(counts),author_key=plan.get("author"))
        ready=bool(pages)
        focus=selected if active or selected in pages else next(iter(pages),selected)
        progress=pages.get(focus,{"phase":"discovering" if active else "idle","completed":0,"total":None,"counts":{}})
        classification,author_classification=classifier.source_counts(self.db,row["collection"],"connector-"+row["generation"])
        acceptance,author_acceptance,archived,author_archived=_acceptance(
            self.db,row,accounting,totals,pages)
        if archived:
            totals["saved"]=totals.get("saved",0)+archived
        extra={"research_priorities":directory.endpoint_priorities(self.db,row["collection"],definition["kind"])}
        waiting_total=0
        if definition["kind"] in ws.WATCH_KINDS:
            reasons={ep.locator:values["monitoring_reason"] for ep,values in directory.endpoint_records(definition)}
            model,config,schedules,_=self._watch_state(row)
            archive_wait=(self.archives.wait(row["id"],definition["kind"],now)
                          if definition["kind"] in archive.PROVIDERS and row["enabled"] else None)
            policy_revision,collection_config=classifier.settings(self.db,row["collection"])
            connector_policy=model.resolve_policy(collection_config.defaults)
            authors=[]
            attribution=accounting["intake_by_author"]
            removed=Counter(totals)
            for counts in attribution.values():
                removed.subtract(counts)
            for index,account in enumerate(config.accounts):
                key=ws.member_key(account)
                parent=model.policy_for_priority(connector_policy,extra["research_priorities"].get(key))
                state=schedules[key]
                cursor=(json.loads(state["cursor"]) or {}) if state["cursor"] else {}
                if focus==key and (state["window_begin"] or active or key in pages):
                    progress.update(account=account.author_url,account_number=index+1,
                                    accounts=len(config.accounts),page=cursor.get("pages",0)+1)
                mode,days=ws.effective_initial(model,account)
                target=account.poll_interval_seconds or (ws.interval(model,config,account,state)
                    if account.priority else getattr(config,"max_interval_seconds",model.interval_seconds))
                if definition["kind"]=="twitter" and not account.poll_interval_seconds:
                    if account.tier=="low":
                        target=config.low_max_interval_seconds
                    elif account.tier=="high":
                        target=state["interval_seconds"]
                batching=None
                if ws.batching(config,account):
                    capacity,goal=twitter_activity.target(model,config,account,state)
                    batching={"capacity":capacity,"learned":"page_capacity" in state,
                              "target_posts":round(goal,2)}
                author_progress=progress if active and selected==key else pages.get(key)
                author_totals=attribution.get(key,{})
                historical_saved=author_archived[key]
                if historical_saved:
                    author_totals={**author_totals,"saved":author_totals.get("saved",0)+historical_saved}
                    removed["saved"]-=historical_saved
                # Ready items have already left the prospective caption queue;
                # use that cursor, not the old committed queue, to avoid counting
                # the same upload twice on retry or during partial admission.
                waiting=0
                if definition["kind"]=="youtube":
                    waiting_cursor=caption_cursors.get(key,cursor)
                    queue=caption_queue(waiting_cursor,config.caption_delay_seconds,account.channel_id)
                    waiting=len(waiting_cursor.get("pending",{}))
                    waiting_total+=waiting
                author_intake=_intake_progress(author_totals,author_progress,waiting)
                source_archive_wait=archive_wait
                busy=active and (key in accounting["backend_leases"] if accounting.get("backend_leases") else selected in (key,None))
                if row["enabled"] and (busy or key in pages):
                    source_archive_wait={"reason":"live_poll_active" if busy else "live_batch","until":None}
                authors.append({"author_url":account.author_url,"enabled":account.enabled,"source_ref":fingerprint(key),
                    "effective_policy":account.resolve_policy(parent).model_dump(exclude={"classifier"}),
                    "priority":account.priority,"monitoring_reason":reasons[key],"initial_mode":mode,"backfill_days":days,
                    "monitoring_started_at":state["created_at"],
                    **({"reply_mode":account.reply_mode,"poll_tier":account.tier,
                        "batching":batching,
                        "timeline_success":state.get("timeline_success",state["last_success"]),
                        "intake_failures":state.get("intake_failures",0)} if definition["kind"]=="twitter" else
                       {"channel_id":account.channel_id,"gap_detected":cursor.get("gap_detected",False),
                        "pending_captions":waiting,"caption_queue":queue,"backfill_uploads":account.backfill_uploads}
                        if definition["kind"]=="youtube" else {"content":account.content}
                        if isinstance(config, RedditSettings) else {"endpoint":account.endpoint}),
                    **{k:state[k] for k in ("due_at","last_attempt","last_success","last_completed_end","failure_count",
                          "error_code","coverage","window_begin","window_end","rate_per_day","interval_seconds")},
                    "last_poll_error":current_http_reference(state.get("last_poll_error"),now),
                    "window_summary":state["counts"]["window"],"counts":state["counts"]["page"],
                    "intake_totals":author_totals,"page":cursor.get("pages",0)+1,
                    "intake_progress":author_intake,
                    "acceptance":{**author_acceptance.get(key,{**_outcome_counts(Counter()),"unattributed":0,
                        "by_post_type":_post_type_counts(Counter(),0,0)}),
                        "discovered":author_intake["discovered"]},
                    "classification":author_classification.get(key,{"outcomes":{},"reasons":{}}),
                    "discovery":state.get("discovery",{}),
                    "coverage_lag_seconds":_coverage_lag(state["last_completed_end"],now),
                    "progress":author_progress,
                    **({"archive":self.archives.view(row["id"],key,source_archive_wait,
                        config=config,account=account,budget=model.budget.bytes),"historical_saved":historical_saved}
                       if definition["kind"] in archive.PROVIDERS else {}),
                    "pending_batch":key in pages,"batch_digest":digests.get(key),
                    **({"backfill_range":state["backfill_range"]} if "backfill_range" in state else {}),
                    **_live_monitoring(state,state["counts"]["window"],now,target,
                        enabled=account.enabled and row["enabled"],
                        backfill=mode=="backfill" or getattr(account,"backfill_uploads",None) is not None)})
            extra.update(authors=authors,classifier_revision=policy_revision,
                         removed_author_intake={k:v for k,v in removed.items() if v>0})
            if definition["kind"]=="twitter":
                extra["twex_result_costs"]={k:twex.usage.estimate(k,1) for k in ("page","search")}
                providers=set()
                timings={}
                legacy=None
                # Archive routing is independent of each author's live backend.
                key_ready=twex.configured(self.library.installation.state)
                paid_available=key_ready and not twex.status(self.library.installation.state).get("exhausted")
                buffered=dict(self.db.execute("""SELECT json_extract(plan,'$.buffered_for'),count(*)
                    FROM connector_batches WHERE instance_id=? AND state='ready'
                    AND json_extract(plan,'$.buffered_for') IS NOT NULL GROUP BY 1""",(row["id"],)))
                for source,account in zip(authors,config.accounts):
                    member=schedules[ws.member_key(account)]
                    # Existing sources may already have a count recorded by
                    # live freshness checks before estimates retained their own.
                    source["statuses_count"]=member.get("statuses_count",
                        twitter_freshness.profile_total(member.get("freshness",{})))
                    source["timeline_sample"]=twitter_samples.summary(
                        accounting,ws.member_key(account),source.get("archive"),account.include_reposts)
                    source["backfill_queued_pages"]=buffered.get(ws.member_key(account),0)
                    source["timeline_checked"]=member.get("timeline_checked",{})
                    live_batch=source["pending_batch"] and not any((source["window_summary"] or {}).get(key)
                                                                  for key in ("initial_backfill","reconcile"))
                    live_totals=member.get("live_totals",{})
                    page_replays=source["progress"].get("counts",{}).get("replayed",0) if live_batch else 0
                    source["live_totals"]={**live_totals,"replayed":live_totals.get("replayed",0)+page_replays,
                        "pending":source["intake_progress"]["pending"] if live_batch else 0}
                    source["freshness"]=twitter_freshness.describe(member,now)
                    source["freshness"].update(verification_hours=config.verification_delay(account),
                                               verification_max_hours=config.verification_limit(account),
                                               **twitter_freshness.catchup_info(member,config,account),
                                               check_at=member.get("routing",{}).get("check_at"))
                    source["freshness"]["can_verify"]=bool(paid_available and
                        (not member.get("verification_tail") or config.catchup_limit(account)>=0) and
                        twitter_freshness.available(member,source["pending_batch"],retry_head=True))
                    source["account_joined"]=member.get("account_joined")
                    source["protected"]=member.get("protected",False)
                    if source["protected"] and row["enabled"] and (account.enabled or
                            (source.get("archive") or {}).get("status")=="running"):
                        source["privacy_due_at"]=member.get("privacy_due_at")
                    source["privacy_unknown"]=member.get("privacy_unknown",False)
                    source["thread_policy"]=config.lookup_policy(account)
                    source["live_requests"]=self.live_polls.traffic((row["generation"],source["source_ref"]))
                    if config.adaptive(account):
                        source["routing"]=member.get("routing",{})
                    source["verify_since"]=member.get("verify_since")
                    source["verify_until"]=member.get("verify_until")
                    source["verify_remaining"]=member.get("verify_remaining",[])
                    if retry:=member.get("history_retry"):
                        source["history_retry"]={k:retry.get(k) for k in ("begin","end","pages","reached_at","blocked","replay_pause","paused_at")}
                    if member.get("history_shortfall"):
                        source["history_shortfall"]=member["history_shortfall"]
                    resume=archive.history_resume(config,account,member)
                    if resume:
                        source["archive_resume_at"]=resume["oldest"]
                        source["archive_exhausted"]=resume["exhausted"]
                    elif (boundary:=member.get("history_boundary")) and boundary.get("oldest"):
                        if not account.include_reposts or boundary.get("include_reposts"):
                            source["archive_search_before"]=boundary["oldest"]
                    elif (key_ready and source["initial_mode"]=="backfill"
                          and member["last_completed_end"] and "history_boundary" not in member):
                        if legacy is None:
                            legacy=archive.legacy_backfills(self.db,row)
                        source["archive_search_before"]=legacy.get(ws.member_key(account))
                    provider=ts.live_provider(config,account,member) if paid_available else "twitter"
                    if provider not in timings:
                        timings[provider]=ts.provider_timing(self.db,now,provider)
                    source["effective_backend"]=provider
                    source["backend"]="twexapi" if provider=="twexapi" else "fxtwitter"
                    source["provider_next_at"],source["provider_pause_until"]=timings[provider]
                    if account.enabled and not member.get("protected"):
                        providers.add(provider)
                gate,pause=min((timings[p] for p in providers or timings),key=lambda t:t[0])
                health=twitter_health.coverage(authors,now,enabled=bool(row["enabled"]),
                    scheduler_error=bool(accounting.get("scheduler_error")),rate_limited=bool(pause))
                extra.update(poll_health=health,timeline_reliability=twitter_health.reliability(accounting,now))
                extra.update(provider_schedule=ts.provider_capacity(self.db,now), provider_next_at=gate,
                             provider_pause_until=pause,provider_backoff_until=ts.provider_backoff(self.db,now) if providers=={"twitter"} else None)
        intake_progress=_intake_progress(totals,_pending_total(pages),waiting_total)
        acceptance["discovered"]=intake_progress["discovered"]
        view={"id":row["id"],"definition":definition,"revision":row["config_revision"],
                "generation":row["generation"],"enabled":bool(row["enabled"]),"status_at":_stamp(now),
                "pending_configuration":pending,"scheduler_error":accounting.get("scheduler_error"),
                "due_at":row["due_at"],"last_attempt":row["last_attempt"],"last_success":row["last_success"],
                "lease_until":row["lease_until"],"failure_count":row["failure_count"],"coverage":row["coverage"],
                "counts":accounting["page"],"window_summary":accounting["window"],"intake_totals":totals,
                "intake_progress":intake_progress,
                "acceptance":acceptance,
                "classification":classification,"discovery":accounting.get("discovery",{}),
                "last_completed_end":row["last_completed_end"],
                "coverage_lag_seconds":_coverage_lag(row["last_completed_end"],now),
                "error_code":row["error_code"],"last_poll_error":current_http_reference(accounting.get("last_poll_error"),now),
                "poll_activity":_activity_view(accounting,now),"progress":progress,
                "window_begin":row["window_begin"],"window_end":row["window_end"],
                "pending_batch":ready,
                "batch_digest":digests.get(focus),**extra}
        if definition["kind"] not in ws.WATCH_KINDS:
            view.update(_live_monitoring({**dict(row),**accounting},accounting["window"],now,
                definition["interval_seconds"],enabled=view["enabled"],backfill=definition["initial_mode"]=="backfill"))
            if "backfill_range" in accounting:
                view["backfill_range"]=accounting["backfill_range"]
        if definition["kind"]=="substack":
            SubstackCookieDiagnostics(self.library.installation.state).apply(view)
        if definition["kind"]=="twitter":
            if (any(config.uses_twex(a) or config.verification_delay(a) for a in config.accounts)
                    or any(a["archive"] and (a["archive"]["dated"] or config.uses_twex(
                        archive.archive_account(account,a["archive"]["options"]))) for a,account in zip(authors,config.accounts))):
                view["twexapi"]=twex.usage.summary(self.library.installation.state)
                if not key_ready:
                    view["twexapi"]["problem"]="key"
        adapter=self.registry.get(definition["kind"])
        services=backends(adapter) if adapter else {}
        if services:
            view["backend_telemetry"]=[]
            leases=self._leases(row,_stamp(now))
            authors=view.get("authors",[]) if len(services)>1 else []
            if authors and "effective_backend" not in authors[0]:
                choose=adapter.backend_selector(config,self.library.installation.state)
                for source,account in zip(authors,config.accounts):
                    source["effective_backend"]=choose(account,schedules[ws.member_key(account)])
            for source,account in zip(authors,config.accounts if authors else []):
                state=schedules[ws.member_key(account)]
                override=getattr(account,"backend",None)
                configured=override or getattr(config,"backend",None)
                configured=getattr(adapter,"backend_aliases",{}).get(configured,configured)
                source.update(backend_override=bool(override),last_backend=state.get("last_timeline_backend",state.get("last_backend")),
                              backend_active=ws.member_key(account) in leases,configured_backend=configured,
                              effective_backend=leases.get(ws.member_key(account),{}).get("backend",source["effective_backend"]))
            for service,label in services.items():
                data=backend_metrics.summary(accounting,service,now)
                data.update(id=service,label=label,sources=sum(
                    (a["effective_backend"] if a["configured_backend"]=="adaptive" else a["configured_backend"])==service
                    for a in authors),
                            active=any(l["backend"]==service for l in leases.values()))
                if len(services)==1:
                    data.update(sources=len(view.get("authors",[None])),active=active)
                rate=rate_limits.limits(self.db,service,now)
                if service in backend_rates.API_HOSTS:
                    rate["start_timing"]=backend_rates.start_timing(self.library.installation.state,service,rate["interval_seconds"])
                data.update(next_at=rate.pop("next_at"),pause_until=rate["pause_until"],rate=rate)
                if len(services)==1:
                    view.update(provider_next_at=data["next_at"],provider_pause_until=data["pause_until"])
                if service in archive.QUOTA_PROVIDERS:
                    data["quota"]=archive.quota_view(self.db,service,now)
                if definition["kind"]=="twitter":
                    data["next_at"],data["pause_until"]=timings.get(service) or ts.provider_timing(self.db,now,service)
                    # A free endpoint slot cannot override a shared cooldown.
                    if data["next_at"]>view["status_at"]:
                        for endpoint in rate["endpoints"]:
                            times=rate["endpoint_next_at"]
                            times[endpoint]=max(data["next_at"],times.get(endpoint,""))
                    data["backoff_until"]=ts.provider_backoff(self.db,now,service)
                    rate["page_gap_seconds"]=ts.provider_pacing(self.db,service).page_gap_seconds
                    rate["effective_per_hour"]=min(rate["effective_per_hour"],data["quota"]["provider_pacing_limit"])
                    if data["backoff_until"] or data["pause_until"]:
                        rate.update(effective_per_hour=0,reason=rate["reason"] or "provider_backoff")
                view["backend_telemetry"].append(data)
        if definition["kind"]=="twitter":
            twitter_bulk.project(view,accounting,now)
        return view

    def list(self,actor: Actor) -> list[dict]:
        return [self._view(self._row(r["id"])) for r in self.db.execute(
            "SELECT id,collection FROM connector_instances ORDER BY id").fetchall()
                if r["collection"] in actor.collections and actor.can_manage_identity and actor.can_review]

    def overview(self,actor: Actor,collection: str,*,start: int|None,end: int,step: int) -> list[dict]:
        """Collection-scoped compact health and period activity (or lifetime reliability)."""
        windows=() if start is None else ((start,step),)
        items=self.overview_periods(actor,collection,end=end,windows=windows,lifetime=start is None)
        for item in items:
            activity=item.pop("activity")
            if start is not None:
                item["activity"]=activity[start,step]
        return items

    def overview_periods(self,actor: Actor,collection: str,*,end: int,windows: tuple[tuple[int,int],...],
                         lifetime: bool) -> list[dict]:
        """Project all requested windows from a single connector health snapshot."""
        actor.require(collection,save=True)
        if not actor.can_manage_identity or not actor.can_review:
            raise CoreError("connector status requires owner access")
        summaries=[]
        for record in self.db.execute("SELECT id FROM connector_instances WHERE collection=? ORDER BY id",(collection,)):
            row=self._row(record["id"])
            item=self._view(row)
            sources=item.get("authors")
            watched=sources if sources is not None else [item]
            active=[s for s in watched if s["live_status"] not in ("paused","protected")]
            late=[s for s in active if s["overdue_seconds"]>0]
            errors=[source for source in active if source.get("error_code")]
            scheduler_error=item["scheduler_error"]
            batch_error=next((s["error_code"] for s in errors if s["pending_batch"]),None)
            latest=lambda key:max((source[key] for source in watched if source.get(key)),default=None)
            summaries.append({
                "kind":item["definition"]["kind"],"generation":item["generation"],"enabled":item["enabled"],
                **({"poll_health":item["poll_health"]} if "poll_health" in item else {}),
                "monitored":len(watched),"active":len(active),"last_success":latest("last_success"),
                "last_attempt":latest("last_attempt"),
                "live_checked_at":max((s["live_checked_at"] for s in active if s["live_checked_at"]),default=None),
                "live_due_at":min((s["live_due_at"] for s in active if s["live_due_at"]),default=None),
                "initial_backfills":sum(s["live_status"]=="initial_backfill" for s in active),
                "due_at":scheduler_error["retry_at"] if scheduler_error else min((s["due_at"] for s in active if s.get("due_at")),default=None),
                "failed_sources":len(errors),"failure_count":max((s.get("failure_count",0) for s in errors),default=0),
                "error_codes":sorted({s["error_code"] for s in errors}),
                "error_code":(scheduler_error or {}).get("code") or batch_error or next((s["error_code"] for s in errors),None),
                "overdue_sources":len(late),"worst_overdue_seconds":max((s["overdue_seconds"] for s in late),default=0),
                "persistent_overdue_sources":(item["poll_health"]["persistent_overdue"] if "poll_health" in item
                    else sum(s["overdue_seconds"]>=max(900,s.get("coverage_target_seconds") or 0) for s in late)),
                "pending_batch":item["pending_batch"],"phase":item["progress"]["phase"],
                "provider_pause_until":item.get("provider_pause_until"),
                "provider_backoff_until":item.get("provider_backoff_until"),
                "awaiting_intake":item["intake_progress"]["pending"],
                "waiting_captions":item["intake_progress"].get("waiting_captions",0),
                "activity":_intake_activity(self.db,row,_poll_counts(row["counts"]),end,windows),
                **({"lifetime":{key:item[key] for key in ("intake_totals","intake_progress","acceptance")}}
                   if lifetime else {}),
            })
        return summaries

    def configure(self,actor: Actor,definition: ScheduleDefinition,*,expected_revision: int | None=None) -> dict:
        return run_inline(self.configure_steps(actor,definition,expected_revision=expected_revision),provider_reads=True)

    def configure_steps(self,actor: Actor,definition: ScheduleDefinition,*,expected_revision: int | None=None):
        self._owner(actor,definition.collection)
        profiles = {}
        if definition.kind=="youtube":
            from .youtube import CHANNEL_ID, YouTubeSettings, resolve_channels
            config=YouTubeSettings.model_validate(definition.settings,context={"resolve_channel_urls":True})
            if any(not CHANNEL_ID.fullmatch(channel.channel_id) for channel in config.channels):
                # Avoid network work for an unauthorized/stale configuration, and
                # bind the asynchronous lookup to the original connector generation.
                adapter=self.registry.get(definition.kind)
                if adapter is None or definition.initial_mode not in adapter.start_modes:
                    raise ValueError("unsupported connector or initial window")
                if not self.db.execute("SELECT 1 FROM collections WHERE id=?",(definition.collection,)).fetchone():
                    raise CoreError("unknown connector collection")
                if len(_json(definition.model_dump(mode="json")).encode())>MAX_CONFIG_BYTES:
                    raise ValueError("connector configuration exceeds budget")
                prior=self.db.execute("SELECT generation FROM connector_instances WHERE id=?",(definition.id,)).fetchone()
                generation=prior["generation"] if prior else None
                if prior:
                    row=self._row(definition.id)
                    pending=_poll_counts(row["counts"]).get("pending_configuration")
                    if expected_revision!=(pending["revision"] if pending else row["config_revision"]):
                        raise Conflict("connector revision changed; inspect before editing")
                elif expected_revision is not None:
                    raise Conflict("connector does not exist")
                settings, profiles=yield IO(lambda:resolve_channels(config))
                self._owner(actor,definition.collection)
                current=self.db.execute("SELECT generation FROM connector_instances WHERE id=?",(definition.id,)).fetchone()
                if (current["generation"] if current else None)!=generation:
                    raise Conflict("connector changed during channel lookup; inspect before editing")
                definition=definition.model_copy(update={"settings":settings})
        return self._configure(definition,expected_revision=expected_revision,profiles=profiles)

    def _configure(self,definition: ScheduleDefinition,*,expected_revision: int | None=None,
                   update_source_directory: bool=True, profiles: dict | None=None) -> dict:
        # Only called after authorization by configure or the single-author API.
        if not self.db.execute("SELECT 1 FROM collections WHERE id=?",(definition.collection,)).fetchone():
            raise CoreError("unknown connector collection")
        normalized,adapter,config=validate(definition,self.registry)
        if definition.kind in archive.PROVIDERS:
            for account in config.accounts:
                if account.initial_archive is not None:
                    account.initial_archive=archive.ArchiveOptions.model_validate(
                        self.archives.new_settings(definition.kind,account.initial_archive,_stamp(self.clock())))
                    if account.initial_mode not in (None,"from_now"):
                        raise ValueError("Historical archival requires live monitoring from now.")
                    account.initial_mode="from_now"
            normalized=normalized.model_copy(update={"settings":config.model_dump(mode="json")})
        incoming=normalized.model_dump(mode="json")
        if len(_json(incoming).encode())>MAX_CONFIG_BYTES:
            raise ValueError("connector configuration exceeds budget")
        stored=directory.strip_definition(incoming)
        normalized=ScheduleDefinition.model_validate(stored)
        encoded=_json(stored)
        watch=normalized.kind in ws.WATCH_KINDS
        scope=discovery_scope(normalized,adapter,config)
        now=_stamp(self.clock())
        prior=self.db.execute("SELECT * FROM connector_instances WHERE id=?",(normalized.id,)).fetchone()
        with self.db:
            if prior is None:
                if expected_revision is not None:
                    raise Conflict("connector does not exist")
                if self.db.execute("SELECT count(*) FROM connector_instances").fetchone()[0]>=MAX_INSTANCES:
                    raise CoreError("connector instance limit reached")
                # Configuration never starts external work without explicit resume.
                accounting={"page":{},"window":None}
                due=now
                if watch:
                    accounts=ws.initial_states(normalized,config,self.clock())
                    accounting.update(author_schedule=accounts,selected_author=None,
                                      intake_by_author={key:{} for key in accounts})
                    due=ws.schedule_due(config,accounts,self.clock())
                pacing_at=self.clock()
                old_limit=archive.quota_view(self.db,"twitter",pacing_at)["archive_limit"] if normalized.kind=="twitter" else None
                if normalized.kind in archive.PROVIDERS:
                    encoded=_json(archive.committed_definition(stored))
                self.db.execute("INSERT INTO connector_instances VALUES (?,?,?,?,?,1,0,?)",
                                (normalized.id,normalized.collection,uuid4().hex,encoded,scope,now))
                self.db.execute("INSERT INTO connector_runtime(instance_id,due_at,counts) VALUES (?,?,?)",
                                (normalized.id,due,_json(accounting)))
                if normalized.kind in archive.PROVIDERS:
                    self.archives.start_new(normalized,config,set(),now)
                directory.register_definition(self.db,incoming)
                if old_limit is not None:
                    archive.pacing_changed(self.db,"twitter",old_limit,pacing_at)
            else:
                if prior["collection"]!=normalized.collection:
                    raise Conflict("connector collection changed")
                if expected_revision is None:
                    raise Conflict("this collection already has a "+normalized.kind+" connector; edit the existing connector")
                row=self._row(normalized.id)
                accounting=_poll_counts(row["counts"])
                if accounting.get("deletion_pending"):
                    raise Conflict("connector deletion is awaiting cleanup")
                pending=accounting.get("pending_configuration")
                edit_revision=pending["revision"] if pending else row["config_revision"]
                if expected_revision!=edit_revision:
                    raise Conflict("connector revision changed; inspect before editing")
                if scope!=row["scope_digest"]:
                    raise Conflict("connector identity or discovery scope changed; delete the connector before recreating it")
                desired=pending["definition"] if pending else json.loads(row["definition"])
                if update_source_directory:
                    directory.register_definition(self.db,incoming)
                if stored!=desired:
                    # Validate author transitions now, but recompute runtime
                    # state at the checkpoint using the then-current cursors.
                    self._configuration_state(row,normalized,config,_poll_counts(row["counts"]))
                    accounting["pending_configuration"]={"definition":normalized.model_dump(mode="json"),
                        "revision":max(edit_revision,row["config_revision"])+1}
                    self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
                                    (_json(accounting),normalized.id))
            for locator, profile in (profiles or {}).items():
                directory.save_endpoint_profile(self.db, normalized.collection, "youtube", locator, profile)
        self._apply_pending_configuration(normalized.id)
        return self._view(self._row(normalized.id))

    def _monitoring_author_access(self,actor: Actor,collection: str) -> None:
        # Explicit trusted-listener-only authority, not an upgrade of bearer
        # capture credentials or an owner impersonation.
        if actor.id!="trusted-capture":
            self._owner(actor,collection)
        else:
            actor.require(collection,save=True)
            from docsrc.core.collections import require_collection_writable
            require_collection_writable(self.db,collection)

    def _author_definition(self,collection: str,kind: str,*,for_edit: bool):
        from .monitoring import author_adapter
        adapter=author_adapter(kind)
        instance_id=f"{collection}-{kind}"
        row=self.db.execute("""SELECT i.generation,i.enabled,i.config_revision,i.definition,r.counts
            FROM connector_instances i JOIN connector_runtime r ON r.instance_id=i.id
            WHERE i.id=? AND i.collection=?""",(instance_id,collection)).fetchone()
        pending=_poll_counts(row["counts"]).get("pending_configuration") if row else None
        definition=None
        if row:
            raw=pending["definition"] if pending else json.loads(row["definition"])
            # Only edits rebuild the whole watch list. Inspection joins the
            # selected author's canonical source fields in monitoring_author.
            definition=ScheduleDefinition.model_validate(directory.project_definition(self.db,raw) if for_edit else raw)
        rev=pending["revision"] if pending else row["config_revision"] if row else None
        return adapter,row,definition,rev,bool(pending)

    def monitoring_channel_steps(self,actor: Actor,collection: str,locator: str,edit: dict|None):
        from .youtube import CHANNEL_ID, channel_key, resolve_youtube_channel, youtube_channel_locator
        self._monitoring_author_access(actor,collection)
        target=youtube_channel_locator(locator)
        profiles={}
        if CHANNEL_ID.fullmatch(target):
            sid=target
        else:
            # Resolve aliases off the writer, also on save in case a handle
            # moved. The upsert checks the inspected ID and connector revision.
            from .monitoring import ChannelLookupFailed
            try:
                sid,profile=yield IO(lambda:resolve_youtube_channel(target))
            except CoreError as exc:
                raise ChannelLookupFailed("Docsrc could not resolve the YouTube channel. Check yt-dlp on the server and retry, or open the channel’s /channel/UC… URL.") from exc
            if profile:
                profiles[channel_key(sid)]=profile
        if edit is None:
            view=self.monitoring_author(actor,collection,"youtube",sid)
        else:
            view=self.save_monitoring_author(actor,collection,"youtube",sid,profiles=profiles,**edit)
        return {**view,"locator":channel_key(sid) if CHANNEL_ID.fullmatch(target) else target}

    def monitoring_author(self,actor: Actor,collection: str,kind: str,handle: str) -> dict:
        self._monitoring_author_access(actor,collection)
        adapter,row,definition,rev,queued=self._author_definition(collection,kind,for_edit=False)
        _,settings=classifier.settings(self.db,collection)
        row_source=directory.endpoint_source(self.db,collection,kind,adapter.key(handle))
        view=adapter.inspect(definition,handle,settings.defaults,row_source["research_priority"] if row_source else "standard")
        if row_source:
            view["account"].update(monitoring_reason=row_source["monitoring_reason"],
                research_priority=row_source["research_priority"],
                source_identity={"id":row_source["id"],"revision":row_source["revision"]})
        if not view["monitored"] and row_source is None:
            view["source_choices"]=directory.source_choices(self.db,collection)
        return {"schema":"AuthorMonitoring/v1","kind":kind,"collection":collection,
                "generation":row["generation"] if row else None,"revision":rev,"queued":queued,
                "classifier_enabled":settings.enabled,
                "connector_enabled":bool(row["enabled"]) if row else None,**view}

    def save_monitoring_author(self,actor: Actor,collection: str,kind: str,handle: str,
                               *,generation: str|None,revision: int|None,account: dict,profiles: dict|None=None) -> dict:
        self._monitoring_author_access(actor,collection)
        adapter,row,definition,rev,_=self._author_definition(collection,kind,for_edit=True)
        if generation!=(row["generation"] if row else None) or revision!=rev:
            raise ActionConflict("Monitoring settings changed. Reopen the editor to load the latest settings before saving.")
        desired=adapter.upsert(collection,definition,handle,account)
        result=self._configure(desired,expected_revision=rev,profiles=profiles)
        # First watch-list creation is explicitly requested via the popup.
        # Never resume an existing paused connector (which affects other authors).
        if row is None:
            self._control(self._row(result["id"]),result["revision"],enabled=True)
        return self.monitoring_author(actor,collection,kind,handle)

    def set_poll_tier(self,actor: Actor,collection: str,author_url: str,tier: PollTier, *,
                      generation: str,started_at: str,expected_tier: PollTier) -> dict:
        self._owner(actor,collection)
        row=self._row(f"{collection}-twitter")
        _,_,accounts,_=self._watch_state(row)
        key=ws.watch_key(author_url,"twitter")
        if (row["generation"]!=generation or key not in accounts
                or accounts[key]["created_at"]!=started_at):
            raise PollTierConflict("This watched author changed. Refresh before editing its tier.")
        pending=_poll_counts(row["counts"]).get("pending_configuration")
        desired=ScheduleDefinition.model_validate(pending["definition"] if pending else json.loads(row["definition"]))
        config=TwitterSettings.model_validate(desired.settings)
        for account,source in zip(config.accounts,desired.settings["accounts"],strict=True):
            if ws.member_key(account)!=key:
                continue
            if account.tier==tier:
                return self._view(row)
            if account.tier!=expected_tier:
                raise PollTierConflict("This author's polling tier changed elsewhere. Retry to apply your choice to the current settings.")
            if tier=="high" and config.priority_count>=config.priority_author_limit:
                raise PollTierConflict(f"The High tier limit of {config.priority_author_limit} has been reached. Move an author out of High or raise the limit in Connector settings.")
            source.update(poll_tier=tier,priority=tier=="high")
            return self._configure(desired,expected_revision=pending["revision"] if pending else row["config_revision"],
                                   update_source_directory=False)
        raise PollTierConflict("Removal of this author is already queued.")

    def _configuration_state(self,row,definition: ScheduleDefinition,config,accounting: dict) -> str | None:
        """Project changed settings without resetting established discovery windows."""
        if definition.kind not in ws.WATCH_KINDS:
            return row["due_at"]
        old_definition,old_config,accounts,selected=self._watch_state(row)
        attribution=accounting["intake_by_author"]
        accounts=ws.update_configuration(old_definition,old_config,definition,config,accounts,self.clock())
        accounting.update(author_schedule=accounts,selected_author=selected if selected in accounts else None,
                          intake_by_author={key:attribution.get(key,{}) for key in accounts})
        return ws.schedule_due(config,accounts,self.clock())

    def _apply_pending_configuration(self,instance_id: str) -> bool:
        row=self._row(instance_id)
        accounting=_poll_counts(row["counts"])
        pending=accounting.get("pending_configuration")
        if not pending:
            return False
        active=bool(row["lease_until"] and row["lease_until"]>_stamp(self.clock()))
        batch=self.db.execute("SELECT state FROM connector_batches WHERE instance_id=?",(instance_id,)).fetchone()
        definition,_,config=validate(ScheduleDefinition.model_validate(pending["definition"]),self.registry)
        definition=ScheduleDefinition.model_validate(directory.strip_definition(definition.model_dump(mode="json")))
        safe_during_poll=False
        if (active or batch) and definition.kind=="twitter" and isinstance(config,TwitterSettings):
            old,old_config,old_accounts,_=self._watch_state(row)
            desired=definition.model_dump(mode="json")
            committed=directory.strip_definition({**old.model_dump(mode="json"),
                                                   "settings":old_config.model_dump(mode="json")})
            # Appends and polling tier changes affect scheduling only. Compare
            # normalized discovery settings before preserving the live lease.
            for document in (committed,desired):
                document["settings"]["accounts"]=[{k:v for k,v in a.items() if k not in {"priority","poll_tier"}}
                    for a in document["settings"]["accounts"] if canonical_author(a["author_url"]) in old_accounts]
            safe_during_poll=desired==committed
        if (active or batch) and not safe_during_poll:
            return False
        from docsrc.core.collections import require_collection_writable
        require_collection_writable(self.db,row["collection"])
        previous_keys=set(accounting.get("author_schedule",{}))
        due=self._configuration_state(row,definition,config,accounting)
        if safe_during_poll:
            # Retain unchanged authors verbatim. The schedule update changes
            # cadence for edited authors while preserving their open windows.
            tiers={ws.member_key(a):a.tier for a in config.accounts}
            for author in old_config.accounts:
                key=ws.member_key(author)
                if author.tier==tiers[key]:
                    accounting["author_schedule"][key]=old_accounts[key]
            due=ws.schedule_due(config,accounting["author_schedule"],self.clock(),
                                pending=self._pending_sources(instance_id))
        accounting.pop("pending_configuration")
        accounting.pop("scheduler_error",None)
        pacing_at=self.clock()
        old_limit=archive.quota_view(self.db,"twitter",pacing_at)["archive_limit"] if definition.kind=="twitter" else None
        with self.db:
            self.db.execute("UPDATE connector_instances SET definition=?,config_revision=? WHERE id=?",
                            (_json(archive.committed_definition(definition.model_dump(mode="json"))),pending["revision"],instance_id))
            if definition.kind in archive.PROVIDERS:
                self.archives.remove_missing(instance_id,config)
                self.archives.start_new(definition,config,previous_keys,_stamp(pacing_at))
                if definition.kind=="twitter":
                    archive.wake_waiters(self.db,"twitter",pacing_at)
                    archive.wake_waiters(self.db,"twexapi",pacing_at)
            if active:
                # Keep the in-flight lease's original revision binding for
                # scheduling-only changes proven compatible above.
                accounting.setdefault("lease_configuration_revision",row["config_revision"])
                self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
                                (_json(accounting),instance_id))
            else:
                accounting.pop("lease_configuration_revision",None)
                self.db.execute("""UPDATE connector_runtime SET counts=?,due_at=?,lease_epoch=lease_epoch+1,lease_until=NULL
                                WHERE instance_id=?""",(_json(accounting),due,instance_id))
            if old_limit is not None:
                archive.pacing_changed(self.db,"twitter",old_limit,pacing_at)
        return True

    def _advance_control_revision(self,row) -> None:
        # Control operations fence active workers independently of edits.
        # Never reuse a token that already identified a different desired definition.
        accounting=_poll_counts(row["counts"])
        pending=accounting.get("pending_configuration")
        revision=max(row["config_revision"],pending["revision"] if pending else 0)+1
        if pending:
            pending["revision"]=revision+1
            self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(_json(accounting),row["id"]))
        self.db.execute("UPDATE connector_instances SET config_revision=? WHERE id=?",(revision,row["id"]))

    def control(self,actor: Actor,instance_id: str,expected_revision: int,*,enabled: bool,
                expected_generation: str | None = None) -> dict:
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if expected_generation is not None and expected_generation != row["generation"]:
            raise Conflict("connector generation changed")
        return self._control(row,expected_revision,enabled=enabled)

    def _control(self,row,expected_revision: int,*,enabled: bool) -> dict:
        instance_id=row["id"]
        if _poll_counts(row["counts"]).get("deletion_pending"):
            raise Conflict("connector deletion is awaiting cleanup")
        if type(expected_revision) is not int or expected_revision!=row["config_revision"]:
            raise Conflict("connector revision changed")
        now=self.clock()
        due=row["due_at"] if row["failure_count"] else _stamp(now)
        resumed=None
        if json.loads(row["definition"])["kind"] in ws.WATCH_KINDS:
            _,config,accounts,_=self._watch_state(row)
            if enabled and not row["enabled"]:
                for account in config.accounts:
                    if account.enabled:
                        ws.resume_schedule(accounts[ws.member_key(account)],now)
                resumed=accounts
            pending=self._pending_sources(instance_id)
            due=ws.schedule_due(config,accounts,self.clock(),pending=pending)
        with self.db:
            self._advance_control_revision(row)
            if resumed is not None:
                self.db.execute("""UPDATE connector_runtime SET counts=json_set(counts,'$.author_schedule',json(?))
                                   WHERE instance_id=?""",(json.dumps(resumed),instance_id))
            self.db.execute("UPDATE connector_instances SET enabled=? WHERE id=?",
                            (int(enabled),instance_id))
            self.db.execute("""UPDATE connector_runtime SET lease_epoch=lease_epoch+1,lease_until=NULL,
                              counts=json_remove(counts,'$.backend_leases'),due_at=? WHERE instance_id=?""",(due,instance_id))
        self._apply_pending_configuration(instance_id)
        return self._view(self._row(instance_id))

    def remove_source(self,actor: Actor,instance_id: str,expected_revision: int,generation: str,source: str) -> dict:
        """Apply a revision-fenced watch-list edit, deleting the final schedule."""
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        pending=_poll_counts(row["counts"]).get("pending_configuration")
        revision=pending["revision"] if pending else row["config_revision"]
        if generation!=row["generation"] or expected_revision!=revision:
            raise Conflict("connector changed; inspect before removing a monitored source")
        definition=ScheduleDefinition.model_validate(pending["definition"] if pending else json.loads(row["definition"]))
        if definition.kind not in ws.WATCH_KINDS:
            raise ValueError("source removal requires a watch list")
        key=ws.watch_key(source,definition.kind)
        settings=ws.settings(definition)
        accounts=[account for account in settings.accounts if ws.member_key(account)!=key]
        if len(accounts)==len(settings.accounts):
            raise Conflict("monitored source changed")
        if not accounts:
            return self.delete(actor,instance_id,revision,generation)
        # Endpoint metadata is directory-owned and survives removal.
        member_field="feeds" if definition.kind in ws.FEED_KINDS else "channels" if definition.kind=="youtube" else "accounts"
        updated=settings.model_dump(mode="json")
        updated[member_field]=[account.model_dump(mode="json") for account in accounts]
        return self._configure(definition.model_copy(update={"settings":updated}),expected_revision=revision,
                               update_source_directory=False)

    def delete(self,actor: Actor,instance_id: str,expected_revision: int,generation: str) -> dict:
        """Fence the schedule immediately and discard only its unsettled input."""
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        pending=_poll_counts(row["counts"]).get("pending_configuration")
        if (type(expected_revision) is not int or expected_revision not in
                {row["config_revision"],pending["revision"] if pending else row["config_revision"]}
                or generation!=row["generation"]):
            raise Conflict("connector revision or generation changed; inspect before deleting")
        # Intake requests, source versions, staging and observation evidence
        # are owned by the library, not the schedule. Do not delete them.
        now=self.clock()
        # Keep a durable scratch-cleanup record until its directory is gone.
        # The writer cannot interleave a poll continuation during these steps.
        with self.db:
            self.db.execute("UPDATE connector_instances SET enabled=0 WHERE id=?",(instance_id,))
            self.db.execute("""UPDATE connector_runtime SET lease_epoch=lease_epoch+1,lease_until=NULL,
                            counts=json_set(json_remove(counts,'$.pending_configuration','$.lease_configuration_revision'),
                                            '$.deletion_pending',1)
                            WHERE instance_id=?""",(instance_id,))
            self.db.execute("UPDATE connector_batches SET state='cleanup',plan='{}' WHERE instance_id=?",(instance_id,))
            classifier.cancel_pending(self.db,row["collection"],"connector-"+generation,now,reason="connector_deleted")
        recover_batches(self.library,instance_id=instance_id,now=now)
        return {"id":instance_id,"deleted":True}

    def discard_pending(self,actor: Actor,instance_id: str,expected_revision: int,digest: str) -> dict:
        """Explicitly discard unadmitted inputs; do not advance the cursor."""
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if row["enabled"] or row["lease_until"] is not None or row["config_revision"]!=expected_revision:
            raise Conflict("pause the connector and inspect its revision before discarding")
        self.library.recover()
        for batch in self.db.execute("SELECT * FROM connector_batches WHERE instance_id=? AND state='ready'",(instance_id,)):
            plan=json.loads(batch["plan"])
            if "buffered_for" not in plan and fingerprint(plan)==digest:
                break
        else:
            raise Conflict("pending connector batch changed")
        principal="connector-"+row["generation"]
        collection=row["collection"]
        entries=[]
        for entry in plan["items"]:
            if self.db.execute("SELECT 1 FROM connector_items WHERE instance_id=? AND item_key=?",
                               (instance_id,entry["item_key"])).fetchone():
                continue
            args=(principal,collection,entry["request_id"])
            if self.db.execute("SELECT 1 FROM acquisition_groups WHERE actor=? AND collection=? AND id=? AND completed_at IS NULL",args).fetchone():
                raise Conflict("finish the existing acquisition group first")
            request=self.db.execute("SELECT status,operation_id FROM requests WHERE actor=? AND collection=? AND id=?",args).fetchone()
            stage=self.db.execute("""SELECT c.state FROM stage_requests r JOIN stage_candidates c ON c.id=r.candidate_id
                                    WHERE r.actor=? AND r.collection=? AND r.id=?""",args).fetchone()
            if request and (request["operation_id"] or request["status"]=="pending"):
                raise Conflict("finish the existing save intent first")
            if stage and stage["state"] not in {"inbox","filtered","promoted","discarded"}:
                raise Conflict("finish the existing review first")
            if entry["kind"]=="suppressed":
                disposition="suppressed"
            else:
                disposition=request["status"] if request else ({"inbox":"staged"}.get(stage["state"],stage["state"]) if stage else "discarded")
            entries.append((instance_id,entry["item_key"],entry["binding"],entry["request_id"],
                            entry["admission"],disposition,entry["observed_at"],entry.get("post_type"),entry.get("source_key")))
        accounting=None
        if json.loads(row["definition"])["kind"] in ws.WATCH_KINDS:
            definition,config,accounts,selected=self._watch_state(row)
            accounting=_poll_counts(row["counts"])
            attribution=accounting["intake_by_author"]
            source=plan["author"]
            if source in accounts:
                counts=Counter(attribution.get(source,{}))
                counts.update(entry[5] for entry in entries)
                attribution[source]=dict(counts)
                accounts[source]["error_code"]="operator_discarded_pending"
            accounting.update(author_schedule=accounts,selected_author=selected,intake_by_author=attribution)
        with self.db:
            self.db.executemany("INSERT INTO connector_items VALUES (?,?,?,?,?,?,?,?,?)",entries)
            if accounting is not None:
                self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(_json(accounting),instance_id))
            classifier.cancel_pending(self.db,collection,principal,self.clock(),request_ids=[e["request_id"] for e in plan["items"]])
            self.db.execute("UPDATE connector_batches SET state='cleanup',plan='{}' WHERE work_id=?",(batch["work_id"],))
            # Explicit discard leaves the cursor unchanged. Its descendants
            # cannot be promoted without first accepting this page.
            if plan.get("author"):
                self.db.execute("""UPDATE connector_batches SET state='cleanup',plan='{}'
                    WHERE instance_id=? AND json_extract(plan,'$.buffered_for')=?""",(instance_id,plan["author"]))
            self._advance_control_revision(self._row(instance_id))
            self.db.execute("UPDATE connector_runtime SET error_code='operator_discarded_pending',lease_epoch=lease_epoch+1 WHERE instance_id=?",(instance_id,))
        recover_batches(self.library)
        self._apply_pending_configuration(instance_id)
        return self._view(self._row(instance_id))

    def due(self, *, backend=None, limit: int=1, collections: frozenset[str] | None = None, on_error=None) -> list[str]:
        # The idle provider gate equals its supplied clock instant. Use
        # one sample for both sides of the comparison; otherwise every
        # idle Twitter connector can be incorrectly considered paced.
        instant=self.clock()
        now=_stamp(instant)
        sql="""SELECT i.id FROM connector_instances i JOIN connector_runtime r
            ON r.instance_id=i.id WHERE i.enabled=1 AND r.due_at<=? AND (r.lease_until IS NULL OR r.lease_until<=? OR json_type(r.counts,'$.backend_leases')='object')
            AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)"""
        args: list = [now,now]
        if backend is not None:
            sql+=" AND json_extract(i.definition,'$.kind')=?"
            args.append(self.lanes[backend])
        if collections is not None:
            if not collections:
                return []
            sql+=" AND i.collection IN ("+",".join("?" for _ in collections)+")"
            args.extend(sorted(collections))
        results=[]
        twitter_candidates=[]
        backend_timing={}
        for candidate in self.db.execute(sql+" ORDER BY r.due_at,i.id",args).fetchall():
            row=self._row(candidate[0])
            try:
                kind=json.loads(row["definition"])["kind"]
                active=self._leases(row,now)
                if active and (backend is None or sum(l["backend"]==backend for l in active.values())
                               >=rate_limits.configuration(self.db,backend)["concurrency"]):
                    continue
                if kind not in ws.WATCH_KINDS:
                    if rate_limits.live_gate(self.db,kind,instant)>now and not self._pending_sources(row["id"]):
                        continue
                    results.append((row["due_at"],row["id"]))
                    continue
                _,config,accounts,_=self._watch_state(row)
                pending=self._pending_sources(row["id"])
                if backend is not None:
                    config,pending=self._for_backend(row["generation"],kind,backend,config,accounts,pending,active)
                key,_=self._backend_choice(kind,config,accounts,instant,pending,instance_id=row["id"],timings=backend_timing)
                if key is None:
                    continue
                if kind=="twitter":
                    twitter_candidates.append((ws.priority(config,accounts[key],instant,key),row["id"],row["due_at"]))
                else:
                    results.append((row["due_at"],row["id"]))
            except Exception as exc:
                if on_error is None:
                    raise
                on_error(row,"selection",exc)
        if twitter_candidates:
            _,id,due=min(twitter_candidates)
            results.append((due,id))
        return [id for _,id in sorted(results)[:limit]]

    @staticmethod
    def _leases(row,now):
        if not row["lease_until"] or row["lease_until"]<=now:
            return {}
        return {key:value for key,value in _poll_counts(row["counts"]).get("backend_leases",{}).items()
                if value["until"]>now}

    def _for_backend(self,generation,kind,backend,config,accounts,pending,active):
        adapter=self.registry[kind]
        choose=(adapter.backend_selector(config,self.library.installation.state)
                if len(backends(adapter))>1 else lambda account,state:backend)
        selected=[a for a in config.accounts if (key:=ws.member_key(a)) not in active
                  and not self.live_polls.busy(generation,key)
                  and ("twitter" if accounts[key].get("protected") else choose(a,accounts[key]))==backend]
        return (ws.select_accounts(config,selected),
                pending.intersection(ws.member_key(a) for a in selected))

    def _backend_choice(self,kind,config,accounts,instant,pending,*,instance_id,manual=False,requested=None,timings=None):
        timings={} if timings is None else timings
        current=_stamp(instant)
        eligible=[]
        waits=[]
        adapter=self.registry[kind]
        services=backends(adapter)
        if len(services)==1:
            provider=next(iter(services))
            if provider not in timings:
                timings[provider]=(rate_limits.live_gate(self.db,provider,instant),None)
            gate=timings[provider][0]
            key=requested or ws.choose(config,accounts,instant,manual=manual,pending=pending,paced=gate>current)
            return key,current if key in pending else gate
        choose=adapter.backend_selector(config,self.library.installation.state)
        checks=[]
        for account in config.accounts:
            key=ws.member_key(account)
            if requested and key!=requested:
                continue
            if accounts[key].get("protected") and not requested:
                due=accounts[key].get("privacy_due_at",current)
                if not manual and due<=current and (account.enabled or self.db.execute(
                        "SELECT 1 FROM connector_archives WHERE instance_id=? AND source_key=? AND status='running'",
                        (instance_id,key)).fetchone()):
                    checks.append((due,key))
                continue
            provider=choose(account,accounts[key])
            if provider not in timings:
                timings[provider]=(ts.provider_timing(self.db,instant,provider) if kind=="twitter"
                                   else (rate_limits.live_gate(self.db,provider,instant),None))
            gate,pause=timings[provider]
            if gate<=current or (key in pending and not pause):
                eligible.append(account)
            elif requested or account.enabled or key in pending:
                waits.append(gate)
        if checks and ts.provider_timing(self.db,instant,"twitter")[0]<=current:
            return min(checks)[1],current
        if requested:
            return requested, min(waits,default=current)
        selection=ws.select_accounts(config,eligible)
        key=ws.choose(selection,accounts,instant,manual=manual,
                      pending=pending.intersection(ws.member_key(a) for a in eligible))
        return key,current if key else min(waits,default=current)

    def _claim(self,actor: Actor,instance_id: str,expected_revision: int | None,expected_generation: str | None=None,
               *,author_key: str | None=None,verify=False,live_only=False,privacy_only=False) -> Lease:
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if (expected_revision is not None and expected_revision!=row["config_revision"]
                or expected_generation is not None and expected_generation!=row["generation"]):
            raise Conflict("connector revision or generation changed")
        definition,adapter,config=validate(ScheduleDefinition.model_validate_json(row["definition"]),self.registry)
        scope=discovery_scope(definition,adapter,config)
        if row["scope_digest"]!=scope or row["id"]!=definition.id:
            raise Conflict("connector identity or contract changed")
        now=self.clock()
        active=self._leases(row,_stamp(now))
        if row["lease_until"] and row["lease_until"]>_stamp(now) and not active:
            raise Conflict("connector lease is still active")
        accounting=_poll_counts(row["counts"])
        if not active:
            accounting.pop("lease_configuration_revision",None)
        accounting.pop("scheduler_error",None)
        watch=definition.kind in ws.WATCH_KINDS
        if watch:
            if author_key is not None and self.live_polls.busy(row["generation"],author_key):
                raise Conflict("source is already active")
            if author_key is None:
                raise CoreError("select an eligible source before polling")
            _,_,accounts,_=self._watch_state(row,live_only=live_only)
            services=backends(adapter)
            member=next(a for a in config.accounts if ws.member_key(a)==author_key)
            service=(adapter.backend_selector(config,self.library.installation.state)(member,accounts[author_key])
                     if len(services)>1 else next(iter(services)))
            if privacy_only:
                service="twitter"
            elif verify:
                service="twexapi"
            width=rate_limits.configuration(self.db,service)["concurrency"]
            if len(services)>1 or width>1 or active:
                if author_key in active or sum(l["backend"]==service for l in active.values())>=width:
                    raise Conflict("connector lease is still active")
                active[author_key]={"backend":service,"epoch":row["lease_epoch"]+1,"until":_stamp(now+timedelta(seconds=definition.budget.seconds))}
                accounting["backend_leases"]=active
            if privacy_only:
                # Lease the author without creating a poll window or moving a
                # checkpoint. The normal backend gets its own turn after release.
                slot=active[author_key]
                with self.db:
                    self.db.execute("UPDATE connector_runtime SET lease_epoch=?,lease_until=?,counts=? WHERE instance_id=?",
                        (slot["epoch"],max(l["until"] for l in active.values()),_json(accounting),instance_id))
                selected=definition.model_copy(update={"settings":ws.selected_settings(config,member)})
                return Lease(instance_id,row["generation"],row["config_revision"],slot["epoch"],
                             _parse(slot["until"]),now,now,None,selected,author_key,usage_lane="privacy")
            is_twex=False
            if definition.kind=="twitter" and author_key not in self._pending_sources(instance_id):
                # Reserve before yielding so a concurrent manual poll in
                # another collection cannot race the first transport call.
                is_twex=service=="twexapi"
                accounting["twex_request_at" if is_twex else "provider_request_at"]=_stamp(now)
            state=accounts[author_key]
            if definition.kind=="twitter":
                ts.repair_backfill(state,config.recovery_history_limit)
                retained=author_key in self._pending_sources(instance_id)
                window=state["counts"]["window"] or {}
                if (not retained and state.get("verification_tail") and state.get("window_begin")
                        and window.get("failed_head") and not window["pages"]
                        and _parse(state["window_begin"])<_parse(state["last_completed_end"])-ts.TIMELINE_OVERLAP):
                    # A first-page retry from before the split still targets
                    # the old floor. Keep real continuations and frozen intake.
                    state.update(window_begin=None,window_end=None)
                if is_twex and (verify or state.get("freshness_due") or state.get("catchup_due")) and state.get("window_begin") and not retained:
                    # No page of the failed head was frozen. Start the sample
                    # from the last completed watermark, never a continuation.
                    if not twitter_freshness.available(state,False,retry_head=True):
                        raise Conflict("Wait for the current live window before verifying freshness.")
                    state.update(window_begin=None,window_end=None)
                if state.get("window_begin") and not retained and (state["counts"]["window"] or {}).get("head_sample"):
                    # Interrupted before freezing a sample. Its attempt was
                    # already reserved; return to the original live watermark.
                    state.update(window_begin=None,window_end=None)
                ts.split_legacy_history(state,config.recovery_history_limit,pending=retained)
                if (is_twex and not retained and state.get("twex_resume") and state.get("window_begin")
                        and state["counts"]["window"].get("initial_backfill")):
                    ts.resume_paid_backfill(state)
            account=next(a for a in config.accounts if ws.member_key(a)==author_key)
            mode,days=ws.effective_initial(definition,account)
            accounting.update(state["counts"],author_schedule=accounts,selected_author=author_key)
            # Project only this author's runtime. The common lease and
            # generation stay attached to the original collection connector.
            row={**dict(row),**{k:state[k] for k in ws.RUNTIME_FIELDS},"created_at":state["created_at"]}
            definition=definition.model_copy(update={"settings":ws.selected_settings(config,account),
                "initial_mode":mode,"backfill_days":days,"interval_seconds":state["interval_seconds"]})
        if row["window_begin"]:
            begin,end=_parse(row["window_begin"]),_parse(row["window_end"])
        elif definition.kind=="twitter" and state.get("shared_head") and not row["last_completed_end"]:
            begin,end=_parse(state["shared_head"]),now
        elif row["last_completed_end"]:
            overlap = (timedelta(hours=config.overlap_hours) if isinstance(config, RedditSettings)
                       else ts.TIMELINE_OVERLAP if definition.kind=="twitter" else OVERLAP)
            begin,end=_parse(row["last_completed_end"])-overlap,now
        elif watch:
            begin,end=ws.initial_floor(definition,account,row["created_at"]),now
        else:
            cutoff=_parse(row["created_at"])
            days=definition.backfill_days if definition.initial_mode=="backfill" else 1 if definition.initial_mode=="available" else 0
            begin,end=cutoff-timedelta(days=days),now
        if end<begin or end>now or (row["last_completed_end"] and now<_parse(row["last_completed_end"])):
            raise CoreError("scheduler clock precedes the established collection window")
        initial_backfill=not row["last_completed_end"] and not (definition.kind=="twitter" and state.get("shared_head")) and (definition.initial_mode=="backfill" or
            definition.kind=="youtube" and watch and account.backfill_uploads is not None)
        # Keep open windows fixed through retries. X starts with the full
        # requested interval so the first pages can include the latest posts.
        if (not row["window_begin"] and not (definition.kind=="twitter" and initial_backfill)
                and end-begin>timedelta(days=90)):
            end=begin+timedelta(days=90)
        spot_check=verify or (definition.kind=="twitter" and is_twex and (state.get("freshness_due") or state.get("catchup_due")))
        tail=state.get("verification_tail") if spot_check else None
        if tail:
            begin,end=_parse(tail["begin"]),_parse(tail["end"])
        elif spot_check:
            # Include late arrivals from before the last completed check. The
            # page cap is enforced independently of the publication cutoff.
            begin=max(_parse(state.get("shared_head") or state["created_at"]),min(begin,now-timedelta(days=7)))
            end=now
            state.setdefault("freshness",{})["attempted_at"]=_stamp(now)
        elif definition.kind=="twitter" and not row["window_begin"] and state.get("freshness_catchup"):
            begin=min(begin,_parse(state["freshness_catchup"]))
        elif (definition.kind=="twitter" and not is_twex and not row["window_begin"]
              and (empty_since:=state.get("freshness",{}).get("empty_since"))):
            # An empty Fx response may hide posts for a few polls. Let a
            # recovered free page fill those hours while verification waits.
            begin=min(begin,max(_parse(empty_since),now-timedelta(days=1)))
        if definition.kind=="twitter" and not row["window_begin"] and state.get("shared_head"):
            begin=max(begin,_parse(state["shared_head"]))
        deadline=now+timedelta(seconds=definition.budget.seconds)
        epoch=row["lease_epoch"]+1
        if not row["window_begin"]:
            reconcile=(definition.kind=="twitter" and state.get("verify_due") and
                       state.get("verify_since") and is_twex and row["last_completed_end"] and
                       not twex.status(self.library.installation.state).get("exhausted") and
                       not self.archives.recovering(instance_id,author_key))
            if reconcile:
                # Replay only after a fresh live scan. Keep the live high-water
                # mark fixed even when a recovery scan takes multiple leases.
                begin=_parse(state["verify_since"])
                end=_parse(state.get("verify_split",state["verify_until"]))
            accounting["window"]={"begin":_stamp(begin),"end":_stamp(end),"pages":0,"counts":{},
                "initial_backfill":initial_backfill}
            if spot_check:
                window=accounting["window"]
                window.update(spot_check=True,head_sample=True,manual_check=verify)
                if tail:
                    # Keep this cursor out of the ordinary live checkpoint.
                    # Each paid page owns one lease and its own durable batch.
                    restart=tail.get("failed") or twitter_freshness.at_limit(tail,config.catchup_limit(account))
                    window.update(catchup=True,pages=tail["cursor"]["pages"],
                        catchup_used=1 if restart else tail["used"]+1,
                        manual_check=verify or (not restart and tail["manual"]))
                else:
                    anchor=_parse(row["last_completed_end"])
                    if previous:=state.get("discovery",{}).get("latest_published_at"):
                        anchor=min(_parse(previous),anchor)
                        window["catchup_start"]=_stamp(max(begin,anchor-ts.TIMELINE_OVERLAP))
                    window["gap_begin"]=_stamp(max(begin,anchor))
            elif definition.kind=="twitter" and state.get("freshness_catchup") and not reconcile:
                accounting["window"]["freshness_catchup"]=True
            if reconcile:
                accounting["window"]["reconcile"]=True
            elif (definition.kind=="twitter" and (retry:=state.get("history_retry"))
                  and retry.get("live_due") and not retry.get("blocked")
                  and ((is_twex and not twex.status(self.library.installation.state).get("exhausted"))
                       or (retry.get("free_resume") and not config.uses_twex(account)))):
                # Yield between history pages. The live watermark stays at the head.
                begin,end=_parse(retry["begin"]),_parse(retry["end"])
                row["cursor"]=_json(retry.get("cursor") or ts.reset_cursor(json.loads(row["cursor"])))
                state["cursor"]=row["cursor"]
                accounting["window"]={"begin":retry["begin"],"end":retry["end"],"pages":retry["pages"],
                    "counts":retry["counts"],"initial_backfill":True,"history_retry":True}
                if retry.get("reached_at"):
                    accounting["window"]["reached_at"]=retry["reached_at"]
        elif accounting["window"] is None:
            raise IntegrityError("open connector window lacks accounting")
        if watch:
            accounts[author_key].update(window_begin=_stamp(begin),window_end=_stamp(end),last_attempt=_stamp(now),
                counts={"page":accounting["page"],"window":accounting["window"]})
        reason,priority=directory.profile_for_definition(self.db,definition.model_dump(mode="json"),author_key)
        with self.db:
            changed=self.db.execute("""UPDATE connector_runtime SET lease_epoch=?,lease_until=?,last_attempt=?,
                window_begin=?,window_end=?,counts=?,cursor=?,last_completed_end=?,last_success=?,failure_count=?,coverage=?,error_code=?
                WHERE instance_id=? AND lease_epoch=?
                AND (lease_until IS NULL OR lease_until<=? OR ?)
                AND EXISTS (SELECT 1 FROM connector_instances i WHERE i.id=? AND i.config_revision=?)""",
                (epoch,max([_stamp(deadline),*(l["until"] for l in active.values())]),_stamp(now),_stamp(begin),_stamp(end),_json(accounting),row["cursor"],
                 row["last_completed_end"],row["last_success"],row["failure_count"],row["coverage"],row["error_code"],
                 instance_id,row["lease_epoch"],_stamp(now),int(bool(self._leases(row,_stamp(now)))),instance_id,row["config_revision"])).rowcount
            if changed!=1:
                raise LeaseLost("connector lease changed")
        catchup=bool(accounting["window"].get("catchup"))
        position=(state["verification_tail"]["cursor"] if catchup else
                  json.loads(row["cursor"]) if row["cursor"] is not None else None)
        return Lease(instance_id,row["generation"],row["config_revision"],epoch,deadline,begin,end,
                     position,definition,author_key,reason,catchup=catchup,
                     research_priority=priority,page=accounting["window"]["pages"]+1,reconcile=accounting["window"].get("reconcile",False),
                     history_retry=accounting["window"].get("history_retry",False),
                     spot_check=bool(accounting["window"].get("head_sample")),
                     usage_lane=("history" if accounting["window"].get("initial_backfill") or accounting["window"].get("reconcile")
                                 else "adaptive" if definition.kind=="twitter" and config.adaptive(account) else "live"),
                     free_timeline=definition.kind=="twitter" and config.adaptive(account)
                                   and not state.get("adaptive_paid") and not spot_check)

    @staticmethod
    def _lease_revision_matches(row,lease: Lease) -> bool:
        return (row["config_revision"]==lease.revision or
                _poll_counts(row["counts"]).get("lease_configuration_revision")==lease.revision)

    def _fence(self,lease: Lease, *, deadline: bool=True) -> None:
        try:
            row=self._row(lease.instance_id)
        except CoreError as exc:
            raise LeaseLost("connector was removed") from exc
        root=_poll_counts(row["counts"])
        lanes=root.get("backend_leases")
        epoch=lanes.get(lease.author_key,{}).get("epoch") if lanes else row["lease_epoch"]
        if (row["generation"]!=lease.generation or epoch!=lease.epoch
                or not self._lease_revision_matches(row,lease) or row["lease_until"] is None):
            raise LeaseLost("connector lease or configuration changed")
        if deadline and self.clock()>=lease.deadline:
            raise BudgetExceeded("connector lease deadline exceeded")
        if lanes and root["selected_author"]!=lease.author_key:
            # Only the writer switches the legacy projection. Author windows
            # and their frozen batches remain independent between IO yields.
            state=root["author_schedule"][lease.author_key]
            root.update(state["counts"],selected_author=lease.author_key)
            commit=not self.db.in_transaction
            self.db.execute("""UPDATE connector_runtime SET cursor=?,window_begin=?,window_end=?,
                last_completed_end=?,last_attempt=?,last_success=?,failure_count=?,coverage=?,error_code=?,counts=?
                WHERE instance_id=?""",(state["cursor"],state["window_begin"],state["window_end"],
                state["last_completed_end"],state["last_attempt"],state["last_success"],state["failure_count"],
                state["coverage"],state["error_code"],_json(root),lease.instance_id))
            if commit:
                self.db.commit()

    def _binding(self,item: Discovery) -> str:
        if item.revision_evidence is not None:
            assets=(*item.input.assets,*item.input.observation_assets) if isinstance(item.input,DocumentPacket) else (*item.input.evidence,*item.input.observation_assets)
            if not any(a.digest==item.revision_evidence for a in assets):
                raise ValueError("discovery revision evidence is not in its exact artifacts")
            content=item.revision_evidence
        elif isinstance(item.input,DocumentPacket):
            content=packet_fingerprint(item.input)
        else:
            body,_=encode_request(item.input)
            body.pop("observation_assets")
            content=fingerprint(body)
        return fingerprint({"identity":asdict(item.identity),"metadata":item.metadata.record(include_origins=False),
                            "change":item.change,"content":content})

    def _discovery_io(self,lease: Lease,work: Callable) -> IO:
        self._fence(lease)
        return IO(lease.live.wrap(work),deadline=time.monotonic()+(lease.deadline-self.clock()).total_seconds(),
                  connector_generation=lease.generation)

    def _backfill_io(self,lease,adapter,config,context,mutate) -> IO:
        # Keep discovery and optional enrichment in one shutdown-checkpoint
        # step. Only the writer checks receipts and suppression.
        def discover():
            result=adapter.poll(config,context)
            enrich=mutate(lambda:self._twitter_enrichment(lease,result,context.fetch))
            return enrich() if enrich else result
        return replace(self._discovery_io(lease,discover),archive_checkpoint=True)

    def _twitter_enrichment(self,lease: Lease,result: PollResult,get: Fetcher):
        """Select eligible inputs on the writer, then enrich on the discovery worker."""
        self._fence(lease)
        from docsrc.acquisition.x_article import request_article

        fresh=[index for index,item in enumerate(result.items)
            if isinstance(item.input,AcquisitionRequest)
            and not self.db.execute("SELECT 1 FROM connector_items WHERE instance_id=? AND item_key=?",
                (lease.instance_id,fingerprint([item.provider_item_id,item.revision_key]))).fetchone()
            and not suppressed(self.db,lease.definition.collection,[item.identity])]
        if not fresh:
            return None

        def enrich():
            replies,articles={},{}
            items=list(result.items)
            for index in fresh:
                item=items[index]
                try:
                    if request_article(item.input)[0]:
                        value=enrich_article_observation(item.input,get,articles)
                    elif item.resolved_policy is None or item.resolved_policy.archive!="all" or item.resolved_policy.admission=="review":
                        value=enrich_reply_observation(item.input,get,replies)
                    else:
                        continue
                except PollBudgetExceeded:
                    break
                except HTTPError as error:
                    if error.code==429:break
                    continue
                except (OSError,ValueError,TypeError,AttributeError,OverflowError):
                    continue
                if value is not item.input:
                    items[index]=replace(item,input=value)
            return replace(result,items=tuple(items))

        return enrich

    def _subscriber_observations(self,lease: Lease,result: PollResult,adapter,publication,get: Fetcher):
        # A fresh subscriber revision may upgrade a known public preview.
        # Replay uses only the original RSS evidence, never another paid-body request.
        fresh=[index for index,item in enumerate(result.items) if item.change=="upsert"
            and not self.db.execute("SELECT 1 FROM connector_items WHERE instance_id=? AND item_key=?",
                (lease.instance_id,rss_receipt_key(lease.author_key,
                    fingerprint([item.provider_item_id,item.revision_key])))).fetchone()]
        if not fresh:
            return result
        def enrich():
            items=list(result.items)
            for index in fresh:
                items[index]=adapter.acquire_subscriber(items[index],publication,get)
            return replace(result,items=tuple(items))
        return (yield self._discovery_io(lease,enrich))

    def _public_archive_observations(self,lease,result,adapter,publication,get,indices):
        # Already settled RSS revisions do not need another anonymous API
        # request merely because the current accepted body has changed.
        fresh={index for index in indices if not self.db.execute(
            "SELECT 1 FROM connector_items WHERE instance_id=? AND item_key=?",
            (lease.instance_id,rss_receipt_key(lease.author_key,
                fingerprint([result.items[index].provider_item_id,result.items[index].revision_key])))).fetchone()}
        if not fresh:
            return result,()
        def enrich():
            items=[]
            unavailable=[]
            for index,item in enumerate(result.items):
                if index in fresh:
                    update=adapter.acquire_article(item,publication,get,public_only=True)
                    if update is None:
                        unavailable.append(item)
                        continue
                    item=update
                items.append(item)
            return replace(result,items=tuple(items)),tuple(unavailable)
        return (yield self._discovery_io(lease,enrich))

    def freeze_recovery_page(self,adapter,state,items):
        """Snapshot source policy once for the page, before processing any items."""
        definition,account=adapter.definition,adapter.account
        key=ws.member_key(account)
        row=self._row(definition.id)
        revision,config=classifier.settings(self.db,definition.collection)
        plan=state["admission_plan"]={"policies":{},"replayed":0,
            "classifier":{"revision":revision,"config":config.model_dump(mode="json")}}
        reason,priority=directory.profile_for_definition(self.db,definition.model_dump(mode="json"),key)
        context=RecoveryAdmission(definition.id,row["generation"],definition,key,reason)
        policy=account.resolve_policy(definition.resolve_policy(config.defaults,priority))
        for item,pending in items:
            discovery=Discovery(item.identity.external_id,item.revision,self.clock(),item.identity,item.metadata,
                account.admission or definition.admission_default or AdmissionPolicy.STAGE,item.request,
                revision_evidence=item.revision,resolved_policy=policy,
                monitoring_reason=account.monitoring_reason,author_key=key,post_type=pending["post_type"],
                discovery_context=account.discovery_context.classifier_context() if account.discovery_context else None)
            entry,_,snapshot=self._admission_entry(context,discovery,pending["item_key"],self._binding(discovery),config,account)
            plan["policies"][entry["policy_key"]]=snapshot
            # Share the item ledger with live polling, but isolate an interrupted
            # assessment from subsequently discovered evidence for the same post.
            entry["request_id"]=entry["request_id"][:-64]+fingerprint([adapter.actor.id,pending["request_id"],entry["item_key"]])
            pending["admission"]=entry

    def _article_admission(self,row,state,adapter,packet):
        """Use the feed policy and single-byline override for verified archive articles."""
        account=adapter.publication
        pending=state["pending"][0]
        definition=adapter.definition
        revision,config=classifier.settings(self.db,definition.collection)
        reason,priority=directory.profile_for_definition(self.db,definition.model_dump(mode="json"),row["source_key"])
        policy=account.resolve_policy(definition.resolve_policy(config.defaults,priority))
        admission=account.admission or definition.admission_default or AdmissionPolicy.STAGE
        if len(packet.metadata.authors)==1:
            name=packet.metadata.authors[0].strip().casefold()
            legacy=account.author_policies.get(name)
            admission=legacy or admission
            policy=policy.resolve(account.author_overrides.get(name) or legacy_override(legacy))
        context=RecoveryAdmission(row["instance_id"],row["generation"],definition,row["source_key"],reason)
        revision_key=packet_fingerprint(packet)
        item=Discovery(str(pending["id"]),revision_key,self.clock(),packet.identity,packet.metadata,
                       admission,packet,resolved_policy=policy,author_key=row["source_key"])
        key=fingerprint(["substack-archive",row["source_key"],pending["id"],revision_key])
        entry,_,snapshot=self._admission_entry(context,item,key,self._binding(item),config,account)
        if pending.get("admission"):
            if pending["admission"]["binding"]!=entry["binding"]:
                raise Conflict("Article changed during intake. Resolve the pending article before continuing.")
            return
        state["admission_plan"]={"policies":{entry["policy_key"]:snapshot},"replayed":0,
            "classifier":{"revision":revision,"config":config.model_dump(mode="json")}}
        pending["admission"]=entry
        with self.db:
            self.db.execute("UPDATE connector_archives SET state=? WHERE job_id=? AND revision=?",
                            (_json(state),row["job_id"],row["revision"]))

    def admit_recovered(self,row,state,adapter,result,live,mutate):
        """Use the archive fence and already acquired packet. Never claim a polling window."""
        def fence(**_):
            if not self.archives.matches(row):
                raise LeaseLost("Archive changed during recovery.")
            self.library.require_promotion_fence(row["collection"])
        fence()
        article=adapter.definition.kind=="substack"
        pending=state["pending"][0]
        if article:
            packet=result[1]
            self._article_admission(row,state,adapter,packet)
            entry={**pending["admission"],"kind":"packet","packet":encode_packets((packet,))[0][0]}
        else:
            if adapter._existing(state):
                return
            packet=adapter.typed_packet(pending,result[1])
            entry={**pending["admission"],"kind":"request","request":pending["request"]}
        plan={**state["admission_plan"],"items":[entry]}
        context=RecoveryAdmission(row["instance_id"],row["generation"],adapter.definition,row["source_key"],live=live)
        actor=Actor("connector-"+row["generation"],frozenset({row["collection"]}),can_save=True,can_stage=True)
        counts,_=yield from self._admit_items(context,actor,plan,lambda _:packet,mutate,fence,
            classify_load=None if article else lambda _:adapter.pending_request(pending))
        disposition=next(k for k,n in counts.items() if n)
        if article:
            if disposition in ("saved","duplicate"):
                source=self.library._document(row["collection"],packet.identity)
                if source is not None:
                    adapter.bind(source,pending)
            adapter.settle(state,disposition)
            return
        if result[0]=="focal_packet" and disposition=="saved":
            state["focal_only"]=state.get("focal_only",0)+1
        adapter._settle(state,disposition)

    def _admission_entry(self,lease,item,key,binding,classification_config,account):
        admission=item.admission if item.change=="upsert" else AdmissionPolicy.STAGE
        policy=item.resolved_policy or classification_config.defaults.resolve(legacy_override(admission))
        if item.change!="upsert":
            policy=policy.model_copy(update={"admission":"review"})
        origin={"discovery_context":item.discovery_context} if item.discovery_context else {}
        policy_snapshot={"policy":policy.model_dump(mode="json"),"monitoring_reason":lease.monitoring_reason if lease.monitoring_reason is not None else item.monitoring_reason,**origin}
        policy_key=fingerprint(policy_snapshot)
        # Provider-derived labels are prospective intake metadata, not a
        # change to previously observed immutable provider revisions.
        value=item.input
        if item.intake_metadata is not None:
            value=replace(value,metadata=item.intake_metadata)
        if item.intake_tags:
            if isinstance(value,DocumentPacket):
                value=replace(value,metadata=replace(value.metadata,tags=(*value.metadata.tags,*item.intake_tags),
                              automated_tags=(*value.metadata.automated_tags,*item.intake_tags)))
            else:
                value=replace(value,tags=(*value.tags,*item.intake_tags),
                              automated_tags=(*value.automated_tags,*item.intake_tags))
        if isinstance(value,AcquisitionRequest):
            profile=validate_request(value)
            # Automatic retrieval only accepts single-output URL requests.
            if value.file is not None or value.vision_model is not None or profile in MULTI_PROFILES:
                raise ValueError("unsupported recurring locator acquisition profile")
        # Keep the same item key and frozen request IDs on retries.
        # New author-scoped receipts retain attribution without another table.
        prefix="poll-"+(lease.author_key.rsplit("/",1)[-1]+"-" if lease.author_key and lease.definition.kind not in ws.FEED_KINDS else "")
        if lease.author_key and item.post_type:prefix+=item.post_type+"-"
        attempt=0
        if lease.definition.kind=="youtube":
            from .youtube import retry_attempt
            attempt=retry_attempt(lease.cursor,item.provider_item_id)
        request_key=[lease.generation,key] if not attempt else [lease.generation,key,"caption_retry",attempt]
        entry={"item_key":key,"binding":binding,
                        "request_id":prefix+fingerprint(request_key),
                        "identity":asdict(item.identity),"admission":admission.value,
                        "author_key":item.author_key if lease.definition.kind in ws.FEED_KINDS else item.author_key or lease.author_key,"post_type":item.post_type,
                        **({"source_key":lease.author_key} if lease.definition.kind in ws.FEED_KINDS or
                           lease.definition.kind=="reddit" else {}),"metadata":(item.intake_metadata or item.metadata).record(),
                        "policy_key":policy_key,"observed_at":_stamp(item.observed_at),
                        **({"reply_criteria":account.reply_criteria} if lease.definition.kind=="twitter" and item.post_type=="reply" else {}),
                        **origin}
        return entry,value,policy_snapshot

    def _freeze(self,lease: Lease,result: PollResult,*,classification: tuple[int,ClassifierSettings]|None=None,
                after: str|None=None,queued: Mapping[str,str]|None=None) -> dict:
        self._fence(lease)
        collection=lease.definition.collection
        require_no_deletion(self.db,collection)
        if (result.coverage not in {"complete_window","provider_window","continuation"}
                or len(result.items)>lease.definition.budget.items):
            raise ValueError("invalid connector result")
        if len(_json(result.next_cursor).encode())>MAX_CURSOR_BYTES:
            raise BudgetExceeded("connector cursor exceeds budget")
        if result.coverage=="continuation" and _json(result.next_cursor)==_json(lease.cursor):
            raise ValueError("continuation cursor did not advance")
        entries=[]
        blobs={}
        seen=set()
        replayed=0
        revision,classification_config=classification or classifier.settings(self.db,lease.definition.collection)
        policies={}
        activity=0
        activity_start=late_before=None
        fresh=set()
        late=0
        account=None
        hours=Counter()
        recent=0
        if lease.author_key is not None:
            state=_poll_counts(self._row(lease.instance_id)["counts"])["author_schedule"][lease.author_key]
            account=ws.settings(lease.definition).accounts[0]
            activity_start=late_before=ws.activity_start(lease.definition,account,state)
            # A failed FxTwitter head leaves the successful watermark frozen.
            # Only count posts that predate an actual missed polling opportunity.
            if lease.spot_check and (failed:=state.get("freshness",{}).get("last_failed_head")):
                late_before=max(activity_start,_parse(failed))
        for item in result.items:
            key=fingerprint([item.provider_item_id,item.revision_key])
            if lease.definition.kind in ws.FEED_KINDS:
                if lease.author_key is None:
                    raise IntegrityError("RSS poll has no selected feed")
                key=rss_receipt_key(lease.author_key,key)
            if key in seen:
                raise ValueError("duplicate item revision in connector batch")
            seen.add(key)
            binding=self._binding(item)
            if queued and key in queued:
                if queued[key]!=binding:
                    raise Conflict("buffered revision binds different immutable content")
                replayed+=1
                continue
            prior=self.db.execute("SELECT binding,post_type FROM connector_items WHERE instance_id=? AND item_key=?",
                                  (lease.instance_id,key)).fetchone()
            if prior:
                if prior["binding"]!=binding:
                    raise Conflict("provider revision key binds different immutable content")
                if item.post_type and prior["post_type"]!=item.post_type:
                    if prior["post_type"] is not None:raise Conflict("provider revision changed focal post type")
                    with self.db:
                        self._fence(lease)
                        self.db.execute("UPDATE connector_items SET post_type=? WHERE instance_id=? AND item_key=?",
                                        (item.post_type,lease.instance_id,key))
                replayed+=1
                continue
            first_seen=isinstance(result,TwitterPage) and item.provider_item_id not in fresh
            if first_seen:
                fresh.add(item.provider_item_id)
            if activity_start is not None and item.metadata.published_at:
                date=(rss_publication_date(item.metadata.published_at) if lease.definition.kind in ws.FEED_KINDS
                      else datetime.fromisoformat(item.metadata.published_at))
                if (first_seen and date and date.utcoffset() is not None and date<late_before
                        and item.provider_item_id not in state.get("freshness",{}).get("recent_ids",())):
                    late+=1
                if date is not None and date.utcoffset() is not None and activity_start<=date<lease.end:
                    if not isinstance(result,TwitterPage):
                        activity+=1
                    elif first_seen:
                        activity+=1
                        hours[str(date.astimezone(timezone.utc).hour)]+=1
                        recent+=int(date>=lease.end-timedelta(hours=1))
            entry,value,policy_snapshot=self._admission_entry(lease,item,key,binding,classification_config,account)
            if lease.definition.kind=="twitter" and account and account.download_articles:
                entry["download_articles"]=True
            policy_key=entry["policy_key"]
            if (request_revoked(self.db,"connector-"+lease.generation,collection,entry["request_id"])
                    or self._suppressed(collection,entry,value)):
                entries.append(suppressed_entry(entry))
                continue
            if isinstance(value,DocumentPacket):
                plan,parts=encode_packets((value,))
                payload={"kind":"packet","packet":plan[0]}
            else:
                plan,parts=encode_request(value)
                payload={"kind":"request","request":plan}
            blobs.update(parts)
            policies.setdefault(policy_key,policy_snapshot)
            entries.append({**entry,**payload})
        size=sum(map(len,blobs.values()))
        plan={"items":entries,"cursor":result.next_cursor,"coverage":result.coverage,"replayed":replayed,
              "classifier":{"revision":revision,"config":classification_config.model_dump(mode="json")},
              "policies":policies}
        if lease.author_key is not None:
            plan.update(author=lease.author_key,activity=activity)
        latest=oldest=None
        for item in result.items:
            if item.metadata.published_at:
                try:
                    date=_parse(item.metadata.published_at)
                    if date.utcoffset() is not None:
                        published=_stamp(date)
                        latest=max(latest or published,published)
                        oldest=min(oldest or published,published)
                except ValueError:
                    pass
        if lease.reconcile or lease.definition.initial_mode=="backfill" or lease.definition.kind=="youtube":
            plan["backfill_reached"]=oldest
        if isinstance(result,TwitterPage):
            if result.listing_backend:
                plan["listing_backend"]="twitter" if result.listing_backend=="fxtwitter" else result.listing_backend
            if lease.definition.initial_mode=="backfill":
                plan["backfill_page"]={"has_older":result.has_older,"oldest":plan["backfill_reached"]}
            if result.live_page:
                plan["live_page"]=result.live_page
            plan["scanned"]=result.scanned
            plan["page_signature"]=result.signature
            plan["late"]=late
            plan["twitter_sample"]={"capacity":result.capacity_sample,"hours":dict(hours),
                                    "recent":recent,"new":len(fresh)}
        if after:
            # The unique ready slot for the actual author belongs to the
            # head. Each predecessor can have exactly one frozen successor.
            plan.update(author="after:"+after,buffered_for=lease.author_key)
        encoded=_json(plan)
        if size>MAX_BATCH_BYTES or len(encoded.encode())>8*1024*1024:
            raise BudgetExceeded("connector prepared batch exceeds budget")
        total=self.db.execute("SELECT coalesce(sum(size),0) FROM connector_batches").fetchone()[0]
        if total+size>2*MAX_BATCH_BYTES or shutil.disk_usage(self.library.installation.work).free<size+16*1024**2:
            raise BudgetExceeded("connector private storage capacity exceeded")
        work_id="connector-"+uuid4().hex
        work=self.library.installation.work/work_id
        if os.path.lexists(work):
            raise IntegrityError("connector scratch path already exists")
        with self.db:
            self._fence(lease)
            self.db.execute("INSERT INTO connector_batches VALUES (?,?,'writing',?,?)",
                            (lease.instance_id,work_id,encoded,size))
        work.mkdir(mode=0o700)
        fsync_dir(work.parent)
        for digest,data in blobs.items():
            write_new(work/digest,data)
        # Validated discovery is recorded with the durable ready batch,
        # even if admission subsequently blocks.
        with self.db:
            self._fence(lease)
            accounting=_poll_counts(self._row(lease.instance_id)["counts"])
            target=accounting["author_schedule"][lease.author_key] if lease.author_key else accounting
            if result.feed_title and lease.author_key and lease.definition.kind in {"rss", "substack", "youtube"}:
                directory.save_endpoint_profile(self.db, lease.definition.collection, lease.definition.kind,
                                                lease.author_key, {"display_name": result.feed_title}, from_feed=True)
            # Record the validated head even for an empty poll or blocked
            # intake. Oldest-first adapters reach the head on their last page.
            # Use the scan cutoff so retrying a frozen window cannot move it.
            if (not after and not lease.catchup and lease.usage_lane!="history" and
                    (result.coverage!="continuation" or
                     lease.page==1 and getattr(self.registry[lease.definition.kind],"newest_first",False))):
                target["live_checked_at"]=_stamp(lease.end)
            if isinstance(result,TwitterPage):
                if lease.author_key and result.display_name:
                    # Historical pages can fill a gap, never roll back the current public name.
                    head = lease.page == 1 and not lease.catchup and not lease.reconcile and lease.usage_lane != "history"
                    if head or not self.db.execute("""SELECT 1 FROM endpoint_profiles
                            WHERE collection=? AND platform='twitter' AND locator=?""",
                            (lease.definition.collection, lease.author_key)).fetchone():
                        directory.save_endpoint_profile(self.db, lease.definition.collection, "twitter",
                                                        lease.author_key, {"display_name": result.display_name}, from_feed=True)
                if lease.spot_check:
                    twitter_bulk.preserve_history(accounting,lease.author_key)
                if lease.catchup:
                    twitter_freshness.observe_catchup(target,result,late)
                elif lease.usage_lane!="history":
                    cached=self.twitter_counts(lease.definition.collection) if self.twitter_counts else {}
                    if lease.author_key in cached:
                        target["statuses_count"]=cached[lease.author_key]
                    if lease.page==1 and result.eligible_times:
                        target.pop("privacy_unknown",None)
                        target.pop("profile_check_after",None)
                    twitter_freshness.observe(target,accounting["window"],result,cached.get(lease.author_key),
                        self.clock(),late=late)
                else:
                    twitter_freshness.add_history(target.setdefault("freshness",{}),result.eligible_times)
                twitter_health.record_efficiency(accounting,self.clock(),pages=1,new_posts=len(fresh),
                                                 usable=result.usable)
            # Compare the live head against the prior discovery before advancing it.
            discovery=target.setdefault("discovery",{})
            if latest and latest>(discovery.get("latest_published_at") or ""):
                discovery["latest_published_at"]=latest
                if isinstance(result,TwitterPage):
                    discovery.update(latest_observed_at=_stamp(self.clock()),
                        latest_origin="verification" if lease.spot_check else "gap" if lease.reconcile
                        else "history" if lease.usage_lane=="history" else "live")
            if entries:
                discovery["last_new_at"]=_stamp(self.clock())
            self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(_json(accounting),lease.instance_id))
            self.db.execute("UPDATE connector_batches SET state='ready' WHERE work_id=? AND state='writing'",
                            (work_id,))
        return plan

    def _suppressed(self,collection: str,entry: dict,value: DocumentPacket | AcquisitionRequest) -> bool:
        identities=[DocumentIdentity(**entry["identity"])]
        if isinstance(value,AcquisitionRequest):
            hint=acquisition_identity(value)
            if hint:
                identities.append(hint)
            cache=acquisition_cache_key(value,validate_request(value))
            if cache and self.db.execute("SELECT 1 FROM suppressed_acquisitions WHERE collection=? AND cache_key=?",
                                         (collection,cache)).fetchone():
                return True
        else:
            identities.append(value.identity)
        for identity in identities:
            if self.db.execute("SELECT 1 FROM suppressed_identities WHERE collection=? AND digest=?",
                               (collection,identity_digest(identity))).fetchone():
                return True
            source=self.library._document(collection,identity)
            if source is not None and source["visibility"]!="active":
                return True
        return False

    def _admit_items(self,lease,actor,plan,load,mutate,fence,*,resumed=False,classify_load=None):
        """Use one admission and receipt path for live pages and opted-in recovery."""
        collection=lease.definition.collection
        # Historical intake can wait without losing its cursor. Never let a
        # late classifier result evict an item, even if space ran out mid-read.
        allow_eviction=not isinstance(lease,RecoveryAdmission)
        counts=Counter(replayed=plan["replayed"])
        live=lease.live
        live.step("page",total=len(plan["items"]),replayed=plan["replayed"],resumed=resumed)
        deferred=[]
        def removed(entry):
            return entry["kind"]=="suppressed" or request_revoked(self.db,actor.id,collection,entry["request_id"])
        def archived(entry,value):
            # Live pages may have been frozen before the historical Save.
            if lease.definition.kind!="twitter" or not isinstance(value,AcquisitionRequest):
                return False
            from .twitter_archive import archived_tweet
            return archived_tweet(self.library,collection,DocumentIdentity(**entry["identity"]),value)
        # Exclude replays and suppressed identities before any hosted egress.
        # Only this page's bounded exact representations are assessed.
        if "classifier" in plan:
            eligible=[]
            for entry in plan["items"]:
                if self.db.execute("SELECT 1 FROM connector_items WHERE instance_id=? AND item_key=?",
                                   (lease.instance_id,entry["item_key"])).fetchone():
                    continue
                if removed(entry):
                    continue
                value=load(entry)
                if not self._suppressed(collection,entry,value) and not archived(entry,value):
                    eligible.append(entry)
            yield from classifier.assess_steps(self.library,collection,actor.id,plan,eligible,
                load=classify_load or load,fence=fence,clock=self.clock,progress=live.classification,
                connector_generation=lease.generation)
        linked=[]
        for index,entry in enumerate(plan["items"],1):
            fence()
            require_no_deletion(self.db,collection)
            prior=self.db.execute("SELECT binding,disposition FROM connector_items WHERE instance_id=? AND item_key=?",
                                  (lease.instance_id,entry["item_key"])).fetchone()
            if prior:
                if prior["binding"]!=entry["binding"]:
                    raise Conflict("frozen connector binding changed")
                counts[prior["disposition"]]+=1
                if entry.get("download_articles") and prior["disposition"]!="suppressed":
                    linked.append(entry)
                live.step("intake",counts=dict(counts))
                continue
            live.step("intake",index=index,action="processing",counts=dict(counts))
            candidate_id=None
            ledger_request_id=entry["request_id"]
            actual_admission=AdmissionPolicy(entry["admission"])
            if removed(entry) or self._suppressed(collection,entry,value:=load(entry)):
                disposition="suppressed"
            elif archived(entry,value):
                disposition="duplicate"
            else:
                assessment=classifier.decision(self.db,collection,actor.id,entry,plan)
                if assessment is not None:
                    actual_admission=AdmissionPolicy.AUTO_SAVE if assessment["outcome"]=="archive" else (
                        AdmissionPolicy.CLASSIFY if actual_admission==AdmissionPolicy.CLASSIFY else AdmissionPolicy.STAGE)
                command=IntakeRequest(entry["request_id"],collection,actual_admission,value)
                article_missing=False
                if lease.definition.kind=="twitter" and isinstance(value,AcquisitionRequest):
                    from docsrc.acquisition.x_article import request_article
                    article_id,article=request_article(value)
                    article_missing=article_id is not None and article is None
                if article_missing:
                    command=replace(command,admission=AdmissionPolicy.STAGE)
                    actual_admission=AdmissionPolicy.STAGE
                auto_delivery=not article_missing and classifier.automatic_delivery(assessment)
                if actual_admission != AdmissionPolicy.AUTO_SAVE or auto_delivery:
                    yield from file_work.prepare(self.library, value)
                    fence()
                    require_no_deletion(self.db, collection)
                    if removed(entry):
                        raise Conflict("connector request revoked during file preparation")
                action=("stage" if article_missing else "delivery" if auto_delivery
                        else "filter" if assessment and assessment["outcome"]=="filter"
                        else "save" if actual_admission==AdmissionPolicy.AUTO_SAVE else "stage")
                live.step("intake",index=index,action=action,counts=dict(counts))
                delivered=self.db.execute("""SELECT * FROM delivery_ext_intakes
                    WHERE collection=? AND actor=? AND request_id=?""",(collection,actor.id,entry["request_id"])).fetchone()
                if delivered:
                    disposition="transient"
                    if delivered["candidate_id"] and not delivered["keep_review"]:
                        staging=Staging(self.library)
                        row=staging._row(collection,delivered["candidate_id"])
                        if row["state"]=="discarding":
                            staging._cleanup()
                        elif row["state"]=="inbox":
                            reviewer=Actor(actor.id,actor.collections,can_save=True,can_stage=True,can_review=True)
                            yield from staging.review_steps(reviewer,ReviewCommand(
                                "transient-release-"+fingerprint(entry["request_id"]),row["id"],row["revision"],"discard"),collection)
                elif auto_delivery:
                    staging=Staging(self.library)
                    keep_review=assessment["outcome"]=="review"
                    packets=(value,) if isinstance(value,DocumentPacket) else ()
                    receipt=None
                    if keep_review or not packets:
                        receipt=staging.stage(actor,command,allow_eviction=allow_eviction)
                        candidate_id=receipt.candidate_id
                        row=staging._row(collection,candidate_id)
                        # Never consume a manually submitted or explicitly
                        # set-aside candidate merely because a connector overlaps.
                        if not staging.connector_owned(row):
                            packets=()
                        else:
                            reviewer=Actor(actor.id,actor.collections,can_save=True,can_stage=True,can_review=True)
                            if row["retrieval"]=="unacquired" or staging.needs_reply_thread(row):
                                try:
                                    yield from staging.review_steps(reviewer,ReviewCommand(
                                        "transient-acquire-"+fingerprint(entry["request_id"]),candidate_id,row["revision"],"acquire"),collection,
                                        approved_thread=True,before_commit=lambda:fence(),
                                        connector_generation=lease.generation,
                                        **({"tweet_transport":self._live_tweet_transport(lease,mutate)}
                                           if lease.definition.kind=="twitter" and isinstance(value,AcquisitionRequest) else {}))
                                except CoreError:
                                    pass
                            row=staging._row(collection,candidate_id)
                            if row["retrieval"]=="ready":
                                yield from file_work.prepare_review(staging, collection, candidate_id, destination="delivery")
                                fence()
                                row=staging._row(collection,candidate_id)
                                packets=staging._packets(row) if staging.connector_owned(row) else ()
                            else:
                                packets=()
                    if removed(entry):
                        disposition="suppressed"
                    elif packets:
                        fence()
                        try:
                            classifier.admit_automatic_delivery(self.library,actor,collection,entry["request_id"],
                                assessment,packets,candidate_id,allow_eviction=allow_eviction)
                        except WaitingCapacity:
                            if candidate_id is None:
                                receipt=staging.stage(actor,command,allow_eviction=allow_eviction)
                                candidate_id=receipt.candidate_id
                                protect_waiting_candidate(self.db,collection,candidate_id)
                            disposition="staged"
                        else:
                            disposition="transient"
                            if candidate_id and not keep_review:
                                row=staging._row(collection,candidate_id)
                                if row["state"]=="inbox":
                                    reviewer=Actor(actor.id,actor.collections,can_save=True,can_stage=True,can_review=True)
                                    yield from staging.review_steps(reviewer,ReviewCommand(
                                        "transient-release-"+fingerprint(entry["request_id"]),candidate_id,row["revision"],"discard"),collection)
                                candidate_id=None
                    else:
                        disposition=receipt.status if receipt else "staged"
                else:
                    if article_missing:
                        receipt=Staging(self.library).stage(actor,command,allow_eviction=allow_eviction)
                    elif assessment is not None and assessment["outcome"]=="filter":
                        receipt=Staging(self.library).stage(actor,command,initial_filtered=True,allow_eviction=allow_eviction)
                    else:
                        try:
                            receipt=yield from acquire_steps(self.library,actor,command,before_commit=lambda:fence(),
                                allow_staged_revisions=True,allow_stage_eviction=allow_eviction,connector_generation=lease.generation,
                                **({"tweet_transport":self._live_tweet_transport(lease,mutate),
                                    "progress":lambda phase: mutate(lambda:live.step("timeline_fallback",index=index))
                                        if phase=="timeline_fallback" else None}
                                   if lease.definition.kind=="twitter" and isinstance(value,AcquisitionRequest) else {}))
                        except (CoreError, NoCaptionTrack) as exc:
                            if removed(entry):
                                receipt=None
                            elif (not isinstance(exc,(NoCaptionTrack,YouTubeReplayPending,YouTubeAcquisitionError))
                                    or lease.definition.kind!="youtube" or not isinstance(value,AcquisitionRequest)
                                    or isinstance(exc,YouTubeAcquisitionError) and not exc.item_unavailable):
                                raise
                            else:
                                fence()
                                from .youtube import defer_acquisition, YouTubeSettings
                                config=YouTubeSettings.model_validate(lease.definition.settings)
                                if not isinstance(exc,YouTubeAcquisitionError) and defer_acquisition(plan["cursor"],lease.cursor,entry["identity"]["external_id"],
                                        value,_parse(entry["observed_at"]),entry["metadata"].get("published_at"),self.clock(),
                                        replay=isinstance(exc,YouTubeReplayPending),
                                        caption_delay_seconds=config.caption_delay_seconds):
                                    deferred.append(entry["request_id"])
                                    counts["deferred"]+=1
                                    continue
                                retry_id=entry["request_id"][:-64]+fingerprint([entry["request_id"],"missing_caption_retry"])
                                receipt=Staging(self.library).retain_failed(actor,collection,entry["request_id"],value,retry_request_id=retry_id)
                                if receipt is None:
                                    raise
                                ledger_request_id=receipt.request_id
                    disposition=receipt.status if receipt else "suppressed"
                if disposition=="forwarded":
                    disposition="transient"
                if disposition not in {"saved","duplicate","staged","filtered","promoted","discarded","suppressed","transient"}:
                    raise CoreError("connector item has not reached a durable disposition")
            # Once a shared core receipt exists, its stable request key makes
            # this small bookkeeping transaction replayable after a crash.
            with self.db:
                fence(deadline=False)
                self.db.execute("INSERT INTO connector_items VALUES (?,?,?,?,?,?,?,?,?)",
                                (lease.instance_id,entry["item_key"],entry["binding"],ledger_request_id,
                                 actual_admission.value,disposition,entry["observed_at"],entry.get("post_type"),entry.get("source_key")))
                if "classifier" in plan:
                    classifier.settle_audit(self.db,collection,actor.id,entry["request_id"],disposition,self.clock())
                if lease.author_key is not None:
                    root=_poll_counts(self._row(lease.instance_id)["counts"])
                    author_counts=root["intake_by_author"].setdefault(lease.author_key,{})
                    author_counts[disposition]=author_counts.get(disposition,0)+1
                    if isinstance(lease,Lease) and lease.definition.kind=="twitter" and lease.usage_lane!="history":
                        totals=root["author_schedule"][lease.author_key].setdefault("live_totals",{})
                        totals[disposition]=totals.get(disposition,0)+1
                    self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
                                    (_json(root),lease.instance_id))
            counts[disposition]+=1
            if entry.get("download_articles") and disposition!="suppressed":
                linked.append(entry)
            live.step("intake",counts=dict(counts))
        # Settle all tweet receipts first. A failed destination cannot change
        # the tweet decision or hold up another tweet on this page.
        for entry in linked:
            from docsrc.core.linked_articles import monitored_links, download_steps
            if removed(entry):
                continue
            source=DocumentIdentity(**entry["identity"])
            staged=self.db.execute("""SELECT candidate_id FROM stage_requests
                WHERE collection=? AND actor=? AND id=?""",(collection,actor.id,entry["request_id"])).fetchone()
            candidate=staged[0] if staged else None
            def check_source():
                fence()
                require_no_deletion(self.db,collection)
                if removed(entry):
                    raise Conflict("Linked article source was removed")
            for url in monitored_links(load(entry),entry["author_key"]):
                check_source()
                try:
                    yield from download_steps(self.library,actor,collection,source,candidate,url,classify=True,
                        check=check_source,policy_snapshot=(plan["classifier"],plan["policies"][entry["policy_key"]]),
                        clock=self.clock,generation=lease.generation)
                except (CoreError,ValueError,OSError) as exc:
                    check_source()
                    logging.getLogger(__name__).warning("Linked article unavailable (%s)",type(exc).__name__)
        return counts,deferred

    def backfill_steps(self,actor: Actor,*,mutate: Callable=lambda work:work()):
        """Use a spare request slot while the active backfill is processing posts."""
        if not self._backfills:
            return
        now=self.clock()
        state=self.library.installation.state
        if (ts.provider_timing(self.db,now,"twexapi")[0]>_stamp(now)
                or not twex.configured(state) or twex.status(state).get("exhausted")
                or self.due(backend="twexapi",limit=1,collections=actor.collections)):
            return
        for head,lease in list(self._backfills.items()):
            if head in self._fetching or lease.definition.collection not in actor.collections:
                continue
            self._owner(actor,lease.definition.collection)
            try:
                self._fence(lease)
            except (LeaseLost,BudgetExceeded):
                self._backfills.pop(head,None)
                continue
            root=_poll_counts(self._row(lease.instance_id)["counts"])
            author=root["author_schedule"][lease.author_key]
            # Let pending edits, the live head or a full archive take over
            # after already buffered pages instead of refilling indefinitely.
            if (author.get("protected") or root.get("pending_configuration")
                    or self._row(lease.instance_id)["enabled"]
                    or lease.history_retry and author["history_retry"].get("live_due","")<=_stamp(now)
                    or self.db.execute("""SELECT 1 FROM connector_archives WHERE instance_id=?
                        AND source_key=? AND status='running'""",(lease.instance_id,lease.author_key)).fetchone()):
                self._backfills.pop(head,None)
                continue
            _,adapter,config=validate(lease.definition,self.registry)
            previous=list(author.get("recent_pages",()))
            queued={}
            tail=head
            size=0
            for depth in range(1,config.archive_buffer_pages+1):
                row=self.db.execute("""SELECT work_id,plan,size FROM connector_batches
                    WHERE instance_id=? AND work_id=? AND state='ready'""",(lease.instance_id,tail)).fetchone()
                if not row:
                    raise IntegrityError("missing frozen backfill page")
                plan=json.loads(row["plan"])
                if depth>1:
                    size+=row["size"]+len(row["plan"])
                queued.update((entry["item_key"],entry["binding"]) for entry in plan["items"])
                if plan.get("page_signature"):
                    previous.append(plan["page_signature"])
                child=self.db.execute("""SELECT work_id FROM connector_batches WHERE instance_id=?
                    AND state='ready' AND json_extract(plan,'$.author')=?""",(lease.instance_id,"after:"+tail)).fetchone()
                if not child:
                    break
                tail=child["work_id"]
            if (not config.can_buffer(config.accounts[0],depth,size,lease.definition.budget.bytes)
                    or plan.get("pause_after") or plan["coverage"]!="continuation"
                    or not (plan["cursor"].get("cursor") or "").startswith(twex.PREFIX)):
                self._backfills.pop(head,None)
                continue
            run=self.live_polls.start(lease.definition.collection,lease.generation,"twitter",lease.author_key,
                                      "scheduled",lease.page+depth,mutate=mutate)
            ahead=replace(lease,live=run,cursor=plan["cursor"],page=lease.page+depth)
            self._fetching[head]=Event()
            try:
                run.step("discovery",workload="backfill",lookahead=True,thread_policy=config.lookup_policy(config.accounts[0]))
                limits=PollLimits(**lease.definition.budget.model_dump())
                def transport(url,size,host,**options):
                    return self._provider_get(ahead,url,size,host,mutate,**options)
                get=scoped_fetch(adapter.hosts(config),transport,limits,time.monotonic()+(lease.deadline-now).total_seconds())
                get=twex.route(state,True,get,require_twex=True,prefer_fx=True,
                               include_reposts=config.accounts[0].include_reposts)
                classification=classifier.settings(self.db,lease.definition.collection)
                context=PollContext(lease.instance_id,ahead.cursor,now,lease.deadline,lease.begin,lease.end,
                    lease.definition.initial_mode,lease.definition.admission_default or AdmissionPolicy.STAGE,
                    limits,get,lease.definition.resolve_policy(classification[1].defaults,lease.research_priority),previous_pages=tuple(previous))
                result=yield self._backfill_io(ahead,adapter,config,context,mutate)
                self._record_timeline_outcome(ahead,success=True)
                yield from file_work.prepare(self.library, tuple(item.input for item in result.items))
                self._fence(ahead)
                self._freeze(ahead,result,classification=classification,after=tail,queued=queued)
                run.finish("complete",buffered=True)
            except TimelineReplay as replay:
                # Drain already purchased work before parking at the exact
                # input cursor of the repeated page. Never buy it again on restart.
                with self.db:
                    self._fence(lease)
                    self.db.execute("""UPDATE connector_batches SET plan=json_set(plan,'$.pause_after',?)
                        WHERE work_id=? AND state='ready'""",(replay.signature,tail))
                run.finish("failed",code="timeline_replay",detail=str(replay),phase="discovery",replay_pause=replay.signature)
            except rate_limits.Deferred as wait:
                run.finish("deferred",code="provider_pacing",due_at=wait.args[0])
            except LeaseLost:
                return
            except (OSError,ValueError,CoreError) as error:
                # Resume via normal discovery after draining the frozen pages.
                self._backfills.pop(head,None)
                run.finish("failed",phase="discovery",code=_poll_error_code(error),detail=_poll_error_detail(error))
            finally:
                self._fetching.pop(head).set()
                run.finish("interrupted")
            return

    def _admit_steps(self,lease: Lease,mutate: Callable,*,resumed: bool):
        batch=self._batch(lease)
        if batch is None:
            raise IntegrityError("missing frozen connector batch")
        plan=json.loads(batch["plan"])
        if lease.author_key is not None and plan.get("author")!=lease.author_key:
            raise IntegrityError("frozen page belongs to another author")
        work=self.library.installation.work/batch["work_id"]
        checked_dir(work)
        collection=lease.definition.collection
        actor=Actor("connector-"+lease.generation,frozenset({collection}),can_save=True,can_stage=True)
        live=lease.live
        def load(entry):
            return decode_packet(work,entry["packet"]) if entry["kind"]=="packet" else decode_request(work,entry["request"])
        work_id=batch["work_id"]
        if file_work.current.get() is not None:
            reads = []
            for entry in plan["items"]:
                if entry["kind"] == "suppressed":
                    continue
                payload = {"kind":"packets","packets":[entry["packet"]]} if entry["kind"]=="packet" else entry
                reads.extend(file_work.payload_files(work, payload))
            if (yield from file_work.prepare(self.library, reads=reads, roles=())):
                self._fence(lease)
        if lease.definition.kind=="twitter" and lease.usage_lane=="history" and not lease.reconcile:
            config=ws.settings(lease.definition)
            account=config.accounts[0]
            if resumed:
                live.step("discovery",workload="backfill",thread_policy=config.lookup_policy(account))
            if plan["coverage"]=="continuation" and config.can_buffer(account,1,0,lease.definition.budget.bytes):
                self._backfills[work_id]=lease
        def drain():
            # Retire the lease only after a dispatched successor has checkpointed,
            # including when an intake error leaves the head pending for retry.
            self._backfills.pop(work_id,None)
            if flight:=self._fetching.get(work_id):
                timeout=max(0,(lease.deadline-self.clock()).total_seconds())
                if not (yield self._discovery_io(lease,lambda:flight.wait(timeout))):
                    raise BudgetExceeded("backfill checkpoint exceeded lease deadline")
                self._fence(lease)
        try:
            counts,deferred=yield from self._admit_items(lease,actor,plan,load,mutate,
                lambda **options:self._fence(lease,**options),resumed=resumed)
        except Exception:
            yield from drain()
            raise
        finally:
            self._backfills.pop(work_id,None)
        yield from drain()
        if lease.definition.kind=="twitter" and lease.usage_lane=="history":
            plan=json.loads(self._batch(lease)["plan"])
        now=self.clock()
        if lease.spot_check:
            # Verification pages yield after intake even when a paid tail is
            # pending. Never expose a TwexAPI cursor to the regular provider.
            plan["coverage"]="provider_window"
        continuation=plan["coverage"]=="continuation"
        catchup=lease.end<now-timedelta(seconds=lease.definition.interval_seconds)
        self._fence(lease)
        gap=1
        if lease.definition.kind=="twitter":
            state=_poll_counts(self._row(lease.instance_id)["counts"])["author_schedule"][lease.author_key]
            gap=ts.provider_pacing(self.db,state.get("last_timeline_backend")).page_gap_seconds
        due=now+timedelta(seconds=gap if continuation or catchup
                          else lease.definition.interval_seconds)
        with self.db:
            self._fence(lease)
            require_no_deletion(self.db,collection)
            accounting=_poll_counts(self._row(lease.instance_id)["counts"])
            for request_id in deferred:
                if "classifier" in plan:
                    classifier.settle_audit(self.db,collection,actor.id,request_id,"deferred",now)
            window=accounting["window"]
            window["pages"]+=1
            if lease.author_key is not None:
                window["activity_count"]=window.get("activity_count",0)+plan.get("activity",0)
            previous_reached=window.get("reached_at")
            if (window.get("initial_backfill") or lease.reconcile) and (reached:=plan.get("backfill_reached")):
                window["reached_at"]=min(window.get("reached_at",reached),reached)
            if window.get("initial_backfill"):
                target=accounting["author_schedule"][lease.author_key] if lease.author_key else accounting
                target["backfill_range"]={k:window.get(k) for k in ("begin","end","reached_at")}
            if lease.definition.kind=="twitter":
                state=accounting["author_schedule"][lease.author_key]
                selected=ws.settings(lease.definition)
                if lease.usage_lane!="history":
                    totals=state.setdefault("live_totals",{})
                    totals["replayed"]=totals.get("replayed",0)+plan["replayed"]
                if lease.spot_check:
                    twitter_freshness.settle_verification(state,window,plan,now,selected.catchup_limit(selected.accounts[0]))
                    if not selected.uses_twex(selected.accounts[0]):
                        twitter_bulk.record_check(accounting,lease.author_key,_stamp(now),plan.get("late",0))
                    twitter_bulk.settle(accounting,lease.author_key,_stamp(now),plan,counts)
                    plan["cursor"]=ts.reset_cursor(plan["cursor"])
                elif window.get("freshness_catchup") and not continuation:
                    state.pop("freshness_catchup",None)
                if window.get("initial_backfill"):
                    remember_page(state,plan.get("page_signature"))
                # A buffered page can settle after another listing or thread
                # request. Attribute it to the transport that decoded it.
                provider=plan.get("listing_backend") or state.get("last_timeline_backend")
                if page:=plan.get("live_page"):
                    trace=state.get("live_trace",{})
                    if trace.get("end")!=window["end"] or trace.get("begin")!=window["begin"]:
                        trace=state["live_trace"]={"begin":window["begin"],"end":window["end"],"pages":[],"credits":0}
                    trace["pages"]=[*trace["pages"][-5:],dict(page,backend=provider,at=_stamp(now),
                        admitted=len(plan["items"]),replayed=plan["replayed"])]
                    trace["credits"]+=page.get("estimated_credits",0)
                    trace["total"]=window["pages"]
                if selected.adaptive(selected.accounts[0]):
                    if window.get("spot_check"):
                        window["late_discoveries"]=window.get("late_discoveries",0)+plan.get("late",0)
                    if provider=="twitter" and not state.get("adaptive_paid"):
                        route=state.setdefault("routing",{})
                        route["fx_pages"]=route.get("fx_pages",0)+1
                        route["estimated_saved"]=route.get("estimated_saved",0)+5*plan.get("scanned",0)
                if provider:
                    window.setdefault("backend",provider)
                    if window["backend"]!=provider:
                        window["backend"]="mixed"
                if window.get("initial_backfill"):
                    twitter_coverage.settle_window(state,window)
                if provider=="twitter":
                    ts.note_fallback(state,window,ws.settings(lease.definition),
                                     previous=previous_reached,continuation=continuation,cursor=lease.cursor)
            if "twitter_sample" in plan:
                twitter_activity.settle_page(window,plan["twitter_sample"])
                # FX fallback pages cannot advance a TwexAPI archive cursor.
                if window.get("initial_backfill") and (lease.history_retry or
                        not (state.get("twex_resume") or state.get("history_retry"))):
                    if lease.history_retry and not lease.cursor.get("cursor"):
                        state.pop("history_boundary",None)
                    archive.record_backfill(state,lease,plan,counts)
                    # Source admission is final for its window, including
                    # staged/filtered posts. Keep each service's own position.
                    if not plan.get("backfill_page",{}).get("has_older") and provider:
                        state.setdefault("backfill_positions",{})[provider]={
                            "cursor":plan["cursor"].get("cursor"),"oldest":window.get("reached_at"),
                            "exhausted":not continuation}
            accumulated=Counter(window["counts"])
            accumulated.update(counts)
            window["counts"]=dict(accumulated)
            self.db.execute("UPDATE connector_batches SET state='cleanup',plan='{}' WHERE work_id=?",(work_id,))
            buffered=self.db.execute("""UPDATE connector_batches
                SET plan=json_remove(json_set(plan,'$.author',?), '$.buffered_for')
                WHERE instance_id=? AND state='ready' AND json_extract(plan,'$.author')=?
                AND json_extract(plan,'$.buffered_for')=?""",
                (lease.author_key,lease.instance_id,"after:"+work_id,lease.author_key)).rowcount
            if buffered:
                due=now
            elif lease.history_retry:
                plan["cursor"]=ts.settle_history_page(state,window,plan,continuation,_stamp(due))
            keep_open=continuation and (not lease.history_retry or buffered)
            accounting["page"]=dict(counts)
            self.db.execute("""UPDATE connector_runtime SET cursor=?,due_at=?,last_success=?,lease_until=NULL,
                failure_count=0,coverage=?,counts=?,error_code=NULL,
                last_completed_end=CASE WHEN ? OR last_completed_end>window_end THEN last_completed_end ELSE window_end END,
                window_begin=CASE WHEN ? THEN window_begin ELSE NULL END,
                window_end=CASE WHEN ? THEN window_end ELSE NULL END WHERE instance_id=?""",
                (_json(plan["cursor"]),_stamp(due),_stamp(now),plan["coverage"],_json(accounting),
                 continuation or lease.reconcile or lease.history_retry or
                 bool(window.get("sample_limited")),
                 keep_open,keep_open,lease.instance_id))
            if signature:=plan.get("pause_after"):
                self._park_backfill(state,window,plan["cursor"],signature)
                self.db.execute("""UPDATE connector_runtime SET window_begin=NULL,window_end=NULL,
                    cursor=?,counts=?,due_at=? WHERE instance_id=?""",
                    (_json(ts.reset_cursor(plan["cursor"])),_json(accounting),_stamp(now),lease.instance_id))
            next_at=_stamp(due)
            if lease.author_key is not None:
                next_at=self._checkpoint_author(lease,completed=not continuation)
        live.finish("complete",counts=dict(counts),coverage=plan["coverage"],due_at=next_at)
        recover_batches(self.library)
        self._apply_pending_configuration(lease.instance_id)

    def _checkpoint_author(self,lease: Lease,*,completed: bool=False,
                           failure: dict | None=None) -> str:
        """Commit selected-author state in the same transaction as the page."""
        row=self._row(lease.instance_id)
        root=_poll_counts(row["counts"])
        definition=ScheduleDefinition.model_validate_json(row["definition"])
        config=ws.settings(definition)
        accounts=root["author_schedule"]
        state=accounts[lease.author_key]
        account=next(a for a in config.accounts if ws.member_key(a)==lease.author_key)
        if completed:
            start=ws.activity_start(lease.definition,account,state)
            seconds=(lease.end-start).total_seconds()
            if definition.kind=="twitter":
                window=root["window"]
                limited=lease.spot_check and bool(window.get("sample_limited") or state.get("verification_tail"))
                if not lease.history_retry and not lease.spot_check:
                    ts.complete_scan(state,window)
                if not window.get("initial_backfill"):
                    twitter_coverage.settle_window(state,window)

                if not lease.reconcile and not lease.history_retry:
                    if not limited and not lease.catchup:
                        twitter_activity.learn(state,window,start,lease.end)
                    if config.adaptive(account) and not lease.catchup:
                        ts.adaptive_success(state,window,self.clock())
                state["last_completed_end"]=row["last_completed_end"]
                if not lease.reconcile and not lease.history_retry and not lease.catchup and "new_posts" in window:
                    twitter_health.record_efficiency(root,self.clock(),windows=1,empty=int(not window["new_posts"]))
            elif seconds>0:
                state["rate_per_day"]=ws.update_rate(state.get("rate_per_day"),root["window"].get("activity_count",0),seconds)
            if (definition.kind=="twitter" and not lease.reconcile and not lease.history_retry and not lease.catchup
                    and not window.get("initial_backfill")):
                ts.learn_demand(state,window,seconds)
            state["interval_seconds"]=(ts.allocated_interval(self.db,self.clock(),definition,config,account,state)
                if definition.kind=="twitter" else ws.interval(definition,config,account,state))
        if definition.kind=="twitter":
            # On upgrade, preserve the last known page time before a local
            # retained-batch replay can replace the ordinary success timestamp.
            state.setdefault("timeline_success",state["last_success"])
            if failure and failure["phase"]=="admission":
                state["intake_failures"]=state.get("intake_failures",0)+1
            else:
                state.pop("intake_failures",None)
        state.update({k:row[k] for k in ws.RUNTIME_FIELDS},counts={"page":root["page"],"window":root["window"]})
        if failure:
            state["last_poll_error"]=failure
        else:
            state.pop("last_poll_error",None)
        if completed:
            gap=ts.provider_pacing(self.db).page_gap_seconds if definition.kind=="twitter" else getattr(config,"page_gap_seconds",1)
            if state.get("last_timeline_backend")=="twexapi":
                gap=ts.provider_pacing(self.db,"twexapi").page_gap_seconds
            cutoff=_parse(state["last_completed_end"]) if lease.reconcile or lease.history_retry else lease.end
            state["due_at"]=ws.next_due(config,account,state["interval_seconds"],cutoff,self.clock(),gap)
            if lease.catchup and root["window"].get("live_due_at"):
                # An older paid page neither advances nor delays live polling.
                state["due_at"]=root["window"]["live_due_at"]
            if (retry:=state.get("history_retry")) and not lease.reconcile:
                if not retry.get("blocked") and (root["window"].get("backend")=="twexapi" or retry.get("free_resume")):
                    retry["live_due"]=state["due_at"]
                else:
                    retry.pop("live_due",None)
            if tail:=state.get("verification_tail"):
                tail["live_due_at"]=state["due_at"]
                ready=twitter_freshness.catchup_at(tail,config.verification_delay(account),config.catchup_limit(account))
                if ready:
                    state["due_at"]=min(state["due_at"],max(ready,_stamp(self.clock()+timedelta(seconds=gap))))
            if definition.kind=="twitter":
                ws.schedule_verification(config,account,state,self.clock())
            if (state.get("freshness_catchup") or state.get("history_retry",{}).get("live_due") or
                    state.get("verify_due") and not self.archives.recovering(lease.instance_id,lease.author_key)):
                state["due_at"]=_stamp(self.clock()+timedelta(seconds=gap))
        if lease.spot_check and (failure or state.get("protected")):
            twitter_bulk.failed(root,lease.author_key,_stamp(self.clock()),failure)
        self._release_author(lease,root,config)
        return state["due_at"]

    def _release_author(self,lease,root,config):
        accounts=root["author_schedule"]
        pending=self._pending_sources(lease.instance_id)
        remaining=root.pop("backend_leases",{})
        remaining.pop(lease.author_key,None)
        if remaining:
            root["backend_leases"]=remaining
        until=max((l["until"] for l in remaining.values()),default=None)
        self.db.execute("UPDATE connector_runtime SET lease_until=?,counts=?,due_at=? WHERE instance_id=?",
                        (until,_json(root),ws.schedule_due(config,accounts,self.clock(),pending=pending),lease.instance_id))

    def _record_timeline_outcome(self,lease: Lease,*,success: bool) -> None:
        with self.db:
            self._fence(lease,deadline=False)
            root=_poll_counts(self._row(lease.instance_id)["counts"])
            now=self.clock()
            # A TwexAPI error was already recorded before any successful
            # fallback could replace this author's final provider.
            if root["author_schedule"][lease.author_key].get("last_timeline_backend")!="twexapi":
                root["provider_health"]=ts.discovery_outcome(self.db,now,success,lease.author_key)
            if success:
                # A verified page counts even while intake is blocked. Replaying
                # a retained batch later cannot establish network progress.
                root["author_schedule"][lease.author_key]["timeline_success"]=_stamp(now)
            self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(_json(root),lease.instance_id))

    @contextmanager
    def _request_slot(self,lease,mutate,provider,url):
        """Fence and charge each attempt on the writer. Only the worker waits."""
        def check(*, reserve=False):
            self._fence(lease)
            now=self.clock()
            if provider=="twitter" and urlsplit(url).path.endswith("/statuses"):
                active=self._leases(self._row(lease.instance_id),_stamp(now))
                if active.get(lease.author_key,{}).get("backend")=="twexapi":
                    gate,_=ts.provider_timing(self.db,now,provider)
                    if gate>_stamp(now):
                        raise FallbackDeferred(gate)
            rate=rate_limits.limits(self.db,provider,now)
            endpoint_gate=rate["endpoint_next_at"].get(endpoint)
            if endpoint_gate and endpoint_gate>_stamp(now):
                raise rate_limits.Deferred(max(rate["next_at"],endpoint_gate),provider)
            if rate["blocked_until"] or datetime.fromisoformat(rate["next_at"])>=lease.deadline:
                raise rate_limits.Deferred(rate["next_at"],provider)
            if reserve:
                archive.live_attempt(self.db,provider,now,lease.instance_id,endpoint,
                                     track_window=lease.usage_lane!="privacy",
                                     lookup=provider=="twitter" and not urlsplit(url).path.endswith("/statuses"))
                if lease.catchup and url==twex.PAGE:
                    # A shutdown after dispatch may still cost a page. Reserve
                    # it now, but leave the cursor in place until intake settles.
                    with self.db:
                        root=_poll_counts(self._row(lease.instance_id)["counts"])
                        state=root["author_schedule"][lease.author_key]
                        window=state["counts"]["window"]
                        tail=state["verification_tail"]
                        tail.update(used=window["catchup_used"],at=_stamp(now),manual=window["manual_check"])
                        tail.pop("paused_at",None)
                        self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
                                        (_json(root),lease.instance_id))
            return dict(rate,interval_seconds=rate_limits.worker_gap(rate,now))

        def finish(error):
            self._fence(lease,deadline=False)
            rate_limits.observe(self.db,provider,self.clock(),lease.instance_id,error,sample=sample)

        group=rate_limits.policy(provider).endpoint_group
        endpoint=group(url) if group else None
        with pacing.request(self.library.installation.state,provider,lambda: mutate(check),endpoint=endpoint,
                            activity=lease.live.transport if lease.live else None,
                            on_defer=lambda delay:rate_limits.defer(self.clock(),delay,provider)) as sample:
            mutate(lambda: check(reserve=True))
            try:
                yield
            except Exception as error:
                mutate(lambda: finish(error))
                raise
            else:
                mutate(lambda: finish(None))

    def _live_tweet_transport(self,lease: Lease,mutate: Callable):
        from docsrc.acquisition.tweet import live_http
        def scope(url):
            provider="twexapi" if urlsplit(url).hostname==twex.HOST else "twitter"
            return self._request_slot(lease,mutate,provider,url)
        config=ws.settings(lease.definition)
        if config.uses_twex(config.accounts[0]) and twex.configured(self.library.installation.state):
            prefer_fx=config.hybrid(config.accounts[0]) or lease.free_timeline
            return lease.live.wrap(twex.tweet_transport(self.library.installation.state,live_http,
                                                        request_scope=scope,prefer_fx=prefer_fx,lane=lease.usage_lane))
        def transport(url,*,media=False,retries=2,limit=None):
            return live_http(url,media=media,retries=retries,limit=limit,
                             **({} if media else {"request_scope":scope}))
        return lease.live.wrap(transport)

    def _provider_get(self,lease: Lease,url: str,size: int,host: str,mutate: Callable,
                      *, subscriber: bool=False, payload=None) -> bytes:
        # The discovery worker may request short writer-owned reservations
        # and accounting commits, but never touches the SQLite connection.
        adapter=self.registry[lease.definition.kind]
        provider=getattr(adapter,"backend_hosts",{}).get(host,lease.definition.kind)
        def record(error: Exception|None=None) -> None:
            elapsed_ms=max(0,round((time.monotonic()-started)*1000))
            diagnostic=None if error is None else {
                "scope":"request","author_key":(urlsplit(lease.author_key).netloc if lease.definition.kind in ws.FEED_KINDS else lease.author_key.rsplit("/",1)[-1]) if lease.author_key else None,
                "author_url":lease.author_key,"code":_poll_error_code(error),"detail":_poll_error_detail(error),
                "phase":"credentials" if isinstance(error,SubstackCookieError) else "discovery"}
            def commit():
                self._fence(lease,deadline=False)
                with self.db:
                    root=_poll_counts(self._row(lease.instance_id)["counts"])
                    now=self.clock()
                    response=http_failure(error,lease.definition.kind,lease.author_key,"poll",_stamp(now),
                        request_url=url,authenticated=subscriber if lease.definition.kind=="substack" else None)
                    if response:
                        record_http_failure(root,response,now)
                        error.response_id=response["id"]
                        diagnostic["response_id"]=response["id"]
                    path=urlsplit(url).path
                    profile=host==twex.FX and (path=="/2/search/users" or
                        path.startswith("/2/profile/") and not path.endswith("/statuses"))
                    if lease.author_key and host in getattr(adapter,"backend_hosts",{}) and not profile:
                        root["author_schedule"][lease.author_key]["last_backend"]=provider
                    if lease.definition.kind=="twitter" and (url in (twex.PAGE,twex.SEARCH) or path.endswith("/statuses")):
                        state=root["author_schedule"][lease.author_key]
                        state["last_timeline_backend"]=provider
                        state.pop("fallback_pending",None)
                        if provider=="twexapi":
                            root[ts.health_key(provider)]=ts.discovery_outcome(self.db,now,error is None,lease.author_key,provider)
                        twitter_health.record_request(root,now,diagnostic["code"] if diagnostic else None,
                            continuation=bool(lease.cursor and lease.cursor.get("cursor")))
                    _record_activity(root,now,ok=int(error is None),failed=int(error is not None),
                                     error=diagnostic,elapsed_ms=elapsed_ms)
                    self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(_json(root),lease.instance_id))
            mutate(commit)

        with self._request_slot(lease,mutate,provider,url):
            started=time.monotonic()
            try:
                if host==twex.HOST and lease.definition.kind=="twitter":
                    result=twex.fetch(self.library.installation.state,url,size,host,payload=payload,lane=lease.usage_lane,
                                      include_reposts=ws.settings(lease.definition).accounts[0].include_reposts)
                else:
                    result=(self.subscriber_get if subscriber else self.get)(url,size,host)
                if lease.definition.kind=="twitter":
                    check_api_retryable_status(url,result)
            except Exception as error:
                record(error)
                raise
            record()
            return result

    def _park_backfill(self,state,window,cursor,signature):
        state["history_retry"]={k:window.get(k) for k in ("begin","end","pages","counts","reached_at")}
        state["history_retry"].update(cursor=cursor,blocked=True,replay_pause=signature,paused_at=_stamp(self.clock()),
            free_resume=bool(cursor and cursor.get("cursor") and not cursor["cursor"].startswith(twex.PREFIX)))
        if not state["last_completed_end"]:
            state.update(shared_head=window["end"],backfill_end=window["end"])

    def record_protection(self,instance_id,key,protected):
        """Update only this member. Leave all cursors, batches and archive jobs intact."""
        row=self._row(instance_id)
        root=_poll_counts(row["counts"])
        state=root["author_schedule"][key]
        if protected is not None:
            state["protected"]=protected
            state.pop("privacy_unknown",None)
        elif not state.get("protected"):
            state["privacy_unknown"]=True
        # Retry inconclusive checks sooner, without probing every failed poll.
        if state.get("protected"):
            state["privacy_due_at"]=_stamp(self.clock()+timedelta(hours=4))
            state.pop("profile_check_after",None)
        else:
            if state.pop("privacy_due_at",None):
                state["due_at"]=_stamp(self.clock())
            state["profile_check_after"]=_stamp(self.clock()+timedelta(hours=1 if protected is None else 24))
        self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(_json(root),instance_id))
        if protected and not self._leases(row,_stamp(self.clock())):
            # Archive detection has no live checkpoint to recompute the next due source.
            config=ws.settings(ScheduleDefinition.model_validate_json(row["definition"]))
            due=ws.schedule_due(config,root["author_schedule"],self.clock(),pending=self._pending_sources(instance_id))
            self.db.execute("UPDATE connector_runtime SET due_at=? WHERE instance_id=?",(due,instance_id))

    def _privacy_probe(self,lease,account,get):
        try:
            protected,_=yield self._discovery_io(lease,lambda:profile_protected(account.author_url,get))
        except rate_limits.Deferred:
            protected=None
        with self.db:
            self._fence(lease,deadline=False)
            self.record_protection(lease.instance_id,lease.author_key,protected)
            row=self._row(lease.instance_id)
            config=ws.settings(ScheduleDefinition.model_validate_json(row["definition"]))
            self._release_author(lease,_poll_counts(row["counts"]),config)
        detail=("Public profile confirmed. Protection hold released." if protected is False else
                "Account still protected." if protected else "Privacy unknown. Protection hold retained.")
        lease.live.finish("complete",privacy_check=True,detail=detail)
        self._apply_pending_configuration(lease.instance_id)

    def _check_protection(self,lease,account,state,get,*,force=False):
        # A post-level denial (including PRIVATE_TWEET) says nothing about
        # its author. Only probe on suspicious timeline responses or explicit
        # rechecks. Cache public results to bound overhead for quiet authors.
        held=state.get("protected",False)
        if not held and not force and state.get("profile_check_after","")>_stamp(self.clock()):
            return
        try:
            protected,denied=yield self._discovery_io(lease,lambda:profile_protected(account.author_url,get))
            if denied and not held:
                protected=yield self._discovery_io(lease,lambda:search_protected(account.author_url,get))
        except rate_limits.Deferred:
            if held:
                raise
            lease.live.step("profile_check",detail="FxTwitter quota unavailable. Account privacy is unknown.")
            return
        if protected is None and not held:
            lease.live.step("profile_check",detail="FxTwitter could not confirm account privacy. Monitoring continues.")
        with self.db:
            self._fence(lease)
            self.record_protection(lease.instance_id,lease.author_key,protected)
            if protected is False or protected is None and not held:
                return
            self.db.execute("UPDATE connector_runtime SET error_code=NULL,failure_count=0 WHERE instance_id=?",
                            (lease.instance_id,))
            self._checkpoint_author(lease)
        detail=("X profile is protected. Polling and archival paused." if protected else
                "Could not verify a public X profile. Polling and archival remain paused.")
        lease.live.finish("failed",code="protected_account",detail=detail,phase="discovery")
        self._apply_pending_configuration(lease.instance_id)
        return {"protection_detail":detail}

    def _pause_backfill(self,lease,replay):
        """Park the last committed historical cursor and release the live lane."""
        with self.db:
            self._fence(lease,deadline=False)
            root=_poll_counts(self._row(lease.instance_id)["counts"])
            state=root["author_schedule"][lease.author_key]
            window=root["window"]
            cursor=lease.cursor
            saved=state.pop("twex_resume",None)
            if saved and not ((cursor or {}).get("cursor") or "").startswith(twex.PREFIX):
                cursor=saved["cursor"]
            self._park_backfill(state,window,cursor,replay.signature)
            self.db.execute("""UPDATE connector_runtime SET window_begin=NULL,window_end=NULL,
                cursor=?,counts=?,due_at=?,lease_until=NULL WHERE instance_id=?""",
                (_json(ts.reset_cursor(cursor)) if cursor else None,_json(root),_stamp(self.clock()),lease.instance_id))
            self._checkpoint_author(lease)
        lease.live.finish("failed",code="timeline_replay",detail=str(replay),phase="discovery",replay_pause=replay.signature)

    def _fail(self,lease: Lease,exc: Exception) -> dict:
        self._fence(lease,deadline=False)
        admitting=self._batch(lease) is not None
        code=_poll_error_code(exc,admitting=admitting)
        row=self._row(lease.instance_id)
        failures=row["failure_count"]+1
        delay=_retry_delay(failures)
        if lease.definition.kind=="twitter" and not admitting and twitter_health.routine_error(code):
            # Give missing timelines a longer rest. Desynchronize retries
            # without ever shortening a provider-specified Retry-After.
            if code=="http_404":
                delay=min(3600,4*delay)
            delay=min(3600,delay+random.randint(0,delay//5))
        if code=="rate_limited":
            delay=getattr(exc,"backoff_seconds",None) or rate_limits.retry_delay(lease.definition.kind,exc,self.clock(),failures)
        elif lease.definition.kind=="twitter" and isinstance(exc,HTTPError) and 500<=exc.code<=599:
            # A timeline-specific outage must not quarantine every other author.
            delay=max(delay,min(ts.MAX_RETRY_AFTER_SECONDS,archive.retry_after_seconds(exc,self.clock())))
        if code in {"credential_required","youtube_auth_required","substack_access_unverified",
                    "substack_cookie_lookup_failed","substack_session_rejected"}:
            delay=max(delay,1800)
        # Retain only the latest bounded, locally generated diagnostic in
        # existing connector accounting. Success clears the active error,
        # not the last failure; selecting another author cannot hide it.
        detail=_poll_error_detail(exc)
        now=self.clock()
        retry_at=_stamp(now+timedelta(seconds=delay))
        with self.db:
            self._fence(lease,deadline=False)
            accounting=_poll_counts(self._row(lease.instance_id)["counts"])
            phase="credentials" if isinstance(exc,SubstackCookieError) else "admission" if admitting else "discovery"
            context=_admission_context(lease.live,exc) if admitting else {}
            response_id=getattr(exc,"response_id",None)
            if admitting and code=="admission_blocked" and not detail:
                # Save wraps transport failures. Keep their existing safe response
                # reference without treating this as a failed timeline page.
                cause=exc.__cause__
                if isinstance(cause,(HTTPError,NetworkFailure,OSError)):
                    detail=_poll_error_detail(cause)
                    response_id=getattr(cause,"response_id",None)
                elif isinstance(exc,ValueError):
                    detail="Admission validation failed. The batch is retained for retry."
                elif type(exc) is CoreError and len(exc.args)==1 and isinstance(exc.args[0],str):
                    detail=_ADMISSION_REASONS.get(exc.args[0])
            accounting["last_poll_error"]={**context,"at":_stamp(now),"code":code,"detail":detail,
                "author_url":lease.author_key,"phase":phase}
            if response_id:
                accounting["last_poll_error"]["response_id"]=response_id
            # A stale opaque cursor can fail forever. Rewind only discovery
            # after three consecutive failures on a continuation, never a
            # ready/writing batch and never the fixed window or watermark.
            # Already admitted revisions replay via the ordinary ledger.
            rejected=code in ws.X_TIMELINE_RETRY_ERRORS
            if lease.spot_check and not admitting:
                if lease.catchup:
                    member=accounting["author_schedule"][lease.author_key]
                    twitter_freshness.fail_catchup(member,now,rejected or isinstance(exc,TimelineReplay))
                    if isinstance(exc,TimelineReplay):
                        detail=f"Repeated TwexAPI catch-up page #{exc.signature}. Gap and cursor retained for manual retry."
                        accounting["last_poll_error"]["detail"]=detail
                self.db.execute("UPDATE connector_runtime SET window_begin=NULL,window_end=NULL WHERE instance_id=?",
                                (lease.instance_id,))
            elif lease.definition.kind=="twitter" and not admitting and not lease.reconcile and not lease.history_retry:
                member=accounting["author_schedule"][lease.author_key]
                if member.get("last_timeline_backend")=="twitter":
                    selected=ws.settings(lease.definition)
                    ts.note_fallback(member,accounting["window"],selected,failed=True)
                    if (not selected.uses_twex(selected.accounts[0]) and lease.usage_lane=="live"
                            and lease.page==1 and not (lease.cursor or {}).get("cursor")
                            and (twitter_health.routine_error(code) or code=="credential_required")):
                        # Only an unconsumed first page is replaceable. A
                        # continuation or retained batch always owns its slot.
                        window=accounting["window"]
                        if window.get("failed_head") and member.get("last_completed_end"):
                            model=member.setdefault("freshness",{})
                            model.setdefault("suspect_since",window["failed_head"])
                            model.setdefault("reason","failed_head")
                            model["fx_recovery"]="failed"
                        member.setdefault("freshness",{})["last_failed_head"]=member["last_attempt"]
                        window.setdefault("failed_head",_stamp(now))
                        author=selected.accounts[0]
                        if selected.verification_capped(author) and not member.get("verification_tail"):
                            check=twitter_freshness.check_at(member,selected.verification_delay(author),
                                                             selected.verification_limit(author))
                            if check and _stamp(now)<check<retry_at:
                                retry_at=check
                    if (selected.adaptive(selected.accounts[0]) and not member.get("adaptive_paid")
                            and twex.configured(self.library.installation.state)
                            and not twex.status(self.library.installation.state).get("exhausted")
                            and isinstance(exc,(OSError,ProviderResponseError,NetworkFailure))):
                        ts.adaptive_failure(member,now)
                        retry_at=_stamp(now)
                        if lease.cursor and lease.cursor.get("cursor"):
                            if accounting["window"].get("initial_backfill"):
                                member.setdefault("backfill_positions",{})["twitter"]={
                                    "cursor":lease.cursor["cursor"],"oldest":accounting["window"].get("reached_at")}
                            self.db.execute("UPDATE connector_runtime SET cursor=? WHERE instance_id=?",
                                (_json(ts.reset_cursor(lease.cursor)),lease.instance_id))
                    # A blocked FX continuation needs a fresh head request
                    # before Twex can take over, even for non-cursor errors.
                    rejected |= selected.uses_twex(selected.accounts[0]) and code!="rate_limited"
            rewind=(lease.definition.kind=="twitter" and not lease.spot_check and failures>=3 and rejected and
                    isinstance(lease.cursor,dict) and bool(lease.cursor.get("cursor")) and not admitting and
                    not self.db.execute("SELECT 1 FROM connector_batches WHERE instance_id=? AND state='writing'",
                                        (lease.instance_id,)).fetchone())
            if lease.history_retry and not admitting:
                retry=accounting["author_schedule"][lease.author_key]["history_retry"]
                retry.pop("live_due",None)
                if code=="budget_exceeded" or (rejected and retry.get("restarted")):
                    retry["blocked"]=True
                elif rejected and lease.cursor.get("cursor"):
                    retry.update(cursor=None,restarted=True)
                self.db.execute("""UPDATE connector_runtime SET window_begin=NULL,window_end=NULL,cursor=?
                    WHERE instance_id=?""",(_json(ts.reset_cursor(lease.cursor)),lease.instance_id))
                accounting["last_poll_error"]["detail"]=((detail or "")[:420]+
                    " Historical pagination paused. Live polling will retry first.").strip()
            elif lease.reconcile and not admitting and code!="rate_limited":
                # Never keep an author stuck on a failed search. The next
                # ordinary window schedules a fresh search over the same gap.
                member=accounting["author_schedule"][lease.author_key]
                member.pop("verify_due",None)
                if (lease.page>1 and (code in ws.X_TIMELINE_RETRY_ERRORS or code=="budget_exceeded")
                        and lease.end-lease.begin>timedelta(seconds=1)):
                    # Bisect dense windows instead of repeatedly buying the
                    # same prefix when a cursor stalls or the scan cap is hit.
                    member["verify_split"]=_stamp(lease.begin+(lease.end-lease.begin)/2)
                self.db.execute("""UPDATE connector_runtime SET window_begin=NULL,window_end=NULL,cursor=?
                    WHERE instance_id=?""",(_json(ts.reset_cursor(lease.cursor)),
                                            lease.instance_id))
                detail=((detail or "")[:420]+" TwexAPI gap check failed. Live polling will retry first.").strip()
                accounting["last_poll_error"]["detail"]=detail
            elif rewind:
                # A rejected Fx request says nothing about the Twex cursor
                # it replaced. Keep it even if no fallback page ever settled.
                member=accounting["author_schedule"][lease.author_key]
                if (accounting["window"].get("initial_backfill") and not lease.history_retry
                        and member.get("last_timeline_backend")=="twitter"
                        and lease.cursor["cursor"].startswith(twex.PREFIX)):
                    member.setdefault("twex_resume",{"cursor":lease.cursor,
                        "reached_at":accounting["window"].get("reached_at")})
                # Preserve the original initial cutoff (including an
                # established from-now floor) and accumulated window counts.
                reset=ts.reset_cursor(lease.cursor)
                self.db.execute("UPDATE connector_runtime SET cursor=? WHERE instance_id=?",
                                (_json(reset),lease.instance_id))
                detail=(detail or "Provider page unavailable.")[:440]+" Pagination restarted; incomplete window retained."
                accounting["last_poll_error"]["detail"]=detail
            failure=accounting["last_poll_error"]
            _record_activity(accounting,now,poll_errors=1,error={**failure,"failure_count":failures,
                "scope":"poll","author_key":(urlsplit(lease.author_key).netloc if lease.definition.kind in ws.FEED_KINDS else lease.author_key.rsplit("/",1)[-1]) if lease.author_key else None,
                })
            self.db.execute("""UPDATE connector_runtime SET failure_count=?,error_code=?,due_at=?,lease_until=NULL,counts=?
                            WHERE instance_id=?""",(failures,code,retry_at,_json(accounting),lease.instance_id))
            if lease.author_key is not None:
                self._checkpoint_author(lease,failure=failure)
        if lease.live:
            lease.live.finish("failed",code=code,detail=detail,phase=phase,retained=admitting,due_at=retry_at,
                              failure_count=failures,response_id=response_id,**context)
        logging.getLogger(__name__).warning(
            "Connector poll failed (kind=%s reason=%s attempt=%d retry_at=%s)",
            lease.definition.kind,code,failures,retry_at,
        )
        self._apply_pending_configuration(lease.instance_id)
        return {"error_detail":detail}

    def record_archive_failure(self,instance_id,source_key,job_id,error,response,now):
        accounting=_poll_counts(self._row(instance_id)["counts"])
        if response:
            record_http_failure(accounting,response,now)
        _record_activity(accounting,now,archive_errors=1,
                         error={**error,"scope":"archive","author_key":source_key,"job_id":job_id})
        self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(_json(accounting),instance_id))

    def poll(self,actor: Actor,instance_id: str,*,expected_revision: int | None=None,
             expected_generation: str | None=None,manual: bool=True,author_url: str | None=None) -> dict:
        return run_inline(self.poll_steps(actor,instance_id,expected_revision=expected_revision,
            expected_generation=expected_generation,manual=manual,author_url=author_url),provider_reads=True)

    def _deferred_poll(self,row,live,due,provider=None,*,reason="provider_pacing",fallback=None):
        """Keep the actual gate and its counters with this attempt across quota resets."""
        details={}
        if reason=="provider_pacing":
            kind=json.loads(row["definition"])["kind"]
            services=backends(self.registry[kind])
            if provider is None and len(services)==1:
                provider=next(iter(services))
            if provider in services:
                now=self.clock()
                rate=rate_limits.limits(self.db,provider,now)
                wait=rate["reason"]
                if not wait and kind=="twitter" and (ts.provider_backoff(self.db,now,provider)
                                                      or ts.provider_timing(self.db,now,provider)[1]):
                    wait="provider_backoff"
                details.update(deferred_backend=provider,wait_reason=wait or "provider_pacing")
                if wait=="hourly_cutoff":
                    details.update(request_count=rate["attempts"],request_limit=rate["configured_per_hour"])
        if live:
            live.finish("deferred",code=reason,due_at=due,**details,
                        **({"fallback_reason":fallback} if fallback else {}))
        return {"deferred_until":due,"deferred_reason":reason,**details}

    def poll_steps(self,actor: Actor,instance_id: str,*,expected_revision: int | None=None,
                   expected_generation: str | None=None,manual: bool=True,author_url: str | None=None,
                   backend=None,mutate: Callable=lambda work:work(),verify=False,include_view: bool=True):
        details=yield from self._poll_steps(actor,instance_id,expected_revision=expected_revision,
            expected_generation=expected_generation,manual=manual,author_url=author_url,
            backend=backend,mutate=mutate,verify=verify)
        result=self.step_result(instance_id,include_view)
        if details:
            result.update(details)
        return result

    def _poll_steps(self,actor,instance_id,*,expected_revision,expected_generation,manual,author_url,
                    backend,mutate,verify):
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if (expected_revision is not None and expected_revision!=row["config_revision"] or
                expected_generation is not None and expected_generation!=row["generation"]):
            raise Conflict("connector revision or generation changed")
        self.library.recover()
        if self._apply_pending_configuration(instance_id):
            expected_revision=self._row(instance_id)["config_revision"]
        row=self._row(instance_id)
        author_key=None
        # The author's Poll now button checks the head. Continue catch-up
        # explicitly selects the paid gap, even when both lanes are due.
        live_only=author_url is not None and not verify
        if verify and (not manual or not author_url or json.loads(row["definition"])["kind"]!="twitter"):
            raise CoreError("Select an X author to verify freshness.")
        if json.loads(row["definition"])["kind"] in ws.WATCH_KINDS:
            if row["lease_until"] and row["lease_until"]>_stamp(self.clock()) and not self._leases(row,_stamp(self.clock())):
                raise Conflict("connector lease is still active")
            _,config,accounts,_=self._watch_state(row,live_only=live_only)
            pending=self._pending_sources(instance_id)
            requested=ws.watch_key(author_url,json.loads(row["definition"])["kind"]) if author_url is not None else None
            if requested is not None:
                if not manual or requested not in accounts:
                    raise CoreError("unknown or ineligible watched author")
            instant=self.clock()
            kind=json.loads(row["definition"])["kind"]
            if backend is not None:
                config,pending=self._for_backend(row["generation"],kind,backend,config,accounts,pending,self._leases(row,_stamp(instant)))
            if verify:
                state=accounts[requested]
                if not twex.configured(self.library.installation.state) or twex.status(self.library.installation.state).get("exhausted"):
                    raise CoreError("A TwexAPI key and available credits are required.")
                if not twitter_freshness.available(state,requested in pending,retry_head=True):
                    raise Conflict("Wait for a completed live window before verifying freshness.")
                if state.get("verification_tail") and config.catchup_limit(next(
                        a for a in config.accounts if ws.member_key(a)==requested))<0:
                    raise Conflict("Enable TwexAPI catch-up pages to continue the saved gap.")
                author_key=requested
                gate,_=ts.provider_timing(self.db,instant,"twexapi")
            else:
                author_key,gate=self._backend_choice(kind,config,accounts,instant,pending,instance_id=instance_id,
                                                       manual=manual,requested=requested)
            paced=gate>_stamp(instant)
            if paced or author_key is None:
                reason="provider_pacing" if paced else "no_author_due"
                due=gate if paced else ws.schedule_due(config,accounts,instant)
                live=self.live_polls.start(row["collection"],row["generation"],kind,author_key,"manual") if manual else None
                provider=backend
                if author_key and len(backends(self.registry[kind]))>1:
                    member=next(a for a in config.accounts if ws.member_key(a)==author_key)
                    provider=self.registry[kind].backend_selector(config,self.library.installation.state)(member,accounts[author_key])
                return self._deferred_poll(row,live,due,"twexapi" if verify else provider,reason=reason)
        elif author_url is not None:
            raise ValueError("source selection requires a watch-list connector")
        elif not self._pending_sources(instance_id):
            instant=self.clock()
            kind=json.loads(row["definition"])["kind"]
            gate=rate_limits.live_gate(self.db,kind,instant)
            if gate>_stamp(instant):
                return self._deferred_poll(row,None,gate,kind)
        privacy_only=not manual and json.loads(row["definition"])["kind"]=="twitter" and accounts[author_key].get("protected")
        lease=self._claim(actor,instance_id,expected_revision,expected_generation,author_key=author_key,
                          verify=verify,live_only=live_only,privacy_only=privacy_only)
        live=self.live_polls.start(lease.definition.collection,lease.generation,lease.definition.kind,
            author_key,"manual" if manual else "scheduled",lease.page,mutate=mutate)
        lease=replace(lease,live=live)
        try:
            self.library.require_promotion_fence(lease.definition.collection)
            resumed=self._batch(lease) is not None
            # Poll now can resolve a previous inconclusive profile (including
            # pre-upgrade checks) before buying another timeline page.
            recheck=lease.definition.kind=="twitter" and (accounts[author_key].get("protected") or
                live_only and accounts[author_key].get("profile_check_after"))
            if not resumed or recheck:
                _,adapter,config=validate(lease.definition,self.registry)
                limits=PollLimits(**lease.definition.budget.model_dump())
                queried=False
                subscriber = lease.definition.kind=="substack" and config.feeds[0].acquisition=="subscriber"
                def transport(url,size,host,**options):
                    nonlocal queried
                    queried=True
                    return self._provider_get(lease,url,size,host,mutate,
                        subscriber=subscriber and urlsplit(url).path.startswith("/api/v1/posts/"),**options)
                hosts=adapter.hosts(config)
                if lease.spot_check:
                    hosts=hosts|{twex.HOST}
                get=scoped_fetch(hosts,transport,limits,time.monotonic()+limits.seconds)
                if privacy_only:
                    live.step("discovery",workload="privacy")
                    return (yield from self._privacy_probe(lease,config.accounts[0],get))
                if recheck:
                    held=yield from self._check_protection(lease,config.accounts[0],accounts[author_key],get,force=True)
                    if held:
                        return held
                    accounts[author_key]=self._watch_state(self._row(instance_id))[2][author_key]
                    queried=False
            if not resumed:
                if lease.definition.kind=="twitter":
                    workload="catchup" if lease.catchup else "verification" if lease.spot_check else "gap" if lease.reconcile else "backfill" if lease.usage_lane=="history" else "live"
                    live.step("discovery",workload=workload,
                              boundary_check=workload!="live" and bool((lease.cursor or {}).get("older_pages")),
                              empty_retry=bool((lease.cursor or {}).get("empty_retry")),
                              thread_policy=config.lookup_policy(config.accounts[0],free_timeline=lease.free_timeline))
                    account=config.accounts[0]
                    ready=config.uses_twex(account) and twex.configured(self.library.installation.state)
                    enabled=(ready and not twex.status(self.library.installation.state).get("exhausted")
                             and ts.live_provider(config,account,accounts[author_key])=="twexapi")
                    paid_retry=(enabled and config.adaptive(account) and not lease.history_retry
                                and accounts[author_key].get("routing",{}).get("until","")>_stamp(self.clock())
                                and not twex.status(self.library.installation.state).get("exhausted"))
                    if lease.spot_check:
                        enabled=True
                    elif paid_retry:
                        live.step("fallback",detail="FxTwitter author cooldown",target="twexapi")
                    if accounts[author_key].get("fallback_pending"):
                        enabled=False
                        live.step("fallback",detail="Resuming deferred fallback",target="twitter")
                    if lease.reconcile and not enabled:
                        raise ValueError("TwexAPI unavailable for timeline reconciliation")
                    free_get=get
                    get=twex.route(self.library.installation.state,enabled,get,
                                   require_twex=lease.spot_check or (lease.history_retry and config.uses_twex(account)) or paid_retry,
                                   prefer_fx=ready and (config.hybrid(account) or lease.free_timeline),
                                   search_since=int(lease.begin.timestamp()) if lease.reconcile else None,
                                   search_until=int(lease.end.timestamp())+1 if lease.reconcile else None,
                                   include_reposts=config.accounts[0].include_reposts,
                                   check_balance=not (recheck or lease.catchup or lease.reconcile or lease.history_retry) and limits.requests>=3 and limits.bytes>twex.MAX_PAGE_BYTES+twex.BALANCE_BYTES)
                else:
                    live.step("discovery")
                classification=classifier.settings(self.db,lease.definition.collection)
                policy=lease.definition.resolve_policy(classification[1].defaults,lease.research_priority)
                context=PollContext(instance_id,lease.cursor,self.clock(),lease.deadline,lease.begin,lease.end,
                                    lease.definition.initial_mode,lease.definition.admission_default or AdmissionPolicy.STAGE,
                                    limits,get,policy,live_window=lease.usage_lane!="history",head_sample=lease.spot_check,
                                    previous_error=accounts[author_key]["error_code"]
                                    if lease.definition.kind=="twitter" else None,
                                    previous_pages=tuple(accounts[author_key]["verification_tail"]["recent_pages"]) if lease.catchup else
                                    tuple(accounts[author_key].get("recent_pages",()))
                                    if lease.definition.kind=="twitter" and lease.usage_lane=="history" and not lease.reconcile else ())
                backfill=lease.definition.kind=="twitter" and lease.usage_lane=="history" and not lease.reconcile
                try:
                    if backfill:
                        result=yield self._backfill_io(lease,adapter,config,context,mutate)
                    else:
                        result=yield self._discovery_io(lease,lambda:adapter.poll(config,context))
                except TimelineReplay as replay:
                    if lease.catchup:
                        raise
                    return self._pause_backfill(lease,replay)
                except (OSError,ValueError) as error:
                    if (lease.definition.kind=="twitter" and not lease.reconcile
                            and isinstance(error,HTTPError) and error.code in (401,403,404)
                            and urlsplit(error.url).path.endswith(("/statuses","/tweets-replies/page"))):
                        held=yield from self._check_protection(lease,account,accounts[author_key],get,
                            force=verify)
                        if held:
                            return held
                    # Missing timelines and rejected cursors stay local. HTTP
                    # 429 has its own installation-wide Retry-After gate.
                    if (lease.definition.kind=="twitter" and queried and
                            not (isinstance(error,HTTPError) and 400<=error.code<500 and error.code!=408)):
                        self._record_timeline_outcome(lease,success=False)
                    raise
                if lease.definition.kind=="twitter":
                    if (queried and not lease.reconcile and isinstance(result,TwitterPage)
                            and not result.scanned and not result.filtered_page and not (lease.cursor or {}).get("cursor")):
                        held=yield from self._check_protection(lease,account,accounts[author_key],get,
                            force=verify)
                        if held:
                            return held
                    if queried:
                        if lease.free_timeline and not enabled and lease.usage_lane=="adaptive" and isinstance(result,TwitterPage):
                            twex.usage.record(self.library.installation.state,"adaptive","free",result.scanned)
                        self._record_timeline_outcome(lease,success=True)
                    lookup=free_get if lease.spot_check and not config.uses_twex(account) else get
                    if not backfill and (enrich:=self._twitter_enrichment(lease,result,lookup)):
                        result=yield self._discovery_io(lease,enrich)
                if lease.definition.kind in ws.FEED_KINDS:
                    self._fence(lease)
                    result,public_updates=reconcile_live(self,lease,result)
                else:
                    public_updates=()
                if subscriber:
                    result=yield from self._subscriber_observations(lease,result,adapter,config.feeds[0],get)
                    self._fence(lease)
                    result=reconcile_article_update(self,lease,result)
                elif lease.definition.kind=="substack":
                    if public_updates:
                        result,unavailable=yield from self._public_archive_observations(
                            lease,result,adapter,config.feeds[0],get,public_updates)
                        self._fence(lease)
                        result=reconcile_article_update(self,lease,result,unavailable)
                    # Disabling subscriber acquisition must not downgrade
                    # an already acquired version of the same RSS item.
                    result=replace(result,items=tuple(
                        replace(item,revision_key=subscriber_revision(item.revision_key))
                        if item.change=="upsert" and self.db.execute(
                            "SELECT 1 FROM connector_items WHERE instance_id=? AND item_key=?",
                            (lease.instance_id,rss_receipt_key(lease.author_key,
                                fingerprint([item.provider_item_id,subscriber_revision(item.revision_key)])))).fetchone()
                        else item for item in result.items))
                yield from file_work.prepare(self.library, tuple(item.input for item in result.items))
                self._fence(lease)
                self._freeze(lease,result,classification=classification)
            return (yield from self._admit_steps(lease,mutate,resumed=resumed))
        except rate_limits.Deferred as wait:
            due=wait.args[0]
            with self.db:
                self._fence(lease)
                self.db.execute("UPDATE connector_runtime SET due_at=?,lease_until=NULL WHERE instance_id=?",
                                (due,instance_id))
                if author_key:
                    self._checkpoint_author(lease)
            return self._deferred_poll(self._row(instance_id),live,due,wait.provider)
        except FallbackDeferred as wait:
            due=wait.args[0]
            with self.db:
                self._fence(lease)
                root=_poll_counts(self._row(instance_id)["counts"])
                root["author_schedule"][author_key]["fallback_pending"]=True
                self.db.execute("UPDATE connector_runtime SET due_at=?,counts=? WHERE instance_id=?",
                                (due,_json(root),instance_id))
                self._checkpoint_author(lease)
            return self._deferred_poll(self._row(instance_id),live,due,"twitter",fallback="Waiting for FxTwitter")
        except LeaseLost:
            raise
        except Exception as exc:
            # A post-checkpoint scratch cleanup failure is visible via the
            # pending cleanup row, not a failed or repeated provider poll.
            try:
                row=self._row(instance_id)
            except CoreError:
                raise LeaseLost("connector was removed") from exc
            if row["lease_until"] is None and row["lease_epoch"]==lease.epoch and self._lease_revision_matches(row,lease):
                return
            failed=self._fail(lease,exc)
            if manual and not lease.spot_check and lease.definition.kind=="twitter" and not accounts[author_key].get("adaptive_paid"):
                updated=self._watch_state(self._row(instance_id))[2][author_key]
                if (updated.get("adaptive_paid") and not updated.get("fallback_pending")
                        and updated["due_at"]<=_stamp(self.clock())):
                    return (yield from self._poll_steps(actor,instance_id,expected_generation=lease.generation,
                        expected_revision=lease.revision,manual=True,author_url=author_key,
                        backend=None,mutate=mutate,verify=False))
            return failed
        finally:
            # Also retire a lost lease or a generator closed on shutdown.
            live.finish("interrupted")

    def run_due(self,actor: Actor,*,limit: int=1) -> list[dict]:
        return run_inline(self.run_due_steps(actor,limit=limit),provider_reads=True)

    def _scheduler_failure(self,actor: Actor,row,phase: str,exc: Exception) -> dict:
        """Back off one connector without claiming or advancing a source window."""
        self._owner(actor,row["collection"])
        now=self.clock()
        current=self._row(row["id"])
        if (any(current[key]!=row[key] for key in ("generation","lease_epoch","config_revision"))
                or current["lease_until"] and current["lease_until"]>_stamp(now)):
            raise LeaseLost("connector changed during scheduler check") from exc
        counts=_poll_counts(current["counts"])
        failures=counts.get("scheduler_error",{}).get("failures",0)+1
        retry=_stamp(now+timedelta(seconds=_retry_delay(failures)))
        # Exception strings may include input payloads, credentials or local paths.
        code=("scheduler_configuration" if phase=="configuration" else
              "scheduler_storage" if isinstance(exc,(OSError,sqlite3.Error)) else
              "scheduler_validation" if isinstance(exc,(ValueError,Conflict,IntegrityError)) else
              "scheduler_preparation")
        error={"at":_stamp(now),"code":code,"phase":phase,"author_url":None,"detail":None,
               "retry_at":retry,"failures":failures}
        counts.update(scheduler_error=error,last_poll_error=error)
        _record_activity(counts,now,poll_errors=1,error={**error,"scope":"poll","author_key":None})
        with self.db:
            self.db.execute("UPDATE connector_runtime SET due_at=?,counts=? WHERE instance_id=?",
                            (retry,_json(counts),row["id"]))
        self.live_polls.start(row["collection"],row["generation"],"scheduler",None,"scheduled").finish(
            "failed",code=code,phase=phase,due_at=retry)
        # Avoid rebuilding a view that may itself require the failed configuration.
        return {"id":row["id"],"error_code":code,"scheduler_error":error,"due_at":retry}

    def settle_pending_configurations(self, actor: Actor) -> list[dict]:
        # A bad queued edit must not abort startup or prevent other edits.
        failures=[]
        if actor.can_manage_identity and actor.can_review:
            now=_stamp(self.clock())
            for record in self.db.execute("""SELECT i.id,i.collection FROM connector_instances i
                JOIN connector_runtime r ON r.instance_id=i.id
                WHERE json_type(r.counts,'$.pending_configuration')='object'
                AND coalesce(json_extract(r.counts,'$.scheduler_error.retry_at'),'')<=?
                AND (r.lease_until IS NULL OR r.lease_until<=?)
                AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)""",
                (now,now)).fetchall():
                if record["collection"] in actor.collections:
                    self._owner(actor,record["collection"])
                    row=self._row(record["id"])
                    try:
                        self._apply_pending_configuration(record["id"])
                    except Exception as exc:
                        failures.append(self._scheduler_failure(actor,row,"configuration",exc))
            # Existing initial X windows may still own frozen or buffered
            # admissions. Drain those before adopting the provider cursor.
            for record in self.db.execute("""SELECT i.id,i.collection FROM connector_instances i
                JOIN connector_runtime r ON r.instance_id=i.id
                WHERE i.enabled=1 AND json_extract(i.definition,'$.kind')='twitter'
                AND instr(i.definition,'"backfill"')>0
                AND coalesce(json_extract(r.counts,'$.scheduler_error.retry_at'),'')<=?
                AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)
                AND EXISTS (SELECT 1 FROM json_each(r.counts,'$.author_schedule') m WHERE
                    json_type(m.value,'$.history_retry')='object' OR
                    (json_extract(m.value,'$.last_completed_end') IS NULL AND json_extract(m.value,'$.shared_head') IS NULL))
                """,(now,)).fetchall():
                if record["collection"] in actor.collections:
                    row=self._row(record["id"])
                    try:
                        self._owner(actor,record["collection"])
                        self.archives.migrate_history(row)
                    except Exception as exc:
                        failures.append(self._scheduler_failure(actor,row,"configuration",exc))
        return failures

    def check_balance_steps(self, actor: Actor, *, automatic=False):
        """One installation-wide probe. Only an authoritative balance unlocks paid reads."""
        if not actor.can_manage_identity or not actor.can_review:
            raise CoreError("Connector management is not authorized.")
        state=self.library.installation.state
        now=self.clock()
        prior=twex.status(state)
        if automatic and (not prior.get("exhausted") or prior.get("next_check","")>_stamp(now)):
            return
        if not twex.configured(state):
            if automatic:
                return
            raise ActionConflict("Add a TwexAPI key in Settings → Credentials.")
        rate=rate_limits.limits(self.db,"twexapi",now)
        if rate["blocked_until"] or (automatic and ts.provider_timing(self.db,now,"twexapi")[0]>_stamp(now)):
            if automatic:
                return
            raise ActionConflict("TwexAPI is cooling down. Retry after "+rate["blocked_until"]+".")
        if prior.get("exhausted"):
            twex._update(state,next_check=_stamp(now+timedelta(days=1)))
        archive.live_attempt(self.db,"twexapi",now)
        def balance():
            # Account checks also share the scheduler's learned HTTP spacing.
            with pacing.request(state,"twexapi",rate):
                return twex.fetch(state,twex.BALANCE,twex.BALANCE_BYTES,twex.HOST)
        try:
            yield IO(balance,deadline=time.monotonic()+60)
        except (OSError,ProviderResponseError) as error:
            rate_limits.observe(self.db,"twexapi",self.clock(),None,error)
            detail=getattr(error,"twex_note",None) or "Could not read the TwexAPI balance. Check the key and retry."
            twex._update(state,check_error=detail)
            if automatic:
                return
            raise ActionConflict(detail) from None
        rate_limits.observe(self.db,"twexapi",self.clock(),None)
        if prior.get("exhausted") and not twex.status(state).get("exhausted"):
            # Only wake running archives explicitly waiting on credits.
            with self.db:
                self.db.execute("""UPDATE connector_archives SET due_at=? WHERE status='running'
                    AND json_type(state,'$.verify_cursor') IS NOT NULL AND json_extract(state,'$.exhausted')=1
                    AND NOT EXISTS (SELECT 1 FROM connector_instances i JOIN collection_transfers t
                        ON t.collection=i.collection WHERE i.id=connector_archives.instance_id)""",(_stamp(self.clock()),))
        return twex.usage.summary(state)

    def run_due_steps(self,actor: Actor,*,backend=None,limit: int=1,mutate: Callable=lambda work:work(),
                      include_view: bool=True):
        if (backend in (None,"twexapi") and actor.can_manage_identity and actor.can_review
                and twex.status(self.library.installation.state).get("exhausted")):
            yield from self.check_balance_steps(actor,automatic=True)
        failures=self.settle_pending_configurations(actor) if backend is None else []
        def failed(row,phase,exc):
            failures.append(self._scheduler_failure(actor,row,phase,exc))
        results=[]
        due=self.due(backend=backend,limit=limit,collections=actor.collections,on_error=failed)
        if due and (backend is None or backend in archive.QUOTA_PROVIDERS):
            # Never reserve capacity speculatively. If the archive is blocked
            # by a lease, endpoint gate or cooldown, dispatch live work now.
            historical=yield from self.archives.run_step(actor,backend=backend,mutate=mutate,
                                                         contended=True,include_view=include_view)
            if historical is not None:
                results.append(historical)
                if len(results)>=limit:
                    return failures+results
                due=self.due(backend=backend,limit=limit-len(results),collections=actor.collections,on_error=failed)
        for instance_id in due:
            row=self._row(instance_id)
            try:
                result=yield from self.poll_steps(actor,instance_id,manual=False,backend=backend,mutate=mutate,
                                                  include_view=include_view)
            except LeaseLost:
                raise
            except Exception as exc:
                failed(row,"preparation",exc)
            else:
                results.append(result)
        if len(results)<limit and backend in (None,"twexapi") and actor.can_manage_identity and actor.can_review:
            check=yield from twitter_bulk.step(self,actor,mutate,include_view=include_view)
            if check is not None:
                results.append(check)
        if len(results)<limit and not self.due(backend=backend,limit=1,collections=actor.collections,on_error=failed):
            historical=yield from self.archives.run_step(actor,backend=backend,mutate=mutate,include_view=include_view)
            if historical is not None:
                results.append(historical)
        return failures+results
