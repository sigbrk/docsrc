"""Original screenshot prompts, focal selection, identity normalization and rendering."""
from __future__ import annotations

import json
from typing import Callable

from .native_io import log
from .vision import VisionJSONError
from .tweet_identity import canonical_tweet_identity, norm_handle, norm_text, validated_screenshot_timestamp


def compact_context_tweet(t: dict) -> dict:
    return {
        "author": t.get("author"),
        "handle": t.get("handle"),
        "timestamp": validated_screenshot_timestamp(
            t.get("timestamp"),
            t.get("timestamp_raw"),
        ),
        "timestamp_raw": t.get("timestamp_raw"),
        "text": (t.get("text") or "").strip(),
        "is_partial": bool(t.get("is_partial")),
        "media": t.get("media") or [],
        "quoted_tweet": t.get("quoted_tweet") or None,
    }


def _tweet_has_absolute_visible_date(t: dict) -> bool:
    return bool(
        validated_screenshot_timestamp(
            t.get("timestamp"),
            t.get("timestamp_raw"),
        )
    )


def normalize_conversation_structure(parsed: dict) -> dict:
    """
    Guarantee one canonical tweet per screenshot.

    The canonical tweet is the visually selected/in-focus tweet. Parent/root
    posts, replies above it, and other visible standalone posts are stored only
    as conversation context. Embedded quote tweets remain nested.
    """
    tweets = [t for t in (parsed.get("tweets") or []) if isinstance(t, dict)]
    if not tweets:
        parsed["tweets"] = []
        return parsed

    # Defensive quote folding for models that still emit an embedded QT as a
    # standalone top-level item.
    no_quotes = []
    for t in tweets:
        relation = (t.get("relation") or "").lower()
        if relation == "quoted":
            if no_quotes and not no_quotes[-1].get("quoted_tweet"):
                no_quotes[-1]["quoted_tweet"] = compact_context_tweet(t)
            elif no_quotes:
                no_quotes[-1].setdefault("conversation_context", []).append(
                    compact_context_tweet(t)
                )
            continue
        no_quotes.append(t)
    tweets = no_quotes

    if not tweets:
        parsed["tweets"] = []
        return parsed

    # Gather nested standalone context as candidate posts too. This lets us
    # recover when the model mistakenly makes parent A canonical and places the
    # selected bottom reply B in conversation_context.
    candidates = []
    for top_i, t in enumerate(tweets):
        candidates.append({
            "tweet": t,
            "top_index": top_i,
            "nested": False,
            "context_index": None,
        })
        for ctx_i, c in enumerate(t.get("conversation_context") or []):
            if not isinstance(c, dict):
                continue
            candidates.append({
                "tweet": c,
                "top_index": top_i,
                "nested": True,
                "context_index": ctx_i,
            })

    # Strongest objective signal: the selected/detail tweet has the expanded
    # absolute timestamp/footer. If a nested context item has that signal, it
    # must be promoted over a parent/root tweet that lacks it.
    absolute_candidates = [
        c for c in candidates
        if _tweet_has_absolute_visible_date(c["tweet"])
    ]

    chosen = None
    if absolute_candidates:
        # Prefer the visually/later candidate. Top-level screen order is
        # preserved by the model; within one top-level record, a nested item
        # with the expanded timestamp is treated as the selected reply.
        chosen = absolute_candidates[-1]

    if chosen is None:
        # Without absolute timestamp evidence, preserve an explicitly selected
        # top-level primary if unique. Otherwise use the last visible top-level
        # tweet, matching the screenshot convention where the selected reply is
        # at the bottom.
        primaries = [
            (i, t) for i, t in enumerate(tweets)
            if (t.get("relation") or "").lower() == "primary"
        ]
        if len(primaries) == 1:
            focal_i, focal = primaries[0]
        else:
            focal_i = len(tweets) - 1
            focal = tweets[focal_i]
        chosen = {
            "tweet": focal,
            "top_index": focal_i,
            "nested": False,
            "context_index": None,
        }

    focal = dict(chosen["tweet"])

    # Validate focal absolute date before DB insertion.
    focal["timestamp"] = validated_screenshot_timestamp(
        focal.get("timestamp"),
        focal.get("timestamp_raw"),
    )

    # Build context from every other visible standalone post. Quote tweets are
    # not candidates and therefore remain nested under their owner.
    context_candidates = []
    for c in candidates:
        if c is chosen:
            continue
        t = c["tweet"]

        # If chosen was a nested context object, skip that same object by
        # identity/content rather than relying only on wrapper identity.
        if (
            chosen["nested"]
            and c["nested"]
            and c["top_index"] == chosen["top_index"]
            and c["context_index"] == chosen["context_index"]
        ):
            continue

        # Avoid re-adding nested context from the chosen top-level record after
        # promoting one of those nested items.
        context_candidates.append(compact_context_tweet(t))

    # If the selected focal was itself top-level, its already-nested context is
    # present in candidates above. Remove nested data from the canonical object
    # before installing the normalized list.
    focal.pop("conversation_context", None)

    def ctx_key(c: dict):
        return (
            norm_handle(c.get("handle")),
            norm_text(c.get("text")),
            c.get("timestamp_raw") or "",
        )

    focal_key = ctx_key(compact_context_tweet(focal))
    seen = {focal_key}
    combined_context = []
    for c in context_candidates:
        key = ctx_key(c)
        if key in seen:
            continue
        seen.add(key)
        combined_context.append(c)

    focal["conversation_context"] = combined_context
    focal["relation"] = "primary"

    # Final persistence invariant.
    parsed["tweets"] = [focal]
    return parsed


