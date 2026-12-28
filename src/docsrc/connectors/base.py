"""Database-independent, typed discovery contract."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import time
from typing import Callable, ClassVar, Literal, Protocol, TypeVar
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from docsrc.acquisition.network import clean_url, MAX_EXACT_JSON_INTEGER
from docsrc.core.admission_policy import Archive,PolicyOverride,SourcePolicy,legacy_override
from docsrc.core.models import (
    AcquisitionRequest, AdmissionPolicy, DocumentMetadata, DocumentPacket, DocumentIdentity, ResearchPriority, fingerprint,
)

Fetcher = Callable[[str, int, str], bytes]
Coverage = Literal["complete_window", "provider_window", "continuation"]


@dataclass(frozen=True)
class HistoricalStep:
    """One off-writer historical operation; only network lookups reserve API quota."""
    work: Callable[[], object]
    provider_request: bool = True
    quota_provider: str | None = None
    endpoint: str | None = None
    # Listing evidence can be checkpointed alongside live intake. Steps
    # that may save, classify or deliver must keep exclusive source access.
    listing: bool = False


def history_request_id(entry: dict, page: int | None = None, ordinal: int = 0) -> str:
    """Bind a Save receipt to one durable listing occurrence.

    A later occurrence of an already-saved post is existing content, not
    replay of an interrupted Save for that occurrence. Retain the original
    key for an already checkpointed item from before occurrence IDs.
    """
    if page is not None:
        return "post-"+fingerprint([entry["id"],page,ordinal])
    return entry.get("request_id") or "post-"+fingerprint([entry["id"]])


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ArchiveOptions(Config):
    """The lower bound is inclusive. Resolve the method once at creation."""
    begin: datetime | None = None
    method: Literal["search", "timeline"] | None = Field(default=None, exclude_if=lambda v: v is None)
    joined_at: datetime | None = Field(default=None, exclude_if=lambda v: v is None)
    normal_processing: bool = Field(default=False, strict=True)
    backend: Literal["fxtwitter", "twexapi", "adaptive"] | None = None
    hybrid_threads: bool | None = Field(default=None, strict=True)


class SourceSelection(Config):
    """Request/view-only fence for the collection source identity."""
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    revision: int = Field(ge=1)


class SourceMetadata(Config):
    # These fields are accepted and projected on connector settings, but
    # persisted solely in the directory, never in committed definitions.
    monitoring_reason: str = Field(default="", max_length=2048)
    source_identity: SourceSelection | None = None
    research_priority: ResearchPriority | None = None

    @model_validator(mode="after")
    def valid_source_metadata(self):
        if any(ord(c)<32 and c not in "\n\t\r" for c in self.monitoring_reason):
            raise ValueError("invalid monitoring reason")
        return self


class PollBudget(Config):
    items: int = Field(default=100, ge=1, le=100)
    requests: int = Field(default=24, ge=1, le=24)
    bytes: int = Field(default=16*1024*1024, ge=1, le=MAX_EXACT_JSON_INTEGER)
    seconds: int = Field(default=600, ge=5, le=600)


class ScheduleDefinition(Config):
    collection: str = Field(default="reference", pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    # Provider kinds are single identifier components; no "-" means the
    # collection-kind combination is unambiguous.
    kind: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    settings: dict[str, JsonValue] = Field(default_factory=dict, max_length=32)
    # Existing explicit Save/Stage fields are mapped to prospective policy;
    # an unspecified connector field inherits collection defaults.
    admission_default: AdmissionPolicy | None = None
    policy: PolicyOverride | None = None
    archive_by_priority: dict[ResearchPriority, Archive] = Field(default_factory=dict, exclude_if=lambda rules: not rules)
    interval_seconds: int = Field(default=3600, ge=300, le=604800)
    initial_mode: Literal["available", "from_now", "backfill"] = "from_now"
    backfill_days: int | None = Field(default=None, ge=1)
    budget: PollBudget = Field(default_factory=PollBudget)

    @model_validator(mode="after")
    def initial_window(self) -> ScheduleDefinition:
        if (self.initial_mode == "backfill") != (self.backfill_days is not None):
            raise ValueError("backfill requires an explicit day count")
        if self.kind != "twitter" and self.backfill_days is not None and self.backfill_days > 90:
            raise ValueError("Backfill is limited to 90 days for this connector.")
        return self

    def resolve_policy(self,defaults: SourcePolicy, priority: ResearchPriority | None = None) -> SourcePolicy:
        parent = defaults.resolve(self.policy if self.policy is not None else legacy_override(self.admission_default))
        return self.policy_for_priority(parent, priority)

    def policy_for_priority(self, parent: SourcePolicy, priority: ResearchPriority | None) -> SourcePolicy:
        """Apply priority before the source and any byline overrides."""
        if priority is not None and priority in self.archive_by_priority:
            return parent.model_copy(update={"archive": self.archive_by_priority[priority]})
        return parent

    @property
    def id(self) -> str:
        """Canonical registry key, derived from the scoped configuration."""
        return f"{self.collection}-{self.kind}"


@dataclass(frozen=True)
class PollLimits:
    items: int = 100
    requests: int = 24
    bytes: int = 16 * 1024 * 1024
    seconds: int = 600


@dataclass(frozen=True)
class PollContext:
    instance_id: str
    cursor: JsonValue
    started_at: datetime
    deadline: datetime
    begin: datetime
    end: datetime
    initial_mode: str
    admission_default: AdmissionPolicy
    limits: PollLimits
    fetch: Fetcher
    policy: SourcePolicy | None = None
    previous_error: str | None = None
    previous_pages: tuple[str, ...] = ()
    # The initial mode can remain "backfill" long after live monitoring starts.
    live_window: bool = False
    # Verification requests get one attempt. The scheduler owns follow-up pages.
    head_sample: bool = False


@dataclass(frozen=True)
class Discovery:
    provider_item_id: str
    revision_key: str
    observed_at: datetime
    identity: DocumentIdentity
    metadata: DocumentMetadata
    admission: AdmissionPolicy
    input: AcquisitionRequest | DocumentPacket
    change: Literal["upsert", "unavailable", "retracted"] = "upsert"
    # Adapter evidence independent of admission/acquisition preferences. If
    # absent, the scheduler binds the immutable generic representation.
    revision_evidence: str | None = None
    resolved_policy: SourcePolicy | None = None
    monitoring_reason: str = ""
    author_key: str | None = None
    post_type: Literal["post","reply"] | None = None
    discovery_context: dict | None = None
    # Derived intake labels are not immutable provider metadata. Apply only
    # to new frozen admissions, never to the provider revision binding.
    intake_tags: tuple[str, ...] = ()
    # A verified prior article may supply missing metadata for the accepted
    # packet without changing the immutable discovery/receipt binding.
    intake_metadata: DocumentMetadata | None = None

    def __post_init__(self) -> None:
        if not (self.provider_item_id and self.revision_key
                and len(self.provider_item_id.encode()) <= 2048
                and len(self.revision_key.encode()) <= 512
                and self.observed_at.utcoffset() is not None):
            raise ValueError("invalid discovery identity or time")
        if self.change not in {"upsert","unavailable","retracted"}:
            raise ValueError("invalid discovery change")
        if self.revision_evidence is not None and (len(self.revision_evidence)!=64 or any(c not in "0123456789abcdef" for c in self.revision_evidence)):
            raise ValueError("invalid discovery revision evidence")
        if not isinstance(self.admission, AdmissionPolicy) or not isinstance(self.input, (AcquisitionRequest, DocumentPacket)):
            raise ValueError("invalid discovery input or admission")
        if (self.resolved_policy is not None and not isinstance(self.resolved_policy,SourcePolicy)
                or not isinstance(self.monitoring_reason,str) or len(self.monitoring_reason.encode())>8192
                or self.author_key is not None and (not isinstance(self.author_key,str) or len(self.author_key.encode())>1024)):
            raise ValueError("invalid resolved source policy")
        if self.discovery_context is not None and (not isinstance(self.discovery_context,dict) or len(json.dumps(self.discovery_context,ensure_ascii=False).encode())>16384):
            raise ValueError("invalid author discovery context")
        if self.intake_metadata is not None and (not isinstance(self.input,DocumentPacket)
                or not isinstance(self.intake_metadata,DocumentMetadata)):
            raise ValueError("invalid intake metadata")
        if isinstance(self.input, DocumentPacket) and (
            self.identity != self.input.identity or self.metadata != self.input.metadata
            or self.observed_at != self.input.provenance.observed_at
        ):
            raise ValueError("discovery does not match its document packet")


@dataclass(frozen=True)
class PollResult:
    items: tuple[Discovery, ...]
    next_cursor: JsonValue
    coverage: Coverage
    feed_title: str = field(default="", kw_only=True)


C = TypeVar("C", bound=Config)


class SourceConnector(Protocol[C]):
    kind: ClassVar[str]
    label: ClassVar[str]
    contract_version: ClassVar[int]
    start_modes: ClassVar[tuple[str, ...]]

    @property
    def config_model(self) -> type[C]: ...
    def hosts(self, config: C) -> frozenset[str]: ...
    def identity_scope(self, config: C) -> JsonValue: ...
    def poll(self, config: C, context: PollContext) -> PollResult: ...


class PollBudgetExceeded(ValueError):
    """Discovery exhausted an explicit request, byte or time budget."""


def scoped_fetch(hosts: frozenset[str], get: Fetcher, limit: PollLimits,
                 until: float) -> Fetcher:
    requests = total = 0

    def request(url: str, size: int, host: str, **options) -> bytes:
        nonlocal requests, total
        if host not in hosts or urlsplit(clean_url(url,provider_request=True)).hostname != host:
            raise ValueError("connector origin not authorized")
        if (time.monotonic() > until or requests >= limit.requests or size <= 0
                or size > limit.bytes - total):
            raise PollBudgetExceeded("connector discovery budget exceeded")
        requests += 1
        data = get(url, size, host, **options)
        if not isinstance(data, bytes) or len(data) > size or time.monotonic() > until:
            raise PollBudgetExceeded("connector response budget exceeded")
        total += len(data)
        return data

    return request
