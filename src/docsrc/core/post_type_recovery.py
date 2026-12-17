"""One-time v23 receipt enrichment, used only by the offline registry upgrade."""
from __future__ import annotations

from collections import Counter
import json
import re

from docsrc.acquisition.tweet_fetch import LiveTweetFetcher
from docsrc.acquisition.tweet_identity import live_status_id
from docsrc.acquisition.tweet_timeline import MAX_RECORD_BYTES, validate_status
from .filesystem import managed_path, verify


def _kind(node, sid: str) -> str | None:
    try:
        focal=validate_status(node,expected_id=sid)
        return "reply" if any(LiveTweetFetcher.parent(focal)) else "post"
    except (ValueError,TypeError,AttributeError,OverflowError):
        return None


def _native_response(value, sid: str) -> str | None:
    if not isinstance(value,dict) or value.get("code")!=200:
        return None
    # The provider's focal status/tweet must match the exact receipt identity;
    # never use a quoted or adjacent post to infer the focal type.
    for node in (value.get("status"),value.get("tweet")):
        kind=_kind(node,sid)
        if kind:return kind
    return None


def _read_json(root, relative, sha, size):
    if not 0<size<=MAX_RECORD_BYTES:return None
    try:
        return json.loads(verify(managed_path(root,relative),sha,size))
    except (ValueError,TypeError,UnicodeError):
        return None


def _packet_kind(root, prefix, packet):
    identity=packet.get("identity",{})
    if identity.get("namespace")!="tweet_status" or packet.get("provenance",{}).get("producer")!="native-tweet-fetch":
        return None
    sid=identity["external_id"]
    for asset in [a for a in packet.get("assets",[]) if a["role"]=="provider_response"][:4]:
        value=_read_json(root,prefix+"/"+asset["sha256"],asset["sha256"],asset["size"])
        kind=_native_response(value,sid)
        if kind:return kind
    return None


def recover(db, installation, version: int) -> tuple[list[tuple[str,int]],dict]:
    """Read only exact receipt-linked records, bounded per receipt. No writes or network."""
    counts=Counter(post=0,reply=0,unavailable=0)
    updates=[]
    for rowid,collection,generation,request in db.execute("""SELECT ci.rowid,i.collection,i.generation,ci.request_id
        FROM connector_items ci JOIN connector_instances i ON i.id=ci.instance_id
        WHERE json_extract(i.definition,'$.kind')='twitter' ORDER BY ci.rowid"""):
        # The typed suffix was written from native discovery before v23.
        match=re.fullmatch(r"poll-.+-(post|reply)-[0-9a-f]{64}",request)
        kind=match[1] if match else None
        actor="connector-"+generation
        args=(collection,actor,request)
        candidate=db.execute("""SELECT c.id,c.input_payload,c.prepared_payload,c.promotion_actor,c.promotion_id
            FROM stage_requests r JOIN stage_candidates c ON (r.collection,r.candidate_id)=(c.collection,c.id)
            WHERE (r.collection,r.actor,r.id)=(?,?,?)""",args).fetchone() if not kind else None
        snapshots=[]
        if not kind and version>=22:
            snapshots=[json.loads(e[0]) for e in db.execute("""SELECT a.evidence FROM admission_audit a
                WHERE (a.collection,a.actor,a.request_id)=(?,?,?)
                UNION SELECT a.evidence FROM admission_audit a JOIN stage_requests r
                ON (a.collection,a.actor,a.request_id)=(r.collection,r.actor,r.id)
                WHERE r.collection=? AND r.candidate_id=?""",(*args,collection,candidate[0] if candidate else None))]
            for snapshot in snapshots:
                reply=(snapshot.get("tweet_preview") or {}).get("is_reply")
                if isinstance(reply,bool):
                    kind="reply" if reply else "post"
                    break
        if not kind and candidate:
            for payload in dict.fromkeys(candidate[1:3]):
                if not payload:continue
                plan_row=db.execute("""SELECT plan FROM stage_payloads
                    WHERE id=? AND collection=? AND candidate_id=? AND status='owned'""",
                    (payload,collection,candidate[0])).fetchone()
                if not plan_row:continue
                plan=json.loads(plan_row[0])
                if plan["kind"]=="request":
                    source=plan["request"]
                    if source.get("profile")!="tweet":continue
                    for a in source.get("evidence",[]):
                        if (a["role"],a["name"])!=("tweet_record","timeline-content.json"):continue
                        node=_read_json(installation.staging,payload+"/"+a["sha256"],a["sha256"],a["size"])
                        kind=_kind(node,live_status_id(source["locator"]))
                        if kind:break
                elif plan["kind"]=="packets" and len(plan["packets"])==1:
                    kind=_packet_kind(installation.staging,payload,plan["packets"][0])
                if kind:break
        if not kind:
            # Direct Save and staged promotion both have exact acquisition
            # request lineage, including deduplicated accepted versions.
            versions=db.execute("""WITH intake(actor,id) AS (VALUES (?,?),(?,?))
                SELECT DISTINCT r.version_id,s.external_id FROM intake i
                JOIN requests r ON r.collection=? AND r.actor=i.actor
                AND (r.id=i.id OR EXISTS (SELECT 1 FROM acquisition_requests q
                    WHERE (q.collection,q.actor,q.id)=(r.collection,r.actor,r.id) AND q.parent_id=i.id))
                JOIN versions v ON v.id=r.version_id JOIN sources s ON s.id=v.source_id
                WHERE s.collection=r.collection AND s.namespace='tweet_status'""",
                (actor,request,candidate[3] if candidate else None,candidate[4] if candidate else None,collection)).fetchall()
            for version_id,sid in versions:
                for path,sha,size in db.execute("""SELECT path,sha256,size FROM artifacts
                    WHERE version_id=? AND role='provider_response' AND size<=? ORDER BY name LIMIT 4""",
                    (version_id,MAX_RECORD_BYTES)):
                    kind=_native_response(_read_json(installation.library,path,sha,size),sid)
                    if kind:break
                if kind:break
        if not kind and version>=19:
            ids=[v for snapshot in snapshots for v in snapshot.get("delivery_versions",[])]
            for vid,plan in db.execute("""SELECT version_id,plan FROM delivery_ext_transients
                WHERE collection=? AND state='owned' AND (candidate_id=? OR version_id IN (SELECT value FROM json_each(?)))""",
                (collection,candidate[0] if candidate else None,json.dumps(ids))):
                packets=json.loads(plan)["packets"]
                if len(packets)==1:kind=_packet_kind(installation.state/"transient",vid,packets[0])
                if kind:break
        counts[kind or "unavailable"]+=1
        if kind:updates.append((kind,rowid))
    return updates,dict(counts)
