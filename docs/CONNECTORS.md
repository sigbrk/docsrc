# Docsrc source connector and document producer contract
Normative adapter contract. See [design](DESIGN.md).

## 1. Connector scheduling and optional adapters

Each backend gets its own pool of up to four recurring poll workers, or up to 64 for FxTwitter and TwexAPI. The service starts threads on demand. A backend supporting archive lookahead also has one worker for listings and independent work on queued archive items. During live intake on that source, it can only fetch listing evidence. All workers share the backend’s request slots. A watch-list adapter with several services declares `backends` (stable service IDs and display names), `backend_hosts` (request hosts mapped to service IDs), and `backend_selector(config, installation)` (returns a function of account and schedule state). Use `backend_aliases` for settings whose public values differ from service IDs. Archive steps specify their actual service in `quota_provider`. A dynamic backend registers a `Policy.detect` callback returning hourly capacity, concurrency and optional endpoint ceilings. Map live request URLs with `Policy.endpoint_group` and use the same group in `HistoricalStep.endpoint`. Each backend schedules live and historical work independently. Live polling gets the first turn and history gets regular turns during sustained catch-up. Requests can overlap across backends, including within a single watch list. One SQLite writer serializes reservations, receipts and checkpoints.

Background workers commit each live poll and archive step and report whether work ran. Dashboard refreshes read the latest committed state and calculate connector and author statistics on demand. Manual polls and CLI commands still return detailed results. The same scheduling path handles resumed archives and new jobs.

History adapters can opt into same-source concurrency with `prepare_lookup(state, entry, backend)` and `accept_lookup(state, entry, result, failure)`. Prepare an independent read using a private copy of the entry. The writer matches the result to the original listing occurrence by request ID. Independent items may settle out of order. Only the writer advances the active page, after its pending items have settled. Lookups already in progress for the next buffered page keep their claims when it becomes active. An adapter with page lookahead also declares `prefetch_backend` and supplies `prefetch(state)`. Only one continuation request can own the page cursor at a time.

### Shared request scheduling

All scheduled provider requests use the same backend policy for live discovery and supported history jobs. Each backend has its own concurrency limit, UTC hourly counter, minimum spacing and cooldown across collections. Manual polls also respect these limits. The default limit for RSS, YouTube, Reddit and PubMed is 3,600 requests/hour. PubMed waits at least 350 ms between requests. Substack defaults to 120 requests/hour. FxTwitter defaults to 7,200 requests/hour with at least half a second between starts, automatic concurrency and a separate profile page gap. The former automatic 120/hour quota upgrades on use. Explicit overrides saved in the rate editor remain in effect. TwexAPI starts at 720 requests/hour. Automatic limits follow a recognized plan when the balance response includes one. These are local safety settings. Source polling intervals and the FxTwitter timeline gap can further reduce traffic.

**Telemetry** shows the configured hourly ceiling and the effective rate after pacing and backoff. The effective rate is a ceiling, with zero indicating a cooldown or exhausted budget. Actual traffic depends on demand and response time. Choose **Edit request limit** on the backend’s Telemetry tab to set the hourly ceiling, concurrent requests and any additional endpoint limits. **Scheduler → Edit archive quota** opens the same controls for historical backends. Each slider starts at Auto. **Use automatic limits** clears rate and concurrency overrides when saved and leaves the archive allocation unchanged. Overrides apply installation-wide and persist in `backend-rates.json` in the state directory. Existing custom hourly caps are retained. Changing a limit preserves charged attempts and outstanding cooldowns. The archive share restricts historical traffic within the combined hourly limit. A zero share leaves polling enabled.

A 429 pauses only the affected backend. FxTwitter, TwexAPI, PubMed, Arctic Shift (Reddit) and YouTube feeds share the same spacing and retry algorithm. Each learns independently from queued requests and remembers rejected speeds. The default cooldown is one second for a single 429, then 10, 20, 40, 80, 160 and 300 seconds for consecutive throttles. Longer Retry-After values, provider reset headers and explicit retry delays in error responses take priority up to seven days. The provider's minimum interval, hourly cutoff and endpoint limits still apply. RSS and Substack span multiple publishers and keep their existing backoff without learning a shared speed. Provider errors, cooldowns and rate adjustments survive restarts. Local processing of already acquired data spends no request budget.

**Telemetry → Overview** keeps the combined progress ladder, source coverage and intake totals. The comparison shows request outcomes for the current UTC hour and the preceding 23 hourly buckets. Quota counters cover the installation for the current hour. A backend view shows its own chart, preceding seven-day baseline, latency, errors and up to 20 recent requests. The counters start when this instrumentation is installed. A fallback request is charged to its actual service. The first failure remains in the ladder and error history even when the fallback succeeds.

A source connector discovers new or changed documents from a configured source. It is an optional adapter inside Docsrc, not a separately installed service with its own scheduler or database. The same application can be used without any connectors. In service mode the scheduler invokes due instances; the CLI can invoke that same poll path once. External producers can submit a document packet or a retrieval request through the authenticated API or local CLI without implementing a polling adapter.

Start with a static registry of trusted, reviewed Python adapters. Do not add runtime code upload, a plugin execution platform, arbitrary scripts or a generic rule engine. Each kind exposes a typed configuration model and derived JSON schema, label/description, contract version, supported initial collection/acquisition modes, capability/availability, named secret references and optional bounded connectivity probe. The dashboard renders that schema and validates with the core; no separately maintained validation DSL. The Connectors Overview reuses the dashboard's 24-hour, 7-day and 30-day collection-wide intake activity and connector health table. Lifetime preserves the full retained intake ledger and includes outstanding discoveries; bounded charts contain settled revisions only. Provider rows navigate directly to their own tabs. Detailed scheduler and classifier cards remain on Overview, with individual connector cards isolated in sticky provider tabs and a cross-provider source finder. Find an endpoint by canonical name, alias, handle or URL (including paused memberships); selecting a result switches to its provider and jumps to the exact card. Source settings links use the same navigation. The selected tab is remembered locally per installation and collection; no scheduler or registry state changes.

~~~python
class AdmissionPolicy(StrEnum):
    STAGE = "stage"
    AUTO_SAVE = "auto_save"
    CLASSIFY = "classify"  # reserved; stages until supported

class SourceConnector(Protocol):
    kind: ClassVar[str]
    config_model: ClassVar[type[BaseModel]]
    contract_version: ClassVar[int]

    def poll(self, config: BaseModel, context: PollContext) -> PollResult: ...

@dataclass(frozen=True)
class PollContext:
    instance_id: str
    cursor: JsonValue | None
    started_at: datetime
    deadline: datetime
    limits: PollLimits
    fetch: ScopedFetcher
    secrets: ScopedSecrets

@dataclass(frozen=True)
class Discovery:
    provider_item_id: str
    revision_key: str
    observed_at: datetime
    identity: DocumentIdentity
    metadata: DocumentMetadata
    admission: AdmissionPolicy
    input: AcquisitionRequest | DocumentPacket
    change: Literal["upsert", "unavailable", "retracted"] = "upsert"

@dataclass(frozen=True)
class PollResult:
    items: tuple[Discovery, ...]
    next_cursor: JsonValue | None
    coverage: Literal["complete_window", "provider_window", "continuation"]
~~~

These are illustrative Python interfaces; concrete validated models must satisfy the contract. Use Python typing pragmatically, with runtime validation at boundaries. Core document and acquisition types are shared with manual capture, not connector-specific wire subclasses. AcquisitionRequest describes a validated source locator or explicitly supplied input and allowed acquisition profile; DocumentPacket contains finalized UTF-8 Markdown, typed originals/attachments, source identity, metadata, coverage and provenance. An adapter can return a complete packet directly or a cheap discovery/locator for later acquisition. A metadata-only feed item or PMID is a complete *representation of that metadata record*, not a full-text article. Its producer renders its Markdown; the core saves the same generic packet used for any other source. Never implement per-source persistence or deletion inside the core scheduler.

Do not fetch/transcribe expensive content before approval unless explicitly configured and authorized. Shared acquisition functions can normalize authorized input directly without a database, permanent write, independent ledger or CLI subprocess. Connector methods return bounded values; they never save files into the permanent library, invoke consumers, commit the registry or decide domain analysis. Provider retractions are observations for review or a declared policy, not automatic permission to destroy a saved document. Disappearance from a feed is not deletion evidence.

## 2. Per-item policy and configuration

Each collection has at most one connector per registered provider kind. Its internal stable ID is derived from the collection and kind (e.g. `biology-twitter`, `biology-rss`, `biology-pubmed`); configuration has no ID or label fields. The dashboard displays only the provider type and never the derived identifier. Each persisted instance has enabled/paused state, interval, validated per-kind settings, default admission policy, acquisition preferences/budget, initial collection choice, named secret references and config revision. Runtime state (cursor, due time, lease epoch, last attempt/success, failure count, coverage, counts and safe error code) is separately managed by the scheduler.

Connector-owned rules resolve policy per discovery: collection defaults, connector overrides, and evidenced source overrides. See [Admission](ADMISSION.md) for typed fields, inheritance, legacy mapping, frozen decisions and the current disposition contract. The generic scheduler does not invent author identities or apply hardcoded author rules.

**Admission classifier:** The collection's optional classifier uses the shared restricted provider adapters once per bounded batch of frozen text records. Persist proposals and thresholded labels before intake. No automatic historical reclassification or routing between collections. See [Admission](ADMISSION.md).


Example portable connector configuration:

~~~toml
[[instance]]
kind = "rss"
collection = "reference"
interval_seconds = 3600
initial_mode = "from_now"
admission_default = "stage"
[[instance.settings.feeds]]
endpoint = "https://newsletter.example.org/feed"
acquisition = "provider_record"
[[instance.settings.feeds]]
endpoint = "https://another.example.org/feed"
poll_interval_seconds = 1800
[instance.settings.feeds.author_policies]
"Trusted Author" = "auto_save"
"Other Author" = "stage"

[[instance]]
kind = "pubmed"
collection = "reference"
interval_seconds = 86400
initial_mode = "backfill"
backfill_days = 7
admission_default = "stage"
[instance.settings]
query = "mitochondrial dysfunction[Title/Abstract]"
~~~

Initial collection is from now (provider-aware baseline), currently available window, or explicit bounded backfill if supported. Make limitations visible. RSS often only exposes a moving window; PubMed date granularity and provider limits are not exact timestamps. Acquisition settings (metadata, bookmark, link retrieval, available full content/captions, later paid transcription) are independent from admission. Never silently escalate. Use explicit budgets.

SQLite is the sole runtime configuration authority; the CLI and dashboard invoke the same create/edit/control commands. A TOML export/import is portable, explicit and idempotent; importing a duplicate instance must not overwrite live edits without confirmation. Change interval/admission/acquisition rules with a config revision fence, without resetting cursor or promoting history. An identity-changing PubMed query change requires explicitly deleting its connector and recreating it under its canonical ID with a new generation and initial cutoff. RSS feeds, Twitter authors and YouTube channels have independent mutable watch-list membership and initial cutoffs. Pause/resume, run now/once, disable and bounded catch-up do not delete saved items. Use **Delete connector** or remove the last monitored source in the dashboard. This immediately hides the connector and offers Undo before sending the revision- and generation-fenced request. The CLI equivalent is `doc connectors delete ID --revision N --confirm GENERATION`. Once deletion takes effect, it fences active polls, archive jobs and classifier results, discards unsettled poll inputs, and removes the schedule, checkpoints and connector replay history. Saved documents, staged items, source directory records and observation evidence are retained. Recurring polling and automatic admission stop in collections with no connectors. Classifier settings are available for future connectors. Recreating the same connector starts a new generation. Optional connectivity test is a bounded read-only probe without checkpoint or admission side effects.

Collection ownership is immutable for an existing connector instance/generation. The scheduler serves all explicitly enabled collections through the same runner, enforcing collection fences and authorization. A portable collection transfer preserves connector IDs/generations, exact pending batch inputs, item dispositions, cutoff/windows and cursors (or refuses unresolved work); never reset them silently. The initial offline transfer implementation refuses any pending batch or live lease: explicitly pause and settle or discard the batch before planning a transfer. It retains the settled item/cursor/window/generation state; the imported collection remains fenced and connectors paused until source retirement and target activation. Reprovision referenced secrets at the destination; no automatic polling until the source authority is fenced and the destination is explicitly resumed. No duplicate active connector generations on both hosts.

### Archive by research priority

In **Connector settings → Archive by research priority**, choose an archive
policy for High, Standard and Experimental sources. Each starts on **Inherit**.
Research priority is shared by linked source profiles. Each connector defines
its own archive rules, independently of the polling tier.

For example, keep **Never archive automatically** as the connector default,
set High to **Archive all relevant documents**, set Standard to **Archive
relevant material worth keeping long-term**, and leave Experimental on
**Inherit**. An explicit source or feed-author archive setting takes precedence.
The equivalent top-level setting in a watch-list connector definition is
`archive_by_priority = { high = "all_relevant", standard = "relevant_and_durable" }`.
Omit a priority to inherit, or use `"none"` to explicitly disable automatic
archival for it.

These rules apply to new decisions during live intake and historical runs
using normal processing. Manual approval, delivery permissions, archive-only
jobs and decisions already frozen for pending items keep their existing behavior.
With automatic processing, uncertain relevance goes to review.

## 3. Polling, identity and retry

- The one scheduler leases due work atomically in the shared SQLite registry, with epoch and config revision, bounded deadlines and retry. Perform network reads outside write transactions. Revalidate lease/revision before persisting anything. On a laptop without the server, no recurring poll occurs; run-once uses the same lease and result handling.
- Cursor is provider-owned, validated bounded JSON opaque to the scheduler. The adapter interprets paging, overlap, watermark and coverage. Persist a cursor only after every item has a durable recoverable intake disposition (staged, accepted, queued, duplicate, suppressed, etc.). Use one transaction for durable intake bookkeeping and cursor; filesystem preparations have recoverable intents. Failure/capacity pressure leaves previous checkpoint and visible incomplete coverage, not lost content.
- Replay key uses stable collection, instance/generation, provider item ID and revision key; observation time and changing admission policy are not content identity. Same key with changed immutable content conflicts. Core verifies canonical source identity and content hash, deduplicates across watchers and preserves all observation provenance. Use provider-native identities and verified aliases; no guessed cross-provider identity merges.
- Complete_window is complete only for the declared window. Provider_window is limited to the provider's exposed results. Continuation is a safe persisted page and does not mark a full search complete; schedule another bounded page. Empty successful results are distinct from failed or incomplete polling.
- Typed safe errors: temporary/unavailable, rate-limited with bounded retry-after, credential required, invalid configuration, unsupported, budget exceeded and incomplete. Retry/backoff and visible operator-action status; persistent auth/config failures pause/throttle as appropriate. Coalesce notifications. No secret-bearing errors or fabricated successful coverage.
- Use scoped fetchers and explicit approved hosts/schemes with DNS/public-address checks at connection time, bounded redirect and byte/request/time policies, TLS and credential isolation. No private-address SSRF, arbitrary shell commands, unrestricted host paths or source text execution. Authenticated adapters use authorized APIs/feeds with scoped secret references. Native extraction tools have their own limits and egress restrictions.

### Following a poll

Open **Connectors**, choose a provider, then select **Telemetry**. Look for **Live polling** just below the 24-hour activity chart. The card follows scheduled polls, manual polls and historical archive work. It shows the source, page, request host, elapsed time and transport deadline when available. A successful HTTP response can still lead to an intake failure. Check the subsequent rows for new and previously seen items, classification, confirmed outcomes and any retained work. **Retry eligible** gives the earliest retry time. Provider pacing, cooldowns and other due sources can delay the next attempt.

The dashboard refreshes about every 1.5 seconds while visible. Short steps appear together in order. Repeated requests of the same type share a row with the attempt count and latest result. The latest poll stays visible between runs. Scroll through **Recent polls** to inspect earlier outcomes. A stale connection leaves the last confirmed timeline visible with a warning.

On connectors other than X, the first two consecutive temporary discovery failures for a source, such as HTTP 500 or a timeout, appear in amber. The latest poll shows when a retry becomes eligible, including any shared provider cooldown. A third consecutive failure on an enabled source turns the warning red. Credential errors, rejected requests, rate limits and blocked intake remain prominent immediately. Select the failed request to inspect the response. All failures still count in the 24-hour chart.

The service saves the latest ten finished runs per connector in the existing connector runtime record. Source cards also keep ten runs per source in memory for up to 1,000 recently active sources. After a restart, source histories start with the runs still present in connector history. Expand a summary for its ladder. When you scroll down, new arrivals wait until you return to the top or select the new runs button. Set `DOCSRC_LIVE_POLL_HISTORY` to an integer from 1 to 100 and restart the service to change that limit. Entries expire after 24 hours, even on a paused connector. The service removes expired records at startup and during maintenance. Active runs keep their own space.

If the service stops mid-poll, **Interrupted** shows the last recorded step and time. A request with no recorded response has an unknown outcome. The time shown is the last checkpoint, so it may precede the actual outage. After polling resumes, **Recent polls** flags the interruption and reserves one slot within the limit for the latest such run until it expires (when the limit is at least two). These diagnostics never advance the source cursor or trigger a retry.

On startup the service acquires the exclusive installation lock and releases poll reservations left by the previous process. Due work on enabled connectors resumes automatically from the saved window, cursor or retained batch. You do not need to pause and resume a connector. Paused connectors stay paused. Scheduled intervals, retry deadlines and provider limits still apply. The **Scheduler** line in **Live polling** shows the next wait. An offline `doc poll --once` also releases abandoned reservations before polling.

Resuming an already polled healthy source makes it due immediately. Failure backoff and provider cooldowns still apply. During X intake, if a thread lookup fails and a readable, matching timeline post is available, Docsrc keeps that post as a partial capture. **Thread unavailable** identifies this fallback. A provider error for a related post does not establish the privacy of the monitored account.

### Recovering a stalled poll

