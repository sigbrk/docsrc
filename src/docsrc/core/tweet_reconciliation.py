"""Source-specific identity resolution on the shared registry.

All matching and evidence preference rules come from the original ingestor.
This module selects/combines packets; Library owns writes and version history.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import PurePosixPath
import posixpath
import re
from typing import TYPE_CHECKING

from docsrc.core.storage_layout import tweet_title
from docsrc.acquisition.images import screenshot_match, screenshot_text, with_screenshot_links
from docsrc.acquisition.screenshot import merge_screenshot_observations
from docsrc.acquisition.tweet_identity import (MIN_UNDATED_TWEET_TEXT, tweet_match_score,
                                                   undated_tweet_text_match, unique_tweet_match)
from .commands import IntegrityError, IntakeBlocked
from .filesystem import verify
from .representation import read_packet
from .models import Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity

if TYPE_CHECKING:
    from .library import Library


def _object(packet: DocumentPacket, role: str) -> dict:
    matches = [a for a in packet.assets if a.role == role]
    if len(matches) != 1:
        raise IntegrityError("tweet packet lacks its unique identity projection")
    value = json.loads(matches[0].data)
    if not isinstance(value, dict):
        raise IntegrityError("invalid tweet identity projection")
    return value


def candidate(packet: DocumentPacket) -> tuple[dict | None, bool]:
    if packet.provenance.producer=="legacy-ingest-tweet":
        # Import a verified legacy ID/projection through ordinary Save. Do not
        # fuzzy-merge a legacy packet with a pre-existing unrelated source.
        match=_object(packet,"legacy_tweet_identity")
        if (packet.identity.namespace=="tweet_status" and match.get("status_id")!=packet.identity.external_id
                or packet.identity.namespace=="tweet_screenshot" and match.get("status_id")):
            raise IntegrityError("legacy tweet identity projection differs from source")
        return match,False
    if packet.identity.namespace == "tweet_status" and packet.provenance.producer in {"native-tweet-fetch", "firefox-tweet"}:
        match = _object(packet, "tweet_identity")
        if match.get("status_id") != packet.identity.external_id:
            raise IntegrityError("live tweet evidence has a different status ID")
        return match, packet.provenance.producer != "firefox-tweet"
    if packet.identity.namespace == "tweet_screenshot" and packet.provenance.producer == "native-tweet-screenshot":
        post = _object(packet, "screenshot_projection")
        return screenshot_match(post), not post.get("ambiguous_identity", False)
    return None, False


def _undated_cross_match(a: dict, b: dict) -> bool:
    """Only a dated native status and an undated screenshot may use this rule."""
    if bool(a.get("status_id")) == bool(b.get("status_id")):
        return False
    live, shot = (a, b) if a.get("status_id") else (b, a)
    return bool(live.get("timestamp_date") and not shot.get("timestamp_date")
                and undated_tweet_text_match(live, shot))


def _complete_registered_screenshot(library: Library, row: dict) -> bool:
    """Read only the retained focal evidence, never infer completeness from Markdown."""
    entries = library.db.execute(
        """SELECT * FROM artifacts WHERE version_id=?
           AND role IN ('screenshot_projection','legacy_registry')""",
        (row["current_version_id"],),
    ).fetchall()
    projections = [a for a in entries if a["role"] == "screenshot_projection"]
    legacy = [a for a in entries if a["role"] == "legacy_registry"]
    try:
        if projections:
            if len(projections) != 1:
                return False
            a = projections[0]
            post = json.loads(verify(library._path(a["path"]), a["sha256"], a["size"]))
            if post.get("is_partial") is not False or post.get("ambiguous_identity"):
                return False
        elif len(legacy) == 1:
            # The existing adoption evidence can establish completeness of
            # an old focal observation; absent/ambiguous evidence cannot.
            a = legacy[0]
            record = json.loads(verify(library._path(a["path"]), a["sha256"], a["size"]))
            posts = record.get("rows", {}).get("tweets", [])
            if len(posts) != 1 or posts[0].get("is_partial") != 0:
                return False
            post = dict(posts[0], timestamp=posts[0].get("timestamp_iso"))
        else:
            return False
        return screenshot_match(post) == _match_fields(row)
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def choose_source(library: Library, collection: str, packet: DocumentPacket, source):
    match, cross_match = candidate(packet)
    if match is None:
        return source, None, None
    if source is not None or not cross_match or not match.get("author_key"):
        return source, match, None

    lookup = """SELECT t.*,s.current_version_id FROM tweet_match_index t
                JOIN documents s ON s.id=t.document_id
                WHERE s.collection=? AND t.author_key=?"""
    args = (collection, match["author_key"])
    chosen = None
    reason = None
    if match.get("timestamp_date"):
        dated = [dict(r) for r in library.db.execute(
            lookup + " AND t.timestamp_date=?", (*args, match["timestamp_date"]))]
        chosen, score = unique_tweet_match(match, dated)
        if chosen:
            reason = f"original conservative tweet matcher (score {score:.3f})"
        elif any(tweet_match_score(match, r) for r in dated):
            # An ambiguous stronger match is not permission to try a weaker one.
            return source, match, None

    if chosen is None and len(match.get("text") or "") >= MIN_UNDATED_TWEET_TEXT:
        # A new live capture may match an old undated screenshot, or vice
        # versa. Keep the author/date index lookup for ordinary captures.
        if match.get("status_id") and match.get("timestamp_date"):
            possible = lookup + " AND t.status_id IS NULL AND t.timestamp_date IS NULL"
        elif not match.get("status_id") and not match.get("timestamp_date"):
            post = _object(packet, "screenshot_projection")
            if post.get("is_partial") is not False:
                return source, match, None
            possible = lookup + " AND t.status_id IS NOT NULL AND t.timestamp_date IS NOT NULL"
        else:
            return source, match, None
        candidates = [dict(r) for r in library.db.execute(possible, args)
                      if _undated_cross_match(match, dict(r))]
        if len(candidates) != 1:
            return source, match, None
        other = candidates[0]
        # Mutual uniqueness across this author's corpus, not merely one day.
        # A competing known status or dated screenshot must block the weaker
        # inference. Existing registered pairs are not retrospectively merged.
        for row in library.db.execute(lookup + " AND t.document_id<>?",
                                      (*args, other["document_id"])):
            rival = dict(row)
            if bool(other.get("status_id")) != bool(rival.get("status_id")) and (
                    _undated_cross_match(other, rival) or tweet_match_score(other, rival)):
                return source, match, None
        if not other.get("status_id") and not _complete_registered_screenshot(library, other):
            return source, match, None
        chosen = other
        reason = "unique cross-source exact substantial focal text; screenshot has no absolute date"

    if chosen:
        source = library.db.execute("SELECT * FROM documents WHERE id=? AND collection=?",
                                    (chosen["document_id"], collection)).fetchone()
    return source, match, reason


def _current(library: Library, source) -> tuple[DocumentPacket, dict | None]:
    packet = read_packet(library, source["id"], source["current_version_id"])
    match = library.db.execute("SELECT * FROM tweet_match_index WHERE document_id=?", (source["id"],)).fetchone()
    return packet, dict(match) if match else None


def _screenshots(assets: tuple[Artifact, ...]) -> tuple[Artifact, ...]:
    return tuple(a for a in assets if a.role in {"vision_response", "screenshot_extraction", "vision_attempts"} or
                 (a.role == "original" and a.media_type.startswith("image/")))


def _union(*groups: tuple[Artifact, ...]) -> tuple[Artifact, ...]:
    """Union exact evidence; retain distinct bytes even on logical-name collision."""
    result: list[Artifact] = []
    seen = set()
    names = set()
    for group in groups:
        for asset in group:
            key = (asset.role, asset.digest)
            if key in seen:
                continue
            name = asset.name
            if (asset.role, name) in names:
                name = asset.digest + "-" + name.encode()[:100].decode("utf-8", "ignore")
            result.append(replace(asset, name=name))
            seen.add(key)
            names.add((asset.role, name))
    return tuple(result)


def _match_fields(match: dict) -> dict:
    return {key: match.get(key) for key in ("status_id", "author_key", "timestamp_minute", "timestamp_date", "text")}


def combine(library: Library, source, packet: DocumentPacket, incoming: dict, *,
            owner_revision: bool = False) -> tuple[DocumentPacket, dict]:
    current, existing = _current(library, source)
    if not existing:
        # The canonical native ID already establishes identity. A verified
        # acquisition can supply the missing matching evidence for that same ID.
        if source["namespace"]!="tweet_status" or incoming.get("status_id")!=source["external_id"]:
            raise IntakeBlocked("The saved tweet lacks verified identity evidence. Review its Library record before merging it.")
        existing={"status_id":source["external_id"]}
    if incoming.get("status_id") and existing.get("status_id") and incoming["status_id"] != existing["status_id"]:
        raise IntakeBlocked("The captured tweet and the saved item have different verified post IDs. Review the Library record.")
    if packet.provenance.producer == "firefox-tweet":
        def owned(value):
            return {a.digest for a in value.assets if a.role == "media"}
        if ((not owner_revision and not any(a.role == "provenance" and a.name == "observation.json"
                    and json.loads(a.data).get("provider") == "firefox" for a in current.assets))
                or existing.get("author_key") != incoming.get("author_key")
                or current.metadata.published_at != packet.metadata.published_at
                or not owned(current).issubset(owned(packet))
                or existing.get("text") and existing["text"] != incoming["text"]):
            raise IntakeBlocked("Saved X evidence conflicts with this observation. Review the Library post before retrying.")
    tags = tuple(dict.fromkeys((*current.metadata.tags, *packet.metadata.tags)))
    automated_tags = (*current.metadata.automated_tags,*packet.metadata.automated_tags)
    # Raw screenshot evidence (including additional supplied attachments) is
    # preserved. Only generated projections and superseded live responses are
    # omitted from a newly accepted version; history retains them exactly.
    def screenshot_evidence(assets: tuple[Artifact, ...]) -> tuple[Artifact, ...]:
        return tuple(a for a in assets if a.role != "screenshot_projection")

    if incoming.get("status_id"):
        # Verified live content is authoritative. Older live captures remain in
        # history; all prior screenshot evidence stays owned by the current version.
        retained = _screenshots(current.assets) if existing.get("status_id") else screenshot_evidence(current.assets)
        # A migrated note may have legacy alias/capture/evidence roles. Keep
        # them on the current native version, not only in history.
        retained = _union(retained,tuple(a for a in current.assets if a.role.startswith("legacy_")))
        assets = _union(packet.assets, retained)
        return replace(packet, metadata=replace(packet.metadata, tags=tags, automated_tags=automated_tags), assets=assets,
                       markdown=with_screenshot_links(packet.markdown.decode(), assets).encode()), incoming
    if existing.get("status_id"):
        assets = _union(current.assets, screenshot_evidence(packet.assets))
        return replace(packet, metadata=replace(current.metadata, tags=tags, automated_tags=automated_tags), assets=assets,
                       large_media_override=current.large_media_override,
                       markdown=with_screenshot_links(current.markdown.decode(), assets).encode()), _match_fields(existing)
    # An old screenshot without a usable structured projection cannot be
    # reparsed into a different source by guessing. Preserve the existing
    # canonical representation and attach the new verified observation.
    if not any(a.role=="screenshot_projection" for a in current.assets):
        assets=_union(current.assets,screenshot_evidence(packet.assets))
        return replace(packet,metadata=replace(current.metadata,tags=tags,automated_tags=automated_tags),assets=assets,
                       markdown=with_screenshot_links(current.markdown.decode(),assets).encode()),_match_fields(existing)
    # Screenshot/screenshot: retain original preference for longer focal text
    # and richer conversation context, with exact observations kept separately.
    merged = merge_screenshot_observations(_object(current, "screenshot_projection"),
                                          _object(packet, "screenshot_projection"))
    projection = Artifact("screenshot_projection", "primary.json", "application/json",
                          json.dumps(merged, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    assets = (*_union(screenshot_evidence(current.assets), screenshot_evidence(packet.assets)), projection)
    author = merged.get("author") or ("@" + merged["author_key"] if merged.get("author_key") else "Unknown author")
    label = author + f" (@{merged['author_key']})" if merged.get("author") and merged.get("author_key") else author
    label = label.encode()[:512].decode("utf-8", "ignore")
    metadata = DocumentMetadata(tweet_title(merged.get("text") or "", label), authors=(label,), published_at=merged.get("timestamp"), tags=tags)
    return replace(packet, metadata=metadata, assets=assets,
                   markdown=with_screenshot_links(screenshot_text(merged), assets).encode()), screenshot_match(merged)
