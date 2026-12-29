"""Typed media adapters around the extracted native caption and Whisper functions."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import lru_cache
import errno
import json
import math
import os
from pathlib import Path, PurePath
import re
import stat
import subprocess
import tempfile
import wave

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, read_regular
from docsrc.core.manual_media import configured as manual_media, manual_audio_seconds
from docsrc.core.models import AcquisitionRequest, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, fingerprint
from .cookies import CookieAccessError, CookieMissingError, cookie_directory, read_cookie_snapshot
from .documents import subtitles, _timestamp
from .media_native import (
    CAPTION_LANGUAGE, NoCaptionTrack, YouTubeAcquisitionError, YouTubeOutputLimit, canonical_video_url,
    choose_caption, download_caption, download_audio, require_completed_video, transcribe_file, video_id, youtube_metadata,
)
from .native_io import NativeOutputLimit, NativeProcessError, bounded_stdout, conversion_budget, require, sha256_file
from .network import configured_mib
from .progress import report
from .render import markdown_text

# Extension dispatch uses the original ingestor's format sets. Force the
# corresponding demuxer instead of interpreting an arbitrary playlist/URL.
MEDIA_TYPES = {
    ".mp3": "audio/mpeg", ".mpga": "audio/mpeg", ".mp2": "audio/mpeg",
    ".m4a": "audio/mp4", ".wav": "audio/wav", ".flac": "audio/flac",
    ".aac": "audio/aac", ".ogg": "audio/ogg", ".opus": "audio/opus",
    ".aiff": "audio/aiff", ".aif": "audio/aiff", ".caf": "audio/x-caf",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".webm": "video/webm", ".avi": "video/x-msvideo",
}
DEMUXERS = {
    ".mp3": "mp3", ".mpga": "mp3", ".mp2": "mp3",
    ".m4a": "mov", ".mp4": "mov", ".m4v": "mov", ".mov": "mov",
    ".wav": "wav", ".flac": "flac", ".aac": "aac",
    ".ogg": "ogg", ".opus": "ogg", ".aiff": "aiff", ".aif": "aiff",
    ".caf": "caf", ".mkv": "matroska", ".webm": "matroska", ".avi": "avi",
}
MAX_CAPTION_BYTES = 8 * 1024 * 1024
DEFAULT_YOUTUBE_METADATA_BYTES = 32 * 1024 * 1024
YOUTUBE_METADATA_LIMIT_ENV = "DOCSRC_YOUTUBE_METADATA_MAX_MIB"
MAX_YOUTUBE_COOKIE_BYTES = 1024 * 1024
YOUTUBE_COOKIES_ENV = "DOCSRC_YOUTUBE_COOKIES_FILE"
MAX_AUDIO_SECONDS = 3600
SAMPLE_RATE = 16000


def caption_language(request: AcquisitionRequest) -> str:
    language = request.language or "en"
    if not CAPTION_LANGUAGE.fullmatch(language):
        raise ValueError("YouTube requires a caption language code such as en or en-US")
    return language


def supplied_captions(request: AcquisitionRequest) -> tuple[Artifact, ...]:
    tracks = tuple(a for a in request.evidence if a.role == "caption")
    if any(a.name not in {"creator.vtt", "automatic.vtt"} or a.media_type != "text/vtt"
           or len(a.data) > MAX_CAPTION_BYTES for a in tracks):
        raise ValueError("supplied captions must be creator.vtt or automatic.vtt WebVTT artifacts")
    if tracks and request.language is None:
        raise ValueError("supplied captions require an explicit language")
    return tracks


def _json_artifact(name: str, role: str, value: dict) -> Artifact:
    return Artifact(role, name, "application/json",
                    json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def _safe_metadata(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()).encode()[:limit].decode("utf-8", "ignore").strip() or None


def _caption_text(asset: Artifact, language: str) -> tuple[str, str | None]:
    # Use exactly the existing WebVTT timing, validation and rolling-caption
    # cleanup; do not introduce another caption normalizer.
    first_lines = asset.data.decode("utf-8-sig").replace("\r\n", "\n").split("\n\n", 1)[0]
    match = re.search(r"(?im)^Language:\s*(\S+)\s*$", first_lines)
    declared = match[1] if match else None
    if declared and (not CAPTION_LANGUAGE.fullmatch(declared)
                     or declared.split("-", 1)[0].casefold() != language.split("-", 1)[0].casefold()):
        raise ValueError("caption language differs from the selected track")
    return subtitles(asset).markdown.decode(), declared


def _youtube_diagnostic(path: Path) -> str:
    """Inspect bounded native diagnostics in memory; never persist raw stderr."""
    try:
        return "\n".join(line.lower() for line in
            read_regular(path, 256 * 1024).decode("utf-8", "replace").splitlines()
            if line.lstrip().startswith(("ERROR:", "WARNING:", "yt-dlp: error:")))
    except (OSError, CoreError, ValueError):
        return ""


def _youtube_auth_blocked(diagnostic: str) -> bool:
    return "sign in to confirm" in diagnostic or "not a bot" in diagnostic


class _CaptionDownloadFailed(YouTubeAcquisitionError):
    """A failed subtitle transfer after a successful video identity check."""

    def __init__(self, issue: str):
        self.issue = issue
        super().__init__(f"{issue} Retry later.")


def _youtube_rate_limited(diagnostic: str) -> bool:
    return "http error 429" in diagnostic or "too many requests" in diagnostic


def _youtube_auth_error(authenticated: bool, completed_only: bool) -> YouTubeAcquisitionError:
    if authenticated:
        detail = "YouTube rejected the configured session or requires additional verification. Refresh the local YouTube cookie file and retry."
    elif completed_only:
        detail = "YouTube requires sign-in or bot verification. Save a YouTube-only Netscape-format cookie file at cookies/youtube.com/youtube.com.cookie in the Docsrc server state directory (directories 0700, file 0600, service user owner), or retry later. DOCSRC_YOUTUBE_COOKIES_FILE optionally overrides this path."
    else:
        detail = "YouTube requires sign-in or bot verification. Public retrieval is blocked; supply authorized captions or retry later."
    return YouTubeAcquisitionError(detail, authentication_required=True)


def validate_youtube_cookies(raw: bytes) -> None:
    lines = raw.decode("utf-8").splitlines()
    if not lines or lines[0] not in ("# Netscape HTTP Cookie File", "# HTTP Cookie File"):
        raise CookieAccessError("Expected a Netscape-format cookie file (first line: # Netscape HTTP Cookie File).")
    count = 0
    for line in lines[1:]:
        if line.startswith("#HttpOnly_"):
            line = line.removeprefix("#HttpOnly_")
        elif not line.strip() or line.startswith("#"):
            continue
        fields = line.split("\t")
        domain = fields[0].casefold().removeprefix(".")
        if len(fields) != 7 or not (domain == "youtube.com" or domain.endswith(".youtube.com")):
            raise CookieAccessError("The file contains a malformed row or non-YouTube cookie. Export only YouTube cookies in Netscape format.")
        count += 1
    if not count:
        raise CookieAccessError("The file contains no YouTube cookies.")


def youtube_cookie_snapshot(state: Path | None) -> tuple[bytes, os.stat_result]:
    configured = os.environ.get(YOUTUBE_COOKIES_ENV)
    if configured is not None:
        raw, info = read_cookie_snapshot(Path(configured), MAX_YOUTUBE_COOKIE_BYTES)
    else:
        with cookie_directory("youtube.com", state=state) as directory:
            raw, info = read_cookie_snapshot("youtube.com.cookie", MAX_YOUTUBE_COOKIE_BYTES, directory=directory)
    validate_youtube_cookies(raw)
    return raw, info


def _youtube_cookie_copy(scratch: Path, *, installation_state: Path | None = None) -> Path | None:
    """A private default file opts in, or an explicit host-only override."""
    configured = os.environ.get(YOUTUBE_COOKIES_ENV)
    if configured == "":
        return None
    try:
        try:
            raw, _ = youtube_cookie_snapshot(installation_state)
        except FileNotFoundError:
            if configured is not None:
                raise
            return None  # No default file, continue public-only.
        # yt-dlp can rewrite its cookie jar. Never pass the operator's file
        # directly, or carry updated cookies into the corpus or another job.
        target = scratch / "youtube.cookies"
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(raw)
        return target
    except (CookieAccessError,CookieMissingError) as exc:
        location = ("the DOCSRC_YOUTUBE_COOKIES_FILE override" if configured is not None
                    else "cookies/youtube.com/youtube.com.cookie in the selected Docsrc state directory")
        raise YouTubeAcquisitionError(
            f"Invalid local YouTube cookie file. {exc} Check {location}, then retry.",
            authentication_required=True) from None
    except (OSError, ValueError, CoreError):
        raise YouTubeAcquisitionError(
            "Invalid local YouTube cookie file. Save a readable, private (0600), owner-owned YouTube-only "
            "Netscape-format file at cookies/youtube.com/youtube.com.cookie in the selected Docsrc state "
            "directory or at the absolute DOCSRC_YOUTUBE_COOKIES_FILE override, then retry.",
            authentication_required=True) from None


def youtube(request: AcquisitionRequest, *, installation_state: Path | None = None) -> DocumentPacket:
    assert request.locator is not None
    report("captions")
    sid = video_id(request.locator)
    origin = canonical_video_url(request.locator)
    language = caption_language(request)
    tracks = supplied_captions(request)
    metadata: dict = {}
    if tracks:
        # Supplied evidence is attributed to the authorized submitter, not
        # represented as independently verified provider retrieval.
        supplied = {a.name: a for a in tracks}
        kind = "manual" if "creator.vtt" in supplied else "auto"
        track = supplied["creator.vtt" if kind == "manual" else "automatic.vtt"]
        actual_language = language
        provenance = "supplied"
        body, declared_language = _caption_text(track, actual_language)
    else:
        try:
            require("yt-dlp", "Install current yt-dlp for public caption retrieval.")
        except CoreError as exc:
            raise YouTubeAcquisitionError("yt-dlp is not available to the service. Install or update yt-dlp and retry.") from exc
        try:
            metadata_limit = configured_mib(YOUTUBE_METADATA_LIMIT_ENV, DEFAULT_YOUTUBE_METADATA_BYTES)
        except ValueError as exc:
            raise YouTubeAcquisitionError(f"Set {YOUTUBE_METADATA_LIMIT_ENV} to a positive whole number of MiB in the "
                                          "Docsrc server environment, restart the service, and retry.") from exc
        with tempfile.TemporaryDirectory(prefix="docsrc-captions-") as folder, conversion_budget(180):
            scratch = Path(folder)
            last_diagnostic = ""
            # Scope credentials to recurring, completed-upload acquisitions.
            # Manual URL captures, channel lookups, X and audio stay public-only.
            cookies = _youtube_cookie_copy(scratch, installation_state=installation_state) if request.youtube_completed_only else None

            def runner(argv: list[str], *, capture: bool = False):
                nonlocal last_diagnostic
                # No download of executable plugins or video/audio. The
                # original yt-dlp implementation receives only the canonical ID.
                fetching_metadata = "--dump-single-json" in argv
                phase = "video metadata" if fetching_metadata else "caption download"
                diagnostic = scratch / "yt-dlp.stderr"
                if cookies is not None:
                    index = argv.index("--no-cookies")
                    argv = [*argv[:index], "--cookies", str(cookies), *argv[index + 1:]]
                try:
                    data = bounded_stdout(argv, timeout=90, limit=metadata_limit if fetching_metadata else MAX_CAPTION_BYTES,
                                          env=dict(os.environ, YTDLP_NO_PLUGINS="1"),
                                          cwd=scratch, watch_directory=scratch, file_budget=MAX_CAPTION_BYTES,
                                          stderr_path=diagnostic)
                    last_diagnostic = _youtube_diagnostic(diagnostic)
                    # With ignore-no-formats-error, a blocked subtitle request
                    # can return zero without having downloaded any captions.
                    if not fetching_metadata and not any(scratch.glob("*.vtt")):
                        if _youtube_auth_blocked(last_diagnostic):
                            raise _youtube_auth_error(cookies is not None, request.youtube_completed_only)
                        if _youtube_rate_limited(last_diagnostic):
                            raise _CaptionDownloadFailed("YouTube caption download failed (HTTP 429).")
                except NativeOutputLimit as exc:
                    size = exc.limit_bytes
                    limit = f"{size // 1024**2} MiB" if size >= 1024**2 else f"{size // 1024} KiB"
                    output = {"stdout":"output", "diagnostics":"diagnostics", "scratch":"temporary files"}[exc.output]
                    if fetching_metadata and exc.output == "stdout":
                        next_action = (f"Increase {YOUTUBE_METADATA_LIMIT_ENV} above {size // 1024**2} in the Docsrc server "
                                       "environment, restart the service, then use Poll now on this channel.")
                    else:
                        next_action = "Update yt-dlp on the Docsrc server, then use Poll now on this channel."
                    raise YouTubeOutputLimit(f"yt-dlp {phase} {output} exceeded the {limit} limit.",
                                             step=phase.capitalize(), video_id=sid, next_action=next_action) from exc
                except NativeProcessError as exc:
                    stderr = _youtube_diagnostic(diagnostic)
                    fatal = "\n".join(line for line in stderr.splitlines()
                                      if line.lstrip().startswith(("error:", "yt-dlp: error:")))
                    unavailable = any(message in fatal for message in (
                        "private video", "this video has been removed", "this video is no longer available"))
                    if unavailable:
                        reason = "The video is private or has been removed."
                    elif _youtube_auth_blocked(stderr):
                        raise _youtube_auth_error(cookies is not None, request.youtube_completed_only) from exc
                    elif "no such option" in stderr or "unrecognized arguments" in stderr:
                        reason = "The installed yt-dlp does not support the required options. Update yt-dlp."
                    elif _youtube_rate_limited(stderr):
                        if fetching_metadata:
                            raise YouTubeAcquisitionError("YouTube video metadata failed (HTTP 429). Retry later.") from exc
                        raise _CaptionDownloadFailed("YouTube caption download failed (HTTP 429).") from exc
                    elif not fetching_metadata and "unable to download video subtitles" in stderr:
                        raise _CaptionDownloadFailed("YouTube caption download failed.") from exc
                    else:
                        reason = f"yt-dlp exited with status {exc.exit_status}. Check that it is current and retry."
                    raise YouTubeAcquisitionError(f"YouTube {phase} failed. {reason}",
                                                  item_unavailable=unavailable) from exc
                except TimeoutError as exc:
                    if fetching_metadata:
                        raise YouTubeAcquisitionError("YouTube video metadata timed out. Retry later.") from exc
                    raise _CaptionDownloadFailed("YouTube caption download timed out.") from exc
                finally:
                    diagnostic.unlink(missing_ok=True)
                return subprocess.CompletedProcess(argv, 0, data.decode("utf-8") if capture else None, "")

            metadata = youtube_metadata(origin, runner=runner, completed_only=request.youtube_completed_only)
            selected = choose_caption(metadata, language)
            # yt-dlp may warn that a player request was blocked but succeed
            # with another response. Only fail when the resulting metadata
            # is insufficient for the requested caption acquisition.
            confirmed = metadata.get("live_status") in ("not_live", "was_live") and metadata.get("is_live") is not True
            if _youtube_auth_blocked(last_diagnostic) and (selected is None or request.youtube_completed_only and not confirmed):
                raise _youtube_auth_error(cookies is not None, request.youtube_completed_only)
            if request.youtube_completed_only:
                require_completed_video(metadata)
            if cookies is not None and metadata.get("availability") != "public":
                # The cookie opt-in is for public uploads whose anonymous
                # retrieval was blocked, not for private or paid content.
                raise YouTubeAcquisitionError("Authenticated YouTube retrieval requires confirmed public video availability.",
                                              item_unavailable=metadata.get("availability") in ("private", "premium_only", "subscriber_only", "needs_auth", "unlisted"))
            # Only manual, opted-in captures may move from subtitles to media.
            # Never retry a failed metadata, authentication or integrity check as audio.
            fallback = (request.youtube_audio_fallback and not request.youtube_completed_only
                        and metadata.get("availability") in (None, "public")
                        and metadata.get("live_status") in (None, "not_live", "was_live")
                        and not metadata.get("is_live"))
            caption_issue = None
            if selected is not None:
                kind, actual_language = selected
                try:
                    path = download_caption(origin, selected, scratch, runner=runner, completed_only=request.youtube_completed_only,
                                            public_only=cookies is not None)
                    raw = read_regular(path, MAX_CAPTION_BYTES)
                    if not raw.strip():
                        raise _CaptionDownloadFailed("YouTube returned empty captions.")
                except (_CaptionDownloadFailed, NoCaptionTrack) as exc:
                    if not fallback:
                        raise
                    caption_issue = exc.issue if isinstance(exc, _CaptionDownloadFailed) else "YouTube returned no captions."
                    selected = None
        if selected is None:
            if fallback:
                report("caption_warning")
                try:
                    return _youtube_audio(request, metadata, caption_issue)
                except (YouTubeAcquisitionError, TranscriptionFailure) as exc:
                    if isinstance(exc, YouTubeAcquisitionError) and exc.authentication_required:
                        raise
                    detail = exc.diagnostic() if isinstance(exc, TranscriptionFailure) else str(exc)
                    raise YouTubeAcquisitionError(f"{caption_issue or 'No matching captions.'} {detail}") from exc
            if request.youtube_completed_only:
                raise NoCaptionTrack("no matching YouTube captions are available yet")
            if request.youtube_audio_fallback:
                raise YouTubeAcquisitionError("Local transcription requires a public, finished YouTube video.")
            raise NoCaptionTrack("no matching YouTube captions; audio was not downloaded (enable --youtube-audio-fallback explicitly)")
        track = Artifact("caption", "creator.vtt" if kind == "manual" else "automatic.vtt", "text/vtt", raw)
        tracks = (track,)
        provenance = "retrieved"
        body, declared_language = _caption_text(track, actual_language)
    title = _safe_metadata(metadata.get("title"), 4096) or f"YouTube video {sid}"
    channel = _safe_metadata(metadata.get("channel") or metadata.get("uploader"), 512)
    upload_date = metadata.get("upload_date")
    try:
        published = datetime.strptime(upload_date, "%Y%m%d").date().isoformat() if isinstance(upload_date, str) else None
    except ValueError:
        published = None
    kind_label = "creator" if kind == "manual" else "automatic"
    info = _json_artifact("caption-info.json", "provenance", {
        "video_id": sid, "source_url": origin, "track_kind": kind_label,
        "requested_language": language, "language": actual_language, "declared_language": declared_language,
        "origin": provenance,
        "selected_caption": track.name, "selected_sha256": track.digest,
        "title": title, "channel": channel, "published_at": published,
    })
    heading = (f"**Caption track:** {kind_label} ({markdown_text(actual_language)}), {provenance}.\n\n"
               "Transcript of the available caption track; video/audio was not downloaded or analyzed.\n\n"
               f"[Original WebVTT](docsrc-asset:{track.digest}) · [View source]({origin})\n\n")
    return DocumentPacket(DocumentIdentity("youtube_video", sid),
                          DocumentMetadata(title, source_url=origin, authors=(channel,) if channel else (),
                                           published_at=published),
                          (heading + body).encode(), (*tracks, info), "transcript",
                          Provenance("native-youtube-captions", datetime.now(timezone.utc),
                                     f"{provenance}; {kind_label}; language={actual_language}"))


def _youtube_audio(request: AcquisitionRequest, metadata: dict, caption_issue: str | None) -> DocumentPacket:
    """Use a fresh media budget after the caption worker and scratch directory close."""
    assert request.locator is not None
    origin = canonical_video_url(request.locator)
    sid = video_id(origin)
    duration = metadata.get("duration")
    max_seconds = manual_audio_seconds() if request.large_media_override else MAX_AUDIO_SECONDS
    hint = ("Check Settings → Acquisition." if request.large_media_override
            else "Enable “Allow larger media for this capture” and retry.")
    if isinstance(duration, (int, float)) and duration > max_seconds:
        raise YouTubeAcquisitionError(f"Audio exceeds the {max_seconds // 60}-minute transcription limit. {hint}")
    try:
        require("mlx_whisper", "Install mlx-whisper for local YouTube audio fallback.")
        require("ffmpeg", "Install FFmpeg for local YouTube audio fallback.")
        require("ffprobe", "Install FFmpeg for local YouTube audio fallback.")
    except CoreError as exc:
        raise YouTubeAcquisitionError("Local transcription requires MLX Whisper, FFmpeg and FFprobe on the server.") from exc
    with _transcription_step("model_failed"):
        local_model(request.transcription_model)
    max_bytes = MAX_ARTIFACT_BYTES
    if request.large_media_override:
        max_bytes = manual_media().effective()["download_bytes"]
    with tempfile.TemporaryDirectory(prefix="docsrc-youtube-audio-") as folder, conversion_budget(900):
        scratch = Path(folder)
        diagnostic = scratch / "yt-dlp.stderr"
        def runner(argv: list[str], *, capture: bool = False):
            data = bounded_stdout(argv, timeout=900, limit=MAX_CAPTION_BYTES,
                                  env=dict(os.environ, YTDLP_NO_PLUGINS="1"),
                                  cwd=scratch, watch_directory=scratch, file_budget=max_bytes, stderr_path=diagnostic)
            return subprocess.CompletedProcess(argv, 0, data.decode("utf-8", "replace") if capture else None, "")
        try:
            report("media")
            path = download_audio(origin, scratch, max_bytes, runner=runner, allow_video=request.large_media_override)
        except NativeOutputLimit as exc:
            if exc.output != "scratch":
                raise YouTubeAcquisitionError("YouTube media retrieval exceeded the tool output limit.") from exc
            raise YouTubeAcquisitionError(f"Media exceeded the {max_bytes // 1024**2} MiB download limit. {hint}") from exc
        except YouTubeAcquisitionError as exc:
            raise YouTubeAcquisitionError(f"{exc} {hint}") from exc
        except TimeoutError as exc:
            raise YouTubeAcquisitionError("Media download timed out. Retry later.") from exc
        except NativeProcessError as exc:
            stderr = _youtube_diagnostic(diagnostic)
            if _youtube_auth_blocked(stderr):
                raise _youtube_auth_error(False, False) from exc
            if "requested format is not available" in stderr:
                raise YouTubeAcquisitionError(
                    f"No compatible stream found within {max_bytes // 1024**2} MiB. {hint}"
                ) from exc
            raise YouTubeAcquisitionError("The media download failed. Retry later.") from exc
        media = {".m4a": "audio/mp4", ".webm": "audio/webm", ".mp4": "video/mp4"}[path.suffix]
        original = Artifact("original", path.name, media, read_regular(path, max_bytes))
    profile = media.split("/")[0]
    local = AcquisitionRequest(profile=profile, file=original,
                               language=caption_language(request).split("-")[0],
                               transcription_model=request.transcription_model,
                               continuous_context=request.continuous_context)
    packet = transcribe(local, profile, max_seconds=max_seconds)
    title = _safe_metadata(metadata.get("title"), 4096) or f"YouTube video {sid}"
    channel = _safe_metadata(metadata.get("channel") or metadata.get("uploader"), 512)
    upload_date = metadata.get("upload_date")
    try:
        published = datetime.strptime(upload_date, "%Y%m%d").date().isoformat() if isinstance(upload_date, str) else None
    except ValueError:
        published = None
    caption_status = caption_issue or f"No matching {markdown_text(caption_language(request))} caption track."
    stream = "Audio from the downloaded video" if profile == "video" else "Audio-only stream"
    header = (f"**YouTube audio fallback:** {caption_status} "
              f"{stream} transcribed locally. No visual analysis. [View source]({origin})\n\n")
    info = _json_artifact("youtube-audio-info.json", "provenance", {
        "video_id": sid, "source_url": origin,
        "reason": "caption_download_failed" if caption_issue else "no_matching_caption_track",
        "requested_caption_language": caption_language(request), f"{profile}_sha256": original.digest,
        "title": title, "channel": channel, "published_at": published,
    })
    return replace(packet, identity=DocumentIdentity("youtube_video", sid),
                   metadata=DocumentMetadata(title, source_url=origin, authors=(channel,) if channel else (),
                                             published_at=published),
                   markdown=header.encode() + packet.markdown,
                   assets=(*packet.assets, info),
                   provenance=Provenance("native-youtube-whisper", datetime.now(timezone.utc),
                                         packet.provenance.detail))


@dataclass(frozen=True)
class LocalModel:
    path: Path
    name: str
    revision: str


def _signature(path: Path) -> tuple[int, int, int, int, int]:
    status = path.stat()
    if not stat.S_ISREG(status.st_mode) or status.st_size == 0:
        raise CoreError("configured local model has invalid files")
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


@lru_cache(maxsize=8)
def _model_digest(files: tuple[tuple[Path, tuple[int, ...]], ...]) -> str:
    # Hash actual weights once per process/unchanged stat signature, not merely
    # their directory name. No model bytes are copied into the library.
    items = []
    for path, before in files:
        digest = sha256_file(path)
        if _signature(path) != before:
            raise CoreError("configured model changed while reading")
        items.append({"name": path.name, "sha256": digest})
    return fingerprint(items)


def _model_files(requested: str | None = None, *, prepare: bool):
    """Validate the same inventory for read-only diagnostics and transcription."""
    location = os.environ.get("DOCSRC_WHISPER_MODEL")
    if location:
        path = Path(location).expanduser()
    else:
        from .model_download import DEFAULT_MODEL, default_model_path, ensure_default_model
        if requested is not None and requested != DEFAULT_MODEL:
            raise CoreError("requested transcription model is not configured")
        path = ensure_default_model() if prepare else default_model_path()
        if path.is_symlink():
            raise CoreError("unsafe default model cache path")
        default_name = DEFAULT_MODEL
    if not path.is_absolute() or not path.is_dir():
        raise CoreError("Whisper model must be an existing absolute local directory; use doc model prepare for the default")
    path = path.resolve()
    name = (os.environ.get("DOCSRC_WHISPER_MODEL_ID") or path.name) if location else default_name
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
        raise CoreError("configure a valid DOCSRC_WHISPER_MODEL_ID")
    if requested is not None and requested != name:
        raise CoreError("requested transcription model is not configured")
    config = path / "config.json"
    weights = sorted(p for p in path.iterdir() if p.suffix in {".safetensors", ".npz"})
    if not config.is_file() or not weights or len(weights) > 32:
        raise CoreError("configured Whisper model is missing local configuration or weights")
    try:
        files = tuple((p, _signature(p)) for p in (config, *weights))
        if files[0][1][2] > 1024 * 1024 or sum(sig[2] for _, sig in files) > 16 * 1024**3:
            raise CoreError("configured model exceeds local verification budget")
        return path, name, files
    except OSError as exc:
        raise CoreError("configured local model is not readable") from exc


def check_model_files() -> None:
    """No inference, model downloads or multi-gigabyte hashes on dashboard reads."""
    from .model_download import WEIGHT_BYTES
    _, _, files = _model_files(prepare=False)
    if not isinstance(json.loads(read_regular(files[0][0], 1024**2)), dict):
        raise CoreError("invalid Whisper configuration")
    if not os.environ.get("DOCSRC_WHISPER_MODEL") and (len(files) != 2 or files[1][1][2] != WEIGHT_BYTES):
        raise CoreError("incomplete default Whisper model")
    for weight, _ in files[1:]:
        with weight.open("rb") as stream:
            stream.read(1)


def local_model(requested: str | None = None) -> LocalModel:
    path, name, files = _model_files(requested, prepare=True)
    try:
        revision = _model_digest(files)
    except OSError as exc:
        raise CoreError("configured local model is not readable") from exc
    return LocalModel(path, name, revision)


def transcription_language(request: AcquisitionRequest) -> str:
    language = request.language or "auto"
    if language.lower() in {"none", "auto"}:
        return "auto"
    # Preserve original CLI's code or English language-name choice.
    if re.fullmatch(r"[A-Za-z]{2,3}", language):
        return language.lower()
    if re.fullmatch(r"[A-Za-z]+(?: [A-Za-z]+){0,2}", language):
        return language.title()
    raise ValueError("Whisper language must be auto, a language code or a language name")


TRANSCRIPTION_DETAILS = {
    "whisper_failed": "MLX Whisper could not start or produce a transcript. Check server tools on Overview.",
    "model_failed": "Whisper model unavailable or invalid. Check the model on Overview.",
    "ffprobe_failed": "FFprobe could not inspect the video. Check FFmpeg on Overview.",
    "decode_failed": "FFmpeg could not decode the audio. Check the media and server tools on Overview.",
    "no_audio": "The downloaded video contains no audio track.",
    "duration_limit": "Audio exceeds the transcription limit. Check Settings → Acquisition.",
    "no_speech": "Whisper found no readable speech.",
    "invalid_transcript": "Whisper output was invalid. See Operations → Capture diagnostics.",
    "transcription_timeout": "Local transcription timed out. Check server load and retry.",
    "transcription_disk_full": "Local transcription ran out of disk space. Free temporary storage on the server.",
    "transcription_output_limit": "Local transcription exceeded the server output budget.",
    "transcription_failed": "Local transcription failed. Check Whisper and FFmpeg on the server.",
}


class TranscriptionFailure(CoreError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)

    def diagnostic(self) -> str:
        # Validation errors contain only our own schema descriptions and positions.
        # Native exceptions may contain private paths, tool output or model names.
        detail = str(self) if self.code == "invalid_transcript" else TRANSCRIPTION_DETAILS[self.code]
        if isinstance(self.__cause__, NativeProcessError):
            detail += f" Tool exit status {self.__cause__.exit_status}."
        return detail


@contextmanager
def _transcription_step(code: str):
    """Keep the failed stage for browser diagnostics without exposing native output."""
    try:
        yield
    except TranscriptionFailure:
        raise
    except (CoreError, ValueError, OSError) as exc:
        if isinstance(exc, TimeoutError):
            code = "transcription_timeout"
        elif isinstance(exc, NativeOutputLimit):
            code = "transcription_output_limit"
        elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            code = "transcription_disk_full"
        raise TranscriptionFailure(code, str(exc) if isinstance(exc, CoreError) else "Local transcription failed") from exc


def _decode_audio(source: Path, target: Path, profile: str, *, max_seconds: int = MAX_AUDIO_SECONDS) -> float:
    """Validate the original container and decode only its first audio track."""
    with _transcription_step("ffprobe_failed"):
        require("ffprobe", "Install FFmpeg for local media validation.")
    require("ffmpeg", "Install FFmpeg for local audio extraction.")
    demuxer = DEMUXERS[source.suffix.lower()]
    options = ["-protocol_whitelist", "file,pipe", "-f", demuxer]
    if demuxer == "mov":
        options += ["-enable_drefs", "0", "-use_absolute_path", "0"]
    with _transcription_step("ffprobe_failed"):
        result = json.loads(bounded_stdout([
            "ffprobe", "-v", "error", *options, "-i", str(source),
            "-show_entries", "format=duration:stream=index,codec_type,duration", "-of", "json",
        ], timeout=30, limit=1024*1024))
        if not isinstance(result, dict):
            raise CoreError("invalid media stream inventory")
    streams = result.get("streams")
    if not isinstance(streams, list) or len(streams) > 64 or any(not isinstance(s, dict) for s in streams):
        raise CoreError("invalid or excessive media stream inventory")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if audio is None:
        raise TranscriptionFailure("no_audio", "media contains no audio track")
    if profile == "video" and not any(s.get("codec_type") == "video" for s in streams):
        raise CoreError("video profile requires a video stream; use the audio profile for audio-only containers")
    fmt = result.get("format") or {}
    duration = None
    for value in (audio.get("duration"), fmt.get("duration") if isinstance(fmt, dict) else None):
        try:
            candidate = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(candidate) and candidate > 0:
            duration = candidate
            break
    if duration is None:
        raise CoreError("media duration is unavailable")
    if not math.isfinite(duration) or not 0 < duration <= max_seconds:
        raise TranscriptionFailure("duration_limit", f"media duration is invalid or exceeds the {max_seconds // 60}-minute transcription limit")
    wav_bytes = (max_seconds + 1) * SAMPLE_RATE * 2 + 65536
    bounded_stdout([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", *options, "-i", str(source),
        "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-c:a", "pcm_s16le", "-f", "wav", "-t", str(max_seconds + 1),
        "-fs", str(wav_bytes), "-y", str(target),
    ], timeout=180, limit=1024*1024, watch_directory=source.parent,
       file_budget=source.stat().st_size + wav_bytes)
    try:
        with wave.open(str(target), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != SAMPLE_RATE:
                raise CoreError("invalid decoded audio format")
            frames = wav.getnframes()
    except (wave.Error, EOFError) as exc:
        raise CoreError("invalid decoded audio") from exc
    decoded = frames / SAMPLE_RATE
    if not 0 < decoded <= max_seconds or target.stat().st_size > wav_bytes:
        raise CoreError("decoded audio exceeds local transcription budget or is empty")
    return decoded


def _transcript_result(raw: bytes, duration: float) -> tuple[str, str | None, int, str | None]:
    """Validate the text separately from the reliability of model timestamps."""
    def invalid(problem: str):
        # Only controlled descriptions, counts and positions may reach a receipt.
        raise TranscriptionFailure("invalid_transcript", f"Whisper {problem}. Check mlx-whisper JSON output and retry.")

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        invalid(f"JSON is malformed at line {exc.lineno}, column {exc.colno}")
    except UnicodeDecodeError as exc:
        invalid(f"JSON has invalid encoding at byte {exc.start}")
    except (ValueError, RecursionError):
        invalid("JSON exceeds parser limits")
    if not isinstance(result, dict) or not isinstance(result.get("text"), str):
        invalid("JSON lacks a string text field")
    text = result["text"].strip()
    if not text:
        raise TranscriptionFailure("no_speech", "no readable speech recognized; nothing saved")
    if "\x00" in text or re.search(r"[\ud800-\udfff]", text):
        invalid("text contains a null character or invalid Unicode")
    segments = result.get("segments")
    if not isinstance(segments, list) or not segments:
        invalid("JSON lacks a nonempty segments array")
    if len(segments) > 20000:
        invalid(f"returned {len(segments)} segments, exceeding the 20000 segment limit")
    previous_start = -1.0
    warnings = 0
    first = ""
    for index, segment in enumerate(segments, 1):
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            invalid(f"segment {index} lacks a string text field")
        start, end = segment.get("start"), segment.get("end")
        for field, value in (("start", start), ("end", end)):
            if field not in segment:
                invalid(f"segment {index} is missing its {field} time")
            if type(value) not in (int, float):
                invalid(f"segment {index} has a nonnumeric {field} time")
            if not -float("inf") < value < float("inf") or (type(value) is int and value.bit_length() > 1023):
                invalid(f"segment {index} has a nonfinite or unrepresentable {field} time")
        # MLX timestamps describe model windows, including final-window padding.
        # Preserve exact evidence. Never silently clip, reorder or discard text.
        issue = None
        if start < 0 or end < start:
            issue = f"invalid interval {start:.3f}–{end:.3f}s"
        elif end > duration + 1:
            issue = f"ends at {end:.3f}s beyond decoded audio ({duration:.3f}s)"
        elif start < previous_start:
            issue = f"starts at {start:.3f}s before the previous start ({previous_start:.3f}s)"
        if issue:
            warnings += 1
            if not first:
                first = f"segment {index} of {len(segments)} {issue}"
        previous_start = start
    language = result.get("language")
    if language is not None and (not isinstance(language, str) or not re.fullmatch(r"[a-z]{2,3}", language)):
        invalid("language is not a two- or three-letter code")
    warning = (f"Whisper {first}. Check timing against the recording before quoting timestamps "
               f"({warnings} affected).") if warnings else None
    return text, language, len(segments), warning


def transcribe(request: AcquisitionRequest, profile: str, *, max_seconds: int = MAX_AUDIO_SECONDS) -> DocumentPacket:
    assert request.file is not None
    report("preparing_audio")
    original = request.file
    with _transcription_step("whisper_failed"):
        require("mlx_whisper", "Install mlx-whisper and provision a local model before transcription.")
    with _transcription_step("model_failed"):
        model = local_model(request.transcription_model)
    language = transcription_language(request)
    with tempfile.TemporaryDirectory(prefix="docsrc-transcribe-") as folder, conversion_budget(1800):
        scratch = Path(folder)
        source = scratch / ("input" + PurePath(original.name).suffix.lower())
        source.write_bytes(original.data)
        audio = scratch / "audio.wav"
        with _transcription_step("decode_failed"):
            duration = _decode_audio(source, audio, profile, max_seconds=max_seconds)
        env = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1")

        def runner(argv: list[str], *, capture: bool = False):
            output = bounded_stdout(argv, timeout=1800, limit=MAX_ARTIFACT_BYTES,
                                    env=env, cwd=scratch, watch_directory=scratch,
                                    file_budget=len(original.data) + MAX_ARTIFACT_BYTES + audio.stat().st_size)
            return subprocess.CompletedProcess(argv, 0, output.decode("utf-8", "replace") if capture else None, "")

        report("transcribing")
        with _transcription_step("whisper_failed"):
            path = transcribe_file(audio, scratch, model=str(model.path), language=language,
                                   continuous_context=request.continuous_context, runner=runner)
            raw = read_regular(path, MAX_ARTIFACT_BYTES)
        with _transcription_step("model_failed"):
            if local_model(request.transcription_model) != model:
                raise CoreError("configured model changed during transcription")
    text, detected, count, warning = _transcript_result(raw, duration)
    transcript = Artifact("transcript", "transcript.json", "application/json", raw)
    info = _json_artifact("transcript-info.json", "provenance", {
        "model": model.name, "model_revision": model.revision, "source_profile": profile,
        "requested_language": language, "detected_language": detected,
        "continuous_context": request.continuous_context, "audio_track": 0,
        **({"timing_warning": warning} if warning else {}),
        "decoded_duration_seconds": duration, "segments": count, "transcript_sha256": transcript.digest,
    })
    # Original prose remains readable; exact segment timing is in the JSON artifact.
    body = (f"**Local transcription:** {markdown_text(model.name)}; "
            f"language: {markdown_text(detected or 'unknown')} (requested {markdown_text(language)}).\n\n"
            f"Decoded first audio track, duration {_timestamp(duration)}. "
            + ("No visual analysis was performed.\n\n" if profile == "video" else "\n\n")
            + (f"> **Timing warning.** {warning}\n\n" if warning else "")
            + f"[Original media](docsrc-asset:{original.digest}) · [Timed transcript JSON](docsrc-asset:{transcript.digest})\n\n"
            + text + "\n")
    return DocumentPacket(DocumentIdentity("file", original.digest), DocumentMetadata(PurePath(original.name).stem),
                          body.encode(), (original, transcript, info), "transcript",
                          Provenance("native-mlx-whisper", datetime.now(timezone.utc),
                                     f"{profile}; {model.name}; revision={model.revision}; language={language}"))
