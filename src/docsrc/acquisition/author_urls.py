"""Normalize public author/channel routes without following untrusted URLs."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import quote, unquote, urlsplit

YOUTUBE_CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
YOUTUBE_HOST = "www.youtube.com"
YOUTUBE_HOSTS = frozenset({"youtube.com", YOUTUBE_HOST, "m.youtube.com"})
YOUTUBE_PREFIXES = frozenset({"channel", "c", "user"})
YOUTUBE_TABS = frozenset({"featured", "videos", "shorts", "streams", "live", "playlists",
                          "community", "posts", "channels", "about", "podcasts", "store"})
TWITTER_HOSTS = frozenset({"x.com", "twitter.com", "www.x.com", "www.twitter.com",
                          "mobile.twitter.com", "mobile.x.com"})
TWITTER_TABS = frozenset({"with_replies", "media", "likes", "highlights", "articles"})


def profile_route(value: str, *, hosts: frozenset[str], tabs: frozenset[str],
                  prefixes: frozenset[str] = frozenset(),
                  case_insensitive_routes: bool = False) -> tuple[str, ...]:
    """Return only identity path segments, dropping query, fragment and known tab."""
    if not isinstance(value, str):
        raise ValueError("expected a public profile URL")
    value = value.strip()
    if not value or len(value) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("invalid profile URL")
    # A copied address without its scheme is also unambiguous after host validation.
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
        value = "https://" + value
    url = urlsplit(value)
    if (url.scheme.lower() not in {"http", "https"} or url.netloc.lower() not in hosts
            or not url.path.startswith("/") or "\\" in url.path):
        raise ValueError("expected a public profile URL on the supported host")
    path = url.path[1:].removesuffix("/")
    parts = []
    for raw in path.split("/"):
        if re.search(r"%(?![0-9a-fA-F]{2})", raw):
            raise ValueError("invalid escaped profile URL")
        part = unquote(raw, errors="strict")
        if (not part or part in {".", ".."} or any(c in "/\\?#%:" or c.isspace()
                or unicodedata.category(c).startswith("C") for c in part)):
            raise ValueError("invalid profile path")
        parts.append(part)
    prefix = parts[0].lower() if case_insensitive_routes else parts[0]
    count = 2 if prefix in prefixes else 1
    last = parts[-1].lower() if case_insensitive_routes else parts[-1]
    if len(parts) == count + 1 and last in tabs:
        parts.pop()
    if len(parts) != count:
        raise ValueError("expected a profile URL, not an individual post or video")
    return tuple(parts)


def youtube_channel_locator(value: str) -> str:
    """Return a stable ID directly or the sanitized channel URL for one lookup."""
    value = value.strip() if isinstance(value, str) else ""
    if YOUTUBE_CHANNEL_ID.fullmatch(value):
        return value
    try:
        parts = profile_route(value, hosts=YOUTUBE_HOSTS, tabs=YOUTUBE_TABS,
                              prefixes=YOUTUBE_PREFIXES)
        if parts[0] == "channel":
            if YOUTUBE_CHANNEL_ID.fullmatch(parts[1]):
                return parts[1]
            raise ValueError("invalid channel ID")
        if len(parts) == 1 and parts[0].startswith("@"):
            name = parts[0][1:]
        elif len(parts) == 2 and parts[0] in {"c", "user"}:
            name = parts[1]
        else:
            raise ValueError("not a channel route")
        if not 1 <= len(name) <= 128 or not all(c.isalnum() or c in "._-" or
                unicodedata.category(c).startswith("M") for c in name):
            raise ValueError("invalid channel handle")
        return "https://" + YOUTUBE_HOST + "/" + "/".join(quote(p, safe="@._-") for p in parts)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("expected a YouTube channel URL or UC channel ID") from exc
