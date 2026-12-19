"""Pre-acquisition identity hints using the original profile/native ID functions.

Only identities known before retrieval are returned. The final packet identity
is independently checked at admission, including redirects and multi-output results.
"""
from __future__ import annotations

from docsrc.core.models import AcquisitionRequest, DocumentIdentity
from .dispatch import resolve_profile, resolve_reference_profile
from .media_native import video_id
from .providers import publication_locator, reddit_id
from .tweet_identity import live_status_id
from .web import _without_fragment


def acquisition_identity(request: AcquisitionRequest) -> DocumentIdentity | None:
    profile = resolve_profile(request)
    original = request.file
    if original is not None:
        if profile not in {"tweet-screenshot", "clipping"}:
            return DocumentIdentity("file", original.digest)
        return None
    assert request.locator is not None
    return _url_identity(request.locator, profile)


def reference_identity(locator: str | None, requested: str, file_name: str | None,
                       file_digest: str | None) -> DocumentIdentity | None:
    """Resolve the same hint from a registered input manifest without reading its bytes."""
    profile = resolve_reference_profile(locator, requested, file_name)
    if locator is not None:
        return _url_identity(locator, profile)
    if file_digest is not None and profile not in {"tweet-screenshot", "clipping"}:
        return DocumentIdentity("file", file_digest)
    return None


def _url_identity(locator: str, profile: str) -> DocumentIdentity | None:
    if profile=="tweet":
        return DocumentIdentity("tweet_status",live_status_id(locator))
    if profile=="youtube":
        return DocumentIdentity("youtube_video",video_id(locator))
    if profile=="publication":
        namespace,identifier=publication_locator(locator)
        return DocumentIdentity("pubmed" if namespace=="pmid" else namespace,identifier)
    if profile=="reddit":
        return DocumentIdentity("reddit_post",reddit_id(locator))
    if profile=="bookmark":
        return DocumentIdentity("bookmark",locator)
    if profile=="website":
        return DocumentIdentity("web",_without_fragment(locator))
    return None
