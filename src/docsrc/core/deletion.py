"""Source-independent withdrawal, confirmed deletion plans and durable removal.

Caller owns the installation writer authority. The confirmation digest binds
all registered versions, ownership references, observations and linked private
candidates. Files are moved to an operation-owned quarantine before unlink.
"""
from __future__ import annotations

from . import file_work
from .io_steps import run_inline

from datetime import datetime, timezone
import json
from pathlib import PurePosixPath
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING
from uuid import uuid4

from docsrc.acquisition.identity_hint import reference_identity
from .catalog import clear_projection
from .collections import storage_key
from .commands import read_document_fields, wire_document_fields, Actor, Conflict, CoreError, IntegrityError
from .deletion_io import directory, exists, inspect_file, path_parts, quarantine, remove_empty, verify_at
from .models import DocumentIdentity, fingerprint
from .retention import identity_digest

if TYPE_CHECKING:
    from .library import Library

MAX_FILES=10000
MAX_BATCH_SOURCES=100
MAX_BATCH_PLAN_BYTES=16*1024*1024


def _json(value: object) -> str:
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _authorize(actor: Actor, collection: str) -> None:
    actor.require(collection,save=True)
    if not actor.can_delete:
        raise CoreError("source retention management is not authorized")


def _document(library: Library, collection: str, document_id: str):
    row=library.db.execute("SELECT * FROM documents WHERE id=? AND collection=?",(document_id,collection)).fetchone()
    if row is None:
        raise CoreError("unknown source")
    return row


def _blockers(library: Library, collection: str, *, deleting: bool = False) -> list[str]:
    db=library.db
    checks=[
        ("SELECT 1 FROM requests WHERE collection=? AND operation_id IS NOT NULL", "unfinished save or save cleanup"),
        ("SELECT 1 FROM semantic_note_intents WHERE collection=?", "unfinished semantic note publication"),
        ("SELECT 1 FROM acquisition_groups WHERE collection=? AND completed_at IS NULL", "unfinished acquisition group"),
        ("SELECT 1 FROM stage_payloads WHERE collection=? AND status<>'owned'", "unfinished private payload cleanup"),
        ("SELECT 1 FROM delivery_ext_transients WHERE collection=? AND state IN ('writing','cleanup')", "unfinished transient payload cleanup"),
        ("SELECT 1 FROM stage_candidates WHERE collection=? AND state IN ('promoting','promoted_cleanup','discarding')", "unfinished review write or cleanup"),
        ("SELECT 1 FROM deletion_operations WHERE collection=? AND status='pending'", "unfinished source deletion"),
    ]
    if not deleting:
        checks.append(("SELECT 1 FROM delivery_ext_reviews WHERE collection=? AND completed_at IS NULL",
                       "unfinished independent review"))
    return [message for sql,message in checks if db.execute(sql,(collection,)).fetchone()]


def _manifest_digest(library: Library, version: str) -> str:
    return fingerprint([dict(a) for a in library._artifacts(version)])


def _event(library: Library, collection: str, document_id: str, version: str, kind: str, *, retract_delivery: bool=True) -> None:
    library.db.execute("INSERT OR IGNORE INTO lifecycle_events VALUES (?,?,?,?,?,?,?)",
                       (uuid4().hex,collection,document_id,version,kind,_manifest_digest(library,version),_now()))
    if retract_delivery:
        from .delivery import register_revocation
        register_revocation(library,collection,document_id,version,kind)


def withdraw(library: Library, actor: Actor, document_id: str, expected_version: str,
             collection: str="reference", *, delivery_policy: str="retract") -> dict:
    _authorize(actor,collection)
    from .collections import require_collection_writable
    require_collection_writable(library.db,collection)
    source=_document(library,collection,document_id)
    if source["current_version_id"]!=expected_version:
        raise Conflict("current version changed; inspect before withdrawing")
    if delivery_policy not in ("retract","preserve","cancel_pending"):raise ValueError("invalid withdrawal delivery policy")
    retract_delivery=delivery_policy=="retract"
    already_withdrawn=source["visibility"]=="withdrawn"
    if already_withdrawn and delivery_policy=="preserve":
        return {"document_id":document_id,"status":"withdrawn","version_id":expected_version}
    if source["visibility"] not in ("active","withdrawn") or _blockers(library,collection):
        raise Conflict("settle unfinished operations before withdrawal")
    from .author_views import invalidate, refresh_enabled
    from .semantic_notes import restore_current
    if not already_withdrawn:
        restore_current(library,collection,document_id,expected_version)
        invalidate(library,collection,document_id=document_id)
    with library.db:
        # Historical receipts and exact bytes remain, but normal reads are fenced.
        for row in library.db.execute("SELECT id FROM versions WHERE document_id=?",(document_id,)).fetchall():
            _event(library,collection,document_id,row["id"],"withdraw",retract_delivery=retract_delivery)
            if delivery_policy=="cancel_pending":
                from .delivery import cancel_pending_offers
                cancel_pending_offers(library.db,collection,row["id"])
        if retract_delivery:
            from .delivery import register_revocation
            for row in library.db.execute("SELECT version_id FROM delivery_ext_transients WHERE collection=? AND document_id=?",
                                          (collection,document_id)).fetchall():
                register_revocation(library,collection,document_id,row["version_id"],"withdraw")
        library.db.execute("UPDATE documents SET visibility='withdrawn' WHERE id=?",(document_id,))
        clear_projection(library.db,document_id)
    refresh_enabled(library,collection)
    return {"document_id":document_id,"status":"withdrawn","version_id":expected_version}


def withdrawn(library: Library, actor: Actor, collection: str="reference") -> list[dict]:
    _authorize(actor,collection)
    return [dict(row) for row in library.db.execute("""SELECT id AS document_id,current_version_id AS version_id
        FROM documents WHERE collection=? AND visibility='withdrawn' ORDER BY id LIMIT 1000""",(collection,))]


def _request_rows(library: Library, document_id: str) -> list[dict]:
    return [dict(row) for row in library.db.execute("""SELECT r.actor,r.collection,r.id,r.version_id,r.binding,
          a.parent_id,a.cache_key,a.relative_path
          FROM requests r JOIN versions v ON v.id=r.version_id
          LEFT JOIN acquisition_requests a ON (a.actor,a.collection,a.id)=(r.actor,r.collection,r.id)
          WHERE v.document_id=? ORDER BY r.actor,r.id""",(document_id,))]


