# PYTHON_ARGCOMPLETE_OK
"""Thin command adapter for offline or service-owned shared-core execution."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import logging
import os
import re
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from .acquisition.batch import discover, file_request, load_url_lists
from .acquisition.dispatch import IMPLEMENTED, UnsupportedProfile, produce, url_profile
from . import completion
from .core.intake import acquire_steps
from .core.io_steps import IO, run_inline
from .core.collections import (
    collection_names, create_collection, local_collection_actor, local_installation_actor,
    rename_collection, select_collection,
)
from .core.commands import Actor, CoreError, IntegrityError, IntakeRequest, ReviewCommand, WriterActive, wire_document_fields
from .core.staging import Staging
from .core.deletion import plan_delete, delete_steps, prepare_delete, withdraw, withdrawn
from .core.installation import RegistryVersionMismatch, local_defaults, platform_state, initialize, open_installation, open_read_snapshot
from .core.library import Library
from .core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentIdentity, fingerprint
from .core.filesystem import read_regular
from .acquisition.transcripts import MAX_CAPTION_BYTES
from .acquisition.providers import canonical_publication_url
from .core.catalog import Catalog, Selection, FILTER_KINDS
from .core.metadata import parse_cli_tags, explicit_import_roots, source_relpath_for_import, effective_source_tags, build_path_tag_trie, tags_from_relpath
from .core.metadata_edit import MetadataEdit, correct_metadata_steps
from .export.service import ExportOptions, prepare_export, commit_checkpoint


def filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--author",action="append",default=[],help="exact author name or handle; repeatable OR").completer = completion.authors
    parser.add_argument("--tag",action="append",default=[],help="tag or ancestor tag; repeatable AND").completer = completion.tags
    parser.add_argument("--kind",action="append",choices=FILTER_KINDS,default=[])
    parser.add_argument("--since",help="inclusive date or year/month")
    parser.add_argument("--until",help="inclusive date or year/month")


def selection(args: argparse.Namespace) -> Selection:
    return Selection(tuple(args.author),tuple(parse_cli_tags(args.tag)),tuple(args.kind),args.since,args.until,
                     tuple(getattr(args,"topic",())))


def parser(parser_type=argparse.ArgumentParser) -> argparse.ArgumentParser:
    p = parser_type(prog="doc")
    from .version import PrintVersion
    p.add_argument("-V", "--version", action=PrintVersion, default=argparse.SUPPRESS,
                   help="show installed package version and exact Git revision when available")
    p.add_argument("--installation", type=Path, help="private state directory, overriding environment and saved defaults").completer = completion.directories
    p.add_argument("--destination", help="named remote capture or research destination; never falls back to the local registry").completer = completion.destinations
    p.add_argument("--collection", help="domain collection; otherwise use the Library working directory, saved default or sole collection").completer = completion.collections
    commands = p.add_subparsers(dest="command", required=True)
    sources = commands.add_parser("sources", help="organize monitored source identities")
    source_actions = sources.add_subparsers(dest="source_action", required=True)
    source_actions.add_parser("list", help="list source identities and monitored endpoints")
    source_delete = source_actions.add_parser("delete", help="delete a source after removing its connector endpoints")
    source_delete.add_argument("id")
    source_delete.add_argument("--revision", required=True, type=int)
    source_delete.add_argument("--confirm", required=True, metavar="ID", help="repeat the source ID to confirm deletion")
    source_edit = source_actions.add_parser("edit", help="replace a source's name, kind, aliases and categories")
    source_edit.add_argument("id")
    source_edit.add_argument("--revision", required=True, type=int)
    source_edit.add_argument("--name", required=True)
    source_edit.add_argument("--kind", required=True, choices=("unknown","person","publication","organization","search"))
    source_edit.add_argument("--alias", action="append", default=[], help="repeat; omitted clears aliases")
    source_edit.add_argument("--category", action="append", default=[], help="repeat; omitted clears categories")
    source_edit.add_argument("--monitoring-reason",help="replace the shared reason; omitted preserves it")
    rename_category = source_actions.add_parser("rename-category",help="rename a category throughout the collection")
    rename_category.add_argument("old_name")
    rename_category.add_argument("new_name")
    rename_category.add_argument("--revision",required=True,help="category revision digest from sources list")
    source_merge = source_actions.add_parser("merge", help="keep target identity; combine endpoints, aliases and categories")
    source_merge.add_argument("target_id")
    source_merge.add_argument("other_id")
    source_merge.add_argument("--target-revision", required=True, type=int)
    source_merge.add_argument("--other-revision", required=True, type=int)
    source_separate = source_actions.add_parser("separate", help="move an endpoint into a new source")
    source_separate.add_argument("id")
    source_separate.add_argument("--revision", required=True, type=int)
    source_separate.add_argument("platform", choices=("twitter","youtube","rss","substack","pubmed","reddit"))
    source_separate.add_argument("locator")
    from . import semantic_cli
    semantic_cli.configure(commands.add_parser("index", help="semantic indexing and native Obsidian tags"), filters)
    model = commands.add_parser("model", help="prepare the default local Whisper model")
    model_actions = model.add_subparsers(dest="model_action", required=True)
    prepare_model = model_actions.add_parser("prepare", help="download pinned Whisper weights to the private user cache")
    prepare_model.add_argument("--yes", action="store_true", help="authorize the approximately 1.61 GB model download without prompting")
    from .core.corpus_audit import configure as configure_corpus_audit
    configure_corpus_audit(commands.add_parser("corpus-audit", help="read-only full reference tree snapshots and integrity comparison"))
    backup = commands.add_parser("backup", help="save a verified registry checkpoint or manage Git Library sharing")
    backup.add_argument("--checkpoint-dir",type=Path,help="private checkpoint directory outside the vault (required with transient delivery state)")
    backup_actions = backup.add_subparsers(dest="backup_action")
    from .core.git_backup import DEFAULT_MINUTES
    git = backup_actions.add_parser("git", help="publish active Library notes over SSH while the service runs")
    actions = git.add_subparsers(dest="git_action",required=True)
    actions.add_parser("status",help="show this installation's Git destinations and recent outcomes")
    for name in ("configure","remove","check"):
        action = actions.add_parser(name,help={"configure":"enable or update a destination",
            "remove":"stop publishing without changing remote history","check":"queue an immediate service check"}[name])
        scope = action.add_mutually_exclusive_group(required=True)
        scope.add_argument("--vault",action="store_true",help="all collections, including future ones")
        scope.add_argument("--library",action="store_true",help="the selected collection")
        scope.add_argument("--author",help="exact author key in the selected collection").completer = completion.authors
        scope.add_argument("--query",help="Library search in the selected collection")
        if name=="configure":
            action.add_argument("--remote",required=True,help="dedicated empty Git SSH repository, e.g. git@host:owner/repo.git")
            action.add_argument("--interval-minutes",type=int,default=DEFAULT_MINUTES,help="1–1440 (default %(default)s)")
    backup_verify = backup_actions.add_parser("verify", help="verify a saved checkpoint against its corpus without a live registry")
    backup_restore = backup_actions.add_parser("restore", help="restore a verified checkpoint into a new private installation")
    for action in (backup_verify,backup_restore):
        action.add_argument("--vault",type=Path,required=True)
        action.add_argument("--private-state",type=Path,help="separate backup containing required private staging and transient payloads")
        action.add_argument("--checkpoint-dir",type=Path,help="private checkpoint directory outside the vault")
    backup_restore.add_argument("--confirm",required=True,metavar="CHECKPOINT_DIGEST")
    upgrade = commands.add_parser("migrate", help="offline explicit upgrade of an existing registry schema")
    upgrade_mode = upgrade.add_mutually_exclusive_group(required=True)
    upgrade_mode.add_argument("--plan", action="store_true", help="inspect the upgrade without applying it (optional)")
    upgrade_mode.add_argument("--apply", action="store_true", help="validate, back up and upgrade in one offline operation")
    migration = commands.add_parser("migrate-legacy",help="offline non-destructive migration of legacy ingest-source vault")
    migration.add_argument("--vault",type=Path,required=True)
    migration.add_argument("--db",type=Path,help="explicit legacy SQLite snapshot; default VAULT/reference/.ingest/index.sqlite")
    migration.add_argument("--raw-root",action="append",default=[],metavar="NAME=PATH")
    mode=migration.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan",action="store_true",help="read-only dry-run inventory and digest")
    mode.add_argument("--apply",action="store_true",help="import through normal durable Save with --confirm")
    migration.add_argument("--confirm",metavar="PLAN_DIGEST")
    migration.add_argument("--normalize-paths",action="store_true",help="prepare or apply explicit legacy Markdown filename cleanup before adoption")
    migration.add_argument("--in-place",action="store_true",help="register existing files at their exact vault paths (library must be the vault root)")
    migration.add_argument("--cleanup-plan",type=Path,help="approved path cleanup plan to compare an earlier baseline against")
    migration.add_argument("--audit-dir",type=Path,help="external report directory; for --normalize-paths, create on plan and reuse on apply")
    migration.add_argument("--baseline",type=Path,help="earlier complete reference snapshot; require an exact match before applying")
    migration.add_argument("--allow-partial",action="store_true",help="explicitly skip unresolved legacy records (copy import only)")
    migration.add_argument("--reconcile-stale",action="store_true",help="in-place adoption: retain notes with missing originals, archive deleted-note rows, preserve separate representations of one original")
    migration.add_argument("--stage-failed",action="store_true",help="stage valid unmatched failed inputs without retrieving or extracting")
    migration.add_argument("--vision-model",help="explicit model chain for staged screenshot/clipping retries")
    embed = commands.add_parser("tweet-embed", help="Obsidian tweet preview, Save or Stage through shared core")
    embed.add_argument("url")
    embed.add_argument("--action",choices=("preview","save","stage"),default="preview")
    embed.add_argument("--request-id")
    embed.add_argument("--expect-installation")
    embed.add_argument("--media",choices=("none","images","all"),default="all")
    embed.add_argument("--vault",type=Path)
    embed.add_argument("--note")
    config = commands.add_parser("config", help="manage local defaults and collection source preferences")
    config_actions = config.add_subparsers(dest="config_action", required=True)
    config_actions.add_parser("use", help="remember this existing installation and optional --collection ID or name")
    config_actions.add_parser("defaults", help="show saved local defaults and configuration path")
    config_actions.add_parser("clear-defaults", help="forget saved defaults without changing any installation")
    config_actions.add_parser("show")
    setting = config_actions.add_parser("set")
    setting.add_argument("key", choices=("vision-model","author-model","youtube-audio-fallback","keep-failed"))
    setting.add_argument("value")
    import_root = config_actions.add_parser("root",help="register a named external input directory")
    import_root.add_argument("name")
    import_root.add_argument("path",type=Path).completer=completion.directories
    remove_root = config_actions.add_parser("remove-root")
    remove_root.add_argument("name")
    shell = commands.add_parser("completion", help="print shell registration for tab completion")
    shell.add_argument("shell", choices=("zsh", "bash"))
    destinations = commands.add_parser("destinations",help="manage named remote capture or research destinations")
    destination_actions = destinations.add_subparsers(dest="destination_action",required=True)
    destination_actions.add_parser("list")
    connect = destination_actions.add_parser("connect")
    connect.add_argument("name")
    connect.add_argument("origin")
    connect.add_argument("--allow-lan",action="store_true",help="explicitly trust unencrypted HTTP to a private LAN origin")
    connect.add_argument("--token-env",help="environment variable containing a scoped destination token")
    connect.add_argument("--read-only",action="store_true",help="connect a research reader credential instead of a capture credential")
    connect.add_argument("--replace",action="store_true",help="explicitly replace an existing verified destination")
    remove = destination_actions.add_parser("remove")
    remove.add_argument("name").completer = completion.destinations
    receipt = commands.add_parser("capture-status",help="check a remote capture receipt")
    receipt.add_argument("capture_id")
    commands.add_parser("retry-remote",help="reconcile or replay the exact pending remote capture")
    discard = commands.add_parser("discard-remote",help="discard the local pending copy only")
    discard.add_argument("--confirm",required=True,metavar="REQUEST_UUID")
    collections = commands.add_parser("collections", help="manage domain collections (trusted local operator)")
    collection_actions = collections.add_subparsers(dest="collection_action", required=True)
    collection_actions.add_parser("list")
    create = collection_actions.add_parser("create")
    create.add_argument("collection_id")
    rename = collection_actions.add_parser("rename", help="set a collection's display name")
    rename.add_argument("display_name")
    split = collection_actions.add_parser("split", help="prepare a standalone copy of selected documents for transfer")
    split.add_argument("target", type=Path, nargs="?", help="new parent folder to create with library/ and state/ inside").completer = completion.directories
    split.add_argument("--no-native", action="store_true", help="exclude documents that originated in Docsrc")
    split.add_argument("--include-legacy", action="store_true", help="include all legacy documents")
    split.add_argument("--include-legacy-author", action="append", default=[], metavar="AUTHOR_KEY",
                       help="add legacy documents by this exact author identity")
    split.add_argument("--new-name", metavar="DISPLAY_NAME", help="display name for the copy (required for a new server split)")
    split.add_argument("--server-transfer", action="store_true",
                       help="prepare a UUID collection and transfer bundle in the installation's private workspace")
    split.add_argument("--vault-folder", help="server folder under library/ (defaults to the collection name as a folder name)")
    split.add_argument("--workspace", metavar="WORKSPACE_ID", help="server-transfer preparation ID from the preview")
    split_mode = split.add_mutually_exclusive_group(required=True)
    split_mode.add_argument("--plan", action="store_true", help="preview selection without creating files")
    split_mode.add_argument("--confirm", metavar="SELECTION_DIGEST", help="create the reviewed selection while Docsrc is stopped")
    transfer = commands.add_parser("transfer", help="offline verified collection host transfer")
    transfer_actions = transfer.add_subparsers(dest="transfer_action", required=True)
    transfer_actions.add_parser("plan")
    bundle = transfer_actions.add_parser("export")
    bundle.add_argument("bundle",type=Path).completer = completion.files
    bundle.add_argument("--confirm",required=True,metavar="SNAPSHOT_DIGEST")
    restore = transfer_actions.add_parser("import")
    restore.add_argument("bundle",type=Path).completer = completion.files
    restore.add_argument("target",type=Path,help="new root containing state/ and library/").completer = completion.directories
    commit = transfer_actions.add_parser("commit")
    commit.add_argument("handoff",type=Path,help="JSON result of transfer import").completer = completion.files
    commit_split = transfer_actions.add_parser("commit-split", help="commit the handoff of a prepared server split")
    commit_split.add_argument("workspace", metavar="WORKSPACE_ID")
    commit_split.add_argument("handoff",type=Path,help="JSON result of transfer import").completer = completion.files
    send_split = transfer_actions.add_parser("send-split", help="copy, import and activate a prepared split over SSH")
    send_split.add_argument("workspace", metavar="WORKSPACE_ID")
    send_split.add_argument("host", help="SSH host or user@host")
    send_split.add_argument("target", type=Path, help="absolute path for the new server installation root")
    send_split.add_argument("--remote-doc", default="doc", help="Docsrc executable on the server (defaults to doc on PATH)")
    receive_split = transfer_actions.add_parser("receive-split", help="import a prepared split streamed over SSH")
    receive_split.add_argument("target", type=Path, help="new root containing state/ and library/")
    activate = transfer_actions.add_parser("activate")
    activate.add_argument("approval",type=Path,help="JSON result of source transfer commit, or - for stdin").completer = completion.files
    abort = transfer_actions.add_parser("abort")
    abort.add_argument("--confirm",required=True,metavar="TRANSFER_ID")
    init = commands.add_parser("init")
    init.add_argument("--library", type=Path).completer = completion.directories
    serve = commands.add_parser("serve",help="run the authenticated local service")
    serve.add_argument("--port",type=int,default=8765)
    serve.add_argument("--lan",metavar="PRIVATE_IPV4",help="explicitly enable unencrypted HTTP on one trusted private LAN IPv4 interface (no wildcard binding)")
    serve.add_argument("--no-auto-download-models",action="store_true",help="disable on-demand backend provisioning of default Whisper weights")
    serve.add_argument("--auth",choices=("trusted","required"),
                       help="default: trusted (no credentials) on localhost, required on LAN; trusted LAN grants owner access to reachable peers")
    auth = commands.add_parser("auth",help="manage local service credentials")
    auth_actions = auth.add_subparsers(dest="auth_action",required=True)
    issue = auth_actions.add_parser("create")
    issue.add_argument("--role",choices=("owner","capture","reader"),required=True)
    issue.add_argument("--label",required=True)
    issue.add_argument("--rebind-principal",help="explicitly reissue a historical capture principal after collection activation")
    auth_actions.add_parser("list")
    revoke = auth_actions.add_parser("revoke")
    revoke.add_argument("credential_id")
    consumers=commands.add_parser("consumers",help="manage collection-scoped downstream subscriptions")
    consumer_actions=consumers.add_subparsers(dest="consumer_action",required=True)
    consumer_actions.add_parser("list")
    consumer_create=consumer_actions.add_parser("create")
    consumer_create.add_argument("name")
    consumer_create.add_argument("--backfill",choices=("from_now","current"),required=True)
    consumer_create.add_argument("--filter",choices=("all_admitted","archived","relevant","time_sensitive"),default="all_admitted",
                                 help="optional restriction on documents already authorized for delivery")
    consumer_create.add_argument("--max-age-seconds",type=int)
    consumer_create.add_argument("--expire-on-horizon",action="store_true")
    consumer_config=consumer_actions.add_parser("configure")
    consumer_config.add_argument("subscription_id")
    consumer_config.add_argument("--revision",type=int,required=True)
    consumer_config.add_argument("--filter",choices=("archived","all_admitted","relevant","time_sensitive"),required=True)
    consumer_config.add_argument("--max-age-seconds",type=int)
    consumer_config.add_argument("--expire-on-horizon",action="store_true")
    transients=consumer_actions.add_parser("transients",help="list private custody metadata")
    transients.add_argument("--limit",type=int,default=100)
    transients.add_argument("--offset",type=int,default=0)
    consumer_actions.add_parser("retention",help="show private custody retention settings")
    waiting=consumer_actions.add_parser("waiting",help="list approved forwards waiting for a consumer")
    waiting.add_argument("--limit",type=int,default=50)
    waiting.add_argument("--offset",type=int,default=0)
    waiting_limit=consumer_actions.add_parser("configure-waiting",help="set the temporary waiting forwards limit")
    waiting_limit.add_argument("--revision",type=int,required=True)
    waiting_limit.add_argument("--max-items",type=int,required=True)
    route_waiting=consumer_actions.add_parser("route-waiting",help="queue exact waiting forwards for one subscription")
    route_waiting.add_argument("subscription_id")
    route_waiting.add_argument("--revision",type=int,required=True)
    route_waiting.add_argument("events",nargs="+")
    dismiss_waiting=consumer_actions.add_parser("dismiss-waiting",help="release exact waiting forwards from private holding")
    dismiss_waiting.add_argument("events",nargs="+")
    retention=consumer_actions.add_parser("configure-retention")
    retention.add_argument("--revision",type=int,required=True)
    retention.add_argument("--grace-seconds",type=int,required=True)
    retention.add_argument("--recovery-seconds",type=int,help="enable automatic recovery TTL; omit to disable")
    consumer_actions.add_parser("maintain",help="settle configured expiries and private cleanup")
    promote=consumer_actions.add_parser("archive-transient")
    promote.add_argument("version_id")
    promote.add_argument("--request-id")
    revoke_transient=consumer_actions.add_parser("revoke-transient")
    revoke_transient.add_argument("version_id")
    for action in ("pause","resume","revoke","delete"):
        control=consumer_actions.add_parser(action)
        control.add_argument("subscription_id")
        control.add_argument("--revision",type=int,required=True)
        if action=="delete":
            control.add_argument("--confirm",required=True,metavar="SUBSCRIPTION_ID")
    token=consumer_actions.add_parser("token")
    token.add_argument("subscription_id")
    connectors=commands.add_parser("connectors",help="configure and inspect recurring connectors")
    connector_actions=connectors.add_subparsers(dest="connector_action",required=True)
    connector_actions.add_parser("list")
    connector_actions.add_parser("catalogue")
    connector_actions.add_parser("export",help="portable JSON definitions; no runtime cursors")
    connector_actions.add_parser("classifier",help="collection classifier configuration, usage and decisions")
    audit=connector_actions.add_parser("classifier-audit",help="recent automatic classifier actions")
    audit.add_argument("--days",type=int)
    audit.add_argument("--limit",type=int,default=25)
    audit.add_argument("--offset",type=int,default=0)
    audit.add_argument("--outcome",choices=("all","saved_only","delivered_only","saved_and_delivered","pending","waiting","rejected","archival_review","undelivered","no_offers","corrected"),default="all")
    correct=connector_actions.add_parser("correct-classifier",help="apply a fenced classifier audit correction")
    correct.add_argument("actor")
    correct.add_argument("request_id")
    correct.add_argument("--action",required=True)
    correct.add_argument("--binding",required=True)
    classifier_config=connector_actions.add_parser("configure-classifier",help="set the collection classifier from JSON or TOML")
    classifier_config.add_argument("file",type=Path).completer=completion.files
    classifier_config.add_argument("--revision",type=int,required=True)
    configure=connector_actions.add_parser("configure")
    configure.add_argument("file",type=Path,help="one JSON or TOML ScheduleDefinition").completer = completion.files
    configure.add_argument("--revision",type=int)
    for action in ("pause","resume","discard-pending","delete"):
        control=connector_actions.add_parser(action)
        control.add_argument("connector_id")
        control.add_argument("--revision",type=int,required=True)
        if action=="discard-pending": control.add_argument("--confirm",required=True,metavar="BATCH_DIGEST")
        if action=="delete": control.add_argument("--confirm",required=True,metavar="GENERATION")
    poll=commands.add_parser("poll",help="run the same recurring connector poll path once")
    poll.add_argument("--once",action="store_true",required=True)
    poll.add_argument("connector_id",nargs="?")
    save = commands.add_parser("add", aliases=["stage"], help="acquire and add documents, or privately stage inputs")
    save.add_argument("inputs", nargs="*").completer = completion.files
    save.add_argument("--root", action="append", default=[], metavar="NAME", help="scan an explicitly selected configured import root")
    save.add_argument("--from-file", action="append", default=[], metavar="FILE",
                      help="one HTTP(S) URL per line; - reads stdin; blank/comment lines ignored").completer = completion.files
    profile = save.add_mutually_exclusive_group()
    profile.add_argument("--bookmark", action="store_true")
    profile.add_argument("--profile", default="auto").completer = completion.choices(("auto", "tweet-author", *sorted(IMPLEMENTED)))
    save.add_argument("--tag", action="append", default=[]).completer = completion.tags
    save.add_argument("--tags-from-path", action="store_true", help="match selected-root directory names only against approved vocabulary")
    save.add_argument("--reprocess", action="store_true")
    save.add_argument("--keep-failed", action=argparse.BooleanOptionalAction, default=None, help="retain exact failed acquisition inputs privately for review and retry")
    save.add_argument("--resave-deleted",metavar="SOURCE_ID",help="explicitly readmit one known deleted identity as a new source")
    save.add_argument("--request-id", default=None)
    save.add_argument("--preserve-layout", action="store_true", help="preserve PDF layout instead of prose reflow")
    save.add_argument("--page-markers", action="store_true", help="use explicit PDF page headings")
    save.add_argument("--sections", action="store_true", help="generate owned section Markdown from source structure")
    save.add_argument("--vision-model", help="authorize one call per listed model (provider/model or codex[:MODEL]; up to three comma-separated choices)")
    save.add_argument("--language", help="YouTube caption language or local Whisper language (auto by default)")
    save.add_argument("--transcription-model", help="name of the locally configured Whisper model")
    save.add_argument("--download-model", action="store_true", help="authorize first-use default Whisper model download without prompting")
    save.add_argument("--youtube-audio-fallback", action=argparse.BooleanOptionalAction, default=None, help="download audio and transcribe locally if matching YouTube captions are missing or fail to download")
    save.add_argument("--continuous-context", action="store_true", help="condition Whisper windows on previous text")
    save.add_argument("--caption-file", type=Path, help="explicitly supplied WebVTT for one YouTube URL; no retrieval").completer = completion.files
    save.add_argument("--caption-kind", choices=("creator", "automatic"), help="provenance of a supplied WebVTT track")
    save.add_argument("--record-file", type=Path, help="authorized supplied PubMed XML, DOI/Reddit JSON or feed XML; do not retrieve it").completer = completion.files
    save.add_argument("--transcript-file", type=Path, help="authorized supplied podcast text or WebVTT transcript").completer = completion.files
    save.add_argument("--episode", help="podcast episode GUID or permalink in the selected feed")
    save.add_argument("--podcast-transcript", action="store_true", help="retrieve a unique publisher-declared text transcript, never audio")
    timeline = save.add_argument_group("X/Twitter author timeline options (auto-detected profile URLs)")
    timeline.add_argument("--since", help="inclusive date (UTC) or timezone-qualified ISO timestamp; default last 7 days")
    timeline.add_argument("--until", help="exclusive date (UTC) or timezone-qualified ISO timestamp; default now")
    timeline.add_argument("--page-size",type=int,help="statuses per page (1–100, default 20)")
    timeline.add_argument("--max-pages",type=int,help="pages per author (1–20, default 1)")
    timeline.add_argument("--cursor",help="resume one author's previous page cursor with the same explicit date bounds")
    timeline.add_argument("--focal-only",action="store_true",help="use timeline post and embedded context without additional thread retrieval")
    timeline.add_argument("--include-replies",action="store_true",help="also discover posts the selected author wrote in reply to others")
    timeline.add_argument("--media",choices=("none","images","videos","all"),help="which media to download (default images); others remain links")
    timeline.add_argument("--image-max-mib",type=int,help="maximum per image in MiB (1–25, default 8)")
    timeline.add_argument("--video-max-mib",type=int,help="maximum per video in MiB (1–25, default 25)")
    review = commands.add_parser("review", help="review private staged candidates")
    review_actions = review.add_subparsers(dest="review_action", required=True)
    inbox = review_actions.add_parser("list")
    inbox.add_argument("--state", choices=("inbox","filtered","promoting","promoted","discarded","forwarded","all"), default="inbox")
    inbox.add_argument("--limit",type=int,default=50)
    inbox.add_argument("--offset",type=int,default=0)
    preview = review_actions.add_parser("show")
    preview.add_argument("candidate_id")
    examples=review_actions.add_parser("examples",help="choose verified saved or retained staging excerpts for classification")
    examples.add_argument("--kind",choices=("twitter","rss"),required=True)
    examples.add_argument("--author",required=True,help="X profile URL or exact feed author name")
    examples.add_argument("--state",choices=("all","inbox","filtered","saved","rejected"),default="all")
    examples.add_argument("--offset",type=int,default=0)
    examples.add_argument("--query",default="",help="Search saved examples")
    review_actions.add_parser("capacity")
    limits = review_actions.add_parser("limits")
    limits.add_argument("--max-items",type=int,required=True)
    limits.add_argument("--max-bytes",type=int,required=True)
    limits.add_argument("--overflow-policy",choices=("reject","oldest-first"),
                        help="reject new items or evict automatic filters before eligible Inbox items, oldest first in each group")
    for action in ("acquire","refresh","promote","filter","restore","discard"):
        operation = review_actions.add_parser(action)
        operation.add_argument("candidates",nargs="+",help="one candidate ID with --revision, or explicit ID:REVISION pairs")
        operation.add_argument("--revision",type=int)
        operation.add_argument("--request-id")
        if action=="acquire":
            operation.add_argument("--allow-hosted-vision",action="store_true")
        if action=="promote":
            operation.add_argument("--media",choices=("none","all"),help="explicit native-tweet attachment choice")
    for action in ("deliver","archive-only","save-and-forward"):
        operation=review_actions.add_parser(action)
        operation.add_argument("candidate_id")
        operation.add_argument("--revision",type=int,required=True)
        operation.add_argument("--request-id")
        operation.add_argument("--labels",type=Path,help="optional JSON object of manual label overrides")
        if action!="archive-only":
            operation.add_argument("--user-context",type=Path,help="optional Markdown file to attach to delivery only")
        if action!="deliver":
            operation.add_argument("--media",choices=("none","all"),help="explicit native-tweet attachment choice")
    inspect = commands.add_parser("inspect", help="inspect local document structure without saving")
    inspect.add_argument("input", type=Path).completer = completion.files
    inspect.add_argument("--profile", default="auto").completer = completion.choices(("auto", *sorted(set(IMPLEMENTED) & {"document","book","website","image","subtitles","audio","video"})))
    inspect.add_argument("--preserve-layout", action="store_true")
    inspect.add_argument("--page-markers", action="store_true")
    inspect.add_argument("--language")
    inspect.add_argument("--transcription-model")
    inspect.add_argument("--download-model", action="store_true")
    inspect.add_argument("--continuous-context", action="store_true")
    commands.add_parser("status", help="inspect registry counts and pending recovery without executing it")
    audit = commands.add_parser("doctor", help="read-only dependency, registry and managed-file audit")
    audit.add_argument("--deep", action="store_true", help="hash all retained originals, observations and historical versions")
    audit.add_argument("--all", action="store_true", help="report up to 10000 findings instead of the first 100")
    prune = commands.add_parser("prune",help="offline removal of verified redundant files; no new archive")
    prune_mode=prune.add_mutually_exclusive_group(required=True)
    prune_mode.add_argument("--plan",action="store_true",help="preview verified redundant files and retained candidates")
    prune_mode.add_argument("--confirm",metavar="PLAN_DIGEST",help="delete only files in the exact reviewed plan")
    prune.add_argument("--discard-generated-conflicts",action="store_true",help="also discard recognized divergent generated views; may contain edits")
    cleanup = commands.add_parser("cleanup-legacy", help="offline post-adoption archive and recoverable legacy book link repair")
    cleanup.add_argument("--archive",type=Path,required=True,help="private external archive directory")
    cleanup_mode=cleanup.add_mutually_exclusive_group(required=True)
    cleanup_mode.add_argument("--plan",action="store_true",help="report exact archive, repair and legacy acknowledgement changes")
    cleanup_mode.add_argument("--apply",action="store_true",help="apply exactly the reviewed digest")
    cleanup.add_argument("--confirm",metavar="PLAN_DIGEST")
    ops=commands.add_parser("operations",help="inspect durable pending operations")
    ops.add_argument("--recover",action="store_true",help="recover existing file intents and cleanup, never start retrieval")
    withdraw_command=commands.add_parser("withdraw",help="block normal reads/exports while retaining managed bytes")
    withdraw_command.add_argument("document_id")
    withdraw_command.add_argument("--version",required=True,help="expected current version")
    deletion=commands.add_parser("delete",help="plan or explicitly confirm permanent managed-source deletion")
    deletion.add_argument("document_id")
    mode=deletion.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan",action="store_true")
    mode.add_argument("--confirm",metavar="PLAN_DIGEST")
    library = commands.add_parser("library")
    actions = library.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    actions.add_parser("withdrawn",help="list withdrawn IDs without normal content access")
    search = commands.add_parser("search",help="search the rebuildable keyword/metadata index")
    filters(search)
    search.add_argument("query",nargs="?")
    search.add_argument("--topic",action="append",default=[],help="exact topic ID, path, label or alias; includes descendants; repeat for AND")
    search.add_argument("--limit",type=int,default=50)
    search.add_argument("--offset",type=int,default=0)
    actions.add_parser("authors",help="author/year counts")
    author_review=actions.add_parser("author-review",help="scan display-name-only tweet screenshots for account matches")
    author_review.add_argument("--view",choices=("unresolved","mapped","all"),default="unresolved")
    author_review.add_argument("--query",default="")
    author_review.add_argument("--limit",type=int,default=25)
    author_review.add_argument("--offset",type=int,default=0)
    author_merge=actions.add_parser("author-merge",help="approve or undo a screenshot author grouping")
    author_merge.add_argument("alias")
    author_merge.add_argument("--digest",required=True)
    merge_target=author_merge.add_mutually_exclusive_group(required=True)
    merge_target.add_argument("--handle")
    merge_target.add_argument("--undo",action="store_true")
    views = actions.add_parser("views", help="enable and rebuild author/year Markdown projections")
    view_mode=views.add_mutually_exclusive_group()
    view_mode.add_argument("--disable", action="store_true", help="remove only verified generated pages and disable automatic refresh")
    view_mode.add_argument("--restore-notes", action="store_true", help="restore accepted source notes for maintenance without deleting classifications")
    view_mode.add_argument("--archive-conflicts",type=Path,help="archive recognized generated sync-conflict copies outside the vault")
    actions.add_parser("tags",help="tag counts")
    audit_screenshots = actions.add_parser("audit-screenshots", help="audit screenshot dates and split candidates")
    audit_screenshots.add_argument("--author")
    reprocess_screenshot = actions.add_parser("reprocess-screenshot", help="stage a fresh extraction from a verified archived screenshot")
    reprocess_screenshot.add_argument("document_id")
    reprocess_screenshot.add_argument("--version", required=True)
    reprocess_screenshot.add_argument("--image-sha256")
    reprocess_screenshot.add_argument("--vision-model", required=True)
    reprocess_screenshot.add_argument("--request-id")
    actions.add_parser("reconcile",help="verify current Markdown and rebuild indexes; no extraction")
    vocabulary = actions.add_parser("tag-vocabulary",help="approved path tag vocabulary")
    vocab = vocabulary.add_mutually_exclusive_group()
    vocab.add_argument("--add",action="append")
    vocab.add_argument("--remove",action="append")
    author_resolution = actions.add_parser("resolve-author",help="request an optional hosted author suggestion; never apply automatically")
    author_resolution.add_argument("document_id")
    author_resolution.add_argument("--version",required=True)
    author_resolution.add_argument("--candidate",help="exact current author when a source has several")
    author_resolution.add_argument("--model",help="override configured author model")
    edit = actions.add_parser("metadata",help="explicit version-fenced metadata correction")
    edit.add_argument("document_id")
    edit.add_argument("--version",required=True)
    edit.add_argument("--request-id",default=None)
    edit.add_argument("--title")
    authors = edit.add_mutually_exclusive_group()
    authors.add_argument("--author",action="append")
    authors.add_argument("--clear-authors",action="store_true")
    tags = edit.add_mutually_exclusive_group()
    tags.add_argument("--tag",action="append")
    tags.add_argument("--clear-tags",action="store_true")
    dates = edit.add_mutually_exclusive_group()
    dates.add_argument("--published-at")
    dates.add_argument("--clear-date",action="store_true")
    export = commands.add_parser("get",help="retrieve scoped canonical Markdown or ranked excerpts")
    filters(export)
    export.add_argument("--timeline",action="store_true")
    export.add_argument("--query")
    export.add_argument("--topic",action="append",default=[],help="exact topic ID, path, label or alias; includes descendants; repeat for AND")
    export.add_argument("--tokens",type=int)
    export.add_argument("--raw",action="store_true")
    export.add_argument("--no-citations",action="store_true")
    export.add_argument("--new-since")
    export.add_argument("--checkpoint")
    export.add_argument("--output",type=Path,help="new external Markdown file with rebased managed asset links")
    show = actions.add_parser("show", help="write verified Markdown to stdout")
    show.add_argument("document_id")
    show.add_argument("--version", help="exact historical or current version ID")
    versions = actions.add_parser("versions")
    versions.add_argument("document_id")
    alias = actions.add_parser("alias", help="register an explicitly verified identity alias")
    alias.add_argument("document_id")
    alias.add_argument("namespace")
    alias.add_argument("external_id")
    alias.add_argument("--evidence", required=True, help="private evidence of identity equivalence")
    return p


def emit(value: object, *, stream=None) -> None:
    print(json.dumps(wire_document_fields(value), ensure_ascii=True, indent=2),file=stream)


def save_input_steps(library: Library, args: argparse.Namespace, actor: Actor, emit):
    from .core.source_preferences import load
    prefs=load(library,args.collection)
    for name in args.root:
        if name not in prefs["roots"]:
            raise ValueError("unknown named import root: "+name)
        args.inputs.append(prefs["roots"][name])
    if not args.inputs:
        raise ValueError("select at least one input or a nonempty --from-file URL list")
    admission = AdmissionPolicy.STAGE if args.command == "stage" else AdmissionPolicy.AUTO_SAVE
    profile = "bookmark" if args.bookmark else args.profile
    args.inputs = [canonical_publication_url(value) if value.startswith(("pmid:", "doi:")) else value for value in args.inputs]
    if profile in {"tweet-screenshot","clipping"} and args.vision_model is None:
        args.vision_model=prefs["vision_model"]
    if args.youtube_audio_fallback is None:
        args.youtube_audio_fallback=prefs["youtube_audio_fallback"] and all(
            value.lower().startswith(("https://","http://"))
            and (url_profile(value) if profile=="auto" else profile)=="youtube" for value in args.inputs)
    if args.keep_failed is None:
        args.keep_failed=prefs["keep_failed"]
    tags = tuple(parse_cli_tags(args.tag))
    # Author timelines are bounded discovery batches, not a single acquired
    # document. Infer them using the same URL profile recognition as the core.
    # Validate the entire batch before fetching or writing anything.
    author_inputs = [value for value in args.inputs
                     if value.lower().startswith(("https://","http://")) and url_profile(value)=="tweet-author"]
    author_mode = profile=="tweet-author" or profile=="auto" and bool(author_inputs)
    from .acquisition.tweet_timeline import timeline_options_requested
    if author_mode:
        if len(author_inputs)!=len(args.inputs):
            raise ValueError("author timeline saves require only X/Twitter author profile URLs; save other inputs separately")
        incompatible=("tags_from_path","resave_deleted","request_id","preserve_layout","page_markers",
                      "sections","vision_model","language","transcription_model","continuous_context",
                      "caption_file","caption_kind","record_file","transcript_file","episode","podcast_transcript",
                      "youtube_audio_fallback","download_model")
        if any(getattr(args,name,None) for name in incompatible) or args.root:
            raise ValueError("incompatible author timeline option; use date bounds and cursor to resume an author batch")
        from .core.author import save_authors_steps
        result=yield from save_authors_steps(library,actor,args.collection,tuple(author_inputs),
            since=args.since,until=args.until,page_size=20 if args.page_size is None else args.page_size,
            max_pages=1 if args.max_pages is None else args.max_pages,cursor=args.cursor,
            include_replies=args.include_replies,include_thread=not args.focal_only,
            media=args.media if args.media is not None else "images",
            image_max_bytes=(8 if args.image_max_mib is None else args.image_max_mib)*1024**2,
            video_max_bytes=(25 if args.video_max_mib is None else args.video_max_mib)*1024**2,
            admission=admission,reprocess=args.reprocess,tags=tags)
        emit(result)
        return int(any(row["error"] for row in result["authors"]))
    if timeline_options_requested(args):
        raise ValueError("author timeline options require X/Twitter author profile URLs")
    if args.youtube_audio_fallback and any(
            not value.lower().startswith(("https://", "http://"))
            or (url_profile(value) if profile == "auto" else profile) != "youtube"
            for value in args.inputs):
        raise ValueError("YouTube audio fallback requires only YouTube video URLs")
    root_id = args.request_id or uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}", root_id):
        raise ValueError("invalid request ID")
    excluded = (library.installation.state, library.installation.library)
    paths=[value for value in args.inputs if not value.lower().startswith(("https://","http://"))]
    batch = len(args.inputs)>1
    if paths and not batch:
        batch = yield IO(lambda:Path(paths[0]).expanduser().is_dir())
    if args.resave_deleted and (batch or admission!=AdmissionPolicy.AUTO_SAVE):
        raise ValueError("--resave-deleted requires one explicit Save input")
    roots = (yield IO(lambda:explicit_import_roots(paths))) if paths else ()
    trie,depth,_ = build_path_tag_trie(Catalog(library).vocabulary(actor,args.collection)) if args.tags_from_path else ({},1,0)
    def local_request(path: Path) -> AcquisitionRequest:
        relative=source_relpath_for_import(path,roots)
        specs=effective_source_tags(tags,relpath=relative,tags_from_path=args.tags_from_path,
                                    derive=lambda rel: tags_from_relpath(rel,trie,depth,known_only=True))
        return file_request(path,profile,tuple(tag for tag,_ in specs),args.reprocess,
                            preserve_layout=args.preserve_layout,page_markers=args.page_markers,sections=args.sections,
                            vision_model=args.vision_model,language=args.language,
                            transcription_model=args.transcription_model,continuous_context=args.continuous_context,
                            relative_path=relative.as_posix() if relative else None,
                            automated_tags=tuple(tag for tag,origin in specs if origin=="path"))

    outcomes = []
    supplied: tuple[Artifact, ...] = ()

    def read_external(path: Path, limit: int) -> bytes:
        path = path.expanduser().absolute()
        if path.resolve() != path or any(path == root or root in path.parents for root in excluded):
            raise ValueError("select a regular external file, not a managed path or symlink")
        return read_regular(path, limit)

    if args.record_file is not None or args.transcript_file is not None:
        if len(args.inputs) != 1 or not args.inputs[0].lower().startswith(("https://", "http://")):
            raise ValueError("supplied provider evidence requires one source URL")
        selected_profile = url_profile(args.inputs[0]) if profile == "auto" else profile
        if args.record_file is not None:
            suffix = args.record_file.suffix.lower()
            if selected_profile not in {"publication", "reddit", "feed", "podcast"}:
                raise ValueError("record file requires a publication, Reddit, feed or podcast profile")
            if selected_profile in {"feed", "podcast"}:
                if suffix not in {".xml", ".rss", ".atom"}:
                    raise ValueError("expected feed XML")
                supplied += (Artifact("feed_response", "feed.xml", "application/xml",
                                      (yield IO(lambda:read_external(args.record_file, 1024*1024)))),)
            else:
                if suffix not in {".xml", ".json"}:
                    raise ValueError("expected XML or JSON provider record")
                supplied += (Artifact("provider_record", "record"+suffix,
                                      "application/xml" if suffix == ".xml" else "application/json",
                                      (yield IO(lambda:read_external(args.record_file, 2*1024*1024)))),)
        if args.transcript_file is not None:
            suffix = args.transcript_file.suffix.lower()
            if selected_profile != "podcast" or suffix not in {".txt", ".vtt"}:
                raise ValueError("transcript file requires the podcast profile and TXT or VTT")
            if args.podcast_transcript:
                raise ValueError("select supplied or published transcript, not both")
            supplied += (Artifact("transcript", "episode"+suffix,
                                  "text/vtt" if suffix == ".vtt" else "text/plain",
                                  (yield IO(lambda:read_external(args.transcript_file, 2*1024*1024)))),)
    if args.caption_file is not None:
        if len(args.inputs) != 1 or not args.inputs[0].lower().startswith(("https://", "http://")):
            raise ValueError("a supplied caption file requires one YouTube URL")
        if args.caption_kind is None or args.language is None:
            raise ValueError("a supplied caption requires --caption-kind and --language")
        path = args.caption_file.expanduser().absolute()
        def read_caption():
            if path.suffix.lower() != ".vtt" or path.resolve() != path or any(path == root or root in path.parents for root in excluded):
                raise ValueError("select a regular external WebVTT file, not a managed path or symlink")
            return read_regular(path, MAX_CAPTION_BYTES)
        supplied += (Artifact("caption", args.caption_kind + ".vtt", "text/vtt", (yield IO(read_caption))),)
    elif args.caption_kind is not None:
        raise ValueError("--caption-kind requires --caption-file")

    def input_request_id(label: str) -> str:
        return ("batch-" + fingerprint({"batch": root_id, "input": label})) if batch else root_id

    def submit(label: str, request: AcquisitionRequest):
        request_id = input_request_id(label)
        result = yield from acquire_steps(library, actor, IntakeRequest(
            request_id, args.collection, admission, request,args.resave_deleted))
        outcomes.append({"input": label, **asdict(result)})

    def attempt(label: str, make_request):
        try:
            request = yield IO(make_request)
        except UnsupportedProfile as exc:
            outcomes.append({"input": label, "status": "unsupported", "error": str(exc)})
            return
        except (CoreError, OSError, ValueError) as exc:
            outcomes.append({"input": label, "status": "failed", "error": str(exc)})
            return
        try:
            yield from submit(label, request)
        except UnsupportedProfile as exc:
            outcomes.append({"input": label, "status": "unsupported", "error": str(exc)})
        except (IntegrityError, OSError, sqlite3.Error) as exc:
            # The durable request may exist: never misreport a questionable write.
            outcomes.append({"input": label, "status": "uncertain", "error": str(exc)})
        except (CoreError, ValueError) as exc:
            outcome={"input": label, "status": "failed", "error": str(exc)}
            # Retain only a validated input with a reservation but no save
            # intent/receipt or output group. Never create a retry for a
            # questionable write or a retention/authorization conflict.
            if args.keep_failed and admission==AdmissionPolicy.AUTO_SAVE and not args.resave_deleted:
                try:
                    from .core.file_work import prepare
                    yield from prepare(library, request)
                    candidate=Staging(library).retain_failed(actor,args.collection,input_request_id(label),request)
                    if candidate is not None:
                        outcome["retry_candidate"]=asdict(candidate)
                except (CoreError,ValueError,OSError,sqlite3.Error):
                    outcome["retry_candidate_error"]="failed input could not be retained safely"
            outcomes.append(outcome)
        finally:
            from .core.file_work import release
            release()

    try:
        for value in args.inputs:
            if value.lower().startswith(("https://", "http://")):
                yield from attempt(value, lambda: AcquisitionRequest(value, profile, evidence=supplied, tags=tags, reprocess=args.reprocess,
                    preserve_layout=args.preserve_layout, page_markers=args.page_markers, sections=args.sections,
                    vision_model=args.vision_model, language=args.language,
                    transcription_model=args.transcription_model, continuous_context=args.continuous_context,
                    episode=args.episode, podcast_transcript=args.podcast_transcript,
                    youtube_audio_fallback=args.youtube_audio_fallback))
                continue
            entries=yield IO(lambda:list(discover(Path(value), excluded)))
            for item in entries:
                if item.error:
                    outcomes.append({"input": item.label, "status": "failed", "error": item.error})
                else:
                    yield from attempt(item.label, lambda: local_request(item.path))
    except (CoreError, OSError) as exc:
        outcomes.append({"status": "failed", "error": str(exc)})
    if not outcomes:
        outcomes.append({"status": "failed", "error": "no eligible inputs"})
    good = {"staged","filtered","promoting","promoted","discarding","discarded"} if admission == AdmissionPolicy.STAGE else {"saved", "duplicate"}
    if not batch and len(outcomes) == 1 and outcomes[0]["status"] in good:
        emit({k: v for k, v in outcomes[0].items() if k != "input"})
    else:
        counts = {status: sum(o["status"] == status for o in outcomes)
                  for status in sorted(good | {"unsupported","failed","uncertain"})}
        emit({"batch_id": root_id, "counts": counts, "items": outcomes})
    return 0 if all(o["status"] in good for o in outcomes) else 1


def review_steps(library: Library, args: argparse.Namespace, actor: Actor, emit):
    staging = Staging(library)
    action = args.review_action
    if action not in {"list","show","examples","capacity"}:
        staging.recover()
    if action == "list":
        emit(staging.list(actor,args.collection,state=args.state,limit=args.limit,offset=args.offset))
    elif action == "show":
        emit(staging.show(actor,args.candidate_id,args.collection))
    elif action == "examples":
        emit(staging.example_page(actor,args.collection,kind=args.kind,author=args.author,state=args.state,offset=args.offset,query=args.query))
    elif action == "capacity":
        emit(staging.capacity(actor,args.collection))
    elif action in ("deliver","archive-only","save-and-forward"):
        from .core import transient
        labels=json.loads((yield IO(args.labels.read_text))) if args.labels else None
        context=getattr(args,"user_context",None)
        if context:
            def read_context():
                with context.open(encoding="utf-8") as stream:
                    return stream.read(16001)
            context=yield IO(read_context)
        emit((yield from transient.review_steps(library,actor,args.collection,args.candidate_id,args.revision,
                              args.request_id or uuid4().hex,
                              disposition={"deliver":"delivery","archive-only":"archive_only","save-and-forward":"save_and_forward"}[action],
                              labels=labels,media=getattr(args,"media",None),user_context=context)))
    elif action == "limits":
        emit(staging.configure_limits(actor,args.collection,max_items=args.max_items,max_bytes=args.max_bytes,overflow=args.overflow_policy))
    else:
        root_id = args.request_id or uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}",root_id):
            raise ValueError("invalid review request ID")
        commands = []
        for value in args.candidates:
            if args.revision is not None:
                if len(args.candidates)!=1 or ":" in value:
                    raise ValueError("--revision is for one candidate ID")
                candidate,revision = value,args.revision
            else:
                candidate,separator,raw = value.partition(":")
                if not separator or not raw.isdecimal():
                    raise ValueError("supply --revision or explicit candidate ID:REVISION pairs")
                revision=int(raw)
            request_id=root_id if len(args.candidates)==1 else "review-"+fingerprint(
                {"batch":root_id,"candidate":candidate,"revision":revision,"action":action})
            commands.append(ReviewCommand(request_id,candidate,revision,action,getattr(args,"allow_hosted_vision",False)))
        media=getattr(args,"media",None)
        if media is not None:
            def save(command):
                return asdict((yield from staging.save_timeline_steps(actor,command.request_id,command.candidate_id,
                    command.expected_revision,args.collection,media=media)))
            if len(commands)==1:
                emit((yield from save(commands[0])))
            else:
                results=[]
                for command in commands:
                    try:results.append((yield from save(command)))
                    except (CoreError,ValueError,OSError) as exc:
                        results.append({"candidate_id":command.candidate_id,"status":"failed","error":str(exc)})
                emit({"batch_id":root_id,"items":results})
                return int(any(r["status"]=="failed" for r in results))
        elif len(commands)==1:
            emit(asdict((yield from staging.review_steps(actor,commands[0],args.collection))))
        else:
            results=yield from staging.bulk_steps(actor,tuple(commands),args.collection)
            emit({"batch_id":root_id,"items":results})
            return int(any(r["status"] in {"failed","uncertain"} for r in results))
    return 0


def metadata_read_command(args: argparse.Namespace) -> bool:
    """Explicit allowlist: no acquisition, recovery or checkpoint writes."""
    return (
        args.command=="collections" and args.collection_action=="list"
        or args.command=="delete" and args.plan
        or args.command=="get" and not args.checkpoint and args.output is None
        or args.command in {"status","doctor"}
        or args.command=="sources" and args.source_action=="list"
        or args.command=="operations" and not args.recover
        or args.command=="auth" and args.auth_action=="list"
        or args.command=="config" and args.config_action=="show"
        or args.command=="consumers" and args.consumer_action in {"list","transients","retention","waiting"}
        or args.command=="connectors" and args.connector_action in {"list","catalogue","export","classifier","classifier-audit"}
        or args.command=="review" and args.review_action in {"list","show","examples","capacity"}
        or args.command=="search"
        or args.command=="index" and args.index_action in {"status","preflight","topics","proposals","dossiers","reviews"}
        or args.command=="library" and (args.action in {"list","show","withdrawn","authors","author-review","tags","versions"}
            or args.action=="tag-vocabulary" and not (args.add or args.remove))
    )


def execute_metadata_read(library: Library, args: argparse.Namespace) -> int:
    """Pure metadata path, also used while another process owns the writer."""
    if not metadata_read_command(args) or args.destination is not None:
        raise CoreError("command is not a local registry metadata read")
    if args.command in {"collections","status","operations","auth","config","consumers","connectors","delete","get","doctor","index"}:
        # These command variants skip recovery.
        return execute(library,args)
    from .core.installation import require_migration_ready
    require_migration_ready(library.installation)
    args.collection=select_collection(local_installation_actor(library.db).collections,args.collection,
                                      library=library.installation.library,cwd=Path.cwd(),db=library.db,
                                      fallback=getattr(args,"default_collection",None))
    actor=local_collection_actor(library.db,args.collection)
    if args.command=="sources":
        from .core.source_directory import list_sources
        emit(list_sources(library.db,actor,args.collection))
    elif args.command=="review":
        return run_inline(review_steps(library,args,actor,emit))
    elif args.command=="search":
        # Exact registered Markdown verification still fails closed if a
        # concurrent version replacement makes a snapshot path unavailable.
        emit(Catalog(library).search(actor,selection(args),args.collection,query=args.query,limit=args.limit,offset=args.offset))
    elif args.action=="list":
        emit(library.list(actor,args.collection))
    elif args.action=="withdrawn":
        emit(withdrawn(library,actor,args.collection))
    elif args.action=="authors":
        emit(Catalog(library).authors(actor,args.collection))
    elif args.action=="author-review":
        from .core.author_aliases import review
        emit(review(library,actor,args.collection,view=args.view,query=args.query,limit=args.limit,offset=args.offset))
    elif args.action=="tags":
        emit(Catalog(library).tags(actor,args.collection))
    elif args.action=="show":
        sys.stdout.buffer.write(library.read_markdown(actor,args.document_id,args.collection,version_id=args.version))
    elif args.action=="versions":
        emit(library.versions(actor,args.document_id,args.collection))
    elif args.action=="tag-vocabulary":
        emit({"tags":Catalog(library).vocabulary(actor,args.collection)})
    else:
        raise CoreError("unsupported metadata read")
    return 0


def execute(library: Library, args: argparse.Namespace, *, live_polls=None) -> int:
    return run_inline(execute_steps(library,args,cwd=Path.cwd(),stdout=sys.stdout,stderr=sys.stderr,
                                    live_polls=live_polls),provider_reads=args.command in {"poll","connectors"})


def execute_steps(library: Library, args: argparse.Namespace, *, cwd: Path, stdout, stderr,
                  live_polls=None, mutate=lambda work:work(), write_result=emit, git_backups=None):
    """Use invocation-local paths and output, including across I/O suspension."""
    from functools import partial
    emit=partial(write_result,stream=stdout)
    installation, db = library.installation,library.db
    fallback = getattr(args,"default_collection",None)
    if args.command not in {"migrate-legacy", "status", "doctor"}:
        from .core.installation import require_migration_ready
        require_migration_ready(installation)
    if args.command == "backup":
        if args.backup_action=="git":
            from .core.git_backup import Backups, DEFAULT_MINUTES
            jobs = git_backups or Backups()
            if args.destination is not None or args.checkpoint_dir is not None:
                raise CoreError("Git sharing uses local installation settings only")
            if args.git_action=="status":
                if args.collection is not None:
                    raise CoreError("Git status is installation-wide. Omit --collection.")
                emit(jobs.status(installation.state))
                return 0
            if args.vault and args.collection is not None:
                raise CoreError("Choose --library for a single collection or omit --collection with --vault.")
            if args.query is not None and not args.query.strip():
                raise CoreError("Enter a Library search.")
            if args.git_action=="check" and git_backups is None:
                raise CoreError("Start doc serve to check Git destinations. Startup checks all destinations.")
            name = None if args.vault else select_collection(local_installation_actor(db).collections,args.collection,
                library=installation.library,cwd=cwd,db=db)
            emit(jobs.change(library,name,args.author,args.git_action,query=args.query or "",
                remote=getattr(args,"remote",None),interval_minutes=getattr(args,"interval_minutes",DEFAULT_MINUTES)))
            return 0
        if args.collection is not None or args.destination is not None or args.backup_action is not None:
            raise CoreError("backup creates an installation-wide offline checkpoint")
        from .core.checkpoint import create
        emit(create(library,checkpoint_dir=args.checkpoint_dir))
        return 0
    if args.command == "collections":
        if args.destination is not None:
            raise CoreError("collection administration is local only")
        owner = local_installation_actor(db)
        if args.collection_action == "rename":
            collection = select_collection(owner.collections, args.collection, library=installation.library, cwd=cwd, db=db)
            emit(rename_collection(db, owner, collection, args.display_name))
        elif args.collection is not None:
            raise CoreError("collections is an installation-wide command")
        elif args.collection_action == "list":
            names = collection_names(db, owner.collections)
            emit({"items": sorted(owner.collections), **({"collection_names": names} if names else {})})
        elif args.collection_action == "create":
            emit({"id": create_collection(db,args.collection_id,library=installation.library)})
        else:
            raise CoreError("collection split runs offline through the local CLI")
        return 0
    owner = local_installation_actor(db)
    if args.command == "transfer":
        from .core.collection_transfer import plan_transfer,export_transfer,commit_transfer,activate_transfer,abort_transfer
        collection=select_collection(owner.collections,args.collection,library=installation.library,cwd=cwd,db=db)
        action=args.transfer_action
        if action=="plan":
            plan=plan_transfer(library,collection)
            emit(plan)
            return int(not plan["can_export"])
        if action=="export":
            result=export_transfer(library,collection,args.bundle,args.confirm)
        elif action=="commit":
            handoff=json.loads(read_regular(args.handoff,16384))
            if not isinstance(handoff,dict):
                raise ValueError("invalid transfer handoff")
            result=commit_transfer(library,collection,handoff.get("handoff",handoff))
        elif action=="activate":
            payload = sys.stdin.buffer.read(16385) if args.approval == Path("-") else read_regular(args.approval, 16384)
            if len(payload) > 16384:
                raise ValueError("transfer approval is too large")
            approval=json.loads(payload)
            if not isinstance(approval,dict):
                raise ValueError("invalid transfer approval")
            result=activate_transfer(library,collection,approval)
        elif action=="abort":
            result=abort_transfer(library,collection,args.confirm)
        else:
            raise ValueError("import requires a new target root")
        emit(result)
        return 0
    if args.command in {"connectors","poll"}:
        # Explicit connector definitions carry their own destination. Other
        # connector operations default to the collection of the working
        # directory when known; outside, listing and one-shot polling may
        # intentionally cover the whole installation.
        contextual = args.collection
        if contextual is None:
            try:
                contextual = select_collection(owner.collections,library=installation.library,cwd=cwd,db=db)
            except CoreError:
                pass
        actor = local_collection_actor(db,contextual) if contextual is not None else owner
        from .connectors.scheduler import Scheduler,MAX_CONFIG_BYTES
        from .connectors.base import ScheduleDefinition
        scheduler=Scheduler(library,live_polls=live_polls)
        if args.command=="poll":
            if args.connector_id:
                items=[(yield from scheduler.poll_steps(actor,args.connector_id,mutate=mutate))]
            else:
                items=yield from scheduler.run_due_steps(actor,limit=10,mutate=mutate)
            emit({"items":items})
            return int(any(item["error_code"] for item in items))
        action=args.connector_action
        if action=="list":
            emit({"items":scheduler.list(actor)})
        elif action=="catalogue":
            emit({"kinds":scheduler.catalogue()})
        elif action=="export":
            from .core.admission_classifier import settings as classifier_settings
            from .core.source_directory import strip_definition
            emit({"instances":[strip_definition(item["definition"],selection_only=True) for item in scheduler.list(actor)],
                  "classifiers":{name:classifier_settings(db,name)[1].model_dump(mode="json")
                                 for name in sorted(actor.collections)}})
        elif action in {"classifier","configure-classifier","classifier-audit","correct-classifier"}:
            from .core import admission_classifier
            from .core.admission_policy import ClassifierSettings
            destination=select_collection(owner.collections,args.collection,library=installation.library,cwd=cwd,db=db,fallback=fallback)
            scoped=local_collection_actor(db,destination)
            if action=="classifier":
                emit(admission_classifier.status(library,scoped,destination))
            elif action=="classifier-audit":
                emit(admission_classifier.audit(library,scoped,destination,days=args.days,limit=args.limit,offset=args.offset,outcome=args.outcome))
            elif action=="correct-classifier":
                from .core.admission_corrections import correct_steps
                emit((yield from correct_steps(library,scoped,destination,args.actor,args.request_id,args.action,args.binding)))
            else:
                raw=yield IO(lambda:read_regular(args.file,admission_classifier.MAX_SETTINGS_BYTES))
                if args.file.suffix.lower()==".toml":
                    import tomllib
                    value=ClassifierSettings.model_validate(tomllib.loads(raw.decode()))
                else:
                    value=ClassifierSettings.model_validate_json(raw)
                emit(admission_classifier.configure(library,scoped,destination,args.revision,value))
        elif action=="configure":
            raw=yield IO(lambda:read_regular(args.file,MAX_CONFIG_BYTES))
            if args.file.suffix.lower()==".toml":
                import tomllib
                definition=ScheduleDefinition.model_validate(tomllib.loads(raw.decode()))
            else:
                definition=ScheduleDefinition.model_validate_json(raw)
            destination = (definition.collection if "collection" in definition.model_fields_set else
                           select_collection(owner.collections,args.collection,library=installation.library,cwd=cwd,db=db,fallback=fallback))
            if args.collection is not None and args.collection != destination:
                raise CoreError("connector definition conflicts with --collection")
            definition=definition.model_copy(update={"collection":destination})
            emit((yield from scheduler.configure_steps(local_collection_actor(db,destination),definition,expected_revision=args.revision)))
        elif action=="discard-pending":
            emit(scheduler.discard_pending(actor,args.connector_id,args.revision,args.confirm))
        elif action=="delete":
            emit(scheduler.delete(actor,args.connector_id,args.revision,args.confirm))
        else:
            emit(scheduler.control(actor,args.connector_id,args.revision,enabled=action=="resume"))
        return 0
    if args.command == "auth":
        from .server.auth import Credentials
        credentials=Credentials(db)
        if args.collection is not None and (args.auth_action!="create" or args.role not in {"capture","reader"}):
            raise CoreError("--collection applies only to capture or reader credential creation")
        if args.auth_action=="create":
            emit(credentials.create(args.role,args.label,collection=(
                select_collection(owner.collections,args.collection,library=installation.library,cwd=cwd,db=db)
                if args.role in {"capture","reader"} else None),rebind_principal=args.rebind_principal))
        elif args.auth_action=="list":
            emit(credentials.list())
        elif args.auth_action=="revoke":
            emit(credentials.revoke(args.credential_id))
        return 0
    args.collection = select_collection(owner.collections,args.collection,library=installation.library,cwd=cwd,db=db,fallback=fallback)
    actor = local_collection_actor(db,args.collection)
    if args.command=="sources":
        from .core import source_directory as directory
        if args.source_action=="list":
            result=directory.list_sources(db,actor,args.collection)
        elif args.source_action=="delete":
            if args.confirm != args.id:
                raise ValueError("confirm deletion with the exact source ID")
            result=directory.delete(db,actor,args.collection,directory.DeleteInput(id=args.id,revision=args.revision))
        elif args.source_action=="edit":
            model=directory.EditInput(id=args.id,revision=args.revision,name=args.name,kind=args.kind,
                                     aliases=args.alias,categories=args.category,monitoring_reason=args.monitoring_reason)
            result=directory.edit(db,actor,args.collection,model)
        elif args.source_action=="rename-category":
            model=directory.RenameCategoryInput(key=directory.label_key(args.old_name),name=args.new_name,revision=args.revision)
            result=directory.rename_category(db,actor,args.collection,model)
        elif args.source_action=="merge":
            model=directory.MergeInput(target_id=args.target_id,target_revision=args.target_revision,
                                       other_id=args.other_id,other_revision=args.other_revision)
            result=directory.merge(db,actor,args.collection,model)
        else:
            model=directory.SeparateInput(id=args.id,revision=args.revision,platform=args.platform,locator=args.locator)
            result=directory.separate(db,actor,args.collection,model)
        emit(result)
        return 0
    if args.command=="index":
        from .semantic_cli import execute as execute_index
        result=execute_index(library,actor,args,selection)
        emit(result)
        return int(args.index_action=="preflight" and not result["can_index"])
    if args.command=="migrate-legacy":
        from .core.legacy_migration import migrate
        if not args.apply and (args.audit_dir is not None or args.baseline is not None or args.cleanup_plan is not None):
            raise ValueError("--audit-dir, --baseline and --cleanup-plan require --apply (except filename cleanup)")
        if args.cleanup_plan is not None and args.baseline is None:
            raise ValueError("--cleanup-plan requires --baseline")
        options=dict(vault=args.vault,db_path=args.db,roots=args.raw_root,
                     apply=args.apply,confirm=args.confirm,allow_partial=args.allow_partial,
                     stage_failed=args.stage_failed,vision_model=args.vision_model,in_place=args.in_place,
                     reconcile_stale=args.reconcile_stale)
        if args.apply:
            from .core.corpus_audit import migration_guard
            with migration_guard(args.vault,directory=args.audit_dir,baseline=args.baseline,
                                 cleanup_plan=args.cleanup_plan) as audit:
                report=migrate(library,actor,args.collection,**options)
            report["reference_audit"]=audit
        else:
            report=migrate(library,actor,args.collection,**options)
        emit(report)
        return int(not report["can_apply"])
    if args.command=="tweet-embed":
        from .core.obsidian import local_embed_steps
        emit((yield from local_embed_steps(library,actor,args.collection,args.url,action=args.action,
                         request_id=args.request_id,expected_installation=args.expect_installation,
                         media=args.media,vault=args.vault,note=args.note)))
        return 0
    if args.command=="config":
        from .core import source_preferences as prefs
        if args.config_action=="show":
            result=prefs.load(library,args.collection)
        elif args.config_action=="set":
            result=prefs.set_value(library,args.collection,args.key,args.value)
        elif args.config_action=="root":
            result=prefs.set_root(library,args.collection,args.name,args.path)
        elif args.config_action=="remove-root":
            result=prefs.set_root(library,args.collection,args.name,None)
        else:
            raise CoreError("Manage local defaults from the invoking CLI.")
        emit(result)
        return 0
    if args.command=="consumers":
        from .core import delivery
        action=args.consumer_action
        if action=="list":
            result={"items":delivery.list_subscriptions(library,actor,args.collection)}
        elif action=="create":
            result=delivery.create_subscription(library,actor,args.collection,args.name,args.backfill,
                filter=args.filter,max_age_seconds=args.max_age_seconds,
                horizon_seconds=delivery.DEFAULT_HORIZONS if args.expire_on_horizon else None)
        elif action=="configure":
            result=delivery.configure_subscription(library,actor,args.collection,args.subscription_id,args.revision,
                filter=args.filter,max_age_seconds=args.max_age_seconds,
                horizon_seconds=delivery.DEFAULT_HORIZONS if args.expire_on_horizon else None)
        elif action=="waiting":
            result=delivery.list_waiting(library,actor,args.collection,limit=args.limit,offset=args.offset)
        elif action=="configure-waiting":
            result=delivery.configure_waiting(library,actor,args.collection,args.revision,args.max_items)
        elif action in ("route-waiting","dismiss-waiting"):
            result=delivery.resolve_waiting(library,actor,args.collection,tuple(args.events),
                subscription=getattr(args,"subscription_id",None),revision=getattr(args,"revision",None))
        elif action in ("retention","configure-retention","maintain","archive-transient","revoke-transient","transients"):
            from .core import transient
            if action=="transients":
                result=transient.list_transients(library,actor,args.collection,limit=args.limit,offset=args.offset)
            elif action=="retention":
                result=transient.retention(library.db,args.collection)
            elif action=="configure-retention":
                result=transient.configure(library,actor,args.collection,args.revision,args.grace_seconds,args.recovery_seconds)
            elif action=="maintain":
                transient.maintain(library,args.collection)
                result=Staging(library).capacity(actor,args.collection)
            elif action=="archive-transient":
                result=asdict((yield from transient.promote_steps(library,actor,args.collection,args.version_id,args.request_id or uuid4().hex)))
            else:
                result=transient.revoke(library,actor,args.collection,args.version_id)
        elif action=="token":
            result=delivery.issue_token(library,actor,args.collection,args.subscription_id)
        elif action=="delete":
            if args.confirm!=args.subscription_id:
                raise ValueError("repeat the subscription ID with --confirm to permanently delete it")
            result=delivery.delete_subscription(library,actor,args.collection,args.subscription_id,args.revision)
        else:
            result=delivery.control_subscription(library,actor,args.collection,args.subscription_id,args.revision,action)
        emit(result)
        return 0
    # Planning must not execute existing recovery or modify the registry.
    if args.command == "delete":
        if args.plan:
            yield from prepare_delete(library,actor,[args.document_id],args.collection)
            result=plan_delete(library,actor,args.document_id,args.collection)
            emit(result)
            return int(not result["can_delete"])
        emit((yield from delete_steps(library,actor,args.document_id,args.confirm,args.collection)))
        return 0
    if args.command == "withdraw":
        emit(withdraw(library,actor,args.document_id,args.version,args.collection))
        return 0
    if args.command == "status":
        from .core.status import status
        emit(status(library,actor,args.collection))
        return 0
    if args.command == "prune":
        from .core.prune import prune
        emit(prune(library,actor,args.collection,confirm=args.confirm,
                   discard_generated_conflicts=args.discard_generated_conflicts))
        return 0
    if args.command == "cleanup-legacy":
        from .core.legacy_cleanup import cleanup
        emit(cleanup(library,actor,args.collection,archive=args.archive,apply=args.apply,confirm=args.confirm))
        return 0
    if args.command == "doctor":
        from .core.doctor import doctor
        result = doctor(library, actor, args.collection, deep=args.deep, all_findings=args.all)
        emit(result)
        return int(not result["ok"])
    if args.command == "operations":
        from .core.status import operations,recover_operations
        emit((recover_operations if args.recover else operations)(library,actor,args.collection))
        return 0
    if not metadata_read_command(args):
        library.recover()
    if args.command in {"add","stage"}:
        return (yield from save_input_steps(library,args,actor,emit))
    elif args.command == "review":
        return (yield from review_steps(library,args,actor,emit))
    elif args.command == "get":
        output=args.output.expanduser().absolute() if args.output is not None else None
        options=ExportOptions(selection(args),args.timeline,args.query,args.tokens,args.raw,
                              args.no_citations,args.new_since,args.checkpoint,output)
        def export_snapshot():
            if output is not None:
                if output.resolve()!=output or not output.parent.is_dir():
                    raise CoreError("export needs a new nonsymlink file in an existing directory")
                if any(output==p or p in output.parents for p in (installation.state,installation.library)):
                    raise CoreError("export output must be outside managed state and library")
                if os.path.lexists(output):
                    raise CoreError("export output already exists")
            with open_read_snapshot(installation.state) as (source,reader):
                result,update=prepare_export(Library(source,reader),actor,options,args.collection)
            if output is None:
                stdout.write(result.markdown)
                stdout.flush()
            else:
                from .core.filesystem import write_new
                write_new(output,result.markdown.encode("utf-8"))
            return result,update
        # Only the conditional checkpoint update requires writer authority.
        result,update=yield IO(export_snapshot)
        if update is not None:
            commit_checkpoint(library,actor,update,args.collection)
        print(json.dumps({k:v for k,v in asdict(result).items() if k!="markdown"}),file=stderr)
    elif args.command == "search":
        emit(Catalog(library).search(actor,selection(args),args.collection,query=args.query,limit=args.limit,offset=args.offset))
    elif args.action == "list":
        emit(library.list(actor,args.collection))
    elif args.action == "withdrawn":
        emit(withdrawn(library,actor,args.collection))
    elif args.action == "authors":
        emit(Catalog(library).authors(actor,args.collection))
    elif args.action == "author-review":
        from .core.author_aliases import review
        emit(review(library,actor,args.collection,view=args.view,query=args.query,limit=args.limit,offset=args.offset))
    elif args.action == "author-merge":
        from .core.author_aliases import resolve
        emit(resolve(library,actor,args.collection,alias=args.alias,digest=args.digest,handle=args.handle))
    elif args.action == "views":
        from .core.author_views import refresh, disable, archive_conflicts, restore_notes
        if args.archive_conflicts is not None:
            emit(archive_conflicts(library,args.collection,args.archive_conflicts))
        elif args.restore_notes:
            emit(restore_notes(library,args.collection))
        else:
            emit(disable(library,args.collection) if args.disable else refresh(library,args.collection,enable=True,refresh_notes=True))
    elif args.action == "tags":
        emit(Catalog(library).tags(actor,args.collection))
    elif args.action == "audit-screenshots":
        from .core.screenshot_maintenance import audit_screenshots
        result=audit_screenshots(library,actor,args.collection,author=args.author)
        emit(result)
        return int(bool(result["date_count"] or result["unverified_count"]))
    elif args.action == "reprocess-screenshot":
        from .core.screenshot_maintenance import stage_reprocess
        emit(asdict(stage_reprocess(library,actor,args.collection,args.document_id,args.version,
                                   args.vision_model,args.request_id or uuid4().hex,args.image_sha256)))
    elif args.action == "reconcile":
        result=Catalog(library).rebuild(actor,args.collection)
        emit(result)
        return 1 if result["issues"] else 0
    elif args.action == "tag-vocabulary":
        catalog=Catalog(library)
        if args.add or args.remove:
            emit({"tags":catalog.configure_vocabulary(actor,tuple(parse_cli_tags(args.add or args.remove)),remove=bool(args.remove),collection=args.collection)})
        else:
            emit({"tags":catalog.vocabulary(actor,args.collection)})
    elif args.action == "resolve-author":
        from .core.author_resolution import suggest_author_steps
        emit((yield from suggest_author_steps(library,actor,args.collection,args.document_id,args.version,
                            model=args.model,candidate=args.candidate)))
    elif args.action == "metadata":
        edit=MetadataEdit(args.document_id,args.version,args.request_id or uuid4().hex,title=args.title,
            authors=() if args.clear_authors else tuple(args.author) if args.author is not None else None,
            tags=() if args.clear_tags else tuple(parse_cli_tags(args.tag)) if args.tag is not None else None,
            published_at=args.published_at,clear_date=args.clear_date)
        emit(asdict((yield from correct_metadata_steps(library,actor,edit,args.collection))))
    elif args.action == "show":
        stdout.buffer.write(library.read_markdown(actor, args.document_id, args.collection, version_id=args.version))
    elif args.action == "versions":
        emit(library.versions(actor, args.document_id, args.collection))
    elif args.action == "alias":
        library.add_alias(actor, args.document_id,
                          DocumentIdentity(args.namespace, args.external_id), args.evidence, args.collection)
        emit({"document_id": args.document_id, "namespace": args.namespace,
              "external_id": args.external_id, "status": "registered"})
    return 0


def _approve_model_download(yes: bool = False) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        return False
    print("Download the default local Whisper model (about 1.61 GB) from Hugging Face? [y/N] ",
          end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() in {"y", "yes"}


def _send_split(args: argparse.Namespace) -> dict:
    from .core.server_transfer import send

    last_percent = -1

    def show_copy(copied: int, total: int) -> None:
        nonlocal last_percent
        percent = copied * 100 // total
        if percent == last_percent:
            return
        last_percent = percent
        width = 24
        complete = percent * width // 100
        bar = "#" * complete + "-" * (width - complete)
        print(f"\rSSH copy [{bar}] {percent:3d}%  {copied / 1024**2:.1f}/{total / 1024**2:.1f} MiB",
              end="\n" if copied == total else "", file=sys.stderr, flush=True)

    try:
        return send(args.installation, args.workspace, args.host, args.target, remote_doc=args.remote_doc,
                    progress=lambda message: print(message, file=sys.stderr, flush=True),
                    copy_progress=show_copy if sys.stderr.isatty() else None)
    finally:
        if 0 <= last_percent < 100:
            print(file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command_parser = parser()
    if "_ARGCOMPLETE" in os.environ:
        completion.autocomplete(command_parser)
    args = command_parser.parse_args(argv)
    try:
        from .core import defaults
        preferences = args.command == "config" and args.config_action in {"use","defaults","clear-defaults"}
        if preferences:
            if args.destination or (args.config_action != "use" and args.collection):
                raise CoreError("Local defaults accept --collection only with config use.")
            if args.config_action == "clear-defaults" and args.installation:
                raise CoreError("Omit --installation to clear the current user's defaults.")
            if args.config_action != "use":
                if args.config_action == "clear-defaults":
                    defaults.path().unlink(missing_ok=True)
                emit({"config":str(defaults.path()),"defaults":defaults.read()})
                return 0
            # An explicit target lets config use repair a stale or invalid binding.
            target = args.installation or os.environ.get("DOCSRC_INSTALLATION")
            state = Path(target).expanduser() if target else local_defaults()[0]
            emit({"config":str(defaults.path()),"defaults":defaults.use(state,args.collection)})
            return 0
        args.default_collection = None
        if args.command not in {"completion","corpus-audit","model","inspect"}:
            explicit = args.installation
            if explicit is None or args.collection is None:
                args.installation, args.default_collection = local_defaults(explicit)
            if explicit is None:
                # Route with the caller's state even if the service environment differs.
                argv = ["--installation",str(args.installation),*argv]
        if args.command == "migrate":
            if args.collection is not None or args.destination is not None:
                raise CoreError("registry migration is installation-wide and local only")
            from .core.registry_migration import migrate
            emit(migrate(args.installation, apply=args.apply))
            return 0
        if args.command=="migrate-legacy" and args.normalize_paths:
            if args.destination is not None or args.collection is not None or args.db is not None or args.raw_root or args.allow_partial or args.reconcile_stale or args.stage_failed or args.vision_model or args.cleanup_plan:
                raise ValueError("filename cleanup operates on the legacy vault only, before adoption")
            from .core import legacy_path_cleanup
            if args.apply:
                if args.audit_dir is None or not args.confirm:
                    raise ValueError("filename cleanup apply requires --audit-dir (saved plan directory) and --confirm")
                report=legacy_path_cleanup.apply(args.vault,directory=args.audit_dir,confirm=args.confirm,baseline=args.baseline)
            else:
                if args.confirm:
                    raise ValueError("--confirm requires --apply")
                report=legacy_path_cleanup.plan(args.vault,directory=args.audit_dir,baseline=args.baseline)
            emit(report)
            return int(not report.get("can_apply",report.get("ok",False)))
        if args.command == "collections" and args.collection_action == "split":
            from .core.collection_split import create_split, preview
            from .core.installation import require_migration_ready

            if args.destination is not None:
                raise ValueError("collection split operates on a local installation")
            if args.workspace is not None and (args.plan or not args.server_transfer):
                raise ValueError("--workspace applies when confirming a server-transfer split")
            options = {"include_native": not args.no_native, "include_legacy": args.include_legacy,
                       "authors": tuple(args.include_legacy_author), "new_name": args.new_name,
                       "vault_folder": args.vault_folder}
            if args.plan:
                if args.target is not None:
                    raise ValueError("supply an output directory only with --confirm")
                if args.server_transfer and args.new_name is None:
                    raise ValueError("set an explicit collection name with --new-name")
                with open_read_snapshot(args.installation) as (source, db):
                    require_migration_ready(source)
                    owner = local_installation_actor(db)
                    collection = select_collection(owner.collections, args.collection, library=source.library, cwd=Path.cwd(), db=db)
                    result = preview(Library(source, db), owner, collection, server_transfer=args.server_transfer, **options)
                emit(result)
                return int(bool(result["blockers"]))
            if args.server_transfer and args.target is not None:
                raise ValueError("the server transfer uses Docsrc's private workspace; omit the output directory")
            if not args.server_transfer and args.target is None:
                raise ValueError("choose a new output directory for the split")
            try:
                def progress(message: str) -> None:
                    print(message, file=sys.stderr)
                if args.server_transfer:
                    from .core.server_transfer import prepare
                    result = prepare(args.installation, args.collection, confirmed=args.confirm, workspace_id=args.workspace,
                                     progress=progress, **options)
                else:
                    result = create_split(args.installation, args.collection, args.target, confirmed=args.confirm,
                                          progress=progress, **options)
            except WriterActive as exc:
                raise CoreError("stop this installation's service before creating the collection split") from exc
            emit(result)
            return 0
        if args.command == "backup" and args.backup_action!="git":
            if args.destination is not None or args.collection is not None:
                raise ValueError("backup operates on the complete local installation, not a collection or remote destination")
            if args.backup_action=="verify":
                from .core.checkpoint import verify_checkpoint
                report,_=verify_checkpoint(args.vault,private_state=args.private_state,checkpoint_dir=args.checkpoint_dir)
                emit(report)
                return int(not report["ok"])
            if args.backup_action=="restore":
                from .core.checkpoint import restore
                emit(restore(args.vault,args.installation,confirm=args.confirm,private_state=args.private_state,checkpoint_dir=args.checkpoint_dir))
                return 0
        if args.command == "corpus-audit":
            if args.destination is not None or args.collection is not None:
                raise ValueError("corpus-audit is independent of installation, collection and destination")
            from .core.corpus_audit import execute as execute_audit
            return execute_audit(args)
        listed_urls = None
        if args.command in {"add", "stage"}:
            if args.from_file:
                if args.destination is not None:
                    raise CoreError("URL-list ingestion is a local batch; remote destinations accept one capture")
                # Read and validate the whole list once, on the invoking CLI.
                # Send exact URLs rather than a filename or stdin to a running service.
                listed_urls = load_url_lists(args.from_file, sys.stdin.buffer)
                args.inputs.extend(listed_urls)
            if not args.inputs and not args.root:
                command_parser.error("select at least one input, a named root or a nonempty --from-file URL list")
        from .acquisition.model_download import model_download_consent
        if args.command == "model":
            if args.destination is not None or args.collection is not None:
                raise CoreError("model preparation selects no library, collection or remote destination")
            from .acquisition.model_download import DEFAULT_MODEL, ensure_default_model
            with model_download_consent(lambda: _approve_model_download(args.yes)):
                path = ensure_default_model()
            emit({"model": DEFAULT_MODEL, "path": str(path)})
            return 0
        if getattr(args, "download_model", False) and (args.destination is not None
                or args.command == "stage" or (args.profile not in {"audio", "video"}
                and not getattr(args, "youtube_audio_fallback", False))):
            raise CoreError("--download-model requires explicit local audio/video or YouTube audio fallback")
        if args.command == "completion":
            if args.destination is not None or args.collection is not None:
                raise CoreError("completion does not select a destination or collection")
            sys.stdout.write(completion.shellcode(args.shell))
            return 0
        if args.command=="index" and args.index_action in {"run","consolidate","dossier","check"}:
            from .semantic_cli import run,run_consolidation,run_dossier,run_check
            if args.default_collection and args.collection is None and args.index_action!="check" and not args.destination:
                with open_read_snapshot(args.installation) as (source, db):
                    args.collection=select_collection(local_installation_actor(db).collections,
                        library=source.library,cwd=Path.cwd(),db=db,fallback=args.default_collection)
            result={"run":run,"consolidate":run_consolidation,"dossier":run_dossier,"check":run_check}[args.index_action](args)
            emit(result)
            return int("error_code" in result)
        if args.destination is not None or args.command in {"destinations","capture-status","retry-remote","discard-remote"}:
            from .remote_client import execute_remote
            if args.command!="destinations" and args.destination is None:
                raise CoreError("select a named remote destination with --destination")
            result=execute_remote(args)
            if args.command=="get":
                sys.stdout.write(result["markdown"])
                sys.stdout.flush()
                print(json.dumps({k:v for k,v in result.items() if k!="markdown"}),file=sys.stderr)
            else:
                emit(result)
            return 0
        if args.command in {"serve","inspect"} and args.collection is not None:
            raise CoreError("this command does not accept --collection")
        if args.command == "serve":
            from dardatech_platform.service_logging import configure_service_logging
            from .server.runtime import serve
            configure_service_logging("docsrc")
            try:
                serve(args.installation,args.port,lan=args.lan,authentication=args.auth,
                      auto_download_models=not args.no_auto_download_models)
            except RegistryVersionMismatch as exc:
                logging.getLogger("docsrc.server").error("Service could not start. %s", exc)
                return 1
            except Exception as exc:
                logging.getLogger("docsrc.server").error(
                    "Service could not continue (requested port %d); check installation and listener",
                    args.port, exc_info=exc,
                )
                return 1
            return 0
        if args.command == "inspect":
            with model_download_consent(lambda: _approve_model_download(args.download_model)):
                packet = produce(file_request(args.input.expanduser().absolute(), args.profile, (), False,
                                              preserve_layout=args.preserve_layout, page_markers=args.page_markers,
                                              language=args.language, transcription_model=args.transcription_model,
                                              continuous_context=args.continuous_context))
            if isinstance(packet, tuple):
                raise CoreError("inspect is for single local document or image representations")
            structure = next((json.loads(a.data) for a in packet.assets if a.role == "structure"), None)
            emit({"identity": asdict(packet.identity), "metadata": packet.metadata.record(),
                  "coverage": packet.coverage, "structure": structure,
                  "artifacts": [a.manifest() for a in packet.assets]})
            return 0
        if args.command == "transfer" and args.transfer_action=="import":
            if args.collection is not None:
                raise CoreError("import obtains its collection from the verified bundle")
            from .core.collection_transfer import import_transfer
            emit(import_transfer(args.bundle,args.target))
            return 0
        if args.command == "transfer" and args.transfer_action in {"send-split", "receive-split"}:
            if args.collection is not None:
                raise CoreError("SSH transfer obtains its collection from the prepared split")
            if args.transfer_action == "receive-split":
                from .core.server_transfer import receive
                emit(receive(args.target, sys.stdin.buffer))
            else:
                emit(_send_split(args))
            return 0
        if args.command == "transfer" and args.transfer_action == "commit-split":
            if args.collection is not None or args.destination is not None:
                raise CoreError("commit-split selects the local collection from the saved workspace")
            from .core.server_transfer import commit
            handoff = json.loads(read_regular(args.handoff, 16384))
            if not isinstance(handoff, dict):
                raise ValueError("invalid transfer handoff")
            emit(commit(args.installation, args.workspace, handoff.get("handoff", handoff)))
            return 0
        if args.command == "init":
            installation = initialize(args.installation, args.library, collection=args.collection)
            if not os.environ.get("DOCSRC_INSTALLATION") and not defaults.path().exists() and (
                    installation.state == platform_state().resolve() or not (platform_state()/"registry.sqlite3").exists()):
                try:
                    defaults.use(installation.state, args.collection, first=True)
                except (CoreError, OSError, sqlite3.Error) as exc:
                    print(f"doc: Installation initialized, but user defaults were not saved ({exc}). "
                          "Retry with doc --installation PATH config use.", file=sys.stderr)
            emit({"installation_id": installation.id, "state": str(installation.state),
                  "library": str(installation.library)})
            return 0
        if metadata_read_command(args):
            with open_read_snapshot(args.installation) as (installation,db):
                return execute_metadata_read(Library(installation,db),args)
        try:
            with open_installation(args.installation) as (installation, db):
                # Only a new offline writer owns abandoned polls. Commands
                # routed to the running service must leave live leases alone.
                if args.command=="poll":
                    from .core.installation import require_migration_ready
                    from .connectors.scheduler import recover_interrupted_polls
                    require_migration_ready(installation)
                    recover_interrupted_polls(db)
                with model_download_consent(lambda: _approve_model_download(getattr(args, "download_model", False))):
                    return execute(Library(installation,db),args)
        except WriterActive:
            if args.command in {"transfer","migrate-legacy","cleanup-legacy","prune"} or (
                    args.command=="backup" and args.backup_action!="git"):
                raise CoreError("stop this installation's service before offline transfer, legacy migration, cleanup or checkpoint")
            from .server.local import DESCRIPTOR, route_cli
            if not os.path.lexists(args.installation.expanduser()/DESCRIPTOR):
                raise CoreError("another local command owns the writer; retry after it finishes (metadata reads remain available); no local fallback")
            return route_cli(args.installation, argv, listed_urls=listed_urls,
                             default_collection=args.default_collection if args.collection is None else None)
    except (CoreError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"doc: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
