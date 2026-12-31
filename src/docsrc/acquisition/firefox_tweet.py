"""Focal Firefox evidence. The only external operation is a scoped attachment GET."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from .network import clean_url
from .tweet_fetch import MAX_QUOTE_DEPTH, live_http, image_request_url, live_media_extension, LIVE_TWEET_SETTINGS
from .tweet_identity import live_status_id


class Attachment(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    status_id: str = Field(pattern=r"^[0-9]{1,25}$")
    kind: Literal["photo", "video", "gif"]
    url: str | None = Field(default=None, max_length=2048)
    alt: str | None = Field(default=None, max_length=2048)

    def validate_owner(self, status_id: str) -> None:
        if self.status_id != status_id or self.alt and "\x00" in self.alt:
            raise ValueError("attachment ownership or description mismatch")
        if self.url is None:
            return
        clean_url(self.url)
        pattern = (r"https://pbs\.twimg\.com/media/[A-Za-z0-9_-]+(?:\.(?:jpg|jpeg|png|webp|gif|avif))?"
                   if self.kind == "photo" else
                   r"https://video\.twimg\.com/(?:tweet_video/|(?:ext_tw_video|amplify_video)/"
                   r"[0-9]+/(?:pu/)?vid/(?:[A-Za-z0-9_-]+/)*)[A-Za-z0-9_-]+\.mp4")
        if not re.fullmatch(pattern + r"(?:\?[A-Za-z0-9_.~=&%-]+)?", self.url):
            raise ValueError("invalid direct X attachment")


class VisiblePost(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    status_id: str = Field(pattern=r"^[0-9]{1,25}$")
    handle: str = Field(pattern=r"^[A-Za-z0-9_]{1,15}$")
    display_name: str | None = Field(default=None, max_length=512)
    published_at: str = Field(max_length=80)
    text: str = Field(max_length=1048576)
    # X permits at most four attachments per focal post.
    attachments: list[Attachment] = Field(max_length=4)

    def validate_post(self, locator: str, observed: datetime) -> None:
        published = datetime.fromisoformat(self.published_at)
        if (not locator.startswith("https://") or live_status_id(locator) != self.status_id
                or urlsplit(locator).path.rstrip("/").lower() != f"/{self.handle.lower()}/status/{self.status_id}"
                or self.handle.lower() == "i" or published.utcoffset() is None or published > observed
                or len(self.text.encode()) > 1048576 or "\x00" in self.text
                or re.search(r"[\x00-\x1f]", self.display_name or "")):
            raise ValueError("inconsistent focal post evidence")
        seen = set()
        for attachment in self.attachments:
            attachment.validate_owner(self.status_id)
            if attachment.url:
                if attachment.url in seen:
                    raise ValueError("duplicate attachment")
                seen.add(attachment.url)

    def permalink(self):
        return f"https://x.com/{self.handle}/status/{self.status_id}"

    def node(self, locator: str) -> dict:
        return dict(id=self.status_id, url=locator, created_at=self.published_at, text=self.text,
                    author=dict(screen_name=self.handle, name=self.display_name),
                    media={"all": [dict(type=a.kind, url=a.url) for a in self.attachments if a.url]})


class QuoteText(BaseModel):
    status_id: str | None = Field(default=None, pattern=r"^[0-9]{1,25}$")
    model_config = ConfigDict(strict=True, extra="forbid")
    handle: str = Field(pattern=r"^[A-Za-z0-9_]{1,15}$")
    text: str = Field(min_length=1, max_length=1048576)

    def node(self):
        node = dict(text=self.text, author=dict(screen_name=self.handle))
        if self.status_id:
            node.update(id=self.status_id, url=f"https://x.com/{self.handle}/status/{self.status_id}")
        return node


class ThreadPost(VisiblePost):
    quote: VisiblePost | QuoteText | None = None

    nested_quotes: list[VisiblePost | QuoteText] = Field(default_factory=list, max_length=MAX_QUOTE_DEPTH - 1)

    def quotes(self):
        if self.quote:
            yield self.quote
        yield from self.nested_quotes

    def node(self, locator: str) -> dict:
        node = current = super().node(locator)
        for quote in self.quotes():
            current["quote"] = quote.node(quote.permalink()) if isinstance(quote, VisiblePost) else quote.node()
            current = current["quote"]
        return node


class SuppliedTweet(ThreadPost):
    privacy: Literal["protected", "uncertain"]
    parents: list[ThreadPost] = Field(default_factory=list, max_length=49)
    replies: list[ThreadPost] = Field(default_factory=list, max_length=49)

    def posts(self):
        return [*self.parents, self, *self.replies]

    def media_posts(self):
        for post in self.posts():
            yield post
            yield from (q for q in post.quotes() if isinstance(q, VisiblePost))

    def validate_focal(self, locator: str, observed: datetime) -> None:
        if self.parents and self.replies:
            raise ValueError("choose one thread direction")
        previous = None
        for post in self.posts():
            post.validate_post(locator if post is self else post.permalink(), observed)
            if post.nested_quotes and not post.quote:
                raise ValueError("missing enclosing quote")
            enclosing_id = int(post.status_id)
            latest = datetime.fromisoformat(post.published_at)
            for quote in post.quotes():
                if quote.status_id:
                    if int(quote.status_id) >= enclosing_id:
                        raise ValueError("invalid quote order")
                    enclosing_id = int(quote.status_id)
                if isinstance(quote, VisiblePost):
                    quote.validate_post(quote.permalink(), latest)
                    latest = datetime.fromisoformat(quote.published_at)
                    if not quote.text.strip() and not quote.attachments:
                        raise ValueError("invalid quoted post")
                elif not quote.text.strip() or "\x00" in quote.text or quote.handle.lower() == "i":
                    raise ValueError("invalid quote text")
            if post is not self and not post.text.strip() and not post.attachments:
                raise ValueError("empty thread post")
            if self.replies and post.handle.lower() != self.handle.lower():
                raise ValueError("only author continuations are allowed")
            if previous and (int(post.status_id) <= int(previous.status_id) or
                             datetime.fromisoformat(post.published_at) < datetime.fromisoformat(previous.published_at)):
                raise ValueError("inconsistent thread order")
            previous = post
        if sum(len(item.text.encode()) for p in self.posts() for item in (p, *p.quotes())) > 1048576:
            raise ValueError("thread exceeds text budget")

    def nodes(self, locator: str):
        nodes = []
        for post in self.posts():
            node = post.node(locator if post is self else post.permalink())
            if nodes:
                node["replying_to_status"] = nodes[-1]["id"]
            nodes.append(node)
        return nodes

    def attachment_transport(self, url: str, *, media: bool, retries: int, limit: int) -> bytes:
        allowed = set()
        for post in self.media_posts():
            for item in post.attachments:
                item.validate_owner(post.status_id)
                if item.url:
                    allowed.update((item.url, image_request_url(item.url, LIVE_TWEET_SETTINGS["imageSize"])))

        def scope(current: str):
            # live_http invokes this before every request, including redirects.
            if not media or current != url or current not in allowed:
                raise ValueError("unapproved attachment request")
            return nullcontext()

        data = live_http(url, media=True, retries=retries, limit=limit, request_scope=scope)
        if urlsplit(url).hostname == "video.twimg.com" and live_media_extension(data) != "mp4":
            raise ValueError("expected direct MP4 attachment")
        return data
