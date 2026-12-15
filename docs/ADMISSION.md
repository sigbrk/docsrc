# Admission, archival and delivery amendment (2026-12-15)

Supersedes conflicting earlier reserved-classifier and delivery requirements. Preserve acquisition, identity, source isolation, explicit manual retention, verified custody, and the single current delivery contract. One registry, mutation writer, connector scheduler and consumer queue; semantic indexing remains independent and archived-only.

## Classification and policy

- Policy resolution is per discovery: collection defaults, connector policy and exact evidenced source overrides. Twitter accounts and RSS author matches use independent inherited fields; PubMed uses query defaults. Newly unspecified admission is review. Legacy explicit auto_save maps to automatic/archive all; stage and classify map to review. A typed policy overrides the legacy field. Policies are prospective, with no cursor resets, historical promotion or hosted egress by default.
- Policy consists of admission (automatic/review), archive (all/all_relevant/relevant_and_durable/none) and delivery_enabled. The collection has a typed rubric with research interests, relevance boundaries, archival criteria, time-sensitivity criteria and separate positive/negative/borderline example lists. Processing, archival and delivery fields inherit independently and may reset to inherited. Rubric text and example lists are additive in collection → connector → author order; empty additions contribute nothing and never remove parent criteria. Each configuration scope retains its 4,096-character field and 12-example-per-group bounds; frozen effective rubrics allow the sum of all three scopes. Monitoring reason is separate context. Existing frozen batches retain their exact previously resolved rubric; new batches use additive resolution. Each collection chooses its supported provider/model, explicit hosted permission, input/output/batch limits, daily request/token/cost estimates and thresholds. The dashboard and CLI use the same validation and revision fences.
- One restricted text-only inference per bounded batch, with separate source evidence and operator rubrics, yields a slot-indexed relevance, archival value and time sensitivity label plus confidence, optional horizon and short rationale. No agent, tools, taxonomy, media upload, source-side instructions or model-controlled disposition. Effective labels become uncertain below the respective positive relevance (.80), negative relevance (.95), archival (.80) and time sensitivity (.80) thresholds. Horizons are advisory: hours/days/weeks/unknown, never deletion deadlines. Confidence is model-reported, not calibrated.
- Assess exact frozen records before costly acquisition where possible. For new X replies, retain the verified immediate parent as observation evidence before freezing the batch. If the timeline omits the parent ID, resolve it from the exact focal status or its thread; never guess based on ordering. Include the parent alongside the focal reply in the inference input. If the parent is unavailable or the discovery budget is exhausted, send the reply to review without inference. Optional context lookups do not create independent sources or alter canonical focal revisions. Existing staged replies may retrieve context for display, without retroactive classification. Bare URLs, missing text, oversize or unavailable context do not receive confident inferred labels from a locator. No unauthorized retrieval. Inference runs outside writer ownership; durable reservation and exact input/rubric/model binding prevent duplicate paid calls after interruption. Persist proposed/effective labels, safe failure codes, rationale and decisions; invalid/stale or interrupted results become recoverable review outcomes, not irreversible rejection. Daily cost limits are conservative estimates using operator-provided token price ceilings, not guaranteed provider invoice caps.
- Archive everything bypasses admission inference entirely, leaving all three labels uncertain. Automatic processing archives everything irrespective of relevance; manual approval still stages it. Such versions can be offered to all-forwarded or archived-only subscriptions, but cannot match label-dependent filters or receive a classified horizon. Semantic indexing is separate. Archive-all policy editors hide the unused criteria while retaining previously saved or inherited rubrics. Collection and connector defaults can explicitly edit shared criteria for selective child overrides; all-relevant requires confident relevance; relevant-and-durable additionally requires durable archival value; none never auto-archives. Review never auto-archives. Confident irrelevant discoveries not being archived go to reversible filtered staging. Uncertain or unavailable judgments requiring classification go to review. Relevant non-archival automatic discoveries with delivery enabled enter private transient custody. When archival value is uncertain, the exact candidate also remains in review. Manual Save bypasses classifier gating; owner promotion/restore/discard use existing fenced review. Independent owner delivery and archive-only approvals accept explicit label overrides with durable audit receipts.
- `delivery_enabled=false` prevents new offers from that source, including future archived backfill. Source forwarding is authorization, not per-consumer filtering. Each consumer can opt to receive a narrower stream without another classifier call. There is a single delivery contract.
- Registry v18 introduced collection-owned admission settings, inference reservations, decisions and delivery denials. No data is automatically migrated; use the single-command offline migration from v13/15/16/17/18/19/20 to v21 under the offline writer lock, with a verified backup before mutation. Existing subscription filters, events and ACKs are preserved. Transfer/checkpoint ownership includes the new registry tables and rejects running inference claims.

