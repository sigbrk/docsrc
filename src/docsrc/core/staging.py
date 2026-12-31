"""Private staging, explicit review and promotion using the shared save core.

The registry owns private payload directories before any bytes are written.
Only prepared, reviewed packets can be promoted; promotion uses the ordinary
durable multi-output save path. No provider work runs on Stage or recovery.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from docsrc.acquisition.dispatch import acquisition_cache_key, uses_model_cache, produce, validate_request
from docsrc.acquisition.tweet import (BROWSER_IMAGES, TweetMediaCache, browser_image_type,
                                     fetch_staged_tweet_image, staged_tweet_image_url)
from .acquisition_group import create_group_steps, finish_group_steps, group_row
from .io_steps import IO, run_inline
from . import file_work
from .commands import ActionConflict, Actor, Conflict, CoreError, IntegrityError, IntakeRequest, ReviewCommand, StageReceipt
from .collections import require_collection_writable, validate_collection_id
from .catalog import FILTER_KINDS, KINDS, FILE_TYPES, classify_metadata
from .filesystem import artifact_limit, checked_dir, fsync_dir, verify, write_new, read_regular
from .models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentIdentity, DocumentPacket, fingerprint, sha256
from .prepared import decode_packet, decode_request, encode_packets, encode_request
from .capture_history import plan_keys, remember
from .retention import identity_digest, require_active, require_identity, require_request, require_cache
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


class StagingCapacityExceeded(CoreError):
    """Local capacity prevented intake, with an operator-safe explanation."""


class StagedAcquisitionFailed(CoreError):
    def __init__(self):
        super().__init__("Docsrc could not acquire the content needed for this action. Refresh the item in Staging before trying again.")


class AlreadySavedForStaging(Conflict):
    def __init__(self):
        super().__init__("This item is already saved in the Library. You can still forward it.")


@dataclass(frozen=True)
class StagedImage:
    output: int | None
    url: str | None = None
    directory: Path | None = None
    entry: dict | None = None

    def read(self) -> bytes:
        if self.directory is None or self.entry is None:
            raise CoreError("load this staged image first")
        return verify(self.directory/self.entry["sha256"],self.entry["sha256"],self.entry["size"])


def _status_date(locator: str | None) -> str | None:
    from docsrc.acquisition.tweet_identity import live_status_id
    try:
        ident = int(live_status_id(locator))
        # X Snowflake IDs use the upper 41 bits for milliseconds since
        # 2010-11-04. Older sequential IDs have no timestamp.
        if 10**12 <= ident < 2**63:
            return datetime.fromtimestamp(((ident >> 22)+1288834974657)/1000,timezone.utc).isoformat()
    except (ValueError, OverflowError):
        pass
    return None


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
    def has_media(post,depth=0):
        media=post.get("media")
        return bool(isinstance(media,dict) and any(media.get(k) for k in ("photos","videos","all"))) or (depth<12 and isinstance(post.get("quote"),dict) and has_media(post["quote"],depth+1))
    return {"author":name[:256] if isinstance(name,str) else "",
            "handle":handle,"published_at":status_time(node).isoformat(),
            "url":f"https://x.com/{handle}/status/{node['id']}",
            "text":text[:limit],"truncated":len(text)>limit,
            "has_media":has_media(node),"is_reply":bool(parent or parent_handle),
            "reply_handle":normalize_twitter_author_key(parent_handle)}


def timeline_post_preview(node: object,observations: dict[str,bytes],*,expected_id: str,
                          focal_limit: int,context_limit: int) -> dict:
    """One verified focal/parent/quote projection for staging and admission."""
    from docsrc.acquisition.tweet_timeline import retained_reply_context
    result=_tweet_post_preview(node,focal_limit,expected_id)
    if isinstance(node.get("quote"),dict):
        try:
            result["quote"]=_tweet_post_preview(node["quote"],context_limit)
        except (ValueError,TypeError,AttributeError,OverflowError):
            pass
    reference,parent=retained_reply_context(node,observations)
    if reference is not None:
        if parent is not None:
            reference["post"]=_tweet_post_preview(parent,context_limit)
        result["reply_to"]=reference
    return result


def _timeline_record(directory: Path, request: dict) -> bytes | None:
    from docsrc.acquisition.dispatch import url_profile
    profile=request.get("profile")
    if profile=="auto" and request.get("locator"):
        profile=url_profile(request["locator"])
    if profile!="tweet":
        return None
    from docsrc.acquisition.tweet_timeline import MAX_RECORD_BYTES
    records=[entry for entry in request["evidence"]
             if (entry["role"],entry["name"])==("tweet_record","timeline-content.json")]
    if len(records)!=1 or not 0<records[0]["size"]<=MAX_RECORD_BYTES:
        return None
    record=records[0]
    return verify(directory/record["sha256"],record["sha256"],record["size"])


def _timeline_observations(directory: Path, request: dict, prepared=None) -> dict[str,bytes]:
    """Read only bounded status records. A later acquisition can supply the article body."""
    from docsrc.acquisition.tweet_timeline import MAX_RECORD_BYTES
    from docsrc.acquisition.x_article import ARTICLE_OBSERVATION, ARTICLE_RETRIEVED, NATIVE_ARTICLE
    observations={}
    for entry in request.get("observation_assets",[]):
        if (entry["role"]=="provider_record" and entry["name"] in {"reply-focal.json","reply-parent.json",ARTICLE_OBSERVATION}
                and 0<entry["size"]<=MAX_RECORD_BYTES):
            observations[entry["name"]]=verify(directory/entry["sha256"],entry["sha256"],entry["size"])
    if prepared:
        folder,packet=prepared
        if packet["provenance"]["producer"]==NATIVE_ARTICLE:
            for entry in packet["observation_assets"]:
                if ((entry["role"],entry["name"])==("provider_record",ARTICLE_RETRIEVED)
                        and 0<entry["size"]<=MAX_RECORD_BYTES):
                    # The shared observed_article check still requires the exact
                    # focal status, author and attached article identifier.
                    observations[ARTICLE_OBSERVATION]=verify(folder/entry["sha256"],entry["sha256"],entry["size"])
    return observations


def _timeline_preview(directory: Path, request: dict, *, detail: bool, prepared=None) -> dict | None:
    """Present already retained tweet evidence without acquisition or writes."""
    raw=_timeline_record(directory,request)
    if raw is None:
        return None
    observations=_timeline_observations(directory,request,prepared)
    result=timeline_record_preview(raw,observations,request["locator"],detail=detail)
    if result:
        result["media_mode"]=request["tweet_media"]
        result["include_thread"]=request["tweet_thread"]
    return result


def timeline_record_preview(raw: bytes,observations: dict[str,bytes],locator: str,*,detail: bool) -> dict | None:
    """Present a verified status even when the attached article cannot be classified."""
    from docsrc.acquisition.tweet_identity import live_status_id
    from docsrc.acquisition.x_article import ARTICLE_OBSERVATION, article_text, focal_article_id, observed_article
    try:
        focal=json.loads(raw)
        limit=32768 if detail else 8192
        result=timeline_post_preview(focal,observations,expected_id=live_status_id(locator),
            focal_limit=limit,context_limit=8192)
        if (article_id:=focal_article_id(focal)):
            evidence=(Artifact("provider_record",ARTICLE_OBSERVATION,"application/json",observations[ARTICLE_OBSERVATION]),) if ARTICLE_OBSERVATION in observations else ()
            article=observed_article(focal,evidence)
            result["article"]={"id":article_id,"title":article["title"][:512] if article else None,"available":article is not None}
            if article:
                text=article_text(article)
                result.update(text=text[:limit],truncated=len(text)>limit)
                result.pop("quote",None)
                result.pop("reply_to",None)
    except (ValueError,TypeError,AttributeError,OverflowError):
        return None
    return result


def _timeline_images(directory: Path, request: dict) -> list[str]:
    from docsrc.acquisition.tweet_fetch import LiveTweetFetcher
    from docsrc.acquisition.tweet_identity import live_status_id
    from docsrc.acquisition.tweet_timeline import validate_status
    raw=_timeline_record(directory,request)
    if raw is None:
        return []
    urls={}
    try:
        node=validate_status(json.loads(raw),expected_id=live_status_id(request["locator"]))
        # Match the native renderer's depth and attachment selection.
        for _ in range(13):
            if not isinstance(node,dict):
                break
            for url in LiveTweetFetcher.attachment_urls(node):
                if staged_tweet_image_url(url):
                    urls[url]=None
            node=node.get("quote")
    except (ValueError,TypeError,AttributeError,OverflowError):
        return []
    return list(urls)


def _prepared_tweet_media(directory: Path, packet: dict) -> list[dict]:
    if packet["identity"]["namespace"]!="tweet_status" or packet["provenance"]["producer"]!="native-tweet-fetch":
        return []
    for entry in packet["assets"]:
        if (entry["role"],entry["name"])==("provenance","observation.json"):
            data=verify(directory/entry["sha256"],entry["sha256"],entry["size"])
            return json.loads(data)["media"]
    return []


def _prepared_tweet_nodes(directory: Path, packet: dict) -> dict:
    """Index at most four MiB of verified native responses by exact status ID."""
    from docsrc.acquisition.tweet_timeline import MAX_RECORD_BYTES,validate_status
    from docsrc.acquisition.tweet_identity import live_node_id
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
            if isinstance(response.get("data"),list):
                from docsrc.acquisition.twex import post
                for item in response["data"][:100]:
                    try:
                        candidates.append(post(item))
                    except (KeyError,ValueError,TypeError,AttributeError,OverflowError):
                        continue
            for value in candidates:
                try:
                    node=validate_status(value)
                    nodes.setdefault(live_node_id(node),node)
                except (ValueError,TypeError,AttributeError,OverflowError):
                    pass
        except (ValueError,TypeError,UnicodeError):
            pass
    return nodes


def _tweet_classification_input(directory: Path, request: dict, prepared):
    """Rebuild the verified focal record, never a rendered Markdown thread."""
    from docsrc.acquisition.tweet_identity import live_status_id
    from docsrc.acquisition.tweet_timeline import MAX_RECORD_BYTES, reply_reference, validate_status
    from docsrc.acquisition.x_article import ARTICLE_OBSERVATION, NATIVE_ARTICLE
    sid=live_status_id(request["locator"])
    identity=DocumentIdentity("tweet_status",sid)
    if prepared and prepared[1]["identity"]!=asdict(identity):
        raise IntegrityError("prepared tweet identity changed")
    raw=_timeline_record(directory,request)
    observations=_timeline_observations(directory,request,prepared)
    if raw is None and prepared:
        folder,packet=prepared
        producer=packet["provenance"]["producer"]
        if producer not in {"native-tweet-fetch",NATIVE_ARTICLE}:
            return None
        retained={"profile":"tweet","evidence":packet["observation_assets"],
                  "observation_assets":packet["observation_assets"]}
        raw=_timeline_record(folder,retained)
        observations={**_timeline_observations(folder,retained),**observations}
        if raw is None and producer==NATIVE_ARTICLE:
            raw=observations.get(ARTICLE_OBSERVATION)
            # A direct status fetch can supply the complete article in its
            # first response. In that case there is no follow-up status asset.
            if (raw is None and packet["coverage"]=="full_text" and
                    live_status_id(packet["metadata"]["source_url"])==sid and
                    packet["markdown"]["size"]<=MAX_RECORD_BYTES):
                article=decode_packet(folder,{**packet,"assets":[],"observation_assets":[]})
                return article,packet["metadata"],identity,"markdown"
        elif raw is None:
            nodes=_prepared_tweet_nodes(folder,packet)
            if sid in nodes:
                raw=json.dumps(nodes[sid],ensure_ascii=False).encode()
                parent=reply_reference(nodes[sid])
                if parent and parent["id"] in nodes:
                    observations["reply-parent.json"]=json.dumps(nodes[parent["id"]],ensure_ascii=False).encode()
    if raw is None:
        return None
    validate_status(json.loads(raw),expected_id=sid)
    value=AcquisitionRequest(request["locator"],"tweet",
        evidence=(Artifact("tweet_record","timeline-content.json","application/json",raw),),
        observation_assets=tuple(Artifact("provider_record",name,"application/json",data)
                                 for name,data in observations.items()))
    return value,{"source_url":value.locator},identity,"text"


def _prepared_reply_preview(directory: Path,plan: dict,timeline: dict|None=None) -> dict|None:
    """Expose only the focal post and its exact immediate parent."""
    from docsrc.acquisition.tweet_timeline import _resolved_reference,reply_reference,validate_reply_parent
    if plan["kind"]!="packets" or len(plan["packets"])!=1:
        return None
    packet=plan["packets"][0]
    identity=packet["identity"]
    if identity["namespace"]!="tweet_status" or packet["provenance"]["producer"]!="native-tweet-fetch":
        return None
    if timeline is not None and (not (timeline.get("is_reply") or timeline.get("reply_to")) or (timeline.get("reply_to") or {}).get("post")):
        return None
    nodes=_prepared_tweet_nodes(directory,packet)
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

    def _public_state(self, row) -> str:
        # Discarded is the existing custody-release state, not a rejection.
        # The explicit completed forwarding receipt distinguishes the outcome.
        if row["state"] in ("discarding","discarded") and self.db.execute("""
                SELECT 1 FROM delivery_ext_reviews WHERE collection=? AND candidate_id=?
                AND disposition='delivery' AND completed_at IS NOT NULL
                AND json_extract(result,'$.resolved')=1
                UNION ALL SELECT 1 FROM delivery_ext_intakes WHERE collection=? AND candidate_id=?""",
                (row["collection"],row["id"],row["collection"],row["id"])).fetchone():
            return "forwarded"
        return row["state"]

    def _receipt(self, row, request_id: str) -> StageReceipt:
        public=self._public_state(row)
        state = {"inbox": "staged", "promoted_cleanup": "promoting"}.get(public, public)
        return StageReceipt(request_id, row["id"], state, row["revision"], row["retrieval"])

    def _usage(self, collection: str) -> dict:
        limits = self.db.execute("SELECT max_items,max_bytes FROM staging_limits WHERE collection=?",
                                 (collection,)).fetchone()
        states=dict(self.db.execute("""SELECT state,count(*) FROM stage_candidates
            WHERE collection=? AND state NOT IN ('promoted','discarded') GROUP BY state""", (collection,)))
        candidates=sum(states.values())
        count=candidates
        size = self.db.execute("SELECT coalesce(sum(byte_size),0) FROM stage_payloads WHERE collection=?",
                               (collection,)).fetchone()[0]
        total = self.db.execute("SELECT coalesce(sum(byte_size),0) FROM stage_payloads").fetchone()[0]
        # A direct capture binds its delivery event in the same transaction as
        # publication. Charge stage-backed copies and automatic intake to the
        # shared quota. An unpublished copy without a candidate has no staging claim.
        transient_count,transient_bytes,installation_transient_bytes=self.db.execute("""SELECT
                count(*) FILTER (WHERE collection=:collection),
                coalesce(sum(byte_size) FILTER (WHERE collection=:collection),0),
                coalesce(sum(byte_size),0)
            FROM delivery_ext_transients WHERE state<>'purged' AND
                (candidate_id IS NOT NULL OR event_id IS NOT NULL AND event_id NOT IN (
                    SELECT delivery_event_id FROM capture_requests WHERE delivery_event_id IS NOT NULL
                ))""",{"collection":collection}).fetchone()
        count+=transient_count
        size+=transient_bytes
        total+=installation_transient_bytes
        free = shutil.disk_usage(self.root).free
        evictions=self.db.execute("""SELECT count(*) FROM review_requests
            WHERE collection=? AND actor=? AND action='discard'""",(collection,EVICTION_ACTOR)).fetchone()[0]
        max_items,max_bytes=limits if limits else (DEFAULT_ITEMS,DEFAULT_BYTES)
        reasons=[reason for reason,reached in (
            ("items",count>=max_items),("collection_bytes",size>=max_bytes),
            ("installation_bytes",total>=INSTALLATION_BYTES),("free_disk",free<FREE_RESERVE),
        ) if reached]
        return {"items": count, "bytes": size, "max_items": max_items,
                "inbox_items": states.get("inbox",0), "set_aside_items": states.get("filtered",0),
                "other_candidate_items": candidates-states.get("inbox",0)-states.get("filtered",0),
                "overflow_policy":overflow_policy(self.library.installation.state,collection),
                "evicted_count":evictions,"transient_items":transient_count,"transient_bytes":transient_bytes,
                "max_bytes": max_bytes,
                "installation_bytes": total, "installation_max_bytes": INSTALLATION_BYTES,
                "free_bytes": free, "capacity_reasons": reasons, "backpressure": bool(reasons)}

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
                       new_candidate: bool, *, prepared: int = 0, allow_eviction: bool = True,
                       initial_filtered: bool = False) -> list:
        require_collection_writable(self.db,collection)
        usage=self._usage(collection)
        # The new scratch bytes must fit before we discard anything.
        if usage["free_bytes"] < size-prepared+FREE_RESERVE:
            raise StagingCapacityExceeded("Private staging capacity exceeded. Free disk space on the installation volume.")
        count_needed=max(0,usage["items"]+int(new_candidate)-usage["max_items"]) if new_candidate else 0
        bytes_needed=max(0,usage["bytes"]+size-usage["max_bytes"],
                         usage["installation_bytes"]+size-INSTALLATION_BYTES)
        if not count_needed and not bytes_needed:
            return []
        if count_needed:
            reason=f"{usage['items']} of {usage['max_items']} items in use"
        elif usage["installation_bytes"]+size>INSTALLATION_BYTES:
            reason="installation storage limit reached"
        else:
            reason="collection storage limit reached"
        message=f"Private staging capacity exceeded ({reason}). Review staged items and retained forwards."
        if not allow_eviction or usage["overflow_policy"]!="oldest-first" or size>usage["max_bytes"]:
            raise StagingCapacityExceeded(message)
        victims=self._eviction_plan(collection,candidate_id,count_needed,bytes_needed,
                                    allow_inbox=not initial_filtered)
        if victims:
            return victims
        if initial_filtered and count_needed<=1 and bytes_needed<=size:
            # Even the newest filter ranks below the Inbox. Give it a normal
            # replayable eviction receipt in the same transaction as admission.
            return [{"id":candidate_id,"state":"filtered","revision":1}]
        raise StagingCapacityExceeded(message+" Protected candidates cannot be automatically evicted.")

    def _eviction_plan(self, collection: str, candidate_id: str, count_needed: int,
                       bytes_needed: int, *, allow_inbox: bool) -> list:
        """Plan automatic filters first, then eligible Inbox items if allowed. Never return a partial plan."""
        victims=[]
        released=0
        active=set().union(*self.library.active_stage_classifications.values())
        for row in self.db.execute("""SELECT c.id,c.revision,c.state,
            (SELECT coalesce(sum(p.byte_size),0) FROM stage_payloads p
             WHERE p.candidate_id=c.id AND p.collection=c.collection AND p.status='owned') AS reclaim_bytes
            FROM stage_candidates c WHERE c.collection=:collection AND c.id<>:candidate
            AND c.retrieval IN ('unacquired','ready','failed')
            AND c.id NOT IN (SELECT candidate_id FROM review_requests
                WHERE collection=:collection AND status='pending')
            AND NOT EXISTS (SELECT 1 FROM delivery_waiting_staged w WHERE w.candidate_id=c.id)
            AND ((:allow_inbox AND c.state='inbox') OR (c.state='filtered'
                AND c.id NOT IN (SELECT candidate_id FROM stage_requests WHERE collection=:collection
                    AND actor NOT LIKE 'connector-%' AND actor NOT LIKE 'stage-classifier-%')
                AND c.id NOT IN (SELECT candidate_id FROM review_requests WHERE collection=:collection
                    AND actor NOT LIKE 'connector-%' AND actor NOT LIKE 'stage-classifier-%')
                AND NOT EXISTS (SELECT 1 FROM delivery_ext_reviews r
                    WHERE r.collection=c.collection AND r.candidate_id=c.id)))
            ORDER BY c.state='inbox',c.created_at,c.id""",
            {"collection":collection,"candidate":candidate_id,"allow_inbox":allow_inbox}):
            if row["id"] in active:
                continue
            victims.append(row)
            released+=row["reclaim_bytes"]
            if len(victims)>=count_needed and released>=bytes_needed:
                return victims
        return []

    def _evict(self, collection: str, victims: list) -> None:
        """Caller commits eviction intents together with the verified admission."""
        require_collection_writable(self.db,collection)
        for row in victims:
            changed=self.db.execute("""UPDATE stage_candidates SET revision=revision+1
                WHERE collection=? AND id=? AND state=? AND revision=?""",
                (collection,row["id"],row["state"],row["revision"])).rowcount
            if changed!=1:
                raise Conflict("staging eviction plan changed")
            command=ReviewCommand("evict-"+uuid4().hex,row["id"],row["revision"],"discard")
            self.db.execute("INSERT INTO review_requests VALUES (?,?,?,?,?,?,'pending')",
                (EVICTION_ACTOR,collection,command.request_id,fingerprint(asdict(command)),row["id"],"discard"))
            self._release(row,"discarding")

    def _write_payload(self, collection: str, candidate_id: str, plan: dict,
                       blobs: dict[str, bytes], *, new_candidate: bool = False,
                       allow_eviction: bool = True, initial_filtered: bool = False) -> tuple[str,list]:
        size = sum(map(len, blobs.values()))
        victims=self._capacity_plan(collection,candidate_id,size,new_candidate,prepared=file_work.prepared_bytes(blobs),
                                    allow_eviction=allow_eviction,initial_filtered=initial_filtered)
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

    def connector_owned(self, row) -> bool:
        """An overlapping submission or owner review prevents automatic release."""
        return row["state"]=="inbox" and not self.db.execute("""SELECT 1 FROM stage_requests WHERE candidate_id=?
            AND actor NOT LIKE 'connector-%' AND actor NOT LIKE 'stage-classifier-%' UNION ALL SELECT 1 FROM review_requests
            WHERE candidate_id=? AND actor NOT LIKE 'connector-%' AND actor NOT LIKE 'stage-classifier-%'""",
            (row["id"],row["id"])).fetchone()

    def release_archived_tweet(self, collection: str, identity: DocumentIdentity, observations, content_key: str) -> bool:
        """Retire redundant connector work in the transaction accepting the archive.

        Keep the connector ledger and the Library receipt. No owner approval,
        rejection, classifier feedback or delivery is implied by a duplicate.
        """
        if not self.db.in_transaction or identity.namespace!="tweet_status":
            raise IntegrityError("expected a publishing tweet archive")
        from .library import manifest_fingerprint
        registered={(a["role"],a["name"],a["sha256"]) for a in observations}
        rows=self.db.execute("""SELECT DISTINCT c.id,p.plan FROM capture_seen s
            JOIN stage_requests r ON (r.collection,r.actor,r.id)=(s.collection,s.actor,s.request_id)
            JOIN stage_candidates c ON (c.collection,c.id)=(r.collection,r.candidate_id)
            JOIN stage_payloads p ON p.id=c.input_payload AND p.candidate_id=c.id AND p.collection=c.collection
            WHERE s.collection=? AND s.digest=? AND r.actor GLOB 'connector-*'
            AND c.state IN ('inbox','filtered') AND c.revision=1 AND p.status='owned'
            AND c.retrieval IN ('unacquired','ready')
            AND NOT EXISTS (SELECT 1 FROM stage_requests x WHERE x.candidate_id=c.id AND x.actor NOT GLOB 'connector-*')
            AND NOT EXISTS (SELECT 1 FROM review_requests x WHERE x.candidate_id=c.id)
            AND NOT EXISTS (SELECT 1 FROM delivery_waiting_staged w WHERE w.candidate_id=c.id)
            AND NOT EXISTS (SELECT 1 FROM delivery_ext_intakes i WHERE i.collection=c.collection AND i.candidate_id=c.id)
            AND NOT EXISTS (SELECT 1 FROM delivery_ext_reviews x WHERE x.collection=c.collection AND x.candidate_id=c.id)""",
            (collection,identity_digest(identity))).fetchall()
        released=False
        for candidate,raw in rows:
            if any(candidate in ids for ids in self.library.active_stage_classifications.values()):
                continue
            plan=json.loads(raw)
            if plan["kind"]=="request":
                item=plan["request"]
                if item["profile"]!="tweet" or item.get("tags"):
                    continue
                evidence=item["evidence"]
            else:
                if len(plan["packets"])!=1:
                    continue
                item=plan["packets"][0]
                if item["identity"]!=asdict(identity):
                    continue
                assets=[{**a,"bytes":a["size"]} for a in item["assets"]]
                for asset in assets:
                    del asset["size"]
                if manifest_fingerprint(item["metadata"],item["coverage"],item["markdown"]["sha256"],assets)!=content_key:
                    continue
                evidence=[]
            evidence=[*evidence,*item["observation_assets"]]
            if not any(a["role"]=="tweet_record" and a["name"]=="timeline-content.json" for a in evidence):
                continue
            # A page digest describes the listing, not the post. Keep any
            # distinct post, reply context, article, thread or media evidence.
            if any((a["role"],a["name"],a["sha256"]) not in registered for a in evidence
                   if (a["role"],a["name"])!=("provenance","timeline-page.json")):
                continue
            self.db.execute("DELETE FROM stage_requests WHERE collection=? AND candidate_id=?",(collection,candidate))
            self.db.execute("DELETE FROM stage_candidates WHERE collection=? AND id=?",(collection,candidate))
            self.db.execute("""UPDATE stage_payloads SET status='cleanup'
                WHERE collection=? AND candidate_id=? AND status='owned'""",(collection,candidate))
            released=True
        return released

    def _release_forwarded(self, row, actor: Actor, request_id: str) -> None:
        """Queue cleanup in the transaction publishing a connector's forwarding receipt."""
        actor.require(row["collection"],save=True)
        if not self.db.in_transaction or not self.db.execute("""SELECT 1 FROM delivery_ext_intakes
            WHERE collection=? AND actor=? AND request_id=? AND candidate_id=? AND keep_review=0""",
            (row["collection"],actor.id,request_id,row["id"])).fetchone():
            raise IntegrityError("missing forwarding receipt for staged release")
        command=ReviewCommand("transient-release-"+fingerprint(request_id),row["id"],row["revision"],"discard")
        args=(actor.id,row["collection"],command.request_id)
        require_request(self.db,*args)
        if self._other_request(args,review=True) or not self.connector_owned(row):
            raise Conflict("candidate changed before forwarding")
        self.db.execute("INSERT INTO review_requests VALUES (?,?,?,?,?,?,'pending')",
                        (*args,fingerprint(asdict(command)),row["id"],command.action))
        changed=self.db.execute("""UPDATE stage_candidates SET revision=revision+1
            WHERE collection=? AND id=? AND state='inbox' AND retrieval='ready' AND revision=?""",
            (row["collection"],row["id"],row["revision"])).rowcount
        if changed!=1:
            raise Conflict("candidate changed before forwarding")
        self._release(row,"discarding")

    def _cached_images(self, row):
        for payload in self.db.execute("""SELECT id,plan FROM stage_payloads WHERE collection=? AND candidate_id=?
            AND status='owned' AND json_extract(plan,'$.kind')='preview_image'""",(row["collection"],row["id"])):
            directory=self.root/payload["id"]
            checked_dir(directory)
            yield directory,json.loads(payload["plan"])

    def _tweet_media_cache(self, row) -> TweetMediaCache:
        from functools import partial

        return {plan["url"]:(plan["requested_url"],partial(verify,directory/plan["image"]["sha256"],
                   plan["image"]["sha256"],plan["image"]["size"])) for directory,plan in self._cached_images(row)}

    def article_image_sources(self, row, output: int) -> dict[str, int]:
        """Bind inline article embeds to owned images of the selected output."""
        if not row["prepared_payload"]:
            return {}
        _, plan=self._payload(row,"prepared_payload")
        if not 0<=output<len(plan["packets"]) or plan["packets"][output]["provenance"]["producer"]!="native-x-article":
            return {}
        images=(image for image in self._images(row).values() if image.output==output)
        return {"docsrc-asset:"+image.entry["sha256"]:index for index,image in enumerate(images)
                if image.entry is not None}

    def needs_article(self, row) -> bool:
        """A retained focal article whose acquired packet still contains only the wrapper."""
        if row["retrieval"] != "ready" or row["input_payload"] == row["prepared_payload"]:
            return False
        from docsrc.acquisition.x_article import NATIVE_ARTICLE, focal_article_id

        directory, plan = self._payload(row, "input_payload")
        if plan["kind"] != "request":
            return False
        raw = _timeline_record(directory, plan["request"])
        if raw is None or not focal_article_id(json.loads(raw)):
            return False
        _, prepared = self._payload(row, "prepared_payload")
        return not any(packet["provenance"]["producer"] == NATIVE_ARTICLE for packet in prepared["packets"])

    def needs_tweet_media(self, row) -> bool:
        if row["retrieval"]!="ready":
            return False
        directory,plan=self._payload(row,"prepared_payload")
        return any(not item.get("local_path")
                   for packet in plan["packets"] for item in _prepared_tweet_media(directory,packet))

    def needs_reply_thread(self, row) -> bool:
        if row["state"]!="inbox" or row["retrieval"]!="ready":
            return False
        directory,plan=self._payload(row,"input_payload")
        request=plan.get("request")
        if not request or not request.get("tweet_thread"):
            return False
        preview=_timeline_preview(directory,request,detail=False)
        if not preview or not preview["is_reply"]:
            return False
        directory,prepared=self._payload(row,"prepared_payload")
        for packet in prepared["packets"]:
            provenance=packet["provenance"]
            if provenance["producer"]!="native-tweet-fetch" or provenance["detail"] not in ("fxtwitter-timeline","twexapi-timeline"):
                continue
            for entry in packet["assets"]:
                if (entry["role"],entry["name"])==("provenance","observation.json"):
                    data=verify(directory/entry["sha256"],entry["sha256"],entry["size"])
                    return not json.loads(data).get("reply_thread_attempted")
        return False

    def _images(self, row) -> dict[str, StagedImage]:
        directory,plan=self._payload(row,"prepared_payload" if row["prepared_payload"] else "input_payload")
        images={}
        cached={p["url"]:(path,p["image"]) for path,p in self._cached_images(row)}

        def add_remote(url: str, output: int | None):
            path,entry=cached.get(url,(None,None))
            images.setdefault(fingerprint(["stage-image",output,url]),StagedImage(output,url,path,entry))

        def add_owned(entry: dict, output: int | None):
            if entry["media_type"] in BROWSER_IMAGES:
                images.setdefault(fingerprint(["stage-image",output,entry["sha256"]]),
                                  StagedImage(output,directory=directory,entry=entry))

        if plan["kind"]=="request":
            request=plan["request"]
            if request["file"]:
                add_owned(request["file"],None)
            for url in _timeline_images(directory,request):
                add_remote(url,None)
        else:
            for output,packet in enumerate(plan["packets"]):
                for entry in packet["assets"]:
                    add_owned(entry,output)
                for item in _prepared_tweet_media(directory,packet):
                    if not item.get("local_path") and staged_tweet_image_url(item.get("url")):
                        add_remote(item["url"],output)
        return images

    def _baseline(self, collection: str, packets: tuple[DocumentPacket, ...]) -> list:
        result = []
        for packet in packets:
            require_identity(self.db,collection,packet.identity)
            source = self.library._document(collection, packet.identity)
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
        from .admission_classifier import recover_staged_classification
        recover_staged_classification(self.library)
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

    def stage(self, actor: Actor, command: IntakeRequest,*,initial_filtered: bool=False,
              reject_saved: bool=False, allow_eviction: bool=True) -> StageReceipt:
        return run_inline(self.stage_steps(actor,command,initial_filtered=initial_filtered,
                                           reject_saved=reject_saved,allow_eviction=allow_eviction))

    def stage_steps(self, actor: Actor, command: IntakeRequest,*,initial_filtered: bool=False,
                    reject_saved: bool=False, allow_eviction: bool=True):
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
        yield from file_work.prepare(self.library, request)
        require_collection_writable(self.db, command.collection)
        existing_source=None
        if isinstance(request, AcquisitionRequest):
            profile=validate_request(request)
            if profile not in {"audio","video"}:
                if uses_model_cache(request,profile):
                    key = yield IO(lambda: acquisition_cache_key(request,profile))
                    require_collection_writable(self.db,command.collection)
                else:
                    key = acquisition_cache_key(request,profile)
                require_cache(self.db,command.collection,key)
            from docsrc.acquisition.identity_hint import acquisition_identity
            hint = acquisition_identity(request)
            if hint is not None:
                require_identity(self.db,command.collection,hint)
                existing_source = self.library._document(command.collection,hint)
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
        if reject_saved and (existing_source is not None or baseline and any(baseline)):
            raise AlreadySavedForStaging()
        existing = self.db.execute("SELECT * FROM stage_candidates WHERE collection=? AND fingerprint=?",
                                   (command.collection, key)).fetchone()
        if existing:
            candidate_id = existing["id"]
            with self.db:
                self.db.execute("INSERT INTO stage_requests VALUES (?,?,?,?,?,?)",
                                (*args, binding, command.admission.value, candidate_id))
            return self._receipt(existing, command.request_id)
        candidate_id = uuid4().hex
        payload_id,victims = self._write_payload(command.collection, candidate_id, plan, blobs,
                                                 new_candidate=True,initial_filtered=initial_filtered,
                                                 allow_eviction=allow_eviction)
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
            from .linked_articles import index_staged
            index_staged(self.db,command.collection,candidate_id,request)
            remember(self.db, command.collection, actor.id, command.request_id, now, plan_keys(plan))
            self._evict(command.collection,victims)
        if victims:
            self._cleanup()
        return self._receipt(self._row(command.collection, candidate_id), command.request_id)

    def retain_failed(self, actor: Actor, collection: str, request_id: str,
                      request: AcquisitionRequest, *, retry_request_id: str | None = None) -> StageReceipt | None:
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
        retry_id=retry_request_id or "retry-"+fingerprint({"actor":actor.id,"collection":collection,"request":request_id})
        receipt=self.stage(actor,IntakeRequest(retry_id,collection,AdmissionPolicy.STAGE,request))
        with self.db:
            self.db.execute("""UPDATE stage_candidates SET retrieval='failed',revision=revision+1,updated_at=?
                WHERE id=? AND collection=? AND state='inbox' AND retrieval='unacquired'""",
                (_now(),receipt.candidate_id,collection))
        return self._receipt(self._row(collection,receipt.candidate_id),retry_id)

    def _summary(self, row, *, preview: bool = False, include_delivery: bool = True) -> dict:
        result = {"candidate_id": row["id"], "state": self._public_state(row), "retrieval": row["retrieval"],
                  "revision": row["revision"], "created_at": row["created_at"], "updated_at": row["updated_at"]}
        from .admission_classifier import candidate_assessments, candidate_preference_sources
        assessments=candidate_assessments(self.db,row["collection"],row["id"])
        if assessments:
            result["classifications"]=assessments
        sources=candidate_preference_sources(self.db,row["collection"],row["id"])
        if sources:
            result["preference_sources"]=sources
        from .source_directory import delivery_source_profile
        profile=delivery_source_profile(self.db,row["collection"],candidate_id=row["id"])
        if profile:
            result["research_priority"]=profile["research_priority"]
        if row["state"] in ("inbox","filtered"):
            if self.db.execute("SELECT 1 FROM delivery_waiting_staged WHERE candidate_id=?", (row["id"],)).fetchone():
                result["waiting_capacity_blocked"]=True
            approved=self.db.execute("""SELECT 1 FROM delivery_ext_reviews
                WHERE collection=? AND candidate_id=? AND disposition='delivery' AND completed_at IS NOT NULL
                UNION ALL SELECT 1 FROM delivery_ext_intakes WHERE collection=? AND candidate_id=?
                LIMIT 1""",(row["collection"],row["id"],row["collection"],row["id"])).fetchone()
            if approved:
                result["forwarding_approved"]=True
        if include_delivery and (result.get("forwarding_approved") or result["state"] in ("forwarded","promoted")):
            from .delivery import candidate_delivery_counts
            result["delivery"]=candidate_delivery_counts(self.db,row["collection"],row["id"])
            if result.get("forwarding_approved"):
                result["archival_review_requested"]=True
            elif self.db.execute("""SELECT 1 FROM delivery_ext_intakes
                WHERE collection=? AND candidate_id=? AND keep_review=1""",(row["collection"],row["id"])).fetchone():
                result["archival_review_requested"]=True
                result["archival_review_resolved"]=True
        if row["state"] in ("discarded", "discarding", "promoted", "promoted_cleanup"):
            if row["state"] in ("discarded","discarding") and evicted(self.db,row["collection"],row["id"]):
                result["reason_code"]="capacity_evicted"
            if row["state"] == "promoted":
                result["outputs"] = [dict(r) for r in self.db.execute("""SELECT r.version_id,v.document_id
                    FROM acquisition_requests a JOIN requests r ON (r.actor,r.collection,r.id)=(a.actor,a.collection,a.id)
                    JOIN versions v ON v.id=r.version_id JOIN documents s ON s.id=v.document_id
                    WHERE a.actor=? AND a.collection=? AND a.parent_id=? AND s.visibility='active'
                    ORDER BY a.ordinal""", (row["promotion_actor"], row["collection"], row["promotion_id"]))]
            return result
        result["submissions"] = [dict(r) for r in self.db.execute("""SELECT actor,admission FROM stage_requests
            WHERE candidate_id=? AND actor NOT LIKE 'stage-classifier-%' GROUP BY actor,admission ORDER BY actor,admission LIMIT 100""", (row["id"],))]
        if row["prepared_payload"]:
            directory, plan = self._payload(row, "prepared_payload")
            outputs = []
            # Bounded aggregate preview, not one unbounded body per packet.
            remaining = 8192
            result["output_count"] = len(plan["packets"])
            for item in plan["packets"] if preview else plan["packets"][:5]:
                output = {k: item[k] for k in ("identity", "metadata", "coverage", "provenance")}
                if item["provenance"]["producer"]=="native-tweet-fetch":
                    output["has_media"]=any(a["role"]=="media" for a in item["assets"])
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
                    prepared=(directory,plan["packets"][0]) if len(plan["packets"])==1 else None
                    timeline=_timeline_preview(original,input_plan["request"],detail=preview,prepared=prepared)
                    if timeline is not None:
                        result["tweet_preview"]=timeline
            if preview:
                reply=_prepared_reply_preview(directory,plan,result.get("tweet_preview"))
                if reply is not None and "tweet_preview" not in result:
                    # This is an already prepared native tweet.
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
        if preview and row["state"] in ("inbox","filtered") and row["retrieval"]!="acquiring":
            result["images"]=[{"id":key,"output":image.output,"ready":image.entry is not None}
                              for key,image in self._images(row).items()]
        return result

    @staticmethod
    def _request_kind(request: dict) -> str:
        from docsrc.acquisition.dispatch import FILE_PROFILES,url_profile
        profile=request.get("profile","auto")
        if profile=="auto":
            profile=url_profile(request["locator"]) if request.get("locator") else FILE_PROFILES.get(
                Path(request["file"]["name"]).suffix.lower(),"other")
        return {"tweet-screenshot":"tweet","tweet-author":"tweet","subtitles":"transcript","youtube":"transcript",
            "audio":"transcript","video":"transcript","podcast":"transcript","reddit":"website"}.get(profile,profile)

    @staticmethod
    def _packet_kind(packet: dict) -> str:
        return classify_metadata(packet["identity"]["namespace"],packet["coverage"],packet["provenance"]["producer"])

    @staticmethod
    def _handle(value: str|None) -> str|None:
        match=re.fullmatch(r"https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})(?:/status/\d+)?/?",value or "",re.I)
        return "@"+match.group(1) if match else None

    def _retained_plans(self,row):
        # The registry stores immutable plan metadata; do not read any
        # private payload bytes just to provide suggestions or type filters.
        for payload in self.db.execute("""SELECT plan FROM stage_payloads
                WHERE id IN (?,?) AND collection=? AND candidate_id=? AND status='owned'""",
                (row["input_payload"],row["prepared_payload"],row["collection"],row["id"])):
            yield json.loads(payload["plan"])

    def _candidate_types(self,row) -> set[str]:
        plans=list(self._retained_plans(row))
        packets=[p for plan in plans if plan["kind"]=="packets" for p in plan["packets"]]
        requests=[plan["request"] for plan in plans if plan["kind"]=="request"]
        kinds={self._packet_kind(p) for p in packets} if packets else {self._request_kind(r) for r in requests}
        names=[(r.get("file") or {}).get("name","") for r in requests]
        names.extend(a["name"] for p in packets for a in p["assets"] if a["role"]=="original")
        # The exact saved lineage remains available after private plans are released.
        if row["promotion_id"]:
            for v in self.db.execute("""SELECT DISTINCT v.kind,f.name FROM acquisition_requests a
                JOIN requests r ON (r.collection,r.actor,r.id)=(a.collection,a.actor,a.id)
                JOIN versions v ON v.id=r.version_id LEFT JOIN artifacts f ON f.version_id=v.id AND f.role='original'
                WHERE a.collection=? AND a.actor=? AND a.parent_id=?""",
                (row["collection"],row["promotion_actor"],row["promotion_id"])):
                if not plans:kinds.add(v["kind"])
                if v["name"]:names.append(v["name"])
        if not kinds and self.db.execute("""SELECT 1 FROM stage_requests r
            JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=(r.collection,r.actor,r.id)
            WHERE r.collection=? AND r.candidate_id=? AND lower(d.author_key) LIKE 'https://x.com/%'
            UNION SELECT 1 FROM stage_rejected_examples e WHERE e.collection=? AND e.candidate_id=? AND e.kind='twitter'""",
            (row["collection"],row["id"],row["collection"],row["id"])).fetchone():
            kinds.add("tweet")
        return kinds|{"file:"+ext for ext in FILE_TYPES if any(name.lower().endswith(ext) for name in names)}

    def _matches_kind(self,row,kind: str) -> bool:
        return not kind or kind in self._candidate_types(row)

    def suggestions(self,actor: Actor,collection: str="reference",*,state: str="all",
                    days: int|None=None,outcome: str="all",profile_names: dict[str,str]|None=None) -> dict:
        self._review_permission(actor,collection)
        from docsrc.export.corpus import sx_key
        from .author_aliases import search_aliases

        authors={};labels={};variants={};handles=set();tags=set()
        def add(value,label=None):
            if isinstance(value,str) and value.strip():
                value=self._handle(value) or value.strip()
                key=sx_key(value)
                choice=authors.setdefault(value.casefold(),value)
                if value.startswith("@"):
                    handles.add(key)
                if isinstance(label,str) and label.strip() and label.casefold()!=choice.casefold():
                    label=label.strip()[:256]
                    labels.setdefault(choice,label)
                    variants.setdefault(key,set()).add(label)
                    suffix=" (@"+key+")"
                    if key in handles and label.casefold().endswith(suffix):
                        variants[key].add(label[:-len(suffix)])
        for r in self.db.execute("""SELECT DISTINCT d.author_key FROM admission_decisions d
            WHERE d.collection=? AND d.author_key IS NOT NULL AND (EXISTS (
                SELECT 1 FROM stage_requests r WHERE (r.collection,r.actor,r.id)=(d.collection,d.actor,d.request_id))
                OR EXISTS (SELECT 1 FROM admission_audit a WHERE (a.collection,a.actor,a.request_id)=(d.collection,d.actor,d.request_id)
                AND a.acted_at IS NOT NULL))""",(collection,)):
            add(r[0])
        # Prefer verified display names, but bound file reads to one focal
        # retained record per distinct handle. Autocomplete values stay exact
        # handles, as duplicate names can belong to different accounts.
        inspected=set()
        for r in self.db.execute("""SELECT p.id AS payload_id,p.plan,c.state FROM stage_candidates c JOIN stage_payloads p
            ON p.id IN (c.input_payload,c.prepared_payload) AND p.collection=c.collection
            AND p.candidate_id=c.id AND p.status='owned' WHERE c.collection=? ORDER BY c.updated_at DESC""",(collection,)):
            plan=json.loads(r["plan"])
            include_tags=state=="all" or r["state"]==state
            if plan["kind"]=="request":
                request=plan["request"];handle=self._handle(request.get("locator"))
                if include_tags:tags.update(request.get("tags",[]))
                add(handle)
                if handle and handle.casefold() not in inspected:
                    inspected.add(handle.casefold())
                    try:
                        directory=self.root/r["payload_id"]
                        checked_dir(directory)
                        preview=_timeline_preview(directory,request,detail=False)
                        if preview and "@"+preview["handle"].casefold()==handle.casefold():add(handle,preview["author"])
                    except (CoreError,OSError,ValueError,TypeError):
                        pass
            else:
                for packet in plan["packets"]:
                    meta=packet["metadata"]
                    if include_tags:tags.update(meta.get("tags",[]))
                    handle=self._handle(meta.get("source_url"))
                    if handle:add(handle,", ".join(meta["authors"]))
                    else:
                        for author in meta["authors"]:add(author)
        for r in self.db.execute("SELECT evidence FROM admission_audit WHERE collection=? AND acted_at IS NOT NULL",(collection,)):
            evidence=json.loads(r[0])
            handle=(evidence.get("tweet_preview") or {}).get("handle")
            handle="@"+handle if handle else self._handle(evidence.get("source_url"))
            if handle:add(handle,(evidence.get("tweet_preview") or {}).get("author") or ", ".join(evidence.get("authors",[])))
            else:
                for author in evidence.get("authors",[]):add(author)
        available=set()
        if state=="audit":
            from .admission_classifier import audit
            available.update(audit(self.library,actor,collection,days=days,outcome=outcome,availability_only=True)["available_types"])
        else:
            sql,args=self._matching_rows(collection,state,"","")
            for row in self.db.execute(sql,args):
                available.update(self._candidate_types(row))
        choices={sx_key(value):value for value in sorted(authors.values(),key=lambda name:name.startswith("@"))}
        aliases=search_aliases(self.library,actor,collection,choices,variants,handles,profile_names)
        from .search_query import sources
        options=sources(self.db,actor,collection)
        return {**({"sources":options} if options else {}),"authors":sorted(authors.values(),key=str.casefold),"author_labels":labels,"author_aliases":aliases,
                "tags":sorted(tags,key=str.casefold),
                "kinds":list(KINDS),"file_types":list(FILE_TYPES),
                "available_kinds":sorted(available.intersection(KINDS)),
                "available_file_types":sorted(ext for ext in FILE_TYPES if "file:"+ext in available)}

    def _matching_rows(self, collection: str, state: str, query: str, author: str,
                       *, tag: str = "", selectable: bool = False, sort: str = "newest", source_filter=None):
        """Filter private retained metadata before pagination, without reading payload bytes."""
        if state not in {"inbox","filtered","promoting","promoted","discarded","forwarded","all"}:
            raise ValueError("invalid staging view")
        if len(query)>200 or len(author)>200 or len(tag)>512:
            raise ValueError("invalid staging search")
        clauses=["c.collection=?", """(?='all' OR CASE WHEN c.state IN ('discarding','discarded') AND EXISTS (
            SELECT 1 FROM delivery_ext_reviews r WHERE r.collection=c.collection AND r.candidate_id=c.id
            AND r.disposition='delivery' AND r.completed_at IS NOT NULL AND json_extract(r.result,'$.resolved')=1
            UNION ALL SELECT 1 FROM delivery_ext_intakes i WHERE i.collection=c.collection AND i.candidate_id=c.id
        ) THEN 'forwarded' ELSE c.state END=?)"""]
        args=[collection,state,state]
        if source_filter is not None:
            clause,params=source_filter.candidate()
            clauses.append(clause);args.extend(params)
        if selectable:
            clauses.append("c.state IN ('inbox','filtered') AND c.retrieval!='acquiring'")
        if tag:
            clauses.append("""EXISTS (
                SELECT 1 FROM stage_payloads p,json_each(p.plan,'$.request.tags') t
                WHERE p.id=c.input_payload AND t.value=?
                UNION ALL
                SELECT 1 FROM stage_payloads p,json_each(p.plan,'$.packets') j,json_each(j.value,'$.metadata.tags') t
                WHERE p.id=c.prepared_payload AND t.value=?)""")
            args.extend((tag,tag))
        # Retained plan metadata is private, collection-scoped and already
        # registered. Terminal rows with released payloads can only match
        # retained author attribution; never reconstruct deleted content.
        for term,author_only in ((query.strip(),False),(author.strip(),True)):
            if not term:
                continue
            handle=term.lower().removeprefix("@")
            if handle.startswith(("https://x.com/","https://twitter.com/")):
                handle=handle.split("/",3)[-1].rstrip("/")
            exact_handle=author_only and (term.startswith("@") or term.startswith("https://"))
            author_match=("lower(d.author_key)=? OR lower(d.author_key)=?" if exact_handle
                          else "instr(lower(d.author_key),?)>0 OR lower(d.author_key)=?")
            matches=["""EXISTS (SELECT 1 FROM stage_requests r JOIN admission_decisions d
                ON (d.collection,d.actor,d.request_id)=(r.collection,r.actor,r.id)
                WHERE r.collection=c.collection AND r.candidate_id=c.id AND ("""+author_match+"))"]
            args.extend((handle,"https://x.com/"+handle))
            locator="lower(coalesce(json_extract(p.plan,'$.request.locator'),''))"
            if author_only:
                # Exact native handle component, never the quoted/replied-to author.
                matches.append("""EXISTS (SELECT 1 FROM stage_payloads p WHERE p.id=c.input_payload
                    AND (instr("""+locator+""",?)=1 OR instr("""+locator+""",?)=1))""")
                args.extend(("https://x.com/"+handle+"/status/","https://twitter.com/"+handle+"/status/"))
                packet_clause="""EXISTS (SELECT 1 FROM json_each(j.value,'$.metadata.authors') a
                    WHERE instr(lower(a.value),?)>0)"""
                if exact_handle:
                    packet_clause="""EXISTS (SELECT 1 FROM json_each(j.value,'$.metadata.authors') a
                        WHERE lower(ltrim(a.value,'@'))=?)"""
                packet_clause="("+packet_clause+""" OR instr(lower(coalesce(json_extract(j.value,'$.metadata.source_url'),'')),?)=1
                    OR instr(lower(coalesce(json_extract(j.value,'$.metadata.source_url'),'')),?)=1)"""
                args.extend((handle,"https://x.com/"+handle+"/status/","https://twitter.com/"+handle+"/status/"))
            else:
                matches.append("""EXISTS (SELECT 1 FROM stage_payloads p WHERE p.id=c.input_payload
                    AND instr(lower(coalesce(json_extract(p.plan,'$.request.locator'),'')||' '||
                       coalesce(json_extract(p.plan,'$.request.tags'),'')||' '||
                       coalesce(json_extract(p.plan,'$.request.file.name'),'')),?)>0)""")
                args.append(term.lower())
                packet_clause="""instr(lower(coalesce(json_extract(j.value,'$.metadata.title'),'')||' '||
                    coalesce(json_extract(j.value,'$.metadata.source_url'),'')||' '||
                    coalesce(json_extract(j.value,'$.metadata.authors'),'')||' '||
                    coalesce(json_extract(j.value,'$.metadata.tags'),'')),?)>0"""
                args.append(term.lower())
            matches.append("""EXISTS (SELECT 1 FROM stage_payloads p,json_each(p.plan,'$.packets') j
                WHERE p.id=c.prepared_payload AND ("""+packet_clause+"))")
            clauses.append("("+" OR ".join(matches)+")")
        from .admission_classifier import assessment_order,CANDIDATE_ASSESSMENT_ORDER
        source="stage_candidates c"
        if sort in ("newest","oldest"):
            from .catalog import publication_order
            # Sort registered metadata before pagination. Unacquired X requests
            # have a timestamp in the status ID, even before packet preparation.
            self.db.create_function("docsrc_status_date",1,_status_date,deterministic=True)
            published = """coalesce(
                (SELECT json_extract(p.plan,'$.packets[0].metadata.published_at')
                 FROM stage_payloads p WHERE p.id=c.prepared_payload),
                (SELECT docsrc_status_date(json_extract(p.plan,'$.request.locator'))
                 FROM stage_payloads p WHERE p.id=c.input_payload AND json_extract(p.plan,'$.request.profile')='tweet'))"""
            fallback = "c.created_at,c.id" if sort=="oldest" else "c.created_at DESC,c.id"
            order=publication_order(self.db,published,sort,fallback)
        elif sort in ("captured-newest","captured-oldest"):
            order=assessment_order(sort.removeprefix("captured-"),"assessment","c.created_at DESC,c.id")
        else:
            order=assessment_order(sort,"assessment","c.updated_at DESC,c.id")
            # Rank the retained decision metadata once, rather than scan all
            # linked assessments per candidate or read staged payloads to sort.
            scope=""
            sort_args=[collection]
            if state in ("inbox","filtered") or selectable:
                # The ordinary review views need not rank terminal history.
                scope=""" AND EXISTS (SELECT 1 FROM stage_candidates sc
                    WHERE (sc.collection,sc.id)=(r.collection,r.candidate_id) AND """
                if state in ("inbox","filtered"):
                    scope+="sc.state=?)"
                    sort_args.append(state)
                else:
                    scope+="sc.state IN ('inbox','filtered'))"
            source+=""" LEFT JOIN (
                SELECT r.candidate_id,CASE WHEN d.proposed IS NOT NULL THEN 1 END AS proposed,d.effective,
                    row_number() OVER (PARTITION BY r.candidate_id ORDER BY """+CANDIDATE_ASSESSMENT_ORDER+""") AS rank
                FROM stage_requests r JOIN admission_decisions d
                  ON (d.collection,d.actor,d.request_id)=(r.collection,r.actor,r.id)
                WHERE r.collection=? AND d.outcome IS NOT NULL"""+scope+"""
            ) assessment ON assessment.candidate_id=c.id AND assessment.rank=1"""
            args[0:0]=sort_args
        return "SELECT c.* FROM "+source+" WHERE "+" AND ".join(clauses)+" ORDER BY "+order,args

    def _search_rows(self, actor: Actor, collection: str,state: str,query: str,author: str,kind: str="",*,tag: str="",selection: bool=False,sort: str="newest",source_filter=None):
        """Search retained focal tweet text/display names in addition to metadata.

        No index or additional copy of private content. An explicit search
        may inspect bounded verified timeline records in the requested view;
        exact handle searches use the registered author/locator directly.
        """
        from .search_query import parse, source_id
        from .source_filter import load_source_filter
        fields = parse(query,stage=True)
        sort = fields.pop("sort",[sort])[0]
        if author.strip():
            fields["from"].append(author.strip())
        if kind:
            fields["type"].append(kind)
        if tag:
            fields["tag"].append(tag)
        sql,args=self._matching_rows(collection,state,"","",selectable=selection,sort=sort,source_filter=source_filter)
        # Evaluate metadata once per clause, then inspect at most one focal
        # tweet per candidate when registered fields cannot decide the match.
        groups = []
        for field, values in fields.items():
            key = field.lstrip("-")
            matches = []
            for value in values:
                ids = set()
                if key=="type":
                    if value not in FILTER_KINDS:
                        raise ValueError("invalid staging kind")
                else:
                    scope = load_source_filter(self.db,actor,collection,source_id(self.db,collection,value)) if key=="source" else None
                    stmt,params=self._matching_rows(collection,state,value if key=="text" else "",
                        value if key=="from" else "",tag=value if key=="tag" else "",
                        selectable=selection,source_filter=scope)
                    # Membership checks do not need publication order.
                    stmt = stmt.rsplit(" ORDER BY ",1)[0].replace("SELECT c.*","SELECT c.id",1)
                    ids = {r[0] for r in self.db.execute(stmt,params)}
                matches.append((value,ids))
            groups.append((key,field.startswith("-"),matches))

        for row in self.db.execute(sql,args):
            preview = None
            def hit(key,value,ids):
                nonlocal preview
                if key=="type":
                    return self._matches_kind(row,value)
                if row["id"] in ids:
                    return True
                if key not in {"text","from"} or not row["input_payload"]:
                    return False
                if key=="from" and value.startswith(("@","https://x.com/","https://twitter.com/")):
                    return False
                if preview is None:
                    directory,plan=self._payload(row,"input_payload")
                    preview = {}
                    if plan["kind"]=="request" and plan["request"].get("profile")=="tweet":
                        preview=_timeline_preview(directory,plan["request"],detail=False) or {}
                if not preview:
                    return False
                text = preview["author"]+" "+preview["handle"]
                if key=="text":
                    text += " "+preview["text"]
                return value.casefold() in text.casefold()

            for key,negative,choices in groups:
                combine = all if key in {"text","tag"} and not negative else any
                if combine(hit(key,value,ids) for value,ids in choices)==negative:
                    break
            else:
                yield row

    def classification_snapshot(self, actor: Actor, collection: str, *, reclassify: bool,
            exclude: set[str], query: str = "", author: str = "", kind: str = "", tag: str = "",
            sort: str = "newest", monitored_source: str = "") -> tuple[tuple[str,int],...]:
        """Bind matching Inbox revisions without building the Staging card payloads."""
        self._review_permission(actor,collection)
        if kind and kind not in FILTER_KINDS:
            raise ValueError("invalid staging kind")
        from .admission_classifier import classification_candidates
        from .source_filter import load_source_filter
        eligible=classification_candidates(self.db,collection)
        source_filter=load_source_filter(self.db,actor,collection,monitored_source) if monitored_source else None
        return tuple((row["id"],row["revision"]) for row in self._search_rows(actor,collection,"inbox",query,author,kind,
                     tag=tag,selection=True,sort=sort,source_filter=source_filter)
                     if eligible.get(row["id"]) is reclassify and row["id"] not in exclude)

    def list(self, actor: Actor, collection: str = "reference", *, state: str = "inbox",
             limit: int = 50, offset: int = 0, query: str = "", author: str = "",
             kind: str = "", tag: str = "", selection: bool = False, sort: str = "newest", monitored_source: str = "") -> dict:
        self._review_permission(actor, collection)
        if not 1 <= limit <= 100 or offset < 0 or kind and kind not in FILTER_KINDS:
            raise ValueError("invalid staging page")
        from .source_filter import load_source_filter
        source_filter=load_source_filter(self.db,actor,collection,monitored_source) if monitored_source else None
        sql,args=self._matching_rows(collection,state,"",author,tag=tag,selectable=selection,sort=sort,source_filter=source_filter)
        filtered=bool(query.strip() or author.strip() or kind or tag or source_filter)
        from .admission_classifier import classification_candidates
        retry_states=classification_candidates(self.db,collection) if state=="inbox" else {}
        if selection:
            # One read snapshot across all matching pages. Return only fields
            # needed for eligibility and fenced batch actions, not excerpts.
            items=[]
            for row in self._search_rows(actor,collection,state,query,author,kind,tag=tag,selection=True,sort=sort,source_filter=source_filter):
                item=self._summary(row,include_delivery=False)
                item["classified"]=any(a["proposed"] is not None for a in item.pop("classifications",[]))
                assessed=retry_states.get(row["id"])
                item["unclassified"]=assessed is False
                item["reclassifiable"]=assessed is True
                if item.get("tweet_preview"):
                    item["tweet_preview"]={"has_media":item["tweet_preview"].get("has_media",False)}
                for output in item.get("outputs",[]):
                    output.pop("metadata",None)
                items.append({k:item[k] for k in ("candidate_id","revision","state","retrieval",
                    "classified","unclassified","reclassifiable","forwarding_approved","tweet_preview","output_count","outputs","input") if k in item})
            return {"items":items,"total":len(items),"unclassified_total":sum(item["unclassified"] for item in items),
                    "reclassifiable_total":sum(item["reclassifiable"] for item in items)}
        if filtered:
            rows=[];total=0;unclassified_total=0;reclassifiable_total=0
            for row in self._search_rows(actor,collection,state,query,author,kind,tag=tag,sort=sort,source_filter=source_filter):
                if offset<=total<offset+limit:rows.append(row)
                total+=1
                assessed=retry_states.get(row["id"])
                unclassified_total+=assessed is False
                reclassifiable_total+=assessed is True
        else:
            reclassifiable_total=sum(retry_states.values())
            unclassified_total=len(retry_states)-reclassifiable_total
            rows=self.db.execute(sql+" LIMIT ? OFFSET ?",(*args,limit,offset)).fetchall()
            count_sql,count_args=(sql,args) if sort=="newest" else self._matching_rows(collection,state,query,author)
            total=self.db.execute("SELECT count(*) FROM ("+count_sql.rsplit(" ORDER BY ",1)[0]+")",count_args).fetchone()[0]
        items=[self._summary(row) for row in rows]
        if state=="inbox":
            for item in items:
                item["reclassifiable"]=retry_states.get(item["candidate_id"]) is True
        return {"items":items,"total":total,
                "unclassified_total":unclassified_total,"reclassifiable_total":reclassifiable_total,
                "next_offset": offset+limit if offset+limit<total else None, "capacity":self._usage(collection)}

    def author_examples(self, actor: Actor, collection: str, *, kind: str, author: str) -> list[dict]:
        return self.example_page(actor,collection,kind=kind,author=author)["items"]

    def example_page(self, actor: Actor, collection: str, *, kind: str, author: str,
                     state: str="all", offset: int=0, query: str="") -> dict:
        if kind=="twitter":
            from docsrc.acquisition.tweet_timeline import canonical_author
            author=canonical_author(author)
        elif kind=="rss":
            author=author.strip().casefold()
        else:
            raise ValueError("unsupported classifier example source")
        self._example_permission(actor,collection,kind,author)
        if state not in {"all","inbox","filtered","saved","rejected"} or not 0<=offset<=1000000 or len(query)>200:
            raise ValueError("invalid classifier example page")
        if state=="saved":
            return self._saved_examples(actor,collection,kind,author,offset,query.strip())
        if query:
            raise ValueError("search is available for saved examples")
        if state=="rejected":
            return self._rejected_examples(collection,kind,author,offset)
        return self._private_examples(collection,kind,author,state,offset)

    def _example_permission(self,actor,collection,kind,author_key):
        self._review_permission(actor,collection)
        if not actor.can_manage_identity:
            raise CoreError("classifier examples require owner access")
        if not kind or not author_key or len(author_key)>256:
            raise ValueError("an exact connector author is required")

    def rubric_examples(self, actor: Actor, collection: str, *, kind: str, author_key: str) -> list[dict]:
        self._example_permission(actor,collection,kind,author_key)
        return self._private_examples(collection,kind,author_key,"all",0)["items"]

    def _classification_input(self,row):
        return run_inline(self._classification_input_steps(row))

    def _classification_input_steps(self,row):
        """Resolve owned manifests on the writer and read bounded X evidence on the file lane."""
        from docsrc.acquisition.identity_hint import acquisition_identity
        directory,plan=self._payload(row,"input_payload")
        request=plan.get("request")
        if plan["kind"]=="packets" and len(plan["packets"])==1:
            packet=plan["packets"][0]
            if packet["identity"]["namespace"]=="tweet_status":
                request={"profile":"tweet","locator":packet["metadata"].get("source_url"),"evidence":[]}
        if (request and request.get("locator") and request.get("profile") in {"tweet","auto"}
                and self._request_kind(request)=="tweet"):
            prepared=None
            if row["prepared_payload"] and row["retrieval"]=="ready":
                folder,output=self._payload(row,"prepared_payload")
                if len(output["packets"])==1:prepared=(folder,output["packets"][0])
            return (yield file_work.FileIO(lambda:_tweet_classification_input(directory,request,prepared)))
        if plan["kind"]=="request":
            request=plan["request"]
            def eligible(a):
                return (a["role"],a["name"])==("provider_record","item.xml") and 0<a["size"]<=65536
            evidence=[a for a in request["evidence"]+request["observation_assets"] if eligible(a)]
            if not request["locator"] or not evidence or sum(a["size"] for a in evidence)>65536:
                return None
            value=decode_request(directory,{**request,"file":None,
                "evidence":[a for a in request["evidence"] if eligible(a)],
                "observation_assets":[a for a in request["observation_assets"] if eligible(a)]})
            metadata={"source_url":value.locator}
            identity=acquisition_identity(value)
            format="text"
        else:
            if len(plan["packets"])!=1:return None
            packet=plan["packets"][0]
            if packet["markdown"]["size"]>65536:return None
            value=decode_packet(directory,{**packet,"assets":[],"observation_assets":[]})
            metadata=packet["metadata"];identity=value.identity;format="markdown"
        return value,metadata,identity,format

    def _example_record(self,row):
        """Verify only bounded text-bearing evidence; share extraction with discard."""
        from .admission_classifier import _source_text
        loaded=self._classification_input(row)
        if loaded is None:return None
        value,metadata,identity,format=loaded
        try:
            source=_source_text(value,metadata,65536,for_example=True)
        except (ValueError,TypeError,UnicodeError,SyntaxError):
            return None
        if source is None or identity is None:return None
        excerpt=source["text"][:2048]
        return {"candidate_id":row["id"],"state":row["state"],"excerpt":excerpt,
                "format":format,"truncated":len(source["text"])>2048,
                "published_at":source.get("published_at"),"identity_digest":identity_digest(identity)}

    def _example_authors(self,row):
        # Scope rejected excerpts by the connector's exact author identity.
        # No fuzzy metadata-name matching or inference on discard.
        return self.db.execute("""SELECT DISTINCT CASE json_extract(i.definition,'$.kind') WHEN 'substack' THEN 'rss'
                ELSE json_extract(i.definition,'$.kind') END AS kind,d.author_key
            FROM stage_requests r JOIN admission_decisions d ON
                (d.collection,d.actor,d.request_id)=(r.collection,r.actor,r.id)
            JOIN connector_instances i ON i.collection=r.collection AND d.actor='connector-'||i.generation
            WHERE r.collection=? AND r.candidate_id=? AND d.author_key IS NOT NULL
                AND json_extract(i.definition,'$.kind') IN ('twitter','rss','substack')""",(row["collection"],row["id"])).fetchall()

    def _rejection_excerpt(self,row):
        authors=self._example_authors(row)
        try:
            if len(authors)==1:
                kind,author=authors[0]["kind"],authors[0]["author_key"]
            elif not authors:
                # Manual timeline submissions or retired connector
                # generations still have a verified focal account.
                directory,plan=self._payload(row,"input_payload")
                preview=_timeline_preview(directory,plan["request"],detail=False) if plan["kind"]=="request" else None
                if preview is None:return None
                kind,author="twitter","https://x.com/"+preview["handle"]
            else:return None
            item=self._example_record(row)
        except (CoreError,OSError,ValueError,TypeError,KeyError):
            # A damaged/unreadable excerpt must not prevent discard.
            return None
        if item is None:return None
        return {**item,"kind":kind,"author_key":author}

    def _store_rejection(self,collection,item):
        if item is None:return
        # Bounded, owner-only text; no retained acquired files, media or
        # delivery events. The candidate's normal discard remains terminal.
        self.db.execute("""INSERT OR REPLACE INTO stage_rejected_examples
            VALUES (?,?,?,?,?,?,?,?,?,?)""",(collection,item["candidate_id"],item["kind"],item["author_key"],
            item["identity_digest"],item["excerpt"],item["format"],int(item["truncated"]),_now(),item["published_at"]))
        self.db.execute("""DELETE FROM stage_rejected_examples WHERE collection=? AND candidate_id IN (
            SELECT candidate_id FROM stage_rejected_examples WHERE collection=?
            ORDER BY rejected_at DESC,candidate_id LIMIT -1 OFFSET 1000)""",(collection,collection))

    def _private_examples(self,collection,kind,author_key,state,offset):
        """Only retained, verified private staging."""
        from .admission_classifier import candidate_assessments
        rows=self.db.execute("""SELECT DISTINCT c.* FROM stage_candidates c
            JOIN stage_requests r ON (r.collection,r.candidate_id)=(c.collection,c.id)
            JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=(r.collection,r.actor,r.id)
            JOIN connector_instances i ON i.collection=c.collection AND d.actor='connector-'||i.generation
            WHERE c.collection=? AND (CASE json_extract(i.definition,'$.kind') WHEN 'substack' THEN 'rss'
                ELSE json_extract(i.definition,'$.kind') END)=? AND d.author_key=?
            AND c.state IN ('inbox','filtered') AND (?='all' OR c.state=?) AND c.retrieval IN ('unacquired','ready','failed')
            ORDER BY c.updated_at DESC,c.id LIMIT 25 OFFSET ?""",(collection,kind,author_key,state,state,offset)).fetchall()
        result=[]
        for row in rows[:24]:
            item=self._example_record(row)
            if item is None:continue
            item.pop("identity_digest")
            item["classification"]=next((a["effective"]["relevance"]["label"] for a in
                candidate_assessments(self.db,collection,row["id"]) if a["author_key"]==author_key),None)
            result.append(item)
        return {"items":result,"next_offset":offset+24 if len(rows)>24 else None}

    def _rejected_examples(self,collection,kind,author_key,offset):
        """Union recent manual discards and still retained automatic rejections."""
        from .transient import retention
        ttl=retention(self.db,collection)["recovery_seconds"]
        cutoff=(datetime.now(timezone.utc)-timedelta(seconds=ttl)).isoformat() if ttl is not None else ""
        rows=self.db.execute("""SELECT candidate_id,1 AS discarded,rejected_at AS rejected FROM stage_rejected_examples
             WHERE collection=? AND kind=? AND author_key=? AND rejected_at>?
             UNION ALL SELECT DISTINCT c.id,0,c.updated_at FROM stage_candidates c
             JOIN stage_requests r ON (r.collection,r.candidate_id)=(c.collection,c.id)
             JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=(r.collection,r.actor,r.id)
             JOIN connector_instances i ON i.collection=c.collection AND d.actor='connector-'||i.generation
             WHERE c.collection=? AND (CASE json_extract(i.definition,'$.kind') WHEN 'substack' THEN 'rss'
                ELSE json_extract(i.definition,'$.kind') END)=? AND d.author_key=?
             AND c.state='filtered' AND c.retrieval IN ('unacquired','ready','failed') AND d.outcome='filter'
             AND c.updated_at>? ORDER BY rejected DESC,candidate_id LIMIT 25 OFFSET ?""",
             (collection,kind,author_key,cutoff,collection,kind,author_key,cutoff,offset)).fetchall()
        result=[]
        for row in rows[:24]:
            candidate=row["candidate_id"]
            if row["discarded"]:
                item=dict(self.db.execute("""SELECT candidate_id,excerpt,format,truncated,published_at,rejected_at
                    FROM stage_rejected_examples WHERE collection=? AND candidate_id=?""",(collection,candidate)).fetchone())
                item["truncated"]=bool(item["truncated"])
            else:
                item=self._example_record(self._row(collection,candidate))
                if item is None:continue
                item.pop("identity_digest")
                item["rejected_at"]=row["rejected"]
            result.append({**item,"state":"rejected","classification":None})
        return {"items":result,"next_offset":offset+24 if len(rows)>24 else None}

    def _saved_examples(self,actor,collection,kind,author_key,offset,query):
        from docsrc.export.corpus import sx_key,strip_markdown_frontmatter,clean_tweet_body
        if kind=="twitter":
            # Native author identity, not a display-name match.
            identity="c.kind='tweet' AND EXISTS (SELECT 1 FROM tweet_match_index t WHERE t.document_id=s.id AND t.author_key=?)"
            args=[author_key.rsplit("/",1)[-1]]
        else:
            # RSS authors may point at linked articles whose own metadata has
            # different authors. Match exact recorded connector intake lineage.
            identity="""(EXISTS (SELECT 1 FROM requests r
                JOIN versions original ON original.id=r.version_id
                LEFT JOIN acquisition_requests a ON (a.collection,a.actor,a.id)=(r.collection,r.actor,r.id)
                JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=(r.collection,r.actor,coalesce(a.parent_id,r.id))
                JOIN connector_instances i ON i.collection=d.collection AND d.actor='connector-'||i.generation
                WHERE r.collection=s.collection AND original.document_id=s.id AND d.author_key=? AND json_extract(i.definition,'$.kind') IN ('rss','substack'))
                OR EXISTS (SELECT 1 FROM requests r
                JOIN versions original ON original.id=r.version_id
                JOIN acquisition_requests a ON (a.collection,a.actor,a.id)=(r.collection,r.actor,r.id)
                JOIN stage_candidates st ON (st.collection,st.promotion_actor,st.promotion_id)=(a.collection,a.actor,a.parent_id)
                JOIN stage_requests sr ON (sr.collection,sr.candidate_id)=(st.collection,st.id)
                JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=(sr.collection,sr.actor,sr.id)
                JOIN connector_instances i ON i.collection=d.collection AND d.actor='connector-'||i.generation
                WHERE r.collection=s.collection AND original.document_id=s.id AND d.author_key=? AND json_extract(i.definition,'$.kind') IN ('rss','substack'))
                OR (c.kind='feed' AND EXISTS (SELECT 1 FROM library_authors u WHERE u.document_id=s.id AND u.author_key=?)))"""
            args=[author_key,author_key,sx_key(author_key)]
        rows=self.db.execute("""SELECT s.id AS document_id,v.id AS version_id,v.metadata,c.kind
            FROM documents s JOIN versions v ON v.id=s.current_version_id
            JOIN library_catalog c ON c.document_id=s.id AND c.version_id=v.id
            JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
            JOIN library_keywords f ON f.rowid=c.rowid
            WHERE s.collection=? AND s.visibility='active' AND a.size<=1048576 AND """+identity+"""
            AND (?='' OR instr(f.body,?)>0 OR instr(f.title,?)>0)
            ORDER BY v.accepted_at DESC,s.id LIMIT 25 OFFSET ?""",
            (collection,*args,query.casefold(),query.casefold(),query.casefold(),offset)).fetchall()
        result=[]
        for row in rows[:24]:
            markdown=self.library.read_markdown(actor,row["document_id"],collection,version_id=row["version_id"])
            body=strip_markdown_frontmatter(markdown.decode("utf-8"))
            if row["kind"]=="tweet":body=clean_tweet_body(body)
            body=body.strip()
            if not body:continue
            metadata=json.loads(row["metadata"])
            result.append({"document_id":row["document_id"],"state":"saved","title":metadata["title"],
                           "published_at":metadata.get("published_at"),"excerpt":body[:2048],
                           "truncated":len(body)>2048,"classification":None,"format":"markdown"})
        return {"items":result,"next_offset":offset+24 if len(rows)>24 else None}

    def show(self, actor: Actor, candidate_id: str, collection: str = "reference") -> dict:
        self._review_permission(actor, collection)
        return self._summary(self._row(collection,candidate_id), preview=True)

    def _connector_tweet_transport(self, row, locator: str):
        """Only use paid reads for a still-configured source of this candidate."""
        from docsrc.acquisition import twex
        from docsrc.acquisition.tweet import live_http
        from docsrc.acquisition.tweet_identity import twitter_key_from_url
        from docsrc.connectors.twitter import TwitterSettings
        settings=self.db.execute("""SELECT json_extract(i.definition,'$.settings')
            FROM connector_instances i JOIN stage_requests r
            ON r.collection=i.collection AND r.actor='connector-'||i.generation
            WHERE r.collection=? AND r.candidate_id=? AND json_extract(i.definition,'$.kind')='twitter'
            LIMIT 1""",(row["collection"],row["id"])).fetchone()
        if settings:
            config=TwitterSettings.model_validate_json(settings[0])
            handle=twitter_key_from_url(locator)
            account=next((a for a in config.accounts if handle and twitter_key_from_url(a.author_url)==handle),None)
            if account and config.uses_twex(account):
                return twex.tweet_transport(self.library.installation.state,live_http,
                                            prefer_fx=config.hybrid(account))
        return None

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
            transport=self._connector_tweet_transport(row,preview["url"])
            get=(lambda url,size,host:transport(url,limit=size,retries=1)) if transport else None
            reference,parent,_=yield IO(lambda:resolve_reply_context(focal,reference=reference,get=get))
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

    def _current_image(self, collection: str, candidate_id: str, revision: int, image_id: str):
        row=self._row(collection,candidate_id)
        if (row["revision"]!=revision or row["state"] not in ("inbox","filtered")
                or row["retrieval"]=="acquiring"):
            raise Conflict("candidate changed or is not available for review")
        image=self._images(row).get(image_id)
        if image is None:
            raise CoreError("unknown staged image")
        return row,image

    def read_image(self, actor: Actor, candidate_id: str, revision: int, image_id: str,
                   collection: str = "reference") -> tuple[str, bytes]:
        self._review_permission(actor,collection)
        _,image=self._current_image(collection,candidate_id,revision,image_id)
        data=image.read()
        return browser_image_type(data),data

    def load_image_steps(self, actor: Actor, candidate_id: str, revision: int, image_id: str,
                         collection: str = "reference"):
        self._review_permission(actor,collection)
        require_collection_writable(self.db,collection)
        row,image=self._current_image(collection,candidate_id,revision,image_id)
        if image.entry is not None:
            return {"ready":True}
        if image.url is None:
            raise CoreError("staged image is unavailable")
        _,plan=self._payload(row,"input_payload")
        limit=plan["request"]["tweet_image_max_bytes"] if plan["kind"]=="request" else AcquisitionRequest(
            image.url,profile="tweet").tweet_image_max_bytes
        storage_limit=artifact_limit()
        if storage_limit is not None:
            limit=min(limit,storage_limit)
        requested_url,media_type,data=yield IO(lambda:fetch_staged_tweet_image(image.url,limit))
        yield from file_work.prepare(self.library, data)
        require_collection_writable(self.db,collection)
        _,current=self._current_image(collection,candidate_id,revision,image_id)
        if current.entry is None:
            digest=sha256(data)
            entry={"sha256":digest,"size":len(data),"media_type":media_type}
            payload_id,_=self._write_payload(collection,candidate_id,
                {"kind":"preview_image","url":image.url,"requested_url":requested_url,"image":entry},
                {digest:data},allow_eviction=False)
            with self.db:
                self.db.execute("UPDATE stage_payloads SET status='owned' WHERE id=?",(payload_id,))
        return {"ready":True}

    def _release(self, row, state: str) -> None:
        self.db.execute("DELETE FROM delivery_waiting_staged WHERE candidate_id=?", (row["id"],))
        if state=="discarding":
            self.db.execute("""UPDATE capture_requests SET note=NULL,rationale=NULL,confidence='unassessed' WHERE EXISTS
                (SELECT 1 FROM stage_requests r WHERE (r.actor,r.collection,r.id)=(capture_requests.actor,capture_requests.collection,capture_requests.core_id)
                 AND r.candidate_id=?)""",(row["id"],))
        self.db.execute("""UPDATE stage_candidates SET state=?, retrieval='none',
            input_payload=NULL,prepared_payload=NULL,baseline=NULL,updated_at=? WHERE id=?""",
            (state,_now(),row["id"]))
        self.db.execute("UPDATE stage_payloads SET status='cleanup' WHERE candidate_id=? AND status='owned'", (row["id"],))

    def _promote(self, actor: Actor, row, command: ReviewCommand, *, timeline_media: str|None=None, record_feedback: bool=True) -> StageReceipt:
        actor.require(row["collection"],save=True)
        if row["promotion_actor"] != actor.id:
            raise CoreError("promotion must be resumed by its authorized reviewer")
        packets = self._packets(row)
        if timeline_media=="none":
            from docsrc.acquisition.tweet import without_tweet_media
            packets=tuple(without_tweet_media(p) for p in packets)
        internal = IntakeRequest(row["promotion_id"],row["collection"],AdmissionPolicy.AUTO_SAVE,packets[0])
        reservation = self.db.execute("""SELECT binding FROM acquisition_requests
            WHERE actor=? AND collection=? AND id=?""",(actor.id,row["collection"],row["promotion_id"])).fetchone()
        if reservation is None:
            raise IntegrityError("missing promotion reservation")
        if group_row(self.library,actor,internal) is None:
            yield from create_group_steps(self.library,actor,internal,reservation["binding"],packets=packets)
        else:
            yield from finish_group_steps(self.library,actor,internal)
        with self.db:
            if record_feedback:
                from .admission_classifier import record_manual_feedback
                versions=[v[0] for v in self.db.execute("""SELECT r.version_id FROM acquisition_requests a
                    JOIN requests r ON (r.collection,r.actor,r.id)=(a.collection,a.actor,a.id)
                    WHERE (a.collection,a.actor,a.parent_id)=(?,?,?) AND r.version_id IS NOT NULL""",
                    (row["collection"],row["promotion_actor"],row["promotion_id"]))]
                record_manual_feedback(self.library,actor,row,"save",versions=versions)
            self._release(row,"promoted_cleanup")
        self._cleanup()
        return self._receipt(self._row(row["collection"],row["id"]),command.request_id)

    def save_timeline(self,actor: Actor,request_id: str,candidate_id: str,expected_revision: int,
                      collection: str="reference", *, media: str|None=None) -> StageReceipt:
        return run_inline(self.save_timeline_steps(actor,request_id,candidate_id,expected_revision,collection,media=media))

    def save_timeline_steps(self,actor: Actor,request_id: str,candidate_id: str,expected_revision: int,
                            collection: str="reference", *, media: str|None=None):
        """Explicit one-click approval of a retained timeline candidate.

        Use the existing durable acquire and promote commands. Each has its
        own stable binding; never skip the accepted-source baseline fence.
        An interrupted acquisition/promotion is not automatically repeated.
        """
        self._review_permission(actor,collection)
        actor.require(collection,save=True)
        require_collection_writable(self.db,collection)
        if media not in (None,"none","all"):
            raise ValueError("invalid timeline save media option")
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
            return (yield from self.review_steps(actor,promotion,collection,timeline_media=media))
        if acquired:
            # Revalidate the acquisition binding; a failed or uncertain
            # attempt is rejected by review rather than silently retried.
            yield from self.review_steps(actor,acquisition,collection,timeline_media=media,approved_thread=True)
            return (yield from self.review_steps(actor,promotion,collection,timeline_media=media))
        row=self._row(collection,candidate_id)
        if row["state"]!="inbox" or row["revision"]!=expected_revision:
            raise Conflict("candidate changed; inspect before saving")
        directory,plan=self._payload(row,"input_payload")
        timeline=plan["kind"]=="request" and _timeline_preview(directory,plan["request"],detail=False) is not None
        if not timeline:
            if row["retrieval"]!="ready":
                raise CoreError("direct tweet save requires verified retained evidence")
            _,prepared=self._payload(row,"prepared_payload")
            if len(prepared["packets"])!=1 or prepared["packets"][0]["provenance"]["producer"]!="native-tweet-fetch":
                raise CoreError("direct tweet save requires a native tweet")
        if plan["kind"]=="request" and plan["request"].get("vision_model"):
            raise CoreError("hosted vision requires separate authorized review")
        self.library.require_promotion_fence(collection)
        reacquire=self.needs_reply_thread(row) or media=="all" and self.needs_tweet_media(row)
        if row["retrieval"]=="ready" and not reacquire:
            return (yield from self.review_steps(actor,promotion,collection,timeline_media=media))
        if not reacquire and row["retrieval"] not in {"unacquired","failed","uncertain"}:
            raise Conflict("candidate acquisition is pending")
        yield from self.review_steps(actor,acquisition,collection,timeline_media=media,approved_thread=True)
        return (yield from self.review_steps(actor,ReviewCommand(promotion_id,candidate_id,expected_revision+1,"promote"),collection,timeline_media=media))

    def review(self, actor: Actor, command: ReviewCommand,
               collection: str = "reference") -> StageReceipt:
        return run_inline(self.review_steps(actor,command,collection))

    def review_steps(self, actor: Actor, command: ReviewCommand, collection: str = "reference", *,
                     timeline_media: str|None=None, record_feedback: bool=True, tweet_transport=None,
                     approved_thread: bool=False, before_commit=None, connector_generation: str | None=None):
        self._review_permission(actor, collection)
        require_collection_writable(self.db,collection)
        self.recover()
        if command.action in {"acquire","acquire_article","refresh","promote"}:
            yield from file_work.prepare_review(self, collection, command.candidate_id,
                destination="archive" if command.action=="promote" else None)
            require_collection_writable(self.db, collection)
            if before_commit is not None:
                before_commit()
        args = (actor.id,collection,command.request_id)
        require_request(self.db,*args)
        binding = fingerprint(asdict(command) if timeline_media is None else {**asdict(command),"timeline_media":timeline_media})
        row = self._row(collection,command.candidate_id)
        if row["id"] in self.library.active_review_acquisitions:
            raise ActionConflict("Content acquisition is still running for this item. Wait for it to finish, then refresh the item in Staging.")
        prior = self.db.execute("SELECT * FROM review_requests WHERE actor=? AND collection=? AND id=?",args).fetchone()
        if prior:
            if prior["binding"] != binding:
                raise ActionConflict("This request was already used for a different review action or item revision. Refresh the item in Staging and choose the action again.")
            if prior["status"] == "done":
                return self._receipt(row,command.request_id)
            if prior["status"] == "pending" and prior["action"] == "promote" and row["state"] == "promoting":
                return (yield from self._promote(actor,row,command,timeline_media=timeline_media,record_feedback=record_feedback))
            raise CoreError("review attempt did not complete; inspect the candidate and use a new request ID")
        if self._other_request(args,review=True):
            raise ActionConflict("This request was already used for another intake. Refresh the item in Staging and choose the action again.")
        expected_revision=command.expected_revision
        if command.action=="promote":
            acquisition=ReviewCommand("promote-thread-"+fingerprint(command.request_id),
                                      command.candidate_id,expected_revision,"acquire")
            earlier=self.db.execute("SELECT 1 FROM review_requests WHERE actor=? AND collection=? AND id=?",
                                    (actor.id,collection,acquisition.request_id)).fetchone()
            if earlier or (row["revision"]==expected_revision and self.needs_reply_thread(row)):
                actor.require(collection,save=True)
                acquired=yield from self.review_steps(actor,acquisition,collection,timeline_media=timeline_media,
                                                      tweet_transport=tweet_transport,approved_thread=True)
                expected_revision+=1
                yield from file_work.prepare_review(self, collection, command.candidate_id, destination="archive")
                row=self._row(collection,command.candidate_id)
                if acquired.revision!=expected_revision or row["state"]!="inbox" or row["retrieval"]!="ready":
                    raise Conflict("candidate changed during thread acquisition")
        if row["revision"] != expected_revision:
            raise ActionConflict("This item changed after the review action was requested. Refresh the item in Staging and review it before trying again.")
        retry_article=command.action in {"acquire","acquire_article"} and self.needs_article(row)
        if command.action=="acquire_article" and not retry_article:
            raise Conflict("candidate does not have a prepared X Article teaser")
        action = "acquire" if command.action=="acquire_article" else command.action
        state = row["state"]
        if state not in {"inbox","filtered"}:
            raise ActionConflict("This item is no longer open for review. Refresh Staging to see its latest status.")
        if action == "filter" and state != "inbox" or action == "restore" and state != "filtered":
            raise ActionConflict("This item is no longer in the queue where the action was requested. Refresh Staging to see its latest status.")
        if action in {"acquire","refresh","promote"} and state != "inbox":
            raise Conflict("restore a filtered candidate before acquisition or promotion")
        if action in {"refresh","promote"} and row["retrieval"] != "ready":
            raise Conflict("acquire and review the frozen representation before promotion")
        if action == "acquire":
            if approved_thread:
                actor.require(collection,save=True)
                self.library.require_promotion_fence(collection)
            expand_reply=approved_thread and self.needs_reply_thread(row)
            reacquire_media=timeline_media=="all" and row["retrieval"]=="ready" and not (expand_reply or retry_article)
            reacquire=retry_article or expand_reply or reacquire_media
            if not reacquire and row["retrieval"] not in {"unacquired","failed","uncertain"}:
                raise Conflict("candidate already has a frozen representation")
            frozen=self._packets(row) if reacquire else None
            if reacquire and self._baseline(collection,frozen)!=json.loads(row["baseline"]):
                raise Conflict("accepted source changed since review; refresh and review again")
            directory,plan = self._payload(row,"input_payload")
            request = (decode_request(directory,plan["request"]) if plan["kind"]=="request" else
                       AcquisitionRequest(frozen[0].metadata.source_url,profile="tweet"))
            if not approved_thread and request.tweet_thread and plan["kind"]=="request":
                preview=_timeline_preview(directory,plan["request"],detail=False)
                if preview and preview["is_reply"]:
                    request=replace(request,tweet_thread=False,tweet_media="none",tweet_caption_language=None)
            if timeline_media is not None:
                request=replace(request,tweet_media=timeline_media,
                                large_media_override=request.large_media_override and timeline_media!="none")
            profile = validate_request(request)
            if profile=="tweet" and tweet_transport is None:
                tweet_transport=self._connector_tweet_transport(row,request.locator)
            media_cache=self._tweet_media_cache(row) if profile=="tweet" else {}
            if request.vision_model and not (actor.can_use_hosted_vision and command.allow_hosted_vision):
                raise CoreError("hosted vision requires explicit authorized reviewer approval")
            model_bound = uses_model_cache(request,profile)
            if not model_bound:
                cache_key = acquisition_cache_key(request,profile)
                require_cache(self.db,collection,cache_key)
        if action in {"refresh","promote"}:
            packets = self._packets(row)
            if action=="promote" and timeline_media=="none":
                from docsrc.acquisition.tweet import without_tweet_media
                for packet in packets:without_tweet_media(packet)
            baseline = self._baseline(collection,packets)
            if action == "promote":
                actor.require(collection,save=True)
                self.library.require_promotion_fence(collection)
                if baseline != json.loads(row["baseline"]):
                    raise Conflict("accepted source changed since review; refresh and review again")

        forwarded=action=="discard" and self.db.execute("""SELECT 1 FROM delivery_ext_intakes
            WHERE collection=? AND candidate_id=?""",(collection,row["id"])).fetchone()
        rejected=self._rejection_excerpt(row) if action=="discard" and actor.id!="system-recovery-expiry" and not forwarded else None
        with self.db:
            self.db.execute("INSERT INTO review_requests VALUES (?,?,?,?,?,?,'pending')",
                            (*args,binding,row["id"],action))
            self.db.execute("UPDATE stage_candidates SET revision=revision+1,updated_at=? WHERE id=?",
                            (_now(),row["id"]))
            if action == "filter" or action == "restore":
                self.db.execute("UPDATE stage_candidates SET state=? WHERE id=?",
                                ("filtered" if action=="filter" else "inbox",row["id"]))
            elif action == "discard":
                self._store_rejection(collection,rejected)
                if record_feedback:
                    from .admission_classifier import record_manual_feedback
                    record_manual_feedback(self.library,actor,row,"dont_archive" if forwarded else "discard")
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
            return (yield from self._promote(actor,self._row(collection,row["id"]),command,timeline_media=timeline_media,record_feedback=record_feedback))
        elif action == "acquire":
            self.library.active_review_acquisitions.add(row["id"])
            try:
                try:
                    # Claim the candidate before leaving the writer, including
                    # during model preparation, so another worker can take the next row.
                    if model_bound:
                        cache_key = yield IO(lambda: acquisition_cache_key(request,profile),connector_generation=connector_generation)
                        require_collection_writable(self.db,collection)
                        require_request(self.db,*args)
                        require_cache(self.db,collection,cache_key)
                        current=self._row(collection,row["id"])
                        if (current["revision"]!=row["revision"]+1 or current["state"]!="inbox" or
                                current["retrieval"]!="acquiring"):
                            raise Conflict("candidate changed during model preparation")
                    if reacquire_media:
                        from docsrc.acquisition.tweet import complete_tweet_media
                        result=yield IO(lambda:tuple(complete_tweet_media(p,image_max_bytes=request.tweet_image_max_bytes,
                            video_max_bytes=request.tweet_video_max_bytes,
                            **({"large_media_override":True} if request.large_media_override else {}),
                            **({"media_cache":media_cache} if media_cache else {})) for p in frozen),
                            connector_generation=connector_generation)
                    else:
                        result = yield IO(lambda: produce(request, installation_state=self.library.installation.state,
                            **({"tweet_media_cache":media_cache} if media_cache else {}),
                            **({"tweet_transport":tweet_transport} if profile=="tweet" and tweet_transport is not None else {})),
                            connector_generation=connector_generation)
                    yield from file_work.prepare(self.library, result)
                    if model_bound:
                        final_key = yield IO(lambda: acquisition_cache_key(request,profile),connector_generation=connector_generation)
                finally:
                    self.library.active_review_acquisitions.discard(row["id"])
                if before_commit is not None:
                    before_commit()
                require_collection_writable(self.db,collection)
                require_request(self.db,*args)
                current=self._row(collection,row["id"])
                if (current["revision"]!=row["revision"]+1 or current["state"]!="inbox" or
                        current["retrieval"]!="acquiring"):
                    raise Conflict("candidate changed during acquisition")
                require_cache(self.db,collection,cache_key)
                packets = result if isinstance(result,tuple) else (result,)
                if profile in {"audio","video"} and final_key!=cache_key:
                    raise CoreError("configured acquisition model changed")
                if profile == "youtube" and request.youtube_audio_fallback:
                    if cache_key is not None and final_key != cache_key:
                        raise CoreError("configured acquisition model changed")
                    require_cache(self.db, collection, final_key)
                plan,blobs = encode_packets(packets)
                baseline = self._baseline(collection,packets)
                if reacquire and baseline!=json.loads(row["baseline"]):
                    raise Conflict("accepted source changed during acquisition")
                payload_id,victims = self._write_payload(collection,row["id"],{"kind":"packets","packets":plan},blobs)
            except Exception as exc:
                with self.db:
                    self.db.execute("""UPDATE stage_candidates SET retrieval=?,updated_at=? WHERE id=?
                        AND revision=? AND state='inbox' AND retrieval='acquiring'""",
                        ("ready" if retry_article else "failed",_now(),row["id"],row["revision"]+1))
                    self.db.execute("UPDATE review_requests SET status='failed' WHERE actor=? AND collection=? AND id=?",args)
                # Preserve the operator-facing reason without exposing provider errors.
                from docsrc.acquisition.x_article import ArticleBodyUnavailable
                if isinstance(exc,(ArticleBodyUnavailable,StagingCapacityExceeded)):
                    raise
                raise StagedAcquisitionFailed() from exc
            with self.db:
                self.db.execute("UPDATE stage_payloads SET status='owned' WHERE id=? AND status='writing'",(payload_id,))
                if row["prepared_payload"] and row["prepared_payload"]!=row["input_payload"]:
                    self.db.execute("UPDATE stage_payloads SET status='cleanup' WHERE id=?",(row["prepared_payload"],))
                self.db.execute("""UPDATE stage_candidates SET prepared_payload=?,baseline=?,retrieval='ready',updated_at=?
                    WHERE id=?""",(payload_id,_json(baseline),_now(),row["id"]))
                self.db.execute("UPDATE review_requests SET status='done' WHERE actor=? AND collection=? AND id=?",args)
                self._evict(collection,victims)
            if victims or row["prepared_payload"]:
                self._cleanup()
        return self._receipt(self._row(collection,row["id"]),command.request_id)

    def bulk(self, actor: Actor, commands: tuple[ReviewCommand,...],
             collection: str = "reference") -> list[dict[str, Any]]:
        return run_inline(self.bulk_steps(actor,commands,collection))

    def bulk_steps(self, actor: Actor, commands: tuple[ReviewCommand,...], collection: str = "reference"):
        self._review_permission(actor, collection)
        if not 1 <= len(commands) <= 100 or len({c.candidate_id for c in commands})!=len(commands) or len({c.request_id for c in commands})!=len(commands):
            raise ValueError("bulk review requires 1–100 distinct candidate and request IDs")
        results = []
        for command in commands:
            try:
                results.append(asdict((yield from self.review_steps(actor,command,collection))))
            except (CoreError,ValueError,OSError,sqlite3.Error) as exc:
                results.append({"candidate_id":command.candidate_id,"request_id":command.request_id,
                                "status":"uncertain" if isinstance(exc,(IntegrityError,OSError,sqlite3.Error)) else "failed","error":str(exc)})
            finally:
                file_work.release()
        return results