def _identity_set(library: Library, source) -> set[DocumentIdentity]:
    db=library.db
    values={DocumentIdentity(source["namespace"],source["external_id"])}
    for row in db.execute("SELECT namespace,external_id FROM document_aliases WHERE document_id=?",(source["id"],)):
        values.add(DocumentIdentity(row[0],row[1]))
    for row in db.execute("""SELECT o.observed_namespace,o.observed_external_id FROM observations o
        JOIN versions v ON v.id=o.version_id WHERE v.document_id=?""",(source["id"],)):
        values.add(DocumentIdentity(row[0],row[1]))
    # A previously ingested Substack preview may have a non-URL RSS GUID.
    # Fence its independently verified canonical archive key before purging
    # the only evidence linking it to that URL.
    from docsrc.connectors.substack_archive import verified_deleted_post_urls
    values.update(verified_deleted_post_urls(library,source,values))
    return values


def _stage_entries(plan: dict) -> dict[str,int]:
    blobs: dict[str,int]={}
    if plan["kind"]=="packets":
        entries=[entry for p in plan["packets"] for entry in [p["markdown"],*p["assets"],*p["observation_assets"]]]
    elif plan["kind"]=="request":
        r=plan["request"]
        entries=[*r["evidence"],*r["observation_assets"]]+([r["file"]] if r["file"] else [])
    elif plan["kind"]=="preview_image":
        entries=[plan["image"]]
    else:
        raise IntegrityError("unknown staged payload format")
    for e in entries:
        digest,size=e["sha256"],e["size"]
        if not re.fullmatch(r"[0-9a-f]{64}",digest) or (digest in blobs and blobs[digest]!=size):
            raise IntegrityError("invalid private payload digest")
        blobs[digest]=size
    return blobs


def _linked_staging(library: Library, collection: str, document_id: str, identities: set[DocumentIdentity],
                    files: list[dict], blockers: list[str]) -> tuple[list[dict],list[str]]:
    db=library.db
    candidates=[]
    directories=[]
    originals={r[0] for r in db.execute("""SELECT DISTINCT a.sha256 FROM artifacts a
        JOIN versions v ON v.id=a.version_id WHERE v.document_id=? AND a.role='original'""",(document_id,))}
    for row in db.execute("""SELECT * FROM stage_candidates WHERE collection=? AND state IN ('inbox','filtered')
                            ORDER BY id""",(collection,)).fetchall():
        payloads=db.execute("SELECT * FROM stage_payloads WHERE candidate_id=? ORDER BY id",(row["id"],)).fetchall()
        linked=False
        mixed=False
        try:
            baseline=json.loads(row["baseline"]) if row["baseline"] is not None else []
            for payload in payloads:
                plan=json.loads(payload["plan"])
                if plan["kind"]=="packets":
                    matches=[]
                    for i,p in enumerate(plan["packets"]):
                        matches.append(DocumentIdentity(**p["identity"]) in identities or
                                       (i<len(baseline) and baseline[i] is not None and baseline[i][0]==document_id))
                    if any(matches):
                        linked=True
                        mixed |= not all(matches)
                elif plan["kind"]=="request":
                    request=plan["request"]
                    file=request["file"]
                    hint=reference_identity(request["locator"],request["profile"],
                                            file["name"] if file else None,file["sha256"] if file else None)
                    linked |= hint in identities
                    if (hint is None and file is not None and file["sha256"] in originals
                            and row["prepared_payload"] is None):
                        blockers.append("unacquired candidate "+row["id"]+" shares exact source evidence; review or discard explicitly")
            if not linked:
                continue
            if mixed:
                blockers.append("mixed staged candidate "+row["id"]+" contains unrelated outputs; review/discard explicitly")
                continue
            candidates.append({"id":row["id"],"revision":row["revision"],"state":row["state"],
                               "payloads":[[p["id"],fingerprint(json.loads(p["plan"]))] for p in payloads],
                               "submissions":[list(r) for r in db.execute("SELECT actor,id,binding FROM stage_requests WHERE candidate_id=? ORDER BY actor,id",(row["id"],))]})
            for payload in payloads:
                relative="staging/"+payload["id"]
                manifest=_stage_entries(json.loads(payload["plan"]))
                with directory(library.installation.state,path_parts(relative)) as fd:
                    if set(os.listdir(fd))!=set(manifest):
                        raise IntegrityError("staging payload has missing or untracked files")
                directories.append(relative)
                for digest,size in sorted(manifest.items()):
                    files.append({"root":"state","path":relative+"/"+digest,"sha256":digest,"size":size,
                                  "owners":[["candidate",row["id"],payload["id"]]],"action":"delete"})
        except (CoreError,ValueError,KeyError,OSError) as exc:
            blockers.append("cannot verify staged candidate "+row["id"]+": "+str(exc))
    return candidates,directories


def _linked_connector_inputs(library: Library, collection: str, identities: set[DocumentIdentity],
                             requests: set[tuple[str,str]], files: list[dict]) -> list[dict]:
    """Find exact matching entries and their file owners inside each ready page."""
    matches=[]
    for row in library.db.execute("""SELECT b.*,i.generation FROM connector_batches b
            JOIN connector_instances i ON i.id=b.instance_id
            WHERE i.collection=? AND b.state='ready' ORDER BY b.instance_id,b.work_id""",(collection,)):
        entries=json.loads(row["plan"])["items"]
        principal="connector-"+row["generation"]
        linked=[]
        for entry in entries:
            if entry["kind"]=="suppressed":
                continue
            observed=DocumentIdentity(**entry["identity"])
            if entry["kind"]=="packet":
                hint=DocumentIdentity(**entry["packet"]["identity"])
            else:
                request=entry["request"]
                hint=reference_identity(request["locator"],request["profile"],None,None)
            if (observed in identities or hint in identities or
                    (principal,entry["request_id"]) in requests):
                linked.append(entry)
        if not linked:
            continue
        if not re.fullmatch(r"connector-[0-9a-f]{32}",row["work_id"]):
            raise IntegrityError("invalid connector work identity")
        owners={}
        for entry in entries:
            if entry["kind"]=="suppressed":
                continue
            payload=({"kind":"packets","packets":[entry["packet"]]} if entry["kind"]=="packet"
                     else {"kind":"request","request":entry["request"]})
            for digest,size in _stage_entries(payload).items():
                prior,keys=owners.setdefault(digest,(size,[]))
                if prior!=size:
                    raise IntegrityError("inconsistent connector payload size")
                keys.append(entry["item_key"])
        relative="work/"+row["work_id"]
        with directory(library.installation.state,path_parts(relative)) as fd:
            if set(os.listdir(fd))!=set(owners):
                raise IntegrityError("connector payload has missing or untracked files")
        keys={entry["item_key"] for entry in linked}
        for digest,(size,refs) in sorted(owners.items()):
            if keys.intersection(refs):
                files.append({"root":"state","path":relative+"/"+digest,"sha256":digest,"size":size,
                              "owners":[["connector",row["work_id"],key] for key in refs],
                              "action":"delete" if keys.issuperset(refs) else "preserve"})
        matches.append({"instance_id":row["instance_id"],"work_id":row["work_id"],"actor":principal,
                        "entries":[[e["item_key"],e["request_id"],fingerprint(e)] for e in linked]})
    return matches