CLI: `doc --collection NAME connectors classifier` shows configuration, usage and outcomes. `doc --collection NAME connectors configure-classifier FILE --revision N` sets a typed JSON/TOML collection config. Use `connectors export` for portable definitions and collection defaults (no credentials or runtime checkpoint data). Existing connector configuration/import handles typed policy overrides. Example Twitter override:
```toml
[settings.accounts.policy]
admission = "automatic"
archive = "relevant_and_durable"
delivery_enabled = true
[settings.accounts.policy.classifier]
research_interests = "Credit cycles"
relevance_boundaries = "Exclude unrelated personal updates"
```
For a TOML array of accounts, first declare `[[settings.accounts]]` and its existing required identity/settings; the tables above extend the last account. Collection model configuration defaults to disabled.

### Examples from staging

In an X or RSS author's policy editor, **Classification examples** is always visible when classification criteria apply. Select **Choose from posts** in the desired example group. Local examples are editable independently; inherited examples always apply but are not copied into the editor. The dismissible picker offers Saved, Rejected, Set aside and Inbox, scoped to the exact author and collection. Pages contain at most 24 verified excerpts; saved posts can be searched. Set-aside excerpts are available until retention cleanup removes them (14 days by default for automatically filtered items; owner-reviewed items are protected). Rejected includes automatically filtered posts and manually discarded posts, and is selected by default for negative examples. Manual discard releases the original payload and retains only a verified text excerpt (at most 2,048 characters, up to 1,000 excerpts per collection) in private registry state until the configured recovery retention expires (14 days by default). No discarded media or vault document is retained; previously discarded posts cannot be recovered. Deleting a library source removes any matching rejection excerpt. Selecting a post copies its bounded excerpt and the group's expected relevance into the editable criteria; set other expected labels explicitly and save. Existing model judgments are not training labels. Selected examples persist in configuration after the underlying source expires; no extra archival or inference. The picker skips records without bounded eligible text or saved notes above 1 MiB. CLI: `doc review examples --kind twitter --author https://x.com/HANDLE --state saved --query WORD` (or `--kind rss --author "NAME"`; use `--state rejected`, `--state filtered` or `--state inbox`, and `--offset` for further pages). Independently open author editors save only their own author against the current connector revision. The collection classifier settings editor uses an independent draft and can remain open alongside author editors. Either can be saved or cancelled without losing the other draft.

## Transient custody and delivery

- The private installation owns immutable prepared packet blobs under `state/transient/<version_id>/<sha256>`. The registry holds the intent, verified manifest, association and replay receipt. No transient content enters the vault, library search, semantic indexing, navigation or archive export. Staging and transient custody share capacity and disk reserve. An explicit archival promotion uses normal Save, retains source/version/event identity and does not reoffer to a subscriber that already received the transient variant.
- The single pull queue defaults to `all_admitted` (all forwarded documents). Optional filters are `relevant`, `time_sensitive` (also relevant), and `archived`. No separate archived-only protocol exists. Delivery is independent of archival. Current backfill covers active archived versions only. Public effective labels, confidence, horizon and timestamps are frozen at admission; private rubrics, rationales and credentials are not exported.
- Each new offer can have an optional maximum queue age (from enqueue time) and an optional information-horizon cap (hours → 24h, days → 7d, weeks → 28d, overridable through the API). The latter applies only to confidently time-sensitive information with a timezone-qualified publication timestamp and a known effective horizon. Timeless, unclassified and unknown-horizon information never expires via that setting. New subscriptions are active immediately. The earlier deadline wins. These are hard cutoffs, not a continuous time-value decay score; a downstream consumer may derive its own decay function from the published timestamp and horizon. Expiry does not recall previously delivered content. Existing offers never change when settings change. Unacknowledged expiry fences leases and new ACKs; ACK replay and revocation notices remain valid. An expired offer is not a withdrawal.
- Transient blobs are removed after all acceptance offers settle and the collection's grace period elapses (default 24h), provided no associated unresolved review remains. Automatically filtered/uncertain candidates expire after 14 days by default (configurable or disabled in Consumers → Private operational retention). Manually submitted or owner-reviewed items are protected. Existing explicit retention settings are preserved. Expiry uses the private staging discard lifecycle, not archive deletion. Archival deletion remains an explicit owner operation. Recovery, transfer and checkpoint ownership include private transient files and scoped registry rows; no transient vault projection.

### Operator commands

