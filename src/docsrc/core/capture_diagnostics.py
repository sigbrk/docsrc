"""Installation-local capture history. Only the service writer publishes changes."""
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import tempfile

from .commands import CoreError
from .filesystem import fsync_dir, read_regular
from .models import fingerprint

logger = logging.getLogger(__name__)


def _path(state: Path, collection: str) -> Path:
    return state / ("capture-diagnostics-" + fingerprint(collection) + ".json")


def recent(state: Path, collection: str) -> list[dict]:
    path = _path(state, collection)
    if not os.path.lexists(path):
        return []
    try:
        rows = json.loads(read_regular(path, 1024 * 1024))
        if not isinstance(rows, list) or any(not isinstance(r, dict) or
                set(r) != {"at", "capture_id", "action", "outcome", "detail"} or
                not all(isinstance(v, str) for v in r.values()) for r in rows):
            raise ValueError("invalid capture history")
        return rows[:50]
    except (CoreError, ValueError, RecursionError) as exc:
        logger.error("Cannot read capture diagnostics (%s)", type(exc).__name__)
        return [dict(at="", capture_id="", action="Read diagnostics", outcome="Error",
                     detail="Capture history is unreadable. Check state directory permissions and disk health.")]


def record(state: Path, collection: str, cid: str, action: str, outcome: str, detail: str) -> None:
    """Accept only controlled summaries, never request fields or native stderr."""
    row = dict(at=datetime.now(timezone.utc).isoformat(), capture_id=cid, action=action,
               outcome=outcome, detail=detail[:2048])
    logger.warning("Capture %s %s %s %s", cid, action, outcome, row["detail"])
    rows = [row, *recent(state, collection)[:49]]
    try:
        with tempfile.NamedTemporaryFile(dir=state, delete=False) as stream:
            tmp = Path(stream.name)
            try:
                stream.write(json.dumps(rows, ensure_ascii=False).encode())
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(tmp, _path(state, collection))
                fsync_dir(state)
            finally:
                tmp.unlink(missing_ok=True)
    except OSError as exc:
        # A diagnostic write cannot turn a committed capture into a retry.
        logger.error("Cannot persist capture diagnostics (errno=%s)", exc.errno)
