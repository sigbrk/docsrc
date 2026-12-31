"""Original live tweet acquisition; transport, media storage and rendering are injected."""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import urllib.error
from typing import Callable
from contextlib import nullcontext
from urllib.parse import urlparse, urlsplit, urljoin

from .network import (Redirect, clean_url, fetch, failure_detail, error_json_preview,
                      MAX_ERROR_JSON_BYTES, ProviderBody, rate_limit_details)
from .provider_read import request_observer

from .tweet_identity import live_status_id, live_node_id, live_date_fields, normalize_twitter_author_key, twitter_key_from_url


class TweetResponse(bytes):
    """Keep wire evidence and its origin alongside a provider's parsed representation."""
    origin: str
    parsed: dict

    def __new__(cls, raw: bytes, origin: str, parsed: dict):
        value = super().__new__(cls, raw)
        value.origin = origin
        value.parsed = parsed
        return value


LIVE_TWEET_SETTINGS = {
    'translateToLanguage': 'en', 'includeTweetDate': True,
    'mediaMode': 'all', 'mediaWidth': 600, 'imageSize': 'medium',
    'downloadMediaLocally': True, 'mediaAttachmentsFolder': 'reference/tweets/assets',
    'includeCommunityNote': True, 'includeMetrics': False,
    'includeAuthorBio': False, 'metadataAtTop': False,
}
MAX_QUOTE_DEPTH = 12
LIVE_JSON_TIMEOUT = 15
LIVE_JSON_LIMIT = 32 * 1024 * 1024
LIVE_MEDIA_LIMIT = 256 * 1024 * 1024


def live_check_http_url(url, media=False):
    p = urlparse(url)
    host = p.hostname or ''
    allowed = (host == 'twimg.com' or host.endswith('.twimg.com')) if media else host in ('api.fxtwitter.com', 'publish.twitter.com')
    if p.scheme != 'https' or not allowed or p.username or p.password or p.port not in (None, 443):
        raise ValueError('unexpected tweet API/media URL')


def check_api_retryable_status(url: str, data: bytes) -> None:
    """FxTwitter can report transient HTTP errors in an HTTP-success JSON response."""
    if urlsplit(url).hostname != "api.fxtwitter.com":
        return
    try:
        obj=json.loads(data)
    except (ValueError,UnicodeError,RecursionError):
        return
    code=obj.get("code") if isinstance(obj,dict) else None
    if type(code) is not int or not 400 <= code <= 599:
        return
    headers=data.headers if isinstance(data,ProviderBody) else None
    error=urllib.error.HTTPError(url,code,"FxTwitter API error",headers,None)
    error.api_status=code
    if code == 429:
        error.retry_seconds = rate_limit_details(obj)[1]
    # Keep only error fields from a successful HTTP envelope. Never retain
    # tweets, profile data or the paging cursor as diagnostics.
    if len(data)<=MAX_ERROR_JSON_BYTES:
        fields={k:obj[k] for k in ("code","message","error","errors","detail","reason","description") if k in obj}
        error.body_json=error_json_preview(fields,urlsplit(url).query)
    else:
        error.body_note="FxTwitter response exceeds the error preview limit."
    if observer:=request_observer.get():
        observer.api_error(error)
    # The timeline uses the same retry, credential and cooldown rules for an
    # error envelope as for an HTTP failure. Other routes have local fallbacks.
    if code in (408,429) or code>=500 or urlsplit(url).path.endswith("/statuses"):
        raise error


