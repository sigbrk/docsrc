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
from docsrc.acquisition.tweet_identity import (live_node_id, live_status_id, normalize_twitter_author_key,
                                               twitter_key_from_url)
from docsrc.acquisition.tweet_render import attributed_thread
from .filesystem import verify
from .commands import CoreError
from .links import resolve_asset_links

PRESENTATION_VERSION = "author-aware-v5"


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


def _archived_thread(responses: dict, sid: str) -> list[dict]:
    """Reconstruct the historical captured thread from responses, never fetch."""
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
            return []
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
    return thread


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
    thread=_archived_thread(responses,sid)
    if not thread:
        return body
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



def _quote_forms(text: str, *, preserve_edges: bool=False) -> tuple[str, ...]:
    # Match only explicit quote wrappers and their blank-line spellings. Do
    # not normalize arbitrary whitespace, strip internal quotes, or alter
    # Unicode line separators in the underlying post.
    lines=(text if preserve_edges else text.strip("\n")).split("\n")
    return ("\n".join("> "+line if line else ">" for line in lines),
            "\n".join("> "+line for line in lines),
            "\n".join("> "+line if line else "" for line in lines))


def _post_texts(node: dict) -> set[str]:
    raw=node.get("text")
    translated=(node.get("translation") or {}).get("text")
    return {value for text in (raw,translated) if isinstance(text,str) and text.strip()
            for value in (text.replace("\r\n","\n").strip("\n"),
                          markdown_text(text.replace("\r\n","\n")).strip("\n"))}


def _embed_line(line: str) -> bool:
    return bool(re.fullmatch(r"!\[\[[^\]\n]+\]\]|!\[[^\]\n]*\]\([^\n]+\)",line))


def _legacy_markdown_body(body: str, known: str) -> str | None:
    """Repair the old generated single-post wrapper, not an unknown thread.

    The registered focal text must match every prose line before the first
    generated attachment or explicitly nested quote/warning. The suffix
    may contain only attachments, blank lines and nested callout content.
    Remove precisely one quote marker per line; retain literal content,
    existing links and the entire remainder of the note.
    """
    if not isinstance(known,str) or not known.strip():
        return None
    heading=re.match(r"^# Tweet by [^\n]+\n\n+",body)
    if heading is None:
        return None
    start=heading.end()
    block=re.match(r"(?:(?:> [^\n]*|>)(?:\n|$))+",body[start:])
    if block is None:
        return None
    old=block[0]
    plain=re.sub(r"(?m)^> ?","",old)
    lines=plain.split("\n")
    def callout(line):
        return line.startswith("> [!quote] Quoting ") or line=="> [!warning] Community Note:"
    first=next((i for i,line in enumerate(lines) if _embed_line(line) or callout(line)),None)
    if first is None or first==0 or lines[first-1].strip():
        return None
    main="\n".join(lines[:first]).strip()
    witness=known.replace("\r\n","\n").strip()
    if main not in (witness,markdown_text(witness)):
        return None
    nested=False
    for line in lines[first:]:
        if not line.strip():
            continue
        if _embed_line(line):
            nested=False
        elif callout(line):
            nested=True
        elif not (nested and (line==">" or line.startswith("> "))):
            return None
    return body[:start]+plain+body[start+len(old):]


def _media_only_texts(node: dict, capture: dict, fetcher: LiveTweetFetcher) -> set[str]:
    """Exact archived media bindings are the witness for textless posts."""
    if (not isinstance(node.get("text"),str) or node["text"].strip()
            or node.get("translation") or node.get("quote") or node.get("community_note")):
        return set()
    urls=fetcher.media_urls(node)
    if not urls:
        return set()
    parts=[]
    for url in urls:
        records={(entry.get("local_path") or "",entry.get("requested_url") or "")
                 for entry in capture.get("media",[]) if isinstance(entry,dict) and entry.get("url")==url}
        if len(records)!=1:
            return set()
        local,remote=next(iter(records))
        if local:
            if not isinstance(local,str) or any(c in local for c in "[]|\n\r"):
                return set()
            parts.append(("![["+local+"|600]]","![["+local+"]]"))
        elif isinstance(remote,str) and remote.startswith(("https://","http://")) and "\n" not in remote and "\r" not in remote:
            parts.append(("![Embedded Media|600]("+remote+")","![Embedded Media]("+remote+")"))
        else:
            return set()
    # Both recorded default-width and width-free renderings are exact
    # witnesses; never infer attachment ownership from position alone.
    return {"\n\n".join(part[style] for part in parts) for style in range(2)}


