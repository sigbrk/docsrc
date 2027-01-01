"""Substack publication monitoring and opt-in subscriber article retrieval.

The publication watch key is independent of how future authorized content
is obtained. Feed records keep the same identity as generic RSS captures.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

from pydantic import Field, field_validator

from docsrc.acquisition.html_text import PageText
from docsrc.acquisition.network import clean_url, MAX_EXACT_JSON_INTEGER
from docsrc.acquisition.render import article_html, plain_html, markdown_text
from docsrc.acquisition.substack import (default_post_bytes, GATED_AUDIENCES, PAID_AUDIENCES, SubstackAccessError,
    check_session_cookie, publication_host, post_endpoint, parse_post, verify_body)
from docsrc.core.models import Artifact, DocumentMetadata, DocumentPacket, Provenance, fingerprint
from .base import ArchiveOptions, Discovery, Fetcher, PollContext, PollResult
from .rss import CONTENT, RSSConnector, RSSFeed, RSSSettings, feed_endpoint, _text

LIKELY_PAID_PREVIEW = "substack/likely-paid-preview"


class SubstackCookieDiagnostics:
    """Recheck local failures against the current service filesystem, once per host per response."""

    def __init__(self, state: Path):
        self.state=state
        self.checks: dict[str,dict]={}

    def current(self, failure: dict | None, source: str | None=None) -> dict | None:
        if not failure:
            return failure
        code=failure.get("code")
        legacy=(code=="substack_access_unverified" and (failure.get("detail") or "").endswith(
            "Check the selected installation and any path override."))
        if code!="substack_cookie_lookup_failed" and not legacy:
            return failure
        source=source or failure.get("author_url") or failure.get("author_key") or failure.get("source")
        try:
            host=urlsplit(source if "://" in source else "//"+source).hostname if source else None
        except ValueError:
            return failure
        if not host or not publication_host(host):
            return failure
        if host not in self.checks:
            self.checks[host]=check_session_cookie(host,installation_state=self.state)
        check=self.checks[host]
        if check["status"]=="readable":
            return None
        return {**failure,"code":"substack_cookie_lookup_failed","phase":"credentials","detail":check["detail"]}

    def apply(self, view: dict) -> None:
        """Update the presentation without changing retry state or diagnostic history."""
        for source in [view,*view.get("authors",[])]:
            endpoint=source.get("author_url")
            recorded=source.get("last_poll_error")
            if recorded:
                current=self.current(recorded,endpoint)
                source["last_poll_error"]=current
                if source.get("error_code") and source["error_code"]==recorded.get("code"):
                    source["error_code"]=current["code"] if current else None
                    if current is None:
                        source["failure_count"]=0
                        source.pop("error_detail",None)
            job=source.get("archive")
            if job and job.get("last_error"):
                current=self.current(job["last_error"],endpoint)
                source["archive"]={**job,"last_error":current,
                                   "can_skip":job["can_skip"] and current is not None}
        for bucket in view["poll_activity"]["buckets"]:
            bucket["errors"]=[current for error in bucket["errors"] if (current:=self.current(error)) is not None]


def subscriber_revision(revision: str) -> str:
    return fingerprint([revision, "substack-subscriber-v1"])


def publication_feed(value: str) -> str:
    """Normalize the explicitly selected native or custom publication origin.

    The subsequent anonymous poll validates its actual XML feed; no inferred
    provider association or cross-origin redirect is trusted here.
    """
    url = urlsplit(feed_endpoint(value))
    if publication_host(url.hostname or "") and url.path in ("/", "/feed", "/feed/"):
        return url._replace(path="/feed").geturl()
    raise ValueError("expected a Substack publication homepage or explicit HTTPS /feed URL")


class SubstackPublication(RSSFeed):
    initial_archive: ArchiveOptions | None = Field(default=None, exclude_if=lambda value: value is None)
    acquisition: Literal["provider_record", "fetch_link", "bookmark_link", "subscriber"] = "provider_record"
    skip_paid_previews: bool = False
    max_article_bytes: int = Field(default_factory=default_post_bytes, ge=1, le=MAX_EXACT_JSON_INTEGER)
    # Accept old connector definitions without imposing a lifetime archive limit.
    archive_max_pages: int | None = Field(default=None,exclude=True)

    @field_validator("endpoint")
    @classmethod
    def normalize_publication(cls, value: str) -> str:
        return publication_feed(value)


class SubstackSettings(RSSSettings):
    feeds: list[SubstackPublication] = Field(min_length=1, max_length=100)


class _TerminalLink(PageText):
    """Track the last visible anchor, not occurrences of words in the article."""
    def __init__(self):
        super().__init__()
        self.href: str | None = None
        self.anchor_text: list[str] = []
        self.last_link: tuple[str, str] | None = None

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if not self.hidden:
            if tag == "a":
                self.href = dict(attrs).get("href") or ""
                self.anchor_text = []
                self.last_link = None
            elif self.href is None and tag in {"img", "video", "audio", "hr", "embed"}:
                self.last_link = None

    def handle_data(self, data):
        super().handle_data(data)
        if not self.hidden:
            if self.href is not None:
                self.anchor_text.append(data)
            elif data.strip():
                self.last_link = None

    def handle_endtag(self, tag):
        hidden = bool(self.hidden)
        super().handle_endtag(tag)
        if tag == "a" and not hidden and self.href is not None:
            self.last_link = (self.href, " ".join("".join(self.anchor_text).split()))
            self.href = None


def likely_paid_preview(node: ET.Element, source_url: str | None) -> bool:
    """Best-effort, positive-only signal from Substack's public RSS body.

    Paid previews commonly end with a generated Read more link to the
    same post. This is not a documented access field; missing markers do
    not prove that a post is free, and authors can write identical links.
    """
    if not source_url:
        return False
    html = _text(node, CONTENT + "encoded")
    if not html:
        return False
    return _terminal_preview(html, source_url)


def _terminal_preview(html: str, source_url: str) -> bool:
    parser = _TerminalLink()
    try:
        parser.feed(html)
        parser.close()
        if parser.href is not None or not parser.last_link:
            return False
        href, label = parser.last_link
        if label.casefold() != "read more" or not urlsplit(href).path:
            return False
        original = urlsplit(clean_url(source_url))
        target = urlsplit(clean_url(urljoin(source_url, href)))
        # Ignore ordinary tracking parameters, not origin or post path.
        return (original.scheme == target.scheme == "https"
                and original.netloc == target.netloc
                and original.path.startswith("/p/")
                and original.path.rstrip("/") == target.path.rstrip("/"))
    except (ValueError, UnicodeError):
        return False


class SubstackConnector(RSSConnector):
    kind = "substack"
    description_markdown = staticmethod(article_html)
    label = "Substack"
    config_model = SubstackSettings

    def intake_tags(self, node: ET.Element, metadata: DocumentMetadata) -> tuple[str, ...]:
        return (LIKELY_PAID_PREVIEW,) if likely_paid_preview(node, metadata.source_url) else ()

    def poll(self, config: SubstackSettings, context: PollContext) -> PollResult:
        if len(config.feeds) != 1:
            raise ValueError("each Substack poll requires one selected publication")
        publication = config.feeds[0]
        if publication.acquisition != "subscriber":
            result = super().poll(config, context)
            if publication.skip_paid_previews:
                # A prospective filter, not a permanent GUID baseline: a
                # revised or subsequently authorized post remains eligible.
                result = replace(result, items=tuple(item for item in result.items
                    if LIKELY_PAID_PREVIEW not in item.intake_tags))
            return result
        # Discovery is still anonymous RSS; preserve its GUID identity and
        # cursor. A separate receipt revision permits an existing preview to
        # be upgraded without replaying it or producing a second document.
        discovery = config.model_copy(update={"feeds": [
            publication.model_copy(update={"acquisition":"provider_record"})]})
        result = super().poll(discovery, context)
        return replace(result, items=tuple(
            replace(item, revision_key=subscriber_revision(item.revision_key))
            if item.change == "upsert" else item for item in result.items))

    def acquire_subscriber(self, item: Discovery, publication: SubstackPublication, get: Fetcher) -> Discovery:
        result=self.acquire_article(item,publication,get)
        assert result is not None  # Only anonymous revalidation can skip a gate.
        return result

    def acquire_article(self, item: Discovery, publication: SubstackPublication, get: Fetcher, *,
                        public_only: bool=False) -> Discovery | None:
        if not isinstance(item.input, DocumentPacket) or not item.metadata.source_url:
            raise SubstackAccessError("Substack article acquisition requires a verified RSS post URL.")
        host = urlsplit(publication.endpoint).hostname or ""
        canonical, endpoint = post_endpoint(item.metadata.source_url, host)
        node = ET.fromstring(item.input.assets[0].data)
        preview = plain_html(_text(node, CONTENT + "encoded", "description"))
        try:
            raw=get(endpoint,publication.max_article_bytes,host)
        except HTTPError as error:
            if public_only and error.code in (401,403):
                return None
            raise
        post=parse_post(raw,canonical)
        # A formerly free post may have become gated. Do not replace the
        # archived body with a preview or try subscriber credentials.
        if public_only and post.audience!="everyone":
            return None
        verify_body(post, preview)
        if post.audience in GATED_AUDIENCES and _terminal_preview(post.html, canonical):
            raise SubstackAccessError("Subscriber body still contains the public preview marker.")
        packet, tags = article_packet(item.identity, item.metadata, post, item.observed_at,
                                      item.input.assets, item.input.observation_assets,
                                      producer="substack-public" if public_only else "substack-subscriber")
        return replace(item, input=packet, intake_tags=tags)


def article_packet(identity, metadata, post, observed_at, assets=(), observation_assets=(), *,
                   producer="substack-subscriber"):
    """Shared verified article representation for live and historical intake."""
    tags = ("substack/subscriber-acquired",) if post.audience in GATED_AUDIENCES else ()
    if post.audience in PAID_AUDIENCES:
        tags = ("substack/paid", *tags)
    markdown = ("# " + markdown_text(metadata.title) + "\n\n" +
                article_html(post.html) + "\n").encode()
    # Keep exact author HTML; word counts are corroboration, not proof of
    # completeness. Never retain personalized response JSON.
    body = Artifact("original", "substack-post.html", "text/html", post.html.encode())
    packet = DocumentPacket(identity, metadata, markdown, (*assets, body), "partial",
        Provenance(producer, observed_at,
                   f"Verified same-post API body; audience={post.audience}; post_id={post.id}; "
                   f"body_words={post.words}; reported_words={post.reported_words}"),
        observation_assets)
    return packet, tags
