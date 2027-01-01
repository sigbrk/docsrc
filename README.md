# Docsrc

The installed CLI is `doc`; the Python package and repository remain `docsrc`. Use `doc add INPUT` to acquire and register documents, `doc get` for scoped Markdown retrieval, and `doc search` for catalog search. Check `command -v doc` after installation to verify the executable is on your PATH.

A lightweight document acquisition and library application for personal use and optional downstream consumers.

- One CLI for retrieval, saving, staging, review, deletion, search, export and configuration.
- One SQLite registry and one canonical Markdown library per installation, with original files and attachments. Domain collections are the isolation and future host-transfer boundary, not separate active databases.
- Optional HTTP service and dashboard; configure automatic source collection and independent consumer delivery when needed.
- Source connectors return documents or acquisition requests through a common typed contract. Obsidian is an optional editor, not a runtime dependency.

## Specification and implementation

[Technical design](docs/DESIGN.md) · [Acquisition profiles](docs/ACQUISITION.md) · [Connector contract](docs/CONNECTORS.md) · [Implementation plan](docs/IMPLEMENTATION.md) · [Installation target](deploy/README.md)

Implementation is in development.

### Currently available (U1/U2 foundation)

Install Docsrc directly from GitHub with uv; no local checkout or manually managed virtual environment is needed. On macOS, install uv with `brew install uv` if necessary. uv selects or provisions a compatible Python (3.12+).

```sh
uv tool install "git+https://github.com/sigbrk/docsrc.git@main"
uv tool update-shell
doc --version
```

To select a different development branch, tag or exact commit, replace `main` explicitly. During this stacked migration PR, the preview branch is `obsidian-legacy-migration`:

```sh
uv tool install --upgrade --reinstall \
  "git+https://github.com/sigbrk/docsrc.git@obsidian-legacy-migration"
doc --version
```

`doc --version` (or `doc -V`) reports the installed package version, requested Git ref when recorded, and exact installed commit from PEP 610 metadata. It works before initialization and without network or database access. A local checkout/wheel without Git provenance cannot report a trustworthy commit. Older builds without the flag should be explicitly reinstalled from the desired ref. If your shell still finds another executable, inspect `command -v doc`, `uv tool list`, and `uv tool dir --bin`; reopen the shell after PATH changes.

Routine updates to the **same** selected source use `uv tool upgrade docsrc`; a branch switch or pinned-commit change requires the explicit install command above with the desired ref. For deterministic installation, use a full Git commit SHA instead of a moving branch. Upgrading uv itself is not upgrading Docsrc. Stop any running Docsrc service before upgrading the tool, and restart it afterwards. The install/upgrade does not initialize or migrate a vault. 