def plan_delete(library: Library, actor: Actor, document_id: str, collection: str="reference", *, _inventory=None) -> dict:
    """Read only: no recovery, cleanup, new directories, reservations or fences."""
    _authorize(actor,collection)
    db=library.db
    source=_document(library,collection,document_id)
    blockers=_blockers(library,collection,deleting=True)
    if source["visibility"]=="deleting":
        blockers.append("source already has a deletion intent")
    versions=[{"id":r["id"],"fingerprint":r["fingerprint"]} for r in db.execute(
        "SELECT id,fingerprint FROM versions WHERE document_id=? ORDER BY id",(document_id,))]
    requests=_request_rows(library,document_id)
    identities=_identity_set(library,source)
    # Every physical path is checked against the complete authoritative owner
    # inventory, including observation-only artifacts and historical versions.
    owners=db.execute("""SELECT 'version' AS plane,s.id AS document_id,s.collection,v.id AS owner,
        '' AS actor,a.role,a.name,a.path,a.sha256,a.size
        FROM artifacts a JOIN versions v ON v.id=a.version_id JOIN documents s ON s.id=v.document_id
        WHERE a.path IN (SELECT a2.path FROM artifacts a2 JOIN versions v2 ON v2.id=a2.version_id WHERE v2.document_id=?
                         UNION SELECT oa.path FROM observation_artifacts oa JOIN observations o
                         ON (oa.actor,oa.collection,oa.request_id)=(o.actor,o.collection,o.request_id)
                         JOIN versions v3 ON v3.id=o.version_id WHERE v3.document_id=?)
        UNION ALL SELECT 'observation',s.id,s.collection,o.request_id,o.actor,a.role,a.name,a.path,a.sha256,a.size
        FROM observation_artifacts a JOIN observations o
        ON (a.actor,a.collection,a.request_id)=(o.actor,o.collection,o.request_id)
        JOIN versions v ON v.id=o.version_id JOIN documents s ON s.id=v.document_id
        WHERE a.path IN (SELECT a2.path FROM artifacts a2 JOIN versions v2 ON v2.id=a2.version_id WHERE v2.document_id=?
                         UNION SELECT oa.path FROM observation_artifacts oa JOIN observations o2
                         ON (oa.actor,oa.collection,oa.request_id)=(o2.actor,o2.collection,o2.request_id)
                         JOIN versions v3 ON v3.id=o2.version_id WHERE v3.document_id=?)
        ORDER BY path,plane,document_id,owner,actor,role,name""",(document_id,)*4).fetchall()
    paths={}
    for row in owners:
        paths.setdefault(row["path"],[]).append(dict(row))
    files=[]
    from .library import legacy_owned_path
    from .storage_layout import native_note_path, native_asset_path
    key = storage_key(db, collection)
    adopted=bool(db.execute("""SELECT 1 FROM artifacts a JOIN versions v ON v.id=a.version_id
                              WHERE v.document_id=? AND a.role='legacy_representation'""",(document_id,)).fetchone())
    for path,refs in sorted(paths.items()):
        first=refs[0]
        exclusive=all(r["document_id"]==document_id for r in refs)
        entry={"root":"library","path":path,"sha256":first["sha256"],"size":first["size"],
               "owners":refs,"action":"delete" if exclusive else "preserve"}
        files.append(entry)
        if any((r["sha256"],r["size"],r["collection"])!=(first["sha256"],first["size"],collection) for r in refs):
            blockers.append("conflicting ownership: "+path)
        if any(r["role"]=="markdown" for r in refs):
            if not exclusive or len(refs)!=1:
                blockers.append("canonical Markdown has conflicting owners: "+path)
            parts=path_parts(path)
            native=(len(parts)==4 and parts[0]==key and parts[2]==document_id
                    and parts[3] in {"document.md",".version-"+first["owner"]+".md"})
            legacy=(adopted and legacy_owned_path(key,path)
                    and parts[-1].lower().endswith(".md")
                    and (not parts[-1].startswith(".") or parts[-1]==".version-"+first["owner"]+".md"))
            if not (native or legacy or native_note_path(key,path,first["owner"])):
                blockers.append("unexpected canonical Markdown path: "+path)
        else:
            parts=path_parts(path)
            native=(len(parts)==4 and parts[:3]==(".docsrc","assets",key) and re.fullmatch(
                    re.escape(first["sha256"])+r"(?:\.[a-z0-9]+)?",parts[3]))
            legacy = (adopted or key == "reference") and legacy_owned_path(key,path)
            if not native and not native_asset_path(key,path,first["sha256"]) and not legacy:
                blockers.append("unexpected registered artifact path: "+path)
    # The visible enrichment is owned separately; include it in the same
    # exact confirmation and durable quarantine/purge, not an untracked file.
    projection=db.execute("SELECT * FROM semantic_note_projections WHERE collection=? AND document_id=?",
                          (collection,document_id)).fetchone()
    if projection:
        path=projection["path"]
        accepted=db.execute("""SELECT path FROM artifacts WHERE version_id=?
            AND role='markdown' AND name='document.md'""",(projection["version_id"],)).fetchone()
        p=PurePosixPath(path)
        if (not p.parts or p.parts[0]!=key or p.name.startswith(".") or p.suffix.lower()!=".md"
                or accepted is None or accepted["path"]!=p.with_name(".version-"+projection["version_id"]+".md").as_posix()
                or projection["version_id"]!=source["current_version_id"]):
            blockers.append("unexpected semantic projection path: "+path)
        if (path in paths or db.execute("SELECT 1 FROM artifacts WHERE path=? UNION ALL SELECT 1 FROM observation_artifacts WHERE path=?",
                                       (path,path)).fetchone()):
            blockers.append("semantic projection has conflicting ownership: "+path)
        owner={"plane":"semantic","document_id":document_id,"collection":collection,
               "owner":projection["version_id"],"actor":"","role":"semantic_markdown","name":"document.md",
               "path":path,"sha256":projection["sha256"],"size":projection["size"]}
        files.append({"root":"library","path":path,"sha256":projection["sha256"],"size":projection["size"],
                      "owners":[owner],"action":"delete"})
    groups=[]
    group_keys=sorted({(r["actor"],r["parent_id"]) for r in requests if r["parent_id"]})
    for actor_id,parent in group_keys:
        group=db.execute("SELECT * FROM acquisition_groups WHERE actor=? AND collection=? AND id=?",
                         (actor_id,collection,parent)).fetchone()
        if group is None or group["completed_at"] is None:
            blockers.append("unfinished or missing parent acquisition group")
            continue
        if group["work_id"] and os.path.lexists(library.installation.work/group["work_id"]):
            blockers.append("completed acquisition still has private work bytes; replay it before deletion")
        parent_row=db.execute("SELECT cache_key FROM acquisition_requests WHERE actor=? AND collection=? AND id=?",
                              (actor_id,collection,parent)).fetchone()
        siblings=[dict(r) for r in db.execute("""SELECT a.id,r.version_id,v.document_id FROM acquisition_requests a
            LEFT JOIN requests r ON (a.actor,a.collection,a.id)=(r.actor,r.collection,r.id)
            LEFT JOIN versions v ON v.id=r.version_id WHERE a.actor=? AND a.collection=? AND a.parent_id=?
            ORDER BY a.ordinal""",(actor_id,collection,parent))]
        groups.append({"actor":actor_id,"id":parent,"cache_key":parent_row["cache_key"],
                       "plan_digest":fingerprint(json.loads(group["plan"])),"children":siblings})
    candidates,dirs=_linked_staging(library,collection,document_id,identities,files,blockers)
    # The delete fence owns reviews of the exact staged candidates and
    # promotion groups it is about to revoke. Other approvals can resume.
    pending_reviews=[dict(row) for row in db.execute("""SELECT r.actor,r.request_id,r.candidate_id,r.binding
        FROM delivery_ext_reviews r JOIN stage_candidates c ON (c.collection,c.id)=(r.collection,r.candidate_id)
        WHERE r.collection=? AND r.completed_at IS NULL AND (
            c.id IN (SELECT value FROM json_each(?)) OR
            (c.promotion_actor,c.promotion_id) IN (SELECT value->>0,value->>1 FROM json_each(?)))
        ORDER BY r.actor,r.request_id""",(collection,json.dumps([c["id"] for c in candidates]),
                                        json.dumps([[g["actor"],g["id"]] for g in groups])))]
    linked_requests={(r["actor"],r["id"]) for r in requests}
    linked_requests.update((actor_id,request_id) for candidate in candidates
                           for actor_id,request_id,_ in candidate["submissions"])
    try:
        connector_inputs=_linked_connector_inputs(library,collection,identities,linked_requests,files)
    except (CoreError,ValueError,KeyError,OSError) as exc:
        connector_inputs=[]
        blockers.append("cannot verify pending connector inputs: "+str(exc))
    # Transient custody is an independently verified state directory, not
    # a vault representation. Include its exact ownership in the plan.
    transients=[]
    for record in db.execute("SELECT * FROM delivery_ext_transients WHERE collection=? AND document_id=? ORDER BY version_id",
                             (collection,document_id)).fetchall():
        transients.append({"version_id":record["version_id"],"state":record["state"]})
        if record["state"]!="owned":
            continue
        relative="transient/"+record["version_id"]
        blobs=_stage_entries(json.loads(record["plan"]))
        try:
            with directory(library.installation.state,path_parts(relative)) as fd:
                if set(os.listdir(fd))!=set(blobs):
                    raise IntegrityError("transient custody inventory changed")
        except (CoreError,OSError) as exc:
            blockers.append("cannot verify transient custody: "+str(exc))
        dirs.append(relative)
        for hash,size in sorted(blobs.items()):
            files.append({"root":"state","path":relative+"/"+hash,"sha256":hash,"size":size,
                          "owners":[["transient",record["version_id"]]],"action":"delete"})
    if _inventory is not None:
        _inventory.extend(entry for entry in files[:MAX_FILES] if entry["size"] >= file_work.BULK)
        return {}
    # All files are verified, even shared paths that will be preserved.
    if len(files)>MAX_FILES:
        blockers.append("deletion exceeds file count limit")
    for entry in files[:MAX_FILES]:
        root=library.installation.library if entry["root"]=="library" else library.installation.state
        try:
            inspect_file(root,entry,exclusive=entry["action"]=="delete")
        except (CoreError,OSError) as exc:
            blockers.append("cannot verify "+entry["root"]+":"+entry["path"]+": "+str(exc))
    # A source without a registered note for every accepted version is not
    # a valid deletion target, even if it currently has no files on disk.
    notes={r["owner"] for r in owners if r["document_id"]==document_id and r["plane"]=="version" and r["role"]=="markdown"}
    if not versions or notes!={v["id"] for v in versions}:
        blockers.append("incomplete canonical version manifest")
    from .delivery import deletion_inventory
    from .author_views import check_inventory
    try:
        generated_views=check_inventory(library,collection)
    except (CoreError,OSError,ValueError) as exc:
        generated_views=[]
        blockers.append("author-view invalidation blocked: "+str(exc))
    digests=sorted(identity_digest(i) for i in identities)
    rejected_examples=[dict(r) for r in db.execute("""SELECT candidate_id,identity_digest
        FROM stage_rejected_examples WHERE collection=? AND identity_digest IN
        (SELECT value FROM json_each(?)) ORDER BY candidate_id""",(collection,json.dumps(digests)))]
    plan={"installation_id":library.installation.id,"collection":collection,"document_id":document_id,
          "consumer_deliveries":deletion_inventory(db,collection,document_id),
          "visibility":source["visibility"],"current_version_id":source["current_version_id"],
          "versions":versions,"requests":requests,"groups":groups,"candidates":candidates,
          "connector_inputs":connector_inputs,
          "staging_directories":dirs,"transients":transients,"identity_digests":digests,"rejected_examples":rejected_examples,
          "files":files,"generated_views_to_invalidate":generated_views,"blockers":sorted(set(blockers))}
    if pending_reviews:
        plan["pending_independent_reviews"]=pending_reviews
    return {**plan,"digest":fingerprint(wire_document_fields(plan)),"can_delete":not blockers}


