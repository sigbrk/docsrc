"""Restricted Codex inference, using the installed CLI and its native login.

Only a small inference configuration projection is inherited. The regular
agent configuration is never loaded into a document-processing session.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import tomllib
from urllib.parse import urlsplit

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import read_regular
from . import native_io
from .native_io import bounded_stdout, conversion_budget
from .vision import decode_model_json, MAX_RESPONSE_BYTES


class CodexUnavailable(CoreError):
    pass


class CodexInvalidResponse(CoreError):
    def __init__(self, message: str, *, issue: str = "invalid_json"):
        self.issue = issue
        super().__init__(message)


class CodexExecutionError(CoreError):
    def __init__(self, code: str, *, cli_issue: str | None = None, cli_setting: str | None = None,
                 exit_status: int | None = None):
        self.code = code
        self.cli_issue = cli_issue
        self.cli_setting = cli_setting
        self.exit_status = exit_status
        super().__init__(code)


def _failure_code(data: bytes) -> str:
    # Raw diagnostics can contain prompts, credentials and paths.
    message = data.lower()
    categories = {
        "codex_cli_configuration": (b"unknown feature flag", b"unexpected argument", b"unknown field",
            b"failed to parse config", b"error loading config", b"invalid configuration",
            b"permission profile", b"invalid permission", b"unknown permission", b"unknown variant",
            b"invalid type", b"unsupported sandbox"),
        "codex_authentication": (b"401 unauthorized", b"403 forbidden", b"status code 401",
            b"status code 403", b"not logged in", b"authentication failed", b"missing environment variable",
            b"missing api key", b"login required", b"invalid_api_key", b"token expired", b"unauthorized"),
        "codex_rate_limit": (b"rate limit", b"quota exceeded", b"usage limit", b"429 too many", b"insufficient_quota"),
        "codex_context_limit": (b"context_length_exceeded", b"maximum context length", b"context window exceeded",
            b"exceeds the context window", b"prompt is too long", b"input is too long"),
        "codex_network": (b"connection refused", b"connection reset", b"could not resolve",
            b"dns error", b"certificate", b"error sending request", b"network error", b"connection timed out"),
    }
    for code, markers in categories.items():
        if any(marker in message for marker in markers):
            return code
    return "codex_execution_failed"


def _stderr_error(path: Path, *, events: bytes = b"", exit_status: int | None = None) -> CodexExecutionError:
    try:
        with path.open("rb") as stream:
            data = stream.read(256 * 1024)
    except OSError:
        data = b""
    code = _failure_code(data)
    # Some Codex versions emit the provider error only in their JSONL stream
    # before exiting nonzero. Inspect error events in memory; never keep them.
    if code=="codex_execution_failed":
        messages=[]
        for line in events.splitlines():
            try:
                event=json.loads(line)
                if not isinstance(event,dict):
                    continue
                kind=event.get("type")
                if kind=="error":
                    value=event.get("message")
                elif kind=="turn.failed" and isinstance(event.get("error"),dict):
                    value=event["error"].get("message")
                elif kind=="item.completed" and isinstance(event.get("item"),dict) and event["item"].get("type")=="error":
                    value=event["item"].get("message")
                else:
                    continue
                if isinstance(value,str):
                    messages.append(value[:8192])
                if len(messages)>=32:
                    break
            except (ValueError,TypeError,UnicodeError):
                continue
        data="\n".join(messages).encode("utf-8","replace")
        code=_failure_code(data)
    if code != "codex_cli_configuration":
        return CodexExecutionError(code,exit_status=exit_status)
    issue, setting = _configuration_issue(data)
    return CodexExecutionError(code, cli_issue=issue, cli_setting=setting,exit_status=exit_status)


REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
_MODEL = re.compile(r"codex(?::([A-Za-z0-9_.:/-]{1,120}))?(?:@(" + "|".join(REASONING_EFFORTS) + r"))?\Z")


def parse_codex_model(value: str) -> tuple[str, str | None]:
    """Split an exact model selection and an optional request-local effort."""
    match = _MODEL.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError("invalid Codex model selection or reasoning effort")
    return match.group(1) or "", match.group(2)


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_PROVIDER_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_CONFIG_LIMIT = 1024 * 1024
_EVENT_LIMIT = 8 * 1024 * 1024

# These settings select inference/authentication, never agent capability.
_TOP_LEVEL = {
    "model", "model_provider", "model_reasoning_effort",
    "model_reasoning_summary", "model_verbosity", "service_tier",
    "openai_base_url", "chatgpt_base_url", "cli_auth_credentials_store",
    "forced_login_method", "forced_chatgpt_workspace_id", "model_context_window",
}
_PROVIDER_FIELDS = {
    "name", "base_url", "wire_api", "env_key", "env_key_instructions",
    "env_http_headers", "http_headers", "requires_openai_auth",
    "experimental_bearer_token", "supports_websockets", "query_params",
    "request_max_retries", "stream_max_retries", "stream_idle_timeout_ms",
}
# Do not forward arbitrary environment variables to the CLI. Native login,
# keyring, transport and explicitly configured provider credentials need these.
_ENVIRONMENT = {
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
    "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "XDG_CONFIG_HOME",
    "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
}
# Strict config parsing and the deny-root permission profile are mandatory;
# no fallback to the older read-only (host-readable) sandbox.
_DISABLED = (
    "shell_tool", "unified_exec", "view_image", "shell_snapshot", "hooks",
    "code_mode_host", "code_mode", "code_mode_only", "multi_agent", "multi_agent_v2",
    "apps", "plugins", "remote_plugin", "browser_use", "computer_use",
    "image_generation", "goals", "memories", "external_agent_memory_import",
    "skill_search", "skill_mcp_dependency_install",
    "skill_env_var_dependency_prompt", "tool_suggest", "standalone_web_search",
    "request_permissions_tool", "config_tools", "sleep_tool",
    "unbounded_connection_retries",
)
# The official stable .0 releases in this range have every other flag
# above, but no ConfigTools feature. It was introduced upstream in
# openai/codex@64486281e3b6fc148ef02d663b259ba9099b145d and is present
# in 0.176.1 and 0.177.1. Do not guess about forks, prereleases, or
# unreviewed versions; keep the full policy for those builds.
_CONFIG_TOOLS_ABSENT = frozenset(f"0.{minor}.0" for minor in range(166, 176))

_POLICY = (
    'approval_policy="never"', 'approvals_reviewer="user"',
    'default_permissions="docsrc_inference"',
    'permissions.docsrc_inference.filesystem={":root"="deny"}',
    'permissions.docsrc_inference.network.enabled=false',
    'shell_environment_policy.inherit="none"',
    'web_search="disabled"', 'mcp_servers={}', 'apps._default.enabled=false',
    'plugins._default.enabled=false', 'project_doc_max_bytes=0',
    'tools.update_plan.enabled=false', 'tools.experimental_request_user_input.enabled=false',
    'features.skip_host_skill_discovery=true',
    'features.omit_skill_descriptions=true',
    'history.persistence="none"',
    # The required skip_host_skill_discovery flag is under development in
    # Codex 0.177.1. Its startup advisory is emitted as a JSON error item.
    # Suppress that specific advisory at the source, not arbitrary error events.
    'suppress_unstable_features_warning=true',
)


def safe_configuration_detail(issue: object, setting: object) -> tuple[str | None,str | None]:
    """Validate diagnostic names even when reloaded from a local log."""
    if not isinstance(issue,str) or issue not in {"unknown_feature","unexpected_argument","unknown_field",
            "permission_profile","invalid_config_value","config_parse"}:
        return None,None
    if issue=="unknown_feature":
        allowed=set(_DISABLED)|{"skip_host_skill_discovery","omit_skill_descriptions"}
    elif issue=="unexpected_argument":
        allowed={"--ask-for-approval","--strict-config","--disable","--ignore-user-config","--ignore-rules",
                 "--skip-git-repo-check","--ephemeral","--json","--output-last-message","--output-schema","--image","-c"}
    elif issue=="unknown_field":
        allowed=set(_TOP_LEVEL)|_PROVIDER_FIELDS|set(_DISABLED)|{
            part for policy in _POLICY for part in policy.split("=",1)[0].split(".")}
    else:
        allowed=set()
    return issue,setting if isinstance(setting,str) and setting in allowed else None


def _configuration_issue(data: bytes) -> tuple[str, str | None]:
    """Report only fixed categories and adapter-owned setting names, never stderr."""
    message = data.lower()
    # Match the rejected token immediately after the CLI diagnostic, not
    # arbitrary substrings in paths, prompts, or lists of expected options.
    allowed_fields = (set(_TOP_LEVEL) | _PROVIDER_FIELDS |
                      {part for policy in _POLICY for part in policy.split("=", 1)[0].split(".")} |
                      set(_DISABLED))
    patterns = (
        ("unknown_feature", rb"unknown feature flag:\s*['\"\x60 ]*([a-z0-9_.-]+)", set(_DISABLED) |
         {"skip_host_skill_discovery", "omit_skill_descriptions"}),
        ("unexpected_argument", rb"unexpected argument\s+['\"\x60]?([a-z0-9_-]+)",
         {"--ask-for-approval", "--strict-config", "--disable", "--ignore-user-config", "--ignore-rules",
          "--skip-git-repo-check", "--ephemeral", "--json", "--output-last-message", "--output-schema", "--image", "-c"}),
        ("unknown_field", rb"unknown field\s+['\"\x60]?([a-z0-9_.-]+)", allowed_fields),
    )
    for issue, pattern, allowed in patterns:
        match = re.search(pattern, message)
        if match:
            token = match.group(1).decode("ascii")
            return issue, token if token in allowed else None
    if any(marker in message for marker in (b"permission profile", b"invalid permission", b"unknown permission",
                                             b"unsupported sandbox")):
        return "permission_profile", None
    if any(marker in message for marker in (b"invalid type", b"unknown variant")):
        return "invalid_config_value", None
    return "config_parse", None


@dataclass(frozen=True)
class CodexConfig:
    executable: str
    overrides: tuple[str, ...]
    env: dict[str, str]


@dataclass(frozen=True)
class CodexResult:
    raw: bytes
    input_tokens: int
    output_tokens: int


def _cli_version(config: CodexConfig, scratch: Path) -> str | None:
    """Inspect the installed binary without a prompt, user config or credentials."""
    env = {key: config.env[key] for key in ("PATH",) if key in config.env}
    env.update(HOME=str(scratch), CODEX_HOME=str(scratch))
    try:
        raw = native_io.bounded_stdout([config.executable, "--version"],
                                       timeout=5, limit=1024, cwd=scratch, env=env)
    except (OSError, CoreError, TimeoutError):
        # No version-based exception to the full policy without a known version.
        return None
    match = re.fullmatch(rb"codex-cli (0\.[0-9]+\.[0-9]+)\s*", raw)
    return match.group(1).decode("ascii") if match else None


def _disabled_features(version: str | None) -> tuple[str, ...]:
    return tuple(name for name in _DISABLED
                 if not (name == "config_tools" and version in _CONFIG_TOOLS_ABSENT))


def _read_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return tomllib.loads(read_regular(path.resolve(strict=True), _CONFIG_LIMIT).decode("utf-8"))
    except (OSError, CoreError, ValueError, UnicodeError):
        raise CodexUnavailable("cannot read the Codex inference configuration") from None


def _toml(value) -> str:
    """Serialize only the deliberately supported scalar/table values."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(_toml(k) + "=" + _toml(v) for k, v in sorted(value.items())) + "}"
    raise CodexUnavailable("unsupported value in Codex inference configuration")


