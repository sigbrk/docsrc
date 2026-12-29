"""Typed prospective collection/source policies for admission, not semantic indexing."""
from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import AdmissionPolicy, fingerprint
from .semantic_provider import MAX_PROVIDER_OUTPUT_TOKENS, parse_model

Admission = Literal["automatic","review"]
Archive = Literal["all","all_relevant","relevant_and_durable","none"]
Relevance = Literal["relevant","irrelevant","uncertain"]
ArchivalValue = Literal["durable","ephemeral","uncertain"]
Sensitivity = Literal["time_sensitive","not_time_sensitive","uncertain"]
Horizon = Literal["hours","days","weeks","unknown"]
ReplyCriteria = Literal["selective","normal"]
DIMENSIONS = ("relevance", "archival_value", "time_sensitivity")


class Typed(BaseModel):
    model_config=ConfigDict(extra="forbid",allow_inf_nan=False)


class Example(Typed):
    excerpt: str=Field(min_length=1,max_length=2048)
    relevance: Relevance|None=None
    archival_value: ArchivalValue|None=None
    time_sensitivity: Sensitivity|None=None
    horizon: Horizon|None=None
    explanation: str=Field(default="",max_length=512)

    @model_validator(mode="after")
    def labels(self):
        if not self.excerpt.strip() or not any((self.relevance,self.archival_value,self.time_sensitivity)):
            raise ValueError("example needs text and at least one expected label")
        if self.horizon is not None and self.time_sensitivity!="time_sensitive":
            raise ValueError("example horizon requires a time-sensitive label")
        return self


class RubricAddition(Typed):
    research_interests: str|None=Field(default=None,max_length=4096)
    relevance_boundaries: str|None=Field(default=None,max_length=4096)
    archival_criteria: str|None=Field(default=None,max_length=4096)
    time_sensitivity_criteria: str|None=Field(default=None,max_length=4096)
    positive_examples: list[Example]|None=Field(default=None,max_length=12)
    negative_examples: list[Example]|None=Field(default=None,max_length=12)
    borderline_examples: list[Example]|None=Field(default=None,max_length=12)


class Rubric(RubricAddition):
    research_interests: str=Field(default="",max_length=4096)
    relevance_boundaries: str=Field(default="",max_length=4096)
    archival_criteria: str=Field(default="",max_length=4096)
    time_sensitivity_criteria: str=Field(default="",max_length=4096)
    positive_examples: list[Example]=Field(default_factory=list,max_length=12)
    negative_examples: list[Example]=Field(default_factory=list,max_length=12)
    borderline_examples: list[Example]=Field(default_factory=list,max_length=12)

    def render(self,dimensions: tuple[str,...]=DIMENSIONS) -> str:
        """Deterministic operator-authored criteria; never interpolate source text."""
        lines=[]
        for label,field in (
            ("Research interests","research_interests"),("Relevance boundaries","relevance_boundaries"),
            ("Archival criteria","archival_criteria"),("Time-sensitivity criteria","time_sensitivity_criteria"),
        ):
            if field=="archival_criteria" and "archival_value" not in dimensions or (
                    field=="time_sensitivity_criteria" and "time_sensitivity" not in dimensions):
                continue
            lines.extend(("# "+label,getattr(self,field) or "(not specified)",""))
        for label,field in (("Positive examples","positive_examples"),("Negative examples","negative_examples"),
                            ("Borderline examples","borderline_examples")):
            lines.append("# "+label)
            for example in getattr(self,field):
                labels={k:v for k,v in example.model_dump().items() if k in dimensions and v is not None}
                if not labels:
                    continue
                if "time_sensitivity" in labels and example.horizon is not None:
                    labels["horizon"]=example.horizon
                lines.append("- Excerpt: "+example.excerpt)
                lines.append("  Expected: "+", ".join(k+"="+str(v) for k,v in labels.items()))
                if example.explanation:
                    lines.append("  Explanation: "+example.explanation)
            lines.append("")
        return "\n".join(lines)


# Local settings remain limited to 4096 characters and 12 examples per
# group. A frozen effective rubric may contain all three bounded scopes.
class ResolvedRubric(Rubric):
    research_interests: str=Field(default="",max_length=3*4096+4)
    relevance_boundaries: str=Field(default="",max_length=3*4096+4)
    archival_criteria: str=Field(default="",max_length=3*4096+4)
    time_sensitivity_criteria: str=Field(default="",max_length=3*4096+4)
    positive_examples: list[Example]=Field(default_factory=list,max_length=36)
    negative_examples: list[Example]=Field(default_factory=list,max_length=36)
    borderline_examples: list[Example]=Field(default_factory=list,max_length=36)


