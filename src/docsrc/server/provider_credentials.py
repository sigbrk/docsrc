"""Owner-only, write-only credential management. No arbitrary paths or secret readback."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import secrets
import stat
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from docsrc.acquisition import substack, transcripts, twex
from docsrc.acquisition.api_keys import KEY_ENV, KEY_LIMIT, parse_key
from docsrc.acquisition.cookies import CookieAccessError, private_directory, read_cookie_snapshot
from docsrc.core.commands import ActionConflict


class CredentialChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: Literal["twexapi", "openai", "openrouter", "youtube", "substack"]
    host: str = Field(default="", max_length=248)
    revision: str = Field(max_length=64)
    action: Literal["save", "remove"]
    value: SecretStr | None = None


def _target(provider: str, host: str) -> tuple[tuple[str, ...], str, str | None]:
    if provider == "substack":
        if host != "substack.com" and not substack.publication_host(host):
            raise ValueError("Enter the exact publication hostname without a scheme, port or path.")
        return ("cookies", "substack.com"), host + ".cookie", substack.COOKIES_ENV
    if host:
        raise ValueError("Only Substack accepts a publication hostname.")
    if provider == "youtube":
        return ("cookies", "youtube.com"), "youtube.com.cookie", transcripts.YOUTUBE_COOKIES_ENV
    env = KEY_ENV[provider]
    if provider == "twexapi" and not os.environ.get(env):
        env = None
    return ("api-keys",), provider + ".key", env


def _revision(directory: int, name: str) -> str:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return "missing"
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise CookieAccessError("Use a service-owned regular file with mode 0600 and no links.")
    return _version(info)


def _version(info: os.stat_result) -> str:
    # Fence concurrent browser edits without exposing a hash of the credential.
    metadata = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns)
    return hashlib.sha256(str(metadata).encode()).hexdigest()


def _cookie_status(state: Path, provider: str, host: str) -> str:
    """Check the exact local session, without falling back to another host or making requests."""
    if provider == "youtube":
        _, info = transcripts.youtube_cookie_snapshot(state)
    else:
        name = substack.SHARED_COOKIE if host == "substack.com" else host + ".cookie"
        with substack.session_directory(state) as directory:
            raw, info = read_cookie_snapshot(name, 8192, directory=directory)
        substack.parse_session_cookie(raw, name, "Settings → Credentials")
    return _version(info) if info.st_nlink == 1 else ""


def _describe(state: Path, provider: str, host: str = "") -> dict:
    parts, name, env = _target(provider, host)
    item = {"provider": provider, "host": host}
    if env and env in os.environ:
        item["blocked"] = f"Managed by {env}. Unset it and restart the service to edit here."
    if provider in ("youtube", "substack"):
        if "blocked" not in item:
            item["location"] = "/".join((*parts, name))
        elif os.environ[env] == "":
            return {**item, "status": "disabled"}
        try:
            version = _cookie_status(state, provider, host)
        except FileNotFoundError:
            return {**item, "status": "file missing", "revision": "missing"}
        except (OSError, ValueError):
            item["status"] = "unreadable"
        else:
            if "blocked" in item:
                return {**item, "status": "readable"}
            if not version:
                return {**item, "status": "readable", "blocked": "Multiple hard links. Editing is disabled."}
            return {**item, "status": "readable", "revision": version}
    if "blocked" in item:
        return item
    try:
        with private_directory(state, *parts) as directory:
            revision = _revision(directory, name)
    except FileNotFoundError:
        revision = "missing"
    except (OSError, CookieAccessError):
        return {**item, "blocked": "Check service ownership, private directories (0700) and a regular file (0600) without links."}
    return {**item, "revision": revision}


def inventory(state: Path) -> dict:
    items = [_describe(state, provider) for provider in (*KEY_ENV, "youtube")]
    items.append(_describe(state, "substack", "substack.com"))
    if os.environ.get(substack.COOKIES_ENV) != "":
        try:
            with substack.session_directory(state) as directory:
                for name in sorted(os.listdir(directory)):
                    if name.endswith(".cookie") and substack.publication_host(name[:-7]):
                        items.append(_describe(state, "substack", name[:-7]))
        except (OSError, CookieAccessError):
            pass  # The shared row also reports inaccessible parent directories.
    return {"items": items, "twexapi": twex.usage.summary(state), "twexapi_ready": twex.configured(state), "youtube_limit": transcripts.MAX_YOUTUBE_COOKIE_BYTES, "state_directory": str(state)}


def _validated(change: CredentialChange) -> bytes:
    if change.value is None:
        raise ValueError("Enter a credential before saving.")
    raw = change.value.get_secret_value().encode("utf-8")
    if change.provider == "youtube":
        if len(raw) > transcripts.MAX_YOUTUBE_COOKIE_BYTES:
            raise ValueError("YouTube cookie file exceeds the size limit.")
        transcripts.validate_youtube_cookies(raw)
        return raw
    if len(raw) > KEY_LIMIT:
        raise ValueError("Credential exceeds 8192 bytes.")
    if change.provider == "substack":
        try:
            return substack.parse_session_cookie(raw, "session", "Settings → Credentials").encode("ascii")
        except substack.SubstackCookieError as exc:
            raise ValueError(str(exc)) from None
    return parse_key(raw).encode("ascii")


def update(state: Path, change: CredentialChange) -> None:
    parts, name, env = _target(change.provider, change.host)
    if env and env in os.environ:
        raise ActionConflict("Credential is managed by the service environment.")
    remove = change.action == "remove"
    if remove and (change.value is not None or change.revision == "missing"):
        raise ValueError("Select an existing credential to remove.")
    raw = None if remove else _validated(change)
    try:
        with private_directory(state, *parts, create=not remove) as directory:
            if change.revision != _revision(directory, name):
                raise ActionConflict("Credential changed. Refresh Credentials before editing.")
            if remove:
                os.unlink(name, dir_fd=directory)
            else:
                temporary = ".new-" + secrets.token_hex(16)
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    if change.revision != _revision(directory, name):
                        raise ActionConflict("Credential changed. Refresh Credentials before editing.")
                    os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=directory)
                    except FileNotFoundError:
                        pass
            os.fsync(directory)
    except (CookieAccessError, OSError):
        raise ValueError("Check the server's credential directory ownership and permissions, then refresh.") from None
    if change.provider == "twexapi":
        twex.clear_status(state)
