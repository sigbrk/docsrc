"""Pure, deterministic semantic-index contracts; no I/O or source mutations."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import unicodedata

_ID = re.compile(r"[0-9a-f]{32}\Z")
_PATH = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*)*\Z")
SUMMARY_FIELD = "docsrc_semantic_summary"


def _text(value: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit:
        raise ValueError("invalid semantic text")
    if any(unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in value):
        raise ValueError("semantic text must be a single line")
    return value.strip()


def _terms(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


@dataclass(frozen=True)
class Topic:
    id: str
    path: str
    label: str
    description: str
    aliases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _ID.fullmatch(self.id):
            raise ValueError("invalid topic ID")
        if (not isinstance(self.path, str) or len(self.path) > 240
                or not _PATH.fullmatch(self.path)):
            raise ValueError("invalid topic path")
        object.__setattr__(self, "label", _text(self.label, 160))
        object.__setattr__(self, "description", _text(self.description, 1024))
        if not isinstance(self.aliases, tuple) or len(self.aliases) > 32:
            raise ValueError("invalid topic aliases")
        object.__setattr__(self, "aliases", tuple(dict.fromkeys(_text(a, 160) for a in self.aliases)))

    @property
    def tag(self) -> str:
        return self.path


class Taxonomy:
    """One collection's taxonomy; stable IDs are independent of tag paths."""

    def __init__(self, topics: tuple[Topic, ...]):
        self.by_id = {t.id: t for t in topics}
        self.by_path = {t.path: t for t in topics}
        if len(self.by_id) != len(topics) or len(self.by_path) != len(topics):
            raise ValueError("duplicate topic ID or path")
        for t in topics:
            if "/" in t.path and t.path.rsplit("/", 1)[0] not in self.by_path:
                raise ValueError("missing parent topic")

    def resolve(self, query: str) -> tuple[str, ...]:
        """Exact path/alias or contiguous phrase matches; ambiguity stays visible."""
        query = _text(query, 4096)
        path = query.casefold().removeprefix("#")
        if path in self.by_path:
            return (self.by_path[path].id,)
        words = _terms(query)
        hits: dict[str, int] = {}
        for topic in self.by_id.values():
            for phrase in (topic.label, topic.path.split("/")[-1], *topic.aliases):
                tokens = _terms(phrase)
                size = len(tokens)
                if size and any(words[i:i + size] == tokens for i in range(len(words) - size + 1)):
                    hits[topic.id] = max(hits.get(topic.id, 0), size)
        return tuple(sorted(hits, key=lambda key: (-hits[key], self.by_id[key].path)))


    def exact(self, value: str) -> tuple[str, ...]:
        """Strict filter resolution: stable ID, full path, label or exact alias."""
        value = _text(value, 512)
        if value in self.by_id:
            return (value,)
        path = value.casefold().removeprefix("#")
        if path in self.by_path:
            return (self.by_path[path].id,)
        words = _terms(path)
        return tuple(t.id for t in sorted(self.by_id.values(), key=lambda t:t.path)
                     if words and any(_terms(name)==words for name in (t.label,t.path,*t.aliases)))

    def query_topics(self, value: str) -> tuple[str, ...]:
        """High-recall phrase matches plus conservative multiword definition matches."""
        exact = self.exact(value) if len(value.encode())<=512 else ()
        if exact:
            return exact
        matches = list(self.resolve(value))
        stop = {"a","an","and","about","are","as","at","be","by","did","do","does","for",
                "from","how","in","is","it","of","on","or","say","says","the","this","to",
                "was","were","what","when","where","which","who","why","with"}
        terms = {w for w in _terms(value) if w not in stop and len(w)>=2}
        if len(terms)>=2:
            for t in sorted(self.by_id.values(),key=lambda t:t.path):
                if t.id not in matches:
                    common=terms.intersection(_terms(t.description))
                    if len(common)>=max(2,(len(terms)+1)//2):
                        matches.append(t.id)
        return tuple(matches)

    def descendants(self, topic_id: str) -> tuple[str, ...]:
        topic = self.by_id[topic_id]
        return tuple(t.id for t in sorted(self.by_id.values(), key=lambda t: t.path)
                     if t.path == topic.path or t.path.startswith(topic.path + "/"))

    def prune_ancestors(self, topic_ids: tuple[str, ...]) -> tuple[str, ...]:
        """Remove redundant direct memberships, not taxonomy definitions.

        Operate only on an already validated assignment set for one source.
        Exact slash-delimited ancestry preserves siblings, independent roots,
        and broader topics for which no descendant was assigned.
        """
        redundant = set()
        for topic_id in topic_ids:
            path = self.by_id[topic_id].path
            while "/" in path:
                path = path.rsplit("/", 1)[0]
                redundant.add(self.by_path[path].id)
        return tuple(topic_id for topic_id in topic_ids if topic_id not in redundant)


@dataclass(frozen=True)
class Classification:
    version_id: str
    topic_ids: tuple[str, ...]
    summary: str

    def __post_init__(self) -> None:
        if not isinstance(self.version_id, str) or not _ID.fullmatch(self.version_id):
            raise ValueError("invalid source version ID")
        if (not isinstance(self.topic_ids, tuple)
                or any(not isinstance(t, str) or not _ID.fullmatch(t) for t in self.topic_ids)
                or len(set(self.topic_ids)) != len(self.topic_ids)):
            raise ValueError("invalid or duplicate topic assignments")
        object.__setattr__(self, "topic_ids", tuple(sorted(self.topic_ids)))
        object.__setattr__(self, "summary", _text(self.summary, 1024))


def validate_batch(value: object, expected: tuple[str, ...], taxonomy: Taxonomy) -> tuple[Classification, ...]:
    """Reject partial, duplicate, invented or unrecognized model output as a batch."""
    if (not isinstance(value, dict) or set(value) != {"documents"}
            or not isinstance(value["documents"], list)
            or len(value["documents"]) != len(expected) or len(set(expected)) != len(expected)):
        raise ValueError("invalid classification batch")
    results: dict[str, Classification] = {}
    for item in value["documents"]:
        if (not isinstance(item, dict) or set(item) != {"version_id", "topic_ids", "summary"}
                or not isinstance(item["topic_ids"], list)):
            raise ValueError("invalid classification result")
        result = Classification(item["version_id"], tuple(item["topic_ids"]), item["summary"])
        if result.version_id not in expected or result.version_id in results:
            raise ValueError("unexpected or duplicate source version")
        if any(t not in taxonomy.by_id for t in result.topic_ids):
            raise ValueError("unknown topic assignment")
        results[result.version_id] = result
    return tuple(results[key] for key in expected)


def _tag_value(value: str) -> str:
    """Accept ordinary legacy Obsidian tag scalars; reject ambiguous YAML."""
    value = value.strip()
    if value.startswith('"'):
        value = json.loads(value)
    elif value.startswith("'") and value.endswith("'"):
        value = value[1:-1].replace("''", "'")
    if not isinstance(value, str) or not re.fullmatch(r"#?[\w/-]+", value):
        raise ValueError("unsupported legacy tag value")
    return value


def _tags(raw: str, continuation: list[str]) -> list[str]:
    if continuation:
        if raw or any(not re.fullmatch(r"[ \t]*-\s+.+", line.strip("\r\n")) for line in continuation):
            raise ValueError("unsupported tags block")
        return [_tag_value(line.strip()[1:]) for line in continuation]
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        if raw.startswith("[") and raw.endswith("]"):
            return [_tag_value(t) for t in raw[1:-1].split(",") if t.strip()]
        return [_tag_value(raw)]
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list) or any(not isinstance(t, str) for t in value):
        raise ValueError("tags must be strings")
    return value


