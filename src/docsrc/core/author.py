"""Manual author acquisition using the same per-status Save/Stage intake."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import sqlite3
import time
from uuid import uuid4

from docsrc.acquisition.tweet_timeline import canonical_author, provider_author_url, cursor_value, bound_date, fetch_page
from docsrc.acquisition.network import failure_detail
from .io_steps import IO, run_inline
from .commands import Actor, CoreError, IntegrityError, IntakeRequest
from .intake import acquire_steps
from .library import Library
from .models import AdmissionPolicy, fingerprint

MAX_AUTHORS = 16
MAX_PAGES = 20
MAX_RUN_SECONDS = 600


def save_authors(library: Library, actor: Actor, collection: str, authors: tuple[str,...], **options) -> dict:
    return run_inline(save_authors_steps(library,actor,collection,authors,**options))


def save_authors_steps(library: Library,actor: Actor,collection: str,authors: tuple[str,...],*,
                 since: str | None=None,until: str | None=None,page_size: int=20,max_pages: int=1,
                 cursor: str | None=None,include_replies: bool=False,include_thread: bool=True,media: str="images",
                 image_max_bytes: int=8*1024**2,video_max_bytes: int=25*1024**2,
                 admission: AdmissionPolicy=AdmissionPolicy.AUTO_SAVE,reprocess: bool=False,tags: tuple[str,...]=()):
    if not 1<=len(authors)<=MAX_AUTHORS:
        raise ValueError("select 1–16 author profile URLs")
    # Deduplicate logical accounts without discarding the provider spelling.
    unique: dict[str,str]={}
    for url in authors:
        unique.setdefault(canonical_author(url),provider_author_url(url))
    urls=tuple(unique.values())
    if type(page_size) is not int or not 1<=page_size<=100 or type(max_pages) is not int or not 1<=max_pages<=MAX_PAGES:
        raise ValueError("page size must be 1–100 and max pages 1–20")
    if type(include_thread) is not bool or type(include_replies) is not bool:
        raise ValueError("invalid author timeline options")
    if type(reprocess) is not bool:
        raise ValueError("invalid refresh option")
    if media not in {"none","images","videos","all"} or any(type(n) is not int or not 1<=n<=25*1024**2
          for n in (image_max_bytes,video_max_bytes)):
        raise ValueError("invalid media download policy or byte limit")
    cursor=cursor_value(cursor)
    if cursor and (len(urls)!=1 or since is None or until is None):
        raise ValueError("resume one author with explicit original date bounds")
    now=datetime.now(timezone.utc)
    begin=bound_date(since,default=now-timedelta(days=7))
    end=bound_date(until,default=now)
    if begin>=end:
        raise ValueError("since must precede until (exclusive)")
    actor.require(collection,save=admission==AdmissionPolicy.AUTO_SAVE)
    if admission!=AdmissionPolicy.AUTO_SAVE and not (actor.can_stage or actor.can_save):
        raise CoreError("staging is not authorized")
    library.recover()
    library.require_promotion_fence(collection)
    deadline=time.monotonic()+MAX_RUN_SECONDS
    # A manual rerun may see changed provider observations; normal native
    # status identity and acquisition cache prevent duplicate library sources.
    run_id=uuid4().hex
    reports=[]
    for url in urls:
        current=cursor
        visited=set()
        report={"author":url,"pages":0,"scanned":0,"skipped_other_author":0,"skipped_outside_window":0,
                "items":[],"next_cursor":current,"coverage":"provider_window","error":None,
                "oversized_provider_pages":0}
        for _ in range(max_pages):
            if time.monotonic()>=deadline:
                report["error"]="author run time budget reached"
                break
            if current in visited:
                report["error"]="timeline cursor cycle"
                break
            visited.add(current)
            try:
                page=yield IO(lambda:fetch_page(url,begin=begin,end=end,count=page_size,cursor=current,
                    include_replies=include_replies,include_thread=include_thread,media=media,image_max_bytes=image_max_bytes,
                    video_max_bytes=video_max_bytes))
                if page.next_cursor is not None and page.next_cursor in visited:
                    page=page.finish_at_repeated_cursor()
            except (OSError,ValueError,CoreError) as exc:
                report["error"]="timeline page unavailable or invalid; retry this cursor"
                report["error_detail"]=failure_detail(exc)
                break
            report["oversized_provider_pages"]+=int(page.scanned>page_size)
            report["scanned"]+=page.scanned
            report["skipped_other_author"]+=page.skipped_other_author
            report["skipped_outside_window"]+=page.skipped_outside_window
            failed=False
            for item in page.items:
                if time.monotonic()>=deadline:
                    report["error"]="author run time budget reached; retry current page"
                    failed=True
                    break
                request_id="author-"+fingerprint([run_id,collection,url,item.identity.external_id,item.revision])
                try:
                    receipt=yield from acquire_steps(library,actor,IntakeRequest(request_id,collection,admission,
                        replace(item.request,reprocess=reprocess,tags=tags)))
                    report["items"].append({"status_id":item.identity.external_id,"url":item.metadata.source_url,**asdict(receipt)})
                except (IntegrityError,OSError,sqlite3.Error):
                    report["items"].append({"status_id":item.identity.external_id,"request_id":request_id,"status":"uncertain"})
                    report["error"]="save outcome uncertain; inspect operations and retry current page"
                    failed=True
                    break
                except (CoreError,ValueError):
                    report["items"].append({"status_id":item.identity.external_id,"request_id":request_id,"status":"failed"})
                    report["error"]="item could not be admitted; retry current page"
                    failed=True
                    break
            if failed:
                break
            report["pages"]+=1
            current=page.next_cursor
            report["next_cursor"]=current
            if current is None:
                break
        report["coverage"]="continuation" if report["next_cursor"] is not None or report["error"] else "provider_window"
        reports.append(report)
    return {"collection":collection,"since":begin.isoformat(),"until":end.isoformat(),
            "page_size":page_size,"max_pages":max_pages,"include_thread":include_thread,
            "include_replies":include_replies,"media":media,"image_max_bytes":image_max_bytes,
            "video_max_bytes":video_max_bytes,"admission":admission.value,"authors":reports}
