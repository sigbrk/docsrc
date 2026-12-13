# Legacy ingest-source migration

**In-place adoption, or an isolated copy; never a move.** The migration targets the old schema supplied by the operator and the source script's actual `reference/.ingest/index.sqlite` and vault layout. It does not invoke the old extractor or the network, write to the legacy DB, remove old files, or directly insert legacy rows into the new registry. With `--in-place`, canonical notes and eligible immutable evidence are registered at their exact existing paths, without rewriting the notes or duplicating the corpus. Private metadata, legacy evidence outside the owned tree and a verified copy of the legacy database are retained separately. Derived author/tag/search indexes are rebuilt by the core.

## Full-corpus preservation audit

The audit tool is independent of the registry and does not need `doc init`. It inventories **every** path under the existing vault's root-level `reference/` (including Git-ignored files, hidden directories, empty directories and the old SQLite database/sidecars). It hashes file contents using streaming SHA-256, records relative paths with exact case, object type and permission bits, and records symlink targets without following them. It ignores timestamp-only changes; the before/after check is not an atomic filesystem snapshot, so stop all vault writers and sync processes. External symlink target contents, external raw roots and paths outside `reference/` are not covered. Keep the Git checkpoint and a separate backup including ignored/untracked data; an inventory is not a backup.

```sh
umask 077
VAULT="/absolute/path/to/existing-vault"
AUDIT="$(mktemp -d "${TMPDIR:-/tmp}/docsrc-audit.XXXXXX")"
doc corpus-audit snapshot --vault "$VAULT" --output "$AUDIT/before.json"

# Inspect and commit the current reference tree in Git if desired.
# Make the intended changes, then take the second snapshot:
doc corpus-audit snapshot --vault "$VAULT" --output "$AUDIT/after.json"
doc corpus-audit compare "$AUDIT/before.json" "$AUDIT/after.json" \
  --output "$AUDIT/diff.json"
```

Comparison reports exact additions, removals (including renamed paths) and modifications (including type, permission, link-target and same-size content changes). A clean comparison returns exit code 0; a discrepancy or incomplete audit returns nonzero. Pass `--allow-additions` only when you intentionally permit new paths: it still fails on any removed or modified baseline entry and reports all additions. Alternatively, `doc corpus-audit verify "$AUDIT/before.json"` creates an after snapshot and diff in a new private temporary directory. Omit `--output` on snapshot to create a private temporary directory automatically. The reports must live outside the vault, are never overwritten, and can be retained outside temporary storage for later verification. Temporary directories are not durable backups.

No checkout is required. If the installed CLI is older, use the preview build without replacing it:

```sh
uv tool run --isolated \
  --from "git+https://github.com/sigbrk/docsrc.git@obsidian-legacy-migration" \
  doc corpus-audit snapshot --vault "$VAULT" --output "$AUDIT/before.json"
```

