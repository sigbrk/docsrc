"""Static connector registry and side-effect-free configuration validation."""
from collections.abc import Mapping
from typing import Any

from docsrc.core.models import fingerprint
from .base import Config, ScheduleDefinition, SourceConnector
from .pubmed import PubMedConnector
from .reddit import RedditConnector
from .rss import RSSConnector
from .substack import SubstackConnector
from .twitter import TwitterConnector
from .youtube import YouTubeConnector
from .watch_schedule import WATCH_KINDS

CONNECTORS: dict[str, SourceConnector[Any]] = {"rss": RSSConnector(), "substack": SubstackConnector(), "pubmed": PubMedConnector(), "twitter": TwitterConnector(), "youtube": YouTubeConnector(), "reddit": RedditConnector()}


def backends(adapter):
    """Stable service IDs double as scheduler lanes and telemetry keys."""
    return getattr(adapter,"backends", {adapter.kind:adapter.label})


def backend_lanes(registry=CONNECTORS):
    lanes={}
    for kind,adapter in registry.items():
        for service in backends(adapter):
            if service in lanes:
                raise ValueError(f"Duplicate connector backend ID: {service}")
            lanes[service]=kind
    return lanes


def discovery_scope(definition: ScheduleDefinition, adapter: SourceConnector[Any], config: Config) -> str:
    watch = definition.kind in WATCH_KINDS
    return fingerprint([definition.collection, definition.kind, adapter.identity_scope(config),
                        None if watch else definition.initial_mode, None if watch else definition.backfill_days,
                        adapter.contract_version])


def validate(definition: ScheduleDefinition,
             registry: Mapping[str, SourceConnector[Any]] = CONNECTORS
             ) -> tuple[ScheduleDefinition, SourceConnector[Any], Config]:
    definition = ScheduleDefinition.model_validate(definition.model_dump())
    adapter = registry.get(definition.kind)
    if adapter is None or definition.initial_mode not in adapter.start_modes:
        raise ValueError("unsupported connector or initial window")
    if definition.archive_by_priority and definition.kind not in WATCH_KINDS:
        raise ValueError("Archive rules by research priority require a connector with a watch list.")
    config = adapter.config_model.model_validate(definition.settings)
    normalized = definition.model_copy(update={"settings": config.model_dump(mode="json")})
    return normalized, adapter, config
