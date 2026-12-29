"""Resolve only managed digest references, preserving the producer's link syntax.

Markdown paths are relative to the file containing the link. Wikilinks
explicitly use ./ or ../, never a vault-root-relative target.
"""
from __future__ import annotations

import posixpath
from pathlib import PurePosixPath
import re
from urllib.parse import quote

from .commands import CoreError

_MARKDOWN = re.compile(r"(?<=\]\()docsrc-asset:([0-9a-f]{64})(?=\))")
_WIKI = re.compile(r"(?<=\[\[)docsrc-asset:([0-9a-f]{64})(?=\||\]\])")


def wiki_path(relative: str) -> str:
    if relative.startswith("/") or not relative or "\\" in relative or any(c in relative for c in "[]|\r\n"):
        raise CoreError("invalid generated wikilink target")
    return relative if relative.startswith(("./","../")) else "./"+relative


def resolve_asset_links(body: str, paths: dict[str,str]) -> str:
    def path(match: re.Match[str]) -> str:
        if match[1] not in paths:
            raise CoreError("Markdown references an unowned artifact")
        return paths[match[1]]
    body = _MARKDOWN.sub(lambda match:quote(path(match),safe="/.-_~"),body)
    return _WIKI.sub(lambda match: wiki_path(path(match)),body)


def restore_asset_links(body: str, paths: dict[str,str], *, linked: set[str] | None = None) -> str:
    """Inverse only links to artifacts owned by the registered version."""
    def restore(path: str) -> str:
        if linked is not None:
            linked.add(path)
        return "docsrc-asset:"+paths[path]
    encoded={quote(path,safe="/.-_~"):path for path in paths}
    encoded.update({path:path for path in paths})
    body = re.sub(r"(?<=\]\()([^)\n]+)(?=\))",
                  lambda m:restore(encoded[m[1]]) if m[1] in encoded else m[1],body)
    wiki = {wiki_path(path):path for path in paths}
    return re.sub(r"(?<=\[\[)([^\]\|\n]+)(?=\||\]\])",
                  lambda m:restore(wiki[m[1]]) if m[1] in wiki else m[1],body)


def relative_wikilink(target: str, containing_file: str, label: str | None=None, *, embed: bool=False) -> str:
    for value in (target,containing_file):
        p=PurePosixPath(value)
        if p.is_absolute() or p.as_posix()!=value or not p.parts or ".." in p.parts:
            raise CoreError("expected managed library-relative paths")
    rel=wiki_path(posixpath.relpath(target,str(PurePosixPath(containing_file).parent)))
    # Retain .md extension for unambiguous targets in non-Obsidian editors.
    alias="" if label is None else "|"+label.replace("|","¦").replace("[","(").replace("]",")").replace("\r"," ").replace("\n"," ")
    return ("!" if embed else "")+"[["+rel+alias+"]]"