def _endpoint(value) -> str:
    # No embedded credentials or query secrets in process arguments.
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or any(ord(c) < 32 for c in value)):
            raise ValueError()
        if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError()
    except (TypeError, ValueError, AttributeError):
        raise CodexUnavailable("Codex endpoint must use HTTPS or an explicit loopback HTTP provider") from None
    return value


def _project_provider(value: dict, env: dict[str, str]) -> dict:
    if not isinstance(value, dict):
        raise CodexUnavailable("invalid configured Codex model provider")
    # Auth subprocesses and external OAuth/device flows are not started by
    # Docsrc. Fail instead of silently falling back to a different account.
    if set(value) - _PROVIDER_FIELDS:
        raise CodexUnavailable("selected Codex provider uses unsupported inference or authentication settings")
    result = {k: v for k, v in value.items() if k not in {
        "http_headers", "experimental_bearer_token", "env_key_instructions",
        "request_max_retries", "stream_max_retries", "supports_websockets",
    }}
    if "base_url" in result:
        result["base_url"] = _endpoint(result["base_url"])
    if result.get("wire_api", "responses") != "responses":
        raise CodexUnavailable("selected Codex provider must support the Responses API")
    if "query_params" in result:
        params = result["query_params"]
        if not isinstance(params, dict) or any(
                k != "api-version" or not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,40}", v)
                for k, v in params.items()):
            raise CodexUnavailable("unsupported Codex provider query parameters")
    key = result.get("env_key")
    if key is not None:
        if not isinstance(key, str) or not _ENV_NAME.fullmatch(key):
            raise CodexUnavailable("invalid Codex provider credential variable")
        if key in os.environ:
            env[key] = os.environ[key]
    token = value.get("experimental_bearer_token")
    if token is not None:
        if key is not None or not isinstance(token, str) or not token or any(ord(c) < 33 for c in token):
            raise CodexUnavailable("unsupported Codex bearer credential configuration")
        # Never put credentials into argv, prompts, logs or the vault.
        env["DOCSRC_CODEX_PROVIDER_TOKEN"] = token
        result["env_key"] = "DOCSRC_CODEX_PROVIDER_TOKEN"
    headers = value.get("env_http_headers", {})
    static = value.get("http_headers", {})
    if not isinstance(headers, dict) or not isinstance(static, dict):
        raise CodexUnavailable("invalid Codex provider headers")
    forwarded = {}
    for name, var in headers.items():
        if not isinstance(name, str) or not isinstance(var, str) or not _ENV_NAME.fullmatch(var):
            raise CodexUnavailable("invalid Codex provider header variable")
        if var in os.environ:
            env[var] = os.environ[var]
        forwarded[name] = var
    for index, (name, header) in enumerate(sorted(static.items())):
        if not isinstance(header, str) or name in forwarded or "\r" in header or "\n" in header:
            raise CodexUnavailable("invalid Codex provider static headers")
        var = f"DOCSRC_CODEX_HEADER_{index}"
        env[var] = header
        forwarded[name] = var
    if forwarded:
        result["env_http_headers"] = forwarded
    result["request_max_retries"] = 0
    result["stream_max_retries"] = 0
    result["supports_websockets"] = False
    return result


