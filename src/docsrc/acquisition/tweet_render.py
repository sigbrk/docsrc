"""Attribution-aware Markdown for captured Twitter conversations.

Use exact handle evidence, never display-name similarity. Unknown authors are
context, not silently attributed to the selected author. Embedded quotes always
remain quotes, even when they happen to quote the selected author.
"""
from __future__ import annotations

from typing import Callable

from .tweet_identity import (canonical_tweet_identity, normalize_twitter_author_key,
                             live_node_id, live_status_id, twitter_key_from_url)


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


def attributed_thread(thread: list[dict], focal_id: str, focal_handle: str, posts: list[str] | tuple[str, ...],
                      *, escape: Callable[[str], str]) -> list[str]:
    if len(posts)!=len(thread):
        raise ValueError("rendered thread does not match captured posts")
    result=[]
    for node,body in zip(thread,posts,strict=True):
        author=node.get("author") or {}
        key=normalize_twitter_author_key(author.get("screen_name"))
        if not key and live_node_id(node) and node.get("url"):
            try:
                if live_status_id(node["url"])==live_node_id(node):
                    key=twitter_key_from_url(node["url"])
            except (TypeError,ValueError):
                pass
        is_focal=live_node_id(node)==focal_id
        if is_focal and not key:
            key=normalize_twitter_author_key(focal_handle)
        result.append(attributed_post(body,handle=key,name=author.get("name"),
            focal_handle=focal_handle,focal=is_focal,label=len(thread)>1,escape=escape))
    return result


def screenshot_author(post: dict) -> tuple[str | None, str | None]:
    # Bare OCR strings are not handles. The normalized projection can carry
    # a verified author_key or explicit @handle from the visible screenshot.
    name, key = canonical_tweet_identity(post.get("author"), post.get("handle"),
                                         author_key=post.get("author_key"))
    return key, name
