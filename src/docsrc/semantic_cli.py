"""Local indexing command orchestration; hosted requests never hold the writer lock."""
from __future__ import annotations

from dataclasses import asdict
from functools import partial
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from .core.commands import CoreError, Conflict
from .core.filesystem import read_regular
from .core.semantic_provider import MAX_RESPONSE, decode_json, infer, key_for, ProviderError
from .core.semantic_pipeline import SYSTEM, infer_classification
from .core.semantic_registry import SemanticRegistry


def configure(parser, filters) -> None:
    actions = parser.add_subparsers(dest="index_action", required=True)
    actions.add_parser("status")
    preflight=actions.add_parser("preflight",help="locally check selected notes and publication prerequisites; no model calls")
    filters(preflight)
    preflight.add_argument("--max-input-tokens",type=int,default=40000)
    reset=actions.add_parser("reset",help="preview or explicitly reset selected current classifications or partial sections")
    filters(reset)
    reset.add_argument("--source-id",dest="document_id",action="append",default=[],help="exact source ID; repeatable")
    reset.add_argument("--all",action="store_true",help="select all indexed sources in the collection")
    reset.add_argument("--limit",type=int,default=128,help="maximum sources per confirmed reset (1–1000)")
    reset.add_argument("--confirm",help="digest from the matching dry-run reset plan")
    check = actions.add_parser("check", help="one synthetic provider request; no registry or corpus access")
    check.add_argument("--model", default="codex")
    check.add_argument("--allow-hosted", action="store_true", required=True)
    actions.add_parser("topics")
    review_mode=actions.add_parser("review-mode",help="set collection topic-review policy")
    review_mode.add_argument("mode",choices=("automatic","review-new","review-all"))
    review_mode.add_argument("--revision",type=int,required=True)
    reviews=actions.add_parser("reviews",help="inspect pending or all indexed documents")
    reviews.add_argument("--all",action="store_true")
    reviews.add_argument("--query",default="")
    reviews.add_argument("--limit",type=int,default=20)
    reviews.add_argument("--offset",type=int,default=0)
    listing=actions.add_parser("dossiers",help="list cached synthesis provenance and freshness")
    listing.add_argument("--limit",type=int,default=100)
    listing.add_argument("--offset",type=int,default=0)
    dossier=actions.add_parser("dossier",help="generate or reuse an exact-source-set thematic synthesis")
    prep_dossier=actions.add_parser("prepare-dossier",help="claim a bounded dossier model job")
    for p in (dossier,prep_dossier):
        p.add_argument("topic")
        p.add_argument("--author",help="exact author key or handle; otherwise collection-wide")
        p.add_argument("--model",required=True)
        p.add_argument("--max-input-tokens",type=int,default=100000)
        p.add_argument("--max-output-tokens",type=int,default=8192)
    dossier.add_argument("--allow-hosted",required=True,action="store_true")
    finish_dossier=actions.add_parser("complete-dossier",help="validate and cache a dossier synthesis")
    finish_dossier.add_argument("job_id")
    finish_dossier.add_argument("--expect-installation",required=True)
    finish_dossier.add_argument("--response",type=Path,required=True)
    scheduled=actions.add_parser("schedule",help="configure a paused automatic indexing schedule")
    filters(scheduled)
    scheduled.add_argument("--all",action="store_true",help="explicitly include all accepted sources")
    scheduled.add_argument("--revision",type=int,default=0)
    scheduled.add_argument("--model",required=True)
    scheduled.add_argument("--interval",type=int,default=60,help="seconds between batches")
    scheduled.add_argument("--max-input-tokens",type=int,default=40000)
    scheduled.add_argument("--max-output-tokens",type=int,default=16384)
    scheduled.add_argument("--max-documents",type=int,default=64)
    scheduled.add_argument("--max-batches-per-day",type=int,default=10)
    for name in ("pause","resume"):
        control=actions.add_parser(name,help=name+" automatic semantic indexing")
        control.add_argument("--revision",required=True,type=int)
        if name=="resume":
            control.add_argument("--allow-hosted",required=True,action="store_true")
    actions.add_parser("proposals",help="inspect pending taxonomy merge proposals")
    consolidate=actions.add_parser("consolidate",help="propose equivalent topic merges; no source text sent")
    prep_tax=actions.add_parser("prepare-consolidation",help="claim a bounded taxonomy-only model job")
    for p in (consolidate,prep_tax):
        p.add_argument("--model",required=True)
        p.add_argument("--max-input-tokens",type=int,default=40000)
    consolidate.add_argument("--allow-hosted",action="store_true",required=True)
    consolidate.add_argument("--max-output-tokens",type=int,default=16384)
    finish_tax=actions.add_parser("complete-consolidation",help="validate and store a taxonomy merge proposal")
    finish_tax.add_argument("job_id")
    finish_tax.add_argument("--expect-installation",required=True)
    finish_tax.add_argument("--response",type=Path,required=True)
    for name in ("apply-taxonomy","discard-proposal"):
        action=actions.add_parser(name)
        action.add_argument("proposal_id")
        action.add_argument("--confirm",required=True)
    run = actions.add_parser("run", help="explicitly authorize bounded hosted indexing batches")
    prep = actions.add_parser("prepare", help="claim a local batch for a separate trusted inference worker")
    for p in (run, prep):
        filters(p)
        p.add_argument("--model", required=True)
        p.add_argument("--max-input-tokens", type=int, default=40000)
        p.add_argument("--max-documents", type=int, default=64)
    prep.add_argument("--expect-installation")
    run.add_argument("--allow-hosted", action="store_true", required=True)
    run.add_argument("--max-batches", type=int, default=1)
    run.add_argument("--max-output-tokens", type=int, default=16384)
    finish = actions.add_parser("complete", help="commit a prepared batch's local JSON result")
    fail = actions.add_parser("fail", help="settle an unsuccessful or interrupted batch")
    cancel = actions.add_parser("cancel", help="explicitly cancel an uncertain batch")
    for p in (finish, fail, cancel):
        p.add_argument("job_id")
        p.add_argument("--expect-installation", required=True)
    finish.add_argument("--response", type=Path, required=True)
    fail.add_argument("--code", choices=("provider_error", "invalid_response", "budget_exceeded", "interrupted"), required=True)
    fail.add_argument("--diagnostic",help="allowlisted local diagnostic JSON; no raw provider output")
    pub = actions.add_parser("publish", help="publish or retry already indexed native Obsidian metadata")
    pub.add_argument("--limit", type=int, default=128)
    pub.add_argument("--expect-installation")


