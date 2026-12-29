"""Resumable X history, using the existing timeline and tweet producers.

Verified per-status evidence and a bounded window of exact API responses
are retained in the bounded private registry checkpoint. Replay is
local; a missing API response suspends the shared producer before another
request. Media/caption acquisition happens only once the API inputs are ready.
"""
from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from math import ceil
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit

from docsrc.acquisition.dispatch import produce
from docsrc.acquisition import twex
from docsrc.acquisition.tweet_fetch import TweetRequestNeeded, check_api_retryable_status, live_check_http_url, live_http
from docsrc.acquisition.tweet_identity import twitter_key_from_url, repost_text
from docsrc.acquisition.x_article import ArticleBodyUnavailable
from docsrc.acquisition.tweet_timeline import TimelinePaginationStalled, TimelineReplay, remember_page, HOST, MAX_PAGE_BYTES, fetch_page, canonical_author, cursor_value, profile_protected, search_protected, matching_profile
from docsrc.acquisition.tweet_timeline import account_created, MAX_RECORD_BYTES, status_time
from docsrc.core.commands import IntakeRequest, IntegrityError
from docsrc.core.filesystem import artifact_limit, verify
from docsrc.core.models import AdmissionPolicy, DocumentIdentity, DocumentPacket, fingerprint, sha256
from docsrc.core.prepared import encode_request, decode_request_bytes
from docsrc.core.retention import identity_digest, suppressed
from .base import HistoricalStep, PollBudgetExceeded, PollLimits, history_request_id, scoped_fetch
from .archive_pipeline import before_target
from .twitter import TwitterSettings


FOCAL_SUFFIX="; historical thread unavailable"
FOCAL_DETAILS=tuple(provider+FOCAL_SUFFIX+kind for provider in ("fxtwitter-timeline","twexapi-timeline")
                    for kind in ("","; type=post","; type=reply"))


def archived_tweet(library,collection,identity,request):
    """Match the verified focal record against the current historical Save."""
    from docsrc.core.collections import storage_key
    from docsrc.core.storage_layout import asset_directory,asset_name

    source=library._document(collection,identity)
    if source is None or source["visibility"]!="active":
        return False
    record=next((a for a in request.evidence if (a.role,a.name)==("tweet_record","timeline-content.json")),None)
    if record is None:
        return False
    path=asset_directory(storage_key(library.db,collection),"tweet",record)+"/"+asset_name(record)
    return library.db.execute("""SELECT 1 FROM observation_artifacts a JOIN observations o
        USING (collection,actor,request_id) WHERE a.path=? AND a.collection=? AND a.actor GLOB 'archive-*'
        AND a.role=? AND a.name=? AND a.sha256=? AND o.version_id=?""",
        (path,collection,record.role,record.name,record.digest,source["current_version_id"])).fetchone() is not None


