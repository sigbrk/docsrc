"""Explicit link-only producer; never retrieves content."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlsplit

from docsrc.acquisition.network import clean_url
from docsrc.acquisition.render import markdown_text
from docsrc.core.models import DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity


def bookmark(locator: str) -> DocumentPacket:
    url = clean_url(locator)
    # No claim of verified canonical website identity or automatic merge with retrieved content.
    return DocumentPacket(
        DocumentIdentity("bookmark", url), DocumentMetadata(title=urlsplit(url).hostname or url, source_url=url),
        ("Bookmark (not retrieved): " + markdown_text(url) + "\n").encode(),
        (), "bookmark", Provenance("bookmark", datetime.now(timezone.utc)),
    )
