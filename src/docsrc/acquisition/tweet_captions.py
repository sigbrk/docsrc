"""Captions and optional local fallback for verified focal X videos."""
from __future__ import annotations

from dataclasses import replace
from io import BytesIO
import json
import os
from pathlib import Path
import re
import tempfile
from time import monotonic
from typing import Callable
from zipfile import ZipFile, ZipInfo
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from docsrc.core.commands import CoreError
from docsrc.core.manual_media import manual_audio_seconds
from docsrc.core.filesystem import read_regular
from docsrc.core.models import AcquisitionRequest, Artifact
from .media_native import YTDLP, CAPTION_LANGUAGE, choose_caption
from .native_io import NativeOutputLimit, bounded_stdout, conversion_budget, require
from .network import fetch
from .progress import report
from .render import markdown_text
from .transcripts import MAX_CAPTION_BYTES, TranscriptionFailure, _caption_text, transcribe
from .tweet_broadcast import focal_broadcast, replay_host, replay_metadata, replay_for_transcription
from .tweet_identity import live_status_id

MAX_VIDEOS = 4
MAX_PLAYLIST_BYTES = 256 * 1024
MAX_SEGMENTS = 8
CDN = "video.twimg.com"


def _media_id(value: object) -> str | None:
    # Provider media keys may have a numeric type prefix; never derive the ID
    # from a thumbnail or an unverified URL.
    if isinstance(value, str):
        value = re.sub(r"^[0-9]+_", "", value)
        if re.fullmatch(r"[0-9]{1,25}", value):
            return value
    return None


def focal_video_targets(focal: dict) -> list[tuple[int, dict]]:
    media = focal.get("media")
    if not isinstance(media, dict):
        return []
    inventory = media.get("all")
    if isinstance(inventory, list) and inventory:
        return [(i, item) for i, item in enumerate(inventory, 1)
                if isinstance(item, dict) and item.get("type") == "video"][:MAX_VIDEOS]
    videos = [item for item in media.get("videos", []) or []
              if isinstance(item, dict) and item.get("type", "video") == "video"]
    # Without an ordered inventory, only a single video and no other media
    # establishes the URL index. Never guess mixed-attachment positions.
    if len(videos) == 1 and not media.get("photos"):
        return [(1, videos[0])]
    return [(i, {}) for i in range(1, min(len(videos), MAX_VIDEOS)+1)]


def _cdn_path(url: str, extension: str, host: str) -> bool:
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.netloc in (host, host + ":443")
            and not parts.fragment and parts.path.endswith(extension))


def _playlist(url: str, get: Callable, host: str) -> list[str]:
    if not _cdn_path(url, ".m3u8", host):
        raise ValueError("invalid X caption playlist URL")
    lines = get(url, MAX_PLAYLIST_BYTES).decode("utf-8-sig").splitlines()
    if not lines or lines[0] != "#EXTM3U":
        raise ValueError("invalid X caption playlist")
    return lines[1:]


