"""Render a browser-supplied X Article and optionally retain its public images."""
import base64
import binascii
from datetime import datetime, timezone
import json
from collections.abc import Callable
from dataclasses import replace
import re
from urllib.parse import parse_qsl, urlsplit

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, MAX_PACKET_BYTES, artifact_limit, packet_limit
from docsrc.core.models import AcquisitionRequest, Artifact, DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
from .network import clean_url
from .render import markdown_text
from .tweet import MEDIA_TYPES, _archive_media, _bounded_transport, browser_image_type, fetch_staged_tweet_image
from .tweet_identity import live_status_id, normalize_twitter_author_key
from .tweet_fetch import MAX_QUOTE_DEPTH, TweetRequestNeeded

EXTRACTOR = "x_article_dom"
NATIVE_ARTICLE = "native-x-article"
ARTICLE_OBSERVATION = "x-article-status.json"
ARTICLE_RETRIEVED = "x-article-retrieved.json"
MAX_BROWSER_IMAGES = 62  # Leave room for the original snapshot and observation.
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


def _public_article(status_id: str, transport: Callable[..., bytes]) -> dict:
    from .tweet_timeline import fetch_public_status

    try:
        post = fetch_public_status(f"https://x.com/i/web/status/{status_id}",
                                   get=lambda url, limit, _host: transport(url, limit=limit, retries=1))
    except (CoreError, OSError, ValueError):
        return {}
    article = post.get("article")
    return article if isinstance(article, dict) else {}


def _public_article_images(article: dict) -> dict[str, str]:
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


def _image_reference(line: str, status_id: str | None) -> tuple[str, str | None, str | None]:
    match = IMAGE.fullmatch(line)
    ref = match[1] if match else ""
    cdn = cdn_image_url(ref)
    media_id = _match_media_link(ref, status_id) if ref and cdn is None else None
    return ref, cdn, media_id


def _objects(value: object) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _restore_image_references(lines: list[str], article: dict, images: dict[str, str], limit: int) -> list[str]:
    """Place provider images beside matching browser text, with unmatched images at the end."""
    if not images or limit <= 0:
        return lines
    # The reader and provider may wrap whitespace differently. Repeated lines
    # cannot anchor an image unambiguously.
    positions: dict[str, int | None] = {}
    for position, line in enumerate(lines):
        text = " ".join(line.split())
        if text:
            positions[text] = position if text not in positions else None

    content = article.get("content")
    if not isinstance(content, dict):
        content = {}
    entities: dict[str, list[str]] = {}
    for entity in _objects(content.get("entityMap")):
        value = entity.get("value")
        if not isinstance(value, dict) or value.get("type") != "MEDIA":
            continue
        data = value.get("data")
        if isinstance(data, dict):
            entities[str(entity.get("key"))] = [str(item.get("mediaId")) for item in _objects(data.get("mediaItems"))]

    placements: dict[int, list[str]] = {}
    remaining = images.copy()

    def place(at: int, media_ids: list[str]) -> None:
        nonlocal limit
        for key in media_ids:
            if limit <= 0:
                break
            url = remaining.pop(key, None)
            if url:
                placements.setdefault(at, []).extend(("", f"![Article image](<{url}>)", ""))
                limit -= 1

    cover = article.get("cover_media")
    if isinstance(cover, dict):
        place(0, [str(cover.get("media_id"))])
    pending: list[str] = []
    cursor = -1
    for block in _objects(content.get("blocks")):
        if block.get("type") == "atomic":
            for item in _objects(block.get("entityRanges")):
                pending.extend(entities.pop(str(item.get("key")), ()))
            continue
        text = block.get("text")
        position = positions.get(" ".join(text.split())) if isinstance(text, str) else None
        if position is not None and position > cursor:
            place(position, pending)
            pending.clear()
            cursor = position

    place(len(lines), pending + list(remaining))
    restored: list[str] = []
    for index, line in enumerate(lines):
        restored.extend(placements.get(index, ()))
        restored.append(line)
    restored.extend(placements.get(len(lines), ()))
    return restored