def normalize_screenshot_post(t: dict, warn: Callable[[str], None] = log) -> dict:
    display_author, author_key = canonical_tweet_identity(
        t.get("author"),
        t.get("handle"),
    )
    t["author"] = display_author
    t["author_key"] = author_key
    # `handle` remains an internal/model compatibility mirror only.
    t["handle"] = f"@{author_key}" if author_key else None

    original_timestamp = t.get("timestamp")
    t["timestamp"] = validated_screenshot_timestamp(
        original_timestamp,
        t.get("timestamp_raw"),
    )
    if original_timestamp and not t["timestamp"]:
        warn(
            "date warning: discarded model-derived absolute timestamp "
            f"{original_timestamp!r} because the visible timestamp text "
            f"{t.get('timestamp_raw')!r} does not contain matching year evidence"
        )
    return t


def mixed_vision_prompt() -> str:
    prompt = """Classify and extract this reference screenshot/photo.

    Return ONLY JSON with this shape:
    {
      "kind": "tweet|book_excerpt|quote|text|non_text",
      "classification_evidence": "short explanation based only on visible evidence",
      "tweet_result": null,
      "clipping": null
    }

    CLASSIFICATION:
    - `tweet`: only when there is clear visible Twitter/X evidence: tweet UI/layout,
      @handles in tweet cards, reply/thread structure, an expanded tweet timestamp,
      X/Twitter controls, or equivalent unmistakable platform evidence.
    - Do NOT classify as tweet merely because the text contains an @handle.
    - `book_excerpt`: photographed/scanned book page or clearly book-like excerpt.
    - `quote`: standalone quotation/quote graphic or short attributed quotation.
    - `text`: other primarily textual screenshot/photo.
    - `non_text`: image is not primarily useful for its text.

    When kind=`tweet`, tweet_result MUST be:
    {
      "tweets": [
    {
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": "YYYY-MM-DD or YYYY-MM-DDTHH:MM only when an absolute date/year is explicitly visible; otherwise null",
      "timestamp_raw": "exact visible date/time text or null",
      "text": "focal tweet text preserving paragraph breaks",
      "relation": "primary",
      "context_note": "brief structural context or null",
      "is_partial": false,
      "media": [],
      "quoted_tweet": null,
      "conversation_context": []
    }
      ]
    }

    TWEET AUTHOR IDENTITY RULE:
- `author` is the visible display name. Copy it literally from the focal tweet.
- Preserve spelling, capitalization, punctuation, emoji, diacritics, unusual
  spacing, and apparent typos in the display name.
- Never normalize, spell-correct, expand, abbreviate, translate, or replace the
  visible display name with a known/canonical real-world name.
- `handle` is an identifier, not a name.
- Set it only when a literal @handle is visibly readable in the screenshot.
- Copy the handle character-for-character, including any apparent typo.
- Never spell-correct, normalize, complete, or infer a handle from the display
  name, context, prior knowledge, or a similar known account.
- If the literal @handle is not readable, return null.

Tweet rules:
    - Return AT MOST ONE item in the top-level `tweets` array.
    - That item is the focal archived tweet.
    - In a conversation-detail screenshot, the tweet with the expanded absolute
      timestamp/footer is the focal archived tweet.
    - If that focal tweet is at the bottom, earlier visible posts above it belong
      in its `conversation_context`, in screen order; do not emit them separately.
    - Relative labels such as `15h` belong only in timestamp_raw; never convert them
      into calendar dates.
    - Embedded quote tweets stay nested under quoted_tweet, never top-level.
    - Any other visible tweet cards are context, never separate canonical records.
    - Never infer dates from screenshot/file metadata.
    - Preserve visible context; it is important.

    For conversation_context items use:
    {
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": null,
      "timestamp_raw": "visible relative/absolute time or null",
      "text": "visible text",
      "is_partial": false,
      "media": [],
      "quoted_tweet": null
    }

    For quoted_tweet use:
    {
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": "absolute ISO date only if explicitly visible, otherwise null",
      "timestamp_raw": "visible date/time text or null",
      "text": "quoted tweet text",
      "is_partial": false,
      "media": []
    }

    Each media item:
    {
      "type": "image|chart|meme|video_thumbnail|other",
      "description": "concise semantic description",
      "visible_text": "important text inside media or null"
    }

    When kind is NOT tweet, clipping MUST be:
    {
      "text": "faithful transcription of the useful visible text",
      "author": "visible/explicit author or speaker, otherwise null",
      "work": "visible/explicit book, article, document, or source title, otherwise null",
      "page": "visible page number, otherwise null",
      "heading": "visible heading/title if useful, otherwise null",
      "context": "brief note about what the image is (e.g. photographed book page), otherwise null",
      "is_partial": false
    }

    Extraction rules:
    - Never invent author, work, page number, title, date, or provenance.
    - If a non-tweet author/speaker is written as an @handle, copy that handle
      exactly as visible. Never spell-correct or normalize an @handle.
    - Preserve paragraph breaks.
    - Correct obvious OCR glyph confusion only when visually unambiguous.
    - If text is cropped/truncated, set is_partial=true.
    - For `non_text`, clipping may still contain any small amount of useful visible
      text, but do not fabricate a transcription.
    """

    # JSON validity is mandatory. Retrying malformed output is cheaper and
    # safer than aborting a whole batch.
    prompt += (
        "\n\nJSON FORMAT REQUIREMENT: Return one complete valid JSON object "
        "only. Escape quotes, backslashes and newlines inside string values. "
        "Do not use Markdown fences."
    )
    return prompt


