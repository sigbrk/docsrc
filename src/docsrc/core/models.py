"""Document producers share these values; no persistence or transport dependency."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
import hashlib
import json
from pathlib import PurePosixPath
import re
from typing import Literal

from docsrc.acquisition.network import clean_url
from .metadata import normalize_user_tag


def sha256(data: bytes) -> str:
    from .file_work import current, BULK
    if len(data) >= BULK and (batch := current.get()) is not None:
        known = batch.digests.get(id(data))
        if known is not None:
            return known[1]
    return hashlib.sha256(data).hexdigest()


def fingerprint(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())


def vision_models(value: str) -> tuple[str, ...]:
    """An explicit ordered chain authorizes at most one call per listed model."""
    models = tuple(value.split(","))
    if (not 1 <= len(models) <= 3 or len(set(models)) != len(models)
            or any(not (re.fullmatch(r"[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.:+-]{1,120}", model)
                        or re.fullmatch(r"codex(?::[A-Za-z0-9_.-]{1,120})?",model))
                   for model in models)):
        raise ValueError("select provider/model, codex[:MODEL], or up to three distinct comma-separated choices")
    return models


ResearchPriority = Literal["high", "standard", "experimental"]


class AdmissionPolicy(StrEnum):
    STAGE = "stage"
    AUTO_SAVE = "auto_save"
    CLASSIFY = "classify"


@dataclass(frozen=True)
class DocumentIdentity:
    namespace: str
    external_id: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", self.namespace):
            raise ValueError("invalid source namespace")
        if not self.external_id.strip() or len(self.external_id.encode()) > 2048 or any(ord(c) < 32 for c in self.external_id):
            raise ValueError("invalid source identity")


@dataclass(frozen=True)
class DocumentMetadata:
    title: str
    source_url: str | None = None
    authors: tuple[str, ...] = ()
    published_at: str | None = None
    tags: tuple[str, ...] = ()
    automated_tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.title.strip() or len(self.title.encode()) > 4096:
            raise ValueError("invalid title")
        if self.source_url is not None:
            object.__setattr__(self, "source_url", clean_url(self.source_url))
        if any(not isinstance(t, str) or any(ord(c) < 32 or ord(c) == 127 for c in t) for t in self.tags):
            raise ValueError("invalid metadata tag")
        object.__setattr__(self, "tags", tuple(dict.fromkeys(t for value in self.tags if (t := normalize_user_tag(value)))))
        automated = {normalize_user_tag(value) for value in self.automated_tags}
        object.__setattr__(self, "automated_tags", tuple(tag for tag in self.tags if tag in automated))
        if len(self.authors) > 256 or len(self.tags) > 100:
            raise ValueError("metadata count exceeds limit")
        if any(len(s.encode()) > 512 for s in (*self.authors, *self.tags)):
            raise ValueError("metadata exceeds limit")

    def record(self, *, include_origins: bool = True) -> dict:
        result = asdict(self)
        if not include_origins or not self.automated_tags:
            result.pop("automated_tags")
        return result


@dataclass(frozen=True)
class Artifact:
    role: str
    name: str
    media_type: str
    data: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", self.role):
            raise ValueError("invalid artifact role")
        if (not self.name or self.name.startswith(".") or "/" in self.name
                or "\\" in self.name or len(self.name.encode()) > 180
                or any(ord(c) < 32 or ord(c) == 127 for c in self.name)):
            raise ValueError("expected a logical artifact name, not a filesystem path")
        if not isinstance(self.data, bytes) or not self.data:
            raise ValueError("expected nonempty artifact bytes")
        if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", self.media_type):
            raise ValueError("invalid artifact media type")

    @property
    def digest(self) -> str:
        return sha256(self.data)

    def manifest(self) -> dict[str, str | int]:
        return {"role": self.role, "name": self.name, "media_type": self.media_type,
                "sha256": self.digest, "bytes": len(self.data)}


# Renderable managed assets have recognizable, content-addressed filenames.
_MEDIA_SUFFIX = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/avif": ".avif", "image/heic": ".heic",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "video/x-matroska": ".mkv", "video/x-msvideo": ".avi", "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a", "audio/webm": ".webm", "audio/wav": ".wav", "audio/flac": ".flac",
    "audio/aac": ".aac", "audio/ogg": ".ogg", "audio/opus": ".opus",
    "audio/aiff": ".aiff", "audio/x-caf": ".caf", "text/vtt": ".vtt",
}


TEMPORARY_VIDEO_ROLE = "temporary_video"
PURGING_VIDEO_ROLE = "purging_video"


def artifact_storage_name(asset: Artifact) -> str:
    suffix = ""
    if asset.role == "section" and asset.media_type == "text/markdown":
        suffix = ".md"
    elif asset.role in {"media", "caption", TEMPORARY_VIDEO_ROLE} or (asset.role == "original" and asset.media_type.startswith(("image/", "audio/", "video/"))):
        suffix = _MEDIA_SUFFIX.get(asset.media_type, ".tiff" if asset.media_type == "image/tiff" else "")
    return asset.digest + suffix


@dataclass(frozen=True)
class Provenance:
    producer: str
    observed_at: datetime
    detail: str = ""

    def __post_init__(self) -> None:
        if not self.producer or self.observed_at.utcoffset() is None:
            raise ValueError("provenance needs a producer and timezone-aware observation time")


Coverage = Literal["metadata_only", "feed_item_only", "bibliographic_record",
                   "bookmark", "excerpt", "partial", "full_text", "transcript", "image"]


@dataclass(frozen=True)
class DocumentPacket:
    identity: DocumentIdentity
    metadata: DocumentMetadata
    markdown: bytes = field(repr=False)
    assets: tuple[Artifact, ...]
    coverage: Coverage
    provenance: Provenance
    observation_assets: tuple[Artifact, ...] = ()
    large_media_override: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.markdown, bytes) or not self.markdown.decode("utf-8").strip():
            raise ValueError("expected nonempty UTF-8 Markdown")
        if any(len({(a.role, a.name) for a in group}) != len(group)
               for group in (self.assets, self.observation_assets)):
            raise ValueError("duplicate artifact role/name")
        if self.coverage not in {"metadata_only", "feed_item_only", "bibliographic_record",
                                 "bookmark", "excerpt", "partial", "full_text", "transcript", "image"}:
            raise ValueError("invalid document coverage")


@dataclass(frozen=True)
class AcquisitionRequest:
    locator: str | None = None
    profile: str = "auto"
    evidence: tuple[Artifact, ...] = ()
    file: Artifact | None = None
    tags: tuple[str, ...] = ()
    reprocess: bool = False
    preserve_layout: bool = False
    page_markers: bool = False
    sections: bool = False
    vision_model: str | None = None
    language: str | None = None
    transcription_model: str | None = None
    continuous_context: bool = False
    episode: str | None = None
    podcast_transcript: bool = False
    observation_assets: tuple[Artifact, ...] = ()
    relative_path: str | None = None
    tweet_thread: bool = True
    tweet_media: str = "all"
    tweet_image_max_bytes: int = 25 * 1024 * 1024
    tweet_video_max_bytes: int = 25 * 1024 * 1024
    youtube_audio_fallback: bool = False
    youtube_completed_only: bool = False
    tweet_caption_language: str | None = None
    automated_tags: tuple[str, ...] = ()
    large_media_override: bool = False

    def __post_init__(self) -> None:
        if (self.locator is None) == (self.file is None):
            raise ValueError("exactly one URL or supplied file is required")
        if self.locator is not None:
            object.__setattr__(self, "locator", clean_url(self.locator))
        if self.file is not None and not isinstance(self.file, Artifact):
            raise ValueError("expected supplied file bytes")
        if self.relative_path is not None:
            value = self.relative_path
            path = PurePosixPath(value)
            if (self.file is None or path.is_absolute() or not path.parts or ".." in path.parts
                    or path.as_posix() != value or "\\" in value or len(value.encode()) > 2048
                    or any(ord(c) < 32 for c in value) or path.name != self.file.name):
                raise ValueError("invalid selected-root-relative input path")
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", self.profile):
            raise ValueError("invalid acquisition profile")
        if len(self.tags) > 100 or any(not isinstance(t, str) or not t.strip() or len(t.encode()) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in t) for t in self.tags):
            raise ValueError("invalid acquisition tags")
        object.__setattr__(self, "tags", tuple(dict.fromkeys(t for value in self.tags if (t := normalize_user_tag(value)))))
        automated = tuple(dict.fromkeys(normalize_user_tag(value) for value in self.automated_tags))
        if any(tag not in self.tags for tag in automated):
            raise ValueError("automated tags must be included in acquisition tags")
        object.__setattr__(self, "automated_tags", automated)
        if len(self.evidence) + len(self.observation_assets) > 63 or not all(isinstance(a, Artifact) for a in (*self.evidence, *self.observation_assets)):
            raise ValueError("invalid acquisition evidence")
        if self.vision_model is not None:
            vision_models(self.vision_model)
        if self.language is not None and not re.fullmatch(r"[A-Za-z]{2,32}(?:[- ][A-Za-z0-9]{1,32}){0,3}", self.language):
            raise ValueError("invalid language option")
        if self.episode is not None and (not self.episode.strip() or len(self.episode.encode()) > 2048 or any(ord(c) < 32 for c in self.episode)):
            raise ValueError("invalid episode identifier")
        if self.transcription_model is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.transcription_model):
            raise ValueError("transcription model must be a configured local model name")
        if (self.tweet_media not in {"none","images","videos","all"}
                or any(type(n) is not int or not 1 <= n <= 25*1024*1024
                       for n in (self.tweet_image_max_bytes,self.tweet_video_max_bytes))):
            raise ValueError("invalid tweet media policy or per-file byte limit")
        if self.tweet_caption_language is not None and not re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", self.tweet_caption_language):
            raise ValueError("invalid tweet caption language")
        if not all(isinstance(flag, bool) for flag in (self.reprocess, self.preserve_layout, self.page_markers, self.sections, self.continuous_context, self.podcast_transcript,self.tweet_thread,self.youtube_audio_fallback,self.youtube_completed_only,self.large_media_override)):
            raise ValueError("invalid acquisition option")
