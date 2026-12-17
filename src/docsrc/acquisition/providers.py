"""Bounded manual provider acquisition; scheduled adapters share their parsers.

No credentials, access-control bypass, audio downloads, or provider writes.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import re
import time
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from docsrc.connectors.base import PollContext, PollLimits, scoped_fetch
from docsrc.connectors.pubmed import HOST as PUBMED_HOST, bookmark_identifier, checked_pmid, fetch_record, normalized_doi, parse_record
from docsrc.connectors.rss import PODCAST, RSSConnector, RSSSettings, feed_nodes, item_key, feed_endpoint
from docsrc.core.commands import CoreError
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
from .documents import readable_text, subtitles
from .network import clean_url, fetch
from .render import markdown_text, plain_html

CROSSREF_HOST = "api.crossref.org"
MAX_RECORD = 1024 * 1024
MAX_DISCUSSION = 2 * 1024 * 1024
MAX_COMMENTS = 100
REDDIT_HOSTS = frozenset({"reddit.com", "www.reddit.com", "old.reddit.com", "m.reddit.com"})
REDDIT_ID = re.compile(r"[a-z0-9]{1,16}")


def publication_locator(value: str) -> tuple[str, str]:
    if value.startswith("pmid:"):
        return "pmid", checked_pmid(value[5:])
    if value.startswith("doi:"):
        doi = normalized_doi(value[4:])
        if doi:
            return "doi", doi
        raise ValueError("invalid DOI")
    parsed = urlsplit(clean_url(value))
    if parsed.port is not None:
        raise ValueError("invalid publication origin")
    locator = urlunsplit(("https", parsed.hostname or "", parsed.path, "", ""))
    identifier = bookmark_identifier(locator)
    if identifier is None:
        raise ValueError("expected a PubMed record or DOI locator")
    return identifier


def canonical_publication_url(value: str) -> str:
    namespace, identifier = publication_locator(value)
    if namespace == "pmid":
        return f"https://pubmed.ncbi.nlm.nih.gov/{identifier}/"
    return "https://doi.org/" + quote(identifier, safe="/():;._-+")


def _safe(value: object, limit: int = 4096) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).encode()[:limit].decode("utf-8", "ignore").strip()


def _record_json(raw: bytes) -> dict:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid provider response")
    return value


def _crossref(doi: str, raw: bytes, now: datetime) -> DocumentPacket:
    obj = _record_json(raw)
    message = obj.get("message")
    if obj.get("status") != "ok" or not isinstance(message, dict) or normalized_doi(_safe(message.get("DOI"))) != doi:
        raise ValueError("Crossref DOI record identity mismatch")
    titles = message.get("title") or []
    title = _safe(titles[0]) if isinstance(titles, list) and titles else ""
    title = title or f"DOI {doi}"
    authors = []
    entries = message.get("author") or []
    if not isinstance(entries, list):
        raise ValueError("invalid bibliographic authors")
    for author in entries[:256]:
        if not isinstance(author, dict):
            raise ValueError("invalid bibliographic author")
        name = _safe(author.get("name")) or " ".join(filter(None, (_safe(author.get("given")), _safe(author.get("family")))))
        if name:
            authors.append(_safe(name, 512))
    published = None
    for field in ("published", "published-print", "published-online"):
        date = message.get(field)
        parts = date.get("date-parts") if isinstance(date, dict) else None
        if not isinstance(parts, list) or not parts or not isinstance(parts[0], list):
            continue
        first = parts[0]
        if 1 <= len(first) <= 3 and all(type(v) is int for v in first):
            try:
                year, month, day = (first + [1, 1])[:3]
                datetime(year, month, day)
                published = f"{year:04d}" + (f"-{month:02d}" if len(first) >= 2 else "") + (f"-{day:02d}" if len(first) == 3 else "")
                break
            except ValueError:
                pass
    abstract = plain_html(message["abstract"]) if isinstance(message.get("abstract"), str) else ""
    url = canonical_publication_url("doi:" + doi)
    lines = ["# " + markdown_text(title), "", "DOI: " + markdown_text(doi)]
    if authors:
        lines += ["", "Authors: " + markdown_text(", ".join(authors))]
    if published:
        lines += ["", "Published: " + published]
    if abstract.strip():
        lines += ["", "## Abstract", "", markdown_text(abstract)]
    lines += ["", "Coverage: bibliographic record (not full text)."]
    return DocumentPacket(DocumentIdentity("doi", doi),
                          DocumentMetadata(title, url, tuple(authors), published),
                          ("\n".join(lines) + "\n").encode(),
                          (Artifact("provider_record", "crossref.json", "application/json", raw),),
                          "bibliographic_record", Provenance("crossref_doi", now))


def publication(request: AcquisitionRequest) -> DocumentPacket:
    assert request.locator is not None
    namespace, identifier = publication_locator(request.locator)
    now = datetime.now(timezone.utc)
    supplied = [a for a in request.evidence if a.role == "provider_record"]
    if supplied:
        if len(supplied) != 1:
            raise ValueError("provide one exact publication record")
        raw = supplied[0]
        if namespace == "pmid" and raw.media_type == "application/xml":
            packet = parse_record(identifier, raw.data, now)
        elif namespace == "doi" and raw.media_type == "application/json":
            packet = _crossref(identifier, raw.data, now)
        else:
            raise ValueError("supplied publication record format/identity mismatch")
        return replace(packet, provenance=replace(packet.provenance, detail="authorized supplied record; not independently retrieved"))
    get = scoped_fetch(frozenset({PUBMED_HOST, CROSSREF_HOST}), fetch,
                       PollLimits(requests=3, bytes=3 * MAX_RECORD, seconds=60), time.monotonic()+60)
    if namespace == "pmid":
        return fetch_record(identifier, get, now)
    # An exact DOI match in PubMed returns the same native packet/identity as
    # a direct PMID capture. Never infer equivalence from title similarity.
    search = get(f"https://{PUBMED_HOST}/entrez/eutils/esearch.fcgi?" + urlencode({
        "db": "pubmed", "term": '"' + identifier.replace('"', '') + '"[AID]',
        "retmode": "json", "retmax": 2,
    }), 131072, PUBMED_HOST)
    obj = _record_json(search).get("esearchresult")
    if not isinstance(obj, dict) or not isinstance(obj.get("idlist"), list):
        raise ValueError("invalid PubMed DOI lookup result")
    try:
        count = int(obj.get("count", -1))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid PubMed DOI lookup count") from exc
    ids = obj["idlist"]
    lookup = Artifact("provider_response", "doi-search.json", "application/json", search)
    if count == 1 and len(ids) == 1:
        time.sleep(0.35)
        packet = fetch_record(checked_pmid(ids[0]), get, now, expected_doi=identifier)
        return replace(packet, observation_assets=(lookup,))
    if count != 0 or ids:
        raise CoreError("ambiguous DOI-to-PMID mapping; use an explicit publication record")
    raw = get(f"https://{CROSSREF_HOST}/works/" + quote(identifier, safe="/"), MAX_RECORD, CROSSREF_HOST)
    return replace(_crossref(identifier, raw, now), observation_assets=(lookup,))


def _feed_raw(request: AcquisitionRequest, max_bytes: int) -> bytes:
    assert request.locator is not None
    endpoint = feed_endpoint(request.locator)
    supplied = [a for a in request.evidence if a.role == "feed_response"]
    if supplied:
        if len(supplied) != 1 or supplied[0].media_type not in {"application/xml", "text/xml", "application/rss+xml", "application/atom+xml"}:
            raise ValueError("provide one supplied feed response")
        return supplied[0].data
    return fetch(endpoint, max_bytes, urlsplit(endpoint).hostname or "")


def feed(request: AcquisitionRequest, *, podcast: bool = False) -> tuple[DocumentPacket, ...]:
    assert request.locator is not None
    config = RSSSettings(endpoint=request.locator)
    now = datetime.now(timezone.utc)
    feed_limit = config.feeds[0].max_feed_bytes
    raw = _feed_raw(request, feed_limit)
    context = PollContext("manual", None, now, now+timedelta(seconds=60), now, now,
                          "available", AdmissionPolicy.AUTO_SAVE, PollLimits(bytes=feed_limit), lambda *_: raw)
    result = RSSConnector().poll(config, context)
    # Provider tombstones are not permission to replace or delete a saved item.
    items = [d for d in result.items if d.change == "upsert" and isinstance(d.input, DocumentPacket)]
    if not podcast:
        if not items:
            raise CoreError("feed has no currently available non-retracted items")
        return tuple(d.input for d in items)
    if request.episode is None:
        raise ValueError("podcast requires an explicit episode GUID or permalink")
    chosen = [d for d in items if request.episode in {d.provider_item_id, d.metadata.source_url}]
    if len(chosen) != 1:
        raise CoreError("no unique podcast episode in the available feed window")
    discovery = chosen[0]
    packet = discovery.input
    node = next(n for n in feed_nodes(raw, max_bytes=feed_limit) if item_key(n) == discovery.provider_item_id)
    links = []
    for link in node.findall(PODCAST + "transcript"):
        url = link.get("url") or ""
        media = link.get("type") or ""
        try:
            url = clean_url(url)
        except ValueError:
            continue
        if urlsplit(url).scheme == "https" and media in {"text/vtt", "text/plain"}:
            links.append((url, media, link.get("language") or ""))
    supplied = [a for a in request.evidence if a.role == "transcript"]
    if len(supplied) > 1:
        raise ValueError("provide at most one supplied podcast transcript")
    transcript = None
    transcript_url = None
    transcript_language = request.language
    origin = "feed only"
    if supplied:
        transcript = supplied[0]
        origin = "authorized supplied transcript"
    elif request.podcast_transcript:
        # Only explicitly requested, publisher-declared text tracks; no
        # enclosure/audio retrieval or redirects to arbitrary locations.
        selected = [link for link in links if not request.language or link[2] == request.language]
        if len(selected) != 1:
            raise CoreError("no unique matching published podcast transcript")
        url, media, transcript_language = selected[0]
        transcript_url = url
        fetched = fetch(url, 2 * MAX_RECORD, urlsplit(url).hostname or "", content_type=media)
        transcript = Artifact("transcript", "episode.vtt" if media == "text/vtt" else "episode.txt", media, fetched)
        origin = "publisher-declared transcript"
    if transcript is None:
        return (replace(packet, provenance=Provenance("native-podcast-feed", now, origin)),)
    if transcript.media_type == "text/vtt":
        body = subtitles(transcript).markdown.decode()
    elif transcript.media_type == "text/plain":
        body = markdown_text(readable_text(transcript.data).strip())
    else:
        raise ValueError("unsupported podcast transcript type")
    if not body.strip():
        raise CoreError("published transcript is empty")
    info = Artifact("provenance", "episode-transcript.json", "application/json",
                    json.dumps({"origin": origin, "source_url": transcript_url,
                                "language": transcript_language or None, "sha256": transcript.digest},
                               sort_keys=True).encode())
    return (replace(packet, markdown=(packet.markdown.decode() + "\n\n## Episode transcript\n\n"
                                     + markdown_text(origin) + ". Audio was not downloaded.\n\n" + body).encode(),
                    assets=(*packet.assets, transcript, info), coverage="transcript",
                    provenance=Provenance("native-podcast-transcript", now, origin)),)


def reddit_id(locator: str) -> str:
    parsed = urlsplit(clean_url(locator))
    if parsed.hostname not in REDDIT_HOSTS or parsed.port is not None:
        raise ValueError("expected a canonical Reddit post URL")
    match = re.fullmatch(r"/(?:r/[A-Za-z0-9_]{1,64}/)?comments/([a-z0-9]{1,16})(?:/[^/]+)?/?", parsed.path)
    if not match:
        raise ValueError("expected a Reddit post, not a comment or short-link redirect")
    return match[1]


def canonical_reddit_url(locator: str) -> str:
    return "https://www.reddit.com/comments/" + reddit_id(locator) + "/"


def _reddit_listing(value: object) -> list:
    if not isinstance(value, dict) or value.get("kind") != "Listing":
        raise ValueError("expected a Reddit listing")
    data = value.get("data")
    children = data.get("children") if isinstance(data, dict) else None
    if not isinstance(children, list):
        raise ValueError("invalid Reddit listing")
    return children


def reddit(request: AcquisitionRequest) -> DocumentPacket:
    assert request.locator is not None
    sid = reddit_id(request.locator)
    origin = canonical_reddit_url(request.locator)
    supplied = [a for a in request.evidence if a.role == "provider_record"]
    if supplied:
        if len(supplied) != 1 or supplied[0].media_type != "application/json":
            raise ValueError("provide one authorized Reddit JSON record")
        raw = supplied[0].data
        source = "authorized supplied record"
    else:
        # Anonymous public endpoint only. Access denial is a normal bounded
        # failure; no alternate mirrors, auth bypass or retry escalation.
        raw = fetch(origin.rstrip("/") + ".json?raw_json=1&limit=50&depth=3",
                    MAX_DISCUSSION, "www.reddit.com", content_type="application/json")
        source = "public Reddit response"
    if len(raw) > MAX_DISCUSSION:
        raise CoreError("Reddit discussion exceeds byte budget")
    value = json.loads(raw)
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("expected focal Reddit post and comment listings")
    post = _reddit_listing(value[0])
    if len(post) != 1 or not isinstance(post[0], dict) or post[0].get("kind") != "t3":
        raise ValueError("invalid focal Reddit post")
    data = post[0].get("data")
    if not isinstance(data, dict) or data.get("id") != sid:
        raise ValueError("Reddit focal post identity mismatch")
    title = _safe(data.get("title"))
    if not title:
        raise ValueError("missing focal post title")
    if data.get("over_18") is True or data.get("quarantine") is True:
        raise CoreError("restricted Reddit post requires a separately authorized supplied capture")
    author = _safe(data.get("author"), 512)
    text = data.get("selftext")
    if isinstance(text, str) and text in {"[removed]", "[deleted]"}:
        raise CoreError("focal Reddit post text is unavailable")
    if not isinstance(text, str):
        text = ""
    lines = ["# " + markdown_text(title), "", "## Focal post", ""]
    lines.append(markdown_text(text.strip()) if text.strip() else "No self-text available; link post or metadata-only representation.")
    comments = []
    omitted = False
    seen = set()

    def walk(children: list, depth: int, parent: str) -> None:
        nonlocal omitted
        if depth > 3:
            omitted = True
            return
        for child in children:
            if len(seen) >= MAX_COMMENTS:
                omitted = True
                return
            if not isinstance(child, dict) or child.get("kind") != "t1":
                omitted = True
                continue
            comment = child.get("data")
            if not isinstance(comment, dict) or comment.get("link_id") != "t3_" + sid or comment.get("parent_id") != parent:
                raise ValueError("Reddit comment identity mismatch")
            cid = comment.get("id")
            if not isinstance(cid, str) or not REDDIT_ID.fullmatch(cid) or cid in seen:
                raise ValueError("invalid or duplicate comment identity")
            seen.add(cid)
            body = comment.get("body")
            if isinstance(body, str) and body.strip() and body not in {"[deleted]", "[removed]"}:
                who = _safe(comment.get("author"), 512) or "Unknown author"
                comments.append((cid, parent, who, body))
            else:
                omitted = True
            replies = comment.get("replies")
            if replies:
                walk(_reddit_listing(replies), depth+1, "t1_" + cid)

    walk(_reddit_listing(value[1]), 1, "t3_" + sid)
    if comments:
        lines += ["", "## Available discussion (separate from focal post)"]
        for cid, parent, who, body in comments:
            lines += ["", f"### Comment {cid}", "", markdown_text(who) + " · parent " + markdown_text(parent), "",
                      markdown_text(body)]
    lines += ["", "Coverage: partial public discussion. No linked media or additional comment pages retrieved."]
    if omitted:
        lines += ["Some comments were unavailable, omitted, or beyond the capture budget."]
    created = data.get("created_utc")
    published = None
    if type(created) in (int, float):
        try:
            published = datetime.fromtimestamp(created, timezone.utc).isoformat()
        except (ValueError, OSError, OverflowError):
            pass
    return DocumentPacket(DocumentIdentity("reddit_post", sid),
                          DocumentMetadata(title, origin, (author,) if author and author != "[deleted]" else (), published),
                          ("\n".join(lines) + "\n").encode(),
                          (Artifact("provider_record", "reddit.json", "application/json", raw),),
                          "partial", Provenance("native-reddit", datetime.now(timezone.utc), source))
