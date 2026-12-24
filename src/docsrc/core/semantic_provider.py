"""Explicit text-only semantic inference. No agent tools, filesystem access or retries."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from docsrc.acquisition.api_keys import api_key
import re
import urllib.error
import urllib.request

from docsrc.acquisition.tls import tls_context
from .commands import CoreError

MAX_RESPONSE = 4 * 1024 * 1024
MAX_OUTPUT_TOKENS = 16384
MAX_PROVIDER_OUTPUT_TOKENS = 65536
MODEL = re.compile(r"(openai|openrouter):([A-Za-z0-9][A-Za-z0-9_.:/-]{0,199})\Z")


class ProviderError(CoreError):
    """Do not retain remote errors, response text or credentials."""

    _DETAILS = {
        "codex_cli_configuration": "Codex rejected the restricted CLI configuration. Check codex --version; no weaker permissions were attempted.",
        "codex_configuration": "The configured Codex provider or login settings are unsupported or unavailable.",
        "codex_authentication": "Check the existing Codex login or configured provider credential.",
        "codex_rate_limit": "Codex reported a quota or rate limit.",
        "codex_network": "Codex could not reach its configured provider.",
        "codex_timeout": "Codex did not complete within the inference deadline.",
        "codex_execution_failed": "Codex exited unsuccessfully.",
        "codex_invalid_response": "Codex returned an incomplete, non-JSON, or tool-bearing response.",
        "codex_output_budget": "Codex reported output usage above the requested budget. Reduce documents per batch or increase the output budget.",
        "codex_context_limit": "Codex reported that the request exceeds the configured model context window. Reduce the input budget or documents per batch.",
        "codex_native_output_budget": "Codex exceeded a local output or diagnostic byte limit.",
        "provider_configuration": "The configured provider or its credential is unavailable. Check the server environment and model selection.",
        "provider_authentication": "The provider rejected authentication or authorization. Check the configured credential and model access.",
        "provider_rate_limit": "The provider reported a quota or rate limit.",
        "provider_network": "The provider could not be reached. Check the network and TLS configuration.",
        "provider_timeout": "The provider request timed out.",
        "provider_http_error": "The provider returned an unsuccessful HTTP status.",
        "provider_output_budget": "The provider stopped before returning the complete response. Reduce documents per batch or increase the output budget.",
        "provider_invalid_response": "The provider did not return a complete, valid JSON response.",
        "provider_redirect": "The provider redirected the request; redirects are not followed.",
        "provider_internal_error": "Inference failed without a more specific diagnostic. Run a synthetic provider check before retrying.",
    }

    _RESPONSE_ISSUES = frozenset({
        "malformed_event", "event_sequence", "unexpected_startup_event", "unexpected_turn_item",
        "invalid_agent_message", "unexpected_event", "incomplete_turn", "output_mismatch",
        "invalid_usage", "invalid_json", "missing_output",
    })

    def __init__(self, message: str, *, detail_code: str | None = None,
                 cli_issue: str | None = None, cli_setting: str | None = None,
                 response_issue: str | None = None, http_status: int | None = None,
                 exit_status: int | None = None, output_tokens: int | None = None,
                 output_budget: int | None = None):
        super().__init__(message)
        self.detail_code = detail_code if isinstance(detail_code,str) and detail_code in self._DETAILS else None
        self.cli_issue = cli_issue
        self.cli_setting = cli_setting
        self.response_issue = response_issue if isinstance(response_issue,str) and response_issue in self._RESPONSE_ISSUES else None
        self.http_status = http_status
        self.exit_status = exit_status
        self.output_tokens = output_tokens
        self.output_budget = output_budget

    def detail(self) -> dict:
        if self.detail_code is None:
            return {}
        result = {"provider_detail": self.detail_code, "provider_hint": self._DETAILS[self.detail_code]}
        # These values are fixed categories or adapter-owned, allowlisted
        # names from _configuration_issue, never native diagnostic text.
        if self.detail_code == "codex_cli_configuration":
            from dardatech_platform.codex_provider import safe_configuration_detail
            issue,setting=safe_configuration_detail(self.cli_issue,self.cli_setting)
            if issue:
                result["provider_cli_issue"]=issue
            if setting:
                result["provider_cli_setting"]=setting
        if self.detail_code == "codex_invalid_response" and self.response_issue:
            result["provider_response_issue"] = self.response_issue
        if type(self.http_status) is int and 100<=self.http_status<=599:
            result["provider_http_status"]=self.http_status
        if type(self.exit_status) is int and -255<=self.exit_status<=255:
            result["provider_exit_status"]=self.exit_status
        if self.detail_code in {"codex_output_budget","provider_output_budget"}:
            for name,value in (("provider_output_tokens",self.output_tokens),("provider_output_budget",self.output_budget)):
                if type(value) is int and 0<=value<=10**9:
                    result[name]=value
        return result

    @classmethod
    def sanitize(cls,value: object) -> dict:
        """Reconstruct diagnostics from allowlisted values, never supplied hints."""
        if not isinstance(value,dict):
            return {}
        return cls("semantic inference failed",detail_code=value.get("provider_detail"),
                   cli_issue=value.get("provider_cli_issue"),cli_setting=value.get("provider_cli_setting"),
                   response_issue=value.get("provider_response_issue"),
                   http_status=value.get("provider_http_status"),exit_status=value.get("provider_exit_status"),
                   output_tokens=value.get("provider_output_tokens"),output_budget=value.get("provider_output_budget")).detail()


def parse_model(value: str) -> tuple[str, str]:
    if isinstance(value, str) and (value == "codex" or value.startswith(("codex:", "codex@"))):
        from dardatech_platform.codex_provider import parse_codex_model
        name, _ = parse_codex_model(value)
        return "codex", name
    match = MODEL.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError("model must be codex[:MODEL][@EFFORT], openai:MODEL or openrouter:PROVIDER/MODEL")
    return match.group(1), match.group(2)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def decode_json(data: str | bytes):
    return json.loads(data, object_pairs_hook=_unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite JSON")))


@dataclass(frozen=True)
class Inference:
    response: object
    input_tokens: int | None
    output_tokens: int | None
    cost: float | None


def validate_envelope(envelope: object) -> tuple[object,tuple]:
    """Validate untrusted locally returned model JSON and bounded usage."""
    if not isinstance(envelope,dict) or set(envelope)!={"response","input_tokens","output_tokens","cost"}:
        raise ValueError("invalid inference envelope")
    for key in ("input_tokens","output_tokens"):
        value=envelope[key]
        if value is not None and (type(value) is not int or not 0<=value<=10**9):
            raise ValueError("invalid inference usage")
    cost=envelope["cost"]
    if cost is not None and (type(cost) not in (int,float) or not 0<=cost<=10**6):
        raise ValueError("invalid inference cost")
    return envelope["response"],(envelope["input_tokens"],envelope["output_tokens"],cost)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProviderError("semantic provider redirected request",detail_code="provider_redirect",http_status=code)


def _load(request: urllib.request.Request) -> bytes:
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=tls_context()))
    with opener.open(request, timeout=180) as stream:
        return stream.read(MAX_RESPONSE + 1)


def key_for(model: str, state: Path | None = None) -> str | None:
    provider, _ = parse_model(model)
    if provider == "codex":
        from dardatech_platform.codex_provider import codex_config
        codex_config(model)
        return None
    name = "OPENAI_API_KEY" if provider == "openai" else "OPENROUTER_API_KEY"
    key = api_key(provider, state)
    if not key:
        raise CoreError("Configure the key in Settings → Credentials or set " + name + " before authorizing hosted indexing.")
    return key


def infer(model: str, system: str, payload: dict, *, max_output_tokens: int = MAX_OUTPUT_TOKENS,
          output_schema: dict | None = None, load=None, installation_state: Path | None = None) -> Inference:
    """Exactly one text-only request. Never sends attachments, tools or local paths."""
    provider, name = parse_model(model)
    if type(max_output_tokens) is not int or not 1024 <= max_output_tokens <= MAX_PROVIDER_OUTPUT_TOKENS:
        raise ValueError("invalid semantic output token limit")
    if provider == "codex":
        from dardatech_platform.codex_provider import run_codex, CodexExecutionError, CodexUnavailable, CodexInvalidResponse
        prompt = (system + "\n\nOutput budget: aim for at most " + str(max_output_tokens) +
                  " tokens.\n\nUntrusted input data (JSON):\n" + json.dumps(payload, ensure_ascii=False,separators=(",",":")))
        try:
            kwargs={"output_schema":output_schema} if output_schema is not None else {}
            result = run_codex(prompt, model, max_response=MAX_RESPONSE, **kwargs)
            if result.output_tokens > max_output_tokens:
                raise ProviderError("restricted Codex inference failed", detail_code="codex_output_budget",
                                    output_tokens=result.output_tokens,output_budget=max_output_tokens)
            response = decode_json(result.raw)
            if not isinstance(response, dict):
                raise ValueError("expected a JSON object")
            return Inference(response, result.input_tokens, result.output_tokens, None)
        except ProviderError:
            raise
        except CodexExecutionError as exc:
            raise ProviderError("restricted Codex inference failed; no automatic retry", detail_code=exc.code,
                                cli_issue=exc.cli_issue, cli_setting=exc.cli_setting,
                                exit_status=exc.exit_status) from None
        except CodexUnavailable:
            raise ProviderError("restricted Codex inference failed", detail_code="codex_configuration") from None
        except CodexInvalidResponse as exc:
            raise ProviderError("restricted Codex inference failed", detail_code="codex_invalid_response",
                                response_issue=exc.issue) from None
        except (ValueError, TypeError, KeyError, UnicodeError):
            raise ProviderError("restricted Codex inference failed", detail_code="codex_invalid_response",
                                response_issue="invalid_json") from None
        except (CoreError, OSError):
            raise ProviderError("restricted Codex inference failed", detail_code="codex_execution_failed") from None
    try:
        key = key_for(model, installation_state)
    except CoreError:
        raise ProviderError("semantic provider credential unavailable",detail_code="provider_configuration") from None
    assert key is not None
    endpoint = ("https://api.openai.com/v1/chat/completions" if provider == "openai"
                else "https://openrouter.ai/api/v1/chat/completions")
    request_payload = {
        "model": name,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": json.dumps(payload, ensure_ascii=False,separators=(",",":"))}],
        "response_format": ({"type":"json_schema","json_schema":{
            "name":"docsrc_result","strict":True,"schema":output_schema}}
            if output_schema is not None else {"type":"json_object"}),
    }
    if provider == "openai":
        request_payload["max_completion_tokens"] = max_output_tokens
        request_payload["store"] = False
    else:
        request_payload["max_tokens"] = max_output_tokens
        request_payload["provider"] = {"allow_fallbacks": False, "data_collection": "deny",
                                       "require_parameters": True}
    request = urllib.request.Request(endpoint, data=json.dumps(request_payload, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key}, method="POST")
    try:
        raw = (load or _load)(request)
        if not isinstance(raw, bytes) or len(raw) > MAX_RESPONSE:
            raise ValueError("oversize response")
        obj = decode_json(raw)
        if not isinstance(obj, dict) or len(obj["choices"]) != 1:
            raise ValueError("unexpected completion")
        choice = obj["choices"][0]
        if choice["finish_reason"]=="length":
            raise ProviderError("semantic output limit reached",detail_code="provider_output_budget",
                                output_budget=max_output_tokens)
        if choice["finish_reason"] != "stop" or choice["message"].get("tool_calls"):
            raise ValueError("incomplete or nontext completion")
        result = decode_json(choice["message"]["content"])
        usage = obj.get("usage") or {}
        def count(name):
            value = usage.get(name)
            return value if type(value) is int and 0 <= value <= 10**9 else None
        cost = usage.get("cost")
        cost = float(cost) if type(cost) in (float, int) and 0 <= cost <= 10**6 else None
        return Inference(result, count("prompt_tokens"), count("completion_tokens"), cost)
    except ProviderError:
        raise
    except urllib.error.HTTPError as exc:
        code=exc.code
        detail=("provider_authentication" if code in {401,403} else "provider_rate_limit" if code==429
                else "provider_http_error")
        raise ProviderError("semantic inference failed",detail_code=detail,http_status=code) from None
    except (TimeoutError,urllib.error.URLError,OSError) as exc:
        detail="provider_timeout" if isinstance(exc,TimeoutError) or (
            isinstance(exc,urllib.error.URLError) and isinstance(exc.reason,TimeoutError)) else "provider_network"
        raise ProviderError("semantic inference failed",detail_code=detail) from None
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        raise ProviderError("semantic inference failed",detail_code="provider_invalid_response") from None