def _captured_post(archived: str, texts: set[str], *, structured: bool) -> str | None:
    """Recover a captured post body only with an exact authored-text witness.

    The verified archive supplies the per-post boundary and all trailing
    content. For a genuine provider thread the generated media, quote and
    warning suffixes belong to that same archived post. A synthetic/single
    focal record without provider evidence may prove only the exact text.
    """
    candidates={archived}
    lines=archived.split("\n")
    if all(line in ("",">") or line.startswith("> ") for line in lines):
        unquoted="\n".join(line[2:] if line.startswith("> ") else "" for line in lines)
        if archived in _quote_forms(unquoted):
            candidates.add(unquoted)
    proven=set()
    for candidate in candidates:
        for text in texts:
            if candidate==text:
                proven.add(candidate)
            elif structured and candidate.startswith(text+"\n\n"):
                tail=candidate[len(text)+2:]
                if (tail.startswith(("![","> [!quote] ","> [!warning] "))
                        and all(not line or line==">" or line.startswith("> ")
                                or _embed_line(line)
                                for line in tail.split("\n"))):
                    proven.add(candidate)
    return next(iter(proven)) if len(proven)==1 else None


def _legacy_link_variants(library,artifacts,capture,recorded,plain,note_path):
    """Match the original or its exact, registered link representation.

    A path is converted only as a candidate for an exact match. The visible
    replacement uses the same link tokens as the matching accepted prefix.
    No file is read through a path supplied by a capture.
    """
    yield recorded,plain
    local={entry["local_path"] for entry in capture.get("media",[])
           if isinstance(entry,dict) and isinstance(entry.get("local_path"),str)
           and entry["local_path"]}
    if not local:
        return
    owned={}
    for artifact in artifacts:
        if artifact["role"]=="media":
            owned.setdefault(artifact["sha256"],set()).add(artifact["path"])
    registry=_one(artifacts,"legacy_registry","legacy-evidence.json")
    rows=_json(library,registry).get("files",[]) if registry is not None else []
    candidates={}
    for entry in capture.get("media",[]):
        if not isinstance(entry,dict) or entry.get("local_path") not in local:
            continue
        old=entry["local_path"]
        relative=PurePosixPath(old)
        if relative.is_absolute() or ".." in relative.parts or relative.as_posix()!=old:
            continue
        hashes={row["sha256"] for row in rows if row.get("role")=="media"
                and (row.get("path")==old or str(row.get("path","")).endswith("/"+old))
                and row.get("sha256") in owned}
        if entry.get("sha256") in owned:
            hashes.add(entry["sha256"])
        candidates.setdefault(old,set()).update(hashes)
    paths={old:next(iter(hashes)) for old,hashes in candidates.items()
           if len(hashes)==1 and len(owned[next(iter(hashes))])==1}
    if not paths:
        return
    def logical(value):
        return re.sub(r"(?<=\[\[)([^\]\|\n]+)(?=\||\]\])|(?<=\]\()([^)\n]+)(?=\))",
                      lambda m:"docsrc-asset:"+paths[m[0]] if m[0] in paths else m[0],value)
    def present(value):
        value=logical(value)
        if note_path is None:
            return value
        base=str(PurePosixPath(note_path).parent)
        return resolve_asset_links(value,{digest:posixpath.relpath(next(iter(names)),base)
                                          for digest,names in owned.items() if len(names)==1})
    converted=tuple(present(post) for post in recorded),tuple(present(post) for post in plain)
    if converted!=(recorded,plain):
        yield converted


