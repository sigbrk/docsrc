"""Owner-supervised semantic topic discovery and assignment editing.

Definitions and proposal memberships are durable, collection scoped, and
version fenced. Only approved memberships reach the existing publication,
research and dossier machinery. No model is called by review operations.
"""
from __future__ import annotations

from dataclasses import asdict
import json
from uuid import uuid4

from .commands import wire_document_fields, Actor, Conflict, CoreError
from .semantic import Classification, Topic, Taxonomy
from .semantic_registry import SemanticRegistry, require_unclaimed_sources

MODES = ("automatic", "review-new", "review-all")


def mode_for(db, collection: str) -> str:
    row = db.execute("SELECT mode FROM semantic_review_settings WHERE collection=?",(collection,)).fetchone()
    return row[0] if row else "review-new"


def provisional_ids(db, collection: str) -> set[str]:
    return {r[0] for r in db.execute("SELECT topic_id FROM semantic_provisional_topics WHERE collection=?",(collection,))}


def review_status(db, collection: str) -> dict:
    pending = db.execute("SELECT count(*) FROM semantic_review_documents WHERE collection=?",(collection,)).fetchone()[0]
    provisional = db.execute("SELECT count(*) FROM semantic_provisional_topics WHERE collection=?",(collection,)).fetchone()[0]
    reindex=db.execute("SELECT count(*) FROM semantic_reindex_results WHERE collection=? AND state='pending'",(collection,)).fetchone()[0]
    return {"review_mode":mode_for(db,collection),"pending_review_documents":pending,"provisional_topics":provisional,
            "pending_reindex_documents":reindex}


def require_settled(db, collection: str) -> None:
    state=review_status(db,collection)
    if state["provisional_topics"] or state["pending_review_documents"]:
        raise Conflict("resolve pending topics and document reviews before taxonomy consolidation")


def topics(library, actor: Actor, collection: str) -> dict:
    reg=SemanticRegistry(library.db)
    revision,taxonomy=reg.taxonomy(actor,collection,include_provisional=True)
    provisional=provisional_ids(library.db,collection)
    direct={r[0]:r[1] for r in library.db.execute("""SELECT a.topic_id,count(*) FROM semantic_topic_assignments a
        JOIN semantic_classifications c ON (c.collection,c.document_id)=(a.collection,a.document_id)
        JOIN documents s ON (s.collection,s.id,s.current_version_id)=(c.collection,c.document_id,c.version_id)
        WHERE a.collection=? AND s.visibility='active' GROUP BY a.topic_id""",(collection,))}
    pending={r[0]:r[1] for r in library.db.execute("""SELECT topic_id,count(DISTINCT document_id)
        FROM (SELECT topic_id,document_id FROM semantic_pending_assignments WHERE collection=?
              UNION ALL SELECT a.topic_id,p.document_id FROM semantic_section_topics a
              JOIN semantic_sections p ON (p.collection,p.job_id)=(a.collection,a.job_id)
              WHERE a.collection=? AND EXISTS (SELECT 1 FROM semantic_provisional_topics q
                  WHERE (q.collection,q.topic_id)=(a.collection,a.topic_id))
              AND NOT EXISTS (SELECT 1 FROM semantic_classifications c WHERE
                  (c.collection,c.document_id,c.version_id)=(p.collection,p.document_id,p.version_id)))
        GROUP BY topic_id""",(collection,collection))}
    return {"revision":revision,**review_status(library.db,collection),
            "items":[{**asdict(t),"provisional":t.id in provisional,
                      "direct_sources":direct.get(t.id,0),"pending_sources":pending.get(t.id,0)}
                     for t in sorted(taxonomy.by_id.values(),key=lambda t:t.path)]}


def _reindex_snapshot(row) -> dict:
    return {"job_id":row["job_id"],"document_id":row["document_id"],"state":row["state"],
            "before_model":row["before_model"],"before_summary":row["before_summary"],
            "before_tags":json.loads(row["before_tags"]),"model":row["model"],
            "proposed_summary":row["proposed_summary"],"proposed_tags":json.loads(row["proposed_tags"]),
            "approved_tags":json.loads(row["approved_tags"]) if row["approved_tags"] is not None else None}


