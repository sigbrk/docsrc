"""Attribution-aware Markdown for captured Twitter conversations.

Use exact handle evidence, never display-name similarity. Unknown authors are
context, not silently attributed to the selected author. Embedded quotes always
remain quotes, even when they happen to quote the selected author.
"""
from __future__ import annotations

from typing import Callable

from .tweet_identity import canonical_tweet_identity, normalize_twitter_author_key


def attributed_post(body: str, *, handle: str | None, name: str | None,
                    focal_handle: str | None, focal: bool = False,
                    label: bool = True, escape: Callable[[str], str] = lambda text: text) -> str:
    key = normalize_twitter_author_key(handle)
    selected = normalize_twitter_author_key(focal_handle)
    own = focal or bool(key and selected and key == selected)
    who = "@" + key if key else ((name or "").strip() or "Unknown author")
    # Header text is single-line regardless of the provider's display name.
    who = escape(" ".join(who.split()))
    if not key:
        who += " (handle unknown)"
    if own and not label:
        return body
    suffix = " — selected post" if focal else ("" if own else " — conversation context")
    heading = "**" + who + suffix + "**"
    text = heading + ("\n\n" + body if body else "")
    if own:
        return text
    return "\n".join("> " + line if line else ">" for line in text.splitlines())


def screenshot_author(post: dict) -> tuple[str | None, str | None]:
    # Bare OCR strings are not handles. The normalized projection can carry
    # a verified author_key or explicit @handle from the visible screenshot.
    name, key = canonical_tweet_identity(post.get("author"), post.get("handle"),
                                         author_key=post.get("author_key"))
    return key, name
