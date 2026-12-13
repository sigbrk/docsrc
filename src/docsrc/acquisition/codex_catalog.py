"""Read-only model suggestions from the installed Codex CLI's own catalog.

No inference, agent session, account/token inspection or remote provider
request. The local cache is advisory, not proof of current account access.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import tempfile
from threading import Lock
import time
import tomllib

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import read_regular
from . import native_io
from .codex_provider import CodexConfig, codex_config

_CATALOG_BYTES = 16 * 1024 * 1024
_MODEL_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,120}\Z")
_EFFORT = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
_MAX_MODELS = 256
_BUNDLE_LOCK = Lock()
# Avoid repeatedly launching even a metadata-only probe from multiple tabs.
# Retain only sanitized picker metadata, never the raw catalog.
_BUNDLE: tuple[tuple, float, list[dict], str | None] | None = None


def _model_id(value: object) -> str | None:
    return value if isinstance(value, str) and _MODEL_ID.fullmatch(value) else None


def _effort(value: object) -> str | None:
    return value if isinstance(value, str) and _EFFORT.fullmatch(value) else None


def _picker_models(catalog: object) -> list[dict]:
    """Use the exact slug, not the display name, and only picker-visible text models."""
    if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
        raise ValueError("unrecognized Codex catalog format")
    result = []
    seen = set()
    for entry in catalog["models"]:
        if not isinstance(entry, dict) or entry.get("visibility") != "list":
            continue
        modalities = entry.get("input_modalities", ["text", "image"])
        if not isinstance(modalities, list) or "text" not in modalities:
            continue
        slug = _model_id(entry.get("slug"))
        if slug is None or slug in seen:
            continue
        display = entry.get("display_name")
        if (not isinstance(display, str) or not display.strip() or len(display.encode()) > 256
                or any(ord(c) < 32 or ord(c) == 127 for c in display)):
            display = slug
        efforts = entry.get("supported_reasoning_levels", [])
        efforts = list(dict.fromkeys(value for e in efforts[:32]
                       if isinstance(e, dict) and (value := _effort(e.get("effort"))))) if isinstance(efforts, list) else []
        priority = entry.get("priority")
        result.append((priority if type(priority) is int else 2**31, {
            "id": slug, "value": "codex:" + slug, "display_name": display,
            "default_reasoning_effort": _effort(entry.get("default_reasoning_level")),
            "reasoning_efforts": efforts,
        }))
        seen.add(slug)
        if len(result) >= _MAX_MODELS:
            break
    return [item for _, item in sorted(result, key=lambda pair: pair[0])]


def _fetched_at(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.isoformat() if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _bundled_models(config: CodexConfig) -> tuple[list[dict], str | None]:
    global _BUNDLE
    # This command is deliberately the bundled-only debug subcommand, never
    # the normal app-server or exec path. Run it with an empty private home
    # and only PATH so no user config, login, credentials or corpus is loaded.
    binary = Path(config.executable).resolve(strict=True)
    st = binary.stat()
    key = (str(binary), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    with _BUNDLE_LOCK:
        if _BUNDLE is not None and _BUNDLE[0] == key and time.monotonic() - _BUNDLE[1] < 300:
            return _BUNDLE[2], _BUNDLE[3]
        models = []
        issue = None
        try:
            with tempfile.TemporaryDirectory(prefix="docsrc-codex-catalog-") as temp:
                scratch = Path(temp)
                env = {k: config.env[k] for k in ("PATH",) if k in config.env}
                env.update(HOME=temp, CODEX_HOME=temp, XDG_CONFIG_HOME=temp, XDG_CACHE_HOME=temp)
                raw = native_io.bounded_stdout([str(binary), "debug", "models", "--bundled"],
                                               timeout=5, limit=_CATALOG_BYTES, cwd=scratch, env=env)
                models = _picker_models(json.loads(raw))
                if not models:
                    issue = "bundled_empty"
        except TimeoutError:
            issue = "bundled_timeout"
        except native_io.NativeProcessError:
            issue = "bundled_command_failed"
        except (CoreError, OSError, ValueError, RecursionError):
            # Older binaries may not implement this optional debug command.
            # Never return raw CLI output or retry via an agent.
            issue = "bundled_unreadable"
        _BUNDLE = (key, time.monotonic(), models, issue)
        return models, issue


def model_catalog() -> dict:
    result = {"source": "unavailable", "configured_model": None,
              "configured_reasoning_effort": None, "fetched_at": None, "models": [],
              "catalog_issue": None, "cache_issue": None}
    try:
        config = codex_config("codex")
        selected = tomllib.loads("\n".join(config.overrides))
    except (CoreError, OSError, ValueError, RecursionError):
        return {**result, "catalog_issue": "codex_configuration_unavailable"}
    result["configured_model"] = _model_id(selected.get("model"))
    result["configured_reasoning_effort"] = _effort(selected.get("model_reasoning_effort"))
    # Custom provider/gateway catalogs cannot be safely associated with a
    # stock OpenAI cache or bundled list. Keep explicit model entry available.
    if (selected.get("model_provider", "openai") != "openai"
            or "openai_base_url" in selected or "chatgpt_base_url" in selected):
        return {**result, "source": "configured", "catalog_issue": "custom_provider"}
    cache_path = Path(config.env["CODEX_HOME"]) / "models_cache.json"
    try:
        cache = json.loads(read_regular(cache_path, _CATALOG_BYTES))
        models = _picker_models(cache)
        if models:
            return {**result, "source": "cache", "models": models,
                    "fetched_at": _fetched_at(cache.get("fetched_at"))}
        result["cache_issue"] = "cache_empty"
    except (CoreError, OSError, ValueError, RecursionError):
        result["cache_issue"] = "cache_unreadable" if cache_path.exists() else "cache_missing"
    try:
        models, issue = _bundled_models(config)
    except (OSError, CoreError, ValueError):
        models, issue = [], "bundled_unreadable"
    if models:
        return {**result, "source": "bundled", "models": models}
    return {**result, "source": "configured", "catalog_issue": issue}