def live_http(url: str, *, media: bool = False, retries: int = 2,
              limit: int | None = None, request_scope=None) -> bytes:
    """Original allowlist/retry policy on the shared public-origin transport."""
    live_check_http_url(url, media)
    limit = limit if limit is not None else (LIVE_MEDIA_LIMIT if media else LIVE_JSON_LIMIT)
    if retries < 1 or limit < 1:
        raise ValueError('invalid tweet request budget')
    # Keep the original ingestor's headers and timeout policy. This is still
    # the single bounded public-address-validated transport, not urllib
    # proxy/redirect fallback.
    timeout = 60 if media else LIVE_JSON_TIMEOUT
    for attempt in range(retries):
        try:
            current = clean_url(url,provider_request=True)
            for _ in range(4):
                live_check_http_url(current, media)
                try:
                    with request_scope(current) if request_scope else nullcontext():
                        data = fetch(current, limit, urlsplit(current).hostname or '',
                                     allow_redirects=True, http_errors=True,
                                     **({"capture_error_json":True} if not media and request_scope is not None else {}),
                                     user_agent="ingest-source/1.0 (local tweet archive)",
                                     accept="*/*" if media else "application/json",
                                     timeout=timeout, read_seconds=timeout*3)
                        if not isinstance(data, bytes):
                            raise ValueError('unexpected tweet response')
                        if not media and request_scope is not None:
                            check_api_retryable_status(current,data)
                        return data
                except Redirect as redirect:
                    current = clean_url(urljoin(current, redirect.location))
            raise ValueError('tweet redirect limit exceeded')
        except urllib.error.HTTPError as exc:
            if exc.code not in (408, 500, 502, 503, 504) or attempt + 1 == retries:
                raise
        except OSError:
            if attempt + 1 == retries:
                raise
        time.sleep(1)
    raise ValueError('tweet request exhausted')


def live_media_extension(b):
    if b.startswith(b'\xff\xd8\xff'): return 'jpg'
    if b.startswith(b'\x89PNG\r\n\x1a\n'): return 'png'
    if b.startswith((b'GIF87a', b'GIF89a')): return 'gif'
    if b.startswith(b'RIFF') and b[8:12] == b'WEBP': return 'webp'
    if len(b) >= 12 and b[4:8] == b'ftyp':
        brand = b[8:12]
        if brand in (b'avif', b'avis'): return 'avif'
        if brand in (b'heic', b'heix', b'mif1', b'msf1'): return 'heic'
        return 'mov' if brand == b'qt  ' else 'mp4'
    if b.startswith(b'\x1a\x45\xdf\xa3'): return 'webm'
    raise ValueError('unsupported or invalid image/video response')


def image_request_url(url: str, size: str) -> str:
    from urllib.parse import parse_qsl, urlencode, urlunparse
    parts = urlparse(url)
    if parts.hostname != "pbs.twimg.com":
        return url
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["name"] = size
    return urlunparse(parts._replace(query=urlencode(query)))


class TweetRequestNeeded(Exception):
    """A resumable archive transport needs one more provider response."""
    def __init__(self, url: str, limit: int):
        super().__init__("Tweet acquisition is waiting for a provider request.")
        self.url, self.limit = url, limit


class TweetUnavailable(ValueError):
    """The live provider and its applicable fallbacks returned no usable post."""


