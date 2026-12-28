"""Best-effort endpoint presentation metadata, independent of durable identity.

The bounded pool reads retained attribution before trying a public lookup.
Only the service writer commits names. No network work holds a transaction.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from html.parser import HTMLParser
import json
import logging
import sqlite3
from threading import Lock
import time
import unicodedata
from urllib.parse import urljoin, urlsplit, urlunsplit

from docsrc.acquisition import network
from docsrc.acquisition.author_urls import YOUTUBE_CHANNEL_ID, youtube_channel_locator
from docsrc.acquisition.media_native import youtube_channel_profile
from docsrc.core.commands import CoreError
from docsrc.core.installation import Installation, open_read_snapshot
from docsrc.core.author_aliases import verified_display
from docsrc.acquisition.tweet_identity import live_status_id, twitter_key_from_url
from docsrc.acquisition.tweet_timeline import twitter_display_name, validate_status
from docsrc.core.collections import require_collection_writable
from docsrc.core.source_directory import endpoints, save_endpoint_profile
from docsrc.acquisition.tweet_fetch import live_media_extension
from docsrc.acquisition.tweet_timeline import HOST, account_created, account_statuses, author_handle, provider_author_url

logger = logging.getLogger(__name__)

PROFILE_BYTES = 128 * 1024
ICON_BYTES = 64 * 1024
HTML_BYTES = 256 * 1024
CACHE_LIMIT = 512
PENDING_LIMIT = 32
SUCCESS_TTL = 24 * 3600
FAILURE_TTL = 15 * 60


def _text(value: object, limit: int, *, multiline: bool = False) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if unicodedata.category(c) != "Cc"
                   or multiline and c in "\n\t").strip()[:limit]


def twitter_profile(url: str) -> dict:
    """FxTwitter v2 profile query; verify the returned native account handle."""
    handle = provider_author_url(url).rsplit("/", 1)[-1]
    data = network.fetch(f"https://{HOST}/2/profile/{handle}", PROFILE_BYTES, HOST,
                         content_type="application/json", accept="application/json",
                         timeout=5, read_seconds=6)
    value = json.loads(data)
    user = value.get("user") if isinstance(value, dict) and value.get("code") == 200 else None
    if not isinstance(user, dict) or not isinstance(user.get("screen_name"), str) or user["screen_name"].lower() != author_handle(url):
        raise ValueError("profile response does not identify the requested X account")
    name = _text(user.get("name"), 256)
    if not name:
        raise ValueError("profile has no display name")
    profile: dict = {"display_name": name, "description": _text(user.get("description"), 512, multiline=True)}
    joined = account_created(user)
    if joined:
        profile["joined_at"] = joined
    if (statuses := account_statuses(user)) is not None:
        profile["statuses_count"] = statuses
    return profile


def _web_origin(url: str) -> str:
    parsed = urlsplit(network.clean_url(url))
    if parsed.scheme != "https" or parsed.port not in (None, 443):
        raise ValueError("favicon origin must use HTTPS")
    return urlunsplit(("https", parsed.netloc, "/", "", ""))


def _same_site(a: str, b: str) -> bool:
    # Do not follow icon tags or redirects to unrelated third-party hosts.
    return (urlsplit(a).hostname or "").removeprefix("www.") == (urlsplit(b).hostname or "").removeprefix("www.")


def _site_fetch(url: str, origin: str, budget: int, types: tuple[str, ...], deadline: float):
    current = url
    for _ in range(3):
        current = network.clean_url(current)
        parsed = urlsplit(current)
        if parsed.scheme != "https" or parsed.port not in (None, 443) or not _same_site(current, origin):
            raise ValueError("favicon lookup outside configured origin")
        current = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        remaining=deadline-time.monotonic()
        if remaining<=0:
            raise TimeoutError("favicon lookup deadline")
        try:
            media, raw = network.fetch(current, budget, parsed.hostname, content_type=types,
                accept=", ".join(types), timeout=min(4,remaining/2), read_seconds=min(5,remaining/2))
            return current, media, raw
        except network.Redirect as redirect:
            current = urljoin(current, redirect.location)
    raise ValueError("favicon redirect limit exceeded")


class _IconLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "link" or len(self.links) >= 8:
            return
        values = dict(attrs)
        rel = (values.get("rel") or "").lower().split()
        if "icon" in rel or "apple-touch-icon" in rel:
            href = values.get("href")
            if href:
                self.links.append(href)


_ICON_TYPES = ("image/png", "image/x-icon", "image/vnd.microsoft.icon", "image/jpeg",
               "image/gif", "image/webp", "application/octet-stream")


def _raster_data(raw: bytes) -> str:
    # Raster-only icons; hostile HTML/SVG is never returned to the browser.
    if raw.startswith(b"\x00\x00\x01\x00") and len(raw) >= 22:
        count = int.from_bytes(raw[4:6], "little")
        if not 1 <= count <= 32 or len(raw) < 6 + 16 * count:
            raise ValueError("invalid icon")
        media = "image/x-icon"
    else:
        extension = live_media_extension(raw)
        media = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}.get(extension)
        if media is None:
            raise ValueError("unsupported favicon format")
    if len(raw) > ICON_BYTES:
        raise ValueError("icon exceeds budget")
    return "data:" + media + ";base64," + base64.b64encode(raw).decode("ascii")


def website_profile(locator: str) -> dict:
    origin = _web_origin(locator)
    deadline=time.monotonic()+15
    # Prefer a published icon link; then try the customary /favicon.ico.
    candidates = []
    try:
        page, _, raw = _site_fetch(origin, origin, HTML_BYTES, ("text/html", "application/xhtml+xml"),deadline)
        parser = _IconLinks()
        parser.feed(raw.decode("utf-8", "replace"))
        for link in parser.links:
            try:
                candidate=network.clean_url(urljoin(page,link))
                if _same_site(candidate,origin) and urlsplit(candidate).scheme=="https":
                    candidates.append(candidate)
            except ValueError:
                continue
    except (OSError, ValueError):
        pass
    candidates = list(dict.fromkeys([*candidates[:2], urljoin(origin, "/favicon.ico")]))
    for url in candidates:
        try:
            _, _, raw = _site_fetch(url, origin, ICON_BYTES, _ICON_TYPES,deadline)
            return {"icon": _raster_data(raw)}
        except (OSError, ValueError):
            continue
    return {}


def _lookup(platform: str, locator: str) -> dict:
    try:
        if platform == "twitter":
            return twitter_profile(locator)
        if platform == "rss":
            return website_profile(locator)
        if platform == "youtube":
            return youtube_channel_profile(locator)
    except (CoreError, OSError, ValueError, TypeError, UnicodeError) as exc:
        if platform == "twitter":
            logger.warning("X display name unavailable (reason=%s, status=%s). Keeping the current label. "
                           "Retry in %d minutes.", type(exc).__name__,
                           getattr(exc, "code", None) if isinstance(getattr(exc, "code", None), int) else None,
                           FAILURE_TTL // 60)
    return {}


def _retained_names(installation: Installation, collection: str, locators: set[str]) -> dict[str, str]:
    """One read-only pass for missing accounts. Never infer authors from text, quotes or replies."""
    from docsrc.core.staging import _timeline_record
    from docsrc.core.filesystem import checked_dir
    names = {}
    with open_read_snapshot(installation.state) as (current, db):
        if current.id != installation.id:
            raise CoreError("installation changed during name recovery")
        require_collection_writable(db, collection)
        missing = {author_handle(url): url for url in locators}
        for handle, url in list(missing.items()):
            # The author/date index allows a newest-first seek per handle.
            for (metadata,) in db.execute("""SELECT v.metadata FROM tweet_match_index t
                    JOIN documents d ON d.id=t.document_id JOIN versions v ON v.id=d.current_version_id
                    WHERE t.author_key=? AND t.status_id IS NOT NULL AND d.collection=?
                    AND d.visibility='active' AND v.kind='tweet'
                    ORDER BY t.timestamp_date DESC,t.rowid DESC""", (handle, collection)):
                label = verified_display(json.loads(metadata), handle)
                suffix = " (@" + handle + ")"
                if label.casefold().endswith(suffix) and (name := twitter_display_name(label[:-len(suffix)], handle)):
                    names[url] = name
                    del missing[handle]
                    break
        if missing:
            for (raw,) in db.execute("""SELECT json_extract(evidence,'$.tweet_preview') FROM admission_audit
                    WHERE collection=? AND json_extract(evidence,'$.tweet_preview.handle') IS NOT NULL
                    ORDER BY assessed_at DESC""", (collection,)):
                preview = json.loads(raw)
                handle = preview["handle"]
                if handle in missing and twitter_key_from_url(preview.get("url")) == handle:
                    if name := twitter_display_name(preview.get("author"), handle):
                        names[missing.pop(handle)] = name
                        if not missing:
                            break
        if missing:
            # Staged requests retain a digest-checked focal status even before acquisition.
            for payload, raw in db.execute("""SELECT p.id,p.plan FROM stage_candidates c
                    JOIN stage_payloads p ON p.id=c.input_payload AND p.candidate_id=c.id AND p.collection=c.collection
                    WHERE c.collection=? AND c.state IN ('inbox','filtered') AND p.status='owned'
                    AND json_extract(p.plan,'$.request.profile')='tweet' ORDER BY c.created_at DESC""", (collection,)):
                request = json.loads(raw)["request"]
                handle = twitter_key_from_url(request["locator"])
                if handle not in missing:
                    continue
                try:
                    directory = installation.staging / payload
                    checked_dir(directory)
                    record = _timeline_record(directory, request)
                    if not record:
                        continue
                    node = validate_status(json.loads(record), expected_id=live_status_id(request["locator"]))
                    author = node["author"]
                    if author["screen_name"].casefold() == handle and (name := twitter_display_name(author.get("name"), handle)):
                        names[missing.pop(handle)] = name
                        if not missing:
                            break
                except (CoreError, OSError, ValueError, TypeError) as exc:
                    logger.debug("Skipped unavailable staged X attribution (reason=%s)", type(exc).__name__)
    return names


@dataclass
class _Entry:
    value: dict
    ready_at: float
    pending: Future | None = None


class SourceProfileCache:
    """Service-local, bounded and lazy. No network fetch on ordinary polls."""
    def __init__(self, installation: Installation | None = None):
        self._installation = installation
        self._recoveries: dict[str, tuple[set[str], Future]] = {}
        self._lock = Lock()
        self._entries: OrderedDict[tuple, _Entry] = OrderedDict()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="docsrc-source-profile")
        self._closed = False
        self._updates: dict[tuple[str, str, str], dict] = {}
        self._next_scan = 0.0

    def _settle(self, now: float) -> None:
        for key, entry in self._entries.items():
            if entry.pending is None or not entry.pending.done():
                continue
            try:
                result = entry.pending.result()
            except Exception as exc:
                logger.warning("Source profile worker failed (platform=%s, reason=%s). Retrying after cooldown.",
                               key[1], type(exc).__name__)
                result = {}
            if result:
                for field in ("joined_at", "statuses_count"):
                    if field in entry.value and field not in result:
                        result[field] = entry.value[field]
                entry.value = result
                if key[1] in {"youtube", "twitter"} and result.get("display_name"):
                    self._updates[key] = result
            entry.ready_at = now + (SUCCESS_TTL if result else FAILURE_TTL)
            entry.pending = None

    def flush(self, db: sqlite3.Connection) -> None:
        """Only the service writer touches SQLite. Never hold the cache lock during a write."""
        with self._lock:
            self._settle(time.monotonic())
            updates = self._updates
            self._updates = {}
        if not updates:
            return
        try:
            with db:
                for key, profile in updates.items():
                    # A live poll may have supplied a newer name while this lookup was in flight.
                    if key[1] == "twitter" and db.execute("""SELECT 1 FROM endpoint_profiles
                            WHERE collection=? AND platform=? AND locator=?""", key).fetchone():
                        continue
                    save_endpoint_profile(db, *key, profile)
        except Exception:
            with self._lock:
                self._updates = {**updates, **self._updates}
            raise

    def _backfill_twitter(self, db: sqlite3.Connection, collection: str, definition: dict, schedule: dict) -> bool:
        require_collection_writable(db, collection)
        saved = {r[0] for r in db.execute("""SELECT locator FROM endpoint_profiles
            WHERE collection=? AND platform='twitter'""", (collection,))}
        missing = {ep.locator: ep for ep in endpoints(definition) if ep.locator not in saved}
        work = self._recoveries.get(collection)
        if work is None:
            now = time.monotonic()
            with self._lock:
                due = {url for url in missing if not (entry := self._entries.get((collection, "twitter", url)))
                       or (entry.pending is None and entry.ready_at <= now)}
            if not due:
                return False
            if len(self._recoveries) < PENDING_LIMIT:
                self._recoveries[collection] = due, self._executor.submit(_retained_names, self._installation, collection, due)
            return True
        due, future = work
        if not future.done():
            return True
        del self._recoveries[collection]
        recovered = future.result()
        with db:
            for url, name in recovered.items():
                if url in missing and url in due:
                    save_endpoint_profile(db, collection, "twitter", url, {"display_name": name})
        unresolved = [{"platform": "twitter", "locator": url, "label": ep.label, "status": "monitoring"}
                      for url, ep in missing.items() if url in due and url not in recovered
                      and not schedule.get(url, {}).get("protected")]
        if unresolved:
            self.profiles(collection, {"items": [{"endpoints": unresolved}]})
            # A full network queue must not start another library scan for the same batch.
            with self._lock:
                waiting = {ep["locator"] for ep in unresolved
                           if not (entry := self._entries.get((collection, "twitter", ep["locator"])))
                           or (entry.pending is None and entry.ready_at <= time.monotonic())}
            if waiting:
                self._recoveries[collection] = waiting, future
        return bool(unresolved or missing.keys() - due)

    def maintain(self, db: sqlite3.Connection) -> None:
        """Backfill tracked accounts without waiting for a dashboard visit."""
        self.flush(db)
        now = time.monotonic()
        if now < self._next_scan:
            return
        self._next_scan = now + 60
        active = set()
        for collection, raw, schedule in db.execute("""SELECT i.collection,i.definition,
                CASE WHEN json_extract(i.definition,'$.kind')='twitter'
                THEN json_extract(r.counts,'$.author_schedule') END
                FROM connector_instances i JOIN connector_runtime r ON r.instance_id=i.id
                WHERE json_extract(i.definition,'$.kind') IN ('youtube','twitter')
                AND i.collection NOT IN (SELECT collection FROM collection_transfers)"""):
            definition = json.loads(raw)
            if definition["kind"] == "twitter":
                active.add(collection)
                if self._installation and self._backfill_twitter(db, collection, definition, json.loads(schedule or "{}")):
                    self._next_scan = now + 1
                continue
            channels = [{"platform": ep.platform, "locator": ep.locator, "status": "monitoring"}
                        for ep in endpoints(definition)]
            result = self.profiles(collection, {"items": [{"endpoints": channels}]}, db=db)
            if result["pending"]:
                self._next_scan = now + 1

        for collection in self._recoveries.keys() - active:
            self._recoveries.pop(collection)[1].cancel()

    def twitter_counts(self, collection: str) -> dict[str, int]:
        """Read cached public counts only. Never enqueue a profile request here."""
        with self._lock:
            self._settle(time.monotonic())
            return {locator.lower():entry.value["statuses_count"]
                    for (scope,platform,locator),entry in self._entries.items()
                    if scope==collection and platform=="twitter" and "statuses_count" in entry.value}

    def author_names(self, collection: str) -> dict[str, str]:
        """Alias suggestions only consume profiles the presentation cache already has."""
        with self._lock:
            self._settle(time.monotonic())
            return {locator.rsplit("/",1)[-1].casefold():entry.value["display_name"]
                    for (scope,platform,locator),entry in self._entries.items()
                    if scope==collection and platform=="twitter" and entry.value.get("display_name")}

    def profiles(self, collection: str, directory: dict, *, platform: str | None = None,
                 db: sqlite3.Connection | None = None) -> dict:
        """Read immediately, scheduling bounded work for tracked endpoints."""
        selected_platform = platform
        saved_x = {p["locator"] for p in directory.get("profiles", []) if p["platform"] == "twitter"}
        fresh = set()
        if db is not None:
            require_collection_writable(db, collection)
            fresh = {r[0] for r in db.execute("""SELECT locator FROM endpoint_profiles
                WHERE collection=? AND platform='youtube' AND checked_at>?""",
                (collection, time.time() - SUCCESS_TTL))}
        now = time.monotonic()
        items, pending = [], False
        with self._lock:
            self._settle(now)
            active = sum(e.pending is not None for e in self._entries.values())
            for source in directory["items"]:
                for endpoint in source["endpoints"]:
                    platform, locator = endpoint["platform"], endpoint["locator"]
                    if platform not in {"twitter", "rss", "youtube"} or (selected_platform and platform != selected_platform):
                        continue
                    if platform == "rss":
                        try:
                            origin = _web_origin(locator)
                        except ValueError:
                            continue
                        # A Substack endpoint has a known platform icon. It does
                        # not require a site request just to display that icon.
                        host = urlsplit(origin).hostname or ""
                        if host == "substack.com" or host.endswith(".substack.com"):
                            continue
                        key = (collection, platform, origin)
                        request = origin
                    elif platform == "youtube":
                        if locator in fresh:
                            continue
                        try:
                            if not YOUTUBE_CHANNEL_ID.fullmatch(youtube_channel_locator(locator)):
                                continue
                        except ValueError:
                            continue
                        key = (collection, platform, locator)
                        request = locator
                    else:
                        key = (collection, platform, locator)
                        label = endpoint.get("label", "")
                        request = "https://x.com/" + label[1:] if label.startswith("@") else locator
                        try:
                            if author_handle(request) != author_handle(locator):
                                request = locator
                        except ValueError:
                            request = locator
                    entry = self._entries.get(key)
                    tracked = endpoint["status"] != "removed" and not endpoint.get("protected")
                    if platform == "twitter" and db is not None and self._installation:
                        # The service owns local recovery and fallback ordering, including on cold GETs.
                        if (tracked and endpoint["status"] != "pending" and locator not in saved_x
                                and (not entry or entry.value or entry.ready_at <= now)):
                            pending = True
                            self._next_scan = 0
                        tracked = False
                    if entry is None and tracked and not self._closed:
                        while len(self._entries) >= CACHE_LIMIT:
                            oldest = next((k for k,e in self._entries.items() if e.pending is None), None)
                            if oldest is None:
                                break
                            self._entries.pop(oldest)
                        if len(self._entries) < CACHE_LIMIT:
                            entry = self._entries[key] = _Entry({}, 0)
                    if entry is None:
                        continue
                    self._entries.move_to_end(key)
                    if tracked and entry.ready_at <= now and entry.pending is None and not self._closed:
                        if active < PENDING_LIMIT:
                            entry.pending = self._executor.submit(_lookup, platform, request)
                            active += 1
                        else:
                            pending = True
                    pending |= tracked and entry.pending is not None
                    if entry.value:
                        items.append({"platform": platform, "locator": locator, **entry.value})
        # A committed name takes precedence over transient icons and X profile details.
        by_key = {(item["platform"], item["locator"]): item for item in items}
        for saved in directory.get("profiles", []):
            key = saved["platform"], saved["locator"]
            if selected_platform and key[0] != selected_platform:
                continue
            by_key[key] = {**by_key.get(key, {}), **saved}
        return {"items": list(by_key.values()), "pending": pending}

    def close(self):
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=True)
