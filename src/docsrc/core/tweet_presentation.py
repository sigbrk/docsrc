"""Evidence-bound, presentation-only refresh of archived tweet Markdown.

Never fetch, re-OCR, change accepted artifacts or guess thread boundaries.
Replace an exact old generated body prefix; keep all unrelated content and
links. Legacy notes without matching evidence remain unchanged.
"""
from __future__ import annotations

import json
from pathlib import PurePosixPath
import posixpath
import re

from docsrc.acquisition.images import screenshot_text
from docsrc.acquisition.render import markdown_text
from docsrc.acquisition.screenshot import quote_lines, render_screenshot_body, render_screenshot_body_legacy
from docsrc.acquisition.tweet import remote_media_link
from docsrc.acquisition.tweet_fetch import LiveTweetFetcher, LIVE_TWEET_SETTINGS
from docsrc.acquisition.tweet_identity import live_node_id, normalize_twitter_author_key
from .filesystem import verify
from .commands import CoreError
from .links import resolve_asset_links

PRESENTATION_VERSION = "author-aware-v2"


def _json(library, artifact):
    return json.loads(verify(library._path(artifact["path"]),artifact["sha256"],artifact["size"]))


def _one(artifacts,role,name=None):
    rows=[a for a in artifacts if a["role"]==role and (name is None or a["name"]==name)]
    return rows[0] if len(rows)==1 else None


def _replace_prefix(body: str, old: str, new: str, *, legacy=False,
                    matched: list[bool] | None = None) -> str:
    old, new = old.strip("\n"), new.strip("\n")
    if not new:
        return body
    start = 0
    if legacy:
        heading = re.match(r"^# [^\n]+\n+", body)
        if heading:
            start = heading.end()

    def exact(prefix):
        if not prefix or not body.startswith(prefix, start):
            return False
        tail = body[start + len(prefix):]
        return tail in ("", "\n") or tail.startswith("\n\n")

    if exact(old):
        if matched is not None:
            matched.append(True)
        return body[:start] + new + body[start + len(old):]
    if exact(new) and matched is not None:
        matched.append(True)
    return body


def _live(library,artifacts,body,note_path,matched):
    record=_one(artifacts,"provenance","observation.json")
    if record is None:
        return body
    evidence=_json(library,record)
    if not isinstance(evidence,dict) or evidence.get("provider")!="fxtwitter":
        return body
    sid=evidence.get("status_id")
    handle=evidence.get("author_key")
    if not isinstance(sid,str) or not re.fullmatch(r"\d{1,25}",sid):
        return body
    # Original thread responses establish both order and authors. The
    # former fallback walked only same-author parents; no new context is
    # downloaded when refreshing an existing accepted version.
    responses={}
    for ref in evidence.get("responses",[]):
        artifact=_one(artifacts,"provider_response",ref["name"])
        if artifact is None or artifact["sha256"]!=ref["sha256"]:
            return body
        responses.setdefault(ref["url"],_json(library,artifact))
    response=responses.get("https://api.fxtwitter.com/2/thread/"+sid)
    focal = response.get("status") if isinstance(response, dict) and response.get("code") == 200 else None
    if isinstance(focal, dict) and live_node_id(focal) == sid:
        thread = LiveTweetFetcher.thread_nodes(response, focal, sid)
    else:
        # Reconstruct the original same-author status fallback from retained
        # responses only. Do not add cross-author parents not in the old body.
        def archived_status(status_id):
            for suffix in ("/en", ""):
                response = responses.get("https://api.fxtwitter.com/i/status/" + status_id + suffix)
                if isinstance(response, dict) and response.get("code") == 200:
                    node = response.get("tweet")
                    if isinstance(node, dict) and live_node_id(node) == status_id:
                        return node
            return None

        focal = archived_status(sid)
        if not isinstance(focal, dict) or live_node_id(focal) != sid:
            return body
        thread = [focal]
        current, seen = focal, {sid}
        who = normalize_twitter_author_key((focal.get("author") or {}).get("screen_name"))
        while who and len(thread) < 50:
            parent, parent_handle = LiveTweetFetcher.parent(current)
            if parent in seen or normalize_twitter_author_key(parent_handle) != who:
                break
            node = archived_status(parent)
            if (not isinstance(node, dict) or live_node_id(node) != parent
                    or normalize_twitter_author_key((node.get("author") or {}).get("screen_name")) != who):
                break
            seen.add(parent)
            thread.insert(0, node)
            current = node
    for node in thread:
        for item in (node,node.get("quote")):
            if not isinstance(item,dict) or not live_node_id(item) or item.get("translation") or item.get("lang")=="en":
                continue
            translated=responses.get("https://api.fxtwitter.com/i/status/"+live_node_id(item)+"/en")
            if isinstance(translated,dict) and translated.get("code")==200:
                candidate=translated.get("tweet")
                if isinstance(candidate,dict) and live_node_id(candidate)==live_node_id(item) and candidate.get("translation"):
                    item["translation"]=candidate["translation"]
    media=iter(evidence.get("media",[]))
    owned={a["sha256"]:a["path"] for a in artifacts if a["role"]=="media"}
    def no_network(*args,**kwargs):
        raise ValueError("presentation cannot acquire content")
    def embed(url,kind=None):
        captured=next(media)
        if captured.get("url")!=url:
            raise ValueError("archived media order does not match")
        local=captured.get("local_path")
        if local:
            match=re.fullmatch(r"docsrc-asset:([0-9a-f]{64})",local)
            if match is None or match[1] not in owned:
                raise ValueError("unowned archived media")
            result="![["+local+"|600]]"
            if note_path is not None:
                result=resolve_asset_links(result,{match[1]:posixpath.relpath(
                    owned[match[1]],str(PurePosixPath(note_path).parent))})
            return result
        return remote_media_link(captured["requested_url"])
    fetcher=LiveTweetFetcher(dict(LIVE_TWEET_SETTINGS),transport=no_network,
        archive_media=no_network,embed_local=no_network,clock=lambda:"",warn=lambda _:None,
        escape_text=markdown_text)
    fetcher.media_embed=embed
    old=[fetcher.render(node) for node in thread]
    if next(media,None) is not None:
        return body
    new=fetcher.render_thread(thread,sid,handle or "",rendered=old)
    original, replacement = "\n\n".join(old), "\n\n".join(new)
    # Earlier quoted bodies can be safely unwrapped only when the entire
    # original rendered block (including nested quotes/media) matches.
    quoted_blocks = ("\n".join(quote_lines(original)),
                     "\n\n".join("\n".join(quote_lines(post)) for post in old))
    for quoted in dict.fromkeys(quoted_blocks):
        repaired = _replace_prefix(body, quoted, replacement, matched=matched)
        if repaired != body:
            return repaired
    return _replace_prefix(body, original, replacement, matched=matched)


