"""One recoverable acquisition result with several ordinary Save commands.

The private work directory holds exact prepared bytes once per digest. The
registry records the immutable output plan before any child save. Each child
uses the normal Library.save lifecycle and receipts; no second library writer.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import shutil
from uuid import uuid4

from .commands import Actor, CoreError, IntegrityError, IntakeRequest, MultiReceipt
from .filesystem import checked_dir, fsync_dir, write_new
from .library import Library
from .io_steps import run_inline
from .prepared import encode_packets, decode_packet
from .retention import require_identity, require_request, require_active
from .tweet_reconciliation import choose_source
from .models import DocumentPacket, DocumentIdentity, fingerprint


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _store_packets(library: Library, packets: tuple[DocumentPacket, ...]) -> tuple[str, list[dict]]:
    plan, blobs = encode_packets(packets)
    work_id = "group-" + uuid4().hex
    work = library.installation.work / work_id
    work.mkdir(mode=0o700)
    fsync_dir(work.parent)
    for digest, data in blobs.items():
        write_new(work / digest, data)
    return work_id, plan


def group_row(library: Library, actor: Actor, command: IntakeRequest):
    return library.db.execute(
        "SELECT * FROM acquisition_groups WHERE actor=? AND collection=? AND id=?",
        (actor.id, command.collection, command.request_id),
    ).fetchone()


def cached_plan(library: Library, collection: str, cache_key: str) -> list[dict] | None:
    group = library.db.execute(
        """SELECT g.actor,g.id FROM acquisition_groups g JOIN acquisition_requests a
           ON (g.actor,g.collection,g.id)=(a.actor,a.collection,a.id)
           WHERE g.collection=? AND a.cache_key=? AND g.completed_at IS NOT NULL
           ORDER BY g.completed_at DESC,g.id LIMIT 1""", (collection, cache_key),
    ).fetchone()
    if group is None:
        return None
    rows = library.db.execute(
        """SELECT r.version_id,o.observed_namespace,o.observed_external_id
           FROM acquisition_requests a JOIN requests r ON (a.actor,a.collection,a.id)=(r.actor,r.collection,r.id)
           JOIN observations o ON (r.actor,r.collection,r.id)=(o.actor,o.collection,o.request_id)
           WHERE a.actor=? AND a.collection=? AND a.parent_id=? ORDER BY a.ordinal""",
        (group["actor"], collection, group["id"]),
    ).fetchall()
    if not rows:
        raise IntegrityError("completed acquisition group has no receipts")
    return [{"cached_version": r["version_id"], "identity": {"namespace": r["observed_namespace"],
                                                               "external_id": r["observed_external_id"]}}
            for r in rows]


def create_group(library: Library, actor: Actor, command: IntakeRequest, binding: str,
                 *, packets: tuple[DocumentPacket, ...] | None = None,
                 cached: list[dict] | None = None) -> MultiReceipt:
    return run_inline(create_group_steps(library,actor,command,binding,packets=packets,cached=cached))


def create_group_steps(library, actor, command, binding, *, packets=None, cached=None):
    from .collections import require_collection_writable
    require_collection_writable(library.db,command.collection)
    if (packets is None) == (cached is None):
        raise ValueError("exactly one prepared or cached group is required")
    if packets is not None:
        for packet in packets:
            require_identity(library.db,command.collection,packet.identity)
            source=library._document(command.collection,packet.identity)
            source,_,_=choose_source(library,command.collection,packet,source)
            if source is not None:
                require_active(library.db,source["id"],command.collection)
    if cached is not None:
        for entry in cached:
            identity=DocumentIdentity(**entry["identity"])
            require_identity(library.db,command.collection,identity)
            owner=library.db.execute("SELECT document_id FROM versions WHERE id=?",(entry["cached_version"],)).fetchone()
            if owner is None:
                raise IntegrityError("cached acquisition version is missing")
            require_active(library.db,owner["document_id"],command.collection)
    work_id, plan = _store_packets(library, packets) if packets is not None else (None, cached)
    assert plan
    args = (actor.id, command.collection, command.request_id)
    with library.db:
        library.db.execute("INSERT INTO acquisition_groups VALUES (?, ?, ?, ?, ?, NULL)",
                           (*args, work_id, _json(plan)))
        for ordinal, _ in enumerate(plan, 1):
            child = "output-" + uuid4().hex
            child_binding = fingerprint({"parent": binding, "ordinal": ordinal})
            library.db.execute(
                """INSERT INTO acquisition_requests(actor,collection,id,binding,cache_key,parent_id,ordinal)
                   VALUES (?, ?, ?, ?, NULL, ?, ?)""",
                (actor.id, command.collection, child, child_binding, command.request_id, ordinal),
            )
    return (yield from finish_group_steps(library, actor, command))


def finish_group(library: Library, actor: Actor, command: IntakeRequest) -> MultiReceipt:
    return run_inline(finish_group_steps(library, actor, command))


def finish_group_steps(library,actor,command):
    actor.require(command.collection, save=True)
    from .collections import require_collection_writable
    require_collection_writable(library.db,command.collection)
    args = (actor.id, command.collection, command.request_id)
    require_request(library.db,*args)
    group = group_row(library, actor, command)
    if group is None:
        raise IntegrityError("missing acquisition group")
    plan = json.loads(group["plan"])
    children = library.db.execute(
        "SELECT id,binding,ordinal FROM acquisition_requests WHERE actor=? AND collection=? AND parent_id=? ORDER BY ordinal",
        args,
    ).fetchall()
    if not plan or len(plan) != len(children):
        raise IntegrityError("acquisition group output plan mismatch")
    work = library.installation.work / group["work_id"] if group["work_id"] else None
    from . import file_work
    if file_work.current.get() is not None and work is not None and group["completed_at"] is None:
        # May be a resumed promotion from an earlier service process.
        reads = file_work.payload_files(work, {"kind":"packets","packets":plan})
        if (yield from file_work.prepare(library, reads=reads, roles=())):
            packets = tuple(decode_packet(work, entry) for entry in plan)
            yield from file_work.prepare_save(library, command.collection, packets)
            require_collection_writable(library.db,command.collection)
            require_request(library.db,*args)
    results = []
    try:
        for child, entry in zip(children, plan, strict=True):
            prior = library.db.execute(
                "SELECT 1 FROM requests WHERE actor=? AND collection=? AND id=?",
                (actor.id, command.collection, child["id"]),
            ).fetchone()
            if prior:
                receipt = library.receipt(actor, command.collection, child["id"])
            elif group["completed_at"]:
                raise IntegrityError("completed acquisition group lost a child receipt")
            elif "cached_version" in entry:
                receipt = library.reuse_acquisition(actor, command.collection, child["id"], child["binding"],
                                                    entry["cached_version"], DocumentIdentity(**entry["identity"]))
            else:
                if work is None:
                    raise IntegrityError("missing prepared acquisition bytes")
                packet = decode_packet(work, entry)
                receipt = yield from library.save_steps(actor,
                    IntakeRequest(child["id"], command.collection, command.admission, packet),
                    acquisition_binding=child["binding"])
            results.append(receipt)
    except Exception as exc:
        raise IntegrityError(f"acquisition group incomplete ({len(results)}/{len(children)} outputs); retry the same request ID") from exc
    if group["completed_at"] is None:
        with library.db:
            library.db.execute("UPDATE acquisition_groups SET completed_at=? WHERE actor=? AND collection=? AND id=?",
                               (datetime.now(timezone.utc).isoformat(), *args))
    if work is not None and os.path.lexists(work):
        checked_dir(work)
        shutil.rmtree(work)
        fsync_dir(work.parent)
    return MultiReceipt(command.request_id, "saved" if any(r.status == "saved" for r in results) else "duplicate", tuple(results))
