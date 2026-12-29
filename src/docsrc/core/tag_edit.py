"""Explicit, collection-scoped edits of assigned tag subtrees."""
from __future__ import annotations

from dataclasses import replace
import json
import sqlite3

from .author_views import check_inventory, invalidate_topic_memberships, refresh, refresh_topics_enabled
from .commands import wire_document_fields, Actor, Conflict, CoreError
from .catalog import TAG_ORIGINS
from .metadata import normalize_user_tag, normalize_path_tag_component
from .metadata_edit import MetadataEdit, correct_metadata_steps, preview_tag_revision
from .models import fingerprint
from .semantic import Taxonomy
from .semantic_registry import SemanticRegistry
from .semantic_review import _ensure_path, _ancestors, _insert, _bump, _settle_empty, provisional_ids
from .semantic_notes import visible_path, _publish_settled


def _tag(value: str) -> str:
    if not isinstance(value,str) or any(ord(c)<32 or ord(c)==127 for c in value):
        raise ValueError("invalid tag path")
    tag=normalize_user_tag(value)
    if not tag or len(tag.encode())>512:
        raise ValueError("tag path must contain 1–512 UTF-8 bytes")
    return tag


def _inside(path: str, root: str) -> bool:
    return path==root or path.startswith(root+"/")


def _roots(paths: list[str]) -> tuple[str,...]:
    if not isinstance(paths,list) or not 1<=len(paths)<=128:
        raise ValueError("select 1–128 tag branches")
    roots=[]
    for tag in sorted({_tag(p) for p in paths}):
        if not any(_inside(tag,root) for root in roots):
            roots.append(tag)
    return tuple(roots)


def edit_branches(library, actor: Actor, collection: str, paths: list[str], *,
                  destination: str | None=None, confirm: str | None=None, tag_origin: str="all") -> dict:
    from .io_steps import run_inline
    return run_inline(edit_branch_steps(library,actor,collection,paths,destination=destination,
                                        confirm=confirm,tag_origin=tag_origin))