Or install that branch using the [GitHub uv tool workflow](../README.md#currently-available-u1u2-foundation) and check `doc --version`. The standard-library script is also available at `src/docsrc/core/corpus_audit.py` for developers with a checkout.

Every CLI `migrate-legacy --apply` automatically takes a fresh complete before/after inventory, attempts the post-check even if migration fails, and refuses to report successful migration if the original reference tree changed or the scan was incomplete. It prints the external audit directory on stderr and records paths in the successful migration result. Use `--baseline "$AUDIT/before.json"` to fence apply against your earlier manually captured state and `--audit-dir "$AUDIT/apply"` to choose a **new** external report directory rather than the automatic temporary one. Both import modes require the original reference tree to remain unchanged throughout adoption. In-place adoption does not rewrite canonical notes.

## Optional pre-migration filename cleanup (in the existing vault)

Old X/Twitter embed versions could save a post under a filename containing a literal newline or tab. These are legal POSIX filenames, but awkward in Obsidian links and shell tools. The migrator reads them without rejecting the corpus. To clean them up in place, use the separate, explicitly authorized preparation phase below. This does not require an initialized Docsrc installation, and does not adopt the vault or relocate its root-level reference folder.

Stop Obsidian, the old ingestor, the new Docsrc service, and sync/other writers. Back up the vault, including ignored files. Take the full-corpus baseline above. Close and checkpoint the old SQLite database so there are no WAL, SHM or rollback-journal sidecars. Run:

```sh
doc migrate-legacy --vault "$VAULT" --normalize-paths --plan \
  --baseline "$AUDIT/before.json" --audit-dir "$AUDIT/path-cleanup" \
  > "$AUDIT/path-cleanup-plan.json"
jq '{can_apply, issues, renames, registry_updates, edits: [.edits[] | {path,kind,links}]}' \
  "$AUDIT/path-cleanup-plan.json"
```

The planner operates on legacy reference Markdown filenames with control characters or Unicode line separators: replace those characters with spaces and collapse whitespace, without changing case or ordinary filenames. It blocks collisions (including Unicode/case-folded collisions), malformed directories/non-note evidence filenames, unsafe Obsidian targets, and ambiguous recognized backlinks. Historical files under `reference/.ingest/backups/` are preserved at their exact existing paths, including malformed names. They are listed in `preserved_backup_paths`, not treated as cleanup blockers, and remain fully subject to the byte-for-byte audit. It never renames raw sources/captures or rewrites their bytes. Existing file paths must be real regular files. The plan records every rename, exact old/new file hashes, prepared link/registry replacements, and recovery copies in the private external directory. The original database is never opened by the planner; path-column updates are prepared on an integrity-checked copy. All legacy SQL row data other than the affected path fields is retained.

Only proceed if `can_apply` is true and `issues` is empty. An exit status of 1 from planning means the saved report contains blockers, not that cleanup was performed. Inspect the exact saved plan with `jq '{can_apply, issues}' "$AUDIT/path-cleanup/plan.json"`. Do not edit the plan, its digest or its approval fields. After resolving any blockers, generate a fresh plan in a new external directory (if the corpus was intentionally changed, review and capture a new baseline first).

Inspect the plan, then confirm exactly that digest. This operation deliberately changes the original legacy vault, unlike the ordinary copy importer. Markdown backlinks to renamed notes (including recognized relative/short/extensionless wikilinks and encoded inline Markdown links in ordinary notes elsewhere in the vault) are repaired, preserving the displayed label/anchor. Code blocks and inline code, immutable raw evidence, symlinked paths, plugin configuration, nested Docsrc libraries and non-Markdown link formats are not rewritten; review unsupported link formats such as canvas nodes and Obsidian bookmarks before cutover. User-created note names and folder casing are unchanged. No other text is rewritten.

```sh
DIGEST="$(jq -r .digest "$AUDIT/path-cleanup-plan.json")"
doc migrate-legacy --vault "$VAULT" --normalize-paths --apply \
  --audit-dir "$AUDIT/path-cleanup" --confirm "$DIGEST"
```

Apply verifies the plan, source and payload hashes before writing; publishes cleaned filenames without overwriting destinations, changes only planned link/index bytes, verifies the complete reference tree and checks changed external backlink notes. It retains recovery copies, not a full vault backup. If interrupted, stop all writers and rerun the same confirmed apply: only a mixture of the approved old/new states is accepted, and an unexpected change requires manual reconciliation. Keep the private plan directory until the full upgrade has been verified.

Audit against your **original** baseline and approved plan (not an unconditional rename exclusion):

```sh
doc corpus-audit verify "$AUDIT/before.json" \
  --cleanup-plan "$AUDIT/path-cleanup/plan.json" \
  --allow-additions --audit-dir "$AUDIT/post-cleanup"
```

The audit reports approved renames and exact approved before/after edits separately. An arbitrary new path with equal content is not an approved rename; missing destinations, duplicate old names, altered bodies and unrelated modifications/deletions still fail. The audit remains scoped to reference; apply separately checks the planned backlink edits outside it. For a subsequent ordinary migration, use the cleanup result's after snapshot as `--baseline`, or specify the original baseline and `--cleanup-plan "$AUDIT/path-cleanup/plan.json"`. This preserves the chain from the original corpus. Filename repair alone does not register the corpus; complete the adoption below.

## Before migration

1. Back up the old vault and any external raw roots, and stop the old ingestor, its Obsidian plugin, and other writers/sync activity while planning and importing. The tool copies the SQLite database into private temporary storage and only opens that copy. It refuses a nonempty WAL or rollback journal rather than silently missing transactions. Provide a consistent checkpointed copy with `--db PATH` if necessary.
2. For in-place adoption, initialize a **fresh private installation outside the vault**, with the existing vault itself as the library root and collection `reference`. Do not initialize a nested library. If the existing vault is already bound to another installation, inspect the binding rather than deleting it. Ordinary CLI/service work is fenced until adoption is verified. For an isolated copy instead, initialize a separate empty library and omit `--in-place` in both plan and apply.
3. Stop any running Docsrc service during migration. Use the same installation and collection for plan and apply. Enable author views after the bulk import, not before.

```sh
umask 077
VAULT="/absolute/path/to/old-vault"
STATE="$HOME/.local/state/docsrc-vault" # on macOS, use a private path under ~/Library/Application Support
doc --installation "$STATE" init --library "$VAULT"

DOCSRC_MAX_ARTIFACT_MIB=0 DOCSRC_MAX_PACKET_MIB=0 \
  doc --installation "$STATE" --collection reference migrate-legacy \
  --vault "$VAULT" --in-place --plan > "$AUDIT/adoption-plan.json"
```

If old books use named external raw roots, include each approved physical directory explicitly: `--raw-root books-external=/absolute/path/to/books` (use the actual old root name from `raw_source_index` / `ingest_files.raw_root`). The built-in vault raw roots follow the old script's category directories. The migration never blindly opens an arbitrary old original_path or follows symlinks. In-place planning also recovers stale raw/media/capture locators by exact recorded SHA-256 from inventoried vault raw/assets/media and historical backup files. The plan records recovered paths in `recovered_evidence`; existing files with conflicting bytes, unsafe symbolic paths, unknown external roots, and truly missing originals still block apply. A matching backup is copied into managed evidence rather than registered under `.ingest`. Missing canonical notes are not inferred from similarity or recreated automatically.

For inputs above the default 25 MiB artifact / 100 MiB packet admission policy, set the trusted process configuration for both plan and apply, for example `export DOCSRC_MAX_ARTIFACT_MIB=0 DOCSRC_MAX_PACKET_MIB=0`. In-memory and generated Markdown, artifact-count and staging quotas remain applicable.

## Inspect and apply

The report contains source DB SHA-256, counts for all 16 supplied tables, canonical note/identity mappings, exact file digests, per-note warnings, unmatched legacy rows, blockers, target conflicts and a plan digest. Treat it as private: old source paths, historical failure messages, metadata and note-related DB evidence may contain personal information. A dry run writes nothing to either source or target registry.

Review `can_apply`, `issues`, `target_conflicts`, `unmapped`, and all warnings. Existing target identities owned by another request, conflicting status IDs/handles, dangling accepted records and bad raw hashes are not silently overwritten or guessed. Unmapped raw-source-index rows may simply be unprocessed raw files. A missing canonical note is not reconstructed from a guess. In-place mode requires a complete, unblocked plan. Its reference inventory accounts for every file, including retained legacy state, old generated pages, unassociated raw files and sidecars. Review retained files and resolve unassociated active Markdown and accepted-record blockers before applying. Only an isolated copy import permits `--allow-partial`.

If the operator confirms that old originals or notes were deleted before migration, add `--reconcile-stale` to **both** in-place plan and apply. This retains existing extracted notes and records exact expected hashes and missing original/capture locators without manufacturing artifacts. Genuinely absent indexed notes and unmapped accepted rows remain in the complete archived database and the reconciliation report, not newly created notes. If two existing notes have the same original file SHA-256, one (prefer the document) retains the native `file` identity, while other representations retain their exact paths and receive distinct stable legacy identities, linked by the recorded original identity. Non-file identity conflicts, present original hash mismatches, unstable reads and unsafe paths still block adoption. External evidence reads get bounded retries for iCloud hydration. Inspect `.reconciliation` in the new plan before confirming its digest. This policy does not modify the old database or exclude any present file from the corpus integrity audit.

```sh
DIGEST="$(jq -r .digest "$AUDIT/adoption-plan.json")"
# If filename cleanup was performed, use the verified post-cleanup snapshot instead.
BASELINE="$AUDIT/before.json"
DOCSRC_MAX_ARTIFACT_MIB=0 DOCSRC_MAX_PACKET_MIB=0 \
  doc --installation "$STATE" --collection reference migrate-legacy \
  --vault "$VAULT" --in-place --apply --confirm "$DIGEST" \
  --baseline "$BASELINE" --audit-dir "$AUDIT/adoption-apply" > "$AUDIT/adoption-result.json"
```

Use exactly the same root and optional policy flags as the plan. The plan is recomputed; the confirmed digest binds the source snapshot, destination, expected file hashes and packet fingerprints. Every packet is rebuilt and checked before Save, with verified version receipt. The same plan and request IDs resume a partially completed import; changed bytes require a new plan and explicit reconciliation rather than replacing an earlier imported version. A run can commit earlier valid items before a later error; it is resumable, not a single giant SQLite transaction.

### Failed inputs

Legacy failures are reported with their original ledger fields. To retain valid unmatched failed inputs privately as new unacquired retry candidates, add `--stage-failed` to both plan and apply. Screenshot/clipping retries additionally need an explicit `--vision-model` (for example `codex,provider/model`). Nothing is processed until a later review acquisition. Existing staging limits apply. This is not an automatic replay of the old failure counter or a paid model call.

## What is carried forward

| Legacy data | New treatment |
|---|---|
| ingest_files and raw_source_index | Exact original bytes with verified old digest; relevant original ledger/index rows kept as evidence. |
| tweet_note_index, tweet_catalog | Canonical archived tweet body; native status ID when consistent, otherwise provisional screenshot identity. |
| tweets, tweet_sources, tweet_screenshot_duplicates, tweet_source_links, tweet_evidence | Exact associated rows, original screenshots, supported extraction-cache JSON and conservative date/author evidence. |
| tweet_live_captures, tweet_capture_refs | Exact content-addressed JSON captures, ID/hash validation, available referenced media. |
| tweet_aliases | One canonical source; exact available alias note bytes retained as evidence, not silently discarded. |
| author_source_index, note_tags | Preserve metadata, source dates and tags; use the old index attribution if note author is missing. Legacy resolution methods/confidence remain in the evidence. |
| tweet_registry_meta | Private report; derived registry metadata not copied into the new schema. |

In-place mode adopts exact legacy note bytes (including unrecognized frontmatter) as the canonical Markdown and registers eligible attachments at their original paths. A verified logical representation permits export, embeds, and later native revisions at the same canonical path. Isolated copy mode instead keeps exact old note bytes as a separate `legacy_note` artifact and renders a new canonical note. Both modes preserve resolved direct local asset links. Legacy extraction metadata remains `legacy_registry` evidence. Old data is not presented as freshly verified live provider retrieval. Historical acquisition times are used when timezone-qualified; unknown publication dates remain unknown, particularly screenshot dates lacking visible year evidence.

Limits: old generated author/year pages remain unchanged and are not imported as sources; use the new generated views after the preservation audit; direct legacy section files and their original bytes are retained but nested section/cross-note links may need reconciliation. Missing/ambiguous linked attachments are reported; unindexed arbitrary personal notes, unreferenced raw files and orphan accepted records are not silently imported. The legacy database remains the authoritative evidence for anything not admitted. The tool is tested against the supplied schema, not the operator's actual DB or full vault (neither was provided).

## Verify before cutover

```sh
doc --installation "$STATE" --collection reference doctor --deep
doc --installation "$STATE" --collection reference library list
doc --installation "$STATE" --collection reference library views
```

Require `migration_complete: true`, `reference_audit.ok: true`, matching active-source/catalog/receipt counts, and no managed artifacts under `.ingest`. The private installation contains `legacy-reference-index.sqlite` (a verified copy) and `legacy-adoption-reference.json` (the full retained-file classification). Do not move the legacy tree yet if any links or retained files need it. `doctor` counts unchanged, inventoried legacy generated Markdown views separately under `ignored_untracked_counts`; edited or unknown pages remain findings. Retained unregistered legacy state, raw sources and assets are still reported for review. Known regular filesystem metadata (such as `.DS_Store`), empty directory placeholders, and `.ingest-generated` markers in legacy book and document sidecar directories are counted separately under `ignored_untracked_counts`, not reported as findings. Registered files, unknown hidden files, symlinks, original raw files, and unregistered notes or assets are still checked. These doctor-only exclusions do not change the full-corpus integrity audit or checkpoint inventory. Compare result receipts and original inventory, inspect representative tweets (including aliases and screenshots), documents, books, transcripts and attachments, and resolve any reported missing links/records. Configure the renamed Obsidian plugin against this installation and test paste, Save, Stage, duplicate/retry and server/mobile use. Do not retire the old data or plugin installation until the operator explicitly approves. This is separate from Docsrc's same-schema collection transfer. Use the verified checkpoint workflow below for periodic registry recovery.

## Periodic registry checkpoints (Git)

Keep the **live** state directory outside the vault and all synchronization folders. After verified adoption, use the offline checkpoint command from the same installation. Stop the Docsrc service, Obsidian, ingestion jobs and sync writers before taking the checkpoint, and keep them stopped until the matching Git commit is made.

```sh
doc backup
doc backup verify --vault "$VAULT"
```

This writes two stable, lowercase paths for the complete installation, including every collection:

- `.docsrc/checkpoints/registry.sqlite3`: a standalone SQLite backup including committed WAL transactions, with stored service/consumer credential tables emptied and deleted pages compacted. The live DB is never replaced or modified.
- `.docsrc/checkpoints/manifest.json`: the exact database hash, installation identity, complete collection/asset path and content inventory, generated-view ownership and required private staging hashes.

Each publication prepares both files before replacing the previous pair, and publishes the manifest last. A crash between replacements may leave a mismatched pair; verification refuses it. Keep the previous valid Git commit and move an inconsistent pair aside before recreating it. Do not open the checkpoint DB read-write.

Verify before staging the checkpoint pair for Git, together with the corresponding corpus changes, `.docsrc/assets/`, and `.docsrc/installation.json`. The manifest includes Git-ignored files in the collection/asset trees. Git alone is not a backup of ignored files: separately back them up or explicitly track them. Personal notes outside collections, external raw inputs, host preferences, the private legacy DB archive, and uncommitted private work are outside the checkpoint scope. The checkpoint contains private corpus metadata/content and may contain user-supplied URLs; use a private repository. It is not a secret-scrubbing tool.

```sh
git -C "$VAULT" add -f -- .docsrc/checkpoints/registry.sqlite3 .docsrc/checkpoints/manifest.json
# Stage and review the matching corpus, asset and marker changes, then commit.
```

The portable manifest checks paths, types, bytes and symbolic link targets, not directory permissions or empty directories (which Git does not preserve). Checkpoint verification is independent of a running or initialized installation. It checks the checked-out files, not the Git index or remote repository. Use a verified checkout plus separately backed-up ignored files for recovery.

### Recovery into a fresh private state directory

Only recover from your own trusted checkpoint. Stop and retire the previous writer: this is disaster recovery, not cloning an installation or transferring ownership. Restore the matching corpus checkout first. The restore command verifies the database and every inventoried corpus file before publishing a new private state directory. It refuses an existing destination.

```sh
doc backup verify --vault "$VAULT" > "$AUDIT/checkpoint-verify.json"
doc --installation "$HOME/Library/Application Support/docsrc-restored" backup restore \
  --vault "$VAULT" --confirm "$(jq -r .digest "$AUDIT/checkpoint-verify.json")"
```

Check `restore_ready` before restoring. If private staging payloads exist, the checkpoint records their hashes but never copies their bytes into the vault. Back up the private state's `staging/` separately; pass `--private-state /path/to/private-backup` to verification and restore. The backed-up payloads must match the recorded hashes. The checkpoint includes database metadata about private candidates. Restore preserves the installation ID and all accepted source/version IDs, restores generated-view ownership, pauses connectors and active consumer subscriptions, and requires credentials to be reissued. Reconfigure host-specific preferences and preserve old migration evidence separately. It does not restore a full operating-system installation or edit existing corpus files.

## Post-adoption cleanup

Complete legacy link repair before semantic indexing publishes visible note
projections. The cleanup operation deliberately refuses to rewrite indexed
projections. Use the explicit cleanup plan, verify its digest, then run
`doc doctor --deep` and `doc index preflight` before spending model tokens.
The link audit reuses a scoped path index across the corpus; ambiguity and
unresolved-link diagnostics retain their original semantics.

After the preservation audit and a verified checkpoint, retire the old ingestor and move its private .ingest state to a private archive. Legacy views may be archived separately after inspecting the replacement views.

```sh
doc library views
# Generates reference/authors/ and enables automatic refresh.
# Older Docsrc _authors pages are safely replaced using their exact manifest.
ARCHIVE="$HOME/.local/share/docsrc-legacy/retained"
DOCSRC_MAX_ARTIFACT_MIB=0 DOCSRC_MAX_PACKET_MIB=0 \
  doc cleanup-legacy --archive "$ARCHIVE" --plan > "$AUDIT/final-cleanup.json"
jq '{summary, retained, archives: [.archives[].path]}' "$AUDIT/final-cleanup.json"
DOCSRC_MAX_ARTIFACT_MIB=0 DOCSRC_MAX_PACKET_MIB=0 \
  doc cleanup-legacy --archive "$ARCHIVE" --apply \
  --confirm "$(jq -er .digest "$AUDIT/final-cleanup.json")"
doc doctor --deep
doc backup
doc backup verify --vault "$VAULT"
```

Stop Obsidian, the service and sync writers for plan/apply. Cleanup archives only unchanged, inventoried, unregistered legacy raw/asset files for which a conservative Markdown reference scan finds no references (including personal notes). Copies verify before originals are removed; linked or changed candidates remain in place. Archive files and the receipt outside the vault require a separate backup. There is no automatic deletion or re-ingestion.

The plan identifies recoverable book links using already verified relocated original digests and unique raster image members in owned EPUB files. Confirmed repairs use ordinary Docsrc versioning: source identity and current canonical path stay unchanged, original note bytes survive in history, and recovered images are registered assets. No new network fetch or external book mutation is required. Existing unresolved legacy links that cannot safely be recovered are explicitly listed in the confirmed plan and then bound to current note path, hash and exact target. Doctor reports those separately from new failures. The verified checkpoint preserves the current acknowledgements. All historical artifacts still receive deep integrity checks. No repair can be inferred for an ambiguous EPUB member or unavailable original; such links remain unresolved.

### Cloud-sync conflict copies

Docsrc verifies its own generated author pages against their private manifest. An iCloud-style numeric conflict copy such as index 2.md or 2026 2.md is not an independent source. Exact byte-identical copies are counted under ignored_untracked_counts; divergent copies with the same generated author/year header are reported separately as generated_view_sync_conflict. Unknown or edited non-generated files still require review.

With Obsidian and sync writers stopped, archive recognized copies outside the vault:

```sh
doc library views --archive-conflicts "$HOME/.local/share/docsrc-legacy/view-conflicts"
doc library views
doc doctor --deep
doc backup
doc backup verify --vault "$VAULT"
```

Archival preserves exact copies (including divergent versions) under digest-qualified paths, verifies bytes before removing a vault copy, and never archives a registered artifact or unrelated note. The refresh now leaves unchanged pages untouched and only regenerates changed pages; existing iCloud conflicts or conflicts subsequently created by sync are not silently deleted. This is a read-only doctor classification, not a corpus/checkpoint exclusion.

### Remove redundant files without archiving

Prefer pruning verified duplicates and replaced generated views over maintaining redundant archives. Stop Obsidian, the service and synchronization writers:

```sh
doc prune --plan > "$AUDIT/prune.json"
jq '{summary, retained}' "$AUDIT/prune.json"
doc prune --confirm "$(jq -er .digest "$AUDIT/prune.json")"
doc doctor --deep
doc backup
doc backup verify --vault "$VAULT"
```

Only exact verified source duplicates and disposable generated views are eligible by default. The command rechecks the plan, hashes and surviving copies, and preserves files potentially referenced by retained notes. It creates no archive. Numeric book conflict copies must match the same source's current or historical registered Markdown; different content is retained. For recognized divergent generated view conflicts, an operator who knows the pages contain no wanted edits may additionally use --discard-generated-conflicts on both plan and confirmation. Previously archived generated conflict pages can be deleted when no intentional edits need preserving; they are not required for checkpoint recovery.