def _normalize_mixed_vision_result(parsed: dict) -> dict:
    kind = parsed.get("kind")
    if kind not in {"tweet", "book_excerpt", "quote", "text", "non_text"}:
        raise VisionJSONError(
            f"vision model returned invalid classification: {kind!r}",
            raw_content=json.dumps(parsed, ensure_ascii=False),
        )

    if kind == "tweet":
        tr = parsed.get("tweet_result") or {"tweets": []}
        if not isinstance(tr.get("tweets"), list):
            raise VisionJSONError(
                "tweet classification has no tweet_result.tweets[]",
                raw_content=json.dumps(parsed, ensure_ascii=False),
            )
        parsed["tweet_result"] = normalize_conversation_structure(tr)
    return parsed


def tweet_vision_prompt(author_hint: str | None) -> str:
    hint = ""
    if author_hint:
        hint = (
            f"\nThe source directory is named {author_hint!r}. "
            "Treat this only as a weak hint about the account being archived."
        )

    prompt = f"""Extract the archived Twitter/X tweet and its visible conversation context from this screenshot.{hint}

    Return ONLY JSON:
    {{
      "tweets": [
    {{
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": "YYYY-MM-DD or YYYY-MM-DDTHH:MM only when an absolute date/year is explicitly visible; otherwise null",
      "timestamp_raw": "exact visible date/time text or null",
      "text": "focal tweet text preserving paragraph breaks",
      "relation": "primary",
      "context_note": "brief structural context or null",
      "is_partial": false,
      "media": [],
      "quoted_tweet": null,
      "conversation_context": [
        {{
          "author": "display name or null",
          "handle": "@handle or null",

          "timestamp": "absolute ISO date/time only if explicitly visible; otherwise null",
          "timestamp_raw": "exact visible time label such as 15h, or null",
          "text": "earlier visible post text",
          "is_partial": false,
          "media": [],
          "quoted_tweet": null
        }}
      ]
    }}
      ]
    }}

    For any embedded quote tweet, quoted_tweet contains:
    {{
      "author": "display name or null",
      "handle": "@handle or null",

      "timestamp": "absolute ISO date/time only if explicitly visible; otherwise null",
      "timestamp_raw": "exact visible date/time text or null",
      "text": "quoted tweet text",
      "is_partial": false,
      "media": []
    }}

    Each media item:
    {{
      "type": "image|chart|meme|video_thumbnail|other",
      "description": "concise semantic description",
      "visible_text": "important text inside media or null"
    }}

    TWEET AUTHOR IDENTITY RULE:
- `author` is the visible display name. Copy it literally from the focal tweet.
- Preserve spelling, capitalization, punctuation, emoji, diacritics, unusual
  spacing, and apparent typos in the display name.
- Never normalize, spell-correct, expand, abbreviate, translate, or replace the
  visible display name with a known/canonical real-world name.
- `handle` is an identifier, not a name.
- Set it only when a literal @handle is visibly readable in the screenshot.
- Copy the handle character-for-character, including any apparent typo.
- Never spell-correct, normalize, complete, or infer a handle from the display
  name, context, prior knowledge, or a similar known account.
- If the literal @handle is not readable, return null.

FOCAL-TWEET RULE:
    - Return AT MOST ONE item in the top-level `tweets` array.
    - That one item is the visually selected/in-focus tweet being archived.
    - In a Twitter/X conversation-detail screenshot, the tweet with the expanded absolute timestamp/footer (for example `10:52 PM · Aug 15, 2026 · 278 Views`) is the focal tweet.
    - In an A -> B reply chain where B is the bottom selected/detail tweet, B is ALWAYS the focal tweet. The canonical `author` and `handle` MUST be B's, not A's.
    - The fact that A appears above B, starts the thread, or provides the parent text does NOT make A canonical.
    - When the selected/expanded tweet is at the bottom of the screenshot, ALL earlier visible posts above it are conversation/thread/reply context for that focal tweet.
    - Put those earlier posts, in screen order, in `conversation_context`.
    - Do NOT emit contextual/thread/reply posts as separate top-level items in `tweets`.
    - An embedded quoted tweet belongs only in the focal tweet's `quoted_tweet` field.
    - Do NOT emit an embedded quoted tweet as a separate top-level item in `tweets`.
    - This applies even when context alternates between multiple authors.
    - Context is important and must not be discarded.

    DATE RULES:
    - Use the absolute timestamp visible on the focal tweet.
    - Never infer dates from screenshot metadata, file creation time, saved_at, or relative labels.
    - Relative labels such as `15h`, `2d`, or `Yesterday` go only in `timestamp_raw`; `timestamp` must be null.
    - Do not convert relative context timestamps into calendar dates.

    OTHER RULES:
    - An embedded quoted tweet is never a separate top-level tweet; keep it under `quoted_tweet`.
    - Preserve visible text faithfully.
    - Ignore engagement counts and UI chrome.
    - Describe meaningful attached media.
    - If no clear focal tweet exists, return visible posts conservatively rather than inventing structure.
    - Return {{"tweets":[]}} if there is no tweet.
    """

    prompt += (
        "\n\nJSON FORMAT REQUIREMENT: Return one complete valid JSON object "
        "only. Escape quotes, backslashes and newlines inside string values. "
        "Do not use Markdown fences."
    )
    return prompt