def render(packet: DocumentPacket, *, archive_images: bool = False,
           browser_images: dict[str, str] | None = None) -> DocumentPacket:
    """Archive CDN images or resolve exact media IDs on the captured status."""
    raw = packet.assets[0].data.decode("utf-8")
    images: dict[str, Artifact] = {}
    refs: dict[str, str] = {}
    limit = artifact_limit() or MAX_ARTIFACT_BYTES
    budget = packet_limit() or MAX_PACKET_BYTES
    # Reserve room for the rendered body, original snapshot and capture evidence.
    available = budget - len(packet.assets[0].data) - len(packet.markdown) - sum(
        len(a.data) for a in (*packet.assets[1:], *packet.observation_assets))
    slots = 64 - len(packet.assets) - len(packet.observation_assets)
    status_id = _article_status(packet.metadata.source_url)
    public_images: dict[str, str] | None = None
    raw_lines = raw.splitlines()
    references = [_image_reference(line, status_id) for line in raw_lines]
    if archive_images and browser_images:
        cdn_refs = {ref for ref, cdn, _ in references if cdn}
        for ref, encoded in browser_images.items():
            if ref not in cdn_refs or len(images) >= slots or available <= 0:
                continue
            try:
                data = base64.b64decode(encoded, validate=True)
                if len(data) > min(limit, available):
                    continue
                media_type = browser_image_type(data)
            except (binascii.Error, ValueError):
                continue
            extension = next(suffix for suffix, kind in MEDIA_TYPES.items() if kind == media_type)
            link = _archive_media(images, data, extension)
            refs[ref] = f"![Article image]({link})"
            available -= len(data)
    transport = _bounded_transport(available) if archive_images and available > 0 and len(images) < slots else None
    if transport is not None and status_id is not None and not any(
        cdn or media_id for _, cdn, media_id in references
    ):
        # Some browser saves retain the complete text and captions with no
        # image references at all. Use the same verified status lookup to
        # recover that article's public images without replacing the text.
        article = _public_article(status_id, transport)
        public_images = _public_article_images(article)
        raw_lines = _restore_image_references(raw_lines, article, public_images, slots)
        references = [_image_reference(line, status_id) for line in raw_lines]
    lines = []
    for line, (ref, cdn, media_id) in zip(raw_lines, references, strict=True):
        if cdn is None and media_id is None:
            lines.append(markdown_text(line))
            continue
        if ref not in refs:
            refs[ref] = f"[View image on X](<{ref}>)"
            if transport is not None and len(images) < slots:
                if media_id is not None and status_id is not None:
                    if public_images is None:
                        public_images = _public_article_images(_public_article(status_id, transport))
                    cdn = public_images.get(media_id)
                if cdn is not None:
                    try:
                        _, media_type, data = fetch_staged_tweet_image(
                            cdn, limit, transport=transport)
                    except (CoreError, OSError, ValueError):
                        pass
                    else:
                        extension = next(suffix for suffix, kind in MEDIA_TYPES.items() if kind == media_type)
                        link = _archive_media(images, data, extension)
                        refs[ref] = f"![Article image]({link})"
        lines.append(refs[ref])
    return replace(packet, markdown=("\n".join(lines) + "\n").encode(), assets=(*packet.assets, *images.values()))


class ArticleBodyUnavailable(CoreError):
    """The focal status indicates an article but its verified body is unavailable."""

    def __init__(self):
        super().__init__("X Article body unavailable. Retry acquisition.")


def focal_article_id(node: dict) -> str | None:
    """Recognize a focal attachment or a complete article URL in focal text."""
    article = node.get("article")
    if isinstance(article, dict) and re.fullmatch(r"[0-9]{1,25}", str(article.get("id"))):
        return str(article["id"])
    text = node.get("text")
    links = set(re.findall(
        r"(?<![\w/])https://(?:www\.)?(?:x\.com|twitter\.com)/i/article/([0-9]{1,25})(?=$|[\s?#),.!])",
        text if isinstance(text, str) else "",
    ))
    return next(iter(links)) if len(links) == 1 else None


def focal_article(node: dict, expected: str | None) -> dict | None:
    article = node.get("article")
    if not isinstance(article, dict) or str(article.get("id")) != expected:
        return None
    title, content = article.get("title"), article.get("content")
    if not isinstance(title, str) or not title.strip() or not isinstance(content, dict):
        return None
    blocks = content.get("blocks")
    if not isinstance(blocks, list) or not blocks or any(
            not isinstance(block, dict) or not isinstance(block.get("text"), str) for block in blocks):
        return None
    if not any(block["text"].strip() for block in blocks):
        return None
    try:
        title.encode("utf-8")
        for block in blocks:
            block["text"].encode("utf-8")
    except UnicodeError:
        return None
    return article