def execute(library, actor, args, selection):
    from .core import semantic_pipeline as pipeline
    collection = args.collection
    reg = SemanticRegistry(library.db)
    action = args.index_action
    if action == "status":
        from .core.semantic_diagnostics import recent_jobs,recent_contract
        recent=recent_jobs(library,actor,collection)
        return {"installation_id": library.installation.id, "collection": collection, **reg.status(actor, collection),
                "recent_jobs":recent,"recent_contract":recent_contract(recent)}
    if action == "preflight":
        return pipeline.preflight(library,actor,collection,selection(args),max_input_tokens=args.max_input_tokens)
    from .core import semantic_review as review
    if action == "reset":
        return review.reset_indexing(library,actor,collection,selection(args),document_ids=tuple(args.document_id),
                                     all_sources=args.all,limit=args.limit,confirm=args.confirm)
    if action == "topics":
        return review.topics(library,actor,collection)
    if action == "review-mode":
        return review.configure(library,actor,collection,args.revision,args.mode)
    if action == "reviews":
        return review.documents(library,actor,collection,pending=not args.all,query=args.query,
                                limit=args.limit,offset=args.offset)
    from .core import semantic_dossiers as dossiers
    if action=="dossiers":
        return dossiers.status(library,actor,collection,limit=args.limit,offset=args.offset)
    if action=="prepare-dossier":
        return dossiers.prepare(library,actor,collection,args.topic,args.author,args.model,
            max_input_tokens=args.max_input_tokens,max_output_tokens=args.max_output_tokens)
    from .core import semantic_schedule as schedule
    if action=="schedule":
        return schedule.configure(library.db,actor,collection,args.revision,selection(args),args.model,
            all_sources=args.all,interval_seconds=args.interval,max_input_tokens=args.max_input_tokens,
            max_output_tokens=args.max_output_tokens,max_documents=args.max_documents,
            max_batches_per_day=args.max_batches_per_day)
    if action in {"pause","resume"}:
        return schedule.control(library.db,actor,collection,args.revision,installation_state=library.installation.state,enable=action=="resume",
                                allow_hosted=getattr(args,"allow_hosted",False))
    from .core import semantic_consolidation as consolidation
    if action=="proposals":
        return consolidation.proposals(library,actor,collection)
    if action=="prepare-consolidation":
        return consolidation.prepare(library,actor,collection,args.model,max_input_tokens=args.max_input_tokens)
    if action in {"apply-taxonomy","discard-proposal"}:
        return consolidation.apply(library,actor,collection,args.proposal_id,args.confirm,discard=action=="discard-proposal")
    expected = getattr(args, "expect_installation", None)
    if expected is not None and expected != library.installation.id:
        raise Conflict("semantic worker installation changed")
    if action == "prepare":
        return pipeline.prepare(library, actor, collection, selection(args), args.model,
                                max_input_tokens=args.max_input_tokens, max_documents=args.max_documents)
    if action in {"complete","complete-consolidation","complete-dossier"}:
        envelope = decode_json(read_regular(args.response.expanduser().absolute(), MAX_RESPONSE + 65536))
        if action=="complete-dossier":
            return dossiers.complete(library,actor,collection,args.job_id,envelope)
        if action=="complete-consolidation":
            return consolidation.complete(library,actor,collection,args.job_id,envelope)
        return pipeline.complete(library, actor, collection, args.job_id, envelope)
    if action == "fail":
        from .core import semantic_diagnostics as diagnostics
        detail=diagnostics.sanitize(decode_json(args.diagnostic)) if args.diagnostic else {}
        reg.fail(actor, collection, args.job_id, args.code)
        diagnostics.record(library,collection,args.job_id,detail)
        return {"state": "failed", "job_id": args.job_id,"error_code":args.code,**detail}
    if action == "cancel":
        reg.cancel(actor, collection, args.job_id)
        return {"state": "cancelled", "job_id": args.job_id}
    if action == "publish":
        return pipeline.publish_pending(library, actor, collection, limit=args.limit)
    raise CoreError("run hosted indexing from the invoking CLI, not the service writer")


