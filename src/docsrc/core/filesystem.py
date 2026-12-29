"""Bounded, exact-byte managed filesystem operations (local POSIX filesystems)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile

from .commands import CoreError, IntegrityError

MAX_ARTIFACT_BYTES = 25 * 1024 * 1024
MAX_PACKET_BYTES = 100 * 1024 * 1024
# Managed Markdown includes a bounded metadata header in addition to the body.
MAX_MANAGED_BYTES = MAX_ARTIFACT_BYTES + 1024 * 1024


def _configured_limit(variable: str, default: int | None, *, allow_unlimited: bool = True) -> int | None:
    """Trusted process configuration: 0/none disables the admission policy."""
    value = os.environ.get(variable)
    if value is None:
        return default
    if allow_unlimited and value.strip().lower() in {"0", "none", "unlimited"}:
        return None
    if not value.isascii() or not value.isdecimal() or len(value) > 10 or int(value) <= 0:
        unlimited = " or 0 (no policy limit)" if allow_unlimited else ""
        raise CoreError(f"{variable} must be a positive MiB integer{unlimited}")
    return int(value) * 1024**2


def artifact_limit() -> int | None:
    return _configured_limit("DOCSRC_MAX_ARTIFACT_MIB", MAX_ARTIFACT_BYTES)


def packet_limit() -> int | None:
    return _configured_limit("DOCSRC_MAX_PACKET_MIB", MAX_PACKET_BYTES)


def forward_video_limit() -> int:
    """Videos above the ordinary GitHub blob limit stay in private custody."""
    limit = _configured_limit("DOCSRC_MAX_FORWARD_VIDEO_MIB", 100 * 1024**2, allow_unlimited=False)
    assert limit is not None
    return limit


def manual_media_limits() -> tuple[int,int]:
    from .manual_media import configured
    limits = configured().effective()
    return limits["artifact_bytes"], limits["packet_bytes"]


def exceeds(size: int, limit: int | None) -> bool:
    return limit is not None and size > limit


def check_storage_budget(sizes: list[int], *, extra: int = 0, manual_media: tuple[int,...] = ()) -> None:
    if any(exceeds(size, artifact_limit()) for size in sizes):
        raise CoreError("artifact exceeds configured storage limit (DOCSRC_MAX_ARTIFACT_MIB)")
    if manual_media:
        artifact, packet = manual_media_limits()
        if max(manual_media) > artifact or sum(sizes) + sum(manual_media) + extra > packet:
            raise CoreError("capture exceeds the manual media budget (Settings → Acquisition or installation storage limits)")
    elif exceeds(sum(sizes) + extra, packet_limit()):
        raise CoreError("packet exceeds configured storage limit (DOCSRC_MAX_PACKET_MIB)")


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def checked_dir(path: Path, *, create: bool = False, mode: int = 0o700) -> None:
    if create:
        try:
            path.mkdir(mode=mode)
            fsync_dir(path.parent)
        except FileExistsError:
            pass
    try:
        st = path.lstat()
    except FileNotFoundError as exc:
        raise IntegrityError("managed directory is missing") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise IntegrityError("managed directory is not a regular directory")


def managed_path(root: Path, relative: str, *, create_parents: bool = False) -> Path:
    p = PurePosixPath(relative)
    if (p.is_absolute() or not p.parts or p.as_posix() != relative
            or any(x in {".", ".."} for x in p.parts) or "\\" in relative):
        raise IntegrityError("invalid managed relative path")
    checked_dir(root)
    parent = root
    for part in p.parts[:-1]:
        parent = parent / part
        checked_dir(parent, create=create_parents)
    return parent / p.parts[-1]


def read_regular(path: Path, limit: int | None = MAX_MANAGED_BYTES) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or exceeds(before.st_size, limit):
                raise IntegrityError("expected a bounded regular file")
            # Read the exact observed length, not an enormous configured limit.
            data = stream.read(before.st_size + 1)
            after = os.fstat(stream.fileno())
            if (exceeds(len(data), limit) or len(data) != before.st_size
                    or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise IntegrityError("file changed while reading or exceeds limit")
            return data
    except OSError as exc:
        raise IntegrityError("cannot safely read managed or supplied file") from exc


def verify(path: Path, digest: str, size: int) -> bytes:
    if type(size) is not int or size < 0:
        raise IntegrityError("invalid registered file size")
    from .file_work import current, BULK
    if size >= BULK and (batch := current.get()) is not None:
        cached = batch.read(path, digest, size)
        if cached is not None:
            return cached
        if size > MAX_MANAGED_BYTES:
            raise IntegrityError("large file was not verified before publication")
    # Existing registered bytes must remain readable after lowering the policy.
    data = read_regular(path, size)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise IntegrityError("managed file does not match its manifest")
    return data


def write_new(path: Path, data: bytes) -> None:
    """Publish flushed bytes without ever replacing an existing path."""
    from .file_work import current, BULK
    if len(data) >= BULK and (batch := current.get()) is not None:
        if batch.publish(path, data):
            return
        if len(data) > MAX_MANAGED_BYTES:
            raise IntegrityError("large file was not prepared before publication")
    fd, name = tempfile.mkstemp(prefix=".docsrc-", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp, path, follow_symlinks=False)
        fsync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)
        fsync_dir(path.parent)