def quote_lines(text: str, prefix: str = "> ") -> list[str]:
    out = []
    for line in (text or "").splitlines():
        out.append(prefix + line if line else prefix.rstrip())
    return out or [prefix.rstrip()]


def render_screenshot_body_legacy(t: dict, *, escape: Callable[[str], str] = lambda text: text) -> list[str]:
    """Exact earlier generated layout, used only to verify a safe refresh."""
    lines = quote_lines(escape(t["text"]))

    quoted = t.get("quoted_tweet")

    if quoted:
        qhandle = norm_handle(quoted.get("handle"))
        label = qhandle or quoted.get("author") or "quoted tweet"
        lines += [">", f"> > [!quote] Quoting {escape(label)}"]
        lines += quote_lines(escape(quoted.get("text") or ""), "> > ")

        for m in quoted.get("media") or []:
            if not isinstance(m, dict):
                continue
            desc = (m.get("description") or "").strip()
            vis = (m.get("visible_text") or "").strip()
            if desc or vis:
                val = desc + (f" — {vis}" if vis else "")
                lines += ["> >", f"> > **Media:** {escape(val)}"]

    media = t.get("media") or []

    if media:
        lines += ["", "> [!info]- Attached media"]
        for m in media:
            if not isinstance(m, dict):
                continue
            desc = (m.get("description") or "").strip()
            vis = (m.get("visible_text") or "").strip()
            val = desc + (f" — visible text: {vis}" if vis else "")
            lines.append(f"> - {escape(val or m.get('type') or 'media')}")

    conversation = t.get("conversation_context") or []

    if conversation:
        lines += ["", "> [!abstract]- Conversation context"]
        for i, c in enumerate(conversation):
            if not isinstance(c, dict):
                continue
            chandle = escape(norm_handle(c.get("handle")))
            cauthor = escape(c.get("author") or "")
            when = escape(c.get("timestamp_raw") or c.get("timestamp") or "")

            if cauthor and chandle:
                who = f"**{cauthor} ({chandle})**"
            elif chandle:
                who = f"**{chandle}**"
            elif cauthor:
                who = f"**{cauthor}**"
            else:
                who = "**Unknown author**"

            if when:
                who += f" — {when}"

            if i:
                lines.append(">")
            lines.append(f"> {who}")
            for text_line in escape(c.get("text") or "").splitlines():
                lines.append(f"> {text_line}" if text_line else ">")

            cq = c.get("quoted_tweet") or None
            if cq:
                qh = norm_handle(cq.get("handle"))
                qlabel = qh or cq.get("author") or "quoted tweet"
                lines += [">", f"> > [!quote] Quoting {escape(qlabel)}"]
                lines += quote_lines(escape(cq.get("text") or ""), "> > ")
    return lines


