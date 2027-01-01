"""Human-facing collection layout, independent of identity and delivery IDs."""
from __future__ import annotations

import html
import json
from pathlib import PurePosixPath
import re
import unicodedata

from .models import Artifact, DocumentPacket, TEMPORARY_VIDEO_ROLE, artifact_storage_name

_TYPE_DIR = {
    "tweet": "tweets", "book": "books", "document": "documents",
    "clipping": "clippings", "image": "images", "website": "websites",
    "publication": "documents", "feed": "websites", "bookmark": "websites",
    "transcript": "transcripts", "other": "documents",
}
_TRANSCRIPTS = {"youtube", "audio", "video", "subtitles", "spotify"}
_BAD_NAME = re.compile(r'[\\/:*?"<>|#^\[\]\x00-\x1f\x7f]')
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)")
_RAW_SUFFIX = {
    "application/pdf": ".pdf", "application/epub+zip": ".epub",
    "application/json": ".json", "application/xml": ".xml", "text/xml": ".xml",
    "application/rss+xml": ".xml", "application/atom+xml": ".xml",
    "application/xhtml+xml": ".xhtml", "text/html": ".html",
    "text/plain": ".txt", "text/markdown": ".md", "text/csv": ".csv",
    "application/rtf": ".rtf", "text/rtf": ".rtf", "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.amazon.ebook": ".azw", "application/x-mobipocket-ebook": ".mobi",
    "application/zip": ".zip", "application/x-subrip": ".srt",
}


def type_root(collection: str, kind: str) -> str:
    return f"{collection}/{_TYPE_DIR.get(kind, 'documents')}"


def note_directory(collection: str, kind: str, packet: DocumentPacket) -> str:
    root = type_root(collection, kind)
    if kind == "tweet":
        return root + "/posts"
    if kind == "transcript":
        if packet.identity.namespace == "youtube_video":
            return root + "/youtube"
        for asset in packet.assets:
            if asset.role == "original":
                if asset.media_type.startswith("video/"):
                    return root + "/video"
                if asset.media_type.startswith("audio/"):
                    return root + "/audio"
                if asset.media_type in {"text/vtt", "application/x-subrip"} or asset.name.lower().endswith((".vtt", ".srt")):
                    return root + "/subtitles"
        if "podcast" in packet.provenance.producer:
            return root + "/audio"
        return root + "/subtitles"
    return root


def _stem(value: str, fallback: str, limit: int = 200) -> str:
    value = unicodedata.normalize("NFC", " ".join(value.split()))
    value = _BAD_NAME.sub("", value).strip(" .")
    value = value.encode("utf-8")[:limit].decode("utf-8", "ignore").strip(" .")
    if not value:
        return fallback
    if _RESERVED.match(value):
        value = "_" + value
    return value


# Match before filename sanitization so colons and question marks still count.
# Keep decimals, dotted initials, times, numeric ranges and hyphenated words intact.
_TITLE_BREAK = re.compile(
    r"(?P<sentence>(?<!\b[A-Za-z])\.(?= |$)|[!?](?= |$)|[。！？])"
    r"|[,;:](?= |$)|(?<!\S)-(?= )|—|(?<!\d)–|–(?!\d)|[，；：]"
)


def _safe_title(value: str) -> str:
    return " ".join(_BAD_NAME.sub("", value).split()).strip(" .")


def _title_boundary(text: str, limit: int) -> str:
    # Normalize each span once, retaining the space between adjacent spans.
    # Stop scanning as soon as the next break is outside the title budget.
    sentence = clause = prefix = ""
    start = 0
    for match in _TITLE_BREAK.finditer(text):
        end = match.end() if match.lastgroup == "sentence" else match.start()
        span = _BAD_NAME.sub("", text[start:end])
        prefix = re.sub(" +", " ", prefix + span).lstrip(" .")
        start = end
        candidate = prefix.rstrip(" .")
        if len(candidate) > limit:
            break
        if match.lastgroup == "sentence":
            sentence = candidate
        elif candidate:
            clause = candidate
    return sentence or clause


