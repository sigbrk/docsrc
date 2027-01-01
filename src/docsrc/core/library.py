"""Source-independent registration, exact version access and durable recovery."""
from __future__ import annotations

from . import file_work

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import sqlite3
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from .collections import storage_key
from .bookmarks import BOOKMARK_ON_SAVE, mark_bookmark
from .commands import Actor, Conflict, CoreError, IntegrityError, IntakeBlocked, IntakeRequest, Receipt
from .filesystem import (
    MAX_ARTIFACT_BYTES, MAX_MANAGED_BYTES, MAX_PACKET_BYTES, checked_dir,
    fsync_dir, managed_path, verify, write_new, check_storage_budget, artifact_limit,
)
from .installation import Installation
from .models import (AdmissionPolicy, Artifact, DocumentPacket, DocumentIdentity, TEMPORARY_VIDEO_ROLE, PURGING_VIDEO_ROLE,
                     artifact_storage_name, fingerprint, sha256)
from .tweet_reconciliation import choose_source, combine
from .catalog import classify_packet, make_projection, write_projection
from .storage_layout import asset_directory, asset_name, native_asset_path, note_directory, note_names, note_stem
from .retention import require_active, require_identity, require_request, require_no_deletion, identity_digest

MARKDOWN_ROLE = "markdown"


def legacy_owned_path(key: str, path: str) -> bool:
    """A migrated collection file, never private legacy state or user notes."""
    rel=PurePosixPath(path)
    return (not rel.is_absolute() and rel.as_posix()==path
            and len(rel.parts)>=3 and rel.parts[0]==key and ".." not in rel.parts
            and not any(x.startswith(".") for x in rel.parts[1:-1])
            and not any(ord(c)<32 or ord(c)==127 or c=="\\" for c in path)
            and rel.parts[1] in {"tweets","books","documents","clippings","images","websites","transcripts"}
            and rel.parts[1:3]!=("tweets","authors"))


@dataclass(frozen=True)
class AdoptedPaths:
    """Trusted local migration only. No HTTP or acquisition producer sets this."""
    markdown_path: str
    markdown: bytes
    # Each exact logical artifact is assigned its already-existing file.
    assets: dict[tuple[str,str],str]


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def revision_fingerprint(metadata: dict, coverage: str, markdown: bytes, assets: list[dict]) -> str:
    """The content fingerprint uses the same logical manifest for previews and Save."""
    return manifest_fingerprint(metadata, coverage, sha256(markdown), assets)


def manifest_fingerprint(metadata: dict, coverage: str, markdown_digest: str, assets: list[dict]) -> str:
    """Compare registered content without reading large payloads on the writer."""
    if "automated_tags" in metadata:
        metadata = {key:value for key,value in metadata.items() if key != "automated_tags"}
    return fingerprint({"metadata":metadata,"coverage":coverage,"markdown":markdown_digest,
                        "assets":sorted(assets,key=lambda a:(a["role"],a["name"]))})


def packet_fingerprint(packet: DocumentPacket) -> str:
    """Meaningful revision bytes and metadata, independent of observed identity/time."""
    all_assets = (*packet.assets, *packet.observation_assets)
    # Older structured books can have many chapter/media artifacts. Permit
    # that bounded legacy closure without changing normal provider limits.
    legacy=packet.provenance.producer.startswith("legacy-ingest-") or any(a.role=="legacy_representation" for a in packet.assets)
    if len(packet.markdown) > MAX_ARTIFACT_BYTES or len(all_assets) > (4096 if legacy else 64):
        raise CoreError("packet exceeds size or artifact count limit")
    media, sizes = [], []
    for asset in packet.observation_assets:
        eligible = asset.role==TEMPORARY_VIDEO_ROLE and asset.media_type.startswith("video/")
        (media if packet.large_media_override and eligible else sizes).append(len(asset.data))
    for asset in packet.assets:
        eligible = (asset.role == "media" and asset.media_type.startswith(("image/", "video/"))
                    or asset.role == "original" and asset.media_type.startswith("audio/"))
        (media if packet.large_media_override and eligible else sizes).append(len(asset.data))
    check_storage_budget(sizes, extra=len(packet.markdown), manual_media=tuple(media))
    if any(a.role in (MARKDOWN_ROLE,"user_context") for a in all_assets):
        raise ValueError("markdown and delivery user context artifact roles are reserved")
    if len(packet.provenance.producer) > 128 or len(packet.provenance.detail.encode()) > 4096:
        raise ValueError("provenance exceeds limit")
    return revision_fingerprint(packet.metadata.record(include_origins=False),packet.coverage,packet.markdown,
                                [a.manifest() for a in packet.assets])


def _note(packet: DocumentPacket, identity: DocumentIdentity, document_id: str, version_id: str,
          assets: list[dict[str, Any]]) -> bytes:
    fields = {
        "docsrc_source_id": document_id,
        "docsrc_version_id": version_id,
        "source_namespace": identity.namespace,
        "source_external_id": identity.external_id,
        **packet.metadata.record(include_origins=False),
        "coverage": packet.coverage,
        "producer": packet.provenance.producer,
        "observed_at": packet.provenance.observed_at.isoformat(),
        "assets": [{**{k: a[k] for k in ("role", "name", "sha256", "size")},
                    "path": a["relative_to_note"]} for a in assets],
    }
    # JSON scalars/arrays are valid YAML flow values. No arbitrary YAML keys.
    header = "---\n" + "".join(f"{key}: {_json(value)}\n" for key, value in fields.items()) + "---\n\n"
    # Producers use logical digest references; only owned artifact paths can be
    # resolved here. Both current notes and adjacent history keep valid links.
    asset_paths = {a["sha256"]: a["relative_to_note"] for a in assets}
    from .links import resolve_asset_links
    body = resolve_asset_links(packet.markdown.decode("utf-8"),asset_paths)
    data = header.encode() + body.encode()
    if len(data) > MAX_MANAGED_BYTES:
        raise CoreError("managed Markdown exceeds byte limit")
    return data