def reindex_history(library, actor: Actor, collection: str, job_id: str) -> dict:
    actor.require(collection)
    if not actor.can_manage_identity:
        raise CoreError("reindex history requires owner access")
    rows=library.db.execute("""SELECT p.*,j.model,i.version_id,v.metadata
        FROM semantic_reindex_results p JOIN semantic_jobs j ON (j.collection,j.id)=(p.collection,p.job_id)
        JOIN semantic_job_items i ON (i.collection,i.job_id,i.document_id)=(p.collection,p.job_id,p.document_id)
        JOIN documents s ON (s.collection,s.id)=(p.collection,p.document_id)
        JOIN versions v ON v.id=i.version_id
        WHERE p.collection=? AND p.job_id=? AND p.state<>'running' AND s.visibility='active'
        ORDER BY i.ordinal""",(collection,job_id))
    return {"items":[{**_reindex_snapshot(r),"version_id":r["version_id"],
                      "title":json.loads(r["metadata"])["title"]} for r in rows]}


def documents(library, actor: Actor, collection: str, *, pending: bool=True,
              reindex_only: bool=False, query: str="", limit: int=20, offset: int=0) -> dict:
    revision,_=SemanticRegistry(library.db).taxonomy(actor,collection,include_provisional=True)
    if (type(pending) is not bool or type(reindex_only) is not bool or type(limit) is not int or type(offset) is not int
            or not 1<=limit<=128 or not 0<=offset<=1000000
            or not isinstance(query,str) or len(query.encode())>512):
        raise ValueError("invalid semantic review page")
    author=query.removeprefix("author:").strip() if query.startswith("author:") else ""
    if author:
        query=""
    sql="""SELECT s.id AS document_id,v.id AS version_id,
        coalesce(p.job_id,c.job_id) AS job_id,coalesce(p.proposed_summary,c.summary) AS summary,
        j.model,v.metadata,lc.date_key,r.mode,p.job_id AS reindex_job_id,
        (SELECT json_group_array(path) FROM (SELECT t.path AS path FROM semantic_topic_assignments a
            JOIN semantic_topics t ON (t.collection,t.id)=(a.collection,a.topic_id)
            WHERE (a.collection,a.document_id)=(s.collection,s.id) ORDER BY t.path)) AS approved,
        (SELECT json_group_array(path) FROM (SELECT t.path AS path FROM semantic_pending_assignments a
            JOIN semantic_topics t ON (t.collection,t.id)=(a.collection,a.topic_id)
            WHERE (a.collection,a.document_id)=(s.collection,s.id) ORDER BY t.path)) AS pending
        FROM documents s JOIN versions v ON v.id=s.current_version_id
        JOIN library_catalog lc ON lc.document_id=s.id AND lc.version_id=v.id
        LEFT JOIN semantic_classifications c ON (c.collection,c.document_id,c.version_id)=(s.collection,s.id,v.id)
        LEFT JOIN semantic_review_documents r ON (r.collection,r.document_id)=(s.collection,s.id)
        LEFT JOIN semantic_reindex_results p ON (p.collection,p.document_id)=(s.collection,s.id) AND p.state='pending'
        LEFT JOIN semantic_jobs j ON (j.collection,j.id)=(s.collection,coalesce(p.job_id,c.job_id))
        WHERE s.collection=? AND s.visibility='active' AND (c.document_id IS NOT NULL OR p.document_id IS NOT NULL)
        AND (?=0 OR r.document_id IS NOT NULL) AND (?=0 OR p.document_id IS NOT NULL)
        AND (?='' OR instr(lower(v.metadata),lower(?))>0 OR instr(lower(coalesce(p.proposed_summary,c.summary)),lower(?))>0 OR s.id=?)
        AND (?='' OR EXISTS (SELECT 1 FROM json_each(v.metadata,'$.authors') a WHERE a.value=? COLLATE NOCASE))
        """
    args=(collection,int(pending),int(reindex_only),query,query,query,query,author,author)
    rows=library.db.execute(sql+" ORDER BY v.accepted_at DESC,s.id LIMIT ? OFFSET ?",(*args,limit+1,offset)).fetchall()
    total=len(rows) if not offset and len(rows)<=limit else library.db.execute("SELECT count(*) FROM ("+sql+")",args).fetchone()[0]
    from .source_directory import document_research_priorities
    priorities=document_research_priorities(library.db,collection,tuple(row["document_id"] for row in rows[:limit]))
    items=[]
    for row in rows[:limit]:
        meta=json.loads(row["metadata"])
        item={**{k:row[k] for k in ("document_id","version_id","job_id","summary","date_key","mode","model")},
              "title":meta["title"],"authors":meta["authors"],"source_url":meta.get("source_url"),
              "approved":json.loads(row["approved"]),"pending":json.loads(row["pending"])}
        if row["document_id"] in priorities:
            item["research_priority"]=priorities[row["document_id"]]
        if row["reindex_job_id"]:
            proposal=library.db.execute("""SELECT p.*,j.model FROM semantic_reindex_results p
                JOIN semantic_jobs j ON (j.collection,j.id)=(p.collection,p.job_id)
                WHERE p.collection=? AND p.job_id=? AND p.document_id=? AND p.state='pending'""",
                (collection,row["job_id"],row["document_id"])).fetchone()
            item["reindex"]=_reindex_snapshot(proposal)
        items.append(item)
    return {"revision":revision,"items":items,"total":total,"next_offset":offset+limit if len(rows)>limit else None,
            **review_status(library.db,collection)}


