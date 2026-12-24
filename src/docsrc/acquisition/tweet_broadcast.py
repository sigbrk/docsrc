"""Resolve only a verified focal post's own public X broadcast replay."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Callable
from urllib.parse import urlsplit

from docsrc.core.manual_media import manual_audio_seconds
from docsrc.core.filesystem import manual_media_limits, read_regular
from docsrc.core.models import Artifact
from .media_native import YTDLP
from .native_io import require
from .progress import report
from .transcripts import MAX_CAPTION_BYTES
from .tweet_fetch import live_media_extension

_LINK = re.compile(r"(?<![\w/=?&])https://(?:www\.)?(?:x|twitter)\.com/i/broadcasts/([A-Za-z0-9_]{1,64})/?(?=$|[\s?#),.!])")


@dataclass(frozen=True)
class Broadcast:
    id: str
    state: str
    stream: str | None

    @property
    def url(self) -> str:
        return f"https://x.com/i/broadcasts/{self.id}"


def focal_broadcast(focal: dict) -> Broadcast | None:
    media = focal.get("media")
    card = media.get("broadcast") if isinstance(media, dict) else None
    card = card if isinstance(card, dict) else {}
    links = set(_LINK.findall(focal.get("text") or ""))
    if card.get("url"):
        match = _LINK.match(str(card["url"]))
        if not match:
            return None
        links.add(match[1])
    if card.get("broadcast_id"):
        links.add(str(card["broadcast_id"]))
    if len(links) != 1:
        return None
    bid = links.pop()
    if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", bid):
        return None
    stream = card.get("stream")
    url = stream.get("url") if isinstance(stream, dict) else None
    return Broadcast(bid, str(card.get("state", "")).upper(),
                     url if isinstance(url, str) and (card.get("broadcast_id") or card.get("url")) else None)


def replay_host(url: str) -> str | None:
    parts = urlsplit(url)
    if (parts.scheme == "https" and parts.hostname and parts.netloc in (parts.hostname, parts.hostname + ":443")
            and not parts.fragment and parts.path.endswith(".m3u8")
            and re.fullmatch(r"video\.twimg\.com|(?:[a-z0-9-]+\.)?video\.pscp\.tv", parts.hostname)):
        return parts.hostname
    return None


def replay_metadata(broadcast: Broadcast, run: Callable, outcome: dict) -> dict:
    outcome["reason"] = "yt_dlp_missing"
    require("yt-dlp", "Install current yt-dlp for X broadcast replays.")
    outcome["reason"] = "broadcast_lookup_failed"
    info = json.loads(run(["--dump-single-json"]))
    if (not isinstance(info, dict) or info.get("_type", "video") != "video"
            or info.get("extractor_key") != "TwitterBroadcast" or info.get("id") != broadcast.id
            or info.get("display_id", broadcast.id) != broadcast.id):
        outcome["reason"] = "identity_mismatch"
        raise ValueError("broadcast identity mismatch")
    if info.get("live_status") != "was_live":
        outcome["reason"] = "broadcast_not_ended"
        raise ValueError("not a completed broadcast")
    outcome.pop("reason")
    return info


def replay_for_transcription(broadcast: Broadcast, scratch: Path, runner: Callable) -> Artifact:
    """Temporary low-bandwidth copy, only for an explicitly authorized local transcription."""
    limit, _ = manual_media_limits()
    require("ffmpeg", "Install FFmpeg for X broadcast transcription.")
    require("mlx_whisper", "Install mlx-whisper for X broadcast transcription.")
    report("media")
    flags = [arg for arg in YTDLP if arg != "--skip-download"]
    runner([*flags, "--use-extractors", "twitter:broadcast", "--no-warnings",
            "--match-filters", f"live_status = was_live & id = {broadcast.id} & duration <=? {manual_audio_seconds()}",
            "--format", "worst[ext=mp4]", "--max-filesize", str(limit), "--abort-on-unavailable-fragments",
            "--no-hls-use-mpegts", "--no-part", "--no-progress", "--output", str(scratch / "%(id)s.%(ext)s"),
            "--", broadcast.url], timeout=900, limit=MAX_CAPTION_BYTES, env=dict(os.environ, YTDLP_NO_PLUGINS="1"),
           cwd=scratch, watch_directory=scratch, file_budget=limit)
    path = scratch / f"{broadcast.id}.mp4"
    raw = read_regular(path, limit)
    if live_media_extension(raw) != "mp4":
        raise ValueError("invalid broadcast replay")
    return Artifact("media", "broadcast.mp4", "video/mp4", raw)
