"""Durable X freshness sweeps in the connector's existing runtime checkpoint."""
from __future__ import annotations

from collections import Counter
import json
from math import ceil
from uuid import uuid4

from docsrc.acquisition import twex, twex_credits
from docsrc.core.commands import Conflict, CoreError
from docsrc.core.models import fingerprint
from . import twitter_freshness as fresh, twitter_schedule as ts, watch_schedule as ws
from .base import ScheduleDefinition

OPEN={"queued","checking","continuing"}
UNRESOLVED={"partial","error","inconclusive","unavailable","skipped","cancelled"}
WARNINGS={"suspected","behind","inconclusive","recovered"}


def _finish(job: dict, now: str) -> None:
    job["updated_at"]=now
    if not any(x["status"] in OPEN for x in job["sources"].values()):
        if job["status"]!="cancelled":
            job["status"]="completed"
        job["finished_at"]=now
        job.pop("wait",None)


def _entry(root: dict,key: str):
    jobs=root.get("freshness_runs")
    if jobs:
        job=jobs[0]
        entry=job["sources"].get(key)
        if (entry and (entry["status"] in OPEN or entry.get("finishing")) and
                (job["status"]=="running" or entry["status"]=="checking" or entry.get("finishing")) and
                entry["membership"]==root["author_schedule"][key]["created_at"]):
            entry.pop("finishing",None)
            return job,entry
    return None,None


def settle(root: dict,key: str,now: str,plan: dict,counts: dict) -> None:
    """Called inside the same transaction as intake, cursor and window settlement."""
    job,entry=_entry(root,key)
    if not entry:
        return
    state=root["author_schedule"][key]
    tail=state.get("verification_tail")
    page=plan.get("live_page") or {}
    entry["pages"]+=1
    entry["missed"]+=plan.get("late",0)
    entry["credits"]+=page.get("estimated_credits",0)
    entry["counts"]=dict(Counter(entry["counts"])+Counter(counts))
    entry["at"]=now
    if tail:
        entry["status"]="partial" if (tail.get("failed") or tail.get("blocked") or
            fresh.at_limit(tail,entry["limit"]) or job["status"]=="cancelled") else "continuing"
        if entry["status"]=="continuing" or job["status"]=="cancelled":
            # The sweep owns its next page, including while paused.
            tail["bulk_hold"]=True
        entry["reached_at"]=tail.get("reached_at")
    elif state.get("freshness",{}).get("inconclusive"):
        entry["status"]="inconclusive"
    elif state.get("freshness_catchup"):
        entry["status"]="partial"
    else:
        entry["status"]="recovered" if entry["missed"] else "caught_up" if entry["continued"] else "current"
    _finish(job,now)


def failed(root: dict,key: str,now: str,error: dict | None=None) -> None:
    job,entry=_entry(root,key)
    if not entry:
        return
    if root["author_schedule"][key].get("protected"):
        entry.update(status="private",at=now)
    elif error:
        code=error["code"]
        entry.update(status="unavailable" if code in ("http_404","http_410") else "error",
                     error=code,phase=error["phase"],at=now)
    else:
        return
    _finish(job,now)


def _eligible(source: dict) -> bool:
    return source["enabled"] and not source.get("protected") and source["freshness"]["can_verify"]


def _targets(view: dict,retry: bool) -> dict:
    prior=view.get("freshness_runs",[])
    last=prior[0]["sources"] if prior else {}
    targets={}
    for source in view["authors"]:
        if not _eligible(source):
            continue
        key=ws.watch_key(source["author_url"],"twitter")
        old=last.get(key)
        f=source["freshness"]
        if retry:
            if not old or old["membership"]!=source["monitoring_started_at"] or old["status"] not in UNRESOLVED:
                continue
            if old["status"]=="partial" and not f.get("catchup") and f["status"]!="behind":
                continue
            if (f.get("verified_at") or "")>old["at"] and f["status"] not in ("behind","suspected","inconclusive"):
                continue
        elif f["status"] not in WARNINGS:
            continue
        targets[key]=dict(url=source["author_url"],membership=source["monitoring_started_at"],
            backend=source["configured_backend"],limit=f["catchup_pages"],continued=bool(f.get("catchup")),
            status="queued",pages=0,credits=0,missed=0,counts={})
    return targets