def article_text(article: dict) -> str:
    return "\n\n".join(block["text"] for block in article["content"]["blocks"] if block["text"].strip())


def observed_article(node: dict, observations: tuple[Artifact, ...]) -> dict | None:
    from .tweet_timeline import validate_status

    expected = focal_article_id(node)
    if not expected:
        return None
    if attached := focal_article(node, expected):
        return attached
    for asset in observations:
        if (asset.role, asset.name) != ("provider_record", ARTICLE_OBSERVATION):
            continue
        try:
            other = validate_status(json.loads(asset.data), expected_id=str(node["id"]))
            if _same_author(node, other) and (article:=focal_article(other,expected)):
                return article
        except (ValueError, TypeError, AttributeError, OverflowError):
            pass
    return None



def request_article(request: AcquisitionRequest) -> tuple[str | None, dict | None]:
    record = next((asset for asset in request.evidence if asset.role == "tweet_record"), None)
    if record is None:
        return None, None
    node = json.loads(record.data)
    identifier = focal_article_id(node)
    return identifier, observed_article(node, request.observation_assets) if identifier else None

def _same_author(first: dict, second: dict) -> bool:
    a, b = first["author"], second["author"]
    return (normalize_twitter_author_key(a["screen_name"]) == normalize_twitter_author_key(b["screen_name"])
            and (not a.get("id") or not b.get("id") or str(a["id"]) == str(b["id"])))


def retrieve_article_status(node: dict, get) -> dict:
    from .tweet_timeline import fetch_public_status, status_time

    expected = focal_article_id(node)
    try:
        found = fetch_public_status(node["url"], get)
        if _same_author(node, found) and status_time(node) == status_time(found) and focal_article(found, expected):
            return found
    except TweetRequestNeeded:
        raise
    except (CoreError, OSError, ValueError, TypeError, AttributeError, OverflowError) as error:
        raise ArticleBodyUnavailable() from error
    raise ArticleBodyUnavailable()


_BLOCK_PREFIX = {"header-one": "## ", "header-two": "### ", "header-three": "#### ",
                 "blockquote": "> ", "unordered-list-item": "- ", "ordered-list-item": "1. "}



def _linked_text(block: dict, entities: dict[str, object]) -> str:
    text = block["text"]
    raw = text.encode("utf-16-le")
    links = []
    for span in _objects(block.get("entityRanges")):
        entity = entities.get(str(span.get("key")))
        if not isinstance(entity, dict) or entity.get("type") != "LINK":
            continue
        data = entity.get("data")
        url = data.get("url") if isinstance(data, dict) else None
        offset, length = span.get("offset"), span.get("length")
        if not isinstance(url, str) or type(offset) is not int or type(length) is not int:
            continue
        begin, end = 2*offset, 2*(offset+length)
        if not 0 <= begin < end <= len(raw) or any(ch in url for ch in "<>"):
            continue
        try:
            links.append((begin, end, clean_url(url)))
        except ValueError:
            continue
    cursor, parts = 0, []
    for begin, end, url in sorted(links):
        if begin < cursor:
            continue
        try:
            before = raw[cursor:begin].decode("utf-16-le")
            label = raw[begin:end].decode("utf-16-le")
        except UnicodeError:
            continue
        if "\n" in label or "\r" in label:
            continue
        parts.extend((markdown_text(before),f"[{markdown_text(label)}](<{url}>)"))
        cursor = end
    parts.append(markdown_text(raw[cursor:].decode("utf-16-le")))
    return "".join(parts)

def _article_lines(article: dict, image_link) -> list[str]:
    images = _public_article_images(article)
    entities = {str(entity.get("key")): entity.get("value") for entity in _objects(article["content"].get("entityMap"))}
    used = set()

    def media(media_id: object) -> str:
        url = images.get(str(media_id))
        if not url or url in used:
            return ""
        used.add(url)
        return image_link(url)

    cover = article.get("cover_media")
    lines = [media(cover.get("media_id"))] if isinstance(cover, dict) else []
    for block in article["content"]["blocks"]:
        kind = block.get("type")
        text = block["text"]
        if kind == "atomic":
            for entity_range in _objects(block.get("entityRanges")):
                entity = entities.get(str(entity_range.get("key")))
                if not isinstance(entity, dict):
                    continue
                if entity.get("type") == "DIVIDER":
                    lines.append("---")
                elif entity.get("type") == "MEDIA" and isinstance(entity.get("data"), dict):
                    lines.extend(media(item.get("mediaId")) for item in _objects(entity["data"].get("mediaItems")))
        if text.strip():
            prefix = _BLOCK_PREFIX.get(kind, "") if isinstance(kind, str) else ""
            lines.append("\n".join(prefix + line for line in _linked_text(block,entities).splitlines()))
    # Some provider records omit an entity range for a published image.
    lines.extend(media(media_id) for media_id in images)
    return [line for line in lines if line]