def _summary(plan: dict) -> dict:
    return {"document_id":plan["document_id"],"versions":len(plan["versions"]),
            "deleted_files":sum(e["action"]=="delete" for e in plan["files"]),
            "preserved_shared_files":sum(e["action"]=="preserve" for e in plan["files"]),
            "discarded_candidates":len(plan["candidates"]),"revoked_groups":len(plan["groups"]),
            "affected_consumer_deliveries":len(plan["consumer_deliveries"])}


def delete(library: Library, actor: Actor, document_id: str, digest: str, collection: str="reference") -> dict:
    return run_inline(delete_steps(library,actor,document_id,digest,collection))


def _verify_files(installation, entries):
    proofs = {}
    for entry in entries:
        root = installation.library if entry["root"]=="library" else installation.state
        stamp = inspect_file(root, entry, exclusive=entry["action"]=="delete")
        proofs[stamp[0],stamp[1],entry["sha256"]] = stamp
    return proofs


def prepare_delete(library, actor, sources, collection):
    batch = file_work.current.get()
    if batch is None:
        return
    _authorize(actor,collection)
    entries = []
    for source in sources:
        if not library.db.execute("SELECT 1 FROM deletion_operations WHERE collection=? AND document_id=?",
                                  (collection,source)).fetchone():
            plan_delete(library,actor,source,collection,_inventory=entries)
    if entries:
        installation = library.installation
        batch.deletion_proofs.update((yield file_work.FileIO(lambda: _verify_files(installation, entries))))