def _begin(library, actor: Actor, collection: str, revision: int, *, scoped: bool=False) -> Taxonomy:
    actor.require(collection,save=True)
    if not actor.can_manage_identity:
        raise CoreError("semantic review requires owner access")
    library.recover()
    library.require_promotion_fence(collection)
    reg=SemanticRegistry(library.db)
    reg._write(actor,collection)
    current,taxonomy=reg.taxonomy(actor,collection,include_provisional=True)
    if type(revision) is not int or revision!=current:
        raise Conflict("taxonomy or review state changed; reload before editing")
    if not scoped and library.db.execute(
            "SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",(collection,)).fetchone():
        raise Conflict("settle the running semantic job before editing; pause automatic indexing if necessary")
    return taxonomy


def _bump(db, collection: str, revision: int, changed_sources: set[str], *, same_taxonomy: bool=False) -> int:
    """Advance the edit fence; keep byte-identical projections current."""
    new=revision+1
    db.execute("""INSERT INTO semantic_taxonomies(collection,revision) VALUES (?,?)
        ON CONFLICT(collection) DO UPDATE SET revision=excluded.revision""",(collection,new))
    db.execute("""UPDATE semantic_note_projections SET taxonomy_revision=?
        WHERE collection=? AND taxonomy_revision=?
        AND document_id NOT IN (SELECT value FROM json_each(?))""",
        (new,collection,revision,json.dumps(sorted(changed_sources))))
    if same_taxonomy:
        # A document-only edit advances the review fence. The taxonomy
        # supplied to the model is identical. Exact source and dossier
        # membership checks still run before any result is accepted.
        db.execute("""UPDATE semantic_jobs SET taxonomy_revision=?
            WHERE collection=? AND taxonomy_revision=? AND state='running' AND kind IN ('classify','dossier')""",
            (new,collection,revision))
    return new


def _check_document_scope(db, collection: str, documents: set[str], *, changes_taxonomy: bool=False) -> None:
    if db.execute("""SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'
        AND (? OR kind='consolidate')""",(collection,changes_taxonomy)).fetchone():
        raise Conflict("this edit changes input to a running taxonomy job")
    require_unclaimed_sources(db,collection,documents)


def configure(library, actor: Actor, collection: str, revision: int, mode: str) -> dict:
    _begin(library,actor,collection,revision)
    if mode not in MODES:
        raise ValueError("unknown semantic review mode")
    if mode!=mode_for(library.db,collection) or not library.db.execute(
            "SELECT 1 FROM semantic_review_settings WHERE collection=?",(collection,)).fetchone():
        with library.db:
            library.db.execute("""INSERT INTO semantic_review_settings VALUES (?,?)
                ON CONFLICT(collection) DO UPDATE SET mode=excluded.mode""",(collection,mode))
            revision=_bump(library.db,collection,revision,set())
    return {"revision":revision,**review_status(library.db,collection)}


def _settle_empty(db,collection: str) -> None:
    db.execute("""DELETE FROM semantic_review_documents WHERE collection=? AND mode='review-new'
        AND NOT EXISTS (SELECT 1 FROM semantic_pending_assignments a
            WHERE (a.collection,a.document_id)=(semantic_review_documents.collection,semantic_review_documents.document_id))""",(collection,))


