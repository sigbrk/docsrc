"""Render a browser-supplied X Article and optionally retain its public images."""
from dataclasses import replace
import re
from urllib.parse import parse_qsl, urlsplit

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, MAX_PACKET_BYTES, artifact_limit, packet_limit
from docsrc.core.models import Artifact, DocumentPacket
from .render import markdown_text
from .tweet import MEDIA_TYPES, _archive_media, _bounded_transport, fetch_staged_tweet_image

EXTRACTOR = "x_article_dom"
IMAGE = re.compile(r"!\[Article image\]\(<(https://pbs\.twimg\.com/media/[^<>\s]{1,512})>\)")
IMAGE_OPTIONS = {"format": r"jpe?g|png|webp|gif|avif", "name": r"orig|large|medium|small|thumb|\d{2,4}x\d{2,4}"}
ARTICLE_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}


def article_id(locator: str | None) -> str | None:
    if locator is None:
        return None
    parts = urlsplit(locator)
    if parts.scheme != "https" or parts.hostname not in ARTICLE_HOSTS or parts.username is not None or parts.port not in (None, 443):
        return None
    match = re.fullmatch(r"/[A-Za-z0-9_]{1,15}/article/([0-9]{1,25})/?", parts.path)
    return match[1] if match else None


def image_url(line: str) -> str | None:
    match = IMAGE.fullmatch(line)
    if not match:
        return None
    url = match[1]
    parts = urlsplit(url)
    if parts.fragment or not re.fullmatch(r"/media/[A-Za-z0-9_-]+(?:\.(?:jpe?g|png|webp|gif|avif))?", parts.path):
        return None
    options = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=False)
    if len({key for key, _ in options}) != len(options) or any(
            key not in IMAGE_OPTIONS or not re.fullmatch(IMAGE_OPTIONS[key], value) for key, value in options):
        return None
    return url


def render(packet: DocumentPacket, *, archive_images: bool = False) -> DocumentPacket:
    """Only standalone image tokens can trigger downloads. Escape all input text."""
    raw = packet.assets[0].data.decode("utf-8")
    images: dict[str, Artifact] = {}
    refs: dict[str, str] = {}
    limit = artifact_limit()
    budget = packet_limit() or MAX_PACKET_BYTES
    # Reserve room for the rendered body, original snapshot and capture evidence.
    available = budget - len(packet.assets[0].data) - len(packet.markdown) - sum(
        len(a.data) for a in (*packet.assets[1:], *packet.observation_assets))
    transport = _bounded_transport(available) if archive_images and available > 0 else None
    lines = []
    for line in raw.splitlines():
        url = image_url(line)
        if url is None:
            lines.append(markdown_text(line))
            continue
        if url not in refs:
            refs[url] = f"[View image on X](<{url}>)"
            if transport is not None and len(images) + len(packet.assets) < 64:
                try:
                    _, media_type, data = fetch_staged_tweet_image(
                        url, limit or MAX_ARTIFACT_BYTES, transport=transport)
                except (CoreError, OSError, ValueError):
                    pass
                else:
                    extension = next(suffix for suffix, kind in MEDIA_TYPES.items() if kind == media_type)
                    link = _archive_media(images, data, extension)
                    refs[url] = f"![Article image]({link})"
        lines.append(refs[url])
    return replace(packet, markdown=("\n".join(lines) + "\n").encode(), assets=(*packet.assets, *images.values()))
