"""Static connector registry and side-effect-free configuration validation."""
from collections.abc import Mapping
from typing import Any

from .base import Config, ScheduleDefinition, SourceConnector
from .pubmed import PubMedConnector
from .rss import RSSConnector
from .substack import SubstackConnector
from .twitter import TwitterConnector
from .youtube import YouTubeConnector

CONNECTORS: dict[str, SourceConnector[Any]] = {"rss": RSSConnector(), "substack": SubstackConnector(), "pubmed": PubMedConnector(), "twitter": TwitterConnector(), "youtube": YouTubeConnector()}


def validate(definition: ScheduleDefinition,
             registry: Mapping[str, SourceConnector[Any]] = CONNECTORS
             ) -> tuple[ScheduleDefinition, SourceConnector[Any], Config]:
    definition = ScheduleDefinition.model_validate(definition.model_dump())
    adapter = registry.get(definition.kind)
    if adapter is None or definition.initial_mode not in adapter.start_modes:
        raise ValueError("unsupported connector or initial window")
    config = adapter.config_model.model_validate(definition.settings)
    normalized = definition.model_copy(update={"settings": config.model_dump(mode="json")})
    return normalized, adapter, config
