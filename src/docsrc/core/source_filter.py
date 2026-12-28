"""Read-only source-directory filters over existing document and intake evidence."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit
import json
import re

from docsrc.export.corpus import sx_key
from .commands import CoreError
from .source_directory import _owner, endpoints


@dataclass(frozen=True)
class SourceFilter:
    endpoint_count: int
    handles: tuple[str, ...]
    names: tuple[str, ...]
    library_bylines: tuple[str, ...]
    watch_locators: tuple[str, ...]
    feed_locators: tuple[str, ...]
    receipt_prefixes: tuple[str, ...]
    connector_actors: tuple[str, ...]

    def receipt(self, alias: str, request: str | None = None) -> tuple[str, list]:
        """Match source-attributed receipts, including retained watch prefixes."""
        # Resolve the connector first. Otherwise SQLite can scan its entire
        # item ledger for every receipt instead of using (instance_id, request_id).
        request = request or alias+".id"
        clause = f"""(({alias}.actor IN (SELECT value FROM json_each(?))) OR
            ({alias}.actor LIKE 'connector-%' AND (
             EXISTS (SELECT 1 FROM json_each(?) k WHERE instr({request},k.value)=1)
             OR EXISTS (SELECT 1 FROM admission_decisions d
                WHERE (d.collection,d.actor,d.request_id)=({alias}.collection,{alias}.actor,{request})
                AND d.author_key IN (SELECT value FROM json_each(?)))
             OR EXISTS (SELECT 1 FROM connector_instances i CROSS JOIN connector_items ci ON ci.instance_id=i.id
                WHERE i.collection={alias}.collection AND i.generation=substr({alias}.actor,length('connector-')+1)
                AND {alias}.actor='connector-'||i.generation
                AND ci.request_id={request} AND ci.source_key IN (SELECT value FROM json_each(?))))))"""
        return clause, [json.dumps(x) for x in (self.connector_actors,self.receipt_prefixes,self.watch_locators,(*self.feed_locators,*self.watch_locators))]

    def status_prefixes(self) -> list[str]:
        return [f"https://{host}/{handle}/status/" for handle in self.handles
                for host in ("x.com", "twitter.com")]

    def urls(self, expression: str) -> tuple[str, list]:
        return f"EXISTS (SELECT 1 FROM json_each(?) k WHERE instr(lower(coalesce({expression},'')),k.value)=1)", [json.dumps(self.status_prefixes())]

    def document(self, collection: str) -> tuple[str, list]:
        direct, direct_args = self.receipt("r", "coalesce(q.parent_id,r.id)")
        staged, staged_args = self.receipt("sr")
        # Historical articles have no live connector receipt. Their verified,
        # durable canonical alias is bound to the exact publication /feed
        # endpoint, independent of which archive job originally saved them.
        publication_prefixes=[locator[:-len("/feed")]+"/p/" for locator in self.feed_locators
                              if urlsplit(locator).path=="/feed"]
        # Build matching promotion keys and publication IDs once per query.
        # A correlated scan here multiplies the entire history by the library size.
        # X articles and some older status captures have a canonical permalink
        # but no tweet match row. Require the exact handle AND the document ID.
        # A verified focal author takes precedence over the account whose
        # poll or archive happened to bring the post into the library.
        return f"""(CASE WHEN s.namespace='tweet_status' AND EXISTS (
                SELECT 1 FROM tweet_match_index t WHERE t.document_id=s.id AND t.author_key!='')
            THEN EXISTS (SELECT 1 FROM tweet_match_index t WHERE t.document_id=s.id
                AND lower(ltrim(t.author_key,'@')) IN (SELECT value FROM json_each(?)))
            ELSE (s.namespace='tweet_status'
                AND EXISTS (SELECT 1 FROM versions current, json_each(?) endpoint
                    WHERE current.id=s.current_version_id AND current.document_id=s.id
                    AND rtrim(lower(json_extract(current.metadata,'$.source_url')),'/')=endpoint.value||s.external_id))
            OR (c.kind='tweet' AND EXISTS (SELECT 1 FROM library_authors u
                  WHERE u.document_id=s.id AND u.author_key IN (SELECT value FROM json_each(?))
                  AND (lower(u.display)='@'||u.author_key OR
                       substr(lower(u.display),-length(u.author_key)-4)=' (@'||u.author_key||')')))
            OR (c.kind!='tweet' AND EXISTS (SELECT 1 FROM library_authors u
                  WHERE u.document_id=s.id AND u.author_key IN (SELECT value FROM json_each(?))))
            OR EXISTS (SELECT 1 FROM library_authors u
                  WHERE u.document_id=s.id AND u.author_key IN (SELECT value FROM json_each(?))
                  AND NOT EXISTS (SELECT 1 FROM tweet_match_index t
                      WHERE t.document_id=u.document_id AND t.status_id IS NOT NULL AND t.author_key=u.author_key))
            OR s.id IN (SELECT a.document_id FROM document_aliases a,json_each(?) p
                       WHERE a.collection=?
                       AND a.namespace='substack_post_url' AND instr(a.external_id,p.value)=1)
            OR s.id IN (SELECT original.document_id FROM requests r JOIN versions original ON original.id=r.version_id
                LEFT JOIN acquisition_requests q ON (q.collection,q.actor,q.id)=(r.collection,r.actor,r.id)
                WHERE r.collection=? AND
                ({direct} OR (q.parent_id IS NOT NULL AND (r.actor,q.parent_id) IN (
                  SELECT st.promotion_actor,st.promotion_id FROM stage_requests sr JOIN stage_candidates st
                  ON (sr.collection,sr.candidate_id)=(st.collection,st.id)
                  WHERE sr.collection=? AND st.promotion_actor IS NOT NULL AND st.promotion_id IS NOT NULL
                  AND {staged})))) END)""", [json.dumps(self.handles),json.dumps(self.status_prefixes()),
                                        json.dumps(self.handles),
                                        json.dumps(self.names),json.dumps(self.library_bylines),
                                        json.dumps(publication_prefixes),collection,collection,*direct_args,collection,*staged_args]

    def candidate(self) -> tuple[str, list]:
        receipt, args = self.receipt("sr")
        input_url, input_args = self.urls("json_extract(p.plan,'$.request.locator')")
        packet_url, packet_args = self.urls("json_extract(j.value,'$.metadata.source_url')")
        # Never infer a different tweet account from an ambiguous display name.
        return f"""(EXISTS (SELECT 1 FROM stage_requests sr
                  WHERE (sr.collection,sr.candidate_id)=(c.collection,c.id) AND {receipt})
            OR EXISTS (SELECT 1 FROM stage_payloads p WHERE p.id=c.input_payload AND {input_url})
            OR EXISTS (SELECT 1 FROM stage_payloads p,json_each(p.plan,'$.packets') j
                 WHERE p.id=c.prepared_payload AND ({packet_url} OR
                   (coalesce(json_extract(j.value,'$.identity.namespace'),'') NOT IN ('tweet_status','tweet_screenshot')
                    AND EXISTS (SELECT 1 FROM json_each(j.value,'$.metadata.authors') a
                       WHERE lower(ltrim(trim(a.value),'@')) IN (SELECT value FROM json_each(?)))))))""", [
            *args,*input_args,*packet_args,json.dumps(self.names)]

    def audit(self) -> tuple[str, list]:
        receipt, args = self.receipt("a", "a.request_id")
        url, url_args = self.urls("json_extract(a.evidence,'$.source_url')")
        return f"""({receipt} OR {url}
           OR lower(json_extract(a.evidence,'$.tweet_preview.handle')) IN (SELECT value FROM json_each(?))
           OR (json_extract(a.evidence,'$.tweet_preview') IS NULL
               AND coalesce(json_extract(a.evidence,'$.document_kind'),'')!='tweet'
               AND coalesce(d.author_key,'') NOT LIKE 'https://x.com/%'
               AND EXISTS (SELECT 1 FROM json_each(a.evidence,'$.authors') x
                   WHERE lower(ltrim(trim(x.value),'@')) IN (SELECT value FROM json_each(?)))))""", [
            *args,*url_args,json.dumps(self.handles),json.dumps(self.names)]


def load_source_filter(db, actor, collection: str, ident: str) -> SourceFilter:
    _owner(db, actor, collection)
    if not re.fullmatch(r"[0-9a-f]{32}",ident):
        raise ValueError("invalid monitored source ID")
    row = db.execute("SELECT name,aliases,kind FROM sources WHERE collection=? AND id=?", (collection,ident)).fetchone()
    if row is None:
        raise CoreError("source no longer exists; clear the monitored source filter")
    linked = {(r["platform"],r["locator"]) for r in db.execute(
        "SELECT platform,locator FROM source_endpoints WHERE collection=? AND source_id=?", (collection,ident))}
    handles = sorted(locator.rsplit("/",1)[-1] for platform,locator in linked if platform=="twitter")
    watches = sorted(locator for platform,locator in linked if platform in {"twitter","youtube","reddit"})
    feeds = sorted(locator for platform,locator in linked if platform in {"rss", "substack"})
    names = {sx_key(value) for value in [row["name"],*json.loads(row["aliases"])] if sx_key(value)}
    # A known duplicate directory name is ambiguous unless endpoints supply
    # stronger provenance. Do not broaden the filter on that name alone.
    for other in db.execute("SELECT name,aliases FROM sources WHERE collection=? AND id!=?",(collection,ident)):
        names.difference_update(sx_key(value) for value in [other["name"],*json.loads(other["aliases"])])
    bylines = []
    for link in db.execute("SELECT author_key,source_id FROM source_library_bylines WHERE collection=?", (collection,)):
        names.discard(link["author_key"])
        if link["source_id"] == ident:
            bylines.append(link["author_key"])
    if bylines and not linked:
        names.clear()
    # Historical imports use an archive job actor rather than the live poll
    # actor. Resolve every job through its endpoint's current directory owner.
    actors = [r[0] for r in db.execute("""SELECT 'archive-'||a.job_id
        FROM connector_archives a JOIN connector_instances i ON i.id=a.instance_id
        JOIN source_endpoints e ON e.collection=i.collection AND e.platform=json_extract(i.definition,'$.kind')
            AND e.locator=a.source_key WHERE e.collection=? AND e.source_id=?""", (collection,ident))]
    # PubMed has a single immutable discovery scope per generation.
    for r in db.execute("SELECT generation,definition FROM connector_instances WHERE collection=?", (collection,)):
        definition=json.loads(r["definition"])
        if definition["kind"] == "pubmed" and any((e.platform,e.locator) in linked for e in endpoints(definition)):
            actors.append("connector-"+r["generation"])
    return SourceFilter(len(linked),tuple(handles),tuple(sorted(names)),tuple(sorted(bylines)),tuple(watches),tuple(feeds),
                        tuple("poll-"+locator.rsplit("/",1)[-1]+"-" for platform,locator in linked if platform in {"twitter","youtube"}),tuple(actors))
