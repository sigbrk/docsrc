"""Keyless discovery of public YouTube channel uploads (not full history)."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from docsrc.acquisition.media_native import CAPTION_LANGUAGE
from docsrc.core.admission_policy import PolicyOverride, SourcePolicy, legacy_override
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, SourceIdentity, fingerprint
from .base import Config, Discovery, PollContext, PollResult
from .rss import ATOM, MAX_FEED, _bounded, _text, feed_nodes
import xml.etree.ElementTree as ET

HOST = "www.youtube.com"
YT = "{http://www.youtube.com/xml/schemas/2015}"
MEDIA = "{http://search.yahoo.com/mrss/}"
CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
MAX_SEEN = 1000


def channel_id(value: str) -> str:
    """Only immutable channel IDs (or exact ID-based channel URLs)."""
    value = value.strip()
    if CHANNEL_ID.fullmatch(value):
        return value
    url = urlsplit(value)
    if (url.scheme == "https" and url.netloc in ("youtube.com", HOST)
            and not url.query and not url.fragment and url.path.startswith("/channel/")):
        candidate = url.path.removeprefix("/channel/").removesuffix("/")
        if CHANNEL_ID.fullmatch(candidate):
            return candidate
    raise ValueError("expected a UC channel ID or https://www.youtube.com/channel/UC... URL")


def channel_key(value: str) -> str:
    return f"https://{HOST}/channel/{channel_id(value)}"


class YouTubeChannel(Config):
    channel_id: str = Field(max_length=2048)
    enabled: bool = True
    priority: bool = False
    language: str | None = Field(default=None, max_length=32)
    monitoring_reason: str = Field(default="", max_length=2048)
    admission: AdmissionPolicy | None = None
    policy: PolicyOverride | None = None
    initial_mode: Literal["available", "from_now"] | None = None
    poll_interval_seconds: int | None = Field(default=None, ge=300, le=604800)

    @property
    def author_url(self) -> str:
        return channel_key(self.channel_id)

    @property
    def backfill_days(self) -> None:
        return None

    def resolve_policy(self, parent: SourcePolicy):
        return parent.resolve(self.policy if self.policy is not None else legacy_override(self.admission))

    @model_validator(mode="after")
    def valid(self) -> YouTubeChannel:
        self.channel_id = channel_id(self.channel_id)
        if self.language is not None and not CAPTION_LANGUAGE.fullmatch(self.language):
            raise ValueError("invalid caption language")
        if any(ord(c) < 32 and c not in "\n\t\r" for c in self.monitoring_reason):
            raise ValueError("invalid monitoring reason")
        return self


class YouTubeSettings(Config):
    channels: list[YouTubeChannel] = Field(min_length=1, max_length=100)
    language: str = Field(default="en", max_length=32)
    adaptive_polling: bool = True
    min_interval_seconds: int = Field(default=3600, ge=300, le=604800)
    max_interval_seconds: int = Field(default=86400, ge=300, le=604800)
    priority_interval_seconds: int = Field(default=3600, ge=300, le=604800)
    page_gap_seconds: int = Field(default=15, ge=1, le=300)

    @property
    def accounts(self) -> list[YouTubeChannel]:
        return self.channels

    @model_validator(mode="after")
    def valid(self) -> YouTubeSettings:
        if len({a.channel_id for a in self.channels}) != len(self.channels):
            raise ValueError("duplicate watched channel")
        if not CAPTION_LANGUAGE.fullmatch(self.language):
            raise ValueError("invalid caption language")
        if self.min_interval_seconds > self.max_interval_seconds:
            raise ValueError("minimum polling interval exceeds maximum")
        if any(a.poll_interval_seconds is not None and not
               self.min_interval_seconds <= a.poll_interval_seconds <= self.max_interval_seconds for a in self.channels):
            raise ValueError("channel polling override must be within connector interval bounds")
        return self


def _date(text: str) -> datetime:
    date = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if date.utcoffset() is None:
        raise ValueError("YouTube publication date must be timezone-aware")
    return date


class YouTubeConnector:
    kind = "youtube"
    label = "YouTube channels"
    config_model = YouTubeSettings
    contract_version = 1
    start_modes = ("from_now", "available")

    def hosts(self, config: YouTubeSettings) -> frozenset[str]:
        return frozenset({HOST})

    def identity_scope(self, config: YouTubeSettings) -> str:
        return "channel-watch-list-v1"

    def poll(self, config: YouTubeSettings, context: PollContext) -> PollResult:
        if len(config.channels) != 1:
            raise ValueError("each YouTube poll requires one selected channel")
        channel = config.channels[0]
        state = context.cursor
        if state is None:
            floor = None if context.initial_mode == "available" else context.begin
            seen = []
        else:
            if not isinstance(state, dict) or set(state) != {"floor", "seen", "gap_detected", "last_ids"}:
                raise ValueError("invalid channel checkpoint")
            floor = _date(state["floor"]) if state["floor"] is not None else None
            seen = state["seen"]
            last = state["last_ids"]
            if (not isinstance(seen, list) or len(seen) > MAX_SEEN or
                    not isinstance(last, list) or len(last) > 100 or
                    any(not isinstance(i, str) or not VIDEO_ID.fullmatch(i) for i in seen + last)
                    or type(state["gap_detected"]) is not bool):
                raise ValueError("invalid channel checkpoint")
        raw = context.fetch(f"https://{HOST}/feeds/videos.xml?channel_id={channel.channel_id}",
                            min(MAX_FEED, context.limits.bytes), HOST)
        nodes = feed_nodes(raw, context.limits.items)
        root = ET.fromstring(raw)
        # YouTube's feed-level ID can omit UC; entry IDs retain it.
        if root.tag != ATOM + "feed" or _text(root, YT + "channelId") not in (channel.channel_id, channel.channel_id[2:]):
            raise ValueError("YouTube feed channel identity mismatch")
        policy = channel.resolve_policy(context.policy) if context.policy else None
        discoveries, current, recorded = [], [], []
        for node in nodes:
            sid = _text(node, YT + "videoId")
            if (node.tag != ATOM + "entry" or not VIDEO_ID.fullmatch(sid)
                    or _text(node, YT + "channelId") != channel.channel_id
                    or _text(node, ATOM + "id") != f"yt:video:{sid}" or sid in current):
                raise ValueError("invalid YouTube feed entry identity")
            current.append(sid)
            published = _date(_text(node, ATOM + "published"))
            if published > context.end:
                continue
            recorded.append(sid)
            if sid in seen or floor is not None and published < floor:
                continue
            url = f"https://{HOST}/watch?v={sid}"
            title = _bounded(_text(node, ATOM + "title"), 4096) or f"YouTube video {sid}"
            author = _bounded(_text(node, ATOM + "author/" + ATOM + "name"))
            metadata = DocumentMetadata(title, url, (author,) if author else (), published.isoformat())
            language = channel.language or config.language
            # Ignore changing engagement statistics; retain the exact observed entry.
            evidence = Artifact("provider_record", "youtube-entry.xml", "application/xml", ET.tostring(node, encoding="utf-8"))
            request = AcquisitionRequest(locator=url, profile="youtube", language=language, observation_assets=(evidence,))
            revision = fingerprint([asdict(metadata), language])
            discoveries.append(Discovery(sid, revision, context.started_at, SourceIdentity("youtube_video", sid),
                metadata, channel.admission or context.admission_default, request, resolved_policy=policy,
                monitoring_reason=channel.monitoring_reason, author_key=channel.author_url))
        gap = bool(state and (state["gap_detected"] or (state["last_ids"] and len(current) >= 15
                   and not set(current).intersection(state["last_ids"]))))
        next_state = {"floor": floor.isoformat() if floor else None,
                      "seen": list(dict.fromkeys(recorded + seen))[:MAX_SEEN],
                      "last_ids": current, "gap_detected": gap}
        return PollResult(tuple(discoveries), next_state, "provider_window")
