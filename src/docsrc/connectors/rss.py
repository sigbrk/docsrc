"""RSS/Atom discovery with connector-owned per-author admission."""
from __future__ import annotations

from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Callable, Literal
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from pydantic import Field, model_validator

from docsrc.acquisition.network import clean_url, configured_mib, MAX_EXACT_JSON_INTEGER, ProviderResponseError
from docsrc.acquisition.render import markdown_text, plain_html
from docsrc.core.admission_policy import PolicyOverride, SourcePolicy, legacy_override
from docsrc.core.models import (
    AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket,
    Provenance, DocumentIdentity, fingerprint,
)
from .base import Config, SourceMetadata, Discovery, PollContext, PollResult

ATOM = "{http://www.w3.org/2005/Atom}"
DC = "{http://purl.org/dc/elements/1.1/}"
TOMBSTONE = "{http://purl.org/atompub/tombstones/1.0}deleted-entry"
FEED_KINDS = frozenset({"rss", "substack"})
# Full-text feeds may include several dozen lengthy articles; retain
# bounded parsing while allowing materially larger legitimate responses.
DEFAULT_FEED_BYTES = 8 * 1024 * 1024
DEFAULT_ITEM_BYTES = 2 * 1024 * 1024
CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
PODCAST = "{https://podcastindex.org/namespace/1.0}"


def default_feed_bytes() -> int:
    return configured_mib("DOCSRC_RSS_MAX_FEED_MIB", DEFAULT_FEED_BYTES)


def default_item_bytes() -> int:
    return configured_mib("DOCSRC_RSS_MAX_ITEM_MIB", DEFAULT_ITEM_BYTES)


def feed_endpoint(value: str) -> str:
    value = clean_url(value)
    url = urlsplit(value)
    if url.scheme != "https" or url.query or url.fragment or url.port not in (None, 443):
        raise ValueError("expected a fixed HTTPS feed without credentials")
    return value


class RSSFeed(SourceMetadata):
    endpoint: str = Field(max_length=2048)
    author_policies: dict[str, AdmissionPolicy] = Field(default_factory=dict, max_length=100)
    author_overrides: dict[str, PolicyOverride] = Field(default_factory=dict, max_length=100)
    acquisition: Literal["provider_record", "fetch_link", "bookmark_link"] = "provider_record"
    max_feed_bytes: int = Field(default_factory=default_feed_bytes, ge=1, le=MAX_EXACT_JSON_INTEGER)
    max_item_bytes: int = Field(default_factory=default_item_bytes, ge=1, le=MAX_EXACT_JSON_INTEGER)

    enabled: bool = True
    admission: AdmissionPolicy | None = None
    policy: PolicyOverride | None = None
    initial_mode: Literal["available", "from_now"] | None = None
    poll_interval_seconds: int | None = Field(default=None, ge=300, le=604800)

    @property
    def author_url(self) -> str:
        return self.endpoint

    @property
    def priority(self) -> bool:
        return False

    @property
    def backfill_days(self) -> None:
        return None

    def resolve_policy(self, parent: SourcePolicy) -> SourcePolicy:
        return parent.resolve(self.policy if self.policy is not None else legacy_override(self.admission))

    @model_validator(mode="after")
    def valid(self) -> RSSFeed:
        self.endpoint = feed_endpoint(self.endpoint)
        normalized = {}
        for key, policy in self.author_policies.items():
            name = key.strip().casefold()
            if not name or len(name.encode()) > 256 or any(ord(c) < 32 for c in name) or name in normalized:
                raise ValueError("invalid or ambiguous feed author policy")
            normalized[name] = policy
        self.author_policies = normalized
        overrides={}
        for key,policy in self.author_overrides.items():
            name=key.strip().casefold()
            if not name or len(name.encode())>256 or any(ord(c)<32 for c in name) or name in overrides:
                raise ValueError("invalid or ambiguous feed author override")
            overrides[name]=policy
        self.author_overrides=overrides
        return self



class RSSSettings(Config):
    feeds: list[RSSFeed] = Field(min_length=1, max_length=100)

    @model_validator(mode="before")
    @classmethod
    def single_feed_shorthand(cls, value):
        # Preserve existing CLI/TOML input syntax; persisted settings are
        # always normalized to the watch list.
        if isinstance(value, dict) and "endpoint" in value and "feeds" not in value:
            return {"feeds": [value]}
        return value

    @model_validator(mode="after")
    def unique(self) -> RSSSettings:
        if len({f.endpoint for f in self.feeds}) != len(self.feeds):
            raise ValueError("duplicate watched feed")
        return self

    @property
    def accounts(self) -> list[RSSFeed]:
        return self.feeds


