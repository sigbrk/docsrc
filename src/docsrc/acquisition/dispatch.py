"""Pure acquisition dispatch. No producer opens the registry or writes the library."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path, PurePath
from urllib.parse import urlsplit

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, check_storage_budget
from docsrc.core.models import AcquisitionRequest, DocumentMetadata, DocumentPacket, Provenance, fingerprint
from .documents import document, subtitles
from .structured import structured_document
from .supplied import TWEET_FALLBACK_PRODUCER, TWEET_FALLBACK_ROLE, bookmark, snapshot_packet
from .web import website
from .tweet import tweet
from .tweet_fetch import TweetUnavailable
from .tweet_identity import live_status_id
from .images import IMAGE_MEDIA, image, screenshot, validate_image
from .media_native import AUDIO_EXTS, VIDEO_EXTS, canonical_video_url, video_id
from .transcripts import MEDIA_TYPES, caption_language, supplied_captions, local_model, transcription_language, transcribe, youtube
from .providers import canonical_publication_url, publication_locator, canonical_reddit_url, reddit_id, feed_endpoint, publication, feed, reddit


class UnsupportedProfile(CoreError):
    """The requested input has no implemented, authorized acquisition profile."""


# Bump when a processor's output semantics change. Cache keys include the selected
# profile and exact bytes/options, never just a filesystem name or modification time.
PROCESSOR_REVISION = "8"

FILE_PROFILES = {
    ".txt": "document", ".md": "document", ".markdown": "document",
    ".pdf": "document", ".docx": "document", ".vtt": "subtitles",
    ".html": "website", ".htm": "website",
    ".epub": "book", ".mobi": "book", ".azw3": "book",
    **dict.fromkeys((".png", ".jpeg", ".jpg", ".webp", ".heic", ".tif", ".tiff"), "image"),
    **dict.fromkeys(AUDIO_EXTS, "audio"),
    **dict.fromkeys(VIDEO_EXTS, "video"),
}

FILE_MEDIA = {
    **IMAGE_MEDIA,
    **MEDIA_TYPES,
    ".txt": "text/plain", ".md": "text/markdown", ".markdown": "text/markdown",
    ".pdf": "application/pdf", ".vtt": "text/vtt", ".html": "text/html", ".htm": "text/html",
    ".epub": "application/epub+zip", ".mobi": "application/x-mobipocket-ebook",
    ".azw3": "application/vnd.amazon.ebook",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

IMPLEMENTED = frozenset({"bookmark", "website", "document", "subtitles", "tweet", "book", "image", "tweet-screenshot", "clipping", "youtube", "audio", "video", "publication", "feed", "podcast", "reddit"})
MULTI_PROFILES = frozenset({"tweet-screenshot", "clipping", "feed", "podcast"})
VISION_PROFILES = frozenset({"tweet-screenshot", "clipping"})


def url_profile(locator: str) -> str:
    parsed = urlsplit(locator)
    host = (parsed.hostname or "").lower()
    if host in {"youtu.be", "youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"} or host.endswith(".youtube.com"):
        return "youtube"
    if host in {"x.com", "twitter.com"} or host.endswith((".x.com", ".twitter.com")):
        from .tweet_timeline import is_author_url
        return "tweet-author" if is_author_url(locator) else "tweet"
    if host in {"reddit.com", "redd.it"} or host.endswith(".reddit.com"):
        return "reddit"
    if host in {"doi.org", "pubmed.ncbi.nlm.nih.gov", "dx.doi.org"}:
        return "publication"
    if parsed.path.lower().endswith((".rss", ".atom")) or parsed.path.rstrip("/").lower().endswith(("/rss", "/feed", "/atom")):
        return "feed"
    return "website"


def resolve_profile(request: AcquisitionRequest) -> str:
    return resolve_reference_profile(request.locator, request.profile, request.file.name if request.file else None)


def resolve_reference_profile(locator: str | None, requested: str, file_name: str | None) -> str:
    """Resolve a profile using the stored input reference alone."""
    if locator is not None:
        detected = url_profile(locator)
        profile = detected if requested == "auto" else requested
        if profile == "bookmark":
            return profile
        if profile in {"feed", "podcast"} and detected in {"website", "feed"}:
            return profile
        if profile != detected and detected != "website":
            raise UnsupportedProfile(f"URL requires the {detected} profile")
        if profile != "website" and profile != detected:
            raise UnsupportedProfile("profile does not accept a URL")
        return profile
    assert file_name is not None
    suffix = PurePath(file_name).suffix.lower()
    detected = FILE_PROFILES.get(suffix)
    if detected is None:
        raise UnsupportedProfile("unsupported file format")
    profile = detected if requested == "auto" else requested
    if profile != detected and not (
        profile == "book" and suffix == ".pdf"
        or profile in {"tweet-screenshot", "clipping"} and detected == "image"
        or profile == "audio" and detected == "video"
    ):
        raise UnsupportedProfile("profile does not match the supplied file format")
    return profile

def validate_request(request: AcquisitionRequest) -> str:
    artifacts = (*request.evidence, *request.observation_assets, *((request.file,) if request.file else ()))
    check_storage_budget([len(a.data) for a in artifacts])
    if any(len({(a.role, a.name) for a in group}) != len(group)
           for group in ((*request.evidence, *((request.file,) if request.file else ())), request.observation_assets)):
        raise ValueError("duplicate acquisition evidence role/name")
    profile = resolve_profile(request)
    if request.large_media_override and (profile not in {"tweet", "youtube"}
            or profile == "tweet" and request.tweet_media == "none"
            or profile == "youtube" and not request.youtube_audio_fallback):
        raise ValueError("large media requires public X media or YouTube audio fallback")
    if profile=="tweet-author":
        raise UnsupportedProfile("author timelines are discovery batches; use doc add with an author profile URL on the server")
    if profile not in IMPLEMENTED:
        raise UnsupportedProfile(f"{profile} acquisition is not implemented yet")
    records=[a for a in request.evidence if a.role=="tweet_record"]
    fallbacks=[a for a in request.observation_assets if a.role==TWEET_FALLBACK_ROLE]
    if fallbacks and (profile!="tweet" or records or len(fallbacks)!=1 or
                      fallbacks[0].media_type!="text/plain" or len(fallbacks[0].data)>1048576):
        raise ValueError("invalid visible X post fallback")
    if profile == "tweet":
        sid=live_status_id(request.locator)
        if len(records)>1:
            raise ValueError("one supplied tweet record expected")
        if records:
            from .tweet_timeline import validate_status
            record=records[0]
            if record.media_type!="application/json" or len(record.data)>1024*1024:
                raise ValueError("invalid supplied tweet record")
            validate_status(json.loads(record.data),expected_id=sid)
    elif records or (request.tweet_thread,request.tweet_media,request.tweet_image_max_bytes,request.tweet_video_max_bytes)!=(
            True,"all",MAX_ARTIFACT_BYTES,MAX_ARTIFACT_BYTES):
        raise ValueError("tweet record/media options require the tweet profile")
    if profile != "tweet" and request.tweet_caption_language is not None:
        raise ValueError("tweet caption retrieval requires the tweet profile")
    if profile == "publication":
        publication_locator(request.locator)
    if profile == "reddit":
        reddit_id(request.locator)
    if profile in {"feed", "podcast"}:
        feed_endpoint(request.locator)
    if any(a.role == "feed_response" for a in request.evidence) and profile not in {"feed", "podcast"}:
        raise ValueError("supplied feed response requires a feed or podcast profile")
    if profile == "podcast" and request.podcast_transcript and any(a.role == "transcript" for a in request.evidence):
        raise ValueError("select supplied or published transcript, not both")
    if profile == "feed" and any(a.role == "transcript" for a in request.evidence):
        raise ValueError("supplied episode transcript requires a podcast profile")
    if profile == "podcast" and request.episode is None:
        raise ValueError("podcast requires --episode GUID or permalink")
    if profile != "podcast" and (request.episode is not None or request.podcast_transcript):
        raise ValueError("podcast options require the podcast profile")
    if profile == "youtube":
        video_id(request.locator)
        caption_language(request)
        tracks = supplied_captions(request)
        if request.youtube_completed_only and (tracks or request.youtube_audio_fallback):
            raise ValueError("completed-only YouTube acquisition requires native captions")
        if tracks and request.youtube_audio_fallback:
            raise ValueError("supplied caption evidence is offline; audio fallback is not applicable")
    elif request.youtube_audio_fallback or request.youtube_completed_only:
        raise ValueError("YouTube audio fallback requires a YouTube URL")
    elif any(a.role == "caption" for a in request.evidence):
        raise ValueError("supplied caption evidence requires a YouTube URL")
    if profile in {"audio", "video"}:
        if request.profile == "auto":
            raise CoreError("local transcription requires explicit --profile audio or --profile video")
        transcription_language(request)
    elif (request.transcription_model is not None or request.continuous_context) and not (
            profile == "youtube" and request.youtube_audio_fallback):
        raise ValueError("local transcription options require audio, video or explicit YouTube audio fallback")
    if request.language is not None and profile not in {"youtube", "audio", "video", "podcast"}:
        raise ValueError("language option requires a caption or transcription profile")
    if request.vision_model is not None and profile not in VISION_PROFILES:
        raise ValueError("hosted vision is only used for explicit semantic screenshot profiles")
    if profile in VISION_PROFILES and not request.vision_model:
        raise CoreError("semantic screenshot processing requires explicit --vision-model provider/model")
    suffix = PurePath(request.file.name).suffix.lower() if request.file else ""
    if (request.preserve_layout or request.page_markers) and suffix != ".pdf":
        raise ValueError("PDF layout and page markers require a local PDF")
    if request.sections and suffix not in {".pdf", ".docx", ".epub", ".mobi", ".azw3"}:
        raise ValueError("derived sections require a structured local document")
    if request.file is not None:
        if request.file.role != "original":
            raise ValueError("supplied file must be an original artifact")
        suffix = PurePath(request.file.name).suffix.lower()
        if suffix not in FILE_MEDIA:
            raise UnsupportedProfile(f"{suffix} extraction is not implemented yet")
        if request.file.media_type != FILE_MEDIA[suffix]:
            raise ValueError("supplied media type does not match supported format")
        if profile == "image" or profile in VISION_PROFILES:
            validate_image(request.file)
    return profile


def request_fingerprint(request: AcquisitionRequest, profile: str) -> str:
    return fingerprint({
        "processor": PROCESSOR_REVISION, "profile": profile,
        "locator": request.locator, "file": request.file.manifest() if request.file else None,
        "evidence": [a.manifest() for a in request.evidence], "tags": request.tags,
        "observation_assets": [a.manifest() for a in request.observation_assets],
        "preserve_layout": request.preserve_layout, "page_markers": request.page_markers,
        "sections": request.sections, "vision_model": request.vision_model,
        "language": request.language, "transcription_model": request.transcription_model,
        "continuous_context": request.continuous_context,
        "episode": request.episode, "podcast_transcript": request.podcast_transcript,
        "tweet_thread":request.tweet_thread,"tweet_media":request.tweet_media,"tweet_image_max_bytes":request.tweet_image_max_bytes,
        "tweet_video_max_bytes":request.tweet_video_max_bytes,
        **({"youtube_audio_fallback": True} if request.youtube_audio_fallback else {}),
        **({"youtube_completed_only": True} if request.youtube_completed_only else {}),
        **({"tweet_caption_language": request.tweet_caption_language} if request.tweet_caption_language is not None else {}),
        **({"large_media_override": True} if request.large_media_override else {}),
    })


def uses_model_cache(request: AcquisitionRequest, profile: str) -> bool:
    """Whether computing the cache key may read or provision model weights."""
    return profile in {"audio","video"} or (profile=="youtube" and request.youtube_audio_fallback)


def acquisition_cache_key(request: AcquisitionRequest, profile: str) -> str | None:
    """Reuse exact inputs and native IDs; observation-only metadata is not a processor input."""
    if profile == "tweet":
        from .x_article import ARTICLE_OBSERVATION

        if any(a.role==TWEET_FALLBACK_ROLE for a in request.observation_assets):
            # An unverified snapshot stays out of the native cache.
            return None
        # The verified article body affects the produced document. Other
        # observation-only metadata must preserve existing tweet cache keys.
        article_evidence=tuple(a for a in request.observation_assets
                               if (a.role,a.name)==("provider_record",ARTICLE_OBSERVATION))
        sid=live_status_id(request.locator)
        return request_fingerprint(replace(request,locator=f"https://x.com/i/status/{sid}",
                                           observation_assets=article_evidence),profile)
    if profile not in MULTI_PROFILES:
        request=replace(request,observation_assets=())
    if profile == "publication":
        return request_fingerprint(replace(request, locator=canonical_publication_url(request.locator)), profile)
    if profile == "reddit":
        return request_fingerprint(replace(request, locator=canonical_reddit_url(request.locator)), profile)
    if profile == "youtube":
        key = request_fingerprint(replace(request, locator=canonical_video_url(request.locator),
                                          language=caption_language(request)), profile)
        if request.youtube_audio_fallback:
            # Caption discovery must not download a model or require one.
            # If installed, bind expensive fallback results to actual weights.
            from .model_download import model_download_consent
            with model_download_consent(lambda: False):
                try:
                    model = local_model(request.transcription_model)
                except CoreError:
                    return None
            return fingerprint({"input": key, "model_revision": model.revision})
        return key
    if request.file is not None:
        if profile in {"audio", "video"}:
            model = local_model(request.transcription_model)
            canonical_file = replace(request.file, name="media" + PurePath(request.file.name).suffix.lower())
            key = request_fingerprint(replace(request, file=canonical_file, language=transcription_language(request),
                                              transcription_model=model.name), profile)
            return fingerprint({"input": key, "model_revision": model.revision})
        if profile in VISION_PROFILES or profile == "image":
            # Rename alone does not justify rerunning image OCR or paid vision.
            canonical_file = replace(request.file, name="image" + PurePath(request.file.name).suffix.lower())
            return request_fingerprint(replace(request, file=canonical_file), profile)
        return request_fingerprint(request, profile)
    return None


def produce(request: AcquisitionRequest, *, installation_state: Path | None = None,
            tweet_transport=None, tweet_replay: bool = False,
            tweet_media_cache=None) -> DocumentPacket | tuple[DocumentPacket, ...]:
    profile = validate_request(request)
    def tagged(packet: DocumentPacket):
        metadata = packet.metadata
        return replace(metadata, tags=(*metadata.tags,*request.tags),
                       automated_tags=(*metadata.automated_tags,*request.automated_tags))

    if profile in {"feed", "podcast"}:
        packets = feed(request, podcast=profile == "podcast")
        extras = tuple(a for a in request.evidence if a.role not in {"feed_response", "transcript"})
        return tuple(replace(p, metadata=tagged(p), assets=(*p.assets, *extras),
                             observation_assets=(*p.observation_assets, *request.observation_assets)) for p in packets)
    if profile in VISION_PROFILES:
        return tuple(replace(p, metadata=tagged(p), assets=(*p.assets, *request.evidence),
                             observation_assets=(*p.observation_assets, *request.observation_assets))
                     for p in screenshot(request, profile, installation_state=installation_state))
    if profile == "bookmark":
        assert request.locator is not None
        packet = bookmark(request.locator)
    elif profile == "website":
        packet = website(request)
    elif profile == "tweet":
        assert request.locator is not None
        record=next((a for a in request.evidence if a.role=="tweet_record"),None)
        reply_context = {}
        if record is not None and record.name=="timeline-content.json" and request.tweet_thread and not tweet_replay:
            reply_context["reply_observations"] = {a.name:a.data for a in request.observation_assets
                if a.role=="provider_record" and a.name in {"reply-parent.json","reply-focal.json"}}
        try:
            packet = tweet(request.locator,record=record,include_thread=request.tweet_thread,media_mode=request.tweet_media,
                           image_max_bytes=request.tweet_image_max_bytes,video_max_bytes=request.tweet_video_max_bytes,
                           caption_language=request.tweet_caption_language,article_observations=request.observation_assets,
                           **({"large_media_override": True} if request.large_media_override else {}),
                           **reply_context,
                           **({"media_cache":tweet_media_cache} if tweet_media_cache else {}),
                           **({"request_transport":tweet_transport,"paced_replay":tweet_replay} if tweet_transport is not None else {}))
        except TweetUnavailable:
            snapshot=next((a for a in request.observation_assets if a.role==TWEET_FALLBACK_ROLE),None)
            evidence=next((a for a in request.observation_assets if a.role=="capture_observation" and a.name=="capture.json"),None)
            if snapshot is None or evidence is None:
                raise
            fallback=json.loads(evidence.data)
            meta=fallback["metadata"]
            author=meta.get("author")
            from docsrc.core.storage_layout import tweet_title
            title=tweet_title(snapshot.data.decode("utf-8"),author or "Unknown author")
            packet=snapshot_packet(DocumentMetadata(title,request.locator,
                                      (author,) if author else (),meta.get("published_at")),"visible_post",
                                   replace(snapshot,role="original"),Provenance(TWEET_FALLBACK_PRODUCER,
                                       datetime.fromisoformat(fallback["observed_at"]),"Native X retrieval unavailable"))
            request=replace(request,observation_assets=tuple(a for a in request.observation_assets if a is not snapshot))
    elif profile == "youtube":
        packet = youtube(request, installation_state=installation_state)
    elif profile == "publication":
        packet = publication(request)
    elif profile == "reddit":
        packet = reddit(request)
    else:
        assert request.file is not None
        if profile in {"audio", "video"}:
            packet = transcribe(request, profile)
        elif profile == "image":
            packet = image(request.file)
        elif profile == "subtitles":
            packet = subtitles(request.file)
        elif profile == "book":
            packet = structured_document(request.file, book=True, preserve_layout=request.preserve_layout,
                                         page_markers=request.page_markers, sections=request.sections)
        else:
            packet = document(request.file, preserve_layout=request.preserve_layout,
                              page_markers=request.page_markers, sections=request.sections)
    consumed = {"youtube": {"caption"}, "publication": {"provider_record"}, "reddit": {"provider_record"}, "tweet": {"tweet_record"}}.get(profile, set())
    evidence = tuple(a for a in request.evidence if a.role not in consumed)
    return replace(packet, metadata=tagged(packet), large_media_override=request.large_media_override,
                   assets=(*packet.assets, *evidence),
                   observation_assets=(*packet.observation_assets, *request.observation_assets,
                       *(a for a in request.evidence if profile=="tweet" and a.role=="tweet_record")))