def _legacy_live(library,artifacts,body,note_path,identity,matched) -> str | None:
    """Refresh only a fully matched archived live prefix.

    For multiple posts require the provider's ordered, distinct status IDs
    and exact per-post text witnesses. A capture without provider responses
    can prove an isolated focal post, never the authorship of a thread.
    Conflicting matching archives do not authorize a rewrite.
    """
    sid=identity.get("status_id")
    if not isinstance(sid,str) or not re.fullmatch(r"\d{1,25}",sid):
        return None
    proposals=set()
    markdown_proposals=set()
    block_focal_fallback=False
    for artifact in artifacts:
        if artifact["role"]!="legacy_capture":
            continue
        payload=_json(library,artifact)
        normalized=payload.get("normalized")
        capture=payload.get("capture") or {}
        archive=normalized.get("thread_texts") if isinstance(normalized,dict) else None
        if isinstance(archive,list) and len(archive)>1:
            block_focal_fallback=True
        if (payload.get("schema_version")!=1 or str(payload.get("status_id"))!=sid
                or not isinstance(normalized,dict) or not isinstance(capture,dict)):
            block_focal_fallback=True
            continue
        try:
            if any(live_status_id(url)!=sid for url in
                   (payload.get("tweet_url"),normalized.get("url"))):
                block_focal_fallback=True
                continue
            if capture.get("requested_url") and live_status_id(capture["requested_url"])!=sid:
                block_focal_fallback=True
                continue
        except ValueError:
            block_focal_fallback=True
            continue
        handles={key for key in (
            normalize_twitter_author_key(identity.get("author_key")),
            normalize_twitter_author_key(normalized.get("author_screen_name")),
            twitter_key_from_url(normalized.get("author_url")),
            twitter_key_from_url(normalized.get("url")),
        ) if key}
        if len(handles)>1:
            block_focal_fallback=True
            continue
        handle=next(iter(handles),"")
        focal=normalized.get("tweet_text")
        if (capture.get("provider")=="legacy_markdown" and archive is None
                and not capture.get("responses") and handle
                and normalize_twitter_author_key(identity.get("author_key"))==handle):
            repaired=_legacy_markdown_body(body,identity.get("text"))
            if repaired is not None:
                markdown_proposals.add(repaired)
                continue
        if archive is None and isinstance(focal,str) and focal.strip():
            archive=[focal]
        if (not isinstance(archive,list) or not 1<=len(archive)<=50
                or any(not isinstance(post,str) or not post.strip() for post in archive)):
            continue
        raw_recorded=tuple(post.replace("\r\n","\n") for post in archive)
        recorded=tuple(post.strip("\n") for post in raw_recorded)
        responses={}
        conflicting=False
        for item in capture.get("responses",[]):
            if not isinstance(item,dict) or not isinstance(item.get("url"),str) or not isinstance(item.get("response"),dict):
                conflicting=True
                break
            url,raw=item["url"],item["response"]
            if url in responses and responses[url]!=raw:
                conflicting=True
                break
            responses[url]=raw
        if conflicting:
            block_focal_fallback=True
            continue
        thread=_archived_thread(responses,sid) if capture.get("provider")=="fxtwitter" else []
        if thread:
            if len(thread)>1:
                block_focal_fallback=True
            ids=[live_node_id(node) for node in thread]
            if len(thread)!=len(recorded) or not all(ids) or len(set(ids))!=len(ids) or ids.count(sid)!=1:
                continue
            focal_node=thread[ids.index(sid)]
            def consistent_author(node):
                key=normalize_twitter_author_key((node.get("author") or {}).get("screen_name"))
                url=node.get("url")
                return not url or (live_status_id(url)==live_node_id(node)
                                   and (not key or twitter_key_from_url(url) in ("",key)))
            if not all(consistent_author(node) for node in thread):
                block_focal_fallback=True
                continue
            focal_key=normalize_twitter_author_key((focal_node.get("author") or {}).get("screen_name"))
            if focal_key and handle and focal_key!=handle:
                block_focal_fallback=True
                continue
            handle=handle or focal_key
            options=[(_post_texts(node),True) for node in thread]
            if any(not texts for texts,_ in options):
                def no_network(*args,**kwargs):
                    raise ValueError("presentation cannot acquire content")
                fetcher=LiveTweetFetcher(dict(LIVE_TWEET_SETTINGS),transport=no_network,
                    archive_media=no_network,embed_local=no_network,clock=lambda:"",warn=lambda _:None)
                options=[(texts,structured) if texts else
                         (_media_only_texts(node,capture,fetcher),False)
                         for node,(texts,structured) in zip(thread,options,strict=True)]
            plain=[]
            for i,post in enumerate(recorded):
                # Repeated text across different captured status IDs is
                # ambiguous even if their array order happens to agree.
                witnesses=[(n,_captured_post(post,texts,structured=structured))
                           for n,(texts,structured) in enumerate(options)]
                witnesses=[(n,value) for n,value in witnesses if value is not None]
                if len(witnesses)!=1 or witnesses[0][0]!=i:
                    break
                plain.append(witnesses[0][1])
            if len(plain)!=len(recorded):
                continue
            plain=tuple(plain)
        else:
            if (len(recorded)!=1 or not isinstance(focal,str) or not focal.strip()
                    or (responses and capture.get("provider")=="fxtwitter")):
                continue
            known=identity.get("text")
            if not isinstance(known,str) or known.replace("\r\n","\n").strip("\n")!=focal.replace("\r\n","\n").strip("\n"):
                continue
            value=_captured_post(recorded[0],_post_texts({"text":focal}),structured=False)
            if value is None:
                continue
            plain=(value,)
            thread=[{"id":sid,"author":{"screen_name":handle}}]
        for old,posts in _legacy_link_variants(library,artifacts,capture,raw_recorded,plain,note_path):
            replacement="\n\n".join(attributed_thread(thread,sid,handle,posts,escape=markdown_text))
            combined="\n\n".join(posts)
            trimmed=tuple(post.strip("\n") for post in old)
            prefixes={"\n\n".join(trimmed),combined,*_quote_forms(combined)}
            for style in range(3):
                prefixes.add("\n\n".join(_quote_forms(post)[style] for post in posts))
            if old!=trimmed:
                # Media-only posts start with the renderer's literal two
                # newlines. Historical wrappers include those blank lines.
                joined="\n\n".join(old)
                prefixes.update((joined,*_quote_forms(joined,preserve_edges=True)))
                for style in range(3):
                    prefixes.add("\n\n".join(_quote_forms(post,preserve_edges=True)[style] for post in old))
            for prefix in prefixes:
                proof=[]
                result=_replace_prefix(body,prefix,replacement,legacy=True,matched=proof)
                if proof:
                    proposals.add(result)
    if not block_focal_fallback:
        proposals.update(markdown_proposals)
    if len(proposals)==1:
        if matched is not None:
            matched.append(True)
        return next(iter(proposals))
    # An unresolved multi-post capture must not fall through to a focal
    # prefix guess. Retain the old isolated-focal fallback only when there
    # is no multi-post evidence. Conflicting exact matches also refuse.
    return body if proposals or block_focal_fallback else None


def _legacy(library,artifacts,body,note_path,matched):
    identity=_one(artifacts,"legacy_tweet_identity","identity.json")
    if identity is None:
        return body
    match=_json(library,identity)
    if match.get("status_id") and any(a["role"]=="legacy_capture" for a in artifacts):
        result=_legacy_live(library,artifacts,body,note_path,match,matched)
        if result is not None:
            return result
    text=match.get("text")
    if not isinstance(text,str):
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
    if not text.strip():
        return body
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
        return _legacy(library,artifacts,body,note_path,matched)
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
