"""Read installation-local API keys without placing them in configs or subprocess environments."""
from __future__ import annotations

import os
from pathlib import Path
import re

from .cookies import CookieAccessError, private_directory, read_private_cookie

KEY_ENV = {"twexapi": "DOCSRC_TWEXAPI_KEY_FILE", "openai": "OPENAI_API_KEY",
           "openrouter": "OPENROUTER_API_KEY"}
KEY_LIMIT = 8192


def parse_key(raw: bytes) -> str:
    if not re.fullmatch(rb"[!-~]+", raw.strip()):
        raise CookieAccessError("Paste the API key alone, without spaces or an Authorization header.")
    return raw.strip().decode("ascii")


def api_key(provider: str, state: Path | None) -> str | None:
    """Honor host overrides first. Never infer another installation for a missing state."""
    override = os.environ.get(KEY_ENV[provider])
    try:
        if provider == "twexapi" and override:
            return parse_key(read_private_cookie(Path(override), KEY_LIMIT))
        if provider != "twexapi" and override is not None:
            return override if re.fullmatch(r"[!-~]+", override) else None
        if state is not None:
            with private_directory(state, "api-keys") as directory:
                return parse_key(read_private_cookie(provider + ".key", KEY_LIMIT, directory=directory))
    except FileNotFoundError:
        return None
    except (OSError, CookieAccessError):
        if provider == "twexapi":
            raise
        return None
    return None
