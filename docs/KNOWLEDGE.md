# Reading, research and the knowledge wiki

**Design and implementation roadmap.** The current baseline is described below. Numbered steps are proposals unless marked available. Each milestone delivers a usable workflow and can stop there. The next experiment is opening the existing Library in Obsidian. It requires no new Docsrc service.

## What belongs where

Capture once, preserve the source and the reason it mattered, then make the material useful in several places. Someone saving a tweet should be able to defer deciding whether it warrants an investigation, a personal essay or a wiki update.

| Material | Authoritative home | What readers see |
| --- | --- | --- |
| Documents, versions, assets, bookmarks and capture notes | Docsrc collection and registry | Dashboard, visible Markdown and links to original evidence |
| Taxonomy, summaries, author and topic views | Docsrc semantic index and managed views | Regenerable navigation and optional cached dossiers |
| Personal reflections and projects | Writable local Obsidian notes | Links to any of the above, preserved through refreshes |
| Durable comparisons, investigations and concept articles | Independently versioned Markdown workspace | Obsidian, an agent and optionally a static site |
| Financial and scientific judgments | Specialized downstream applications | Selected, dated findings with references back to the producer |

Keep the boundaries in [Design §§4–6](DESIGN.md), [semantic indexing](SEMANTIC-INDEXING.md) and [delivery](DELIVERY.md). Collections govern document identity, access and routing. A wiki can read several authorized collections and findings from several producers. No wiki owns the archive. No generated article becomes independent evidence for its own premises.

**Example.** HF's historical theory belongs in the finance Library even when a market analysis tool receives only actionable calls. The finance wiki reads HF directly from the Library. It can compare a dated statement with a later evaluation by that tool. Readers should be able to distinguish what HF said, what an analyst inferred and what subsequently happened.

## One publishing path per purpose

The scheduled Git job already solves most of the problem of distributing a selected reading copy. The following choices apply to a single destination. Never run two writers against the same checkout or vault folder.