For an existing v13 or v15–v43 registry, stop the service and other writers, verify a coordinated backup, then run `doc migrate --apply` and `doc doctor --deep`. The migration validates and creates a private registry backup in the same offline operation; `--plan` is optional. See [registry upgrade](docs/SEMANTIC-INDEXING.md#upgrade-an-existing-v13-v15-or-v16-installation). Registry v44 adds collection-local [article references](docs/CONNECTORS.md#linked-articles-from-x-posts). Registry v43 shares [source metadata](docs/DELIVERY.md#optional-source-context) by default. Each subscription has a switch in Consumers → Delivery settings. Registry v41 adds per-collection [reclassification history](docs/ADMISSION.md#reclassification-results). The service fills in existing YouTube channels in the background after startup. Upgrading from v36 or v37 preserves unfinished Staging actions without retrying them or creating deliveries. Both migration modes report counts by action in `preserved_pending_reviews` when present. After upgrading, check `independent_reviews` in `doc operations` for the affected collection. These are incomplete action receipts, separate from consumer acknowledgements. Registry v35 preserves ready v33 and v34 connector batches in place. Include the private state directory and its `work` files in the coordinated backup. This explicit migration is distinct from `migrate-legacy` and does not modify the vault.

Use `uv tool run --isolated --from "git+https://github.com/sigbrk/docsrc.git@obsidian-legacy-migration" doc --version` to inspect a preview build without replacing your installed tool. To choose an existing interpreter, use `--python /absolute/path/to/python3.12 --no-managed-python`. Developers can install from a checkout with `uv tool install .` or use an editable installation in a separate test environment. The checkout-free GitHub installation, explicit ref switching, and tool upgrade path are exercised by CI on macOS and Linux.

### Server dependencies

`uv tool install` installs Docsrc and its Python dependencies. Run the [Homebrew installer](deploy/install-homebrew.sh) from a Docsrc checkout on macOS or Linux to add the external tools for captions, media, PDFs, books, OCR, and Git delivery. Add `--codex` if you use Codex for inference.

```sh
bash deploy/install-homebrew.sh --codex
```

For a manual Homebrew install, use the commands below. You can reuse an existing `mutool` from MuPDF.

```sh
brew install uv git yt-dlp ffmpeg poppler pandoc tesseract
command -v mutool >/dev/null || brew install mupdf-tools
brew install --cask codex  # Optional for Codex-backed inference
```

| Feature | Server setup |
| --- | --- |
| X monitoring, historical archival, and ordinary media | FxTwitter is the default. To use [TwexAPI](docs/CONNECTORS.md#x-backend-and-twexapi-credits), add the key in **Settings → Credentials** and select it in X settings. Install `yt-dlp` for optional X video captions. |
| Substack | Public feeds and archives use the built-in client. For subscriber retrieval, add a scoped session in **Settings → Credentials**. The shared `.substack.com` session goes in `STATE/cookies/substack.com/substack.com.cookie`. Use mode `0700` for the directories and `0600` for the file. [Subscriber cookie setup and per-host files](docs/CONNECTORS.md#experimental-subscriber-acquisition) |
| Semantic indexing, admission classification, and hosted screenshot extraction | For Codex, sign in as the Docsrc service user with `codex login` or `codex login --device-auth` on a headless host. Alternatively, add the OpenAI or OpenRouter key in **Settings → Credentials**. OpenRouter vision uses the same OpenRouter key. `OPENAI_API_KEY` and `OPENROUTER_API_KEY` take precedence when set. [Semantic indexing](docs/SEMANTIC-INDEXING.md) |
| External Git consumer | Use Git and the same Python runtime as Docsrc to run the standalone [`consume.py`](clients/git-delivery/consume.py). It uses the Python standard library. Run the command from **Consumers**, with a dedicated private Git clone, Git author identity and remote credentials. Supply a consumer token if the server requires authentication. [Git consumer setup](docs/ADMISSION.md#external-git-consumer) |
| YouTube | `yt-dlp` resolves channels and fetches captions. If you opt into YouTube cookies, upload the file in **Settings → Credentials** or provision `STATE/cookies/youtube.com/youtube.com.cookie`. [YouTube connector](docs/CONNECTORS.md#youtube-channel-monitoring) |
| PDF, EPUB, DOCX, and OCR | Poppler provides PDF text and image tools, `mutool` reads PDF outlines, Pandoc handles EPUB and DOCX, and Tesseract provides local OCR. |
| RSS, PubMed, public web, and Markdown/text | These use Docsrc's built-in adapters. The dashboard uses the same Python service and SQLite registry. |

If you only have uv's managed Python, run the adapter from the checkout with `uv run --no-project --python 3.12 python clients/git-delivery/consume.py` followed by the arguments shown in **Consumers**.

For **MOBI/AZW3**, install Calibre for `ebook-convert`. Use `brew install --cask calibre` on macOS or your distro's Calibre package on Linux, such as `sudo apt install calibre` on Debian or Ubuntu.

For **local audio/video transcription** and optional **YouTube audio fallback**, Docsrc calls FFmpeg and `mlx_whisper`. On Apple Silicon macOS, run `uv tool install --python 3.12 mlx-whisper` and `doc model prepare` as the service user. On Linux the CPU package resolves with `uv tool install --python 3.12 --with 'mlx[cpu]' mlx-whisper`. Verify a sample transcription on the server before enabling fallback. [MLX CPU and CUDA requirements](https://github.com/ml-explore/mlx#installation)

For **OpenRouter vision on Linux**, convert HEIC or TIFF inputs to JPEG or PNG first. Docsrc uses macOS `sips` for those conversions.

Put the installed executables on the `PATH` of the account or service unit running Docsrc. Run `doc --installation /path/to/state doctor` as that user and check `dependencies`. Keep credentials on the server and provision them separately after a transfer.

**Settings → Acquisition → Saved video storage** lists unique video files across collections, including their size, save date, and original X post when available. After a successful manual X transcription with **Allow larger media**, the attachment is a separate, downloadable transcription copy. **Auto-delete** is off by default. Enabling it also applies the selected age to existing transcription copies. **Purge retained videos** previews the files and bytes before confirmation. Cleanup preserves transcripts, archived videos (including older Library versions), shared files still in use, and consumer deliveries. Temporary broadcast replays are discarded immediately after transcription.

**Operations → Captures → Capture diagnostics** shows the most recent 50 capture issues for the selected collection, with timestamps, capture IDs, actions and outcomes. The private history survives restarts on this installation. For X replays, if Whisper produces readable text with inconsistent segment times, Docsrc keeps the text and original JSON with a timing warning. Check the indicated segment against the recording before relying on timestamps. Malformed output still fails transcription.

**Overview → Needs attention** lists unavailable server tools, including those used by optional features. Select a tool for repair steps and **Check again**. Docsrc checks local startup, MP4 demuxer support, Whisper CLI options and local model files without downloading weights, running inference or contacting providers. A passing check cannot guarantee that a particular recording will decode or transcribe.

Overview starts background checks on demand and shares the results across collections. To tune checks, set `DOCSRC_TOOL_CHECK_INTERVAL` (default 300 seconds, range 30–86400) or `DOCSRC_TOOL_CHECK_TIMEOUT` (per command, default 10 seconds, range 1–60) in the service environment and restart Docsrc. Diagnostic output is limited to 128 KiB per command to bound memory use.

### Remember a local installation

The first `doc init` remembers the installation and its initial collection for the current OS user. Initializing another installation leaves the original selection alone. To select an existing server, copy **State directory** from **Settings → Credentials → Installation → Paths and installation ID**. Run these commands as the service user. The server can stay running for setup.

```sh
doc --installation "/path/to/private-state" --collection finance config use
doc config defaults
doc library list
```

For `config use`, specify a collection ID or a unique display name. Docsrc stores the ID, so a rename preserves the selection. Omitting `--collection` selects the sole collection or leaves a multi-collection installation without a preferred collection. Use `doc --collection biology config use` to change the preference or `doc config clear-defaults` to remove the file. Clearing defaults leaves the installation intact.

The private file `~/.config/docsrc/config.json` (or `$XDG_CONFIG_HOME/docsrc/config.json`) stores the absolute state path, installation ID and collection ID. A missing or replaced registry stops automatic selection. Explicit `--installation` takes precedence over `DOCSRC_INSTALLATION`, followed by the saved state path. Specifying the saved installation again keeps its preferred collection. Other installations never inherit that preference. With no selection Docsrc uses the platform state directory. The offline X cleanup also uses this installation lookup and still requires the service to be stopped.

For ordinary local document commands, `--collection` takes precedence, followed by the collection containing the working directory, the saved collection and finally a sole collection. Installation-wide commands, credential grants and transfers retain their own selection rules. Remote destinations have their own collection settings.

The unified CLI now supports a private installation, saving UTF-8 Markdown/text, PDF text layers, WebVTT, supplied HTML, public websites and explicit bookmarks, deterministic local batches, verified Markdown reads, and registry status:

```sh
doc --installation /path/to/private-state init --library /path/to/library
doc --installation /path/to/private-state add note.md
doc --installation /path/to/private-state add ./documents --tag research
doc --installation /path/to/private-state add https://example.org/article
doc --installation /path/to/private-state add https://example.org/ --bookmark
doc --installation /path/to/private-state library list
doc --installation /path/to/private-state search "research" --tag science
doc --installation /path/to/private-state library show SOURCE_ID
doc --installation /path/to/private-state library versions SOURCE_ID
doc --installation /path/to/private-state library show SOURCE_ID --version VERSION_ID
doc --installation /path/to/private-state status
```

The core retains exact previous revisions when the same verified source changes, and replays old requests against their historical manifests. Shared original/attachment bytes are scoped to collections. An owner can attest a verified identity alias with `library alias SOURCE_ID NAMESPACE EXTERNAL_ID --evidence ...`; the original conservative tweet screenshot/URL matcher is integrated; other provider reconciliation remains outstanding. PDF, web and tweet representations currently declare partial coverage. X/Twitter status URLs use the extracted native thread/media fetcher and deduplicate by status ID for identical options; use --reprocess to refresh. EPUB, MOBI/AZW3, DOCX and structured PDF use the extracted original conversion algorithms. Use --profile book for PDF books, --preserve-layout/--page-markers for PDFs, --sections for derived Markdown, and inspect to examine source structure without saving. Pandoc, Poppler, MuPDF (outline detection), and Calibre (MOBI/AZW3) are optional capability dependencies. Local image OCR and semantic screenshot/clipping acquisition are available. `--profile tweet-screenshot` or `--profile clipping` requires an explicit `--vision-model provider/model` and an operator-configured `OPENROUTER_API_KEY`; up to three distinct comma-separated OpenRouter models may be authorized in order, with at most one call per model. Fallback follows a confirmed retryable failure or unusable response, never an uncertain transport outcome. No implicit hosted processing. The same request ID replays prepared outputs without another call. An uncertain hosted attempt without a prepared result requires a new request ID to authorize another call. YouTube prefers the original yt-dlp caption pipeline (creator before automatic; `--language en` by default). `--caption-file FILE --caption-kind creator --language en` supplies a WebVTT track for one YouTube URL without retrieval. Explicit `--profile audio` / `--profile video` uses the original MLX Whisper invocation and local FFmpeg decoding; install the optional native tools. On first use, the CLI offers to download the pinned default MLX Whisper model into its private cache; `DOCSRC_WHISPER_MODEL` can instead select an existing absolute local model directory (optional `DOCSRC_WHISPER_MODEL_ID` label). `--language`, `--transcription-model` and `--continuous-context` select the processor options; auto language and independent windows are defaults. Input files remain subject to the existing 25 MiB artifact limit and a one-hour decoded audio budget. Use `--youtube-audio-fallback` to explicitly permit downloading and transcribing audio when matching captions are missing or their transfer fails. No hosted transcription. Manual PubMed/DOI, RSS/Atom, Reddit and podcast feed/episode acquisition are available. `doc add pmid:12345`, `doc add doi:10.1234/example`, `doc add FEED_URL --profile feed`, and `doc add FEED_URL --profile podcast --episode GUID --podcast-transcript` use the common registry. `--record-file FILE` supplies an authorized provider response without retrieving it; `--transcript-file FILE` supplies a podcast text or WebVTT transcript. Reddit public JSON is subject to provider access restrictions; access denial fails closed. Feed responses and DOI lookup responses are retained as observation evidence without versioning unchanged items. Existing Crossref-only and later PubMed sources are not automatically merged. Current-version keyword search (SQLite FTS5), exact author/year and nested tag filters, metadata-only corrections, vocabulary-based path tags, and corpus/timeline exports are available. `library reconcile` verifies current Markdown and rebuilds the index without OCR, transcription or network access; it reports edited/missing notes without overwriting them. `library metadata SOURCE_ID --version VERSION_ID --tag TAG --author NAME` explicitly corrects metadata through normal version history (supplied tag/author lists replace existing lists); stale versions are refused. `library tag-vocabulary --add history/ww1` configures approved path tags; `add DIRECTORY --tags-from-path` matches only that vocabulary, with selected-root-relative input paths retained privately. `get --author NAME --timeline`, `get --query WORDS --tokens N`, and `get --checkpoint NAME` reuse the original lexical ranking, rendering and output budgeting; `--new-since NAME --checkpoint NAME` advances the same selection after output succeeds. Exports are textual corpus Markdown, not self-contained asset bundles; managed note-relative links refer to the source note. Private staging and explicit review are available: `doc stage INPUT` stores supplied evidence without retrieval or library writes; `doc review list` and `doc review show ID` inspect candidates. `doc review acquire ID --revision N` freezes acquired output for review (explicit `--allow-hosted-vision` is additionally required for a configured hosted vision request). Promote only a reviewed ready representation with `doc review promote ID --revision N`. Filter/restore/discard and refresh use the same revision fence; bulk actions accept explicit ID:REVISION pairs. Use `--request-id` for replay; resume interrupted promotion with the original action ID and expected revision. `review capacity` and `review limits` expose quotas/backpressure. Discard erases private payloads, retaining minimal replay state. Overflow defaults to oldest-first eviction; select Reject new candidates in Settings or use `doc review limits --max-items 1000 --max-bytes 536870912 --overflow-policy reject` to opt out. When a verified staged write needs room, eviction takes automatically filtered Set aside items first, then eligible Inbox items, oldest first in each group. Incoming automatic filters and separate connector delivery copies never displace Inbox items. Manual Set aside selections, unfinished operations, retained delivery copies and saved documents stay protected. Evictions are visible in history and capture receipts. If no complete safe eviction plan exists or the disk reserve would be violated, admission is rejected. Multi-output candidates are reviewed as a group. `doc withdraw SOURCE_ID --version VERSION_ID` fences normal reads and exports without deleting bytes; `library withdrawn` lists retained IDs. `doc delete SOURCE_ID --plan` reports an exact read-only ownership plan and digest; `doc delete SOURCE_ID --confirm DIGEST` applies only that unchanged, unblocked plan. Resume interrupted deletion with the same digest. Exclusive files and linked single-source staged payloads are removed; shared/untracked/external files are preserved. Mixed candidates must be resolved explicitly. Deletion blocks automatic readmission of known identities and cached requests. An owner may explicitly readmit one known identity with `add INPUT --resave-deleted SOURCE_ID --request-id NEW_ID`; this creates a fresh source and never revives old receipts or versions. Multi-output re-save and other suppressed aliases require separate reconciliation. Local deletion does not erase backups, sync peers, SSD/WAL remnants or downstream copies. The first U4 service slice is available. `doc auth create --role owner --label dashboard` issues a one-time-displayed owner token; `doc auth create --role capture --label firefox` issues an independent capture-only token. `doc serve --port 8765` serves the owner dashboard at `http://127.0.0.1:8765/` and the v2 capture API. While serving, ordinary local CLI commands use the authenticated private Unix socket; they never open a competing writer or fall back after an uncertain service response. `auth list` omits secrets and `auth revoke ID` disables a credential and its sessions. Browser sessions expire after 15 minutes; owner writes require same-origin CSRF protection. Capture-only credentials submit or check their own receipts, not read library or review content. The HTTP adapter accepts one URL, bookmark, supplied text/snapshot or JPEG/PNG image (up to 8 MiB) per capture, never arbitrary server paths. It uses the original acquisition and registry lifecycle; observation-only evidence does not change single-input cache keys, although different tags/options still can. Supplied browser snapshots have scoped content identities and never replace more complete native provider records automatically. The dashboard supports capture, staging, library/version previews and downloads, withdrawal/deletion planning, and basic health/settings. Browser captures staged with explicit server retrieval authorization are automatically acquired by the service into private reviewable content, including existing queued captures; failed or interrupted attempts require explicit retry. This does not automatically save sources or change the no-retrieval semantics of manual CLI staging. The dashboard detects a single pasted HTTP(S) URL (or www. link) and retrieves its available content; other input is supplied text. Keep as text disables retrieval, while pasted page text records the supplied text and source URL without retrieving the page. Capture feedback shows pending operations, verified saves, review readiness and errors, with links from owner receipts to the exact registered version or staging candidate. The staging card has one inline review disclosure: Approve registers the document, Set aside retains it privately outside the inbox (open the Set aside tab and select Restore to inbox), and Discard removes the private payload. The dashboard renders verified Markdown inline (bounded previews, complete Markdown downloads). In Settings, optionally map the browser's exact Obsidian vault ID and the library's vault-relative folder; links remain disabled without that explicit mapping. The browser must have the corresponding vault files locally or synced. For trusted LAN use, `doc serve --lan 192.168.1.50 --port 8765` binds only that private IPv4 address (replace the example with the server's address). Browse to the matching HTTP address and enable local/LAN HTTP consent in Firefox's capture settings. Credentials and content are unencrypted on LAN HTTP: use a trusted network and never forward the port. No public domain or certificate is required. Owner settings manage staging quotas, approved tag vocabulary and credential revocation; operations show pending intents and expose explicit recovery (also `doc operations --recover`). The library supports metadata corrections and deletion of withdrawn sources. Recurring RSS/Atom and PubMed connector scheduling is available: create a paused instance with `doc connectors configure CONFIG.json` (or a single TOML definition), inspect with `connectors list`, run explicitly with `poll --once ID`, enable with `connectors resume ID --revision N`, or use the owner dashboard. Stage is the default; RSS author policies resolve admission per item. The scheduler runs only enabled due instances while the service is running, and retains exact pending inputs and the old cursor until all items settle. Explicit paused-batch discard requires its current digest. PubMed searches are bounded to 20 records per window and fail visibly if exceeded; narrow the query. First-class domain collections and offline same-schema collection transfer are implemented in the U5 slices; U5c adds named destinations and optional credentials; U5d adds durable consumer delivery; next: U6 operational qualification. See [Design §6](docs/DESIGN.md#6-collection-export-and-optional-delivery) and the revised U5 sequence. Real Firefox-extension commissioning remains outstanding. Use --profile to select an implemented profile and --reprocess to bypass the unchanged-local-input cache. The database schema targets fresh installations. A separate one-time legacy `.ingest` migration utility is available in the migration slice; it is not a runtime compatibility layer. Do not point development tests at a production library.

### Local domain collections (U5a first slice)

Create and select collections from the trusted local CLI. With one collection, no selector is needed; `doc --collection biology init` can initialize a named single-collection installation. With multiple collections, the actual current working directory inside a managed collection subtree selects that collection, otherwise specify `--collection` before the command. Explicit selection overrides cwd.

```sh
docsrc collections create biology
docsrc collections create finance
docsrc collections list
doc --collection biology add /path/to/paper.md
doc --collection finance stage /path/to/report.md
doc --collection biology search "protein"
doc --collection finance review list
doc --collection biology get
```

Local CLI library, staging/review, metadata, retention, tags, status and corpus export select exactly one collection, including through the same-user socket. Capture credentials are bound to one collection (e.g. `doc --collection biology auth create --role capture --label firefox`). Owner credentials are installation-wide; use `/api/v2/collections/biology/library` etc. for scoped owner API requests (unprefixed routes infer only a singleton). Dashboard selection is unnecessary with one collection. Connectors carry their collection, and one scheduler polls all enabled instances. Collection creation is idempotent and creates the empty managed subtree. **Remaining:** U6 real Firefox commissioning, installation backup/restore and native supervision. Collection host transfer is available below. Collection transfer remains same-schema only; existing v13 or v15 installations can use the explicit offline registry migration.

### Offline collection transfer (U5b)

Move a single collection to a fresh installation while keeping all other collections on the original host. This is a private same-schema transfer, not a corpus export, live replica, or legacy database migration. Stop the source service, pause the selected collection's connectors and settle unfinished saves/reviews/deletions/batches. Ordinary collection selection (explicit flag, cwd or sole collection) still applies.

```sh
# Source host (choose the actual installation and collection)
umask 077
doc --collection biology transfer plan
doc --collection biology transfer export /private/biology-bundle --confirm SNAPSHOT_DIGEST
# Copy the private bundle to the destination host using a trusted channel.
doc transfer import /private/biology-bundle /private/biology-instance > handoff.json
# Return handoff.json to the source and commit there:
doc --collection biology transfer commit handoff.json > approval.json
# Return approval.json securely to the destination:
doc --installation /private/biology-instance/state transfer activate approval.json
```

Replace SNAPSHOT_DIGEST with the digest from the successful plan. Import creates `state/` and `library/` beneath a new target directory and rebuilds the search index. It stays read-only until activation; the source remains read-only after commit. The new installation has a single collection, so routine commands do not require a collection flag. Choose an explicit installation path if it is not the default. Reissue owner/capture credentials and explicitly resume connectors as desired. Historical capture principals can be reissued on the activated target with `auth create --role capture --label LABEL --rebind-principal capture-OLD_CREDENTIAL_ID` if they have a retained receipt in that collection. New tokens only; old credentials do not travel. Reconcile uncertain client requests before moving and explicitly change their destination; automated client migration is not yet implemented.

A failed export leaves the source frozen. Use `status` to find the transfer ID; retry into a new bundle directory or run `transfer abort --confirm TRANSFER_ID` on the source before commit. A committed source cannot be aborted; replay commit with the same handoff if its response was lost. Source retirement never deletes files. The handoff/approval and bundle are trusted private operator artifacts, not an authenticated remote protocol; keep approval secrets out of Git and logs. Do not clone an activated installation or manually edit receipts to bypass the single-authority protocol. Pending connector batches and unresolved writes must settle before this initial transfer slice; no live migration or rollback after cutover. A later move back uses another verified transfer.

### Rename a collection

**Settings → Collections → Create collection** assigns a permanent UUID and uses the entered name as the display name. Docsrc derives the vault folder from that name when available.

In **Settings → Collections**, use the actions beside any collection to open it, rename it, preview a split, or delete it when empty. The server rechecks that a collection has no retained records, settings, credentials, transfer state or vault content before removing it. Press **Shift+C** or click the current collection name to switch directly when there is just one alternative. With more choices, the navigator opens at **Collections** with the most recently used alternative highlighted. Press **Enter** to switch or **l** to browse its pages before choosing a destination.

Use **Rename** or run `doc --collection reference collections rename "Research Library"` to edit the display name. `doc collections list` reports IDs and any assigned display names. A single collection can be renamed without supplying `--collection`.

Collection display names were introduced in registry v29. Upgrade existing installations to the current registry with `doc migrate --apply` while Docsrc is stopped. Finish or abort any transfer in progress first.

### Prepare a smaller collection for transfer

Use **Settings → Collections → Split collection**. **Server transfer bundle** is the default. Enter a **New collection name** and select the documents and legacy authors to keep. **Server vault folder** is optional. Docsrc normalizes the display name to a folder name such as `finance` for Finance, and the preview shows the resulting path. The tally includes manual and semantic tags, staging and audit records, and the pending consumer deliveries kept in the archive. In **1. Prepare the split**, copy the command, stop the source service, and run the command on the source computer. Repeat it to resume an interrupted preparation.

The prepared bundle contains a new UUID collection stored in `library/<folder>/`. Docsrc moves the copied registered files and updates local links to retained files when their targets change. Original files in the source vault stay intact. Selected document and version history, the complete semantic taxonomy (including unused tags), applicable indexing, configured sources, connector checkpoints, staging and admission audit travel with the copy. The old consumer subscriptions, queues and ACKs stay in the original archive. Retained delivery events let a fresh subscription backfill eligible current notes. Host credentials stay local. The original collection is never frozen by this workflow.

The split clears a recorded connector lease in the copy after taking the source writer lock. If a connector has an unfinished batch, finish that poll on the source before retrying.

Use the same Docsrc build with registry v36 on both machines. In **2. Transfer to the server**, enter an SSH alias or login and the absolute path of a new server installation. Once preparation reports `ready`, run the copied SSH command **on the source computer**. The terminal shows copy progress in bytes before server import and activation. SSH uses your normal host configuration and host-key verification. If the remote shell cannot find `doc`, run `command -v doc` in a terminal on the server and enter that absolute path in **Remote Docsrc executable** or pass it with `--remote-doc`.

```sh
doc --installation /private/local-state transfer send-split WORKSPACE_ID user@server /private/docsrc-server
```

Docsrc copies the verified bundle, imports it into the new root, retires the private prepared copy, and activates the server collection. Repeat the same command after an interrupted handoff. On the server, start Docsrc with `doc --installation /private/docsrc-server/state serve`.

On the source installation, **Settings → Storage → Server transfers** lists local split workspaces, their sizes and timestamps, and the total space used. The source service removes eligible workspaces after 14 days of inactivity by default. Change the expiry there or choose **No expiry**. Cleanup leaves the original vault, standalone splits, and the server collection intact. Workspaces with an unconfirmed server activation are retained so the handoff can be retried. For an older SSH handoff, rerun the same `send-split` command to record successful activation and start the expiry clock.

For a manual handoff, use the ordinary import and activation commands. The transfer manifest lists registry tables by name. `documents` counts captured documents, and `sources` counts monitored publishers, people, and feeds.

```sh
umask 077
# Source host. Start with --plan to get DIGEST and WORKSPACE, then use the same filters with --confirm.
doc --collection reference collections split --server-transfer --new-name Finance --include-legacy-author "author key" --plan
doc --collection reference collections split --server-transfer --new-name Finance --include-legacy-author "author key" --confirm DIGEST --workspace WORKSPACE
# Copy the reported bundle privately to the server and run:
doc transfer import /private/copied-bundle /private/docsrc-server > handoff.json
# Copy handoff.json back to the source host and use the reported workspace ID:
doc transfer commit-split WORKSPACE_ID handoff.json > approval.json
# Return approval.json privately to the server and run:
doc --installation /private/docsrc-server/state transfer activate approval.json
```

Pass `--installation` before the command when using a custom source state directory. The private workspace under `state/server-transfers/` retains the prepared transfer and its handoff state. Keep it until you have verified activation. If the import completed but `handoff.json` is missing or empty, repeat the same import command to recover it before activation. Keep the original installation offline as the complete archive. On the server, reprovision credentials, create a new consumer, and resume the connectors and schedules you want. Use consumer backfill **From now** for future changes only or **Current** to send eligible existing notes.

#### Standalone local copy

Choose **Standalone local copy** to create a separate installation for local use or explicit transfer. This mode keeps the original collection ID and copies applicable consumer records into the separate installation with automation paused. Use **Copy offline split command** after choosing the destination.

The command line offers the same selection. Find the exact author key and selection digest in the plan output.

```sh
doc --collection reference collections split --new-name "Research Archive" --include-legacy-author "author key" --plan
doc --collection reference collections split /private/research --new-name "Research Archive" --include-legacy-author "author key" --confirm DIGEST
```

Choose a folder that does not exist yet, outside the original vault and private state directory. You can use a full path or start with `~/`, such as `~/Documents/research-split`. Docsrc creates that parent folder with the vault in `library/` and the database and private state in `state/`. If selection changed before the stop, run the preview again. The copy has a new installation ID and retains the collection ID, configured sources, connector checkpoints, the complete semantic taxonomy including unassigned tags, and applicable indexing. It preserves selected history, original evidence, applicable receipts and deliveries, and independent staging and audit records. Entries tied to excluded documents and summaries or replay records spanning both sets stay in the archive. Exact retained files can still quote or contain evidence about other documents. The CLI reports any former manual tag paths that could not be added to the approved vocabulary because their normalized paths are invalid or collide.

Run the ordinary transfer from the new state directory, for example `doc --installation /private/research/state transfer plan`. Keep the original installation offline as the complete archive when you activate the server. On the server, reprovision credentials and resume connectors, consumers and semantic schedules explicitly. Run `doc library views` if you want to regenerate Obsidian navigation pages there.

### Intended workflow

 The acquisition modules and their tests are in tools/ and tests/; service assets and the browser client are in src/docsrc/server/static/ and clients/firefox/. The intended workflow is:

```sh
doc init
doc add URL
doc add book.epub
doc add ./screenshots --profile tweet-screenshot
doc stage URL
doc review list
doc library list
doc auth create --role owner --label dashboard
doc serve
```

The CLI works without a persistent process. Starting the service makes the same library available through the authenticated local API and dashboard; recurring connectors are integrated in U5. No external database or container runtime is required.

### Working in the dashboard

Hackerman is the default on a new browser. **Settings → Appearance** keeps your existing theme choice, including Light and Dark. Controls and numbers use IBM Plex Mono. Headings and reading text use IBM Plex Sans.

Press **c** or choose **Navigate** to browse the current collection from its root. Use **j** and **k** to move, **l** to enter a directory, **h** to go up, and **Enter** to open the highlighted destination. The arrow keys also work. From the collection root, **h** shows your collections. You can browse into another collection and open a destination such as **Connectors → X / Twitter → @author** in one step. Use **Esc** to close the navigator.

On wider screens the left pane shows the parent directory, the middle pane holds the cursor, and the right pane previews the highlighted destination. Press **f** from the dashboard or the navigator to start typing in Find. It searches all available collections and puts matches from the active collection first unless the query names another collection. Type `biology conn x aleabi` or `aleabi conn biology` to find the configured X source `@aleabitoreddit` in Biology. When an author matches equally well in Connectors and Sources, the connector entry comes first.

Use **↑** and **↓** while typing, or press **Tab** into the results to move with **j** and **k**. **Shift+Tab** returns to the search field. Press **Enter** to open the match or **Esc** to return to your previous row.

**Staging** and **Library** open in Split. Drag the divider or focus it and use the arrow keys. Double-click to reset its width. List gives the whole screen to the queue, and Feed shows consecutive documents. Unread titles are bold. When a document appears in the reader or feed, its list title switches to regular weight. This browser remembers up to 10,000 recent IDs per queue, installation and collection. A new Library version starts unread. On a phone, tap a row to read it and use **Back** to return to the list.

**Set aside** moves a candidate out of Inbox and keeps it in staging. Open **Staging → Set aside → Restore to inbox** to bring it back. An item you set aside manually is protected from automatic overflow eviction. Automatically filtered items share that view and are subject to recovery and capacity settings. **Discard** is a separate destructive action available in the source evidence, in Set aside and in bulk actions. You have 30 seconds to cancel it.

**Search Library and Staging.** Type `from:"Ada Lovelace" -from:Bob tag:research` or use the same filters through suggestions. Space commits a complete filter. Tab and Shift+Tab cycle suggestions, with Enter accepting the highlighted option. Tab accepts a sole match immediately. Press Escape to dismiss the list and Tab to leave the field. Picking a suggestion or changing a chip refreshes results immediately. Press Enter to submit free text. Click a chip to edit it, Escape to cancel, or Ctrl/Command+A in the search field to edit the complete expression. Separate words and tags must all match. Repeated authors, types, sites or sources are alternatives. Prefix a filter or word with `-` to exclude matches. Double quotes keep a phrase together.

Library supports `site:example.org`, `platform:x`, `origin:semantic`, `indexed:false`, `is:repost`, `is:bookmarked`, `has:video`, `sort:oldest`, inclusive publication dates `since:2026-01-01 until:2026-01-31` and save dates like `added:>2026-01-01`. `sort:newest` and `sort:oldest` use the post date with undated items last. `sort:captured-newest` and `sort:captured-oldest` use the current version’s save time in Library or original arrival in Staging. In classifier audit those alternatives use the action time. Relative dates use UTC and support today, yesterday, days, weeks, 30-day months and 365-day years. Both queues support `from:`, `type:`, `source:`, `tag:` and view-specific sort choices. The dashboard accepts `in:library`, `in:bookmarks`, `in:notes`, `in:staging`, `in:inbox` or `in:filtered` to switch views. Classifier audit has its own author, type, sort, period and outcome controls.

Choose **☆ Save search** to save the applied view for owners of this collection. Use **…** beside a saved search to rename, update, copy or delete it. Edits to the active search are temporary until saved. Relative dates recalculate when reopened. Saved searches are private server preferences in the installation state directory and do not travel with offline collection transfers. Older browser pins remain accessible from the same browser.

| Shortcut | Action |
| --- | --- |
| c | Browse pages, collections, settings and saved views |
| f | Open the navigator in Find mode |
| / | Focus the page search |
| Shift+Down / Shift+Up | Next / previous item |
| Space or Enter / Esc | Toggle the fullscreen reader / exit fullscreen |
| o | Open the current document’s original URL in a new tab |
| x | Toggle selection |
| s | Save the open Staging item to Library |
| Shift+f | Forward the open item in Staging or Library |
| d | Set aside the open Inbox item or schedule deletion of the open Library document |
| b | Toggle the Library bookmark |
| u | Use the most recent available Undo |
| ? | Show keyboard shortcuts |

Customize or clear a binding under **Settings → Shortcuts**. Bindings are saved in the browser and apply across collections. Shortcuts pause while editing a field or using a dialog. Vimium can keep `j` and `k` for scrolling. To use shortcuts such as `f`, `d`, and `o` in Docsrc, open Vimium’s **Excluded URLs and keys**, add a rule for your Docsrc URL, and enter `f d o` under **Keys to exclude**. Leave that field populated to keep the rest of Vimium active. The `o` shortcut uses the visible document’s recorded web URL. It skips documents without one.

The reader advances while a Staging forward is still running. The progress strip in the reader header shows when Docsrc is preparing delivery. Setting an item aside or queuing a Library deletion also advances the reader. Press `u` repeatedly to undo recent actions, newest first. Each action has its own Undo window, which defaults to 30 seconds. Change the timeout for new actions in this browser under **Settings → General → Undo**. Select the number beside **Undo** to see the remaining time and choose an individual action. Undo returns you to a restored item when it matches the current view. In Library, the same Undo controls are available in the page header when the reader is closed. Library forwarding queues delivery for all matching feeds. If none match, the item appears under **Consumers → Waiting for consumer**.

Open **Activity** for background progress and the link to your most recent Staging save. Errors and warnings that need attention still appear as dismissible notifications.

Select a dashboard column heading to sort descending, select it again for ascending, and a third time to restore the default order. This sorts the current page in paginated tables. In **Sources**, select a category to open its grouped list in **Details**.

In **Connectors**, choose a provider and open **Telemetry** for the polling timeline, request charts and intake metrics. Select a source name to inspect it without leaving the table. Press Esc, click outside or use the close button to return. **Source details** still shows all matching cards. See [monitoring and poll history](docs/CONNECTORS.md#following-a-poll).

Overview shows the total number of bookmarked documents and the most recent bookmarks. **Library → Bookmarks** uses the same search and filters as Documents.

**Library → Notes** lists saved documents with User context. The document reader shows capture notes and context attached for forwarding above the source, marking notes from earlier versions. Use `in:notes` to switch views. Search filters the documents, not the note text. See the [knowledge roadmap](docs/KNOWLEDGE.md).

Docsrc manages general documents, not clinical records, domain datasets, scientific interpretation or financial analysis.

The experimental Reddit connector monitors account posts and comments through Arctic Shift. See the [setup and coverage limits](docs/CONNECTORS.md#reddit-account-monitoring).

### Trusted access and remote capture destinations (U5c)

- `doc serve` starts localhost without credentials. `doc serve --auth required` enables tokens even on localhost.
- `doc serve --lan 192.168.1.50` requires credentials by default; add `--auth trusted` to explicitly permit credential-free access on the trusted private LAN. Anyone able to reach that listener then has full owner access through its dashboard. HTTP is unencrypted; never expose the port publicly.
- In Firefox Settings add each named server and grant its host. Leave token blank for trusted access; otherwise enter each scoped capture token under the same server name to add authorized collections. Choose the server and its collection separately in the popup. The last choice for each server persists. A single available choice is automatic; a pending capture persists across restarts and must be resolved before switching.
- Remote CLI capture profiles live privately on the client; no local registry is required. Configure with `doc destinations connect local http://127.0.0.1:8765` (singleton auto-selected) or `doc --collection biology destinations connect biology http://192.168.1.50:8765 --allow-lan`. For token mode, supply `--token-env DOCSRC_BIOLOGY_TOKEN` and set that environment variable privately. The token itself is not saved. Use `doc --destination biology add --bookmark https://example.org/paper`, `stage URL`, or `add --profile image FILE.png` (one JPEG/PNG). Use `capture-status UUID`, `retry-remote`, or `discard-remote --confirm UUID` with the same `--destination`. `destinations list` shows pending request IDs, not payloads. To change the host after migration, reconcile pending work and explicitly use `destinations connect NAME ORIGIN --replace` with the required collection/auth options. No local fallback, arbitrary remote files or owner commands via capture profiles.

### Consumer subscriptions (U5d)

Create an independent consumer for the authorized collection: `doc --collection biology consumers create research --backfill current` (or `from_now`). It starts active. Use `consumers list` and the pause/resume controls, or the Consumers dashboard page. On required-auth listeners issue an independent token with `consumers token SUBSCRIPTION_ID`; trusted localhost/LAN needs none. Use the [delivery API contract](docs/DELIVERY.md) for consumer pulls, artifact verification, ACKs and withdrawal/delete notices. Each accepted version commits its delivery event with Save, and consumer availability never blocks saving. Pause subscriptions before collection transfer; event identities and ACKs travel, credentials do not. Consumer-owned copies are not remotely erased.

### Download articles linked from tweets

Use **Download article** on a Library or Staging post. Library saves the article directly. Staging submits the article to admission classification separately. The original tweet stays in place. Open a downloaded article from its link in the dashboard and return via **Referenced by**. The external URL remains available next to the action and in the original Markdown.

To automate this for an author, open **Connectors → X**, edit the author, enable **Automatically download linked articles**, and save. This is off by default. See [linked articles](docs/CONNECTORS.md#linked-articles-from-x-posts) for eligibility, privacy, and admission behavior.

### Save an author's tweets

    doc --collection biology add https://x.com/example_author --since 2026-01-01 --until 2026-02-01 --max-pages 5 --media images --image-max-mib 8

The normal add/stage command infers author timelines from profile URLs; status URLs retain single-tweet acquisition. Use --bookmark to save only a profile locator. Author batches take only author URLs; the timeline flags are rejected for other inputs. Available author threads are fetched by default; use `--focal-only` to avoid additional thread retrieval, `doc stage` for private review, `--reprocess` to refresh known threads, and `--include-replies` for posts the author wrote in reply. `--media none|images|videos|all` and `--image-max-mib`/`--video-max-mib` control local downloads (25 MiB hard per-file maximum). Reports return per-author cursor and truthful bounded coverage. The `twitter` recurring connector supports per-account settings under a collection. See [acquisition](docs/ACQUISITION.md#author-timeline-acquisition) and [connector contract](docs/CONNECTORS.md#twitter-author-connector). Other users' conversation replies are future work. Live FxTwitter timeline commissioning is outstanding.

### Local acquisition and diagnostics

```sh
doc add --from-file urls.txt
cat urls.txt | doc stage --from-file -
doc add screenshot.png --profile tweet-screenshot --vision-model primary/model,backup/model
doc add recording.wav --profile audio
doc model prepare --yes
doc add "$YOUTUBE_URL" --youtube-audio-fallback
doc doctor --deep
```

URL lists accept one URL per line, ignore comments and blank lines, and use the ordinary add/stage lifecycle. The interactive CLI prompts before downloading approximately 1.61 GB of model weights; use `--download-model` for explicit noninteractive authorization during local acquisition. The service automatically provisions the pinned Whisper model on first explicit audio acquisition if its executable is available; disable with `doc serve --no-auto-download-models`. CLI preparation remains optional and requires consent. Model downloads do not enter the library. The CLI defaults to captions only. With audio fallback enabled, a failed subtitle transfer (including HTTP 429) can trigger local transcription after a successful public video lookup. Metadata and authentication failures stop the capture. Set `DOCSRC_MAX_ARTIFACT_MIB` and `DOCSRC_MAX_PACKET_MIB` to positive MiB integers (defaults 25 and 100), or `0` to disable those admission limits. Configure the service process environment for backend acquisitions. Generated Markdown, network/HTTP, staging, provider-media and conversion limits remain independent. Artifacts are memory-backed; a disabled limit does not make arbitrarily large files practical. Previously accepted bytes are verified by manifest size even after lowering the policy.


### Restored local workflows

```sh
doc config root incoming /path/to/incoming
doc add --root incoming
doc config set vision-model codex,provider/model
doc config set author-model provider/model
doc config set youtube-audio-fallback on
doc config set keep-failed on
doc library views
doc library audit-screenshots --author @example
doc library resolve-author SOURCE_ID --version VERSION_ID
doc library reprocess-screenshot SOURCE_ID --version VERSION_ID --vision-model codex
doc get --raw --output /path/to/new-export.md
doc doctor --deep
```

Preferences are private, host-local and collection-scoped. Explicit input flags override configured defaults; set model preferences to `off` to clear them. Hosted author resolution is an explicit suggestion operation, not an automatic author assignment: inspect the evidence and apply via version-fenced `library metadata`. Exact handles are never fuzzy-matched. The Codex adapter requires a current authenticated CLI and uses ephemeral restricted execution; live compatibility still needs qualification. The screenshot audit reports candidates, not automatic merges. Reprocessing stages retained original evidence for review; definite failed, validated acquisitions may be retained with `--keep-failed` and retried through review. `library views` repairs visible tweet presentation from retained evidence independently of indexing and enables generated per-author, annual tweet and topic Markdown under each collection's `views/{authors,topics}/`, invalidated on source changes; `--disable` removes only verified generated pages. Do not hand-edit generated views. `doctor` reports unresolved/ambiguous local links against the selected collection inventory (best-effort Markdown parsing); `--deep` verifies retained hashes. `get --output` creates a new external file and rebases owned asset links; it is not a self-contained portable bundle. Stdout exports retain note-relative links. Unrelated user-authored links are not rewritten.

**Obsidian and legacy migration:** The renamed [Docsrc Twitter Embed plugin](clients/obsidian/docsrc-twitter-embed/README.md) and [offline legacy `.ingest` migration utility](docs/LEGACY-MIGRATION.md) are implemented in the stacked migration slice. The disabled ingest-source plugin is outside MVP scope. No production migration or actual plugin cutover has been performed.

### Share the Library over Git SSH

For Obsidian and wiki use, [choose one reading copy](docs/KNOWLEDGE.md#one-publishing-path-per-purpose). Git publishes current selected documents. A direct filesystem mirror also carries generated navigation pages.

In **Settings → Storage → Share Library with Git**, choose a collection, an exact author, a Library search, or all current and future collections. Give each selection its own empty repository. Start with private access and review the first commit before inviting readers. Anyone who can read the repository can also read its earlier commits.

Install Git and OpenSSH on the server. As the account running `doc serve`, verify the SSH host key and configure a noninteractive key with read and push access to that repository. Check access with `git ls-remote git@host:owner/repo.git`. Docsrc accepts that SSH form or `ssh://git@host:port/path.git`. Keep passwords, tokens and keys out of the URL. The service uses strict host key checking and never prompts.

The CLI uses the same settings. These examples are independent. Replace the example URLs, collection and author with your own.

```sh
doc --collection research library authors
doc --collection research backup git configure --author @alice --remote git@host:owner/alice.git
doc --collection research backup git configure --query 'tag:energy -type:book' --remote git@host:owner/energy.git
doc --collection research backup git configure --library --remote git@host:owner/research.git
doc backup git configure --vault --remote git@host:owner/library.git --interval-minutes 15
doc backup git status
doc --collection research backup git check --author @alice
doc --collection research backup git remove --author @alice
```

- **What gets shared.** Each current, active Library note keeps its visible Markdown, frontmatter and relative path. The job includes linked registered media, captions and sections. Author repositories also get a chronological `all.md` with the full bodies and rebased media links. Posts, articles, replies and threads follow the saved notes. A note may include other authors’ words, filenames, source URLs, tags and summaries. Check the content before sharing.
- **What stays local.** The job skips untracked files, past revisions, generated navigation pages, unlinked originals, acquisition evidence, temporary videos, staging, private annotations, credentials and registry checkpoints. Continue backing up the installation separately for recovery.
- **Selection.** Use the exact `author_key` for an individual author. Search destinations re-evaluate the Library query at every check, including relative dates and new matches. Search bylines can match display aliases. Try the query in Library first. Use a different repository for a new audience or narrower selection. Withdrawals, deletions and lost matches leave the next tree, but Git history and other people's copies remain.
- **Timing.** Sharing is off until configured. The service checks on startup, on configuration changes and every 5 minutes by default (1–1440 per destination). Checks use the catalog and skip Git when the selection is unchanged. The first nonempty selection starts `main`. **Check now** queues a service check. Use **Edit** or repeat `configure` with the same selection to change its URL or interval. Stopping sharing preserves local and remote history.
- **Recovery.** Settings and `doc backup git status` report push time, document count and errors. Failed checks retry automatically. Check SSH access, disk space, file size limits and remote branch history. Leave `main` under Docsrc's control. Divergent history requires a new empty destination. The service never force-pushes. Set `DOCSRC_GIT_TIMEOUT_SECONDS` on the host to change the timeout per Git command (120 seconds by default, 1–3600). Restart the service after changing the environment.

Docsrc keeps one bare repository, `git-library.git`, in private installation state. Overlapping selections reuse the same Git objects for identical notes and media. Allow space for unique content, historical versions, author timelines and temporary files during publication and Git maintenance. Any existing working tree and index in the vault stay untouched.

Each selection and SSH URL pair has its own local branch, push receipts and retry schedule. A new pair starts an independent history. Docsrc pushes only that history to the destination's `main`. Use trusted Git hosts for all destinations. Git's transfer protocol cannot guarantee isolation from a malicious server when objects share a local repository.

### Live retrieval diagnostics

If a provider fetch fails, the CLI reports the provider HTTP status, DNS/connection error, TLS verification failure or bounded response error where available. Python provider connections use the operating system's native trust store (macOS Keychain or Linux system CAs) via truststore, irrespective of the interpreter used by `doc`. Ordinary users do not need certifi or SSL_CERT_FILE. Explicit SSL_CERT_FILE/SSL_CERT_DIR locations can add operator-managed CA material. If verification fails, correct the host trust configuration; do not disable TLS or bypass certificate validation. Direct provider connections validate all public DNS addresses and do not use ambient HTTP proxy settings. Re-run the same `doc add URL` after correcting the issue; a pre-save retrieval failure does not create a library document.

### Extraction fidelity

See [the original-ingestor parity audit](docs/EXTRACTION-AUDIT.md). Generated local media and section wikilinks use paths relative to their containing Markdown file; supplied Markdown's own links are not automatically rewritten. The parity suite compares the pinned pre-extraction implementation, rather than the old CLI facade that now imports shared code. Live local qualification remains necessary.

### Shell completion

After installing `doc`, enable tab completion once in your shell configuration (after any existing completion initialization). For zsh, add to `~/.zshrc`:

```sh
autoload -Uz compinit
compinit
eval "$(doc completion zsh)"
```

If your zsh framework already calls `compinit`, only add the last line after it. For Bash, add `eval "$(doc completion bash)"` to `~/.bashrc` (or the startup file sourced by your interactive Bash). Start a new shell or source the configuration. Complete commands, nested subcommands, options, option values and input paths with Tab. Local completion also suggests saved author keys, tags, named destinations and collection IDs; it reads only the selected installation, never retrieves documents, starts the service, or contacts remote hosts. A missing, busy or ambiguous local registry does not block ordinary command completion. Shell registration is explicit; installation never edits shell files.


### Reference corpus integrity checkpoint

`doc corpus-audit snapshot --vault /path/to/existing-vault` inventories all paths under root-level `reference/`, including files Git ignores. Compare snapshots with `doc corpus-audit compare BEFORE AFTER` or take a new snapshot and compare with `doc corpus-audit verify BEFORE`. The standalone standard-library script is `src/docsrc/core/corpus_audit.py`. Every legacy CLI migration apply checks the complete original tree before and after, saves private external JSON reports, and refuses success on an incomplete or changed tree. Use `--baseline` and `--audit-dir` for an explicit earlier checkpoint and report location. See [migration guide](docs/LEGACY-MIGRATION.md#full-corpus-preservation-audit). The audit is not a backup. The migration utility supports explicit `--in-place` adoption of the existing vault with root-level `reference/`, preserving all original paths and bytes; see the migration guide. After adoption, `doc backup` writes a credential-stripped, WAL-inclusive SQLite checkpoint and exact corpus manifest at `.docsrc/checkpoints/`; `doc backup verify --vault PATH` checks the pair, and `backup restore` recovers into a new private state directory. See [Git checkpoint workflow](docs/LEGACY-MIGRATION.md#periodic-registry-checkpoints-git). Keep active SQLite outside synchronized vaults.

Local registry metadata commands (for example `doc collections list`, `doc status`, `doc library list`, and `doc search`) can read committed SQLite WAL snapshots during long writes. HTTP GETs and read-only POST queries also use independent snapshots. While the service is running, browser captures, large media captures, queued staging retrievals and connected CLI imports each have four concurrent worker slots by default. Set DOCSRC_CAPTURE_WORKERS to an integer from 1 to 8 before starting the service to adjust each group. Slow clients, downloads and transcription leave the writer available for other requests. Deep corpus audits and mutating operations still require exclusive writer authority. Generated author views retain unchanged files; use `doc library views --archive-conflicts /absolute/private/archive` to archive recognized sync-conflict copies.

Dashboard owner sessions renew automatically while a valid session is available (24-hour renewable window). Trusted listeners reconnect without a token after idle expiry or a service restart; required-auth sessions still require the owner token after actual expiry, credential revocation or restart. Temporary connection failures preserve the open workspace instead of displaying a sign-in form.

Author timeline page size is a provider request hint: FxTwitter may return more statuses than requested ([upstream issue #2011](https://github.com/FxEmbed/FxEmbed/issues/2011)). Docsrc processes the full page within the hard 100-result and byte budgets rather than discarding results and advancing the provider cursor. Connector-specific item budgets still apply. Manual reports include oversized-provider-page counts and a sanitized error detail for unsuccessful fetches.

### Working from a checkout

Initialize the dashboard pin with `git submodule update --init --recursive` before building, including Firefox builds. The gitlink under src/docsrc/server/static/vendor pins dardatech/ui. Only assets ship. To update, check out a reviewed SHA inside that submodule, stage the gitlink, then run `sh tests/verify-native.sh` from the root. Set CAPTURE_TEST_CHROMIUM to your Chromium binary for the browser regression. Existing installations keep the same state, command and service-manager settings. Stop the service and back up state and library together before replacing the isolated tool. Schema upgrades remain explicit.
