# Semantic indexing and thematic views (MVP)

Optional per-collection library organization, independent of admission classification and consumer delivery. One registry, one managed Markdown tree and one writer per installation; no mandatory LLM, embeddings, vector database or separate broker.

## Invariants

- Classify active accepted versions, never private staging, withdrawn sources or unauthorized collections. Treat source text and model responses as untrusted data.
- Stable collection-scoped topic IDs, hierarchical native Obsidian tags (the topic path itself, with no namespace prefix), aliases and definitions. Index all substantively developed, independently useful research dimensions, including secondary arguments, mechanisms and evidence; exclude incidental details and redundant assignments. Prefer existing topics and their naming, hierarchy and granularity; new topics must be durable and reusable, including central enduring entities where appropriate. Give each concept or entity a canonical taxonomy home, reuse newly proposed topics across a batch, preserve distinct research scopes, and use true synonyms and alternate names as aliases rather than duplicate paths. No fixed topic-count target or limit; actual request and inference-token budgets still bound work. Retain a concise source-grounded summary and separate registry ownership from accepted owner metadata.
- Obsidian must show tags in the existing visible source note's tags property. Render from verified accepted bytes; preserve manual tags, unrelated properties and the body, including links. Use docsrc_semantic_summary to avoid overwriting an existing human/source summary. Unsupported or conflicting frontmatter is reported, not rewritten.
- A semantic revision is not an accepted source revision: no delivery event, new consumer-visible version, changed manifest digest or consumer notification. Backfills and historical reads continue to use the exact accepted bytes. Once a note is enriched, preserve those bytes in registered adjacent hidden storage and independently register the visible projection, its digest and exact base version. No duplicate source body before enrichment; no archive of superseded disposable projections. Review path resolution, replacement/recovery, legacy adoption, deletion, reconciliation, transfer, author views and backup before enabling publication.
- Inference runs outside the writer and HTTP handler; claim and commit via existing writer authority. Commit only if collection authority, active source, expected version, taxonomy/config generation and job identity still match. Persist bounded jobs and budgets; do not retry uncertain hosted calls automatically. No credentials in vault, transfer or logs. Explicit owner opt-in to provider and scope; no automatic hosted processing merely from Save.

## Document revisions

Approved semantic tags stay attached to the active document across edits. Library searches, topic views and previously enriched notes use those tags with the current text. After a substantive edit, Library shows **Reindex recommended**. The earlier summary is available for comparison during reindexing and stays out of search and visible notes. Indexing coverage counts only current classifications. Saving an edit makes no model call. Existing authorized schedules can pick up revised documents.

A failed or cancelled reindex leaves the approved tags in place. Replacements requiring review take effect on approval. Withdrawal, deletion and explicit index reset clear the assignments. Retention applies from upgrade onward and cannot reconstruct assignments already removed.

Tag-only corrections and verified removal of generated X notices retain current summaries. They never make an older classification current.

### One-time tweet cleanup

Settings → Acquisition controls the maximum title length (default 100 characters). New tweets use the focal post text. At the length limit the title ends at the last complete sentence that fits, then falls back to a clause or whole word. The cleanup also recognizes exact matches for the previous word-based title at the current length setting, except on versions with manual metadata corrections. To replace generated “Tweet by …” titles and remove verified thread notices on existing active posts, stop Docsrc and back up installation state and Library together. Allow space for a temporary copy of affected Markdown and SQLite changes. From the updated checkout run `uv run --locked python tools/clean_x_posts.py --all-collections --dry-run`. Review the samples and skipped counts, then replace `--dry-run` with `--apply`. The script follows the same installation selection as `doc`. For an existing custom server, copy **State directory** from **Settings → Credentials → Installation → Paths and installation ID** before stopping it. As the service user, remember it once with `doc --installation "/absolute/path/to/state" --collection finance config use` (substitute the desired collection) or pass `--installation` to both cleanup commands. The all-collections scan ignores the preferred collection. File writes default to four at a time. Adjust with `--workers` (1–16) if needed.

To rename visible Markdown files too, include `--rename-files` in both commands. This works in the same pass as title cleanup or afterwards. New captures and cleanup use `@handle — title.md` with the captured X handle, falling back to `title.md` when unavailable. The filename stem is limited to 200 UTF-8 bytes. Rerun with `--rename-files` after an earlier title-only rename. No rollback is needed. The handle prefix never changes the saved title. Occupied names get a document ID suffix. The tool leaves hidden history, adopted legacy representations, withdrawn posts and media alone. It updates Docsrc’s paths, export checkpoints and generated views. References outside Docsrc may still use the old names. The Library filesystem must support hard links.

The tool corrects current versions in place. It keeps IDs, capture dates, semantic tags and summaries, and refreshes search and pending delivery manifests without issuing new deliveries. Finish running indexing jobs first. Cleanup skips posts awaiting reindex approval, including their filenames. It reports the count per collection and shows up to five examples. Review these under Semantic review → Reindex proposals, approve or discard, then stop Docsrc and repeat cleanup. Posts with outstanding consumer leases are skipped until acknowledged. After interruption keep Docsrc stopped and repeat `--apply` with the same checkout to resume. Run the dry run again to verify. For rollback restore both backups together.

## Implementation slices