def delete_steps(library,actor,document_id,digest,collection="reference",*,prepared=False):
    if not prepared:
        yield from prepare_delete(library, actor, [document_id], collection)
    _authorize(actor,collection)
    from .collections import require_collection_writable
    require_collection_writable(library.db,collection)
    db=library.db
    previous=db.execute("SELECT * FROM deletion_operations WHERE document_id=? AND collection=?",
                        (document_id,collection)).fetchone()
    if previous:
        if previous["digest"]!=digest:
            raise Conflict("deletion confirmation differs from recorded operation")
        if previous["status"]!="completed":
            yield from _finish_steps(library,previous)
        row=db.execute("SELECT * FROM deletion_operations WHERE id=?",(previous["id"],)).fetchone()
        return {"operation_id":row["id"],"status":row["status"],**read_document_fields(json.loads(row["summary"]))}
    plan=plan_delete(library,actor,document_id,collection)
    if plan["digest"]!=digest:
        raise Conflict("deletion plan is stale; inspect a new plan")
    if not plan["can_delete"]:
        raise Conflict("deletion has blockers; resolve them and inspect a new plan")
    from .author_views import invalidate
    invalidate(library,collection,document_id=document_id)
    operation=uuid4().hex
    with db:
        db.execute("INSERT INTO deletion_operations VALUES (?,?,?,?,'pending',?,?,?,NULL)",
                   (operation,collection,document_id,digest,_json(wire_document_fields(plan)),_json(wire_document_fields(_summary(plan))),_now()))
        db.execute("UPDATE documents SET visibility='deleting' WHERE id=?",(document_id,))
        clear_projection(db,document_id)
        for version in plan["versions"]:
            _event(library,collection,document_id,version["id"],"delete")
        from .delivery import register_revocation
        for record in plan.get("transients",[]):
            register_revocation(library,collection,document_id,record["version_id"],"delete")
        for item in plan["identity_digests"]:
            db.execute("INSERT INTO suppressed_identities VALUES (?,?,?)",(collection,item,document_id))
        # Historical checkpoints can contain private pending article metadata
        # or focal evidence. Remove it as part of the suppression fence, even
        # in a paused job, and invalidate any in-flight archive result.
        from docsrc.connectors.archive import prune_checkpoint
        digests=set(plan["identity_digests"])
        for row in db.execute("""SELECT a.instance_id,a.source_key,json_extract(i.definition,'$.kind') AS kind
                                 FROM connector_archives a JOIN connector_instances i
                                 ON a.instance_id=i.id WHERE i.collection=?""",(collection,)).fetchall():
            state=json.loads(db.execute("SELECT state FROM connector_archives WHERE instance_id=? AND source_key=?",
                         (row["instance_id"],row["source_key"])).fetchone()[0])
            removed,focal_removed=prune_checkpoint(state,row["kind"],row["source_key"],digests)
            if removed:
                db.execute("""UPDATE connector_archives SET revision=revision+1,state=?,
                    due_at=CASE WHEN ? THEN ? ELSE due_at END
                    WHERE instance_id=? AND source_key=?""",
                    (_json(state),focal_removed,state["last_step_at"],row["instance_id"],row["source_key"]))
        for key in sorted({r["cache_key"] for r in [*plan["requests"],*plan["groups"]] if r["cache_key"]}):
            db.execute("INSERT OR IGNORE INTO suppressed_acquisitions VALUES (?,?,?)",(collection,key,document_id))
        _prune_connector_inputs(db,collection,plan)
        for candidate in plan["candidates"]:
            db.execute("UPDATE stage_candidates SET state='discarding',revision=revision+1,updated_at=? WHERE id=?",
                       (_now(),candidate["id"]))
        for ordinal,entry in enumerate(plan["files"]):
            if entry["action"]=="delete":
                db.execute("INSERT INTO deletion_files VALUES (?,?,?,?,?,?,'pending')",
                           (operation,ordinal,entry["root"],entry["path"],entry["sha256"],entry["size"]))
    row=db.execute("SELECT * FROM deletion_operations WHERE id=?",(operation,)).fetchone()
    yield from _finish_steps(library,row)
    return {"operation_id":operation,"status":"completed",**_summary(plan)}


