"""RSS/Atom discovery with connector-owned per-author admission."""
from __future__ import annotations

from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from pydantic import Field, model_validator

from docsrc.acquisition.network import clean_url
from docsrc.acquisition.render import markdown_text, plain_html
from docsrc.core.admission_policy import PolicyOverride,legacy_override
from docsrc.core.models import (
    AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket,
    Provenance, DocumentIdentity, fingerprint,
)
from .base import Config, SourceMetadata, Discovery, PollContext, PollResult
from typing import Literal

ATOM = "{http://www.w3.org/2005/Atom}"
DC = "{http://purl.org/dc/elements/1.1/}"
TOMBSTONE = "{http://purl.org/atompub/tombstones/1.0}deleted-entry"
MAX_FEED = 1024 * 1024
MAX_ITEM = 512 * 1024
PODCAST = "{https://podcastindex.org/namespace/1.0}"


class RSSSettings(SourceMetadata):
    endpoint: str = Field(max_length=2048)
    author_policies: dict[str, AdmissionPolicy] = Field(default_factory=dict, max_length=100)
    author_overrides: dict[str, PolicyOverride] = Field(default_factory=dict, max_length=100)
    acquisition: Literal["provider_record", "fetch_link", "bookmark_link"] = "provider_record"

    @model_validator(mode="after")
    def valid(self) -> RSSSettings:
        self.endpoint = clean_url(self.endpoint)
        url = urlsplit(self.endpoint)
        if url.scheme != "https" or url.query or url.fragment or url.port not in (None, 443):
            raise ValueError("expected a fixed HTTPS feed without credentials")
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


def feed_nodes(raw: bytes, limit: int = 100) -> list[ET.Element]:
    if not raw or len(raw) > MAX_FEED:
        raise ValueError("feed exceeds byte budget")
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
    return nodes


def _details(node: ET.Element) -> tuple[DocumentMetadata, str, bool]:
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
    description = plain_html(_text(node, "description", ATOM + "summary", ATOM + "content"))
    published = _bounded(_text(node, "pubDate", ATOM + "published", ATOM + "updated"))
    return DocumentMetadata(title, locator, authors, published or None), description, retracted


class RSSConnector:
    kind = "rss"
    label = "RSS / Atom"
    config_model = RSSSettings
    contract_version = 1
    start_modes = ("available", "from_now")

    def identity_scope(self, config: RSSSettings) -> str:
        return config.endpoint

    def hosts(self, config: RSSSettings) -> frozenset[str]:
        return frozenset({urlsplit(config.endpoint).hostname or ""})

    def poll(self, config: RSSSettings, context: PollContext) -> PollResult:
        raw = context.fetch(config.endpoint, MAX_FEED, urlsplit(config.endpoint).hostname or "")
        nodes = feed_nodes(raw, context.limits.items)
        feed_evidence = Artifact("provider_response", "feed.xml", "application/xml", raw)
        discoveries = []
        revisions = []
        skip = set(context.cursor.get("baseline", [])) if isinstance(context.cursor, dict) else set()
        for node in nodes:
            key = item_key(node)
            payload = ET.tostring(node, encoding="utf-8")
            if len(payload) > MAX_ITEM:
                raise ValueError("feed item exceeds budget")
            revision = fingerprint([key, payload.hex()])
            revisions.append(revision)
            if revision in skip:
                continue
            identity = DocumentIdentity("feed_item", fingerprint([config.endpoint, key]))
            metadata, description, retracted = _details(node)
            artifact = Artifact("provider_record", "item.xml", "application/xml", payload)
            admission = context.admission_default
            author_key=metadata.authors[0].strip().casefold() if len(metadata.authors)==1 else None
            override=None
            if author_key:
                legacy=config.author_policies.get(author_key)
                admission=legacy or admission
                override=config.author_overrides.get(author_key)
                if override is None:
                    override=legacy_override(legacy)
            policy=context.policy.resolve(override) if context.policy else None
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
                body.extend([markdown_text(description) if description else "Feed metadata only.", "",
                    "Coverage: feed item (not verified full article)."])
                item = DocumentPacket(identity, metadata, "\n".join(body).encode(), (artifact,),
                    "feed_item_only", Provenance("rss_atom", context.started_at, "XML item serialization from feed response"),
                    (feed_evidence,))
            discoveries.append(Discovery(key, revision, context.started_at, identity, metadata,
                admission, item, "retracted" if retracted else "upsert", artifact.digest,
                resolved_policy=policy,author_key=author_key))
        if context.initial_mode == "from_now" and context.cursor is None:
            return PollResult((), {"baseline": revisions}, "provider_window")
        return PollResult(tuple(discoveries), context.cursor, "provider_window")
