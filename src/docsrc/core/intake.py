"""Common acquisition entry point; reservation and caching use the one registry."""
from __future__ import annotations

from .commands import Actor, Conflict, CoreError, IntakeRequest, Receipt, MultiReceipt, StageReceipt
from .library import Library
from . import file_work
from .io_steps import IO, run_inline
from .models import AcquisitionRequest, AdmissionPolicy, DocumentPacket, DocumentIdentity, fingerprint
from .retention import require_request, require_cache, require_identity, require_active
from subprocess import TimeoutExpired
from docsrc.acquisition.dispatch import MULTI_PROFILES, uses_model_cache, acquisition_cache_key, produce, request_fingerprint, validate_request
from .acquisition_group import cached_plan, create_group_steps, finish_group_steps, group_row
from docsrc.acquisition.network import failure_detail
from docsrc.acquisition.progress import with_progress


def acquire(library: Library, actor: Actor, command: IntakeRequest) -> Receipt | MultiReceipt | StageReceipt:
    return run_inline(acquire_steps(library,actor,command))


def acquire_steps(library: Library, actor: Actor, command: IntakeRequest, *, before_commit=None, tweet_transport=None,
                  allow_staged_revisions: bool=False, allow_stage_eviction: bool=True,
                  capture_at: str | None=None, progress=None,
                  connector_generation: str | None=None, archive_forward: tuple[str,str | None] | None=None):
    """Reserve on the writer, produce outside it, and revalidate before admission."""
    if command.admission in {AdmissionPolicy.STAGE, AdmissionPolicy.CLASSIFY}:
        from .staging import Staging
        return (yield from Staging(library).stage_steps(actor,command,allow_eviction=allow_stage_eviction,
            reject_saved=command.admission==AdmissionPolicy.STAGE and not allow_staged_revisions))
    if isinstance(command.input,DocumentPacket):
        actor.require(command.collection, save=True)
        library.require_promotion_fence(command.collection, actor_id=actor.id, request_id=command.request_id)
        yield from file_work.prepare_save(library, command.collection, command.input)
        yield from file_work.prepare_receipt(library, actor.id, command.collection, command.request_id)
        if before_commit is not None:
            before_commit()
        return (yield from library.save_steps(actor,command,capture_at=capture_at,
            archive_forward=archive_forward,before_commit=before_commit))
    actor.require(command.collection, save=True)
    if command.resave_of is not None and not actor.can_delete:
        raise CoreError("explicit re-save is not authorized")
    if command.admission != AdmissionPolicy.AUTO_SAVE or not isinstance(command.input, AcquisitionRequest):
        raise CoreError("acquisition requires an authorized Save request")
    library.recover()
    library.require_promotion_fence(command.collection)
    request = command.input
    if request.vision_model is not None and not actor.can_use_hosted_vision:
        raise CoreError("hosted vision is not authorized for this actor")
    yield from file_work.prepare(library, request, roles=())
    profile = validate_request(request)
    multiple = profile in MULTI_PROFILES
    if archive_forward and multiple:
        raise ValueError("Save & forward capture requires a single document")
    if multiple:
        capture_at=None
    key = request_fingerprint(request, profile)
    binding = fingerprint({"input": key, "admission": command.admission.value,
                           "reprocess": request.reprocess, "relative_path": request.relative_path,
                           "resave_of": command.resave_of})
    args = (actor.id, command.collection, command.request_id)
    db = library.db
    # Model discovery may provision or hash gigabytes of weights. Check
    # replay and suppression before that work, then repeat the checks on
    # resumption because another intake may have committed in the meantime.
    model_bound = uses_model_cache(request,profile)
    prepared = False
    while True:
        require_request(db,*args)
        if db.execute("SELECT 1 FROM stage_requests WHERE actor=? AND collection=? AND id=?", args).fetchone() or db.execute(
            "SELECT 1 FROM review_requests WHERE actor=? AND collection=? AND id=?", args
        ).fetchone():
            raise Conflict("request ID belongs to a staged or review action")
        prior = db.execute(
            "SELECT * FROM acquisition_requests WHERE actor=? AND collection=? AND id=?", args
        ).fetchone()
        result = db.execute(
            "SELECT version_id FROM requests WHERE actor=? AND collection=? AND id=?", args
        ).fetchone()
        if prior:
            if prior["parent_id"] is not None:
                raise Conflict("request ID is reserved for an acquisition output")
            if prior["binding"] != binding:
                raise Conflict("request ID already binds different acquisition input")
            if result:
                yield from file_work.prepare_receipt(library, *args)
                return library.receipt(actor, command.collection, command.request_id)
            if group_row(library, actor, command) is not None:
                yield from file_work.prepare_receipt(library, *args)
                return (yield from finish_group_steps(library, actor, command))
            if prior["vision_attempted"]:
                raise CoreError("prior hosted vision attempt has no prepared result; use a new request ID to explicitly authorize another call")
        elif result:
            raise Conflict("request ID already binds a supplied packet")
        from docsrc.acquisition.identity_hint import acquisition_identity
        hint = acquisition_identity(request)
        existing = None
        resaving = False
        if command.resave_of is not None and (multiple or hint is None):
            raise CoreError("explicit re-save requires a single known identity or finalized packet")
        if hint is not None:
            resaving=require_identity(db,command.collection,hint,resave_of=command.resave_of,capture_at=capture_at) is not None
            existing = library._document(command.collection,hint)
            if existing is not None:
                require_active(db,existing["id"],command.collection)
        if prepared:
            break
        if not model_bound:
            cache_key = acquisition_cache_key(request, profile)
            break
        cache_key = yield IO(lambda: acquisition_cache_key(request,profile),connector_generation=connector_generation)
        prepared = True
        library.require_promotion_fence(command.collection)
    deleted_cache=require_cache(db,command.collection,cache_key,resave_of=command.resave_of,capture_at=capture_at)
    if prior and prior["cache_key"] != cache_key:
        raise Conflict("configured acquisition processor changed; use a new request ID")
    if prior is None:
        if not db.execute("SELECT 1 FROM collections WHERE id=?", (command.collection,)).fetchone():
            raise CoreError("unknown collection")
        with db:
            db.execute("INSERT INTO acquisition_requests(actor,collection,id,binding,cache_key,relative_path) VALUES (?, ?, ?, ?, ?, ?)",
                       (*args, binding, cache_key, request.relative_path))
    # Exact local inputs and native tweet/video IDs are reused by default.
    # Ordinary mutable website URLs continue to retrieve on a new request.
    if multiple and cache_key is not None and not request.reprocess:
        group_cache = cached_plan(library, command.collection, cache_key)
        if group_cache is not None:
            for item in group_cache:
                yield from file_work.prepare_version(library, item["cached_version"])
            if before_commit is not None:
                before_commit()
            return (yield from create_group_steps(library, actor, command, binding, cached=group_cache))
    if not multiple and cache_key is not None and not request.reprocess and not (resaving or deleted_cache):
        cached = db.execute(
            """SELECT r.version_id,o.observed_namespace,o.observed_external_id
               FROM acquisition_requests a
               JOIN requests r ON (r.actor,r.collection,r.id)=(a.actor,a.collection,a.id)
               JOIN observations o ON (o.actor,o.collection,o.request_id)=(a.actor,a.collection,a.id)
               JOIN versions v ON v.id=r.version_id
               WHERE a.collection=? AND a.cache_key=? AND r.status IN ('saved','duplicate')
               AND (? IS NULL OR EXISTS (SELECT 1 FROM artifacts WHERE version_id=v.id AND role='caption'))
               ORDER BY v.accepted_at DESC, v.id LIMIT 1""", (command.collection, cache_key,request.tweet_caption_language),
        ).fetchone()
        if cached:
            yield from file_work.prepare_version(library, cached["version_id"])
            yield from file_work.prepare_save(library, command.collection, tuple(a.data for a in request.observation_assets))
            if before_commit is not None:
                before_commit()
            return library.reuse_acquisition(actor, command.collection, command.request_id, binding,
                                             cached["version_id"], DocumentIdentity(cached["observed_namespace"],
                                                                                cached["observed_external_id"]),
                                             observation_assets=request.observation_assets,archive_forward=archive_forward)
    # A legacy-adopted native identity is already saved, even though it
    # predates the acquisition cache. Reuse the verified current version
    # for default same-identity retrieval only; explicit processing options
    # and reprocess requests continue through the native producer.
    if (existing is not None and not multiple and not request.reprocess
            and not (resaving or deleted_cache) and hint.namespace=="tweet_status"
            and not request.tags and not request.evidence and request.tweet_media=="all" and request.tweet_caption_language is None
            and request.tweet_thread and request.tweet_image_max_bytes==25*1024*1024
            and request.tweet_video_max_bytes==25*1024*1024 and request.vision_model is None
            and db.execute("SELECT 1 FROM artifacts WHERE version_id=? AND role='legacy_representation'",
                           (existing["current_version_id"],)).fetchone()):
        yield from file_work.prepare_version(library, existing["current_version_id"])
        if before_commit is not None:
            before_commit()
        return library.reuse_acquisition(actor,command.collection,command.request_id,binding,
                                         existing["current_version_id"],hint,observation_assets=request.observation_assets,
                                         archive_forward=archive_forward)
    if request.vision_model is not None:
        with db:
            db.execute("UPDATE acquisition_requests SET vision_attempted=1 WHERE actor=? AND collection=? AND id=?", args)
    if progress:
        progress("acquiring")
    def retrieve():
        return produce(request, installation_state=library.installation.state,
                       **({"tweet_transport":tweet_transport} if profile=="tweet" and tweet_transport is not None else {}))
    try:
        packet = yield IO(lambda: with_progress(retrieve, progress),connector_generation=connector_generation)
        if model_bound:
            final_cache_key = yield IO(lambda: acquisition_cache_key(request,profile),connector_generation=connector_generation)
    except (OSError, TimeoutExpired) as exc:
        # Reservation exists, but no save command has started. Retrying the
        # identical request is safe; this is an acquisition failure, not an
        # uncertain library write.
        raise CoreError(f"retrieval or extraction I/O failed before save: {failure_detail(exc)}") from exc
    # The producer has no registry access. Other local writes may have
    # committed during retrieval, so never rely on its pre-I/O snapshot.
    yield from file_work.prepare_save(library, command.collection, packet, group=multiple)
    yield from file_work.prepare_receipt(library, *args)
    if progress:
        progress("saving")
    if before_commit is not None:
        before_commit()
    library.require_promotion_fence(command.collection)
    require_request(db,*args)
    require_cache(db,command.collection,cache_key,resave_of=command.resave_of,capture_at=capture_at)
    reservation=db.execute("SELECT binding,cache_key FROM acquisition_requests WHERE actor=? AND collection=? AND id=?",args).fetchone()
    if reservation is None or reservation["binding"]!=binding or reservation["cache_key"]!=cache_key:
        raise Conflict("acquisition reservation changed during retrieval")
    if hint is not None:
        require_identity(db,command.collection,hint,resave_of=command.resave_of,capture_at=capture_at)
    # An overlapping replay can commit while this request is off the writer.
    # The acquisition reservation identifies the exact input, even if the
    # provider supplied different bytes to the two attempts.
    completed=db.execute("SELECT status FROM requests WHERE actor=? AND collection=? AND id=?",args).fetchone()
    if completed:
        if completed["status"]=="pending":
            library.recover()
        return library.receipt(actor,command.collection,command.request_id)
    if multiple and group_row(library,actor,command) is not None:
        library.recover()
        return (yield from finish_group_steps(library,actor,command))
    if profile in {"audio", "video"} and final_cache_key != cache_key:
        raise CoreError("configured transcription processor changed before save")
    if profile == "youtube" and request.youtube_audio_fallback:
        if cache_key is not None and final_cache_key != cache_key:
            raise CoreError("configured transcription processor changed before save")
        if cache_key is None and final_cache_key is not None:
            # The explicitly approved first-use download happened during the
            # fallback. Bind the acquired output to the installed model.
            require_cache(db, command.collection, final_cache_key, resave_of=command.resave_of,capture_at=capture_at)
            with db:
                db.execute("UPDATE acquisition_requests SET cache_key=? WHERE actor=? AND collection=? AND id=?",
                           (final_cache_key, *args))
    if isinstance(packet, tuple):
        if not multiple:
            raise CoreError("unexpected multi-document result")
        return (yield from create_group_steps(library, actor, command, binding, packets=packet))
    if multiple:
        raise CoreError("expected multi-document acquisition result")
    return (yield from library.save_steps(actor,
        IntakeRequest(command.request_id, command.collection, command.admission, packet,command.resave_of),
        acquisition_binding=binding,capture_at=capture_at,archive_forward=archive_forward,before_commit=before_commit))