class LiveTweetFetcher:
    def __init__(self, settings: dict, *, transport: Callable[..., bytes],
                 archive_media: Callable[[bytes, str], str],
                 embed_local: Callable[[str, str], str],
                 clock: Callable[[], str],
                 warn: Callable[[str], None],
                 escape_text: Callable[[str], str] = lambda value: value,
                 remote_embed: Callable[[str, str], str] | None = None,
                 paced_replay: bool = False,
                 preferred_media_urls: dict[str, str] | None = None):
        self.settings = settings
        self.transport = transport
        self.archive_media = archive_media
        self.embed_local = embed_local
        self.clock = clock
        self.warn = warn
        self.escape_text = escape_text
        self.remote_embed = remote_embed
        self.paced_replay = paced_replay
        self.preferred_media_urls = preferred_media_urls or {}
        self.downloads: dict[str, str] = {}
        self.failed_downloads: set[str] = set()
        self.responses: list[dict] = []
        self.raw_responses: list[tuple[str, bytes]] = []
        self.media: list[dict] = []
        self.focal: dict | None = None
        self.thread_nodes_rendered: list[dict] = []
        self.provider_failures: list[str] = []
        self.quoted_articles: dict[int, tuple[str, dict | None]] = {}

    def request_json(self, url, retries=2):
        raw = self.transport(url, retries=retries)
        if isinstance(raw, TweetResponse):
            url, obj = raw.origin, raw.parsed
        else:
            obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError('invalid tweet API response')
        # Immutable evidence: clone before adding translations to API objects.
        self.responses.append({'url': url, 'response': json.loads(json.dumps(obj))})
        self.raw_responses.append((url, raw))
        return obj

    def fx_json(self, endpoint, *, translated=True):
        lang = self.settings['translateToLanguage'] if translated else ''
        for suffix in (('/' + lang, '') if lang else ('',)):
            try:
                result = self.request_json('https://api.fxtwitter.com' + endpoint + suffix)
                if result.get('code') == 200:
                    return result
                code = result.get("code")
                if code == 429:
                    raise urllib.error.HTTPError("https://api.fxtwitter.com",429,"rate limited",None,None)
                self.provider_failures.append(f"API code {code}" if type(code) is int and 100<=code<=599 else "invalid FxTwitter API response")
            except TweetRequestNeeded:
                raise
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                    raise  # no translation/fallback loop while rate limited
                self.provider_failures.append(failure_detail(exc))
        return None

    @staticmethod
    def text(node):
        translated = node.get('translation') or {}
        return str(translated.get('text') or node.get('text') or '')

    def translate(self, node):
        lang = self.settings['translateToLanguage']
        if not lang:
            return
        for t in (node, node.get('quote')):
            if not isinstance(t, dict) or not live_node_id(t) or t.get('translation') or str(t.get('lang') or '').lower() == lang:
                continue
            try:
                response = self.request_json('https://api.fxtwitter.com/i/status/' + live_node_id(t) + '/' + lang)
                item = response.get('tweet') or {}
                if response.get('code') == 200 and live_node_id(item) == live_node_id(t) and item.get('translation'):
                    t['translation'] = item['translation']
            except TweetRequestNeeded:
                raise
            except Exception:
                pass  # translation is best effort; retain original text

    @staticmethod
    def attachment_urls(node, mode="all"):
        media = node.get('media') or {}
        if mode == 'none' or not isinstance(media, dict):
            return []
        photos = media.get('photos') or []
        videos = media.get('videos') or []
        items = photos if mode == 'images' else (photos + videos or media.get('all') or [])
        return list(dict.fromkeys(m['url'] for m in items if isinstance(m, dict) and isinstance(m.get('url'), str) and m['url']))

    def media_urls(self, node):
        return self.attachment_urls(node,self.settings["mediaMode"])

    def download(self, url: str, kind: str | None = None, limit: int | None = None) -> str:
        if url in self.downloads:
            return self.downloads[url]
        if url in self.failed_downloads:
            raise ValueError('media request already failed in this capture')
        try:
            live_check_http_url(url, True)
            data = self.transport(url, media=True, **({"limit": limit} if limit is not None else {}))
            extension = live_media_extension(data)
            if kind is not None and ((extension in {"mp4","mov","webm"}) != (kind == "video")):
                raise ValueError("media bytes do not match configured type")
            self.downloads[url] = self.archive_media(data, extension)
        except Exception:
            self.failed_downloads.add(url)
            raise
        return self.downloads[url]

    def media_kind(self, node, url: str) -> str | None:
        media = node.get("media") or {}
        if not isinstance(media, dict):
            return None
        for key, kind in (("photos","image"),("videos","video")):
            if any(isinstance(m,dict) and m.get("url")==url for m in (media.get(key) or [])):
                return kind
        for m in media.get("all") or []:
            if isinstance(m,dict) and m.get("url")==url:
                if m.get("type") in {"photo","image"}:
                    return "image"
                if m.get("type") in {"video","gif","animated_gif"}:
                    return "video"
        return None

    def media_embed(self, url, kind: str | None = None):
        sized = image_request_url(url,self.settings["imageSize"])
        width = int(self.settings['mediaWidth'])
        suffix = f'|{width}' if width else ''
        record = {'url': url, 'requested_url': sized}
        self.media.append(record)
        kinds = self.settings.get("downloadMediaKinds")
        selected = self.settings['downloadMediaLocally'] and (kinds is None or kind in kinds
            or kind is None and set(kinds)=={"image","video"})
        limit = (min(self.settings["imageMaxBytes"],self.settings["videoMaxBytes"]) if kind is None
            else self.settings["imageMaxBytes" if kind=="image" else "videoMaxBytes"]) if kinds is not None else None
        if selected:
            preferred=self.preferred_media_urls.get(url)
            attempts=(preferred,sized,url) if preferred in (sized,url) else (sized,url)
            for attempt in dict.fromkeys(attempts):
                try:
                    local = self.download(attempt, kind if kinds is not None else None, limit)
                    record.update(requested_url=attempt, local_path=local)
                    record.pop('error', None)
                    return self.embed_local(local, suffix)
                except Exception as exc:
                    record['error'] = failure_detail(exc)
        if not selected:
            record["skipped"] = "media_policy"
        if self.remote_embed is not None:
            return self.remote_embed(sized, suffix)
        return f'![Embedded Media{suffix}]({sized})'

    def render(self, node, depth=0):
        text = self.text(node)
        if depth and id(node) in self.quoted_articles:
            from .x_article import render_quoted_article
            identifier, article = self.quoted_articles[id(node)]
            result = render_quoted_article(text, identifier, article,
                lambda url: self.media_embed(url, "image"))
        else:
            result = self.escape_text(text)
        for url in self.media_urls(node):
            result += '\n\n' + self.media_embed(url, self.media_kind(node,url))
        quote = node.get('quote')
        if isinstance(quote, dict) and depth < MAX_QUOTE_DEPTH:
            author = quote.get('author') or {}
            who = self.escape_text(str(author.get('screen_name') or author.get('name') or 'Unknown'))
            link = ""
            if self.settings.get("includeQuoteLinks") and (sid := live_node_id(quote)):
                link = f" [source](https://x.com/i/web/status/{sid})"
            result += f'\n\n> [!quote] Quoting @{who}{link}\n> ' + self.render(quote, depth+1).replace('\n', '\n> ')
        if self.settings['includeCommunityNote'] and isinstance(node.get('community_note'), str) and node['community_note']:
            result += '\n\n> [!warning] Community Note:\n> ' + self.escape_text(node['community_note']).replace('\n', '\n> ')
        return result

    def render_thread(self, thread: list[dict], focal_id: str, focal_handle: str, *,
                      rendered: list[str] | None = None) -> list[str]:
        from .tweet_render import attributed_thread
        posts=[self.render(node) for node in thread] if rendered is None else rendered
        return attributed_thread(thread,focal_id,focal_handle,posts,escape=self.escape_text)

    @staticmethod
    def thread_nodes(response: dict, focal: dict, sid: str) -> list[dict]:
        thread = [t for t in (response.get("thread") or []) if isinstance(t, dict)]
        # De-duplicate repeated statuses while preserving provider order.
        seen = set()
        unique = []
        for t in thread or [focal]:
            tid = live_node_id(t)
            if tid and tid in seen:
                continue
            if tid:
                seen.add(tid)
            # The thread may have a condensed copy of the selected status.
            # Preserve its long text and the quote on the full status together.
            if tid == sid and not t.get("quote") and isinstance(focal.get("quote"), dict):
                t = {**t, "quote": focal["quote"]}
            unique.append(t)
        if sid not in seen:
            unique.append(focal)
        return unique

    @staticmethod
    def parent(node):
        reply = node.get('replying_to')
        if isinstance(reply, dict):
            return str(reply.get('post') or node.get('replying_to_status') or ''), str(reply.get('screen_name') or '').lower()
        return str(node.get('replying_to_status') or ''), str(reply or '').lower()

    def fx_data(self, url, sid):
        # Prefer the un-translated thread endpoint: it preserves long posts.
        thread_response = self.fx_json('/2/thread/' + sid, translated=False)
        focal = (thread_response or {}).get('status')
        if isinstance(focal, dict) and live_node_id(focal) == sid:
            author = focal.get('author') or thread_response.get('author') or {}
            thread = self.thread_nodes(thread_response, focal, sid)
            # A successful thread response can stop at the immediate parent.
            entry = next(t for t in thread if live_node_id(t) == sid)
            self.fill_parents(thread, focal if self.parent(focal)[0] else entry, sid)
        else:
            response = self.fx_json('/i/status/' + sid)
            focal = (response or {}).get('tweet')
            if not isinstance(focal, dict) or live_node_id(focal) != sid:
                raise ValueError('FxTwitter did not return the requested status')
            author = focal.get('author') or {}
            thread = [focal]
            # Cross-author parents provide verified conversation context.
            for node in self.parent_chain(focal, {sid}, 49):
                thread.insert(0, node)
        for t in thread:
            self.translate(t)
        return self._fx_result(url,sid,focal,author,thread)

    def parent_chain(self, current, seen, limit, *, known=None):
        for _ in range(limit):
            parent, handle = self.parent(current)
            if not re.fullmatch(r'\d{1,25}', parent) or parent in seen:
                return
            node = known.get(parent) if known is not None else None
            if node is None:
                result = self.fx_json('/i/status/' + parent)
                node = (result or {}).get('tweet')
            if not isinstance(node, dict) or live_node_id(node) != parent:
                return
            actual = normalize_twitter_author_key((node.get('author') or {}).get('screen_name'))
            expected = normalize_twitter_author_key(handle)
            if expected and actual and expected != actual:
                return
            yield node
            seen.add(parent)
            current = node
            if known is None and not self.paced_replay:
                time.sleep(.5)

    def fill_parents(self, thread, current, sid, *, retained=None, validate=None):
        known = {live_node_id(node): node for node in thread}
        present = set(known)
        if retained is not None:
            known.setdefault(live_node_id(retained), retained)
        child_id = sid
        for node in self.parent_chain(current, {sid}, 49, known=known):
            parent = validate(node) if validate else node
            parent_id = live_node_id(parent)
            if parent_id not in present:
                position = next(i for i, item in enumerate(thread) if live_node_id(item) == child_id)
                thread.insert(position, parent)
                present.add(parent_id)
            child_id = parent_id

    def from_approved_reply(self, url, focal, observations):
        """Retrieve available context while keeping the approved focal revision."""
        from .tweet_timeline import retained_reply_context, validate_status, status_time, _resolved_reference

        sid = live_status_id(url)
        focal = validate_status(focal, expected_id=sid)
        author = focal["author"]
        handle = normalize_twitter_author_key(author["screen_name"])
        if handle != twitter_key_from_url(url):
            raise ValueError("retained reply author does not match requested status")
        reference, retained_parent = retained_reply_context(focal, observations)
        thread = [focal]
        thread_lookup_ok = False
        try:
            response = self.fx_json('/2/thread/' + sid, translated=False)
            if response:
                observed = validate_status(response.get("status"), expected_id=sid)
                if (normalize_twitter_author_key(observed["author"]["screen_name"]) == handle
                        and status_time(observed) == status_time(focal)):
                    reference = reference or _resolved_reference(focal, observed)
                    thread = []
                    for node in self.thread_nodes(response, focal, sid):
                        try:
                            thread.append(focal if live_node_id(node) == sid else validate_status(node))
                        except (ValueError, TypeError, AttributeError, OverflowError):
                            continue
                    thread_lookup_ok = True
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            pass

        if reference:
            # Fill gaps in the focal ancestry, reusing both the thread
            # response and the verified parent retained at discovery.
            current = {**focal, "replying_to":{"post":reference["id"],"screen_name":reference["handle"]}}
            try:
                self.fill_parents(thread, current, sid, retained=retained_parent, validate=validate_status)
            except (OSError, ValueError, TypeError, AttributeError, OverflowError):
                pass
        result = self._fx_result(url, sid, focal, author, thread)
        result["capture"] = dict(schema_version=1, fetched_at=self.clock(), requested_url=url,
            thread_lookup_ok=thread_lookup_ok, provider="fxtwitter" if len(thread)>1 else "fxtwitter-timeline",
            responses=self.responses, media=self.media, media_inventory="available")
        return result

    def _fx_result(self,url,sid,focal,author,thread,*,lookup_quotes=True):
        rendered_focal = next((t for t in thread if live_node_id(t) == sid), focal)
        handle = str(author.get('screen_name') or '')
        canonical_url = focal.get('url') or url
        if live_status_id(canonical_url) != sid:
            raise ValueError('FxTwitter returned a different status URL')
        if not normalize_twitter_author_key(handle):
            handle = twitter_key_from_url(canonical_url)
        self.focal = focal
        self.thread_nodes_rendered = thread
        # Finish provider lookups before rendering any media. Historical
        # replay pauses here to obtain each missing response under quota.
        from .x_article import focal_article_id, prepare_quoted_articles
        if lookup_quotes and not focal_article_id(focal):
            self.quoted_articles = prepare_quoted_articles(thread, self.transport, self.raw_responses)
        date, iso = live_date_fields(focal.get('created_at'), self.settings['includeTweetDate'])
        return dict(url=canonical_url, author_name=author.get('name') or handle or 'Unknown',
                    author_screen_name=handle, author_url='https://x.com/'+handle if handle else '',
                    tweet_text=self.text(rendered_focal), thread_texts=self.render_thread(thread,sid,handle),
                    tweet_date=date, tweet_date_iso=iso, media_urls=[], community_note=None,
                    metrics={k: focal.get(k) or 0 for k in ('likes','reposts','replies','views','bookmarks')},
                    author_bio={k: author.get(k) or default for k, default in (('description',''),('location',''),('followers',0))})

    def oembed_data(self, url, sid):
        from html.parser import HTMLParser
        from urllib.parse import urlencode
        # Parse only the actual tweet paragraph and anchors in its blockquote.
        class TweetHTML(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.inside = self.paragraph = self.anchor = False
                self.body = []; self.links = []; self.current = []
            def handle_starttag(self, tag, attrs):
                if tag == 'blockquote' and 'twitter-tweet' in dict(attrs).get('class','').split(): self.inside = True
                if self.inside:
                    if tag == 'p': self.paragraph = True
                    if tag == 'br' and self.paragraph: self.body.append('\n')
                    if tag == 'a': self.anchor = True; self.current = []
            def handle_endtag(self, tag):
                if tag == 'p': self.paragraph = False
                if tag == 'a' and self.anchor: self.links.append(''.join(self.current)); self.anchor = False
                if tag == 'blockquote': self.inside = False
            def handle_data(self, value):
                if self.inside and self.paragraph: self.body.append(value)
                if self.inside and self.anchor: self.current.append(value)
        obj = self.request_json('https://publish.twitter.com/oembed?' + urlencode({'url':url,'omit_script':'true'}), retries=3)
        actual = obj.get('url') or url
        if live_status_id(actual) != sid: raise ValueError('oEmbed returned a different status URL')
        parser = TweetHTML(); parser.feed(obj.get('html') or '')
        text = re.sub(r'(?:\s*https://t\.co/\w+)+\s*$', '', ''.join(parser.body)).strip()
        if not text: raise ValueError('oEmbed returned no tweet text')
        date = None; iso = None
        for link in reversed(parser.links):
            for fmt in ('%B %d, %Y','%b %d, %Y'):
                try:
                    iso = dt.datetime.strptime(link.strip(),fmt).date().isoformat(); date = link.strip(); break
                except ValueError: pass
            if iso: break
        author_url = obj.get('author_url') or ''
        return dict(url=actual, author_name=obj.get('author_name') or 'Unknown', author_url=author_url,
                    author_screen_name=twitter_key_from_url(author_url), tweet_text=text, thread_texts=[text],
                    tweet_date=date, tweet_date_iso=iso)

    def from_timeline(self, url, focal: dict, *, provider="fxtwitter-timeline", thread=None):
        sid=live_status_id(url)
        if live_node_id(focal)!=sid:
            raise ValueError("timeline record does not match requested status")
        author=focal.get("author") or {}
        result=self._fx_result(url,sid,focal,author,thread or [focal],lookup_quotes=provider!="firefox")
        if not result.get("tweet_text") and not self.media and not any(result.get("thread_texts") or []):
            raise ValueError("timeline record has neither tweet text nor media")
        result["capture"]=dict(schema_version=1,fetched_at=self.clock(),requested_url=url,
            provider=provider,responses=self.responses,media=self.media,media_inventory="available")
        return result

    def fetch(self, url, *, timeline=None):
        sid = live_status_id(url)
        capture = dict(schema_version=1, fetched_at=self.clock(), requested_url=url, provider='fxtwitter',
                       responses=self.responses, media=self.media, media_inventory='available')
        try:
            result = self.fx_data(url, sid)
        except TweetRequestNeeded:
            raise
        except Exception as exc:
            # A connector may already hold the verified focal post. Prefer
            # that evidence to a second, potentially truncated oEmbed copy.
            if timeline is not None:
                return self.from_timeline(url, timeline)
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                raise TweetUnavailable('FxTwitter rate limited; retry later') from exc
            failures = "; ".join(dict.fromkeys(self.provider_failures[-8:] + [failure_detail(exc)]))
            self.warn(f"warning: FxTwitter failed ({failures}); trying partial oEmbed capture")
            capture.update(provider='oembed', media_inventory='unavailable')
            try:
                result = self.oembed_data(url, sid)
            except TweetRequestNeeded:
                raise
            except Exception as fallback:
                raise TweetUnavailable(f"Tweet acquisition failed before save: FxTwitter ({failures}); oEmbed ({failure_detail(fallback)})") from fallback
        if not result.get('tweet_text') and not self.media and not any(result.get('thread_texts') or []):
            raise TweetUnavailable('API returned neither tweet text nor media')
        result['capture'] = capture
        if any(m.get('error') for m in self.media):
            self.warn('warning: some tweet media could not be archived; remote links retained')
        return result