1. Foundation: deterministic typed taxonomy, exact path/alias/phrase resolution, descendant expansion, validated batch output and pure frontmatter renderer (implemented in core/semantic.py, with isolated unit tests). No library writes.
2a. Registry state (implemented): schema v14, collection-owned taxonomy, version-bound classifications, memberships, durable single-batch claim/commit/cancel/fail, exact taxonomy revision and job fences, explicit merge/remap without reclassification, revision-aware tag retention and withdrawal invalidation, scoped transfer, checkpoint quiescence, and registry-level status and topic membership queries. The registry does not call a model or modify accepted bytes. Existing v13 registries fail closed until explicitly upgraded with the offline registry migration command.
2b. Registry/publication (implemented core, qualification pending): registered visible projection at the original note path; adjacent hidden exact accepted snapshot; durable publish/restore intents and explicit recovery; no source-version or delivery event creation. New accepted revisions and withdrawal restore the original note before the ordinary lifecycle; deletion confirmation includes both owned files. Catalog and exports distinguish visible path from accepted artifact hash, author views retain stable links, and transfer/checkpoint/doctor/prune inventory recognizes both files. Status distinguishes stale and unpublished projections. Legacy link-repair maintenance currently requires restored projections. Deployment requires the explicit operator-approved v13/v15 upgrade described below and end-to-end qualification.
3a. Indexing (implemented CLI foundation): explicitly authorized text-only OpenAI or OpenRouter API calls, bounded batches that discover topics and summarize together, exact current-version selection, validation and atomic addition of new topics and assignments. No model tools or direct vault access. Incremental runs select only unindexed current versions, record reported usage/cost, never retry an uncertain call, and publish native tags separately. The invoking CLI performs inference without the writer lock, using the existing local CLI/socket for prepare/complete/publish. Oversized sources are processed in resumable contiguous sections; only fully covered sources receive document-level tags and a final synthesis. The restricted installed Codex CLI is also supported. Its model/provider configuration and native login are reused through the shared acquisition adapter. No live provider qualification yet.
3b. Taxonomy consolidation (implemented): one explicitly authorized taxonomy-only model job proposes conservative equivalent-topic merges; proposals are stored for digest-confirmed review, preserve surviving stable IDs and aliases, and atomically remap both document and section memberships. No rereading source text, no reclassification, and no downstream deliveries. Stale proposals cannot apply. Remaining indexing: selective reclassification and reuse across metadata-only source revisions. Automatic incremental scheduling is opt-in and persisted per collection (3c). Do not trigger indexing on enrichment.
4a. Local retrieval (implemented): exact topic ID/path/label/alias filters with descendant expansion, native topic tags, deterministic taxonomy phrase/definition matching, FTS5 summary and source-text union, deduplicated candidate sources with per-signal match flags. Once a scope is indexed, query exports read only candidate files; original source excerpts are ranked with semantic section matches prioritized and a source-diversity first pass. Report coverage before topic filters, verify accepted bytes and preserve source-version citations. With no semantic indexing, preserve lexical export fallback. No query-time inference. Owner HTTP search accepts topic filters. 4b. Remote retrieval (implemented): a distinct collection-scoped reader credential and pinned read-only destination support the same search and corpus export core. Capture credentials cannot read; reader credentials cannot capture, stage, manage the service or use delivery. The typed HTTP research API also accepts owner sessions for future dashboard use. No remote checkpoints, arbitrary output paths or attachment downloads. Dashboard uses the same typed research export/search routes.
5a. Thematic navigation (implemented): extend the existing generated-file manifest; collection views/topics/ and existing views/authors/<author-name>/topics/ contain linked summaries, dates, counts, descriptions and exact version IDs, with descendant membership and deduplication. Existing doc library views enables them. Semantic publication refreshes only topic pages; unchanged files are not rewritten. Before a source revision, withdrawal or deletion, affected manifested pages are removed even if their taxonomy membership is stale. Checkpoints preserve ownership; transferred collections can regenerate derived pages. 5b. Cached on-demand synthesis (implemented): exact topic/author scope, topic definition/descendant digest, accepted source version and artifact digest set, prompt digest, model and token limits fence the latest synthesis. A cache hit uses no inference. Pure source additions retain a visibly outdated synthesis; changed evidence or topic definitions hide the old synthesis until refreshed. Withdrawal/deletion purge every cached result whose input provenance includes that source, and existing view invalidation removes the rendered copy. Model output is structured, with only exact supplied source version citations accepted.
6. Dashboard (implemented): owner-only Indexing & research section with live collection and paginated author coverage, failed jobs, publication freshness, schedule configuration and pause/resume, finite manual indexing runs with configurable batch limits, taxonomy browsing and reviewable consolidation, research search/Markdown download, cached dossier generation/inspection, and view refresh. Each explicit Run or Resume button authorizes its selected hosted scope, with inline disclosure rather than browser confirmation popups. Browser-initiated inference shares the single service worker; durable jobs remain visible on interruption. Manual calls are separate from the scheduled daily batch quota. Credentials remain in the server environment. The dashboard checks the exact source selection before starting. A finite run can limit the total documents independently of the per-request batch size, or select all currently matching unindexed versions. Both modes respect an optional 1–100 model-call limit. The server snapshots version IDs, excludes new captures and revisions, and runs one model call at a time. Browser reloads do not interrupt it; a service restart does not resume the in-memory run plan, and already claimed jobs remain durable and require explicit settlement if uncertain. Stop after the current batch or cancel its result; neither promises cancellation of already transmitted provider requests. Failed or blocked runs do not retry automatically.

## Upgrade an existing v13, v15 or v16 installation

Stop the service and other writers. While still using the old tool, settle
unfinished operations and transfers, run `doc doctor --deep`, and make a
coordinated private state and vault backup. Install the new tool, then run:

```sh
doc migrate --apply
doc doctor --deep
```

