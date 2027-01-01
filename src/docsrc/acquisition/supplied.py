"""Document packets from supplied content and explicit bookmarks."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlsplit

from docsrc.acquisition.network import clean_url
from docsrc.acquisition.render import article_blocks, markdown_text
from docsrc.core.models import Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, fingerprint

TWEET_FALLBACK_ROLE = "visible_post_fallback"
TWEET_FALLBACK_PRODUCER = "browser-x-post-fallback"


def snapshot_packet(metadata: DocumentMetadata, scope: str, original: Artifact,
                    provenance: Provenance, *, structured_article: bool = False) -> DocumentPacket:
    # Unverified browser text has its own identity and cannot replace a native record.
    identity = DocumentIdentity("browser_snapshot", fingerprint({
        "locator": metadata.source_url, "scope": scope, "sha256": original.digest,
    }))
    coverage = "excerpt" if scope == "selection" else ("full_text" if metadata.source_url is None else "partial")
    render = article_blocks if structured_article else markdown_text
    return DocumentPacket(identity, metadata, (render(original.data.decode()) + "\n").encode(),
                          (original,), coverage, provenance)


def bookmark(locator: str) -> DocumentPacket:
    url = clean_url(locator)
    # No claim of verified canonical website identity or automatic merge with retrieved content.
    return DocumentPacket(
        DocumentIdentity("bookmark", url), DocumentMetadata(title=urlsplit(url).hostname or url, source_url=url),
        ("Bookmark (not retrieved): " + markdown_text(url) + "\n").encode(),
        (), "bookmark", Provenance("bookmark", datetime.now(timezone.utc)),
    )