- **Intake blocked** means the connector has a page in storage and could not finish processing an item. Open the error for the item number, operation, retry time and available cause. **Failure location** identifies the code path for troubleshooting. No HTTP error is expected for a local storage failure. Previously completed items keep their receipts across retries and restarts.
- Staging and temporary forwards share the limits in **Settings → Private staging limits**. A forward-only post prepared by the connector uses one item slot as it moves from the Inbox to temporary storage. If the post also needs archival review, both copies must stay available and each uses a slot. The disk needs enough free space to write the new copy safely before releasing the old one.
- **Network timeout** during discovery means the service could not finish reading the provider in time. It stops the request, keeps the last committed cursor and schedules a retry. Repeated stalls during DNS lookup or response headers release the worker each time. Check **Network / polling status** for the affected source, recent errors and retry time.
- **Pending batch** means discovery succeeded and intake still has work. Each watched source keeps its own page, scratch files, fixed window and retry deadline. Other due sources can run between retries. The scheduler retries after 30 seconds, then doubles the delay up to one hour. A shared provider cooldown or full installation storage can still affect multiple sources.
- Check the source card and **Network / polling status** for the failure and next retry. If staging is full, review pending candidates or adjust staging capacity. **Poll now** on the affected source retries the retained page. The page can still require thread or media retrieval. The dashboard's **Run once** visits pending sources first and continues past individual failures.
- To abandon unadmitted items intentionally, pause the connector and use **Discard pending batch** for that source. Previously settled items and other sources' pages remain intact. The action does not advance the source cursor. Settle retained inputs before a collection transfer or a checkpoint because those operations exclude connector scratch files.
- **Scheduler error** means a connector could not apply an edit, select a source or prepare a poll. The retry applies to that connector. The error category and retry deadline survive a restart, and the activity chart retains recent failures. A successful claim clears the active scheduler error. The service heartbeat is separate and starts fresh on restart.

Integration acceptance: add a fake adapter with its own model and opaque cursor without changing scheduler dispatch. Exercise mixed admission flags in one batch, replay with changed policy, partial pages, failure before checkpoint, expired lease/config change and restart, capacity backpressure, exact metadata/bytes and cross-connector deduplication. Verify that CLI run-once and persistent service invoke the same implementation. Test representative RSS/PubMed fixtures, source identity, exact provider records and truthful coverage.

## 4. Connector catalogue

These are possible adapters, not promises of unrestricted provider access. Start with RSS/Atom and PubMed plus generic manual/supplied capture; prioritize actual use rather than implementing every provider.

| Kind | Configuration / discovery | Acquisition after admission | Priority |
|---|---|---|---|
| RSS / Atom | Watch list of authorized HTTPS feeds, per-feed and optional author policies | Render item Markdown and retain exact feed bytes; link acquisition or explicit bookmark | MVP |
| PubMed | Saved query, bounded date overlap/backfill | Bibliographic record Markdown, exact XML, permitted abstract/full-text link | MVP |
| Substack | Public publication watch list; authorized subscriber capture planned | Feed preview, explicit link retrieval or bookmark | Public RSS adapter |
| YouTube channel/playlist | Channel, feed, video ID | Caption retrieval, language/coverage/provenance; no empty transcript claims | First feed extension |
| Podcast | RSS/video feed, episode/enclosure ID | Published transcript or captions; optional bounded audio/transcription under explicit policy | Feed first; audio later |
| X/Twitter | Public author profile URLs, per-account policies, paginated FxTwitter or TwexAPI timeline | Available author thread or focal-only, permitted media and native identity | Implemented author connector; live commissioning pending |
| Reddit | Account watch list, posts and/or comments | Text from the Arctic Shift archive, scoped to the configured account | Experimental |
| Paper/preprint | arXiv, journal feeds, Crossref/OpenAlex | Metadata/abstract, verified DOI/PMID, permitted PDF | Use-driven |
| Official releases/filings | Agency/issuer/release feed | Published report, filing, transcript | Use-driven; not financial price data |
| Other document producers | Authorized newsletter email, read-later export, watched folder, repository release feed, webhook | Supplied document/locator, bounded acquisition | Later; passive intake can use API/CLI |

A new provider may share extraction utilities with other adapters. It must not add a second scheduler, database or lifecycle. Expensive transcription, paid/private scraping, a general-purpose rule engine and LLM assessment are not dependencies of this contract or MVP.



## RSS / Atom watch list

One connector per collection monitors up to 100 distinct fixed public HTTPS feed URLs, including public Substack publication feeds (typically `https://PUBLICATION.substack.com/feed`). Do not use private token-bearing feeds, cookies or subscriber credentials. Use the dedicated Substack connector below for publications you intend to monitor through Substack-specific settings. Generic RSS still supports public Substack feeds.

- Configure the list in Connectors → RSS. Add, edit, pause, resume, poll or remove individual feeds using the shared watch-list controls. Connector settings hold the default interval (one hour) and admission policy; a feed can override its interval, policy, acquisition mode and initial collection. Author/byline policies resolve against the feed policy. Monitoring reasons are owned by the source directory. Removing a feed retains its historical content and receipt attribution while the connector exists.
- From now (default) baselines the **first successful feed response** by stable GUID/Atom ID (link fallback). Existing items, including later edits to those baseline identities, do not enter the inbox. Available imports only the items currently exposed. New feed memberships get their own baseline without resetting other feeds.
- Each bounded poll selects one due feed. A failed request or invalid XML backs off that feed independently, while other feeds remain eligible. A frozen page blocks only its own feed until admission settles. Run once in the dashboard visits all enabled feeds; CLI `doc poll --once reference-rss` performs one bounded step as with the other watch connectors. No server running means no recurring polls.
- Admission uses the existing review inbox, Save and delivery policies. No new external push-notification channel. Configure **Max feed size** (default 8 MiB) and **Max feed item size** (default 2 MiB) per watched feed, and **Max poll size** (default 16 MiB across all requests) in Connector settings. The effective feed response limit is the smaller of its response and total poll budgets. Typed settings preserve bytes exactly as `max_feed_bytes`, `max_item_bytes`, and connector-level `budget.bytes`. The separate managed artifact, packet and frozen-batch storage limits still apply. Feed records prefer RSS `content:encoded` or Atom content over a summary but remain `feed_item_only`; link retrieval and bookmark acquisition are explicit choices. A moving feed cannot guarantee history or delivery if posts disappear between polls.
- Replay keys are feed-scoped: identical GUIDs and item bytes in two different feeds are distinct feed records. Existing document identities and exact provider evidence are unchanged. Verified source receipt bindings include the feed URL for source filters, preference actions and per-feed statistics.
- JSON/TOML single-feed input (`settings.endpoint` with existing author policies and acquisition) remains accepted shorthand, normalized to `settings.feeds`. Exported definitions use the watch-list shape. The explicit offline v27 registry upgrade preserves the existing singleton's schedule, generation, cursor, source metadata, request IDs, and receipt bindings, scopes its replay keys to its URL and initializes per-feed accounting. Previous baseline cursors retained revision hashes only; exact matching old revisions can establish baseline IDs, but revisions edited before the first upgraded observation cannot be recognized as old by GUID. They may be treated as new once. No automatic history retrieval or implicit migration.


Installation owners can set the defaults for unset/new feed limits and manual RSS/Atom acquisition with positive whole-MiB `DOCSRC_RSS_MAX_FEED_MIB` and `DOCSRC_RSS_MAX_ITEM_MIB` environment variables. The former also controls YouTube feed XML retrieval within its polling budget. Existing explicitly saved per-feed values take precedence. A larger per-feed limit requires a large enough connector poll budget.

## Substack publication watch list

Connectors → Substack is a separate provider kind (e.g. `reference-substack`) using the same watch-list scheduler, RSS parser, policy, staging and delivery pipeline. Add an HTTPS publication homepage such as `https://PUBLICATION.substack.com`, or its `/feed` URL. Custom-domain publications also accept their canonical HTTPS homepage or `/feed` URL (use the final host shown in the browser; redirects are not followed). Both forms persist a normalized feed endpoint; each publication has independent polling, baseline, pause and admission settings. Default From now monitors subsequent posts rather than backfilling.

Public monitoring works with the backend alone. Feed records remain previews, not verified complete articles; ordinary retrieval of a linked article uses the existing public acquisition path. Subscriber retrieval is a separate explicit choice; it is never applied to public RSS or arbitrary web acquisition. RSS and Substack records for the same feed URL and GUID share document identity; do not configure the same publication under both connectors. Existing RSS memberships are not automatically moved. Explicitly curated feed author examples are shared by exact byline across RSS and Substack; automatic feedback stays scoped to each original connector and feed.

New Substack feed, subscriber and historical article saves preserve HTML paragraph boundaries and heading levels in Markdown. Direct public retrieval of native Substack post URLs also preserves this structure. Other text stays literal. The connector still uses plain text for completeness checks and retains the original evidence. Existing files and processed feed revisions stay unchanged.

Substack does not document an RSS paid/free field. For newly discovered revisions, a final visible “Read more” hyperlink in `content:encoded` returning to the same article is a best-effort paid-preview signal. Docsrc adds `substack/likely-paid-preview` to the staged or saved metadata (including link-acquisition requests) and labels it in the inbox. This is not proof of subscription status, and no marker means unknown, not free. By default it does not change admission, acquisition, identity, replay or coverage. Enable **Skip likely paid previews** (`skip_paid_previews = true`) on a publication to omit positively detected previews from public admission and notifications. This is not a guarantee of complete free articles. It is ignored in subscriber mode so authorized paid articles can be acquired. Skipped previews are not permanent receipts or baseline IDs; turning off the filter can admit still-visible posts, and previously saved documents are unaffected. Exact feed evidence may still contain the skipped items alongside eligible items.

### Provider credentials

Installation owners can add, replace or remove keys and site cookies under **Settings → Credentials**. Use localhost or HTTPS when submitting secrets. The dashboard never returns stored values. **Readable** means the connector can open and parse the local cookie file. Only a request to the site can confirm the session is still valid. The optional OpenAI and OpenRouter keys are for direct API calls. Codex uses its CLI sign-in. Changes apply to subsequent requests.

Docsrc stores keys under `api-keys/` in the installation state as `twexapi.key`, `openai.key` and `openrouter.key`. Existing cookies stay under `cookies/` and appear automatically. Keep both directories private (0700) and files service-owned (0600). Host overrides take precedence and disable dashboard edits for that provider. Unset the override and restart the service to manage it here. The overrides are `DOCSRC_TWEXAPI_KEY_FILE`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `DOCSRC_SUBSTACK_COOKIES_DIR` and `DOCSRC_YOUTUBE_COOKIES_FILE`.

### Experimental subscriber acquisition

For a publication you already subscribe to (free or paid), choose **Retrieve subscriber articles (experimental)** in its acquisition settings (or set `acquisition = "subscriber"`). Native `PUBLICATION.substack.com` and exact custom publication origins are accepted. Custom-domain acquisition is experimental and requires its own valid same-origin session; a native-domain session is never sent there. The backend discovers posts through anonymous RSS, then retrieves the same post through Substack's undocumented `/api/v1/posts/SLUG` endpoint using your existing session. Live monitoring does not automate login, follow authenticated redirects, fetch arbitrary URLs, or enumerate archives; use the explicit historical archive action for that. Set **Max article size** per publication (`max_article_bytes`, default 1 MiB) as needed; the host-local `DOCSRC_SUBSTACK_MAX_POST_MIB` sets the default for new/unset settings and the standalone probe. The total poll byte budget also applies. No registry migration is required.

Credentials are host-local and never part of connector settings, exports or the registry. The publication editor provides a **Subscriber cookie setup** disclosure when subscriber retrieval is selected. Settings → Installation shows the running service's state directory. **Check local session** in the Substack error details checks the file using the running service's configuration and permissions. Only an actual poll or archive attempt verifies subscriber access with Substack.

If Settings → Installation shows a State directory ending in `docsrc/state`, the default shared file is `docsrc/state/cookies/substack.com/substack.com.cookie`. A sibling `docsrc/cookies` directory is outside the installation’s credential scope. To keep that layout, set `DOCSRC_SUBSTACK_COOKIES_DIR` in the service environment to the absolute path of `docsrc/cookies/substack.com` and restart the service. Do not use a symlink. With the default location, saving a credential takes effect without restarting. Neither configuration is needed for Firefox Page text capture.

1. In a signed-in browser, open a subscriber-only article you can read. In the browser's Storage/Application cookie inspector, find the session cookie (accepted names: `substack.sid` or `connect.sid`) and check its Domain field. A session scoped to `.substack.com` can be shared by native publications. A host-only or custom-domain cookie must remain scoped to that exact host. Do not export all your browser cookies or share the value.
2. In **Settings → Credentials**, choose the shared Substack cookie or **Add publication cookie** for an exact hostname. Paste only the session cookie as `substack.sid=VALUE` or `connect.sid=VALUE`. Alternatively, as the service user, place the session in the selected Docsrc installation state under `cookies/substack.com/` (both directories mode 0700, file mode 0600). No environment variable is required. A shared `.substack.com` session goes in `substack.com.cookie`; `PUBLICATION.substack.com.cookie` overrides it for a native publication; a custom domain requires its exact hostname, e.g. `newsletter.example.org.cookie`. An invalid override is an error, not a reason to fall back. Use a local text editor to enter only the actual session cookie as `substack.sid=VALUE` or `connect.sid=VALUE` (separate both with a semicolon and space if needed). A single trailing semicolon is accepted. Never enter credentials on the command line. The optional absolute directory override `DOCSRC_SUBSTACK_COOKIES_DIR` takes precedence over this location; an explicitly empty override disables lookup.
3. Before enabling acquisition, run the local probe below. It makes one anonymous and one authenticated request to the same subscriber-only article. It saves nothing and outputs only counts, access checks and status. The optional ending check compares a sentence entered locally from the signed-in article.

~~~sh
# Linux default state; adapt to your actual installation (e.g. --installation).
cd "${XDG_STATE_HOME:-$HOME/.local/state}/docsrc"
(umask 077; mkdir -p cookies/substack.com; touch cookies/substack.com/substack.com.cookie)
chmod 700 cookies cookies/substack.com
chmod 600 cookies/substack.com/substack.com.cookie
# Edit the cookie file locally before probing.
python -m docsrc.acquisition.substack --check-ending https://PUBLICATION.substack.com/p/ARTICLE
~~~

For a nondefault installation, pass `--installation /absolute/state/path` to the probe. The default state on macOS is `~/Library/Application Support/Docsrc`. Existing cookies at other locations are not moved automatically. Docsrc checkpoints and collection transfers exclude these credentials; protect them separately in any filesystem backup.

The probe should report `subscriber_body_distinguished: true`, `subscriber_length_corroborated: true`, and `ending_matches: true`. Each session header is sent only to the selected exact HTTPS origin and never follows redirects. The shared file is eligible solely for explicitly opted-in native Substack publications. Rotate the local file if access expires; restart the service if its environment changes. Delete the file and disable subscriber acquisition to revoke Docsrc's use of it.

The subscriber path uses the existing request/byte/time budget and normal frozen receipts, source policies, review, Save and delivery. Only unseen subscriber revisions are retrieved. Switching an existing feed to subscriber mode upgrades eligible still-visible RSS revisions with the same document identity (and does not reset From now baselines). Verified gated bodies receive `substack/subscriber-acquired`; paid and founding-subscriber articles additionally receive `substack/paid`. Free-subscriber gates (`only_subscribers` or `only_free`) are not labeled paid; all gated bodies undergo the same preview checks. Unknown audiences, mismatched identities, apparent previews and inconsistent body lengths fail the poll without settling the incomplete batch. Other publications remain independently eligible. Use the review policy for private material, and check your classifier and delivery settings before enabling: existing configured downstream destinations and remote classification still apply.

API word counts are only corroborating evidence. Until a live paid session is tested, subscriber packets deliberately retain `partial` coverage rather than claiming complete retrieval. Markdown uses the existing visible-text renderer; the returned article HTML and original RSS evidence are retained, not the personalized API JSON. Embedded assets are not downloaded. Older posts outside the feed, individually selected historical imports and reconciliation with extension captures remain future work; the provider's native post ID is recorded in provenance but RSS GUID identity remains authoritative.

## Twitter author connector

Open an author from **Sources** in the X connector or follow a source link in **Telemetry**. The author card separates **Live monitoring** from **Historical archive**. Each shows its own actions, current state and latest receipt. The **•••** menu holds additional actions, including removal, cancellation during an archive and date recovery when available. For an idle source, choose **Archive options** to start a new job.

The header shows **Accepted / discovered** across live and historical intake. Accepted includes posts forwarded without saving. **Checked** gives the cutoff of the last validated live check. **Latest** gives the publication time of the newest discovered post, including posts awaiting review or filtered by classification. Hover over **Latest** or **Latest post** in the table to see when and how Docsrc found it. Older records may lack that detail. **Latest saved** shows the newest publication time among posts this source saved to the library. Archiving older posts leaves that date unchanged.

**Activity** combines recent and running polls, archives and recoveries. Expand a run for request and processing details. Scrolling down holds the list in place until you return to the top or select the new runs button. The two status lines above the list continue updating. During buffered search they show TwexAPI pagination and thread lookups separately. The buffer count includes the page being processed.

**Timeline coverage** shows dates and local post counts. Choose **Show cursors** to locate saved positions. Expand the sections below the timeline for live window details, archive checkpoints and recovery history. **Collection outcomes** includes intake and classification counts. **Usage and estimates** shows the existing sample and cost estimates. Use **Source and scheduling** to change the polling tier and **Routing and diagnostics** for provider and cursor details.

### X backend and TwexAPI credits

Under **Connectors → X / Twitter → Connector settings**, choose **Timeline backend**.
FxTwitter remains the default. The two fallback options become selectable when Docsrc can read a key. To use a different provider for one watched author,
choose **Edit → Timeline backend**. Both backend dropdowns show the inherited setting. Choose **Inherit** to follow future connector
changes. In a definition, set `backend` to `"adaptive"`, `"twexapi"` or `"fxtwitter"`
in `[settings]` or on an individual `[[settings.accounts]]` entry. Omit the
account field to inherit. These choices apply to scheduled and manual connector
polls and Archive history. Standalone URL imports and profile previews remain unchanged.

