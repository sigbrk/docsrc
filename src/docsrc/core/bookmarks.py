"""Library bookmark writes and the private capture preference."""
from datetime import datetime, timezone
import sqlite3

from .models import Artifact


# A private observation carries the preference through staging and acquisition.
# Strip it when settling a Save or creating a forwarded copy.
BOOKMARK_ON_SAVE = Artifact("capture_preference", "bookmark-on-save.txt", "text/plain", b"true")


def mark_bookmark(db: sqlite3.Connection, collection: str, document: str) -> None:
    """Add a bookmark in the caller's transaction without changing its original time."""
    db.execute("INSERT OR IGNORE INTO library_bookmarks VALUES (?,?,?)",
               (collection, document, datetime.now(timezone.utc).isoformat(timespec="microseconds")))
