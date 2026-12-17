"""Exact, resumable section ranges for long semantic source documents.

Ranges use character offsets into the verified, normalized indexing body.
No source text is persisted twice. Completed section summaries and topic
memberships are scoped to the exact source version and removed on invalidation.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import sqlite3

from .commands import Conflict, IntegrityError

MAX_SECTIONS = 256
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class Section:
    mode: str
    body_sha256: str
    total_chars: int
    start: int
    end: int

    def __post_init__(self) -> None:
        if (self.mode not in {"section", "final"}
                or not isinstance(self.body_sha256, str) or not _DIGEST.fullmatch(self.body_sha256)
                or any(type(v) is not int for v in (self.total_chars, self.start, self.end))
                or not 0 <= self.start <= self.end <= self.total_chars
                or not self.total_chars
                or (self.mode == "section" and self.start == self.end)
                or (self.mode == "final" and self.start != self.total_chars)):
            raise ValueError("invalid semantic section range")


def digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def progress(db: sqlite3.Connection, collection: str, document_id: str, version_id: str) -> list:
    rows = db.execute("""SELECT p.* FROM semantic_sections p JOIN semantic_jobs j
        ON (j.collection,j.id)=(p.collection,p.job_id)
        WHERE p.collection=? AND p.document_id=? AND p.version_id=? AND p.mode='section'
        AND j.state='succeeded' ORDER BY p.start_char""",
        (collection, document_id, version_id)).fetchall()
    if len(rows) > MAX_SECTIONS:
        raise IntegrityError("semantic section count exceeds limit")
    end = 0
    for row in rows:
        if (row["start_char"] != end or row["end_char"] <= end
                or row["end_char"] > row["total_chars"] or not row["summary"]
                or row["body_sha256"] != rows[0]["body_sha256"]
                or row["total_chars"] != rows[0]["total_chars"]):
            raise IntegrityError("semantic section progress is not contiguous")
        end = row["end_char"]
    return rows


def require_next(rows: list, section: Section) -> None:
    end = rows[-1]["end_char"] if rows else 0
    if (end != section.start or (rows and
            (rows[0]["body_sha256"], rows[0]["total_chars"]) != (section.body_sha256, section.total_chars))):
        raise Conflict("semantic section progress changed or body differs")
    if section.mode == "section" and len(rows) >= MAX_SECTIONS:
        raise Conflict("section count limit reached")
    if section.mode == "final" and (not rows or end != section.total_chars):
        raise Conflict("cannot summarize an incomplete source")


def memberships(db: sqlite3.Connection, collection: str, document_id: str, version_id: str) -> tuple[str, ...]:
    return tuple(r[0] for r in db.execute("""SELECT DISTINCT a.topic_id FROM semantic_section_topics a
        JOIN semantic_sections p ON (p.collection,p.job_id)=(a.collection,a.job_id)
        JOIN semantic_jobs j ON (j.collection,j.id)=(p.collection,p.job_id)
        WHERE p.collection=? AND p.document_id=? AND p.version_id=? AND p.mode='section'
        AND j.state='succeeded' ORDER BY a.topic_id""", (collection, document_id, version_id)))


def natural_end(body: str, start: int, upper: int) -> int:
    """Prefer a paragraph/line/word boundary near the end of a bounded span.

    Preserve every character, even when a single long paragraph must split.
    """
    if upper >= len(body):
        return len(body)
    floor = start + max(1, (upper - start) * 2 // 3)
    for delimiter in ("\n\n", "\n", " ", "\t"):
        at = body.rfind(delimiter, floor, upper)
        if at >= floor:
            return at + len(delimiter)
    return upper
