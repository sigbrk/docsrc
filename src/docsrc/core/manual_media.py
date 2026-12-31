"""Host-local policy for explicitly requested larger captures."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import tempfile

from pydantic import BaseModel, ConfigDict, Field

from .commands import CoreError, IntegrityError
from .filesystem import _configured_limit, fsync_dir, read_regular

MIB = 1024**2
# The writer copies its context into acquisition workers. Bind the path, never
# mutate process-wide environment variables or share limits across installations.
_path: ContextVar[Path | None] = ContextVar("manual_media_path", default=None)


@contextmanager
def installation_media(state: Path):
    token = _path.set(state / "manual-media.json")
    try:
        yield
    finally:
        _path.reset(token)


def attachment_budget(packet: int) -> int:
    # Leave room for the post, captions and provenance.
    return packet - min(8 * MIB, packet // 4)


class ManualMedia(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    tweet_title_chars: int = Field(default=100, ge=1, le=1024)
    media_mib: int = Field(ge=1, le=9_999_999_999)
    audio_minutes: int = Field(ge=1, le=999_999)

    def effective(self) -> dict[str, int]:
        budget = self.media_mib * MIB
        packet = min(budget, _configured_limit("DOCSRC_MAX_PACKET_MIB", None) or budget)
        artifact = min(packet, _configured_limit("DOCSRC_MAX_ARTIFACT_MIB", None) or packet)
        return {"packet_bytes": packet, "artifact_bytes": artifact,
                "download_bytes": min(artifact, attachment_budget(packet)), "audio_minutes": self.audio_minutes}

    def settings(self) -> dict:
        return {**self.model_dump(), "effective": self.effective()}

    def save(self) -> None:
        path = _path.get()
        if path is None:
            raise CoreError("Open an installation before changing manual media limits")
        self.effective()
        if os.path.lexists(path):
            configured()
        fd, name = tempfile.mkstemp(prefix=".manual-media-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(self.model_dump_json().encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            fsync_dir(path.parent)
        finally:
            Path(name).unlink(missing_ok=True)


def configured() -> ManualMedia:
    path = _path.get()
    if path is not None and os.path.lexists(path):
        try:
            return ManualMedia.model_validate_json(read_regular(path, 1024))
        except ValueError as exc:
            raise IntegrityError("Invalid manual media settings") from exc
    budget = _configured_limit("DOCSRC_MAX_MANUAL_MEDIA_MIB", 256 * MIB, allow_unlimited=False)
    assert budget is not None
    value = os.environ.get("DOCSRC_MAX_MANUAL_AUDIO_MINUTES", "120")
    if not value.isascii() or not value.isdecimal() or len(value) > 6 or int(value) < 1:
        raise CoreError("DOCSRC_MAX_MANUAL_AUDIO_MINUTES must be a positive whole number of minutes")
    return ManualMedia(media_mib=budget // MIB, audio_minutes=int(value))


def manual_audio_seconds() -> int:
    return configured().audio_minutes * 60