def _invoke(state: Path, collection: str | None, argv: list[str]) -> dict:
    cmd = [sys.executable, "-m", "docsrc", "--installation", str(state)]
    if collection is not None:
        cmd += ["--collection", collection]
    result = subprocess.run([*cmd, "index", *argv], capture_output=True, check=False)
    if result.returncode:
        # The child may have committed a durable claim; do not retry on an
        # uncertain socket result or expose its output/source material.
        raise CoreError("semantic writer command failed or outcome uncertain; inspect doc index status")
    value = decode_json(result.stdout)
    if not isinstance(value, dict):
        raise CoreError("unexpected semantic writer response")
    return value


def run(args, *, invoke=_invoke, provider=infer_classification) -> dict:
    """Explicit bounded operation, usable while doc serve owns the registry.

    Each child is an ordinary local CLI command; it uses the existing owner
    socket if the service is running. The parent holds no registry connection
    or writer lock during inference. No automatically retried hosted calls.
    """
    if not args.allow_hosted or args.destination is not None:
        raise CoreError("hosted indexing requires explicit local owner consent")
    if not 1 <= args.max_batches <= 100 or not 1024 <= args.max_output_tokens <= 16384:
        raise ValueError("invalid indexing run limits")
    state = args.installation.expanduser().absolute()
    key_for(args.model,state)
    if provider is infer_classification:
        provider=partial(infer_classification,provider=partial(infer,installation_state=state))
    collection = args.collection
    selection = []
    for name in ("author", "tag", "kind"):
        for value in getattr(args, name):
            selection.extend(["--" + name, value])
    for name in ("since", "until"):
        if value := getattr(args, name):
            selection.extend(["--" + name, value])
    prepared_args = ["prepare", "--model", args.model, "--max-input-tokens", str(args.max_input_tokens),
                     "--max-documents", str(args.max_documents), *selection]
    batches = []
    pinned = None
    oversized = []
    for _ in range(args.max_batches):
        # A previous paid batch may have committed but not published. Never
        # spend another call until that local work can complete.
        status = invoke(state,collection,["status"])
        if pinned is not None and status["installation_id"]!=pinned:
            raise Conflict("installation changed during semantic run")
        pinned,collection=status["installation_id"],status["collection"]
        if status["running_job"] is not None:
            raise Conflict("settle running semantic batch before starting another")
        pending=status["pending_publication"]
        while pending:
            publication=invoke(state,collection,["publish","--expect-installation",pinned,"--limit","128"])
            if publication["failures"] or publication["pending"]>=pending:
                return {"collection":collection,"batches":batches,"error_code":"publication_failed",
                        "publication":publication,"oversized":oversized}
            pending=publication["pending"]
        prepared = invoke(state, collection, prepared_args + (["--expect-installation", pinned] if pinned else []))
        if pinned is not None and prepared["installation_id"] != pinned:
            raise Conflict("installation changed during semantic run")
        pinned = prepared["installation_id"]
        collection = prepared["collection"]
        oversized = prepared["oversized"]
        batch = prepared["batch"]
        if batch is None:
            return {"collection": collection, "batches": batches, "oversized": oversized,
                    "scan_limited": prepared["scan_limited"], "more_possible": prepared["scan_limited"] or bool(oversized)}
        job_id = batch["id"]
        fence = ["--expect-installation", pinned]
        try:
            result = provider(args.model, SYSTEM, prepared["payload"], max_output_tokens=args.max_output_tokens)
        except ProviderError as exc:
            detail=exc.detail() or ProviderError("inference failed",detail_code="provider_internal_error").detail()
            invoke(state, collection, ["fail", job_id, *fence, "--code", "provider_error","--diagnostic",json.dumps(detail)])
            return {"collection": collection, "batches": batches, "failed_job": job_id,
                    "error_code": "provider_error", "oversized": oversized, **detail}
        # A private local file prevents corpus output from appearing in argv,
        # shell history, service logs or the library. No data is uploaded here.
        with tempfile.TemporaryDirectory(prefix="docsrc-semantic-") as folder:
            path = Path(folder) / "result.json"
            path.write_text(json.dumps(asdict(result), ensure_ascii=False, allow_nan=False), encoding="utf-8")
            path.chmod(0o600)
            completion = invoke(state, collection, ["complete", job_id, *fence, "--response", str(path)])
        batches.append(completion)
        if completion["state"] != "succeeded":
            return {"collection": collection, "batches": batches, "failed_job": job_id,
                    "error_code": completion["error_code"], "oversized": oversized,
                    **{k:v for k,v in completion.items() if k.startswith("diagnostic_")}}
        if completion["indexed"] == 0:
            # A section is not a completed source. Never publish partial tags.
            continue
        publication = invoke(state, collection, ["publish", *fence, "--limit", str(args.max_documents)])
        completion["publication"] = publication
        if publication["failures"]:
            return {"collection": collection, "batches": batches, "error_code": "publication_failed",
                    "oversized": oversized}
    return {"collection": collection, "batches": batches, "oversized": oversized, "more_possible": True}


