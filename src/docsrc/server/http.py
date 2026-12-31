"""Bounded local/explicit private LAN HTTP adapter; no arbitrary filesystem paths or commands."""
from __future__ import annotations

from dataclasses import asdict,replace
from http.cookies import SimpleCookie,CookieError
from http.server import BaseHTTPRequestHandler,HTTPServer
from socketserver import ThreadingMixIn
from threading import BoundedSemaphore
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import time
from traceback import walk_tb
from typing import Annotated, Literal
from urllib.parse import parse_qs,urlsplit

from pydantic import BaseModel,ConfigDict,Field,UUID4,ValidationError

from docsrc.acquisition.backend_rates import (MAX_FIRST_RETRY_SECONDS, MAX_HOURLY, MAX_PROBE_MINUTES,
                                               MAX_PROBE_SAMPLES, MAX_WINDOW_MINUTES, MAX_WORKERS)
from docsrc.acquisition.tweet_fetch import TweetUnavailable
from docsrc.acquisition.x_article import ArticleBodyUnavailable
from docsrc.core.catalog import Catalog,Selection
from docsrc.core import admission_classifier
from docsrc.core.admission_policy import ClassifierSettings
from docsrc.core.installation import open_read_snapshot
from docsrc.core.library import Library
from docsrc.core.io_steps import IO,run_inline
from docsrc.core.commands import ActionConflict,Actor,CoreError,Conflict,IntegrityError,ReviewCommand
from docsrc.core.collections import (
    COLLECTION_NAME_LIMIT, CollectionDeleteBlocked, collection_inventory, collection_name, collection_names,
    create_named_collection, delete_empty_collection, rename_collection, select_collection,
)
from docsrc.core.deletion import plan_delete,delete_steps,withdraw,withdrawn,plan_batch_delete,delete_batch_steps,MAX_BATCH_SOURCES
from docsrc.core.staging import AlreadySavedForStaging, StagedAcquisitionFailed, Staging, StagingCapacityExceeded
from docsrc.core.status import status,operations,recover_operations,navigation_counts,library_sequence,staging_snapshot,connector_http_failure
from docsrc.core import delivery,server_transfer,manual_media,video_retention
from docsrc.core.git_backup import DEFAULT_MINUTES, MAX_MINUTES, PublishError
from docsrc.core.models import TEMPORARY_VIDEO_ROLE
from docsrc.core.metadata_edit import MetadataEdit,correct_metadata_steps
from docsrc.connectors.scheduler import Scheduler,MAX_CONFIG_BYTES,PollTierConflict
from docsrc.connectors.base import ArchiveOptions, ScheduleDefinition
from docsrc.connectors.twitter import PollTier
from .auth import AuthenticationError,AuthorizationError,Credentials,SESSION_SECONDS,TRUSTED_OWNER
from .capture import (CAPTURE_CONTRACT_REVISION,MAX_REQUEST,MAX_IMAGE_REQUEST,CaptureConflict,CaptureContractRejected,
                      CaptureLookup,CaptureProgress,capabilities,capture_contract,capture_lookup,capture_status,submit_steps,
                      capture_acquisition_requested,capture_tag_suggestions)
from .address import allowed_peer,authority,listener_address

SESSION_COOKIE="docsrc_session"
STATIC=Path(__file__).parent/"static"
DASHBOARD_UI=STATIC/"vendor"/"dardatech-ui"/"assets"
if not (DASHBOARD_UI/"dashboard.js").is_file():
    raise RuntimeError("Missing dashboard assets. Run git submodule update --init --recursive and reinstall.")
STATIC_ASSETS={
    "/": (STATIC/"capture.html","text/html; charset=utf-8"),
    "/capture.css": (STATIC/"capture.css","text/css; charset=utf-8"),
    "/workbench.js": (STATIC/"workbench.js","text/javascript; charset=utf-8"),
    "/capture.js": (STATIC/"capture.js","text/javascript; charset=utf-8"),
    "/ui.css": (DASHBOARD_UI/"ui.css","text/css; charset=utf-8"),
    "/dashboard.css": (DASHBOARD_UI/"dashboard.css","text/css; charset=utf-8"),
    "/dashboard.js": (DASHBOARD_UI/"dashboard.js","text/javascript; charset=utf-8"),
    **{f"/{font}": (DASHBOARD_UI/font,"font/woff2") for font in (
        "jetbrainsmono-nerd-font-mono-regular.woff2", "jetbrainsmono-nerd-font-mono-bold.woff2",
        "ibm-plex-sans-roman.woff2", "ibm-plex-sans-italic.woff2", "ibm-plex-mono-regular.woff2",
        "ibm-plex-mono-italic.woff2", "ibm-plex-mono-bold.woff2", "ibm-plex-mono-bold-italic.woff2",
    )},
}
HEX=r"[0-9a-f]{32}"
CSP="default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; img-src 'self' data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"


class HttpError(Exception):
    def __init__(self,status: int,detail: str):
        self.status=status
        self.detail=detail


class Strict(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)


class LinkedArticleInput(Strict):
    url: str=Field(max_length=2048)
    revision: int | str


class TweetPreviewInput(Strict):
    locator: str=Field(max_length=2048)
    media: str=Field(default="all",pattern=r"^(none|images|all)$")


class OriginPreviewInput(Strict):
    locator: str=Field(max_length=2048)


class ReviewInput(Strict):
    request_id: str=Field(max_length=128)
    revision: int=Field(ge=1)
    action: str=Field(max_length=16)
    allow_hosted_vision: bool=False
    labels: dict[str,str]|None=None
    user_context: str|None=Field(default=None,max_length=16000)
    media: str|None=Field(default=None,pattern=r"^(none|all)$")


class WithdrawInput(Strict):
    version_id: str=Field(pattern=r"^[0-9a-f]{32}$")


class DeleteInput(Strict):
    digest: str=Field(pattern=r"^[0-9a-f]{64}$")


class LibrarySelection(Strict):
    document_id: str=Field(validation_alias="source_id",pattern=r"^[0-9a-f]{32}$")
    version_id: str=Field(pattern=r"^[0-9a-f]{32}$")


class BatchDeletePlanInput(Strict):
    items: list[LibrarySelection]=Field(min_length=1,max_length=MAX_BATCH_SOURCES)


class BatchDeleteInput(BatchDeletePlanInput):
    digest: str=Field(pattern=r"^[0-9a-f]{64}$")


class TagEditPlanInput(Strict):
    paths: list[str]=Field(min_length=1,max_length=128)
    destination: str | None=Field(default=None,max_length=512)
    tag_origin: Literal["all","manual","automated","semantic"]="all"


class TagEditInput(TagEditPlanInput):
    digest: str=Field(pattern=r"^[0-9a-f]{64}$")


class EmptyInput(Strict):
    pass


class NavigationCountsInput(Strict):
    pending_discards: list[str] | None=Field(default=None,max_length=10000)
    include_library_sequence: bool=False
    staging_view: Literal["inbox","filtered","all"] | None=None
    library_delivery: list[Annotated[str,Field(pattern=r"^[0-9a-f]{32}$")]]=Field(default_factory=list,max_length=100)
    staging_delivery: list[Annotated[str,Field(pattern=r"^[0-9a-f]{32}$")]]=Field(default_factory=list,max_length=100)


class LimitsInput(Strict):
    max_items: int=Field(ge=1,le=10000)
    max_bytes: int=Field(ge=1,le=2*1024**3)
    overflow_policy: str | None=None


class VideoRetentionInput(Strict):
    days: int | None=Field(ge=1,le=video_retention.MAX_DAYS)
    revision: int=Field(ge=0)


class VideoPurgeInput(Strict):
    digest: str=Field(pattern=r"^[0-9a-f]{64}$")


class VocabularyInput(Strict):
    tags: list[str]=Field(min_length=1,max_length=32)
    remove: bool=False


class MetadataInput(Strict):
    request_id: str=Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$")
    version_id: str=Field(pattern=r"^[0-9a-f]{32}$")
    title: str | None=Field(default=None,max_length=4096)
    authors: list[str] | None=Field(default=None,max_length=256)
    tags: list[str] | None=Field(default=None,max_length=100)
    published_at: str | None=Field(default=None,max_length=128)
    clear_date: bool=False


class CollectionInput(Strict):
    display_name: str = Field(min_length=1, max_length=COLLECTION_NAME_LIMIT)
    request_id: UUID4 | None = None


class CollectionNameInput(Strict):
    display_name: str = Field(min_length=1, max_length=COLLECTION_NAME_LIMIT)
    revision: int = Field(ge=0)


class CollectionDeleteInput(Strict):
    revision: int = Field(ge=0)


class CollectionSplitInput(Strict):
    include_native: bool = True
    include_legacy: bool = False
    authors: list[str] = Field(default_factory=list, max_length=32)
    new_name: str | None = Field(default=None, max_length=COLLECTION_NAME_LIMIT)
    server_transfer: bool = False
    vault_folder: str | None = Field(default=None, max_length=64)


class ConsumerInput(Strict):
    share_source_metadata: bool=True
    name: str=Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    backfill: str=Field(pattern=r"^(from_now|current)$")
    filter: str="all_admitted"
    max_age_seconds: int|None=Field(default=None,ge=1,le=365*86400)
    horizon_seconds: dict[str,int]|None=None


class ConsumerSettingsInput(Strict):
    share_source_metadata: bool|None=None
    revision: int=Field(ge=1)
    filter: str
    max_age_seconds: int|None=Field(default=None,ge=1,le=365*86400)
    horizon_seconds: dict[str,int]|None=None


class RetentionInput(Strict):
    revision: int=Field(ge=0)
    grace_seconds: int=Field(ge=0,le=365*86400)
    recovery_seconds: int|None=Field(default=None,ge=3600,le=365*86400)


class ServerTransferRetentionInput(Strict):
    revision: int=Field(ge=0)
    retention_days: int|None=Field(ge=1,le=server_transfer.MAX_RETENTION_DAYS)


class GitLibraryInput(Strict):
    revision: int = Field(ge=0)
    action: Literal["configure","remove","check"]
    scope: Literal["vault","library","author","query"]
    collection: str | None
    value: str = ""
    remote: str | None = None
    interval_minutes: int = Field(default=DEFAULT_MINUTES,ge=1,le=MAX_MINUTES)


class WaitingLimitInput(Strict):
    revision: int=Field(ge=0)
    max_items: int=Field(ge=1,le=100000)


class WaitingResolveInput(Strict):
    events: list[str]=Field(min_length=1,max_length=100)
    subscription: str|None=None
    revision: int|None=Field(default=None,ge=1)


class ConsumerControlInput(Strict):
    revision: int=Field(ge=1)
    action: str=Field(pattern=r"^(pause|resume|revoke|delete)$")


class ForwardDestination(Strict):
    id: str=Field(pattern=r"^[0-9a-f]{32}$")
    revision: int=Field(ge=1)


class LibraryForwardInput(Strict):
    items: list[LibrarySelection]=Field(min_length=1,max_length=delivery.MAX_FORWARD_DOCUMENTS)
    subscriptions: list[ForwardDestination] | None=Field(default=None,min_length=1,max_length=delivery.MAX_SUBSCRIPTIONS)
    override_filters: bool=Field(default=False,strict=True)


class DeliveryLeaseInput(Strict):
    lease_id: str=Field(pattern=r"^[0-9a-f]{32}$")


class DeliveryAckInput(DeliveryLeaseInput):
    ack_id: str=Field(pattern=r"^[0-9a-f]{32}$")
    event_digest: str=Field(pattern=r"^[0-9a-f]{64}$")
    manifest_digest: str=Field(pattern=r"^[0-9a-f]{64}$")


class ReplyContextInput(Strict):
    revision: int=Field(ge=1,strict=True)


class StagedImageInput(ReplyContextInput):
    image: str=Field(pattern=r"^[0-9a-f]{64}$")


class InboxClassificationFilters(Strict):
    query: str=Field(default="",max_length=4096)
    author: str=Field(default="",max_length=200)
    kind: str=Field(default="",max_length=32)
    tag: str=Field(default="",max_length=512)
    sort: str=Field(default="newest",max_length=32)
    monitored_source: str=Field(default="",max_length=128)


class InboxSelection(ReplyContextInput):
    candidate_id: str=Field(pattern=r"^[0-9a-f]{32}$")


class InboxClassificationInput(Strict):
    request_id: UUID4
    reclassify: bool=False
    filters: InboxClassificationFilters=Field(default_factory=InboxClassificationFilters)
    exclude: list[Annotated[str,Field(pattern=r"^[0-9a-f]{32}$")]]=Field(default_factory=list,max_length=10000)
    selected: list[InboxSelection] | None=Field(default=None,min_length=1,max_length=10000)


class InboxClassificationControl(Strict):
    run_id: UUID4
    action: Literal["pause","resume","end"]


class ClassifierCorrectionInput(Strict):
    actor: str=Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$")
    request_id: str=Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$")
    action: str=Field(max_length=64)
    binding: str=Field(pattern=r"^[0-9a-f]{64}$")