class PolicyOverride(Typed):
    admission: Admission|None=None
    archive: Archive|None=None
    delivery_enabled: bool|None=Field(default=None,strict=True)
    classifier: RubricAddition|None=None


class SourcePolicy(Typed):
    admission: Admission="review"
    archive: Archive="all"
    delivery_enabled: bool=Field(default=True,strict=True)
    classifier: Rubric=Field(default_factory=Rubric)

    def assessment_dimensions(self) -> tuple[str,...]:
        return tuple(key for key in DIMENSIONS if (
            key=="relevance" or key=="archival_value" and self.archive!="none"
            or key=="time_sensitivity" and self.delivery_enabled))

    def resolve(self,override: PolicyOverride|None) -> ResolvedSourcePolicy:
        fields=override.model_dump(exclude_none=True) if override is not None else {}
        addition=fields.pop("classifier",{})
        rubric=self.classifier.model_dump()
        for key in ("research_interests","relevance_boundaries","archival_criteria","time_sensitivity_criteria"):
            rubric[key]="\n\n".join(part for part in (rubric[key],addition.get(key,"")) if part.strip())
        for key in ("positive_examples","negative_examples","borderline_examples"):
            rubric[key]=[*rubric[key],*addition.get(key,[])]
        return ResolvedSourcePolicy.model_validate({**self.model_dump(),**fields,"classifier":rubric})


class ResolvedSourcePolicy(SourcePolicy):
    """Effective, frozen policy, never a collection or author editor input."""
    classifier: ResolvedRubric=Field(default_factory=ResolvedRubric)


def legacy_override(value: AdmissionPolicy|None) -> PolicyOverride|None:
    # Preserve existing explicit Save/Stage/Classify behavior. A newly
    # unspecified setting inherits the collection's prospective defaults.
    if value is None:
        return None
    return PolicyOverride(admission="automatic" if value==AdmissionPolicy.AUTO_SAVE else "review",
                          archive="all" if value==AdmissionPolicy.AUTO_SAVE else None)


class Thresholds(Typed):
    relevance_positive: float=Field(default=.80,ge=0,le=1)
    relevance_negative: float=Field(default=.95,ge=0,le=1)
    archival: float=Field(default=.80,ge=0,le=1)
    time_sensitivity: float=Field(default=.80,ge=0,le=1)


class ClassifierSettings(Typed):
    schema_version: Literal[1]=1
    enabled: bool=Field(default=False,strict=True)
    allow_hosted: bool=Field(default=False,strict=True)
    model: str=Field(default="codex",max_length=256)
    defaults: SourcePolicy=Field(default_factory=SourcePolicy)
    thresholds: Thresholds=Field(default_factory=Thresholds)
    batch_size: int=Field(default=8,ge=1,le=32,strict=True)
    max_item_bytes: int=Field(default=8192,ge=512,le=65536,strict=True)
    max_input_tokens: int=Field(default=32768,ge=2048,le=1048576,strict=True)
    max_output_tokens: int=Field(default=4096,ge=1024,le=MAX_PROVIDER_OUTPUT_TOKENS,strict=True)
    daily_requests: int=Field(default=100,ge=1,le=100000,strict=True)
    daily_tokens: int=Field(default=1000000,ge=1024,le=1000000000,strict=True)
    # Optional conservative operator-supplied price ceilings. Provider cost
    # is tracked separately; a ceiling cannot guarantee a provider invoice.
    daily_cost_usd: float|None=Field(default=None,gt=0,le=10000)
    input_usd_per_million: float|None=Field(default=None,ge=0,le=10000)
    output_usd_per_million: float|None=Field(default=None,ge=0,le=10000)
    use_recent_feedback: bool=Field(default=True,strict=True)
    audit_retention_days: int=Field(default=14,ge=1,le=365,strict=True)
    inbox_history_runs: int=Field(default=5,ge=1,le=20,strict=True)
    review_recovery_days: int=Field(default=14,ge=1,le=365,strict=True)

    @model_validator(mode="after")
    def valid(self):
        parse_model(self.model)
        if self.enabled and not self.allow_hosted:
            raise ValueError("enabling classifier requires explicit hosted text egress permission")
        prices=(self.input_usd_per_million,self.output_usd_per_million)
        if self.daily_cost_usd is not None and (None in prices or sum(p or 0 for p in prices)==0):
            raise ValueError("estimated cost budget requires operator-supplied input/output price ceilings")
        return self


