# Docsrc — unified document library: technical design and MVP
Normative product specification. See the [acquisition and batch input specification](ACQUISITION.md), [connector contract](CONNECTORS.md) and [implementation plan](IMPLEMENTATION.md).

## 1. Purpose and boundaries

Docsrc is a private, lightweight document acquisition and library application. It can run as an ordinary CLI without a persistent process, or as an HTTP service with a dashboard, automatic collection and optional downstream delivery. These are entry points into the same application, not separate products. A user may alternate between them without importing, synchronizing, or converting library state.

A document is an authored/published unit of information: article, post, book, paper, report, filing, newsletter, transcript, episode, image-based record, or explicit bookmark. It may originate in JSON, XML, HTML, text, PDF or another format. Provider-only metadata/abstracts remain documents with accurately declared coverage, not complete full text. Domain datasets such as clinical measurements and market-price series, scientific interpretation, forecasts, and website publication belong to independent domain applications. Confidential clinical originals must not enter this generic service.

**Non-goals:** general-purpose job orchestration, financial or clinical processing, a hosted multi-tenant platform, a full document editor, a vector database, an LLM dependency, or external infrastructure. No mandatory Docker, database server, message broker, Obsidian, external worker, or domain consumer.

## 2. One application and shared core

~~~text
 Local CLI             HTTP clients + dashboard       Optional scheduler
 (no daemon needed)   (Firefox, tools, plugins)       (source connectors)
     |                           |                           |
     +---------------------------+---------------------------+
                                 |
                          Docsrc core commands
                    validate / submit / acquire / admit
                    save / deduplicate / review / delete
                    query / export / deliver / configure
                                 |
                    +------------+-------------+
                    |                          |
               One SQLite registry       One Markdown library
               state, metadata,          document files, assets,
               versions and ACKs         required historical bytes
                    |                          |
                    +------------+-------------+
                                 |
                     optional independent consumers
                         via scoped HTTP delivery
~~~

Core functions accept typed commands with an explicit actor/authorization context, installation, request identity and policy. They own validation, state transitions, transactional invariants, recovery and typed results. CLI, HTTP handlers, dashboard actions and scheduled invocations are thin adapters; they do not implement their own save, deduplication, delete or queue logic. Acquisition adapters and source connectors use the same document contract. Internal adapters use Python interfaces, not CLI subprocess calls or a separate native machine-receipt API. Native executables may still be used for extraction (PDF, caption download, OCR or audio processing); optional dependencies are capability-checked.

Proposed Python package organization (names can be adjusted during refactoring):

- docsrc/core: commands, admission, lifecycle, identity, canonical registry and filesystem repository.
- docsrc/acquisition: provider retrieval, extraction, parsing and normalization; reusable document-producing functions.
- docsrc/connectors: typed source discovery adapters; one scheduler runner.
- docsrc/delivery: independent consumer queues and receipts.
- docsrc/export: filtered document, author and timeline exports, using the shared registry and library.
- docsrc/cli and docsrc/server: entry points and authentication; simple HTML/JS dashboard in server.

Use Python typing where reasonable across all project repos: explicit types on public interfaces, data models, service boundaries and nontrivial results. Prefer Pydantic validation at untrusted boundaries, dataclasses, enums and straightforward protocols internally. No mandatory strict checker or cumbersome casts. Keep one storage implementation and one core command path.

## 3. CLI, server and execution modes

The executable and Python package are both named docsrc. Use one CLI for acquisition, library operations, export, configuration and service management.

Illustrative commands:

~~~sh
doc init
# Optionally choose a library directory:
doc init --library /path/to/notes
doc add URL
doc add /path/to/document.pdf
doc add /path/to/books --profile book
doc add /path/to/screenshots --profile tweet-screenshot
doc --destination prod add URL
doc stage URL
doc review list
docsrc promote ITEM_ID
doc search mitochondria
doc delete DOCUMENT_ID --plan
doc delete DOCUMENT_ID --confirm PLAN_DIGEST
doc get ...
doc connectors list
doc connectors configure ...
doc poll --once [CONNECTOR_ID]
docsrc deliver --once
doc serve
doc status
doc doctor
doc backup BACKUP
doc restore BACKUP --installation NEW_ROOT
~~~

The executable is `doc`; the repository and Python package remain `docsrc`. `add` acquires documents, `get` emits existing Markdown/corpus text, and `search` returns indexed metadata matches. No legacy CLI aliases. Scoped administrative exports retain their explicit names (`transfer export`, `connectors export`). The lifecycle and command parity are requirements. The `doc add` and `doc stage` commands accept URLs, files and explicitly selected directories with automatic URL/format detection and an explicit semantic profile override. The [acquisition specification](ACQUISITION.md) defines supported book, document, screenshot, clipping, subtitle, audio/video and image workflows. MVP includes local file/directory batches, remote URL requests and individual HTTP image uploads; generalized remote CLI file and directory uploads are post-MVP.

| Mode | How it executes | Continuous activity |
|---|---|---|
| Local, no server | CLI opens the configured installation, invokes the core directly, completes a requested operation and exits. | None unless the operator explicitly invokes a one-shot poll or delivery command. |
| Local, server running | CLI sends the same command to the local service. The dashboard is available in a browser; a desktop integration may use the API or invoke the CLI. | Configured polling, acquisition retries and delivery. |
| Remote | Client specifies a verified named destination; credentials are optional when the listener is explicitly trusted. URL requests and single-image HTTP submissions use the same core on the server's local library. | As configured; optional consumers may be offline indefinitely. |