def codex_config(model: str) -> CodexConfig:
    model_name, effort = parse_codex_model(model)
    executable = shutil.which("codex")
    if not executable:
        raise CodexUnavailable("Codex CLI is not installed or on PATH")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    config = _read_config(home / "config.toml")
    # Preserve an explicitly selected user profile (old inline or new file
    # form), but only project its model settings. Never read project config.
    profile = config.get("profile")
    if profile is not None:
        if not isinstance(profile, str) or not _PROVIDER_ID.fullmatch(profile):
            raise CodexUnavailable("invalid Codex configuration profile")
        profiles = config.get("profiles", {})
        if not isinstance(profiles, dict):
            raise CodexUnavailable("invalid Codex configuration profiles")
        layer = profiles.get(profile, {})
        if not isinstance(layer, dict):
            raise CodexUnavailable("invalid Codex configuration profile")
        config = {**config, **layer, **_read_config(home / (profile + ".config.toml"))}
    if config.get("config_server") or config.get("model_catalog_json"):
        raise CodexUnavailable("managed config-server or custom model catalog requires separate Codex qualification")
    env = {k: v for k, v in os.environ.items() if k in _ENVIRONMENT}
    env["CODEX_HOME"] = str(home)  # native file/keyring auth; no token copying
    selected = {k: v for k, v in config.items() if k in _TOP_LEVEL}
    if model_name:
        selected["model"] = model_name
    if effort is not None:
        selected["model_reasoning_effort"] = effort
    for key in ("openai_base_url", "chatgpt_base_url"):
        if key in selected:
            selected[key] = _endpoint(selected[key])
    provider = selected.get("model_provider", "openai")
    if not isinstance(provider, str) or not _PROVIDER_ID.fullmatch(provider):
        raise CodexUnavailable("invalid Codex model provider selection")
    providers = config.get("model_providers", {})
    if not isinstance(providers, dict):
        raise CodexUnavailable("invalid Codex model providers")
    if provider != "openai" and provider in providers:
        selected["model_providers"] = {provider: _project_provider(providers[provider], env)}
    elif provider != "openai" and provider not in {"ollama", "lmstudio"}:
        raise CodexUnavailable("selected Codex model provider is not supported by the restricted adapter")
    # Values here contain no configured bearer tokens or static header values.
    overrides = tuple(k + "=" + _toml(v) for k, v in sorted(selected.items()))
    return CodexConfig(executable, overrides, env)


