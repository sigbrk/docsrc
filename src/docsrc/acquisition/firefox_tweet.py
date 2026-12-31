"""Focal Firefox evidence. The only external operation is a scoped attachment GET."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from .network import clean_url
from .tweet_fetch import live_http, image_request_url, live_media_extension, LIVE_TWEET_SETTINGS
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


class SuppliedTweet(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    status_id: str = Field(pattern=r"^[0-9]{1,25}$")
    handle: str = Field(pattern=r"^[A-Za-z0-9_]{1,15}$")
    display_name: str | None = Field(default=None, max_length=512)
    published_at: str = Field(max_length=80)
    text: str = Field(max_length=1048576)
    privacy: Literal["protected", "uncertain"]
    # X permits at most four attachments per focal post.
    attachments: list[Attachment] = Field(max_length=4)

    def validate_focal(self, locator: str, observed: datetime) -> None:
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

    def node(self, locator: str) -> dict:
        return dict(id=self.status_id, url=locator, created_at=self.published_at, text=self.text,
                    author=dict(screen_name=self.handle, name=self.display_name),
                    media={"all": [dict(type=a.kind, url=a.url) for a in self.attachments if a.url]})

    def attachment_transport(self, url: str, *, media: bool, retries: int, limit: int) -> bytes:
        allowed = set()
        for item in self.attachments:
            item.validate_owner(self.status_id)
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
