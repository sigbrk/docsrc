"""Collection-local references. Only verified tweet content supplies fetch targets."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
import re
from urllib.parse import urlsplit
from uuid import uuid4

from . import admission_classifier as classifier
from .collections import require_collection_writable
from .commands import Conflict, CoreError, IntakeRequest
from .intake import acquire_steps
from .io_steps import IO
from .models import AcquisitionRequest, AdmissionPolicy, DocumentIdentity, fingerprint
from .prepared import encode_packets
from .retention import require_identity
from .staging import Staging

URL = re.compile(r"""https?://[^\s<>\x00-\x1f"']+""", re.I)
EXCLUDED = ("twimg.com", "facebook.com", "instagram.com", "tiktok.com", "linkedin.com",
            "bsky.app", "threads.net", "threads.com", "discord.gg", "t.me", "doubleclick.net",
            "googleadservices.com", "googlesyndication.com", "pic.twitter.com")
MEDIA = re.compile(r"\.(?:jpe?g|png|gif|avif|webp|svg|mov|mp4|webm|mp3|wav|m3u8|zip|exe)$", re.I)


def eligible(url):
    from docsrc.acquisition.dispatch import url_profile
    from docsrc.acquisition.network import clean_url
    try:
        url = clean_url(url)
        parts = urlsplit(url)
        if len(url.encode())>2048 or url_profile(url) != "website" or MEDIA.search(parts.path):
            return None
        if any(parts.hostname == host or parts.hostname.endswith("."+host) for host in EXCLUDED):
            return None
        if parts.path.rstrip("/").lower() in {"", "/login", "/signup", "/share", "/intent/tweet"} and not parts.query:
            return None
        return url
    except (ValueError, UnicodeError):
        return None


def links(text):
    # Reverse markdown_text escapes, leaving the stored bytes untouched.
    text = re.sub(r"\\([\\`*_{}\[\]()<>#+\-.!|])", r"\1", text)
    found = {}
    for match in URL.finditer(text):
        if len(match[0])>2056:
            continue
        url = match[0].rstrip(".,;:!?…")
        for left,right in (("(",")"),("[","]"),("{","}")):
            while url.endswith(right) and url.count(right)>url.count(left):
                url = url[:-1]
        if canonical := eligible(url):
            found[canonical] = None
    return list(found)


def monitored_links(request, author):
    from docsrc.acquisition.tweet_identity import repost_text
    if not isinstance(request, AcquisitionRequest) or not author:
        return []
    for asset in request.evidence:
        if asset.role=="tweet_record" and asset.name=="timeline-content.json":
            node=json.loads(asset.data)
            handle=(node.get("author") or {}).get("screen_name")
            if not handle or handle.lower()!=author.rstrip("/").split("/")[-1].lower():
                return []
            text=node.get("text") or ""
            return [] if repost_text(text) else links(text)
    return []


def index_post(db,collection,sid,text,candidate=None):
    """Index direct references without network access, including before an article exists."""
    if not sid or not isinstance(text,str) or not text:
        return
    urls=links(text)
    if not candidate:
        for (old,) in db.execute("""SELECT locator FROM document_references WHERE collection=?
                AND source_namespace='tweet_status' AND source_key=? AND source_candidate IS NULL""",
                (collection,sid)).fetchall():
            if old not in urls:
                db.execute("""DELETE FROM document_references WHERE collection=? AND source_namespace='tweet_status'
                    AND source_key=? AND locator=?""",(collection,sid,old))
    for url in urls:
        key=urlsplit(url)._replace(fragment="").geturl()
        # A previous download can establish the final URL for a short link.
        prior=db.execute("""SELECT target_key,target_candidate FROM document_references
            WHERE collection=? AND locator=? AND target_namespace='web' LIMIT 1""",(collection,url)).fetchone()
        target,stage=prior if prior else (key,None)
        db.execute("""INSERT OR IGNORE INTO document_references
            (collection,source_namespace,source_key,source_candidate,locator,target_namespace,target_key,target_candidate)
            VALUES (?,'tweet_status',?,?,?,'web',?,?)""",(collection,sid,candidate,url,target,stage))
    if not candidate:
        db.execute("""UPDATE document_references SET source_candidate=NULL
            WHERE collection=? AND source_namespace='tweet_status' AND source_key=?""",(collection,sid))