def _prune_connector_inputs(db, collection: str, plan: dict) -> None:
    from docsrc.connectors.scheduler import suppressed_entry
    for batch in plan["connector_inputs"]:
        row=db.execute("SELECT plan FROM connector_batches WHERE instance_id=? AND work_id=? AND state='ready'",
                       (batch["instance_id"],batch["work_id"])).fetchone()
        page=json.loads(row["plan"])
        keys={item[0] for item in batch["entries"]}
        page["items"]=[suppressed_entry(e) if e["item_key"] in keys else e for e in page["items"]]
        policies={e["policy_key"] for e in page["items"] if "policy_key" in e}
        page["policies"]={key:value for key,value in page.get("policies",{}).items() if key in policies}
        for _,request_id,_ in batch["entries"]:
            _revoke(db,batch["actor"],collection,request_id)
            db.execute("DELETE FROM admission_decisions WHERE actor=? AND collection=? AND request_id=?",
                       (batch["actor"],collection,request_id))
        path="work/"+batch["work_id"]+"/"
        removed_bytes=sum(e["size"] for e in plan["files"] if e["root"]=="state"
                          and e["action"]=="delete" and e["path"].startswith(path))
        db.execute("UPDATE connector_batches SET plan=?,size=size-? WHERE work_id=?",
                   (_json(page),removed_bytes,batch["work_id"]))


def _batch_plans(library: Library, actor: Actor, selection: tuple[tuple[str,str],...],
                 collection: str) -> tuple[dict,list[dict]]:
    """Bind an explicit selection to all its current single-source plans."""
    _authorize(actor,collection)
    from .collections import require_collection_writable
    require_collection_writable(library.db,collection)
    if (not 1<=len(selection)<=MAX_BATCH_SOURCES or
            len({source for source,_ in selection})!=len(selection) or
            any(not re.fullmatch(r"[0-9a-f]{32}",value) for pair in selection for value in pair)):
        raise ValueError("select between 1 and 100 distinct sources and their current versions")
    selected={source for source,_ in selection}
    plans=[]
    items=[]
    files={}
    total_bytes=0
    total_entries=0
    blockers=[]
    for source,version in selection:
        plan=plan_delete(library,actor,source,collection)
        total_bytes+=len(_json(plan).encode())
        total_entries+=len(plan["files"])
        if total_entries>MAX_FILES or total_bytes>MAX_BATCH_PLAN_BYTES:
            raise CoreError("batch deletion plan exceeds its budget; select fewer sources")
        issues=list(plan["blockers"])
        if plan["visibility"]!="active" or plan["current_version_id"]!=version:
            issues.append("Source or current version changed since selection; refresh Library.")
        items.append({**_summary(plan),"version_id":version,"blockers":issues,"can_delete":not issues})
        plans.append(plan)
    connector_owners={(batch["work_id"],entry[0]) for plan in plans for batch in plan["connector_inputs"]
                      for entry in batch["entries"]}
    for plan in plans:
        for entry in plan["files"]:
            key=(entry["root"],entry["path"])
            if key not in files:
                # A file shared only by selected sources is exclusive to the
                # batch. The last of its owners will delete it, not the first.
                exclusive=entry["action"]=="delete" or (
                    entry["root"]=="library" and all(o["document_id"] in selected for o in entry["owners"])) or (
                    entry["root"]=="state" and entry["path"].startswith("work/") and
                    all((owner[1],owner[2]) in connector_owners for owner in entry["owners"]))
                files[key]={k:entry[k] for k in ("root","path","sha256","size")}
                files[key]["action"]="delete" if exclusive else "preserve"
                if exclusive and entry["action"]=="preserve":
                    try:
                        root=library.installation.library if entry["root"]=="library" else library.installation.state
                        inspect_file(root,entry,exclusive=True)
                    except (CoreError,OSError) as exc:
                        blockers.append("cannot delete shared batch file "+entry["path"]+": "+str(exc))
    manifest=list(files.values())
    result={"collection":collection,"items":items,"blockers":sorted(set(blockers)),
            "versions":sum(item["versions"] for item in items),
            "discarded_candidates":len({c["id"] for plan in plans for c in plan["candidates"]}),
            "affected_consumer_deliveries":sum(item["affected_consumer_deliveries"] for item in items),
            "deleted_files":sum(e["action"]=="delete" for e in manifest),
            "preserved_shared_files":sum(e["action"]=="preserve" for e in manifest),
            "files":manifest}
    digest=fingerprint([library.installation.id,collection,list(selection),
                        [p["digest"] for p in plans],result])
    return {**result,"digest":digest,"can_delete":not blockers and all(i["can_delete"] for i in items)},plans


def plan_batch_delete(library: Library, actor: Actor, selection: tuple[tuple[str,str],...],
                      collection: str="reference") -> dict:
    return _batch_plans(library,actor,selection,collection)[0]


def _within_batch_plan(approved: dict, current: dict, exclusive_files: set[tuple[str,str]]) -> bool:
    """Only permit changes caused by earlier deletions in this same command.

    The installation writer lock excludes other registry mutations. Shared
    file ownership, parent acquisition groups and generated author views can
    change during the batch; the ordinary delete path verifies them afresh.
    Never admit additional source versions, evidence, staging or delivery
    targets, or a file not covered by the original confirmation.
    """
    for key in ("document_id","collection","visibility","current_version_id","versions",
                "identity_digests","consumer_deliveries"):
        if current[key]!=approved[key]:
            return False
    for key in ("groups","candidates","staging_directories","rejected_examples","connector_inputs"):
        if any(value not in approved[key] for value in current[key]):
            return False
    if any(review not in approved.get("pending_independent_reviews",()) for review in current.get("pending_independent_reviews",())):
        return False
    def request_key(request: dict) -> dict:
        # Revoking a multi-output group detaches its surviving children.
        return {k:v for k,v in request.items() if k!="parent_id"}
    if [request_key(r) for r in current["requests"]]!=[request_key(r) for r in approved["requests"]]:
        return False
    files={(e["root"],e["path"]):e for e in approved["files"]}
    for entry in current["files"]:
        old=files.get((entry["root"],entry["path"]))
        if (old is None or (entry["sha256"],entry["size"])!=(old["sha256"],old["size"])
                or any(owner not in old["owners"] for owner in entry["owners"])):
            return False
        if entry["action"]=="delete" and (entry["root"],entry["path"]) not in exclusive_files:
            return False
    return True


def delete_batch(library: Library, actor: Actor, selection: tuple[tuple[str,str],...],
                 digest: str, collection: str="reference") -> dict:
    return run_inline(delete_batch_steps(library,actor,selection,digest,collection))


