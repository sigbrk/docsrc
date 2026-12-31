"""Typed boundaries for the original screenshot/vision and local OCR algorithms."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import base64
import json
from pathlib import Path, PurePath
import tempfile
import time
import urllib.request

from .api_keys import api_key
from .tls import tls_context
from typing import Any

from docsrc.core.storage_layout import tweet_title
from docsrc.core.commands import CoreError
from docsrc.core.models import AcquisitionRequest, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, fingerprint, sha256, vision_models
from .image_io import image_for_api, ocr_text
from .native_io import conversion_budget
from .render import markdown_text
from .screenshot import mixed_vision_prompt, tweet_vision_prompt, normalize_conversation_structure, normalize_screenshot_post, render_screenshot_body
from .tweet_fetch import live_media_extension
from .tweet_identity import tweet_fingerprint, screenshot_match_keys, tweet_match_score, undated_tweet_text_match
from .vision import MAX_RESPONSE_BYTES, VisionJSONError, VisionRequestError, request_vision_json

IMAGE_MEDIA = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".heic": "image/heic", ".tif": "image/tiff", ".tiff": "image/tiff",
}
SIGNATURE_MEDIA = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "heic": "image/heic"}
MAX_HOSTED_IMAGE = 8 * 1024 * 1024
MAX_POSTS = 16

# Preserve the original focal/quote rules for conversation detail. Only an
# unambiguous timeline of independent cards expands the original one-item rule.
_TIMELINE_RULE = """