class Library:
    """Use only while holding the installation writer lock."""

    def __init__(self, installation: Installation, db: sqlite3.Connection):
        self.installation = installation
        self.db = db
        # Writer-local live acquisitions are not interrupted crash recovery.
        # Reader snapshots never share or mutate this set.
        self.active_deletions: set[str] = set()
        self.active_review_acquisitions: set[str] = set()
        self.active_stage_classifications: dict[str,set[str]] = {}

    def require_promotion_fence(self, collection: str, *, actor_id: str | None = None,
                                request_id: str | None = None) -> None:
        """A reviewed promotion owns the collection until all outputs settle.

        Existing save intents may recover; only this promotion's reserved
        child commands may start new accepted writes during that fence.
        """
        from .collections import require_collection_writable
        require_collection_writable(self.db, collection)
        require_no_deletion(self.db, collection)
        row = self.db.execute("""SELECT promotion_actor,promotion_id FROM stage_candidates
            WHERE collection=? AND state='promoting' LIMIT 1""",(collection,)).fetchone()
        if row is None:
            return
        if actor_id == row["promotion_actor"] and request_id:
            child = self.db.execute("""SELECT parent_id FROM acquisition_requests
                WHERE actor=? AND collection=? AND id=?""",(actor_id,collection,request_id)).fetchone()
            if child and child["parent_id"] == row["promotion_id"]:
                return
        raise IntakeBlocked("The collection has an unfinished reviewed promotion. Resume it in Operations before saving.")

    def _path(self, relative: str, *, create: bool = False) -> Path:
        return managed_path(self.installation.library, relative, create_parents=create)

    def _artifacts(self, version: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM artifacts WHERE version_id=? ORDER BY role,name", (version,)
        ).fetchall()

    def _verify_version(self, version: str) -> None:
        rows = self._artifacts(version)
        if not any(row["role"] == MARKDOWN_ROLE for row in rows):
            raise IntegrityError("accepted version has no canonical Markdown")
        for row in rows:
            file_work.check(self._path(row["path"]), row["sha256"], row["size"])

    def _document(self, collection: str, identity: DocumentIdentity) -> sqlite3.Row | None:
        args = (collection, identity.namespace, identity.external_id)
        return self.db.execute(
            """SELECT * FROM documents WHERE collection=? AND namespace=? AND external_id=?
               UNION ALL
               SELECT s.* FROM document_aliases a JOIN documents s ON s.id=a.document_id
               WHERE a.collection=? AND a.namespace=? AND a.external_id=?""",
            (*args, *args),
        ).fetchone()

    def add_alias(self, actor: Actor, document_id: str, alias: DocumentIdentity, evidence: str,
                  collection: str = "reference") -> None:
        actor.require(collection, save=True)
        if not actor.can_manage_identity:
            raise CoreError("identity management not authorized")
        if not isinstance(alias, DocumentIdentity) or not evidence.strip() or len(evidence.encode()) > 4096:
            raise ValueError("verified identity and bounded explicit evidence required")
        self.recover()
        self.require_promotion_fence(collection)
        source = self.db.execute("SELECT * FROM documents WHERE collection=? AND id=?",
                                 (collection, document_id)).fetchone()
        if source is None:
            raise CoreError("unknown source")
        require_active(self.db,document_id,collection)
        require_identity(self.db,collection,alias)
        existing = self._document(collection, alias)
        if existing:
            if existing["id"] != document_id:
                raise Conflict("identity already belongs to another source; merge requires reconciliation")
            return
        with self.db:
            self.db.execute(
                "INSERT INTO document_aliases VALUES (?, ?, ?, ?, ?, ?, ?)",
                (collection, alias.namespace, alias.external_id, document_id, actor.id,
                 evidence, datetime.now(timezone.utc).isoformat()),
            )

    def _receipt(self, actor: Actor, collection: str, request_id: str) -> Receipt:
        require_request(self.db,actor.id,collection,request_id)
        row = self.db.execute(
            """SELECT r.status, v.document_id, r.version_id, a.path, a.sha256
               FROM requests r JOIN versions v ON v.id=r.version_id
               JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
               WHERE r.actor=? AND r.collection=? AND r.id=?""",
            (actor.id, collection, request_id),
        ).fetchone()
        if row is None:
            raise IntegrityError("receipt is not finalized")
        require_active(self.db,row["document_id"],collection)
        self._verify_version(row["version_id"])
        for entry in self.db.execute(
            "SELECT path,sha256,size FROM observation_artifacts WHERE actor=? AND collection=? AND request_id=? AND role NOT IN (?,?)",
            (actor.id, collection, request_id,TEMPORARY_VIDEO_ROLE,PURGING_VIDEO_ROLE),
        ):
            verify(self._path(entry["path"]), entry["sha256"], entry["size"])
        # IDs, status and digest remain stable; the exact revision may now reside
        # at its registered history path instead of the current note.
        return Receipt(request_id, row["status"], row["document_id"], row["version_id"],
                       row["path"], row["sha256"])

    def _observe(self, actor: str, collection: str, request_id: str,
                 version: str, provenance: dict[str, str], identity: dict[str, str]) -> None:
        self.db.execute(
            "INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (actor, collection, request_id, version, provenance["producer"],
             provenance["observed_at"], provenance["detail"], identity["namespace"],
             identity["external_id"]),
        )

    def receipt(self, actor: Actor, collection: str, request_id: str) -> Receipt:
        actor.require(collection)
        return self._receipt(actor, collection, request_id)

    def reuse_acquisition(self, actor: Actor, collection: str, request_id: str,
                          binding: str, version_id: str, identity: DocumentIdentity,
                          *, observation_assets: tuple[Artifact,...]=(),
                          archive_forward: tuple[str,str | None] | None=None) -> Receipt:
        """Record a new request for an already verified cached acquisition."""
        actor.require(collection, save=True)
        self.require_promotion_fence(collection, actor_id=actor.id, request_id=request_id)
        args = (actor.id, collection, request_id)
        require_request(self.db,*args)
        require_identity(self.db,collection,identity)
        if self.db.execute("SELECT 1 FROM stage_requests WHERE actor=? AND collection=? AND id=?", args).fetchone() or self.db.execute(
            "SELECT 1 FROM review_requests WHERE actor=? AND collection=? AND id=?", args
        ).fetchone():
            raise Conflict("request ID belongs to a staged or review action")
        reserved = self.db.execute(
            "SELECT binding FROM acquisition_requests WHERE actor=? AND collection=? AND id=?", args
        ).fetchone()
        if not reserved or reserved["binding"] != binding:
            raise Conflict("acquisition reservation mismatch")
        owner = self.db.execute(
            """SELECT s.collection,s.visibility,v.kind,v.document_id FROM versions v JOIN documents s ON s.id=v.document_id WHERE v.id=?""",
            (version_id,),
        ).fetchone()
        if not owner or owner["collection"] != collection or owner["visibility"] != "active":
            raise CoreError("cached version outside collection")
        self._verify_version(version_id)
        if archive_forward:
            from .delivery import check_archive_forward
            check_archive_forward(self.db,collection,version_id,archive_forward[1])
        provenance={"producer":"acquisition-cache","observed_at":datetime.now(timezone.utc).isoformat(),
                    "detail":"cached acquisition identity and processor configuration"}
        if observation_assets or archive_forward:
            if (len(observation_assets)>64 or any(a.role==MARKDOWN_ROLE for a in observation_assets)
                    or len({(a.role,a.name) for a in observation_assets})!=len(observation_assets)):
                raise ValueError("invalid cached observation artifacts")
            check_storage_budget([len(a.data) for a in observation_assets])
            op=uuid4().hex
            work=self.installation.work/op
            work.mkdir(mode=0o700)
            fsync_dir(work.parent)
            manifest=[]
            observation = tuple(asset for asset in observation_assets if asset != BOOKMARK_ON_SAVE)
            for index,asset in enumerate(observation):
                path,reused=self._asset(collection,owner["kind"],owner["document_id"],asset)
                manifest.append({"role":asset.role,"name":asset.name,"media_type":asset.media_type,
                                 "path":path,"sha256":asset.digest,"size":len(asset.data)})
                if not reused:
                    write_new(work/str(index),asset.data)
            plan={"actor":actor.id,"collection":collection,"request_id":request_id,
                  "version_id":version_id,"previous":None,"duplicate":True,
                  "observed_identity":asdict(identity),"provenance":provenance,
                  "manifest":[],"observation_manifest":manifest,
                  "archive_forward":archive_forward,
                  "bookmark_on_save":BOOKMARK_ON_SAVE in observation_assets}
            # Use the same durable intent as a duplicate with new evidence.
            with self.db:
                self.db.execute("INSERT INTO requests VALUES (?, ?, ?, ?, 'pending', NULL, ?)",
                                (*args,binding,op))
                self.db.execute("INSERT INTO save_intents VALUES (?, ?)",(op,_json(plan)))
            self._finish(op,plan)
        else:
            with self.db:
                self.db.execute("INSERT INTO requests VALUES (?, ?, ?, ?, 'duplicate', ?, NULL)",
                                (*args,binding,version_id))
                self._observe(*args,version_id,provenance,asdict(identity))
        return self._receipt(actor, collection, request_id)

    def read_observation_artifact(self, actor: Actor, collection: str, request_id: str,
                                  role: str, name: str) -> bytes:
        """Exact observation bytes are private to the request actor and collection."""
        actor.require(collection)
        require_request(self.db,actor.id,collection,request_id)
        row = self.db.execute(
            """SELECT a.path,a.sha256,a.size FROM observation_artifacts a JOIN observations o
               ON (a.actor,a.collection,a.request_id)=(o.actor,o.collection,o.request_id)
               JOIN versions v ON v.id=o.version_id JOIN documents s ON s.id=v.document_id
               WHERE a.actor=? AND a.collection=? AND a.request_id=? AND a.role=? AND a.name=?
                 AND s.visibility='active'""",
            (actor.id, collection, request_id, role, name),
        ).fetchone()
        if row is None:
            raise CoreError("unknown observation artifact")
        return verify(self._path(row["path"]), row["sha256"], row["size"])

    def _adopt_asset(self, collection: str, asset: Artifact, path: str) -> tuple[str,bool]:
        if not legacy_owned_path(storage_key(self.db, collection),path):
            raise Conflict("legacy attachment is outside the adopted collection")
        owners=self.db.execute("""SELECT a.role,a.sha256,a.size,s.collection
            FROM artifacts a JOIN versions v ON v.id=a.version_id JOIN documents s ON s.id=v.document_id
            WHERE a.path=? UNION ALL SELECT role,sha256,size,collection FROM observation_artifacts
            WHERE path=? UNION ALL SELECT 'markdown',sha256,size,collection FROM semantic_note_projections
            WHERE path=?""",(path,path,path)).fetchall()
        if any(r["role"]==MARKDOWN_ROLE or r["collection"]!=collection or
               (r["sha256"],r["size"])!=(asset.digest,len(asset.data)) for r in owners):
            raise Conflict("adopted artifact has conflicting or mutable ownership: "+path)
        verify(self._path(path),asset.digest,len(asset.data))
        return path,True

    def _new_note_path(self, collection: str, kind: str, packet: DocumentPacket, document_id: str,
                       tweet_handle: str | None) -> str:
        directory = note_directory(storage_key(self.db, collection), kind, packet)
        stem = note_stem(packet, kind, tweet_handle)
        for name in note_names(stem, document_id):
            path = directory + "/" + name
            target = self._path(path, create=True)
            if not os.path.lexists(target) and not self.db.execute(
                """SELECT 1 FROM artifacts WHERE path=?
                   UNION ALL SELECT 1 FROM observation_artifacts WHERE path=?
                   UNION ALL SELECT 1 FROM semantic_note_projections WHERE path=?""",
                (path, path, path),
            ).fetchone():
                return path
        raise IntakeBlocked("The Library note location is occupied. Check the vault before saving.")

    def _asset(self, collection: str, kind: str, document_id: str, asset: Artifact, *,
               adoption: bool = False) -> tuple[str, bool]:
        # An in-place adoption must leave the complete legacy reference tree
        # byte-for-byte unchanged, even when evidence has to be recovered
        # from external roots. Its additional closure remains private.
        key = storage_key(self.db, collection)
        directory = asset_directory(key, kind, asset)
        digest, size = asset.digest, len(asset.data)
        path = (f".docsrc/assets/{key}/{artifact_storage_name(asset)}" if adoption
                else f"{directory}/{asset_name(asset)}")
        # Preserve registered originals/attachments of this source, including
        # adopted or earlier native paths. For new sources, share exact bytes
        # within the same document-type directory only.
        reused = self.db.execute("""SELECT DISTINCT a.path, v.document_id FROM artifacts a
            JOIN versions v ON v.id=a.version_id JOIN documents s ON s.id=v.document_id
            WHERE s.collection=? AND a.role<>'markdown' AND a.sha256=? AND a.size=? AND a.media_type=?
            AND (v.document_id=? OR a.path LIKE ?)
            ORDER BY a.path""", (collection, digest, size, asset.media_type, document_id, directory + "/%")).fetchall()
        if not adoption:
            for row in reused:
                candidate = row["path"]
                if row["document_id"] == document_id or str(PurePosixPath(candidate).parent) == directory:
                    if (legacy_owned_path(key, candidate)
                            or native_asset_path(key, candidate, digest)
                            or candidate == f".docsrc/assets/{key}/{artifact_storage_name(asset)}"):
                        path = candidate
                        break
        owners = self.db.execute(
            """SELECT a.role,a.sha256,a.size,s.collection FROM artifacts a
               JOIN versions v ON v.id=a.version_id JOIN documents s ON s.id=v.document_id
               WHERE a.path=? UNION ALL SELECT role,sha256,size,collection FROM observation_artifacts
               WHERE path=? UNION ALL SELECT 'markdown',sha256,size,collection FROM semantic_note_projections
               WHERE path=?""", (path, path, path),
        ).fetchall()
        target = self._path(path, create=True)
        if owners:
            if any(row["role"] == MARKDOWN_ROLE or row["sha256"] != digest or row["size"] != size
                   or row["collection"] != collection for row in owners):
                raise IntegrityError("shared artifact ownership conflicts with its digest")
            verify(target, digest, size)
            return path, True
        if os.path.lexists(target):
            raise IntakeBlocked("A file at the attachment location belongs to no Library record. Check the vault for a sync conflict.")
        return path, False

    def save(self, actor: Actor, request: IntakeRequest, **options) -> Receipt:
        from .io_steps import run_inline
        return run_inline(self._save_steps(actor, request, **options))

    def save_steps(self, actor: Actor, request: IntakeRequest, *, before_commit=None, **options):
        if file_work.current.get() is None:
            return self.save(actor, request, **options)
        return (yield from self._save_steps(actor, request, _suspend=True,
                                            _fence=before_commit, **options))

    def _save_steps(self, actor: Actor, request: IntakeRequest, *, acquisition_binding: str | None = None,
             adoption: AdoptedPaths | None = None, tag_only: bool = False,
             defer_views: bool = False, delivery_enabled: bool = True, capture_at: str | None = None,
             archive_forward: tuple[str,str | None] | None=None,
             replace_status_id: str | None = None,
             _suspend=False, _fence=None, _rendered=None):
        actor.require(request.collection, save=True)
        if request.resave_of is not None and not actor.can_delete:
            raise CoreError("explicit re-save is not authorized")
        if request.admission != AdmissionPolicy.AUTO_SAVE or not isinstance(request.input, DocumentPacket):
            raise CoreError("this slice supports finalized Save packets only")
        self.recover()
        self.require_promotion_fence(request.collection, actor_id=actor.id, request_id=request.request_id)
        packet = request.input
        if replace_status_id is not None:
            if (actor.id != "local-owner" or not actor.can_manage_identity or delivery_enabled
                    or packet.provenance.producer != "firefox-tweet"
                    or packet.identity != DocumentIdentity("tweet_status", replace_status_id)):
                raise CoreError("tweet replacement requires an explicit offline owner import")
        if (tag_only and (packet.provenance.producer != "metadata-reconcile" or adoption is not None
                or packet.observation_assets) or defer_views and not tag_only):
            raise ValueError("invalid metadata-only revision policy")
        content_key = packet_fingerprint(packet)
        adoption_binding=None
        if adoption is not None:
            if (not actor.can_manage_identity or actor.id!="local-owner" or request.collection!="reference" or request.resave_of is not None
                    or acquisition_binding is not None or not packet.provenance.producer.startswith("legacy-ingest-")
                    or not legacy_owned_path(storage_key(self.db, request.collection),adoption.markdown_path)
                    or PurePosixPath(adoption.markdown_path).suffix.lower()!=".md"
                    or not adoption.markdown or packet.observation_assets):
                raise CoreError("in-place adoption requires an authorized local legacy packet")
            if set(adoption.assets)-{(a.role,a.name) for a in packet.assets} or adoption.markdown_path in adoption.assets.values():
                raise Conflict("invalid adopted asset mapping")
            adoption_binding={"markdown_path":adoption.markdown_path,"sha256":sha256(adoption.markdown),
                              "assets":[[role,name,path] for (role,name),path in sorted(adoption.assets.items())]}
        observed_identity = asdict(packet.identity)
        provenance = {
            "producer": packet.provenance.producer,
            "observed_at": packet.provenance.observed_at.isoformat(),
            "detail": packet.provenance.detail,
        }
        binding = fingerprint({"content": content_key, "identity": observed_identity,
                               "observation_assets": [a.manifest() for a in sorted(packet.observation_assets, key=lambda a: (a.role, a.name))],
                               "admission": request.admission.value, "resave_of": request.resave_of,
                               "producer": provenance["producer"], "detail": provenance["detail"],
                               **({"replace_status_id": replace_status_id} if replace_status_id is not None else {}),
                               **({"adoption":adoption_binding} if adoption_binding is not None else {}),
                               **({"delivery_enabled":False} if not delivery_enabled else {})})
        args = (actor.id, request.collection, request.request_id)
        require_request(self.db,*args)
        if self.db.execute("SELECT 1 FROM stage_requests WHERE actor=? AND collection=? AND id=?", args).fetchone() or self.db.execute(
            "SELECT 1 FROM review_requests WHERE actor=? AND collection=? AND id=?", args
        ).fetchone():
            raise Conflict("request ID belongs to a staged or review action")
        acquisition = self.db.execute(
            "SELECT binding FROM acquisition_requests WHERE actor=? AND collection=? AND id=?", args
        ).fetchone()
        if (acquisition is not None and acquisition["binding"] != acquisition_binding
                or acquisition is None and acquisition_binding is not None):
            raise Conflict("request ID belongs to a different intake")
        prior = self.db.execute(
            "SELECT * FROM requests WHERE actor=? AND collection=? AND id=?", args
        ).fetchone()
        if prior:
            if prior["binding"] != binding:
                raise Conflict("request ID already binds different content or policy")
            return self._receipt(actor, request.collection, request.request_id)
        if packet.large_media_override and packet.provenance.producer=="native-tweet-fetch":
            from docsrc.acquisition.tweet import temporary_transcribed_videos
            retained = temporary_transcribed_videos(packet)
            if retained is not packet:
                packet = retained
                content_key = packet_fingerprint(packet)
                provenance["observed_at"] = packet.provenance.observed_at.isoformat()
        if not self.db.execute("SELECT 1 FROM collections WHERE id=?", (request.collection,)).fetchone():
            raise CoreError("unknown collection")
        resave_of=require_identity(self.db,request.collection,packet.identity,resave_of=request.resave_of,capture_at=capture_at)
        source = self._document(request.collection, packet.identity)
        if replace_status_id is not None and (source is None or source["namespace"] != "tweet_status"
                                              or source["external_id"] != replace_status_id):
            raise Conflict("tweet replacement requires an existing canonical status")
        source, tweet_match, match_reason = choose_source(self, request.collection, packet, source)
        if replace_status_id is not None and tweet_match is None:
            raise Conflict("tweet replacement requires identity evidence")
        if adoption is not None and source is not None:
            raise Conflict("in-place adoption cannot replace a registered identity")
        if resave_of is not None and source is not None:
            raise Conflict("explicit re-save requires a new canonical source; existing match needs reconciliation")
        promote_from = None
        alias_to_add = None
        version_id = _rendered[1] if _rendered else uuid4().hex
        op = uuid4().hex
        previous = None
        duplicate = False
        markdown_path = None
        if tag_only:
            if source is None or tweet_match is not None:
                raise Conflict("tag correction requires an existing exact source identity")
            from .representation import read_representation
            old,_,identity,metadata,body=read_representation(self,source["id"],source["current_version_id"])
            if (packet.identity!=identity or packet.markdown!=body or packet.coverage!=old["coverage"]
                    or replace(packet.metadata,tags=metadata.tags,automated_tags=metadata.automated_tags)!=metadata):
                raise Conflict("tag correction may not change source content or unrelated metadata")
            from .semantic_registry import require_unclaimed_sources
            require_unclaimed_sources(self.db,request.collection,{source["id"]})
        from .transient import find as transient_version, reserved_source
        admitted=transient_version(self.db,request.collection,packet) if adoption is None and resave_of is None else None
        if admitted and (source is None or source["id"]==admitted["document_id"]):
            version_id=admitted["version_id"]
        if source:
            document_id = source["id"]
            require_active(self.db,document_id,request.collection)
            canonical = DocumentIdentity(source["namespace"], source["external_id"])
            if tweet_match is not None:
                if packet.identity.namespace == "tweet_status" and canonical.namespace == "tweet_screenshot":
                    # Either the original conservative matcher or a previously
                    # verified explicit alias established this source.
                    promote_from = asdict(canonical)
                    canonical = packet.identity
                    match_reason = match_reason or "previously verified identity alias"
                elif match_reason and packet.identity != canonical:
                    alias_to_add = observed_identity
                packet, tweet_match = combine(self, source, packet, tweet_match,
                                              owner_revision=replace_status_id is not None)
                content_key = packet_fingerprint(packet)
                if admitted and admitted["fingerprint"]!=content_key:
                    version_id=uuid4().hex
            version = self.db.execute(
                "SELECT id FROM versions WHERE document_id=? AND fingerprint=?",
                (document_id, content_key),
            ).fetchone()
            if version:
                if promote_from or alias_to_add:
                    raise IntegrityError("new tweet identity evidence requires a distinct accepted version")
                self._verify_version(version["id"])
                if not packet.observation_assets and not archive_forward:
                    with self.db:
                        self.db.execute(
                            "INSERT INTO requests VALUES (?, ?, ?, ?, 'duplicate', ?, NULL)",
                            (*args, binding, version["id"]),
                        )
                        self._observe(*args, version["id"], provenance, observed_identity)
                    return self._receipt(actor, request.collection, request.request_id)
                # Reuse the accepted content revision but publish new exact
                # observation evidence through the very same save intent.
                duplicate = True
                version_id = version["id"]
                base = ""
            else:
                current = source["current_version_id"]
                from .semantic_notes import restore_current
                projected=restore_current(self,request.collection,document_id,current)
                self._verify_version(current)
                old = self.db.execute(
                    "SELECT * FROM artifacts WHERE version_id=? AND role='markdown'", (current,)
                ).fetchone()
                base = str(PurePosixPath(old["path"]).parent)
                markdown_path = old["path"]
                previous = {"version_id": current, "projected": projected, "path": old["path"], "sha256": old["sha256"],
                            "size": old["size"], "history": f"{base}/.version-{current}.md",
                            "displaced": f"{base}/.replace-{op}.md"}
                for name in ("history", "displaced"):
                    if os.path.lexists(self._path(previous[name])):
                        raise IntakeBlocked("The Library version history location is occupied. Check the vault for a sync conflict.")
        else:
            reserved=reserved_source(self.db,request.collection,packet.identity) if resave_of is None else None
            document_id = reserved[0] if reserved else (_rendered[0] if _rendered else uuid4().hex)
            canonical = packet.identity
            kind = classify_packet(packet, canonical.namespace)
            markdown_path = adoption.markdown_path if adoption is not None else self._new_note_path(
                request.collection, kind, packet, document_id, tweet_match.get("author_key") if tweet_match else None)
            base = str(PurePosixPath(markdown_path).parent)
            if adoption is not None:
                markdown_path=adoption.markdown_path
                base=str(PurePosixPath(markdown_path).parent)
                if self.db.execute("SELECT 1 FROM artifacts WHERE path=? UNION ALL SELECT 1 FROM observation_artifacts WHERE path=? UNION ALL SELECT 1 FROM semantic_note_projections WHERE path=?",
                                   (markdown_path,markdown_path,markdown_path)).fetchone():
                    raise Conflict("legacy canonical note already has an owner")
                verify(self._path(markdown_path),sha256(adoption.markdown),len(adoption.markdown))
        kind = classify_packet(packet, canonical.namespace)
        if source and (duplicate or packet.provenance.producer == "metadata-reconcile"):
            kind = self.db.execute("SELECT kind FROM versions WHERE id=?",
                                   (version_id if duplicate else source["current_version_id"],)).fetchone()["kind"]
        if archive_forward:
            from .delivery import check_archive_forward
            check_archive_forward(self.db,request.collection,version_id,archive_forward[1])

        if not duplicate:
            from .author_views import check_inventory
            check_inventory(self,request.collection)
        manifest: list[dict[str, Any]] = []
        observation_manifest: list[dict[str, Any]] = []
        contents: list[bytes | None] = []

        # A tag-only correction has the same logical body and exact assets.
        # Reuse the prior manifest, not a different same-digest path from history.
        prior_assets = {(a["role"],a["name"]):a for a in self._artifacts(previous["version_id"])
                        if a["role"]!=MARKDOWN_ROLE} if tag_only and previous else {}
        if tag_only and not duplicate and set(prior_assets)!={(a.role,a.name) for a in packet.assets}:
            raise IntegrityError("tag correction changed the accepted asset set")

        def prepare(assets: tuple[Artifact, ...], entries: list[dict[str, Any]]) -> None:
            for asset in sorted(assets, key=lambda a: (a.role, a.name)):
                existing=adoption.assets.get((asset.role,asset.name)) if adoption is not None else None
                if tag_only and previous:
                    old=prior_assets[(asset.role,asset.name)]
                    if (old["sha256"],old["size"],old["media_type"])!=(asset.digest,len(asset.data),asset.media_type):
                        raise IntegrityError("tag correction changed accepted asset bytes")
                    path,reused=old["path"],True
                else:
                    path,reused=(self._adopt_asset(request.collection,asset,existing) if existing is not None
                                 else self._asset(request.collection,kind,document_id,asset,adoption=adoption is not None))
                entries.append({"role": asset.role, "name": asset.name, "media_type": asset.media_type,
                                "path": path, "relative_to_note": posixpath.relpath(path, base or "."),
                                "sha256": asset.digest, "size": len(asset.data),
                                **({"adopt_existing":True} if existing is not None else {})})
                contents.append(None if reused else asset.data)

        if not duplicate:
            prepare(packet.assets, manifest)
            markdown = adoption.markdown if adoption is not None else _note(packet, canonical, document_id, version_id, manifest)
            if _rendered:
                if (document_id, version_id, markdown) != _rendered:
                    raise Conflict("document changed during note preparation")
                markdown = _rendered[2]
            elif _suspend and (len(markdown) >= file_work.BULK or previous and previous["size"] >= file_work.BULK):
                # Only now are the final document IDs and relative links
                # known. Re-plan after the worker returns, before any intent.
                # A replacement must keep its numbered recovery copy until
                # the intent is committed, even after the new note is visible.
                yield from file_work.prepare(self, markdown, roles=("private", "library"))
                if previous and previous["size"] >= file_work.BULK:
                    yield from file_work.prepare(self, roles=("library",), reads=[
                        (self._path(previous["path"]), previous["sha256"], previous["size"])])
                if _fence is not None:
                    _fence()
                return (yield from self._save_steps(actor, request, acquisition_binding=acquisition_binding,
                    replace_status_id=replace_status_id,
                    adoption=adoption, tag_only=tag_only, defer_views=defer_views, delivery_enabled=delivery_enabled,
                    capture_at=capture_at, archive_forward=archive_forward,
                    _rendered=(document_id, version_id, markdown)))
            manifest.append({"role": MARKDOWN_ROLE, "name": "document.md", "media_type": "text/markdown",
                             "path": markdown_path, "sha256": sha256(markdown),
                             "size": len(markdown), **({"adopt_existing":True} if adoption is not None else {})})
            contents.append(None if adoption is not None else markdown)
        prepare(tuple(asset for asset in packet.observation_assets if asset != BOOKMARK_ON_SAVE), observation_manifest)
        work = self.installation.work / op
        work.mkdir(mode=0o700)
        fsync_dir(work.parent)
        for index, (entry, content) in enumerate(zip([*manifest, *observation_manifest], contents, strict=True)):
            target = self._path(entry["path"], create=True)
            if entry["role"] == MARKDOWN_ROLE and previous is None and os.path.lexists(target) and not entry.get("adopt_existing"):
                raise IntakeBlocked("The Library note location is occupied. Check the vault before saving.")
            if entry.get("adopt_existing"):
                verify(target,entry["sha256"],entry["size"])
            if content is not None:
                write_new(work / str(index), content)
        from .delivery import tweet_thread
        plan = {
            "tweet_thread": tweet_thread(packet),
            "actor": actor.id, "collection": request.collection, "request_id": request.request_id,
            "document_id": document_id, "version_id": version_id, "identity": asdict(canonical),
            "observed_identity": observed_identity, "previous": previous,
            "fingerprint": content_key, "metadata": packet.metadata.record(), "coverage": packet.coverage, "kind": kind,
            "provenance": provenance, "accepted_at": datetime.now(timezone.utc).isoformat(),
            "manifest": manifest, "observation_manifest": observation_manifest, "duplicate": duplicate,
            "tweet_match": tweet_match, "promote_from": promote_from,
            "alias_to_add": alias_to_add, "match_reason": match_reason, "resave_of": resave_of,
            "tag_only": tag_only, "defer_views": defer_views, "delivery_enabled": delivery_enabled,
            "archive_forward": archive_forward,
            "bookmark_on_save": BOOKMARK_ON_SAVE in packet.observation_assets,
        }
        with self.db:
            self.db.execute("INSERT INTO requests VALUES (?, ?, ?, ?, 'pending', NULL, ?)",
                            (*args, binding, op))
            self.db.execute("INSERT INTO save_intents VALUES (?, ?)", (op, _json(plan)))
        self._finish(op, plan)
        return self._receipt(actor, request.collection, request.request_id)

    def _archive_previous(self, old: dict[str, Any]) -> None:
        current, history, displaced = (self._path(old[k]) for k in ("path", "history", "displaced"))
        digest, size = old["sha256"], old["size"]
        # Retain an independent exact snapshot, never a hard link to a mutable note.
        # History is adjacent to the current note so its relative asset links survive.
        if not os.path.lexists(history):
            if os.path.lexists(displaced):
                raise IntegrityError("replacement lost its historical snapshot")
            data = verify(current, digest, size)
            write_new(history, data)
        verify(history, digest, size)
        if not os.path.lexists(displaced):
            verify(current, digest, size)
            # Move the original inode aside instead of overwriting it. If an
            # external edit races this transition, preserve the moved bytes.
            os.rename(current, displaced)
            file_work.moved(current, displaced)
            fsync_dir(current.parent)
        try:
            verify(displaced, digest, size)
        except IntegrityError as exc:
            raise IntegrityError(f"replacement blocked by changed prior note; preserved at {old['displaced']}") from exc

    def _finish(self, op: str, plan: dict[str, Any]) -> None:
        from .author_views import invalidate, refresh_enabled
        if not plan["duplicate"] and plan["previous"] is not None:
            invalidate(self,plan["collection"],document_id=plan["document_id"])
        work = self.installation.work / op
        checked_dir(work)
        previous = plan["previous"]
        accepted_markdown = None
        for index, entry in enumerate([*plan["manifest"], *plan["observation_manifest"]]):
            target = self._path(entry["path"], create=True)
            if entry["role"] == MARKDOWN_ROLE and previous:
                # Validate prepared replacement before displacing the current file.
                verify(work / str(index), entry["sha256"], entry["size"])
                self._archive_previous(previous)
            if entry.get("adopt_existing"):
                # A legacy file is never created or replaced by adoption
                # recovery. A vanished or modified original blocks recovery.
                if not legacy_owned_path(storage_key(self.db, plan["collection"]),entry["path"]):
                    raise IntegrityError("invalid adopted file in durable save intent")
                verify(target,entry["sha256"],entry["size"])
            elif not os.path.lexists(target):
                prepared = verify(work / str(index), entry["sha256"], entry["size"])
                try:
                    batch = file_work.current.get()
                    if (entry["role"] == MARKDOWN_ROLE or batch is None or
                            not batch.publish_work(work / str(index), target, prepared)):
                        write_new(target, prepared)
                except FileExistsError:
                    pass
            verified = verify(target, entry["sha256"], entry["size"])
            if entry["role"] == MARKDOWN_ROLE:
                accepted_markdown = verified
            fsync_dir(target.parent)
        projection = None
        if not plan["duplicate"]:
            if accepted_markdown is None:
                raise IntegrityError("new version has no verified canonical Markdown")
            tweet = plan["tweet_match"]
            if tweet is None:
                tweet = self.db.execute("SELECT author_key FROM tweet_match_index WHERE document_id=?",
                                        (plan["document_id"],)).fetchone()
            from .author_aliases import load_rules
            rules=load_rules(self.installation.state,plan["collection"]) if plan["identity"]["namespace"]=="tweet_screenshot" else None
            projection = make_projection(plan["document_id"], plan["version_id"], plan["kind"],
                                         plan["metadata"], accepted_markdown,
                                         tweet_handle=tweet["author_key"] if tweet else None,author_rules=rules)
        args = (plan["actor"], plan["collection"], plan["request_id"])
        archive_forward=plan.get("archive_forward")
        released=False
        with self.db:
            if not plan["duplicate"]:
                if previous:
                    changed = self.db.execute(
                        """UPDATE artifacts SET path=? WHERE version_id=? AND role='markdown'
                           AND path=? AND sha256=? AND size=?""",
                        (previous["history"], previous["version_id"], previous["path"],
                         previous["sha256"], previous["size"]),
                    ).rowcount
                    if changed != 1:
                        raise IntegrityError("prior manifest no longer matches replacement intent")
                    self.db.execute("INSERT INTO replacement_cleanup VALUES (?, ?, ?, ?)",
                                    (op, previous["displaced"], previous["sha256"], previous["size"]))
                else:
                    self.db.execute("INSERT INTO documents (id,collection,namespace,external_id) VALUES (?, ?, ?, ?)",
                                    (plan["document_id"], plan["collection"], plan["identity"]["namespace"],
                                     plan["identity"]["external_id"]))
                if plan["promote_from"]:
                    previous_identity = plan["promote_from"]
                    # The existing source ID/path wins. Provider-native status
                    # becomes its canonical identity, retaining the provisional alias.
                    self.db.execute("DELETE FROM document_aliases WHERE collection=? AND namespace=? AND external_id=? AND document_id=?",
                                    (plan["collection"], plan["identity"]["namespace"], plan["identity"]["external_id"],
                                     plan["document_id"]))
                    changed = self.db.execute(
                        """UPDATE documents SET namespace=?,external_id=? WHERE id=? AND collection=?
                           AND namespace=? AND external_id=?""",
                        (plan["identity"]["namespace"], plan["identity"]["external_id"], plan["document_id"],
                         plan["collection"], previous_identity["namespace"], previous_identity["external_id"]),
                    ).rowcount
                    if changed != 1:
                        raise IntegrityError("tweet identity promotion no longer matches its intent")
                    self.db.execute("INSERT INTO document_aliases VALUES (?, ?, ?, ?, ?, ?, ?)",
                                    (plan["collection"], previous_identity["namespace"], previous_identity["external_id"],
                                     plan["document_id"], "native-tweet-matcher", plan["match_reason"], plan["accepted_at"]))
                if plan["alias_to_add"]:
                    alias = plan["alias_to_add"]
                    self.db.execute("INSERT INTO document_aliases VALUES (?, ?, ?, ?, ?, ?, ?)",
                                    (plan["collection"], alias["namespace"], alias["external_id"],
                                     plan["document_id"], "native-tweet-matcher", plan["match_reason"], plan["accepted_at"]))
                if plan["tweet_match"] is not None:
                    match = plan["tweet_match"]
                    from .linked_articles import index_post
                    index_post(self.db,plan["collection"],match.get("status_id"),match.get("text"))
                    self.db.execute(
                        """INSERT INTO tweet_match_index VALUES (?, ?, ?, ?, ?, ?)
                           ON CONFLICT(document_id) DO UPDATE SET status_id=excluded.status_id,
                           author_key=excluded.author_key,timestamp_minute=excluded.timestamp_minute,
                           timestamp_date=excluded.timestamp_date,text=excluded.text""",
                        (plan["document_id"], match.get("status_id"), match.get("author_key") or "",
                         match.get("timestamp_minute"), match.get("timestamp_date"), match.get("text") or ""),
                    )
                self.db.execute("INSERT INTO versions(id,document_id,fingerprint,metadata,coverage,accepted_at,kind) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                (plan["version_id"], plan["document_id"], plan["fingerprint"],
                                 _json(plan["metadata"]), plan["coverage"], plan["accepted_at"], plan["kind"]))
                for entry in plan["manifest"]:
                    self.db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?)",
                                    (plan["version_id"], entry["role"], entry["name"], entry["media_type"],
                                     entry["path"], entry["sha256"], entry["size"]))
                if previous:
                    from .semantic_registry import advance_revision
                    changed=advance_revision(self.db,plan["collection"],plan["document_id"],
                        previous["version_id"],plan["version_id"],tag_only=plan.get("tag_only",False),
                        notice_cleanup=plan.get("notice_cleanup",False))
                else:
                    changed = self.db.execute(
                        """UPDATE documents SET current_version_id=? WHERE id=? AND current_version_id IS ?""",
                        (plan["version_id"], plan["document_id"], previous["version_id"] if previous else None),
                    ).rowcount
                if changed != 1:
                    raise IntegrityError("source no longer matches save intent")
                write_projection(self.db, projection)
                from .delivery import register_accepted
                from .admission_classifier import archive_delivery_policy, accepted_assessment
                allowed,wait=archive_delivery_policy(self.db,plan["collection"],plan["actor"],plan["request_id"],
                    require_explicit=plan["provenance"]["producer"]=="firefox-tweet")
                allowed=allowed and plan.get("delivery_enabled",True)
                # A metadata-only correction is not new source delivery consent.
                if previous and plan["provenance"]["producer"]=="metadata-reconcile" and self.db.execute(
                        "SELECT 1 FROM admission_delivery_blocks WHERE collection=? AND version_id=?",
                        (plan["collection"],previous["version_id"])).fetchone():
                    allowed=False
                from .source_directory import delivery_source_profile
                assessment=accepted_assessment(self.db,plan["collection"],plan["actor"],plan["request_id"],
                                               plan["metadata"],plan["provenance"]["observed_at"])
                profile=delivery_source_profile(self.db,plan["collection"],plan["actor"],plan["request_id"],assessment=assessment)
                if plan.get("tweet_thread"):
                    assessment.setdefault("extensions", {})["tweet_thread/v1"] = plan["tweet_thread"]
                if profile:
                    assessment.setdefault("extensions",{})["source_profile/v1"]=profile
                if archive_forward:
                    allowed=wait=True
                    if archive_forward[1] is not None:
                        assessment["_user_context"]=archive_forward[1]
                register_accepted(self,plan["collection"],plan["document_id"],plan["version_id"],
                                  previous["version_id"] if previous else None,plan["accepted_at"],delivery_enabled=allowed,
                                  wait=wait and not plan.get("tag_only",False),
                                  assessment=assessment)
                if plan["resave_of"] is not None:
                    digest=identity_digest(DocumentIdentity(**plan["identity"]))
                    changed=self.db.execute("""DELETE FROM suppressed_identities
                        WHERE collection=? AND digest=? AND deleted_document_id=?""",
                        (plan["collection"],digest,plan["resave_of"])).rowcount
                    if changed!=1:
                        raise IntegrityError("re-save suppression fence changed")
                    self.db.execute("""DELETE FROM suppressed_acquisitions WHERE collection=? AND deleted_document_id=?
                        AND cache_key IN (SELECT cache_key FROM acquisition_requests WHERE actor=? AND collection=? AND id=?)""",
                        (plan["collection"],plan["resave_of"],*args))
            if archive_forward:
                from .delivery import record_archive_forward
                record_archive_forward(self.db,*args,archive_forward[0],plan["version_id"],duplicate=plan["duplicate"])
            changed = self.db.execute(
                """UPDATE requests SET status=?,version_id=?
                   WHERE actor=? AND collection=? AND id=? AND status='pending' AND operation_id=?""",
                ("duplicate" if plan["duplicate"] else "saved", plan["version_id"], *args, op),
            ).rowcount
            if changed != 1:
                raise IntegrityError("save intent no longer owns its request")
            self._observe(*args, plan["version_id"], plan["provenance"], plan["observed_identity"])
            for entry in plan["observation_manifest"]:
                self.db.execute("INSERT INTO observation_artifacts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                (*args, entry["role"], entry["name"], entry["media_type"], entry["path"],
                                 entry["sha256"], entry["size"]))
            if plan.get("bookmark_on_save"):
                document = self.db.execute("SELECT document_id FROM versions WHERE id=?", (plan["version_id"],)).fetchone()
                mark_bookmark(self.db, plan["collection"], document["document_id"])
            if (not plan["duplicate"] and plan["actor"].startswith("archive-")
                    and plan["observed_identity"]["namespace"]=="tweet_status"):
                from .staging import Staging
                released=Staging(self).release_archived_tweet(plan["collection"],DocumentIdentity(**plan["observed_identity"]),
                    plan["observation_manifest"],plan["fingerprint"])
            self.db.execute("DELETE FROM save_intents WHERE id=?", (op,))
        if released:
            Staging(self)._cleanup()
        self._cleanup(op)
        if (previous and previous.get("projected") and not plan.get("tag_only")
                and not plan.get("notice_cleanup") and self.db.execute(
                    "SELECT 1 FROM semantic_classifications WHERE collection=? AND document_id=?",
                    (plan["collection"],plan["document_id"])).fetchone()):
            # The accepted revision is durable. Restore only the presentation
            # that the owner had already published, without calling a model.
            from .semantic_notes import republish_revision
            republish_revision(self,plan["collection"],plan["document_id"],plan["version_id"])
        if not plan["duplicate"] and not plan.get("defer_views"):
            refresh_enabled(self,plan["collection"])

    def _cleanup(self, op: str) -> None:
        row = self.db.execute("SELECT * FROM replacement_cleanup WHERE operation_id=?", (op,)).fetchone()
        if row:
            displaced = self._path(row["path"])
            if os.path.lexists(displaced):
                try:
                    file_work.check(displaced, row["sha256"], row["size"])
                except IntegrityError as exc:
                    raise IntegrityError(f"edited replacement bytes preserved at {row['path']}") from exc
                displaced.unlink()
                fsync_dir(displaced.parent)
            with self.db:
                self.db.execute("DELETE FROM replacement_cleanup WHERE operation_id=?", (op,))
        work = self.installation.work / op
        if os.path.lexists(work):
            checked_dir(work)
            shutil.rmtree(work)
            fsync_dir(work.parent)
        with self.db:
            self.db.execute("UPDATE requests SET operation_id=NULL WHERE operation_id=? AND status IN ('saved','duplicate')", (op,))

    def recover(self) -> None:
        from .semantic_notes import recover as recover_semantic_notes
        recover_semantic_notes(self)
        from .deletion import recover_deletions
        recover_deletions(self)
        from docsrc.connectors.scheduler import recover_batches
        recover_batches(self)
        for row in self.db.execute("SELECT id,plan FROM save_intents ORDER BY id").fetchall():
            self._finish(row["id"], json.loads(row["plan"]))
        for row in self.db.execute(
            "SELECT actor,operation_id FROM requests WHERE status IN ('saved','duplicate') AND operation_id IS NOT NULL"
        ).fetchall():
            if row["actor"].startswith("archive-"):
                # Publication may have committed just before private cleanup.
                from .staging import Staging
                Staging(self)._cleanup()
            self._cleanup(row["operation_id"])

    def list(self, actor: Actor, collection: str = "reference") -> list[dict[str, Any]]:
        actor.require(collection)
        rows = self.db.execute(
            """SELECT s.id AS document_id, s.namespace, s.external_id, v.id AS version_id,
                      v.coverage,v.metadata,v.accepted_at,a.path AS markdown_path,a.sha256 AS markdown_sha256,
                      coalesce(p.path,a.path) AS visible_markdown_path
               FROM documents s JOIN versions v ON s.current_version_id=v.id
               JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
               LEFT JOIN semantic_note_projections p ON (p.collection,p.document_id,p.version_id)=(s.collection,s.id,v.id)
               WHERE s.collection=? AND s.visibility='active' ORDER BY v.accepted_at DESC, s.id LIMIT 1000""", (collection,)
        )
        return [{**dict(row), "metadata": json.loads(row["metadata"])} for row in rows]

    def versions(self, actor: Actor, document_id: str, collection: str = "reference") -> list[dict[str, Any]]:
        actor.require(collection)
        rows = self.db.execute(
            """SELECT v.id AS version_id,v.coverage,v.metadata,v.accepted_at,
                      (s.current_version_id=v.id) AS is_current,
                      a.path AS markdown_path,a.sha256 AS markdown_sha256,
                      coalesce(p.path,a.path) AS visible_markdown_path
               FROM documents s JOIN versions v ON v.document_id=s.id
               JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
               LEFT JOIN semantic_note_projections p ON (p.collection,p.document_id,p.version_id)=(s.collection,s.id,v.id)
               WHERE s.collection=? AND s.id=? AND s.visibility='active' ORDER BY v.accepted_at DESC,v.id""",
            (collection, document_id),
        ).fetchall()
        if not rows:
            raise CoreError("unknown source")
        return [{**dict(row), "metadata": json.loads(row["metadata"]),
                 "is_current": bool(row["is_current"])} for row in rows]

    def _artifact(self, actor: Actor, document_id: str, version_id: str | None,
                  role: str, name: str, collection: str) -> sqlite3.Row:
        actor.require(collection)
        row = self.db.execute(
            """SELECT a.path,a.sha256,a.size,a.media_type FROM documents s JOIN versions v ON v.document_id=s.id
               JOIN artifacts a ON a.version_id=v.id
               WHERE s.collection=? AND s.id=? AND s.visibility='active' AND v.id=COALESCE(?,s.current_version_id)
                 AND a.role=? AND a.name=?""", (collection, document_id, version_id, role, name)
        ).fetchone()
        if row is None:
            raise CoreError("unknown source, version or artifact")
        return row

    def read_artifact(self, actor: Actor, document_id: str, version_id: str | None,
                      role: str, name: str, collection: str = "reference") -> bytes:
        if role==TEMPORARY_VIDEO_ROLE:
            actor.require(collection)
            row=self.db.execute("""SELECT a.path,a.sha256,a.size FROM documents s JOIN versions v ON v.document_id=s.id
                JOIN observations o ON o.collection=s.collection AND o.version_id=v.id
                JOIN observation_artifacts a ON (a.actor,a.collection,a.request_id)=(o.actor,o.collection,o.request_id)
                WHERE s.collection=? AND s.id=? AND s.visibility='active' AND v.id=COALESCE(?,s.current_version_id)
                AND a.role=? AND a.name=? LIMIT 1""",(collection,document_id,version_id,role,name)).fetchone()
            if row is None:
                raise CoreError("Temporary video is no longer available. Open the original X post.")
        else:
            row=self._artifact(actor,document_id,version_id,role,name,collection)
        return verify(self._path(row["path"]), row["sha256"], row["size"])

    def temporary_videos(self, actor: Actor, collection: str, version_ids: tuple[str,...]) -> dict[str,list[str]]:
        actor.require(collection)
        if not version_ids:
            return {}
        placeholders=",".join("?" for _ in version_ids)
        videos={}
        for row in self.db.execute(f"""SELECT DISTINCT o.version_id,a.name FROM observations o
            JOIN observation_artifacts a USING (actor,collection,request_id)
            WHERE o.collection=? AND a.role=? AND o.version_id IN ({placeholders}) ORDER BY a.name""",
            (collection,TEMPORARY_VIDEO_ROLE,*version_ids)):
            videos.setdefault(row["version_id"],[]).append(row["name"])
        return videos

    def saved_images(self, actor: Actor, collection: str,
                     version_ids: tuple[str, ...]) -> dict[str, list[dict[str, str]]]:
        from docsrc.acquisition.tweet import BROWSER_IMAGES

        actor.require(collection)
        if not version_ids:
            return {}
        images: dict[str,list[dict[str,str]]]={}
        seen=set()
        types=tuple(sorted(BROWSER_IMAGES))
        versions=",".join("?" for _ in version_ids)
        formats=",".join("?" for _ in types)
        for row in self.db.execute(f"""SELECT a.version_id,a.role,a.name,a.sha256,a.path,md.path AS note_path,
                   s.namespace,v.kind
            FROM artifacts a JOIN versions v ON v.id=a.version_id JOIN documents s ON s.id=v.document_id
            JOIN artifacts md ON md.version_id=v.id AND md.role='markdown'
            WHERE s.collection=? AND s.visibility='active' AND a.version_id IN ({versions})
              AND a.media_type IN ({formats}) AND a.size BETWEEN 1 AND ?
            ORDER BY a.version_id,a.role,a.name""",
            (collection,*version_ids,*types,artifact_limit() or MAX_ARTIFACT_BYTES)):
            key=(row["version_id"],row["sha256"])
            if key in seen:
                continue
            seen.add(key)
            image={"role":row["role"],"name":row["name"]}
            # Bind standard Markdown image embeds only to this version's own media.
            if row["role"]=="media" and row["namespace"] in ("browser_snapshot","tweet_status"):
                image["inline_src"]=quote(posixpath.relpath(row["path"],posixpath.dirname(row["note_path"])),safe="/.-_~")
            images.setdefault(row["version_id"],[]).append(image)
        return images

    def read_image(self, actor: Actor, document_id: str, version_id: str, role: str,
                   name: str, collection: str = "reference") -> tuple[str, bytes]:
        from docsrc.acquisition.tweet import BROWSER_IMAGES, browser_image_type

        row=self._artifact(actor,document_id,version_id,role,name,collection)
        if row["media_type"] not in BROWSER_IMAGES or not 0<row["size"]<=(artifact_limit() or MAX_ARTIFACT_BYTES):
            raise ValueError("artifact is not available as a saved image preview")
        data=verify(self._path(row["path"]),row["sha256"],row["size"])
        # Serve the verified raster type. An artifact's declared type alone
        # never authorizes inline rendering.
        return browser_image_type(data),data

    def read_markdown(self, actor: Actor, document_id: str, collection: str = "reference",
                      *, version_id: str | None = None) -> bytes:
        return self.read_artifact(actor, document_id, version_id, MARKDOWN_ROLE, "document.md", collection)
