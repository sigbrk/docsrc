"""Original caption selection, yt-dlp and MLX Whisper command boundaries."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
import re
from typing import Callable
from urllib.parse import parse_qs, unquote, urlsplit

from docsrc.core.commands import CoreError
from .native_io import bounded_stdout, require, run
from .author_urls import YOUTUBE_CHANNEL_ID, YOUTUBE_HOST, youtube_channel_locator
from .network import clean_url


AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg", ".opus", ".aiff", ".aif", ".caf", ".mpga", ".mp2"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi"}
AUDIO_COMMAND_EXTS = AUDIO_EXTS | VIDEO_EXTS
CAPTION_LANGUAGE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")

# Only validated canonical video/channel locators reach the trusted downloader. Ignore
# ambient configuration, cookies, proxies, plugins and remote executable components.
# Only the completed-upload adapter may substitute an explicitly configured,
# scratch-local YouTube cookie jar for --no-cookies.
YTDLP = (
    "yt-dlp", "--ignore-config", "--no-playlist", "--skip-download",
    "--no-cookies", "--no-cookies-from-browser", "--no-plugin-dirs",
    "--no-remote-components", "--no-cache-dir", "--proxy", "",
    # Use the native downloader's established retry/socket behavior;
    # the owning subprocess deadline and byte budget bound the whole call.
)


class NoCaptionTrack(ValueError):
    pass


class YouTubeAcquisitionError(CoreError):
    """Safe diagnostic for a failed native retrieval, not a library write."""
    def __init__(self, detail: str, *, item_unavailable: bool = False, authentication_required: bool = False):
        super().__init__(detail)
        self.item_unavailable = item_unavailable
        self.authentication_required = authentication_required


class YouTubeOutputLimit(YouTubeAcquisitionError):
    def __init__(self, detail: str, *, step: str, video_id: str, next_action: str):
        super().__init__(detail)
        self.step = step
        self.video_id = video_id
        self.next_action = next_action


class YouTubeReplayPending(CoreError):
    """The provider has not confirmed a finished broadcast."""


def require_completed_video(metadata: dict) -> None:
    status = metadata.get("live_status")
    if status in ("is_live", "is_upcoming", "post_live"):
        raise YouTubeReplayPending("waiting for YouTube to confirm a completed video or livestream replay")
    if status not in ("not_live", "was_live") or metadata.get("is_live") is True:
        # Unknown or contradictory metadata is not evidence of a livestream
        # still processing. In particular, yt-dlp may return partial metadata
        # when YouTube blocks public access and format errors are ignored.
        raise YouTubeAcquisitionError("YouTube did not report a confirmed completed upload; video metadata is incomplete.")


def resolve_youtube_channel(locator: str) -> tuple[str, dict]:
    """Resolve only public channel-level metadata; never enumerate or download videos."""
    target = youtube_channel_locator(locator)
    if YOUTUBE_CHANNEL_ID.fullmatch(target):
        return target, {}
    info = _youtube_channel_metadata(target)
    return info["channel_id"], _channel_profile(info)


def _youtube_channel_metadata(locator: str) -> dict:
    target = youtube_channel_locator(locator)
    expected = target if YOUTUBE_CHANNEL_ID.fullmatch(target) else None
    if expected:
        target = f"https://{YOUTUBE_HOST}/channel/{expected}"
    require("yt-dlp", "Install current yt-dlp to resolve YouTube channel URLs.")
    flags = [arg for arg in YTDLP if arg != "--no-playlist"]
    # The about tab exists even for livestream-only and empty channels.
    # Playlist index zero requests metadata without processing video entries.
    try:
        with tempfile.TemporaryDirectory(prefix="docsrc-channel-") as folder:
            scratch = Path(folder)
            raw = bounded_stdout([*flags, "--use-extractors", "youtube:tab",
                "--flat-playlist", "--playlist-items", "0", "--dump-single-json",
                "--no-warnings", "--", target + "/about"],
                timeout=30, limit=1024*1024, env=dict(os.environ, YTDLP_NO_PLUGINS="1"),
                cwd=scratch, watch_directory=scratch, file_budget=1024*1024)
        info = json.loads(raw)
        sid = info.get("channel_id") if isinstance(info, dict) else None
        if (not isinstance(sid, str) or not YOUTUBE_CHANNEL_ID.fullmatch(sid)
                or info.get("_type") != "playlist"):
            raise ValueError("missing verified channel metadata")
        canonical = info.get("channel_url")
        if (expected and sid != expected) or (canonical and youtube_channel_locator(canonical) != sid):
            raise ValueError("channel metadata identity mismatch")
        return info
    except (CoreError, OSError, ValueError, TypeError) as exc:
        raise CoreError("Could not resolve the YouTube channel URL. Retry or supply its UC channel ID.") from exc


def youtube_channel_profile(locator: str) -> dict:
    """Resolve verified presentation metadata without changing the native channel ID."""
    target = youtube_channel_locator(locator)
    if not YOUTUBE_CHANNEL_ID.fullmatch(target):
        raise ValueError("expected a canonical YouTube channel ID")
    return _channel_profile(_youtube_channel_metadata(target))


def _channel_profile(info: dict) -> dict:
    # The about playlist title can include a tab suffix. Prefer the channel field.
    title = next((v.strip()[:256] for v in (info.get("channel"), info.get("uploader"))
                  if isinstance(v, str) and v.strip()), "")
    handles = []
    for field in ("uploader_id", "uploader_url"):
        value = info.get(field)
        if not value:
            continue
        if field == "uploader_id":
            if not isinstance(value, str) or not value.startswith("@"):
                continue
            value = f"https://{YOUTUBE_HOST}/{value}"
        try:
            normalized = youtube_channel_locator(value)
        except ValueError:
            # Reject a malformed handle without losing the verified channel title.
            return {"display_name": title} if title else {}
        if normalized.startswith(f"https://{YOUTUBE_HOST}/@"):
            handles.append(normalized)
    if not handles or any(unquote(h).casefold() != unquote(handles[0]).casefold() for h in handles):
        return {"display_name": title} if title else {}
    return {"display_name": title or unquote(handles[0].rsplit("/", 1)[-1]), "profile_url": handles[0]}


def video_id(locator: str) -> str:
    url = urlsplit(clean_url(locator))
    if url.port not in (None, 443 if url.scheme == "https" else 80):
        raise ValueError("invalid video locator port")
    if url.hostname not in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "music.youtube.com",
        "www.youtube-nocookie.com",
    }:
        raise ValueError("invalid video locator")
    if url.hostname == "youtu.be":
        video = url.path.removeprefix("/")
    elif url.path == "/watch":
        video = parse_qs(url.query).get("v", [""])[0]
    elif url.path.startswith(("/embed/", "/shorts/", "/live/")):
        video = url.path.split("/")[-1]
    else:
        raise ValueError("invalid video locator")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        raise ValueError("invalid video locator")
    return video


def canonical_video_url(locator: str) -> str:
    return "https://www.youtube.com/watch?v=" + video_id(locator)


def choose_caption(meta: dict, language: str = "en") -> tuple[str, str] | None:
    for kind, field in (("manual", "subtitles"), ("auto", "automatic_captions")):
        tracks = meta.get(field) or {}
        if not isinstance(tracks, dict):
            raise ValueError("invalid caption track metadata")
        preferred = (language, language + "-orig")
        if language == "en":
            preferred = ("en", "en-US", "en-GB", "en-orig")
        for key in (*preferred, *tracks):
            if (isinstance(key, str) and CAPTION_LANGUAGE.fullmatch(key) and key in tracks
                    and (key == language or key.startswith(language + "-"))):
                return kind, key
    return None


def youtube_metadata(url: str, *, runner: Callable = run, completed_only: bool = False) -> dict:
    flags = ["--ignore-no-formats-error"]
    result = json.loads(runner([*YTDLP, *flags, "--dump-single-json", "--", canonical_video_url(url)], capture=True).stdout)
    if not isinstance(result, dict) or result.get("id") != video_id(url) or result.get("_type", "video") != "video":
        raise ValueError("unexpected YouTube video identity")
    return result


def download_caption(url: str, caption: tuple[str, str], directory: Path,
                     *, runner: Callable = run, completed_only: bool = False, public_only: bool = False) -> Path:
    kind, language = caption
    if kind not in {"manual", "auto"} or not CAPTION_LANGUAGE.fullmatch(language):
        raise ValueError("invalid caption track")
    flag = "--write-subs" if kind == "manual" else "--write-auto-subs"
    public = " & availability = public" if public_only else ""
    filters = ["--match-filters", "live_status = not_live" + public,
               "--match-filters", "live_status = was_live" + public] if completed_only else []
    runner([*YTDLP, "--ignore-no-formats-error", *filters, flag,
         "--sub-langs", language, "--sub-format", "vtt", "--output",
         str(directory / "%(id)s.%(ext)s"), "--", canonical_video_url(url)], capture=True)
    tracks = list(directory.glob("*.vtt"))
    expected = directory / f"{video_id(url)}.{language}.vtt"
    if not tracks:
        raise NoCaptionTrack("no matching YouTube captions downloaded")
    if tracks != [expected] or expected.is_symlink() or not expected.is_file():
        raise ValueError("no unique matching subtitle track downloaded")
    return expected


def download_audio(url: str, directory: Path, max_bytes: int, *, runner: Callable = run,
                   allow_video: bool = False) -> Path:
    """Prefer one full audio stream. Larger manual captures may use a combined MP4."""
    flags = [arg for arg in YTDLP if arg != "--skip-download"]
    formats = ["bestaudio[ext=m4a]", "bestaudio[ext=webm]"]
    sid = video_id(url)
    names = {sid + ".m4a", sid + ".webm"}
    if allow_video:
        formats.append("best[ext=mp4]")
        names.add(sid + ".mp4")
    # Prefer a smaller encoding over skipping the download when size is
    # known. The subprocess file budget also covers unknown stream sizes.
    selector = "/".join(f"{fmt}[filesize<=?{max_bytes}]" for fmt in formats)
    runner([*flags, "--format", selector,
            "--max-filesize", str(max_bytes), "--no-part", "--no-progress",
            "--output", str(directory / "%(id)s.%(ext)s"), "--", canonical_video_url(url)],
           capture=True)
    files = [p for p in directory.iterdir() if p.name in names]
    if len(files) != 1 or files[0].is_symlink() or not files[0].is_file():
        raise YouTubeAcquisitionError(f"No usable YouTube media downloaded within the {max_bytes / 1024**2:g} MiB limit.")
    return files[0]


def transcribe_file(source: Path, directory: Path, *, model: str,
                    language: str | None = None, continuous_context: bool = False,
                    output_format: str = "json", runner: Callable = run) -> Path:
    """Original MLX Whisper invocation; caller owns trusted input and output paths."""
    if output_format not in {"txt", "json"}:
        raise ValueError("unsupported transcript output format")
    language_key = (language or "auto").strip() or "auto"
    cmd = [
        "mlx_whisper",
        str(source),
        "--model",
        model,
        "--output-dir",
        str(directory),
        "--output-name",
        "transcript",
        "--output-format",
        output_format,
        "--verbose",
        "False",
        "--condition-on-previous-text",
        "True" if continuous_context else "False",
    ]
    if language_key.lower() not in {"auto", "none"}:
        cmd += ["--language", language_key]
    runner(cmd)
    result = directory / f"transcript.{output_format}"
    if result.is_symlink() or not result.is_file():
        raise CoreError("transcription tool did not produce an output")
    return result