def edit_branch_steps(library, actor, collection, paths, *, destination=None, confirm=None, tag_origin="all"):
    """Preview exact manual/semantic membership changes, then apply once.

    Manual metadata uses ordinary durable Save revisions. A semantic-only edit
    changes no accepted bytes. If a manual revision fails, stop and report
    committed progress; taxonomy changes are not applied to a partial batch.
    """
    actor.require(collection,save=True)
    if not actor.can_manage_identity:
        raise CoreError("tag management requires owner access")
    if tag_origin not in TAG_ORIGINS:
        raise ValueError("invalid tag origin")
    if confirm is not None:
        library.recover()
    db=library.db
    roots=_roots(paths)
    target=_tag(destination) if destination is not None else None
    if target is not None and (len(roots)!=1 or _inside(target,roots[0])):
        raise ValueError("update one branch to a different path outside its own subtree")

    def matches(tag):
        return any(_inside(tag,root) for root in roots)

    def remap(tag):
        return target+tag[len(roots[0]):] if target is not None and matches(tag) else tag

    reg=SemanticRegistry(db)
    revision,taxonomy=reg.taxonomy(actor,collection,include_provisional=True)
    provisional=provisional_ids(db,collection)
    semantic = tag_origin in {"all", "semantic"}
    topics=[t for t in taxonomy.by_id.values() if matches(t.path)] if semantic else []
    ids=sorted(t.id for t in topics)
    encoded=json.dumps(ids)
    all_tags=set(taxonomy.by_path) if semantic else set()
    affected_tags={t.path for t in topics}
    manual=[]
    for row in db.execute("""SELECT s.id AS document_id,v.id AS version_id,v.metadata
        FROM documents s JOIN versions v ON v.id=s.current_version_id
        WHERE s.collection=? AND s.visibility='active' AND ?<>'semantic' ORDER BY s.id""",(collection,tag_origin)):
        metadata=json.loads(row["metadata"])
        tags=metadata["tags"]
        automated=set(metadata.get("automated_tags", ()))
        all_tags.update(tags)
        selected={tag for tag in tags if matches(tag) and
                  (tag_origin=="all" or (tag in automated)==(tag_origin=="automated"))}
        if selected:
            affected_tags.update(selected)
            changes={tag:remap(tag) if tag in selected else tag for tag in tags if target is not None or tag not in selected}
            changed=tuple(dict.fromkeys(changes.values()))
            if any(len(tag.encode())>512 for tag in changed):
                raise ValueError("updated tag exceeds metadata limit")
            manual.append({"document_id":row["document_id"],"version_id":row["version_id"],
                           "before":tags,"tags":list(changed),"automated_tags":[changes[t] for t in changes if t in automated]})
    vocabulary=[r[0] for r in db.execute("SELECT tag FROM path_tag_vocabulary WHERE collection=? ORDER BY tag",(collection,))] if tag_origin in {"all","manual"} else []
    all_tags.update(vocabulary)
    affected=sorted(affected_tags | {tag for tag in vocabulary if matches(tag)})
    if not all(any(_inside(tag,root) for tag in affected) for root in roots):
        raise Conflict("selected tag branch no longer exists; refresh tags")
    if target is not None and any(_inside(tag,target) and not matches(tag) for tag in all_tags):
        raise Conflict("destination branch already exists; choose an unused path (no implicit merge)")
    old_vocab=[tag for tag in vocabulary if matches(tag)]
    new_vocab=[remap(tag) for tag in old_vocab] if target is not None else []
    if new_vocab:
        if any(len(t.encode())>512 for t in new_vocab):
            raise ValueError("updated path vocabulary exceeds tag length limit")
        keys={}
        for tag in sorted((set(vocabulary)-set(old_vocab))|set(new_vocab)):
            key=tuple(normalize_path_tag_component(p) for p in tag.split("/"))
            if not all(key) or (key in keys and keys[key]!=tag):
                raise ValueError("updated path vocabulary is invalid or ambiguous")
            keys[key]=tag
    # Validate the complete replacement tree. Missing ancestors use the same
    # constructor as owner taxonomy edits; IDs are generated only for new nodes.
    added=[]
    moved=[]
    new_provisional=set()
    if target is not None and topics:
        by_path={t.path:t for t in taxonomy.by_id.values() if t.id not in ids}
        for t in topics:
            p=remap(t.path)
            moved.append(replace(t,path=p,label=(p.split("/")[-1].replace("-"," ").title()[:160]
                                                  if t.path==roots[0] and p.split("/")[-1]!=t.path.split("/")[-1] else t.label)))
        if "/" in target:
            _ensure_path(by_path,target.rsplit("/",1)[0],added)
        root_topic=taxonomy.by_path[roots[0]]
        if root_topic.id in provisional:
            new_provisional={t.id for t in added}
        for t in moved:
            if t.path in by_path:
                raise Conflict("destination topic already exists")
            by_path[t.path]=t
        Taxonomy(tuple(by_path.values()))
        if any(t.id not in provisional and _ancestors(by_path,t.path)&(provisional|new_provisional)
               for t in moved):
            raise Conflict("approve the destination parent before moving an approved topic")
    membership=[dict(r) for r in db.execute("""SELECT 'approved' AS plane,a.topic_id,a.document_id,c.version_id,c.job_id
        FROM semantic_topic_assignments a JOIN semantic_classifications c
            ON (c.collection,c.document_id)=(a.collection,a.document_id)
        WHERE a.collection=? AND a.topic_id IN (SELECT value FROM json_each(?))
        UNION ALL SELECT 'pending',a.topic_id,a.document_id,s.current_version_id,coalesce(rp.job_id,c.job_id)
        FROM semantic_pending_assignments a JOIN documents s ON (s.collection,s.id)=(a.collection,a.document_id)
        LEFT JOIN semantic_classifications c ON (c.collection,c.document_id)=(a.collection,a.document_id)
        LEFT JOIN semantic_reindex_results rp ON (rp.collection,rp.document_id)=(a.collection,a.document_id) AND rp.state='pending'
        WHERE a.collection=? AND a.topic_id IN (SELECT value FROM json_each(?))
        UNION ALL SELECT 'section',a.topic_id,p.document_id,p.version_id,p.job_id
        FROM semantic_section_topics a JOIN semantic_sections p ON (p.collection,p.job_id)=(a.collection,a.job_id)
        WHERE a.collection=? AND a.topic_id IN (SELECT value FROM json_each(?))
        ORDER BY plane,topic_id,document_id,job_id""",(collection,encoded,collection,encoded,collection,encoded))]
    semantic_sources={r["document_id"] for r in membership if r["plane"]=="approved"}
    affected_sources={r["document_id"] for r in membership}|{r["document_id"] for r in manual}
    plan={"installation_id":library.installation.id,"collection":collection,"revision":revision,
          "paths":list(roots),"destination":target,"tag_origin":tag_origin,"manual":manual,"topics":ids,"memberships":membership,
          "vocabulary":old_vocab,"affected":affected}
    digest=fingerprint(wire_document_fields(plan))
    edits={item["document_id"]:MetadataEdit(item["document_id"],item["version_id"],
        "tag-tree-"+fingerprint({"plan":digest,"source":item["document_id"]}),tags=tuple(item["tags"]),
        automated_tags=tuple(item["automated_tags"]))
        for item in manual}
    summary={"tag_paths":len(affected),"sources":len(affected_sources),"manual_sources":len(manual),
             "semantic_topics":len(ids),"semantic_assignments":sum(r["plane"]=="approved" for r in membership),
             "pending_assignments":sum(r["plane"]=="pending" for r in membership),
             "section_assignments":sum(r["plane"]=="section" for r in membership),"vocabulary":len(old_vocab)}
    blockers=[]
    try:
        library.require_promotion_fence(collection)
        reg._write(actor,collection)
        if ids and db.execute("SELECT 1 FROM semantic_jobs WHERE collection=? AND state='running'",(collection,)).fetchone():
            raise Conflict("settle the running semantic job before editing tags")
        check_inventory(library,collection)
    except (CoreError,OSError,ValueError) as exc:
        blockers.append(str(exc)[:1024])
    # Verify affected accepted notes and visible projections, not the entire
    # corpus. Manual Save subsequently verifies its complete artifact closure.
    for sid in sorted(affected_sources):
        row=db.execute("""SELECT s.current_version_id AS version_id,a.path FROM documents s JOIN artifacts a
            ON a.version_id=s.current_version_id AND a.role='markdown'
            WHERE s.collection=? AND s.id=? AND s.visibility='active'""",(collection,sid)).fetchone()
        if row is None:
            blockers.append("affected source is no longer active: "+sid)
        else:
            try:
                library.read_markdown(actor,sid,collection,version_id=row["version_id"])
                visible_path(library,collection,sid,row["version_id"],row["path"])
                if sid in edits:
                    preview_tag_revision(library,actor,edits[sid],collection)
            except (CoreError,OSError,ValueError) as exc:
                blockers.append(sid+": "+str(exc)[:1024])
        if len(blockers)>=50:
            break
    preview={"digest":digest,"paths":list(roots),"destination":target,"tag_origin":tag_origin,"summary":summary,
             "affected_paths":affected[:100],"blockers":blockers,"can_apply":not blockers}
    if confirm is None:
        return preview
    if confirm!=digest:
        raise Conflict("tag edit plan changed; preview the current branches again")
    if blockers:
        raise Conflict("tag edit is blocked; resolve the preview findings first")

    completed=[]
    error=None
    taxonomy_applied=False
    try:
        # Each ordinary Save intent invalidates its affected source views.
        # Do not delete unrelated generated pages just to rebuild them later.
        # Defer only regeneration until the batch is complete.
        for item in manual:
            receipt=yield from correct_metadata_steps(library,actor,edits[item["document_id"]],collection,defer_views=True)
            from .file_work import release
            release()
            current=db.execute("SELECT current_version_id FROM documents WHERE id=?",(item["document_id"],)).fetchone()
            if current is None or current[0]!=receipt.version_id or receipt.document_id!=item["document_id"]:
                raise Conflict("tag correction did not publish the expected current source")
            completed.append(item["document_id"])
        if reg.taxonomy(actor,collection,include_provisional=True)[0] != revision:
            raise Conflict("taxonomy changed during metadata publication")
        if ids:
            invalidate_topic_memberships(library,collection,None)
        with db:
            if ids:
                if target is None:
                    db.execute("DELETE FROM semantic_topics WHERE collection=? AND id IN (SELECT value FROM json_each(?))",
                               (collection,encoded))
                    _settle_empty(db,collection)
                else:
                    for t in added:
                        _insert(db,collection,t)
                    db.executemany("INSERT INTO semantic_provisional_topics VALUES (?,?)",
                                   ((collection,tid) for tid in sorted(new_provisional)))
                    db.executemany("UPDATE semantic_topics SET path=? WHERE collection=? AND id=?",
                                   (("__tag_edit__/"+t.id,collection,t.id) for t in moved))
                    db.executemany("UPDATE semantic_topics SET path=?,label=? WHERE collection=? AND id=?",
                                   ((t.path,t.label,collection,t.id) for t in moved))
                _bump(db,collection,revision,semantic_sources)
            db.executemany("DELETE FROM path_tag_vocabulary WHERE collection=? AND tag=?",
                           ((collection,tag) for tag in old_vocab))
            db.executemany("INSERT INTO path_tag_vocabulary VALUES (?,?)",((collection,tag) for tag in new_vocab))
        taxonomy_applied=True
    except (CoreError,OSError,ValueError,sqlite3.Error) as exc:
        error=str(exc)[:2048]
        # A post-commit cleanup error can occur after a durable Save.
        for item in manual:
            if item["document_id"] in completed:
                continue
            row=db.execute("""SELECT v.id,v.metadata FROM documents s JOIN versions v ON v.id=s.current_version_id
                WHERE s.collection=? AND s.id=?""",(collection,item["document_id"])).fetchone()
            if row and row["id"]!=item["version_id"] and json.loads(row["metadata"])["tags"]==item["tags"]:
                completed.append(item["document_id"])
    # Never continue mutations after an uncertain Save. Existing recovery
    # settles its intent; a fresh preview covers only remaining tags.
    if error is not None:
        return {**preview,"status":"partial","manual_completed":len(completed),
                "taxonomy_applied":False,"error":error}

    published=0
    failures=[]
    pending=0
    targets=sorted(semantic_sources|set(completed))
    for n,sid in enumerate(targets):
        row=db.execute("""SELECT v.id AS version_id,v.kind,c.document_id AS classified
            FROM documents s JOIN versions v ON v.id=s.current_version_id
            LEFT JOIN semantic_classifications c ON (c.collection,c.document_id,c.version_id)=(s.collection,s.id,v.id)
            WHERE s.collection=? AND s.id=? AND s.visibility='active'""",(collection,sid)).fetchone()
        if not row or (row["classified"] is None and row["kind"]!="tweet"):
            continue
        try:
            _publish_settled(library,actor,collection,sid,row["version_id"])
            published+=1
        except (CoreError,OSError,ValueError):
            failures.append(sid)
            if db.execute("SELECT 1 FROM semantic_note_intents WHERE collection=?",(collection,)).fetchone():
                pending=len(targets)-n-1
                break
    try:
        views=({"error_code":"publication_recovery_required"} if db.execute(
            "SELECT 1 FROM semantic_note_intents WHERE collection=?",(collection,)).fetchone()
            else refresh(library,collection) if manual else refresh_topics_enabled(library,collection))
    except (CoreError,OSError,ValueError):
        views={"error_code":"view_refresh_failed"}
    return {**preview,"status":"completed","manual_completed":len(completed),
            "taxonomy_applied":taxonomy_applied,"publication":{"published":published,"failures":failures,
            "pending":pending,"views":views}}
