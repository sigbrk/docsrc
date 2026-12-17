"""Substack publication monitoring via public feeds.

The publication watch key is independent of how future authorized content
is obtained. Feed records keep the same identity as generic RSS captures.
"""
from __future__ import annotations

from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

from pydantic import Field, field_validator

from docsrc.acquisition.html_text import PageText
from docsrc.acquisition.network import clean_url
from docsrc.core.models import DocumentMetadata
from .rss import CONTENT, RSSConnector, RSSFeed, RSSSettings, feed_endpoint, _text

LIKELY_PAID_PREVIEW = "substack/likely-paid-preview"


def publication_feed(value: str) -> str:
    """Accept a publication homepage or an explicit public /feed endpoint.

    Custom domains require an explicit feed URL; do not guess whether an
    arbitrary site's homepage belongs to Substack.
    """
    url = urlsplit(feed_endpoint(value))
    host = url.hostname or ""
    native = host.endswith(".substack.com") and host.count(".") == 2 and host != "www.substack.com"
    if url.path in ("/feed", "/feed/") and host not in {"substack.com", "www.substack.com"}:
        return url._replace(path="/feed").geturl()
    if native and url.path == "/":
        return url._replace(path="/feed").geturl()
    raise ValueError("expected a Substack publication homepage or explicit HTTPS /feed URL")


class SubstackPublication(RSSFeed):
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
    label = "Substack"
    config_model = SubstackSettings

    def intake_tags(self, node: ET.Element, metadata: DocumentMetadata) -> tuple[str, ...]:
        return (LIKELY_PAID_PREVIEW,) if likely_paid_preview(node, metadata.source_url) else ()