def delete_batch_steps(library,actor,selection,digest,collection="reference"):
    """One owner confirmation, serialized ordinary deletion intents.

    Verify every target before starting. A runtime failure stops the batch;
    completed operations remain committed, and unfinished intents retain
    the existing recovery fence. Never silently retry unconfirmed work.
    """
    if not 1 <= len(selection) <= MAX_BATCH_SOURCES:
        raise ValueError("invalid batch deletion count")
    yield from prepare_delete(library,actor,[source for source,_ in selection],collection)
    preview,plans=_batch_plans(library,actor,selection,collection)
    if preview["digest"]!=digest:
        raise Conflict("batch deletion plan is stale; inspect a new plan")
    if not preview["can_delete"]:
        raise Conflict("batch deletion has blockers; resolve them and inspect a new plan")
    exclusive_files={(entry["root"],entry["path"]) for entry in preview["files"] if entry["action"]=="delete"}
    results=[]
    error=None
    for approved in plans:
        source=approved["document_id"]
        if error is not None:
            results.append({"document_id":source,"status":"not_attempted"})
            continue
        try:
            current=plan_delete(library,actor,source,collection) if results else approved
            if not current["can_delete"] or not _within_batch_plan(approved,current,exclusive_files):
                raise Conflict("deletion target changed or became blocked; inspect a new plan")
            if file_work.current.get() is None:
                results.append(delete(library,actor,source,current["digest"],collection))
            else:
                results.append((yield from delete_steps(library,actor,source,current["digest"],collection,prepared=True)))
        except (CoreError,OSError,ValueError) as exc:
            operation=library.db.execute(
                "SELECT * FROM deletion_operations WHERE collection=? AND document_id=?",(collection,source)).fetchone()
            error=str(exc)[:2048]
            if operation and operation["status"]=="completed":
                results.append({"operation_id":operation["id"],"status":"completed",
                                **read_document_fields(json.loads(operation["summary"]))})
            else:
                results.append({"document_id":source,"status":"recovery_required" if operation else "failed"})
    completed=sum(item["status"]=="completed" for item in results)
    return {"status":"completed" if completed==len(plans) and error is None else "partial",
            "completed":completed,"items":results,"error":error}


def _remove_file(library: Library, operation: str, row, qparts: tuple[str,...]) -> None:
    db=library.db
    root=library.installation.library if row["root"]=="library" else library.installation.state
    parts=path_parts(row["path"])
    name=parts[-1]
    target=f"{row['ordinal']:08d}"
    phase=row["phase"]
    batch = file_work.current.get()
    if batch is not None and row["size"] >= file_work.BULK and phase != "done":
        # A resumed operation may own either the original or quarantine.
        if os.path.lexists(root.joinpath(*parts)) and phase in ("pending","moving"):
            entry = {**dict(row), "action":"delete"}
            installation = library.installation
            original = root.joinpath(*parts).lstat()
            if (original.st_dev, original.st_ino, row["sha256"]) not in batch.deletion_proofs:
                batch.deletion_proofs.update((yield file_work.FileIO(lambda: _verify_files(installation, [entry]))))
    def transition(value):
        with db:
            db.execute("UPDATE deletion_files SET phase=? WHERE operation_id=? AND ordinal=?",
                       (value,operation,row["ordinal"]))
    # A crash after removing an empty private staging directory but before
    # committing the final registry purge is safe to resume.
    if row["root"]=="state" and phase=="done" and len(parts)==3 and parts[0]=="staging":
        with directory(root,("staging",)) as staging_fd:
            absent=not exists(staging_fd,parts[1])
        if absent:
            with directory(root,qparts) as qfd:
                if exists(qfd,target):
                    raise IntegrityError("completed private deletion still has quarantine bytes")
            return
    with directory(root,parts[:-1]) as parent,directory(root,qparts) as qfd:
        if phase=="pending":
            if exists(qfd,target):
                raise IntegrityError("unexpected quarantine file")
            verify_at(parent,name,row["sha256"],row["size"],exclusive=True)
            transition("moving")
            phase="moving"
        if phase=="moving":
            source_present=exists(parent,name)
            held=exists(qfd,target)
            if source_present and not held:
                verify_at(parent,name,row["sha256"],row["size"],exclusive=True)
                os.rename(name,target,src_dir_fd=parent,dst_dir_fd=qfd)
                os.fsync(parent)
                os.fsync(qfd)
            elif source_present or not held:
                raise IntegrityError("ambiguous deletion move; original and quarantine require reconciliation")
        if (batch is not None and row["size"] >= file_work.BULK and phase in ("moving","quarantined")
                and exists(qfd,target)):
            # A rename changes ctime. Always hash again after quarantine.
            entry = {**dict(row), "action":"delete", "path":"/".join((*qparts,target))}
            installation = library.installation
            batch.deletion_proofs.update((yield file_work.FileIO(lambda: _verify_files(installation, [entry]))))
        if phase=="moving":
            verify_at(qfd,target,row["sha256"],row["size"],exclusive=True)
            transition("quarantined")
            phase="quarantined"
        if exists(parent,name):
            raise IntegrityError("original path reappeared during deletion; preserved")
        if phase=="quarantined":
            if exists(qfd,target):
                verify_at(qfd,target,row["sha256"],row["size"],exclusive=True)
                os.unlink(target,dir_fd=qfd)
            os.fsync(qfd)
            transition("done")
        elif phase=="done" and exists(qfd,target):
            raise IntegrityError("completed deletion quarantine unexpectedly occupied")


def _revoke(db,actor: str,collection: str,request_id: str) -> None:
    db.execute("INSERT OR IGNORE INTO revoked_requests VALUES (?,?,?)",(actor,collection,request_id))
    db.execute("DELETE FROM admission_audit WHERE actor=? AND collection=? AND request_id=?",(actor,collection,request_id))
    db.execute("UPDATE capture_requests SET note=NULL,rationale=NULL,confidence='unassessed' WHERE actor=? AND collection=? AND core_id=?",
               (actor,collection,request_id))