def _promote(db, collection: str, ids: set[str]) -> set[str]:
    """Approve definitions globally; only review-new assignments follow automatically."""
    if not ids:
        return set()
    encoded=json.dumps(sorted(ids))
    changed={r[0] for r in db.execute("""SELECT DISTINCT a.document_id FROM semantic_pending_assignments a
        JOIN semantic_review_documents r ON (r.collection,r.document_id)=(a.collection,a.document_id)
        WHERE a.collection=? AND r.mode='review-new' AND a.topic_id IN (SELECT value FROM json_each(?))""",
        (collection,encoded))}
    db.execute("""DELETE FROM semantic_provisional_topics WHERE collection=? AND topic_id IN (SELECT value FROM json_each(?))""",
               (collection,encoded))
    db.execute("""INSERT OR IGNORE INTO semantic_topic_assignments
        SELECT a.collection,a.document_id,a.topic_id FROM semantic_pending_assignments a
        JOIN semantic_review_documents r ON (r.collection,r.document_id)=(a.collection,a.document_id)
        WHERE a.collection=? AND r.mode='review-new' AND a.topic_id IN (SELECT value FROM json_each(?))""",
        (collection,encoded))
    db.execute("""DELETE FROM semantic_pending_assignments WHERE collection=?
        AND topic_id IN (SELECT value FROM json_each(?)) AND document_id IN (
            SELECT document_id FROM semantic_review_documents WHERE collection=? AND mode='review-new')""",
        (collection,encoded,collection))
    _settle_empty(db,collection)
    return changed


def _ensure_path(by_path: dict[str,Topic], path: str, added: list[Topic]) -> Topic:
    """Explicit owner-created paths may introduce their missing parents."""
    if not isinstance(path,str) or len(path)>240:
        raise ValueError("invalid topic path")
    # Validate even when the supplied path has an empty or invalid component.
    parts=path.split("/")
    for n in range(1,len(parts)+1):
        key="/".join(parts[:n])
        if key not in by_path:
            label=parts[n-1].replace("-"," ").title()[:160]
            topic=Topic(uuid4().hex,key,label,"Operator-defined topic: "+key)
            by_path[key]=topic
            added.append(topic)
    return by_path[path]


def _ancestors(by_path: dict[str,Topic], path: str) -> set[str]:
    parts=path.split("/")
    return {by_path["/".join(parts[:n])].id for n in range(1,len(parts)+1)}


def _insert(db,collection: str,topic: Topic) -> None:
    db.execute("INSERT INTO semantic_topics VALUES (?,?,?,?,?,?)",
               (collection,topic.id,topic.path,topic.label,topic.description,json.dumps(topic.aliases,ensure_ascii=False)))


def _published(library,actor: Actor,collection: str,revision: int,changed: set[str]) -> dict:
    from .semantic_pipeline import publish_pending
    try:
        publication=publish_pending(library,actor,collection,limit=min(1000,max(128,len(changed))))
    except (CoreError,OSError,ValueError):
        # The human decision has committed; publication can be retried without inference.
        publication={"error_code":"publication_failed"}
    return {"revision":revision,"changed_sources":len(changed),**review_status(library.db,collection),
            "publication":publication}


class SeedTopicsError(ValueError):
    """Safe, line-numbered diagnostic for an invalid bulk import."""


def seed_topics(library,actor: Actor,collection: str,revision: int,paths: list[str]) -> dict:
    """Define an optional owner-curated taxonomy without assigning any sources.

    Normalize pasted lists at the shared core boundary. Validate the entire
    import before changing registry state or generated views.
    """
    taxonomy=_begin(library,actor,collection,revision)
    if not isinstance(paths,list):
        raise SeedTopicsError("Provide one topic path per line.")
    by_path=dict(taxonomy.by_path)
    added=[]
    provisional=provisional_ids(library.db,collection)
    seen=set()
    for line,value in enumerate(paths,1):
        if not isinstance(value,str):
            raise SeedTopicsError(f"Invalid topic on line {line}: expected a path.")
        path=value.strip()
        if not path or path in seen:
            continue
        seen.add(path)
        try:
            _ensure_path(by_path,path,added)
        except ValueError:
            raise SeedTopicsError(f"Invalid topic on line {line}: use lowercase ASCII, hyphens and slashes (at most 240 characters per path).") from None
        if _ancestors(by_path,path)&provisional:
            # Existing proposals are never implicitly approved by a seed
            # import. Explain the affected line instead of a generic conflict.
            raise SeedTopicsError(f"Line {line} matches or descends from a provisional topic. Approve or rename that topic first.")
    if not seen:
        raise SeedTopicsError("Enter at least one nonempty topic path.")
    Taxonomy(tuple(by_path.values()))
    if not added:
        return {"revision":revision,"created":0,"changed_sources":0,**review_status(library.db,collection)}
    from .author_views import invalidate_topic_memberships
    invalidate_topic_memberships(library,collection,None)
    with library.db:
        revision=_bump(library.db,collection,revision,set())
        for topic in added:
            _insert(library.db,collection,topic)
    return {**_published(library,actor,collection,revision,set()),"created":len(added)}


