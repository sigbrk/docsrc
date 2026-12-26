"""Bounded Markdown-to-DOM data for read-only source previews.

Parse CommonMark locally. Send text and a narrow allowlist of element nodes,
not HTML to inject into the dashboard. No external image fetches, arbitrary
attributes, executable HTML, or local-file navigation.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

from docsrc.export.corpus import CALLOUT, FENCE, dequote, is_tweet_media

_TAGS = frozenset({"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote",
                   "ul", "ol", "li", "em", "strong", "s", "a", "table",
                   "thead", "tbody", "tr", "th", "td"})
_MAX_NODES = 16000


def _web_link(value: str | None) -> str | None:
    if not value or len(value) > 4096 or any(ord(c) < 32 for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme.lower() in {"http", "https"} and url.hostname and url.username is None and url.password is None:
            return value
    except ValueError:
        pass
    return None


class _TooComplex(ValueError):
    pass


def _archived_media(line: str) -> bool:
    return is_tweet_media(line) or bool(re.fullmatch(r"!\[\[docsrc-asset:[a-f0-9]{64}(?:\|[^\]\n]*)?\]\]", line))


def _tweet_preview_text(text: str) -> str:
    """Hide generated attachment references only in the rendered preview.

    Preserve the actual post, attribution, quoted text, media descriptions,
    ordinary links and fenced examples. Never rewrite accepted Markdown or
    use this display filter as a semantic indexing input.
    """
    out = []
    fence: tuple[str, int, int] | None = None
    for raw in text.splitlines(keepends=True):
        depth, line = dequote(raw.rstrip("\r\n"))
        if fence is not None:
            char, width, outer_depth = fence
            _, inner = dequote(raw.rstrip("\r\n"), outer_depth)
            out.append(raw)
            if re.fullmatch(r" {0,3}" + re.escape(char) + r"{" + str(width) + r",}[ \t]*", inner):
                fence = None
            continue
        opening = FENCE.fullmatch(line)
        if opening:
            marks = opening[1]
            fence = (marks[0], len(marks), depth)
            out.append(raw)
            continue
        stripped = line.strip()
        callout = CALLOUT.fullmatch(stripped) if depth else None
        if callout and callout[1].casefold() == "info" and callout[2].strip().casefold() == "source screenshot":
            continue
        if depth == 0 and stripped in {"## Screenshot evidence", "## Additional archived media",
                                      "<!-- docsrc:screenshot-evidence -->"}:
            continue
        if _archived_media(stripped):
            continue
        source = re.fullmatch(r"\*\*Source:\*\*\s+(\[\[[^\]\n]+\]\])", stripped)
        if source and _archived_media("!" + source[1]):
            continue
        out.append(raw)
    return "".join(out)


def library_preview(data: bytes, kind: str, images: list[dict[str, str]]) -> dict:
    from .semantic import body_preview

    body=body_preview(data)
    inline_images={image["inline_src"]:i for i,image in enumerate(images) if "inline_src" in image}
    return {"nodes":markdown_nodes(body["text"],tweet=kind=="tweet",inline_images=inline_images),
            "truncated":body["truncated"],"images":[{"role":image["role"],"name":image["name"]} for image in images]}


def note_previews(notes: list[dict], field: str = "text") -> list[dict]:
    """Keep original context for copying and parse the full note without document transformations."""
    return [{**note, "nodes": markdown_nodes(note.get(field) or "")} for note in notes]


def markdown_nodes(text: str, *, tweet: bool = False, inline_images: dict[str,int] | None = None) -> list:
    """Return compact nodes [tag, children, optional attributes] and text.

    The caller bounds source bytes before parsing. Large token trees fall back
    to inert, wrapped text. Raw HTML is not a parser extension.
    """
    if tweet:
        text = _tweet_preview_text(text)
    parser = MarkdownIt("commonmark", {"html": False, "maxNesting": 20}).enable(["table", "strikethrough"])
    root: list = []
    stack: list[list] = [root]
    count = 0

    def add(value) -> None:
        nonlocal count
        count += 1
        if count > _MAX_NODES:
            raise _TooComplex("preview exceeds node budget")
        stack[-1].append(value)

    def visit(tokens: list[Token]) -> None:
        for token in tokens:
            if token.hidden:
                continue
            kind = token.type
            if kind == "inline":
                visit(token.children or [])
            elif kind in {"text", "html_inline", "html_block"}:
                if token.content:
                    add(token.content)
            elif kind in {"hardbreak", "softbreak"}:
                add(["br", []])
            elif kind == "hr":
                add(["hr", []])
            elif kind == "code_inline":
                add(["code", [token.content]])
            elif kind in {"fence", "code_block"}:
                add(["pre", [["code", [token.content]]]])
            elif kind == "image":
                src=token.attrGet("src")
                if inline_images is not None and src is not None and src in inline_images:
                    add(["img", [], {"image":inline_images[src],"alt":token.content}])
                else:
                    add(["span", ["[Image" + (": " + token.content if token.content else "") + "]"],
                         {"class": "markdown-media"}])
            elif token.nesting == 1:
                tag = token.tag if token.tag in _TAGS else "span"
                attrs: dict = {}
                if tag == "a":
                    href = _web_link(token.attrGet("href"))
                    if href is None:
                        tag = "span"
                    else:
                        attrs["href"] = href
                elif tag == "ol":
                    start = token.attrGet("start")
                    if type(start) is int and 0 <= start <= 999999999:
                        attrs["start"] = start
                children: list = []
                add([tag, children, attrs] if attrs else [tag, children])
                stack.append(children)
            elif token.nesting == -1:
                if len(stack) <= 1:
                    raise _TooComplex("unbalanced preview")
                stack.pop()
            elif token.content:
                add(token.content)

    try:
        visit(parser.parse(text))
        if len(stack) != 1:
            raise _TooComplex("unbalanced preview")
        return root
    except _TooComplex:
        return [["pre", [text]]]