def _legacy(library,artifacts,body,matched):
    identity=_one(artifacts,"legacy_tweet_identity","identity.json")
    if identity is None:
        return body
    match=_json(library,identity)
    text=match.get("text")
    if not isinstance(text,str) or not text.strip():
        return body
    # Try the retained screenshot registry projection when the exact old
    # renderer output matches. Never infer handles from display names.
    registry=_one(artifacts,"legacy_registry","legacy-evidence.json")
    if registry is not None and not match.get("status_id"):
        evidence=_json(library,registry)
        posts=evidence.get("rows",{}).get("tweets",[])
        if len(posts)==1 and posts[0].get("text")==text:
            row=posts[0]
            post={**row,"timestamp":row.get("timestamp_iso"),
                  "media":json.loads(row.get("media_json") or "[]"),
                  "quoted_tweet":json.loads(row.get("quoted_tweet_json") or "null"),
                  "conversation_context":json.loads(row.get("conversation_json") or "[]")}
            for escape in (lambda x:x,markdown_text):
                old="\n".join(render_screenshot_body_legacy(post,escape=escape))
                new="\n".join(render_screenshot_body(post,escape=escape))
                result=_replace_prefix(body,old,new,legacy=True,matched=matched)
                if result!=body:
                    return result
    # Even without full structured context, the registered exact focal text
    # proves an isolated leading quotation is the author's own post. Leave
    # subsequent context and annotations alone.
    for value in (text,markdown_text(text)):
        result=_replace_prefix(body,"\n".join(quote_lines(value)),value,legacy=True,matched=matched)
        if result!=body:
            return result
    return body


def render_body(library,version_id: str,body: str, *, note_path: str|None=None,
                matched: list[bool] | None = None) -> str:
    artifacts=library._artifacts(version_id)
    try:
        screenshot=_one(artifacts,"screenshot_projection","primary.json")
        if screenshot is not None:
            post=_json(library,screenshot)
            return _replace_prefix(body,screenshot_text(post,legacy=True),screenshot_text(post),matched=matched)
        if _one(artifacts,"provenance","observation.json") is not None:
            evidence_match: list[bool] = []
            result = _live(library,artifacts,body,note_path,evidence_match)
            if evidence_match:
                if matched is not None:
                    matched.append(True)
                return result
            # If the full thread cannot be reconstructed (e.g. a historical
            # timeline/oEmbed capture), the retained focal identity can still
            # prove an isolated leading quote. Never guess other authors.
            identity = _one(artifacts,"tweet_identity","identity.json")
            if identity is not None:
                evidence = _json(library,identity)
                text = evidence.get("text")
                if isinstance(text,str) and text.strip():
                    for value in (markdown_text(text),text):
                        result = _replace_prefix(body,"\n".join(quote_lines(value)),value,matched=matched)
                        if result!=body:
                            return result
            return body
        return _legacy(library,artifacts,body,matched)
    except (CoreError,OSError,ValueError,TypeError,KeyError,AttributeError,StopIteration,RecursionError):
        # Optional historical evidence is not always complete. No uncertain
        # rewrite, no reacquisition and no loss of the original text.
        return body


def render_note(library,version_id: str,accepted: bytes, *, matched: list[bool] | None = None) -> bytes:
    row=library.db.execute("SELECT kind FROM versions WHERE id=?",(version_id,)).fetchone()
    if row is None or row["kind"]!="tweet":
        return accepted
    note=_one(library._artifacts(version_id),"markdown","document.md")
    if note is None:
        return accepted
    text=accepted.decode("utf-8")
    # Keep metadata, BOM, newline convention and any unrelated note text.
    header=re.match(r"^\ufeff?---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)",text)
    start=header.end() if header else 0
    start+=len(text[start:])-len(text[start:].lstrip("\r\n"))
    original=text[start:]
    crlf="\r\n" in original
    if crlf and "\n" in original.replace("\r\n",""):
        return accepted
    body=original.replace("\r\n","\n") if crlf else original
    rendered=render_body(library,version_id,body,note_path=note["path"],matched=matched)
    if rendered==body:
        return accepted
    return (text[:start]+(rendered.replace("\n","\r\n") if crlf else rendered)).encode("utf-8")
