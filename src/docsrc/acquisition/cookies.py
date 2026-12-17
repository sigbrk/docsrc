"""Host-local credential files, never serialized as acquisition inputs."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import stat
from typing import Iterator

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def cookie_state(state: Path | None = None) -> Path:
    if state is None:
        # Resolve through the same platform/installation convention as CLI.
        from docsrc.core.installation import default_state
        state = default_state()
    return state.expanduser().absolute()


def _private_directory(fd: int) -> None:
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("expected an owner-only cookie directory")


@contextmanager
def cookie_directory(site: str, *, state: Path | None = None,
                     override: Path | None = None) -> Iterator[int]:
    """Open the private site directory without following its symlink.

    Both levels of the default cookie tree must be private. Explicit
    host-local directory overrides retain their existing security contract.
    Missing paths are distinguished from insecure or unreadable paths.
    """
    if override is not None:
        if not override.is_absolute():
            raise ValueError("absolute cookie directory required")
        directory = os.open(override, _DIR_FLAGS)
        try:
            _private_directory(directory)
            yield directory
        finally:
            os.close(directory)
        return
    root = os.open(cookie_state(state), _DIR_FLAGS)
    try:
        cookies = os.open("cookies", _DIR_FLAGS, dir_fd=root)
        try:
            _private_directory(cookies)
            directory = os.open(site, _DIR_FLAGS, dir_fd=cookies)
            try:
                _private_directory(directory)
                yield directory
            finally:
                os.close(directory)
        finally:
            os.close(cookies)
    finally:
        os.close(root)


def read_private_cookie(path: str | Path, limit: int, *, directory: int | None = None) -> bytes:
    """Read one owner-only, bounded regular file using its verified descriptor."""
    if directory is None and not Path(path).is_absolute():
        raise ValueError("absolute cookie file required")
    fd = os.open(path, _FILE_FLAGS, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or not 0 < info.st_size <= limit):
            raise ValueError("expected a bounded owner-only cookie file")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        if (len(raw) != info.st_size or (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise ValueError("cookie file changed during read")
        return raw