**Protected accounts.** When a timeline returns an empty first page or an
access error, Docsrc checks the watched handle’s public FxTwitter profile
when quota permits. If that free lookup returns 403 or 404, a second free
FxTwitter user search can confirm protection only for a unique, exact
handle match with an explicit protected flag. If access is still unclear,
the author card shows **Account privacy unknown** and monitoring continues.
Live polls cache a public result for up to 24 hours and retry inconclusive
checks after an hour on the next suspicious response. A nonempty eligible
head clears that cache. The author's **Poll now** rechecks a cached profile
before requesting another timeline page. An empty page, filtered reposts or a denied thread
lookup alone cannot establish that an account is protected.

A confirmed protected profile shows a lock in the Sources table and author
card. Docsrc holds polling, backfill and archival across restarts without
advancing the checkpoint. While monitoring or archival is enabled, Docsrc
rechecks the profile through FxTwitter every four hours, subject to provider
availability. This uses no TwexAPI credits. The author card shows **Next
FxTwitter privacy check**. Use **Poll now** for an earlier check. A matching
public profile automatically releases the hold. Normal provider charges then
apply again. Manually paused jobs stay paused.

**FxTwitter with TwexAPI fallback** uses the configuration value `adaptive`. Live polls try FxTwitter first. A provider error schedules a TwexAPI
retry when credits are available. A successful empty page is monitored for
signs of a persistent gap before spending credits on verification. After
successive failures the author uses TwexAPI for 15 minutes, 1 hour, 6 hours,
then 24 hours before trying FxTwitter again on a due poll. A successful free
poll resets the delay. Initial backfills and full archives prefer TwexAPI.
The separate adaptive poll interval setting controls frequency. A local hourly
cutoff can defer a poll before any request goes out. It does not count as a
failed request or trigger a paid retry. The ladder records the backend and
usage at the time of the wait. The displayed time is the earliest eligibility,
and a deferred manual click does not schedule a new poll for that time.

For TwexAPI timeline pages with free lookups first, choose **TwexAPI with
FxTwitter fallback** and set **Post/thread lookup backend** to **FxTwitter first**. Check
individual author overrides too. In **Telemetry → FxTwitter → Edit request
limit**, setting **Hourly request limit** to **Auto** restores the 7,200/hour
local budget without changing the profile page gap. Save to apply across
collections. Requests already made this hour still count.

**Post freshness** compares the time since the latest eligible post with
the gaps between up to 256 recent distinct publication times. On upgrade,
the scheduler reuses dated intake records for each current author. Live and
archive pages contribute to the estimate without extra requests. Historical
pages never advance the live check. Learning needs at least 20 intervals
and a day of history, even if the newest 256 posts span less time.

**Live monitoring → Expected since latest post** estimates how many posts the
author normally publishes between the newest discovered publication and now.
It uses the polling model once each UTC hour has at least three hours of
observation and the model has at least 20 posts. Otherwise, existing live or
archived publication times can supply the hourly pattern if at least 20 fall
on at least three distinct days excluding the first and last partial days.
The hourly profile keeps counts for up to 30 posting days independently
of the 256 timestamps used for gap percentiles. On upgrade the connector
rebuilds these counts from local records once. Open the author card’s
**Post freshness** details to see the evidence and sample duration.
Expand **Hourly posting pattern** on the author card to inspect the 24 hourly
rates in the browser’s time zone. The outline marks the current hour and
stripes mark quiet hours. Hover over or focus a bar to see its rate.
Until enough data is available, freshness uses elapsed time alone.

With an hourly pattern, the connector compares expected activity during the
current silence with expected activity during past gaps. Quiet hours count
less. Silence must exceed four hours and four average hours of activity,
plus exceed the 95th percentile for unusually quiet or the 99th for a possible
gap. If both the current and previous hours have less than half the
author’s average hourly activity, silence under 24 hours alone does not
trigger a new warning. The detailed gap durations still show elapsed time. Repeated
empty pages or a rising cached profile count can also indicate a problem.
A profile count includes reposts. No additional profile request is made for this signal.

**Connectors → X / Twitter → Sources → Check freshness & catch up** checks
all eligible freshness warnings across source filters after confirmation.
It includes possible gaps, late posts, inconclusive results and outstanding
catch-ups. It skips paused and protected sources and unavailable checks.
Each source uses its own saved cursor and page budget. The service runs the
queue independently of the dashboard. Pause or cancel stops new work after
in-flight requests. Restart resumes unfinished work from committed pages.
A provider may still bill twice if interrupted between a request and its
durable checkpoint. Unusually quiet alone does not qualify.

Above the table, **Run report** shows live totals for late posts, intake and
estimated timeline credits. Expand an outcome to inspect its sources. An empty
check is inconclusive. Unavailable does not prove deletion or suspension.
After completion, **Last freshness run** shows start and finish times.
Choose **View report** to reopen results. Use the date selector beside
**Run report** for older runs (20 runs retained by default).
**Retry unresolved sources** uses only eligible unfinished or unresolved
sources from the latest run. Starting a new run can recheck old warnings.

**Recommended timeline switches** appears above Sources even without a bulk
run. Automatic, individual and bulk TwexAPI verifications count equally for
enabled public FxTwitter sources. Two checks finding missed posts, ten missed
posts in one check, or 48 hours of suspected staleness with confirmed misses
qualify. Only the last 30 days and any ongoing FxTwitter outage count.
Recommendations show the last confirmed miss and consecutive clean checks.
Three clean verifications after the last miss clear the recommendation once
FxTwitter has demonstrated fresh activity. A miss resets the streak. Empty,
inconclusive and unfinished checks do not advance it. Continuation pages
belong to their original check. The connector retains the latest 50 clean
check times and 50 incidents with misses per author separately from reports.
Existing authors use retained incidents, bulk results, the latest verification
and live discovery evidence. Overwritten checks cannot be reconstructed. The
daily estimate uses current polling intervals and one average timeline page
per poll (configured page size if unknown). It excludes extra pages, lookups
and savings from replacing existing verifications. **Apply recommendations**
asks for confirmation before setting those sources' timeline overrides to
TwexAPI. Archive and thread overrides are preserved.

Archive pause warnings remain on the author card across reloads. Only new
pause events generate a notification.

**Automatic TwexAPI verification** starts with one paid page after a possible gap persists.
To keep routine polls and failure retries free, choose **Timeline backend → FxTwitter**.
In **Connector settings → Backend and polling**, set **Automatic TwexAPI verification**
to **FxTwitter with or without fallback** and **First check** to **After 24 h**. The default
is **Only FxTwitter with TwexAPI fallback**, so existing FxTwitter monitors keep their previous billing behavior.
In an author's **Edit** form, choose **Inherit**, **Off** or a delay to override
the connector setting, including when the connector default is off. TwexAPI live
timelines already check the paid provider and skip additional automatic checks.
Historical archival and immediate TwexAPI fallback have separate billing.

In **Connectors → X / Twitter → Sources**, sort **Next freshness check** to see
when failed or possible-gap sources using FxTwitter (including FxTwitter with
TwexAPI fallback) become eligible for automatic TwexAPI verification. Hover over
a countdown for the exact time. **Now** means the check is due. Provider pacing
and pending work can delay the request. A dash marks sources outside this group.

In `[settings]`, set `verification_scope` to `"all"` or `"adaptive"` and
`verification_hours` to 1–168 hours (default 24, 0 disables).
**Maximum verification interval** (`verification_max_hours`, 1–168 hours,
default 168) caps the wait after quiet checks. Both settings can be overridden
independently in `[[settings.accounts]]`. The first delay is the minimum even
when a shorter maximum is inherited.

For an account that deletes posts daily, open **Sources → author → Edit**.
Choose **FxTwitter**, **Automatic TwexAPI verification → After 1 h** and
**Maximum verification interval → 1 h**. This keeps paid checks hourly during
persistent failures, subject to provider pacing, available credits and pending
work. A shorter cap can bring a check forward on a slow polling schedule.
If necessary the scheduler tries FxTwitter halfway between paid checks to
detect recovery. Each paid check uses credits even on an empty result.

In **Sources → author → Live monitoring**, **Recovery mode** means FxTwitter
has yet to demonstrate recovery. **FxTwitter timeline** shows the latest
failure or stale response. **Next TwexAPI verification** shows the remaining
wait. Hover over the time for the exact deadline. A pending catch-up has its
own schedule and cursor.

A successful empty or stale first page keeps recovery active. To end it,
FxTwitter must return a newer eligible post or match the newest eligible
post IDs confirmed by TwexAPI, including ties. The comparison includes posts
outside the current intake window. Archive pages and older catch-up pages
cannot confirm recovery. Existing authors reuse saved evidence on upgrade.
If the previous version retained a failed check but no matching IDs, the
card shows **Recovery unconfirmed** until the next observation.

On FxTwitter, repeated failures to load the first page
after a completed live check can also indicate a gap. Verification waits for the
same delay and never replaces a continuation or a retained intake batch.
With TwexAPI fallback enabled, a due FxTwitter retry goes first. If a check
finds no new activity, the wait doubles up to a week. With the default,
the next checks are eligible after 48 hours, then 4 days, then every 7 days.
With **After 1 h** and the default maximum, quiet checks back off to 2, 4 and then 8 hours. This setting
controls the first check after a suspected gap. For routine paid checks, choose
**TwexAPI with FxTwitter fallback** and set the author's polling interval.
Previously suppressed quiet checks count as the first such check. An increase
in the cached profile count can shorten the wait to the configured interval.
Newer eligible posts reset the sequence. Checks run on eligible live polls.
Use **Verify freshness** in the author's **Live monitoring** card to check
TwexAPI manually, even with FxTwitter-only monitoring. New posts go through
normal processing. If the check finds unseen posts and the requested window
continues, the connector follows the TwexAPI cursor for up to two extra pages
by default. Lookups and extra pages can cost credits.

Set **Connector settings → Backend and polling → TwexAPI catch-up pages** or
**Sources → author → Edit → TwexAPI catch-up pages**. The corresponding
`catchup_pages` setting belongs in `[settings]` or `[[settings.accounts]]`.
Omit the author setting to inherit the connector default.

- **Entire gap (0)** continues until the gap is covered or the provider runs
  out of results. There is no page limit. This can use substantial credits.
- A positive integer limits extra paid pages per batch. Use **Custom…** for
  an exact count. At the limit, the next batch can run after the configured
  first-check delay. With automatic verification off, start it manually.
- **Off** (`-1`) keeps checks to one page. Previously saved Off settings are
  preserved on upgrade. Change old configuration files from `0` to `-1`
  before reapplying them if you want to keep catch-up off.

After intake of the verification page, live polling proceeds from the check
time with the usual 10-minute overlap. The remaining interval and TwexAPI
cursor are saved separately. FxTwitter starts at the newest post and never
receives the paid cursor. Each settled page narrows the gap. A restart keeps
the position, any pending intake and the batch budget. Older partial catch-ups
with saved cursors are separated from the live checkpoint at startup.

In **Sources → author → Timeline coverage**, the amber **Open gap · TwexAPI
catch-up** interval shows what remains. **Checked by TwexAPI** marks the
portion already checked. **Show cursors** displays the cursor ID. Expand
**Post freshness** for the remaining dates and next eligible time.
**Live monitoring → Poll now** checks for new posts. **Continue catch-up**
resumes the saved TwexAPI position. Repeated
pages or an empty page advertising a continuation halt automatic spending
and retain the gap for manual retry. Provider pacing and replay checks apply
even with no page limit. Catch-up never starts a dated search or changes an archive.

The line with **Next poll** and **Latest saved** in **Live monitoring** shows
cumulative live intake, including verification and catch-up, plus the current
pending count. **Already known** includes repeat sightings. For existing authors,
earlier totals are estimated from dated intake records. **≥** marks a lower
bound because older versions kept repeat counts only for the last window.

Previously recorded gaps keep their recovery path. **Telemetry → Overview**
shows per-author routes, free pages, fallbacks, checks and late discoveries.
Estimated savings use 5 credits per free result before extra checks and retries.
These counts cannot predict the bill or distinguish every edit from a missed post.

In **Connector settings → Backend and polling**, set **Post/thread lookup backend**
to **FxTwitter first** (`hybrid_threads = true`) and click **Save connector**.
This works with either fallback option during live polling and
historical archival. The adjacent **Adaptive polling** checkbox adjusts timing.
**Edit → Post/thread lookup backend** overrides the lookup preference per author.
Supported thread and status requests try FxTwitter first and can retry on
TwexAPI. Slow or unavailable FxTwitter responses can delay processing.
The service can fetch threads and statuses for different posts from the same
author concurrently. Each post follows its own chain of parent requests in order.
**Telemetry → Edit request limit → Concurrent requests** bounds the work across
all authors on that backend. Setting it to one serializes that backend.
FxTwitter defaults to automatic concurrency and a 50% hourly archive allocation.
Under contention at least nine out of ten FxTwitter turns go to live polls.
Explicit quota overrides remain in effect. The author card shows **Requests in flight**
under **Live monitoring** and **Historical archive**. Each counts active requests
by provider for that author and shows the peak concurrent count over the last
60 seconds. Queue waits, media and local processing are excluded. The archive
also shows posts settled and provider requests started in that minute. These
counters reset on service restart. Cumulative archive counts persist.
During timeline or dated search archival, Docsrc can use spare TwexAPI slots to
buffer upcoming pages behind the active page. Each page respects the connector byte
budget. **Archive page buffer** (`archive_buffer_pages`) sets the total
from 1 to 10 pages, including the active page. New configurations default to five pages. Existing values remain in effect. Choose 1 to disable lookahead
without changing the lookup backend. With threads enabled, both FxTwitter-first
and TwexAPI-first archives can fetch ahead. TwexAPI-first starts processing
the current page first and uses spare slots for lookahead. At concurrency one,
paid lookups and pages run in sequence. Local preparation and rendering of one
post can overlap a request for another. Each item keeps its claim until the
writer records the result. Only provider requests occupy request slots.
In **Archive checkpoints**, **Pages buffered** counts
extra timeline pages. **TwexAPI search** counts the active and buffered pages
together and reports its own availability separately from thread lookup waits.
Each dated page retains its exact window and cursor, including empty-page
confirmation. A new day starts with a fresh cursor. Credits and result counts
update when a page arrives. The processing window and settled date move only
after earlier items finish. The ladder shows **During live intake** on overlapping work
and **Page buffered** when a page is checkpointed. Archive saves and classification
wait for the live batch to finish. Lookahead stops when buffered data reaches
8 MiB or the connector byte budget, whichever is smaller. Fetching ahead spends
credits before documents are saved. Pause and restart retain this private
queue. Normal processing freezes each page’s admission rules. Independent
posts across buffered pages can finish before a slow thread. Their receipts
and remaining work survive restart. Coverage advances in listing order.
An interrupted request whose response never reached the checkpoint may
be charged again by the provider. Historical post lookups use the per-post
byte budget and shared rate limits without a per-poll request count cutoff. Live polls and date
recovery do not fetch ahead. Saving connector settings does not require a
restart.

Cancelling a restorable X archive retains the queue. The archive advances through the pages in order,
and the card shows the buffered page count and paid lookup retries.

Each accepted page and its outgoing cursor commit together before another page
is requested. A full buffer stops pagination without dropping its last cursor.
Processing can move to an already buffered page while a slower request
fetches the next one. A pending empty-page confirmation keeps its place
until the result arrives. After a transient listing failure, the archive
keeps processing retained posts and can retry the same cursor before the
buffer empties. HTTP 429 uses the shared provider cooldown. Other transient
failures use the archive retry delay and honor longer retry instructions.
The buffer shows when it is waiting for a retry. The retry deadline and
failure count survive restart and carry over if the queue empties.

Lookup responses commit independently, so a slow request cannot undo a
completed sibling. On shutdown the writer gives returning archive reads a
one-second grace period to checkpoint. A hard stop may require a retry for a
response that had not committed. Previously committed pages, lookup responses
and Save receipts remain available when the service resumes.

