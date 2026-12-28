"""Keyless discovery of public YouTube channel uploads (not full history)."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import re
from typing import Literal

from pydantic import Field, ValidationInfo, model_validator

from docsrc.acquisition.media_native import CAPTION_LANGUAGE, resolve_youtube_channel
from docsrc.acquisition.author_urls import YOUTUBE_CHANNEL_ID as CHANNEL_ID, YOUTUBE_HOST as HOST, youtube_channel_locator
from docsrc.acquisition.native_io import conversion_budget
from docsrc.core.admission_policy import PolicyOverride, SourcePolicy, legacy_override
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentIdentity, fingerprint
from .base import Config, SourceMetadata, Discovery, PollContext, PollResult
from .rss import ATOM, default_feed_bytes, _bounded, _text, parse_feed
import xml.etree.ElementTree as ET

YT = "{http://www.youtube.com/xml/schemas/2015}"
MEDIA = "{http://search.yahoo.com/mrss/}"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
MAX_SEEN = 1000
MAX_BACKFILL_UPLOADS = 15
DEFAULT_CAPTION_DELAY = 30 * 3600
MAX_PENDING_CURSOR_BYTES = 65536
CAPTION_RETRY_WINDOW = timedelta(days=3)
REPLAY_RETRY_WINDOW = timedelta(days=7)
CAPTION_RETRY_BASE_SECONDS = 3600
CAPTION_RETRY_MAX_SECONDS = 86400


def channel_id(value: str) -> str:
    """Stored and scheduled channel identities must be resolved, not handles."""
    locator = youtube_channel_locator(value)
    if CHANNEL_ID.fullmatch(locator):
        return locator
    raise ValueError("YouTube channel URLs must be resolved before storage")


def channel_key(value: str) -> str:
    return f"https://{HOST}/channel/{channel_id(value)}"


class YouTubeChannel(SourceMetadata):
    channel_id: str = Field(max_length=2048)
    enabled: bool = True
    priority: bool = False
    language: str | None = Field(default=None, max_length=32)
    admission: AdmissionPolicy | None = None
    policy: PolicyOverride | None = None
    initial_mode: Literal["available", "from_now", "backfill"] | None = None
    # Day-based backfill remains readable for previously saved definitions.
    backfill_days: int | None = Field(default=None, ge=1, le=90)
    backfill_uploads: int | None = Field(default=None, ge=1, le=MAX_BACKFILL_UPLOADS, strict=True)
    poll_interval_seconds: int | None = Field(default=None, ge=300, le=604800)

    @property
    def author_url(self) -> str:
        return channel_key(self.channel_id)

    def resolve_policy(self, parent: SourcePolicy):
        return parent.resolve(self.policy if self.policy is not None else legacy_override(self.admission))

    @model_validator(mode="after")
    def valid(self, info: ValidationInfo) -> YouTubeChannel:
        self.channel_id = (youtube_channel_locator(self.channel_id)
            if (info.context or {}).get("resolve_channel_urls") else channel_id(self.channel_id))
        if (self.initial_mode == "backfill") != (self.backfill_days is not None):
            raise ValueError("backfill requires a day count")
        if self.backfill_uploads is not None and self.initial_mode != "available":
            raise ValueError("upload-count backfill requires available initial collection")
        if self.language is not None and not CAPTION_LANGUAGE.fullmatch(self.language):
            raise ValueError("invalid caption language")
        return self


class YouTubeSettings(Config):
    channels: list[YouTubeChannel] = Field(min_length=1, max_length=100)
    language: str = Field(default="en", max_length=32)
    caption_delay_seconds: int = Field(default=DEFAULT_CAPTION_DELAY, ge=0, le=604800)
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


def resolve_channels(config: YouTubeSettings) -> tuple[dict, dict[str, dict]]:
    """Return canonical settings and verified presentation data from the same lookup."""
    channels, profiles = [], {}
    with conversion_budget(90):
        for channel in config.channels:
            if not CHANNEL_ID.fullmatch(channel.channel_id):
                sid, profile = resolve_youtube_channel(channel.channel_id)
                channel = channel.model_copy(update={"channel_id": sid})
                if profile:
                    profiles[channel_key(sid)] = profile
            channels.append(channel)
    # Revalidate after URL aliases have been resolved, including duplicate IDs.
    settings = {**config.model_dump(mode="json"),"channels":[a.model_dump(mode="json") for a in channels]}
    return YouTubeSettings.model_validate(settings).model_dump(mode="json"), profiles


def _date(text: str) -> datetime:
    date = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if date.utcoffset() is None:
        raise ValueError("YouTube publication date must be timezone-aware")
    return date


def caption_eligible_at(entry: dict, published: datetime, delay_seconds: int) -> datetime:
    """One offset from publication; subsequent attempts use only retry pacing."""
    if "retry_at" in entry:
        stored = _date(entry["retry_at"])
        # Older builds scheduled retries using the channel's (often 24 h)
        # interval. The first deferred attempt has an exact recorded time,
        # so repair its eligibility without guessing later attempt times.
        if entry.get("attempt") == 1:
            return min(stored, _date(entry["retry_started"]) + timedelta(seconds=caption_retry_seconds(1)))
        return stored
    return published + timedelta(seconds=delay_seconds)


def caption_retry_seconds(attempt: int) -> int:
    """Bounded exponential retry pacing, independent of the poll interval."""
    return min(CAPTION_RETRY_MAX_SECONDS, CAPTION_RETRY_BASE_SECONDS * 2 ** min(attempt - 1, 5))


def caption_queue(cursor: dict, delay_seconds: int, channel: str) -> list[dict]:
    """Read-only owner status from the retained, bounded provider evidence."""
    entries = cursor.get("pending", {})
    if not isinstance(entries, dict):
        return []
    items = []
    for sid, entry in entries.items():
        # A corrupt entry must not prevent the owner from inspecting or
        # deleting the connector. Poll validation still rejects corruption.
        if not VIDEO_ID.fullmatch(sid) or not isinstance(entry, dict):
            continue
        try:
            reason = entry.get("retry_kind", "initial_delay")
            if reason not in {"initial_delay", "captions", "replay"}:
                continue
            node = ET.fromstring(entry["xml"])
            if (node.tag != ATOM + "entry" or _text(node, YT + "videoId") != sid
                    or _text(node, YT + "channelId") != channel or _text(node, ATOM + "id") != f"yt:video:{sid}"):
                continue
            eligible = caption_eligible_at(entry, _date(_text(node, ATOM + "published")), delay_seconds)
        except (ValueError, TypeError, KeyError, AttributeError, ET.ParseError, OverflowError):
            continue
        title = _bounded(_text(node, ATOM + "title"), 4096) or f"YouTube video {sid}"
        items.append((eligible, sid, {"title":title, "url":f"https://{HOST}/watch?v={sid}",
                      "reason":reason, "eligible_at":eligible.isoformat(), "attempts":entry.get("attempt", 0)}))
    return [item for _, _, item in sorted(items, key=lambda row: row[:2])]


class YouTubeConnector:
    kind = "youtube"
    label = "YouTube channels"
    config_model = YouTubeSettings
    contract_version = 1
    start_modes = ("from_now", "backfill", "available")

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
            pending = {}
        else:
            if not isinstance(state, dict) or set(state) not in ({"floor", "seen", "gap_detected", "last_ids"},
                                                                      {"floor", "seen", "gap_detected", "last_ids", "pending"}):
                raise ValueError("invalid channel checkpoint")
            floor = _date(state["floor"]) if state["floor"] is not None else None
            seen = state["seen"]
            last = state["last_ids"]
            pending = dict(state.get("pending", {}))
            for sid, entry in pending.items():
                if (not VIDEO_ID.fullmatch(sid) or not isinstance(entry, dict) or
                        set(entry) not in ({"observed_at", "xml"},
                                           {"observed_at", "xml", "attempt", "retry_at", "retry_started", "retry_kind"}) or not isinstance(entry["xml"], str) or
                        _date(entry["observed_at"]) > context.started_at):
                    raise ValueError("invalid pending YouTube entry")
                if "attempt" in entry and (type(entry["attempt"]) is not int or entry["attempt"] < 1
                        or entry["retry_kind"] not in {"replay", "captions"}
                        or _date(entry["retry_started"]) > _date(entry["retry_at"])):
                    raise ValueError("invalid pending YouTube retry")
            if (not isinstance(seen, list) or len(seen) > MAX_SEEN or
                    not isinstance(last, list) or len(last) > 100 or
                    any(not isinstance(i, str) or not VIDEO_ID.fullmatch(i) for i in seen + last)
                    or type(state["gap_detected"]) is not bool):
                raise ValueError("invalid channel checkpoint")
        feed_limit = min(default_feed_bytes(), context.limits.bytes)
        raw = context.fetch(f"https://{HOST}/feeds/videos.xml?channel_id={channel.channel_id}",
                            feed_limit, HOST)
        root, nodes = parse_feed(raw, context.limits.items, max_bytes=feed_limit)
        # YouTube's feed-level ID can omit UC; entry IDs retain it.
        if root.tag != ATOM + "feed" or _text(root, YT + "channelId") not in (channel.channel_id, channel.channel_id[2:]):
            raise ValueError("YouTube feed channel identity mismatch")
        policy = channel.resolve_policy(context.policy) if context.policy else None
        discoveries, current, recorded = [], [], []
        def validate_entry(node, sid):
            if (node.tag != ATOM + "entry" or not VIDEO_ID.fullmatch(sid)
                    or _text(node, YT + "videoId") != sid
                    or _text(node, YT + "channelId") != channel.channel_id
                    or _text(node, ATOM + "id") != f"yt:video:{sid}"):
                raise ValueError("invalid YouTube feed entry identity")

        entries = []
        for node in nodes:
            sid = _text(node, YT + "videoId")
            validate_entry(node, sid)
            if sid in current:
                raise ValueError("duplicate YouTube feed entry identity")
            current.append(sid)
            published = _date(_text(node, ATOM + "published"))
            entries.append((sid, node, published))
        # Limit only the first poll. Sort verified publication timestamps
        # rather than assuming the feed is in upload order.
        count = channel.backfill_uploads if state is None else None
        selected = ({sid for sid, _, _ in sorted(
            (entry for entry in entries if entry[2] <= context.end),
            key=lambda entry: entry[2], reverse=True)[:count]}
            if count is not None else None)
        for sid, node, published in entries:
            if published > context.end:
                continue
            if sid in seen or (selected is not None and sid not in selected) or (floor is not None and published < floor):
                recorded.append(sid)
                continue
            if sid not in pending:
                # Observation time is custody evidence, not the origin of
                # the caption-generation delay. The upload timestamp governs
                # first eligibility even after downtime or a late backfill.
                pending[sid] = {"observed_at": context.started_at.isoformat(),
                                "xml": ET.tostring(node, encoding="unicode")}

        # Retain delayed evidence even if the item rolls out of the Atom
        # window before the next poll. Only admitted entries become seen.
        for sid, entry in list(pending.items()):
            if len(discoveries) >= context.limits.items:
                break
            node = ET.fromstring(entry["xml"])
            validate_entry(node, sid)
            published = _date(_text(node, ATOM + "published"))
            if context.started_at < caption_eligible_at(entry, published, config.caption_delay_seconds):
                continue
            url = f"https://{HOST}/watch?v={sid}"
            title = _bounded(_text(node, ATOM + "title"), 4096) or f"YouTube video {sid}"
            author = _bounded(_text(node, ATOM + "author/" + ATOM + "name"))
            metadata = DocumentMetadata(title, url, (author,) if author else (), published.isoformat())
            language = channel.language or config.language
            evidence = Artifact("provider_record", "youtube-entry.xml", "application/xml", entry["xml"].encode())
            request = AcquisitionRequest(locator=url, profile="youtube", language=language,
                                         observation_assets=(evidence,), youtube_completed_only=True)
            revision = fingerprint([metadata.record(include_origins=False), language])
            discoveries.append(Discovery(sid, revision, context.started_at, DocumentIdentity("youtube_video", sid),
                metadata, channel.admission or context.admission_default, request, resolved_policy=policy,
                monitoring_reason=channel.monitoring_reason, author_key=channel.author_url))
            recorded.append(sid)
            del pending[sid]
        gap = bool(state and (state["gap_detected"] or (state["last_ids"] and len(current) >= 15
                   and not set(current).intersection(state["last_ids"]))))
        # Do not expand a count-limited initial backfill when older uploads
        # reappear in subsequent feed windows. Already selected delayed
        # entries remain in pending and are processed independently.
        if selected is not None:
            floor = context.end
        next_state = {"floor": floor.isoformat() if floor else None,
                      "seen": list(dict.fromkeys(recorded + seen))[:MAX_SEEN],
                      "last_ids": current, "gap_detected": gap, "pending": pending}
        if len(json.dumps(next_state, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()) > MAX_PENDING_CURSOR_BYTES:
            raise ValueError("delayed YouTube entries exceed cursor budget; reduce the caption delay")
        return PollResult(tuple(discoveries), next_state, "provider_window",
                          feed_title=_text(root, ATOM + "title", ATOM + "author/" + ATOM + "name")[:256])


def retry_attempt(cursor: dict | None, sid: str) -> int:
    return (cursor or {}).get("pending", {}).get(sid, {}).get("attempt", 0)


def defer_acquisition(cursor: dict, previous: dict | None, sid: str, request: AcquisitionRequest,
                      observed_at: datetime, published_at: str | None, now: datetime,
                      *, replay: bool, caption_delay_seconds: int) -> bool:
    """Requeue a temporary caption/replay failure without pinning the author batch."""
    if "pending" not in cursor or not request.youtube_completed_only:
        return False
    prior = (previous or {}).get("pending", {}).get(sid, {})
    kind = "replay" if replay else "captions"
    started = _date(prior["retry_started"]) if prior.get("retry_kind") == kind else now
    if not replay and not prior.get("retry_kind") and (not published_at or
                       _date(published_at) < now - timedelta(seconds=caption_delay_seconds) - CAPTION_RETRY_WINDOW):
        return False
    window = REPLAY_RETRY_WINDOW if replay else CAPTION_RETRY_WINDOW
    if now >= started + window:
        return False
    evidence = next((a for a in request.observation_assets if a.name == "youtube-entry.xml"), None)
    if evidence is None:
        return False
    attempt = prior.get("attempt", 0) + 1
    entry = {"observed_at": prior.get("observed_at", observed_at.isoformat()),
             "xml": evidence.data.decode(), "attempt": attempt,
             "retry_started": started.isoformat(), "retry_kind": kind,
             "retry_at": (now + timedelta(seconds=caption_retry_seconds(attempt))).isoformat()}
    updated = {**cursor, "seen": [v for v in cursor["seen"] if v != sid],
               "pending": {**cursor["pending"], sid: entry}}
    if len(json.dumps(updated, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()) > MAX_PENDING_CURSOR_BYTES:
        return False
    cursor.update(updated)
    return True
