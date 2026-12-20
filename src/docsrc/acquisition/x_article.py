"""Render a browser-supplied X Article and optionally retain its public images."""
from collections.abc import Callable
from dataclasses import replace
import re
from urllib.parse import parse_qsl, urlsplit

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, MAX_PACKET_BYTES, artifact_limit, packet_limit
from docsrc.core.models import Artifact, DocumentPacket
from .render import markdown_text
from .tweet import MEDIA_TYPES, _archive_media, _bounded_transport, fetch_staged_tweet_image
from .tweet_identity import live_status_id

EXTRACTOR = "x_article_dom"
IMAGE = re.compile(r"!\[Article image\]\(<(https://[^<>\s]{1,512})>\)")
IMAGE_OPTIONS = {"format": r"jpe?g|png|webp|gif|avif", "name": r"orig|large|medium|small|thumb|\d{2,4}x\d{2,4}"}
ARTICLE_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
MEDIA_PATH = re.compile(r"/[A-Za-z0-9_]{1,15}/article/([0-9]{1,25})/media/([0-9]{1,25})/?")


def article_id(locator: str | None) -> str | None:
    if locator is None:
        return None
    parts = urlsplit(locator)
    if parts.scheme != "https" or parts.hostname not in ARTICLE_HOSTS or parts.username is not None or parts.port not in (None, 443):
        return None
    match = re.fullmatch(r"/[A-Za-z0-9_]{1,15}/article/([0-9]{1,25})/?", parts.path)
    return match[1] if match else None


def cdn_image_url(url: str) -> str | None:
    if not re.fullmatch(r"https://pbs\.twimg\.com/media/[^<>\s]{1,512}", url):
        return None
    parts = urlsplit(url)
    if parts.fragment or not re.fullmatch(r"/media/[A-Za-z0-9_-]+(?:\.(?:jpe?g|png|webp|gif|avif))?", parts.path):
        return None
    options = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=False)
    if len({key for key, _ in options}) != len(options) or any(
            key not in IMAGE_OPTIONS or not re.fullmatch(IMAGE_OPTIONS[key], value) for key, value in options):
        return None
    return url


def _article_status(locator: str | None) -> str | None:
    try:
        return live_status_id(locator)
    except ValueError:
        # Named article readers use the post ID for their image links.
        if locator and not urlsplit(locator).path.lower().startswith("/i/"):
            return article_id(locator)
        return None


def _match_media_link(url: str, status_id: str | None) -> str | None:
    host, _, path = url.removeprefix("https://").partition("/")
    if host not in ARTICLE_HOSTS:
        return None
    match = MEDIA_PATH.fullmatch("/" + path)
    return match[2] if match and match[1] == status_id else None


def _public_article_images(status_id: str, transport: Callable[..., bytes]) -> dict[str, str]:
    from .tweet_timeline import fetch_public_status

    try:
        post = fetch_public_status(f"https://x.com/i/web/status/{status_id}",
                                   get=lambda url, limit, _host: transport(url, limit=limit, retries=1))
    except (CoreError, OSError, ValueError):
        return {}
    article = post.get("article")
    if not isinstance(article, dict):
        return {}
    entities = article.get("media_entities")
    entries = [article.get("cover_media")]
    if isinstance(entities, list):
        entries.extend(entities)
    images: dict[str, str | None] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        info = entry.get("media_info")
        if not isinstance(info, dict) or info.get("__typename") != "ApiImage":
            continue
        media_id = str(entry.get("media_id"))
        url = info.get("original_img_url")
        if re.fullmatch(r"[0-9]{1,25}", media_id) and isinstance(url, str) and cdn_image_url(url):
            if images.setdefault(media_id, url) != url:
                images[media_id] = None
    return {key: url for key, url in images.items() if url is not None}


def render(packet: DocumentPacket, *, archive_images: bool = False) -> DocumentPacket:
    """Archive CDN images or resolve exact media IDs on the captured status."""
    raw = packet.assets[0].data.decode("utf-8")
    images: dict[str, Artifact] = {}
    refs: dict[str, str] = {}
    limit = artifact_limit()
    budget = packet_limit() or MAX_PACKET_BYTES
    # Reserve room for the rendered body, original snapshot and capture evidence.
    available = budget - len(packet.assets[0].data) - len(packet.markdown) - sum(
        len(a.data) for a in (*packet.assets[1:], *packet.observation_assets))
    transport = _bounded_transport(available) if archive_images and available > 0 else None
    status_id = _article_status(packet.metadata.source_url)
    public_images: dict[str, str] | None = None
    lines = []
    for line in raw.splitlines():
        match = IMAGE.fullmatch(line)
        ref = match[1] if match else ""
        cdn = cdn_image_url(ref)
        media_id = _match_media_link(ref, status_id) if ref and cdn is None else None
        if cdn is None and media_id is None:
            lines.append(markdown_text(line))
            continue
        if ref not in refs:
            refs[ref] = f"[View image on X](<{ref}>)"
            if transport is not None and len(images) + len(packet.assets) < 64:
                if media_id is not None and status_id is not None:
                    if public_images is None:
                        public_images = _public_article_images(status_id, transport)
                    cdn = public_images.get(media_id)
                if cdn is not None:
                    try:
                        _, media_type, data = fetch_staged_tweet_image(
                            cdn, limit or MAX_ARTIFACT_BYTES, transport=transport)
                    except (CoreError, OSError, ValueError):
                        pass
                    else:
                        extension = next(suffix for suffix, kind in MEDIA_TYPES.items() if kind == media_type)
                        link = _archive_media(images, data, extension)
                        refs[ref] = f"![Article image]({link})"
        lines.append(refs[ref])
    return replace(packet, markdown=("\n".join(lines) + "\n").encode(), assets=(*packet.assets, *images.values()))
