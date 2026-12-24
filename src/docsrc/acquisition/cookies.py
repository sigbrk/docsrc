"""Host-local credential files, never serialized as acquisition inputs."""
from __future__ import annotations

from contextlib import contextmanager
import errno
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


class CookieAccessError(ValueError):
    """A credential problem with a safe, locally generated diagnostic."""


class CookieMissingError(FileNotFoundError):
    """Missing credential path, distinct from an unsafe or unreadable path."""


def _open_cookie(path: str | Path, flags: int, label: str, *, directory: int | None = None) -> int:
    try:
        return os.open(path, flags, dir_fd=directory)
    except FileNotFoundError:
        raise CookieMissingError(f"{label} is missing.") from None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
            detail="must be a real directory or regular file, not a symbolic link."
        elif exc.errno in (errno.EACCES, errno.EPERM):
            detail="cannot be opened by the Docsrc service user; check ownership and permissions."
        else:
            detail="could not be opened; check the Docsrc server's filesystem."
        raise CookieAccessError(f"{label} {detail}") from None


def _private_directory(fd: int, label: str) -> None:
    info = os.fstat(fd)
    if info.st_uid != os.getuid():
        raise CookieAccessError(f"{label} must be owned by the Docsrc service user.")
    if info.st_mode & 0o077:
        raise CookieAccessError(f"{label} is accessible to other users. Set its permissions to 0700 (chmod 700).")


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
            raise CookieAccessError("The cookie directory override must be an absolute filesystem path.")
        directory = _open_cookie(override, _DIR_FLAGS, "The configured cookie directory")
        try:
            _private_directory(directory, "The configured cookie directory")
            yield directory
        finally:
            os.close(directory)
        return
    with private_directory(cookie_state(state), "cookies", site) as directory:
        yield directory


@contextmanager
def private_directory(state: Path, *parts: str, create: bool = False) -> Iterator[int]:
    """Walk fixed installation-relative names with private, no-follow directory handles."""
    fd = _open_cookie(state, _DIR_FLAGS, "The selected Docsrc state directory")
    try:
        for index, name in enumerate(parts):
            if not name or "/" in name or name in (".", ".."):
                raise CookieAccessError("Invalid credential directory.")
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            label = "The " + ("state " if index == 0 else "") + "/".join(parts[:index+1]) + "/ directory"
            child = _open_cookie(name, _DIR_FLAGS, label, directory=fd)
            os.close(fd)
            fd = child
            _private_directory(fd, label)
        yield fd
    finally:
        os.close(fd)


def read_private_cookie(path: str | Path, limit: int, *, directory: int | None = None) -> bytes:
    return read_cookie_snapshot(path, limit, directory=directory)[0]


def read_cookie_snapshot(path: str | Path, limit: int, *,
                         directory: int | None = None) -> tuple[bytes, os.stat_result]:
    """Return content and metadata from the same verified private file descriptor."""
    if directory is None and not Path(path).is_absolute():
        raise CookieAccessError("The cookie file override must be an absolute filesystem path.")
    fd = _open_cookie(path, _FILE_FLAGS, "The cookie file", directory=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise CookieAccessError("The cookie file must be a regular file, not a directory or special file.")
        if info.st_uid != os.getuid():
            raise CookieAccessError("The cookie file must be owned by the Docsrc service user.")
        if info.st_mode & 0o077:
            raise CookieAccessError("The cookie file is accessible to other users. Set its permissions to 0600 (chmod 600).")
        if not info.st_size:
            raise CookieAccessError("The cookie file is empty.")
        if info.st_size > limit:
            raise CookieAccessError(f"The cookie file exceeds the {limit:,}-byte limit. Save only the required site cookies.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(limit + 1)
        after = os.fstat(fd)
        if (len(raw) != info.st_size or (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise CookieAccessError("The cookie file changed while being read. Finish editing it and retry.")
        return raw, after
    finally:
        os.close(fd)