Create a key in the [TwexAPI dashboard](https://twexapi.io/dashboard). Choose
**Settings → Credentials → Add TwexAPI key** and paste the key without the
Bearer prefix. Docsrc stores it in `api-keys/twexapi.key`. An absolute host-local
`DOCSRC_TWEXAPI_KEY_FILE` overrides the file. Never put a key into a connector
definition. The installation shares one balance across collections.

TwexAPI reads use Bearer authentication over HTTPS. Timeline pages include up to
20 posts and replies. Reply discovery settings still filter live intake. Thread
and status lookups use the thread and batch lookup endpoints. Article bodies
still require FxTwitter. **Archive checkpoints → Last request** shows the backend
used for the most recent archive request. A waiting step names the backend for
the **next** request and shows why it is delayed. These can differ when a
TwexAPI error triggers an FxTwitter retry. A single source can encounter spacing
between its own requests. Starter allows one TwexAPI request start every five
seconds. FxTwitter allows up to 7,200 requests per hour by default, with a
separate profile page gap. Thread lookups can use the intervening slots without
restarting the profile timer. These waits are independent of the credit balance. The scheduler rechecks saved waits when the backend or observed credit
availability changes, preserving each provider's usage and cooldown.

**Recovery after fallback.** Live monitoring and historical archival have
separate windows and checkpoints. New X archives default to TwexAPI dated
search when a key is configured. Existing jobs retain their method until
you change it. With **Timeline pagination**, when FxTwitter takes over after a
TwexAPI failure, the archive retains its TwexAPI position for verification.
Missing or expired cursors can require paging from the head, and known
results still cost credits. A rejected cursor restarts once.

Docsrc stores each provider’s profile position separately. Switching back
can resume that provider’s last page boundary. With no usable cursor, replay
can cost credits even when known posts need no further work. A dated search
returns a search cursor. TwexAPI documents no way to exchange that cursor
or a tweet ID for a profile position.

In TwexAPI mode, an **Unverified interval** during live polling marks potential omissions
while FxTwitter handled discovery. After a fresh TwexAPI scan, Docsrc can
automatically run a paid dated search for those gaps. It does not extend the
search across the new successful poll. Separate gaps can also be selected
under **Period**. FxTwitter-only live polling never initiates paid searches.

Existing open backfills use the oldest settled post date to narrow legacy
whole-window gaps. For a completed initial scan, Docsrc separates the older
history from live gaps at the original backfill end. When later polls have
replaced that summary, it conservatively preserves all uncertain dates since
source creation for live verification. An already purchased page settles
before a legacy search continuation is replaced. The correction needs no
schema upgrade. If the TwexAPI profile ends early, the remaining history is
shown for optional manual date recovery. It never triggers a paid search
automatically.

Search pages share normal polling quotas, deduplication, suppression and
admission rules. The gap check shows dates, settled pages and the oldest
processed date. It leaves the live checkpoint and posting-rate estimate
alone. A failed search retains the gap. Throttling retries the same page.
Other discovery failures allow live polling to run before retrying. Rejected
continuations and scan limits split the search into shorter periods. Neither
provider guarantees a complete account history.

**Pagination paused** on the author's **Historical archive** card means new
pages have stopped while accepted posts finish processing. Pending includes
both the active page and the pages ahead. **Activity** shows search and thread
lookups separately. **Pause archive** stops both, including after restart.
The scheduler also handles existing automatic replay pauses this way. Manual
pauses, cancelled jobs and failed intake still require operator action.

If a dated search returns the same post IDs and advertises another page, the
duplicate is rejected. New posts returned with a looping cursor are retained.
Once the queue drains, TwexAPI can start a fresh search for the older part of
the same window. It keeps the original start and includes the oldest eligible
second of the last accepted page. Known posts in the overlap are deduplicated.
The failed page and the new query can both cost credits. See **Timeline
coverage → Archive checkpoints → Last automatic retry** for the exact range
with an exclusive end. Coverage advances only after the window settles.

Automatic narrowing can repeat while each retry moves the exclusive end
strictly earlier. If the accepted page does not establish a safe, smaller
range, the
archive stays paused after processing its buffer. **Resume archive** retries
the saved position with duplicate detection still active. A repeated page
alone does not prove the cursor is corrupt.

**Archive recovery.** FxTwitter fallback preserves the last TwexAPI history
cursor. After pending items settle, Docsrc can recheck fallback pages when
credits return. If the fallback ends or denies access while credits are
exhausted, the running job waits for the shared balance check.
Resume explicitly paused jobs after resolving their displayed error. A rejected
archive cursor restarts pagination once under the original cutoff. Changing
providers without a matching cursor also requires replay. Saved identities and
the page count are preserved, so a long archive may need a higher page limit.
An empty terminal profile page requires confirmation. Two empty first pages
pause the job for review. A page containing only filtered reposts is legitimate.

**Scheduler** tracks separate live and historical attempts, archive allocations,
cutoffs and HTTP 429 cooldowns for FxTwitter and TwexAPI. A balance check counts
against TwexAPI. A failed request and its fallback count against their respective
backends. Existing X quota settings stay with FxTwitter. Balance checks can supply a tier for [TwexAPI plan limits](https://docs.twexapi.io/guides/rate-limits), but a credits-only response leaves the tier unknown.
Docsrc uses the lower of the published rate and the reported per-minute limit.
A missing or unrecognized tier uses Starter limits. Credit balance alone does
not identify a plan. After a top-up, **Check balance now** refreshes the rate
and credit estimate together. A manual override can exceed a published rate
for a custom arrangement. Provider cooldowns still apply.

| Plan | Requests per second | Additional search ceiling per second |
| --- | ---: | ---: |
| Starter | 0.2 | 0.1 |
| Mini | 1 | 0.2 |
| Lite | 3 | 0.5 |
| Basic | 5 | 1 |
| Standard | 5 | 2 |
| Pro | 10 | 2 |
| Business and Scale | 20 | 5 |

If the account plan is missing, open **Connectors → X / Twitter → Telemetry →
TwexAPI → Edit request limit → Plan preset**. Select the plan confirmed by
TwexAPI and choose **Save**. The selected plan and its request and search
limits survive balance checks and service restarts. Mini allows one request
per second, including at most one search every five seconds. Plan selection
leaves concurrency, the worker ceiling and archive allocation unchanged.
Changing either rate switches to custom limits. Choose **Automatic** to
follow balance checks again. Telemetry and the editor identify any limits
using Starter defaults because the plan is unknown.

**Telemetry → FxTwitter or TwexAPI → Edit request limit** controls each
backend across all collections. Leave **Concurrent requests** on Auto to adapt.
**Automatic worker ceiling** defaults to 32 per backend and can be raised to 64.
The service reserves a finite number of scheduling slots per backend to bound
thread and provider subprocess use. A manual concurrency value overrides
the automatic ceiling. Existing manual values stay fixed until changed,
including worker counts saved by earlier versions of the plan editor. Choosing **Use automatic limits** clears
manual rates, concurrency, retry and spacing test settings while retaining
the resource ceiling and archive share.

Automatic mode starts with 1.5 seconds of overlap at the configured start rate,
subject to provider pacing. After four successful requests, it targets the
request rate times mean latency plus 20% headroom, rounded up. For both X backends,
if the second slowest of the last 32 successful requests took longer than
that latency allowance, Docsrc uses that duration to cover recurring delays.
Every four successes it adjusts by one worker, growing only if all slots
were used.
A transport failure or server error halves the automatic
width. Eight successful requests are required before it can grow again.
A 429 pauses starts on the affected backend and leaves concurrency alone.
This lets slow requests overlap once the cooldown expires.
Rate limits, cooldowns, live priority and ordered page checkpoints still apply.
For example, Basic and Standard initially allow eight simultaneous requests
with starts at least 200 ms apart. At two seconds average latency, sustained
demand can raise that to twelve without changing request spacing.

The backend's **Telemetry** tab shows starts per second over the last minute,
average latency of up to 32 successful requests, occupied request slots
against current concurrency and the reason for the current setting.
These measurements reset after five idle minutes or a service restart.
For fixed API and feed hosts, Docsrc checks provider and endpoint spacing again after
connecting, immediately before sending HTTP requests. This prevents faster
connections from catching up with slower ones. Automatic start spacing
counts response time toward the longer interval during recovery. The full
cooldown and any longer retry instruction still apply.

The five backends with learned spacing reuse idle HTTPS connections for
the same host and credential when supported. Subscriber sessions, redirects
and media downloads are excluded. Each request still takes a
provider slot. A broken connection never causes a transparent retry.
When a threaded archive has queued work and a free slot, the service can
let the next request start before committing a post if the previous save
took longer than the time left until that start. This includes work on
buffered pages and a start that fell due less than one interval ago while
the writer was busy. Each save can yield once, for at most the shorter
of the previous save duration and one request interval.

TwexAPI advanced searches allow 15 seconds for a socket operation, including
waiting for response headers. The overall request deadline still applies.
If the search times out and the archive buffer is empty, request starts can
drop to zero until the scheduled retry. The retry keeps the same date window.

**Telemetry → backend → Current spacing** shows the minimum time between
request starts in milliseconds. The actual gap can be longer when
work is scarce, workers are busy or an endpoint has its own limit. **Spacing
status** shows progress toward the next change. **Last working spacing**
and **Rejected spacing** show the bounds of the search.

The same panel measures actual starts over the last 60 seconds in this
service process. **Mean start gap** uses pairs of starts inside the
window. **Longest start gap** includes the visible portion of gaps that
cross either end of the window. **Time beyond spacing** sums time past
each request's minimum start interval, using the current target for an
unfinished gap. **Of which idle** counts the part of that excess after
all earlier dispatched requests have finished. This can include cooldowns,
an empty queue, endpoint limits or local processing. Check recent errors
and the archive buffer alongside these figures. An interval can look
normal again while an earlier pause still depresses the 60-second rate.

On each backend that learns spacing, **Edit request limit → First 429 cooldown**
sets the initial wait from 1 to 10 seconds (default 1). Longer provider retry
instructions take priority, up to seven days. A second consecutive throttle
requires 10 seconds, then the wait doubles up to five minutes. When the
cooldown expires, other limits can still delay a request. For example,
FxTwitter timeline pages keep the configured discovery gap, while thread
lookups can resume as soon as their own spacing and quota allow.

In automatic mode, eight recent successes at the configured minimum
qualify that interval for a recheck after one 429. This avoids doubling
spacing after an isolated rejection at a pace that has already worked.
The cooldown still applies.

Without a working interval, Docsrc starts conservatively after a rejection
(two seconds between starts on Mini). For a backend with a minimum start
interval, backoff doubles that interval. The hourly cutoff still applies
independently. Four successes allow a large step
toward the rejected speed. Within 80 ms of the lower bound, Docsrc tests
5 ms reductions. Each reduction requires at least 32 successes with measured gaps
no more than 10 ms above the test interval. A jump of more than 80 ms that
lands in this range also needs all 32 successes. A rejected test
returns to the last working spacing. A late response from an earlier test
still honors any cooldown but cannot change the current test result.
A rejection after a long wait can extend the cooldown without ruling out a
working interval that the request never tested.

At **Learned**, one 429 switches to **Rechecking** at the same spacing.
Four successes confirm that speed. At an established spacing, two successes
between 429s are enough to avoid escalating the cooldown. A second rejection
near the target with fewer intervening successes moves traffic to a slower
interval. After four successes there, Docsrc rechecks the displaced speed.
Repeated rejection during that recheck or another burst within the next
four qualifying starts triggers a new search. When the slower fallback is
within 80 ms, this observation window lasts 32 qualifying starts. Docsrc
leaves up to 30 ms above a repeatedly rejected spacing or a speed where
a cooldown would cost more than the possible gain over a full fine test.
The next periodic test can reclaim that margin.

Mixed outcomes at similar send gaps can indicate network jitter even
when each 429 is separated by several successes. Docsrc checks for excess
429s both across the error window and among recent starts within 10 ms
of their targets and 30 ms of the latest gap. **Minimum sample** limits
how many such observations Docsrc keeps per backend. This group needs
at least four successes and four 429s, so a sample size below eight
disables this adjustment. Both groups must reach **Pause probing at**
on 429s alone. Docsrc normally requires two binomial standard deviations
above that threshold. During cautious recovery with probing paused, after
at least 32 similar gaps, it measures the two deviations from **Resume
probing below** instead. This lets a noisy fallback adjust sooner while
keeping the pause threshold as a minimum. Closely repeated 429s still
trigger the ordinary burst rollback. The client cannot see server arrival
times or tell what caused an individual rejection.

At an established pace, this signal can trigger a wider spacing test.
Docsrc budgets a quarter of the time lost to rejections above **Resume
probing below**, rounded up to 5 ms steps. It leaves more than the normal
30 ms burst margin and spends at most 80 ms including any existing margin.
Four successful starts within 10% of the new target confirm it. The new
margin cannot stack at the same bound. A later 5 ms failure preserves
the evidence of jitter so the next trial cannot jump across that range.
A temporary hold after a failed speed test leaves the working pace
unchanged, so it does not count as a confirmed jitter adjustment.
A failed widening test drops faster fallbacks.
A confirmed adjustment starts cautious probing, so a healthy run can earn
a faster retest. Retry instructions and account limits still apply.

**Faster spacing test** defaults to **Auto · Adaptive** on TwexAPI, FxTwitter,
PubMed, Reddit and YouTube. Each backend keeps its own measurements. A manual
choice (1 to 240 minutes) still sets a minimum amount of successful traffic at
the learned pace. A normal retest requires at least 32 successes with
measured gaps within 10% of the target. Idle time and widely spaced searches
cannot earn a faster pace. Only queued requests are used.

Under **Edit request limit**, four controls govern the health check.

- **Error window** defaults to two minutes (1 to 60). The window extends
  when necessary to fit the minimum sample at the current spacing with 50%
  headroom. It uses 24 time buckets, so the oldest results can expire up
  to one bucket early.
- **Minimum sample** defaults to 48 responses (1 to 512). The sample includes
  successes, HTTP 429s and HTTP 5xx errors at the active setting. Late results
  from an earlier trial and responses during cooldown do not train the test.
- **Resume probing below** defaults to 5%. A lower failure rate allows
  a new test when the success target is met.
- **Pause probing at** defaults to 8%. At or above this rate Docsrc stops
  exploring and returns to the last working interval. Between thresholds it
  keeps the previous decision. Both percentages are whole numbers from 1 to
  100, with the resume value strictly below the pause value.

**Probe health** shows the current decision and sample size. An isolated
503 preserves confirmation progress. Server errors still affect automatic
concurrency, and a Retry-After on HTTP 503 pauses the shared backend
for the requested time up to seven days. A 429 still triggers a cooldown.
A cluster, a third miss or an expensive retry instruction can end a test
early even when the overall failure rate is low.

A pause stops a faster trial and restores the last working interval. If
the scheduler is already at the learned interval, scattered errors prevent
further tests without repeatedly slowing that interval. Repeated throttles
still trigger the separate cooldown and recheck rules above.

For a fine adjustment Docsrc estimates time per successful start from
measured gaps, missed slots and cooldowns at each pace. A tie keeps the
previous pace. An isolated throttle can extend confirmation from 32 to
256 successes when the gain could cover the loss. A failed test costs
more qualifying requests before another try when more time was lost.
Repeated failed retests double the minimum up to eight times. After a
successful test, Docsrc carries forward at least 75% of the previous
estimated background loss. This keeps a single lucky run from making
ordinary intermittent errors look like a sudden decline in throughput.
When a trial uses more than two thirds of configured capacity and reduces
spacing by more than 5 ms, a second 429 before 16 successes ends the trial.
This avoids accepting an unreliable pace based on the potential time saving.

With **Auto**, sustained traffic can retire an old retest penalty before
the displayed count is reached. This requires a healthy error window and
at least one third of configured capacity unused at the learned spacing.
Docsrc checks for 32 qualifying successes (64 during cautious recovery)
and 32 recent gaps within 10 ms of the target, or the configured minimum
sample if smaller. Estimated losses from throttling and timing overruns
must also stay below **Pause probing at** as a share of the time budget
for those successes. A burst, confirmed jitter margin or pending recheck
prevents early retirement. Manual retest durations and cooldowns still apply.

When a failed jump leaves at least 60 ms between the working and rejected
intervals, a fallback meeting those conditions can test up to half that
distance. This leaves at least 30 ms above the failed interval. For
example, after a failed move from 1,570 ms to 1,490 ms, Docsrc can try
1,530 ms. It keeps the previous working interval until the new pace
improves time per success.

**Probe pace** shows how quickly Docsrc is willing to try a shorter interval.
At a learned interval above the configured minimum, it also shows how many
qualifying successes count toward the next retest. Meeting the target still
requires a healthy error window before the test can start.

- **Testing +… ms** shows the extra time under evaluation when similar
  send gaps have produced both successes and frequent throttles. **Current
  spacing** includes the increase. **Last working spacing** stays unchanged
  until the test succeeds.
- **Normal** starts with a 5 ms retest. A profitable retest can open 20 ms
  and then 40 ms steps. After a full step pays off, the next reduction can
  grow to 80 ms, using a quarter of the remaining gap to size the increase.
  When spacing exceeds twice the configured interval, Docsrc can reclaim
  a quarter of the gap even if that step exceeds 80 ms. Recent bursts and
  marginal gains can hold the next step to 5 ms.
- **Exploring** tests for spare capacity when no faster pace has been
  established recently. In automatic mode, a healthy queue using at most
  two thirds of its configured capacity can try a larger first step. Docsrc
  compares spacing with both the hourly budget and any per-request minimum.
  It can start once the normal retest target is met or the queue earns
  the early retest described above.
  The first step aims to save one request slot over 32 successes, rounded
  up to the next 5 ms increment and capped at 80 ms. For example, on a
  plan allowing one request per second, Docsrc can test 1,530 ms from
  1,580 ms. A trial still has to improve time per success before it
  replaces the working pace. A failed first test restores the prior bounds.
  After a 256-request penalty at 1,705 ms, a healthy run can
  reopen testing at 1,650 ms. An early rejection or closely repeated misses
  protect the failed range against another jump. While headroom remains,
  an isolated throttle can still allow a profitable trial to advance.
  Once exploration uses more than two thirds of configured capacity,
  the next reduction is at most 30 ms, or 5 ms if the trial had a 429.
  Exploratory steps over 80 ms require a confirmed full 80 ms step and
  an error window free of 429s. Exploration ends when a trial fails,
  health pauses probing or the configured minimum is reached. All tests
  use ordinary queued requests.
- **Accelerated** can recover from a slowdown when recent requests
  demonstrated a pace more than 80 ms faster than the fallback. Docsrc
  keeps 30 ms of room for jitter above that faster pace. For example, if
  1,300 ms worked recently and traffic fell back to 1,440 ms, it can test
  1,330 ms after as few as four qualifying successes at the fallback.
  A learned pace needs 32 successful starts to serve as this reference.
  The measured gaps must be within 10 ms of the target inside the error
  window. Idle time cannot establish headroom. A 429 during a new trial
  clears the faster reference. The test still needs 32 qualifying successes
  and an improvement in time per success. Acceleration stays off during
  cautious probes and extended waits after failed retests. A manual retest
  duration also disables it.
- **Cautious** applies after an early exploratory failure or a failed
  follow-up test when the fallback is within 80 ms. Unless traffic earns
  an early retest, the proven pace holds for at least 128 qualifying successes.
  The next 5 ms test needs at least 64 successes. Another failure raises those
  targets to 256 and 128. Docsrc can apply these higher targets immediately
  after reopening a range if an exploratory step or a reduction over 30 ms
  fails within the first four successes or after multiple missed slots.
  A healthy run and each profitable test halve the extra confirmation
  requirement until it returns to 32. A fallback outside the 80 ms range
  clears this extra caution. Manual minimums, costly retries and provider
  cooldowns still apply.

The scheduler keeps this history across restarts, balance checks and archive
share changes while the configured hourly limit stays the same. Learning
uses queued requests and never raises the configured rate.

For a 429, open the failed result under **Telemetry → TwexAPI → Recent requests**.
Dispatch times include the start of connection setup. The HTTP write gap
measures from the end of the previous local send to the start of this one,
after connection setup. The details also show connection reuse and separate
search timing when available. Network transit and traffic from other
installations can affect the intervals the provider observes.
Running archives use the current settings without a checkpoint change.
The search limit applies across live reconciliation and historical date ranges.
The next search slot accounts for time between reserving a search and
dispatching it. Ordinary lookups can use available capacity while search waits. History receives
10% by default plus elapsed unused live slots. At Starter rates this gives
72 allocated requests out of 720 per hour. Set **Archive allocation** to 33%
for roughly one archive request in three when both queues can run. This
counts request starts, including retries and lookups. The page buffer limits
how far archival can read ahead. Credits are billed separately by endpoint.

**Credits and top-ups.** While funded, fresh TwexAPI polls check
[GET /balance](https://docs.twexapi.io/api-reference/balance-endpoints/get-balance-api-balance-get)
when there is room for the check and two timeline attempts. History checks at
job start. USD balances convert at 100,000 credits per USD. Zero balance or an
explicit insufficient-credit error raises a dismissible dashboard notice and
suspends paid reads across the installation, including after a service restart.
Eligible requests continue on FxTwitter. A [403](https://docs.twexapi.io/guides/error-handling) can also mean
restricted access, so a generic denial falls back without a credit alert.
For a TwexAPI 429, the scheduler keeps the cursor and retries the same page.
The shared cooldown starts at one second by default. Repeated throttles
increase it to 10 seconds, then double it up to five minutes. Longer provider
retry hints take precedence within the seven-day safety limit. The archive panel and progress ladder link errors and fallback
steps to the original request. Open the details for the status, redacted
rate-limit message and any retry time. Older responses may lack these details.

After topping up, use **Check balance now** in **Settings → Credentials** or
**X / Twitter → Telemetry → TwexAPI**. Alternatively, the running X scheduler
checks once every 24 hours while out of credits, subject to shared rate limits.
A failed check leaves the suspension in place. A confirmed positive balance
automatically releases it. Explicitly paused jobs stay paused.

The TwexAPI telemetry tab estimates remaining credits from the last balance
minus subsequent successful reads. Page capacity uses observed costs per
timeline page, with a 20-result fallback until there is a sample. The lookup
estimate adds the observed paid lookup cost per page. Each capacity estimate
uses the entire balance independently. Billing assumptions are 5 credits per
timeline result, 5 per thread or status lookup and 15 per dated search result,
with a minimum of one result for successful empty pages.

**Usage and estimates** on each X author card shows the current archive's
estimated credits so far separately from the cost of listing posts. The
**TwexAPI · full history estimate** uses the last available account total
from a public profile, a saved freshness check or a matching author's metadata
on a timeline or dated search page. Docsrc retains reported totals across
polls and restarts. If the total is missing, **TwexAPI · sample cost comparison**
shows both prices for just the sampled posts. No extra requests are made.

The repost sample uses up to 64 distinct nonempty timeline pages from live
polls and archives on either backend. Docsrc reuses available page summaries
from earlier versions and retains new page counts and fingerprints across
restarts. Dated searches cannot measure repost share because X can filter
reposts before returning the results. Matching page fingerprints count once.
Different pages can overlap, so the sample size counts returned rows.

The card applies the observed repost share to the full profile total. Timeline
crawling costs 5 credits per post including reposts. Dated search costs 15 per
result and can exclude reposts, making it cheaper when more than two thirds of
posts are reposts. With **Include reposts** enabled, both estimates use the
entire post count. Unknown estimates appear as a dash. The comparison covers
listing only and excludes lookups, retries and empty pages.
Posting habits and provider coverage can vary over time. The estimate never
changes the selected method or starts a job.

**Timeline page** in the progress ladder and the backend request log shows the
pagination step, the number of rows returned before filtering, RTs excluded
locally, the date range of available post timestamps and the estimated charge
for that page alone. Separate thread and status requests cost extra. The short
`#` fingerprint uses sorted post IDs, including reposts. Matching fingerprints
on successive pages indicate the same IDs came back even if the order changed.
This can be expected when checking the latest page of a quiet account. Empty
pages have no fingerprint. Older request records lack these details.

**Returned dates** describe the raw response. A live poll requests profile pages
by cursor and applies **Poll window** locally. The count outside the window,
other authors, duplicates, unavailable posts and disabled replies explain
exclusions before the intake ledger checks for already processed posts.
Live polls finish the entire page when an eligible author post predates
the window or the validated page is wholly older. They stop there to avoid
buying additional older pages. Pinned or out-of-order posts can put newer
posts on later pages, so this is best effort. An empty result with a new
continuation gets one paced retry at the original position. A second empty
result ends the window. Filtered reposts still count as returned posts.

**Timeline coverage** on the X author card shows the live and archive ranges.
**Show cursors** reveals their IDs. **Routing and diagnostics** shows the wait states.
A cursor is opaque. A date near it
comes from a page or checkpoint and does not predict the next post. Intervals
run from the displayed start up to, but excluding, the next boundary. Counts
use distinct local status IDs with publication dates or timestamps inferred
from X IDs, including staged posts. They do not estimate unobserved posts.
The live window plot compares the target with up to six recent page spans.
The page credit estimate excludes separate lookups. The timeline reads local
state while the card is open and requires no provider calls.

In **Connectors → X / Twitter → Sources → author → Timeline coverage**,
choose an amber **Unconfirmed gap** or **Unverified interval** to review a
TwexAPI search. The dialog preserves the precise boundaries, including the
exclusive end. Check the filters, processing mode and credit estimate.
Only **Start paid search** submits the job. Pause a running archive before
starting a separate recovery. **Recheck…** on a previously scanned interval
requires an additional confirmation. Recent **Open gap · TwexAPI catch-up**
rows use the live verification cursor and have their own **Continue catch-up**
action under **Live monitoring**.

Completed intervals stay with the author after older recovery reports expire.
A compatible search covering part of a gap leaves the remaining dates open.
On upgrade Docsrc reconstructs coverage from retained live windows, archive
checkpoints, verification positions and completed recoveries. The ladder
splits a row where the evidence changes, even within a single live interval.

| Label | Evidence for those dates |
| --- | --- |
| **Inferred** | Only a rolling checkpoint survives. The gray dotted line marks this estimate. |
| **Provider unknown** | A scan was recorded, but the retained records cannot identify its provider for the whole interval. |
| **FxTwitter only** | FxTwitter scanned this period and there is no recorded TwexAPI check. |
| **TwexAPI verified** | A TwexAPI timeline scan, catch-up, dated search or recovery checked the interval. |

A later FxTwitter scan preserves the TwexAPI label on overlapping dates.
Thread and media requests do not change the labels. Upgrading an existing
author uses local records and costs no credits.

An unconfirmed gap can contain saved posts. A quiet period alone does not
establish a gap, and a completed scan cannot guarantee the provider returned
every post. **Copy debug info** includes the intervals under
`history.coverage_intervals`.

On an X author card, use **Copy debug info** next to **Edit** to inspect the
current live and historical positions without contacting a provider. Match
cursor IDs across requests and queued pages. The report includes recent runs,
quota information and the newest 100 and earliest 25 intake receipts by intake
time. It omits raw cursor values, credentials and post bodies. Review author
and post IDs before sharing.

During X backfill, full archival and manual date recovery, Docsrc remembers
up to 1,024 recent page fingerprints per traversal across restarts. If the
same backend returns a matching page with a continuation, Docsrc pauses
that historical job and shows a dashboard notification. This includes
repost-only pages and archive lookahead. A deliberate free first page
after an FxTwitter cursor reset can overlap. Regular live polls stay active
and use no replay guard.

[TwexAPI can advertise more pages after its final result](https://docs.twexapi.io/api-reference/overview).
When this happens on an empty archive page, Docsrc keeps the saved cursor
and retries the same request once. Another empty response or an empty
page pointing back to the same cursor pauses the job. A page containing
only filtered reposts has raw rows and can advance the cursor.
Each request still appears in telemetry, including estimated charges.
A normal empty end of a timeline uses the existing confirmation check.

The provider may already have charged for the repeated page. Under
**Historical archive**, use **Retry timeline** on a stalled X archive or
**Resume recovery** for a paused date range. Retrying can cost credits.
Previously buffered work stays queued. On older archives that advanced
through empty pages without processing anything, **Retry timeline** can
restore the original TwexAPI backfill cursor once if the saved dates match.
A rejected deep cursor pauses the job to avoid a paid restart at page one.

The creation date of the X account marks **Archive target start** for a full
archive. Docsrc keeps the account date from matching timeline authors and
remembers profile dates in this browser. **Last live window** summarizes the
poll range, outcomes and estimated credits. Open **Page breakdown and timing**
to compare returned posts with the requested interval and inspect scan times.
The source card timestamps control requests and subsequent pauses.
Notifications with no recorded event time show when the dashboard displayed them.

For an active X archive, **Cancel archive** stops processing and retains
the cursor, buffered pages, pending items and counters. **Restore checkpoint**
returns the same job to Paused without contacting a provider. Then choose
**Resume archive**, **Retry timeline** or **Edit archive…** as available.
Older cancellations cleared pending and buffered items. Restoring a legacy
cursor cannot reconstruct those items. Use date recovery if needed. Starting
a replacement timeline archive overwrites that checkpoint. Ending a date
recovery returns to the suspended archive when one exists.

**Search a limited range…** lets you try a shorter interval when timeline
pagination stalls. Choose **Search back to**, review the dates and processing rules, then
choose **Start paid search**. Docsrc searches backwards from the last processed
post or inherited backfill position, including the boundary second. If neither
exists, the archive start time is the upper bound. The selected date limits the
run. The existing archive cutoff, when set, is the earliest allowed date.
Docsrc keeps each backend’s timeline cursor and the separate live checkpoint.

[TwexAPI recommends short search windows](https://docs.twexapi.io/guides/backfill-historical-tweets).
Docsrc pages through one day at a time, reuses compatible completed recoveries
whose results are all saved or known, and retries an empty request once at
the same cursor. Two empty responses end that window. Search is best effort
and may miss posts. Each result costs 15 credits, including duplicates. Each
empty request costs up to 15 credits. Additional paid lookups cost extra.

The search keeps the archive’s processing rules, including the original normal
processing dates on converted backfills. **Recovery history** shows the search
results, empty windows and estimated cost. On completion the original archive
shows the date searched through and the combined item counts. It stays paused
unless the archive cutoff was reached. **Search a limited range…** picks up at
that date. **Retry timeline** returns to the original timeline position and can
overlap the searched dates. Cancelling the search retains saved posts and
restores the previous archive position.

The X author card measures backward progress by date. For full history,
the timeline starts at account creation when known, marks estimates and
explicitly labels an unknown start. The timeline omits obsolete backfill
cutoffs and keeps an explicitly selected archive target. When pagination
and dated search meet, the timeline labels the switch at their shared boundary.
Manual recoveries and unverified gaps stay separate.
The oldest processed date can stay still on
repost-only pages. Reaching a date does not certify that every post was saved.

Days left use hourly totals for the past seven days, with at least one day
of exposure for new installations. **Current live polling** includes authors using FxTwitter with TwexAPI fallback.
**FxTwitter with TwexAPI fallback only** isolates the paid cost of that subset.
**If all timeline polls used TwexAPI** adds the estimated cost of those authors’ free
timeline results to current live spend. **All activity including archival**
also covers backfills, recovery and lookups. A dash means there was no
observed spend for that scenario. Actual charges, other clients and future
activity can differ. Docsrc stores balance and aggregate counts in
`twexapi-usage.json` in the state directory. Replacing or removing the key
in Settings clears those estimates.


One instance owns one collection. The dashboard explicitly displays the currently selected destination collection and provider type, without exposing the internal connector ID; switch collections before creating a connector for another destination. Only provider types not already configured in that collection are selectable when creating a connector. For Twitter, the dashboard exposes admission per account, resolving previously inherited admission to its effective value; the portable format still supports the connector default. RSS retains a per-feed fallback for unmatched authors and PubMed retains its connector-wide admission policy. Media and feed limits use the shared size sliders, with compact binary labels (e.g. 512K, 8M) and exact byte values in the tooltip, accessible value and stored definitions. Nonstandard saved values remain selectable; unset feed limits use the configured server default. Configure the existing scheduler, for example with a TOML definition:

~~~toml
kind = "twitter"
collection = "biology"
interval_seconds = 3600
initial_mode = "from_now"
admission_default = "stage"
[settings]
[[settings.accounts]]
author_url = "https://x.com/example_author"
poll_tier = "high"
admission = "auto_save"
include_thread = true
include_replies = false
include_reposts = false
media = "images"
image_max_bytes = 8388608
video_max_bytes = 26214400
[[settings.accounts]]
author_url = "https://x.com/another_author"
admission = "classify"
include_thread = false
media = "none"
~~~

**Include reposts** is off by default. Enable it for an individual author in the dashboard or Firefox to collect reposts from that author during polling and archival. To collect previously skipped reposts, start a new archive scan. A cursor saved with reposts filtered out cannot establish coverage when reposts are enabled.

To request an archive when adding an account, include `initial_archive = { method = "search", begin = "2025-01-01T00:00:00Z", normal_processing = false }` in that new account’s settings. Omit `begin` for all available history. For timeline pages with free-first lookups, use `initial_archive = { method = "timeline", backend = "twexapi", hybrid_threads = true }`. An explicit timeline backend implies timeline pagination when the method is omitted. This creation request is consumed once. Subsequent changes use **Historical archival** on the source card. **Oldest processed** shows the oldest settled publication time. Pinned and out-of-order posts can affect this estimate.

Each page becomes an ordinary frozen connector batch. Persist the account position, page cursor, initial cutoff and fixed scheduler window only after every discovery settles. Live scans use the page boundary described above. Historical backfill and verification scans retain their two-consecutive-older-pages rule. Provider ordering is imperfect, so coverage remains provider_window. A repeated or cyclic cursor on an empty result array or a validated page wholly older than the requested window also ends the provider-limited scan successfully. Nonterminal repeated cursors remain a distinct pagination-stalled poll error (not a failed transport request). After three consecutive continuation failures (pagination stall, invalid page or HTTP 404), rewind only the opaque cursor to page one, preserving the original incomplete window, cutoff, watermark and admitted revisions. Never rewind a frozen batch; repeated content replays through the durable ledger. Invalid responses remain failures; filtered-out or future-dated posts alone do not establish exhaustion. The page_size setting is an optional advisory provider request hint, not a quota. The cursor history has a 900-page safety ceiling: exhaustion fails explicitly without advancing the window. FxTwitter HTTP 404 can indicate missing upstream timeline instructions as well as an unresolved handle. The shared timeline fetcher retries the exact request once after five seconds for connectors (one second for manual acquisition), within the existing request budget; persistent failure leaves the checkpoint unchanged and is reported as HTTP 404. The dashboard shows the current account/page, discovery phase, durable per-page disposition counts, accumulated checkpointed results for the current or most recent window, lifetime recorded intake dispositions, and specific safe network/HTTP failures. Already processed (the CLI replayed count) means the same provider item/revision was skipped, not backfill. Collection-level Run once polls a snapshot of all enabled authors, settling an existing frozen batch first, even if its author is paused. It continues past author-local discovery failures, stops with partial counts at an unresolved frozen batch or provider cooldown, and respects provider pacing. On a paused connector, continuation pages rotate among those authors while the dashboard stays open; enabled connectors continue pagination server-side. Individual Poll now retains its existing author-specific behavior. CLI poll --once still performs one bounded scheduler step. Repeated pages use native status ID and stable content revision evidence; volatile engagement counters and media/admission policy do not manufacture revisions. Duplicate IDs within a page with identical stable content are counted once. Distinct valid snapshots of the same native identity are retained as separate revisions, without guessing which content is authoritative. A duplicate ID with conflicting author or creation-time identity still fails validation. Ambiguous parent revisions are resolved through the existing bounded parent lookup. The legacy reserved classify policy maps to review unless explicitly replaced. For staged timeline requests, the inbox presents the already retained, verified focal post and available quoted text, author and date without external acquisition; explicit Save (or Save + media) approves the reviewed timeline candidate, runs the configured acquisition if needed, and promotes the prepared representation through the ordinary revision/baseline-fenced review path. Batch Save applies the same policy to selected candidates. Already prepared tweets can be saved without acquisition; existing unapproved items are never automatically promoted. Media none prevents media downloads; with include_thread disabled the retained focal record can be saved without network retrieval. Existing staged timeline records receive the same preview without re-fetching or rewriting evidence. Account selection is mutable. A single Twitter watch list is allowed per collection; each author has its own immutable initial cutoff, optional backfill days, pause flag, editable monitoring_reason, media/admission overrides, reply/thread options and durable checkpoint. Changing whether replies are discovered while an author window is open is rejected (Selective ↔ Normal changes only inference criteria and uses the normal configuration fence); remove and re-add to request a fresh initial window. Removal does not delete staged or accepted content. Collection transfer already carries the scoped definitions and runtime JSON; configuration export includes notes and options but not checkpoints. Monitoring reasons are owner-authored author-specific research context for the enabled classifier, supplied alongside inherited rubrics and examples. An author needs no duplicate research-interests field. Changing a reason alone does not trigger inference or historical reclassification. Default include_thread fetches the available self-reply chain through the shared tweet fetcher; include_replies controls replies written by the watched author. The **Replies** checkbox controls discovery. When replies are enabled and the account uses classification, **Reply criteria** offers Selective (the default, with a stronger relevance requirement for the parent and reply together) or Normal (ordinary criteria). Turning off Replies or switching to Archive everything hides this choice and preserves it for later. Neither mode overrides archive-all or manual review, changes confidence thresholds, or reclassifies past assessments. Explicit retries of already collected replies use the current classification criteria even if reply discovery was subsequently disabled. Independent third-party replies via the conversation API are a later explicit option, with pagination and separate source identities. Do not promise exhaustive threads or replies, or silently fetch content beyond configured budgets. No additional service or credential is required for currently public FxTwitter routes. Live endpoint availability/coverage still requires operator commissioning.

### Adaptive author scheduling

Choose a polling tier in the author card or set `poll_tier` in the connector definition. **High** targets the priority interval or the Standard minimum, whichever is shorter. **Standard** aims for 40% of a usable timeline page every 15 minutes to 4 hours. **Low** aims for 70% every 1 to 12 hours. These defaults apply to new configurations. Existing saved bounds remain in force. To adopt the longer waits, open X / Twitter → Connector settings and set Maximum poll interval to 240 minutes and Low tier maximum to 12 hours. With adaptive polling off, Standard and Low use their respective maximums. The legacy Priority flag maps to High when set and Standard otherwise. Explicit per-author overrides take precedence over automatic cadence and use the ordinary validation bounds. Quick tier edits save independently while polling continues and preserve open windows and checkpoints. If a discovery-settings edit is already queued, the scheduler retains the tier change with it and the author card shows its queued status. If a quick save fails, the author card retains your choice for retry and the notification explains the failure.

When multiple authors are due, High goes first, followed by Standard and Low. Authors overdue by at least the Standard minimum get a turn ahead of newly due authors. Live backfill continuation pages yield to fresh queries until they age into that queue. When estimated demand exceeds available capacity, automatic intervals stretch toward their maxima for Low, then Standard. Demand is estimated per polling interval so a multi-day catch-up does not count as a single ordinary poll. Scheduling charges FxTwitter profile slots for timeline requests and TwexAPI slots for all TwexAPI requests. The dashboard shows estimated pages separately from total requests including lookups and retries. One-time initial backfills still count toward quota. High and fixed overrides keep their target intervals. Shared pacing and cooldowns still apply. The scheduler budgets for the active archive's configured allocation where possible, then gives eligible live work priority when dispatching. If fixed intervals or minimum demand saturate capacity, the dashboard reports overload and archive progress depends on live gaps and provider availability.

The scheduler estimates how long each author will take to fill a batch. For a steady 96 posts per day and 20 usable posts per page, Standard targets eight posts in two hours. Low targets fourteen posts in three and a half hours. A target is at least one post. A quiet author still gets checked at the maximum interval, subject to available capacity and provider health. The target affects only the next window. Every open scan still follows its cursors and coverage checks. Longer intervals can miss posts deleted before discovery.

The requested page size, bounded by the poll item budget, seeds the estimate. A first page with a cursor or at least the requested number of results supplies a sample. The connector counts distinct usable statuses by that author before applying the date filter. It excludes tombstones, other authors and disabled replies. Empty samples and sparse terminal pages do not shrink the estimate. Each later sample gets 25% weight. Changing the requested size resets the capacity estimate. Changing reply discovery resets the activity estimate too.

Completed windows teach the scheduler when an author usually posts. It keeps 24 UTC hour bins of new posts and time observed, with a seven-day half-life. Overlap and replay do not contribute to the posting rate. Neighboring hours and the author's mean smooth sparse histories. The forecast adds expected posts hour by hour, including across midnight. An unusually active final hour temporarily raises the estimate, with a two-hour exponential decay time. Failed attempts leave this model unchanged. The next target starts from the completed cutoff so retry time counts toward the wait. High and explicit intervals bypass this forecast.

The scheduler staggers authors within each backend. Each active author has a separate lease. Independent authors can overlap up to the backend’s concurrency limit. A single timeline progresses in cursor order. Every author has an independent retry deadline and can retain one frozen page. A local admission retry consumes no new timeline slot. Actual X requests still count toward the shared pacing limits. Regular Twitter overlap is ten minutes, and initial backfill uses each author's own creation cutoff. For new authors, choose From now or enter a positive number of Backfill days in the dashboard or Firefox add-on. X backfills use the requested date range, with coverage limited to the pages the selected provider returns. Initial monitoring backfill uses the same effective admission policy as recurring polls, including the admission classifier when enabled and eligible. Archive everything bypasses model inference. The separate **Archive history** action defaults to local saves without classification.

A durable installation-wide discovery gate spaces new FxTwitter timeline polls (the bounded in-poll 404 retry and reply observations retain their transport limits). Shared exponential backoff starts when consecutive eligible timeline failures affect different authors. This includes 5xx, timeout and malformed timeline failures. The previous failure must be within ten minutes or twice the configured maximum backoff, whichever is longer. The same handle across collections counts as one author. A single author cannot trigger shared backoff. Each further consecutive failure on a different author doubles the wait up to the configured maximum. The default sequence is 30, 60, 120, 240, then 300 seconds, persisted in existing connector accounting. A validated timeline page for any account resets this shared streak; a raw HTTP 200 with invalid content, local admission work or frozen-batch replay does not count as success. HTTP 429 independently pauses new timeline discovery across all collections for at least the provider Retry-After, bounded to seven days. Dashboard status distinguishes temporary provider backoff from rate limiting. These are conservative local controls, not a published provider quota. The allocation reserves 20% of local page slots for history/continuation and reports demand/capacity warnings when targets cannot fit; failures, pagination and provider latency can still delay polls beyond target intervals. No guarantee of catching deleted-between-poll statuses is made. Manual Run once can poll enabled authors before their scheduled due dates but cannot bypass provider pacing or a shared cooldown. An explicitly selected Poll now can continue a paused author window while the dashboard remains open. CLI poll --once returns a deferred reason and next permitted time if paced. Thread/media acquisition is separate from timeline discovery and retains its existing transport limits. Cross-collection shared discovery caching is not part of this change.

The connector requests `GET /2/profile/{handle}/statuses` with the configured handle spelling, page size and `with_replies=true` when replies are enabled. Each continuation uses the provider's opaque bottom cursor. The connector applies the time window locally. FxTwitter's optional `since` shortcut only checks the first page, so the connector omits it. An unsolicited HTTP 204 cannot establish coverage.

FxTwitter can return an error code inside HTTP 200. Timeline polls apply the same policy to both forms of the error. A 500 with empty results leaves the window and cursor in place. A valid `Retry-After` on an HTTP 5xx can extend that author's retry delay up to seven days. The response detail shows the page type, requested count and reply mode without storing the cursor in the error record.

After shared provider backoff, due X authors get a polling slot ahead of authors retrying an invalid page, stalled cursor, HTTP 400 or HTTP 404. The first live timeline 404 gets one immediate retry within the poll budget. If it persists, each subsequent poll makes one attempt until the result changes. A 404 stays local to that author. Retries start at two minutes for 404 and 30 seconds for temporary server and network failures, double after each failed poll and add up to 20% jitter, capped at one hour before applying any longer provider delay. A 404 or 500 never completes a poll window. After three consecutive failures ending in a rejected or invalid continuation, pagination restarts from the first page of the same incomplete window. Previously admitted revisions are recognized on replay.

All polling controls are editable through Connector settings or the typed connector definition in the CLI. Settings and validation bounds (seconds unless specified):

| Field | Default | Allowed range |
|---|---:|---:|
| min_interval_seconds | 900 | 300–604800 |
| max_interval_seconds | 14400 | 300–604800 |
| target_page_percent | 40 | 1–100 |
| priority_interval_seconds | 600 | 300–3600 |
| priority_author_limit (authors) | 5 | 0–20 |
| low_min_interval_seconds | 3600 | 300–604800 |
| low_max_interval_seconds | 43200 | 300–604800 |
| low_target_page_percent | 70 | 1–100 |
| page_size (requested statuses) | 20 | 1–100 |
| page_gap_seconds | 15 | 10–300 |
| backoff_initial_seconds | 30 | 15–300 |
| backoff_max_seconds | 300 | 60–1800 |

The Standard and Low minima must fit within their respective maxima. Initial backoff must fit within its cap. The priority limit caps the number of High authors. The installation-wide gap and both shared backoff bounds use the largest configured values across local X connectors, including paused connectors that can be polled manually. Fenced collections do not contribute settings. Local page capacity and its 80% regular-poll allocation follow the effective gap. Editing settings preserves an existing provider cooldown. No schema change is needed.

### Live checks and historical coverage

The source table, source card, telemetry and Overview use the same live check for each monitored source. The **Live poll overdue** filter and sort use the amount of time beyond the allowed interval. Only enabled sources on enabled connectors participate. Protected accounts are excluded.

- **Last live check** shows the cutoff of the most recent validated live scan, including an empty result. A newest-first timeline can establish this on its first live page. Other adapters must reach the end of the live window. A retained intake retry cannot advance the cutoff.
- **Next live poll** shows when the scheduler expects to check for new posts. An active window may still have pages or intake work to finish. Its retry time appears in the window details.
- **Latest post** and the X author card’s **Latest** use the newest publication timestamp observed during discovery. **Latest saved** tracks library saves separately. Hover for the exact time. A quiet account can have an old post and a fresh live check. **Post freshness** shows whether recent posting activity looks unusual, independently of review and save decisions.
- **Historical coverage** shows backfill or archive progress and unverified dates. New sources monitor from now, even when an archive is requested at creation. Archive lookups and dated gap searches leave the live clock alone.

The live deadline uses the source override, priority interval, tier maximum or connector interval. Until the first check it runs from the start of monitoring. Older installations use the last completed polling window as the initial checkpoint. Hover over relative times for the exact date and time.

### X polling and FxTwitter reliability

The Overview and Network / polling status cards use the same live deadlines. The grace period for escalation uses each author's actual scheduled interval, including adaptive changes.

| Status | Trigger |
| --- | --- |
| Healthy | Live checks are within target. Ordinary 404, 5xx or transport retries can still be in progress. |
| Recovering | Some live checks are late, the provider is rate limited, or another polling problem needs attention. |
| Degraded | At least 20% of active authors are overdue by at least one additional polling interval each. |
| Stalled | At least 20% have outstanding work two full intervals past target, with no successful live check anywhere on the active watch list for twice the longer of each affected interval and the median active interval. |
| Blocked | A scheduler or credential error, or a retained intake failure with at least three consecutive failures, takes precedence. |

With an explicit hourly interval, an author is overdue after one hour and counts toward degradation at two hours. A uniformly hourly list can stall at three hours. A validated live timeline head is evidence of progress even if intake is still pending. Replaying a retained batch cannot establish a fresh provider success. A connector without active authors is paused.

Routine retries use neutral styling in Live polling and the activity chart. Select the request to inspect its error. An individual author that is a full interval overdue receives a separate warning even below the connector threshold. **Retry scheduled** gives the earliest retry time, including shared pacing when applicable.

**FxTwitter reliability** counts live timeline requests, including explicit retries and API errors inside HTTP 200. It excludes archive, thread and reply lookups. It compares the current hour plus 23 preceding hours with the previous seven days. The first 30 recent requests and 100 comparison requests establish the minimum sample. A drop of at least 15 percentage points shows elevated failures, and 40 points shows a possible outage. These labels never change coverage health. The service keeps only 192 hourly groups of counters per connector, pruned on new requests and excluded from display as they age out. The baseline builds from new requests after upgrade.

The card compares the latest 24 hourly request totals with the preceding daily average (up to seven days of available history). First-page and continuation failure rates count each timeline attempt, including a retry of the same cursor. New posts per successful page and page utilization count distinct newly discovered status IDs per validated page, including late discoveries in the overlap. Utilization divides these discoveries by all usable statuses returned, including older pages. Empty windows count only completed scans with no new discoveries. A retained intake retry adds no new page or request. These additional counters occupy at most 24 hourly groups and start when the new build first polls. A missing denominator hides that measure.

### Connector activity

Each connector group displays a network/polling status card above its intake totals card: last successful page (including empty pages), last attempt, latest safe recorded error and its time, and outstanding polling problems. Twitter aggregates all current author checkpoints, not only the last selected author, and displays active installation-wide provider cooldowns and overdue author counts. A bounded latest-failure diagnostic is retained in the existing connector accounting even after a later successful poll or service restart; the HTTP inspector also stores bounded JSON error previews for the owner. Older active failures without a recorded diagnostic show their existing error code and last attempt. This is recorded poll health, not an independent network probe. A successful page need not contain new posts. The status panel also reports the longest current consecutive failure streak (excluding routine X retries) and a rolling-day chart of successful and failed discovery fetches, plus the separate count of poll failures (including validation and admission failures). The 24 hourly columns are aggregated from at most 288 five-minute counters in existing runtime accounting; the rolling boundary has five-minute resolution. Explicit adapter retries count separately; internal transport subrequests, deferred polls, unknown interrupted requests and source/thread/media acquisition are not counted. Tracking starts with the first recorded outcome after upgrading; earlier history is unknown. Counters expire from the rolling window automatically and are pruned on the next recorded outcome. The current rolling-hour slot is selected by default. Click or use the keyboard to select a historical column and inspect grouped error/author pairs, request and poll occurrence counts, and the last occurrence in the inline detail area. No hover tooltip is required; selection survives status updates. Idle status changes do not unnecessarily replace the controls. Explicit request retries and failed polls remain separate outcomes; a retry that eventually succeeds still appears as a request failure. Up to 256 recent distinct five-minute diagnostic groups are retained; exact aggregate counts are never truncated, and the detail view reports missing historical or capped details explicitly. No new tables or provider calls for monitoring.

**Overview** shows collection reliability, scheduler status and the admission classifier. Choose a provider to configure it or work with its sources. The source finder accepts a name, alias, handle or URL. To filter a watch list, try `connector:youtube status:failed` and press Enter. Supported statuses are `failed`, `paused` and `pending`.

- **Sources** shows monitoring state, recent successes, next polls and intake. Click a heading to sort descending, ascending, then back to the selected list order. Descending X tiers are High, Standard, Low. Shift-click to add another sort column. Use **Columns** to choose fields and widths. Select sources for bulk pause, resume and X tier changes. Check the resulting status for changes queued behind a running poll.
- **Telemetry** keeps provider health, activity charts, response diagnostics, live and recent polling and collection intake together. Three consecutive unresolved failures on an enabled source accent the health card. Transient warnings remain visible. You can inspect telemetry while editing a source and return to the draft.
- **Source details** shows full cards for watched accounts, channels or feeds. Select a name in the table or source finder to inspect one source in a dialog. Press Esc, click outside or use the close button to return to the same view. Closing the dialog preserves an open edit. Reopen the source to resume or cancel it. Details include coverage dates, page and window outcomes, intake and admission statistics, and provider-specific queues and archival controls.

The recurring due check compares the provider gate against the same clock sample, so an idle pacing gate cannot starve automatic polls. The collection reliability panel presents a single intake count row containing discovered item revisions, original intake dispositions and any items awaiting intake, without repeating the sum of settled outcomes as a separate metric. Awaiting intake is not awaiting staging review. A service-local scheduler heartbeat reports actual recurring check starts/completions and failures independently of provider health; checks older than 60 seconds are delayed (the shared writer may be busy), not proof of a dead service. The request chart includes sampled mean/maximum transport latency; pre-upgrade durations remain unknown. Each source shows the last completed window boundary separately from the live check and the newest publication date. No completed window or pre-upgrade discovery timestamp is inferred. Collection reliability counts durable discovered item revisions as settled ledger entries plus the unsettled portions of all frozen pages, excluding replays; deliberate suppression or duplicate detection is a settled disposition, not a lost post. Discovery that fails before the batch is frozen is represented as a polling error, not a fabricated item count.

The single acceptance rate is accepted / discovered item revisions, including pending intake and reviews, duplicates and suppression in the denominator. The numerator includes directly saved, subsequently promoted and delivery-admitted revisions, excluding duplicates and suppressed items. Accepted is the sum of three disjoint categories: saved only, saved and forwarded, and forwarded only. Forwarded means durable delivery admission or explicit/automatic forwarding authorization on a saved version, not consumer acknowledgment; subscription filters and expiry can still prevent delivery. A later archival decision for a linked forwarded candidate moves it into saved and forwarded without increasing accepted. Use the connector ledger, review receipts, delivery intake and accepted-version lineage, without a separate review sample. No extra event per subscriber is counted. Historical routing details cannot be reconstructed where underlying provenance has been permanently deleted; count known archival outcomes without inventing a forwarding history. New Twitter request IDs preserve canonical author attribution; where attribution is incomplete, show a lower bound rather than an invented exact rate. Connector totals remain lifetime counts; author totals cover current watch membership. Unaccepted item revisions may be discarded, awaiting review, set aside or automatically evicted; count these from the same ledger and display only nonzero counts, not a second percentage. Historical review cohorts are read only for missing author attribution; new items need no cohort writes. Replays do not inflate counts. No schema migration, additional provider requests or new tables.

In Source details each watched X author has a monitoring card. Archive only and Forward only filter by effective archival and delivery policy (not historical outcomes). Added-order sorting uses the persisted start of the current watch membership in either direction, independently of polling history; paused authors retain their separate group. Per-author window, completed-page, activity estimate, error, next poll and current frozen-batch progress come from its independent checkpoint. Resolve each author’s effective policy from the latest collection and connector defaults, retaining null inherited fields rather than materializing them. Configuration changes refresh author cards and open draft inheritance labels. When a polling interval changes, recalculate healthy completed authors’ next deadlines in both directions; preserve explicit overrides, pagination, retry and unrelated allocated pacing. Intake outcomes are counted atomically with the existing durable connector item ledger, including explicit pending-batch disposal; replay does not increment lifetime totals. Intake from removed author memberships remains in the watch-list aggregate, separately from current author totals. No connector migration, consolidation or legacy state conversion is supported. Later staging approvals/discards do not change the original intake disposition.

Author Edit and Add author open an inline form with one watched-account fieldset, without an intermediate provider-settings border or heading; unsaved values survive periodic status refresh, and cancellation performs no write. New authors are enabled by default, subject to the connector's pause state. Use Pause author or Resume author on the card, or select multiple sources in the table. Editing an author preserves the pause state. Poll now can explicitly select even a paused author; it still respects the shared provider gate and cannot displace another author's frozen pending batch. Regular recurring polls continue to respect individual pause settings. The compact Library sidebar count is unique active accepted sources; Staging counts inbox candidates, excluding Set aside. Both are owner-only collection-scoped read snapshots and update during dashboard use.

The collection-level Pause control remains available during automatic polling. Pausing fences all active leases and preserves the frozen batch and settled items. Configuration edits, including watch-list additions, removals and individual author pause/resume, are accepted immediately during discovery or admission. Pure watch-list additions that leave every existing author and shared setting unchanged apply immediately, even during an active lease or retained frozen batch. New authors have their own creation cutoff and are due immediately, subject to the shared lease and provider pacing; all existing author checkpoints and the active lease's original configuration binding remain intact. Other edits persist at most one bounded desired definition in existing connector runtime accounting; subsequent edits use its revision and replace it, not the active definition. Apply these other edits after the active poll and all retained pages settle, preserving current checkpoints and in-flight policy. The dashboard marks each source with a retained batch. Recover queued edits after restart, including for paused connectors. Status distinguishes the active definition/revision from pending_configuration (definition/revision); edit with the pending revision if present, and use the active revision for poll/control. Connector policy overrides are optional: the editor initially hides them when all settings inherit collection defaults and no connector guidance is configured. Duplicate polling still respects active work. A paused connector can use Run once to settle retained inputs. Deletion can fence active work without waiting for a retained batch. Changing reply discovery within an existing open window remains prohibited. Intentional lease cancellation does not count as a scheduler failure.

Staging displays the focal Twitter reply and its verified immediate replied-to post rather than rendering the full acquired chain. Same-page parents may be retained as observation-only evidence without changing focal revision identity or admitting the parent. Existing prepared packets reuse their verified response artifacts. If absent, the active review page queues one bounded single-status lookup via the existing service I/O lane, with collection/revision fencing and no media, thread traversal, archival or classifier invocation. Live context is labeled and cached in the browser; missing or unavailable parents leave a source link and do not block review. The prepared preview remains downloadable. With **Include thread** enabled, Docsrc fetches the available conversation when an owner or the classifier approves a reply for Save or Forward. It reuses the tweet grabber and keeps the approved reply as the document’s identity and focal text. The immediate-parent preview can still use an exact status lookup. An unavailable thread leaves the verified reply and any available context, with partial coverage. Turning off **Include thread** keeps the focal-only capture.

The dashboard separates individually paused X authors into a collapsed **Paused authors** group beneath **Monitored authors**. Connector pause/resume is independent of author enablement: resuming the connector does not enable paused authors. Frozen pending work and queued configuration changes retain their established semantics.

The admission assessment display uses directional percentages: a positive label shows its confidence, a negative label shows the complement of its confidence, and uncertain labels remain explicitly uncertain. These are display-only, not calibrated probabilities or a change to the stored categorical judgments, thresholds, or automatic admission decisions.

### Linked articles from X posts

The X author setting `download_articles` defaults to false. Enable **Automatically download linked articles** only for authors whose links you trust. It applies to new monitored posts and replies, including initial polling backfill. Enabling it does not scan the existing Library or start historical archival. Automatic discovery uses the monitored author's own post text, excluding embedded quotes and other conversation participants. Each eligible URL is handled independently after the page's tweet decisions. An unavailable article leaves the tweet intact. Retry from its card.

The server contacts external sites directly with the bounded public website fetcher. Sites and shorteners can observe those requests. No browser cookies are used. Docsrc checks each redirect, including short links such as `t.co`, and uses the final website URL as the document identity within the collection. It skips specialized provider URLs, known social and advertising hosts, direct media and unsafe URLs. Detection uses HTTP(S) URLs present in captured text. A shortened display label without a URL cannot establish a destination. A readable website may still be a page other than an article.

Automatic downloads and **Download article** from Staging evaluate the acquired body independently. The monitored source supplies the automatic rubric. Manual staging uses collection defaults. Review rules still apply. Archive-all becomes selective for linked content, so an untrusted destination never inherits unconditional automatic Save. Linked articles do not initiate automatic forwarding. A relevant article can enter the Library even if its tweet is filtered. An uncertain result or unavailable classifier leaves the article in Staging for review. An explicit Library download saves directly.

Each article has its own lifecycle. **Referenced by** opens a saved tweet or its staged or filtered candidate. In the dashboard an ordinary click on a resolved link opens the local article. The external action, exported Markdown and source bytes retain their original URLs. Promotion updates the local destination. Deleting one record removes its relationships without deleting the other record. Existing deletion protections still apply.

### X Articles

The connector reads the article attached to the focal post. When a timeline
entry only includes an X Article link, Docsrc looks up the same status through
FxTwitter and verifies the article ID. The document keeps the original status
identity. Its title, text and available image references come from the article.
Media settings and download limits apply, and article links are preserved.
Classification uses the body when it fits the configured evidence limit.

When a post quotes an X Article, Docsrc includes the title, body, links and
available images inside the attributed quote. A link-only quote triggers a
lookup of the quoted status. Docsrc checks the status, author, publication
time and article ID before using the response. If the body cannot be verified,
the saved thread keeps the article link and an explicit warning. The original
post remains the document identity. The usual tweet media policy applies.

Staging offers **Save**, **Forward** and **Save & forward** when it has the verified
article body. These actions prepare the document from the retained text. If the
body is unavailable, **Acquire X Article** retries retrieval. Live polling can
continue past that item. Historical archival reports the unavailable article and
can resume at that item. For an already saved teaser, run
`doc add --reprocess <status-url>` to acquire a fresh version of the same status.

### Focal post type and author filters
The v23 registry stores verified native X post/reply type on the connector receipt. The existing offline migration recovers it from typed receipt IDs, retained exact audit or staged focal records, and retained native responses linked to accepted/transient versions. The migration reports unavailable types; where evidence has been purged the post/reply breakdown explicitly reports coverage without inventing a type. All original intake bindings, corpus and delivery receipts remain unchanged. Exact verified overlap observations may enrich a still-untyped receipt. Author filtering uses resolved decisions only (default minimum ten; high signal ≥60% accepted, high noise ≤20% accepted, with set-aside and discard counted as non-acceptance). Configure these three thresholds in global Settings (installation-scoped browser preferences, shared across connectors and collections). Sort authors by the displayed accepted/discovered rate, highest or lowest first; authors without discoveries remain last and paused authors remain grouped separately. Behind coverage means enabled connector/author with established post coverage and a lag above twice the current poll interval or 15 minutes, whichever is greater. A successfully completed but empty poll still advances the scheduler checkpoint. The author card displays “No posts discovered” rather than a green coverage age, and No coverage yet matches authors without completed windows or discovered posts (paused authors stay in the collapsed paused group). Network window lag and overdue polling remain based on actual checkpoints. Tier filters count all matching authors, including separately listed paused authors.

### YouTube channel monitoring

Configure a `youtube` connector in the dashboard or with the existing connector JSON configuration command. The watch list accepts ordinary YouTube channel URLs (including handle, ID-based and legacy channel URLs) or stable channel IDs (`UC…`). On configuration the backend strips channel tabs, query parameters and fragments, resolves aliases once through metadata-only yt-dlp, and stores the immutable channel ID. No API key or media download is required. ID-based inputs need no lookup. X profile URLs likewise discard recognized profile tabs, queries and fragments. It shares the independent watch-list scheduler, frozen batch, admission, and checkpoint mechanisms with X. The default adaptive interval is 1–24 hours; inactive sources trend toward the maximum. Set fixed per-channel overrides within the bounds, or disable adaptive polling for the configured maximum interval. Channels can be paused, prioritized, added and removed independently. No API key or new database table is required.

Example settings (inside a connector definition with `kind: "youtube"`):

```json
{
  "initial_mode": "from_now",
  "admission_default": "auto_save",
  "settings": {
    "language": "en",
    "caption_delay_seconds": 108000,
    "min_interval_seconds": 3600,
    "max_interval_seconds": 86400,
    "channels": [
      {"channel_id": "UCaaaaaaaaaaaaaaaaaaaaaa", "poll_interval_seconds": 3600},
      {"channel_id": "UCbbbbbbbbbbbbbbbbbbbbbb", "initial_mode": "available", "backfill_uploads": 15, "language": "de"}
    ]
  }
}
```

`from_now` starts at membership creation. For a new channel, choose Backfill and an upload count (1–15), represented by `initial_mode: "available"` with `backfill_uploads`. Select the newest available uploads by verified publication time on the initial poll, regardless of age; then monitor new uploads. YouTube's Atom feed typically exposes only 15 uploads, not full history. Previously saved day-based backfills and available-window memberships without a count retain their original behavior and checkpoints. Initial collection is fixed for an existing membership; remove and re-add to begin a new initial backfill. Connector settings contains shared defaults, and each channel is added or edited inline below the connector network and collection sections. The dashboard warns when successive full windows have no overlap; shorter windows, deletions and changes between polls can still hide uploads. An upload becomes eligible for first retrieval 30 hours after its verified publication timestamp by default (configurable from 0 to 168 hours); older uploads are immediately eligible even if discovered late. Subsequent caption/replay retries use independent exponential delays of 1, 2, 4, 8, 16 and then 24 hours, without repeating the initial offset. Existing first-retry entries written by older builds become eligible no later than one hour after their recorded first attempt; later attempts retain their stored time. Automatic retrieval still occurs on an eligible channel poll. The dashboard shows the retained upload titles, waiting reasons, and earliest eligible retrieval times. Delayed feed entries are retained in the bounded channel checkpoint even when they leave the feed window. The frozen feed record binds each discovery to the video and channel IDs. Already observed IDs are retained in a bounded checkpoint; native YouTube source identity and existing acquisition caching also prevent duplicate archival. Classification uses the frozen feed title and description, not prospective transcript contents. Use auto-save to retrieve captions without review. The existing YouTube acquisition path selects and preserves available creator or automatic captions and normalized text. Only regular uploads and completed livestream replays are eligible: native metadata must confirm a finished video before any caption retrieval. Audio fallback is never enabled. In automatic archival, recent videos missing captions are deferred for up to three additional days and not-yet-finished broadcasts for up to seven days, without blocking other uploads or channels. Unresolved items become failed staging candidates for explicit retry. Other retrieval failures retain the existing frozen-batch retry behavior. A missing/unknown live status is incomplete metadata, not evidence of a replay still processing. yt-dlp may return partial metadata with a successful exit and a sign-in/bot-verification warning; distinguish that as an authentication-required poll error, retain the frozen batch, and never present it as a caption/replay wait.

#### YouTube retrieval limits

yt-dlp's per-video metadata has a 32 MiB output limit. On a server that needs larger video metadata, set `DOCSRC_YOUTUBE_METADATA_MAX_MIB` to a positive whole number of MiB in the service environment and restart Docsrc. Caption retrieval uses its separate 8 MiB budget. If retrieval reaches either limit, the polling error identifies the video, step, limit, and next action. Use **Poll now** to retry the retained batch after adjusting the service setting.

#### Optional authenticated YouTube caption retrieval

Without a cookie file, requests are public-only. If YouTube blocks public access, the installation owner may opt in to using an authorized YouTube session for monitored public uploads. Export a YouTube-only Netscape-format cookie file using the [yt-dlp YouTube cookie guidance](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies). Do not export cookies for unrelated sites. Upload or paste the file (up to 1 MiB) in **Settings → Credentials → Add YouTube cookies**. Alternatively, save it as `cookies/youtube.com/youtube.com.cookie` inside the selected installation state, owned by the service user, with mode 0600 and no symlink (both directories mode 0700). For example, with the Linux default installation:

```sh
cd "${XDG_STATE_HOME:-$HOME/.local/state}/docsrc"
(umask 077; mkdir -p cookies/youtube.com; touch cookies/youtube.com/youtube.com.cookie)
chmod 700 cookies cookies/youtube.com
chmod 600 cookies/youtube.com/youtube.com.cookie
# Save the YouTube-only Netscape-format credentials to this file locally.
```

Alternatively, the optional `DOCSRC_YOUTUBE_COOKIES_FILE` service environment variable overrides the default with an absolute file path; an explicitly empty value disables cookie lookup. Existing files are not moved automatically. The configured file is read on each completed-upload acquisition (bounded to 1 MiB). Only YouTube-domain cookies may be supplied. yt-dlp receives a temporary private copy, not the original. No cookie contents or path are persisted in the registry, documents, connector exports, or dashboard. No ambient browser cookies, configuration, executable plugins or remote components are enabled. Both metadata and caption download must establish public availability; no private, members-only or paid content is requested as an archive. Manual URL acquisition, X, channel metadata, and audio retrieval remain unauthenticated. Refresh the file locally if the session expires or is rejected; YouTube can still deny authenticated requests. Remove the default cookie file to return to public-only mode, or explicitly set the override to an empty value and restart. A configured nonempty override must point to a valid file. Poll the existing channel again after configuring authentication; do not discard its retained batch or re-add the channel.

### Optional X video captions

Set a watched X account's `caption_language` (e.g. `"en"`), or leave it unset to disable caption retrieval. Choose media `"none"` for caption-only attachment retrieval. Docsrc reads WebVTT from the public caption playlist supplied for the focal attachment, with yt-dlp as a fallback for verified tweet and media IDs. Matching tracks and readable text are retained in the tweet packet. Caption retrieval covers the focal post's own videos. For a post wrapping one X broadcast, Docsrc checks the completed public replay playlist using the provider's broadcast card or current yt-dlp on the server. It ignores quoted posts and ambiguous broadcast links. The host setting `DOCSRC_X_BROADCAST_CAPTION_SEGMENTS` bounds playlist segments (default 2048, range 1–99999), subject to the 8 MiB caption budget and 180-second retrieval deadline. Longer tracks retain exact WebVTT segments together in a ZIP alongside the readable transcript. Missing or unverified tracks appear in caption provenance, and the post can still be saved. Captions are added during acquisition, after initial discovery classification. Enabling captions applies to future acquisitions.


## Reddit account monitoring

In **Connectors → New connector**, choose **Reddit accounts**. Enter a username
(`u/example_account` also works) or the HTTPS profile URL. Select **Posts**,
**Comments**, or **Posts and comments**. Accounts have independent schedules,
initial cutoffs and intake policies. From now uses the time you add the account.
Backfill opens a bounded 1–90 day discovery window. New connectors start paused.
Use **Poll now** to run one page or **Resume** to start recurring monitoring.

The experimental provider is [Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift/blob/master/api/README.md).
The adapter sends the watched username and time bounds to that public HTTPS API.
It uses the collection's ordinary admission workflow, which stages by default.
Only use it where your access and retention of the monitored public content are authorized.

The dashboard starts at a 15-minute polling interval. The default 48-hour overlap
rechecks for delayed results and edits without duplicating an already processed
revision. Page size and overlap are adjustable. Each successful page checkpoints
through the shared scheduler. A full page defers the final timestamp to the next
page so tied records travel together. If one timestamp fills the page, the poll
reports an error and retains its checkpoint. Increase **Reddit page size** and
**Max items per poll** when possible. Comments use a second request to verify the
associated posts, so allow at least two requests per poll when monitoring comments.
Provider rate limits pause further discovery until the reported reset or retry time.

Only focal text and canonical Reddit links are stored. Known deleted, removed or
restricted records are omitted. Comments whose posts are missing or cannot be
verified as non-NSFW in the archive are omitted. Coverage is provider-limited.
Archive data can lag or be incomplete and cannot verify present-day visibility on
Reddit. This connector has no separate historical archival job or automatic
deletion reconciliation.

The same configuration can be passed to `doc connectors configure reddit.toml`.

~~~toml
kind = "reddit"
collection = "reference"
interval_seconds = 900
initial_mode = "from_now"
admission_default = "stage"

[settings]
overlap_hours = 48
page_size = 20

[[settings.accounts]]
author_url = "u/example_account"
content = "both"
~~~

## Monitored source directory

The dedicated Sources page organizes watched X and Reddit accounts, YouTube
channels, RSS/Atom feeds (including newsletters), and PubMed saved searches. Each
collection-owned identity has an editable name, type, aliases, categories,
monitoring reason and optional endpoints. Multiple category memberships
appear in their respective sections; totals count distinct source identities.
Set **Research priority** in **Sources → Edit** or in the connector’s source
settings. **High**, **Standard** (default) and **Experimental** apply to the
canonical source and all its endpoints.
Sources opens grouped by research priority. **Settings → Sources** can make
Category the default grouping. Click a priority label to show sources with
that priority, or a category label to open that category. Connectors and
document queues show the current priority when Docsrc has a verified source
binding.
Research priority is downstream metadata. Polling tiers, archival policy and
classifier thresholds are configured separately. New delivery events with a
verified binding include the source ID and research priority as documented in
[Consumer delivery](DELIVERY.md#wire-contract). A merge retains the
target's priority. A newly separated source starts at Standard.
Search offers existing name, alias, account and category autocomplete. Select a category in the Sources table to open the matching group in Details. This clears the text, priority and platform filters and keeps the selected monitoring status. **All sources** is the default. Removing an account or deleting a connector leaves its source entry and historical endpoint links visible as **No longer monitored**. **Configured** narrows the view to currently configured endpoints. Historical mappings preserve document attribution and let a re-added endpoint reuse its source.

Click a source name in **Table** to open its details in a floating panel.
Choose **Library** to see documents from all linked endpoints, including
alternate X handles. The filter follows the source identity even when a
directory search shows only one endpoint. Additional Library filters narrow
the combined results.
In **Edit**, click category chips to assign or remove them. Enter a new label
above the chips to add it to the selection, then save.

**From library** lists indexed bylines for the current collection and their
saved document counts. It shows an X profile link where the library has
verified post identity evidence. **Add to Sources** reuses an existing source
only through an exact verified profile or an earlier explicit byline link.
Rows marked **Byline only** group documents by their indexed byline and carry
no account attribution. Adding any of these rows leaves monitoring off.

Use **Delete source** from a source’s details to remove an inactive directory entry. Docsrc checks for configured or pending endpoints and associated saved or withdrawn documents before allowing deletion. The dashboard uses the configured Undo window and checks the source again when the deletion takes effect.

Sources and Connectors receive the last known platform names with their initial
response. SQLite stores these names by collection, platform and endpoint, separately
from the shared source name, aliases and monitoring reason. The service fills in
generated source labels from existing profiles at startup and as names arrive.
For linked endpoints the earliest inserted endpoint with a known name wins.
An earlier endpoint can take precedence once its name becomes available. The
registry uses surviving insertion order because it has no creation timestamps
for these links. Distinct custom names remain in place. A changed source name
advances its edit revision without changing account identity or poll checkpoints.

Sources, the connector finder, global navigation and the Library and Staging
`source:` filters recognize the source name, aliases, linked handles and platform
names. For example, `source:@example` and `source:"Example Writer"` select the
same source when the match is unique. Choose the specific source from the
suggestions if multiple sources share the same name.

YouTube URL resolution saves the verified channel title and handle when available.
The service backfills existing channels and raw UC IDs in the background, including
paused channels. It refreshes public metadata after 24 hours and retries failed
lookups after 15 minutes while running. A failed lookup keeps the last good name.
Until a title is available, the dashboard uses the verified handle or, as a last
resort, the configured ID. Verified YouTube feeds can also supply the channel title.

X backfill runs without a dashboard visit. For each missing name it checks
the collection's active saved tweets, retained classification previews and
staged timeline records for the exact account. Only unresolved public accounts
are queued for an FxTwitter profile lookup. Failed requests retry after 15
minutes and log a safe reason. Regular timeline polls refresh names using the
newest matching original post or reply. Older pages can fill gaps only.
RSS, Atom and Substack publication titles come from normal feed polling, including
empty feeds. Until then the configured handle or feed label remains visible.
Descriptions, counts and same-site raster favicons use a bounded in-memory cache.
These optional lookups run separately from connector polling.

Double-click a category heading (or press F2) to rename it across all members,
including removed or filtered sources; existing category-name collisions are
rejected rather than silently merging categories. Source tags are separate
from document tags and semantic topics.

Existing endpoints and their monitoring reasons are seeded during the
explicit offline registry upgrade. A new connector endpoint can select an
existing identity and inherits the reason. Directory assignments are reserved
when the configuration is accepted; additions waiting for a polling checkpoint
are explicitly pending, never displayed as actively monitored. Removed
endpoints retain their identity and reason for future re-addition. No
external name lookup or automatic grouping by similar names occurs.

The monitoring reason is canonical on the source, not on individual
connectors. Connector edit forms project it along with a source revision;
changes are immediate prospective source edits, even if other connector
settings are queued. The scheduler freezes the reason at lease reservation
and preserves all existing frozen batches and classifier judgments. Explicit
staged classification uses the current shared reason. Feed authors can still
have separate rubric criteria. Connector exports omit installation-specific
source selections; full collection transfer preserves source IDs and mappings.

The owner may merge two explicit identities, preserving the target name and
ID and combining endpoints, aliases, categories and distinct monitoring
reasons. The migration also combines distinct reasons on already merged
identities. If the combined reason exceeds 2,048 characters, the operation
fails without changing state; explicitly reconcile the reasons first. A
separated endpoint gets a new identity with copied categories and reason.
No editing or grouping operation changes connector polling policies,
checkpoints, document author projections, saved content or consumer state.
Source aliases are not attribution evidence. **Library** and **Staging**
quick actions filter by the directory ID, following merged endpoints using
verified tweet handles, retained connector intake lineage and exact known
non-tweet author names/aliases that are unambiguous within the directory. Staging tabs (including classifier audit)
retain the filter, and it can be cleared independently of other search
criteria. Historical material without retained attribution or matching
metadata is not inferred; exact non-tweet name matches are search results,
not proof of identity. No stored document authors are rewritten.

Owner CLI (use IDs and revision tokens from `doc sources list`):
- `doc sources edit ID --revision N --name NAME --kind person --category CATEGORY --monitoring-reason REASON`
  (repeat aliases/categories; omitted lists are cleared; omitted reason is preserved).
- `doc sources rename-category OLD NEW --revision DIGEST` (the category revision from the listing).
- `doc sources merge TARGET_ID OTHER_ID --target-revision N --other-revision M`.
- `doc sources separate ID --revision N twitter https://x.com/HANDLE` (exact endpoint locator).
- `doc sources delete ID --revision N --confirm ID` removes an inactive source with no associated saved documents.

### Historical archival (Substack and X / Twitter)

When adding an X author or a Substack publication, leave **Start historical archival** unchecked for live monitoring alone. Select it to queue a separate historical job with the new source. Live polling starts on its own schedule as soon as the connector is enabled. In Firefox, adding an author starts live monitoring only.

On an existing source card, open **Historical archival**. Choose **Archive history** for Substack or **Archive options → Archive history** for X. Both use the same controls as source creation.

- **Archive scope** offers the entire available history or **Back to a date**, inclusive from midnight in your browser’s time zone. Provider history can end before your target.
- **Archive method → Dated search · TwexAPI** is the default on X with a configured key. Full history reuses a known creation date. If missing, Docsrc checks up to three saved timeline records for this monitored author, then tries FxTwitter if necessary. A modern X account ID can supply an estimated creation date, labeled on the timeline. If the job pauses for a missing date, choose **Edit archive → Archive scope → Back to a date**, save, then **Resume archive**. Use a date at or before the saved position and current search window.
- Each search covers up to one day. TwexAPI receives `-filter:retweets` unless the author has **Include reposts** enabled. Search may miss posts. The card shows the current day, the last settled date, result count and estimated credits. There is no lifetime page limit. An older job paused at its former limit can continue from its saved cursor with **Resume archive**.
- **Timeline pagination** remains available and is the default without a TwexAPI key. Choose **Archive timeline backend → TwexAPI with FxTwitter fallback** and **Archive post/thread lookup backend → FxTwitter first** to try free lookups first. TwexAPI-first lookups also support page buffering. Both archive methods allow separate lookup settings. For free live monitoring, set the author’s **Timeline backend** to **FxTwitter**. Live polling and archive discovery can run concurrently even for the same author. Intake remains serialized.
- To switch an existing timeline job, choose **Pause archive** if running, then **Edit archive… → Archive method → Dated search · TwexAPI → Save archive changes → Resume archive**. A timeline that ran out of pages with a known position offers **Continue with dated search…**. The same job drains retained items and buffered pages first. Search starts at the last processed second or inherited archive position and reuses compatible completed ranges. The boundary second can overlap. Known posts are deduplicated before lookup. Both profile cursors remain parked. A dated search cannot generate a new profile cursor, so returning to timeline pagination requires a separate scan and can repeat paid requests.
- **Archive only** is the default. It saves locally without classification or delivery. **Apply normal source processing** uses source rules, including possible classification, staging and forwarding. X respects the source’s reply setting in this mode. The processing choice stays fixed for this job.
- **Edit archive** extends a scan to an earlier date or all available history. Pause dated search before extending it. **Extend archive** saves an earlier cutoff for a completed scan that reached its previous cutoff. The extension stays paused until you choose **Resume archive**, which continues at the saved boundary.

**Automatic · Archive everything** saves directly to the Library, even when
Staging is full. This also applies within the normal processing dates of a
converted backfill. Items already fetched keep their original processing rules.
Changing classifier settings does not send queued Archive everything posts to
review. Manual approval still sends them to the Inbox.

When an explicit **Archive only** run takes over a pending X backfill, the
remaining posts go directly to the Library. Live monitoring continues from
the handoff time. A backfill converted without an explicit processing choice
keeps its original date-based processing rules.

**One-time repair for an older X archive.** If a full archive inherited
a normal processing interval and the entire remaining run should be **Archive
only**, stop the service and back up the installation and Library together.
From the updated checkout, preview the affected author with
`uv run --locked python tools/repair_x_archive.py --collection ID --author https://x.com/HANDLE`.
Use the collection ID from `doc collections list`. Check the interval and
the post IDs under `save_to_library`. Repeat with `--apply DIGEST` using
the returned `apply_digest` to make the change, then restart the service.

The repair preserves the live cutoff, provider cursors and buffered post
evidence. It uses local Save without forwarding for untouched first-time
captures sent to review by a classifier settings change under Automatic,
Archive everything and delivery disabled. Other reviews remain in place.
The original intake counts remain historical. Check pending review and
Staging capacity for the current totals. If interrupted, finish any pending
promotion in Operations and preview again. A completed repair returns no
apply digest. Skip this procedure for intentional date-based processing.

Live polling skips classification for posts already saved by a historical
archive with the same verified focal record. When the archive saves a post
already waiting in Staging, it releases the redundant connector candidate and
its private storage. Separate evidence, manual submissions, owner reviews and
pending deliveries remain protected.

If a page may require review, Set aside or a delivery copy, a full Staging
queue holds that archive or date recovery. The source card shows **Staging
full**, the limit reached, retained item counts and a **Space recheck** timer.
The scheduler checks locally every 30 seconds and resumes from the retained
item when space is available. The archive keeps its cursor and buffered pages.
It cannot evict other candidates to make room, even under the oldest-first
policy. **Archive only** and live polling keep their usual behavior.

On X, **Pages** counts timeline pages, including pages with no eligible posts.
The latest page summary shows its fingerprint, dates, estimated credits and
how many posts were selected before checking for existing saves. Pages with
only reposts or posts outside the archive dates can advance pagination while
**Oldest processed** stays empty.

The card shows separate live and archive progress. **Telemetry → Overview** combines the ladders. Pausing live monitoring for a source leaves its archive running. Pausing the connector stops both. Cancelling an archive keeps accepted items. X archives also retain their checkpoint until replaced. **Skip failed post & resume** records an omission when a pending item cannot be recovered.

**Recover a gap on X.** Choose **Archive options → Date range · TwexAPI** on the author card for an outage, even when live polling uses FxTwitter. This needs a TwexAPI key in Settings → Credentials. Choose the last 24 hours, 7 or 30 days, the last successful TwexAPI poll, an outstanding gap when available, or custom dates. Custom dates include both calendar days in the browser's time zone through the time of the request. The server freezes the resulting interval with an exclusive upper bound. Set replies and reposts for this run. The source's thread and media settings still apply.

**Archive only** saves missing posts locally. **Apply normal source processing** opts into the source’s admission rules, which can classify, stage, filter or forward recovered posts. Search is billed even for known posts. Docsrc checks the intake ledger and accepted documents before requesting threads. The estimate uses 15 credits per search result and 5 per successful additional TwexAPI lookup. Failed or interrupted requests and provider billing adjustments can make actual charges differ.

Only one archive can run per source. If full history is running, choose **Pause archive**, then **Recover date range…**. Completing or cancelling recovery restores the paused full archive at its saved position. Choose **Resume archive** to continue. A paused recovery must be resumed or cancelled before starting another. Date searches use TwexAPI even if FxTwitter is selected for live polls. A failed search cannot silently fall back to an undated profile. Range discovery can run alongside polling. The two paths serialize intake for the same author, retain separate pagination and share provider limits. A completed range can retire overlapping unverified time when it includes the source's required replies and reposts and no failed post was skipped. This does not advance the live polling checkpoint or guarantee that X returned every post.

**Recovery history** retains the latest 20 completed or cancelled date ranges per author, including mode, filters, posting dates, counts and estimated credits. Adjust **Range recoveries retained per author** in connector settings (1–100). The dialog warns about overlap with completed runs. Paused jobs retain their own checkpoint until resumed or cancelled.

**Older X sources.** The service moves open initial backfills and outstanding historical retries into archival after retained pages settle. It keeps the provider positions, live gaps and normal processing for the original dates. An existing full archive keeps its original processing outside those dates. Past completed backfills can offer **Continue from saved position** when there is a compatible cursor. A page crossing the old cutoff may be read again. If no usable position exists, a new timeline scan can incur charges from the head. Use date recovery explicitly for selected gaps.

The [TwexAPI timeline](https://docs.twexapi.io/api-reference/all-tweets-replies-endpoints/get-all-tweets-replies-cursor-api-twitter-tweets-replies-page-post) accepts a screen name and cursor only. By default, Docsrc filters structured reposts and focal text beginning with `RT @handle:` before requesting threads or media. Reposts returned by a timeline read still count toward provider charges. To review older captures, open **Library → Documents → Filters → X reposts**, optionally narrow by author, then select the matching documents and review the existing deletion preview. The text rule may also match manually typed attributions. Quoted and thread text alone do not qualify.

Archive controls are available during live polling. Live and historical intake for a single source take turns. Once a live X page is retained and being processed, TwexAPI can fetch archive pages for that author while FxTwitter handles live threads. A live worker waiting for FxTwitter can leave a TwexAPI request slot free even at concurrency one. When all poll workers are occupied, the listing worker can use that idle slot for any eligible archive, including another author, without waiting behind queued polls. The provider’s request limits, cooldowns and archive allocation still apply. A stalled live batch without an active worker does not trigger this lookahead. The connector's Pause control also works during a manually started poll.

Successful historical saves contribute to **Discovered**, **Saved directly**, and **Accepted** in Collection reliability and to intake activity at the time they were collected. The **Historical archival** section reports progress for the current job. Live polling windows continue to report their own activity. A running archive resumes from its saved checkpoint when the service restarts with the same installation.

Open an error from **Live polling**, **Recent polls**, the activity chart or a source card. **Operations → Connector errors** also lists recent HTTP responses and unresolved archive failures. The inspector shows the failed step and available HTTP metadata. For FxTwitter it distinguishes a failed HTTP request from an API error inside HTTP 200, identifies the route and timeline page type, and shows a provider message when available. A status alone cannot establish the upstream cause. Substack listings include the page and access mode.

The poll timeline links to the existing owner-only HTTP record. The service keeps at most 256 HTTP records per connector for up to 24 hours. An unresolved archive failure remains visible after its response expires. Error previews are limited to 16 KiB each, with request secrets, cursors and credential fields redacted. The inspector supports JSON and plain-text FxTwitter errors. It reports when the body is empty, too large or unsuitable for preview. No additional provider request is made when opening a failure.

- Live polling takes the first slot. When both queues stay busy, each backend uses its archive share to give history regular turns. FxTwitter caps contested archive turns at 10% so nine live requests earn one historical request at the default allocation. For other providers, at 25% it takes three live requests. At 50% and above the queues alternate while both are ready. Higher shares still raise the hourly archive allowance. An earned turn cannot override provider pacing, cooldowns, hourly limits or a busy source. If history is blocked, other eligible live work continues. The default historical share allocates 12 requests/hour for Substack (10%) and 3,600 for FxTwitter (50%). TwexAPI has a separate plan-based cutoff and 10% historical share. Each archive listing, public preview verification and subscriber-body request consumes one reservation, including failed attempts. Request counts and spacing survive restarts. Live requests can continue after history exhausts its share until the combined hourly limit is reached. Substack archive listing requests use the provider’s default page size. Docsrc keeps the remaining rows from each page until the configured item budget allows processing them. A zero share suspends historical network requests. HTTP 429 (including FxTwitter's embedded JSON rate-limit response) applies a shared cooldown to both lanes. Transient archive failures retry with bounded backoff independently of the live interval; quota edits preserve attempts, update spacing and re-evaluate quota-dependent retries.
- Listing uses the publication's unofficial archive API, with the scoped session only when Subscriber retrieval is enabled; article retrieval uses the existing same-publication validation, byte/item/time limits and subscriber cookie rules. Only full-body-corroborated articles are admitted, with truthful partial coverage. Enable Subscriber retrieval for gated posts; otherwise those entries are skipped, not saved as previews. An invalid or unverified subscriber response pauses the job; update the cookie or check the browser, then resume. No separate credentials or cookie configuration.
- Substack pagination follows the cursor returned by the archive API. Earlier page limits are ignored. Resume a paused archive to continue from the saved cursor. If the archive pauses because pagination stops advancing or the checkpoint is from the older offset API, cancel the job and start **Archive history** again. The new job reuses verified articles already in the library. Completion means the archive traversed the provider’s available article listing.
- Archive-only imports use the normal local Save path without admission classification, staging or downstream offers (including later subscription backfill). Matching existing saved RSS previews are upgraded via verified publication URL and feed-record evidence. Verified previously acquired article bodies are reused, not downgraded. Existing clips with unrelated identities are not merged automatically. Verified archived article aliases appear in the publication’s Library source filter even without a live receipt. Unchanged articles are not re-delivered merely because a public preview changes; verified body and provider-metadata revisions can enter normal live monitoring after checking their native ID. Public-only Substack RSS revalidates changed previously acquired articles anonymously (within the live request budget); gated responses are skipped without cookies or replacing the saved full body. Existing staged material is not silently consumed. No delivery already offered by live monitoring is retracted.
- The offline registry v28 upgrade adds archival job and quota tables without modifying the existing live cursor or corpus. No further migration is needed for X history. Generic RSS and YouTube do not expose historical archive actions until their historical adapters are implemented.

Deleting a saved document also removes matching pending historical article metadata or focal tweet evidence, even from a paused archive. A failure attached to the removed pending item is cleared so the next item cannot be skipped by mistake. The saved count reflects completed Save receipts; repeated provider listing occurrences of already accepted content count as existing, never as another Save.

**X / Twitter:** Available public author timelines are traversed backwards through the provider's opaque cursor, anchored at job start. Historical discovery includes the author's own replies regardless of their live Replies setting; third-party replies are not enumerated. The current thread, media and caption options govern acquisition, including on resume. If FxTwitter cannot retrieve thread context but the exact focal timeline record was verified, the archive saves that record and reports the limited capture count rather than stopping the whole job. Native status IDs already accepted in the collection are reused without rewriting richer versions. Archive pagination continues to the target or the end of available history. Request pacing, credit limits and stalled-cursor checks still apply.

- FxTwitter timeline pages retain the shared discovery gap (15 seconds by default). Individual thread and status requests use the faster backend rate. The local two-per-second ceiling is conservative relative to the [published v2 limit](https://docs.fxembed.com/api/introduction/#rate-limiting). Legacy endpoints may have different restrictions. While live polling is idle, history can borrow elapsed, unused live request slots from the current hour. History leaves room for scheduled live polls. Listing, thread, fallback and scheduled live API attempts all count, and the same cooldown applies across authors, collections and both lanes.
- The archive card shows the current wait reason, such as a live poll, request spacing, provider cooldown, or an hourly limit. The next check is shown when the scheduler can calculate a time.
- Checkpoints retain bounded verified per-status timeline evidence and exact API responses for up to four pending posts. They survive restart and are discarded on cancellation. Deletion removes suppressed focal posts. Rendering reuses the shared tweet producer, not a second extraction pipeline. CDN downloads and optional video captions use their existing separate acquisition limits; explicit manual retrievals outside the scheduler do not spend scheduled quota.
- Completion means the provider's exposed timeline was traversed, not that X's entire corpus or all threads were available. Invalid, stalled or identity-mismatched responses pause the job without advancing the cursor.