def resolve_topic(library,actor: Actor,collection: str,revision: int,topic_id: str,action: str,
                  *,path: str|None=None,label: str|None=None,description: str|None=None,
                  aliases: list[str]|None=None,target_id: str|None=None) -> dict:
    """Edit a definition globally; approval is an independent explicit action.

    Stable IDs preserve assignments and section membership across renames.
    Approved definitions can be edited, but only provisional leaves may be
    merged/rejected here. Review-all assignments never follow global approval.
    """
    taxonomy=_begin(library,actor,collection,revision)
    db=library.db
    provisional=provisional_ids(db,collection)
    if topic_id not in taxonomy.by_id:
        raise Conflict("topic no longer exists")
    is_provisional=topic_id in provisional
    if action!="edit" and not is_provisional:
        raise Conflict("topic is no longer provisional")
    source=taxonomy.by_id[topic_id]
    descendants=[taxonomy.by_id[tid] for tid in taxonomy.descendants(topic_id) if tid!=topic_id]
    if is_provisional and any(t.id not in provisional for t in descendants):
        raise Conflict("provisional parent has an approved descendant")
    added=[]
    changed=set()
    if action in {"edit","approve"}:
        if target_id is not None:
            raise ValueError("unexpected merge target")
        new_path=source.path if path is None else path
        new_topic=Topic(source.id,new_path,source.label if label is None else label,
                        source.description if description is None else description,
                        source.aliases if aliases is None else tuple(aliases))
        if new_path!=source.path and new_path.startswith(source.path+"/"):
            raise ValueError("cannot move a topic into its own subtree")
        subtree={source.id,*[t.id for t in descendants]}
        by_path={t.path:t for t in taxonomy.by_id.values() if t.id not in subtree}
        if "/" in new_path:
            _ensure_path(by_path,new_path.rsplit("/",1)[0],added)
        replacement=[new_topic,*[Topic(t.id,new_path+t.path[len(source.path):],t.label,t.description,t.aliases)
                                 for t in descendants]]
        for t in replacement:
            if t.path in by_path:
                raise Conflict("topic path already exists; merge instead")
            by_path[t.path]=t
        Taxonomy(tuple(by_path.values()))
        ancestors=_ancestors(by_path,new_path)
        if not is_provisional and ancestors&provisional:
            raise Conflict("approve the destination parent before moving an approved topic")
        if action=="edit" and not added and all(t==taxonomy.by_id[t.id] for t in replacement):
            return {"revision":revision,"changed_sources":0,**review_status(db,collection)}
        moved_ids={t.id for t in replacement if t.path!=taxonomy.by_id[t.id].path}
        # Only notes with changed committed paths need rewriting. Definition
        # changes also invalidate cached topic/dossier views, even with no
        # direct sources. Provisional-only edits never publish proposals.
        if moved_ids:
            changed={r[0] for r in db.execute("""SELECT DISTINCT document_id FROM semantic_topic_assignments
                WHERE collection=? AND topic_id IN (SELECT value FROM json_each(?))""",
                (collection,json.dumps(sorted(moved_ids))))}
        if not is_provisional or action=="approve":
            from .author_views import invalidate_topic_memberships
            invalidate_topic_memberships(library,collection,None)
        with db:
            for t in added:
                _insert(db,collection,t)
                if is_provisional and action=="edit":
                    db.execute("INSERT INTO semantic_provisional_topics VALUES (?,?)",(collection,t.id))
            # Stable IDs retain all document and section assignments during rename.
            if new_path!=source.path:
                db.executemany("UPDATE semantic_topics SET path=? WHERE collection=? AND id=?",
                               (("__review_tmp__/"+t.id,collection,t.id) for t in replacement))
            for t in replacement:
                db.execute("""UPDATE semantic_topics SET path=?,label=?,description=?,aliases=?
                    WHERE collection=? AND id=?""",
                    (t.path,t.label,t.description,json.dumps(t.aliases,ensure_ascii=False),collection,t.id))
            if action=="approve":
                changed.update(_promote(db,collection,ancestors))
            revision=_bump(db,collection,revision,changed)
    elif action in {"merge","reject"}:
        if any(v is not None for v in (path,label,description,aliases)):
            raise ValueError("unexpected definition edit")
        if descendants:
            raise Conflict("resolve child topics first, or rename and approve the branch")
        if action=="merge":
            if target_id not in taxonomy.by_id or target_id==topic_id:
                raise ValueError("invalid replacement topic")
        elif target_id is not None:
            raise ValueError("unexpected merge target")
        with db:
            if action=="merge":
                db.execute("""INSERT OR IGNORE INTO semantic_pending_assignments
                    SELECT collection,document_id,? FROM semantic_pending_assignments
                    WHERE collection=? AND topic_id=?""",(target_id,collection,topic_id))
                db.execute("""INSERT OR IGNORE INTO semantic_section_topics
                    SELECT collection,job_id,? FROM semantic_section_topics
                    WHERE collection=? AND topic_id=?""",(target_id,collection,topic_id))
            db.execute("DELETE FROM semantic_topics WHERE collection=? AND id=?",(collection,topic_id))
            if action=="merge" and target_id not in provisional:
                changed=_promote(db,collection,{target_id})
            _settle_empty(db,collection)
            revision=_bump(db,collection,revision,changed)
    else:
        raise ValueError("unknown topic review action")
    return _published(library,actor,collection,revision,changed)