MULTI-POST EXTENSION (overrides the one-top-level-item limit only for a timeline):
Include "scene": "conversation" or "timeline" in the tweet result object.
For a conversation/detail view retain the original focal tweet and nested context.
Only when the image clearly shows distinct independent timeline posts, use
scene="timeline" and return each independent post in screen order as a top-level
primary, with its own nested quote/context. Never split a reply chain or quoted
tweet into independent records. When uncertain, use scene="conversation".
Return at most 16 independent posts. Do not infer missing identifiers or dates.
"""


def validate_image(asset: Artifact) -> None:
    suffix = PurePath(asset.name).suffix.lower()
    if suffix not in IMAGE_MEDIA or IMAGE_MEDIA[suffix] != asset.media_type:
        raise ValueError("unsupported image type or extension/media mismatch")
    if asset.data.startswith((b"II*\x00", b"MM\x00*")):
        actual = "image/tiff"
    else:
        actual = SIGNATURE_MEDIA.get(live_media_extension(asset.data))
    if actual != asset.media_type:
        raise ValueError("image signature does not match supplied format")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise CoreError("hosted vision redirect refused")


def _hosted_response(req: urllib.request.Request) -> bytes:
    # Fixed explicitly selected provider; no user-supplied endpoint, redirect,
    # credential forwarding, or implicit environment proxy.
    if req.full_url != "https://openrouter.ai/api/v1/chat/completions":
        raise CoreError("unexpected hosted vision endpoint")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(),
                                         urllib.request.HTTPSHandler(context=tls_context()))
    deadline = time.monotonic() + 60
    with opener.open(req, timeout=15) as response:
        declared = response.headers.get("Content-Length")
        if declared is not None and (not declared.isdecimal() or int(declared) > MAX_RESPONSE_BYTES):
            raise CoreError("hosted vision response exceeds byte budget")
        data = bytearray()
        while len(data) <= MAX_RESPONSE_BYTES:
            if time.monotonic() > deadline:
                raise TimeoutError("hosted vision response deadline exceeded")
            chunk = response.read1(min(65536, MAX_RESPONSE_BYTES + 1 - len(data)))
            if not chunk:
                if declared is not None and len(data) != int(declared):
                    raise CoreError("incomplete hosted vision response")
                return bytes(data)
            data.extend(chunk)
        raise CoreError("hosted vision response exceeds byte budget")


class VisionFallbackError(CoreError):
    """A definitive provider rejection or complete unusable response."""


def extract_vision(original: Artifact, profile: str, model: str, *, installation_state: Path | None = None) -> tuple[dict, bytes]:
    """One explicitly authorized call through the extracted native JSON handler."""
    if len(original.data) > MAX_HOSTED_IMAGE:
        raise CoreError("image exceeds hosted vision input budget")
    prompt = tweet_vision_prompt(None) if profile == "tweet-screenshot" else mixed_vision_prompt()
    if model=="codex" or model.startswith("codex:"):
        from .codex_provider import request_codex, CodexUnavailable, CodexInvalidResponse
        try:
            return request_codex(prompt+_TIMELINE_RULE,model,image=original.data,
                                 suffix=PurePath(original.name).suffix.lower())
        except (CodexUnavailable,CodexInvalidResponse) as exc:
            raise VisionFallbackError("Codex unavailable or returned unusable JSON") from exc
    key = api_key("openrouter", installation_state)
    if not key:
        raise VisionFallbackError("Set the OpenRouter key in Settings → Credentials or OPENROUTER_API_KEY for hosted vision.")
    with tempfile.TemporaryDirectory(prefix="docsrc-vision-") as folder, conversion_budget(60):
        path = Path(folder) / ("image" + PurePath(original.name).suffix.lower())
        path.write_bytes(original.data)
        raw, mime = image_for_api(path)
    if len(raw) > MAX_HOSTED_IMAGE:
        raise CoreError("converted image exceeds hosted vision input budget")
    response_bytes: list[bytes] = []
    def load(req: urllib.request.Request) -> bytes:
        data = _hosted_response(req)
        response_bytes.append(data)
        return data

    try:
        parsed = request_vision_json(
            base_url="https://openrouter.ai/api/v1", key=key,
            payload={"model": model, "temperature": 0, "max_tokens": 4096,
                     "messages": [{"role": "user", "content": [
                         {"type": "text", "text": prompt + _TIMELINE_RULE},
                         {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"}},
                     ]}]},
            attempts=1, retry_content=False, retry_quota=False, load_response=load,
        )
    except (VisionJSONError, VisionRequestError, ValueError, TypeError, AttributeError, IndexError, KeyError, RecursionError) as exc:
        # Provider messages and malformed extraction text may contain private data.
        # Only an explicit provider rejection or a complete response permits the
        # next authorized model. A lost response/timeout is not a rejection.
        if (response_bytes or isinstance(exc, VisionRequestError) and exc.status in {402, 429}):
            raise VisionFallbackError("hosted vision returned no usable result") from exc
        raise CoreError("hosted vision did not return a usable result") from exc
    if len(response_bytes) != 1:
        raise CoreError("missing exact hosted vision response")
    return parsed, response_bytes[0]


def _text(value: Any, *, limit: int = 65536) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.encode()) > limit or "\x00" in value:
        raise ValueError("invalid screenshot text field")
    return value.strip()


def _media(value: Any) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 32 or any(not isinstance(x, dict) for x in value):
        raise ValueError("invalid screenshot media")
    return [{key: _text(x.get(key)) for key in ("type", "description", "visible_text")} for x in value]


def _post(value: Any, *, depth: int = 0) -> dict:
    """Validate model fields before passing them to the original normalizer."""
    if not isinstance(value, dict) or depth > 2:
        raise ValueError("invalid screenshot post")
    t = {key: _text(value.get(key), limit=4096 if key != "text" else 65536)
         for key in ("author", "handle", "timestamp", "timestamp_raw", "text", "relation", "context_note")}
    if value.get("is_partial") is not None and not isinstance(value["is_partial"], bool):
        raise ValueError("invalid partial flag")
    t["is_partial"] = bool(value.get("is_partial"))
    t["media"] = _media(value.get("media"))
    quote = value.get("quoted_tweet")
    t["quoted_tweet"] = _post(quote, depth=depth+1) if quote else None
    context = value.get("conversation_context") or []
    if not isinstance(context, list) or len(context) > 32:
        raise ValueError("invalid conversation context")
    t["conversation_context"] = [_post(x, depth=depth+1) for x in context]
    normalize_screenshot_post(t)
    return t


def _normalized_posts(result: dict) -> list[dict]:
    values = result.get("tweets")
    if not isinstance(values, list) or not values or len(values) > MAX_POSTS:
        raise CoreError("no usable screenshot posts or too many posts")
    tweets = [_post(value) for value in values]
    if result.get("scene") == "timeline" and all(t["relation"] == "primary" for t in tweets):
        # In an explicit timeline each primary is already selected; do not
        # promote a nested reply with an absolute date over its independent card.
        normalized = tweets
    else:
        normalized = normalize_conversation_structure({"tweets": tweets})["tweets"]
    return [normalize_screenshot_post(t) for t in normalized]


def _json_asset(role: str, name: str, value: dict) -> Artifact:
    return Artifact(role, name, "application/json",
                    json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def _source_image(original: Artifact) -> str:
    return f"![[docsrc-asset:{original.digest}]]"


def screenshot_match(t: dict) -> dict:
    handle, minute, date = screenshot_match_keys(t)
    return {"status_id": None, "author_key": handle, "timestamp_minute": minute,
            "timestamp_date": date, "text": t.get("text") or ""}


def screenshot_text(t: dict, *, legacy: bool = False) -> str:
    if legacy:
        from .screenshot import render_screenshot_body_legacy
        lines = render_screenshot_body_legacy(t, escape=markdown_text)
    else:
        lines = render_screenshot_body(t, escape=markdown_text)
    if t.get("timestamp_raw"):
        lines += ["", "Visible date/time: " + markdown_text(t["timestamp_raw"])]
    if t.get("is_partial"):
        lines += ["", "> Visible text is partial or cropped."]
    return "\n".join(lines).rstrip() + "\n"


SCREENSHOT_MARKER = "\n\n<!-- docsrc:screenshot-evidence -->\n"


def with_screenshot_links(body: str, assets: tuple[Artifact, ...]) -> str:
    body = body.split(SCREENSHOT_MARKER, 1)[0].rstrip()
    images = {a.digest: a for a in assets if a.role == "original" and a.media_type.startswith("image/")}
    if not images:
        return body + "\n"
    return body + SCREENSHOT_MARKER + "\n## Screenshot evidence\n\n" + "\n\n".join(
        _source_image(images[digest]) for digest in sorted(images)
    ) + "\n"


def _tweet_packets(original: Artifact, parsed: dict, raw: Artifact, model: str) -> tuple[DocumentPacket, ...]:
    posts = _normalized_posts(parsed)
    candidates = [screenshot_match(t) for t in posts]
    packets = []
    for ordinal, t in enumerate(posts, 1):
        if not any((t["text"], t["media"], t["quoted_tweet"], t["conversation_context"])):
            raise CoreError("screenshot contains an empty post")
        # The original fingerprint identifies the focal observation; lacking a
        # verified provider ID, scope it to the exact image and post ordinal.
        # Cross-image reconciliation uses the original conservative matcher.
        identity = DocumentIdentity("tweet_screenshot", fingerprint({
            "image": original.digest, "ordinal": ordinal, "focal": tweet_fingerprint(t),
        }))
        author = t.get("author") or ("@" + t["author_key"] if t.get("author_key") else "Unknown author")
        label = (author + f" (@{t['author_key']})" if t.get("author") and t.get("author_key") else author)
        label = label.encode()[:512].decode("utf-8", "ignore")
        # Two independent cards that could match each other must not be
        # silently collapsed onto one existing source.
        t["ambiguous_identity"] = any(
            (tweet_match_score(candidates[ordinal - 1], other) > 0
             or undated_tweet_text_match(candidates[ordinal - 1], other))
            for i, other in enumerate(candidates, 1) if i != ordinal
        )
        observation = {"image_sha256": original.digest, "image_name": original.name,
                       "response_sha256": raw.digest, "model": model, "ordinal": ordinal, "post": t}
        evidence = _json_asset("screenshot_extraction", "post-" + fingerprint(observation) + ".json", observation)
        projection = _json_asset("screenshot_projection", "primary.json", t)
        assets = (original, raw, evidence, projection)
        packets.append(DocumentPacket(
            identity, DocumentMetadata(tweet_title(t.get("text") or "", label), authors=(label,), published_at=t.get("timestamp")),
            with_screenshot_links(screenshot_text(t), assets).encode(),
            assets, "partial", Provenance("native-tweet-screenshot", datetime.now(timezone.utc), model),
        ))
    if not packets:
        raise CoreError("no canonical post extracted")
    return tuple(packets)


def screenshot(request: AcquisitionRequest, profile: str, *, installation_state: Path | None = None) -> tuple[DocumentPacket, ...]:
    assert request.file is not None
    original = request.file
    validate_image(original)
    if not request.vision_model:
        raise CoreError("semantic screenshot processing requires explicit --vision-model provider/model")
    models = vision_models(request.vision_model)
    attempts = []
    for model in models:
        try:
            parsed, response = extract_vision(original, profile, model, installation_state=installation_state)
        except VisionFallbackError as exc:
            attempts.append({"model": model, "outcome": "provider_or_response_failure"})
            if model == models[-1]:
                raise CoreError("authorized vision models exhausted") from exc
            continue
        raw = Artifact("vision_response", "vision-" + sha256(response) + ".json", "application/json", response)
        try:
            packets = _screenshot_packets(original, profile, parsed, raw, model)
        except (CoreError, ValueError) as exc:
            attempts.append({"model": model, "outcome": "invalid_extraction", "response_sha256": raw.digest})
            if model == models[-1]:
                raise
            continue
        if len(models) == 1:
            return packets
        attempts.append({"model": model, "outcome": "accepted", "response_sha256": raw.digest})
        audit = _json_asset("vision_attempts", "vision-chain.json",
                            {"authorized_models": list(models), "attempts": attempts})
        return tuple(replace(packet, assets=(*packet.assets, audit)) for packet in packets)
    raise CoreError("authorized vision models exhausted")


def _screenshot_packets(original: Artifact, profile: str, parsed: dict,
                        raw: Artifact, model: str) -> tuple[DocumentPacket, ...]:
    if profile == "tweet-screenshot":
        return _tweet_packets(original, parsed, raw, model)
    kind = parsed.get("kind")
    if kind == "tweet":
        result = parsed.get("tweet_result")
        if not isinstance(result, dict):
            raise ValueError("tweet clipping has no extraction")
        return _tweet_packets(original, result, raw, model)
    if kind not in {"book_excerpt", "quote", "text", "non_text"}:
        raise ValueError("invalid clipping classification")
    c = parsed.get("clipping") or {}
    if not isinstance(c, dict):
        raise ValueError("invalid clipping fields")
    fields = {k: _text(c.get(k), limit=65536 if k == "text" else 4096)
              for k in ("text", "author", "work", "page", "heading", "context")}
    if c.get("is_partial") is not None and not isinstance(c["is_partial"], bool):
        raise ValueError("invalid clipping partial flag")
    if kind != "non_text" and not fields["text"]:
        raise CoreError("text clipping has no readable transcription")
    fields.update(kind=kind, is_partial=bool(c.get("is_partial")),
                  classification_evidence=_text(parsed.get("classification_evidence"), limit=4096))
    body = markdown_text(fields["text"]) or "_No useful text extracted._"
    for field in ("work", "page", "context"):
        if fields[field]:
            body += "\n\n" + field.capitalize() + ": " + markdown_text(fields[field])
    if fields["is_partial"]:
        body += "\n\n> The visible text is partial or cropped."
    title = fields["heading"] or fields["work"] or PurePath(original.name).stem
    author = fields["author"].encode()[:512].decode("utf-8", "ignore")
    return (DocumentPacket(
        DocumentIdentity("file", original.digest),
        DocumentMetadata(title.encode()[:4096].decode("utf-8", "ignore"), authors=(author,) if author else ()),
        (body + "\n\n" + _source_image(original) + "\n").encode(),
        (original, raw, _json_asset("clipping_extraction", "clipping.json", fields)),
        "image" if kind == "non_text" else "excerpt",
        Provenance("native-clipping", datetime.now(timezone.utc), model),
    ),)


def image(original: Artifact) -> DocumentPacket:
    validate_image(original)
    with tempfile.TemporaryDirectory(prefix="docsrc-ocr-") as folder, conversion_budget(60):
        path = Path(folder) / ("image" + PurePath(original.name).suffix.lower())
        path.write_bytes(original.data)
        text = ocr_text(path)
    body = text if text else "_No text recognized by local OCR._"
    return DocumentPacket(DocumentIdentity("file", original.digest),
                          DocumentMetadata(PurePath(original.name).stem),
                          (body + "\n\n" + _source_image(original) + "\n").encode(),
                          (original,), "partial" if text else "image",
                          Provenance("native-local-ocr", datetime.now(timezone.utc)))
