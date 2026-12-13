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
        if definition["kind"]=="twitter" and row["window_begin"]:
            cursor=json.loads(row["cursor"]) if row["cursor"] else None
            cursor=cursor if isinstance(cursor,dict) else {}
            accounts=definition["settings"]["accounts"]
            index=cursor.get("account",0)
            if type(index) is int and 0<=index<len(accounts):
                progress.update(account=accounts[index]["author_url"],account_number=index+1,
                                accounts=len(accounts),page=cursor.get("pages",0)+1)
        return {"id":row["id"],"definition":definition,"revision":row["config_revision"],
                "generation":row["generation"],"enabled":bool(row["enabled"]),
                "due_at":row["due_at"],"last_attempt":row["last_attempt"],"last_success":row["last_success"],
                "lease_until":row["lease_until"],"failure_count":row["failure_count"],"coverage":row["coverage"],
                "counts":accounting["page"],"window_summary":accounting["window"],"intake_totals":totals,
                "error_code":row["error_code"],"progress":progress,
                "window_begin":row["window_begin"],"window_end":row["window_end"],
                "pending_batch":ready,
                "batch_digest":fingerprint(json.loads(batch["plan"])) if batch and batch["state"]=="ready" else None}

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
        scope=fingerprint([normalized.collection,normalized.kind,adapter.identity_scope(config),
                           normalized.initial_mode,normalized.backfill_days,adapter.contract_version])
        now=_stamp(self.clock())
        prior=self.db.execute("SELECT * FROM connector_instances WHERE id=?",(normalized.id,)).fetchone()
        with self.db:
            if prior is None:
                if expected_revision is not None:
                    raise Conflict("connector does not exist")
                if self.db.execute("SELECT count(*) FROM connector_instances").fetchone()[0]>=MAX_INSTANCES:
                    raise CoreError("connector instance limit reached")
                # Configuration never starts external work without explicit resume.
                self.db.execute("INSERT INTO connector_instances VALUES (?,?,?,?,?,1,0,?)",
                                (normalized.id,normalized.collection,uuid4().hex,encoded,scope,now))
                self.db.execute("INSERT INTO connector_runtime(instance_id,due_at) VALUES (?,?)",(normalized.id,now))
            else:
                self._owner(actor,prior["collection"])
                if expected_revision!=prior["config_revision"]:
                    raise Conflict("connector revision changed; inspect before editing")
                if scope!=prior["scope_digest"]:
                    raise Conflict("identity, collection or initial window changed; create a new connector instance")
                if encoded!=prior["definition"]:
                    self.db.execute("UPDATE connector_instances SET definition=?,config_revision=config_revision+1 WHERE id=?",
                                    (encoded,normalized.id))
                    self.db.execute("UPDATE connector_runtime SET lease_epoch=lease_epoch+1,lease_until=NULL WHERE instance_id=?",
                                    (normalized.id,))
        return self._view(self._row(normalized.id))

    def control(self,actor: Actor,instance_id: str,expected_revision: int,*,enabled: bool) -> dict:
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if type(expected_revision) is not int or expected_revision!=row["config_revision"]:
            raise Conflict("connector revision changed")
        with self.db:
            self.db.execute("UPDATE connector_instances SET enabled=?,config_revision=config_revision+1 WHERE id=?",
                            (int(enabled),instance_id))
            self.db.execute("""UPDATE connector_runtime SET lease_epoch=lease_epoch+1,lease_until=NULL,
                              due_at=? WHERE instance_id=?""",(_stamp(self.clock()),instance_id))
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
        with self.db:
            self.db.executemany("INSERT INTO connector_items VALUES (?,?,?,?,?,?,?)",entries)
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
        return [r[0] for r in self.db.execute(sql+" ORDER BY r.due_at,i.id LIMIT ?",(*args,limit))]

    def _claim(self,actor: Actor,instance_id: str,expected_revision: int | None,expected_generation: str | None=None) -> Lease:
        row=self._row(instance_id)
        self._owner(actor,row["collection"])
        if (expected_revision is not None and expected_revision!=row["config_revision"]
                or expected_generation is not None and expected_generation!=row["generation"]):
            raise Conflict("connector revision or generation changed")
        definition,adapter,config=validate(ScheduleDefinition.model_validate_json(row["definition"]),self.registry)
        if row["scope_digest"]!=fingerprint([definition.collection,definition.kind,adapter.identity_scope(config),
                                   definition.initial_mode,definition.backfill_days,adapter.contract_version]):
            raise Conflict("connector identity or contract changed")
        now=self.clock()
        if row["lease_until"] and row["lease_until"]>_stamp(now):
            raise Conflict("connector lease is still active")
        if row["window_begin"]:
            begin,end=_parse(row["window_begin"]),_parse(row["window_end"])
        elif row["last_completed_end"]:
            begin,end=_parse(row["last_completed_end"])-OVERLAP,now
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
        accounting=_poll_counts(row["counts"])
        if not row["window_begin"] or accounting["window"] is None:
            accounting["window"]={"begin":_stamp(begin),"end":_stamp(end),"pages":0,"counts":{},
                "initial_backfill":not row["last_completed_end"] and definition.initial_mode=="backfill",
                "from_start":not (row["window_begin"] and row["coverage"]=="continuation")}
        with self.db:
            changed=self.db.execute("""UPDATE connector_runtime SET lease_epoch=?,lease_until=?,last_attempt=?,
                window_begin=?,window_end=?,counts=? WHERE instance_id=? AND lease_epoch=?
                AND (lease_until IS NULL OR lease_until<=?)
                AND EXISTS (SELECT 1 FROM connector_instances i WHERE i.id=? AND i.config_revision=?)""",
                (epoch,_stamp(deadline),_stamp(now),_stamp(begin),_stamp(end),_json(accounting),instance_id,row["lease_epoch"],
                 _stamp(now),instance_id,row["config_revision"])).rowcount
            if changed!=1:
                raise LeaseLost("connector lease changed")
        return Lease(instance_id,row["generation"],row["config_revision"],epoch,deadline,begin,end,
                     json.loads(row["cursor"]) if row["cursor"] is not None else None,definition)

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
            counts[disposition]+=1
        now=self.clock()
        continuation=plan["coverage"]=="continuation"
        catchup=lease.end<now-timedelta(seconds=lease.definition.interval_seconds)
        due=now+timedelta(seconds=1 if continuation or catchup else lease.definition.interval_seconds)
        with self.db:
            self._fence(lease)
            accounting=_poll_counts(self._row(lease.instance_id)["counts"])
            window=accounting["window"]
            window["pages"]+=1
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
        recover_batches(self.library)
        return self._view(self._row(lease.instance_id))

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
                    delay=min(3600,max(delay,int(seconds)))
                except (ValueError,TypeError,OverflowError):
                    pass
        if code=="credential_required":
            delay=max(delay,1800)
        with self.db:
            self._fence(lease,deadline=False)
            self.db.execute("""UPDATE connector_runtime SET failure_count=?,error_code=?,due_at=?,lease_until=NULL
                            WHERE instance_id=?""",(failures,code,_stamp(self.clock()+timedelta(seconds=delay)),lease.instance_id))
        # Only locally generated network/response diagnostics may be exposed;
        # never include arbitrary exception text, response bodies or URLs.
        result=self._view(self._row(lease.instance_id))
        result["error_detail"]=failure_detail(exc) if isinstance(exc,(HTTPError,NetworkFailure,ProviderResponseError,OSError)) else None
        return result

    def poll(self,actor: Actor,instance_id: str,*,expected_revision: int | None=None,
             expected_generation: str | None=None) -> dict:
        self._owner(actor,self._row(instance_id)["collection"])
        self.library.recover()
        lease=self._claim(actor,instance_id,expected_revision,expected_generation)
        try:
            self.library.require_promotion_fence(lease.definition.collection)
            pending=self.db.execute("SELECT 1 FROM connector_batches WHERE instance_id=? AND state='ready'",
                                    (instance_id,)).fetchone()
            if not pending:
                _,adapter,config=validate(lease.definition,self.registry)
                limits=PollLimits(**lease.definition.budget.model_dump())
                get=scoped_fetch(adapter.hosts(config),self.get,limits,time.monotonic()+limits.seconds)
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
        return [self.poll(actor,id) for id in self.due(limit=limit,collections=actor.collections)]