Starting or stopping the server never creates a new library, forks the registry or changes admission/retention rules. CLI save may wait for completion; HTTP can return a durable pending receipt and the CLI can wait on that same receipt. Both expose staged, saved, queued, failed or uncertain states truthfully. A manual save does not implicitly activate all connectors.

Use a simple installation-level OS lock and a private local service endpoint descriptor: the running server holds the installation writer lock; offline mutating CLI commands acquire it, recover incomplete operations and execute via the same core, then release it. If a service is active, local CLI routes to its authenticated endpoint rather than opening a competing writer. Never fall back to local writes when the remote/service request outcome is uncertain. A stale descriptor is not proof of an inactive writer: check the lock and service identity. Read-only inspection can follow the same routing. Local operations not exposed through the service may be performed directly with the service stopped. Do not require a local HTTP server to perform normal CLI saves or exports. An optional desktop Obsidian plugin can invoke the trusted local CLI or a running service; it must not write registry rows itself. Browser/mobile plugins without local process access use the HTTP API when a service is available.

One service process hosts the dashboard, HTTP API and a bounded scheduler/acquisition/delivery executor. Start no provider polling until explicitly configured; stop/pause new work and allow bounded in-flight recovery on shutdown. A separate timer or OS service manager is optional, not a second scheduler or required dependency.

## 4. Persistence: filesystem content, one SQLite registry

An installation consists of one private state directory, one SQLite registry and one canonical Markdown library tree. Default to the user's platform-appropriate application state directory and ~/Documents/Docsrc for the document library. Allow explicit installation and library paths, including an Obsidian vault. A server uses ordinary local directories without Obsidian. Create missing directories during initialization; refuse conflicting library bindings and overlapping managed roots. No manual configuration file is necessary to start.

Illustrative layout:

~~~text
installation/
  state/
    registry.sqlite3       # one authoritative registry, WAL while running
    config.toml            # nonsecret bootstrap / local endpoint settings
    instance.lock
    cookies/               # optional private per-site credentials, not backed up by Docsrc
    staging/               # private bounded candidate inputs/previews
    work/                  # temporary acquisition and recoverable operations
  library/
    reference/
      websites/ ...
      documents/ ...
      tweets/ ...
      transcripts/ ...
      ...
    .docsrc/               # private managed bookkeeping / adoption evidence
~~~

New canonical notes use the established human-readable filenames and type directories, not identity namespaces or source UUID folders. Tweets live in `<collection>/tweets/posts/` and use `@handle — title.md` with the captured handle or `title.md` without one, subject to portable filename limits and collision suffixes; local conversions retain the original input-stem plus short digest filenames, YouTube uses title plus video ID, and other notes use readable titles and established transcript subdirectories. New raw artifacts and renderable assets live under the corresponding type's `raw/` and `assets/` directories. Content-addressed deduplication and exact registry ownership are independent of those paths. Keep existing registered paths stable and archive exact prior Markdown adjacent to its note to preserve relative references. In-place legacy adoption retains its additional evidence closure outside the reference tree to preserve the audited original corpus.

A library root may be elsewhere, e.g. the actual local Obsidian vault. Keep credentials, private annotations, staging, session state and active SQLite files outside the document library and any synced/published trees. Back up both state and library together. An operator may copy just the Markdown/required assets one-way to another device; this is not a writable replica, another authoritative registry or a required output. Remote consumers use the API, not a mounted database or direct server-file mutation.

Provider cookies default to `state/cookies/<site>/<host>.cookie`, with optional host-local path overrides. Keep the directories owner-only and the files private, never in the library, serialized requests, registry, Docsrc sanitized checkpoints or collection transfers. Protect these separately when backing up the state directory.

### Domain terminology

