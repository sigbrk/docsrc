"""Bounded PubMed retrieval and bibliographic Markdown generation."""
from __future__ import annotations

from datetime import datetime
import json
import re
import time
from urllib.parse import urlencode, unquote, urlsplit
import xml.etree.ElementTree as ET

from pydantic import Field

from docsrc.acquisition.render import markdown_text
from docsrc.core.models import (
    Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, fingerprint,
)
from .base import Config, SourceMetadata, Discovery, Fetcher, PollContext, PollResult

HOST = "eutils.ncbi.nlm.nih.gov"
EFETCH = f"https://{HOST}/entrez/eutils/efetch.fcgi"
MAX_RECORD = 512 * 1024
PMID = re.compile(r"[1-9][0-9]{0,11}")
DOI = re.compile(r"10\.[0-9]{4,9}/[!-~]{1,512}")


def normalized_doi(value: str) -> str | None:
    value = value.strip()
    return value.lower() if DOI.fullmatch(value) and not any(c in value for c in "?#\\") else None


def checked_pmid(value: str) -> str:
    if not isinstance(value, str) or not PMID.fullmatch(value):
        raise ValueError("expected a numeric PubMed ID")
    return value


def bookmark_identifier(locator: str) -> tuple[str, str] | None:
    url = urlsplit(locator)
    if url.query:
        return None
    if url.netloc == "pubmed.ncbi.nlm.nih.gov" and PMID.fullmatch(url.path.strip("/")):
        return "pmid", url.path.strip("/")
    if url.netloc in {"doi.org", "dx.doi.org"}:
        doi = normalized_doi(unquote(url.path.removeprefix("/")))
        if doi:
            return "doi", doi
    return None


def _text(node: ET.Element | None) -> str:
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def record_doi(entry: ET.Element) -> str | None:
    ids = entry.findall("PubmedData/ArticleIdList/ArticleId")
    dois = {normalized_doi(n.text or "") for n in ids if n.get("IdType") == "doi"} - {None}
    return next(iter(dois)) if len(dois) == 1 else None


def parse_record(pmid: str, raw: bytes, observed_at: datetime, *, expected_doi: str | None = None) -> DocumentPacket:
    checked_pmid(pmid)
    if not raw or len(raw) > MAX_RECORD:
        raise ValueError("invalid PubMed record size")
    text = raw.decode("utf-8-sig")
    if "<!ENTITY" in text:
        raise ValueError("embedded XML entities are unsupported")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError("invalid PubMed XML") from exc
    entries = root.findall("PubmedArticle")
    if root.tag != "PubmedArticleSet" or len(entries) != 1 or len(root) != 1:
        raise ValueError("expected exactly one PubMed journal record")
    entry = entries[0]
    if entry.findtext("MedlineCitation/PMID") != pmid:
        raise ValueError("PubMed record identity mismatch")
    ids = entry.findall("PubmedData/ArticleIdList/ArticleId")
    if any(n.text != pmid for n in ids if n.get("IdType") == "pubmed"):
        raise ValueError("inconsistent PubMed identifiers")
    doi = record_doi(entry)
    if expected_doi is not None and doi != expected_doi:
        raise ValueError("PubMed DOI evidence does not match the requested DOI")
    article = entry.find("MedlineCitation/Article")
    title = _text(article.find("ArticleTitle")) if article is not None else ""
    title = title.encode()[:2048].decode("utf-8", "ignore").strip() or f"PubMed {pmid}"
    authors = []
    year = None
    abstract = []
    if article is not None:
        for author in article.findall("AuthorList/Author")[:256]:
            name = _text(author.find("CollectiveName")) or " ".join(filter(None,
                [_text(author.find("ForeName")), _text(author.find("LastName"))]))
            if name:
                authors.append(name.encode()[:512].decode("utf-8", "ignore"))
        year = _text(article.find("Journal/JournalIssue/PubDate/Year")) or None
        for part in article.findall("Abstract/AbstractText"):
            label = part.get("Label", "")
            abstract.append((label + ": " if label else "") + _text(part))
    identity = DocumentIdentity("pubmed", pmid)
    metadata = DocumentMetadata(title, f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/", tuple(authors), year)
    body = ["# " + markdown_text(title), "", f"PMID: {pmid}"]
    if doi:
        body.append("DOI: " + markdown_text(doi))
    if authors:
        body.append("Authors: " + markdown_text(", ".join(authors)))
    if year:
        body.append("Published: " + markdown_text(year))
    if abstract:
        body.extend(["", "## Abstract", ""] + [markdown_text(p) + "\n" for p in abstract])
    body.extend(["", "Coverage: bibliographic record (not full text)."])
    return DocumentPacket(identity, metadata, "\n".join(body).encode(),
        (Artifact("provider_record", "pubmed.xml", "application/xml", raw),),
        "bibliographic_record", Provenance("pubmed_efetch", observed_at))


def fetch_record(pmid: str, get: Fetcher, observed_at: datetime,
                 *, expected_doi: str | None = None) -> DocumentPacket:
    checked_pmid(pmid)
    raw = get(EFETCH + "?" + urlencode({"db": "pubmed", "id": pmid,
              "retmode": "xml"}), MAX_RECORD, HOST)
    return parse_record(pmid, raw, observed_at, expected_doi=expected_doi)


class PubMedSettings(SourceMetadata):
    query: str = Field(min_length=1, max_length=1024)


class PubMedConnector:
    kind = "pubmed"
    label = "PubMed saved query"
    config_model = PubMedSettings
    contract_version = 1
    start_modes = ("available", "from_now", "backfill")

    def identity_scope(self, config: PubMedSettings) -> str:
        return config.query

    def hosts(self, config: PubMedSettings) -> frozenset[str]:
        return frozenset({HOST})

    def poll(self, config: PubMedSettings, context: PollContext) -> PollResult:
        params = {"db": "pubmed", "term": config.query, "datetype": "mdat",
            "mindate": context.begin.strftime("%Y/%m/%d"), "maxdate": context.end.strftime("%Y/%m/%d"),
            "retmode": "json", "retmax": 20}
        raw = context.fetch(f"https://{HOST}/entrez/eutils/esearch.fcgi?" + urlencode(params), 131072, HOST)
        data = json.loads(raw)["esearchresult"]
        ids = data["idlist"]
        if int(data["count"]) != len(ids) or len(ids) > min(20, context.limits.items):
            raise ValueError("saved search exceeds batch budget; narrow the query")
        result = []
        revisions = []
        baseline = set(context.cursor.get("baseline", [])) if isinstance(context.cursor, dict) else set()
        for pmid in ids:
            checked_pmid(pmid)
            time.sleep(0.35)
            packet = fetch_record(pmid, context.fetch, context.started_at)
            revision = fingerprint([pmid, packet.assets[0].digest])
            revisions.append(revision)
            if revision not in baseline:
                result.append(Discovery(pmid, packet.assets[0].digest, context.started_at, packet.identity,
                    packet.metadata, context.admission_default, packet,resolved_policy=context.policy))
        if context.initial_mode == "from_now" and context.cursor is None:
            return PollResult((), {"baseline": revisions}, "provider_window")
        return PollResult(tuple(result), context.cursor if context.cursor is not None else {}, "provider_window")