def run_consolidation(args, *, invoke=_invoke, provider=infer) -> dict:
    """Make a single explicitly authorized taxonomy-only request outside writer ownership."""
    from .core.semantic_consolidation import SYSTEM as CONSOLIDATION_SYSTEM
    if not args.allow_hosted or args.destination is not None:
        raise CoreError("hosted consolidation requires explicit local owner consent")
    if not 1024<=args.max_output_tokens<=16384:
        raise ValueError("invalid consolidation output token budget")
    state=args.installation.expanduser().absolute()
    key_for(args.model,state)
    if provider is infer:
        provider=partial(infer,installation_state=state)
    prepared=invoke(state,args.collection,["prepare-consolidation","--model",args.model,
        "--max-input-tokens",str(args.max_input_tokens)])
    if prepared["job_id"] is None:
        return prepared
    collection=prepared["collection"]
    job_id=prepared["job_id"]
    fence=["--expect-installation",prepared["installation_id"]]
    try:
        result=provider(args.model,CONSOLIDATION_SYSTEM,prepared["payload"],
                        max_output_tokens=args.max_output_tokens)
    except ProviderError as exc:
        detail=exc.detail() or ProviderError("inference failed",detail_code="provider_internal_error").detail()
        invoke(state,collection,["fail",job_id,*fence,"--code","provider_error","--diagnostic",json.dumps(detail)])
        return {"state":"failed","job_id":job_id,"error_code":"provider_error",**detail}
    with tempfile.TemporaryDirectory(prefix="docsrc-consolidation-") as folder:
        path=Path(folder)/"result.json"
        path.write_text(json.dumps(asdict(result),ensure_ascii=False,allow_nan=False),encoding="utf-8")
        path.chmod(0o600)
        return invoke(state,collection,["complete-consolidation",job_id,*fence,"--response",str(path)])