def project(view: dict,root: dict) -> None:
    jobs=root.get("freshness_runs",[])
    view["freshness_runs"]=jobs
    # Confirmation tokens bind the exact source set and settings to this generation.
    options=view["freshness_actions"]={}
    latest=jobs[0] if jobs else {}
    token=[view["generation"],view["revision"],latest.get("id"),latest.get("status"),latest.get("control_revision",0)]
    if latest.get("status") in ("running","paused"):
        options["control"]=fingerprint(token)
        return
    for action in ("start","retry"):
        targets=_targets(view,action=="retry")
        if targets:
            options[action]=dict(count=len(targets),unlimited=sum(x["limit"]==0 for x in targets.values()),
                                 digest=fingerprint([token,action,targets]))
    advice=[]
    for source in view["authors"]:
        if source["configured_backend"]!="twitter" or not source["enabled"] or source["protected"]:
            continue
        key=ws.watch_key(source["author_url"],"twitter")
        hits=[r for job in jobs if (r:=job["sources"].get(key)) and r["membership"]==source["monitoring_started_at"]
              and r["backend"]=="twitter" and r["status"]=="recovered" and r["missed"] and not r["continued"]]
        if len(hits)<2:
            continue
        sample=source.get("timeline_sample") or {}
        size=sample.get("returned",0)/sample["pages"] if sample.get("pages") else view["definition"]["settings"].get("page_size",20)
        interval=source.get("interval_seconds")
        advice.append(dict(url=source["author_url"],runs=len(hits),missed=sum(r["missed"] for r in hits),
            daily=ceil(86400/interval*twex_credits.estimate("page",round(size))) if interval else None))
    if advice:
        options["apply"]=dict(sources=advice,digest=fingerprint([token,"apply",advice]))


def _save(scheduler,instance_id,root):
    with scheduler.db:
        scheduler.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
            (json.dumps(root,separators=(",",":"),allow_nan=False),instance_id))


def control(scheduler,actor,instance_id,command):
    row=scheduler._row(instance_id)
    scheduler._owner(actor,row["collection"])
    if (row["generation"]!=command.generation or row["config_revision"]!=command.revision or
            json.loads(row["definition"])["kind"]!="twitter"):
        raise Conflict("Review the current X connector before continuing.")
    action=command.action.removeprefix("freshness_")
    view=scheduler._view(row)
    options=view["freshness_actions"]
    root=json.loads(row["counts"])
    jobs=root.setdefault("freshness_runs",[])
    now=ws.stamp(scheduler.clock())
    if action in {"pause","resume","cancel"}:
        if not command.digest or options.get("control")!=command.digest:
            raise Conflict("Freshness run changed. Refresh the report.")
        job=jobs[0]
        job["control_revision"]=job.get("control_revision",0)+1
        job.update(status={"pause":"paused","resume":"running","cancel":"cancelled"}[action],updated_at=now)
        job.pop("wait",None)
        if action=="cancel":
            active=scheduler._leases(row,now)
            for key,entry in job["sources"].items():
                if entry["status"] in OPEN:
                    if entry["status"]=="checking" and key in active:
                        entry["finishing"]=True
                    entry.update(status="cancelled",at=now)
            job["finished_at"]=now
    else:
        proposal=options.get(action)
        if not proposal or proposal["digest"]!=command.digest or root.get("pending_configuration"):
            raise Conflict("Eligible sources or settings changed. Review the updated list.")
        definition=ScheduleDefinition.model_validate_json(row["definition"])
        if action=="apply":
            urls={a["url"] for a in proposal["sources"]}
            for account in definition.settings["accounts"]:
                if account["author_url"] in urls:
                    account["backend"]="twexapi"
            return scheduler.configure(actor,definition,expected_revision=command.revision)
        if not row["enabled"]:
            raise Conflict("Resume the connector first.")
        sources=_targets(view,action=="retry")
        job=dict(id=uuid4().hex,started_at=now,updated_at=now,status="running",sources=sources)
        if action=="retry":
            job["retry_of"]=jobs[0]["id"]
        jobs.insert(0,job)
        del jobs[ws.settings(definition).recovery_history_limit:]
    _save(scheduler,instance_id,root)
    return scheduler._view(scheduler._row(instance_id))


