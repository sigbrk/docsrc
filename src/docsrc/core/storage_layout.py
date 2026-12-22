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
    # Use the original focal post, not the generic metadata title or the
    # beginning of a preceding thread. Synthetic packets may lack evidence.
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
    # The old ingestor used the display name and the first 50 characters.
    author = re.sub(r" \(@[A-Za-z0-9_]+\)$", "", author)
    return _stem(author + " - " + text[:50], "Tweet")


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