class RelevanceJudgment(Typed):
    label: Relevance
    confidence: float=Field(ge=0,le=1,strict=True)


class ArchivalJudgment(Typed):
    label: ArchivalValue
    confidence: float=Field(ge=0,le=1,strict=True)


class TimeJudgment(Typed):
    label: Sensitivity
    confidence: float=Field(ge=0,le=1,strict=True)
    horizon: Horizon|None=None

    @model_validator(mode="after")
    def meaningful_horizon(self):
        if self.label!="time_sensitive" and self.horizon not in (None,"unknown"):
            raise ValueError("known horizon requires time-sensitive label")
        return self


class Judgment(Typed):
    relevance: RelevanceJudgment
    archival_value: ArchivalJudgment|None=None
    time_sensitivity: TimeJudgment|None=None
    rationale: str=Field(max_length=512)

    def proposed(self) -> dict:
        return {key:value for key,value in self.model_dump(exclude={"rationale"}).items() if value is not None}

    def effective(self,thresholds: Thresholds) -> dict:
        result=self.proposed()
        for key,minimum in (
            ("relevance",thresholds.relevance_negative if self.relevance.label=="irrelevant" else thresholds.relevance_positive),
            ("archival_value",thresholds.archival),("time_sensitivity",thresholds.time_sensitivity),
        ):
            if key in result and result[key]["confidence"]<minimum:
                result[key]["label"]="uncertain"
        if "time_sensitivity" in result and result["time_sensitivity"]["label"]!="time_sensitive":
            result["time_sensitivity"]["horizon"]="unknown"
        return result


class SlotJudgment(Judgment):
    slot: int=Field(ge=0,le=31,strict=True)


class InvalidJudgmentBatch(ValueError):
    """Safe reason code; never include model/source data in diagnostics."""
    def __init__(self, code: str):
        super().__init__(code)
        self.code=code


class BatchJudgments(Typed):
    results: list[SlotJudgment]=Field(min_length=1,max_length=32)

    def ordered(self,count: int,dimensions: list[tuple[str,...]]|None=None) -> list[Judgment]:
        if len(self.results)!=count or {r.slot for r in self.results}!=set(range(count)):
            raise InvalidJudgmentBatch("invalid_classifier_slots")
        ordered=sorted(self.results,key=lambda r:r.slot)
        for row,expected in zip(ordered,dimensions if dimensions is not None else [DIMENSIONS]*count,strict=True):
            if ({key for key in DIMENSIONS if key in row.model_fields_set}!=set(expected)
                    or any(getattr(row,key) is None for key in expected)):
                raise InvalidJudgmentBatch("invalid_classifier_dimensions")
        return [Judgment.model_validate(r.model_dump(exclude={"slot"})) for r in ordered]


def uncertain() -> dict:
    return {"relevance":{"label":"uncertain","confidence":0.0},
            "archival_value":{"label":"uncertain","confidence":0.0},
            "time_sensitivity":{"label":"uncertain","confidence":0.0,"horizon":"unknown"}}


def disposition(policy: SourcePolicy,effective: dict,*,stale: bool=False) -> str:
    """Deterministic archival decision; delivery_pending selects private custody."""
    if stale or policy.admission=="review":
        return "review"
    relevance=effective["relevance"]["label"]
    if policy.archive=="all":
        return "archive"
    if relevance=="uncertain":
        return "review"
    if relevance=="irrelevant":
        return "filter"
    if policy.archive=="all_relevant":
        return "archive"
    if policy.archive=="relevant_and_durable":
        archival=effective["archival_value"]["label"]
        if archival=="durable":
            return "archive"
        if archival=="uncertain":
            return "review"
    return "delivery_pending" if policy.delivery_enabled else "filter"


def rubric_digest(policy: SourcePolicy,reason: str,reply_criteria: ReplyCriteria|None=None,*,discovery_context: dict|None=None) -> str:
    return fingerprint({"schema_version":1,"rubric":policy.classifier.model_dump(mode="json"),
                        "monitoring_reason":reason,
                        **({"discovery_context":discovery_context} if discovery_context else {}),
                        **({"reply_criteria":reply_criteria} if reply_criteria is not None else {})})