def tweet_title(text: str, author: str, *, limit: int | None = None,
                prefer_boundary: bool = True) -> str:
    """Name a post from its focal plain text, before thread or media rendering."""
    if limit is None:
        from .manual_media import configured
        limit = configured().tweet_title_chars
    value = html.unescape(text)
    value = re.sub(r"</?(?:b|strong|em|i|s|u|code|mark|br)\s*/?>", " ", value, flags=re.I)
    value = re.sub(r"!?\[([^\]\n]*)\]\([^()\n]*\)", r"\1", value)
    value = re.sub(r"(?<!\w)_{1,2}([^_\n]+)_{1,2}(?!\w)", r"\1", value)
    value = value.replace("`", "").replace("~~", "")
    plain = unicodedata.normalize("NFC", " ".join(value.split()))
    value = _safe_title(plain)
    if prefer_boundary and len(value) >= limit:
        value = _title_boundary(plain, limit) or value
    if not value:
        value = _stem("Tweet by " + author, "Tweet", 4096)
    if len(value) > limit:
        stop = value.rfind(" ", 0, limit + 1)
        value = value[:stop if stop > 0 else limit].rstrip(" .")
    if _RESERVED.match(value):
        value = ("_" + value)[:limit]
    return value or "X"


def note_stem(packet: DocumentPacket, kind: str) -> str:
    if kind != "tweet":
        # Legacy local conversions used <input stem>-<digest[:10]>.md;
        # YouTube used the title and stable video ID. Retain those conventions.
        if kind in {"book", "document", "clipping", "image", "transcript"} and packet.identity.namespace == "file":
            original = next((a for a in packet.assets if a.role == "original"), None)
            if original is not None:
                stem = _stem(html.unescape(PurePosixPath(original.name).stem)[:72], "untitled", 180)
                return stem + "-" + original.digest[:10]
        if kind == "transcript" and packet.identity.namespace == "youtube_video" and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", packet.identity.external_id):
            return _stem(html.unescape(packet.metadata.title)[:72], "untitled", 150) + "-" + packet.identity.external_id
        return _stem(packet.metadata.title, "Untitled document")
    # Keep the filename independent of the configured display title length.
    # Use the focal post even when the thread starts with earlier replies.
    text = ""
    for asset in packet.assets:
        if asset.role not in {"tweet_identity", "screenshot_projection", "legacy_tweet_identity"}:
            continue
        try:
            value = json.loads(asset.data)
            if isinstance(value, dict) and isinstance(value.get("text"), str):
                text = value["text"]
                if text.strip():
                    break
        except (ValueError, UnicodeError):
            continue
    if not text.strip():
        text = packet.markdown.decode("utf-8").strip()
    author = packet.metadata.authors[0] if packet.metadata.authors else "Unknown author"
    # Keep the existing author prefix and shorter filename budget.
    author = re.sub(r" \(@[A-Za-z0-9_]+\)$", "", author)
    return _stem(author + " - " + tweet_title(text, author, limit=50, prefer_boundary=False), "Tweet")


def asset_directory(collection: str, kind: str, asset: Artifact) -> str:
    folder = "assets" if asset.role in {"media", "section", "caption", TEMPORARY_VIDEO_ROLE} else "raw"
    return type_root(collection, kind) + "/" + folder


def asset_name(asset: Artifact) -> str:
    name = artifact_storage_name(asset)
    if name == asset.digest:
        suffix = _RAW_SUFFIX.get(asset.media_type, "")
        # Some original formats are supplied as octet-stream. Retain only
        # a bounded portable extension, never an input directory or name.
        if not suffix and asset.media_type == "application/octet-stream":
            ext = PurePosixPath(asset.name).suffix.lower()
            if re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
                suffix = ext
        name += suffix
    return name


def _parts(collection: str, path: str) -> tuple[str, ...]:
    p = PurePosixPath(path)
    if (p.is_absolute() or p.as_posix() != path or not p.parts or p.parts[0] != collection
            or ".." in p.parts or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        return ()
    return p.parts


def native_note_path(collection: str, path: str, version_id: str) -> bool:
    parts = _parts(collection, path)
    if len(parts) < 3:
        return False
    directory = parts[1:-1]
    if directory not in {("tweets", "posts"), *((x,) for x in set(_TYPE_DIR.values()) - {"tweets", "transcripts"}),
                         *(("transcripts", x) for x in _TRANSCRIPTS)}:
        return False
    name = parts[-1]
    return name == ".version-" + version_id + ".md" or (
        not name.startswith(".") and name.endswith(".md") and not _BAD_NAME.search(name)
    )


def native_asset_path(collection: str, path: str, digest: str) -> bool:
    parts = _parts(collection, path)
    return (len(parts) == 4 and parts[1] in set(_TYPE_DIR.values())
            and parts[2] in {"raw", "assets"}
            and bool(re.fullmatch(re.escape(digest) + r"(?:\.[a-z0-9]+)?", parts[3])))