def _render_post(t: dict, escape: Callable[[str], str]) -> str:
    lines = escape(t.get("text") or "").splitlines()
    quoted = t.get("quoted_tweet")
    if isinstance(quoted, dict):
        label = norm_handle(quoted.get("handle")) or quoted.get("author") or "Unknown author"
        lines += ["", f"> [!quote] Quoting {escape(' '.join(label.split()))}"]
        lines += quote_lines(escape(quoted.get("text") or ""))
        for m in quoted.get("media") or []:
            if not isinstance(m, dict):
                continue
            desc = (m.get("description") or "").strip()
            vis = (m.get("visible_text") or "").strip()
            if desc or vis:
                lines += [">", *quote_lines("**Media:** " + escape(desc + (f" — {vis}" if vis else "")))]
    media = t.get("media") or []
    if media:
        # Do not collapse captured content. Multi-line media descriptions
        # stay inside their callout rather than leaking into the main post.
        lines += ["", "> [!info] Attached media"]
        for m in media:
            if not isinstance(m, dict):
                continue
            desc = (m.get("description") or "").strip()
            vis = (m.get("visible_text") or "").strip()
            val = desc + (f" — visible text: {vis}" if vis else "")
            lines += quote_lines("- " + escape(val or m.get("type") or "media"))
    return "\n".join(lines).strip()


def render_screenshot_body(t: dict, *, escape: Callable[[str], str] = lambda text: text) -> list[str]:
    """Render the selected author's text normally, other participants as quotes."""
    from .tweet_render import attributed_post, screenshot_author
    focal_key, focal_name = screenshot_author(t)
    context = [c for c in (t.get("conversation_context") or []) if isinstance(c, dict)]
    blocks = []
    # The screenshot contract retains preceding visible posts in their
    # captured order; do not infer a different order from uncertain dates.
    for c in context:
        key, name = screenshot_author(c)
        body = _render_post(c, escape)
        when = c.get("timestamp_raw") or c.get("timestamp")
        if when:
            body = "*" + escape(" ".join(when.split())) + "*" + ("\n\n" + body if body else "")
        blocks.append(attributed_post(body, handle=key, name=name, focal_handle=focal_key, escape=escape))
    blocks.append(attributed_post(_render_post(t, escape), handle=focal_key, name=focal_name,
                                 focal_handle=focal_key, focal=True, label=bool(context), escape=escape))
    return "\n\n".join(blocks).splitlines()


def context_score(items):
    return (
        len(items),
        sum(
            len(norm_text(x.get("text")))
            for x in items
            if isinstance(x, dict)
        ),
    )


def merge_screenshot_observations(old: dict, new: dict) -> dict:
    """The original longer-text/richer-context rule, detached from SQL."""
    use_new_text = len(norm_text(new.get("text"))) > len(norm_text(old.get("text")))
    merged = dict(old)
    for key in ("author", "author_key", "handle", "timestamp", "timestamp_raw",
                "relation", "context_note", "media", "quoted_tweet"):
        if new.get(key):
            merged[key] = new[key]
    if use_new_text:
        merged["text"] = new["text"]
        merged["is_partial"] = bool(new.get("is_partial"))
    old_context = old.get("conversation_context") or []
    new_context = new.get("conversation_context") or []
    merged["conversation_context"] = (
        new_context if context_score(new_context) > context_score(old_context) else old_context
    )
    return merged
