"""Shared visibility and non-content suppression fences."""
from __future__ import annotations

import sqlite3
from .commands import Conflict, CoreError, IntakeBlocked
from .models import DocumentIdentity, fingerprint


def identity_digest(identity: DocumentIdentity) -> str:
    return fingerprint({"namespace":identity.namespace,"external_id":identity.external_id})


def suppressed(db: sqlite3.Connection, collection: str, identities) -> bool:
    return any(db.execute("SELECT 1 FROM suppressed_identities WHERE collection=? AND digest=?",
                          (collection, identity_digest(identity))).fetchone() for identity in identities)


def _capture_follows_deletion(db: sqlite3.Connection, collection: str,
                              document_id: str, capture_at: str | None) -> bool:
    return capture_at is not None and db.execute(
        """SELECT 1 FROM deletion_operations WHERE collection=? AND document_id=?
           AND status='completed' AND completed_at<?""",(collection,document_id,capture_at)).fetchone() is not None


def require_identity(db: sqlite3.Connection, collection: str, identity: DocumentIdentity,
                     *, resave_of: str | None = None, capture_at: str | None = None) -> str | None:
    """Check the identity fence and return the deletion being readmitted, if any."""
    row=db.execute("SELECT deleted_document_id FROM suppressed_identities WHERE collection=? AND digest=?",
                   (collection,identity_digest(identity))).fetchone()
    deleted=row["deleted_document_id"] if row is not None else None
    if resave_of is not None:
        if deleted!=resave_of or not db.execute(
            "SELECT 1 FROM deletion_operations WHERE collection=? AND document_id=? AND status='completed'",
            (collection,resave_of)).fetchone():
            raise IntakeBlocked("Explicit re-save no longer matches a completed deletion. Submit a new Save to check the current Library item.")
    elif deleted is not None and not _capture_follows_deletion(db,collection,deleted,capture_at):
        raise IntakeBlocked("This source was deleted from the Library. Use a new Save to add it again.")
    return deleted


def request_revoked(db: sqlite3.Connection, actor: str, collection: str, request_id: str) -> bool:
    return db.execute("SELECT 1 FROM revoked_requests WHERE actor=? AND collection=? AND id=?",
                      (actor,collection,request_id)).fetchone() is not None


def require_request(db: sqlite3.Connection, actor: str, collection: str, request_id: str) -> None:
    if request_revoked(db,actor,collection,request_id):
        raise Conflict("request was revoked by source deletion")


def require_cache(db: sqlite3.Connection, collection: str, key: str | None,
                  *, resave_of: str | None = None, capture_at: str | None = None) -> bool:
    """Check the acquisition fence and indicate when cached results must be bypassed."""
    row=db.execute("SELECT deleted_document_id FROM suppressed_acquisitions WHERE collection=? AND cache_key=?",
                   (collection,key)).fetchone() if key is not None else None
    if row is not None:
        deleted=row["deleted_document_id"]
        if deleted!=resave_of and not _capture_follows_deletion(db,collection,deleted,capture_at):
            raise IntakeBlocked("This acquisition was deleted from the Library. Use a new Save to add it again.")
    return row is not None


def require_active(db: sqlite3.Connection, document_id: str, collection: str) -> None:
    row = db.execute("SELECT visibility FROM documents WHERE id=? AND collection=?",
                     (document_id,collection)).fetchone()
    if row is None or row["visibility"]!="active":
        raise CoreError("source unavailable or withdrawn")


def require_no_deletion(db: sqlite3.Connection, collection: str) -> None:
    if db.execute("SELECT 1 FROM deletion_operations WHERE collection=? AND status='pending'",
                  (collection,)).fetchone():
        raise IntakeBlocked("The collection has an unfinished deletion. Resume it before saving.")