# Codex emits this advisory as an error item even though disabling the
# code-mode host is intentional. Since 0.179.0 it includes warning severity.
# The upstream take_unavailable_warning() distinguishes fail-closed from
# direct fallback.
_CODE_MODE_DISABLED_ADVISORY = (
    "Code Mode is unavailable because code-mode host is disabled. "
    "Code mode will fail closed; enable `features.code_mode_host` and install `codex-code-mode-host`."
)


def _decode_events(events: bytes, raw: bytes) -> CodexResult:
    """Accept exactly one completed text-only turn and one known startup advisory."""
    thread_started = started = completed = advisory_seen = False
    final = None
    usage = None
    issue = "malformed_event"
    try:
        for line in events.splitlines():
            issue = "malformed_event"
            item = json.loads(line)
            kind = item["type"]
            issue = "event_sequence"
            if completed:
                raise ValueError()
            if kind == "thread.started":
                if thread_started or started:
                    raise ValueError()
                thread_started = True
            elif kind == "turn.started":
                if not thread_started or started:
                    raise ValueError()
                started = True
            elif kind in {"item.started", "item.updated", "item.completed"}:
                event = item["item"]
                if not started:
                    issue = "unexpected_startup_event"
                    # Accept precisely the locally generated advisory in its
                    # observed position. Never accept direct-tool fallback,
                    # arbitrary warnings, duplicate advisories or in-turn errors.
                    if (thread_started and not advisory_seen and kind == "item.completed"
                            and set(item) == {"type", "item"}
                            and isinstance(event, dict)
                            and event.keys() - {"severity"} == {"id", "type", "message"}
                            and event.get("severity", "warning") == "warning"
                            and isinstance(event["id"], str) and event["id"]
                            and event["type"] == "error"
                            and event["message"] == _CODE_MODE_DISABLED_ADVISORY):
                        advisory_seen = True
                        continue
                    raise ValueError()
                issue = "unexpected_turn_item"
                if event["type"] not in {"reasoning", "agent_message"}:
                    raise ValueError()
                if kind == "item.completed" and event["type"] == "agent_message":
                    issue = "invalid_agent_message"
                    if final is not None or not isinstance(event["text"], str):
                        raise ValueError()
                    final = event["text"]
            elif kind == "turn.completed":
                if not started:
                    raise ValueError()
                issue = "invalid_usage"
                usage = item["usage"]
                completed = True
            else:
                issue = "unexpected_event"
                raise ValueError()
        issue = "incomplete_turn"
        if not completed or final is None:
            raise ValueError()
        issue = "output_mismatch"
        if raw.decode("utf-8").strip() != final.strip():
            raise ValueError()
        issue = "invalid_usage"
        counts = (usage["input_tokens"], usage["output_tokens"])
        if any(type(v) is not int or not 0 <= v <= 10**9 for v in counts):
            raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        raise CodexInvalidResponse("Codex did not return one completed tool-free text response",
                                   issue=issue) from None
    return CodexResult(raw, *counts)


