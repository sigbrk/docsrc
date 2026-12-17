"""Bounded, private author-discovery evidence; not a library document."""
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, model_validator

from docsrc.acquisition.network import clean_url
from docsrc.acquisition.tweet_identity import live_status_id


class FollowedPost(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=256)
    author: str = Field(max_length=256)
    handle: str = Field(pattern=r"^[a-z0-9_]{1,15}$")
    published_at: datetime
    captured_at: datetime
    text: str = Field(max_length=1200)
    truncated: bool = False

    @model_validator(mode="after")
    def valid(self):
        if self.url != f"https://x.com/{self.handle}/status/{live_status_id(self.url)}":
            raise ValueError("invalid origin post identity")
        if self.published_at.utcoffset() is None or self.captured_at.utcoffset() is None:
            raise ValueError("origin post times require a timezone")
        return self


class AuthorDiscoveryContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(default="", max_length=2048)
    note: str = Field(default="", max_length=800)
    excerpt: str = Field(default="", max_length=1200)
    post: FollowedPost | None = None
    include_excerpt: bool = True

    @model_validator(mode="after")
    def valid(self):
        if self.url:
            self.url = clean_url(self.url)
        if self.post and (not self.url or live_status_id(self.url) != live_status_id(self.post.url) or self.excerpt):
            raise ValueError("origin post must match the reference, without a separate pasted excerpt")
        return self

    def classifier_context(self) -> dict | None:
        value = {}
        if self.note.strip():
            value["owner_note"] = self.note
        if self.include_excerpt:
            if self.post:
                value["origin_post"] = self.post.model_dump(mode="json", exclude={"captured_at", "url"})
            elif self.excerpt.strip():
                value["owner_supplied_excerpt"] = self.excerpt
        return value or None


def fetch_followed_post(locator: str, get=None) -> FollowedPost:
    """Fetch only one verified public focal post from the fixed provider."""
    from docsrc.acquisition.tweet_timeline import fetch_public_status
    from docsrc.core.staging import _tweet_post_preview

    preview = _tweet_post_preview(fetch_public_status(locator, get), 1200, live_status_id(locator))
    return FollowedPost(**{k: preview[k] for k in ("url", "author", "handle", "published_at", "text", "truncated")},
                        captured_at=datetime.now(timezone.utc))