def feed_item_identity(endpoint: str, provider_item_id: str) -> DocumentIdentity:
    """Shared identity for the same verified publication feed and item ID."""
    return DocumentIdentity("feed_item", fingerprint([endpoint, provider_item_id]))


def receipt_key(endpoint: str, item_key: str) -> str:
    return fingerprint([endpoint, item_key])


def publication_date(value: str) -> datetime | None:
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return date if date and date.utcoffset() is not None else None

def _text(node: ET.Element, *paths: str) -> str:
    for path in paths:
        child = node.find(path)
        if child is not None:
            return "".join(child.itertext()).strip()
    return ""


def _bounded(text: str, limit: int = 512) -> str:
    return text.encode()[:limit].decode("utf-8", "ignore").strip()


def item_key(node: ET.Element) -> str:
    key = node.findtext("guid") or node.findtext(ATOM + "id") or node.get("ref") or node.findtext("link")
    if not key or not key.strip() or len(key.encode()) > 2048 or any(ord(c) < 32 for c in key):
        raise ValueError("missing bounded feed identity")
    return key


def feed_nodes(raw: bytes, limit: int = 100, *, max_bytes: int | None = None) -> list[ET.Element]:
    return parse_feed(raw, limit, max_bytes=max_bytes)[1]


def parse_feed(raw: bytes, limit: int, *, max_bytes: int | None) -> tuple[ET.Element, list[ET.Element]]:
    size = default_feed_bytes() if max_bytes is None else max_bytes
    if not raw or len(raw) > size:
        raise ProviderResponseError(f"feed is empty or exceeds configured feed byte budget ({size} bytes)")
    text = raw.decode("utf-8-sig")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ValueError("unsupported feed declaration")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError("invalid feed XML") from exc
    if root.tag == "rss" and root.find("channel") is not None:
        nodes = root.findall("channel/item")
    elif root.tag == ATOM + "feed":
        nodes = [n for n in root if n.tag in {ATOM + "entry", TOMBSTONE}]
    else:
        raise ValueError("unrecognized feed")
    if len(nodes) > min(limit, 100):
        raise ValueError("feed exceeds batch budget")
    if len({item_key(node) for node in nodes}) != len(nodes):
        raise ValueError("ambiguous duplicate feed identity")
    return root, nodes


def _details(node: ET.Element, *, render: Callable[[str], str] = plain_html) -> tuple[DocumentMetadata, str, bool]:
    authors = tuple(dict.fromkeys(_bounded(n.text.strip()) for n in
        node.findall("author") + node.findall(DC + "creator") + node.findall(ATOM + "author/" + ATOM + "name")
        if n.text and n.text.strip()))[:100]
    locator = node.findtext("link") or next((n.get("href") for n in node.findall(ATOM + "link")
        if n.get("rel", "alternate") == "alternate" and n.get("href")), None)
    try:
        locator = clean_url(locator) if locator else None
    except ValueError:
        locator = None
    retracted = node.tag == TOMBSTONE
    title = _bounded(_text(node, "title", ATOM + "title"), 2048) or (
        "Feed retraction" if retracted else "Feed item")
    raw = _text(node, CONTENT + "encoded", ATOM + "content") or _text(node, "description", ATOM + "summary")
    description = render(raw)
    published = _bounded(_text(node, "pubDate", ATOM + "published", ATOM + "updated"))
    return DocumentMetadata(title, locator, authors, published or None), description, retracted