| Need | Use | Boundary |
| --- | --- | --- |
| All files on a personal laptop, including generated views | One-way rsync of the server library, or one-way Syncthing instead | File copy, including files outside the active catalog. No live database or capture notes from registry state |
| Current Library snapshot with history, or a filtered corpus | [Share Library with Git](../README.md#share-the-library-over-git-ssh) and a fast-forward-only reader checkout | Active visible Markdown and linked registered assets. Excludes generated views, private notes and unlinked originals |
| Exact version delivery to an application | [Consumer subscription](DELIVERY.md), including its optional Git adapter | Per-event ownership, leases, ACKs, retries and revocations. A snapshot cannot establish receipt |
| Installation recovery | Coordinated Library backup and [registry checkpoint](IMPLEMENTATION.md#git-friendly-registry-checkpoints) | A Git reading copy cannot restore registry state |
| Public website | Build static HTML from an approved Markdown selection | Only the selected edition and its assets enter the public build |

### How the scheduled Git publisher fits

- **Available.** The `git-library` task in [runtime.py](../src/docsrc/server/runtime.py) calls [Backups.tick](../src/docsrc/core/git_backup.py) inside `doc serve`. It checks on startup, after configuration changes and at the destination interval (default five minutes). Use Settings → Storage → Share Library with Git or `doc backup git`. No extra server cron, Git consumer or vault-wide commit script is needed.
- **Selection.** Use one destination per scope. Choose `--vault` for all current and future collections, `--library` for one, `--author` for an exact author key, or `--query` for a live Library selection. Only the author scope adds a rebased chronological `all.md`. Exclude that aggregate from source counts and search indexing when the individual notes are present.
- **Ownership.** [Catalog.publication_manifest](../src/docsrc/core/catalog.py) resolves membership without dashboard pagination. [git_publish.py](../src/docsrc/core/git_publish.py) verifies visible files, preserves paths, resolves linked assets, rechecks the selection and pushes to its own remote main. Destinations share one bare object store and retain independent histories and receipts. Keep wiki edits, Quartz configuration and workflows outside publisher-managed main. Never push reader changes back.
- **Updates.** Unchanged selections skip publication. Lost matches, withdrawals and deletions disappear from the next tree. Prior commits remain readable. A laptop still needs to pull. Show the last successful revision when offline. On divergence stop and inspect the local edits or remote head. Preserve pending-push recovery and the existing refusal to force-push.
- **Decision.** Keep the current publisher contract. Its exclusions are intentional. If a suitable Git destination exists, use its checkout for the matching reading scope. For the complete personal tree including views, start with rsync. Do not copy that same tree twice. The existing external Git delivery adapter remains independent for consumers that need event history.

### If a Git reader needs generated views

First try the direct mirror. Only extend Git if a real reader needs server-generated navigation through that transport. A file glob over `views/` would copy references and summaries outside filtered selections.

1. Add an explicit navigation option on the existing target. Keep existing targets unchanged. Start with whole collections. For narrower scopes, generate only from selected membership or decline the option until that is supported.
2. Reuse the [view inventory](../src/docsrc/core/author_views.py) and [topic renderer](../src/docsrc/core/topic_views.py). Verify ownership, paths, links and referenced versions. Never include a dossier computed over a broader selection. Keep personal notes outside shared targets.
3. Extend the existing snapshot digest and pre-push recheck to cover the option and selected view paths and content hashes. A topic rename or refreshed dossier can change a page with no document change. Include view removals in the same tree update and receipt. Keep the document count independent of generated pages.
4. Extend [publisher tests](../tests/test_git_backup.py) with a views-only change, repeated no-op, rename, withdrawal during preparation, filtered exclusion, interrupted push and two overlapping targets. Verify an unchanged legacy destination produces no new commit. Reuse the worker, status display and remote recovery logic.

## M1. Capture and retrieve the reason for saving

**Available.** [Library → Notes](../README.md#working-in-the-dashboard) and `in:notes` list saved documents with capture notes or forwarding context. Notes render Markdown. Search currently matches documents. The bookmark flag and link-only capture are independent.

1. **Search notes.** Add a note-text search scoped to the owner and collection. Use the same saved-document associations as Notes, including promoted captures and earlier versions. Filter before counts and pagination. Start with the existing records. Measure latency before adding an index. Keep personal text out of document exports, shared queries and classifier inputs.
2. **Append and correct.** Offer Add note on a saved document and Edit on a personal note. Preserve the referenced version, attribution and timestamps. Reuse capture text and associations. Where receipt history must remain immutable, store the owner's revision separately and project it once. Fence stale edits. Never rewrite an already approved forwarding attachment. If persistent schema changes are necessary, cover explicit migration, transfer and deletion together.
3. **Save an explanation.** Capture the tweet once, paste Grok's Markdown as User context, and optionally identify its origin. Later support several explanations and a personal comment on the same document. Use an origin filter within Notes. Avoid inferring authorship from wording or setting the bookmark flag automatically.
4. **Keep shortcuts cheap.** Save a tool as a link-only bookmark. Archive an article immediately and optionally bookmark it. When acquiring more complete content later, preserve the bookmark and notes where source identity is verified. Keep ambiguous matches separate.

**Acceptance.** Find a document using words unique to a saved explanation. Show it once with the correct notes after repeat capture, staging approval and metadata correction. Verify formatting, earlier-version labels, withdrawal, deletion and unchanged delivery bytes. A personal note and an explicitly forwarded copy must remain distinguishable.

## M2. Read the server library in one Obsidian vault

1. **Try the existing files first.** Enable `doc library views` for the desired collections. Reserve a dedicated Library folder in the local vault. Keep Personal and Wiki as writable siblings outside the mirror. Copy the full server library with relative paths intact. For the Git alternative, use a dedicated clean checkout and pull only from Docsrc's branch.
2. **Check one manual refresh.** Open a tweet with media, a long article, an author index and a topic. Follow links in both directions from a personal note. Configure the dashboard's local vault ID and vault-relative Library folder. Test opening the same document from the dashboard.
3. **Automate one way.** After measuring the first copy, schedule the chosen pull on the laptop. Preview removals before enabling deletion within the mirror. Reject an absent or wrong source root. Keep the last usable copy on failure and retry when connected. Local edits belong in Personal. Avoid a second sync agent writing the Library folder.
4. **Measure the full HF corpus.** Record initial size, cold indexing time, incremental refresh time and noise in search and link suggestions. Only narrow the selection if it improves actual use. A file mirror can include historical or withdrawn files. Use current catalog membership for research and publication.
5. **Optional notes in Obsidian.** If dashboard access is insufficient, reuse the owner Notes query to render linked Markdown into a separate personal folder keyed by collection and document ID. Refresh changed notes and remove obsolete owned files. Keep the source body unchanged. A filesystem copy alone cannot recover registry-only notes.

**Acceptance.** Disconnect the laptop and browse the copied corpus. Reconnect, add and revise a source, refresh twice and check links, assets and personal notes. Confirm no write reaches the server and no second copy of the archive appears in the vault.

## M3. Browse topics and publish a static edition

1. **Start with existing views.** Use `views/topics/` and `views/authors/<author>/topics/`. They already list dated summaries, exact version IDs and source links. Preserve their managed filenames. Derive a nested directory tree from topic paths in the site build only. Track page identity by collection and topic ID. On rename or merge, update navigation and retain redirects where possible.
2. **Build a sourcebook.** Group entries by author and publication date, with undated entries clearly marked. Offer original passages or the complete local note behind each entry. Preserve quotations and speaker attribution. Keep source text, generated summaries, saved explanations and later interpretation visually distinct. Count a document once per parent even when it belongs to several descendants.
3. **Connect pages cheaply.** Generate parent, child, author and backlink navigation. Rank related topics by shared documents normalized for topic size. Add unambiguous alias links in rendered prose only. Skip quotations, code and existing links. Preserve original Markdown. Review ambiguous names before adding automatic links.
4. **Try Quartz locally.** Build from a clean Markdown directory with rebased links and required assets. Aim for a Wikipedia-like reading layout with a contents list, readable article column, search, related pages and references. Check Obsidian links, embedded media, tables, heading anchors and project-relative URLs. Keep the generator replaceable.
5. **Publish only when wanted.** Assemble an explicit selection in an empty build directory. Resolve excluded references to approved public citations or omit them. Generate search, backlinks, previews and assets from that directory alone. Review rights to verbatim material. Publish the static output via GitHub Pages from a separate site project. A private Library remote is never itself the public site.

**Acceptance.** Compare two authors and two dated positions from one author without AI calls. Rename a topic and remove a source. Rebuild and check links, deduplication and removal. A private test phrase must be absent from every public artifact, including search data. A failed build leaves the previous site intact.

## M4. Ask questions across the archive

1. **Establish a baseline.** Repeat familiar author-corpus questions using `doc search` and `doc get` with author, date, topic and token limits. Use [remote research](SEMANTIC-INDEXING.md#remote-research) when files are absent or currency matters. Record the corpus cutoff, missing sources and coverage. Keep the existing export workflow usable.
2. **Try local retrieval.** Compare Obsidian search and Docsrc retrieval with a small qmd trial over the same material. Index original documents, personal notes and wiki pages as distinct scopes. Exclude generated indexes, author aggregates, historical copies and duplicate mirrors. Refresh changed paths and drop removed paths after each successful sync. Treat the index as rebuildable.
3. **Give an agent read access.** Start with existing tools. Support questions against primary sources, wiki articles or both. In combined mode use articles to find vocabulary and candidate passages, then verify quotations against the referenced source. Preserve collection, document ID, version and a passage locator alongside readable links. A link to the latest file alone cannot substantiate an earlier claim.
4. **Keep valuable answers.** Let the owner save an explanation against one document, a personal reflection in Personal, or a cross-source investigation in Wiki. Record question, scope, date, result, citations and unresolved disagreements. Leave ordinary conversations ephemeral.

**Acceptance.** Ask what HF believed at two dates, locate a remembered phrase and compare two authors on one mechanism. Check retrieved passages, citation accuracy, time to answer and missed known examples against manual export. Keep qmd only if it improves the results enough to justify indexing cost. No separate chat UI is required.

## M5. Build persistent synthesis where useful

Follow the [LLM wiki pattern](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) for persistent articles and editorial guidance. Keep routine navigation deterministic. A generated topic index, a cached source dossier and a lasting investigation have different owners and lifetimes.

### First HF build

1. **Inventory before inference.** Select the exact author across the full finance archive, independent of the operational subscription. Freeze a manifest of selected IDs, versions, dates and coverage. Count indexed and unindexed documents, identify repeated material and preserve thread and quotation context. Estimate input volume and cost before authorizing any model calls.
2. **Pick a small set of questions.** Start with one mechanism whose history the owner knows. Use existing topic membership plus direct text search to catch missing classifications. Compare the earliest, latest and dissenting passages. Expand to additional topics only when the first article earns reuse.
3. **Use the existing dossier first.** [Thematic views](SEMANTIC-INDEXING.md#thematic-views) already cache cited synthesis for a topic or exact author within a topic. Respect the current 1,000-source and 100,000 estimated input-token bounds. A scope exceeding either limit must be narrowed explicitly. Never present a truncated sample as exhaustive.
4. **Handle large scopes deliberately.** Partition the frozen selection by subtopic or time period, keeping related posts together. Save a coverage list and cited working notes for each batch. Resume unchanged batches after interruption. Reconcile conflicts across periods by reopening the originals. Mark gaps and overlapping batches. Use the research workflow for this step without feeding generated material back through Docsrc as source text.
5. **Keep the article.** Write a durable Markdown page outside managed views. Include definition, mechanism, conditions, dated positions, competing explanations, evidence, open questions and references. Separate reconstruction of HF's position from the editor's assessment. Record input versions, scope, last review, prompt or instructions revision and model when used. Keep version history and back up editorial work independently of the archive.

### Update and recovery rules

Start with page metadata and an on-demand comparison of manifests. Add a reverse index only if measured update time warrants one. Track the selection rule as well as citations so an uncited new source can trigger review.

| Change | Action |
| --- | --- |
| No change to scope or inputs | Reuse the article without inference |
| New matching material | Mark pending review. Batch additions and check whether they change the explanation |
| Repetition | Link an additional example if useful. Avoid counting repeated reports as independent evidence |
| New qualification or conflicting position | Update affected sections and preserve dates, attribution and earlier positions |
| Cited version corrected, withdrawn or deleted | Flag dependent passages, exclude unsupported material from current answers and the next publication, then recheck against available originals |
| Taxonomy rename, merge or scope change | Resolve IDs, recompute membership and repair links. Reassess meaning only where the scope changed |
| Failed or over-budget generation | Keep the last reviewed revision with its status, record unfinished work and resume from verified inputs |

On review, check for missing citations, stale conclusions, contradictions, broken links and articles citing only other articles. Propagate changes to other pages when a conclusion they rely on changes. Keep original research outcomes dated. A later correction must not imply the earlier evidence was available sooner.

**Acceptance.** Replay an unchanged build with zero inference. Add a repeated post, a changed opinion and a withdrawn source. Verify affected pages, temporal attribution, coverage and removal from the next public build. Interrupt one batch and resume without recomputing completed work. Compare the article against direct retrieval before expanding.

## M6. Incorporate findings and close the action loop

1. **Keep operational intake separate.** A market analysis tool classifies its finance stream. A scientific research tool evaluates studies and keeps clinical records separate. Each may independently research a broader authorized archive. Verify producer and receiver protocol compatibility before enabling a new subscription.
2. **Start with one exported finding.** Have the producer emit a dated Markdown report containing a stable finding ID and revision, status, question, method, conclusion, limitations, supporting source versions and any dataset references. Preserve knowledge time and later corrections. Consume this as an input alongside Docsrc. Never recapture it as independent corroboration. Retire superseded findings from current answers while preserving dated reasoning.
3. **Try a contact's call.** Save the original message or label a recollection as such. Attribute it to the contact with the call date, conditions and horizon where stated. Use the author view for a per-contact history. Keep personal interpretation in User context. Confirm whether existing capture metadata can represent the byline and date before adding a new form.
4. **Distinguish forwarding from investigation.** A delivery ACK establishes receipt. An explicit investigation belongs in the domain application. First try linking a saved source to an existing research item. If needed, add a request with an idempotent ID, source version, question and link to the producer's status and outcome. Exercise pending, declined, already covered and completed cases. Avoid a second task queue in Docsrc.
5. **Separate practitioner publication.** Build an external edition only from approved literature and findings. Keep clinical records and patient-specific reasoning in the originating system. Provide the external assistant the approved search index, public citations and permitted evidence. Rebuild after withdrawal and test that private material cannot be retrieved.

**Acceptance.** Answer a question combining HF theory absent from the operational feed with a dated outcome from a market analysis tool. Trace each statement to the correct producer. Revise the outcome without rewriting HF's position. Follow a contact's call through to an investigation result. Test a synthetic practitioner edition with an excluded finding.

## Decisions to revisit after use

- **Notes.** Do saved explanations require separate authors and revisions, or does one editable personal note cover most cases? Measure before introducing storage.
- **Navigation.** Does the complete local mirror perform well? Does any Git-only reader need generated pages? If no, leave publication unchanged.
- **Tooling.** Try Quartz and qmd independently. Neither becomes a runtime dependency of Docsrc. Keep wiki building in a Markdown workspace until repeated operational needs justify a separate project.
- **Extraction.** Defer a generic evidence registry, corpus-wide claim extraction and a mandatory vector service. Revisit only after measuring failures in attribution, coverage or repeated research cost that the existing taxonomy, dossiers and specialized consumers cannot address.