def _purge_registry(library: Library, operation, plan: dict) -> None:
    db=library.db
    source=operation["document_id"]
    collection=operation["collection"]
    with db:
        for review in plan.get("pending_independent_reviews",[]):
            args=(collection,review["actor"],review["request_id"],review["candidate_id"],review["binding"])
            removed=db.execute("""DELETE FROM delivery_ext_reviews
                WHERE (collection,actor,request_id,candidate_id,binding)=(?,?,?,?,?) AND completed_at IS NULL""",args).rowcount
            if removed!=1:
                raise IntegrityError("unfinished independent review changed during deletion")
            db.execute("INSERT OR IGNORE INTO revoked_requests VALUES (?,?,?)",
                       (review["actor"],collection,review["request_id"]))
        # Promotion groups can span several sources. Revoke only the parent
        # replay envelope and the deleted source's child receipts; independent
        # surviving child receipts and accepted artifacts remain usable.
        for group in plan["groups"]:
            args=(group["actor"],collection,group["id"])
            _revoke(db,*args)
            db.execute("""UPDATE capture_requests SET note=NULL,rationale=NULL,confidence='unassessed' WHERE EXISTS
                (SELECT 1 FROM stage_requests r JOIN stage_candidates c ON c.id=r.candidate_id
                 WHERE (r.actor,r.collection,r.id)=(capture_requests.actor,capture_requests.collection,capture_requests.core_id)
                 AND c.promotion_actor=? AND c.collection=? AND c.promotion_id=?)""",args)
            db.execute("""UPDATE stage_candidates SET promotion_id=NULL,promotion_actor=NULL,state='discarded',
                retrieval='none',revision=revision+1,updated_at=? WHERE promotion_actor=? AND collection=? AND promotion_id=?""",
                       (_now(),*args))
            db.execute("DELETE FROM acquisition_groups WHERE actor=? AND collection=? AND id=?",args)
            db.execute("UPDATE acquisition_requests SET parent_id=NULL,ordinal=NULL WHERE actor=? AND collection=? AND parent_id=?",args)
            db.execute("DELETE FROM acquisition_requests WHERE actor=? AND collection=? AND id=?",args)
        for request in plan["requests"]:
            args=(request["actor"],collection,request["id"])
            _revoke(db,*args)
            db.execute("DELETE FROM observation_artifacts WHERE actor=? AND collection=? AND request_id=?",args)
            db.execute("DELETE FROM observations WHERE actor=? AND collection=? AND request_id=?",args)
            db.execute("DELETE FROM requests WHERE actor=? AND collection=? AND id=?",args)
            db.execute("DELETE FROM acquisition_requests WHERE actor=? AND collection=? AND id=?",args)
        for candidate in plan["candidates"]:
            cid=candidate["id"]
            db.execute("DELETE FROM delivery_waiting_staged WHERE candidate_id=?",(cid,))
            db.execute("UPDATE review_requests SET status='failed' WHERE candidate_id=? AND status='pending' AND action='acquire'",
                       (cid,))
            db.execute("""UPDATE stage_candidates SET state='discarded',retrieval='none',
                input_payload=NULL,prepared_payload=NULL,baseline=NULL,updated_at=? WHERE id=?""",(_now(),cid))
            db.execute("DELETE FROM stage_payloads WHERE candidate_id=?",(cid,))
            db.execute("""UPDATE capture_requests SET note=NULL,rationale=NULL,confidence='unassessed' WHERE EXISTS
                (SELECT 1 FROM stage_requests r WHERE (r.actor,r.collection,r.id)=(capture_requests.actor,capture_requests.collection,capture_requests.core_id)
                 AND r.candidate_id=?)""",(cid,))
        for record in plan.get("transients",[]):
            db.execute("""UPDATE delivery_ext_transients SET state='purged',plan=NULL,byte_size=0
                WHERE collection=? AND version_id=?""",(collection,record["version_id"]))
        clear_projection(db,source)
        db.execute("DELETE FROM tweet_match_index WHERE document_id=?",(source,))
        db.execute("DELETE FROM document_aliases WHERE document_id=?",(source,))
        db.execute("UPDATE documents SET current_version_id=NULL WHERE id=?",(source,))
        db.execute("DELETE FROM artifacts WHERE version_id IN (SELECT id FROM versions WHERE document_id=?)",(source,))
        db.execute("DELETE FROM versions WHERE document_id=?",(source,))
        db.execute("DELETE FROM documents WHERE id=?",(source,))
        db.execute("DELETE FROM deletion_files WHERE operation_id=?",(operation["id"],))
        db.execute("UPDATE deletion_operations SET status='completed',plan=NULL,completed_at=? WHERE id=?",
                   (_now(),operation["id"]))


def _finish_steps(library, operation):
    key = operation["id"]
    if key in library.active_deletions:
        raise Conflict("deletion is already in progress")
    library.active_deletions.add(key)
    try:
        yield from _finish(library, operation)
    finally:
        library.active_deletions.remove(key)


def _finish(library: Library, operation):
    if operation["status"]=="completed":
        return
    plan=read_document_fields(json.loads(operation["plan"]))
    op=operation["id"]
    db=library.db
    if fingerprint(wire_document_fields({k:v for k,v in plan.items() if k not in {"digest","can_delete"}}))!=operation["digest"]:
        raise IntegrityError("deletion intent digest mismatch")
    roots={"library":library.installation.library,"state":library.installation.state}
    locations={"library":(".docsrc",),"state":("staging",)}
    rows=db.execute("SELECT * FROM deletion_files WHERE operation_id=? ORDER BY ordinal",(op,)).fetchall()
    qdirs={}
    try:
        # Even completed files must be absent before final registry purge.
        for row in rows:
            root=roots[row["root"]]
            if row["root"] not in qdirs:
                qdirs[row["root"]]=quarantine(root,locations[row["root"]],op)
            yield from _remove_file(library,op,row,qdirs[row["root"]])
        for kind,parts in qdirs.items():
            remove_empty(roots[kind],parts)
        # Preserve unrelated/untracked library files and directories. Only
        # operation-owned, now empty staging directories are removed.
        for relative in plan["staging_directories"]:
            remove_empty(roots["state"],path_parts(relative))
        # Shared objects must still match their original manifest.
        for entry in plan["files"]:
            if entry["action"]=="preserve":
                inspect_file(roots[entry["root"]],entry,exclusive=False)
    except (OSError,CoreError) as exc:
        raise IntegrityError("deletion remains fenced; inspect original/quarantine files: "+str(exc)) from exc
    _purge_registry(library,operation,plan)
    from .author_views import refresh_enabled
    refresh_enabled(library,operation["collection"])


def recover_deletions(library: Library) -> None:
    for row in library.db.execute("SELECT * FROM deletion_operations WHERE status='pending' ORDER BY id").fetchall():
        if row["id"] not in library.active_deletions:
            run_inline(_finish_steps(library,row))
