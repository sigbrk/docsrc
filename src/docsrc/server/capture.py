"""Thin CaptureRequest/v2 adapter. Receipts derive from the shared registry.

Only exact supplied bytes and authorized retrieval enter the core. The
capture row binds wire bytes and keeps human notes outside portable Markdown.
"""
from __future__ import annotations

import base64
from collections import deque
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import json
from itertools import chain
import re
import shutil
from subprocess import TimeoutExpired
from threading import Lock
from typing import Annotated, Literal
from uuid import UUID, uuid5, NAMESPACE_URL

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator

from docsrc.acquisition.dispatch import produce, resolve_profile, validate_request
from docsrc.acquisition.progress import CaptureReport, with_progress
from docsrc.core import capture_diagnostics, file_work
from docsrc.acquisition.images import validate_image
from docsrc.core.capture_history import lookup_keys
from docsrc.acquisition.network import clean_url, failure_detail
from docsrc.acquisition.tweet_captions import TweetVideoUnavailable
from docsrc.acquisition.transcripts import TranscriptionFailure
from docsrc.acquisition.supplied import TWEET_FALLBACK_PRODUCER, TWEET_FALLBACK_ROLE, snapshot_packet
from docsrc.acquisition.tweet_identity import live_status_id
from docsrc.acquisition.tweet_fetch import TweetUnavailable
from docsrc.acquisition.firefox_tweet import SuppliedTweet
from docsrc.acquisition.tweet import tweet
from docsrc.acquisition.x_article import (ArticleBodyUnavailable, EXTRACTOR as X_ARTICLE_EXTRACTOR, MAX_BROWSER_IMAGES,
    article_id as x_article_id, render as render_x_article)
from docsrc.acquisition.media_native import YouTubeAcquisitionError, video_id
from docsrc.core.commands import ActionConflict, Actor, Conflict, CoreError, IntegrityError, IntakeBlocked, IntakeRequest, ReviewCommand
from docsrc.core.bookmarks import BOOKMARK_ON_SAVE
from docsrc.core.collections import select_collection, require_collection_writable, local_installation_actor
from docsrc.core.delivery import WaitingCapacity, MAX_USER_CONTEXT, normalize_context, version_delivery_state
from docsrc.core.intake import acquire_steps
from docsrc.core.io_steps import IO, run_inline
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, sha256
from docsrc.core.filesystem import verify
from docsrc.core.manual_media import configured as manual_media
from docsrc.core.prepared import decode_packet,decode_request
from docsrc.core.retention import identity_digest
from docsrc.core.staging import AlreadySavedForStaging, Staging, StagedAcquisitionFailed, StagingCapacityExceeded, evicted
from .auth import AuthorizationError

