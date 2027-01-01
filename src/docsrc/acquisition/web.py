"""Bounded public web retrieval and inert HTML normalization."""
from __future__ import annotations

from datetime import datetime, timezone
from .html_text import PageText
from urllib.parse import urljoin, urlsplit, urlunsplit

from docsrc.core.commands import CoreError
from docsrc.core.models import AcquisitionRequest, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from .network import Redirect, clean_url, fetch
from .render import ArticleText, markdown_text
from .substack import native_host
from .attribution import deterministic_web_author
from .documents import document, readable_text

MAX_WEB_BYTES = 8 * 1024 * 1024
MEDIA = ("text/html", "application/xhtml+xml", "text/plain", "application/pdf")


def _visible(parts: list[str]) -> str:
    return "\n\n".join(line for raw in "".join(parts).splitlines() if (line := " ".join(raw.split())))


def _without_fragment(url: str) -> str:
    parsed = urlsplit(clean_url(url))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def retrieve(locator: str, *, allow_url=None) -> tuple[str, str, bytes]:
    """Revalidate every redirect; never send credentials or downgrade HTTPS."""
    from .dispatch import url_profile, UnsupportedProfile
    url = _without_fragment(locator)
    seen = set()
    for _ in range(4):
        if url in seen:
            raise CoreError("web redirect loop")
        seen.add(url)
        if url_profile(url) != "website" or (allow_url is not None and not allow_url(url)):
            raise UnsupportedProfile("redirect requires a specialized provider profile")
        try:
            media, data = fetch(url, MAX_WEB_BYTES, urlsplit(url).hostname or "", content_type=MEDIA)
            return url, media, data
        except Redirect as redirect:
            next_url = _without_fragment(urljoin(url, redirect.location))
            if urlsplit(url).scheme == "https" and urlsplit(next_url).scheme != "https":
                raise CoreError("HTTPS downgrade redirect denied")
            url = next_url
    raise CoreError("web redirect limit exceeded")


def website(request: AcquisitionRequest, *, allow_url=None) -> DocumentPacket:
    if request.locator is None:
        assert request.file is not None
        asset = request.file
        url = None
        media, data = "text/html", asset.data
    else:
        url, media, data = retrieve(request.locator, allow_url=allow_url) if allow_url else retrieve(request.locator)
        name = {"text/html": "response.html", "application/xhtml+xml": "response.xhtml",
                "text/plain": "response.txt", "application/pdf": "response.pdf"}[media]
        asset = Artifact("original", name, media, data)
    authors: tuple[str, ...] = ()
    published = None
    title = urlsplit(url).hostname if url else asset.name
    if media == "application/pdf":
        from dataclasses import replace
        packet = document(asset)
        return replace(packet, identity=DocumentIdentity("web", url),
                       metadata=replace(packet.metadata, source_url=url),
                       provenance=Provenance("web-pdf-text-layer", datetime.now(timezone.utc)))
    structured = None
    if media == "text/plain":
        body = readable_text(data).strip()
    else:
        decoded = readable_text(data)
        parsed = urlsplit(url) if url else None
        post = parsed and parsed.path.startswith("/p/") and native_host(parsed.hostname or "")
        parser = ArticleText(prefer_article=True) if post else PageText(prefer_article=url is not None)
        parser.feed(decoded)
        parser.close()
        if not parser.has_markup:
            raise ValueError("response is not recognizable HTML")
        # Supplied HTML retains the original extractor's visible-text
        # semantics. New direct-URL capture keeps its article-focused mode.
        body = (_visible(parser.main) or _visible(parser.text)) if url else _visible(parser.text)
        if isinstance(parser, ArticleText):
            structured = parser.markdown()
        title = (parser.metadata.get("og:title") or " ".join("".join(parser.title).split())
                 or title)
        author = parser.metadata.get("author") or parser.metadata.get("article:author")
        if not author:
            author = deterministic_web_author({"title":title,"source":url or ""},body)
        authors = (author,) if author and len(author.encode()) <= 512 else ()
        published = parser.metadata.get("article:published_time") or parser.metadata.get("date")
    if not body or "\x00" in body:
        raise CoreError("no readable web content; nothing saved")
    identity = DocumentIdentity("web", url) if url else DocumentIdentity("file", asset.digest)
    title = (title or asset.name).encode()[:4096].decode("utf-8", errors="ignore")
    return DocumentPacket(
        identity, DocumentMetadata(title, source_url=url, authors=authors, published_at=published),
        ((structured or markdown_text(body)) + "\n").encode(), (asset,), "partial",
        Provenance("visible-web-text", datetime.now(timezone.utc)),
    )