def index_staged(db,collection,candidate,value):
    if isinstance(value,AcquisitionRequest):
        for asset in value.evidence:
            if asset.role=="tweet_record" and asset.name=="timeline-content.json":
                try:
                    node=json.loads(asset.data)
                except ValueError:
                    return
                if isinstance(node,dict) and isinstance(node.get("text"),str) and isinstance(node.get("id"),str):
                    index_post(db,collection,node["id"],node["text"],candidate)
    elif value.identity.namespace=="tweet_status":
        index_post(db,collection,value.identity.external_id,value.markdown.decode(),candidate)


def _endpoint(lib, collection, identity, candidate=None):
    doc=lib._document(collection,identity)
    if doc and doc["visibility"]=="active":
        row=lib.db.execute("SELECT metadata,coverage FROM versions WHERE id=?",(doc["current_version_id"],)).fetchone()
        if row and row["coverage"] not in ("bookmark","metadata_only"):
            return dict(source_id=doc["id"],title=json.loads(row["metadata"])["title"])
    if candidate:
        row=lib.db.execute("SELECT state FROM stage_candidates WHERE collection=? AND id=?",
                           (collection,candidate)).fetchone()
        if row and row["state"] in ("inbox","filtered"):
            return dict(candidate_id=candidate,state=row["state"],title=identity.external_id)
    return None


def _target(lib,collection,url):
    key=urlsplit(url)._replace(fragment="").geturl()
    for row in lib.db.execute("""SELECT target_key,target_candidate FROM document_references
            WHERE collection=? AND target_namespace='web' AND (locator=? OR target_key=?)""",
            (collection,url,key)):
        identity=DocumentIdentity("web",row["target_key"])
        if endpoint:=_endpoint(lib,collection,identity,row["target_candidate"]):
            return identity,endpoint
    identity=DocumentIdentity("web",key)
    return identity,_endpoint(lib,collection,identity)


def references(lib,collection,identity,text=""):
    if identity.namespace=="tweet_status":
        return {"articles":[dict(url=url,target=_target(lib,collection,url)[1]) for url in links(text)]}
    if identity.namespace!="web":
        return {}
    sources={}
    for row in lib.db.execute("""SELECT source_namespace,source_key,source_candidate FROM document_references
            WHERE collection=? AND target_namespace=? AND target_key=?""",
            (collection,identity.namespace,identity.external_id)):
        source=DocumentIdentity(row["source_namespace"],row["source_key"])
        if endpoint:=_endpoint(lib,collection,source,row["source_candidate"]):
            if source.namespace=="tweet_status" and "candidate_id" in endpoint:
                endpoint["title"]="Post "+source.external_id
            sources[source]=endpoint
    return {"referenced_by":list(sources.values())}


def _admit(lib,actor,collection,packet,*,classify,policy_snapshot,fence,clock,generation):
    request="linked-"+uuid4().hex
    outcome="archive"
    if classify:
        if policy_snapshot:
            from .admission_policy import ResolvedSourcePolicy
            frozen,snapshot=policy_snapshot
            policy=ResolvedSourcePolicy.model_validate(snapshot["policy"])
            reason=snapshot["monitoring_reason"]
        else:
            revision,config=classifier.settings(lib.db,collection)
            frozen={"revision":revision,"config":config.model_dump(mode="json")}
            policy=config.defaults.resolve(None)
            reason=""
        # Trust to follow links does not confer trust to archive every destination
        # or to forward a third party's article.
        policy=policy.model_copy(update=dict(delivery_enabled=False,
            archive="all_relevant" if policy.archive=="all" else policy.archive))
        plan={"classifier":frozen,
              "policies":{"article":{"policy":policy.model_dump(mode="json"),"monitoring_reason":reason}}}
        entry=dict(request_id=request,kind="packet",packet=encode_packets((packet,))[0][0],
                   binding=fingerprint([packet.identity.external_id,packet.markdown.decode()]),
                   identity=asdict(packet.identity),metadata=packet.metadata.record(),
                   author_key=None,policy_key="article",document_kind="website")
        yield from classifier.assess_steps(lib,collection,actor.id,plan,[entry],load=lambda _:packet,
            fence=fence,clock=clock,connector_generation=generation)
        fence()
        outcome=classifier.decision(lib.db,collection,actor.id,entry,plan)["outcome"]
    command=IntakeRequest(request,collection,AdmissionPolicy.AUTO_SAVE if outcome=="archive"
                          else AdmissionPolicy.CLASSIFY,packet)
    if outcome!="archive":
        receipt=yield from Staging(lib).stage_steps(actor,command,initial_filtered=outcome=="filter",allow_eviction=False)
    else:
        receipt=yield from acquire_steps(lib,actor,command,before_commit=fence)
    if classify:
        with lib.db:
            classifier.settle_audit(lib.db,collection,actor.id,request,receipt.status,clock())
    return _endpoint(lib,collection,packet.identity,getattr(receipt,"candidate_id",None))


