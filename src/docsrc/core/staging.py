"""Private staging, explicit review and promotion using the shared save core.

The registry owns private payload directories before any bytes are written.
Only prepared, reviewed packets can be promoted; promotion uses the ordinary
durable multi-output save path. No provider work runs on Stage or recovery.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from docsrc.acquisition.dispatch import acquisition_cache_key, produce, validate_request
from .acquisition_group import create_group, finish_group, group_row
from .io_steps import IO, run_inline
from .commands import Actor, Conflict, CoreError, IntegrityError, IntakeRequest, ReviewCommand, StageReceipt
from .collections import require_collection_writable, validate_collection_id
from .filesystem import checked_dir, fsync_dir, verify, write_new, read_regular
from .models import AcquisitionRequest, AdmissionPolicy, DocumentPacket, fingerprint
from .prepared import decode_packet, decode_request, encode_packets, encode_request
from .retention import require_active, require_identity, require_request, require_cache
from .tweet_reconciliation import choose_source

if TYPE_CHECKING:
    from .library import Library

DEFAULT_ITEMS = 1000
DEFAULT_BYTES = 512 * 1024**2
INSTALLATION_BYTES = 2 * 1024**3
FREE_RESERVE = 16 * 1024**2
TERMINAL = ("promoted", "discarded")
OVERFLOW_POLICIES = ("reject", "oldest-first")
EVICTION_ACTOR = "system-stage-eviction"


def _tweet_post_preview(value: object,limit: int,expected_id: str|None=None) -> dict:
    from docsrc.acquisition.tweet_identity import normalize_twitter_author_key
    from docsrc.acquisition.tweet_fetch import LiveTweetFetcher
    from docsrc.acquisition.tweet_timeline import status_time,validate_status
    node=validate_status(value,expected_id=expected_id)
    author=node["author"]
    handle=normalize_twitter_author_key(author["screen_name"])
    name=author.get("name")
    text=node["text"]
    parent,parent_handle=LiveTweetFetcher.parent(node)
    return {"author":name[:256] if isinstance(name,str) else "",
            "handle":handle,"published_at":status_time(node).isoformat(),
            "url":f"https://x.com/{handle}/status/{node['id']}",
            "text":text[:limit],"truncated":len(text)>limit,
            "has_media":bool(node.get("media")),"is_reply":bool(parent or parent_handle),
            "reply_handle":normalize_twitter_author_key(parent_handle)}


def _timeline_preview(directory: Path, request: dict, *, detail: bool) -> dict | None:
    """Present already retained tweet evidence without acquisition or writes."""
    if request.get("profile")!="tweet":
        return None
    from docsrc.acquisition.tweet_identity import live_status_id
    from docsrc.acquisition.tweet_timeline import MAX_RECORD_BYTES,retained_reply_context
    records=[entry for entry in request["evidence"]
             if (entry["role"],entry["name"])==("tweet_record","timeline-content.json")]
    if len(records)!=1 or not 0<records[0]["size"]<=MAX_RECORD_BYTES:
        return None
    record=records[0]
    raw=verify(directory/record["sha256"],record["sha256"],record["size"])
    try:
        node=json.loads(raw)
        result=_tweet_post_preview(node,32768 if detail else 8192,live_status_id(request["locator"]))
    except (ValueError,TypeError,AttributeError,OverflowError):
        return None
    result["media_mode"]=request["tweet_media"]
    result["include_thread"]=request["tweet_thread"]
    if isinstance(node.get("quote"),dict):
        try:
            result["quote"]=_tweet_post_preview(node["quote"],8192 if detail else 2048)
        except (ValueError,TypeError,AttributeError,OverflowError):
            pass
    observations={}
    for entry in request.get("observation_assets",[]):
        if (entry["role"]=="provider_record" and entry["name"] in {"reply-focal.json","reply-parent.json"}
                and 0<entry["size"]<=MAX_RECORD_BYTES):
            observations[entry["name"]]=verify(directory/entry["sha256"],entry["sha256"],entry["size"])
    reference,parent=retained_reply_context(node,observations)
    if reference is not None:
        if parent is not None:
            reference["post"]=_tweet_post_preview(parent,8192 if detail else 2048)
        result["reply_to"]=reference
    return result


def _prepared_reply_preview(directory: Path,plan: dict,timeline: dict|None=None) -> dict|None:
    """Reuse verified native response artifacts for a single prepared tweet.

    Read at most four MiB of existing JSON on the detail path, and expose
    only the focal post and its exact immediate parent. Never use an
    adjacent thread element as a guessed parent.
    """
    from docsrc.acquisition.tweet_timeline import MAX_RECORD_BYTES,_resolved_reference,reply_reference,validate_reply_parent,validate_status
    from docsrc.acquisition.tweet_identity import live_node_id
    if plan["kind"]!="packets" or len(plan["packets"])!=1:
        return None
    packet=plan["packets"][0]
    identity=packet["identity"]
    if identity["namespace"]!="tweet_status" or packet["provenance"]["producer"]!="native-tweet-fetch":
        return None
    if timeline is not None and (not (timeline.get("is_reply") or timeline.get("reply_to")) or (timeline.get("reply_to") or {}).get("post")):
        return None
    nodes={}
    remaining=4*MAX_RECORD_BYTES
    for entry in packet["assets"]:
        if (entry["role"]!="provider_response" or not entry["name"].startswith("response-")
                or not 0<entry["size"]<=min(MAX_RECORD_BYTES,remaining)):
            continue
        remaining-=entry["size"]
        raw=verify(directory/entry["sha256"],entry["sha256"],entry["size"])
        try:
            response=json.loads(raw)
            if not isinstance(response,dict) or response.get("code")!=200:
                continue
            thread=response.get("thread")
            candidates=[response.get("status"),response.get("tweet"),*(thread[:100] if isinstance(thread,list) else [])]
            for value in candidates:
                try:
                    node=validate_status(value)
                    nodes.setdefault(live_node_id(node),node)
                except (ValueError,TypeError,AttributeError,OverflowError):
                    pass
        except (ValueError,TypeError,UnicodeError):
            pass
    focal=nodes.get(identity["external_id"])
    if timeline is not None:
        result=timeline
        reference=result.get("reply_to")
        if reference is None and focal is not None:
            original={"id":identity["external_id"],"url":result["url"],"text":result["text"],
                      "created_at":result["published_at"],"author":{"screen_name":result["handle"]},
                      "replying_to":result.get("reply_handle")}
            reference=_resolved_reference(original,focal)
            if reference is not None:result["reply_to"]=reference
    elif focal is not None:
        reference=reply_reference(focal)
        result=_tweet_post_preview(focal,32768,identity["external_id"])
        if reference is None and not result["is_reply"]:
            return None
        if reference is not None:result["reply_to"]=reference
        if isinstance(focal.get("quote"),dict):
            try:
                result["quote"]=_tweet_post_preview(focal["quote"],8192)
            except (ValueError,TypeError,AttributeError,OverflowError):
                pass
    else:
        return None
    if reference is None:return result
    try:
        reference["post"]=_tweet_post_preview(validate_reply_parent(nodes.get(reference["id"]),reference),8192)
    except (ValueError,TypeError,AttributeError,OverflowError):
        pass
    return result


def overflow_policy_path(state: Path, collection: str) -> Path:
    return state / ("staging-overflow-" + validate_collection_id(collection) + ".json")


def overflow_policy(state: Path, collection: str) -> str:
    path=overflow_policy_path(state,collection)
    if not os.path.lexists(path):
        return "oldest-first"
    try:
        value=json.loads(read_regular(path,1024))
    except (ValueError,CoreError,OSError) as exc:
        raise IntegrityError("invalid staging overflow configuration") from exc
    if value not in OVERFLOW_POLICIES:
        raise IntegrityError("invalid staging overflow configuration")
    return value


def _set_overflow_policy(state: Path, collection: str, value: str) -> None:
    path=overflow_policy_path(state,collection)
    # A rename publishes the flushed private file atomically.
    if os.path.lexists(path):
        overflow_policy(state,collection)
    fd,name=tempfile.mkstemp(prefix=".staging-overflow-",dir=state)
    temp=Path(name)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(json.dumps(value).encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp,path)
        fsync_dir(state)
    finally:
        temp.unlink(missing_ok=True)


def evicted(db: sqlite3.Connection, collection: str, candidate_id: str) -> bool:
    return db.execute("""SELECT 1 FROM review_requests WHERE collection=? AND candidate_id=?
        AND actor=? AND action='discard'""",(collection,candidate_id,EVICTION_ACTOR)).fetchone() is not None


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Staging:
    def __init__(self, library: Library):
        self.library = library
        self.db = library.db
        self.root = library.installation.staging

    @staticmethod
    def _review_permission(actor: Actor, collection: str) -> None:
        actor.require(collection)
        if not actor.can_review:
            raise CoreError("review is not authorized")

    def _row(self, collection: str, candidate_id: str):
        row = self.db.execute("SELECT * FROM stage_candidates WHERE collection=? AND id=?",
                              (collection, candidate_id)).fetchone()
        if row is None:
            raise CoreError("unknown staged candidate")
        return row

    def _receipt(self, row, request_id: str) -> StageReceipt:
        state = {"inbox": "staged", "promoted_cleanup": "promoting"}.get(row["state"], row["state"])
        return StageReceipt(request_id, row["id"], state, row["revision"], row["retrieval"])

    def _usage(self, collection: str) -> dict:
        limits = self.db.execute("SELECT max_items,max_bytes FROM staging_limits WHERE collection=?",
                                 (collection,)).fetchone()
        count = self.db.execute("""SELECT count(*) FROM stage_candidates
            WHERE collection=? AND state NOT IN ('promoted','discarded')""", (collection,)).fetchone()[0]
        size = self.db.execute("SELECT coalesce(sum(byte_size),0) FROM stage_payloads WHERE collection=?",
                               (collection,)).fetchone()[0]
        total = self.db.execute("SELECT coalesce(sum(byte_size),0) FROM stage_payloads").fetchone()[0]
        transient_count,transient_bytes=self.db.execute("""SELECT count(*),coalesce(sum(byte_size),0)
            FROM delivery_ext_transients WHERE collection=? AND state<>'purged'""",(collection,)).fetchone()
        count+=transient_count
        size+=transient_bytes
        total+=self.db.execute("SELECT coalesce(sum(byte_size),0) FROM delivery_ext_transients WHERE state<>'purged'").fetchone()[0]
        free = shutil.disk_usage(self.root).free
        evictions=self.db.execute("""SELECT count(*) FROM review_requests
            WHERE collection=? AND actor=? AND action='discard'""",(collection,EVICTION_ACTOR)).fetchone()[0]
        return {"items": count, "bytes": size, "max_items": limits[0] if limits else DEFAULT_ITEMS,
                "overflow_policy":overflow_policy(self.library.installation.state,collection),
                "evicted_count":evictions,"transient_items":transient_count,"transient_bytes":transient_bytes,
                "max_bytes": limits[1] if limits else DEFAULT_BYTES,
                "installation_bytes": total, "installation_max_bytes": INSTALLATION_BYTES,
                "free_bytes": free, "backpressure": count >= (limits[0] if limits else DEFAULT_ITEMS)
                or size >= (limits[1] if limits else DEFAULT_BYTES) or total >= INSTALLATION_BYTES or free < FREE_RESERVE}

    def capacity(self, actor: Actor, collection: str = "reference") -> dict:
        self._review_permission(actor, collection)
        return self._usage(collection)

    def configure_limits(self, actor: Actor, collection: str, *, max_items: int,
                         max_bytes: int, overflow: str | None = None) -> dict:
        self._review_permission(actor, collection)
        actor.require(collection, save=True)
        require_collection_writable(self.db,collection)
        if not actor.can_manage_identity:
            raise CoreError("staging configuration is not authorized")
        if type(max_items) is not int or type(max_bytes) is not int or not 1 <= max_items <= 10000 or not 1 <= max_bytes <= INSTALLATION_BYTES:
            raise ValueError("invalid staging limits")
        if overflow is not None and overflow not in OVERFLOW_POLICIES:
            raise ValueError("invalid staging overflow policy")
        # Independent collection settings; neither triggers eviction until
        # a later admission requires room.
        if overflow is not None:
            _set_overflow_policy(self.library.installation.state,collection,overflow)
        with self.db:
            self.db.execute("""INSERT INTO staging_limits VALUES (?,?,?)
                ON CONFLICT(collection) DO UPDATE SET max_items=excluded.max_items,max_bytes=excluded.max_bytes""",
                            (collection, max_items, max_bytes))
        return self.capacity(actor, collection)

    def _capacity_plan(self, collection: str, candidate_id: str, size: int,
                       new_candidate: bool) -> list:
        require_collection_writable(self.db,collection)
        usage=self._usage(collection)
        message="staging capacity exceeded; review or discard existing candidates"
        # The new scratch bytes must fit before we discard anything.
        if usage["free_bytes"] < size+FREE_RESERVE:
            raise CoreError(message)
        count_needed=max(0,usage["items"]+int(new_candidate)-usage["max_items"]) if new_candidate else 0
        bytes_needed=max(0,usage["bytes"]+size-usage["max_bytes"],
                         usage["installation_bytes"]+size-INSTALLATION_BYTES)
        if not count_needed and not bytes_needed:
            return []
        if usage["overflow_policy"]!="oldest-first" or size>usage["max_bytes"]:
            raise CoreError(message)
        # Plan the complete eviction before deleting anything. Protect
        # set-aside, acquiring, uncertain, promoting and pending review items.
        victims=[]
        released=0
        for row in self.db.execute("""SELECT c.*,
            (SELECT coalesce(sum(p.byte_size),0) FROM stage_payloads p
             WHERE p.candidate_id=c.id AND p.collection=c.collection AND p.status='owned') AS reclaim_bytes
            FROM stage_candidates c WHERE c.collection=? AND c.id<>? AND c.state='inbox'
            AND c.retrieval IN ('unacquired','ready','failed')
            AND NOT EXISTS (SELECT 1 FROM review_requests r WHERE r.collection=c.collection
                AND r.candidate_id=c.id AND r.status='pending')
            ORDER BY c.created_at,c.id""",(collection,candidate_id)):
            victims.append(row)
            released+=row["reclaim_bytes"]
            if len(victims)>=count_needed and released>=bytes_needed:
                return victims
        raise CoreError(message+"; protected candidates cannot be automatically evicted")

    def _evict(self, collection: str, victims: list) -> None:
        """Caller commits eviction intents together with the verified admission."""
        require_collection_writable(self.db,collection)
        for row in victims:
            changed=self.db.execute("""UPDATE stage_candidates SET revision=revision+1
                WHERE collection=? AND id=? AND state='inbox' AND revision=?""",
                (collection,row["id"],row["revision"])).rowcount
            if changed!=1:
                raise Conflict("staging eviction plan changed")
            command=ReviewCommand("evict-"+uuid4().hex,row["id"],row["revision"],"discard")
            self.db.execute("INSERT INTO review_requests VALUES (?,?,?,?,?,?,'pending')",
                (EVICTION_ACTOR,collection,command.request_id,fingerprint(asdict(command)),row["id"],"discard"))
            self._release(row,"discarding")

    def _write_payload(self, collection: str, candidate_id: str, plan: dict,
                       blobs: dict[str, bytes], *, new_candidate: bool = False) -> tuple[str,list]:
        size = sum(map(len, blobs.values()))
        victims=self._capacity_plan(collection,candidate_id,size,new_candidate)
        payload_id = uuid4().hex
        directory = self.root / payload_id
        if os.path.lexists(directory):
            raise IntegrityError("staging scratch path is already occupied")
        # Intent precedes creation. An interrupted writer owns this private
        # scratch directory; no unregistered library path is ever adopted.
        with self.db:
            self.db.execute("INSERT INTO stage_payloads VALUES (?,?,?,'writing',?,?)",
                            (payload_id, collection, candidate_id, _json(plan), size))
        directory.mkdir(mode=0o700)
        fsync_dir(self.root)
        for digest, data in blobs.items():
            write_new(directory / digest, data)
            verify(directory / digest, digest, len(data))
        return payload_id,victims

    def _payload(self, row, column: str) -> tuple[Path, dict]:
        payload_id = row[column]
        payload = self.db.execute("""SELECT * FROM stage_payloads
            WHERE id=? AND collection=? AND candidate_id=? AND status='owned'""",
            (payload_id, row["collection"], row["id"])).fetchone()
        if payload is None:
            raise IntegrityError("candidate payload is missing or not owned")
        directory = self.root / payload_id
        checked_dir(directory)
        return directory, json.loads(payload["plan"])

    def _packets(self, row) -> tuple[DocumentPacket, ...]:
        directory, plan = self._payload(row, "prepared_payload")
        return tuple(decode_packet(directory, item) for item in plan["packets"])

    def _baseline(self, collection: str, packets: tuple[DocumentPacket, ...]) -> list:
        result = []
        for packet in packets:
            require_identity(self.db,collection,packet.identity)
            source = self.library._source(collection, packet.identity)
            source, _, _ = choose_source(self.library, collection, packet, source)
            if source is not None:
                require_active(self.db,source["id"],collection)
            result.append([source["id"], source["current_version_id"]] if source else None)
        return result

    def _cleanup(self) -> None:
        checked_dir(self.root)
        rows = self.db.execute("SELECT * FROM stage_payloads WHERE status IN ('writing','cleanup') ORDER BY id").fetchall()
        for row in rows:
            if self.db.execute("""SELECT 1 FROM stage_candidates
                WHERE input_payload=? OR prepared_payload=?""", (row["id"], row["id"])).fetchone():
                raise IntegrityError("cleanup payload is still referenced")
            directory = self.root / row["id"]
            if os.path.lexists(directory):
                checked_dir(directory)
                # The entire directory is private scratch allocated by the
                # durable payload intent, not a user-selected filesystem path.
                shutil.rmtree(directory)
                fsync_dir(self.root)
            with self.db:
                self.db.execute("DELETE FROM stage_payloads WHERE id=?", (row["id"],))
        with self.db:
            self.db.execute("""UPDATE stage_candidates SET
                state=CASE state WHEN 'discarding' THEN 'discarded' ELSE 'promoted' END,
                retrieval='none', updated_at=?
                WHERE state IN ('discarding','promoted_cleanup') AND NOT EXISTS
                    (SELECT 1 FROM stage_payloads p WHERE p.candidate_id=stage_candidates.id)""", (_now(),))
            self.db.execute("""UPDATE review_requests SET status='done'
                WHERE status='pending' AND action IN ('discard','promote') AND EXISTS
                (SELECT 1 FROM stage_candidates c WHERE c.id=review_requests.candidate_id
                 AND ((review_requests.action='discard' AND c.state='discarded') OR
                      (review_requests.action='promote' AND c.state='promoted')))""")

    def recover(self) -> None:
        """Never retry an uncertain acquisition. Resume only explicit cleanup."""
        self.library.recover()
        self._cleanup()
        active=_json(sorted(self.library.active_review_acquisitions))
        with self.db:
            self.db.execute("""UPDATE review_requests SET status='uncertain'
                WHERE status='pending' AND action='acquire' AND candidate_id NOT IN (SELECT value FROM json_each(?))
                AND EXISTS (SELECT 1 FROM stage_candidates c WHERE c.id=review_requests.candidate_id AND c.retrieval='acquiring')""",(active,))
            self.db.execute("""UPDATE stage_candidates SET retrieval='uncertain',
                revision=revision+1,updated_at=? WHERE retrieval='acquiring'
                AND id NOT IN (SELECT value FROM json_each(?))""", (_now(),active))

    def _other_request(self, args: tuple[str,str,str], *, review: bool) -> bool:
        tables = ("requests", "acquisition_requests", "stage_requests" if review else "review_requests")
        return any(self.db.execute(f"SELECT 1 FROM {table} WHERE actor=? AND collection=? AND id=?", args).fetchone()
                   for table in tables)

    def stage(self, actor: Actor, command: IntakeRequest,*,initial_filtered: bool=False) -> StageReceipt:
        actor.require(command.collection)
        require_collection_writable(self.db,command.collection)
        if not (actor.can_stage or actor.can_save):
            raise CoreError("staging is not authorized")
        if command.admission not in {AdmissionPolicy.STAGE, AdmissionPolicy.CLASSIFY}:
            raise ValueError("stage requires Stage or reserved Classify admission")
        self.recover()
        if not self.db.execute("SELECT 1 FROM collections WHERE id=?", (command.collection,)).fetchone():
            raise CoreError("unknown collection")
        request = command.input
        if isinstance(request, AcquisitionRequest):
            profile=validate_request(request)
            if profile not in {"audio","video"}:
                require_cache(self.db,command.collection,acquisition_cache_key(request,profile))
            from docsrc.acquisition.identity_hint import acquisition_identity
            hint = acquisition_identity(request)
            if hint is not None:
                require_identity(self.db,command.collection,hint)
                existing_source = self.library._source(command.collection,hint)
                if existing_source is not None:
                    require_active(self.db,existing_source["id"],command.collection)
            body, blobs = encode_request(request)
            plan = {"kind": "request", "request": body}
            key = fingerprint(plan)
            baseline = None
            retrieval = "unacquired"
        else:
            packets = (request,)
            body, blobs = encode_packets(packets)
            plan = {"kind": "packets", "packets": body}
            # Observation timestamps do not create distinct exact-content candidates.
            meaningful = json.loads(_json(plan))
            for item in meaningful["packets"]:
                item["provenance"].pop("observed_at")
            key = fingerprint(meaningful)
            baseline = self._baseline(command.collection, packets)
            retrieval = "ready"
        # Automatic filtering is a deterministic admission decision, not an
        # owner review action. It affects only new candidates, never replays.
        if initial_filtered:
            decision=self.db.execute("""SELECT outcome FROM admission_decisions
                WHERE collection=? AND actor=? AND request_id=?""",
                (command.collection,actor.id,command.request_id)).fetchone()
            if decision is None or decision["outcome"]!="filter":
                raise CoreError("automatic filtering requires a settled admission decision")
        binding = fingerprint({"input": key, "admission": command.admission.value,
                               **({"initial_filtered":True} if initial_filtered else {})})
        args = (actor.id, command.collection, command.request_id)
        require_request(self.db,*args)
        prior = self.db.execute("SELECT * FROM stage_requests WHERE actor=? AND collection=? AND id=?", args).fetchone()
        if prior:
            if prior["binding"] != binding:
                raise Conflict("request ID already binds different staged input or policy")
            return self._receipt(self._row(command.collection, prior["candidate_id"]), command.request_id)
        if self._other_request(args, review=False):
            raise Conflict("request ID belongs to another intake or review action")
        existing = self.db.execute("SELECT * FROM stage_candidates WHERE collection=? AND fingerprint=?",
                                   (command.collection, key)).fetchone()
        if existing:
            candidate_id = existing["id"]
            with self.db:
                self.db.execute("INSERT INTO stage_requests VALUES (?,?,?,?,?,?)",
                                (*args, binding, command.admission.value, candidate_id))
            return self._receipt(existing, command.request_id)
        candidate_id = uuid4().hex
        payload_id,victims = self._write_payload(command.collection, candidate_id, plan, blobs, new_candidate=True)
        now = _now()
        with self.db:
            self.db.execute("UPDATE stage_payloads SET status='owned' WHERE id=? AND status='writing'", (payload_id,))
            self.db.execute("""INSERT INTO stage_candidates
                (id,collection,fingerprint,state,retrieval,revision,input_payload,prepared_payload,baseline,created_at,updated_at)
                VALUES (?,?,?,?,?,1,?,?,?,?,?)""",
                (candidate_id, command.collection, key, "filtered" if initial_filtered else "inbox", retrieval, payload_id,
                 payload_id if retrieval == "ready" else None, _json(baseline) if baseline is not None else None, now, now))
            self.db.execute("INSERT INTO stage_requests VALUES (?,?,?,?,?,?)",
                            (*args, binding, command.admission.value, candidate_id))
            self._evict(command.collection,victims)
        if victims:
            self._cleanup()
        return self._receipt(self._row(command.collection, candidate_id), command.request_id)

    def retain_failed(self, actor: Actor, collection: str, request_id: str,
                      request: AcquisitionRequest) -> StageReceipt | None:
        """Reuse the private review lifecycle for definite pre-save failures."""
        actor.require(collection,save=True)
        profile=validate_request(request)
        from docsrc.acquisition.dispatch import request_fingerprint
        binding=fingerprint({"input":request_fingerprint(request,profile),
                             "admission":AdmissionPolicy.AUTO_SAVE.value,
                             "reprocess":request.reprocess,"relative_path":request.relative_path,
                             "resave_of":None})
        # Do not infer failure from an exception alone: the reservation must
        # exist, and no receipt or multi-output group may have started.
        args=(actor.id,collection,request_id)
        prior=self.db.execute("SELECT binding,vision_attempted FROM acquisition_requests WHERE actor=? AND collection=? AND id=?",args).fetchone()
        if prior is None or any(self.db.execute(f"SELECT 1 FROM {table} WHERE actor=? AND collection=? AND id=?",args).fetchone()
                                 for table in ("requests","acquisition_groups")):
            return None
        # Validate the exact input against the reservation's original binding.
        if prior["binding"]!=binding:
            return None
        retry_id="retry-"+fingerprint({"actor":actor.id,"collection":collection,"request":request_id})
        receipt=self.stage(actor,IntakeRequest(retry_id,collection,AdmissionPolicy.STAGE,request))
        with self.db:
            self.db.execute("""UPDATE stage_candidates SET retrieval='failed',revision=revision+1,updated_at=?
                WHERE id=? AND collection=? AND state='inbox' AND retrieval='unacquired'""",
                (_now(),receipt.candidate_id,collection))
        return self._receipt(self._row(collection,receipt.candidate_id),retry_id)

    def _summary(self, row, *, preview: bool = False) -> dict:
        result = {"candidate_id": row["id"], "state": row["state"], "retrieval": row["retrieval"],
                  "revision": row["revision"], "created_at": row["created_at"], "updated_at": row["updated_at"]}
        from .admission_classifier import candidate_assessments
        assessments=candidate_assessments(self.db,row["collection"],row["id"])
        if assessments:
            result["classifications"]=assessments
        if row["state"] in ("discarded", "discarding", "promoted", "promoted_cleanup"):
            if row["state"] in ("discarded","discarding") and evicted(self.db,row["collection"],row["id"]):
                result["reason_code"]="capacity_evicted"
            if row["state"] == "promoted":
                result["outputs"] = [dict(r) for r in self.db.execute("""SELECT r.version_id,v.source_id
                    FROM acquisition_requests a JOIN requests r ON (r.actor,r.collection,r.id)=(a.actor,a.collection,a.id)
                    JOIN versions v ON v.id=r.version_id JOIN sources s ON s.id=v.source_id
                    WHERE a.actor=? AND a.collection=? AND a.parent_id=? AND s.visibility='active'
                    ORDER BY a.ordinal""", (row["promotion_actor"], row["collection"], row["promotion_id"]))]
            return result
        result["submissions"] = [dict(r) for r in self.db.execute("""SELECT actor,admission FROM stage_requests
            WHERE candidate_id=? GROUP BY actor,admission ORDER BY actor,admission LIMIT 100""", (row["id"],))]
        if row["prepared_payload"]:
            directory, plan = self._payload(row, "prepared_payload")
            outputs = []
            # Bounded aggregate preview, not one unbounded body per packet.
            remaining = 8192
            result["output_count"] = len(plan["packets"])
            for item in plan["packets"] if preview else plan["packets"][:5]:
                output = {k: item[k] for k in ("identity", "metadata", "coverage", "provenance")}
                if not preview:
                    output["metadata"] = {**item["metadata"], "authors": item["metadata"]["authors"][:8]}
                    output["provenance"] = {"producer":item["provenance"]["producer"]}
                if preview:
                    m = item["markdown"]
                    data = verify(directory / m["sha256"], m["sha256"], m["size"])
                    take = data[:min(2048,remaining)]
                    remaining -= len(take)
                    output["preview"] = take.decode("utf-8","ignore")
                    output["preview_truncated"] = len(take) < len(data)
                    output["artifacts"] = [*item["assets"], *item["observation_assets"]]
                outputs.append(output)
            result["outputs"] = outputs
            result["baseline"] = json.loads(row["baseline"])
            # A previously acquired timeline request still has its original
            # evidence. Keep the inbox readable after acquisition as well.
            if row["input_payload"] and row["input_payload"]!=row["prepared_payload"]:
                original, input_plan=self._payload(row,"input_payload")
                if input_plan["kind"]=="request":
                    timeline=_timeline_preview(original,input_plan["request"],detail=preview)
                    if timeline is not None:
                        result["tweet_preview"]=timeline
            if preview:
                reply=_prepared_reply_preview(directory,plan,result.get("tweet_preview"))
                if reply is not None and "tweet_preview" not in result:
                    # This is an already prepared native tweet, not a
                    # retained timeline request eligible for save_tweet.
                    result["reply_preview"]=reply
        else:
            directory, plan = self._payload(row, "input_payload")
            request = plan["request"]
            result["input"] = {key: request[key] for key in ("locator","profile","file","tags","vision_model","language")}
            timeline=_timeline_preview(directory,request,detail=preview)
            if timeline is not None:
                result["tweet_preview"]=timeline
            if preview:
                result["input"]["evidence"] = [*request["evidence"], *request["observation_assets"]]
        return result

    def list(self, actor: Actor, collection: str = "reference", *, state: str = "inbox",
             limit: int = 50, offset: int = 0) -> dict:
        self._review_permission(actor, collection)
        if state not in {"inbox","filtered","promoting","promoted","discarded","all"} or not 1 <= limit <= 100 or offset < 0:
            raise ValueError("invalid staging page")
        rows = self.db.execute("""SELECT * FROM stage_candidates WHERE collection=? AND (?='all' OR state=?)
            ORDER BY updated_at DESC,id LIMIT ? OFFSET ?""", (collection,state,state,limit+1,offset)).fetchall()
        return {"items": [self._summary(row) for row in rows[:limit]],
                "next_offset": offset+limit if len(rows)>limit else None, "capacity":self._usage(collection)}

    def author_examples(self, actor: Actor, collection: str, *, kind: str, author: str) -> list[dict]:
        if kind=="twitter":
            from docsrc.acquisition.tweet_timeline import canonical_author
            author=canonical_author(author)
        elif kind=="rss":
            author=author.strip().casefold()
        else:
            raise ValueError("unsupported rubric example source")
        return self.rubric_examples(actor,collection,kind=kind,author_key=author)

    def rubric_examples(self, actor: Actor, collection: str, *, kind: str, author_key: str) -> list[dict]:
        """Bounded, verified text suggestions from this author's private staging.

        Suggestions are not trusted labels or automatically added to any rubric.
        No acquisition, attachments, or hosted inference is needed.
        """
        self._review_permission(actor, collection)
        if not actor.can_manage_identity:
            raise CoreError("rubric examples require owner access")
        if not kind or not author_key or len(author_key)>256:
            raise ValueError("an exact connector author is required")
        from .admission_classifier import _source_text, candidate_assessments
        rows = self.db.execute("""SELECT DISTINCT c.* FROM stage_candidates c
            JOIN stage_requests r ON (r.collection,r.candidate_id)=(c.collection,c.id)
            JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=(r.collection,r.actor,r.id)
            JOIN connector_instances i ON i.collection=c.collection AND d.actor='connector-'||i.generation
            WHERE c.collection=? AND json_extract(i.definition,'$.kind')=? AND d.author_key=?
            AND c.state IN ('inbox','filtered') AND c.retrieval IN ('unacquired','ready','failed')
            ORDER BY c.updated_at DESC,c.id LIMIT 24""",(collection,kind,author_key)).fetchall()
        result=[]
        for row in rows:
            # Prefer the original evidence the classifier assessed. Decode
            # only text-bearing verified blobs, never media or whole pages.
            directory,plan=self._payload(row,"input_payload")
            if plan["kind"]=="request":
                request=plan["request"]
                def eligible(a):
                    return (a["role"],a["name"]) in {("tweet_record","timeline-content.json"),
                        ("provider_record","item.xml")} and 0<a["size"]<=65536
                evidence=[a for a in request["evidence"]+request["observation_assets"] if eligible(a)]
                if not request["locator"] or not evidence or sum(a["size"] for a in evidence)>65536:
                    continue
                value=decode_request(directory,{**request,"file":None,"evidence":evidence,"observation_assets":[]})
                metadata={}
            else:
                if len(plan["packets"])!=1:
                    continue
                packet=plan["packets"][0]
                if packet["markdown"]["size"]>65536:
                    continue
                value=decode_packet(directory,{**packet,"assets":[],"observation_assets":[]})
                metadata=packet["metadata"]
            try:
                source=_source_text(value,metadata,65536)
            except (ValueError,TypeError,UnicodeError,SyntaxError):
                continue
            if source is None:
                continue
            assessments=next((a["effective"]["relevance"]["label"] for a in
                candidate_assessments(self.db,collection,row["id"]) if a["author_key"]==author_key),None)
            result.append({"candidate_id":row["id"],"state":row["state"],"excerpt":source["text"][:2048],
                           "truncated":len(source["text"])>2048,"classification":assessments})
        return result

    def show(self, actor: Actor, candidate_id: str, collection: str = "reference") -> dict:
        self._review_permission(actor, collection)
        return self._summary(self._row(collection,candidate_id), preview=True)

    def reply_context_steps(self,actor: Actor,candidate_id: str,revision: int,collection: str="reference"):
        """Read one verified immediate parent for an existing timeline reply.

        Only the exact parent derived from retained evidence can be fetched.
        The result is a live preview, not new admitted or archived content.
        No registry transaction is held during the bounded provider lookup.
        """
        from urllib.error import HTTPError
        from docsrc.acquisition.tweet_timeline import resolve_reply_context
        from docsrc.acquisition.tweet_identity import live_status_id
        from docsrc.connectors.twitter_schedule import provider_timing
        self._review_permission(actor,collection)
        def current():
            row=self._row(collection,candidate_id)
            if row["revision"]!=revision or row["state"] not in {"inbox","filtered"}:
                raise Conflict("candidate changed or is not available for review")
            return row
        row=current()
        # Use the same verified detail projection for both retained
        # timeline requests and native prepared packets.
        detail=self._summary(row,preview=True)
        preview=detail.get("tweet_preview") or detail.get("reply_preview")
        reference=preview.get("reply_to") if preview else None
        if not preview or not (reference or preview.get("is_reply")):
            raise CoreError("candidate has no evidenced reply")
        if reference and reference.get("post") is not None:
            return {"post":reference["post"],"retained":True}
        _,pause=provider_timing(self.db,datetime.now(timezone.utc))
        if pause:
            return {"post":None,"retained":False,"rate_limited":True}
        try:
            # The already verified focal projection can identify the status
            # even when the timeline omitted its immediate parent's ID.
            focal={"id":live_status_id(preview["url"]),"url":preview["url"],"text":preview["text"],
                   "created_at":preview["published_at"],"author":{"screen_name":preview["handle"]},
                   "replying_to":preview.get("reply_handle")}
            reference,parent,_=yield IO(lambda:resolve_reply_context(focal,reference=reference))
            post=_tweet_post_preview(parent,8192,reference["id"])
        except HTTPError as exc:
            current()
            return {"post":None,"retained":False,"rate_limited":exc.code==429}
        except (OSError,ValueError,TypeError,AttributeError,OverflowError,CoreError):
            current()
            return {"post":None,"retained":False}
        current()
        return {"post":post,"retained":False}

    def read_artifact(self, actor: Actor, candidate_id: str, revision: int, role: str,
                      name: str, collection: str = "reference", *, output: int = 1) -> bytes:
        self._review_permission(actor, collection)
        row = self._row(collection,candidate_id)
        if row["revision"] != revision or row["state"] not in {"inbox","filtered"}:
            raise Conflict("candidate changed or is not available for review")
        directory, plan = self._payload(row,"prepared_payload" if row["prepared_payload"] else "input_payload")
        if plan["kind"] == "packets":
            if not 1 <= output <= len(plan["packets"]):
                raise ValueError("invalid staged output")
            item = plan["packets"][output-1]
            entries = [*item["assets"], *item["observation_assets"],
                       {"role":"markdown","name":"document.md",**item["markdown"]}]
        else:
            req = plan["request"]
            entries = [*req["evidence"], *req["observation_assets"]]
            if req["file"]:
                entries.append(req["file"])
        matches = [entry for entry in entries if (entry["role"],entry["name"])==(role,name)]
        if len(matches)!=1:
            raise CoreError("unknown or ambiguous staged artifact")
        entry = matches[0]
        return verify(directory/entry["sha256"],entry["sha256"],entry["size"])

    def _release(self, row, state: str) -> None:
        if state=="discarding":
            self.db.execute("""UPDATE capture_requests SET note=NULL,rationale=NULL,confidence='unassessed' WHERE EXISTS
                (SELECT 1 FROM stage_requests r WHERE (r.actor,r.collection,r.id)=(capture_requests.actor,capture_requests.collection,capture_requests.core_id)
                 AND r.candidate_id=?)""",(row["id"],))
        self.db.execute("""UPDATE stage_candidates SET state=?, retrieval='none',
            input_payload=NULL,prepared_payload=NULL,baseline=NULL,updated_at=? WHERE id=?""",
            (state,_now(),row["id"]))
        self.db.execute("UPDATE stage_payloads SET status='cleanup' WHERE candidate_id=? AND status='owned'", (row["id"],))

    def _promote(self, actor: Actor, row, command: ReviewCommand) -> StageReceipt:
        actor.require(row["collection"],save=True)
        if row["promotion_actor"] != actor.id:
            raise CoreError("promotion must be resumed by its authorized reviewer")
        packets = self._packets(row)
        internal = IntakeRequest(row["promotion_id"],row["collection"],AdmissionPolicy.AUTO_SAVE,packets[0])
        reservation = self.db.execute("""SELECT binding FROM acquisition_requests
            WHERE actor=? AND collection=? AND id=?""",(actor.id,row["collection"],row["promotion_id"])).fetchone()
        if reservation is None:
            raise IntegrityError("missing promotion reservation")
        if group_row(self.library,actor,internal) is None:
            create_group(self.library,actor,internal,reservation["binding"],packets=packets)
        else:
            finish_group(self.library,actor,internal)
        with self.db:
            self._release(row,"promoted_cleanup")
        self._cleanup()
        return self._receipt(self._row(row["collection"],row["id"]),command.request_id)

    def save_timeline(self,actor: Actor,request_id: str,candidate_id: str,expected_revision: int,
                      collection: str="reference") -> StageReceipt:
        return run_inline(self.save_timeline_steps(actor,request_id,candidate_id,expected_revision,collection))

    def save_timeline_steps(self,actor: Actor,request_id: str,candidate_id: str,expected_revision: int,
                            collection: str="reference"):
        """Explicit one-click approval of a retained timeline candidate.

        Use the existing durable acquire and promote commands. Each has its
        own stable binding; never skip the accepted-source baseline fence.
        An interrupted acquisition/promotion is not automatically repeated.
        """
        self._review_permission(actor,collection)
        actor.require(collection,save=True)
        require_collection_writable(self.db,collection)
        # Validate the client ID and revision before deriving internal IDs.
        ReviewCommand(request_id,candidate_id,expected_revision,"promote")
        key=fingerprint(["timeline-save",request_id])
        acquisition=ReviewCommand("timeline-acquire-"+key,candidate_id,expected_revision,"acquire")
        promotion_id="timeline-promote-"+key
        args=(actor.id,collection)
        acquired=self.db.execute("SELECT 1 FROM review_requests WHERE actor=? AND collection=? AND id=?",
                                 (*args,acquisition.request_id)).fetchone()
        promoted=self.db.execute("SELECT 1 FROM review_requests WHERE actor=? AND collection=? AND id=?",
                                 (*args,promotion_id)).fetchone()
        promotion=ReviewCommand(promotion_id,candidate_id,expected_revision+int(bool(acquired)),"promote")
        if promoted:
            return (yield from self.review_steps(actor,promotion,collection))
        if acquired:
            # Revalidate the acquisition binding; a failed or uncertain
            # attempt is rejected by review rather than silently retried.
            yield from self.review_steps(actor,acquisition,collection)
            return (yield from self.review_steps(actor,promotion,collection))
        row=self._row(collection,candidate_id)
        if row["state"]!="inbox" or row["revision"]!=expected_revision:
            raise Conflict("candidate changed; inspect before saving")
        directory,plan=self._payload(row,"input_payload")
        if plan["kind"]!="request" or _timeline_preview(directory,plan["request"],detail=False) is None:
            raise CoreError("direct timeline save requires verified retained tweet evidence")
        if plan["request"].get("vision_model"):
            raise CoreError("hosted vision requires separate authorized review")
        self.library.require_promotion_fence(collection)
        if row["retrieval"]=="ready":
            return (yield from self.review_steps(actor,promotion,collection))
        if row["retrieval"] not in {"unacquired","failed","uncertain"}:
            raise Conflict("candidate acquisition is pending")
        yield from self.review_steps(actor,acquisition,collection)
        return (yield from self.review_steps(actor,ReviewCommand(promotion_id,candidate_id,expected_revision+1,"promote"),collection))

    def review(self, actor: Actor, command: ReviewCommand,
               collection: str = "reference") -> StageReceipt:
        return run_inline(self.review_steps(actor,command,collection))

    def review_steps(self, actor: Actor, command: ReviewCommand, collection: str = "reference"):
        self._review_permission(actor, collection)
        require_collection_writable(self.db,collection)
        self.recover()
        args = (actor.id,collection,command.request_id)
        require_request(self.db,*args)
        binding = fingerprint(asdict(command))
        row = self._row(collection,command.candidate_id)
        if row["id"] in self.library.active_review_acquisitions:
            raise Conflict("candidate acquisition is still active")
        prior = self.db.execute("SELECT * FROM review_requests WHERE actor=? AND collection=? AND id=?",args).fetchone()
        if prior:
            if prior["binding"] != binding:
                raise Conflict("review request ID already binds another action or revision")
            if prior["status"] == "done":
                return self._receipt(row,command.request_id)
            if prior["status"] == "pending" and prior["action"] == "promote" and row["state"] == "promoting":
                return self._promote(actor,row,command)
            raise CoreError("review attempt did not complete; inspect the candidate and use a new request ID")
        if self._other_request(args,review=True):
            raise Conflict("request ID belongs to another intake")
        if row["revision"] != command.expected_revision:
            raise Conflict("review revision changed; inspect before retrying")
        action = command.action
        state = row["state"]
        if state not in {"inbox","filtered"}:
            raise Conflict("candidate is not available for a new review action")
        if action == "filter" and state != "inbox" or action == "restore" and state != "filtered":
            raise Conflict("review action does not match candidate state")
        if action in {"acquire","refresh","promote"} and state != "inbox":
            raise Conflict("restore a filtered candidate before acquisition or promotion")
        if action in {"refresh","promote"} and row["retrieval"] != "ready":
            raise Conflict("acquire and review the frozen representation before promotion")
        if action == "acquire":
            if row["retrieval"] not in {"unacquired","failed","uncertain"}:
                raise Conflict("candidate already has a frozen representation")
            directory,plan = self._payload(row,"input_payload")
            request = decode_request(directory,plan["request"])
            profile = validate_request(request)
            if request.vision_model and not (actor.can_use_hosted_vision and command.allow_hosted_vision):
                raise CoreError("hosted vision requires explicit authorized reviewer approval")
            cache_key = acquisition_cache_key(request,profile)
            require_cache(self.db,collection,cache_key)
        if action in {"refresh","promote"}:
            packets = self._packets(row)
            baseline = self._baseline(collection,packets)
            if action == "promote":
                actor.require(collection,save=True)
                self.library.require_promotion_fence(collection)
                if baseline != json.loads(row["baseline"]):
                    raise Conflict("accepted source changed since review; refresh and review again")

        with self.db:
            self.db.execute("INSERT INTO review_requests VALUES (?,?,?,?,?,?,'pending')",
                            (*args,binding,row["id"],action))
            self.db.execute("UPDATE stage_candidates SET revision=revision+1,updated_at=? WHERE id=?",
                            (_now(),row["id"]))
            if action == "filter" or action == "restore":
                self.db.execute("UPDATE stage_candidates SET state=? WHERE id=?",
                                ("filtered" if action=="filter" else "inbox",row["id"]))
            elif action == "discard":
                self._release(row,"discarding")
            elif action == "refresh":
                self.db.execute("UPDATE stage_candidates SET baseline=? WHERE id=?",(_json(baseline),row["id"]))
            elif action == "acquire":
                self.db.execute("UPDATE stage_candidates SET retrieval='acquiring' WHERE id=?",(row["id"],))
            elif action == "promote":
                promotion_id = "promotion-" + uuid4().hex
                self.db.execute("""INSERT INTO acquisition_requests(actor,collection,id,binding,cache_key)
                    VALUES (?,?,?,?,NULL)""",(actor.id,collection,promotion_id,
                    fingerprint({"candidate":row["id"],"revision":row["revision"],"review":binding})))
                self.db.execute("""UPDATE stage_candidates SET state='promoting',promotion_actor=?,promotion_id=?
                    WHERE id=?""",(actor.id,promotion_id,row["id"]))
            if action in {"filter","restore","refresh"}:
                self.db.execute("UPDATE review_requests SET status='done' WHERE actor=? AND collection=? AND id=?",args)
        if action == "discard":
            self._cleanup()
        elif action == "promote":
            return self._promote(actor,self._row(collection,row["id"]),command)
        elif action == "acquire":
            self.library.active_review_acquisitions.add(row["id"])
            try:
                try:
                    result = yield IO(lambda: produce(request))
                finally:
                    self.library.active_review_acquisitions.discard(row["id"])
                require_collection_writable(self.db,collection)
                require_request(self.db,*args)
                current=self._row(collection,row["id"])
                if (current["revision"]!=row["revision"]+1 or current["state"]!="inbox" or
                        current["retrieval"]!="acquiring"):
                    raise Conflict("candidate changed during acquisition")
                require_cache(self.db,collection,cache_key)
                packets = result if isinstance(result,tuple) else (result,)
                if profile in {"audio","video"} and acquisition_cache_key(request,profile)!=cache_key:
                    raise CoreError("configured acquisition model changed")
                if profile == "youtube" and request.youtube_audio_fallback:
                    final_key = acquisition_cache_key(request, profile)
                    if cache_key is not None and final_key != cache_key:
                        raise CoreError("configured acquisition model changed")
                    require_cache(self.db, collection, final_key)
                plan,blobs = encode_packets(packets)
                baseline = self._baseline(collection,packets)
                payload_id,victims = self._write_payload(collection,row["id"],{"kind":"packets","packets":plan},blobs)
            except Exception as exc:
                with self.db:
                    self.db.execute("""UPDATE stage_candidates SET retrieval='failed',updated_at=? WHERE id=?
                        AND revision=? AND state='inbox' AND retrieval='acquiring'""",(_now(),row["id"],row["revision"]+1))
                    self.db.execute("UPDATE review_requests SET status='failed' WHERE actor=? AND collection=? AND id=?",args)
                # Avoid retaining provider errors/private response text in state.
                raise CoreError("staged acquisition failed; inspect and retry explicitly") from exc
            with self.db:
                self.db.execute("UPDATE stage_payloads SET status='owned' WHERE id=? AND status='writing'",(payload_id,))
                self.db.execute("""UPDATE stage_candidates SET prepared_payload=?,baseline=?,retrieval='ready',updated_at=?
                    WHERE id=?""",(payload_id,_json(baseline),_now(),row["id"]))
                self.db.execute("UPDATE review_requests SET status='done' WHERE actor=? AND collection=? AND id=?",args)
                self._evict(collection,victims)
            if victims:
                self._cleanup()
        return self._receipt(self._row(collection,row["id"]),command.request_id)

    def bulk(self, actor: Actor, commands: tuple[ReviewCommand,...],
             collection: str = "reference") -> list[dict[str, Any]]:
        self._review_permission(actor, collection)
        if not 1 <= len(commands) <= 100 or len({c.candidate_id for c in commands})!=len(commands) or len({c.request_id for c in commands})!=len(commands):
            raise ValueError("bulk review requires 1–100 distinct candidate and request IDs")
        results = []
        for command in commands:
            try:
                results.append(asdict(self.review(actor,command,collection)))
            except (CoreError,ValueError,OSError,sqlite3.Error) as exc:
                results.append({"candidate_id":command.candidate_id,"request_id":command.request_id,
                                "status":"uncertain" if isinstance(exc,(IntegrityError,OSError,sqlite3.Error)) else "failed","error":str(exc)})
        return results