def _hls_caption(video: dict, language: str, get: Callable, remaining_bytes: int, outcome: dict, host: str) -> tuple[str, list[bytes]] | None:
    # FxTwitter exposes the HLS master on the verified focal attachment.
    # Read only the master, the selected subtitle playlist and WebVTT segments.
    urls = [fmt.get("url") for fmt in video.get("formats", []) or [] if isinstance(fmt, dict)]
    master = next((url for url in (*urls, video.get("url"))
                   if isinstance(url, str) and _cdn_path(url, ".m3u8", host)), None)
    if master is None:
        outcome["hls"] = "no_master"
        return None
    tracks: dict[str, dict[str, str]] = {"subtitles": {}, "automatic_captions": {}}
    outcome["hls"] = "master_failed"
    for line in _playlist(master, get, host):
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        fields = {k: quoted or plain for k, quoted, plain in
                  re.findall(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))', line.removeprefix("#EXT-X-MEDIA:"))}
        if fields.get("TYPE") != "SUBTITLES" or not fields.get("LANGUAGE") or not fields.get("URI"):
            continue
        kind = "automatic_captions" if "twitter.auto-generated" in fields.get("CHARACTERISTICS", "").split(",") else "subtitles"
        tracks[kind].setdefault(fields["LANGUAGE"], urljoin(master, fields["URI"]))
    if (selected := choose_caption(tracks, language)) is None:
        outcome["hls"] = "language_unavailable" if any(tracks.values()) else "no_public_track"
        return None
    kind, actual = selected
    track = tracks["subtitles" if kind == "manual" else "automatic_captions"][actual]
    report("caption_track")
    outcome["hls"] = "playlist_failed"
    if _cdn_path(track, ".vtt", host):
        outcome["hls"] = "download_failed"
        return actual, [get(track, remaining_bytes)]
    lines = _playlist(track, get, host)
    outcome["hls"] = "unsupported_playlist"
    if any(line.startswith(("#EXT-X-KEY:", "#EXT-X-BYTERANGE:", "#EXT-X-MAP:")) for line in lines):
        raise ValueError("unsupported X subtitle playlist")
    segments = [urljoin(track, line) for entry in lines if (line := entry.strip()) and not line.startswith("#")]
    limit = MAX_SEGMENTS
    if outcome.get("broadcast_id"):
        setting = os.environ.get("DOCSRC_X_BROADCAST_CAPTION_SEGMENTS", "2048")
        if not re.fullmatch(r"[1-9][0-9]{0,4}", setting):
            raise ValueError("invalid broadcast segment limit")
        limit = int(setting)
    if not 1 <= len(segments) <= limit or not all(_cdn_path(url, ".vtt", host) for url in segments):
        raise ValueError("invalid X subtitle segment list")
    outcome["hls"] = "download_failed"
    raws = []
    for url in segments:
        if remaining_bytes <= 0:
            raise ValueError("X captions exceed their byte budget")
        raw = get(url, remaining_bytes)
        remaining_bytes -= len(raw)
        raws.append(raw)
    return actual, raws


CAPTION_DETAILS = {
    "broadcast_lookup_failed": "Could not resolve the public X broadcast replay. Check replay availability and update yt-dlp.",
    "broadcast_not_ended": "X has not confirmed a completed broadcast. Retry after the replay is available.",
    "broadcast_media_failed": "Could not download the replay for local transcription. Check FFmpeg, Whisper and manual media limits.",
    "retrieved": "Captions downloaded.",
    "transcribed": "Transcribed locally with Whisper.",
    "no_matching_caption": "No public captions matched the requested language.",
    "no_public_track": "The public video playlist listed no subtitles.",
    "language_unavailable": "The public playlist had no matching language.",
    "no_master": "The provider supplied no public video playlist.",
    "master_failed": "Could not read the public video playlist.",
    "playlist_failed": "Caption track detected, but its playlist could not be read.",
    "unsupported_playlist": "Caption track detected, but its segment list was unsupported or too long.",
    "download_failed": "Caption track detected, but the download failed.",
    "invalid_vtt": "Downloaded captions had no usable WebVTT cues in the requested language.",
    "unverified_media_identity": "Could not verify the video ID for caption lookup.",
    "identity_mismatch": "The caption provider returned a different post or video.",
    "yt_dlp_missing": "Install yt-dlp on the server to enable fallback lookup.",
    "metadata_failed": "yt-dlp could not read public video metadata. Update yt-dlp and retry.",
    "output_limit": "Caption retrieval exceeded the server output limit.",
    "video_not_downloaded": "No matching captions found. Local transcription needs a downloaded video.",
    "whisper_failed": "MLX Whisper could not start or produce a transcript. Check server tools on Overview.",
    "model_failed": "Whisper model unavailable or invalid. Check the model on Overview.",
    "ffprobe_failed": "FFprobe could not inspect the video. Check FFmpeg on Overview.",
    "decode_failed": "FFmpeg could not decode the audio. Check the media and server tools on Overview.",
    "no_audio": "The downloaded video contains no audio track.",
    "duration_limit": "Audio exceeds the transcription limit. Check Settings → Acquisition.",
    "no_speech": "Whisper found no readable speech.",
    "invalid_transcript": "Whisper returned invalid transcript data or segment timing.",
    "transcription_timeout": "Local transcription timed out. Check server load and retry.",
    "transcription_disk_full": "Local transcription ran out of disk space. Free temporary storage on the server.",
    "transcription_output_limit": "Local transcription exceeded the server output budget.",
    "transcription_failed": "Local transcription failed. Check Whisper and FFmpeg on the server.",
    "caption_retrieval_failed": "Public caption retrieval failed.",
}