`documents` is the collection-scoped registry of captured items; `document_id` is its stable ID, `DocumentIdentity` is the provider identity of a document, and `document_aliases` records alternate document identities. A monitored source is an author, publisher or other discovery origin, not a document. Connector source policies and provider source URLs retain their meaning. The v24 registry rename changes no identities, content, paths, or delivery bindings. Registry v25 adds collection-scoped monitored source identities in `sources` and `source_endpoints`. These are not document IDs. v26 places monitoring reasons on the canonical source, shared by all its endpoints and frozen at poll reservation. HTTP/CLI JSON document-ID fields (`source_id`), Markdown frontmatter (`docsrc_source_id`) and generated-view markers (`docsrc-source:`) remain the established serialized contracts, not alternate registry names. Delivery event header digests retain their original keys. See the [offline upgrade](SEMANTIC-INDEXING.md#upgrade-an-existing-v13-v15-or-v16-installation).

### Authority and duplication

- The filesystem holds authoritative document content: finalized Markdown and available original/attachment bytes. Markdown has portable identity, source metadata, provenance, dates and coverage in safe frontmatter; relative asset references remain usable after relocation. No credentials or private review reasons in portable notes.
- SQLite is the only authoritative lifecycle registry: logical collections, identities and aliases, accepted revisions, manifests (relative paths, hashes, sizes, roles), source observations, provenance, request idempotency, ownership/refcounts or reference queries, staging, recovery/deletion intents, schedules, connector settings/cursors, grants, consumer events/ACKs and notifications. One database also hosts native lookup/export indexes and a rebuildable keyword index. Do not maintain a second Docsrc SQLite ledger beside a separate broker database.
- Deduplication, identity resolution, file naming and version handling are one shared core implementation used by CLI and server. Provider-specific tweet/thread/author reconciliation belongs to acquisition/identity helpers using the same core registry. Maintain the metadata and relationships needed for author/timeline exports and search; purely derived lookup indexes are rebuildable projections in the same database.
- Filesystem metadata is sufficient to identify managed files and rebuild a search/catalog projection. It is not sufficient to reconstruct all admission history, suppression tombstones, requests, queue cursors, ACKs, private annotations or exact accepted-version manifests. A database backup is still necessary. A loose Markdown file is not an automatically admitted/authorized document.
- Store distinct required revisions, not an extra copy of every saved document for the service. A managed current Markdown file can be its accepted revision when unchanged; archive exact previous bytes before core-mediated replacement if history, provenance or outstanding delivery requires them. Original assets may be shared within an authorized collection by verified digest and ownership; never unlink a shared asset while referenced.
- Never hard-link an editor-mutable note to an immutable promised revision. For an editable local library, maintain independent exact snapshots only for revisions whose immutability is promised (including pending delivery) and not otherwise protected. Default managed generated source notes are read-only by convention; write private/personal annotations separately. If a user edits/moves a managed file outside the core, detect the discrepancy, preserve their edits, and offer explicit reconciliation/import as a new observation. Do not silently serve modified bytes under an old digest, overwrite edits, claim missing history is intact, or adopt unknown paths automatically. Document the scope of guarantees when a user deliberately bypasses managed writes.

### SQLite and reliability

Use the standard Python sqlite3 driver and a compact schema with explicit constraints. SQLite runs on the host's local filesystem with WAL, foreign keys enabled, a bounded busy timeout, appropriate durable synchronization (FULL for committed durable operations), and short transactions. Use independent connections per worker/operation, one installation writer authority and bounded concurrency. Do not hold a write transaction over network calls or slow conversion. Use atomic claim/update with an epoch/revision check for leased work. Expired leases or uncertain native work are recovered from durable intents, not retried blindly.

For a save, prepare bounded private bytes, validate exact identity/manifest and authorization, create a durable operation intent, finalize files atomically with no unsafe overwrite, fsync data/directory as needed, verify checksums, then commit the admitted version and independent delivery events together. Crash windows between filesystem and database are explicit. Recovery reconciles completed/uncommitted writes, missing bytes and conflicts; temporary/orphan cleanup only when the registry and intent prove no remaining reference. Acknowledged Save means files and registry are durable; it does not mean a consumer accepted them.

No SQL queries, path traversal, shell execution or arbitrary URLs supplied by an untrusted source. Keep provider network validation, bounded resources, safe parsing and subprocess timeouts. Protect scope authorization in the core, not just the UI.

## 5. Source-independent document and intake contract

A connector is optional. Manual clients may submit a locator for acquisition, supplied text/file/snapshot, explicit bookmark, or a complete document packet. Any trusted source-side component may generate the finalized Markdown itself; Docsrc acquisition adapters generate the same packet for requested retrieval/conversion. The core never contains RSS-specific, PubMed-specific, tweet-specific or transcript-specific save/delete branches.

Core types (illustrative, actual models defined during implementation):

~~~python
@dataclass(frozen=True)
class DocumentPacket:
    identity: DocumentIdentity
    metadata: DocumentMetadata
    markdown: bytes             # finalized UTF-8 source representation
    assets: tuple[Artifact, ...] # originals and attachments, typed bytes/streams
    coverage: Coverage
    provenance: Provenance

@dataclass(frozen=True)
class IntakeRequest:
    request_id: str
    collection: str
    admission: AdmissionPolicy  # stage | auto_save | classify (reserved)
    input: AcquisitionRequest | DocumentPacket
~~~

DocumentPacket is a finalized representation, not a required retrieval method; it may truthfully represent a metadata-only PubMed record, RSS item, bookmark, selected excerpt, PDF text layer, transcript, or full content. Its producer supplies normalized Markdown, structured metadata and available originals. For expensive or uncertain inputs a staged candidate may initially contain only a validated discovery/locator and preview. The core validates standardized identity/coverage, fields, bounded byte counts and digests; generates stable safe paths and managed metadata/asset links using a common serializer if necessary, without reinterpreting source semantics. Artifact names are logical roles, not trusted host paths. API accepts bounded individual image uploads; no untrusted server-side local file paths. Generalized remote file-transfer and directory-upload functionality is post-MVP. One input may yield zero, one or multiple finalized DocumentPackets: for example, an image can contain several distinct posts, or an ebook can have derived navigable chapter notes. Preserve artifact roles, parent/derived relationships and shared evidence ownership. A batch contains individual recoverable item outcomes; an acquisition adapter may emit multiple packets without defining a new persistence mechanism. Local CLI reads explicitly selected files/directories. HTTP image capture writes the exact submitted bytes into a private server-side intake directory and invokes the same core acquisition path. See [local batches and HTTP image submission](ACQUISITION.md#3-local-batches-and-http-image-submission).

Canonical identity is scoped to a logical collection and verified namespace/external ID (e.g. status ID, PMID, video ID, verified canonical URL or original content hash). Prefer provider-native identities, not filenames or title similarity. Record verified aliases when multiple locators identify the same source. Canonical content/revision identity uses exact meaningful content and artifacts, not polling time, request time, assessment, or admission policy. Distinguish observation/provenance (many captures or connectors) from source/version (one canonical copy). Repeated requests and overlapping discoveries reuse the accepted revision or existing candidate; same request ID with materially different immutable content is a conflict. A changed document is a new version. Never silently merge unrelated sources or guess cross-provider identifiers.

### Admission and staging

Manual explicit Save requests retention by default, subject to review/security policy. Scheduled defaults are Stage; each connector resolves its own granular rules per item (author/account/channel/subreddit/query/etc.) and returns the admission flag. Acquisition and admission are separate: a request to save does not authorize paid transcription, arbitrary fetching, or unauthorized access. Granular policy changes apply prospectively; replay of a staged/discarded candidate never auto-promotes it. Unknown/restricted content follows applicable review rules; no clinical intake. External producers cannot grant themselves review/delivery permissions.

| Action | Meaning |
|---|---|
| Stage | Private durable candidate, sufficient metadata/preview and exact supplied evidence; no accepted version, public library write, ordinary export or delivery. |
| Save | Accept verified finalized packet, or request authorized acquisition then save. |
| Promote | Explicitly accept the reviewed frozen candidate; acquire remaining allowed bytes if necessary. If provider content changed, represent it as a new observation and review as needed. |
| Filter / Restore | Reversibly remove/restore a candidate in the active inbox. |
| Discard | Erase candidate payload and private metadata; retain minimal replay/suppression state. |
| Withdraw / Delete | Distinct saved-source operations in §7. |

Stage metadata includes source, authors, publication/discovery date, origin, coverage, retrieval state and admission provenance. Support bounded previews and manual acquisition before promotion. Bulk operations take explicit selected IDs and expected review revisions, report per-item outcomes, and never silently approve stale candidates. Quotas on items/bytes and storage, visible backlog/backpressure. The default per-collection oldest-first overflow policy reclaims automatically filtered Set aside items before eligible Inbox candidates, by creation date within each group. If a new filtered item cannot fit without displacing an Inbox item, evict the incoming item itself. Separate connector delivery copies may reclaim only automatic filters. Protect manual Set aside selections, active classifications, acquisitions, uncertain items, pending reviews and promotions. Never evict another collection, retained delivery copies or accepted content. Reject if the complete plan cannot fit within quotas or the physical disk reserve. Commit discard intents with admission, retain content-free eviction receipts, and resume cleanup without provider work. An owner can opt out by choosing rejection instead. Policy and receipts travel with collection transfer; no automatic save on overflow.

### Per-collection admission classification

The [admission, archival and delivery amendment](ADMISSION.md) supersedes this section's former reserved-classify design. Classification supplies independent relevance, archival value and time-sensitivity labels; deterministic policy decides disposition. Preserve explicit manual Save/Stage and existing delivery contracts. See the amendment for implementation status and the remaining transient custody and delivery slices.

## 5.1. Optional semantic indexing and thematic views (MVP)

The approved [semantic indexing specification](SEMANTIC-INDEXING.md) adds an optional collection-scoped LLM-generated taxonomy, summaries, native Obsidian tags, thematic dossiers and cheap deterministic retrieval. Enrichment changes only the visible library projection, never accepted-version bytes, source revisions or consumer delivery. The feature is independent of the admission classifier and remains disabled unless explicitly configured.

The [knowledge roadmap](KNOWLEDGE.md) builds on these managed views. Durable wiki articles and personal notes live outside generated paths. The [scheduled Git publisher](../README.md#share-the-library-over-git-ssh) distributes selected visible Library files independently of consumer subscriptions and their acknowledgments.

## 6. Collection, export and optional delivery

One in-process scheduler belongs to Docsrc. The CLI can invoke its same poll/run-once core entry point without a server. HTTP/dashboard configure persisted instances, not a second timer. See [connector contract](CONNECTORS.md). RSS/Atom and PubMed are first recurring adapters; feeds can cover newsletters, Substack, video channels and podcasts. Approved locator acquisition delegates to shared retrieval functions, not an independent application. Other providers are added by use and authorization.

A logical collection is a first-class, independently portable library, authorization and routing boundary (called a domain namespace by the operator). Keep the internal term collection: identity namespace already means the provider's identifier namespace. Use one default collection (reference) and explicitly created named collections (e.g. biology, finance). A collection belongs to a domain, not a backend; zero consumers is fully functional and multiple independent consumers may subscribe to authorized collections. Never grant a subscription to every collection implicitly. For example, a literature review tool can subscribe to biology and a market analysis tool can subscribe to finance. One SQLite database, one managed library, one writer and one scheduler per installation; do not introduce multiple active databases in a single service. Separate installations may run on separate hosts or the same host with independent roots and ports. Each collection has its own nonoverlapping note and asset paths, identities, staging, review, search/export, quotas, connector state, grants and delivery. A single-collection installation needs no collection selector in CLI, API or dashboard, regardless of the collection name. The CLI resolves explicit --collection first, then the actual working directory within a registered managed collection's library subtree, then the sole collection. Otherwise require explicit selection rather than silently routing to reference. The same rules apply through the private local socket. Allow an optional named initial collection at initialization. A capture credential grants exactly one collection; in credential-free trusted mode a shared restricted capture principal may select any registered collection (no peer-level isolation). The installation owner can explicitly scope requests to any registered collection. The API may infer an omitted collection only from a singleton authorized scope, and dashboard views/downloads/actions remain bound to the selected collection. Hide unnecessary selectors for singleton grants; never use a UI default to retarget pending requests. No cross-collection deduplication or shared managed artifact ownership. Define a compact typed HTTP delivery contract with stable installation, source, version and event IDs; exact manifest/payload digests; leased pull, acknowledgment and revocation. Consumers negotiate supported artifact profiles and use idempotent local writes.

Consumer deliveries are optional per version/collection and tracked separately from saving. The versioned pull protocol, manifest canonicalization, independent leases/ACKs, source revocation and transfer behavior are specified in [DELIVERY.md](DELIVERY.md). The initial profile delivers canonical Markdown and registered version artifacts, not private capture annotations or observation-only artifacts. New subscriptions start paused, with explicit current-version or from-now backfill. No consumer code executes on the Save path. One durable event per accepted revision plus independent consumer state, replay/lease/ACK IDs, retry/backoff and revocation events. In the same SQLite commit as registration, enqueue delivery for configured authorized subscriptions. Offline consumers must not block saving or local use. Explicit subscription/backfill policy, no silent global delivery; preserve exactly acknowledged bytes and events across restart. Consumer processing and deletion of its own independent copy are outside Docsrc's authority. HTTP clients, CLI and dashboard query the same scoped state. Keep domain-specific assessment/publication and private capture reasons under the appropriate separate grants. The consumer API intentionally does not release capture reasons; any future annotation grant is separate from document delivery.

Export is a core capability shared by CLI and server, including author/timeline and filtered exports. No extra document-reading or corpus-export application. Dashboard focuses on history, lightweight preview and browser download; the editor is the user's tool. The Library supports explicit selection of up to 100 active sources across pages of the same filter, followed by one exact batch deletion preview and confirmation. All selected source/version and file inventories are revalidated under the installation writer before deletion starts. Each source uses the existing durable deletion lifecycle, including shared-asset preservation, linked-stage cleanup, suppression and downstream revocation. Files shared exclusively within the selection may be deleted by the last selected owner. A runtime failure stops the batch and reports committed and unfinished work; no automatic retry or rollback of completed permanent deletion.

### 6.1. Portable collection transfer (required before consumer integration)

A collection must be movable into a fresh standalone Docsrc installation on another host without other collections or their private content. This is a supported same-schema operational transfer, not legacy database migration, a Markdown-only export, live replication or a multi-host shared database. Design all new registry tables and files with explicit collection ownership or an unambiguous foreign-key path to it; keep rebuildable indexes separate from authoritative state. IDs and paths must not depend on the host address. Do not reuse an existing collection ID for an unrelated domain.

Use the offline owner-only `transfer plan`, `transfer export BUNDLE --confirm SNAPSHOT_DIGEST`, `transfer import BUNDLE TARGET_ROOT`, `transfer commit HANDOFF_JSON`, `transfer activate APPROVAL_JSON`, and pre-commit `transfer abort --confirm TRANSFER_ID` commands. See the deployment guide. The bundle is a newly built SQLite registry plus a private, digest-verified owned-file manifest; import creates a new root with `state/` and `library/`. Transfer a manifest-verified private bundle: initialize a fresh registry with the same supported schema, select the collection and its complete relational closure from a consistent snapshot, copy exact registered Markdown, history, original/observation artifacts, private staged/frozen inputs, connector cursor/window/settled-item state and relevant policies, requests/receipts, suppression/deletion tombstones, export checkpoints, subscriptions and independent delivery/ACK/revocation history. Rebuild derived catalog/FTS projections and verify foreign keys, checksums, sizes, paths and absence of other collections' data. Do not copy the whole active WAL database and delete unrelated rows; deleted SQLite pages or untracked files could retain private content. Do not copy service credentials, sessions, host paths, locks, logs, global secrets or unrelated actor grants. Reissue scoped credentials and provision secret references on the new host. Preserve stable collection/source/version/event IDs and historical producer/consumer principal references; define explicit authenticated principal rebinding and origin-installation identity for old receipts and delivery idempotency. The target installation gets its own installation ID. Refuse ID collisions or incompatible schema; no implicit merges.

The initial transfer requires offline exclusive writer authority. Pause all selected connectors and consumer subscriptions and clear leases; unfinished saves, acquisition groups, reviews, deletions, payload cleanup and any pending connector batch block transfer (settle or explicitly discard via the existing connector controls). No unverified scratch is copied. Source freeze and target incoming states are durable registry fences, visible in status, and ordinary collection mutations must check them before provider calls or writes. A successful import emits a handoff bound to the unique target installation ID. The source retires irrevocably before releasing the cutover receipt; only that target can activate through the normal commands. The private transfer artifacts are trusted local-operator inputs, not a cryptographically signed remote protocol or protection against an administrator deliberately cloning/editing the database. Rebind capture actors only on an activated imported collection using a retained historical actor/receipt and a fresh token. Preserve prior transfer lineage; no source service credentials or session state travels. Plan read-only, then explicitly freeze source admission, review, polling, delivery/ACK changes and other writes for the selected collection; resolve pending file intents/deletions and drain or preserve exact pending batches/leases safely. Refuse unresolved operations whose state cannot be proven. Produce a verified bundle and restore into a fresh target with connectors and delivery paused and no automatic writes. Verify import and independent consumer state before explicit cutover; fence the old collection durably before resuming the new one, and never run two authoritative writers for the same moved collection. Support safe abort before cutover. The initial implementation does not support rollback after source retirement; a later move back requires a new verified transfer. Repeated commit/activation for the same handoff must be safe; never authorize a second target. Never delete the source automatically; retain it read-only until an independently confirmed retirement. Ordinary corpus export remains separate. Include backup/restore and transfer tests with two collections, independent consumers, offline/uncertain states, corruption, stale plans, cross-collection leakage and interruption/replay.

### 6.2. Destination-aware clients

Firefox and future browser clients support several named servers, with separate visible server and collection selectors. The collection list is freshly discovered from that server's authorized capabilities. Trusted access needs no token; authenticated servers may hold multiple independent collection-scoped capture tokens under one server name. Persist the last selected server and the last selected collection per server; hide unnecessary selectors for unambiguous singleton choices, but require explicit selection if a remembered collection is no longer authorized. No legacy client protocols or fallback. Named remote CLI profiles remain collection-pinned. Each concrete capture destination binds a stable local server/profile ID, exact validated server origin, verified installation identity, collection ID and capture principal (a scoped token when required, or the stable shared trusted-capture principal when enabled). Same origin can host multiple collection destinations. Default or last selection is a UI convenience only; explicitly show the selected destination before submission and capture it with the immutable request/outbox entry. Every retry, receipt lookup and recent-history action uses its bound destination and original actor identity; never fall back to the currently selected profile, another collection or another host. Editing, deleting, locking or migrating a profile must not silently retarget pending work. Reconcile outstanding requests with the old authority before cutover; any rebind must be explicit and verified, with preserved request identity. Credentials remain separate from request envelopes; ask for authentication if unavailable, never persist plaintext tokens in the outbox. Require per-origin permission and HTTP consent as already specified. Enforce collection-specific capture grants and authorization in the shared server/core, not merely in the UI. A migrated destination changes only its own profile; other destinations remain untouched.

## 7. Safe deletion and recovery

Withdraw blocks normal reads, exports and delivery, emits revocation and retains private bytes. Delete permanently removes the selected saved source from live managed storage/registry, not just its access. The target is a canonical source in one collection including all versions, repeated saves, owned attachments/originals, private assessments/reasons, derived indexes and content-bearing capture metadata. Unrelated notes, user-supplied originals outside the managed library, and assets with remaining valid owners are protected.

Use the same source-independent manifest/ownership mechanism for every document type, regardless of how it was acquired. A minimal persistent deletion operation contains the exact target IDs, ownership/revision plan, digest, state and progress. CLI and dashboard invoke the same commands:

1. Plan read-only: enumerate affected versions, files, references, annotations, consumers and blockers; verify scope, relative paths, ownership and digests. Reject a stale confirmation.
2. Fence pending/in-flight acquisition, registration, reconciliation, backfill, export and delivery for the target. Deny normal content reads and queue withdrawals. Uncertain writes must be resolved first. Hold the installation writer authority and relevant registry fence.
3. Delete exclusively owned files and historical snapshots, preserving shared assets. Never follow symlink escapes or infer ownership from name similarity. Edited, moved, missing/untracked or conflicting paths require a visible reconciliation outcome; do not silently erase user changes.
4. Remove live source-bearing database content and rebuildable indexes, including staged payloads/annotations linked to that source as planned. Keep only minimal non-content IDs, immutable delivery header/digests, technical completion and suppression/ACK state needed for safe replay. Preserve the original event digest before redacting its payload. Do not claim that a changed payload is the same original event.
5. Verify local deletion and completion; an offline consumer's withdrawal may remain pending. Repeating or restarting each step must converge. Automatic rediscovery/backfill cannot resurrect explicitly deleted sources by default; explicit re-save is a deliberate new admission with appropriate fresh identity, not reviving a revoked version.

A new Save in the Firefox popup or dashboard Capture page can re-admit the same item once its deletion has completed. The capture's collection and original submit and receipt times fence retries. The previous document and capture receipt stay deleted.

Library deletion can proceed during provider I/O or with a saved connector page pending. The deletion plan includes exact matching inputs in ready connector pages and verifies exclusive or shared ownership of their files. Confirmation removes matching content, revokes its request IDs, and preserves the page cursor and unrelated inputs. A resumed poll records the removed revisions as suppressed.

Plan and report deletion of personal files visible in Obsidian if those files are managed; no independent Obsidian subsystem. Do not promise forensic erasure of WAL, SSD remnants, old backups, external consumer/publication copies, Git history or sync peers. Those require their own retention/withdrawal process. Backup restoration must reconcile later deletions and external ACKs before resuming.

## 8. Dashboard is a first-class server function

The collection switcher opens the current page on a first visit. Returning to a collection in the same browser tab restores its last page, subview, applied filters, and scroll position where the content is still available. Library and Staging also restore the selected item and split-pane positions.

Starting doc serve makes the authenticated web dashboard available alongside the API. Use simple HTML, CSS and JavaScript, without a mandatory frontend framework. Visible navigation, dedicated pages/full-size tabs, clear primary actions, compact tables and no false progress animation. Status and type badges belong immediately beside their corresponding title, using the shared wrapping title group throughout the dashboard; keep action controls separate. Scrolling search lists append pages automatically without shifting existing content and display the exact filtered result count. The same inline-editor trigger opens and closes its panel; use a shared native disclosure heading and chevron for collapsed groups. Scope every view and mutation to the authenticated actor/collection. Direct CLI equivalents remain available; no UI-only state machine.

| Page | MVP |
|---|---|
| Overview | Collection operations dashboard: actionable persistent failures and overdue work first; 24-hour, 7-day or 30-day activity of settled connector discoveries, completed assessments and disjoint current dispositions; current connector health, consumer receipt activity and backlog, indexing activity and coverage, staging limits and library counts. Activity is a read-only projection of retained receipts (not a transition log); outstanding intake/caption work is live, forwarding approval is not an ACK, and purged evidence/deleted connectors are not reconstructed. Preserve paused/idle states and disclose stale data on failed refresh. On reload, after access is confirmed, render the last displayed period from tab session storage scoped to the installation and collection. Include the previous connector and consumer rows and bookmark labels. Mark the preview as cached and fetch live data immediately. Only live data drives alerts and enables bookmark and tool actions. Keep installation/recovery diagnostics in a disclosure. |
| Capture | URL/single image/text/snapshot, target collection, Save/Stage, acquisition/coverage, receipt and current status. |
| Staging | Sort/filter by source, connector, author, date and keyword; metadata, preview, review history, selected/bulk save/filter/discard/restore, quota and retry state. |
| Save history / Library | Automatically appended pages of the canonical source list, preserving scroll position; author/tag search autocomplete is scoped to the collection. Book cards show title/type only; long Library and Staging previews are bounded and faded with Expand and sticky Collapse. Withdrawn sources has a return action. Filters for connector, source type, author, collection, tags, date, status and keyword; date sort. Show source URL, dates, coverage, repeated observations, versions, receipt and optional consumer state. Open origin, read-only saved Markdown preview, download Markdown/originals/attachments; browser can open downloaded files with user's chosen app. No web editor. Deleted content absent from normal history/search/export. Withdraw and Delete are explicitly distinct and show plan/progress. |
| Sources | Collection-owned directory of monitored identities, separate from Library documents and connector scheduling. Group by editable categories, search names/aliases/endpoints, filter platforms and monitoring state, merge explicitly selected identities and separate endpoints. Display committed connector reasons and links to connector settings. |
| Connectors | Available kinds, typed per-kind configuration forms including per-item admission policies, configured instances, interval, initial cutoff/backfill, next due, last attempt/success, coverage, counts and bounded error. Create/edit/test (bounded probe where supported), run once/now, pause/resume, enable/disable. No raw secrets. |
| Indexing & research | Flat semantic coverage, current run and publication state, shared 24-hour/7-day/30-day completed indexing chart, recurring schedule, manual indexing controls, retained model diagnostics and author coverage. Keep hosted authorizations and review separate; research combines collection-scoped filters, corpus coverage, result cards and the existing bounded Markdown export. |
| Settings | Installation/library/collection paths and status, safe config editing, scope grants, consumer subscriptions, credential references, quotas/retention and backup/diagnostics. Do not permit arbitrary path or command access via HTTP. |
| Operations / Inbox | Actual work/leases, pending delivery, ACKs, incomplete coverage, reconciliation and deletion jobs, actionable errors/notifications. |

Library and Staging each offer one search input for keywords and collection-scoped author, tag, document category, and file-format suggestions. Selected filters appear as editable chips before the search field and wrap above it on narrow screens. Suggestions omit active values and conflicting filters. A valid combination remains available even when it currently matches no items. A free-text query can narrow results further. Classifier audit offers suggestions for its retained author and document-type fields. Browser Back and Forward restore dashboard pages, tabs, and submitted search filters.

Library also offers Website suggestions in that search input and a Website field under Filters. Both controls apply the same removable chip. Known services are grouped across their hostnames and saved document types. Other sites are identified by hostname. The filter uses saved URLs and verified identities or provenance, including verified custom-domain Substack articles, so it applies to existing documents without updating vault files.

In a queue with batch controls, click a checkbox and Shift-click another to apply the second checkbox’s new state to the inclusive range in either direction. The range follows the current order of loaded rows and skips unavailable items. Clear selection or switch views to start a new range. The Library batch limit applies to the entire selection.

Library and Staging show available images in compact, horizontally scrollable rows. Selecting an image opens a viewport-sized viewer for the same version or staged candidate. Dashboard dialogs use a shared close button, Escape and backdrop dismissal, and return focus to the opener when it is still present. A dialog may block dismissal while it commits an action.

Serve preview safely as text or sanitized Markdown; never execute embedded HTML/scripts. Use scoped downloadable artifacts and bounded search (metadata and content via rebuildable SQLite text index where appropriate). Browser origin links must be validated. Local dashboard uses a renewable 24-hour session, same-origin/CSRF checks and no persistent bearer token exposure. A still-authorized session renews with the same opaque cookie and CSRF token on periodic dashboard checks, focus, and before actions when renewal is due. On trusted listeners an implicitly established trusted session reconnects automatically after cookie expiry or a service restart, only for the same installation and authorized collection. Listener access discovery is installation-level and requires no session. An explicitly rejected read may be retried after renewal; mutations are never automatically replayed. A credential-backed session requires an owner token again after actual expiry, revocation or restart; never downgrade it to trusted access. Network or transient service failures do not open the authentication form. Capture-only clients cannot gain administrative access.

## 9. Lightweight installation, supervision and backup

Default target macOS laptop and Linux server, same package/runtime and installation format. Install a pinned Python application (uv/pip-compatible), SQLite from the standard library, and optional provider/extraction binaries only for enabled features. No external database server, container runtime, separate worker service or perpetual polling on an offline CLI installation. Test native installation first; container packaging is optional. Run doc serve under a standard user/system service manager if continuous operation is desired. Default loopback HTTP. The intended deployment is localhost or a trusted private LAN. Explicit LAN HTTP may bind one selected RFC1918 IPv4 interface, with authentication required by default, exact Host/origin checks and a warning that traffic is unencrypted. Operator-approved `--auth trusted` disables credential requirements on the selected private LAN; it grants every reachable private-network peer owner access and must display a warning. Loopback defaults to trusted, optionally `--auth required`. No public listeners. Tokenless capture uses the explicit non-simple `X-Docsrc-Client: 1` header and accepts only native clients or Firefox extension origins, not ordinary foreign websites. Do not enable CORS. Keep CSRF-protected owner sessions. Capability discovery returns installation and capture principal identity; new clients send `X-Docsrc-Installation` and `X-Docsrc-Principal` on actual scoped requests and the server rejects mismatch. Authentication failure must never fall back to tokenless mode. Never bind wildcard/public interfaces or forward the port to the internet. No domain, HTTPS certificate or reverse proxy is required; internet-facing deployment is out of scope. No public database listener. Keep secrets outside Git, token values out of logs/responses and owner-only storage; no automatic provider/model fallback. Preflight checks supported SQLite features, permissions/paths, free space, optional tools, schema, version and endpoint health.

Coordinated backup: quiesce writes, fence/settle active operations, use SQLite's consistent backup API or a clean closed DB snapshot, and capture the managed library, retained immutable bytes, necessary staging, receipts, configuration (nonsecret) and deletion/recovery state at one logical checkpoint. Verify manifest, sizes, hashes and registry/file references. Exclude secrets, transient sessions, logs/caches and external unowned files. Use private/encrypted backup storage. Restore only into a fresh target, preserve identity/version/ACK/cursor state, relocate paths, reprovision credentials, disable automatic external effects until reviewed, reconcile later withdrawals. Verify on a disposable relocated installation with no original host available. Never copy only an active WAL-mode main DB file and assume a consistent backup; no shared SQLite over network/sync storage.

A Firefox extension is the first browser client. Use a stable extension ID, minimal permissions, documented persistent installation/signing, and a private bounded on-disk retry outbox with exact serialized request IDs/bytes across restarts, explicit reauthentication and recovery/discard, and no persistent bearer token in request envelopes. Mobile clients/share sheets can use the API; native mobile app and desktop plugin packaging are optional later features.

## 10. Implementation sequence and MVP acceptance

Build against fresh installations and the actual product requirements. Choose the simplest schema, API and configuration that support the lifecycle. The [implementation plan](IMPLEMENTATION.md) gives the order of work.

| Phase | Acceptance |
|---|---|
| U1 — Core and acquisition | One installable Python package with a typed acquisition/DocumentPacket contract. Implement the complete [acquisition capability matrix](ACQUISITION.md): automatic URL/file selection, explicit profiles, file/directory batches, tweet screenshot and clipping extraction, structured ebooks/documents, OCR, captions and audio/video transcription. Test bounded retrieval/conversion, exact available originals, multi-document results, provenance, author/tag metadata and truthful coverage with synthetic fixtures. |
| U2 — Registry and library | Real SQLite and one canonical Markdown tree; offline CLI save, deduplication, versions, metadata, export and explicit reconciliation. Atomic file/registry recovery and exact-version access, including after edits. No second registry or duplicated retained corpus. |
| U3 — Staging and deletion | Stage and promote generic supplied/locator candidates; preview, bulk review, capacity, policy and replay fencing. Source-independent deletion plan/apply, shared/edited/untracked-file protection, crash/restart, no resurrection and independent downstream withdrawal. |
| U4 — Optional service and dashboard | Actual browser tests for capture, staging, history/filter/search/preview/download, deletion, configuration and operations. Start/stop/restart service against the same local installation; direct CLI and HTTP command parity, including individual JPEG/PNG screenshot uploads with exact server-verified bytes, server-side parsing and idempotent retry, scoped authentication/CSRF and safe untrusted text rendering. |
| U5 — Collections, connectors and delivery | First-class collection management and isolation; verified portable transfer; multi-destination clients and scoped grants before consumer delivery. One scheduler, persisted typed per-kind configuration, RSS/PubMed and a fake adapter without scheduler changes; mixed per-item flags, cutoff/backfill, opaque cursor, partial page/retry/overlap/fence and no lost item. Local use with zero consumers; remote headless use with two independently acknowledged consumers. Test an independent receiver against the defined delivery contract, including migration without duplicate processing or cross-collection data. |
| U6 — Installation, recovery and client | Clean native install on macOS/Linux, optional service supervision, restart/reconciliation, verified portable backup/restore, Firefox packaging and cross-restart request outbox. |

Use small vertical slices with real SQLite, files, synthetic native acquisition fixtures, HTTP/Chromium and independent consumer tests. Never use live credentials, private data or external publication to test routine behavior. Live provider/server commissioning is separate from implementation acceptance. Domain-specific data, analysis, clinical state and publication remain outside Docsrc.


Library document filtering uses existing catalog categories (for example tweets, books and publications) or the registered original file extension (for example PDF and DOCX). The latter includes all current sources with that original format, irrespective of category; attachment extensions are not document types. CLI `doc library search --kind file:.pdf` uses the same filter. Author autocomplete projects one latest display label per canonical author key.

A native tweet's staging Save action explicitly excludes attachment downloads (remote links and verified source evidence remain); Save + media uses the existing acquisition limits and appears when attachments are detected. CLI `doc review promote ID --revision REV --media none` (or `--media all`) uses the same approval path. For already-acquired tweets, text-only promotion removes local media from the reviewed representation without downloading again. Other document types retain their required original evidence.
