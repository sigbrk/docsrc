"""Conservative, read-only diagnostics for local Markdown and wiki links."""
from __future__ import annotations

import posixpath
import re
from pathlib import PurePosixPath
from urllib.parse import unquote

from docsrc.export.corpus import strip_markdown_frontmatter


def links(markdown: str):
    fence = None
    for line in strip_markdown_frontmatter(markdown).splitlines():
        marker = re.match(r"^\s*(\x60{3,}|~{3,})", line)
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
            continue
        if fence is not None:
            continue
        line = re.sub(r"(\x60+)[^\x60]*\1", "", line)
        for match in re.finditer(r"\[\[([^\]\|\n]+)(?:\|[^\]\n]*)?\]\]", line):
            yield match[1], True
        for match in re.finditer(r"\]\((?:<([^>\n]+)>|([^\s()]+))(?:\s+[^)\n]*)?\)", line):
            yield match[1] or match[2], False


class LinkInventory:
    """Reusable exact and suffix lookup for one immutable scoped inventory.

    At most two distinct paths per suffix are needed to distinguish missing,
    unique and ambiguous matches. Build lazily: relative links need only the
    exact path set. Never normalize case or guess a different target.
    """
    def __init__(self, paths: set[str]):
        self.paths = frozenset(paths)
        self._suffixes: dict[str,tuple[str,...]] | None = None

    def suffix_matches(self, targets: set[str]) -> set[str]:
        if self._suffixes is None:
            index: dict[str,tuple[str,...]] = {}
            for path in self.paths:
                suffix = path
                while True:
                    prior = index.get(suffix,())
                    if len(prior)<2 and path not in prior:
                        index[suffix] = (*prior,path)
                    if "/" not in suffix:
                        break
                    suffix = suffix.split("/",1)[1]
            self._suffixes = index
        return {path for target in targets for path in self._suffixes.get(target,())}


def audit_links(markdown: str, containing: str, paths: set[str] | LinkInventory):
    """Resolve paths lexically against the selected collection's inventory only.

    No URL requests, cross-collection filesystem traversal, or automatic repair.
    Wiki bare names use unique suffix lookup; explicit relative paths do not.
    """
    inventory = paths if isinstance(paths,LinkInventory) else LinkInventory(paths)
    parent = str(PurePosixPath(containing).parent)
    seen = set()
    for raw, wiki in links(markdown):
        target = unquote(raw.split("#", 1)[0].split("^", 1)[0]).strip()
        if not target or target.startswith(("/", "//")) or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
            continue
        if "\\" in target or any(ord(c) < 32 for c in target):
            continue
        if (target, wiki) in seen:
            continue
        seen.add((target, wiki))
        rel = posixpath.normpath(posixpath.join(parent, target))
        candidates = {rel}
        if wiki and not PurePosixPath(target).suffix:
            candidates.add(rel + ".md")
        matches = candidates & inventory.paths
        if not matches and wiki and not target.startswith(("./", "../")):
            suffixes = {target}
            if not PurePosixPath(target).suffix:
                suffixes.add(target + ".md")
            matches = inventory.suffix_matches(suffixes)
        if not matches:
            yield "unresolved_local_link", raw
        elif len(matches) > 1:
            yield "ambiguous_local_link", raw
