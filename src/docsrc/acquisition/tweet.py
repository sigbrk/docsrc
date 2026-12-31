"""Typed packet boundary for the existing tweet fetcher."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import re
import time
from collections.abc import Callable
from urllib.error import HTTPError
from urllib.parse import urlsplit

from docsrc.core.storage_layout import tweet_title
from docsrc.core.commands import CoreError
from docsrc.core.manual_media import attachment_budget
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES, MAX_PACKET_BYTES, manual_media_limits
from docsrc.core.models import Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, TEMPORARY_VIDEO_ROLE, sha256
from .network import clean_url
from .firefox_tweet import SuppliedTweet
from .progress import report
from .render import markdown_text
from .tweet_fetch import (MAX_QUOTE_DEPTH, LIVE_TWEET_SETTINGS, LiveTweetFetcher, image_request_url,
                          live_check_http_url, live_http, live_media_extension)
from .tweet_identity import live_status_id, live_node_id, live_date_fields, normalize_twitter_author_key, canonical_tweet_identity, live_match_evidence

MAX_REQUESTS = 48
MEDIA_TYPES = {
    "jpg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "webp": "image/webp", "avif": "image/avif", "heic": "image/heic",
    "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm",
}
BROWSER_IMAGES = {MEDIA_TYPES[ext] for ext in ("jpg","png","gif","webp","avif")}
TweetMediaCache = dict[str, tuple[str, Callable[[], bytes]]]


def staged_tweet_image_url(url: object) -> bool:
    if not isinstance(url,str):
        return False
    try:
        live_check_http_url(url,True)
        parts=urlsplit(url)
        return parts.netloc in ("pbs.twimg.com","pbs.twimg.com:443") and parts.path.startswith("/media/") and not parts.fragment
    except ValueError:
        return False


def browser_image_type(data: bytes) -> str:
    media_type=MEDIA_TYPES[live_media_extension(data)]
    if media_type not in BROWSER_IMAGES:
        raise ValueError("unsupported browser image format")
    return media_type


def fetch_staged_tweet_image(url: str, limit: int, *, transport=None) -> tuple[str, str, bytes]:
    if not staged_tweet_image_url(url):
        raise ValueError("invalid X attachment URL")
    transport=transport if transport is not None else _bounded_transport()
    for attempt in dict.fromkeys((image_request_url(url,LIVE_TWEET_SETTINGS["imageSize"]),url)):
        try:
            data=transport(attempt,media=True,limit=limit)
            return attempt,browser_image_type(data),data
        except (OSError,ValueError,CoreError) as exc:
            if isinstance(exc,HTTPError) and exc.code==429:
                raise CoreError("X is rate limiting image requests. Try again later.") from exc
    raise CoreError("Could not load the image from X. It may be unavailable or exceed the configured image size limit.")


def remote_media_link(url: str, *, preview: bool = False) -> str:
    try:
        live_check_http_url(url, True)
        url = clean_url(url)
        if "<" in url or ">" in url:
            raise ValueError("invalid media link")
    except ValueError:
        return "[Media unavailable: invalid URL]"
    if preview and url.startswith("https://pbs.twimg.com/"):
        return f"![Embedded media](<{url}>)"
    return f"[Media not archived](<{url}>)"


def _bounded_transport(remaining_bytes: int = MAX_PACKET_BYTES - 8 * 1024 * 1024, *,
                       media_limit: int = MAX_ARTIFACT_BYTES, request_transport=None, replay=False,
                       media_cache: TweetMediaCache | None = None):
    started = time.monotonic()
    remaining = remaining_bytes
    requests = 0
    rate_limit: HTTPError | None = None
    cached={attempt:read for attempt,read in (media_cache or {}).values()}

    def transport(url: str, *, media: bool = False, retries: int = 2, limit: int | None = None) -> bytes:
        nonlocal remaining, requests, rate_limit
        if remaining <= 0:
            raise CoreError("tweet acquisition budget exhausted")
        cap=min(remaining, media_limit if media else MAX_ARTIFACT_BYTES, limit if limit is not None else MAX_ARTIFACT_BYTES)
        if media and url in cached:
            data=cached[url]()
        else:
            if rate_limit is not None:
                raise rate_limit
            if (requests >= MAX_REQUESTS and (media or not replay)) or time.monotonic() - started > 120:
                raise CoreError("tweet acquisition budget exhausted")
            if media or not replay:
                requests += 1
            try:
                report("media" if media else "acquiring")
                data=(request_transport or live_http)(url,media=media,retries=retries,limit=cap)
            except HTTPError as exc:
                if exc.code == 429:
                    rate_limit = exc
                raise
        if not data or len(data) > cap:
            raise CoreError("tweet response exceeds budget or is empty")
        remaining -= len(data)
        return data

    return transport


def _archive_media(media: dict[str,Artifact], data: bytes, extension: str) -> str:
    digest=sha256(data)
    media.setdefault(digest,Artifact("media",f"{digest}.{extension}",MEDIA_TYPES[extension],data))
    return "docsrc-asset:"+digest


def tweet(locator: str, *, supplied: SuppliedTweet | None = None, record: Artifact | None = None, include_thread: bool = True, media_mode: str = "all",
          image_max_bytes: int = MAX_ARTIFACT_BYTES, video_max_bytes: int = MAX_ARTIFACT_BYTES,
          preview: bool = False, caption_language: str | None = None, supplied_quote_links: bool = True,
          request_transport=None, paced_replay: bool = False,
          media_cache: TweetMediaCache | None = None, article_observations: tuple[Artifact, ...] = (),
          reply_observations: dict[str, bytes] | None = None, large_media_override: bool = False) -> DocumentPacket:
    status_id = live_status_id(locator)
    if supplied:
        if (include_thread or record or preview or caption_language or article_observations or reply_observations
                or media_cache or request_transport or large_media_override or paced_replay):
            raise ValueError("supplied posts permit only observed attachment acquisition")
        request_transport = supplied.attachment_transport
    if large_media_override:
        image_max_bytes, packet_cap = manual_media_limits()
        video_max_bytes = image_max_bytes
        transport = _bounded_transport(attachment_budget(packet_cap), media_limit=video_max_bytes,
                                       request_transport=request_transport,media_cache=media_cache)
    else:
        transport = _bounded_transport(request_transport=request_transport,media_cache=media_cache,
                                       replay=paced_replay and request_transport is not None)
    media: dict[str,Artifact]={}

    def archive(data: bytes, extension: str) -> str:
        return _archive_media(media,data,extension)

    def embed_local(reference: str, suffix: str) -> str:
        return f"![[{reference}{suffix}]]"

    def remote_embed(url: str, _suffix: str) -> str:
        return "" if supplied else remote_media_link(url,preview=preview)

    now = datetime.now(timezone.utc)
    kinds={"none":(),"images":("image",),"videos":("video",),"all":("image","video")}[media_mode]
    settings = dict(LIVE_TWEET_SETTINGS, includeQuoteLinks=supplied is not None and supplied_quote_links, downloadMediaKinds=() if preview else kinds,
                    imageMaxBytes=image_max_bytes,videoMaxBytes=video_max_bytes)
    if preview:
        settings["mediaMode"] = media_mode
        settings["downloadMediaLocally"] = False
    if record is not None:
        # Do not generate translation requests for already observed records.
        # With full threads enabled, retrieve context through the original
        # shared fetcher. The timeline observation is retained independently.
        settings["translateToLanguage"]=""
    fetcher = LiveTweetFetcher(
        settings, transport=transport, archive_media=archive, embed_local=embed_local,
        clock=now.isoformat, warn=lambda _message: None,
        escape_text=markdown_text, remote_embed=remote_embed, paced_replay=paced_replay,
        preferred_media_urls={url:attempt for url,(attempt,_) in (media_cache or {}).items()},
    )
    from .x_article import (ARTICLE_RETRIEVED, ArticleBodyUnavailable, focal_article,
                            focal_article_id, native_article_packet, observed_article, retrieve_article_status)

    def acquire_article(node: dict) -> DocumentPacket:
        from .tweet_timeline import validate_status

        validate_status(node,expected_id=status_id)
        article = observed_article(node, article_observations)
        fetched = ()
        if article is None:
            original = node
            node = retrieve_article_status(original, lambda url, limit, _host: transport(url, limit=limit, retries=1))
            article = focal_article(node, focal_article_id(original))
            if article is None:
                raise ArticleBodyUnavailable()
            fetched = (Artifact("provider_record", ARTICLE_RETRIEVED, "application/json",
                                json.dumps(node, ensure_ascii=False, sort_keys=True).encode()),)
        return native_article_packet(node, article, transport=transport,
            archive_images=not preview and "image" in kinds, image_max_bytes=image_max_bytes, evidence=fetched,
            retained=(*article_observations, *((record,) if record else ())))

    observed = json.loads(record.data) if record is not None else None
    if observed is not None and focal_article_id(observed):
        return acquire_article(observed)
    approved_reply = (include_thread and reply_observations is not None and observed is not None
                      and any(fetcher.parent(observed)))
    if supplied:
        nodes = supplied.nodes(locator)
        data = fetcher.from_timeline(locator, nodes[len(supplied.parents)], provider="firefox", thread=nodes)
    elif approved_reply:
        data = fetcher.from_approved_reply(locator, observed, reply_observations)
    elif observed is None or include_thread:
        data = fetcher.fetch(locator, timeline=observed if reply_observations is not None else None)
    else:
        data = fetcher.from_timeline(locator, observed)
    if not supplied and fetcher.focal is not None and focal_article_id(fetcher.focal):
        return acquire_article(fetcher.focal)
    if fetcher.focal is None and focal_article_id({"text": data["tweet_text"]}):
        raise ArticleBodyUnavailable()
    if live_status_id(data["url"]) != status_id:
        raise ValueError("tweet identity changed during acquisition")
    capture = data["capture"]
    author, key = canonical_tweet_identity(
        data.get("author_name"), data.get("author_screen_name"),
        author_key=normalize_twitter_author_key(data.get("author_screen_name")),
        author_url=data.get("author_url"), tweet_url=data["url"],
    )
    author_label = author or ("@" + key if key else "Unknown author")
    if key and author:
        author_label += f" (@{key})"
    author_label = author_label.encode()[:512].decode("utf-8", "ignore")
    url = f"https://x.com/{key or 'i'}/status/{status_id}"
    body = "\n\n".join(data["thread_texts"])
    if not supplied and not body.strip():
        raise CoreError("tweet has no readable content or archived media")
    # Routine coverage belongs in DocumentPacket metadata, not in the post.
    lookup_failed = (not capture["thread_lookup_ok"] if approved_reply
                     else include_thread and capture["provider"] == "fxtwitter-timeline")
    if lookup_failed:
        report("timeline_fallback")
        body += "\n\n> Partial capture. Thread lookup failed."
    if capture["provider"] == "oembed":
        body = markdown_text(body) + "\n\n> Partial capture: oEmbed may omit media or truncate text."
    if supplied:
        from docsrc.core.commands import IntakeBlocked
        downloaded = {m["url"]:m["local_path"] for m in capture["media"] if m.get("local_path")}
        if not supplied.text.strip() and not any(a.url in downloaded for a in supplied.attachments):
            raise IntakeBlocked("No usable post text or media. Open the post, enable attachments and retry.")
        # Keep locators only in the private capture observation. Never publish
        # a failed attachment as a link or retain a transport diagnostic.
        capture["media"] = [{"kind":a.kind, **({"alt":a.alt} if a.alt else {}),
                             **({"local_path":downloaded[a.url]} if a.url in downloaded else
                                {"error":"unavailable" if not a.url or kinds else "not requested"})}
                            for post in supplied.media_posts() for a in post.attachments]
        missing = [m["kind"] for m in capture["media"] if "error" in m]
        body = body.rstrip()
        if missing:
            body += f"\n\n> Missing attachments ({len(missing)}): " + ", ".join(missing) + "."
    if any(m.get("skipped") for m in capture["media"]):
        body += "\n\n> Some media retained as links according to download policy."
    if not supplied and any(m.get("error") for m in capture["media"]):
        body += "\n\n> Media archive incomplete. Available attachments are retained."
    if not body.strip():
        raise CoreError("tweet has no readable content or archived media")
    caption_assets=()
    require_video = "video" in kinds and any(a.role == "capture_observation" for a in article_observations)
    if (caption_language or require_video) and not preview and fetcher.focal is not None:
        from .tweet_captions import retrieve
        downloaded = {}
        for attachment in capture["media"]:
            digest = attachment.get("local_path", "").removeprefix("docsrc-asset:")
            if digest in media and media[digest].media_type.startswith("video/"):
                downloaded[attachment["url"]] = media[digest]
        video_states = {m["url"]: "downloaded" if m["url"] in downloaded else
                        "size_limit" if "exceeds byte limit" in m.get("error", "") else
                        "skipped" if m.get("skipped") else "failed" for m in capture["media"]}
        caption_body,caption_assets=retrieve(fetcher.focal,url,caption_language,video_states=video_states,
            require_video=require_video,
            **({"downloaded_videos": downloaded} if large_media_override and "video" in kinds else {}))
        if caption_body:
            body+="\n\n## Video transcripts\n\n"+caption_body
    if caption_language and not preview and not caption_assets:
        # An empty provider inventory differs from a failed subtitle download.
        info = {"status_id":status_id, "outcomes":[], "media_inventory":capture["media_inventory"]}
        caption_assets = (Artifact("provenance", "x-caption-info.json", "application/json",
                                   json.dumps(info,sort_keys=True,separators=(",",":")).encode()),)
    body += f"\n\n[View source]({url})\n"

    assets: list[Artifact] = []
    responses = []
    for index, (origin, raw) in enumerate(fetcher.raw_responses):
        asset = Artifact("provider_response", f"response-{index:03d}.json",
                         "application/json", raw)
        assets.append(asset)
        responses.append({"url": origin, "name": asset.name, "sha256": asset.digest})
    # Exact responses and media are kept independently. The stable observation
    # index relates them without introducing capture timestamps into version identity.
    if capture["provider"]=="fxtwitter-timeline" and any(
            a.name=="timeline-page.json" and json.loads(a.data).get("provider")=="twexapi"
            for a in article_observations if a.role=="provenance"):
        capture["provider"]="twexapi-timeline"
    elif capture["provider"]=="fxtwitter" and any(
            origin.startswith("https://api.twexapi.io/") for origin,_ in fetcher.raw_responses):
        capture["provider"]="twexapi"
    record = {"provider": capture["provider"], "status_id": status_id,
              "author_key": key, "responses": responses, "media": capture["media"],
              "media_inventory": capture["media_inventory"]}
    if approved_reply:
        record["reply_thread_attempted"] = True
    # Preserve depth even if an intermediate compact card has no permalink.
    for node in fetcher.thread_nodes_rendered:
        enclosing = live_node_id(node)
        quote = node.get("quote")
        chain = []
        while isinstance(quote, dict) and len(chain) < MAX_QUOTE_DEPTH:
            chain.append(live_node_id(quote) or None)
            quote = quote.get("quote")
        if enclosing and chain:
            record.setdefault("quote_chains", {})[enclosing] = chain
    if len(data["thread_texts"]) > 1:
        record["thread_rendering"] = "author-aware-v1"
        # Keep post boundaries stable when logical media links become file paths.
        posts = []
        line = 1
        for node, text in zip(fetcher.thread_nodes_rendered, data["thread_texts"], strict=True):
            parent, _ = fetcher.parent(node)
            _, timestamp = live_date_fields(node.get("created_at"), True)
            posts.append({
                "id": live_node_id(node), "line": line, "end_line": line + text.count("\n"),
                "author": normalize_twitter_author_key((node.get("author") or {}).get("screen_name")),
                "reply_to": parent if re.fullmatch(r"[0-9]{1,25}", parent) else None,
                "quote_id": live_node_id(node.get("quote")) or None,
                "published_at": timestamp,
            })
            line = posts[-1]["end_line"] + 2
        if all(p["id"] for p in posts) and len({p["id"] for p in posts}) == len(posts):
            record["thread"] = {"focal_id": status_id, "posts": posts}
    assets.append(Artifact("provenance", "observation.json", "application/json",
                           json.dumps(record, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode()))
    match = live_match_evidence({"normalized": data, "capture": capture, "status_id": status_id, "tweet_url": data["url"]})
    assets.append(Artifact("tweet_identity", "identity.json", "application/json",
                           json.dumps(match, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()))
    assets.extend(media.values())
    assets.extend(caption_assets)
    if len(assets) > 64:
        raise CoreError("tweet artifact count exceeds budget")
    # Neither provider establishes the completeness of the whole thread.
    return DocumentPacket(DocumentIdentity("tweet_status", status_id),
                          DocumentMetadata(tweet_title(match["text"], author_label), source_url=url,
                                           authors=(author_label,), published_at=data.get("tweet_date_iso")),
                          body.encode(), tuple(assets), "partial",
                          Provenance("firefox-tweet" if supplied else "native-tweet-fetch", now, capture["provider"]))


def temporary_transcribed_videos(packet: DocumentPacket) -> DocumentPacket:
    """Keep Whisper inputs as observations, outside the permanent revision."""
    captions = next((a for a in packet.assets if (a.role,a.name)==("provenance","x-caption-info.json")), None)
    if captions is None:
        return packet
    outcomes = json.loads(captions.data)["outcomes"]
    transcripts = {a.name for a in packet.assets if a.role == "transcript" and a.data}
    transcribed = {o["video_sha256"] for o in outcomes if o["status"]=="transcribed"
                   and not o.get("broadcast_id") and f"x-video-{o['media_index']}-transcript.json" in transcripts}
    if not transcribed:
        return packet
    videos = {}
    for asset in packet.assets:
        if asset.role == "media" and asset.media_type.startswith("video/"):
            digest = asset.digest
            if digest in transcribed:
                videos[digest] = asset
    if not videos:
        return packet
    record = next(a for a in packet.assets if (a.role,a.name)==("provenance","observation.json"))
    evidence = json.loads(record.data)
    links = {}
    for item in evidence["media"]:
        digest = item.get("local_path", "").removeprefix("docsrc-asset:")
        if digest in videos:
            del item["local_path"]
            item["retention"] = "temporary"
            links.setdefault(digest,remote_media_link(item["requested_url"]))
    body = packet.markdown.decode()
    for digest, link in links.items():
        body = re.sub(r"!\[\[docsrc-asset:"+digest+r"(?:\|[^\]\n]*)?\]\]",
                      lambda _match:link,body)
        body = body.replace(f"[Original media](docsrc-asset:{digest})",
                            f"[Video on X](https://x.com/i/status/{packet.identity.external_id})")
    if not links:
        return packet
    moved = {videos[digest].name for digest in links}
    revision = tuple(replace(a,data=json.dumps(evidence,ensure_ascii=False,sort_keys=True,separators=(",", ":")).encode())
                     if a is record else a for a in packet.assets if a.role!="media" or a.name not in moved)
    temporary = tuple(replace(videos[digest],role=TEMPORARY_VIDEO_ROLE) for digest in links)
    return replace(packet,markdown=body.encode(),assets=revision,observation_assets=(*packet.observation_assets,*temporary),
                   provenance=replace(packet.provenance,observed_at=datetime.now(timezone.utc)))


def without_tweet_media(packet: DocumentPacket) -> DocumentPacket:
    """Keep a frozen tweet and its evidence, replacing only archived media embeds."""
    owned={a.digest for a in packet.assets if a.role=="media"}
    if not owned:
        return packet
    if packet.provenance.producer!="native-tweet-fetch":
        raise CoreError("text-only save requires a native tweet")
    record=next(a for a in packet.assets if (a.role,a.name)==("provenance","observation.json"))
    evidence=json.loads(record.data)
    links={}
    for item in evidence["media"]:
        local=item.pop("local_path",None)
        if local:
            match=re.fullmatch(r"docsrc-asset:([0-9a-f]{64})",local)
            if not match or match[1] not in owned:
                raise CoreError("tweet media evidence does not match owned attachments")
            links.setdefault(match[1],[]).append(remote_media_link(item["requested_url"]))
            item["skipped"]="media_policy"
    if set(links)!=owned:
        raise CoreError("tweet media evidence is incomplete")
    body=re.sub(r"!\[\[docsrc-asset:([0-9a-f]{64})(?:\|[^\]\n]*)?\]\]",
                lambda m:links[m[1]].pop(0),packet.markdown.decode("utf-8"))
    if any(links.values()):
        raise CoreError("tweet attachment embeds do not match their evidence")
    assets=tuple(replace(a,data=json.dumps(evidence,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode())
                 if a is record else a for a in packet.assets if a.role!="media")
    return replace(packet,markdown=body.encode("utf-8"),assets=assets,large_media_override=False)


def complete_tweet_media(packet: DocumentPacket, *, image_max_bytes: int, video_max_bytes: int,
                         media_cache: TweetMediaCache | None = None, large_media_override: bool = False) -> DocumentPacket:
    """Download only missing attachments recorded in an already reviewed tweet."""
    if packet.provenance.producer!="native-tweet-fetch":
        raise CoreError("media acquisition requires a native tweet")
    record=next(a for a in packet.assets if (a.role,a.name)==("provenance","observation.json"))
    evidence=json.loads(record.data)
    media={a.digest:a for a in packet.assets if a.role=="media"}
    if large_media_override:
        image_max_bytes, packet_cap = manual_media_limits()
        video_max_bytes = image_max_bytes
        transport_cap = video_max_bytes
    else:
        packet_cap, transport_cap = MAX_PACKET_BYTES, MAX_ARTIFACT_BYTES
    remaining=attachment_budget(packet_cap)-len(packet.markdown)-sum(
        len(a.data) for a in (*packet.assets,*packet.observation_assets))
    fetcher=LiveTweetFetcher(dict(LIVE_TWEET_SETTINGS,downloadMediaKinds=("image","video"),
        imageMaxBytes=image_max_bytes,videoMaxBytes=video_max_bytes),
        transport=_bounded_transport(remaining,media_limit=transport_cap,media_cache=media_cache),
        archive_media=lambda data,ext:_archive_media(media,data,ext),
        embed_local=lambda ref,suffix:f"![[{ref}{suffix}]]",clock=lambda:"",warn=lambda _:None,
        escape_text=markdown_text,remote_embed=lambda url,_suffix:remote_media_link(url),
        preferred_media_urls={url:attempt for url,(attempt,_) in (media_cache or {}).items()})
    body=packet.markdown.decode("utf-8")
    for i,item in enumerate(evidence["media"]):
        if item.get("local_path"):continue
        old=remote_media_link(item["requested_url"])
        if old not in body:
            raise CoreError("frozen tweet attachment link does not match its evidence")
        host=urlsplit(item["url"]).hostname
        kind="image" if host=="pbs.twimg.com" else "video" if host=="video.twimg.com" else None
        replacement=fetcher.media_embed(item["url"],kind)
        evidence["media"][i]=fetcher.media[-1]
        body=body.replace(old,replacement,1)
    if not any(item.get("skipped") for item in evidence["media"]):
        body=body.replace("\n\n> Some media retained as links according to download policy.","")
    if any(item.get("error") for item in evidence["media"]) and "> Media archive incomplete." not in body:
        body=body.replace("\n\n[View source]", "\n\n> Media archive incomplete. Available attachments are retained.\n\n[View source]",1)
    elif not any(item.get("error") for item in evidence["media"]):
        body=body.replace("\n\n> Media archive incomplete. Available attachments are retained.","")
    assets=tuple(replace(a,data=json.dumps(evidence,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode())
                 if a is record else a for a in packet.assets if a.role!="media")+tuple(media.values())
    if len(assets)>64:raise CoreError("tweet artifact count exceeds budget")
    return replace(packet,markdown=body.encode("utf-8"),assets=assets,
                   large_media_override=packet.large_media_override or large_media_override)
