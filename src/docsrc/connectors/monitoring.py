"""Single-author monitoring adapters; no new persistence or scheduler.

A platform provides its identity parser, a compact author projection and
a validated upsert into a schedule definition. The HTTP API never accepts
a whole connector definition from an extension.
"""
from __future__ import annotations

from docsrc.acquisition.tweet_timeline import canonical_author
from docsrc.core.admission_policy import legacy_override
from .base import ScheduleDefinition
from .twitter import TwitterAccount, TwitterSettings
from .youtube import YouTubeChannel, YouTubeSettings, channel_key


class TwitterAuthorMonitoring:
    def key(self, handle):
        return canonical_author("https://x.com/"+handle)

    def inspect(self, definition, handle, defaults, priority=None):
        url="https://x.com/"+handle
        key=canonical_author(url)
        config=TwitterSettings.model_validate(definition.settings) if definition else None
        parent=definition.resolve_policy(defaults,priority) if definition else defaults
        account=next((a for a in config.accounts if canonical_author(a.author_url)==key),None) if config else None
        if account is None:
            account=TwitterAccount(author_url=url,initial_mode="from_now")
            monitored=False
        else:
            monitored=True
        # Translate prior explicit admission into current policy before editing.
        if account.policy is None and account.admission is not None:
            account=account.model_copy(update={"policy":legacy_override(account.admission),"admission":None})
        bounds=config or TwitterSettings(accounts=[account])
        return {"monitored":monitored,"account":account.model_dump(mode="json"),
                "parent_policy":parent.model_dump(exclude={"classifier"}),
                "default_media":bounds.default_media,"min_interval_seconds":bounds.min_interval_seconds,
                "max_interval_seconds":bounds.max_interval_seconds,
                "priority_author_limit":bounds.priority_author_limit,
                "priority_count":config.priority_count if config else 0,
                "initial_mode":definition.initial_mode if definition else "from_now",
                "backfill_days":definition.backfill_days if definition else None}

    def upsert(self, collection, definition, handle, raw):
        account=TwitterAccount.model_validate(raw)
        if account.initial_archive is not None:
            raise ValueError("Use the dashboard to start historical archival.")
        if canonical_author(account.author_url)!=canonical_author("https://x.com/"+handle):
            raise ValueError("author identity does not match the selected profile")
        if definition is None:
            return ScheduleDefinition(collection=collection,kind="twitter",
                     settings=TwitterSettings(accounts=[account]).model_dump(mode="json"))
        config=TwitterSettings.model_validate(definition.settings)
        accounts=list(config.accounts)
        key=canonical_author(account.author_url)
        for i,old in enumerate(accounts):
            if canonical_author(old.author_url)==key:
                if (old.poll_tier is not None and raw.get("poll_tier")==old.poll_tier
                        and isinstance(raw.get("priority"),bool) and raw["priority"]!=old.priority):
                    # Older popups echo the account and edit only the flag.
                    account=account.model_copy(update={"poll_tier":"high" if raw["priority"] else "standard",
                                                       "priority":raw["priority"]})
                elif "poll_tier" not in raw and account.priority==old.priority:
                    account=account.model_copy(update={"poll_tier":old.poll_tier})
                # Respect provider lookup spelling already established by the watch list.
                accounts[i]=account.model_copy(update={"author_url":old.author_url,
                    **({"caption_language":old.caption_language} if "caption_language" not in raw else {})})
                break
        else:
            accounts.append(account)
        updated=TwitterSettings.model_validate({**config.model_dump(),"accounts":accounts})
        return definition.model_copy(update={"settings":updated.model_dump(mode="json")})


class ChannelLookupFailed(ValueError):
    """Safe diagnosis when a public handle could not be verified."""


class YouTubeChannelMonitoring:
    def key(self, handle):
        return channel_key(handle)

    def inspect(self, definition, handle, defaults, priority=None):
        config=YouTubeSettings.model_validate(definition.settings) if definition else None
        parent=definition.resolve_policy(defaults,priority) if definition else defaults
        channel=next((a for a in config.channels if a.channel_id==handle),None) if config else None
        monitored=channel is not None
        if channel is None:
            channel=YouTubeChannel(channel_id=handle,initial_mode="from_now")
        elif channel.policy is None and channel.admission is not None:
            channel=channel.model_copy(update={"policy":legacy_override(channel.admission),"admission":None})
        bounds=config or YouTubeSettings(channels=[channel])
        return {"monitored":monitored,"account":channel.model_dump(mode="json"),
                "parent_policy":parent.model_dump(exclude={"classifier"}),
                "default_language":bounds.language,"min_interval_seconds":bounds.min_interval_seconds,
                "max_interval_seconds":bounds.max_interval_seconds}

    def upsert(self, collection, definition, handle, raw):
        channel=YouTubeChannel.model_validate(raw)
        if channel.channel_id!=handle:
            raise ValueError("channel identity does not match the selected profile")
        if definition is None:
            return ScheduleDefinition(collection=collection,kind="youtube",
                settings=YouTubeSettings(channels=[channel]).model_dump(mode="json"))
        config=YouTubeSettings.model_validate(definition.settings)
        channels=list(config.channels)
        for i,old in enumerate(channels):
            if old.channel_id==handle:
                channels[i]=channel
                break
        else:
            channels.append(channel)
        updated=YouTubeSettings.model_validate({**config.model_dump(),"channels":channels})
        return definition.model_copy(update={"settings":updated.model_dump(mode="json")})


AUTHOR_ADAPTERS={"twitter":TwitterAuthorMonitoring(),"youtube":YouTubeChannelMonitoring()}


def author_adapter(kind):
    if kind not in AUTHOR_ADAPTERS:
        raise ValueError("unsupported author monitoring platform")
    return AUTHOR_ADAPTERS[kind]