class RSSConnector:
    kind = "rss"
    label = "RSS / Atom"
    config_model = RSSSettings
    contract_version = 1
    start_modes = ("available", "from_now")

    @staticmethod
    def description_markdown(raw: str) -> str:
        return markdown_text(plain_html(raw))

    def identity_scope(self, config: RSSSettings) -> str:
        return "feed-watch-list-v1"

    def hosts(self, config: RSSSettings) -> frozenset[str]:
        return frozenset(urlsplit(feed.endpoint).hostname or "" for feed in config.feeds)

    def intake_tags(self, node: ET.Element, metadata: DocumentMetadata) -> tuple[str, ...]:
        """Provider-specific annotations, separate from verified feed metadata."""
        return ()

    def poll(self, config: RSSSettings, context: PollContext) -> PollResult:
        if len(config.feeds) != 1:
            raise ValueError("each RSS poll requires one selected feed")
        config = config.feeds[0]
        feed_limit = min(config.max_feed_bytes, context.limits.bytes)
        raw = context.fetch(config.endpoint, feed_limit, urlsplit(config.endpoint).hostname or "")
        root, nodes = parse_feed(raw, context.limits.items, max_bytes=feed_limit)
        feed_evidence = Artifact("provider_response", "feed.xml", "application/xml", raw)
        discoveries = []
        cursor=context.cursor
        if cursor is not None and (not isinstance(cursor,dict) or set(cursor)-{"baseline_ids","baseline"}):
            raise ValueError("invalid RSS checkpoint")
        def hashes(field: str) -> set[str]:
            values=(cursor or {}).get(field,[])
            if not isinstance(values,list) or len(values)>100 or any(
                not isinstance(v,str) or len(v)!=64 or any(c not in "0123456789abcdef" for c in v) for v in values):
                raise ValueError("invalid RSS baseline")
            return set(values)
        baseline = hashes("baseline_ids")
        # An upgraded v26 checkpoint only knows revision hashes, not GUIDs.
        old_baseline = hashes("baseline")
        initial = context.initial_mode == "from_now" and context.cursor is None
        feed_policy = config.resolve_policy(context.policy) if context.policy else None
        for node in nodes:
            key = item_key(node)
            payload = ET.tostring(node, encoding="utf-8")
            if len(payload) > config.max_item_bytes:
                raise ProviderResponseError(f"feed item exceeds configured max_item_bytes ({config.max_item_bytes} bytes)")
            revision = fingerprint([key, payload.hex()])
            key_hash = fingerprint(key)
            if initial or revision in old_baseline:
                baseline.add(key_hash)
                old_baseline.discard(revision)
            if key_hash in baseline:
                continue
            identity = feed_item_identity(config.endpoint, key)
            metadata, description, retracted = _details(node, render=self.description_markdown)
            artifact = Artifact("provider_record", "item.xml", "application/xml", payload)
            admission = config.admission or context.admission_default
            author_key=metadata.authors[0].strip().casefold() if len(metadata.authors)==1 else None
            override=None
            if author_key:
                legacy=config.author_policies.get(author_key)
                admission=legacy or admission
                override=config.author_overrides.get(author_key)
                if override is None:
                    override=legacy_override(legacy)
            policy=feed_policy.resolve(override) if feed_policy else None
            if retracted:
                admission = AdmissionPolicy.STAGE
                if policy is not None:
                    policy=policy.model_copy(update={"admission":"review"})
            if config.acquisition != "provider_record" and metadata.source_url and not retracted:
                item = AcquisitionRequest(metadata.source_url,
                    "auto" if config.acquisition == "fetch_link" else "bookmark",
                    observation_assets=(artifact, feed_evidence))
            else:
                if config.acquisition != "provider_record":
                    admission = AdmissionPolicy.STAGE
                    if policy is not None:
                        policy=policy.model_copy(update={"admission":"review"})
                body = ["# " + markdown_text(metadata.title), ""]
                if metadata.authors:
                    body.extend(["Author: " + markdown_text(", ".join(metadata.authors)), ""])
                if metadata.published_at:
                    body.extend(["Published: " + markdown_text(metadata.published_at), ""])
                if metadata.source_url:
                    body.extend(["Source: " + markdown_text(metadata.source_url), ""])
                body.extend([description or "Feed metadata only.", "",
                    "Coverage: feed item (not verified full article)."])
                item = DocumentPacket(identity, metadata, "\n".join(body).encode(), (artifact,),
                    "feed_item_only", Provenance("rss_atom", context.started_at, "XML item serialization from feed response"),
                    (feed_evidence,))
            discoveries.append(Discovery(key, revision, context.started_at, identity, metadata,
                admission, item, "retracted" if retracted else "upsert", artifact.digest,
                resolved_policy=policy,author_key=author_key,
                intake_tags=self.intake_tags(node, metadata) if not retracted else ()))
        cursor = {"baseline_ids": sorted(baseline)}
        if old_baseline:
            cursor["baseline"] = sorted(old_baseline)
        return PollResult(tuple(discoveries), cursor, "provider_window",
                          feed_title=_text(root, "channel/title", ATOM + "title")[:256])