MAX_REQUEST=2*1024**2
MAX_IMAGE=8*1024**2
MAX_IMAGE_REQUEST=12*1024**2
ID=Annotated[str,StringConstraints(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$")]
Confidence=Literal["unassessed","low","medium","high"]


class Strict(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)


class Assessment(Strict):
    confidence: Confidence="unassessed"
    rationale: str | None=Field(default=None,max_length=2000)


def valid_capture_tag(value: str) -> bool:
    return len(value.encode())<=512 and bool(re.fullmatch(r"[^\s,#/\x00-\x1f\x7f]+(?:/[^\s,#/\x00-\x1f\x7f]+)*",value))


def capture_tag_suggestions(lib: Library, actor: Actor, collection: str, *, vocabulary_only: bool) -> dict:
    from docsrc.core.catalog import Catalog
    actor.require(collection)
    if not (actor.can_save or actor.can_stage):
        raise AuthorizationError("tag suggestions require capture permission")
    tags=[]
    size=0
    for tag in Catalog(lib).tag_suggestions(actor,collection,vocabulary_only=vocabulary_only):
        if not valid_capture_tag(tag):
            continue
        # Response fits the extension's bounded API reader, including JSON encoding.
        size+=len(json.dumps(tag,ensure_ascii=True))+2
        if size>240000 or len(tags)>=4000:
            return {"collection":collection,"tags":tags,"truncated":True}
        tags.append(tag)
    return {"collection":collection,"tags":tags,"truncated":False}


class Context(Strict):
    user_note: str | None=Field(default=None,max_length=2000)
    user_context: str | None=Field(default=None,max_length=MAX_USER_CONTEXT)
    tags: list[str]=Field(default_factory=list,max_length=20)

    @field_validator("tags")
    @classmethod
    def valid_tags(cls, tags: list[str]) -> list[str]:
        if any(not valid_capture_tag(tag) for tag in tags):
            raise ValueError("invalid capture tag path")
        return tags


class Snapshot(Strict):
    scope: Literal["selection","article_extract","visible_post","visible_thread_excerpt"]
    format: Literal["text","markdown"]
    content: str=Field(min_length=1,max_length=1048576)
    extractor: ID
    extractor_version: str=Field(min_length=1,max_length=100)
    truncated: bool=False
    warnings: list[ID]=Field(default_factory=list,max_length=20)


class Item(Strict):
    item_id: ID
    kind: Literal["web_capture"] | None=None
    locator: str | None=Field(default=None,max_length=2048)
    text: str | None=Field(default=None,min_length=1,max_length=16384)
    snapshot: Snapshot | None=None
    x_article_images: dict[Annotated[str,StringConstraints(max_length=512)],
                           Annotated[str,StringConstraints(max_length=MAX_REQUEST)]]=Field(default_factory=dict,max_length=MAX_BROWSER_IMAGES)
    capture_intent: Literal["auto","link_only","url_only","bookmark","page","selection","content_only"] | None=None
    acquisition_policy: Literal["none","server_if_allowed"] | None=None
    profile_hint: Literal["article","tweet","youtube","pdf","generic"] | None=None
    supplied_tweet: SuppliedTweet | None=None
    download_attachments: bool=False
    reprocess: bool=False
    tweet_snapshot_fallback: bool=False
    tweet_caption_language: str | None=Field(default=None,max_length=32)
    youtube_audio_fallback: bool=False
    large_media_override: bool=False
    metadata: dict[str,str]=Field(default_factory=dict,max_length=20)
    handling_intent: Literal["retain","stage","forward","save_and_forward"]="retain"
    bookmark_on_save: bool=False
    user_assessment: Assessment | None=None
    observed_at: str | None=Field(default=None,max_length=80)


class Capture(Strict):
    schema_version: Literal[2]
    capture_id: str=Field(max_length=36)
    source_channel: ID
    requested_destination: ID | None = None
    sensitivity: Literal["public","unknown","restricted"]
    submitted_at: str | None=Field(default=None,max_length=80)
    context: Context | None=None
    items: list[Item]=Field(min_length=1,max_length=1)


class ImageCapture(Strict):
    capture_id: str=Field(max_length=36)
    requested_destination: ID | None = None
    submitted_at: str | None=Field(default=None,max_length=80)
    sensitivity: Literal["public","unknown","restricted"]
    filename: str=Field(max_length=180)
    media_type: Literal["image/png","image/jpeg"]
    content_base64: str=Field(max_length=11*1024**2)
    handling_intent: Literal["retain","stage"]="stage"
    profile: Literal["image","tweet-screenshot","clipping"]="image"
    vision_model: str | None=Field(default=None,max_length=557)


class CaptureConflict(Conflict):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code=code


class CaptureContractRejected(ValueError):
    """The submitted envelope did not match the capture schema."""


# Revision 2 distinguishes Forward's delivered user_context from private user_note.
CAPTURE_CONTRACT_REVISION = 2


def capture_contract() -> dict[str, str | int]:
    from docsrc.version import version_text

    return {"server_version": version_text(), "capture_contract_revision": CAPTURE_CONTRACT_REVISION}


class CaptureLookup(Strict):
    locator: str=Field(min_length=1,max_length=2048)


def capture_lookup(library: Library, actor: Actor, collection: str, locator: str, *,
                   trusted_capture: bool = False) -> dict:
    """Read collection history without fetching or admitting the queried URL."""
    _validate_destination(actor,collection)
    urls,identities=lookup_keys(locator)
    digests=json.dumps([identity_digest(i) for i in identities])
    row=library.db.execute("""WITH keys AS MATERIALIZED (
            SELECT json_extract(value,'$[0]') AS namespace,json_extract(value,'$[1]') AS external_id
            FROM json_each(:identities)
        ), saved AS MATERIALIZED (
            SELECT d.id FROM keys k JOIN documents d USING (namespace,external_id)
            WHERE d.collection=:collection AND d.visibility='active' AND d.current_version_id IS NOT NULL
            UNION SELECT d.id FROM keys k JOIN document_aliases a USING (namespace,external_id)
            JOIN documents d ON (d.collection,d.id)=(a.collection,a.document_id)
            WHERE a.collection=:collection AND d.visibility='active' AND d.current_version_id IS NOT NULL
            UNION SELECT d.id FROM versions v CROSS JOIN documents d ON d.id=v.document_id
            WHERE d.collection=:collection AND d.visibility='active' AND d.current_version_id IS NOT NULL
              AND json_valid(v.metadata) AND json_extract(v.metadata,'$.source_url') IN (SELECT value FROM json_each(:urls))
        ), matching AS (
            SELECT e.id FROM saved s CROSS JOIN delivery_events e ON e.document_id=s.id
            WHERE e.collection=:collection AND e.kind='accepted'
            UNION SELECT event_id FROM delivery_ext_transients
            WHERE collection=:collection AND identity_digest IN (SELECT value FROM json_each(:digests))
            UNION SELECT event_id FROM delivery_ext_assessments
            WHERE collection=:collection AND json_valid(assessment)
              AND json_extract(assessment,'$.document.source_url') IN (SELECT value FROM json_each(:urls))
        )
        SELECT EXISTS (SELECT 1 FROM saved) AS saved,
            (SELECT max(CASE WHEN d.state='acked' THEN 3 WHEN d.state IN ('pending','leased') THEN 2
                WHEN w.event_id IS NOT NULL THEN 1 ELSE 0 END)
              FROM matching m CROSS JOIN delivery_events e ON e.id=m.id AND e.collection=:collection
              LEFT JOIN consumer_deliveries d ON (d.collection,d.event_id)=(e.collection,e.id)
              LEFT JOIN delivery_waiting w ON w.event_id=e.id
              WHERE NOT EXISTS (SELECT 1 FROM delivery_events r WHERE (r.collection,r.version_id)=(e.collection,e.version_id)
                  AND r.kind IN ('withdraw','delete'))) AS delivery""",
        {"collection":collection,"urls":json.dumps(sorted(urls)),
         "identities":json.dumps([(i.namespace,i.external_id) for i in identities]),
         "digests":digests}).fetchone()
    result = {"collection":collection,"saved":bool(row["saved"]),
              "forwarding":("none","waiting","queued","forwarded")[row["delivery"] or 0],
              "seen":bool(row["saved"] or row["delivery"] is not None)}
    for identity in identities:
        if row["saved"] and identity.namespace == "tweet_status":
            result["tweet_saved"] = bool(library.db.execute("""SELECT 1 FROM documents
                WHERE collection=? AND namespace='tweet_status' AND external_id=?
                AND visibility='active' AND current_version_id IS NOT NULL""",(collection,identity.external_id)).fetchone())
    if not (actor.can_review or trusted_capture):
        if not result["seen"]:
            result["seen"] = library.db.execute("""SELECT 1 FROM capture_seen
                WHERE collection=? AND digest IN (SELECT value FROM json_each(?)) LIMIT 1""",
                (collection, digests)).fetchone() is not None
        return result
    # The indexed receipt survives payload expiry. Never copy evidence or
    # policy into the receipt, or disclose review details to capture tokens.
    history = library.db.execute("""
        SELECT h.seen_at,c.state,c.id AS candidate_id,d.outcome,d.finished_at,d.effective,d.proposed,
               coalesce(d.rationale,json_extract(a.evidence,'$.rationale')) AS rationale
        FROM capture_seen h
        LEFT JOIN stage_requests r ON (r.collection,r.actor,r.id)=(h.collection,h.actor,h.request_id)
        LEFT JOIN stage_candidates c ON (c.collection,c.id)=(r.collection,r.candidate_id)
        LEFT JOIN admission_decisions d ON (d.collection,d.actor,d.request_id)=(h.collection,h.actor,h.request_id)
        LEFT JOIN admission_audit a ON (a.collection,a.actor,a.request_id)=(h.collection,h.actor,h.request_id)
        WHERE h.collection=? AND h.digest IN (SELECT value FROM json_each(?))
        ORDER BY h.seen_at DESC,h.rowid DESC""",(collection,digests))
    first = history.fetchone()
    if first is None:
        return result
    result["seen"] = True
    result["seen_at"] = first["seen_at"]
    if first["state"] in ("inbox","promoting"):
        result["status"] = "staged"
    elif first["state"] == "filtered":
        result["status"] = "filtered" if first["outcome"] == "filter" else "set_aside"
    elif first["state"] == "discarded" and library.db.execute(
            "SELECT 1 FROM stage_rejected_examples WHERE collection=? AND candidate_id=?",
            (collection, first["candidate_id"])).fetchone():
        result["status"] = "set_aside"
    elif first["state"] is None and first["outcome"] == "filter":
        result["status"] = "filtered"
    # A newer manual submission can lack a judgment. Date the latest retained
    # assessment separately so an older assessment is never presented as new.
    for item in chain((first,), history):
        if item["proposed"] and item["effective"]:
            result["assessment"] = {"assessed_at": item["finished_at"],
                                    "effective": json.loads(item["effective"]),
                                    "proposed": json.loads(item["proposed"]),
                                    "rationale": item["rationale"]}
            break
    return result


def _uuid(value: str) -> str:
    try:
        result=str(UUID(value))
    except (ValueError,AttributeError) as exc:
        raise ValueError("invalid capture UUID") from exc
    if result!=value.lower() or len(value)!=36:
        raise ValueError("capture ID must be a canonical UUID")
    return result


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _timestamp(value: str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    dt=datetime.fromisoformat(value.replace("Z","+00:00"))
    if dt.utcoffset() is None:
        raise ValueError("capture timestamp must include a timezone")
    return dt


def _bounded(value: str | None,limit: int) -> str | None:
    if value is not None and (len(value.encode("utf-8"))>limit or "\x00" in value):
        raise ValueError("capture field exceeds byte budget or contains NUL")
    return value


def _validate_destination(actor: Actor,collection: str) -> None:
    if collection not in actor.collections or not (actor.can_save or actor.can_stage):
        raise AuthorizationError("capture destination is not authorized")


class CaptureProgress:
    """Recent phase transitions of exact, authorized live submissions."""

    def __init__(self):
        self._lock=Lock()
        self._active: dict[tuple[str,str,str,str],dict[object,deque[str]]]={}

    @contextmanager
    def track(self, actor: Actor, collection: str, cid: str, binding: str):
        key=(actor.id,collection,cid,binding)
        attempt=object()
        with self._lock:
            phases=self._active.setdefault(key,{})
            # Bound the history returned in each status response, even for multi-item media.
            history=deque(["preparing"],maxlen=16)
            phases[attempt]=history

        def update(phase: str):
            with self._lock:
                if attempt in phases and history[-1]!=phase:
                    history.append(phase)

        try:
            yield update
        finally:
            with self._lock:
                phases.pop(attempt)
                if not phases:
                    del self._active[key]

    def snapshot(self, actor: Actor, cid: str, binding: str) -> dict:
        collection=select_collection(actor.collections,None)
        actor.require(collection)
        key=(actor.id,collection,_uuid(cid),binding)
        with self._lock:
            history=next(iter(self._active.get(key,{}).values()),None)
            return {"phase":history[-1] if history else None,"phases":list(history or ())}


def capabilities(actor: Actor, *, capture_only: bool, names: dict[str, str] | None = None) -> dict:
    profiles=["explicit_bookmark","browser_snapshot","https_plain_text","https_html","public_focal_post"]
    if shutil.which("pdftotext"):
        profiles.append("https_pdf")
    caption_tool_available=bool(shutil.which("yt-dlp"))
    if caption_tool_available:
        profiles.append("public_caption_track")
    destinations=sorted(actor.collections)
    names=names or {}
    return {"schema":"CaptureCapabilities/v2","status":"CaptureStatus/v2","protocol_versions":[2],
            **capture_contract(),
            "capture_only":capture_only,"destinations":destinations,"destination_profiles":[
                {"id":c,"display_name":names.get(c,c),"kind":"reference","profiles":profiles,"acquisition_policies":["none","server_if_allowed"],
                 "sensitivity":["public","unknown","restricted"]} for c in destinations],
            "inputs":["text","explicit_bookmark","browser_snapshot"],
            "acquisition_policies":["none","server_if_allowed"],"retrieval_profiles":profiles[2:],
            "processing_states":["queued","leased","registered","needs_review","needs_reconciliation","failed","dismissed","blocked_clinical"],
            "stage":True,"forward":actor.can_save,"save_and_forward":actor.can_save,"capture_user_context":actor.can_save,
            "capture_bookmark_on_save":True,"capture_progress":True,
            "capture_large_media":actor.can_save,
            **({"manual_media_limits":manual_media().effective()} if actor.can_save else {}),
            "supplied_tweet":True,"supplied_tweet_thread":True,"supplied_tweet_nested_quotes":True,
            "capture_lookup":True,"tweet_preview":True,"tweet_captions":True,
            "x_article_capture":True,"x_article_images":True,
            "youtube_audio_fallback":True,"tweet_snapshot_fallback":True,
            "assessment":"SourceAssessment/v1","dashboard_path":"/",
            "limits":{"selection_bytes":65536,"snapshot_bytes":1048576,"request_bytes":MAX_REQUEST,
                      "metadata_fields":20,"image_bytes":MAX_IMAGE}}


def _packet(item: Item, locator: str | None, scope: str, tags: tuple[str,...],
            observed: datetime, provenance: Artifact) -> DocumentPacket:
    snapshot=item.snapshot
    text=snapshot.content if snapshot else item.text
    if text is None or not text.strip():
        raise ValueError("capture has no supplied text")
    limit=65536 if scope=="selection" else (1048576 if snapshot else 16384)
    text=_bounded(text,limit)
    assert text is not None
    name="browser.md" if snapshot and snapshot.format=="markdown" else "browser.txt"
    author=item.metadata.get("author")
    title=(item.metadata.get("title") or "").strip()
    if item.profile_hint=="tweet" and scope=="visible_post":
        from docsrc.core.storage_layout import tweet_title
        title=tweet_title(text,author or "Unknown author")
    if not title:
        title="Browser capture" if locator else "Supplied text"
    metadata=DocumentMetadata(title,locator,(author,) if author else (),item.metadata.get("published_at"),tags)
    original=Artifact("original",name,"text/markdown" if name.endswith(".md") else "text/plain",text.encode())
    structured = bool(snapshot and snapshot.extractor=="substack_dom" and snapshot.format=="markdown"
                      and scope=="article_extract" and item.profile_hint=="article")
    return replace(snapshot_packet(metadata,scope,original,
                   Provenance("browser-supplied",observed,"unverified supplied representation"),
                   structured_article=structured),observation_assets=(provenance,))


def _prepare(capture: Capture,actor: Actor, *, received_at: str) -> tuple[IntakeRequest | None,dict]:
    collection=capture.requested_destination
    _validate_destination(actor,collection)
    capture_id=_uuid(capture.capture_id)
    item=capture.items[0]
    context=capture.context or Context()
    user_context=normalize_context(context.user_context)
    if user_context and item.handling_intent not in {"forward","save_and_forward"}:
        raise ValueError("Shared user context requires Forward or Save & forward")
    assessment=item.user_assessment or Assessment()
    _bounded(context.user_note,2000)
    _bounded(assessment.rationale,2000)
    observed=_timestamp(item.observed_at or received_at)
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}",k) or len(v.encode())>512 or "\x00" in v
           for k,v in item.metadata.items()):
        raise ValueError("invalid capture metadata")
    locator=clean_url(item.locator) if item.locator else None
    x_article=item.snapshot is not None and item.snapshot.extractor==X_ARTICLE_EXTRACTOR
    article_id=x_article_id(locator)
    if "canonical_url" in item.metadata:
        clean_url(item.metadata["canonical_url"])
    if item.profile_hint=="tweet":
        if not locator or item.metadata.get("status_id",live_status_id(locator))!=live_status_id(locator):
            raise ValueError("tweet observation identity mismatch")
    if item.profile_hint=="youtube":
        if not locator or item.metadata.get("video_id",video_id(locator))!=video_id(locator):
            raise ValueError("video observation identity mismatch")
    if x_article:
        if article_id:
            matched=item.profile_hint=="article" and item.metadata.get("article_id")==article_id
        else:
            status_id=live_status_id(locator) if locator else None
            matched=item.profile_hint=="tweet" and status_id is not None and item.metadata.get("status_id")==status_id
        if not matched or item.snapshot.scope!="article_extract" or item.snapshot.format!="markdown":
            raise ValueError("X Article capture requires a matched X locator and article snapshot")
    post = item.supplied_tweet
    if post:
        if (capture.sensitivity == "public" or post.privacy == "protected" and capture.sensitivity != "restricted"
                or not locator or item.profile_hint != "tweet" or not item.observed_at or not item.observed_at.strip()
                or item.acquisition_policy != "none" or item.capture_intent != "page"
                or item.handling_intent not in {"retain","stage"} or item.text is not None or item.snapshot
                or item.x_article_images or item.large_media_override or item.tweet_snapshot_fallback
                or item.tweet_caption_language is not None or item.youtube_audio_fallback
                or item.metadata.keys() - {"status_id"}):
            raise ValueError("supplied tweet requires restricted focal capture without retrieval")
        actor.require(collection, save=item.handling_intent=="retain")
        if item.handling_intent=="stage" and not actor.can_stage:
            raise AuthorizationError("staging not authorized")
        # A fast client clock may not authorize a future publication date.
        post.validate_focal(locator, min(observed, _timestamp(received_at)))
    elif item.download_attachments or item.reprocess and (item.profile_hint!="tweet" or capture.sensitivity!="public"
            or item.acquisition_policy!="server_if_allowed" or item.tweet_snapshot_fallback):
        raise ValueError("invalid tweet authorization")
    if item.text is not None and item.snapshot is not None:
        raise ValueError("select one supplied representation")
    has_content=item.text is not None or item.snapshot is not None
    intent=item.capture_intent or ("auto" if locator and has_content else "content_only" if has_content else "link_only")
    retrieval=item.acquisition_policy=="server_if_allowed"
    if item.acquisition_policy is None and intent=="url_only":
        retrieval=True
    if item.x_article_images and (not x_article or intent!="page" or not retrieval or capture.sensitivity!="public"):
        raise ValueError("browser images require a public X Article capture")
    if article_id and retrieval and not x_article:
        raise ValueError("capture X Articles from the full article reader in Firefox")
    if intent=="bookmark" and (retrieval or has_content):
        raise ValueError("bookmark never retrieves or accepts a snapshot")
    if intent in {"link_only","url_only","bookmark"} and (not locator or has_content):
        raise ValueError("locator-only capture cannot contain content")
    if intent=="url_only" and not retrieval:
        raise ValueError("URL-only requests retrieval")
    if intent=="content_only" and (locator or retrieval or item.text is None):
        raise ValueError("content-only requires standalone supplied text")
    if intent in {"page","selection"} and (not locator or item.snapshot is None and not post):
        raise ValueError("page or selection requires a supplied snapshot and locator")
    if not locator and not has_content:
        raise ValueError("capture requires URL or supplied text")
    if intent=="selection" and (item.snapshot.scope!="selection" or item.snapshot.format!="text" or item.snapshot.truncated or retrieval):
        raise ValueError("selection must be exact, untruncated and not replaced by retrieval")
    if item.snapshot and item.snapshot.scope=="selection" and intent!="selection":
        raise ValueError("selection requires explicit selection intent")
    if retrieval and (not locator or (has_content and capture.sensitivity!="public")):
        raise ValueError("restricted/unknown snapshots cannot authorize server retrieval")
    if item.tweet_caption_language is not None and (x_article or not retrieval or item.profile_hint!="tweet"
            or intent not in {"auto","link_only","url_only"} or capture.sensitivity!="public"):
        raise ValueError("video captions require retrieval of an individual public X post")
    if item.youtube_audio_fallback and (not retrieval or item.profile_hint!="youtube" or has_content
            or intent not in {"link_only","url_only"} or capture.sensitivity!="public"):
        raise ValueError("audio fallback requires retrieval of an individual public YouTube video")
    if item.large_media_override and (not actor.can_save or capture.sensitivity!="public" or not retrieval or x_article
            or item.profile_hint not in {"tweet","youtube"} or intent not in {"auto","link_only","url_only"}
            or item.profile_hint=="youtube" and has_content or item.metadata.get("tweet_media")=="none"):
        raise ValueError("the media size override requires retrieval of public X media or a public YouTube video")
    if item.tweet_snapshot_fallback and (intent!="auto" or not retrieval or capture.sensitivity!="public"
            or item.profile_hint!="tweet" or not locator or item.metadata.get("status_id")!=live_status_id(locator)
            or not item.metadata.get("status_id") or item.snapshot is None or item.snapshot.scope!="visible_post"
            or item.snapshot.extractor!="bounded_semantic_dom" or item.snapshot.format!="text"):
        raise ValueError("fallback requires a matched visible post and public X retrieval")
    if intent=="auto" and capture.sensitivity!="public":
        raise ValueError("unknown or restricted capture requires an explicit intent")
    if intent=="auto" and not has_content and not retrieval:
        raise ValueError("auto capture needs content or authorized retrieval")
    scope="supplied_tweet" if post else item.snapshot.scope if item.snapshot else "supplied_text" if has_content else "retrieved" if retrieval else "bookmark"
    tags=tuple(context.tags)
    evidence={"source_channel":capture.source_channel,"observed_at":observed.isoformat(),
              "scope":scope,"metadata":item.metadata,"sensitivity":capture.sensitivity}
    if post:
        evidence.update(supplied_tweet=post.model_dump(), download_attachments=item.download_attachments,
                        reprocess=item.reprocess)
    if locator:
        evidence["locator"]=locator
    if item.snapshot:
        evidence["snapshot"]={k:v for k,v in item.snapshot.model_dump().items() if k!="content"}
    artifact=Artifact("capture_observation","capture.json","application/json",json.dumps(evidence,ensure_ascii=True,sort_keys=True).encode())
    admission=AdmissionPolicy.STAGE if item.handling_intent=="stage" else AdmissionPolicy.AUTO_SAVE
    if post:
        # Defer rendering until the exact request has been reserved and any
        # prior receipt reconciled. Attachment I/O runs off the writer.
        def render_post() -> IntakeRequest:
            limits = AcquisitionRequest(locator)
            packet = tweet(locator, supplied=post, include_thread=False,
                           media_mode="all" if item.download_attachments else "none",
                           image_max_bytes=limits.tweet_image_max_bytes, video_max_bytes=limits.tweet_video_max_bytes)
            packet = replace(packet, metadata=replace(packet.metadata, tags=tags),
                             observation_assets=(artifact, BOOKMARK_ON_SAVE) if item.bookmark_on_save else (artifact,),
                             provenance=replace(packet.provenance, observed_at=observed))
            return IntakeRequest("capture-"+capture_id,collection,admission,packet)
        value=None
    elif x_article:
        packet=_packet(item,locator,scope,tags,observed,artifact)
        value=render_x_article(replace(packet,provenance=replace(packet.provenance,producer="browser-x-article")))
    elif retrieval:
        extras=[artifact]
        if has_content:
            p=_packet(item,locator,scope,tags,observed,artifact)
            extras.extend(replace(a,role=TWEET_FALLBACK_ROLE) if item.tweet_snapshot_fallback else a for a in p.assets)
        tweet_media=item.metadata.get("tweet_media","all")
        if "tweet_media" in item.metadata and (item.profile_hint!="tweet" or tweet_media not in {"none","images","all"}):
            raise ValueError("invalid tweet media policy")
        # An explicit media-enabled Save may fill in attachments that were
        # skipped or unavailable in a previously cached rendition.
        media_save=item.handling_intent in {"retain","save_and_forward"} and item.metadata.get("tweet_media")=="all"
        value=AcquisitionRequest(locator,profile="auto",tags=tags,observation_assets=tuple(extras),
                                 reprocess=item.reprocess or media_save or item.large_media_override,tweet_media=tweet_media,
                                 tweet_caption_language=None if tweet_media=="none" else item.tweet_caption_language or (
                                     "en" if item.large_media_override and item.profile_hint=="tweet" else None),
                                 youtube_audio_fallback=item.youtube_audio_fallback or (
                                     item.large_media_override and item.profile_hint=="youtube"),
                                 large_media_override=item.large_media_override)
        # Do not grant hosted model access or arbitrary provider profiles
        # through a browser capture. Shared URL dispatch owns retrieval.
        if resolve_profile(value) not in {"website","tweet","youtube"}:
            raise ValueError("browser capture retrieval profile not enabled")
        validate_request(value)
    elif has_content:
        value=_packet(item,locator,scope,tags,observed,artifact)
    else:
        value=AcquisitionRequest(locator,profile="bookmark",tags=tags,observation_assets=(artifact,))
        validate_request(value)
    if not post and item.bookmark_on_save and item.handling_intent!="forward":
        value=replace(value, observation_assets=(*value.observation_assets, BOOKMARK_ON_SAVE))
    request=None if post else IntakeRequest("capture-"+capture_id,collection,admission,value)
    return request,{"render_post":render_post if post else None,"capture_id":capture_id,"client_item_id":item.item_id,"handling":item.handling_intent,
                    "scope":"retrieved" if item.tweet_snapshot_fallback else scope,
                    "retrieval":retrieval and not x_article,"confidence":assessment.confidence,
                    "x_article":x_article,"archive_article_images":x_article and retrieval,
                    "note":context.user_note,"rationale":assessment.rationale,"user_context":user_context}


def _prepare_image(capture: ImageCapture,actor: Actor) -> tuple[IntakeRequest,dict]:
    _validate_destination(actor,capture.requested_destination)
    cid=_uuid(capture.capture_id)
    if capture.media_type not in {"image/png","image/jpeg"} or not capture.filename.lower().endswith((".png",".jpg",".jpeg")):
        raise ValueError("single image endpoint accepts JPEG/PNG only")
    if capture.profile!="image" and capture.handling_intent!="stage":
        raise ValueError("semantic image submission requires private staging and explicit reviewer approval")
    if capture.vision_model is not None and capture.profile=="image":
        raise ValueError("local OCR does not accept a hosted model")
    try:
        data=base64.b64decode(capture.content_base64,validate=True)
    except ValueError as exc:
        raise ValueError("invalid image encoding") from exc
    if not data or len(data)>MAX_IMAGE:
        raise ValueError("image exceeds byte budget")
    artifact=Artifact("original",capture.filename,capture.media_type,data)
    validate_image(artifact)
    value=AcquisitionRequest(profile=capture.profile,file=artifact,vision_model=capture.vision_model)
    validate_request(value)
    admission=AdmissionPolicy.STAGE if capture.handling_intent=="stage" else AdmissionPolicy.AUTO_SAVE
    return IntakeRequest("capture-"+cid,capture.requested_destination,admission,value),{
        "capture_id":cid,"client_item_id":"1","handling":capture.handling_intent,
        "scope":"image","retrieval":False,"confidence":"unassessed","note":None,"rationale":None}


def _capture_row(library: Library,actor: Actor,cid: str,collection: str):
    return library.db.execute("""SELECT c.*,f.capture_id IS NOT NULL AS archive_forward,f.event_id AS archive_event_id
        FROM capture_requests c LEFT JOIN capture_archive_forwards f USING (actor,collection,capture_id)
        WHERE c.actor=? AND c.collection=? AND c.capture_id=?""",
                              (actor.id,collection,cid)).fetchone()


def _caption_results(result: dict, raw: bytes) -> None:
    """Only bounded outcome codes may leave the verified capture artifact."""
    from docsrc.acquisition.tweet_captions import MAX_VIDEOS, caption_codes

    if len(raw) > 64 * 1024:
        return
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return
    if not isinstance(data, dict) or not isinstance(data.get("outcomes"), list):
        return
    if not data["outcomes"]:
        reason = "inventory_unavailable" if data.get("media_inventory") == "unavailable" else "no_video"
        result["video_results"] = [{"video":"not_detected", "captions":[reason]}]
        return
    videos = []
    for item in data["outcomes"][:MAX_VIDEOS]:
        if not isinstance(item, dict) or not (codes := caption_codes(item)):
            continue
        video = "failed" if item.get("video") == "size_limit" else item.get("video")
        entry = {"video": video if video in ("downloaded", "skipped", "failed", "broadcast") else "detected",
                 "captions": codes}
        status = item.get("http_status")
        if "retrieved" not in codes and type(status) is int and 300 <= status <= 599:
            entry["http_status"] = status
        if "retrieved" not in codes and item.get("timeout") is True:
            entry["timeout"] = True
        videos.append(entry)
    if videos:
        result["video_results"] = videos


def _tweet_result(result: dict, raw: bytes) -> None:
    record = json.loads(raw)
    result["missing_attachments"] = [
        m.get("kind") or ("photo" if m.get("url","").startswith("https://pbs.twimg.com/") else "video")
        for m in record.get("media",[]) if m.get("error") or m.get("skipped")]
    if record.get("provider") == "oembed" or record.get("media_inventory") == "unknown":
        result["missing_attachments"].append("unknown")


def _version_captions(library: Library, result: dict, version: str) -> None:
    asset = library.db.execute("""SELECT path,sha256,size FROM artifacts
        WHERE version_id=? AND role='provenance' AND name='x-caption-info.json'""",(version,)).fetchone()
    if asset:
        _caption_results(result, verify(library._path(asset["path"]), asset["sha256"], asset["size"]))


def capture_status(library: Library,actor: Actor,capture_id: str,collection: str | None = None,
                   *, binding: str | None = None) -> dict | None:
    collection=select_collection(actor.collections,collection)
    actor.require(collection)
    cid=_uuid(capture_id)
    row=_capture_row(library,actor,cid,collection)
    if row is None:
        return None
    if binding is not None and row["binding"]!=binding:
        raise CaptureConflict("capture_id_conflict","This capture ID is already bound to a different request.")
    db=library.db
    args=(actor.id,row["collection"],row["core_id"])
    result={"item_id":str(uuid5(NAMESPACE_URL,actor.id+":"+collection+":"+cid)),"client_item_id":row["client_item_id"],
            "processing_state":"needs_reconciliation","handling_intent":"save_and_forward" if row["archive_forward"] else row["handling"],
            "disposition":"staged" if row["handling"]=="stage" else "retained","reference_state":"unknown",
            "already_saved":False,"publication_state":"unknown","accepted_scope":row["accepted_scope"],
            "assessment":{"confidence":row["confidence"]},"retrieval_state":"requested" if row["retrieval"] else "not_requested",
            "coverage":None,"reason_code":"not_finalized","native_commit_verified":False,"retryable":False,
            "source_version_id":None,"delivery_state":"not_released","updated_at":row["received_at"],
            "payload_available":False,"retention":"unavailable","revision":None}
    if row["handling"]=="forward":
        result.update(disposition="forwarded",reference_state="vault_not_applicable")
        if event_id:=row["delivery_event_id"]:
            forward=db.execute("""SELECT e.version_id,e.occurred_at,
                    EXISTS(SELECT 1 FROM delivery_waiting w WHERE (w.collection,w.event_id)=(e.collection,e.id)) AS waiting,
                    EXISTS(SELECT 1 FROM delivery_events r WHERE (r.collection,r.accepted_event_id)=(e.collection,e.id)) AS revoked,
                    EXISTS(SELECT 1 FROM delivery_ext_transients t WHERE (t.collection,t.event_id)=(e.collection,e.id)
                           AND t.state='owned') AS in_custody
                FROM delivery_events e WHERE (e.collection,e.id)=(?,?)""",(collection,event_id)).fetchone()
            state=("revoked" if forward["revoked"] else "waiting" if forward["waiting"] else
                   version_delivery_state(db,collection,(forward["version_id"],)))
            result.update(processing_state="registered",coverage=row["delivery_coverage"],delivery_state=state,
                          source_version_id=str(UUID(forward["version_id"])),updated_at=forward["occurred_at"],
                          retrieval_state="complete" if row["retrieval"] else "not_requested",reason_code=None,
                          payload_available=bool(forward["in_custody"]),
                          retention="available" if forward["in_custody"] else "unavailable")
            if forward["in_custody"] and not forward["revoked"]:
                from docsrc.core import transient
                transient_row = db.execute("""SELECT * FROM delivery_ext_transients
                    WHERE collection=? AND event_id=? AND state='owned'""", (collection,event_id)).fetchone()
                if transient_row:
                    for entry in transient.manifest(transient_row):
                        if entry["role"] == "provenance" and entry["name"] == "x-caption-info.json":
                            _caption_results(result, transient.read(library, transient_row, entry))
            elif not forward["revoked"]:
                _version_captions(library, result, forward["version_id"])
            if row["accepted_scope"]==TWEET_FALLBACK_ROLE:
                result.update(retrieval_state="failed")
    elif db.execute("SELECT 1 FROM revoked_requests WHERE actor=? AND collection=? AND id=?",args).fetchone():
        result.update(processing_state="dismissed",reference_state="unavailable",retention="deleted",
                      reason_code="deleted",delivery_state="revoked",assessment={"confidence":"unassessed"})
    else:
        stage=db.execute("""SELECT c.* FROM stage_requests r JOIN stage_candidates c ON c.id=r.candidate_id
            WHERE r.actor=? AND r.collection=? AND r.id=?""",args).fetchone()
        receipt_args=args
        if stage is not None:
            state=stage["state"]
            result.update(updated_at=stage["updated_at"],revision=stage["revision"],
                          disposition="filtered" if state=="filtered" else "staged")
            if state in {"discarded","discarding"}:
                result.update(processing_state="dismissed",reference_state="not_saved",retention="deleted",
                              reason_code="capacity_evicted" if evicted(db,collection,stage["id"]) else "discarded",
                              assessment={"confidence":"unassessed"})
                receipt_args=None
            elif state=="promoted":
                receipt_args=(stage["promotion_actor"],row["collection"],stage["promotion_id"])
            else:
                result.update(processing_state="needs_review",reference_state="staged",retention="available",
                              payload_available=True,reason_code=None,
                              retrieval_state="complete" if stage["retrieval"]=="ready" else
                              "failed" if stage["retrieval"] in {"failed","uncertain"} else result["retrieval_state"])
                if state not in {"promoting","promoted_cleanup"}:
                    try:
                        staging=Staging(library)
                        directory,plan=staging._payload(stage,"prepared_payload" if stage["prepared_payload"] else "input_payload")
                        if plan["kind"]=="packets":
                            for item in plan["packets"]:
                                packet=decode_packet(directory,item)
                                if packet.identity.namespace=="tweet_status":
                                    result["tweet_status_id"]=packet.identity.external_id
                                for asset in packet.assets:
                                    if packet.identity.namespace=="tweet_status" and (asset.role,asset.name)==("provenance","observation.json"):
                                        _tweet_result(result,asset.data)
                                    if asset.role == "provenance" and asset.name == "x-caption-info.json":
                                        _caption_results(result, asset.data)
                                if packet.provenance.producer==TWEET_FALLBACK_PRODUCER:
                                    result.update(accepted_scope=TWEET_FALLBACK_ROLE,retrieval_state="failed",coverage=packet.coverage)
                        else:
                            decode_request(directory,plan["request"])
                    except (CoreError,OSError,ValueError):
                        result.update(processing_state="needs_reconciliation",reason_code="integrity_conflict",
                                      payload_available=False,retention="unavailable")
                receipt_args=None
        if receipt_args:
            records=db.execute("""SELECT r.id,r.status,v.id AS version_id,v.coverage,s.visibility,s.namespace,s.external_id,o.producer
                FROM requests r JOIN versions v ON v.id=r.version_id JOIN documents s ON s.id=v.document_id
                LEFT JOIN observations o ON (o.actor,o.collection,o.request_id)=(r.actor,r.collection,r.id)
                WHERE r.actor=? AND r.collection=? AND r.id=?""",receipt_args).fetchall()
            if not records and db.execute("""SELECT 1 FROM acquisition_groups
                WHERE actor=? AND collection=? AND id=? AND completed_at IS NOT NULL""",receipt_args).fetchone():
                records=db.execute("""SELECT r.id,r.status,v.id AS version_id,v.coverage,s.visibility,s.namespace,s.external_id,NULL AS producer
                    FROM acquisition_requests a JOIN requests r ON (a.actor,a.collection,a.id)=(r.actor,r.collection,r.id)
                    JOIN versions v ON v.id=r.version_id JOIN documents s ON s.id=v.document_id
                    WHERE a.actor=? AND a.collection=? AND a.parent_id=? ORDER BY a.ordinal""",receipt_args).fetchall()
            if records and any(r["visibility"]!="active" for r in records):
                result.update(processing_state="dismissed",reference_state="withdrawn",retention="unavailable",
                              reason_code="withdrawn",delivery_state="revoked")
            elif records and row["archive_forward"] and (len(records)!=1 or not db.execute("""SELECT 1 FROM delivery_events
                WHERE collection=? AND id=? AND version_id=? AND kind='accepted'""",
                (collection,row["archive_event_id"],records[0]["version_id"])).fetchone()):
                result.update(reason_code="integrity_conflict")
            elif records:
                # Verify exact version manifests before asserting acceptance.
                try:
                    for r in records:
                        library._verify_version(r["version_id"])
                        if len(records) == 1:
                            _version_captions(library, result, r["version_id"])
                            if r["namespace"]=="tweet_status":
                                result["tweet_status_id"]=r["external_id"]
                                asset=db.execute("""SELECT path,sha256,size FROM artifacts WHERE version_id=?
                                    AND role='provenance' AND name='observation.json'""",(r["version_id"],)).fetchone()
                                if asset:
                                    _tweet_result(result,verify(library._path(asset["path"]),asset["sha256"],asset["size"]))
                        for asset in db.execute("""SELECT path,sha256,size FROM observation_artifacts
                            WHERE actor=? AND collection=? AND request_id=?""",(receipt_args[0],row["collection"],r["id"])):
                            verify(library._path(asset["path"]),asset["sha256"],asset["size"])
                except (CoreError,OSError):
                    result.pop("video_results", None)
                    result.update(reason_code="integrity_conflict")
                else:
                    result.update(processing_state="registered",reference_state="saved",disposition="retained",
                                  native_commit_verified=True,already_saved=all(r["status"]=="duplicate" for r in records),
                                  coverage=records[0]["coverage"] if len(records)==1 else None,
                                  source_version_id=str(UUID(records[0]["version_id"])) if len(records)==1 else None,
                                  retrieval_state="complete" if row["retrieval"] else "not_requested",
                                  delivery_state=version_delivery_state(db,row["collection"],tuple(r["version_id"] for r in records)),
                                  reason_code=None,payload_available=True,retention="available")
                    if row["archive_forward"] and db.execute("SELECT 1 FROM delivery_waiting WHERE collection=? AND event_id=?",
                                                              (collection,row["archive_event_id"])).fetchone():
                        result["delivery_state"]="waiting"
                    if row["accepted_scope"]=="supplied_tweet" and result.get("missing_attachments"):
                        result.update(reference_state="partially_saved")
                    if len(records)==1 and records[0]["producer"]==TWEET_FALLBACK_PRODUCER:
                        result.update(reference_state="partially_saved",accepted_scope=TWEET_FALLBACK_ROLE,
                                      retrieval_state="failed")
    return {"schema":"CaptureStatus/v2","capture_id":cid,"request_key":cid,"destination":row["collection"],
            "received_at":row["received_at"],"items":[result]}


# Retrieval consent belongs to the exact durable browser capture, not to
# the reviewer or the existence of an arbitrary staged URL. Do not widen
# CLI/connector Stage semantics, or retry failed/uncertain provider attempts.
_CAPTURE_RETRIEVAL = """EXISTS (SELECT 1 FROM stage_requests r
    JOIN capture_requests c ON (c.actor,c.collection,c.core_id)=(r.actor,r.collection,r.id)
    WHERE r.collection=s.collection AND r.candidate_id=s.id AND c.handling='stage' AND c.retrieval=1)"""


def capture_acquisition_requested(library: Library, collection: str, candidate_id: str) -> bool:
    return library.db.execute(
        "SELECT 1 FROM stage_candidates s WHERE s.collection=? AND s.id=? "
        "AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=s.collection) AND "+_CAPTURE_RETRIEVAL,
        (collection,candidate_id)).fetchone() is not None


def acquire_pending_capture(library: Library) -> bool:
    return run_inline(acquire_pending_capture_steps(library))


def acquire_pending_capture_steps(library: Library):
    """Run one explicitly authorized browser retrieval with writer-owned admission.

    The persisted capture/stage binding is the queue; no second job registry
    or implicit promotion. The normal review action owns its revision,
    crash recovery, verified payload and hosted-vision consent checks.
    """
    db=library.db
    row=db.execute("""SELECT s.id,s.collection,s.revision FROM stage_candidates s
        WHERE s.state='inbox' AND s.retrieval='unacquired'
        AND NOT EXISTS (SELECT 1 FROM collection_transfers t WHERE t.collection=s.collection)
        AND """+_CAPTURE_RETRIEVAL+" ORDER BY s.created_at,s.id LIMIT 1").fetchone()
    if row is None:
        return False
    staging=Staging(library)
    try:
        # Defense in depth: only the same bounded browser retrieval profiles
        # accepted by _prepare, never hosted vision or arbitrary local inputs.
        candidate=staging._row(row["collection"],row["id"])
        directory,plan=staging._payload(candidate,"input_payload")
        request=decode_request(directory,plan["request"])
        if request.vision_model or request.file is not None or resolve_profile(request) not in {"website","tweet","youtube"}:
            raise CoreError("invalid automatic browser retrieval request")
        yield from staging.review_steps(local_installation_actor(db),
                       ReviewCommand("capture-acquire-"+row["id"]+"-"+str(row["revision"]),
                                     row["id"],row["revision"],"acquire"),row["collection"])
    except (CoreError,ValueError,OSError):
        # review() records provider failures itself. A preflight failure
        # must also settle visibly, rather than be retried every service tick.
        with db:
            db.execute("""UPDATE stage_candidates SET retrieval='failed',revision=revision+1,updated_at=?
                WHERE id=? AND collection=? AND revision=? AND state='inbox' AND retrieval='unacquired'""",
                (_now(),row["id"],row["collection"],row["revision"]))
    return True


def submit(library: Library,actor: Actor,raw: bytes,*,image: bool=False) -> dict:
    return run_inline(submit_steps(library,actor,raw,image=image))


def _forward_steps(library: Library, actor: Actor, command: IntakeRequest, capture_id: str, user_context: str | None,
                   progress):
    from docsrc.core.retention import require_request
    from docsrc.core.transient import admit

    db=library.db
    collection=command.collection
    binding=(actor.id,collection,capture_id)
    actor.require(collection,save=True)
    require_request(db,actor.id,collection,command.request_id)
    packet=command.input
    if isinstance(packet,AcquisitionRequest):
        request=packet
        if progress:
            progress("acquiring")
        def retrieve():
            return produce(request,installation_state=library.installation.state)
        try:
            packet=yield IO(lambda:with_progress(retrieve,progress))
        except (OSError,TimeoutExpired) as exc:
            raise CoreError(f"retrieval failed before forwarding: {failure_detail(exc)}") from exc
    if not isinstance(packet,DocumentPacket):
        raise IntegrityError("capture forwarding requires one document")
    yield from file_work.prepare(library, packet)
    # A parallel retry can finish while the current attempt is acquiring.
    if _capture_row(library,actor,capture_id,collection)["delivery_event_id"]:
        return
    require_request(db,actor.id,collection,command.request_id)
    assessment={"published_at":packet.metadata.published_at,
                "observed_at":packet.provenance.observed_at.isoformat(),"assessed_at":_now()}
    if user_context:
        assessment["_user_context"]=user_context

    def record(event_id: str) -> None:
        scope=TWEET_FALLBACK_ROLE if packet.provenance.producer==TWEET_FALLBACK_PRODUCER else None
        db.execute("""UPDATE capture_requests SET delivery_event_id=?,delivery_coverage=?,accepted_scope=COALESCE(?,accepted_scope)
            WHERE (actor,collection,capture_id)=(?,?,?)""",(event_id,packet.coverage,scope,*binding))

    if progress:
        progress("forwarding")
    admit(library,actor,collection,packet,assessment,record_forward=record)


def submit_steps(library: Library,actor: Actor,raw: bytes,*,image: bool=False,progress: CaptureProgress | None=None):
    try:
        model=(ImageCapture if image else Capture).model_validate_json(raw)
    except ValidationError as exc:
        raise CaptureContractRejected("invalid capture contract") from exc
    if model.requested_destination is not None:
        _validate_destination(actor,model.requested_destination)
    collection=select_collection(actor.collections,model.requested_destination)
    _validate_destination(actor,collection)
    try:
        require_collection_writable(library.db,collection)
    except Conflict as exc:
        raise CaptureConflict("capture_state_conflict","The collection is read-only during or after transfer.") from exc
    model=model.model_copy(update={"requested_destination":collection})
    cid=_uuid(model.capture_id)
    db=library.db
    row=_capture_row(library,actor,cid,collection)
    binding=sha256(raw)
    received_at=row["received_at"] if row is not None else _now()
    if row is not None and row["binding"]!=binding:
        raise CaptureConflict("capture_id_conflict","This capture ID is already bound to a different request.")
    # An exact retry keeps its first receipt time and any earlier client submit
    # time. A client timestamp cannot authorize a save past the server's clock.
    first_received=_timestamp(received_at)
    submitted=_timestamp(model.submitted_at) if model.submitted_at is not None else first_received
    capture_at=min(first_received,submitted).astimezone(timezone.utc).isoformat()
    command,meta=_prepare_image(model,actor) if image else _prepare(model,actor,received_at=received_at)
    request_id = "capture-"+meta["capture_id"] if command is None else command.request_id
    forwarding=meta["handling"]=="forward"
    combined=meta["handling"]=="save_and_forward"
    retaining=meta["handling"]=="retain" or combined
    if forwarding or combined:
        actor.require(collection,save=True)
    if row is not None:
        yield from file_work.prepare_receipt(library, actor.id, collection, request_id)
        status=capture_status(library,actor,meta["capture_id"],collection)
        if status["items"][0]["processing_state"] in {"registered","needs_review","dismissed"}:
            if status["items"][0]["retention"]=="available":
                with db:
                    db.execute("UPDATE capture_requests SET note=?,rationale=? WHERE actor=? AND collection=? AND capture_id=?",
                               (meta["note"],meta["rationale"],actor.id,collection,cid))
            return status
    if isinstance(model,Capture) and meta["handling"]=="stage" and not meta["x_article"] and command is not None:
        item=model.items[0]
        if item.locator and item.capture_intent not in {"selection","content_only"}:
            history=capture_lookup(library,actor,collection,item.locator)
            native=item.profile_hint=="tweet" and meta["retrieval"]
            if history.get("tweet_saved" if native else "saved",history["saved"]):
                raise AlreadySavedForStaging()
    args=(actor.id,collection,request_id)
    if row is None:
        if any(db.execute(f"SELECT 1 FROM {table} WHERE actor=? AND collection=? AND id=?",args).fetchone()
               for table in ("requests","acquisition_requests","stage_requests","review_requests","revoked_requests")):
            raise CaptureConflict("capture_id_conflict","This capture ID is already reserved for an earlier request.")
        with db:
            db.execute("""INSERT INTO capture_requests
                (actor,collection,capture_id,core_id,binding,client_item_id,handling,accepted_scope,retrieval,
                 confidence,note,rationale,received_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (actor.id,collection,meta["capture_id"],request_id,binding,
                        meta["client_item_id"],"retain" if combined else meta["handling"],meta["scope"],int(meta["retrieval"]),
                        meta["confidence"],meta["note"],meta["rationale"],received_at))
            if combined:
                db.execute("INSERT INTO capture_archive_forwards(actor,collection,capture_id) VALUES (?,?,?)",
                           (actor.id,collection,cid))
    def diagnose(outcome: str, detail: str):
        capture_diagnostics.record(library.installation.state, collection, cid, meta["handling"], outcome, detail)

    report = CaptureReport(None)
    try:
        with (progress.track(actor,collection,cid,binding) if progress else nullcontext()) as update:
            if update:
                report.update = update
            if command is None:
                item=model.items[0]
                if not item.reprocess and capture_lookup(library,actor,collection,item.locator).get("tweet_saved"):
                    raise IntakeBlocked("Already saved. Review the existing post and select Reprocess to retry.")
                report("media")
                command=yield IO(lambda: with_progress(meta["render_post"],report))
                require_collection_writable(db,collection)
            if meta.get("archive_article_images") and isinstance(command.input,DocumentPacket):
                if report:
                    report("media")
                packet=command.input
                browser_images=model.items[0].x_article_images if isinstance(model,Capture) else None
                packet=yield IO(lambda:render_x_article(packet,archive_images=True,browser_images=browser_images))
                command=replace(command,input=packet)
            if forwarding:
                yield from _forward_steps(library,actor,command,cid,meta["user_context"],report)
            else:
                if report:
                    report("saving" if retaining else "staging")
                yield from acquire_steps(library,actor,command,progress=report,
                                         capture_at=capture_at if retaining else None,
                                         archive_forward=(cid,meta["user_context"]) if combined else None)
    except (CoreError,ValueError,OSError) as exc:
        # A rejected submission keeps only the wire binding. Exact retry
        # can restore annotations from the original submitted bytes.
        with db:
            db.execute("UPDATE capture_requests SET note=NULL,rationale=NULL WHERE actor=? AND collection=? AND capture_id=?",
                       (actor.id,collection,meta["capture_id"]))
        if isinstance(exc,(IntakeBlocked,YouTubeAcquisitionError,TweetVideoUnavailable,TranscriptionFailure)):
            current=_capture_row(library,actor,cid,collection)
            has_result=current["delivery_event_id"] or any(db.execute(
                f"SELECT 1 FROM {table} WHERE actor=? AND collection=? AND id=?",args).fetchone()
                for table in ("requests","stage_requests","acquisition_groups","revoked_requests"))
            code="capture_state_conflict" if has_result else "capture_rejected"
            detail=exc.diagnostic() if isinstance(exc,TranscriptionFailure) else str(exc)
            diagnose("Rejected" if not has_result else "Conflict", detail)
            raise CaptureConflict(code,detail) from exc
        if isinstance(exc, (ActionConflict, AlreadySavedForStaging, ArticleBodyUnavailable, StagedAcquisitionFailed,
                            StagingCapacityExceeded, WaitingCapacity)):
            detail = str(exc)
        elif isinstance(exc, TweetUnavailable):
            detail = "X post unavailable. Retry when the post is accessible or capture the visible page."
        else:
            # Unknown exceptions can contain submitted content. Keep the code
            # location and phase, never the exception text or frame locals.
            tb = exc.__traceback__
            while tb.tb_next:
                tb = tb.tb_next
            detail = (f"Failed during {report.phase.replace('_',' ')} ({type(exc).__name__} "
                      f"in {tb.tb_frame.f_code.co_name}, line {tb.tb_lineno}). "
                      "Check the capture status before retrying. Use the capture ID to locate the service log entry.")
        diagnose("Failed", " ".join([detail, *report.issues]))
        raise
    if report.issues:
        diagnose("Warning", " ".join(report.issues))
    status=capture_status(library,actor,meta["capture_id"],collection)
    if status is None or status["items"][0]["processing_state"]=="needs_reconciliation":
        raise IntegrityError("capture outcome requires reconciliation")
    with db:
        if status["items"][0]["retention"]=="deleted":
            db.execute("UPDATE capture_requests SET note=NULL,rationale=NULL,confidence='unassessed' WHERE actor=? AND collection=? AND capture_id=?",
                       (actor.id,collection,meta["capture_id"]))
        else:
            db.execute("UPDATE capture_requests SET note=?,rationale=? WHERE actor=? AND collection=? AND capture_id=?",
                       (meta["note"],meta["rationale"],actor.id,collection,meta["capture_id"]))
    return status