def step(scheduler,actor,mutate):
    """One verification page per turn. Normal live polls get first use of the lane."""
    instant=scheduler.clock()
    now=ws.stamp(instant)
    rows=scheduler.db.execute("""SELECT i.id,i.collection FROM connector_instances i
        JOIN connector_runtime r ON i.id=r.instance_id WHERE i.enabled=1
        AND json_extract(i.definition,'$.kind')='twitter'
        AND json_extract(r.counts,'$.freshness_runs[0].status')='running'
        AND NOT EXISTS(SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)
        ORDER BY json_extract(r.counts,'$.freshness_runs[0].updated_at')""").fetchall()
    for record in rows:
        if record["collection"] not in actor.collections:
            continue
        instance=record["id"]
        scheduler._owner(actor,record["collection"])
        row=scheduler._row(instance)
        root=json.loads(row["counts"])
        job=root["freshness_runs"][0]
        active=scheduler._leases(row,now)
        if any(x["backend"]=="twexapi" for x in active.values()):
            continue
        gate,_=ts.provider_timing(scheduler.db,instant,"twexapi")
        wait=None
        if root.get("pending_configuration"):
            wait="Waiting for connector settings"
        elif not twex.configured(scheduler.library.installation.state) or twex.status(scheduler.library.installation.state).get("exhausted"):
            wait="Waiting for a TwexAPI key and available credits"
        elif gate>now:
            wait="Waiting for TwexAPI"
        if wait:
            if job.get("wait")!=wait or job.get("next_at")!=gate and gate>now:
                job.update(wait=wait,next_at=gate if gate>now else None)
                _save(scheduler,instance,root)
            continue
        config=ws.settings(ScheduleDefinition.model_validate_json(row["definition"]))
        accounts={ws.member_key(a):a for a in config.accounts}
        pending=scheduler._pending_sources(instance)
        changed=False
        for key,entry in job["sources"].items():
            if entry["status"] not in OPEN or key in active:
                continue
            state=root["author_schedule"].get(key)
            account=accounts.get(key)
            if (not state or not account or not account.enabled or state["created_at"]!=entry["membership"]
                    or config.catchup_limit(account)!=entry["limit"]):
                entry.update(status="skipped",at=now)
                changed=True
                continue
            if state.get("protected"):
                entry.update(status="private",at=now)
                changed=True
                continue
            # An interrupted sample without a frozen batch can be claimed again.
            # Keep the durable tail and leave frozen intake for normal settlement.
            if (entry["status"]=="checking" and key not in pending and state.get("window_begin")
                    and (state["counts"]["window"] or {}).get("head_sample")):
                state.update(window_begin=None,window_end=None)
                changed=True
            if not fresh.available(state,key in pending,retry_head=True):
                continue
            if entry["continued"] and not state.get("verification_tail"):
                entry.update(status="caught_up",at=now)
                changed=True
                continue
            entry.update(status="checking",at=now)
            job.update(updated_at=now,wait=None,next_at=None)
            _save(scheduler,instance,root)
            return (yield from scheduler.poll_steps(actor,instance,expected_generation=row["generation"],
                expected_revision=row["config_revision"],author_url=entry["url"],verify=True,mutate=mutate))
        if changed or job.get("wait")!="Waiting for open windows or retained batches":
            job.update(wait="Waiting for open windows or retained batches",next_at=None)
            _finish(job,now)
            _save(scheduler,instance,root)
    return None