def run_dossier(args, *, invoke=_invoke, provider=infer) -> dict:
    """A cache hit is entirely local; a miss authorizes one bounded hosted call."""
    from .core.semantic_dossiers import SYSTEM as DOSSIER_SYSTEM
    if not args.allow_hosted or args.destination is not None:
        raise CoreError("dossier generation requires explicit local owner consent")
    state=args.installation.expanduser().absolute()
    command=["prepare-dossier",args.topic,"--model",args.model,
             "--max-input-tokens",str(args.max_input_tokens),"--max-output-tokens",str(args.max_output_tokens)]
    if args.author is not None:
        command.extend(["--author",args.author])
    prepared=invoke(state,args.collection,command)
    if prepared["state"]=="cached":
        return prepared
    collection=prepared["collection"]
    job_id=prepared["job_id"]
    fence=["--expect-installation",prepared["installation_id"]]
    try:
        key_for(args.model,state)
        if provider is infer:
            provider=partial(infer,installation_state=state)
        result=provider(args.model,DOSSIER_SYSTEM,prepared["payload"],max_output_tokens=args.max_output_tokens)
    except CoreError as exc:
        detail=exc.detail() if isinstance(exc,ProviderError) else ProviderError("configuration unavailable",detail_code="provider_configuration").detail()
        invoke(state,collection,["fail",job_id,*fence,"--code","provider_error","--diagnostic",json.dumps(detail)])
        return {"state":"failed","job_id":job_id,"error_code":"provider_error",**detail}
    with tempfile.TemporaryDirectory(prefix="docsrc-dossier-") as folder:
        path=Path(folder)/"result.json"
        path.write_text(json.dumps(asdict(result),ensure_ascii=False,allow_nan=False),encoding="utf-8")
        path.chmod(0o600)
        return invoke(state,collection,["complete-dossier",job_id,*fence,"--response",str(path)])


def run_check(args, *, provider=infer) -> dict:
    """Explicit synthetic probe, independent of the installation."""
    if not args.allow_hosted or args.destination is not None or args.collection is not None:
        raise CoreError("provider check requires local consent and selects no collection")
    try:
        if provider is infer:
            provider=partial(infer,installation_state=args.installation.expanduser().absolute())
        result=provider(args.model, 'Return only the JSON object {"ok":true}. Do not use tools.',
                        {"fixture":"synthetic provider check"}, max_output_tokens=4096,
                        output_schema={"type":"object","properties":{"ok":{"type":"boolean"}},
                                       "required":["ok"],"additionalProperties":False})
        if result.response != {"ok":True}:
            return {"state":"failed","error_code":"invalid_response"}
        return {"state":"ok","model":args.model,"input_tokens":result.input_tokens,
                "output_tokens":result.output_tokens,"cost":result.cost}
    except ProviderError as exc:
        return {"state":"failed","error_code":"provider_error",**exc.detail()}
