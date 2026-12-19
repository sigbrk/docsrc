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


def require_identity(db: sqlite3.Connection, collection: str, identity: DocumentIdentity,
                     *, resave_of: str | None = None) -> None:
    row=db.execute("SELECT deleted_document_id FROM suppressed_identities WHERE collection=? AND digest=?",
                   (collection,identity_digest(identity))).fetchone()
    if resave_of is not None:
        if row is None or row["deleted_document_id"]!=resave_of or not db.execute(
            "SELECT 1 FROM deletion_operations WHERE collection=? AND document_id=? AND status='completed'",
            (collection,resave_of)).fetchone():
            raise Conflict("explicit re-save does not match a completed deletion and suppressed identity")
    elif row is not None:
        raise IntakeBlocked("This source was explicitly deleted from the Library. An owner must explicitly re-save it.")


def require_request(db: sqlite3.Connection, actor: str, collection: str, request_id: str) -> None:
    if db.execute("SELECT 1 FROM revoked_requests WHERE actor=? AND collection=? AND id=?",
                  (actor,collection,request_id)).fetchone():
        raise Conflict("request was revoked by source deletion")


def require_cache(db: sqlite3.Connection, collection: str, key: str | None,
                  *, resave_of: str | None = None) -> None:
    row=db.execute("SELECT deleted_document_id FROM suppressed_acquisitions WHERE collection=? AND cache_key=?",
                   (collection,key)).fetchone() if key is not None else None
    if row is not None and row["deleted_document_id"]!=resave_of:
        raise IntakeBlocked("This acquisition was explicitly deleted from the Library. An owner must explicitly re-save it.")


def require_active(db: sqlite3.Connection, document_id: str, collection: str) -> None:
    row = db.execute("SELECT visibility FROM documents WHERE id=? AND collection=?",
                     (document_id,collection)).fetchone()
    if row is None or row["visibility"]!="active":
        raise CoreError("source unavailable or withdrawn")


def require_no_deletion(db: sqlite3.Connection, collection: str) -> None:
    if db.execute("SELECT 1 FROM deletion_operations WHERE collection=? AND status='pending'",
                  (collection,)).fetchone():
        raise IntakeBlocked("The collection has an unfinished deletion. Resume it before saving.")