def _encode_blob(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _decode_blob(value: str) -> bytes:
    return base64.b64decode(value,validate=True)


class TwitterArchiveError(ValueError):
    """Locally generated, safe diagnostic for an archive acquisition failure."""


def _link_listing(previous,page):
    """Keep an exact date boundary for a settled timeline continuation."""
    if (previous and page and page.get("request_cursor_id") and
            page["request_cursor_id"]==previous.get("next_cursor_id") and
            page.get("listing_backend")==previous.get("listing_backend") and previous.get("oldest_eligible")):
        page["listing_end"]=previous["oldest_eligible"]


def search_boundary(job):
    """Exclusive end. Include the last processed second for equal timestamps."""
    if job.get("searched_to"):
        return job["searched_to"]
    anchor=datetime.fromisoformat(job.get("anchor") or job["started_at"])
    reached=min(filter(None,(job.get("oldest_at"),job.get("resumed_from"))),key=datetime.fromisoformat,default=None)
    if reached:
        anchor=min(anchor,datetime.fromisoformat(reached).replace(microsecond=0)+timedelta(seconds=1))
    return anchor.astimezone(timezone.utc).isoformat(timespec="microseconds")


def search_window(state, end):
    """Page one day at a time, with a fresh cursor for each distinct query."""
    run=state.get("search") or state["recovery"]
    floor=datetime.fromisoformat(run["begin"])
    end=max(end,floor)
    # Cut the next query at a previously recovered interval. Reuse only
    # completed, matching filters with no omissions or outstanding intake.
    for prior in sorted(state.get("recovery_history",[]),key=lambda r:r["end"],reverse=True):
        if (prior["status"]!="completed" or prior.get("skipped_failed") or not prior["include_replies"]
                or prior["include_reposts"]!=run["include_reposts"] or prior.get("empty_ends")
                or not prior["scanned"] or prior["counts"].get("saved",0)+prior["counts"].get("existing",0)<prior["scanned"]):
            continue
        first,last=(datetime.fromisoformat(prior[k]) for k in ("begin","end"))
        if first>=end or last<=floor:
            continue
        if last<end:
            floor=last
            break
        end=max(first,floor)
        run["reused_intervals"]+=1
    # TwexAPI bounds use whole seconds. Adjacent requests share one cutoff
    # without double billing each day's fractional boundary second.
    begin=max(floor,datetime.fromtimestamp(ceil(end.timestamp()),timezone.utc)-timedelta(days=1))
    run.update(window_begin=begin.isoformat(),window_end=end.isoformat())
    state.update(search_since=int(begin.timestamp()),search_until=ceil(end.timestamp()),
                 cursor=None,seen=[],exhausted=begin==end)
    for key in ("cursor_restarted","retry_page","empty_probe"):
        state.pop(key,None)


def _retry_until(state):
    """Use only the accepted tail of this exact Latest search, never a saved post or the rejected page."""
    tail=state["prefetched"][-1] if state.get("prefetched") else state
    run=tail.get("search") or tail.get("recovery")
    page=tail.get("last_page") or {}
    cursor=tail.get("cursor")
    if (not run or tail.get("exhausted") or not cursor or not cursor.startswith(twex.PREFIX)
            or state.get("replay_pause") in ("empty_pages","cursor_rejected")
            or not page.get("dated_search") or not page.get("oldest_eligible") or page.get("out_of_order")
            or page.get("next_cursor_id")!=fingerprint(cursor)[:16]):
        return None
    begin,end=(datetime.fromisoformat(run.get("window_"+k,run[k])) for k in ("begin","end"))
    if (state.get("narrowed_search",{}).get("begin")==begin.isoformat()
            or page.get("window_begin")!=begin.isoformat() or page.get("window_end")!=end.isoformat()):
        return None
    # Older paused jobs may have lost the rejection details during a concurrent
    # lookup. The retained page still binds the cursor to the original query.
    replay=state.get("replay_page")
    if replay and (replay.get("request_cursor_id")!=page["next_cursor_id"]
                   or replay.get("window_begin")!=page["window_begin"] or replay.get("window_end")!=page["window_end"]):
        return None
    oldest=datetime.fromisoformat(page["oldest_eligible"])
    # until_time is exclusive and only accepts whole seconds. Re-read the
    # boundary second so multiple posts at the same time cannot be skipped.
    until=oldest.replace(microsecond=0)+timedelta(seconds=1)
    return until.isoformat() if begin<=oldest and until<end else None


def settle_pagination(state,now):
    """Stop new listings on a loop. Keep the intake lane alive until the paid queue settles."""
    if "pagination_pause" not in state:
        state["pagination_pause"]={"at":state.get("paused_at") or now,"retry_until":_retry_until(state)}
    if state["pending"] or state.get("prefetched"):
        return "running"
    until=state["pagination_pause"]["retry_until"]
    if not until or until!=_retry_until(state):
        return "paused"
    run=state.get("search") or state["recovery"]
    begin=run.get("window_begin",run["begin"])
    page=state["pages"] if state["replay_pause"]=="cursor_loop" else state["pages"]+1
    state["narrowed_search"]={"at":now,"begin":datetime.fromisoformat(begin).isoformat(),
        "end":until,"previous_end":run.get("window_end",run["end"]),"reason":state["replay_pause"],
        "page":(state.get("replay_page") or {}).get("number",page)}
    # Keep the original floor, overall range, replay guard and accounting.
    # Only completion of this smaller query may advance searched_to.
    run.update(window_begin=begin,window_end=until)
    state.update(search_until=int(datetime.fromisoformat(until).timestamp()),cursor=None,seen=[],exhausted=False,
                 quota_provider="twexapi")
    for key in ("pagination_pause","replay_pause","replay_page","empty_probe","retry_page",
                "cursor_restarted","prefetch_failed","retry_fx"):
        state.pop(key,None)
    return "running"


class TwitterHistory:
    prefetch_backend="twexapi"

    def __init__(self, scheduler, account, definition, actor):
        self.scheduler=scheduler
        self.lib=scheduler.library
        self.db=scheduler.db
        self.account=account
        self.definition=definition
        self.config=TwitterSettings.model_validate(definition.settings)
        self.actor=actor
        self.collection=definition.collection
        self.author=canonical_author(account.author_url).rsplit("/",1)[-1]
        self.sample_times=()

    @staticmethod
    def initial_checkpoint():
        return {"cursor":None,"seen":[],"pages":0,"exhausted":False}

    def _get(self, url, size, host, **options):
        limits=PollLimits(**self.definition.budget.model_dump())
        def read(url,size,host,**options):
            if host==twex.HOST:
                return twex.fetch(self.lib.installation.state,url,size,host,include_reposts=self.account.include_reposts,lane="history",**options)
            return self.scheduler.get(url,size,host)
        get=scoped_fetch(frozenset({HOST,"publish.twitter.com",twex.HOST}),read,limits,
                         time.monotonic()+limits.seconds)
        raw=get(url,size,host,**options)
        check_api_retryable_status(url,raw)
        return raw

    @staticmethod
    def quota_route(config, account, installation):
        """Changes that can invalidate a saved quota deadline between slices."""
        if not config.uses_twex(account):
            return "twitter"
        if not twex.configured(installation):
            return "key_missing"
        if twex.status(installation).get("problem")=="key":
            return "auth_failed"
        if twex.status(installation).get("exhausted"):
            return "exhausted"
        return "twexapi"

    def _provider(self, state):
        route=self.quota_route(self.config,self.account,self.lib.installation.state)
        if route=="twitter":
            state.pop("fallback_reason",None)
        elif route=="exhausted":
            state["fallback_reason"]="TwexAPI credits exhausted"
        elif route=="auth_failed":
            state.setdefault("fallback_reason","TwexAPI authentication failed")
        elif route=="key_missing":
            state["fallback_reason"]="TwexAPI key unavailable"
        elif not state.get("retry_fx") or state.get("quota_route") in ("exhausted","auth_failed"):
            # The previous wait was for a fallback which is no longer needed.
            state.pop("retry_fx",None)
            state.pop("fallback_reason",None)
            return "twexapi"
        return "twitter"

    def _route(self,provider,search_until=None,search_reposts=False,search_since=None,*,fx_lookup_failed=False):
        # Use the exact backend reserved on the writer, even if a concurrent
        # poll changes the observed balance before the worker runs.
        return twex.route(self.lib.installation.state,provider=="twexapi",self._get,history=True,search_until=search_until,
                          include_reposts=search_reposts,search_since=search_since,fx_lookup_failed=fx_lookup_failed)

    def _page(self, state):
        provider=self._provider(state)
        recovery=state.get("search") or state.get("recovery")
        if recovery and provider!="twexapi":
            raise TwitterArchiveError("Dated search requires TwexAPI. Check your key and credits, then resume this range.")
        current=cursor_value(state["cursor"])
        # A failed TwexAPI page can otherwise bounce between two first
        # pages forever when the providers issue different cursors.
        if state.get("fallback_scan") and current and not current.startswith(twex.PREFIX):
            provider="twitter"
            state["fallback_reason"]=state["fallback_scan"] if isinstance(state["fallback_scan"],str) else "FxTwitter continuation"
        if not current or current.startswith(twex.PREFIX)!=(provider=="twexapi"):
            # Provider cursors are opaque. Replay under the same anchor.
            # The existing identity ledger skips previously saved posts.
            # Don't discard the original cursor while merely waiting for
            # the other provider. Credits may return before the retry runs.
            current=None if state.get("search_until") else state.get("profile_cursors",{}).get(provider)
        # TwexAPI may advertise a cursor even past the last item. Retry the
        # same request, including for checkpoints with an old speculative token.
        probe=state.get("empty_probe") if provider=="twexapi" else None
        until=state.get("search_until")
        end=datetime.fromtimestamp(until,timezone.utc) if until else datetime.fromisoformat(state["anchor"])
        begin=datetime(1970,1,1,tzinfo=timezone.utc)
        if recovery:
            begin,end=(datetime.fromisoformat(recovery.get("window_"+k,recovery[k])) for k in ("begin","end"))
        def get():
            try:
                page=fetch_page(self.account.author_url,begin=begin,
                    end=end,count=min(self.config.page_size,self.definition.budget.items),
                    cursor=current,page_number=state["pages"]+1,previous_pages=state.get("recent_pages",()),
                    include_replies=not recovery or recovery["include_replies"],include_thread=self.account.include_thread,
                    include_reposts=self.account.include_reposts,
                    media=self.account.media or self.config.default_media,image_max_bytes=self.account.image_max_bytes,
                    video_max_bytes=self.account.video_max_bytes,caption_language=self.account.caption_language,
                    get=self._route(provider,until,state.get("search_reposts",False),state.get("search_since")),max_page_bytes=min(MAX_PAGE_BYTES,self.definition.budget.bytes),
                    max_results=self.definition.budget.items,retry_not_found=False)
            except TimelineReplay as error:
                return ("replay",error.metrics)
            except TimelinePaginationStalled as error:
                # Unlike a duplicated page, a valid page with a looping token
                # may contain new posts. Keep them and stop at its lower edge.
                if not recovery or not error.page:
                    raise
                return ("page",(error.page,current))
            except twex.RetryFx as error:
                return ("retry_fx",str(error))
            except HTTPError as error:
                # The live adapter retries this provider's transient timeline
                # 404 once. History retries on a separate charged slice.
                denied_head=not state.get("cursor") and not current and not until and provider=="twitter" and error.code in (401,403)
                if not probe and (error.code==404 or denied_head) and not state.get("retry_page"):
                    return ("retry_page",None)
                raise
            return ("page",(page,current))
        return HistoricalStep(get,quota_provider=provider,endpoint="search" if until and provider=="twexapi" else None,
                              listing=provider=="twexapi")

    @staticmethod
    def pending_request(entry):
        return decode_request_bytes(entry["request"],{k:_decode_blob(v) for k,v in entry["blobs"].items()})

    def _identity(self, entry):
        return DocumentIdentity("tweet_status",entry["id"])

    def _settle(self,state,outcome):
        entry=state["pending"].pop(0)
        previous=state.get("oldest_at")
        if previous is None or datetime.fromisoformat(entry["date"])<datetime.fromisoformat(previous):
            state["oldest_at"]=entry["date"]
        outcome={"duplicate":"existing","suppressed":"skipped"}.get(outcome,outcome)
        state["counts"][outcome]=state["counts"].get(outcome,0)+1

    def _existing(self,state):
        entry=state["pending"][0]
        identity=self._identity(entry)
        rid=history_request_id(entry)
        if suppressed(self.db,self.collection,[identity]) or self.db.execute(
                "SELECT 1 FROM revoked_requests WHERE collection=? AND actor=? AND id=?",
                (self.collection,self.actor.id,rid)).fetchone():
            self._settle(state,"skipped")
            return True
        # Only normal intake replays connector dispositions. A staged post
        # has no Library receipt and still needs its archive-only Save.
        if entry.get("admission") and (prior:=self.db.execute("""SELECT request_id,disposition FROM connector_items
                WHERE instance_id=? AND item_key=?""",(self.definition.id,entry["item_key"])).fetchone()):
            same=prior["request_id"]==entry.get("admission",{}).get("request_id")
            self._settle(state,prior["disposition"] if same else "existing")
            return True
        source=self.lib._document(self.collection,identity)
        if source is not None and source["visibility"]!="active":
            self._settle(state,"skipped")
            return True
        if self.db.execute("SELECT 1 FROM requests WHERE collection=? AND actor=? AND id=?",
                           (self.collection,self.actor.id,rid)).fetchone():
            receipt=self.lib.receipt(self.actor,self.collection,rid)
            if receipt.status=="saved" and self.db.execute("""SELECT 1 FROM observations
                WHERE actor=? AND collection=? AND request_id=? AND detail IN (?,?,?,?,?,?)""",
                (self.actor.id,self.collection,rid,*FOCAL_DETAILS)).fetchone():
                state["focal_only"]=state.get("focal_only",0)+1
            self._settle(state,"saved" if receipt.status=="saved" else "existing")
            return True
        # Historical acquisition never downgrades a current accepted status
        # (including richer threads, screenshots, or prior media choices).
        if source is not None:
            self.lib._verify_version(source["current_version_id"])
            self._settle(state,"existing")
            return True
        return False

    @staticmethod
    def remember_twex(state):
        saved=state.get("cursor")
        state.setdefault("verify_cursor",saved if saved and saved.startswith(twex.PREFIX)
                         else state.get("profile_cursors",{}).get("twexapi"))

    def recover_page(self,state,error):
        if state["pending"]:
            return None
        paid=state.get("last_backend")=="twexapi"
        if (not state.get("recovery") and not paid and isinstance(error,HTTPError) and error.code in (401,403,404)
                and self.quota_route(self.config,self.account,self.lib.installation.state)=="exhausted"):
            # A blocked fallback should not strand the job after a top-up.
            self.remember_twex(state)
            state.update(exhausted=True,balance_checked=True)
            return "FxTwitter unavailable. Waiting for TwexAPI credits."
        cursor=state.get("cursor")
        provider="twexapi" if paid else "twitter"
        if cursor and cursor.startswith(twex.PREFIX)!=paid and not state.get("search_until"):
            cursor=state.get("profile_cursors",{}).get(provider)
        if not cursor or state.get("cursor_restarted"):
            return None
        if isinstance(error,TimelinePaginationStalled) or isinstance(error,HTTPError) and error.code in (400,404,410,422):
            # A rejected deep cursor must not trigger a paid replay from page one.
            if paid and not state.get("search_until") and (
                    state.get("resumed_from") or state.get("oldest_at") or state.get("empty_probe")):
                state["replay_pause"]="cursor_rejected"
                return None
            if state.get("empty_probe"):
                return None
            # Keep the original anchor, settled identities and page budget.
            if not state.get("search_until"):
                state.get("profile_cursors",{}).pop(provider,None)
            state.update(cursor=None,seen=[],cursor_restarted=True)
            state.pop("retry_page",None)
            return "Continuation rejected. Replaying from the original history boundary."
        return None

    @staticmethod
    def _pause_replay(state,metrics,*,lookahead=False):
        state["replay_pause"]=metrics["signature"]
        run=state.get("search") or state.get("recovery")
        if not run:
            return
        run["estimated_credits"]+=metrics["estimated_credits"]
        # The rejected page never enters the queue. Its date range and cursor
        # can differ from the active page. Retain only safe request evidence.
        tail=state["prefetched"][-1] if lookahead and state.get("prefetched") else state
        previous=tail.get("last_page") or {}
        replay={key:metrics[key] for key in ("window_begin","window_end","request_cursor_id",
            "next_cursor_id","returned","oldest","newest","estimated_credits") if key in metrics}
        replay.update(number=tail["pages"]+1,lookahead=lookahead)
        if previous.get("signature")==metrics["signature"]:
            replay["matches_previous"]=True
            replay["previous_window_begin"]=previous.get("window_begin")
        state["replay_page"]=replay

    def prefetch(self,state):
        """Use the tail's exact continuation, independently of head intake."""
        queue=state.get("prefetched",[])
        search=state.get("search")
        # Manual recoveries keep their explicit range. Drain any outstanding
        # timeline pages before a method switch or a change of search floor.
        if (not state["pending"] or state.get("replay_pause") or state.get("recovery") or state.get("needs_join_date")
                or (not search and (state.get("search_until") or state.get("options",{}).get("method")=="search"))
                or "verify_cursor" in state
                or state.get("retry_fx") or state.get("prefetch_failed")
                or self.quota_route(self.config,self.account,self.lib.installation.state)!="twexapi"):
            return None
        tail=queue[-1] if queue else state
        if not search and (tail.get("exhausted") or tail.get("empty_probe")
                or not (tail.get("cursor") or "").startswith(twex.PREFIX)
                or any(before_target(state,entry) for entry in tail["pending"])
                or tail.get("page_newest") and before_target(state,{"date":tail["page_newest"]})):
            return None
        # Keep the active request's byte budget independent of lookahead.
        # An empty search probe is retried in the same slot, including after restart.
        replace_probe=bool(search and queue and tail.get("empty_probe"))
        if not self.config.can_buffer(self.account,len(queue)+1-int(replace_probe),len(json.dumps(queue)),self.definition.budget.bytes):
            return None
        checkpoint={k:tail[k] for k in ("cursor","seen","pages","exhausted")}
        checkpoint["recent_pages"]=state.get("recent_pages",[])
        checkpoint.update(options=state.get("options",{}),anchor=state["anchor"],pending=[],counts={"skipped":0},last_backend="twexapi")
        if state.get("shared_backfill"):
            checkpoint["shared_backfill"]=state["shared_backfill"]
        if search:
            # Copy only the listing position. A paid response is accounted for
            # once at receipt, even if the active thread finishes concurrently.
            checkpoint["search"]={**tail["search"],"begin":search["begin"],"scanned":0,"estimated_credits":0}
            for key in ("search_since","search_until","search_reposts","cursor_restarted","retry_page","empty_probe"):
                if key in tail:
                    checkpoint[key]=tail[key]
            if tail["exhausted"]:
                boundary=datetime.fromisoformat(tail["search"]["window_begin"])
                if boundary<=datetime.fromisoformat(search["begin"]):
                    return None
                checkpoint["recovery_history"]=state.get("recovery_history",[])
                search_window(checkpoint,boundary)
                checkpoint.pop("recovery_history")
                if checkpoint["exhausted"]:
                    return None
        task=self._page(checkpoint)
        def work():
            try:
                return "prefetch",(checkpoint,task.work())
            except (OSError,ValueError) as error:
                # Keep processing previously paid entries even when lookahead fails.
                reason=(f"HTTP {error.code}" if isinstance(error,HTTPError) else
                        "network error" if isinstance(error,OSError) else "invalid timeline response")
                return "prefetch_failed",reason
        return replace(task,work=work)

    def prepare_lookup(self,state,entry,backend):
        # Reuse the producer to discover the exact next URL and request budget.
        # A probe cannot acquire media, save a post or mutate the main queue.
        if entry.get("repost") and not self.account.include_reposts:
            return None
        isolated={**state,"pending":[entry.copy()],"counts":state["counts"].copy()}
        for key in ("retry_fx","fallback_reason","quota_route"):
            isolated.pop(key,None)
        provider=self._provider(isolated)
        if self.config.hybrid(self.account) and not entry.get("next_request",{}).get("paid_retry"):
            provider="twitter"
        if not entry.get("next_request") and backend!=provider:
            return None
        try:
            task=self.prepare(isolated,probe=True)
        except (PollBudgetExceeded,TwitterArchiveError,ValueError):
            # Let ordered processing expose this item's repair or skip action.
            return None
        if task and (task.quota_provider or provider)==backend:
            return task
        return None

    def accept_lookup(self,state,entry,result,failure):
        phase,value=result
        run=state.get("search") or state.get("recovery")
        if phase=="response" and run and isinstance(value[1],twex.TweetResponse):
            run["estimated_credits"]+=5
        if phase in ("response","unavailable","need"):
            # Reuse the same validation and evidence format as the head.
            isolated={**state,"pending":[entry],"counts":state["counts"].copy()}
            self.accept(isolated,result)
            if not isolated["pending"]:
                entry["lookup_done"]=True
        else:
            entry["lookup_done"]=True
            if phase in ("retry_paid","retry_fx"):
                entry["lookup_fallback"]=[phase,value,failure]

    @staticmethod
    def _creation(user,before):
        if joined:=account_created(user,before=before):
            return "joined",joined
        # Modern X account IDs encode the assignment time. Never decode a
        # status ID or the small sequential IDs used by older accounts.
        uid=str(user.get("id",""))
        if len(uid) in (18,19) and uid.isascii() and uid.isdigit() and not uid.startswith("0"):
            millis=(int(uid)>>22)+1288834974657
            date=datetime.fromtimestamp(millis//1000,timezone.utc)
            if 2016<=date.year and date<=before:
                return "estimated_join",date.isoformat(timespec="microseconds")
        return "joined",None

    def _saved_creation(self,state):
        # Legacy timeline observations can predate the account date cache.
        # Only inspect evidence from this membership and connector generation.
        rows=self.db.execute("""SELECT a.path,a.sha256,a.size,t.status_id
            FROM connector_items ci JOIN requests r ON r.id=ci.request_id
            JOIN versions v ON v.id=r.version_id JOIN tweet_match_index t ON t.document_id=v.document_id
            JOIN documents d ON d.id=t.document_id
            JOIN observation_artifacts a ON (a.collection,a.actor,a.request_id)=(r.collection,r.actor,r.id)
            JOIN connector_instances i ON i.id=ci.instance_id
            WHERE ci.instance_id=? AND r.collection=? AND r.actor='connector-'||i.generation
            AND t.author_key=? AND d.visibility='active' AND ci.disposition IN ('saved','duplicate')
            AND ci.observed_at>=(SELECT json_extract(counts,?) FROM connector_runtime WHERE instance_id=?)
            AND a.role='provider_record'
            AND a.name='timeline-status.json' AND a.size<=? ORDER BY ci.observed_at DESC LIMIT 3""",
            (self.definition.id,self.collection,self.author,
             f'$.author_schedule."https://x.com/{self.author}".created_at',self.definition.id,MAX_RECORD_BYTES)).fetchall()
        if not rows:
            return None
        def check():
            fallback=("no_saved_date",None)
            for path,digest,size,sid in rows:
                try:
                    node=json.loads(verify(self.lib._path(path),digest,size))
                    user=node["author"]
                    if (user["screen_name"].lower()!=self.author or str(node["id"])!=sid
                            or str(user.get("id"))==sid):
                        continue
                    result=self._creation(user,min(status_time(node),datetime.fromisoformat(state["anchor"])))
                except (IntegrityError,ValueError,KeyError,TypeError,AttributeError,RecursionError,OverflowError):
                    continue
                if result[1]:
                    if result[0]=="joined":
                        return result
                    fallback=result
            return fallback
        return HistoricalStep(check,provider_request=False,listing=True)

    def _start_search(self,state):
        """Switch only after the paid timeline queue has settled, including lookahead."""
        options=state["options"]
        floor=options["begin"] or options.get("joined_at") or state.get("account_joined")
        if not floor:
            if not state.get("checked_local_join") and (check:=self._saved_creation(state)):
                return check
            def profile():
                user=matching_profile(self.account.author_url,self._get) or {}
                if user.get("protected") is True:
                    return "profile",True
                return self._creation(user,datetime.fromisoformat(state["anchor"]))
            return HistoricalStep(profile,quota_provider="twitter",listing=True)
        if state.pop("needs_join_date",False):
            state["search"]["begin"]=floor
            return None
        # Profile tokens cannot be sent to the search endpoint. Keep them in
        # their own namespace even if a subsequent search cursor expires.
        if token:=state.get("cursor"):
            owner="twexapi" if token.startswith(twex.PREFIX) else "twitter"
            state.setdefault("profile_cursors",{})[owner]=token
        if verify:=state.pop("verify_cursor",None):
            state.setdefault("profile_cursors",{}).setdefault("twexapi",verify)
        end=search_boundary(state)
        state["search"]={"begin":floor,"end":end,"continue_history":True,"include_replies":True,
            "include_reposts":self.account.include_reposts,"source_replies":self.account.include_replies,
            "estimated_credits":0,"scanned":0,
            "empty_ends":0,"reused_intervals":0}
        state.update(search_reposts=self.account.include_reposts,quota_provider="twexapi",recent_pages=[])
        state.pop("page_newest",None)
        search_window(state,datetime.fromisoformat(end))
        return None

    def prepare(self,state,*,probe=False):
        if state.get("check_profile"):
            # A separate reserved step keeps one request per history slice.
            def check():
                if state["check_profile"]=="search":
                    return ("profile",search_protected(self.account.author_url,self._get))
                protected,denied=profile_protected(self.account.author_url,self._get)
                return ("profile_denied" if denied else "profile",protected)
            return HistoricalStep(check,quota_provider="twitter")
        if not state["pending"] and state.get("prefetched"):
            page=state["prefetched"].pop(0)
            state["counts"]["skipped"]+=page["counts"]["skipped"]
            state.pop("admission_plan",None)
            state["page_newest"]=page.get("page_newest")
            if not page.get("search"):
                _link_listing(state.get("last_page"),page.get("last_page"))
            state["last_page"]=page.get("last_page")
            for key in ("pending","cursor","seen","pages","exhausted","admission_plan","empty_probe"):
                if key in page:
                    state[key]=page[key]
            if run:=page.get("search"):
                # Never insert a dated cursor in the profile cursor map. The
                # bound may have been extended since this page was fetched.
                active=state["search"]
                if run["window_end"]!=active["window_end"]:
                    state["searched_to"]=datetime.fromisoformat(active["window_begin"]).isoformat(timespec="microseconds")
                for key in ("window_begin","window_end","empty_ends","reused_intervals"):
                    active[key]=run[key]
                for key in ("search_since","search_until","search_reposts","retry_page","cursor_restarted","empty_probe"):
                    if key in page:
                        state[key]=page[key]
                    else:
                        state.pop(key,None)
            else:
                state.setdefault("profile_cursors",{})["twexapi"]=state["cursor"]
            return None
        if not state["pending"]:
            if state.get("replay_pause"):
                # Deletion or an explicit skip may have settled the last item.
                return None
            state.pop("prefetch_failed",None)
            if state.get("options",{}).get("method")=="search" and (
                    not state.get("search") or state.get("needs_join_date")):
                return self._start_search(state)
        selected="twexapi" if self.config.uses_twex(self.account) else "twitter"
        if state.get("selected_backend")!=selected:
            if not state.get("search_until") and state.get("cursor"):
                current=state["cursor"]
                provider="twexapi" if current.startswith(twex.PREFIX) else "twitter"
                state.setdefault("profile_cursors",{})[provider]=current
            state["selected_backend"]=selected
            state.pop("fallback_scan",None)
            state.pop("fallback_error",None)
            state.pop("retry_fx",None)
            state.pop("balance_checked",None)
        if not state["pending"]:
            if "verify_cursor" in state:
                route=self.quota_route(self.config,self.account,self.lib.installation.state)
                if selected=="twitter":
                    state.pop("verify_cursor")
                elif route=="twexapi" and (state["exhausted"] or not state.get("fallback_scan")):
                    # Fx pages may have silently omitted individual tweets.
                    # Resume from the last settled Twex page after pending
                    # items have drained, never from a foreign continuation.
                    if state.get("verification_retry") and state.get("fallback_scan"):
                        raise TwitterArchiveError("TwexAPI verification failed again. Check the provider error and resume to retry.")
                    state["verification_retry"]=True
                    state.update(cursor=state.pop("verify_cursor"),seen=[],exhausted=False)
                    for key in ("fallback_scan","retry_fx","retry_page"):
                        state.pop(key,None)
                elif state["exhausted"] and (route=="exhausted" or state.get("balance_checked")):
                    state.pop("balance_checked")
                    if route=="exhausted":
                        state["waiting_for_credits"]=True
                        return None
                    raise TwitterArchiveError("FxTwitter history needs verification. Check the TwexAPI key and resume.")
            run=state.get("search") or state.get("recovery")
            if state["exhausted"] and run and run.get("continue_history"):
                boundary=datetime.fromisoformat(run["window_begin"])
                if state.get("search"):
                    state["searched_to"]=boundary.isoformat(timespec="microseconds")
                if boundary>datetime.fromisoformat(run["begin"]):
                    search_window(state,boundary)
                    return None
                if state.get("search"):
                    state["target_reached"]=True
            if state["exhausted"] and "verify_cursor" not in state:
                state["finished"]=True
                return None
            if (self.config.uses_twex(self.account) and not state.get("balance_checked")
                    and twex.configured(self.lib.installation.state)
                    and not twex.status(self.lib.installation.state).get("exhausted")
                    and self.definition.budget.bytes>=twex.BALANCE_BYTES):
                state.pop("fallback_reason",None)
                def balance():
                    twex.refresh(self._get)
                    return ("balance",None)
                return HistoricalStep(balance,quota_provider="twexapi",listing=True)
            if state["exhausted"]:
                raise TwitterArchiveError("History needs TwexAPI verification. Check the key and balance request budget, then resume.")
            return self._page(state)
        if self._existing(state):
            return None
        entry=state["pending"][0]
        if fallback:=entry.pop("lookup_fallback",None):
            phase,value,failure=fallback
            self.accept(state,(phase,value))
            if failure:
                state["fallback_error"]=failure
            return None
        # Old checkpoints may still contain reposts selected before filtering.
        if entry.get("repost") and not self.account.include_reposts:
            self._settle(state,"skipped")
            return None
        if not entry.get("checked_repost") and not self.account.include_reposts:
            request=self.pending_request(entry)
            if any(repost_text(json.loads(asset.data).get("text")) for asset in request.evidence
                   if asset.role=="tweet_record"):
                self._settle(state,"skipped")
                return None
            entry["checked_repost"]=True
        # Source settings are prospective, even for a retained page. The
        # exact timeline evidence remains immutable, but a user can disable
        # threads or change media preferences and resume this same job.
        # Prune thread-only lookups once when switching modes. Subsequent
        # focal-only replays may also need the status of a quoted article.
        if not self.account.include_thread and entry.get("lookup_thread", True):
            focal_url=f"https://{HOST}/i/status/{entry['id']}"
            if entry.get("next_request",{}).get("url")!=focal_url:
                entry.pop("next_request",None)
            if "responses" in entry:
                entry["responses"]={url:value for url,value in entry["responses"].items() if url==focal_url}
        entry["lookup_thread"]=self.account.include_thread
        responses=entry.get("responses",{})
        if need:=entry.get("next_request"):
            if len(responses)>=self.definition.budget.requests:
                raise PollBudgetExceeded("Historical tweet request limit reached. Increase the connector request budget and resume.")
            used=sum(r.get("size",0) for r in responses.values())
            cap=min(need["limit"],self.definition.budget.bytes-used,artifact_limit() or need["limit"])
            if cap<1:
                raise PollBudgetExceeded("Historical tweet response-size budget exhausted.")
            url=need["url"]
            live_check_http_url(url)
            host=urlsplit(url).hostname
            provider=self._provider(state)
            hybrid=self.config.hybrid(self.account) and twex.supports_lookup(url)
            try_free=hybrid and not need.get("paid_retry") and provider=="twexapi"
            if try_free:
                provider="twitter"
            elif need.get("paid_retry") and provider=="twexapi":
                state["fallback_reason"]="FxTwitter lookup failed. Retrying with TwexAPI."
            if provider=="twexapi" and not twex.supports_lookup(url):
                provider="twitter"
                state["fallback_reason"]="Lookup requires FxTwitter"
            def get():
                try:
                    route=self._route(provider,fx_lookup_failed=bool(need.get("paid_retry")))
                    return ("response",(url,route(url,cap,host)))
                except twex.RetryFx as error:
                    if need.get("paid_retry"):
                        raise TwitterArchiveError("Both thread providers failed. Resume to retry or disable threads to keep focal posts.") from error
                    return ("retry_fx",str(error))
                except HTTPError as error:
                    if try_free:
                        return ("retry_paid",error.code)
                    # Terminal responses are replayed through the same Fx
                    # fallback logic; transient errors keep the request pending.
                    if error.code in (400,401,403,404,410,422):
                        return ("unavailable",(url,error.code))
                    raise
                except (OSError,ValueError):
                    if try_free:
                        return ("retry_paid",None)
                    raise
            return HistoricalStep(get,quota_provider=provider,endpoint="lookup" if provider=="twitter" else None)

        def render():
            request=replace(decode_request_bytes(entry["request"],{k:_decode_blob(v) for k,v in entry["blobs"].items()}),
                tweet_thread=self.account.include_thread,tweet_media=self.account.media or self.config.default_media,
                tweet_image_max_bytes=self.account.image_max_bytes,tweet_video_max_bytes=self.account.video_max_bytes,
                tweet_caption_language=self.account.caption_language)
            # Validate all cached bytes before entering the producer's
            # best-effort provider fallback paths.
            cached={}
            for url,response in responses.items():
                live_check_http_url(url)
                if "error" in response:
                    continue
                data=_decode_blob(response["data"])
                if len(data)!=response["size"] or sha256(data)!=response["sha256"]:
                    raise TwitterArchiveError("Stored historical tweet response evidence failed verification. Cancel and restart the archive to retrieve it again.")
                if origin:=response.get("twexapi"):
                    sid=urlsplit(url).path.rsplit("/",1)[-1]
                    payload={"tweet_id":sid} if origin==twex.THREAD else [sid]
                    data=twex.TweetResponse(data,origin,twex.normalize(origin,json.loads(data),payload))
                cached[url]=data
            if sum(map(len,cached.values()))>self.definition.budget.bytes:
                raise PollBudgetExceeded("Historical tweet response-size budget exhausted.")
            # All API lookups precede media rendering in the shared fetcher.
            # No media/CDN or caption request spends an FxTwitter API slot.
            def transport(url,*,media=False,retries=2,limit=None):
                if media:
                    if probe:
                        raise TweetRequestNeeded("",0)
                    return live_http(url,media=True,retries=retries,limit=limit)
                live_check_http_url(url)
                response=responses.get(url)
                if response is None:
                    raise TweetRequestNeeded(url,limit)
                if "error" in response:
                    raise HTTPError(url,response["error"],"provider HTTP error",None,None)
                return cached[url]
            focal_only=False
            try:
                packet=produce(request,tweet_transport=transport,tweet_replay=True)
            except TweetRequestNeeded as need:
                if probe and (not need.url or urlsplit(need.url).hostname=="publish.twitter.com"):
                    return ("ready",None)
                if request.tweet_thread and urlsplit(need.url).hostname=="publish.twitter.com":
                    # FxTwitter could not supply the focal/thread response.
                    # Unlike arbitrary URL acquisition, history already has
                    # verified timeline evidence. Prefer those exact bytes
                    # to an unverified oEmbed excerpt or a permanently
                    # stalled job. The shared producer labels partial coverage.
                    try:
                        packet=produce(replace(request,tweet_thread=False),tweet_transport=transport,tweet_replay=True)
                    except TweetRequestNeeded as missing:
                        return ("need",{"url":missing.url,"limit":missing.limit})
                    packet=replace(packet,provenance=replace(packet.provenance,detail=packet.provenance.detail+FOCAL_SUFFIX))
                    focal_only=True
                else:
                    return ("need",{"url":need.url,"limit":need.limit})
            except ArticleBodyUnavailable:
                return ("article_unavailable",None)
            except ValueError:
                return ("invalid",None)
            if (not isinstance(packet,DocumentPacket) or packet.identity!=self._identity(entry)
                    or twitter_key_from_url(packet.metadata.source_url)!=self.author
                    or packet.metadata.published_at is None
                    or datetime.fromisoformat(packet.metadata.published_at)!=datetime.fromisoformat(entry["date"]).replace(microsecond=0)):
                return ("invalid",None)
            if probe:
                return ("ready",None)
            return ("focal_packet" if focal_only else "packet",packet)
        # The render that discovers the first URL must be runnable even if
        # TwexAPI is occupied with the next page.
        lane="twitter" if self.config.hybrid(self.account) and self.account.include_thread else None
        return HistoricalStep(render,provider_request=False,quota_provider=lane)

    def accept(self,state,result):
        phase,value=result
        if phase=="no_saved_date":
            state["checked_local_join"]=True
            return
        if phase in ("joined","estimated_join"):
            if not value or datetime.fromisoformat(value).year<2006 or datetime.fromisoformat(value)>=datetime.fromisoformat(state["anchor"]):
                raise TwitterArchiveError("Account creation date unavailable. In Edit archive, set Archive scope to Back to a date, save and resume. Your progress is safe.")
            state["join_estimated"]=phase=="estimated_join"
            state["account_joined"]=datetime.fromisoformat(value).astimezone(timezone.utc).isoformat(timespec="microseconds")
            return
        if phase=="profile_denied":
            state["check_profile"]="search"
            return
        if phase=="profile":
            state.pop("check_profile",None)
            if value:
                state["profile_protected"]=True
            return
        if phase=="replay":
            self._pause_replay(state,value)
            return
        if phase=="prefetch_failed":
            state["prefetch_failed"]=value
            return
        if phase=="prefetch":
            checkpoint,page=value
            if page[0]=="replay":
                self._pause_replay(state,page[1],lookahead=True)
                return
            if page[0]!="page":
                state["prefetch_failed"]=page[1] or "page unavailable"
                return
            try:
                self.accept(checkpoint,page)
            except (TimelinePaginationStalled,PollBudgetExceeded,TwitterArchiveError) as error:
                state["prefetch_failed"]=str(error)
                return
            finally:
                if checkpoint.get("search"):
                    for key in ("scanned","estimated_credits"):
                        state["search"][key]+=checkpoint["search"][key]
            if checkpoint.get("replay_pause"):
                state["replay_pause"]=checkpoint["replay_pause"]
                if checkpoint["replay_pause"]!="cursor_loop":
                    return
            if checkpoint.get("confirm_empty"):
                state["prefetch_failed"]="empty page awaiting confirmation"
                return
            state["recent_pages"]=checkpoint.pop("recent_pages",[])
            queue=state.setdefault("prefetched",[])
            if checkpoint.get("search") and queue and queue[-1].get("empty_probe"):
                queue[-1]=checkpoint
            else:
                queue.append(checkpoint)
            return
        if phase=="retry_paid":
            state["pending"][0]["next_request"]["paid_retry"]=True
            state["paid_retries"]=state.get("paid_retries",0)+1
            state["fallback_reason"]="FxTwitter lookup failed. Retrying with TwexAPI."
            return
        if phase=="balance":
            state["balance_checked"]=True
            if twex.status(self.lib.installation.state).get("problem")=="key":
                state["fallback_reason"]="TwexAPI balance authentication failed"
            return
        if phase=="retry_fx":
            state.pop("empty_probe",None)
            if not state["pending"] and not twex.status(self.lib.installation.state).get("exhausted"):
                state["fallback_scan"]=value
            state["fallback_reason"]=value
            state["retry_fx"]=True
            return
        state.pop("retry_fx",None)
        if phase=="retry_page":
            if not state.get("search_until") and not state.get("cursor"):
                state["check_profile"]=True
            state["retry_page"]=True
            return
        if phase=="page":
            page,current=value
            # Keep one compact explanation of what the committed cursor crossed,
            # including pages that selected no author posts for processing.
            summary=dict(page.metrics,number=state["pages"]+1,
                outside_window=page.skipped_outside_window,other_authors=page.skipped_other_author,
                selected=0) if page.metrics else None
            probe=state.pop("empty_probe",None)
            if state.get("last_backend")!="twexapi":
                probe=None
            recovery=state.get("search") or state.get("recovery")
            continuing=recovery and recovery.get("continue_history")
            if recovery:
                recovery["scanned"]+=page.billable_rows
                recovery["estimated_credits"]+=summary["estimated_credits"]
            if (not current and not probe and not state.get("search_until") and not page.scanned
                    and not page.filtered_page and not state.get("confirm_empty")):
                state["check_profile"]=True
            # Raw rows matter here. A page made entirely of filtered RTs
            # carries real timeline evidence and can safely advance.
            prior=state.get("last_page") or {}
            if not recovery:
                _link_listing(prior,summary)
            # Older versions advanced through raw empty pages. Even the
            # first empty after upgrading may already be a repeat.
            legacy=(current and current.startswith(twex.PREFIX) and prior.get("returned")==0
                    and prior.get("estimated_credits") and "has_more" not in prior)
            if summary and not summary["returned"] and (probe or summary.get("has_more") or continuing or legacy):
                confirming=state.pop("confirm_empty",False)
                if not (probe or confirming or legacy) and (continuing or page.next_cursor):
                    state.update(empty_probe=True,last_page=summary)
                    return
                if not continuing:
                    state["replay_pause"]="empty_pages"
                    return
                # An explicitly bounded search can end this window without
                # inferring that the rest of the account has no older posts.
                page=replace(page,next_cursor=None)
                recovery["empty_ends"]+=1
            if not state.get("search_until"):
                provider="twexapi" if state.get("last_backend")=="twexapi" else "twitter"
                if state.get("cursor") and state["cursor"]!=current:
                    prior="twexapi" if state["cursor"].startswith(twex.PREFIX) else "twitter"
                    state.setdefault("profile_cursors",{})[prior]=state["cursor"]
                    state["seen"]=[]
                state.setdefault("profile_cursors",{})[provider]=page.next_cursor
            seen=[*state["seen"],fingerprint(current)] if current else [fingerprint(None)]
            if page.next_cursor is not None and fingerprint(page.next_cursor) in seen:
                if recovery and page.scanned and not page.all_before_window:
                    state["replay_pause"]="cursor_loop"
                else:
                    page=page.finish_at_repeated_cursor()
            fallback=state.get("last_backend")=="fxtwitter" and self.config.uses_twex(self.account)
            if fallback:
                self.remember_twex(state)
            else:
                state.pop("verification_retry",None)
                if not page.scanned and not page.next_cursor and not page.filtered_page and not state.get("search_until"):
                    # An empty cursor page can legitimately end a timeline.
                    # A wholly empty profile needs an explicit operator check.
                    if not state.get("confirm_empty"):
                        state["confirm_empty"]=True
                        state["last_page"]=summary
                        state["pages"]+=1
                        return
                    if not current:
                        raise TwitterArchiveError("Timeline returned two empty first pages. Check the profile or switch backend and resume.")
            state.pop("confirm_empty",None)
            pending=[]
            admissions=[]
            retained=skipped=0
            # The job owns admission. A dated search is only a listing cursor.
            normal_archive=(state.get("recovery") or state.get("options",{})).get("normal_processing",False)
            source_replies=recovery["source_replies"] if continuing else self.account.include_replies
            state.pop("admission_plan",None)
            shared=state.get("shared_backfill")
            if shared:
                begin,end=(datetime.fromisoformat(shared[k]) for k in ("begin","end"))
            for ordinal,item in enumerate(page.items):
                if item.is_reply and ((recovery and not recovery["include_replies"])
                        or (normal_archive and (not recovery or continuing) and not source_replies)):
                    skipped+=1
                    continue
                if suppressed(self.db,self.collection,[item.identity]):
                    skipped+=1
                    continue
                plan,blobs=encode_request(item.request)
                retained+=sum(map(len,blobs.values()))
                if retained>self.definition.budget.bytes:
                    raise PollBudgetExceeded("Verified timeline evidence exceeds the connector response-size budget.")
                entry={"id":item.identity.external_id,"checked_repost":True,"repost":item.is_repost,"date":item.published_at.isoformat(),
                    "post_type":"reply" if item.is_reply else "post",
                    "identity_digest":identity_digest(item.identity),"request":plan,
                    "blobs":{k:_encode_blob(v) for k,v in blobs.items()}}
                entry["request_id"]=history_request_id(entry,state["pages"]+1,ordinal)
                normal=normal_archive or (shared and self.account.enabled and begin<=item.published_at<end
                        and (not item.is_reply or source_replies))
                if normal:
                    entry["item_key"]=fingerprint([item.identity.external_id,item.revision])
                    admissions.append((item,entry))
                pending.append(entry)
            state["page_newest"]=page.newest
            if state.get("options",{}).get("begin"):
                # Never let an out-of-order old pin cut off newer results.
                # Only the older suffix is a continuation of the listing.
                last=max((i for i,e in enumerate(pending) if not before_target(state,e)),default=-1)
                pending=[e for i,e in enumerate(pending) if i>last or not before_target(state,e)]
                admissions=[(item,e) for item,e in admissions if e in pending]
            if admissions:
                self.scheduler.freeze_recovery_page(self,state,admissions)
            # A recovery can request a different subset than live monitoring.
            live=next(a for a in self.config.accounts if canonical_author(a.author_url)==canonical_author(self.account.author_url))
            self.sample_times=tuple(int(item.published_at.timestamp()) for item in page.items
                                    if (live.include_replies or not item.is_reply)
                                    and (live.include_reposts or not item.is_repost))
            state["counts"]["skipped"]+=skipped
            if summary:
                summary["selected"]=len(pending)
            remember_page(state,page.signature)
            state.update(last_page=summary,pending=pending,cursor=page.next_cursor,seen=seen,pages=state["pages"]+1,
                         exhausted=page.next_cursor is None)
            state.pop("retry_page",None)
            if not continuing and state["exhausted"] and not pending and "verify_cursor" not in state:
                state["finished"]=True
            return
        if self._existing(state):
            return
        entry=state["pending"][0]
        if phase=="article_unavailable":
            entry.pop("responses",None)
            entry.pop("next_request",None)
            raise TwitterArchiveError("X Article body unavailable. Resume to retry this article or skip the failed item.")
        if phase=="invalid":
            entry.pop("responses",None)
            entry.pop("next_request",None)
            raise TwitterArchiveError("Historical tweet response could not be verified against the timeline author, status and date. Resume to retry, or disable thread retrieval in the author settings and resume to save verified focal posts.")
        if phase=="need":
            entry["next_request"]=value
            return
        if phase in {"response","unavailable"}:
            url,data=value
            if entry["next_request"]["url"]!=url:
                raise TwitterArchiveError("Historical tweet request checkpoint changed. Cancel and restart the archive to recover.")
            entry.setdefault("responses",{})[url]=({"error":data} if phase=="unavailable" else
                {"size":len(data),"sha256":sha256(data),"data":_encode_blob(data),
                 **({"twexapi":data.origin} if isinstance(data,twex.TweetResponse) else {})})
            entry.pop("next_request")
            return
        if phase not in {"packet","focal_packet"}:
            raise TwitterArchiveError("Unexpected historical tweet result. Resume to retry.")
        value=self.typed_packet(entry,value)
        receipt=self.lib.save(self.actor,IntakeRequest(history_request_id(entry),self.collection,
            AdmissionPolicy.AUTO_SAVE,value),delivery_enabled=False)
        if phase=="focal_packet" and receipt.status=="saved":
            state["focal_only"]=state.get("focal_only",0)+1
        self._settle(state,"saved" if receipt.status=="saved" else "existing")

    @staticmethod
    def typed_packet(entry,value):
        if (post_type:=entry.get("post_type")) in ("post","reply"):
            value=replace(value,provenance=replace(value.provenance,
                detail=f"{value.provenance.detail}; type={post_type}"))
        return value