def render_enrichment(accepted: bytes, classification: Classification, taxonomy: Taxonomy, *,
                      include_summary: bool = True) -> bytes:
    """Render from immutable accepted bytes, never from an already enriched note.

    Preserve the body and unrelated frontmatter verbatim. Support Docsrc's
    native JSON values and ordinary legacy Obsidian tag lists. Ambiguous YAML
    fails closed; this is not a general YAML rewriter. Publication and accepted
    artifact ownership are the responsibility of the lifecycle integration.
    """
    text = accepted.decode("utf-8")
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    text = text.removeprefix("\ufeff")
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    if lines and lines[0].rstrip("\r\n") == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
        if end is None:
            raise ValueError("unclosed frontmatter")
        header, body = lines[1:end], "".join(lines[end+1:])
        close = lines[end]
        if not close.endswith("\n"):
            close += newline
    else:
        header, body, close = [], text, "---" + newline
    # Refuse duplicate/reserved fields and YAML constructs that can override tags.
    positions = []
    for i, line in enumerate(header):
        if re.match(r"^(?:['\"]?" + SUMMARY_FIELD + r"['\"]?)\s*:", line):
            raise ValueError("accepted note already owns semantic summary field")
        if re.match(r"^(?:<<\s*:|['\"]tags['\"]\s*:|\?|\{|\[)", line):
            raise ValueError("unsupported frontmatter structure")
        if re.match(r"^tags\s*:", line):
            positions.append(i)
    if len(positions) > 1:
        raise ValueError("duplicate tags fields")
    manual: list[str] = []
    start = stop = len(header)
    if positions:
        start = positions[0]
        stop = start + 1
        while stop < len(header) and (header[stop].startswith((" ", "\t")) or header[stop].startswith("- ")):
            stop += 1
        manual = _tags(header[start].split(":", 1)[1].strip(), header[start+1:stop])
    generated = sorted(taxonomy.by_id[t].tag for t in classification.topic_ids)
    merged = list(manual)
    seen = {unicodedata.normalize("NFKC", t).casefold().lstrip("#") for t in manual}
    for tag in generated:
        if tag not in seen:
            merged.append(tag)
            seen.add(tag)
    header[start:stop] = ["tags: " + json.dumps(merged, ensure_ascii=False) + newline]
    if include_summary:
        header.append(SUMMARY_FIELD + ": " + json.dumps(classification.summary, ensure_ascii=False) + newline)
    return (bom + "---" + newline + "".join(header) + close + body).encode("utf-8")