def download_steps(lib,actor,collection,source,candidate,url,*,classify,check,policy_snapshot=None,
                   clock=lambda:datetime.now(timezone.utc),generation=None):
    from docsrc.acquisition.web import website
    actor.require(collection,save=True)
    def fence():
        require_collection_writable(lib.db,collection)
        require_identity(lib.db,collection,source)
        check()
        if candidate and not _endpoint(lib,collection,source,candidate):
            raise Conflict("Staged source no longer available")
    fence()
    if not eligible(url):
        raise ValueError("Unsupported article link")
    target,endpoint=_target(lib,collection,url)
    if not endpoint:
        require_identity(lib.db,collection,target)
        packet=yield IO(lambda:website(AcquisitionRequest(url,"website"),allow_url=eligible),connector_generation=generation)
        fence()
        if not eligible(packet.identity.external_id):
            raise CoreError("Redirect did not lead to an eligible article")
        require_identity(lib.db,collection,packet.identity)
        target,endpoint=_target(lib,collection,packet.identity.external_id)
        if not endpoint:
            endpoint=yield from _admit(lib,actor,collection,packet,classify=classify,policy_snapshot=policy_snapshot,
                                       fence=fence,clock=clock,generation=generation)
    fence()
    if not endpoint:
        raise Conflict("Article is no longer available")
    if not _endpoint(lib,collection,source,candidate):
        # Forward-only posts have no retained source to navigate back to.
        return endpoint
    with lib.db:
        lib.db.execute("""UPDATE document_references SET target_key=?,target_candidate=?
            WHERE collection=? AND target_namespace='web' AND (locator=? OR target_key=?)""",
            (target.external_id,endpoint.get("candidate_id"),collection,url,target.external_id))
        lib.db.execute("""INSERT OR REPLACE INTO document_references
            (collection,source_namespace,source_key,source_candidate,locator,target_namespace,target_key,target_candidate)
            VALUES (?,?,?,?,?,?,?,?)""",(collection,source.namespace,source.external_id,candidate,url,
                                          target.namespace,target.external_id,endpoint.get("candidate_id")))
    return endpoint


def stage_source(item):
    from docsrc.acquisition.tweet_identity import live_status_id
    preview=item.get("tweet_preview") or item.get("reply_preview")
    if preview and preview.get("url"):
        return DocumentIdentity("tweet_status",live_status_id(preview["url"])),preview.get("text","")
    outputs=item.get("outputs",[])
    if len(outputs)==1 and outputs[0].get("identity"):
        return DocumentIdentity(**outputs[0]["identity"]),outputs[0].get("preview","")
    return None,""


def manual_steps(lib,actor,collection,record,revision,url):
    candidate=record if isinstance(revision,int) else None
    if not actor.can_review or not actor.can_manage_identity:
        raise CoreError("Article download requires owner access")
    if candidate:
        staging=Staging(lib)
        def check():
            row=staging._row(collection,candidate)
            if row["revision"]!=revision or row["state"] not in ("inbox","filtered"):
                raise Conflict("Staged post changed. Refresh and retry.")
        check()
        source,text=stage_source(staging.show(actor,candidate,collection))
    else:
        def check():
            row=lib.db.execute("""SELECT namespace,external_id FROM documents WHERE collection=? AND id=?
                AND current_version_id=? AND visibility='active'""",(collection,record,revision)).fetchone()
            if not row:
                raise Conflict("Library post changed. Refresh and retry.")
            return DocumentIdentity(*row)
        source=check()
        from .representation import body_preview
        text=body_preview(lib.read_markdown(actor,record,collection,version_id=revision))["text"]
    if not source or source.namespace!="tweet_status" or url not in links(text):
        raise ValueError("Choose an article link from this post")
    return (yield from download_steps(lib,actor,collection,source,candidate,url,classify=bool(candidate),check=check))