def caption_codes(item: dict) -> list[str]:
    status = item.get("status")
    if status in ("retrieved", "transcribed"):
        return [status]
    reason = item.get("reason", status)
    codes = [item.get("hls"), reason]
    if (codes[0] in ("no_public_track", "language_unavailable") or (item.get("broadcast_id") and codes[0])) and reason == "no_matching_caption":
        codes.pop()
    return list(dict.fromkeys(c for c in codes if isinstance(c, str) and c in CAPTION_DETAILS))


def caption_detail(item: dict) -> str:
    details = [CAPTION_DETAILS[code] for code in caption_codes(item)]
    if item.get("http_status"):
        details.append(f"X returned HTTP {item['http_status']}.")
    if item.get("timeout"):
        details.append("The request timed out.")
    return " ".join(details)


class TweetVideoUnavailable(CoreError):
    """No usable video or transcript for a requested browser capture."""


def retrieve(focal: dict, locator: str, language: str | None,
             *, runner: Callable = bounded_stdout, require_video: bool = False, video_states: dict[str, str] | None = None,
             downloaded_videos: dict[str, Artifact] | None = None) -> tuple[str, tuple[Artifact, ...]]:
    """Transcribe only an exact focal attachment after confirming no matching captions."""
    sid = live_status_id(locator)
    if str(focal.get("id")) != sid or (language is not None and not CAPTION_LANGUAGE.fullmatch(language)):
        raise ValueError("invalid focal caption request")
    targets = focal_video_targets(focal)
    broadcast = focal_broadcast(focal)
    if broadcast and (not targets or all(str(v.get("url", "")).startswith("https://stream-test.fxembed.com/")
                                         for _, v in targets)):
        targets = [(1, {"url": broadcast.url})]
    else:
        broadcast = None
    if not targets:
        return "", ()

    def check_video(item: dict) -> None:
        if item.get("video") == "downloaded" or item.get("status") in {"retrieved", "transcribed"}:
            return
        detail = caption_detail(item) if language else "Caption lookup was disabled."
        failure = "exceeded the download size limit" if item.get("video") == "size_limit" else "was not downloaded"
        if item.get("status") == "transcription_failed":
            failure = "was downloaded temporarily, but transcription failed"
        retry = ("Retry with Allow larger media for this capture, or turn off Include images and videos for the post only."
                 if downloaded_videos is None else "Turn off Include images and videos for the post only.")
        raise TweetVideoUnavailable(
            f"Video {item['media_index']} {failure}. {detail} Nothing saved or forwarded. "
            f"{retry}"
        )

    if language is None:
        if not require_video:
            return "", ()
        for index, video in targets:
            check_video({"media_index": index, "video": (video_states or {}).get(video.get("url"))})
        return "", ()
    body, assets, outcomes = [], [], []
    total_bytes, processed = 0, set()
    fallbacks = []
    deadline = monotonic() + (180 if broadcast else 45)

    def get(url, limit):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("X captions exceeded their retrieval budget")
        return fetch(url, limit, host, http_errors=True, timeout=min(5, remaining), read_seconds=min(5, remaining))

    with tempfile.TemporaryDirectory(prefix="docsrc-x-captions-") as folder, conversion_budget(900 if broadcast and downloaded_videos is not None else 180):
        scratch = Path(folder)
        for index, video in targets:
            expected_id, media_url = _media_id(video.get("id")), video.get("url")
            outcome = {"media_index": index, "media_id": expected_id, "requested_language": language}
            if video_states is not None and isinstance(media_url, str):
                outcome["video"] = video_states.get(media_url, "detected")
            report("video_detected")
            if not video or expected_id in processed:
                outcomes.append({**outcome, "status": "unverified_media_identity"})
                continue
            if expected_id is not None:
                processed.add(expected_id)
            report("captions")
            url = broadcast.url if broadcast else f"https://x.com/i/web/status/{sid}/video/{index}"
            flags = [*YTDLP, "--use-extractors", "twitter:broadcast" if broadcast else "twitter", "--no-warnings"]

            def run(args: list[str]):
                return runner([*flags, *args, "--", url], timeout=45, limit=MAX_CAPTION_BYTES,
                              env=dict(os.environ, YTDLP_NO_PLUGINS="1"), cwd=scratch,
                              watch_directory=scratch, file_budget=MAX_CAPTION_BYTES)

            info = None
            host = CDN
            if broadcast:
                expected_id = broadcast.id
                outcome.update(broadcast_id=broadcast.id, video="broadcast")
                if broadcast.state in {"LIVE", "RUNNING", "SCHEDULED"}:
                    outcomes.append({**outcome, "status": "broadcast_not_ended"})
                    continue
                try:
                    master = broadcast.stream if broadcast.state == "ENDED" else None
                    if not master or not replay_host(master):
                        info = replay_metadata(broadcast, run, outcome)
                        # TwitterBroadcast exposes HLS formats but drops their subtitles.
                        master = next((f["manifest_url"] for f in info.get("formats") or []
                                       if isinstance(f, dict) and isinstance(f.get("manifest_url"), str)
                                       and replay_host(f["manifest_url"])), None)
                    host = (replay_host(master) if master else None) or CDN
                    video = {"url": master}
                except (CoreError, OSError, ValueError) as exc:
                    outcome.setdefault("reason", "broadcast_lookup_failed")
                    outcomes.append({**outcome, "status": "caption_retrieval_failed", "timeout": isinstance(exc, TimeoutError)})
                    continue
            try:
                track = _hls_caption(video, language, get, MAX_CAPTION_BYTES - total_bytes, outcome, host)
                if track is not None:
                    actual, raws = track
                    outcome["hls"] = "invalid_vtt"
                    media_key = expected_id or f"attachment-{index}"
                    entries = [Artifact("caption", f"x-video-{media_key}-{actual}"+
                               (f"-{n}" if len(raws)>1 else "")+".vtt", "text/vtt", raw)
                               for n, raw in enumerate(raws, 1)]
                    # HLS permits empty WebVTT segments during silence. Keep
                    # their bytes, but require readable cues somewhere in the track.
                    prose = ["" if b"-->" not in entry.data and entry.data.decode("utf-8-sig").strip().startswith("WEBVTT")
                             else _caption_text(entry, actual)[0] for entry in entries]
                    if not any(prose):
                        raise ValueError("empty caption track")
                    outcome.pop("hls")
                    if len(entries) > MAX_SEGMENTS:
                        # Preserve each exact segment without exhausting the packet artifact limit.
                        archive = BytesIO()
                        with ZipFile(archive, "w") as bundle:
                            for n, entry in enumerate(entries, 1):
                                bundle.writestr(ZipInfo(f"{n:05d}.vtt"), entry.data)
                        entries = [Artifact("caption", f"x-broadcast-{media_key}-{actual}.zip",
                                            "application/zip", archive.getvalue())]
                        detail = f"[Original WebVTT segments](docsrc-asset:{entries[0].digest})\n\n" + "\n\n".join(filter(None, prose))
                    else:
                        detail = "\n\n".join(f"[Original WebVTT](docsrc-asset:{entry.digest})\n\n{text}"
                                            for entry, text in zip(entries, prose, strict=True))
                    body.append(f"### Video {index} — available captions ({markdown_text(actual)})\n\n{detail}")
                    assets.extend(entries)
                    total_bytes += sum(len(entry.data) for entry in entries)
                    outcomes.append({**outcome, "status": "retrieved", "language": actual, "provider": "x_hls",
                                     "sha256": entries[0].digest, "segments": [entry.digest for entry in entries]})
                    continue
            except (CoreError, OSError, ValueError) as exc:
                # Keep the failed step even when the fallback finds no track.
                outcome.setdefault("hls", "master_failed")
                if isinstance(exc, HTTPError):
                    outcome["http_status"] = exc.code
                elif isinstance(exc, TimeoutError):
                    outcome["timeout"] = True
            if expected_id is None:
                outcomes.append({**outcome, "status": "unverified_media_identity"})
                continue
            reason = "yt_dlp_missing"
            try:
                if broadcast:
                    if info is None and downloaded_videos is not None:
                        info = replay_metadata(broadcast, run, outcome)
                    info = info or {}
                    reason = "broadcast_lookup_failed"
                else:
                    require("yt-dlp", "Install current yt-dlp for public X caption retrieval.")
                    reason = "metadata_failed"
                    info = json.loads(run(["--dump-single-json"]))
                    if (not isinstance(info, dict) or info.get("_type", "video") != "video"
                            or str(info.get("display_id")) != sid or str(info.get("id")) != expected_id
                            or info.get("extractor_key") != "Twitter"):
                        reason = "identity_mismatch"
                        raise ValueError("X caption metadata identity mismatch")
                selected = choose_caption(info, language)
                if selected is None:
                    video = downloaded_videos.get(media_url) if downloaded_videos is not None and isinstance(media_url,str) else None
                    if broadcast and downloaded_videos is not None and outcome.get("hls") in {"no_public_track", "language_unavailable"}:
                        reason = "broadcast_media_failed"
                        video = replay_for_transcription(broadcast, scratch, runner)
                    if video is None:
                        outcomes.append({**outcome, "status": "no_matching_caption" if downloaded_videos is None or broadcast else "video_not_downloaded"})
                    else:
                        fallbacks.append((outcome, video))
                    continue
                kind, actual = selected
                report("caption_track")
                reason = "download_failed"
                path = scratch / f"{expected_id}.{actual}.vtt"
                run(["--write-subs" if kind == "manual" else "--write-auto-subs",
                     "--sub-langs", actual, "--sub-format", "vtt",
                     "--output", str(scratch / "%(id)s.%(ext)s")])
                if list(scratch.glob("*.vtt")) != [path] or path.is_symlink():
                    raise ValueError("no unique matching X subtitle track downloaded")
                raw = read_regular(path, MAX_CAPTION_BYTES - total_bytes)
                asset = Artifact("caption", f"x-video-{expected_id}-{actual}.vtt", "text/vtt", raw)
                reason = "invalid_vtt"
                prose, declared = _caption_text(asset, actual)
                # X HLS subtitles may be platform-generated or creator
                # uploaded; yt-dlp's subtitles field doesn't distinguish them.
                body.append(f"### Video {index} — available captions ({markdown_text(actual)})\n\n"
                            f"[Original WebVTT](docsrc-asset:{asset.digest})\n\n{prose}")
                total_bytes += len(raw)
                assets.append(asset)
                outcomes.append({**outcome, "status": "retrieved", "language": actual,
                                 "declared_language": declared, "sha256": asset.digest,
                                 "caption_origin": "platform_track_creator_or_automatic_unknown"})
            except (CoreError, OSError, ValueError) as exc:
                reason = outcome.get("reason", reason)
                if isinstance(exc, NativeOutputLimit):
                    reason = "output_limit"
                elif isinstance(exc, TimeoutError):
                    outcome["timeout"] = True
                outcomes.append({**outcome, "status": "caption_retrieval_failed", "reason": reason})
            finally:
                # Preserve only the exact validated caption bytes in memory;
                # prevent another attachment from inheriting stale output.
                for child in scratch.iterdir():
                    if child.is_file() and not child.is_symlink():
                        child.unlink()
    for outcome, video in fallbacks:
        index = outcome["media_index"]
        try:
            request = AcquisitionRequest(file=replace(video, role="original"), profile="video", language=language.split("-")[0])
            packet = transcribe(request, "video", max_seconds=manual_audio_seconds())
        except (CoreError, OSError, ValueError) as exc:
            code = exc.code if isinstance(exc, TranscriptionFailure) else "transcription_failed"
            outcomes.append({**outcome, "status": "transcription_failed", "reason": code})
            body.append(f"> Video {index}: No matching captions. " + CAPTION_DETAILS[code])
        else:
            transcript = packet.markdown.decode().strip()
            if broadcast:
                # The temporary replay is discarded. Only link to retained transcript assets.
                transcript = transcript.replace(f"[Original media](docsrc-asset:{video.digest}) · ", "", 1)
            body.append(f"### Video {index} — local transcription\n\n{transcript}")
            assets.extend(replace(asset,name=f"x-video-{index}-{asset.name}") for asset in packet.assets if asset.role!="original")
            outcomes.append({**outcome, "status": "transcribed", "video_sha256": video.digest})
    if broadcast:
        body.insert(0, f"[X broadcast replay]({broadcast.url})")
    if any(o["status"] not in {"retrieved", "transcribed"} for o in outcomes):
        report("caption_warning")
    if require_video:
        for item in outcomes:
            check_video(item)
    assets.append(Artifact("provenance", "x-caption-info.json", "application/json",
                           json.dumps({"status_id": sid, "outcomes": sorted(outcomes,key=lambda o:o["media_index"])},
                                      sort_keys=True, separators=(",", ":")).encode()))
    for item in outcomes:
        if item["status"] not in {"retrieved", "transcribed", "transcription_failed"}:
            body.append(f"> Video {item['media_index']}: Captions unavailable. " + caption_detail(item))
    return "\n\n".join(body), tuple(assets)
