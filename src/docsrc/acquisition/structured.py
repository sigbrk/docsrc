"""Packet adapters for the extracted original ebook and document converters.

Temporary inputs, original bytes and generated sections use the shared lifecycle.
No permanent file writes or database access occur in a producer.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import tempfile
from urllib.parse import unquote, urlsplit
import zipfile
import xml.etree.ElementTree as ET

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, MAX_PACKET_BYTES, read_regular, artifact_limit, exceeds, check_storage_budget
from docsrc.core.models import Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, artifact_storage_name, sha256
from docsrc.core.links import resolve_asset_links
from .book_structure import (
    annotate_ebook_navigation, derive_pdf_structure_plan, epub_package_info,
    markdown_heading_records, pandoc_to_markdown, parse_calibre_ebook_with_structure,
    parse_epub_with_structure, prepare_book_navigation, read_pdf_outline,
    render_book_structure_contents, render_pdf_book_body, xml_local_name,
)
from .native_io import conversion_budget
from .pdf_native import extract_pdf_asset_stage, extract_pdf_pages
from .pdf_text import render_pdf_pages
from .render import markdown_text
from .attribution import deterministic_document_author
from .tweet_fetch import live_media_extension

MAX_ZIP_MEMBERS = 10000
MAX_ZIP_EXPANDED = 128 * 1024 * 1024
IMAGE_EXTENSIONS = {
    "jpg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "webp": "image/webp", "avif": "image/avif", "heic": "image/heic",
}


def check_package(path: Path, *, epub: bool) -> None:
    """Reject unsafe archive members and excessive expansion before native conversion."""
    if exceeds(path.stat().st_size, artifact_limit()):
        raise CoreError("document package exceeds configured artifact limit")
    try:
        with zipfile.ZipFile(path) as zf:
            entries = zf.infolist()
            if len(entries) > MAX_ZIP_MEMBERS or sum(x.file_size for x in entries) > MAX_ZIP_EXPANDED:
                raise CoreError("document archive exceeds expansion budget")
            names = set()
            for entry in entries:
                name = entry.filename.rstrip("/")
                p = PurePosixPath(name)
                mode = entry.external_attr >> 16
                if (not name or name.startswith("/") or "\\" in name or ":" in name
                        or any(part in {"..", "."} for part in name.split("/"))
                        or p.as_posix() != name or stat.S_ISLNK(mode)
                        or name in names or entry.flag_bits & 1
                        or entry.file_size > MAX_ARTIFACT_BYTES):
                    raise ValueError("unsafe, encrypted or oversized document archive member")
                names.add(name)
            if epub:
                if "META-INF/container.xml" not in names or "mimetype" not in names:
                    raise ValueError("not an EPUB container")
                if zf.read("mimetype") != b"application/epub+zip":
                    raise ValueError("invalid EPUB media type")
                if "META-INF/encryption.xml" in names:
                    raise CoreError("encrypted or obfuscated EPUB resources are not supported")
            elif not {"[Content_Types].xml", "word/document.xml"}.issubset(names):
                raise ValueError("not a DOCX document")
    except zipfile.BadZipFile as exc:
        raise ValueError("invalid document archive") from exc


def _short(value: str, n: int) -> str:
    return value.encode()[:n].decode("utf-8", "ignore").strip()


def _metadata(name: str, fields: dict, body: str = "") -> DocumentMetadata:
    title = next(iter(fields.get("title", ())), "") or PurePosixPath(name).stem
    authors = tuple(dict.fromkeys(_short(x, 512) for x in fields.get("creator", ()) if x.strip()))[:256]
    if not authors:
        inferred=deterministic_document_author(source_name=name,body=body)
        authors=(inferred,) if inferred else ()
    published = next(iter(fields.get("date", ())), None)
    return DocumentMetadata(_short(title, 4096), authors=authors, published_at=_short(published, 128) if published else None)


def _docx_metadata(path: Path) -> dict:
    with zipfile.ZipFile(path) as zf:
        if "docProps/core.xml" not in zf.namelist():
            return {}
        root = ET.fromstring(zf.read("docProps/core.xml"))
    return {key: [" ".join("".join(el.itertext()).split()) for el in root
                  if xml_local_name(el.tag) == key and "".join(el.itertext()).strip()]
            for key in ("title", "creator")}


def _package_media(path: Path, members: list[str]) -> tuple[dict[str, Artifact], list[Artifact]]:
    """Preserve embedded raster bytes; never extract arbitrary archive paths."""
    aliases: dict[str, Artifact] = {}
    by_digest: dict[str, Artifact] = {}
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        for member in dict.fromkeys(members):
            if member not in names:
                continue
            data = zf.read(member)
            try:
                ext = live_media_extension(data)
            except ValueError:
                # Unsupported image representations remain in the exact original.
                continue
            if ext not in IMAGE_EXTENSIONS:
                continue
            digest = sha256(data)
            asset = by_digest.setdefault(digest, Artifact("media", f"{digest}.{ext}", IMAGE_EXTENSIONS[ext], data))
            aliases[member] = asset
            if len(by_digest) > 48 or sum(len(v.data) for v in by_digest.values()) > MAX_PACKET_BYTES // 2:
                raise CoreError("embedded document assets exceed budget")
    return aliases, list(by_digest.values())


_IMAGE = re.compile(r"!\[([^\]\n]*)\]\((<[^>\n]+>|[^)\s\n]+)(?:\s+\"[^\"\n]*\")?\)")


def _link_images(markdown: str, aliases: dict[str, Artifact]) -> str:
    def resolve(match: re.Match[str]) -> str:
        label, target = match.groups()
        target = unquote(target.strip("<>"))
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc or target.startswith("/"):
            return f"[Image not imported: {markdown_text(label or 'external reference')}]"
        name = posixpath.normpath(parsed.path)
        asset = aliases.get(name)
        if asset is None:
            candidates = {v.digest: v for k, v in aliases.items()
                          if k.endswith("/" + name) or ("/" not in name and PurePosixPath(k).name == name)}
            if len(candidates) == 1:
                asset = next(iter(candidates.values()))
        if asset is None:
            return f"[Image retained in original: {markdown_text(label or 'unresolved reference')}]"
        return f"![{label}](docsrc-asset:{asset.digest})"
    return _IMAGE.sub(resolve, markdown)


def _pdf_images(raw: Path, scratch: Path) -> tuple[dict[int, list[str]], list[Artifact], str]:
    result = extract_pdf_asset_stage(raw, root=scratch, generated_dir=scratch / "images")
    staging = result.get("staging")
    assets: dict[str, Artifact] = {}
    if staging:
        for path in sorted(Path(staging).glob("page-*.png")):
            data = read_regular(path, MAX_ARTIFACT_BYTES)
            if live_media_extension(data) != "png":
                raise ValueError("invalid extracted PDF image")
            assets[path.name] = Artifact("media", path.name, "image/png", data)
    by_page = {
        page: ["docsrc-asset:" + assets[PurePosixPath(rel).name].digest for rel in links]
        for page, links in result.get("assets_by_page", {}).items()
    }
    return by_page, list(assets.values()), result["reason"]


def _derived(body: str, plan: dict | None, toc: list[dict], original: Artifact,
             *, media: list[Artifact], sections: bool) -> tuple[str, list[Artifact]]:
    if plan is None:
        return body, []
    result: list[Artifact] = []
    names = {asset.digest: artifact_storage_name(asset) for asset in [original, *media]}
    entries = []
    links = []
    for index, item in enumerate(plan.get("sections") or [], 1):
        entry = {k: v for k, v in item.items() if k != "body"}
        if sections:
            title = str(item.get("title") or "Section")
            # Section files reside beside the content-addressed media objects.
            section_body = resolve_asset_links(item["body"],names)
            text = (f"# {markdown_text(title)}\n\n"
                    f"Derived from [[./{artifact_storage_name(original)}|{original.name.replace('|','¦').replace('[','(').replace(']',')')}]].\n\n"
                    + section_body.strip() + "\n")
            asset = Artifact("section", f"section-{index:04d}.md", "text/markdown", text.encode())
            result.append(asset)
            entry["artifact"] = asset.name
            alias=title.replace("|","¦").replace("[","(").replace("]",")").replace("\n"," ")
            links.append(f"- [[docsrc-asset:{asset.digest}|{alias}]]")
        entries.append(entry)
    diagnostics = {k: v for k, v in plan.items() if k != "sections"}
    diagnostics.update(sections=entries, toc=toc)
    # Record actual source-derived structure, including a truthful absence/failure reason.
    result.append(Artifact("structure", "structure.json", "application/json",
                           json.dumps(diagnostics, ensure_ascii=False, sort_keys=True).encode()))
    if links:
        body = "## Derived sections\n\n" + "\n".join(links) + "\n\n" + body
    return body, result


def _heading_plan(body: str) -> dict:
    # Pandoc's DOCX heading output is derived from source paragraph styles.
    # Reuse the native Markdown heading reader rather than split on guessed lengths.
    headings = markdown_heading_records(body)
    if not headings:
        return {"ok": False, "method": "document-headings", "reason": "no source headings", "sections": []}
    level = min(h["level"] for h in headings)
    chosen = [h for h in headings if h["level"] == level]
    sections = []
    for i, heading in enumerate(chosen):
        end = chosen[i + 1]["start"] if i + 1 < len(chosen) else len(body)
        content = body[heading["end"]:end].strip()
        if content:
            sections.append({"title": heading["title"], "display_title": heading["title"],
                             "level": level - 1, "body": content})
    return {"ok": bool(sections), "method": "document-headings",
            "reason": "source headings converted by Pandoc", "sections": sections}


def structured_document(original: Artifact, *, book: bool = False,
                        preserve_layout: bool = False, page_markers: bool = False,
                        sections: bool = False) -> DocumentPacket:
    suffix = PurePosixPath(original.name).suffix.lower()
    now = datetime.now(timezone.utc)
    fields: dict = {}
    toc: list[dict] = []
    plan: dict | None = None
    assets: list[Artifact] = []
    notes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="docsrc-document-") as directory, conversion_budget():
        scratch = Path(directory)
        raw = scratch / ("input" + suffix)
        raw.write_bytes(original.data)
        if suffix == ".pdf":
            if not original.data.startswith(b"%PDF-"):
                raise ValueError("invalid PDF signature")
            pages = extract_pdf_pages(raw, preserve_layout=preserve_layout, minimum_text=1)
            # Preserve the original PDF renderer's prose/layout and punctuation.
            by_page, assets, reason = _pdf_images(raw, scratch)
            notes.append(reason)
            outline = read_pdf_outline(raw)
            plan = derive_pdf_structure_plan(raw, pages, preserve_layout=preserve_layout,
                                             outline_result=outline, assets_by_page=by_page)
            plan["outline"] = outline["entries"]
            plan["outline_reason"] = outline["reason"]
            if book:
                prepare_book_navigation(plan)
                body = render_pdf_book_body(pages, preserve_layout=preserve_layout,
                                            explicit_page_headings=page_markers, assets_by_page=by_page,
                                            structure_plan=plan)
                contents = render_book_structure_contents(plan)
                if contents:
                    body = contents + "\n\n" + body
            else:
                body = render_pdf_pages(pages, preserve_layout=preserve_layout, page_markers=page_markers,
                                        assets_by_page=by_page)
                if plan["ok"]:
                    contents = render_book_structure_contents(plan)
                    if contents:
                        body = contents + "\n\n" + body
            producer = "native-pdf-book" if book else "native-pdf-document"
        elif suffix in {".epub", ".mobi", ".azw3"}:
            aliases: dict[str, Artifact] = {}

            def read_epub(epub: Path) -> tuple[str, list[dict], dict | None]:
                nonlocal fields, aliases, assets
                check_package(epub, epub=True)
                package = epub_package_info(epub)
                fields = package["metadata"]
                members = [x["target_path"] for x in package["manifest"].values()
                           if x["media_type"].startswith("image/")]
                aliases, assets = _package_media(epub, members)
                return parse_epub_with_structure(epub)

            if suffix == ".epub":
                body, toc, plan = read_epub(raw)
                producer = "native-epub"
            else:
                if len(original.data) < 68 or original.data[60:68] != b"BOOKMOBI":
                    raise ValueError("invalid MOBI/AZW3 signature")
                body, toc, plan = parse_calibre_ebook_with_structure(raw, epub_reader=read_epub)
                producer = "native-calibre-ebook"
            body = _link_images(body, aliases)
            if plan:
                for item in plan.get("sections") or []:
                    item["body"] = _link_images(item["body"], aliases)
            prepare_book_navigation(plan)
            body = annotate_ebook_navigation(body, toc, plan)
            contents = render_book_structure_contents(plan)
            if contents:
                body = contents + "\n\n" + body
        elif suffix == ".docx":
            check_package(raw, epub=False)
            fields = _docx_metadata(raw)
            with zipfile.ZipFile(raw) as zf:
                members = [name for name in zf.namelist() if name.startswith("word/media/") and not name.endswith("/")]
            aliases, assets = _package_media(raw, members)
            body = _link_images(pandoc_to_markdown(raw, from_format="docx"), aliases)
            plan = _heading_plan(body)
            producer = "native-docx"
        else:
            raise CoreError("unsupported structured document format")
    if not body.strip():
        raise CoreError("no readable document content extracted")
    body, derived = _derived(body, plan, toc, original, media=assets, sections=sections)
    if plan:
        notes.append(plan.get("reason") or plan.get("method") or "")
    all_assets = (original, *assets, *derived)
    if len(all_assets) > 64:
        raise CoreError("structured document exceeds artifact count budget")
    check_storage_budget([len(a.data) for a in all_assets], extra=len(body.encode()))
    return DocumentPacket(DocumentIdentity("file", original.digest), _metadata(original.name, fields, body),
                          (body.strip() + "\n").encode(), all_assets, "partial",
                          Provenance(producer, now, _short("; ".join(notes), 4096)))
