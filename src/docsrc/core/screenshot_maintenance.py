"""Review-oriented screenshot diagnostics and exact-evidence reprocessing."""
from __future__ import annotations

import json
from collections import defaultdict
import re

from docsrc.acquisition.tweet_identity import validated_screenshot_timestamp
from .commands import Actor, Conflict, CoreError, IntakeRequest
from .models import AcquisitionRequest, AdmissionPolicy, Artifact
from .staging import Staging

MAX_FINDINGS = 1000


def audit_screenshots(library, actor: Actor, collection: str, *, author: str | None = None) -> dict:
    actor.require(collection)
    rows = library.db.execute("""
        SELECT s.id AS document_id,v.id AS version_id,a.name,a.sha256
        FROM documents s JOIN versions v ON v.id=s.current_version_id
        JOIN artifacts a ON a.version_id=v.id AND a.role='screenshot_extraction'
        WHERE s.collection=? AND s.visibility='active'
        ORDER BY s.id,a.name
    """, (collection,))
    groups: dict[str,dict[str,dict]] = defaultdict(dict)
    dates: list[dict] = []
    errors = []
    count = 0
    for row in rows:
        try:
            data = library.read_artifact(actor,row["document_id"],row["version_id"],
                                         "screenshot_extraction",row["name"],collection)
            evidence = json.loads(data)
            post = evidence["post"]
            digest = evidence["image_sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}",digest):
                raise ValueError("invalid screenshot evidence digest")
            key = post.get("author_key") or ""
            if author and author.lstrip("@").casefold() != key.lstrip("@").casefold():
                continue
            entry = {"document_id":row["document_id"],"version_id":row["version_id"],
                     "author":post.get("author"),"handle":post.get("handle"),
                     "timestamp":post.get("timestamp"),"timestamp_raw":post.get("timestamp_raw")}
            groups[digest][row["document_id"]] = entry
            def walk(value, relation="focal", depth=0):
                if not isinstance(value,dict) or depth > 4:
                    return
                timestamp = value.get("timestamp")
                raw = value.get("timestamp_raw")
                if timestamp and not validated_screenshot_timestamp(timestamp,raw):
                    dates.append({**entry,"image_sha256":digest,"relation":relation,
                                  "timestamp":timestamp,"timestamp_raw":raw,
                                  "reason":"absolute date lacks matching visible year evidence"})
                for child in value.get("conversation_context") or []:
                    walk(child,"context",depth+1)
                walk(value.get("quoted_tweet"),"quote",depth+1)
            walk(post)
            count += 1
        except (CoreError,ValueError,KeyError,TypeError,AttributeError):
            errors.append({"document_id":row["document_id"],"version_id":row["version_id"],"artifact":row["name"]})
    splits = [{"image_sha256":digest,"sources":list(entries.values())}
              for digest,entries in sorted(groups.items()) if len(entries)>1]
    return {"observations":count,"date_findings":dates[:MAX_FINDINGS],"date_count":len(dates),
            "split_candidates":splits[:MAX_FINDINGS],"split_count":len(splits),
            "unverified":errors[:MAX_FINDINGS],"unverified_count":len(errors),
            "note":"Multiple independent timeline posts can legitimately share a screenshot; review candidates, not automatic merges."}


def stage_reprocess(library, actor: Actor, collection: str, document_id: str, version_id: str,
                    model: str, request_id: str, image_sha256: str | None = None):
    actor.require(collection,save=True)
    if not actor.can_review or not actor.can_manage_identity:
        raise CoreError("screenshot repair requires owner permission")
    source = library.db.execute("SELECT current_version_id,visibility FROM documents WHERE id=? AND collection=?",
                                (document_id,collection)).fetchone()
    if source is None or source["visibility"]!="active":
        raise CoreError("unknown or withdrawn source")
    if source["current_version_id"]!=version_id:
        raise Conflict("current version changed; inspect before reprocessing")
    metadata = json.loads(library.db.execute("SELECT metadata FROM versions WHERE id=?",(version_id,)).fetchone()[0])
    images = [r for r in library._artifacts(version_id) if r["role"]=="original"
              and r["media_type"].startswith("image/") and (image_sha256 is None or r["sha256"]==image_sha256)]
    if len(images)!=1:
        raise CoreError("select one retained screenshot using --image-sha256")
    item=images[0]
    data=library.read_artifact(actor,document_id,version_id,"original",item["name"],collection)
    request=AcquisitionRequest(file=Artifact("original",item["name"],item["media_type"],data),
                               profile="tweet-screenshot",vision_model=model,reprocess=True,
                               tags=tuple(metadata.get("tags") or ()))
    return Staging(library).stage(actor,IntakeRequest(request_id,collection,AdmissionPolicy.STAGE,request))