class ClassifierConfigInput(Strict):
    revision: int=Field(ge=0,strict=True)
    config: ClassifierSettings


class ConnectorConfigInput(Strict):
    definition: ScheduleDefinition
    revision: int | None=Field(default=None,ge=1)


class ArchiveRangeInput(Strict):
    continue_history: bool=Field(default=False,strict=True)
    begin: str=Field(min_length=10,max_length=48)
    end: str=Field(min_length=10,max_length=48)
    normal_processing: bool=Field(default=False,strict=True)
    include_replies: bool=Field(strict=True)
    include_reposts: bool=Field(strict=True)


class ConnectorControlInput(Strict):
    verify_freshness: bool=Field(default=False,strict=True)
    archive_options: ArchiveOptions | None=None
    archive_range: ArchiveRangeInput | None=None
    revision: int=Field(ge=1)
    action: str=Field(pattern=r"^(pause|resume|poll|freshness_start|freshness_pause|freshness_resume|freshness_cancel|freshness_retry|freshness_apply|discard_pending|delete|remove_source|archive_update|archive_start|archive_start_range|archive_start_full|archive_start_older|archive_pause|archive_resume|archive_restore|archive_resume_backfill|archive_skip|archive_cancel)$")
    digest: str | None=Field(default=None,pattern=r"^[0-9a-f]{64}$")
    generation: str | None=Field(default=None,pattern=r"^[0-9a-f]{32}$")
    author_url: str | None=Field(default=None,max_length=2048)
    archive_revision: int | None=Field(default=None,ge=1)
    archive_job_id: str | None=Field(default=None,pattern=r"^[0-9a-f]{32}$")


class PollTierInput(Strict):
    generation: str=Field(pattern=r"^[0-9a-f]{32}$")
    author_url: str=Field(min_length=1,max_length=2048)
    started_at: str=Field(min_length=1,max_length=64)
    expected_tier: PollTier
    poll_tier: PollTier


class ArchiveQuotaInput(Strict):
    provider: str=Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    requests_per_hour: int | None=Field(ge=1,le=MAX_HOURLY)
    concurrency: int | None=Field(default=None,ge=1,le=MAX_WORKERS)
    worker_ceiling: int | None=Field(default=None,ge=1,le=MAX_WORKERS)
    first_retry_seconds: int | None=Field(default=None,ge=1,le=MAX_FIRST_RETRY_SECONDS)
    probe_minutes: int | None=Field(default=None,ge=1,le=MAX_PROBE_MINUTES)
    probe_window_minutes: int | None=Field(default=None,ge=1,le=MAX_WINDOW_MINUTES)
    probe_samples: int | None=Field(default=None,ge=1,le=MAX_PROBE_SAMPLES)
    probe_resume_percent: int | None=Field(default=None,ge=1,le=100)
    probe_pause_percent: int | None=Field(default=None,ge=1,le=100)
    plan: str | None=Field(default=None,max_length=32)
    endpoints: dict[str,int | None] | None=None
    share_percent: int=Field(ge=0,le=100)


class SearchInput(Strict):
    references_only: bool=False
    indexed: bool | None = None
    reposts: bool = False
    sort: Literal["default","newest","oldest","captured-newest","captured-oldest","title"] = "default"
    bookmarked: bool = False
    noted: bool = False
    monitored_source: str = Field(default="",pattern=r"^(?:[0-9a-f]{32})?$")
    query: str | None=Field(default=None,max_length=4096)
    topics: list[str]=Field(default_factory=list,max_length=32)
    author: list[str]=Field(default_factory=list,max_length=32)
    tags: list[str]=Field(default_factory=list,max_length=32)
    kind: list[str]=Field(default_factory=list,max_length=32)
    website: str=Field(default="",max_length=253)
    since: str | None=None
    until: str | None=None
    limit: int=Field(default=25,ge=1,le=100)
    offset: int=Field(default=0,ge=0,le=1000000)
    dashboard_previews: bool=False
    tag_origin: Literal["all","manual","automated","semantic"]="all"


class BookmarkInput(Strict):
    bookmarked: bool


_MONITORING_ROUTE=re.compile(r"/api/v2/monitoring/(twitter)/([A-Za-z0-9_]{1,15})")

def unscoped_route(path):
    parsed=urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.fragment or "%" in parsed.path:
        return None
    route=parsed.path
    scoped=re.fullmatch(r"/api/v2/collections/[a-z0-9][a-z0-9_-]{0,63}(/.*)",route)
    return "/api/v2"+scoped[1] if scoped else route


def snapshot_route(method,path):
    # All GET handlers must work on a query-only connection. POST also
    # carries structured queries and in-memory browser session operations.
    if method=="GET":
        return True
    route=unscoped_route(path)
    if method!="POST" or route is None:
        return False
    if re.fullmatch(r"/api/v2/staging/"+HEX+r"/reply-context",route):
        return True
    return route in {
        "/api/v2/capture-lookup","/api/v2/library/search","/api/v2/research/search",
        "/api/v2/index/scope","/api/v2/session","/api/v2/session/logout","/api/v2/navigation-counts",
        "/api/v2/collection-split/preview","/api/v2/research/export","/api/v2/settings/video-purge/plan",
        "/api/v2/library/tags/plan","/api/v2/library/batch-delete-plan","/api/v2/tweet-preview",
        "/api/v2/connectors/author-origin-preview"}


class HttpServer(ThreadingMixIn, HTTPServer):
    request_queue_size=16
    daemon_threads=False
    block_on_close=True

    def __init__(self,address,app,*,dispatch=None):
        self.app=app
        self.dispatch=dispatch
        self.capture_progress=CaptureProgress()
        self._slots=BoundedSemaphore(32)
        bind,port=address
        self.bind=listener_address(None if bind=="127.0.0.1" else bind)
        super().__init__((self.bind,port),Handler)
        self.origin="http://"+authority(self.bind,self.server_port)
        self.authorities={authority(self.bind,self.server_port)}
        if self.bind=="127.0.0.1":
            self.authorities.add(authority("localhost",self.server_port))

    def process_request(self,request,client_address):
        if self.dispatch is None:
            return HTTPServer.process_request(self,request,client_address)
        if not self._slots.acquire(blocking=False):
            # Bound thread count even for stalled clients. No write is queued.
            self.shutdown_request(request)
            return
        try:
            super().process_request(request,client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self,request,client_address):
        try:
            super().process_request_thread(request,client_address)
        finally:
            self._slots.release()

    def verify_request(self,request,client_address):
        return allowed_peer(self.bind,client_address[0])

    def handle_error(self,request,client_address):
        # No credential, locator or payload logging.
        return