def prepare_quoted_articles(thread: list[dict], transport, responses: list[tuple[str, bytes]]
                            ) -> dict[int, tuple[str, dict | None]]:
    """Bind each rendered quote to its own evidence, never the enclosing post."""
    from .tweet_timeline import validate_status

    cached: dict[str, bytes] = {}
    def get(url: str, limit: int, _host: str) -> bytes:
        if url not in cached:
            raw = transport(url, limit=limit, retries=1)
            cached[url] = raw
            responses.append((getattr(raw, "origin", url), raw))
        return cached[url]

    prepared = {}
    for post in thread:
        for _ in range(MAX_QUOTE_DEPTH):
            post = post.get("quote")
            if not isinstance(post, dict):
                break
            identifier = focal_article_id(post)
            if not identifier:
                continue
            try:
                validate_status(post)
                article = focal_article(post, identifier)
                if article is None:
                    article = focal_article(retrieve_article_status(post, get), identifier)
            except (ArticleBodyUnavailable, ValueError, TypeError, AttributeError, OverflowError):
                # Keep the surrounding thread and mark the failed quote inline.
                article = None
            prepared[id(post)] = (identifier, article)
    return prepared


def render_quoted_article(text: str, identifier: str, article: dict | None, image_link) -> str:
    url = f"https://x.com/i/article/{identifier}"
    lines = []
    if text.strip() and not re.fullmatch(
            rf"https://(?:www\.)?(?:x\.com|twitter\.com)/i/article/{identifier}/?(?:[?#]\S*)?", text.strip()):
        lines.append(markdown_text(text))
    if article is None:
        lines.append("Quoted X Article body unavailable. Open the article on X or retry capture.")
    else:
        lines.append("**" + markdown_text(" ".join(article["title"].split())) + "**")
        lines.extend(_article_lines(article, image_link))
    lines.append(f"[View article]({url})")
    return "\n\n".join(lines)


def native_article_packet(node: dict, article: dict, *, transport, archive_images: bool,
                          image_max_bytes: int, evidence: tuple[Artifact, ...], retained: tuple[Artifact, ...]) -> DocumentPacket:
    from .tweet_timeline import status_time

    status_id = str(node["id"])
    handle = normalize_twitter_author_key(node["author"]["screen_name"])
    locator = f"https://x.com/{handle}/status/{status_id}"
    title = article["title"].strip().encode()[:512].decode("utf-8", "ignore")
    images: dict[str, Artifact] = {}
    existing = (*evidence, *retained)
    body_bytes = len(article_text(article).encode())
    remaining = (packet_limit() or MAX_PACKET_BYTES) - body_bytes*2 - sum(len(asset.data) for asset in existing)
    image_cap = min(image_max_bytes, artifact_limit() or MAX_ARTIFACT_BYTES)

    def image_link(url: str) -> str:
        nonlocal remaining
        if archive_images and remaining > 0 and len(images) < 64 - len(existing):
            try:
                _, mime, data = fetch_staged_tweet_image(url, min(image_cap,remaining), transport=transport)
                remaining -= len(data)
                extension = next(suffix for suffix, kind in MEDIA_TYPES.items() if kind == mime)
                return f"![Article image]({_archive_media(images, data, extension)})"
            except (CoreError, OSError, ValueError):
                pass
        return f"[View image on X](<{url}>)"

    lines = _article_lines(article, image_link)
    lines.append(f"[View article](https://x.com/i/article/{article['id']}) · [Original post]({locator})")
    return DocumentPacket(DocumentIdentity("tweet_status", status_id),
        DocumentMetadata(title, locator, ("@" + handle,), status_time(node).isoformat()),
        ("\n\n".join(lines) + "\n").encode(), tuple(images.values()), "full_text",
        Provenance(NATIVE_ARTICLE, datetime.now(timezone.utc), f"fxtwitter; article={article['id']}"),
        observation_assets=evidence)