def save_documents(library,actor: Actor,collection: str,revision: int,edits: list[dict]) -> dict:
    """Commit exact edited tag sets and selected reindex summaries for current versions.

    Selecting a provisional path explicitly approves its definition (and
    ancestors) globally; review-all memberships on other documents stay pending.
    Unselected proposals are dropped only from the edited documents.
    """
    taxonomy=_begin(library,actor,collection,revision,scoped=True)
    db=library.db
    if not isinstance(edits,list) or not 1<=len(edits)<=128:
        raise ValueError("invalid document review batch")
    by_path=dict(taxonomy.by_path)
    added=[]
    selected=[]
    seen=set()
    approve=set()
    removed=set()
    for edit in edits:
        if (not isinstance(edit,dict) or set(edit)-{"action","summary"}!={"document_id","version_id","job_id","tags"}
                or edit.get("action","approve") not in {"approve","discard"}):
            raise ValueError("invalid document review")
        sid=edit["document_id"]
        if sid in seen:
            raise ValueError("duplicate document review")
        seen.add(sid)
        row=db.execute("""SELECT s.current_version_id AS version_id,coalesce(p.job_id,c.job_id) AS job_id,
            p.job_id AS proposal_job,p.proposed_summary
            FROM documents s LEFT JOIN semantic_classifications c
                ON (c.collection,c.document_id,c.version_id)=(s.collection,s.id,s.current_version_id)
            LEFT JOIN semantic_reindex_results p ON (p.collection,p.document_id)=(s.collection,s.id) AND p.state='pending'
            WHERE s.collection=? AND s.id=? AND s.visibility='active'
            AND (c.document_id IS NOT NULL OR p.document_id IS NOT NULL)""",(collection,sid)).fetchone()
        if row is None or (row["version_id"],row["job_id"])!=(edit["version_id"],edit["job_id"]):
            raise Conflict("classified source version or reindex proposal changed; reload review")
        discard=edit.get("action")=="discard"
        if discard:
            if row["proposal_job"] is None or edit["tags"]!=[] or "summary" in edit:
                raise ValueError("only a pending reindex proposal can be discarded without edits")
            selected.append((sid,set(),row,True,None))
            continue
        if "summary" in edit and row["proposal_job"] is None:
            raise ValueError("summary edits require a pending reindex proposal")
        tags=edit["tags"]
        if (not isinstance(tags,list) or any(not isinstance(t,str) for t in tags)
                or len(set(tags))!=len(tags)):
            raise ValueError("invalid or duplicate edited tags")
        ids=set()
        for path in tags:
            ids.add(_ensure_path(by_path,path,added).id)
            approve.update(_ancestors(by_path,path))
        old={r[0] for r in db.execute("SELECT topic_id FROM semantic_topic_assignments WHERE collection=? AND document_id=?",
                                     (collection,sid))}
        if old-ids:
            removed.add(sid)
        summary=None
        if row["proposal_job"] is not None:
            summary=Classification(row["version_id"],tuple(ids),edit.get("summary",row["proposed_summary"])).summary
        library.read_markdown(actor,sid,collection,version_id=row["version_id"])
        selected.append((sid,ids,row,False,summary))
    Taxonomy(tuple(by_path.values()))
    changes_taxonomy=bool(added or (approve & provisional_ids(db,collection)))
    _check_document_scope(db,collection,seen,changes_taxonomy=changes_taxonomy)
    # A removed membership must not remain visible in old generated topic pages.
    if removed:
        from .author_views import invalidate_topic_memberships
        invalidate_topic_memberships(library,collection,removed)
    with db:
        for t in added:
            _insert(db,collection,t)
        changed=_promote(db,collection,approve)
        for sid,ids,row,discard,summary in selected:
            if discard:
                db.execute("DELETE FROM semantic_review_documents WHERE collection=? AND document_id=?",(collection,sid))
                continue
            if row["proposal_job"] is not None:
                # Publish the selected summary and edited membership set.
                # Retain the original comparison unchanged in job history.
                db.execute("""INSERT INTO semantic_classifications VALUES (?,?,?,?,?)
                    ON CONFLICT(collection,document_id) DO UPDATE SET version_id=excluded.version_id,
                    job_id=excluded.job_id,summary=excluded.summary""",
                    (collection,sid,row["version_id"],row["proposal_job"],summary))
                paths=sorted(t.path for t in by_path.values() if t.id in ids)
                updated=db.execute("""UPDATE semantic_reindex_results SET state='approved',approved_tags=?
                    WHERE collection=? AND document_id=? AND job_id=? AND state='pending'""",
                    (json.dumps(paths,ensure_ascii=False),collection,sid,row["proposal_job"])).rowcount
                if updated!=1:
                    raise Conflict("reindex proposal changed during approval")
            db.execute("DELETE FROM semantic_topic_assignments WHERE collection=? AND document_id=?",(collection,sid))
            db.executemany("INSERT INTO semantic_topic_assignments VALUES (?,?,?)",
                           ((collection,sid,tid) for tid in sorted(ids)))
            # A document edit is authoritative for membership, including
            # removing prior section candidates. Do not invent section-level
            # attributions for newly chosen document-level tags.
            db.execute("""DELETE FROM semantic_section_topics WHERE collection=? AND job_id IN (
                SELECT p.job_id FROM semantic_sections p JOIN semantic_classifications c
                    ON (c.collection,c.document_id,c.version_id)=(p.collection,p.document_id,p.version_id)
                WHERE p.collection=? AND p.document_id=?)
                AND topic_id NOT IN (SELECT value FROM json_each(?))""",
                (collection,collection,sid,json.dumps(sorted(ids))))
            db.execute("DELETE FROM semantic_review_documents WHERE collection=? AND document_id=?",(collection,sid))
            changed.add(sid)
        revision=_bump(db,collection,revision,changed,same_taxonomy=not changes_taxonomy)
    return _published(library,actor,collection,revision,changed)



