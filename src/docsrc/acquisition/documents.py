"""Bounded text, PDF text-layer and WebVTT producers."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import PurePath
import re

from docsrc.core.commands import CoreError
from docsrc.core.models import Artifact, Coverage, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from .attribution import parse_frontmatter_text, supplied_metadata
from .vtt import parse_webvtt, webvtt_to_prose
from .structured import structured_document


def readable_text(data: bytes) -> str:
    text = data.decode("utf-8-sig")
    if not text.strip() or any(ord(c) < 32 and c not in "\t\r\n\f" for c in text):
        raise ValueError("expected nonempty UTF-8 text")
    return text


def _packet(asset: Artifact, body: str, coverage: Coverage, producer: str) -> DocumentPacket:
    if not body.strip():
        raise CoreError("no readable content extracted")
    return DocumentPacket(
        DocumentIdentity("file", asset.digest), DocumentMetadata(PurePath(asset.name).stem),
        body.encode(), (asset,), coverage, Provenance(producer, datetime.now(timezone.utc)),
    )


def document(asset: Artifact, *, preserve_layout: bool = False, page_markers: bool = False,
             sections: bool = False) -> DocumentPacket:
    suffix = PurePath(asset.name).suffix.lower()
    if suffix in {".pdf", ".docx"}:
        return structured_document(asset, preserve_layout=preserve_layout,
                                   page_markers=page_markers, sections=sections)
    if suffix not in {".md", ".markdown", ".txt"}:
        raise CoreError("document format not implemented yet")
    if asset.data.startswith((b"%PDF-", b"PK\x03\x04")):
        raise ValueError("binary document supplied as text")
    text = readable_text(asset.data)
    if text.startswith("WEBVTT") and re.search(r"(?m)^\d{2}:\d{2}.* --> ", text):
        raise ValueError("subtitle content requires the WebVTT format")
    meta, body = parse_frontmatter_text(text) if suffix in {".md",".markdown"} else ({},text)
    metadata = supplied_metadata(asset.name,meta,body)
    if not body.strip():
        raise CoreError("no readable content extracted")
    return DocumentPacket(DocumentIdentity("file",asset.digest),metadata,body.encode(),(asset,),
                          "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))


def _timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    seconds, millis = divmod(milliseconds, 1000)
    minutes, secs = divmod(seconds, 60)
    hours, mins = divmod(minutes, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d}.{millis:03d}"


def subtitles(asset: Artifact) -> DocumentPacket:
    """Reuse the original readable-prose converter; retain exact cue timing in WebVTT."""
    text = readable_text(asset.data).replace("\r\n", "\n").replace("\r", "\n")
    first, _, _ = text.partition("\n")
    if not re.fullmatch(r"WEBVTT(?:[ \t].*)?", first):
        raise ValueError("expected a WebVTT header")
    cues = parse_webvtt(text)
    if any(cue["end"] <= cue["start"] for cue in cues):
        raise ValueError("invalid subtitle interval")
    prose = webvtt_to_prose(text)
    if not cues or not prose:
        raise CoreError("no readable subtitle cues")
    timing = f'{_timestamp(min(c["start"] for c in cues))} – {_timestamp(max(c["end"] for c in cues))}'
    body = ("**Caption interval:** " + timing + "\n\n"
            "Exact individual cue timings are retained in the original WebVTT artifact.\n\n"
            + prose + "\n")
    return _packet(asset, body, "transcript", "webvtt")
