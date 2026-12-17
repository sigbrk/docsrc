"""Substack publication monitoring via public feeds.

The publication watch key is independent of how future authorized content
is obtained. Feed records keep the same identity as generic RSS captures.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import Field, field_validator

from .rss import RSSConnector, RSSFeed, RSSSettings, feed_endpoint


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


class SubstackConnector(RSSConnector):
    kind = "substack"
    label = "Substack"
    config_model = SubstackSettings