def run_codex(prompt: str, model: str, *, image: bytes | None = None,
              suffix: str = ".png", max_response: int = MAX_RESPONSE_BYTES,
              output_schema: dict | None = None) -> CodexResult:
    config = codex_config(model)
    if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".heic", ".tif", ".tiff"}:
        raise ValueError("unsupported Codex image suffix")
    if not isinstance(prompt, str) or not prompt.strip() or not 0 < max_response <= 4 * 1024 * 1024:
        raise ValueError("invalid Codex inference request")
    with tempfile.TemporaryDirectory(prefix="docsrc-codex-") as directory, conversion_budget(300):
        scratch = Path(directory)
        # Separate home for the metadata-only probe. Never expose inference
        # input or native login during capability/version selection.
        with tempfile.TemporaryDirectory(prefix="docsrc-codex-version-") as probe:
            version = _cli_version(config, Path(probe))
        prompt_file = scratch / "prompt.txt"
        output = scratch / "last-message.json"
        stderr = scratch / "stderr.txt"
        prompt_file.write_text(
            "Return only the requested JSON. Do not use tools, inspect files, or take actions.\n\n" + prompt,
            encoding="utf-8",
        )
        argv = [config.executable, "--ask-for-approval", "never", "--strict-config"]
        for name in _disabled_features(version):
            argv.extend(["--disable", name])
        for override in (*config.overrides, *_POLICY):
            argv.extend(["-c", override])
        argv.extend(["exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                     "--skip-git-repo-check", "--json", "--output-last-message", str(output)])
        schema_size=0
        if output_schema is not None:
            # Adapter-owned schema, not a user path. Keep it in the bounded
            # scratch directory and never relax the restricted CLI profile.
            encoded=json.dumps(output_schema,ensure_ascii=True,separators=(",",":"),allow_nan=False).encode()
            if len(encoded)>128*1024:
                raise ValueError("Codex output schema exceeds byte budget")
            schema_file=scratch/"output-schema.json"
            schema_file.write_bytes(encoded)
            schema_size=len(encoded)
            argv.extend(["--output-schema",str(schema_file)])
        if image is not None:
            path = scratch / ("image" + suffix)
            path.write_bytes(image)
            argv.extend(["--image", str(path)])
        argv.append("-")
        try:
            events = bounded_stdout(argv, timeout=300, limit=_EVENT_LIMIT, cwd=scratch,
                                    env=config.env, input_path=prompt_file, watch_directory=scratch,
                                    stderr_path=stderr,
                                    file_budget=len(image or b"") + prompt_file.stat().st_size + schema_size + max_response + 256 * 1024)
            try:
                raw = read_regular(output, max_response)
            except CoreError:
                raise CodexInvalidResponse("Codex final output missing or exceeds byte budget",issue="missing_output") from None
            return _decode_events(events, raw)
        except CodexInvalidResponse:
            raise
        except TimeoutError:
            raise CodexExecutionError("codex_timeout") from None
        except native_io.NativeProcessError as exc:
            raise _stderr_error(stderr,events=exc.diagnostic_stdout,exit_status=exc.exit_status) from None
        except (OSError, CoreError) as exc:
            # Never retry with weaker permissions or another provider.
            if str(exc) in {"native diagnostic output exceeds byte budget","native conversion scratch output exceeds byte budget",
                            "extraction output exceeds byte budget"}:
                raise CodexExecutionError("codex_native_output_budget") from None
            raise _stderr_error(stderr) from None


def request_codex(prompt: str, model: str, *, image: bytes | None = None,
                  suffix: str = ".png") -> tuple[dict, bytes]:
    result = run_codex(prompt, model, image=image, suffix=suffix)
    try:
        parsed, _ = decode_model_json(result.raw.decode("utf-8"))
    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise CodexInvalidResponse("Codex returned an unusable final JSON response") from None
    return parsed, result.raw
