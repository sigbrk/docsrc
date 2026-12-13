"""The one scheduler: typed configuration, durable frozen batches and shared intake.

The caller owns the installation writer lock. No adapter runs inside a DB
transaction. Frozen inputs use the existing prepared-packet codec; the
ordinary Save/Stage lifecycle owns accepted content, not this scheduler.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
import re
import shutil
import time
from typing import Any, Callable
from urllib.error import HTTPError
from uuid import uuid4

from docsrc.acquisition.dispatch import MULTI_PROFILES, acquisition_cache_key, validate_request
from docsrc.acquisition.identity_hint import acquisition_identity
from docsrc.acquisition.network import fetch, failure_detail, NetworkFailure, ProviderResponseError
from docsrc.core.commands import Actor, Conflict, CoreError, IntegrityError, IntakeRequest
from docsrc.core.filesystem import MAX_PACKET_BYTES, checked_dir, fsync_dir, write_new
from docsrc.core.intake import acquire
from docsrc.core.library import Library, packet_fingerprint
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, DocumentPacket, SourceIdentity, fingerprint
from docsrc.core.prepared import encode_packets, encode_request, decode_packet, decode_request
from docsrc.core.retention import identity_digest
from .base import Discovery, Fetcher, PollContext, PollLimits, PollResult, PollBudgetExceeded, ScheduleDefinition, SourceConnector, scoped_fetch
from .registry import CONNECTORS, validate
from . import twitter_schedule as ts
from .twitter import TwitterSettings
from docsrc.acquisition.tweet_timeline import canonical_author

MAX_CONFIG_BYTES=65536
MAX_CURSOR_BYTES=65536
MAX_BATCH_BYTES=MAX_PACKET_BYTES
MAX_INSTANCES=100
OVERLAP=timedelta(days=1)


def _json(value: object) -> str:
    return json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(",",":"),allow_nan=False)


def _poll_counts(value: str) -> dict:
    """Keep the public per-page counts while retaining window accounting."""
    stored=json.loads(value)
    if "page" in stored:
        return stored
    # Existing flat counts describe only the last page, not its whole window.
    return {"page":stored,"window":None}


def _stamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("scheduler clock must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _fetch(url: str,size: int,host: str) -> bytes:
    # Match the working manual tweet transport's request headers and read
    # deadlines, without relaxing the connector's scoped-origin policy.
    options={"user_agent":"ingest-source/1.0 (local tweet archive)","accept":"application/json",
             "timeout":15,"read_seconds":45} if host=="api.fxtwitter.com" else {}
    data=fetch(url,size,host,http_errors=True,**options)
    if not isinstance(data,bytes):
        raise ValueError("unexpected connector fetch result")
    return data


class LeaseLost(Conflict):
    pass


class BudgetExceeded(CoreError):
    pass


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


def recover_batches(library: Library) -> None:
    """Only remove scratch explicitly allocated by a durable intent.

    A writing batch has never admitted an item. A cleanup batch has already
    checkpointed all items. A ready batch is never deleted by recovery.
    """
    for row in library.db.execute("SELECT * FROM connector_batches WHERE state IN ('writing','cleanup')").fetchall():
        if not re.fullmatch(r"connector-[0-9a-f]{32}",row["work_id"]):
            raise IntegrityError("invalid connector work identity")
        path=library.installation.work/row["work_id"]
        if os.path.lexists(path):
            checked_dir(path)
            shutil.rmtree(path)
            fsync_dir(path.parent)
        with library.db:
            library.db.execute("DELETE FROM connector_batches WHERE instance_id=? AND state=?",
                               (row["instance_id"],row["state"]))


class Scheduler:
    def __init__(self, library: Library, *, registry: Mapping[str,SourceConnector[Any]]=CONNECTORS,
                 get: Fetcher=_fetch, clock: Callable[[],datetime]=lambda: datetime.now(timezone.utc)):
        self.library=library
        self.db=library.db
        self.registry=registry
        self.get=get
        self.clock=clock

    def _owner(self,actor: Actor,collection: str) -> None:
        actor.require(collection,save=True)
        from docsrc.core.collections import require_collection_writable
        require_collection_writable(self.db,collection)
        if not actor.can_manage_identity or not actor.can_review:
            raise CoreError("connector management is not authorized")

    def catalogue(self) -> list[dict]:
        return [{"kind":kind,"label":adapter.label,"contract_version":adapter.contract_version,
                 "start_modes":adapter.start_modes,"settings_schema":adapter.config_model.model_json_schema()}
                for kind,adapter in sorted(self.registry.items())]

    def _row(self,instance_id: str):
        row=self.db.execute("""SELECT i.*,r.cursor,r.due_at,r.window_begin,r.window_end,r.last_completed_end,
            r.last_attempt,r.last_success,r.lease_epoch,r.lease_until,r.failure_count,r.coverage,r.counts,r.error_code
            FROM connector_instances i JOIN connector_runtime r ON r.instance_id=i.id WHERE i.id=?""",
                            (instance_id,)).fetchone()
        if row is None:
            raise CoreError("unknown connector instance")
        return row

    def _twitter_state(self,row):
        definition=ScheduleDefinition.model_validate_json(row["definition"])
        config=TwitterSettings.model_validate(definition.settings)
        accounts,selected=ts.states(row,definition,config,self.clock())
        return definition,config,accounts,selected

    def _view(self,row) -> dict:
        batch=self.db.execute("SELECT state,plan FROM connector_batches WHERE instance_id=?",(row["id"],)).fetchone()
        definition=json.loads(row["definition"])
        accounting=_poll_counts(row["counts"])
        # The durable disposition ledger is authoritative even for connectors
        # that finished a scan before window accounting was introduced.
        totals={item["disposition"]:item["n"] for item in self.db.execute(
            "SELECT disposition,count(*) AS n FROM connector_items WHERE instance_id=? GROUP BY disposition",
            (row["id"],))}
        active=bool(row["lease_until"] and row["lease_until"]>_stamp(self.clock()))
        ready=bool(batch and batch["state"]=="ready")
        progress={"phase":"admitting" if active and ready else "discovering" if active else
                  "retry_pending" if ready else "idle","completed":0,"total":None,"counts":{}}
        if ready:
            plan=json.loads(batch["plan"])
            keys=[entry["item_key"] for entry in plan["items"]]
            counts=Counter(replayed=plan["replayed"])
            if keys:
                for item in self.db.execute("SELECT disposition,count(*) AS n FROM connector_items WHERE instance_id=? AND item_key IN ("+
                        ",".join("?" for _ in keys)+") GROUP BY disposition",(row["id"],*keys)):
                    counts[item["disposition"]]+=item["n"]
            progress.update(completed=sum(counts.values()),total=len(keys)+plan["replayed"],counts=dict(counts))
        extra={}
        if definition["kind"]=="twitter":
            model,config,schedules,selected=self._twitter_state(row)
            authors=[]
            now=self.clock()
            attribution=ts.intake_by_author(self.db,row,model,config,totals)
            unattributed=Counter(totals)
            for counts in attribution.values():
                unattributed.subtract(counts)
            for index,account in enumerate(config.accounts):
                key=canonical_author(account.author_url)
                state=schedules[key]
                cursor=json.loads(state["cursor"]) if state["cursor"] else {}
                if selected==key and (row["window_begin"] or active):
                    progress.update(account=account.author_url,account_number=index+1,
                                    accounts=len(config.accounts),page=cursor.get("pages",0)+1)
                mode,days=ts.effective_initial(model,account)
                anchor=datetime.fromisoformat(state["last_completed_end"] or state["created_at"])
                late=max(0,int((now-anchor).total_seconds())-config.max_interval_seconds) if account.enabled and row["enabled"] else 0
                authors.append({"author_url":account.author_url,"enabled":account.enabled,
                    "monitoring_reason":account.monitoring_reason,"initial_mode":mode,"backfill_days":days,
                    **{k:state[k] for k in ("due_at","last_attempt","last_success","last_completed_end","failure_count",
                          "error_code","coverage","window_begin","window_end","rate_per_day","interval_seconds")},
                    "window_summary":state["counts"]["window"],"counts":state["counts"]["page"],
                    "intake_totals":attribution.get(key,{}),"page":cursor.get("pages",0)+1,
                    "progress":dict(progress) if selected==key and (active or ready) else None,
                    "pending_batch":bool(ready and selected==key),"overdue_seconds":late})
            duplicates=self.db.execute("""SELECT count(*) FROM connector_instances WHERE collection=?
                AND json_extract(definition,'$.kind')='twitter'""",(row["collection"],)).fetchone()[0]>1
            extra={"authors":authors,"provider_schedule":ts.provider_capacity(self.db,now),
                   "unattributed_intake":{k:v for k,v in unattributed.items() if v>0},
                   "provider_next_at":ts.provider_gate(self.db,now),"duplicate_twitter_connectors":duplicates}
        return {"id":row["id"],"definition":definition,"revision":row["config_revision"],
                "generation":row["generation"],"enabled":bool(row["enabled"]),
                "due_at":row["due_at"],"last_attempt":row["last_attempt"],"last_success":row["last_success"],
                "lease_until":row["lease_until"],"failure_count":row["failure_count"],"coverage":row["coverage"],
                "counts":accounting["page"],"window_summary":accounting["window"],"intake_totals":totals,
                "error_code":row["error_code"],"progress":progress,
                "window_begin":row["window_begin"],"window_end":row["window_end"],
                "pending_batch":ready,
                "batch_digest":fingerprint(json.loads(batch["plan"])) if batch and batch["state"]=="ready" else None,**extra}

    def list(self,actor: Actor) -> list[dict]:
        return [self._view(self._row(r["id"])) for r in self.db.execute(
            "SELECT id,collection FROM connector_instances ORDER BY id").fetchall()
                if r["collection"] in actor.collections and actor.can_manage_identity and actor.can_review]

    def configure(self,actor: Actor,definition: ScheduleDefinition,*,expected_revision: int | None=None) -> dict:
        self._owner(actor,definition.collection)
        if not self.db.execute("SELECT 1 FROM collections WHERE id=?",(definition.collection,)).fetchone():
            raise CoreError("unknown connector collection")
        normalized,adapter,config=validate(definition,self.registry)
        encoded=_json(normalized.model_dump(mode="json"))
        if len(encoded.encode())>MAX_CONFIG_BYTES:
            raise ValueError("connector configuration exceeds budget")
        twitter=normalized.kind=="twitter" and isinstance(config,TwitterSettings)
        scope=fingerprint([normalized.collection,normalized.kind,adapter.identity_scope(config),
                           None if twitter else normalized.initial_mode,None if twitter else normalized.backfill_days,
                           adapter.contract_version])
        now=_stamp(self.clock())
        prior=self.db.execute("SELECT * FROM connector_instances WHERE id=?",(normalized.id,)).fetchone()
        with self.db:
            if prior is None:
                if expected_revision is not None:
                    raise Conflict("connector does not exist")
                if self.db.execute("SELECT count(*) FROM connector_instances").fetchone()[0]>=MAX_INSTANCES:
                    raise CoreError("connector instance limit reached")
                if twitter and self.db.execute("""SELECT 1 FROM connector_instances WHERE collection=?
                        AND json_extract(definition,'$.kind')='twitter'""",(normalized.collection,)).fetchone():
                    raise Conflict("this collection already has a Twitter connector; edit its watched authors")
                # Configuration never starts external work without explicit resume.
                self.db.execute("INSERT INTO connector_instances VALUES (?,?,?,?,?,1,0,?)",
                                (normalized.id,normalized.collection,uuid4().hex,encoded,scope,now))
                self.db.execute("INSERT INTO connector_runtime(instance_id,due_at) VALUES (?,?)",(normalized.id,now))
                if twitter:
                    row=self._row(normalized.id)
                    accounts,selected=ts.states(row,normalized,config,self.clock())
                    accounting={"page":{},"window":None,"author_schedule":accounts,"selected_author":selected,
                                "intake_by_author":{key:{} for key in accounts}}
                    self.db.execute("UPDATE connector_runtime SET counts=?,due_at=? WHERE instance_id=?",
                        (_json(accounting),ts.schedule_due(config,accounts,self.clock()),normalized.id))
            else:
                self._owner(actor,prior["collection"])
                if expected_revision!=prior["config_revision"]:
                    raise Conflict("connector revision changed; inspect before editing")
                if twitter:
                    row=self._row(normalized.id)
                    old_definition,old_config,accounts,selected=self._twitter_state(row)
                    if old_definition.kind!="twitter" or old_definition.collection!=normalized.collection or (
                            prior["scope_digest"] not in {scope,ts.legacy_scope(old_definition,old_config,adapter.contract_version)}):
                        raise Conflict("connector identity or collection changed")
                    if encoded!=prior["definition"] or scope!=prior["scope_digest"]:
                        if row["lease_until"] and row["lease_until"]>now or self.db.execute(
                                "SELECT 1 FROM connector_batches WHERE instance_id=?",(normalized.id,)).fetchone():
                            raise Conflict("finish the active poll or pending batch before editing watched authors")
                        attribution=ts.intake_by_author(self.db,row,old_definition,old_config)
                        accounts=ts.update_configuration(old_definition,old_config,normalized,config,accounts,self.clock())
                        accounting=_poll_counts(row["counts"])
                        accounting.update(author_schedule=accounts,selected_author=selected if selected in accounts else None,
                            intake_by_author={key:attribution.get(key,{}) for key in accounts})
                        self.db.execute("UPDATE connector_runtime SET counts=?,due_at=? WHERE instance_id=?",
                            (_json(accounting),ts.schedule_due(config,accounts,self.clock()),normalized.id))
                elif scope!=prior["scope_digest"]:
                    raise Conflict("identity, collection or initial window changed; create a new connector instance")
                if encoded!=prior["definition"] or scope!=prior["scope_digest"]:
                    self.db.execute("UPDATE connector_instances SET definition=?,scope_digest=?,config_revision=config_revision+1 WHERE id=?",
                                    (encoded,scope,normalized.id))
                    self.db.execute("UPDATE connector_runtime SET lease_epoch=lease_epoch+1,lease_until=NULL WHERE instance_id=?",
                                    (normalized.id,))
        return self._view(self._row(normalized.id))

    def merge_twitter(self,actor: Actor,target_id: str,source_id: str,*,target_revision: int,
                      target_generation: str,source_revision: int,source_generation: str) -> dict:
        """Explicit consolidation of settled watch lists, preserving both histories."""
        if target_id==source_id:
            raise ValueError("choose two distinct Twitter connectors")
        target,source=self._row(target_id),self._row(source_id)
        for row,revision,generation in ((target,target_revision,target_generation),(source,source_revision,source_generation)):
            self._owner(actor,row["collection"])
            if row["config_revision"]!=revision or row["generation"]!=generation:
                raise Conflict("connector revision or generation changed")
            if row["enabled"] or row["lease_until"] is not None or self.db.execute(
                    "SELECT 1 FROM connector_batches WHERE instance_id=?",(row["id"],)).fetchone():
                raise Conflict("pause both connectors and settle pending batches before consolidation")
        if target["collection"]!=source["collection"] or any(json.loads(row["definition"])["kind"]!="twitter" for row in (target,source)):
            raise Conflict("only Twitter connectors in the same collection can be consolidated")
        dest,config,accounts,selected=self._twitter_state(target)
        old,old_config,other,_=self._twitter_state(source)
        if set(accounts)&set(other):
            raise Conflict("watch lists overlap; inspect and remove duplicate authors before consolidation")
        if self.db.execute("""SELECT 1 FROM connector_items a JOIN connector_items b
                ON a.item_key=b.item_key OR a.request_id=b.request_id
                WHERE a.instance_id=? AND b.instance_id=? LIMIT 1""",(target_id,source_id)).fetchone():
            raise Conflict("connector intake histories overlap; consolidation would be ambiguous")
        if config.page_size!=old_config.page_size and any(s["window_begin"] for s in other.values()):
            raise Conflict("finish open source windows before merging connectors with different page sizes")
        transferred=[]
        for account in old_config.accounts:
            mode,days=ts.effective_initial(old,account)
            transferred.append(account.model_copy(update={"initial_mode":mode,"backfill_days":days,
                "admission":account.admission or old.admission_default,"media":account.media or old_config.default_media}))
        merged=TwitterSettings.model_validate({**config.model_dump(mode="json"),
            "accounts":[a.model_dump(mode="json") for a in [*config.accounts,*transferred]]})
        definition=dest.model_copy(update={"settings":merged.model_dump(mode="json")})
        encoded=_json(definition.model_dump(mode="json"))
        if len(encoded.encode())>MAX_CONFIG_BYTES:
            raise ValueError("merged connector configuration exceeds budget")
        accounts.update(other)
        for account in merged.accounts:
            state=accounts[canonical_author(account.author_url)]
            state["interval_seconds"]=ts.interval(definition,merged,account,state.get("rate_per_day"))
        accounting=_poll_counts(target["counts"])
        accounting.update(author_schedule=accounts,selected_author=selected,
            intake_by_author={**ts.intake_by_author(self.db,target,dest,config),
                              **ts.intake_by_author(self.db,source,old,old_config)})
        origin=_poll_counts(source["counts"])
        for key in ("provider_next_at","provider_pause_until"):
            values=[value for value in (accounting.get(key),origin.get(key)) if value]
            if values:
                accounting[key]=max(values)
        scope=fingerprint([definition.collection,definition.kind,self.registry["twitter"].identity_scope(merged),None,None,
                           self.registry["twitter"].contract_version])
        with self.db:
            self.db.execute("UPDATE connector_items SET instance_id=? WHERE instance_id=?",(target_id,source_id))
            self.db.execute("UPDATE connector_instances SET definition=?,scope_digest=?,config_revision=config_revision+1 WHERE id=?",
                            (encoded,scope,target_id))
            self.db.execute("UPDATE connector_runtime SET counts=?,due_at=?,lease_epoch=lease_epoch+1 WHERE instance_id=?",
                            (_json(accounting),ts.schedule_due(merged,accounts,self.clock()),target_id))
            self.db.execute("DELETE FROM connector_runtime WHERE instance_id=?",(source_id,))
            self.db.execute("DELETE FROM connector_instances WHERE id=?",(source_id,))
        return self._view(self._row(target_id))

    def control(self,actor: Actor,instance_id: str,expected_revision: int,*,enabled: bool) -> dict:
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if type(expected_revision) is not int or expected_revision!=row["config_revision"]:
            raise Conflict("connector revision changed")
        due=_stamp(self.clock())
        if json.loads(row["definition"])["kind"]=="twitter":
            _,config,accounts,selected=self._twitter_state(row)
            pending=selected if self.db.execute("SELECT 1 FROM connector_batches WHERE instance_id=? AND state='ready'",(instance_id,)).fetchone() else None
            due=ts.schedule_due(config,accounts,self.clock(),pending=pending)
        with self.db:
            self.db.execute("UPDATE connector_instances SET enabled=?,config_revision=config_revision+1 WHERE id=?",
                            (int(enabled),instance_id))
            self.db.execute("""UPDATE connector_runtime SET lease_epoch=lease_epoch+1,lease_until=NULL,
                              due_at=? WHERE instance_id=?""",(due,instance_id))
        return self._view(self._row(instance_id))

    def delete(self,actor: Actor,instance_id: str,expected_revision: int,generation: str) -> dict:
        """Remove a settled, paused schedule, never its shared intake records."""
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if (type(expected_revision) is not int or expected_revision!=row["config_revision"]
                or generation!=row["generation"]):
            raise Conflict("connector revision or generation changed; inspect before deleting")
        if row["enabled"] or row["lease_until"] is not None:
            raise Conflict("pause the connector before deleting")
        if self.db.execute("SELECT 1 FROM connector_batches WHERE instance_id=?",(instance_id,)).fetchone():
            raise Conflict("settle or explicitly discard the pending connector batch before deleting")
        # Intake requests, source versions, staging and observation evidence
        # are owned by the library, not the schedule. Do not delete them.
        with self.db:
            self.db.execute("DELETE FROM connector_items WHERE instance_id=?",(instance_id,))
            self.db.execute("DELETE FROM connector_runtime WHERE instance_id=?",(instance_id,))
            self.db.execute("DELETE FROM connector_instances WHERE id=?",(instance_id,))
        return {"id":instance_id,"deleted":True}

    def discard_pending(self,actor: Actor,instance_id: str,expected_revision: int,digest: str) -> dict:
        """Explicitly discard unadmitted inputs; do not advance the cursor."""
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if row["enabled"] or row["lease_until"] is not None or row["config_revision"]!=expected_revision:
            raise Conflict("pause the connector and inspect its revision before discarding")
        self.library.recover()
        batch=self.db.execute("SELECT * FROM connector_batches WHERE instance_id=? AND state='ready'",
                              (instance_id,)).fetchone()
        if batch is None or fingerprint(json.loads(batch["plan"]))!=digest:
            raise Conflict("pending connector batch changed")
        plan=json.loads(batch["plan"])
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
            disposition=request["status"] if request else ({"inbox":"staged"}.get(stage["state"],stage["state"]) if stage else "discarded")
            entries.append((instance_id,entry["item_key"],entry["binding"],entry["request_id"],
                            entry["admission"],disposition,entry["observed_at"]))
        accounting=None
        if json.loads(row["definition"])["kind"]=="twitter":
            definition,config,accounts,selected=self._twitter_state(row)
            accounting=_poll_counts(row["counts"])
            attribution=ts.intake_by_author(self.db,row,definition,config)
            if selected in accounts:
                counts=Counter(attribution.get(selected,{}))
                counts.update(entry[5] for entry in entries)
                attribution[selected]=dict(counts)
                accounts[selected]["error_code"]="operator_discarded_pending"
            accounting.update(author_schedule=accounts,selected_author=selected,intake_by_author=attribution)
        with self.db:
            self.db.executemany("INSERT INTO connector_items VALUES (?,?,?,?,?,?,?)",entries)
            if accounting is not None:
                self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(_json(accounting),instance_id))
            self.db.execute("UPDATE connector_batches SET state='cleanup',plan='{}' WHERE instance_id=?",(instance_id,))
            self.db.execute("UPDATE connector_instances SET config_revision=config_revision+1 WHERE id=?",(instance_id,))
            self.db.execute("UPDATE connector_runtime SET error_code='operator_discarded_pending',lease_epoch=lease_epoch+1 WHERE instance_id=?",(instance_id,))
        recover_batches(self.library)
        return self._view(self._row(instance_id))

    def due(self, *, limit: int=1, collections: frozenset[str] | None = None) -> list[str]:
        now=_stamp(self.clock())
        sql="""SELECT i.id FROM connector_instances i JOIN connector_runtime r
            ON r.instance_id=i.id WHERE i.enabled=1 AND r.due_at<=? AND (r.lease_until IS NULL OR r.lease_until<=?)
            AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=i.collection)"""
        args: list = [now,now]
        if collections is not None:
            if not collections:
                return []
            sql+=" AND i.collection IN ("+",".join("?" for _ in collections)+")"
            args.extend(sorted(collections))
        results=[]
        twitter_candidates=[]
        twitter_slot=ts.provider_gate(self.db,self.clock())<=now
        for candidate in self.db.execute(sql+" ORDER BY r.due_at,i.id",args).fetchall():
            row=self._row(candidate[0])
            if json.loads(row["definition"])["kind"]=="twitter":
                _,config,accounts,selected=self._twitter_state(row)
                pending=selected if self.db.execute("SELECT 1 FROM connector_batches WHERE instance_id=? AND state='ready'",(row["id"],)).fetchone() else None
                if not twitter_slot and pending is None:
                    continue
                key=ts.choose(config,accounts,self.clock(),pending=pending)
                if key is not None:
                    twitter_candidates.append((ts.priority(config,accounts[key],self.clock(),row["id"]),row["id"],row["due_at"]))
            else:
                results.append((row["due_at"],row["id"]))
        if twitter_candidates:
            _,id,due=min(twitter_candidates)
            results.append((due,id))
        return [id for _,id in sorted(results)[:limit]]

    def _claim(self,actor: Actor,instance_id: str,expected_revision: int | None,expected_generation: str | None=None,
               *,author_key: str | None=None) -> Lease:
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if (expected_revision is not None and expected_revision!=row["config_revision"]
                or expected_generation is not None and expected_generation!=row["generation"]):
            raise Conflict("connector revision or generation changed")
        definition,adapter,config=validate(ScheduleDefinition.model_validate_json(row["definition"]),self.registry)
        twitter=definition.kind=="twitter" and isinstance(config,TwitterSettings)
        scope=fingerprint([definition.collection,definition.kind,adapter.identity_scope(config),
                           None if twitter else definition.initial_mode,None if twitter else definition.backfill_days,
                           adapter.contract_version])
        if row["scope_digest"]!=scope and not (twitter and row["scope_digest"]==
                ts.legacy_scope(definition,config,adapter.contract_version)):
            raise Conflict("connector identity or contract changed")
        now=self.clock()
        if row["lease_until"] and row["lease_until"]>_stamp(now):
            raise Conflict("connector lease is still active")
        accounting=_poll_counts(row["counts"])
        if twitter:
            if author_key is None:
                raise CoreError("select an eligible author before polling")
            accounts,_=ts.states(row,definition,config,now)
            state=accounts[author_key]
            account=next(a for a in config.accounts if canonical_author(a.author_url)==author_key)
            mode,days=ts.effective_initial(definition,account)
            accounting.update(state["counts"],author_schedule=accounts,selected_author=author_key,
                              intake_by_author=ts.intake_by_author(self.db,row,definition,config))
            # Project only this author's runtime. The common lease/batch and
            # generation stay attached to the original collection connector.
            row={**dict(row),**{k:state[k] for k in ts.RUNTIME_FIELDS},"created_at":state["created_at"]}
            definition=definition.model_copy(update={"settings":config.model_copy(update={"accounts":[account]}).model_dump(mode="json"),
                "initial_mode":mode,"backfill_days":days,"interval_seconds":state["interval_seconds"]})
        if row["window_begin"]:
            begin,end=_parse(row["window_begin"]),_parse(row["window_end"])
        elif row["last_completed_end"]:
            begin,end=_parse(row["last_completed_end"])-(ts.TIMELINE_OVERLAP if twitter else OVERLAP),now
        else:
            cutoff=_parse(row["created_at"])
            days=definition.backfill_days if definition.initial_mode=="backfill" else 1 if definition.initial_mode=="available" else 0
            begin,end=cutoff-timedelta(days=days),now
        if end<begin or end>now or (row["last_completed_end"] and now<_parse(row["last_completed_end"])):
            raise CoreError("scheduler clock precedes the established collection window")
        # A bounded discovery window is fixed through continuation and retries.
        # Longer downtime catches up one bounded window per successful poll.
        end=min(end,begin+timedelta(days=90))
        deadline=now+timedelta(seconds=definition.budget.seconds)
        epoch=row["lease_epoch"]+1
        if not row["window_begin"] or accounting["window"] is None:
            accounting["window"]={"begin":_stamp(begin),"end":_stamp(end),"pages":0,"counts":{},
                "initial_backfill":not row["last_completed_end"] and definition.initial_mode=="backfill",
                "from_start":not (row["window_begin"] and row["coverage"]=="continuation")}
        if twitter:
            accounting["window"]["author_scoped"]=True
            accounts[author_key].update(window_begin=_stamp(begin),window_end=_stamp(end),last_attempt=_stamp(now),
                counts={"page":accounting["page"],"window":accounting["window"]})
        with self.db:
            changed=self.db.execute("""UPDATE connector_runtime SET lease_epoch=?,lease_until=?,last_attempt=?,
                window_begin=?,window_end=?,counts=?,cursor=?,last_completed_end=?,last_success=?,failure_count=?,coverage=?,error_code=?
                WHERE instance_id=? AND lease_epoch=?
                AND (lease_until IS NULL OR lease_until<=?)
                AND EXISTS (SELECT 1 FROM connector_instances i WHERE i.id=? AND i.config_revision=?)""",
                (epoch,_stamp(deadline),_stamp(now),_stamp(begin),_stamp(end),_json(accounting),row["cursor"],
                 row["last_completed_end"],row["last_success"],row["failure_count"],row["coverage"],row["error_code"],
                 instance_id,row["lease_epoch"],_stamp(now),instance_id,row["config_revision"])).rowcount
            if changed!=1:
                raise LeaseLost("connector lease changed")
        return Lease(instance_id,row["generation"],row["config_revision"],epoch,deadline,begin,end,
                     json.loads(row["cursor"]) if row["cursor"] is not None else None,definition,author_key)

    def _fence(self,lease: Lease, *, deadline: bool=True) -> None:
        row=self._row(lease.instance_id)
        if (row["generation"]!=lease.generation or row["lease_epoch"]!=lease.epoch
                or row["config_revision"]!=lease.revision or row["lease_until"] is None):
            raise LeaseLost("connector lease or configuration changed")
        if deadline and self.clock()>=lease.deadline:
            raise BudgetExceeded("connector lease deadline exceeded")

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
        return fingerprint({"identity":asdict(item.identity),"metadata":asdict(item.metadata),
                            "change":item.change,"content":content})

    def _freeze(self,lease: Lease,result: PollResult) -> dict:
        self._fence(lease)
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
        activity=0
        activity_start=None
        if lease.author_key is not None:
            state=_poll_counts(self._row(lease.instance_id)["counts"])["author_schedule"][lease.author_key]
            account=TwitterSettings.model_validate(lease.definition.settings).accounts[0]
            activity_start=ts.activity_start(lease.definition,account,state)
        for item in result.items:
            key=fingerprint([item.provider_item_id,item.revision_key])
            if key in seen:
                raise ValueError("duplicate item revision in connector batch")
            seen.add(key)
            binding=self._binding(item)
            prior=self.db.execute("SELECT binding FROM connector_items WHERE instance_id=? AND item_key=?",
                                  (lease.instance_id,key)).fetchone()
            if prior:
                if prior["binding"]!=binding:
                    raise Conflict("provider revision key binds different immutable content")
                replayed+=1
                continue
            if activity_start is not None and item.metadata.published_at:
                date=datetime.fromisoformat(item.metadata.published_at)
                if date.utcoffset() is not None and activity_start<=date<lease.end:
                    activity+=1
            admission=item.admission if item.change=="upsert" else AdmissionPolicy.STAGE
            if isinstance(item.input,DocumentPacket):
                plan,parts=encode_packets((item.input,))
                payload={"kind":"packet","packet":plan[0]}
            else:
                profile=validate_request(item.input)
                # Automatic recurring retrieval is a bounded URL acquisition,
                # never local files, paid vision or nested multi-output feeds.
                if item.input.file is not None or item.input.vision_model is not None or profile in MULTI_PROFILES:
                    raise ValueError("unsupported recurring locator acquisition profile")
                plan,parts=encode_request(item.input)
                payload={"kind":"request","request":plan}
            blobs.update(parts)
            entries.append({"item_key":key,"binding":binding,
                            "request_id":"poll-"+fingerprint([lease.generation,key]),
                            "identity":asdict(item.identity),"admission":admission.value,
                            "observed_at":_stamp(item.observed_at),**payload})
        size=sum(map(len,blobs.values()))
        plan={"items":entries,"cursor":result.next_cursor,"coverage":result.coverage,"replayed":replayed}
        if lease.author_key is not None:
            plan.update(author=lease.author_key,activity=activity)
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
        with self.db:
            self._fence(lease)
            self.db.execute("UPDATE connector_batches SET state='ready' WHERE instance_id=? AND state='writing'",
                            (lease.instance_id,))
        return plan

    def _suppressed(self,collection: str,actor: Actor,entry: dict,value) -> bool:
        if self.db.execute("SELECT 1 FROM revoked_requests WHERE actor=? AND collection=? AND id=?",
                           (actor.id,collection,entry["request_id"])).fetchone():
            return True
        identities=[SourceIdentity(**entry["identity"])]
        if isinstance(value,AcquisitionRequest):
            hint=acquisition_identity(value)
            if hint:
                identities.append(hint)
            cache=acquisition_cache_key(value,validate_request(value))
            if cache and self.db.execute("SELECT 1 FROM suppressed_acquisitions WHERE collection=? AND cache_key=?",
                                         (collection,cache)).fetchone():
                return True
        for identity in identities:
            if self.db.execute("SELECT 1 FROM suppressed_identities WHERE collection=? AND digest=?",
                               (collection,identity_digest(identity))).fetchone():
                return True
            source=self.library._source(collection,identity)
            if source is not None and source["visibility"]!="active":
                return True
        return False

    def _admit(self,lease: Lease) -> dict:
        row=self.db.execute("SELECT * FROM connector_batches WHERE instance_id=? AND state='ready'",
                            (lease.instance_id,)).fetchone()
        if row is None:
            raise IntegrityError("missing frozen connector batch")
        plan=json.loads(row["plan"])
        if lease.author_key is not None:
            # Frozen batches predating independent schedules may advance to
            # the next account; that completes only the selected author's
            # window. Never reinterpret its opaque page cursor for another.
            if "author" in plan and plan["author"]!=lease.author_key:
                raise IntegrityError("frozen page belongs to another author")
            if "author" not in plan and isinstance(plan["cursor"],dict):
                state=_poll_counts(self._row(lease.instance_id)["counts"])["author_schedule"][lease.author_key]
                if plan["cursor"].get("account")!=state.get("legacy_index",0):
                    plan["coverage"]="provider_window"
                plan["cursor"]={**plan["cursor"],"account":0}
        work=self.library.installation.work/row["work_id"]
        checked_dir(work)
        collection=lease.definition.collection
        actor=Actor("connector-"+lease.generation,frozenset({collection}),can_save=True,can_stage=True)
        counts=Counter(replayed=plan["replayed"])
        for entry in plan["items"]:
            self._fence(lease)
            prior=self.db.execute("SELECT binding,disposition FROM connector_items WHERE instance_id=? AND item_key=?",
                                  (lease.instance_id,entry["item_key"])).fetchone()
            if prior:
                if prior["binding"]!=entry["binding"]:
                    raise Conflict("frozen connector binding changed")
                counts[prior["disposition"]]+=1
                continue
            value=decode_packet(work,entry["packet"]) if entry["kind"]=="packet" else decode_request(work,entry["request"])
            if self._suppressed(collection,actor,entry,value):
                disposition="suppressed"
            else:
                receipt=acquire(self.library,actor,IntakeRequest(entry["request_id"],collection,
                                AdmissionPolicy(entry["admission"]),value))
                disposition=receipt.status
                if disposition not in {"saved","duplicate","staged","filtered","promoted","discarded"}:
                    raise CoreError("connector item has not reached a durable disposition")
            # Once a shared core receipt exists, its stable request key makes
            # this small bookkeeping transaction replayable after a crash.
            with self.db:
                self._fence(lease,deadline=False)
                self.db.execute("INSERT INTO connector_items VALUES (?,?,?,?,?,?,?)",
                                (lease.instance_id,entry["item_key"],entry["binding"],entry["request_id"],
                                 entry["admission"],disposition,entry["observed_at"]))
                if lease.author_key is not None:
                    root=_poll_counts(self._row(lease.instance_id)["counts"])
                    author_counts=root["intake_by_author"].setdefault(lease.author_key,{})
                    author_counts[disposition]=author_counts.get(disposition,0)+1
                    self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",
                                    (_json(root),lease.instance_id))
            counts[disposition]+=1
        now=self.clock()
        continuation=plan["coverage"]=="continuation"
        catchup=lease.end<now-timedelta(seconds=lease.definition.interval_seconds)
        due=now+timedelta(seconds=(ts.PAGE_GAP_SECONDS if lease.author_key else 1) if continuation or catchup
                          else lease.definition.interval_seconds)
        with self.db:
            self._fence(lease)
            accounting=_poll_counts(self._row(lease.instance_id)["counts"])
            window=accounting["window"]
            window["pages"]+=1
            if lease.author_key is not None:
                window["activity_count"]=window.get("activity_count",0)+plan.get("activity",0)
            accumulated=Counter(window["counts"])
            accumulated.update(counts)
            window["counts"]=dict(accumulated)
            accounting["page"]=dict(counts)
            self.db.execute("""UPDATE connector_runtime SET cursor=?,due_at=?,last_success=?,lease_until=NULL,
                failure_count=0,coverage=?,counts=?,error_code=NULL,
                last_completed_end=CASE WHEN ? THEN last_completed_end ELSE window_end END,
                window_begin=CASE WHEN ? THEN window_begin ELSE NULL END,
                window_end=CASE WHEN ? THEN window_end ELSE NULL END WHERE instance_id=?""",
                (_json(plan["cursor"]),_stamp(due),_stamp(now),plan["coverage"],_json(accounting),
                 continuation,continuation,continuation,lease.instance_id))
            self.db.execute("UPDATE connector_batches SET state='cleanup',plan='{}' WHERE instance_id=?",
                            (lease.instance_id,))
            if lease.author_key is not None:
                self._checkpoint_author(lease,completed=not continuation)
        recover_batches(self.library)
        return self._view(self._row(lease.instance_id))

    def _checkpoint_author(self,lease: Lease,*,completed: bool=False,provider_pause: str | None=None) -> None:
        """Commit selected-author state in the same transaction as the page."""
        row=self._row(lease.instance_id)
        root=_poll_counts(row["counts"])
        definition=ScheduleDefinition.model_validate_json(row["definition"])
        config=TwitterSettings.model_validate(definition.settings)
        accounts=root["author_schedule"]
        state=accounts[lease.author_key]
        account=next(a for a in config.accounts if canonical_author(a.author_url)==lease.author_key)
        if completed:
            seconds=(lease.end-ts.activity_start(lease.definition,account,state)).total_seconds()
            if seconds>0 and root["window"].get("from_start"):
                state["rate_per_day"]=ts.update_rate(state.get("rate_per_day"),root["window"].get("activity_count",0),seconds)
            state["interval_seconds"]=ts.allocated_interval(self.db,self.clock(),definition,config,account,state.get("rate_per_day"))
        state.update({k:row[k] for k in ts.RUNTIME_FIELDS},counts={"page":root["page"],"window":root["window"]})
        if completed:
            state.pop("legacy_index",None)
            state["due_at"]=_stamp(self.clock()+timedelta(seconds=ts.PAGE_GAP_SECONDS if
                lease.end<self.clock()-timedelta(seconds=state["interval_seconds"]) else state["interval_seconds"]))
        if provider_pause:
            root["provider_pause_until"]=max(provider_pause,root.get("provider_pause_until") or provider_pause)
        pending=lease.author_key if self.db.execute("SELECT 1 FROM connector_batches WHERE instance_id=? AND state='ready'",
                                                  (lease.instance_id,)).fetchone() else None
        self.db.execute("UPDATE connector_runtime SET counts=?,due_at=? WHERE instance_id=?",
                        (_json(root),ts.schedule_due(config,accounts,self.clock(),pending=pending),lease.instance_id))

    def _timeline_get(self,lease: Lease,url: str,size: int,host: str) -> bytes:
        # The installation writer serializes reservations. Record before I/O
        # so a crash or a provider failure cannot create a request burst.
        self._fence(lease)
        root=_poll_counts(self._row(lease.instance_id)["counts"])
        root["provider_next_at"]=_stamp(self.clock()+timedelta(seconds=ts.PAGE_GAP_SECONDS))
        with self.db:
            self._fence(lease)
            self.db.execute("UPDATE connector_runtime SET counts=? WHERE instance_id=?",(_json(root),lease.instance_id))
        return self.get(url,size,host)

    def _fail(self,lease: Lease,exc: Exception) -> dict:
        self._fence(lease,deadline=False)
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
        elif isinstance(exc,ValueError):
            code="invalid_or_incomplete_provider_result"
        elif isinstance(exc,CoreError):
            code="admission_blocked"
        row=self._row(lease.instance_id)
        failures=row["failure_count"]+1
        delay=min(3600,30*2**min(failures-1,7))
        if code=="rate_limited":
            delay=max(delay,300)
            retry=exc.headers.get("Retry-After") if isinstance(exc,HTTPError) and exc.headers else None
            if retry and len(retry)<=128:
                try:
                    seconds=int(retry) if retry.isdecimal() else (parsedate_to_datetime(retry)-self.clock()).total_seconds()
                    delay=min(604800 if lease.author_key else 3600,max(delay,int(seconds)))
                except (ValueError,TypeError,OverflowError):
                    pass
        if code=="credential_required":
            delay=max(delay,1800)
        with self.db:
            self._fence(lease,deadline=False)
            self.db.execute("""UPDATE connector_runtime SET failure_count=?,error_code=?,due_at=?,lease_until=NULL
                            WHERE instance_id=?""",(failures,code,_stamp(self.clock()+timedelta(seconds=delay)),lease.instance_id))
            if lease.author_key is not None:
                self._checkpoint_author(lease,provider_pause=_stamp(self.clock()+timedelta(seconds=delay)) if code=="rate_limited" else None)
        # Only locally generated network/response diagnostics may be exposed;
        # never include arbitrary exception text, response bodies or URLs.
        result=self._view(self._row(lease.instance_id))
        result["error_detail"]=failure_detail(exc) if isinstance(exc,(HTTPError,NetworkFailure,ProviderResponseError,OSError)) else None
        return result

    def poll(self,actor: Actor,instance_id: str,*,expected_revision: int | None=None,
             expected_generation: str | None=None,manual: bool=True,author_url: str | None=None) -> dict:
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if (expected_revision is not None and expected_revision!=row["config_revision"] or
                expected_generation is not None and expected_generation!=row["generation"]):
            raise Conflict("connector revision or generation changed")
        self.library.recover()
        row=self._row(instance_id)
        author_key=None
        if json.loads(row["definition"])["kind"]=="twitter":
            if row["lease_until"] and row["lease_until"]>_stamp(self.clock()):
                raise Conflict("connector lease is still active")
            _,config,accounts,selected=self._twitter_state(row)
            pending=selected if self.db.execute("SELECT 1 FROM connector_batches WHERE instance_id=? AND state='ready'",(instance_id,)).fetchone() else None
            requested=canonical_author(author_url) if author_url is not None else None
            if requested is not None:
                if not manual or requested not in accounts:
                    raise CoreError("unknown or ineligible watched author")
                if pending is not None and pending!=requested:
                    raise Conflict("settle the pending batch for the other author first")
            gate=ts.provider_gate(self.db,self.clock())
            if pending is None and gate>_stamp(self.clock()):
                return {**self._view(row),"deferred_until":gate,"deferred_reason":"provider_pacing"}
            author_key=requested or ts.choose(config,accounts,self.clock(),manual=manual,pending=pending)
            if author_key is None:
                return {**self._view(row),"deferred_until":ts.schedule_due(config,accounts,self.clock()),"deferred_reason":"no_author_due"}
        elif author_url is not None:
            raise ValueError("author selection is only supported by Twitter connectors")
        lease=self._claim(actor,instance_id,expected_revision,expected_generation,author_key=author_key)
        try:
            self.library.require_promotion_fence(lease.definition.collection)
            pending=self.db.execute("SELECT 1 FROM connector_batches WHERE instance_id=? AND state='ready'",
                                    (instance_id,)).fetchone()
            if not pending:
                _,adapter,config=validate(lease.definition,self.registry)
                limits=PollLimits(**lease.definition.budget.model_dump())
                transport=(lambda url,size,host:self._timeline_get(lease,url,size,host)) if lease.author_key else self.get
                get=scoped_fetch(adapter.hosts(config),transport,limits,time.monotonic()+limits.seconds)
                context=PollContext(instance_id,lease.cursor,self.clock(),lease.deadline,lease.begin,lease.end,
                                    lease.definition.initial_mode,lease.definition.admission_default,limits,get)
                result=adapter.poll(config,context)
                self._freeze(lease,result)
            return self._admit(lease)
        except LeaseLost:
            raise
        except Exception as exc:
            # A post-checkpoint scratch cleanup failure is visible via the
            # pending cleanup row, not a failed or repeated provider poll.
            row=self._row(instance_id)
            if row["lease_until"] is None and row["lease_epoch"]==lease.epoch and row["config_revision"]==lease.revision:
                return self._view(row)
            return self._fail(lease,exc)

    def run_due(self,actor: Actor,*,limit: int=1) -> list[dict]:
        return [self.poll(actor,id,manual=False) for id in self.due(limit=limit,collections=actor.collections)]
