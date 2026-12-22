"""Captions and optional local fallback for verified focal X videos."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Callable

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import read_regular
from docsrc.core.models import AcquisitionRequest, Artifact
from .media_native import YTDLP, CAPTION_LANGUAGE, choose_caption
from .native_io import bounded_stdout, conversion_budget, require
from .progress import report
from .render import markdown_text
from .transcripts import MAX_CAPTION_BYTES, _caption_text, manual_audio_seconds, transcribe
from .tweet_identity import live_status_id

MAX_VIDEOS = 4


def _media_id(value: object) -> str | None:
    # Provider media keys may have a numeric type prefix; never derive the ID
    # from a thumbnail or an unverified URL.
    if isinstance(value, str):
        value = re.sub(r"^[0-9]+_", "", value)
        if re.fullmatch(r"[0-9]{1,25}", value):
            return value
    return None


def focal_video_targets(focal: dict) -> list[tuple[int, str | None, str | None]]:
    media = focal.get("media")
    if not isinstance(media, dict):
        return []
    inventory = media.get("all")
    if isinstance(inventory, list) and inventory:
        return [(i, _media_id(item.get("id")), item.get("url")) for i, item in enumerate(inventory, 1)
                if isinstance(item, dict) and item.get("type") == "video"][:MAX_VIDEOS]
    videos = [item for item in media.get("videos", []) or []
              if isinstance(item, dict) and item.get("type", "video") == "video"]
    # Without an ordered inventory, only a single video and no other media
    # establishes the URL index. Never guess mixed-attachment positions.
    if len(videos) == 1 and not media.get("photos"):
        return [(1, _media_id(videos[0].get("id")), videos[0].get("url"))]
    return [(i, None, None) for i in range(1, min(len(videos), MAX_VIDEOS)+1)]


def retrieve(focal: dict, locator: str, language: str,
             *, runner: Callable = bounded_stdout,
             downloaded_videos: dict[str, Artifact] | None = None,
             download_errors: dict[str, str] | None = None) -> tuple[str, tuple[Artifact, ...]]:
    """Transcribe only an exact focal attachment after confirming no matching captions."""
    sid = live_status_id(locator)
    if str(focal.get("id")) != sid or not CAPTION_LANGUAGE.fullmatch(language):
        raise ValueError("invalid focal caption request")
    targets = focal_video_targets(focal)
    if not targets:
        return "", ()
    body, assets, outcomes = [], [], []
    total_bytes, processed = 0, set()
    fallbacks = []
    with tempfile.TemporaryDirectory(prefix="docsrc-x-captions-") as folder, conversion_budget(180):
        scratch = Path(folder)
        for index, expected_id, media_url in targets:
            outcome = {"media_index": index, "media_id": expected_id, "requested_language": language}
            download_error = download_errors.get(media_url) if download_errors and isinstance(media_url, str) else None
            download_detail = f" Download error ({markdown_text(download_error)})." if download_error else ""
            if expected_id is None or expected_id in processed:
                outcomes.append({**outcome, "status": "unverified_media_identity"})
                if downloaded_videos is not None:
                    body.append(f"> Video {index} could not be verified for caption lookup.{download_detail}")
                continue
            processed.add(expected_id)
            # Explicit numeric video index, plus verified provider media ID;
            # restrict extractors so linked/quoted external videos cannot be
            # mistaken for focal media. No cookies, plugins or ambient config.
            url = f"https://x.com/i/web/status/{sid}/video/{index}"
            flags = [*YTDLP, "--use-extractors", "twitter", "--no-warnings"]

            def run(args: list[str]):
                return runner([*flags, *args, "--", url], timeout=45, limit=MAX_CAPTION_BYTES,
                              env=dict(os.environ, YTDLP_NO_PLUGINS="1"), cwd=scratch,
                              watch_directory=scratch, file_budget=MAX_CAPTION_BYTES)

            try:
                report("captions")
                require("yt-dlp", "Install current yt-dlp for public X caption retrieval.")
                info = json.loads(run(["--dump-single-json"]))
                if (not isinstance(info, dict) or info.get("_type", "video") != "video"
                        or str(info.get("display_id")) != sid or str(info.get("id")) != expected_id
                        or info.get("extractor_key") != "Twitter"):
                    raise ValueError("X caption metadata identity mismatch")
                selected = choose_caption(info, language)
                if selected is None:
                    video = downloaded_videos.get(media_url) if downloaded_videos is not None and isinstance(media_url,str) else None
                    if video is None:
                        outcomes.append({**outcome, "status": "no_matching_caption" if downloaded_videos is None else "video_not_downloaded"})
                        if downloaded_videos is not None:
                            body.append(f"> Video {index} has no matching captions. Whisper needs a downloaded copy of the video.{download_detail}")
                    else:
                        fallbacks.append((outcome, video))
                    continue
                kind, actual = selected
                path = scratch / f"{expected_id}.{actual}.vtt"
                run(["--write-subs" if kind == "manual" else "--write-auto-subs",
                     "--sub-langs", actual, "--sub-format", "vtt",
                     "--output", str(scratch / "%(id)s.%(ext)s")])
                if list(scratch.glob("*.vtt")) != [path] or path.is_symlink():
                    raise ValueError("no unique matching X subtitle track downloaded")
                raw = read_regular(path, MAX_CAPTION_BYTES - total_bytes)
                asset = Artifact("caption", f"x-video-{expected_id}-{actual}.vtt", "text/vtt", raw)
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
            except (CoreError, OSError, ValueError):
                # A missing or inaccessible track never poisons the tweet.
                outcomes.append({**outcome, "status": "caption_retrieval_failed"})
                if downloaded_videos is not None:
                    body.append(f"> Video {index} caption lookup failed.{download_detail}")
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
        except (CoreError, OSError, TimeoutError, ValueError):
            outcomes.append({**outcome, "status": "transcription_failed"})
            body.append(f"> Video {index}: No matching captions. Local transcription failed. Check Whisper and FFmpeg on the server.")
        else:
            body.append(f"### Video {index} — local transcription\n\n{packet.markdown.decode().strip()}")
            assets.extend(replace(asset,name=f"x-video-{index}-{asset.name}") for asset in packet.assets if asset.role!="original")
            outcomes.append({**outcome, "status": "transcribed", "video_sha256": video.digest})
    assets.append(Artifact("provenance", "x-caption-info.json", "application/json",
                           json.dumps({"status_id": sid, "outcomes": sorted(outcomes,key=lambda o:o["media_index"])},
                                      sort_keys=True, separators=(",", ":")).encode()))
    unavailable = {"no_matching_caption", "unverified_media_identity", "caption_retrieval_failed"}
    if downloaded_videos is None and any(outcome["status"] in unavailable for outcome in outcomes):
        body.append("> Some focal video captions were unavailable or could not be verified.")
    return "\n\n".join(body), tuple(assets)
