"""Trusted local input discovery; no implicit scans outside selected roots."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from typing import BinaryIO, Iterator

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import artifact_limit, exceeds, read_regular
from docsrc.core.models import AcquisitionRequest, Artifact
from .dispatch import FILE_MEDIA, FILE_PROFILES, UnsupportedProfile
from .network import clean_url

MAX_ENTRIES = 10000
MAX_DEPTH = 32
MAX_URL_LIST_BYTES = 64 * 1024
MAX_URL_LIST_ENTRIES = 1000


def validate_url_list(urls: object) -> list[str]:
    """Validate caller-supplied URL snapshots before admitting any input."""
    if not isinstance(urls, list) or len(urls) > MAX_URL_LIST_ENTRIES:
        raise ValueError("invalid or oversized URL list")
    for index, value in enumerate(urls, 1):
        if not isinstance(value, str) or not value.lower().startswith(("https://", "http://")):
            raise ValueError(f"URL list entry {index} is not an HTTP(S) URL")
        try:
            clean_url(value)
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"URL list entry {index} is not an accepted public reference") from exc
    # Stay below the same-user socket command frame; its final envelope is
    # independently checked. Preserve original URL spelling and order.
    if len(json.dumps(urls, ensure_ascii=True).encode()) > 96 * 1024:
        raise ValueError("URL list exceeds command byte budget")
    return list(urls)


def load_url_lists(sources: list[str], stdin: BinaryIO) -> list[str]:
    if sources.count("-") > 1 or len(sources) > 32:
        raise ValueError("select at most 32 URL lists and read stdin at most once")
    urls = []
    remaining = MAX_URL_LIST_BYTES
    for source in sources:
        raw = stdin.read(remaining + 1) if source == "-" else read_regular(Path(source).expanduser(), remaining)
        remaining -= len(raw)
        if remaining < 0:
            raise ValueError("URL lists exceed 64 KiB total")
        for line in raw.decode("utf-8-sig").splitlines():
            value = line.strip()
            if value and not value.startswith("#"):
                urls.append(value)
                if len(urls) > MAX_URL_LIST_ENTRIES:
                    raise ValueError("URL lists exceed 1000 entries")
    return validate_url_list(urls)


@dataclass(frozen=True)
class LocalInput:
    label: str
    path: Path
    error: str | None = None


def discover(selected: Path, excluded: tuple[Path, ...]) -> Iterator[LocalInput]:
    selected = selected.expanduser()
    if selected.is_symlink():
        yield LocalInput(str(selected), selected, "symbolic link skipped")
        return
    selected = selected.resolve()
    def managed(path: Path) -> bool:
        return any(path == root or root in path.parents for root in excluded)
    if managed(selected):
        yield LocalInput(str(selected), selected, "managed state/library path excluded")
        return
    if not selected.is_dir():
        yield LocalInput(str(selected), selected)
        return
    seen = 0
    def walk(root: Path, depth: int) -> Iterator[LocalInput]:
        nonlocal seen
        if depth > MAX_DEPTH:
            yield LocalInput(str(root), root, "directory nesting limit exceeded")
            return
        try:
            with os.scandir(root) as entries:
                children = []
                for entry in entries:
                    seen += 1
                    if seen > MAX_ENTRIES:
                        raise CoreError("directory batch entry limit exceeded")
                    children.append(entry)
            for entry in sorted(children, key=lambda e: e.name):
                path = Path(entry.path)
                if entry.name.startswith(".") or entry.name in {"__MACOSX", "Thumbs.db", "desktop.ini"} or managed(path):
                    continue
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    yield from walk(path, depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    yield LocalInput(str(path), path)
        except OSError:
            yield LocalInput(str(root), root, "cannot enumerate directory")
    yield from walk(selected, 0)


def file_request(path: Path, profile: str, tags: tuple[str, ...], reprocess: bool, *,
                 preserve_layout: bool = False, page_markers: bool = False,
                 sections: bool = False, vision_model: str | None = None,
                 language: str | None = None, transcription_model: str | None = None,
                 continuous_context: bool = False, relative_path: str | None = None,
                 automated_tags: tuple[str, ...] = ()) -> AcquisitionRequest:
    suffix = path.suffix.lower()
    if suffix not in FILE_PROFILES:
        raise UnsupportedProfile("unsupported file format")
    if path.resolve() != path or not stat.S_ISREG(path.lstat().st_mode):
        raise CoreError("expected a regular local file")
    limit = artifact_limit()
    if exceeds(path.stat().st_size, limit):
        raise CoreError(f"local input exceeds the {limit // 1024**2} MiB artifact limit; original left untouched (DOCSRC_MAX_ARTIFACT_MIB)")
    data = read_regular(path, limit)
    asset = Artifact("original", path.name, FILE_MEDIA.get(suffix, "application/octet-stream"), data)
    return AcquisitionRequest(profile=profile, file=asset, tags=tags, reprocess=reprocess,
                              preserve_layout=preserve_layout, page_markers=page_markers, sections=sections,
                              vision_model=vision_model, language=language,
                              transcription_model=transcription_model, continuous_context=continuous_context,
                              relative_path=relative_path, automated_tags=automated_tags)