def reset_indexing(library, actor: Actor, collection: str, selection, *,
                   document_ids: tuple[str, ...]=(), all_sources: bool=False,
                   limit: int=128, confirm: str|None=None) -> dict:
    """Explicitly invalidate selected semantic derivatives, never accepted data.

    Historical review rejection is not recorded as a separate durable flag.
    The preview therefore identifies exact current classifications, not
    guessed rejected documents. An owner must confirm that exact snapshot.
    """
    import re
    from .catalog import Catalog, Selection
    from .models import fingerprint
    from .semantic_schedule import status as schedule_status
    from .semantic_notes import publish, restore_current
    from .author_views import invalidate_topic_memberships, refresh_topics_enabled
    if (type(limit) is not int or not 1<=limit<=1000 or len(document_ids)>1000
            or any(not isinstance(s,str) or not re.fullmatch(r"[0-9a-f]{32}",s) for s in document_ids)
            or len(set(document_ids))!=len(document_ids) or selection.topics
            or type(all_sources) is not bool or all_sources!=(not document_ids and selection==Selection())):
        raise ValueError("select source IDs, source filters or explicit --all; limit 1–1000")
    reg=SemanticRegistry(library.db)
    revision,_=reg.taxonomy(actor,collection,include_provisional=True)
    _begin(library,actor,collection,revision,scoped=not all_sources)
    schedule=schedule_status(library.db,actor,collection)
    if all_sources and schedule and schedule["enabled"]:
        raise Conflict("pause recurring indexing before resetting classifications")
    catalog=Catalog(library)
    if catalog.missing_count(actor,collection):
        raise CoreError("reconcile missing catalog projections before resetting indexing")
    conditions,args=catalog._scope(selection,collection)
    if document_ids:
        conditions.append("s.id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(document_ids))
    db=library.db
    rows=db.execute("""SELECT s.id AS document_id, v.id AS version_id, sc.job_id
        FROM documents s JOIN versions v ON v.id=s.current_version_id
        JOIN library_catalog c ON c.document_id=s.id AND c.version_id=v.id
        LEFT JOIN semantic_classifications sc ON (sc.collection,sc.document_id,sc.version_id)=(s.collection,s.id,v.id)
        WHERE (sc.document_id IS NOT NULL OR EXISTS (
            SELECT 1 FROM semantic_reindex_results rp WHERE rp.collection=s.collection AND rp.document_id=s.id AND rp.state='pending')
            OR EXISTS (
            SELECT 1 FROM semantic_sections p JOIN semantic_jobs j ON (j.collection,j.id)=(p.collection,p.job_id)
            WHERE p.collection=s.collection AND p.document_id=s.id AND p.version_id=v.id
              AND p.mode='section' AND j.state='succeeded'))
        AND """+" AND ".join(conditions)+" ORDER BY s.id LIMIT ?",(*args,limit+1)).fetchall()
    more=len(rows)>limit
    items=[]
    for row in rows[:limit]:
        # Partial progress can advance without a taxonomy revision change;
        # bind the precise completed ranges to the confirmation as well.
        jobs=[r[0] for r in db.execute("""SELECT p.job_id FROM semantic_sections p
            JOIN semantic_jobs j ON (j.collection,j.id)=(p.collection,p.job_id)
            WHERE p.collection=? AND p.document_id=? AND p.version_id=? AND j.state='succeeded'
            ORDER BY p.start_char,p.job_id""",(collection,row["document_id"],row["version_id"]))]
        items.append({**dict(row),"section_jobs":jobs})
    plan={"installation_id":library.installation.id,"collection":collection,"revision":revision,
          "items":items,"more":more}
    digest=fingerprint(wire_document_fields(plan))
    if confirm is None:
        return {**plan,"count":len(items),"digest":digest,"applied":False}
    if confirm!=digest:
        raise Conflict("reset plan changed; preview and confirm again")
    if not items:
        return {**plan,"count":0,"digest":digest,"applied":True}
    ids={r["document_id"] for r in items}
    _check_document_scope(db,collection,ids)
    # Verify all visible and accepted representations before any invalidation.
    for row in items:
        library.read_markdown(actor,row["document_id"],collection,version_id=row["version_id"])
        from .semantic_notes import visible_path
        accepted=db.execute("SELECT path FROM artifacts WHERE version_id=? AND role='markdown' AND name='document.md'",
                            (row["version_id"],)).fetchone()
        if accepted is None:
            raise CoreError("missing accepted Markdown")
        visible_path(library,collection,row["document_id"],row["version_id"],accepted["path"])
    invalidate_topic_memberships(library,collection,ids)
    # Restore only classified projections before invalidating semantic rows.
    # Presentation-only projections from partial indexing are already valid.
    rerender=[]
    for row in items:
        projected=db.execute("""SELECT p.job_id,v.kind FROM semantic_note_projections p
            JOIN versions v ON v.id=p.version_id WHERE p.collection=? AND p.document_id=?""",
            (collection,row["document_id"])).fetchone()
        if projected is not None and projected["job_id"] is not None:
            restore_current(library,collection,row["document_id"],row["version_id"])
            if projected["kind"]=="tweet":
                rerender.append(row)
    encoded=json.dumps(sorted(ids))
    with db:
        db.execute("""DELETE FROM semantic_dossier_runs WHERE collection=? AND job_id IN (
            SELECT job_id FROM semantic_job_items WHERE collection=?
            AND document_id IN (SELECT value FROM json_each(?)))""",(collection,collection,encoded))
        db.execute("DELETE FROM semantic_sections WHERE collection=? AND document_id IN (SELECT value FROM json_each(?))",
                   (collection,encoded))
        db.execute("DELETE FROM semantic_review_documents WHERE collection=? AND document_id IN (SELECT value FROM json_each(?))",
                   (collection,encoded))
        db.execute("DELETE FROM semantic_classifications WHERE collection=? AND document_id IN (SELECT value FROM json_each(?))",
                   (collection,encoded))
        revision=_bump(db,collection,revision,ids,same_taxonomy=True)
    # Rebuild verified deterministic presentation without creating a
    # classification or job. Explicit library views can retry failures.
    presentation_failures=[]
    for i,row in enumerate(rerender):
        try:
            publish(library,actor,collection,row["document_id"],row["version_id"])
        except (CoreError,OSError,ValueError):
            presentation_failures.append(row["document_id"])
            if db.execute("SELECT 1 FROM semantic_note_intents WHERE collection=?",(collection,)).fetchone():
                presentation_failures.extend(r["document_id"] for r in rerender[i+1:])
                break
    return {**plan,"revision":revision,"count":len(items),"digest":digest,"applied":True,
            "presentation_failures":presentation_failures,
            "topic_views":refresh_topics_enabled(library,collection)}