```sh
doc --collection finance consumers create investment-feed --backfill from_now --filter time_sensitive --max-age-seconds 86400 --expire-on-horizon
doc --collection finance consumers configure SUBSCRIPTION_ID --revision 1 --filter relevant --max-age-seconds 172800
doc --collection finance consumers configure-retention --revision 0 --grace-seconds 86400 --recovery-seconds 1209600
doc --collection finance consumers transients
doc --collection finance consumers archive-transient VERSION_ID
```

Review outcomes are explicit: **Save** (archive only), **Save + media** (archive native tweet with attachments), **Forward** (delivery only), and **Save & forward** (archive and approve delivery with the configured acquisition settings). All complete the Inbox review. Forward releases staging only after private transient admission is durable; it does not create a rejected example or write to the vault. The history shows Forwarded using the completed approval receipt. Previously forwarded but unresolved reviews can be closed without sending again or saved independently. Save & forward authorizes archival-version offers in the publication transaction. Forwarding uses the frozen acquired Markdown and attachments, including available author-thread and embedded quote context according to the source acquisition settings; it does not guarantee full conversations. Classification overrides are optional and separate from disposition buttons. Downloadable Markdown and artifacts appear under Source details & evidence. Consumer filters and expiry still apply; approval means queued where applicable, not acknowledged. CLI equivalent: `doc review archive-only`, `doc review deliver`, `doc review save-and-forward`. A promoted candidate may also be approved for delivery later; prior offers cannot be reclassified. If review fails, inspect the latest state and Operations; recovery never automatically repeats interrupted acquisition.

### Private registry checkpoint

A registry checkpoint includes operational metadata, so when transient custody or rejected excerpts exist the vault checkpoint command refuses to publish it into the archive. Use a private directory outside the vault:

```sh
doc --installation STATE backup --checkpoint-dir PRIVATE_CHECKPOINT
doc backup verify --vault VAULT --checkpoint-dir PRIVATE_CHECKPOINT --private-state PRIVATE_PAYLOAD_BACKUP
doc --installation NEW_STATE backup restore --vault VAULT --checkpoint-dir PRIVATE_CHECKPOINT --private-state PRIVATE_PAYLOAD_BACKUP --confirm CHECKPOINT_DIGEST
```

Keep a matching verified private backup of the state payload directories (including `transient/` and `staging/`) separately from the vault. An archival-only installation retains the established vault checkpoint format.

### External Git consumer

The Consumers dashboard supports creation, immediate activation, pause,
editing, revocation, token issuance and a copyable Git adapter command.
The external process and its Git credentials remain outside Docsrc.

Use a separate private repository (not the archive), with an existing branch and a dedicated local clone. Use standard Git credentials and a service-issued consumer token where required:

```sh
python clients/git-delivery/consume.py \
  --docsrc http://127.0.0.1:8765 --installation INSTALLATION_ID \
  --collection finance --subscription SUBSCRIPTION_ID \
  --repo /path/to/private-feed-clone --remote PRIVATE_GIT_URL --branch main \
  --confirm-private-destination
```

The script stays running in the foreground by default, drains available events and polls every five seconds while idle. It reports queue status, retries temporary connection/transport failures with bounded backoff, and prints the verified commit and event ID after each ACK. Stop it with Ctrl-C; use optional `--poll-interval SECONDS` to change the idle interval or `--once` to process at most one event and exit for scheduled use. It uses the verified v2 API and never opens the archive or private registry. It writes `events/<event_id>/event.json`, `document.md`, `manifest.json` and content-addressed assets. It ACKs only after fetching the pinned remote branch and verifying the commit contents. Replay checks the existing event instead of making another commit. Revocations remove the event projection and commit a separate notice; old Git history is not erased. Use a private destination, trusted network and credentials managed outside the script. GPT or other downstream processors maintain their own cursor outside the adapter; Docsrc has no knowledge of these processes.

### Deployment and qualification

Schema v21 requires the explicit offline, backup-verified migration:
```sh
doc --installation STATE migrate --apply
doc --installation STATE doctor --deep
```
An optional `--plan` is available for inspection; it is not required. Pause any subscriptions holding live leases and stop the service first. Existing subscription IDs, filters, ACKs and tokens are retained; previously archive-only subscriptions use the archived filter on the unified contract. No production corpus, actual hosted classification, live remote Git credentials, or installation migration were used in synthetic tests. Evaluate real classification quality, latency, cost, queue/storage pressure and the actual target service before commissioning. No consumer-market analysis, author ranking, embeddings or taxonomy change is in scope.

Dashboard configuration retains the shared semantic model picker and reasoning-effort control, grouped inference limits/daily budgets and confidence sliders. Operational fields inherit separately; full-width rubric fields and examples contain only local additions, without inheritance toggles. Allow delivery means authorization for subscriptions, not archival.
