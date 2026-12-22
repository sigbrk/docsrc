"""Adapt restricted inference to acquisition's vision response contract."""
from dardatech_platform import codex_provider
from dardatech_platform.codex_provider import CodexInvalidResponse, CodexUnavailable
from .vision import decode_model_json, MAX_RESPONSE_BYTES


def request_codex(prompt: str, model: str, *, image: bytes | None = None,
                  suffix: str = ".png") -> tuple[dict, bytes]:
    result = codex_provider.run_codex(prompt, model, max_response=MAX_RESPONSE_BYTES, image=image, suffix=suffix)
    try:
        parsed, _ = decode_model_json(result.raw.decode("utf-8"))
    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise CodexInvalidResponse("Codex returned an unusable final JSON response") from None
    return parsed, result.raw