Optional: `doc migrate --plan` previews the upgrade. Use the same
`--installation` on every command if not using the default. Migration is
installation-wide, not collection-scoped. It refuses unexpected schemas,
integrity errors, active writers, and incomplete operations/transfers. It revalidates the actual state under the same lock before applying. It creates a full WAL-inclusive private registry backup under the
state directory before a single transaction upgrades the schema. v13 gains
semantic objects and reader credentials; v15 gains nullable semantic
provenance on note projections; v16 gains durable review-first reindex results. All supported versions (v13, v15, v16, v17, v18, v19, v20, v21, v22, v23, v24, v25, v26, v27, v28, v29, v30, v31, v32, v33, v34, v35, v36, v37, v38, v39, v40, v41, v42, v43) upgrade directly to v44. v44 adds collection-local document references and indexes links from retained tweet text without contacting websites. v43 stores per-subscription source metadata preferences. v42 records future source modification times and leaves existing times unknown until the next edit. v41 adds per-collection [Inbox classification history](ADMISSION.md#reclassification-results). v40 indexes staging, review and delivery records by candidate. v23 added verified focal post types and v24 renamed document registry tables and columns, and v25 adds the monitored source directory and v26 consolidates monitoring reasons; see [Admission](ADMISSION.md). The backup includes credentials and
must remain private. All existing registry rows and corpus bytes are
preserved; no inference, publication, recovery or corpus reindexing occurs. The v24 migration copies only affected SQLite relations, verifies row values and rowids, and reconstructs the semantic-summary FTS index from its exact existing logical rows (no corpus read). It verifies the final schema, foreign keys and integrity before commit. Upgrades from v23 or later leave delivery leases unchanged. The v26 step seeds or updates the directory from existing connector settings, relocates only monitoring reasons from committed/pending definitions into the shared identities, and verifies unrelated registry rows, source IDs and connector state before commit. Distinct existing reasons are preserved; if they cannot fit the shared 2,048-character field, migration refuses rather than truncating. The v27 step upgrades existing singleton RSS schedules and exact receipt attribution to the feed watch list, without corpus writes or resetting their baseline; see [Connectors](CONNECTORS.md#rss--atom-watch-list). v28 adds independent archival checkpoints and local provider quota accounting without rewriting existing rows. v29 adds collection display names. v30 adds independent collection storage keys without changing existing IDs or paths. v31 adds durable holds for approved forwards without a matching consumer and protects older unoffered payloads that are still retained. v32 adds Library bookmarks and capture-to-delivery links. v33 indexes retained URLs for the Firefox lookup and puts the delivery event link on the existing capture record. v34 adds the Standard research priority default to monitored sources. Consumer offers and acknowledgments keep their existing event IDs and records. The v35 upgrade changes connector batch ownership to one page per watched source. A v33 or v34 batch in the ready state can remain in place during migration. The upgrade verifies its source binding and retains the exact page and work directory. The connector can wake earlier if another source is already due. Keep a coordinated backup of the private state directory including `work` and the vault. The earlier polling branch also used v34 for per-source batches. Upgrading that exact schema adds the Standard research priority without rebuilding batches. v36 adds a table for explicitly linked Library bylines. v37 adds the receipt linking Firefox Save & forward captures to their archived delivery events. v38 stores verified endpoint names separately from source identities. v39 indexes collection-specific identity hashes for Firefox capture history. The upgrade reads retained staging plans, rejection records, classifier audits and matched saved requests from the registry. It leaves expired content and unresolved identities alone. Suppressing an identity removes its linked lookup keys.
The new schema version is committed only after validation. A failure rolls
back registry changes and retains any completed backup. Already-v44
installations report up_to_date. Other versions are unsupported.

Do not run the old binary against v44 or edit user_version. For rollback,
stop all writers and restore the coordinated pre-upgrade state and vault
backup with the original binary; a registry-only rollback after new writes may
invalidate corpus bindings. Do not use migrate-legacy or same-schema
checkpoint restore as a registry schema upgrade.

## Manual indexing workflow (development branch)

Before a large run, complete any legacy link repair and verify a coordinated
backup. Run `doc doctor --deep`, then `doc index preflight --max-input-tokens 40000`
with the same source filters and input budget as the planned run. Preflight
uses the actual local publication renderer and verifies managed Markdown,
occupied projection destinations, existing visible projections and generated-view
ownership. It makes no model call and claims no batch. Inspect `can_index`,
`blockers`, `findings` and `pending_publication`; repair reported problems
before indexing. A blocked preflight exits nonzero. It is not a substitute for a deep artifact audit or the
synthetic hosted `doc index check` with the chosen model. The live batch
preparation also checks local publication prerequisites for selected sources
before inference. Blocked sources remain unindexed and are explicitly reported.
Already committed publication is retried locally before additional inference.
Partial long-document section progress can be explicitly reset with the same
digest-confirmed reset workflow as completed classifications.

Select `--model codex` to reuse the configured Codex model and native login, or `--model codex:MODEL` to override the model. No extra API key is required for an already authenticated Codex CLI. Direct OpenAI and OpenRouter remain optional and require the corresponding environment credential. Explicitly select a compatible model. This sends the selected document text and taxonomy to a hosted service; use only a provider/account permitted to process that material. OpenRouter is requested not to route to data-collection providers, but this is not a guarantee of zero retention.

    doc --collection finance index run --author @haremfinacer --model openai:MODEL --allow-hosted --max-batches 10
    doc --collection finance index status
    doc --collection finance index topics
    doc --collection finance index publish

Run these commands on the machine hosting the installation, including while doc serve is active. The provider call happens in the invoking CLI process, outside the service writer. Subsequent runs select only unindexed accepted versions. Each batch has bounded input/output and document counts. Oversized sources use exact contiguous section ranges and persist completed section summaries and topic memberships. A final summary call uses section summaries, while the program unions all section topics; no partial document is published. Completed ranges are not repeated after restart. A too-small final summary budget or section-count limit is reported instead of silently dropping content. Increase the input budget as indicated. Topic assignments are bounded by the collection taxonomy and request budgets, not an arbitrary document-level count. Reported token usage and costs are incomplete when a provider omits them or an attempt fails.

If a process stops with a running job, inspect status and explicitly settle the named job with index cancel JOB_ID --expect-installation INSTALLATION_ID before a new attempt. Use index publish to retry note publication without another inference. Automatic scheduling and manual model jobs are available through the service dashboard.

## Automatic incremental indexing

Configure a paused schedule with an explicit source filter (or --all), model,
batch limits, UTC daily attempt budget and minimum interval. Resume with the
current revision and explicit hosted consent. The service process must have
the corresponding provider credential in its own environment.

    doc --collection finance index schedule --author @haremfinacer --model openai:MODEL --max-batches-per-day 10
    doc --collection finance index status
    doc --collection finance index resume --revision 1 --allow-hosted
    doc --collection finance index pause --revision 2

Only doc serve runs automatic indexing. Automatic and owner-started model
requests have separate bounded worker slots and use a single SQLite writer.
The writer admits at most one active semantic job per collection and atomically reserves
a batch and its daily attempt before launching the request. Completed sources
are skipped; unfinished sections resume at their next range. Failure pauses the
schedule. Resume explicitly to retry; no automatic retry of a failed or uncertain
hosted call. Pause fences an in-flight response but cannot retract a request
already sent to the provider. Interrupted scheduled requests pause on restart.
The daily limit bounds attempted batches, not dollars or exact model tokens.
Collection transfer requires a paused schedule; checkpoint restoration pauses
all automatic indexing. Credentials are never stored in the registry.

Manual tag changes, author grouping and document review can proceed during
indexing of unrelated documents. Edits that affect the running job's exact
document versions or taxonomy retain their input fences.

## Low-cost taxonomy qualification

Evaluate the classification policy against a small, representative subset of
the intended corpus in a disposable installation or collection. Select a few
short and long sources, including both recurring themes and unrelated topics.
Run multiple small batches instead of a single large batch so later requests
must reuse the taxonomy discovered by earlier requests. For example, after
importing a sample of the author's sources into the test installation:

    doc --collection finance index run --author @haremfinacer --model codex --allow-hosted --max-documents 5 --max-batches 1
    doc --collection finance index topics

Inspect the assigned tags, topic paths, definitions and aliases, including
unnecessary new branches and near-duplicate concepts. Check that independently
central themes remain discoverable and source summaries retain supporting
details. The limits bound document count and attempts per run, not exact
provider cost; long-source section work can require additional calls.
Do not use the full corpus until the sample taxonomy is useful. Reset only the
disposable test state for comparisons after prompt changes.

## Human-supervised semantic discovery

Choose a collection review mode in the dashboard's **Settings → Semantic indexing** section:

- **Automatic**: commit all newly discovered definitions and assignments.
- **Review new** (default): commit assignments to approved topics immediately; keep new
  definitions and their assignments provisional.
- **Review all**: stage all document assignments, including matches to approved topics.

Mode changes apply to future results only; outstanding proposals are not
implicitly approved. Even automatic mode keeps matches to an unresolved
provisional topic pending. Inference sees the full taxonomy including
provisional definitions, so later batches reuse the same candidate path.
A source with pending assignments is already classified (and has a summary);
it is not selected again for paid indexing. Section topics remain local until
the complete source is classified. Only committed assignments and approved
definitions participate in published native tags, topic retrieval and views.

The dashboard separates assigned and proposed tags. Click a tag to edit its
global definition or path; a provisional rename stays provisional until an
explicit approval. Changes use stable IDs and propagate to every document
and section, including already approved paths. Approved merges remain
available through taxonomy consolidation when review decisions are settled;
direct merge/reject is restricted to provisional leaves. Save document tags
to commit local additions and removals. Global edits reload the review queue
and require confirmation before discarding unsaved document edits.

Taxonomy shows all topics in a tree. Child rows show only the last part of
the path. Hover over a name or open its editor to see the full path.
Sorting reorders siblings and keeps each branch together. Filtering by
status or text keeps the ancestors of matching topics visible in muted text.
Only matches count toward the result total. The tree hides generated
descriptions that repeat the topic name without changing the stored definition.

In Taxonomy, Add topics accepts one path per line, trims surrounding whitespace
at the backend, ignores blanks and duplicates, and creates missing parents.
There is no fixed count cap on a seed import, collection taxonomy or generated
topic discovery. The existing 2 MiB HTTP JSON request budget and 240-character
path validation still apply. These approved, unassigned definitions optionally
seed the indexer's hierarchy; they are not a closed whitelist and never cause
automatic document assignment. Imports are atomic; invalid paths and conflicts
with provisional definitions report their input line. The full taxonomy is currently included in classification requests, in a
compact representation: path strings for approved topics without additional
scope information, objects for meaningful metadata or provisional status.
Mechanically generated labels/descriptions, redundant aliases and default
approved status are omitted from the prompt only. Stored definitions, aliases,
stable IDs, review state and assignments are unchanged. New-topic output
still requires definitions and aliases. If the compact taxonomy exceeds the
selected input-token budget, increase the budget where possible or consolidate
the taxonomy.
Existing provisional paths must be resolved before seeding beneath them.
No model calls are made for these operations. Source review uses
a read-only rendered CommonMark preview of the current verified accepted body
without frontmatter. The dashboard always displays source bodies, loads
them serially while review is visible, and has no source hiding controls. The bounded renderer sends allowlisted DOM nodes,
not HTML; raw HTML remains literal and embedded media never initiates network
requests. Tweet previews omit generated screenshot callouts and archived-media
references while retaining post text, quotes, meaningful media descriptions and
ordinary links. Downloading the original note preserves the complete evidence.
Each review entry displays its recorded model and explicit Codex reasoning
effort; implicit defaults cannot be reconstructed historically. Wide review
cards place both summaries in one shared row above aligned source and tag
columns, stacking on narrower screens without nested scrolling. Document
actions and original-note downloads are in the footer. Staging likewise loads available source bodies automatically, keeps one rendered representation per output, and places its acquisition, approval and Markdown-download actions in the card footer. Evidence metadata may still be inspected separately within the card; the source text is never hidden.
The dashboard loads the bounded taxonomy into a collection-local client cache.
Search by path, label or alias, choose from the filtered dropdown, or create a
new path. Edit one or several document tag sets; previously committed
assignments are editable too. Original accepted/manual tags are untouched.
Saving a selected provisional path explicitly approves its definition and
ancestors globally, committing matching review-new assignments across documents.
Review-all assignments on other documents still need individual approval.
Approve (optionally rename/edit the definition and its subtree), map a
provisional leaf to an existing topic, or reject a provisional leaf globally.
Resolve children before merging or rejecting a parent. Removing a proposal
from just one document does not delete the definition for others. Approved
parents remain ordinary taxonomy nodes; no duplicate ancestor assignment is required.
After validation, every new AI classification removes a direct ancestor
membership if a more specific descendant is also assigned to the same source.
The same rule applies to section results and their final document union, and
to pending reindex proposals. It uses exact slash-delimited paths, not fuzzy
similarity or tag counts. A parent assigned without an assigned descendant
is retained. Topic definitions, sibling branches and independent topics are
unchanged. Manual metadata tags and explicit document-review edits are not
pruned; a reviewer may restore a parent deliberately. Previously committed
classifications and pending results are not rewritten on upgrade.
Only approved memberships reach dossier evidence sets; edited assignments
invalidate affected views and publication is retriable without new inference.

The owner-only review endpoints use the shared writer, exact current
source/version/job IDs and a taxonomy revision fence; stale edits are rejected.
Pause automatic indexing if it prevents review between batches. Review state
survives restart, checkpoint and same-schema collection transfer. Consolidation
requires pending review decisions to be settled first. Inspection and mode
configuration are also available locally:

    doc index status
    doc index review-mode review-new --revision REVISION
    doc index topics
    doc index reviews
    doc index reviews --all

Schema v15 adds durable review state. The explicit offline v13/v15/v16/v17/v18/v19/v20/v21/v22/v23/v24/v25/v26/v27/v28/v29/v30/v31/v32/v33/v34/v35/v36/v37/v38/v39/v40/v41/v42/v43 → v44 registry
migration is supported; there is no automatic migration, v14 conversion or
implicit reclassification.

## Taxonomy consolidation

After discovery, run a bounded taxonomy-only consolidation call. Review the
returned merges and reasons before applying the exact proposal. No source text
or attachments are sent for this call. Existing document/section memberships
are remapped rather than reclassified, old aliases are preserved, and updated
native tags are published without another inference.

    doc --collection finance index consolidate --model openai:MODEL --allow-hosted
    doc --collection finance index proposals
    doc --collection finance index apply-taxonomy PROPOSAL_ID --confirm DIGEST
    doc --collection finance index publish

Use index discard-proposal PROPOSAL_ID --confirm DIGEST for a rejected or
stale proposal. The current taxonomy revision fences every application.

## Semantic retrieval

    doc --collection finance search "dollar liquidity stress" --author @haremfinacer
    doc --collection finance get --author @haremfinacer --topic monetary/dollar-liquidity --tokens 40000
    doc --collection finance get --author @haremfinacer --query "dollar liquidity stress" --tokens 40000

Topic filters match a stable ID, exact path, label or alias and include descendants.
Repeat --topic for an AND intersection. Native `--tag` filters match manual and semantic paths (including descendants); matching manual and semantic assignments are counted only once per source. Coverage is measured before filters that match semantic taxonomy paths, even when those paths also occur in manual metadata. Pure manual tag filters still constrain coverage. Natural-language queries union topic
membership, summary FTS and accepted source-text FTS; no model is called.
Search returns native semantic tags, summaries, signal flags and coverage. Generated tags use the same unprefixed path in notes, catalog queries, and the dashboard. Existing semantic test installations should be recreated for the revised classification policy; no legacy tag-prefix conversion is provided.
Query exports contain original text, not generated summaries. Coverage is measured
before topic filters so unindexed sources are not hidden. Estimated token budgets
may omit candidates/passages; query exports do not advance checkpoints.

## Remote research

On the server, create a dedicated reader credential:

    doc --collection finance auth create --role reader --label research-client

Set the returned token in a private environment variable on the client. A research profile requires an explicit token even on a trusted listener. It is separate from capture profiles and pins installation, collection and principal. Only the environment variable name is persisted.

    doc --collection finance destinations connect research http://127.0.0.1:8765 --read-only --token-env DOCSRC_RESEARCH_TOKEN
    doc --destination research search "dollar liquidity stress" --author @haremfinacer
    doc --destination research get --author @haremfinacer --topic monetary/dollar-liquidity --tokens 40000

For a private LAN origin, explicitly supply --allow-lan. LAN HTTP is unencrypted;
use only a trusted private network or tunnel. Remote exports write Markdown to
stdout with statistics on stderr. Redirect to a local file if desired; references
identify server sources and are not rebased into the client filesystem. The
remote ceiling is one million estimated output tokens and 32 MiB JSON per reply.
No remote checkpoint writes or server-side output paths are accepted.

## Thematic views

Enable the existing generated views with doc library views. Topic pages appear
in the actual author tree (views/authors/<author-name>/topics/) and collection-wide
views/topics/, with readable filenames and stable topic IDs. Parent topics
include descendant memberships without duplicate sources. The collection topic
index links to author topic indexes. Pages list verified original source links,
accepted version IDs, dates and document summaries; these are generated navigation,
not an additional source registry. No new model inference is required.

Successful semantic publication and consolidation refresh topic pages; source
lifecycle operations invalidate affected pages before changing evidence visibility.
Only changed owned files are rewritten; edited or untracked files are never
overwritten. Use doc library views for explicit repair/rebuild. Cross-source synthesis is optional and generated on demand:

    doc --collection finance index dossier monetary/dollar-liquidity --author @haremfinacer --model openai:MODEL --allow-hosted
    doc --collection finance index dossiers

Omit --author for a collection-wide synthesis. The CLI returns cited JSON and
updates enabled topic views. The latest successful synthesis for each scope is
cached; a matching model, token limits, prompt, taxonomy scope and exact source
set reuse it without a hosted request (even without a provider key). New relevant
classified sources make it stale. Changes to previously used versions or topic
definitions hide it; withdrawal/deletion purge it. Original verified source
text, never earlier summaries or syntheses, is sent on a miss. A single bounded
request covers at most 1,000 sources and 100,000 estimated input tokens; larger
dossiers fail explicitly rather than truncate. Index coverage refers to known
classified sources; unindexed sources may later expand the dossier.

## Acceptance

Before enabling the feature, test fresh disposable installations, crash windows, source and semantic changes, legacy tag formats, unchanged-byte consumer delivery and backfill, reindex deduplication, scope/authentication, concurrent capture and reads, withdrawal/deletion including stale work and derived text, collection transfer and backup/restore, CLI/HTTP/dashboard parity. Use mock model responses in automated tests; live corpus classification requires explicit operator configuration. Measure retrieval recall, context reduction and incremental cost against representative full-corpus analyses of HF's corpus. Do not claim retrieval quality or production readiness until qualified.

The unrelated post-MVP admission relevance classifier remains separate. This is an approved MVP extension before final operational qualification; no downstream consumer changes, Obsidian sync, embeddings or autonomous agent work in scope.


### Restricted Codex inference

`doc index run --author @haremfinacer --model codex --allow-hosted` and the existing vision/author attribution `codex` selectors share the same adapter. `CODEX_HOME` (default `~/.codex`) supplies the existing native login and configuration; Docsrc projects only the configured model, provider, endpoint, reasoning effort and other allowlisted inference/authentication settings, not project/agent instructions, skills, hooks, shell or MCP configuration. Custom Responses providers with environment or static bearer/header credentials are supported without putting secrets in argv. External authentication commands, managed configuration servers and arbitrary model catalogs fail closed. Strict CLI configuration, a deny-root filesystem permission profile, no tool networking or approvals, disabled capability features, and an ephemeral scratch invocation are required. Unexpected tool events, multiple turns, incomplete or invalid JSON responses are rejected. The exact native advisory that the intentionally disabled Code Mode host will fail closed is accepted once, after thread startup and before inference; other error events (including any direct-tool fallback) remain fatal. Older Codex builds that do not support these restrictions fail rather than fall back. A native Codex installation must be qualified against synthetic inputs before relying on this adapter for private documents. Codex reports input/output token usage, but the CLI does not expose a hard completion-token limit; the prompt requests the budget and results over budget are rejected after inference. Cost is unknown rather than fabricated. `codex` follows the user's current inference config on each invocation; reconfigure/pause schedules when changing provider or model settings. The CLI does not guarantee an empty internal tool catalog; residual built-in tool definitions are subject to the deny-root/no-approval boundary and any tool event invalidates the output. No live credentials or source content are used by tests.

Troubleshooting: `doc index check --model codex --allow-hosted` authorizes one synthetic JSON request without opening any registry or vault. Failures include a sanitized provider diagnostic category and, for CLI configuration errors, a fixed issue category and the rejected adapter-owned setting name when recognized. Response validation failures also include a fixed issue category distinguishing startup events, turn items, incomplete turns, output mismatches, usage and JSON decoding errors. New failed semantic jobs expose sanitized provider categories, fixed troubleshooting hints, HTTP/exit statuses when available, and local validation categories in Job history, the active run panel and `doc index status`. The installation-local diagnostic log retains the last 100 recorded failures per collection across service restarts; it is not part of checkpoints or collection transfers. Earlier failed jobs may have only an error code. No raw production provider stderr, secrets or source text are retained. Include `codex --version` and the synthetic check JSON when reporting an incompatibility. Incompatible Codex versions fail without any weaker-permission fallback. A bounded, credential-free `codex --version` probe selects an exception only for the reviewed stable releases 0.166.0 through 0.175.0 (the `config_tools` capability does not exist in those releases). All other flags and the deny-root policy remain mandatory. Unknown versions receive the full restricted configuration. The native CLI smoke fixture tests pinned official 0.175.0 and 0.177.1 binaries against a loopback Responses server, not live user credentials or source data. Only the isolated synthetic CI fixture prints bounded native diagnostics on failure.

### Indexing throughput

The server uses a monotonic elapsed clock for manual multi-batch runs, including selection, preparation, inference, commit, publication and time between batches. The dashboard prominently displays completed/selected documents for the whole run and completed/selected documents for the current or last batch, alongside elapsed time, throughput, attempted/completed calls (including section-only calls), and separately reported input/output token totals. Batch document counts advance only after complete validated results, not estimated incremental progress. One Cancel run action preserves completed batches, fences any in-flight result, and prevents further calls, including cancellation between batches. Previously sent requests can still incur charges. Reindex proposals remain accessible through Semantic review; the activity panel has no separate review shortcut. Unknown token usage remains unknown; partial totals show how many successful batches reported usage. An estimated time remaining is shown only once some sources complete and the run has no model-call limit; it is an extrapolation, not a guarantee. The last manual-run summary is service-lifetime state, like the run plan itself.

Job history uses durable registry claim/settlement timestamps and retained job items. A successful section-only call counts zero indexed documents; final synthesis counts the completed document. The recent throughput table groups by model and divides the number of completed documents by the summed duration of successful classification batches in the 20 most recent jobs, excluding idle time and unsuccessful calls. This is registry batch throughput, not provider token-generation speed. Historical job-level statistics remain available across restarts without changing the registry schema. Source deletion may remove historical job items, so the durable statistics reflect retained job history rather than an immutable audit log.

### Author identity review

The Authors tab in Indexing & research provides an explicit metadata-only scan of current tweet screenshots with no recorded handle. Exact display-name matches against evidenced local Twitter accounts produce suggestions; multiple matches remain ambiguous, and the operator can enter a different existing handle. No model or network call is made. Approval groups the current and future handle-less screenshots with that exact display name under the selected handle within the current collection. Rules are reversible, scope-limited to tweet screenshots and never override recorded handles or merge source identities. They update the derived author catalog and search projections, not accepted Markdown, versions, deliveries or semantic classifications. The bounded private rule file is included in collection transfer; if a projection write is interrupted, `doc library reconcile` rebuilds the derived catalog from the approved rules. Existing per-document hosted author suggestions remain separate.

CLI: `doc library author-review` lists proposals and their snapshot digests. `doc library author-merge ALIAS --digest DIGEST --handle HANDLE` explicitly approves a mapping. Use `doc library author-review --view mapped` and `doc library author-merge ALIAS --digest DIGEST --undo` to reverse it. Author-scoped dossiers are naturally checked against their current source membership and may need regeneration.

Author mapping rules and explicit staging overflow policies are private collection settings. Registry checkpoints record their names and hashes, never their contents. Keep the corresponding files in a private state backup; when these files exist, `doc backup verify --private-state PATH` and restore require the matching private backup even with an empty staging queue. Collection transfers carry these files in their verified private state.

### Human-readable author folders

Generated author/year and author/topic pages share one collection-wide folder map. An evidenced Twitter account (including owner-approved screenshot aliases) uses its canonical lower-case handle, e.g. `views/authors/@example/`. Other authors use their readable display names, e.g. `views/authors/Jane Example/`, preserving case and spaces. Only unsafe filesystem/Obsidian characters are sanitized; a stable disambiguating suffix is used only for actual portable-name collisions. Distinct verified handles are never merged because their display names match. `doc library views` repairs stale tweet author projections and regenerates both view types. It removes only verified obsolete manifested files and their empty directories; personal/untracked files and edited generated files are not overwritten or erased. Existing user-authored links to old hashed generated paths are not automatically rewritten. Accepted notes, semantic classifications and deliveries remain unchanged.

All synthetic author and topic pages are generated below the collection's `views/` subtree: `views/authors/<author>/` holds the author index, annual tweets and author-specific `topics/`; `views/topics/` holds the collection-wide topic index and dossiers. Regenerate with `doc library views`. Previous manifested `authors/` and `_authors/` paths remain recognized for safe invalidation, checkpoint restoration and cleanup only. The refresh verifies existing files before replacing them and will not overwrite untracked or edited notes. Generated links are recomputed for the new paths; personal links to old view paths are not rewritten.

### Model ID autocomplete

The dashboard's indexing (including recurring indexing and taxonomy consolidation) and dossier model fields accept the exact existing `codex:MODEL` syntax, e.g. `codex:gpt-6.2-sol`. The owner-only model catalog endpoint reads the server user's `CODEX_HOME/models_cache.json` (or `~/.codex/models_cache.json`) and offers picker-visible text models by their exact slugs. Only model IDs, display names and reasoning-effort metadata are returned. No source content, account identities, credentials or instruction templates are returned. If no usable cache exists, the installed CLI's bounded, isolated `codex debug models --bundled` command provides advisory choices when supported. This probe does not start an agent or make an inference request. Bundled choices do not guarantee account entitlement, and cached choices can be stale. Typing `codex:` opens an explicit, keyboard-accessible suggestions list independent of browser datalist behavior. The browse button opens all available IDs; exact typed values remain accepted. Catalog failures show fixed diagnostic categories (not CLI output or credentials). Refresh model suggestions re-reads the local catalog; run the native Codex model picker to update it if necessary. For custom gateways or unavailable catalogs, type a model ID manually. `codex` still inherits the CLI's configured/default model; `codex:MODEL` overrides only the model. The shared Reasoning effort selector is available for Codex indexing, recurring schedules, Library reindexing and dossier synthesis (taxonomy consolidation uses the indexing selection). Default preserves the inherited configured/model effort. Explicit selections use the advertised supported levels where available, otherwise the standard Codex choices are offered with an unverified-catalog notice. The canonical model selector retains the request-local effort as `codex:MODEL@EFFORT` (or `codex@EFFORT` for the configured model), e.g. `codex:gpt-6.2-sol@high`. Jobs, preferences and schedules therefore record the actual requested effort without a schema change or changes to the user's Codex config. The same selector syntax works with existing semantic CLI model flags. Direct OpenAI/OpenRouter selections retain their existing provider defaults. See the [Codex model catalog RPC](https://developers.openai.com/codex/app-server/#list-models-modellist) and [CLI source](https://github.com/openai/codex/blob/main/codex-rs/cli/src/main.rs).

### Classifier topic-reference validation

The prompt explicitly requires every assigned path to be present in the supplied taxonomy or fully defined (with missing parents) in the same response's new topics. The validator repairs only deterministic reference variations: harmless case, tag prefix and component spacing, or an unambiguous registered label or alias (including newly proposed topics). It deduplicates references resolving to the same topic. No fuzzy match, invented definition, missing-parent inference or silent dropping of unknown assignments is performed. Unknown/ambiguous references and malformed document structures receive distinct diagnostics. Invalid batches remain atomic; retries require explicit authorization. Smaller models can benefit from smaller batches and the stricter prompt, but qualification against representative real documents is still required.

### Structured classifier protocol

Hosted classifier calls (manual CLI runs, dashboard runs and scheduled indexing) send a per-batch numbered topic table, retaining all compact canonical paths and meaningful definitions, labels, aliases and approval states. Document slots are numbered independently; stable registry UUIDs are kept locally. The provider receives a strict response schema with one required result for each selected document, existing-topic integer references, and new-topic definitions carrying their own document-number memberships. New parent nodes may have no direct memberships if used by assigned descendants. The schema is bounded independently of taxonomy size; numeric ranges constrain the references, and exact local validation remains mandatory. Section synthesis accepts only a summary and empty topic arrays. The writer reconstructs stable mappings from the exact fenced taxonomy revision and source-version claim, then applies the existing atomic taxonomy and review rules. Existing documents, classifications, stable IDs and storage formats do not change. The explicit local prepare/complete worker interface can still submit the canonical path-based response; production hosted inference uses the indexed protocol.

Codex receives an adapter-owned scratch schema via `codex exec --output-schema`. OpenAI and OpenRouter receive strict `json_schema` response formats. A provider that cannot support the requested schema fails without a weaker-mode retry. The existing deny-root, no-tool and ephemeral execution restrictions remain unchanged. The synthetic `doc index check` now tests schema-supported output as well as JSON decoding. Token estimates account for the numbered payload and schema. Invalid structured slots, out-of-range existing topics and new-topic document references have distinct sanitized diagnostics. Validated provider usage from rejected classification responses is retained in individual failed job history; aggregate successful-run usage remains separate. The dashboard and CLI status include a recent per-model response-validation rate (validated / [validated + invalid], excluding other failures), not a semantic accuracy score. Compare reviewed topic assignments and summaries on matched representative inputs for actual model-quality qualification. No automatic additional inference, migration or reindexing is required.

The dashboard remembers the last explicitly submitted manual indexing configuration (model, selection, per-call budgets and document/call limits) in a bounded host-local private preference file per collection. It survives service restarts and browser reloads and is independent of the recurring schedule. Loading preferences never starts inference or retains hosted authorization. These disposable preferences are not part of corpus transfer or checkpoints. The recurring form can explicitly reload its own saved settings.

**Recurring indexing** sits below **Run indexing**. **Save schedule from run
settings** copies the current document selection, model and per-batch limits
into a paused schedule. Later edits or manual runs affect the schedule only
when you save it again. **Load saved settings into Run indexing** copies the
other way for inspection or editing. Set the interval in hours, minutes,
days or seconds, then resume the saved schedule to authorize recurring runs.

### Explicit reindexing after review or pipeline changes

From Library, use **Reindex** in a source card's footer or **Reindex selected** for up to 100 selected current source versions. Choose the model in the confirmation dialog (defaults to the last ordinary indexing configuration, recurring configuration or Codex), using the configured per-call budgets. The explicit version snapshot runs through the same finite indexing worker and job status controls; it never expands with later captures or changes saved ordinary indexing preferences. Previously classified and unindexed selections are accepted. Manual reindexing always requires approval, independently of the collection's ordinary indexing review mode. Valid responses stage the complete proposed tag set and replacement summary; the existing classification remains searchable and published until explicit approval. In Semantic review, select Reindex proposals to see added, removed and unchanged tags (all always visible), previous and proposed summaries in two selectable, inline-editable cards (the proposed summary is selected by default), restore removed tags, remove or add tags, approve selected proposals, or discard a proposal. On wide screens the summary cards, source text and tags share one aligned two-column grid; narrow screens stack the four cells. Approval saves only the chosen summary and edited tags, retaining the original comparison in job history. An unindexed source has no previous summary to select. Summary edits follow the existing nonempty single-line 1024-byte limit. Approve all reindex proposals explicitly confirms a bounded snapshot of up to 128 pending proposals. Reindex is also available on individual Semantic review entries and the selected-document toolbar, using the same model and reasoning-effort dialog. Existing unapproved ordinary or reindex proposals remain intact until a valid replacement commits; a retry does not require approving or discarding the pending proposal first. The review queue remains open, and the new result is compared against the currently committed tags. Previous reindex comparisons remain in job history. Failed or cancelled attempts preserve the pending proposal as well as the active classification. Job history retains the original before/after comparison and the final approved tag set. Source revisions invalidate stale pending proposals; withdrawal and deletion remove their retained comparisons. Manual tags, accepted versions, source bytes, evidence and delivery events remain unchanged. Failed, cancelled, stale, discarded and unprocessed selections retain their active classifications. Full-body reindexing currently requires a document to fit the input budget without existing section progress. Oversized or section-based selections are reported as blocked, never silently truncated or reset. To deliberately discard section progress use the existing explicit reset workflow below. Schema v17 stores compact job-owned comparisons in the existing registry; the offline migration preserves all old review rows, assignments and corpus bytes. No automatic historical reindex or second inference worker.


Rejecting a topic or editing a document's assignments does not mark its successful classification as unindexed. For a deliberate retry, stop indexing/pause recurring schedules, run `doc index reset --source-id SOURCE_ID` (or `--author @handle`, other source filters, or explicit `--all`), inspect the selected current versions, then repeat with `--confirm DIGEST` from the preview. Each reset is bounded to 128 sources by default (up to 1000 via `--limit`). It clears those classifications and their review/section derivatives, restores the exact accepted notes, republishes verified deterministic tweet presentation where applicable, and invalidates affected topic views and dossier caches. The global taxonomy, accepted artifacts, metadata, versions and deliveries are preserved. Subsequent ordinary indexing reclassifies those documents under the current policy. Reset deliberately discards all semantic assignments for the selected documents, including reviewed assignments; rejection history is not a separately recorded selector. Use Review all if the replacement assignments need review. No inference is initiated by reset itself.

### Author-aware tweet presentation

New captures render the selected author's posts as ordinary Markdown and other participants as attributed blockquotes. Embedded quote-tweets remain visible quotes. Native status fallback follows recorded parent IDs across authors within the existing budgets. Explicit `doc library views` also refreshes visible projections of already indexed tweets, without repeating inference; ordinary indexing publishes the updated presentation for newly classified tweets. Annual author views use the same presentation. Historical refresh uses exact matching retained screenshot projections, native thread responses, or adopted legacy live captures. Legacy multi-post repairs require exact archived per-post text or, for textless media posts, exact provider media URL-to-archived-embed bindings, ordered distinct status IDs and verified author identities. Match the original renderer spacing, including leading blank lines of media-only posts. Single-post captures without provider responses require an exact registered focal-text match. For legacy Markdown-only captures with the historical `# Tweet by ...` heading, a leading outer quote containing the exact registered focal prose followed only by attachments and explicitly nested callouts can be unwrapped by exactly one level. This uses the registered current text and preserves the accepted note content, not text from an older capture. Unknown prose, ambiguous thread evidence and conflicting identities refuse that repair. Empty focal screenshot notes can use the full exact retained screenshot rendering when available. Archived links may be matched in their original or registered representation, but are never guessed or changed. Conflicting exact matches refuse the new repair. When the archive contains an unresolved multi-post thread, leave it untouched rather than falling back to a leading focal-text match. The established isolated-focal-prefix repair remains available when there is no multi-post evidence. If the old body or media cannot be matched to retained evidence, leave it unchanged. Accepted versions and delivery bytes never change. Schema v16 separates deterministic presentation from optional semantic enrichment. Explicit `doc library views` checks every active tweet, including unindexed tweets, and publishes a presentation-only visible projection when its retained evidence proves a change. Accepted bytes remain separately registered. `tweet_notes_checked`, `tweet_notes_updated`, `tweet_notes_unchanged` and `tweet_notes_unmatched` report work and evidence-match failures; unmatched is an independent diagnostic (up to 100 note paths and IDs). No acquisition or inference is performed. `doc library views --restore-notes` restores accepted notes for maintenance without discarding classifications; rerun `doc library views` and, for any non-tweet classified notes, `doc index publish` after maintenance. Semantic indexing can subsequently add enrichment to the same visible projection. Old pending publication intents recover with their original renderer.

### Finding a saved document

Library text search prioritizes an exact title, then a title beginning with the query, then other titles matching the search terms. Within each group it considers topic, summary and text matches and full-text relevance. This ordering applies to previously saved documents without a rebuild. Explicit sort choices take precedence. Browsing without a text query orders by publication date by default, with undated records last. Use `sort:captured-newest` to see recent captures, including undated articles, or combine it with a site filter such as `site:substack sort:captured-newest`.

### Library tag navigation

The Library's Tags tab browses the collection's manual, automated, and committed semantic tag paths as one connected, fully expanded tree. Implicit ancestors are selectable even when no source is assigned the exact ancestor. Search filters full tag paths while retaining their ancestors. Selecting a node uses the existing descendant-aware library search and its paginated source cards, with each source appearing once even when multiple descendant tags match. The ordinary Sources tab retains its independent filters, including an explicit tag-origin filter for manually, automatically, or semantically tagged documents. Root counts show distinct matching current sources, not sums of overlapping branches; the all-source root includes untagged sources. Library cards show the verified bounded body without disclosure controls. The footer directly exposes permanent deletion planning, metadata correction, reindexing and the original Markdown download. No separate management card, version selector, artifact list or withdrawal action is shown. Metadata editing and exact deletion confirmation use compact task-specific dialogs. The underlying version, artifact and withdrawal APIs and retained evidence are unchanged. The tag inventory is read-only and collection-scoped; no model calls, new registry state, or corpus reindexing are required.

Select tags to select one or more complete branches, including descendants hidden by a search. Delete removes current assignments, matching taxonomy definitions (including pending and section assignments) and matching approved path-tag vocabulary entries; Update renames or moves one branch while retaining descendant suffixes and semantic topic IDs. Both operations require an exact digest-confirmed preview. Existing destination branches are not implicitly merged. No source is deleted. Manual and automated tag changes use normal metadata revisions, preserve prior accepted bytes and reuse verified assets and semantic derivatives; a section's exact indexing body must remain unchanged. Preview checks historical fingerprint collisions and section bodies from the existing manifests, without reading large original assets; Save verifies those assets at execution. Previously acknowledged missing links carry forward only when their exact link tokens are unchanged. Semantic-only changes leave accepted versions and delivery events unchanged. Historical versions and withdrawn sources retain their original tags. A failed document tag batch stops and reports partial progress; preview again after resolving blockers. Publication uses the existing note and generated-view lifecycle, with no model calls or new registry tables. Deleted paths may be created again by future acquisitions or indexing; this is not a suppression list.

The tag tree's origin filter (All / Manual / Automated / Semantic) scopes the hierarchy, source results and branch edits, including descendant matches. **Manual** covers directly entered document tags. **Automated** covers connector-assigned tags and tags derived during folder import. **Semantic** covers committed topic assignments. With no selected branch, each origin lists documents with at least one assignment of that origin.

To relabel older automatic assignments, stop Docsrc and run `uv run python tools/remap_tag_origins.py --installation "$state" --collection COLLECTION` from the checkout. Review the preview, then repeat with `--apply`. Use `--tag PATH` to select an exact path, repeating it as needed. Without a tag selection, the script relabels all Manual assignments on current active documents in that collection. It preserves tag names, note bytes, prior versions, and delivery events.

Tag-tree counters show distinct active current sources in each populated subtree, under the selected origin filter. Text filtering does not change counts. Counts are computed in one registry query using descendant-prefix expansion; the CLI's direct-assignment tag counts are unchanged.