class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.0"
    server_version="Docsrc"
    sys_version=""

    @property
    def app(self):
        return getattr(self,"_snapshot_app",self.server.app)

    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self,format,*args):
        return

    def _send(self,code: int,data: bytes,media: str,headers: dict | None=None) -> None:
        if getattr(self,"_defer_response",False):
            self._prepared_response=(code,data,media,headers)
            return
        self.close_connection=True
        self.send_response(code)
        self.send_header("Content-Type",media)
        self.send_header("Content-Length",str(len(data)))
        if hasattr(self,"_request_started"):
            timing=f"app;dur={(time.perf_counter()-self._request_started)*1000:.2f}"
            if hasattr(self,"_writer_wait"):
                timing+=f", writer_queue;dur={self._writer_wait*1000:.2f}"
            self.send_header("Server-Timing",timing)
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy",CSP)
        self.send_header("Cross-Origin-Resource-Policy","same-origin")
        for name,value in (headers or {}).items():
            self.send_header(name,value)
        self.end_headers()
        self.wfile.write(data)

    def _json(self,code: int,value: object,headers: dict | None=None) -> None:
        from docsrc.core.commands import wire_document_fields
        self._send(code,json.dumps(wire_document_fields(value),ensure_ascii=True,separators=(",",":")).encode(),"application/json",headers)

    def _body(self,limit: int=MAX_REQUEST) -> bytes:
        cached=getattr(self,"_buffered_body",None)
        if cached is not None:
            if len(cached)>limit:
                raise HttpError(413,"request exceeds byte budget")
            return cached
        lengths=self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or self.headers.get("Expect") is not None:
            raise HttpError(400,"unsupported request framing")
        if self.headers.get_content_type()!="application/json":
            raise HttpError(415,"JSON body required")
        if len(lengths)!=1 or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0])>10:
            raise HttpError(411,"bounded Content-Length required")
        size=int(lengths[0])
        if size>limit:
            raise HttpError(413,"request exceeds byte budget")
        if size<1:
            raise HttpError(400,"empty request body")
        out=bytearray()
        deadline=time.monotonic()+15
        while len(out)<size:
            if time.monotonic()>deadline:
                raise HttpError(408,"request body deadline exceeded")
            part=self.rfile.read1(min(65536,size-len(out)))
            if not part:
                raise HttpError(400,"incomplete body")
            out.extend(part)
        return bytes(out)

    def _model(self,model):
        try:
            return model.model_validate_json(self._body())
        except ValidationError as exc:
            raise ValueError("invalid request contract") from exc

    def _cookie(self) -> str:
        try:
            cookie=SimpleCookie()
            cookie.load(self.headers.get("Cookie",""))
            return cookie[SESSION_COOKIE].value if SESSION_COOKIE in cookie else ""
        except CookieError:
            return ""

    def _bearer(self):
        headers=self.headers.get_all("Authorization") or []
        if len(headers)!=1 or not headers[0].startswith("Bearer "):
            raise AuthenticationError("bearer credential required")
        return self.app.credentials.authenticate(headers[0][7:])

    def _same_origin(self) -> None:
        if self.headers.get_all("Origin")!=[self.request_origin]:
            raise AuthorizationError("same-origin browser action required")

    def _trusted_client(self):
        """A non-browser or privileged extension may use capture-only APIs.

        Ordinary sites cannot set the non-simple header without a CORS
        preflight, which this server never approves. Reject foreign web
        origins even if a header somehow reaches us. Host and peer checks
        apply independently. This is not authentication of a network peer.
        """
        app=self.app
        if app.authentication!="trusted":
            raise AuthenticationError("credential required")
        if self.headers.get_all("X-Docsrc-Client")!=["1"]:
            raise AuthenticationError("explicit trusted client header required")
        origins=self.headers.get_all("Origin") or []
        if origins and (len(origins)!=1 or not re.fullmatch(r"moz-extension://[a-fA-F0-9-]{36}",origins[0])):
            raise AuthorizationError("trusted capture requires a native client or Firefox extension")
        return app.credentials.trusted_capture()

    def _auth(self,*,owner: bool=False):
        app=self.app
        cookie=self._cookie()
        if self.headers.get("Authorization") is not None:
            if cookie:
                raise AuthenticationError("select bearer or browser session, not both")
            principal=self._bearer()
            if principal.role=="owner":
                raise AuthorizationError("owner HTTP access requires a browser session")
        elif cookie:
            principal,session=app.sessions.authenticate(cookie,credentials=app.credentials)
            if self.command=="POST":
                self._same_origin()
                csrf=self.headers.get_all("X-CSRF-Token") or []
                if len(csrf)!=1 or not secrets.compare_digest(csrf[0],session.csrf):
                    raise HttpError(403,"invalid CSRF token")
        else:
            principal=self._trusted_client()
        if owner and principal.role!="owner":
            raise AuthorizationError("owner access required")
        return principal

    def _delivery_route(self, subscription: str, action: str, post: bool):
        app=self.app
        lib=app.library
        # Separate consumer authority: capture/owner tokens cannot be used as
        # consumer grants. No browser cookies, cross-origin web requests or
        # fallback from a rejected token to trusted mode.
        if self._cookie() or self.headers.get_all("Origin"):
            raise AuthorizationError("consumer delivery is a native-client API")
        headers=self.headers.get_all("Authorization") or []
        if headers and (len(headers)!=1 or not headers[0].startswith("Bearer ")):
            raise AuthenticationError("consumer credential required")
        token=headers[0][7:] if headers else None
        if token is None and self.headers.get_all("X-Docsrc-Client")!=["1"]:
            raise AuthenticationError("explicit trusted client header required")
        def authorize():
            delivery.authorize_consumer(lib.db,subscription,trusted=app.authentication=="trusted",token=token)
        authorize()
        share=(self.headers.get_all("X-Docsrc-Source-Context")==["1"]
               and delivery.shares_sources(lib.db,subscription))
        if action=="capabilities" and not post:
            caps={**delivery.capabilities(lib,subscription),"authentication":app.authentication}
            if share:
                caps["source_directory"]="v1"
            self._json(200,caps)
            return
        if self.headers.get_all("X-Docsrc-Installation")!=[lib.installation.id]:
            raise Conflict("consumer installation identity changed or missing")
        if action=="source-directory" and not post and share:
            directory=delivery.source_directory(lib,subscription)
            if self.headers.get_all("X-Docsrc-Directory-Digest")==[directory["digest"]]:
                directory.pop("items")
            self._json(200,directory)
            return
        if action=="pull" and post:
            self._model(EmptyInput)
            result=yield from delivery.pull_steps(lib,subscription,authorize=authorize)
            if share and (snapshot:=delivery.source_context(lib,subscription,result)):
                result["source_context"]=snapshot
                result["source_context_digest"]=delivery.fingerprint([result["event"]["event_digest"],snapshot])
            self._json(200,result)
            return
        status_match=re.fullmatch(r"events/("+HEX+r")",action)
        if status_match and not post:
            self._json(200,delivery.event_status(lib,subscription,status_match[1],snapshot=True))
            return
        match=re.fullmatch(r"events/("+HEX+r")/(ack|retry)",action)
        if match and post:
            event,operation=match.groups()
            if operation=="ack":
                m=self._model(DeliveryAckInput)
                result=yield from delivery.acknowledge_steps(lib,subscription,event,m.lease_id,m.ack_id,
                    m.event_digest,m.manifest_digest,authorize=authorize)
            else:
                m=self._model(DeliveryLeaseInput)
                result=delivery.retry(lib,subscription,event,m.lease_id)
            self._json(200,result)
            return
        match=re.fullmatch(r"events/("+HEX+r")/artifacts/([0-9]{1,6})",action)
        if match and not post:
            lease=self.headers.get_all("X-Docsrc-Lease") or []
            if len(lease)!=1 or not re.fullmatch(HEX,lease[0]):
                raise AuthorizationError("delivery lease required")
            data=delivery.read_artifact(lib,subscription,match[1],lease[0],int(match[2]),snapshot=True)
            self._send(200,data,"application/octet-stream",{"Content-Disposition":'attachment; filename="artifact.bin"'})
            return
        raise HttpError(404,"unknown delivery route")

    def _network_mutation(self) -> bool:
        if self.command!="POST":
            return False
        route=unscoped_route(self.path)
        # Finish socket I/O on the request thread before any mutation
        # reaches the writer. Route-specific limits still apply to cached bytes.
        if route=="/api/v2/images":
            self._buffered_body=self._body(MAX_IMAGE_REQUEST)
        else:
            self._buffered_body=self._body()
        if route is None:
            return False
        if route=="/api/v2/monitoring/youtube":
            from .monitoring import ChannelMonitoring
            from docsrc.acquisition.author_urls import YOUTUBE_CHANNEL_ID, youtube_channel_locator
            try:
                locator=ChannelMonitoring.model_validate_json(self._buffered_body).locator
                return not YOUTUBE_CHANNEL_ID.fullmatch(youtube_channel_locator(locator))
            except ValueError:
                return False  # Report invalid input after authorization.
        if route=="/api/v2/connectors/configure":
            # Only URL resolution can suspend a configuration command. Keep
            # canonical-ID and ordinary policy changes on the mutation lane.
            try:
                definition=ConnectorConfigInput.model_validate_json(self._buffered_body).definition
                if definition.kind=="youtube":
                    from docsrc.connectors.youtube import CHANNEL_ID,YouTubeSettings
                    config=YouTubeSettings.model_validate(definition.settings,context={"resolve_channel_urls":True})
                    return any(not CHANNEL_ID.fullmatch(channel.channel_id) for channel in config.channels)
            except (ValueError,TypeError):
                pass  # The writer returns the usual authorization/validation error.
            return False
        if route in {"/api/v2/settings/twexapi/balance","/api/v2/staging/classifier-audit/correct"}:
            return True
        if route in {"/api/v2/captures","/api/v2/images"}:
            # Stage-only submissions never invoke a producer.
            try:
                model=json.loads(self._buffered_body)
                if route=="/api/v2/captures":
                    item=model["items"][0]
                    if item.get("youtube_audio_fallback") or (item.get("large_media_override") and item.get("profile_hint")=="youtube"):
                        return True
                    if ((item.get("snapshot") or {}).get("extractor")=="x_article_dom"
                            and item.get("acquisition_policy")=="server_if_allowed"):
                        return True
                stage=(model.get("handling_intent")=="stage" if route.endswith("/images") else
                       model["items"][0].get("handling_intent")=="stage")
                if stage:
                    return False
                if route=="/api/v2/captures":
                    item=model["items"][0]
                    # Supplied representations with no retrieval permission
                    # are packets, not network acquisitions.
                    if (item.get("text") is not None or item.get("snapshot") is not None) and (
                            item.get("acquisition_policy")!="server_if_allowed" and
                            item.get("capture_intent")!="url_only"):
                        return False
            except (ValueError,KeyError,IndexError,TypeError,AttributeError):
                pass
            return True
        if re.fullmatch(r"/api/v2/(library|staging)/"+HEX+r"/article",route):
            return True
        if re.fullmatch(r"/api/v2/staging/"+HEX+r"/image",route):
            return True
        if (re.fullmatch(r"/api/v2/connectors/[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}/actions",route) or
                re.fullmatch(r"/api/v2/staging/"+HEX+r"/actions",route)):
            try:
                action=json.loads(self._buffered_body).get("action")
            except (ValueError,AttributeError):
                return False
            # Forward can prepare an unacquired retained timeline before
            # admission. Its I/O suspension must use the same lane as Save.
            return action in ("poll","acquire","acquire_article","promote","save_tweet","deliver","archive_only","save_and_forward")
        return False

    def _network_lane(self) -> str:
        route=unscoped_route(self.path) or ""
        if route=="/api/v2/captures":
            try:
                if json.loads(self._buffered_body)["items"][0].get("large_media_override") is True:
                    return "manual-media"
            except (KeyError,IndexError,TypeError,ValueError,AttributeError):
                pass
        if route.startswith("/api/v2/connectors/") and route.endswith("/actions"):
            return "poll"
        return "interactive"

    def _route(self):
        hosts=self.headers.get_all("Host") or []
        if len(hosts)!=1 or hosts[0] not in self.server.authorities:
            raise HttpError(400,"unexpected Host")
        # Only the explicitly configured literal authority (or local alias)
        # is accepted; never trust forwarded Host/Origin headers.
        self.request_origin="http://"+hosts[0]
        if len(self.path)>8192 or not self.path.startswith("/") or self.path.startswith("//"):
            raise HttpError(400,"invalid request target")
        parsed=urlsplit(self.path)
        if parsed.scheme or parsed.netloc or parsed.fragment or "%" in parsed.path:
            raise HttpError(400,"invalid request target")
        path=parsed.path
        post=self.command=="POST"
        app=self.app
        lib=app.library
        if not post and path in STATIC_ASSETS:
            if parsed.query:
                raise HttpError(404,"unknown resource")
            asset,media=STATIC_ASSETS[path]
            self._send(200,asset.read_bytes(),media)
            return
        if path=="/api/v2/access" and not post:
            # Public discovery discloses only listener policy, not collections,
            # installation identity, credentials or document state.
            self._json(200,{"authentication":app.authentication})
            return
        if path=="/api/v2/session":
            identity=self.headers.get_all("X-Docsrc-Installation")
            if identity is not None and identity!=[lib.installation.id]:
                raise Conflict("destination installation changed")
            token=self._cookie()
            if post:
                self._same_origin()
                self._body(1024)
                if self.headers.get("Authorization") is None and app.authentication=="trusted":
                    principal=app.credentials.trusted_owner()
                else:
                    principal=self._bearer()
                token,session=app.sessions.start(principal,replace_token=token)
            else:
                principal,session=app.sessions.authenticate(token,credentials=app.credentials,renew=True)
            # Only a still-authorized session can renew. Its opaque cookie and
            # CSRF token stay unchanged; the bearer credential is never stored.
            names=collection_names(lib.db,principal.actor.collections)
            self._json(200,{"csrf":session.csrf,"expires_in":max(0,int(session.expires-time.monotonic())),
                "collections":sorted(principal.actor.collections),"installation_id":lib.installation.id,
                **({"collection_names": names} if names else {}),
                "authentication":app.authentication,
                "session_mode":"trusted" if session.credential_id==TRUSTED_OWNER else "credential"},
                {"Set-Cookie":f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_SECONDS}"})
            return
        if path=="/api/v2/session/logout" and post:
            self._auth(owner=True)
            self._body(1024)
            app.sessions.logout(self._cookie())
            self._json(200,{"status":"signed_out"},{"Set-Cookie":f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})
            return
        consumer_route=re.fullmatch(r"/api/v2/delivery/("+HEX+r")/(.+)",path)
        if consumer_route:
            if parsed.query:
                raise HttpError(404,"unknown delivery route")
            yield from self._delivery_route(consumer_route[1],consumer_route[2],post)
            return
        principal=self._auth()
        actor=principal.actor
        # Clients may bind each operation to the discovered server/actor.
        # The actual POST/receipt GET checks the fence, not merely a probe.
        for name,expected in (("X-Docsrc-Installation",lib.installation.id),
                              ("X-Docsrc-Principal",actor.id)):
            values=self.headers.get_all(name)
            if values is not None and values!=[expected]:
                raise CaptureConflict("capture_destination_changed",
                                      "The server installation or capture credential changed. Check the server in Settings.")
        # Explicit collection paths also bind download links. Unprefixed
        # collection-specific endpoints infer only a single authorized grant.
        scoped=re.fullmatch(r"/api/v2/collections/([a-z0-9][a-z0-9_-]{0,63})(/.*)",path)
        if scoped:
            if scoped[1] not in actor.collections:
                raise AuthorizationError("collection not authorized")
            actor=replace(actor,collections=frozenset({scoped[1]}))
            path="/api/v2"+scoped[2]
        if path.startswith("/api/v2/research/"):
            from . import research
            if principal.role not in {"owner","reader"}:
                raise AuthorizationError("research access requires a reader or owner credential")
            if parsed.query:
                raise HttpError(404,"unknown research route")
            if path=="/api/v2/research/capabilities" and not post:
                self._json(200,research.capabilities(lib,actor))
                return
            if principal.role=="reader" and (not scoped or
                    self.headers.get_all("X-Docsrc-Installation")!=[lib.installation.id] or
                    self.headers.get_all("X-Docsrc-Principal")!=[actor.id]):
                raise AuthorizationError("reader operations require pinned collection and identity")
            collection=select_collection(actor.collections)
            if path=="/api/v2/research/search" and post:
                model=self._model(research.ResearchSearch)
            elif path=="/api/v2/research/export" and post:
                model=self._model(research.ResearchExport)
            else:
                raise HttpError(404,"unknown research route")
            self._send(200,research.response(lib,actor,collection,model),"application/json")
            return
        # A reader cannot access capture receipts, acquisition, staging,
        # dashboard administration or consumer delivery, even in trusted mode.
        if principal.role=="reader":
            raise AuthorizationError("reader credential is research-only")
        if path=="/api/v2/capabilities" and not post:
            from .auth import TRUSTED_CAPTURE
            names=collection_names(lib.db,actor.collections)
            self._json(200,{**capabilities(actor,capture_only=principal.role=="capture",names=names),
                            "installation_id":lib.installation.id,"principal_id":actor.id,
                            "authentication":app.authentication,
                            "author_monitoring":principal.credential_id==TRUSTED_CAPTURE,
                            "youtube_monitoring":principal.credential_id==TRUSTED_CAPTURE,"capture_tags":True})
            return
        if path=="/api/v2/capture-tags" and not post:
            from .auth import TRUSTED_CAPTURE
            if not scoped or parsed.query or self.headers.get_all("X-Docsrc-Installation")!=[lib.installation.id] or self.headers.get_all("X-Docsrc-Principal")!=[actor.id]:
                raise AuthorizationError("tag suggestions require pinned collection and identity")
            collection=select_collection(actor.collections)
            self._json(200,capture_tag_suggestions(lib,actor,collection,
                vocabulary_only=principal.credential_id!=TRUSTED_CAPTURE and principal.role!="owner"))
            return
        if path=="/api/v2/capture-lookup" and post:
            if not scoped or parsed.query or self.headers.get_all("X-Docsrc-Installation")!=[lib.installation.id] or self.headers.get_all("X-Docsrc-Principal")!=[actor.id]:
                raise AuthorizationError("capture lookup requires pinned collection and identity")
            model=CaptureLookup.model_validate_json(self._body(8192))
            from .auth import TRUSTED_CAPTURE
            self._json(200,capture_lookup(lib,actor,select_collection(actor.collections),model.locator,
                trusted_capture=principal.credential_id==TRUSTED_CAPTURE))
            return
        monitoring=_MONITORING_ROUTE.fullmatch(path)
        channel=post and path=="/api/v2/monitoring/youtube"
        if channel or monitoring:
            from .auth import TRUSTED_CAPTURE
            from .monitoring import AuthorEdit, ChannelMonitoring
            if principal.credential_id!=TRUSTED_CAPTURE and principal.role!="owner":
                raise AuthorizationError("author monitoring requires trusted access or an owner session")
            if not scoped or parsed.query or self.headers.get_all("X-Docsrc-Installation")!=[lib.installation.id] or self.headers.get_all("X-Docsrc-Principal")!=[actor.id]:
                raise AuthorizationError("author monitoring requires pinned collection and identity")
            collection=select_collection(actor.collections)
            scheduler=Scheduler(lib)
            if channel:
                request=ChannelMonitoring.model_validate_json(self._body(131072))
                from docsrc.connectors.monitoring import ChannelLookupFailed
                try:
                    result=yield from scheduler.monitoring_channel_steps(actor,collection,request.locator,
                        request.edit.model_dump() if request.edit else None)
                except ChannelLookupFailed as exc:
                    self._json(422,{"detail":str(exc)},{"X-Docsrc-Error":"channel_lookup_failed"})
                    return
            elif post:
                m=AuthorEdit.model_validate_json(self._body(131072))
                result=scheduler.save_monitoring_author(actor,collection,*monitoring.groups(),
                          generation=m.generation,revision=m.revision,account=m.account)
            else:
                result=scheduler.monitoring_author(actor,collection,*monitoring.groups())
            self._json(200,result)
            return
        if path=="/api/v2/tweet-preview" and post:
            collection=select_collection(actor.collections)
            actor.require(collection)
            if not (actor.can_save or actor.can_stage):
                raise AuthorizationError("tweet preview requires capture permission")
            model=self._model(TweetPreviewInput)
            from docsrc.core.obsidian import public_preview
            value=yield IO(lambda:public_preview(model.locator,media=model.media))
            self._json(200,value)
            return
        if path in {"/api/v2/captures","/api/v2/images"} and post:
            revisions=self.headers.get_all("X-Docsrc-Capture-Contract")
            if path.endswith("/captures") and revisions is not None and revisions!=[str(CAPTURE_CONTRACT_REVISION)]:
                self._json(409,{"detail":"Incompatible capture contract.",**capture_contract()},
                           {"X-Docsrc-Error":"capture_contract_mismatch"})
                return
            body=self._body(MAX_IMAGE_REQUEST if path.endswith("/images") else MAX_REQUEST)
            try:
                result=yield from submit_steps(lib,actor,body,image=path.endswith("/images"),progress=self.server.capture_progress)
            except delivery.WaitingCapacity as exc:
                self._json(429,{"detail":str(exc)},{"X-Docsrc-Error":"waiting_capacity_exceeded"})
                return
            except TweetUnavailable:
                self._json(422,{"detail":"Docsrc could not retrieve this X post. Retry when the post is available, or capture the visible page in Firefox."},
                           {"X-Docsrc-Error":"capture_source_unavailable"})
                return
            self._json(202,result)
            return
        match=re.fullmatch(r"/api/v2/captures/(by-request/)?([0-9a-fA-F-]{36})",path)
        if match and not post:
            binding=self.headers.get_all("X-Docsrc-Capture-Binding")
            if binding is not None and (not match[1] or len(binding)!=1 or not re.fullmatch(r"[0-9a-f]{64}",binding[0])):
                raise HttpError(400,"invalid capture binding")
            if parsed.query=="progress=1" and match[1]:
                if not binding:
                    raise HttpError(400,"capture progress requires an exact request binding")
                snapshot=self.server.capture_progress.snapshot(actor,match[2],binding[0])
                self._json(200,snapshot,{"X-Docsrc-Capture-Binding":binding[0]})
                return
            result=capture_status(lib,actor,match[2],binding=binding[0] if binding else None)
            if result is None:
                raise HttpError(404,"unknown capture")
            item=result["items"][0]
            if (binding and item["processing_state"]=="needs_reconciliation" and item["reason_code"]=="not_finalized"
                    and item["handling_intent"] in {"forward","save_and_forward"}):
                if self.server.capture_progress.snapshot(actor,match[2],binding[0])["phase"]:
                    item["reason_code"]="capture_in_progress"
                else:
                    item["retryable"]=True
            self._json(200,result,{"X-Docsrc-Capture-Binding":binding[0]} if binding else None)
            return
        if principal.role!="owner":
            raise AuthorizationError("owner access required")
        if path=="/api/v2/settings/twexapi/balance" and post and not scoped and not parsed.query:
            self._model(EmptyInput)
            self._json(200,(yield from Scheduler(lib).check_balance_steps(actor)))
            return
        if path=="/api/v2/settings/credentials" and not scoped and not parsed.query:
            from . import provider_credentials
            state=lib.installation.state
            if post:
                change=self._model(provider_credentials.CredentialChange)
                try:
                    provider_credentials.update(state,change)
                except UnicodeError:
                    raise HttpError(422,"Use a valid UTF-8 credential file.") from None
                except ValueError as exc:
                    raise HttpError(422,str(exc)) from None
                self._json(200,{"ok":True})
            else:
                self._json(200,provider_credentials.inventory(state))
            return
        if path=="/api/v2/settings/manual-media" and post and not scoped and not parsed.query:
            limits=self._model(manual_media.ManualMedia)
            if "tweet_title_chars" not in limits.model_fields_set:
                limits=limits.model_copy(update={"tweet_title_chars":manual_media.configured().tweet_title_chars})
            limits.save()
            self._json(200,limits.settings())
            return
        if path=="/api/v2/settings/git-library" and not scoped and not parsed.query:
            if post:
                change=self._model(GitLibraryInput)
                if change.scope=="vault":
                    if change.collection is not None:
                        raise HttpError(422,"Choose one collection or the entire Library.")
                elif change.collection not in actor.collections:
                    raise AuthorizationError("collection not authorized")
                if bool(change.value.strip()) != (change.scope in ("author","query")):
                    raise HttpError(422,"Check the author key or Library search.")
                try:
                    app.git_backups.change(lib,change.collection,change.value if change.scope=="author" else None,
                        change.action,query=change.value if change.scope=="query" else "",remote=change.remote,
                        interval_minutes=change.interval_minutes,revision=change.revision)
                except PublishError as exc:
                    raise HttpError(422,str(exc)) from None
            self._json(200,app.git_backups.status(lib.installation.state))
            return
        if path=="/api/v2/settings/server-transfers" and not scoped and not parsed.query:
            state=lib.installation.state
            if post:
                model=self._model(ServerTransferRetentionInput)
                data=server_transfer.set_retention(state,model.retention_days,revision=model.revision)
            else:
                if hasattr(self,"_snapshot_app"):
                    lib.db.rollback()  # Release the authorization snapshot before walking files.
                data=server_transfer.transfer_storage(state,lib.installation.id)
            self._json(200,data)
            return
        # Installation-wide model metadata is owner-only, independent of
        # the selected collection, and never sends any source to a provider.
        if path=="/api/v2/models/codex" and not scoped and not post:
            if parsed.query:
                raise HttpError(404,"unknown model catalog route")
            from dardatech_platform.codex_catalog import model_catalog
            self._json(200,model_catalog())
            return
        # Installation-level collection administration is owner-only.
        if path=="/api/v2/collections" and not scoped:
            if post and not parsed.query:
                model = self._model(CollectionInput)
                ident = create_named_collection(lib.db,model.display_name,library=lib.installation.library,
                                                request_id=model.request_id)
                self._json(200,{"id":ident})
            elif not post and parsed.query=="view=inventory":
                self._json(200,{"items":collection_inventory(lib,actor)})
            elif not post and not parsed.query:
                names=collection_names(lib.db,actor.collections)
                self._json(200,{"items":sorted(actor.collections), **({"collection_names": names} if names else {})})
            else:
                raise HttpError(404,"unknown collection route")
            return
        collection=select_collection(actor.collections)
        actor=replace(actor,collections=frozenset({collection}))
        match=re.fullmatch(r"/api/v2/prompt-filters/(library|staging)(/stop)?",path)
        if match and scoped:
            from .prompt_filters import Start, Stop
            if app.inbox_classifications is None:
                raise HttpError(503,"Prompt filtering requires the running Docsrc service.")
            jobs=app.inbox_classifications.filters
            area=match[1]
            if post and not parsed.query:
                self._json(202,{"run":jobs.submit(actor,collection,area,self._model(Stop if match[2] else Start))})
            elif not post and not match[2]:
                q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=4)
                if not q:
                    self._json(200,jobs.status(lib,actor,collection,area))
                elif ({"run_id","label"}<=q.keys() and not set(q)-{"run_id","label","offset","refs"}
                      and all(len(v)==1 for v in q.values())):
                    self._json(200,jobs.results(lib,actor,collection,area,q["run_id"][0],q["label"][0],
                                                int(q.get("offset",["0"])[0]),q.get("refs")==["1"]))
                else:
                    raise ValueError("Invalid filter results query.")
            else:
                raise HttpError(404,"Unknown prompt filter route")
            return
        if path in {"/api/v2/saved-searches","/api/v2/saved-prompts"} and scoped and not parsed.query:
            from .saved_searches import Save, SavePrompts, preferences
            prompts=path.endswith("/saved-prompts")
            update=self._model(SavePrompts if prompts else Save) if post else None
            self._json(200,preferences(lib,actor,collection,update,prompts=prompts))
            return
        if path == "/api/v2/delete" and scoped and post and not parsed.query:
            model = self._model(CollectionDeleteInput)
            try:
                delete_empty_collection(lib,actor,collection,revision=model.revision)
            except CollectionDeleteBlocked as exc:
                raise HttpError(409,str(exc)) from exc
            self._json(200,{"id":collection,"status":"deleted"})
            return
        if path == "/api/v2/name" and scoped and not parsed.query:
            if post:
                model = self._model(CollectionNameInput)
                self._json(200,rename_collection(lib.db,actor,collection,model.display_name,expected_revision=model.revision))
            else:
                self._json(200,collection_name(lib.db,actor,collection))
            return
        if path == "/api/v2/collection-split/preview" and scoped and post and not parsed.query:
            from docsrc.core.collection_split import preview

            model = self._model(CollectionSplitInput)
            result = preview(lib, actor, collection, include_native=model.include_native,
                             include_legacy=model.include_legacy, authors=tuple(model.authors), new_name=model.new_name,
                             server_transfer=model.server_transfer, vault_folder=model.vault_folder)
            result["state_directory"] = str(lib.installation.state)
            self._json(200, result)
            return
        # Owner endpoints are typed commands, not access to paths or shell.
        if path == "/api/v2/sources" and not post and not parsed.query:
            from docsrc.core.source_directory import list_sources
            self._json(200, list_sources(lib.db, actor, collection))
            return
        if path == "/api/v2/sources/library-authors" and not post:
            from docsrc.core.source_directory import library_authors
            query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=2)
            if set(query) - {"query", "offset"} or any(len(values) != 1 for values in query.values()):
                raise ValueError("invalid library author search")
            self._json(200, library_authors(lib.db, actor, collection, query.get("query", [""])[0],
                                            int(query.get("offset", ["0"])[0])))
            return
        if path == "/api/v2/sources/profiles" and not post:
            from docsrc.core.source_directory import list_sources
            directory=list_sources(lib.db,actor,collection)
            query = parse_qs(parsed.query, keep_blank_values=True)
            if query and (set(query) != {"platform"} or query["platform"] not in (["twitter"], ["rss"], ["youtube"], ["substack"])):
                raise HttpError(400, "invalid source profile platform")
            self._json(200,app.source_profiles.profiles(collection,directory,db=lib.db,platform=query.get("platform",[None])[0]))
            return
        if path.startswith("/api/v2/sources/") and post and not parsed.query:
            from docsrc.core import source_directory as directory
            actions = {"edit": (directory.EditInput, directory.edit),
                       "delete": (directory.DeleteInput, directory.delete),
                       "merge": (directory.MergeInput, directory.merge),
                       "separate": (directory.SeparateInput, directory.separate),
                       "rename-category": (directory.RenameCategoryInput, directory.rename_category),
                       "add-library-author": (directory.AddLibraryAuthorInput, directory.add_library_author)}
            action = actions.get(path.removeprefix("/api/v2/sources/"))
            if action is None:
                raise HttpError(404, "unknown source directory route")
            model, command = action
            try:
                result = command(lib.db, actor, collection, self._model(model))
            except directory.SourceDeleteBlocked as exc:
                raise HttpError(409, str(exc)) from exc
            self._json(200, result)
            return
        if path.startswith("/api/v2/index/"):
            from . import semantic as index
            action=path.removeprefix("/api/v2/index/")
            if parsed.query and (post or action not in {"authors","dossiers","reviews","author-review","activity"}):
                raise HttpError(404,"unknown indexing route")
            if not post:
                if action=="status":
                    value=index.status(lib,actor,collection,app.semantic_scheduler)
                elif action=="activity":
                    from docsrc.core.overview import indexing_activity, indexing_activity_periods
                    q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=1)
                    if set(q)-{"days"} or any(len(v)!=1 for v in q.values()):
                        raise ValueError("invalid indexing activity period")
                    days=q.get("days",["1"])[0]
                    value=({"periods":indexing_activity_periods(lib,actor,collection)} if days=="all"
                           else indexing_activity(lib,actor,collection,days=int(days)))
                elif action=="topics":
                    value=index.topics(lib,actor,collection)
                elif action in {"authors","dossiers"}:
                    q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
                    if set(q)-{"limit","offset"} or any(len(v)!=1 for v in q.values()):
                        raise ValueError("invalid index page")
                    params={"limit":int(q.get("limit",["50"])[0]),"offset":int(q.get("offset",["0"])[0])}
                    value=(index.authors(lib,actor,collection,**params) if action=="authors"
                           else index.semantic_dossiers.status(lib,actor,collection,**params))
                elif action=="author-review":
                    q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=4)
                    if set(q)-{"limit","offset","view","query"} or any(len(v)!=1 for v in q.values()):
                        raise ValueError("invalid author review page")
                    value=index.author_aliases.review(lib,actor,collection,limit=int(q.get("limit",["25"])[0]),
                        offset=int(q.get("offset",["0"])[0]),view=q.get("view",["unresolved"])[0],
                        query=q.get("query",[""])[0])
                elif action=="reviews":
                    q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=5)
                    if set(q)-{"limit","offset","pending","query","reindex"} or any(len(v)!=1 for v in q.values()):
                        raise ValueError("invalid review page")
                    pending=q.get("pending",["1"])[0]
                    reindex=q.get("reindex",["0"])[0]
                    if pending not in {"0","1"} or reindex not in {"0","1"}:
                        raise ValueError("invalid review filter")
                    value=index.semantic_review.documents(lib,actor,collection,pending=pending=="1",reindex_only=reindex=="1",
                        query=q.get("query",[""])[0],limit=int(q.get("limit",["20"])[0]),
                        offset=int(q.get("offset",["0"])[0]))
                elif re.fullmatch("reindex-history/"+HEX,action):
                    value=index.semantic_review.reindex_history(lib,actor,collection,action.split("/")[1])
                elif action=="proposals":
                    value=index.semantic_consolidation.proposals(lib,actor,collection)
                elif re.fullmatch("dossiers/"+HEX,action):
                    value=index.dossier_detail(lib,actor,collection,action.split("/")[1])
                else:
                    raise HttpError(404,"unknown indexing route")
            else:
                if action=="schedule":
                    value=index.configure(lib,actor,collection,self._model(index.ScheduleInput))
                elif action=="control":
                    value=index.control(lib,actor,collection,self._model(index.ControlInput))
                elif action=="scope":
                    value=index.Catalog(lib).indexing_scope(actor,self._model(index.ScopeInput).selection(),collection)
                elif action=="stop-run":
                    if app.semantic_scheduler is None:
                        raise Conflict("semantic worker not available")
                    m=self._model(index.StopRunInput)
                    value=app.semantic_scheduler.stop_manual(actor,collection,m.run_id,cancel_current=m.cancel_current)
                elif action in {"build","reindex","consolidate","dossier"}:
                    model={"build":index.BuildInput,"reindex":index.ReindexInput,
                           "consolidate":index.ModelInput,"dossier":index.DossierInput}[action]
                    value=index.start(app.semantic_scheduler,actor,collection,
                        "classify" if action=="build" else action,self._model(model))
                elif action=="cancel":
                    value=index.cancel(lib,actor,collection,self._model(index.CancelInput))
                elif action=="proposal":
                    m=self._model(index.ProposalInput)
                    value=index.semantic_consolidation.apply(lib,actor,collection,m.proposal_id,m.digest,
                        discard=m.action=="discard")
                elif action=="review-mode":
                    m=self._model(index.ReviewModeInput)
                    value=index.semantic_review.configure(lib,actor,collection,m.revision,m.mode)
                elif action=="review-topic":
                    m=self._model(index.ReviewTopicInput)
                    value=index.semantic_review.resolve_topic(lib,actor,collection,**m.model_dump())
                elif action=="seed-topics":
                    m=self._model(index.SeedTopicsInput)
                    try:
                        value=index.semantic_review.seed_topics(lib,actor,collection,m.revision,m.paths)
                    except index.semantic_review.SeedTopicsError as exc:
                        raise HttpError(422,str(exc)) from None
                elif action=="review-documents":
                    m=self._model(index.ReviewDocumentsInput)
                    value=index.semantic_review.save_documents(lib,actor,collection,m.revision,
                        [edit.model_dump(exclude_none=True) for edit in m.edits])
                elif action=="publish":
                    value=index.semantic_pipeline.publish_pending(lib,actor,collection,limit=self._model(index.PublishInput).limit)
                elif action=="author-merge":
                    run=app.semantic_scheduler.manual_status(actor,collection) if app.semantic_scheduler else None
                    if run and run["state"] in {"running","stopping"}:
                        raise Conflict("stop the current indexing run before changing author groups")
                    m=self._model(index.AuthorMergeInput)
                    value=index.author_aliases.resolve(lib,actor,collection,**m.model_dump())
                elif action=="views":
                    self._model(EmptyInput)
                    lib.recover()
                    value=index.author_views.refresh(lib,collection,enable=True,refresh_notes=True)
                else:
                    raise HttpError(404,"unknown indexing route")
            self._json(200,value)
            return
        if path=="/api/v2/consumers":
            if post:
                m=self._model(ConsumerInput)
                self._json(200,delivery.create_subscription(lib,actor,collection,m.name,m.backfill,
                    filter=m.filter,max_age_seconds=m.max_age_seconds,horizon_seconds=m.horizon_seconds,
                    share_source_metadata=m.share_source_metadata))
            else:
                self._json(200,{"items":delivery.list_subscriptions(lib,actor,collection),"listener_origin":self.request_origin})
            return
        if path=="/api/v2/consumers/retention":
            from docsrc.core import transient
            if post:
                m=self._model(RetentionInput)
                self._json(200,transient.configure(lib,actor,collection,m.revision,m.grace_seconds,m.recovery_seconds))
            else:
                self._json(200,transient.retention(lib.db,collection))
            return
        if path=="/api/v2/consumers/waiting" and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
            if set(q)-{"limit","offset"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid waiting forwards query")
            self._json(200,delivery.list_waiting(lib,actor,collection,
                limit=int(q.get("limit",["50"])[0]),offset=int(q.get("offset",["0"])[0])))
            return
        if path=="/api/v2/consumers/waiting/settings" and post:
            m=self._model(WaitingLimitInput)
            self._json(200,delivery.configure_waiting(lib,actor,collection,m.revision,m.max_items))
            return
        if path=="/api/v2/consumers/waiting/actions" and post:
            m=self._model(WaitingResolveInput)
            self._json(200,delivery.resolve_waiting(lib,actor,collection,tuple(m.events),
                subscription=m.subscription,revision=m.revision))
            return
        if path=="/api/v2/consumers/audit" and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=5)
            if set(q)-{"days","subscription","outcome","limit","offset"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid consumer audit query")
            self._json(200,delivery.delivery_audit(lib,actor,collection,days=int(q.get("days",["7"])[0]),
                subscription=q.get("subscription",[None])[0],outcome=q.get("outcome",["all"])[0],
                limit=int(q.get("limit",["25"])[0]),offset=int(q.get("offset",["0"])[0])))
            return
        consumer_token=re.fullmatch(r"/api/v2/consumers/("+HEX+r")/token",path)
        if consumer_token and post:
            self._model(EmptyInput)
            self._json(200,delivery.issue_token(lib,actor,collection,consumer_token[1]))
            return
        consumer_settings=re.fullmatch(r"/api/v2/consumers/("+HEX+r")/settings",path)
        if consumer_settings and post:
            m=self._model(ConsumerSettingsInput)
            self._json(200,delivery.configure_subscription(lib,actor,collection,consumer_settings[1],m.revision,
                filter=m.filter,max_age_seconds=m.max_age_seconds,horizon_seconds=m.horizon_seconds,
                share_source_metadata=m.share_source_metadata))
            return
        consumer_control=re.fullmatch(r"/api/v2/consumers/("+HEX+r")/actions",path)
        if consumer_control and post:
            m=self._model(ConsumerControlInput)
            if m.action=="delete":
                self._json(200,delivery.delete_subscription(lib,actor,collection,consumer_control[1],m.revision))
            else:
                self._json(200,delivery.control_subscription(lib,actor,collection,consumer_control[1],m.revision,m.action))
            return
        if path=="/api/v2/captures" and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
            if set(q)-{"limit","offset"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid capture page")
            limit=int(q.get("limit",["25"])[0]);offset=int(q.get("offset",["0"])[0])
            if not 1<=limit<=50 or not 0<=offset<=1000000:
                raise ValueError("invalid capture page")
            rows=lib.db.execute("""SELECT actor,capture_id FROM capture_requests WHERE collection=?
                ORDER BY received_at DESC,capture_id LIMIT ? OFFSET ?""",(collection,limit+1,offset)).fetchall()
            receipts=[]
            for r in rows[:limit]:
                receipt=capture_status(lib,Actor(r["actor"],frozenset({collection})),r["capture_id"],collection)
                if receipt is None:
                    continue
                # Owner-only receipt presentation. Do not change CaptureStatus/v2
                # for native/extension clients or expose content through their grants.
                item=receipt["items"][0]
                display={}
                if item["reference_state"]=="saved" and item["native_commit_verified"] and item["source_version_id"]:
                    version=item["source_version_id"].replace("-","")
                    source=lib.db.execute("""SELECT s.id,v.metadata FROM versions v JOIN documents s ON s.id=v.document_id
                        WHERE s.collection=? AND s.visibility='active' AND v.id=?""",(collection,version)).fetchone()
                    if source is not None:
                        display.update(document_id=source["id"],version_id=version,title=json.loads(source["metadata"])["title"])
                elif item["reference_state"] in ("staged","not_saved"):
                    candidate=lib.db.execute("""SELECT s.* FROM stage_candidates s JOIN stage_requests r ON
                        (r.candidate_id,r.collection)=(s.id,s.collection) JOIN capture_requests c ON
                        (c.actor,c.collection,c.core_id)=(r.actor,r.collection,r.id)
                        WHERE c.actor=? AND c.collection=? AND c.capture_id=?""",
                        (r["actor"],collection,r["capture_id"])).fetchone()
                    if candidate is not None:
                        display.update(candidate_id=candidate["id"],stage_state=Staging(lib)._public_state(candidate),stage_retrieval=candidate["retrieval"])
                        if item["payload_available"] and candidate["state"] in {"inbox","filtered"}:
                            summary=Staging(lib)._summary(candidate)
                            outputs=summary.get("outputs",[])
                            supplied=summary.get("input",{})
                            display["title"]=(outputs[0]["metadata"]["title"] if outputs else
                                              supplied.get("locator") or (supplied.get("file") or {}).get("name"))
                receipts.append({**receipt,"dashboard":display})
            self._json(200,{"items":receipts,"next_offset":offset+limit if len(rows)>limit else None})
            return
        if path=="/api/v2/connectors/author-origin-preview" and post:
            model=self._model(OriginPreviewInput)
            from docsrc.core.follow_context import fetch_followed_post
            value=yield IO(lambda:fetch_followed_post(model.locator))
            self._json(200,value.model_dump(mode="json"))
            return
        scheduler=Scheduler(lib,live_polls=getattr(app,"live_polls",None))
        def with_live_polls(item):
            runs=scheduler.live_polls.view(collection,item["generation"])
            ref=self.headers.get("X-Docsrc-Source")
            source_runs=[]
            if ref and any(member.get("source_ref")==ref for member in item.get("authors") or ()):
                source_runs=scheduler.live_polls.source_view(collection,item["generation"],ref)
            if item["definition"]["kind"]=="substack":
                from docsrc.connectors.substack import SubstackCookieDiagnostics
                diagnostics=SubstackCookieDiagnostics(lib.installation.state)
                runs=[current for run in runs if (current:=diagnostics.current(run)) is not None]
                source_runs=[current for run in source_runs if (current:=diagnostics.current(run)) is not None]
            return {**item,"live_polls":runs,"source_runs":source_runs,"history_limit":scheduler.live_polls.limit}

        def connector_items():
            return [with_live_polls(item) for item in scheduler.list(actor)]
        def connector_heartbeat():
            configured = lib.db.execute("SELECT 1 FROM connector_instances WHERE collection=? LIMIT 1",
                                        (collection,)).fetchone()
            return app.connector_heartbeat.view(empty_collection=configured is None)
        if path=="/api/v2/connectors/substack/session-check" and not post:
            from docsrc.acquisition.substack import check_session_cookie
            from docsrc.connectors.substack import SubstackSettings, publication_feed

            query=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=1)
            if set(query)!={"source"} or len(query["source"])!=1:
                raise HttpError(400,"Select a configured Substack publication.")
            endpoint=publication_feed(query["source"][0])
            row=lib.db.execute("""SELECT json_extract(definition,'$.settings') FROM connector_instances
                WHERE collection=? AND json_extract(definition,'$.kind')='substack'""",(collection,)).fetchone()
            if row is None or not any(feed.endpoint==endpoint and feed.acquisition=="subscriber"
                                      for feed in SubstackSettings.model_validate_json(row[0]).feeds):
                raise HttpError(404,"Subscriber retrieval is not configured for this publication in the selected collection.")
            self._json(200,check_session_cookie(urlsplit(endpoint).netloc,installation_state=lib.installation.state))
            return
        if path=="/api/v2/connectors/classifier":
            if post:
                m=self._model(ClassifierConfigInput)
                self._json(200,admission_classifier.configure(lib,actor,collection,m.revision,m.config))
            else:
                self._json(200,admission_classifier.status(lib,actor,collection))
            return
        if path=="/api/v2/connectors/archive-quota" and post:
            from docsrc.connectors import archive
            scheduler._owner(actor,collection)
            m=self._model(ArchiveQuotaInput)
            self._json(200,archive.set_quota(lib.db,m.provider,scheduler.clock(),m.requests_per_hour,m.share_percent,
                                               concurrency=m.concurrency,endpoints=m.endpoints,worker_ceiling=m.worker_ceiling,plan=m.plan,
                                               first_retry_seconds=m.first_retry_seconds,probe_minutes=m.probe_minutes,
                                               probe_window_minutes=m.probe_window_minutes,probe_samples=m.probe_samples,
                                               probe_resume_percent=m.probe_resume_percent,probe_pause_percent=m.probe_pause_percent))
            return
        if path=="/api/v2/connectors" and not post:
            from docsrc.core.source_directory import source_choices, endpoint_profiles
            from docsrc.connectors import archive
            from docsrc.acquisition import twex
            self._json(200,{"twexapi_ready":twex.configured(lib.installation.state),
                            "archive_quotas":[archive.quota_view(lib.db,p,scheduler.clock()) for p in sorted(archive.QUOTA_PROVIDERS)],
                            "profiles":endpoint_profiles(lib.db,collection),
                            "items":connector_items(),"kinds":scheduler.catalogue(),"source_choices":source_choices(lib.db,collection),
                            "classifier":admission_classifier.status(lib,actor,collection),
                            "scheduler":connector_heartbeat()})
            return
        if path=="/api/v2/connectors/activity" and not post:
            from docsrc.core.overview import connector_activity, connector_activity_periods
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=1)
            if set(q)-{"days"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid activity period")
            value=q.get("days",["1"])[0]
            if value=="all":
                pulse={"periods":connector_activity_periods(lib,actor,collection)}
            else:
                pulse=connector_activity(lib,actor,collection,days=value if value=="lifetime" else int(value))
            self._json(200,pulse)
            return
        if path in ("/api/v2/connectors/twitter/debug","/api/v2/connectors/twitter/timeline") and not post:
            from docsrc.connectors.twitter_debug import author_debug
            from docsrc.connectors.twitter_timeline import author_timeline
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=3)
            if set(q)!={"generation","source_ref","started_at"} or any(len(v)!=1 or not v[0] for v in q.values()):
                raise ValueError("invalid author debug scope")
            scope={k:v[0] for k,v in q.items()}
            if path.endswith("/timeline"):
                self._json(200,author_timeline(scheduler,actor,collection,**scope))
                return
            snapshot=author_debug(scheduler,actor,collection,**scope)
            snapshot["scheduler"]=connector_heartbeat()
            self._json(200,snapshot)
            return
        if path=="/api/v2/connectors/status" and not post:
            from docsrc.core.source_directory import source_choices, endpoint_profiles
            from docsrc.connectors import archive
            from docsrc.acquisition import twex
            self._json(200,{"twexapi_ready":twex.configured(lib.installation.state),
                            "archive_quotas":[archive.quota_view(lib.db,p,scheduler.clock()) for p in sorted(archive.QUOTA_PROVIDERS)],
                            "profiles":endpoint_profiles(lib.db,collection),
                            "items":connector_items(),"source_choices":source_choices(lib.db,collection),"scheduler":connector_heartbeat(),
                            "classifier":admission_classifier.status(lib,actor,collection)})
            return
        if path=="/api/v2/connectors/configure" and post:
            m=self._model(ConnectorConfigInput)
            if "collection" in m.definition.model_fields_set and m.definition.collection!=collection:
                raise AuthorizationError("connector destination conflicts with scope")
            definition=m.definition.model_copy(update={"collection":collection})
            result=yield from scheduler.configure_steps(actor,definition,expected_revision=m.revision)
            self._json(200,with_live_polls(result))
            return
        if path=="/api/v2/connectors/twitter/poll-tier" and post:
            m=self._model(PollTierInput)
            try:
                result=scheduler.set_poll_tier(actor,collection,m.author_url,m.poll_tier,
                    generation=m.generation,started_at=m.started_at,expected_tier=m.expected_tier)
            except PollTierConflict as exc:
                raise HttpError(409,str(exc)) from exc
            self._json(200,with_live_polls(result))
            return
        match=re.fullmatch(r"/api/v2/connectors/([A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127})/actions",path)
        if match and post:
            m=self._model(ConnectorControlInput)
            if m.action.startswith("freshness_"):
                from docsrc.connectors import twitter_bulk
                if not m.generation or not m.digest or m.verify_freshness or m.author_url or m.archive_options or m.archive_range:
                    raise ValueError("Expected a confirmed freshness operation.")
                result=twitter_bulk.control(scheduler,actor,match[1],m)
                self._json(200,with_live_polls(result))
                return
            if m.verify_freshness and (m.action!="poll" or not m.author_url or not m.generation):
                raise ValueError("Select an X author and generation to verify freshness.")
            if m.archive_options is not None and m.action not in ("archive_start","archive_start_full","archive_update","archive_resume"):
                raise ValueError("Archive settings require a regular archive.")
            if (m.archive_range is not None)!=(m.action=="archive_start_range"):
                raise ValueError("Supply dates only when starting a range archive.")
            if m.action.startswith("archive_"):
                if m.author_url is None or m.generation is None or m.digest is not None:
                    raise ValueError("Archive actions require a source and connector generation.")
                result=scheduler.archives.control(actor,match[1],m.author_url,m.action,m.revision,m.generation,
                                                  m.archive_revision,m.archive_job_id,
                                                  archive_options=m.archive_options,
                                                  archive_range=m.archive_range.model_dump() if m.archive_range else None)
                self._json(200,with_live_polls(result))
                return
            if m.author_url is not None and m.action not in {"poll","remove_source"}:
                raise ValueError("source selector applies only to polling or removal")
            if m.archive_revision is not None or m.archive_job_id is not None:
                raise ValueError("Archive identity applies only to archive actions.")
            if m.action=="poll":
                dispatch=self.server.dispatch
                mutate=dispatch.mutate if dispatch is not None else lambda work:work()
                # Manual and automatic backfill share the writer's lookahead registrations.
                scheduler=getattr(app,"connector_scheduler",None) or scheduler
                result=yield from scheduler.poll_steps(actor,match[1],expected_revision=m.revision,expected_generation=m.generation,
                                      author_url=m.author_url,mutate=mutate,verify=m.verify_freshness)
            elif m.action=="discard_pending":
                if m.digest is None:
                    raise ValueError("batch confirmation digest required")
                result=scheduler.discard_pending(actor,match[1],m.revision,m.digest)
            elif m.action in {"delete","remove_source"}:
                if m.generation is None:
                    raise ValueError("connector generation required for deletion")
                if m.action=="remove_source":
                    if not m.author_url:
                        raise ValueError("source required for removal")
                    result=scheduler.remove_source(actor,match[1],m.revision,m.generation,m.author_url)
                else:
                    result=scheduler.delete(actor,match[1],m.revision,m.generation)
                if result.get("deleted"):
                    if self.server.dispatch is not None:
                        self.server.dispatch.cancel_connector(m.generation)
                    if not lib.db.execute("SELECT 1 FROM connector_instances LIMIT 1").fetchone():
                        app.connector_heartbeat.pause()
            else:
                try:
                    result=scheduler.control(actor,match[1],m.revision,enabled=m.action=="resume",
                                             expected_generation=m.generation)
                except Conflict as exc:
                    if lib.db.execute("SELECT 1 FROM collection_transfers WHERE collection=? AND state='incoming'",
                                      (collection,)).fetchone():
                        detail="Activate this incoming collection with its transfer approval before resuming connectors."
                    else:
                        detail="Connector state changed. The connector status will refresh. Try the action again."
                    raise HttpError(409, detail) from exc
            self._json(200,result if result.get("deleted") else with_live_polls(result))
            return
        if path=="/api/v2/navigation-counts":
            options=self._model(NavigationCountsInput) if post else NavigationCountsInput()
            counts: dict[str,object]={**navigation_counts(lib,actor,collection,pending_discards=options.pending_discards)}
            if options.include_library_sequence:
                counts["library_sequence"]=library_sequence(lib,collection)
            if options.staging_view is not None:
                counts["staging_snapshot"]=staging_snapshot(lib,collection,options.staging_view)
            if options.library_delivery:
                catalog=Catalog(lib)
                counts["library_delivery"]={document:catalog.dashboard_state(collection,document)["forwarding_state"]
                                            for document in dict.fromkeys(options.library_delivery)}
            if options.staging_delivery:
                counts["staging_delivery"]={candidate:delivery.candidate_delivery_counts(lib.db,collection,candidate)
                                            for candidate in dict.fromkeys(options.staging_delivery)}
            self._json(200,counts)
            return
        if path=="/api/v2/tool-health" and not parsed.query:
            if post:
                self._model(EmptyInput)
            self._json(200,app.tool_health.view(refresh=post))
            return
        if path=="/api/v2/overview" and not post:
            from docsrc.core.overview import activity, activity_periods
            from docsrc.core.semantic_registry import SemanticRegistry
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
            if set(q)-{"days","intake"} or any(len(v)!=1 for v in q.values()) or q.get("intake",["lifetime"])!=["lifetime"]:
                raise ValueError("invalid overview period")
            days=q.get("days",["1"])[0]
            if days=="all" and "intake" in q:
                raise ValueError("invalid overview period")
            health=status(lib,actor,collection)
            index=SemanticRegistry(lib.db).status(actor,collection)
            catalog=Catalog(lib)
            index.update(catalog_missing=catalog.missing_count(actor,collection),
                         manual_run=app.semantic_scheduler.manual_status(actor,collection) if app.semantic_scheduler else None)
            self._json(200,{**health,"tool_health":app.tool_health.view(),"scheduler":"enabled" if health["enabled_connectors"] else "idle",
                            "delivery":"configured" if health["consumer_subscriptions"] else "not_configured",
                            "scheduler_status":connector_heartbeat(),
                            **(activity_periods(lib,actor,collection) if days=="all" else
                               {"activity":activity(lib,actor,collection,days=int(days),lifetime_intake="intake" in q)}),
                            "bookmarks":catalog.recent_bookmarks(actor,collection,5),
                            "bookmark_count":catalog.bookmark_count(actor,collection),
                            "index":index})
            return
        if path=="/api/v2/operations" and not post:
            self._json(200,operations(lib,actor,collection))
            return
        connector_error=re.fullmatch(r"/api/v2/connectors/errors/("+HEX+r")",path)
        if connector_error and not post:
            record=connector_http_failure(lib,actor,collection,connector_error[1])
            if record is None:
                self._json(404,{"error":"HTTP response no longer available"})
            else:
                self._json(200,record)
            return
        if path=="/api/v2/operations/recover" and post:
            self._model(EmptyInput)
            self._json(200,recover_operations(lib,actor,collection))
            return
        if path=="/api/v2/settings" and not post:
            self._json(200,{"installation_id":lib.installation.id,"library":str(lib.installation.library),
                            "state_directory":str(lib.installation.state),
                            "origin":self.request_origin,"lan_http":self.server.bind!="127.0.0.1","authentication":app.authentication,
                            "manual_media":manual_media.configured().settings(),
                            "video_retention":video_retention.settings(lib.installation.state),
                            "staging":Staging(lib).capacity(actor,collection),"tag_vocabulary":Catalog(lib).vocabulary(actor,collection),
                            "credentials":app.credentials.list()})
            return
        if path=="/api/v2/settings/video-retention" and post:
            m=self._model(VideoRetentionInput)
            policy=video_retention.configure(lib.installation.state,m.days,m.revision)
            app.next_video_cleanup=0
            self._json(200,policy)
            return
        if path=="/api/v2/settings/videos" and not post:
            query=parse_qs(parsed.query,max_num_fields=1)
            if set(query)-{"offset"}:
                raise HttpError(400,"invalid video inventory selector")
            inventory=video_retention.inventory(lib.db,offset=int(query.get("offset",["0"])[0]))
            self._json(200,{**inventory,"cleanup_error":app.video_cleanup_error})
            return
        if path=="/api/v2/settings/video-purge/plan" and post:
            self._model(EmptyInput)
            self._json(200,video_retention.purge(lib))
            return
        if path=="/api/v2/settings/video-purge" and post:
            m=self._model(VideoPurgeInput)
            plan=video_retention.purge(lib,confirm=m.digest)
            app.next_video_cleanup=0
            self._json(200,plan)
            return
        if path=="/api/v2/settings/staging-limits" and post:
            m=self._model(LimitsInput)
            self._json(200,Staging(lib).configure_limits(actor,collection,max_items=m.max_items,max_bytes=m.max_bytes,overflow=m.overflow_policy))
            return
        if path=="/api/v2/settings/tag-vocabulary" and post:
            m=self._model(VocabularyInput)
            self._json(200,{"tags":Catalog(lib).configure_vocabulary(actor,tuple(m.tags),remove=m.remove,collection=collection)})
            return
        match=re.fullmatch(r"/api/v2/settings/credentials/("+HEX+r")/revoke",path)
        if match and post:
            self._model(EmptyInput)
            self._json(200,app.credentials.revoke(match[1]))
            return
        match=re.fullmatch(r"/api/v2/(library|staging)/("+HEX+r")/article",path)
        if match and post:
            from docsrc.core.linked_articles import manual_steps
            m=self._model(LinkedArticleInput)
            if (match[1]=="staging")!=isinstance(m.revision,int):
                raise ValueError("Invalid post revision")
            target=yield from manual_steps(lib,actor,collection,match[2],m.revision,m.url)
            self._json(200,{"target":target})
            return
        if path=="/api/v2/library/reconcile" and post:
            self._model(EmptyInput)
            self._json(200,Catalog(lib).rebuild(actor,collection))
            return
        if path=="/api/v2/library/forward" and post:
            m=self._model(LibraryForwardInput)
            targets=tuple((target.id,target.revision) for target in m.subscriptions) if m.subscriptions is not None else None
            result=delivery.forward_archived(lib,actor,collection,
                tuple((item.document_id,item.version_id) for item in m.items),targets,override_filters=m.override_filters)
            catalog=Catalog(lib)
            self._json(200,{**result,"forwarding_states":{
                item.document_id:catalog.dashboard_state(collection,item.document_id)["forwarding_state"] for item in m.items}})
            return
        match=re.fullmatch(r"/api/v2/library/("+HEX+r")/metadata",path)
        if match and post:
            m=self._model(MetadataInput)
            edit=MetadataEdit(match[1],m.version_id,m.request_id,title=m.title,
                              authors=tuple(m.authors) if m.authors is not None else None,
                              tags=tuple(m.tags) if m.tags is not None else None,
                              published_at=m.published_at,clear_date=m.clear_date)
            self._json(200,asdict((yield from correct_metadata_steps(lib,actor,edit,collection))))
            return
        if path in {"/api/v2/library/tags/plan","/api/v2/library/tags/apply"} and post:
            if parsed.query:
                raise ValueError("invalid tag edit query")
            from docsrc.core.tag_edit import edit_branches, edit_branch_steps
            if path.endswith("/plan"):
                m=self._model(TagEditPlanInput)
                self._json(200,edit_branches(lib,actor,collection,m.paths,destination=m.destination,tag_origin=m.tag_origin))
            else:
                m=self._model(TagEditInput)
                self._json(200,(yield from edit_branch_steps(lib,actor,collection,m.paths,
                    destination=m.destination,confirm=m.digest,tag_origin=m.tag_origin)))
            return
        if path=="/api/v2/library/suggestions" and not post:
            if parsed.query:raise ValueError("invalid library suggestions query")
            self._json(200,Catalog(lib).suggestions(actor,collection,profile_names=app.source_profiles.author_names(collection)))
            return
        if path=="/api/v2/library/tags" and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=1)
            if set(q)-{"origin"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid tag list query")
            self._json(200,Catalog(lib).tags(actor,collection,tag_origin=q.get("origin",["all"])[0],
                                            include_descendants=True))
            return
        if path=="/api/v2/library" and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=8)
            if set(q)-{"limit","offset"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid library query")
            self._json(200,Catalog(lib).search(actor,collection=collection,limit=int(q.get("limit",["25"])[0]),
                                               offset=int(q.get("offset",["0"])[0])))
            return
        if path=="/api/v2/library/search" and post:
            m=self._model(SearchInput)
            if m.references_only and (m.dashboard_previews or m.offset):
                raise ValueError("A selection snapshot cannot include previews or a page offset.")
            preview=None
            if m.dashboard_previews:
                if m.limit>25:
                    raise ValueError("dashboard preview page exceeds budget")
                from .markdown_preview import library_preview, note_previews
                preview=library_preview
            result=Catalog(lib).search(actor,Selection(tuple(m.author),tuple(m.tags),tuple(m.kind),m.since,m.until,tuple(m.topics)),collection,
                                               query=m.query,limit=m.limit,offset=m.offset,dashboard_preview=preview,tag_origin=m.tag_origin,
                                               monitored_source=m.monitored_source,bookmarked=m.bookmarked,noted=m.noted,website=m.website,
                                               indexed=m.indexed,sort=m.sort,reposts=m.reposts,references_only=m.references_only)
            if m.dashboard_previews:
                for row in result["items"]:
                    row["notes"]=note_previews(row["notes"])
                result["library_sequence"]=library_sequence(lib,collection)
            self._json(200,result)
            return
        match=re.fullmatch(r"/api/v2/library/("+HEX+r")/bookmark",path)
        if match and post:
            m=self._model(BookmarkInput)
            self._json(200,Catalog(lib).set_bookmark(actor,collection,match[1],m.bookmarked))
            return
        if path=="/api/v2/library/batch-delete-plan" and post:
            m=self._model(BatchDeletePlanInput)
            self._json(200,plan_batch_delete(lib,actor,tuple((i.document_id,i.version_id) for i in m.items),collection))
            return
        if path=="/api/v2/library/batch-delete" and post:
            m=self._model(BatchDeleteInput)
            self._json(200,(yield from delete_batch_steps(lib,actor,tuple((i.document_id,i.version_id) for i in m.items),m.digest,collection)))
            return
        if path=="/api/v2/library/withdrawn" and not post:
            self._json(200,{"items":withdrawn(lib,actor,collection)})
            return
        match=re.fullmatch(r"/api/v2/library/("+HEX+r")/versions",path)
        if match and not post:
            from .markdown_preview import note_previews
            items=lib.versions(actor,match[1],collection)
            from docsrc.core.source_directory import document_research_priorities
            priorities=document_research_priorities(lib.db,collection,(match[1],))
            self._json(200,{"items":items,"research_priority":priorities.get(match[1]),
                            "notes":note_previews(Catalog(lib).dashboard_notes(actor,collection,(match[1],)).get(match[1],[])),
                            **Catalog(lib).dashboard_state(collection,match[1])})
            return
        match=re.fullmatch(r"/api/v2/library/("+HEX+r")/versions/("+HEX+r")/(markdown|preview|body-preview)",path)
        if match and not post:
            data=lib.read_markdown(actor,match[1],collection,version_id=match[2])
            tweet=False
            if match[3]!="markdown":
                version=lib.db.execute("SELECT kind FROM versions WHERE document_id=? AND id=?",
                                       (match[1],match[2])).fetchone()
                tweet=version is not None and version["kind"]=="tweet"
            if match[3]=="body-preview":
                if parsed.query:
                    raise HttpError(404,"unknown preview route")
                # Semantic review shows only the current accepted body, never
                # the registry's metadata or an editable visible projection.
                current=lib.db.execute("""SELECT 1 FROM documents WHERE collection=? AND id=?
                    AND current_version_id=? AND visibility='active'""",
                    (collection,match[1],match[2])).fetchone()
                if current is None:
                    raise Conflict("source version changed; refresh review")
                from .semantic import body_preview
                from .markdown_preview import markdown_nodes
                value=body_preview(data)
                self._json(200,{**value,"nodes":markdown_nodes(value["text"],tweet=tweet)})
            elif match[3]=="preview":
                # Preserve the existing raw-text API; render the verified
                # note body for current and historical Library disclosures.
                from .markdown_preview import library_preview
                images=lib.saved_images(actor,collection,(match[2],)).get(match[2],[])
                value=library_preview(data,"tweet" if tweet else "",images)
                from docsrc.core.linked_articles import references
                from docsrc.core.models import DocumentIdentity as ReferenceIdentity
                from .semantic import body_preview
                current=lib.db.execute("""SELECT namespace,external_id FROM documents WHERE collection=?
                    AND id=? AND current_version_id=? AND visibility='active'""",(collection,match[1],match[2])).fetchone()
                refs=references(lib,collection,ReferenceIdentity(*current),body_preview(data)["text"]) if current else {}
                self._json(200,{"references":refs,"text":data[:65536].decode("utf-8","ignore"),"truncated":len(data)>65536,
                                "nodes":value["nodes"],"body_truncated":value["truncated"],"images":value["images"]})
            else:
                self._send(200,data,"text/plain; charset=utf-8",{"Content-Disposition":'attachment; filename="document.md"'})
            return
        match=re.fullmatch(r"/api/v2/library/("+HEX+r")/versions/("+HEX+r")/artifacts",path)
        if match and not post:
            lib.read_markdown(actor,match[1],collection,version_id=match[2])
            self._json(200,{"items":[{k:r[k] for k in ("role","name","media_type","sha256","size")}
                                     for r in lib._artifacts(match[2])]})
            return
        match=re.fullmatch(r"/api/v2/library/("+HEX+r")/versions/("+HEX+r")/(artifact|image)",path)
        if match and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
            if set(q)!={"role","name"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid artifact selector")
            if match[3]=="image":
                media,data=lib.read_image(actor,match[1],match[2],q["role"][0],q["name"][0],collection)
                self._send(200,data,media)
                return
            data=lib.read_artifact(actor,match[1],match[2],q["role"][0],q["name"][0],collection)
            # Never execute an original HTML, SVG or document in the app origin.
            name=q["name"][0]
            filename=name if q["role"][0]==TEMPORARY_VIDEO_ROLE and re.fullmatch(r"[a-f0-9]{64}\.(mp4|mov|webm)",name) else "artifact.bin"
            self._send(200,data,"application/octet-stream",{"Content-Disposition":f'attachment; filename="{filename}"'})
            return
        match=re.fullmatch(r"/api/v2/library/("+HEX+r")/(withdraw|delete-plan|delete)",path)
        if match:
            source,action=match.groups()
            if action=="delete-plan" and not post:
                self._json(200,plan_delete(lib,actor,source,collection))
                return
            if action=="withdraw" and post:
                self._json(200,withdraw(lib,actor,source,self._model(WithdrawInput).version_id,collection))
                return
            if action=="delete" and post:
                self._json(200,(yield from delete_steps(lib,actor,source,self._model(DeleteInput).digest,collection)))
                return
        staging=Staging(lib)
        if (path=="/api/v2/staging/classification" or (post and path=="/api/v2/staging/classification/actions")
                or (not post and path=="/api/v2/staging/classification/results")):
            jobs=app.inbox_classifications
            if jobs is None:
                raise HttpError(503,"Inbox classification requires the running Docsrc service.")
            if path.endswith("/results"):
                q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=4)
                if not q:
                    self._json(200,{"runs":jobs.history(lib,actor,collection)})
                    return
                if not q.get("run_id") or set(q)-{"run_id","offset","limit","action"} or any(len(v)!=1 for v in q.values()):
                    raise ValueError("Invalid classification results query.")
                page=jobs.results(lib,actor,collection,q["run_id"][0],offset=int(q.get("offset",["0"])[0]),
                                  limit=int(q.get("limit",["25"])[0]),action=q.get("action",["all"])[0])
                from .markdown_preview import markdown_nodes
                for item in page["items"]:
                    if item.get("format")=="markdown" and item.get("excerpt"):
                        item["preview_nodes"]=markdown_nodes(item["excerpt"])
                self._json(200,page)
            elif not post:
                self._json(200,{"run":jobs.status(actor,collection)})
            elif path.endswith("/actions"):
                m=self._model(InboxClassificationControl)
                self._json(200,{"run":jobs.control(actor,collection,str(m.run_id),m.action)})
            else:
                m=self._model(InboxClassificationInput)
                selected=None
                if "selected" in m.model_fields_set:
                    if not m.selected or not m.reclassify or m.model_fields_set.intersection({"filters","exclude"}):
                        raise ValueError("Selected reclassification requires explicit Inbox revisions without filters or exclusions.")
                    selected=tuple((item.candidate_id,item.revision) for item in m.selected)
                self._json(202,{"run":jobs.start(actor,collection,str(m.request_id),reclassify=m.reclassify,
                    exclude=set(m.exclude),filters=m.filters.model_dump(),selected=selected)})
            return
        if path=="/api/v2/staging/classifier-audit/correct" and post:
            from docsrc.core.admission_corrections import correct_steps
            m=self._model(ClassifierCorrectionInput)
            result=yield from correct_steps(lib,actor,collection,m.actor,m.request_id,m.action,m.binding)
            self._json(200,result)
            return
        if path=="/api/v2/staging/classifier-audit" and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=9)
            if set(q)-{"days","limit","offset","outcome","query","author","kind","sort","monitored_source"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid classifier audit query")
            result=admission_classifier.audit(lib,actor,collection,
                days=int(q["days"][0]) if "days" in q else None,
                limit=int(q.get("limit",["25"])[0]),offset=int(q.get("offset",["0"])[0]),outcome=q.get("outcome",["all"])[0],
                query=q.get("query",[""])[0],author=q.get("author",[""])[0],kind=q.get("kind",[""])[0],
                sort=q.get("sort",["newest"])[0],monitored_source=q.get("monitored_source",[""])[0])
            from .markdown_preview import markdown_nodes
            for item in result["items"]:
                if item["format"]=="markdown":
                    item["preview_nodes"]=markdown_nodes(item["excerpt"])
            self._json(200,result)
            return
        if path=="/api/v2/staging/examples" and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=5)
            if not {"kind","author"}<=set(q) or set(q)-{"kind","author","state","offset","query"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid classifier examples query")
            result=staging.example_page(actor,collection,kind=q["kind"][0],author=q["author"][0],
                state=q.get("state",["all"])[0],offset=int(q.get("offset",["0"])[0]),query=q.get("query",[""])[0])
            from .markdown_preview import markdown_nodes
            for item in result["items"]:
                if item["format"]=="markdown":
                    item["preview_nodes"]=markdown_nodes(item["excerpt"],tweet=q["kind"][0]=="twitter")
            self._json(200,result)
            return
        if path=="/api/v2/staging/suggestions" and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=3)
            if set(q)-{"state","days","outcome"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid staging suggestions query")
            self._json(200,staging.suggestions(actor,collection,state=q.get("state",["all"])[0],
                days=int(q["days"][0]) if q.get("days",[""])[0] else None,outcome=q.get("outcome",["all"])[0],
                profile_names=app.source_profiles.author_names(collection)))
            return
        if path=="/api/v2/staging" and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=10)
            if set(q)-{"state","limit","offset","query","author","kind","tag","selection","sort","monitored_source"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid staging query")
            state=q.get("state",["inbox"])[0]
            selection=q.get("selection",["0"])[0]=="1"
            result=staging.list(actor,collection,state=state,
                                limit=int(q.get("limit",["25"])[0]),offset=int(q.get("offset",["0"])[0]),
                                query=q.get("query",[""])[0],author=q.get("author",[""])[0],kind=q.get("kind",[""])[0],tag=q.get("tag",[""])[0],
                                selection=selection,sort=q.get("sort",["newest"])[0],monitored_source=q.get("monitored_source",[""])[0])
            if not selection and state in {"inbox","filtered","all"}:
                result["staging_snapshot"]=staging_snapshot(lib,collection,state)
            for item in result["items"]:
                item["auto_acquire"]=capture_acquisition_requested(lib,collection,item["candidate_id"])
            self._json(200,result)
            return
        match=re.fullmatch(r"/api/v2/staging/("+HEX+r")/reply-context",path)
        if match and post:
            m=self._model(ReplyContextInput)
            # Release the WAL snapshot before fetching a live parent. The
            # workflow rechecks the candidate revision after the lookup.
            if hasattr(self,"_snapshot_app"):
                lib.db.rollback()
            result=yield from staging.reply_context_steps(actor,match[1],m.revision,collection)
            self._json(200,result)
            return
        match=re.fullmatch(r"/api/v2/staging/("+HEX+r")/image",path)
        if match:
            if post:
                m=self._model(StagedImageInput)
                result=yield from staging.load_image_steps(actor,match[1],m.revision,m.image,collection)
                self._json(200,result)
            else:
                q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
                if set(q)!={"revision","image"} or any(len(v)!=1 for v in q.values()):
                    raise ValueError("invalid staged image selector")
                m=StagedImageInput(revision=int(q["revision"][0]),image=q["image"][0])
                media,data=staging.read_image(actor,match[1],m.revision,m.image,collection)
                self._send(200,data,media)
            return
        match=re.fullmatch(r"/api/v2/staging/("+HEX+r")/preview",path)
        if match and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
            if set(q)!={"revision","output"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid staged preview selector")
            data=staging.read_artifact(actor,match[1],int(q["revision"][0]),"markdown","document.md",collection,
                                       output=int(q["output"][0]))
            from .markdown_preview import markdown_nodes
            sources=staging.article_image_sources(staging._row(collection,match[1]),int(q["output"][0])-1)
            self._json(200,{"nodes":markdown_nodes(data[:65536].decode("utf-8","ignore"),inline_images=sources),
                            "truncated":len(data)>65536})
            return
        match=re.fullmatch(r"/api/v2/staging/("+HEX+r")/artifact",path)
        if match and not post:
            q=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=4)
            if not {"revision","role","name"}<=set(q) or set(q)-{"revision","role","name","output"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("invalid staged artifact selector")
            data=staging.read_artifact(actor,match[1],int(q["revision"][0]),q["role"][0],q["name"][0],collection,
                                       output=int(q.get("output",["1"])[0]))
            self._send(200,data,"application/octet-stream",{"Content-Disposition":'attachment; filename="staged-artifact.bin"'})
            return
        match=re.fullmatch(r"/api/v2/staging/("+HEX+r")(?:/(actions))?",path)
        if match:
            if not post and match[2] is None:
                result=staging.show(actor,match[1],collection)
                from docsrc.core.linked_articles import stage_source, references
                identity,text=stage_source(result)
                if identity:
                    result["references"]=references(lib,collection,identity,text)
                result["auto_acquire"]=capture_acquisition_requested(lib,collection,match[1])
                from .markdown_preview import markdown_nodes, note_previews
                for index,output in enumerate(result.get("outputs",[])):
                    if "preview" in output:
                        sources=staging.article_image_sources(staging._row(collection,match[1]),index) if result.get("images") else {}
                        output["preview_nodes"]=markdown_nodes(output["preview"],inline_images=sources)
                if result["state"] in {"inbox","filtered"}:
                    annotations=[dict(r) for r in lib.db.execute("""SELECT c.confidence,c.note,c.rationale FROM capture_requests c
                        JOIN stage_requests r ON (r.actor,r.collection,r.id)=(c.actor,c.collection,c.core_id)
                        WHERE r.candidate_id=? AND r.collection=? ORDER BY c.received_at LIMIT 100""",(match[1],collection))]
                    result["capture_annotations"]=note_previews(annotations,"note")
                self._json(200,result)
                return
            if post and match[2]=="actions":
                self._staging_action=True
                m=self._model(ReviewInput)
                if m.user_context is not None and m.action not in ("deliver","save_and_forward"):
                    raise ValueError("User context requires Forward or Save & forward")
                if m.media is not None and m.action not in ("save_tweet","archive_only","save_and_forward"):
                    raise ValueError("media option requires timeline save")
                if m.action in ("deliver","archive_only","save_tweet","save_and_forward"):
                    from docsrc.core import transient
                    if m.allow_hosted_vision:
                        raise ValueError("independent review does not authorize hosted vision")
                    result=yield from transient.review_steps(lib,actor,collection,match[1],m.revision,m.request_id,
                        disposition={"deliver":"delivery","save_and_forward":"save_and_forward"}.get(m.action,"archive_only"),
                        labels=m.labels,media=m.media,user_context=m.user_context)
                    self._json(200,result)
                    return
                if m.labels is not None:
                    raise ValueError("labels require independent review action")
                receipt=yield from staging.review_steps(actor,ReviewCommand(m.request_id,match[1],m.revision,m.action,m.allow_hosted_vision),collection)
                result=asdict(receipt)
                if receipt.status=="promoted":
                    result["outputs"]=staging.show(actor,match[1],collection).get("outputs",[])
                self._json(200,result)
                return
        raise HttpError(404,"unknown route")

    def _service_failure(self,code:int,exc:Exception,detail:str) -> None:
        # Sanitize before creating the record so an embedding server's
        # standard logging formatter cannot print private exception details.
        reference=secrets.token_hex(6)
        frames=[
            f"{Path(frame.f_code.co_filename).name}:{line}:{frame.f_code.co_name}"
            for frame,line in walk_tb(exc.__traceback__)
        ]
        location=" -> ".join(frames[-8:]) or "unknown"
        logging.getLogger(__name__).log(
            logging.WARNING if code in (422,503) else logging.ERROR,
            "HTTP operation failed (status=%d reference=%s exception=%s location=%s)",
            code,reference,type(exc).__name__,location,
        )
        self._json(code,{"detail":f"{detail} (error {reference}). See Operations or the service log."})

    def _read_snapshot(self) -> bool:
        """Serve a committed read, or request a fresh staging snapshot."""
        from docsrc.core.installation import require_migration_ready
        writer=self.server.app
        route=unscoped_route(self.path)
        # WAL pins registry rows, not private payload directories. The staging
        # writer may release a candidate and unlink its old payload while an
        # earlier reader is still using the committed manifest.
        staging_read=self.command=="GET" and route is not None and (
            route=="/api/v2/staging" or route.startswith("/api/v2/staging/"))
        with open_read_snapshot(writer.library.installation.state) as (installation,db):
            if installation.id!=writer.library.installation.id:
                raise Conflict("installation changed")
            require_migration_ready(installation)
            version=db.execute("PRAGMA data_version").fetchone()[0] if staging_read else None
            self._snapshot_app=replace(writer,library=Library(installation,db),
                                       credentials=Credentials(db))
            try:
                run_inline(self._route())
            except IntegrityError:
                if version is None:
                    raise
                # data_version is pinned for the lifetime of this WAL read
                # transaction. End it before checking for an intervening
                # commit. No concurrent commit means genuine integrity failure.
                db.rollback()
                if db.execute("PRAGMA data_version").fetchone()[0]==version:
                    raise
                # Retry authorization and payload verification on a fresh snapshot.
                return False
            finally:
                del self._snapshot_app
        return True

    def _handle(self) -> None:
        self._request_started=time.perf_counter()
        self._staging_action=False
        try:
            dispatch=self.server.dispatch
            if dispatch is None:
                run_inline(self._route())
            elif snapshot_route(self.command,self.path):
                if not self._read_snapshot() and not self._read_snapshot():
                    raise Conflict("staging changed during read, retry")
            else:
                network=self._network_mutation()
                queued=time.perf_counter()
                def begin():
                    self._writer_wait=time.perf_counter()-queued
                    return self._route()
                self._defer_response=True
                try:
                    dispatch.call(begin,network=network,lane=self._network_lane() if network else "interactive")
                finally:
                    self._defer_response=False
                self._send(*self._prepared_response)
        except HttpError as exc:
            self._json(exc.status,{"detail":exc.detail})
        except AuthenticationError:
            self._json(401,{"detail":"authentication required"})
        except AuthorizationError:
            self._json(403,{"detail":"operation not authorized"})
        except AlreadySavedForStaging as exc:
            self._json(409,{"detail":str(exc)},{"X-Docsrc-Error":"already_saved_for_staging"})
        except CaptureConflict as exc:
            self._json(409,{"detail":str(exc)},{"X-Docsrc-Error":exc.code})
        except CaptureContractRejected:
            self._json(422,{"detail":"Docsrc could not read the capture fields. Check the capture options and the client and server versions."},
                       {"X-Docsrc-Error":"capture_contract_rejected"})
        except ActionConflict as exc:
            self._json(409,{"detail":str(exc)},{"X-Docsrc-Error":"action_conflict"})
        except Conflict:
            self._json(409,{"detail":"The request could not be applied to the current workspace state. Reload the affected view before retrying."},
                       {"X-Docsrc-Error":"workspace_conflict"})
        except (IntegrityError,sqlite3.Error,OSError) as exc:
            self._service_failure(503,exc,"Operation unavailable or interrupted")
        except StagingCapacityExceeded as exc:
            self._json(422,{"detail":str(exc)},{"X-Docsrc-Error":"staging_capacity_exceeded"})
        except ArticleBodyUnavailable as exc:
            self._json(422,{"detail":str(exc)},{"X-Docsrc-Error":"article_body_unavailable"})
        except StagedAcquisitionFailed as exc:
            self._json(422,{"detail":str(exc)},{"X-Docsrc-Error":"staged_acquisition_failed"})
        except (ValueError,CoreError) as exc:
            if self._staging_action:
                self._service_failure(422,exc,"Staging action rejected")
            elif unscoped_route(self.path)=="/api/v2/library/search":
                self._service_failure(422,exc,"Library search rejected")
            else:
                self._json(422,{"detail":"request rejected; check input, scope and current state"})
        except Exception as exc:
            self._service_failure(500,exc,"Internal service error")

    do_GET=_handle
    do_POST=_handle
