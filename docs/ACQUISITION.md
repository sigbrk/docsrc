# Acquisition profiles and batch ingestion

Normative functional specification for Docsrc. See [design](DESIGN.md) and [connector contract](CONNECTORS.md).

## 1. One command; intelligent dispatch

Save and Stage accept one or more explicitly selected URLs, local files or directories. URL dispatch recognizes provider identity before falling back to generic web retrieval. File dispatch checks supported format, extension and content; do not trust a suffix or HTTP Content-Type alone. Default profile is auto. Explicit profiles resolve semantic ambiguity (e.g. a PDF book vs article, an image of a tweet vs generic image, or an audio track inside a video container). Bookmark is an explicit no-retrieval mode. Failed recognition or retrieval is a truthful unsupported, partial, staged or failed result, never an empty successful document.

Illustrative CLI:

~~~sh
doc add https://www.youtube.com/watch?v=VIDEO_ID
doc add https://x.com/author/status/STATUS_ID
doc add article.pdf
doc add book.epub
doc add ./books --profile book
doc add ./screenshots --profile tweet-screenshot
doc add ./clippings --profile clipping
doc add recording.m4a --profile audio
doc add lecture.mp4 --profile video
doc add lecture.vtt
doc add URL --bookmark
doc --destination prod add URL
~~~

All use the shared intake and persistence commands. Profiles are registered acquisition adapters, not independent save implementations. Choose meaningful option names consistently rather than require separate CLI command families for each format. A request contains its profile and validated options; the same contract is available through CLI, HTTP, dashboard and trusted internal adapters.

## 2. Required acquisition capabilities

The following are product requirements for local acquisition and processing on the service host. URL submissions can use the applicable server-side profiles. MVP HTTP file submission supports one image (JPEG, PNG, or another supported image format) per request, with screenshot, clipping or generic image processing. Other remote file types and directory/batch upload are optional post-MVP extensions. Optional tool/model dependencies may be absent; expose their availability and explicit bounded failure rather than silently substituting a weaker profile.

| Profile | Inputs | Expected representation and evidence |
|---|---|---|
| Website/article | HTTP(S) article/newsletter/Substack, supplied browser snapshot or authorized HTML | Extract readable body, source URL, title, authors, dates and coverage; preserve exact acquired response and selected excerpt separately. |
| Tweet | X/Twitter status URL, authorized supplied post/thread | Canonical status identity, focal text, available thread context and media, author/time/provenance, origin link and exact available provider observations. |
| Tweet screenshot | One or many screenshots or directories; PNG, JPEG, WebP, HEIC, TIFF and other supported image formats | Extract all distinct visible posts with text, handles/display names, available date evidence and thread/context. Keep original image(s), per-post evidence links and uncertainty; reconcile repeated and overlapping captures and matching URL-derived posts. |
| Clipping | Mixed image files/directories | Classify visible content into tweet, book excerpt, quotation, other text or non-text; use appropriate structured extraction, retain image and attribution evidence. Non-text remains explicitly identified, not an invented transcription. |
| Book | EPUB, MOBI, AZW3, PDF | Preserve original ebook/PDF; extract available book metadata and clean Markdown with headings, source-derived table of contents, navigable chapter/section structure and page landmarks where applicable. Retain extracted assets needed for representation. |
| Document | PDF, DOCX, TXT, Markdown | Preserve original; normalize text, formatting and supported assets; retain PDF page/outline/section structure when available. Do not treat text layer as complete visual reproduction or fabricate a missing outline. |
| YouTube | Video URL, authorized supplied captions | Prefer suitable creator captions, then automatic caption tracks; retain exact subtitle file, language, timing, video identity and provenance. Explicit audio fallback, including Firefox's Automatic capture of public YouTube videos, transcribes locally when matching captions are missing or fail to transfer, including HTTP 429. Larger manual captures may use a combined MP4 if separate audio is unavailable within budget. Scheduled channel polls remain captions-only. |
| Subtitles | WebVTT (.vtt) file or directory | Readable transcript with timing/provenance and exact original subtitles. |
| Audio | MP3, M4A, WAV, FLAC, OGG/Opus, AAC and supported media containers | Transcribe the audio track through configured permitted local or hosted transcription, with language, timestamps/segments where available, original media and truthful coverage. |
| Video | MP4, MKV, MOV, WebM and supported containers | Extract/transcribe the audio track, retain original video and transcript provenance; not a claim of visual analysis. |
| Image | Supported image files/directories | Archive image and extract readable text with configured OCR; retain original and distinguish no text, partial OCR and failure. |
| Publication record / feed | DOI/PMID/PubMed, RSS/Atom records | Render a meaningful Markdown record of supplied metadata/abstract/feed item, preserve exact acquired records; retrieve permitted linked full content only under configured acquisition policy. |
| Additional web adapters | Reddit post/thread, podcast episode and other authorized document sources | Provider-specific identity and bounded retrieval of available text, discussion or transcript; reuse generic document packets. No promise of unrestricted access. |
| Bookmark / supplied packet | Validated URL or typed Markdown + original/attachment inputs | Explicit link-only or supplied coverage; no network retrieval unless requested. |

For books/documents, support layout-preserving PDF extraction versus prose reflow, page markers, source-structure inspection without saving, and optional chapter/section generation. EPUB structure must come from actual publication navigation/headings rather than arbitrary text splits; MOBI/AZW3 conversion requires supported authorized input and appropriate tools. Keep a canonical full document plus derived linked sections when requested; derived views and asset references share the parent document's lifecycle and ownership, not unrelated source records. Do not bypass DRM or access controls.

Screenshot parsing is not generic OCR alone. The extractor may yield multiple distinct DocumentPackets from one screenshot, and several screenshots may support one post. Separate evidence identity (exact image hash) from source identity (verified post ID or conservative provisional identity based on visible evidence). Merge only with sufficient evidence, retain uncertainty and unresolved cases, and never invent a missing year, author, post ID, quote or thread continuation. Audit ambiguous date attribution and screenshots associated with multiple posts; allow explicit reprocess/retry and review. A screenshot-derived post can later reconcile with a verified URL capture without duplicating the canonical post or losing its screenshot provenance. At new native admission, a screenshot without a validated absolute date may match a dated native status only when the explicit normalized handle and complete focal text agree exactly (at least 120 non-URL characters, normalizing whitespace and HTML escaping), and the match is unique in both directions within the collection. Partial or ambiguous screenshots and competing status identities remain separate. Keep the existing canonical note path, the verified native identity/date/text, and all original screenshot images as shareable embedded evidence. This does not retrospectively merge already registered sources; historical deduplication is post-MVP.

Optional extraction dependencies are capability-checked, e.g. Pandoc/ebook converters, PDF tools, ffmpeg, OCR, caption retrieval and transcription or vision providers. Model and language options are explicit and validated against the chosen installation's configured capabilities. No mandatory model or provider keys. Explicitly requesting an audio/video transcription or vision extraction profile authorizes the configured local computation; hosted provider egress and paid calls require the operator's prior explicit policy/approval and bounded budget. Automatic detection never triggers unapproved expensive processing. In particular, do not send local screenshots or book contents to a hosted model merely because a file is saved.

## 3. Local batches and HTTP image submission

### Local batches (MVP)

A selected directory is an explicit recursive batch input. Discover supported regular files in deterministic order within selected roots, skip symlinks, hidden/system files and generated library/state paths, and report unsupported files. Do not expand unspecified directories or scan the entire machine. Accept several inputs in one command. Preserve meaningful relative paths, optional explicit tags and path-derived tags using the configured tag vocabulary; do not infer arbitrary sensitive folder names as tags.

Use bounded per-item processing, stable input hashes and individual results. Deduplicate before expensive extraction; an explicit reprocess request binds the profile/options and processor identity. Repeating an unchanged input must not repeat completed work. Report saved, staged, duplicate, unsupported and failed counts. Cancellation preserves completed work; retry failed or uncertain inputs. No requirement for a separate batch-transfer protocol.

### HTTP single-image input (MVP)

A named remote profile selects an authenticated Docsrc endpoint. URL requests may be sent from the CLI to that endpoint. The HTTP capture API also accepts a single image as a bounded multipart or binary upload, with an explicit or automatic acquisition profile, admission policy, target collection and request ID. The dashboard exposes the same input. Validate the actual format and resource limits before processing; do not trust client paths, filenames or MIME headers. Write the exact bytes into a private server-generated intake/work directory, then invoke the same core acquisition function used for local file/directory ingestion. A screenshot may produce multiple posts. No separate parser, worker service, shared client filesystem or shell command constructed from user input is needed.

Respect admission and authorized processing policy, including staging exact uploaded bytes before expensive extraction if requested. Return a durable receipt and report processing status through the shared core. Retrying the same request with the same bytes is idempotent; a changed request under the same ID conflicts. Clean temporary bytes only when their final disposition is verified. Use the server's configured tools and credentials. Scope all operations to authorized collections, never send model credentials in capture requests, and never silently fall back to saving locally after a failed or uncertain remote request.

### Remote file and directory transfer (post-MVP)

Defer generalized CLI file uploads, recursive remote directory submission, upload manifests spanning many files, resumable/chunked large transfers and remote batch progress. These can later reuse the same per-item admission and acquisition contract. For now, the CLI supports full local file/directory processing and remote URL submission; callers can submit individual supported images directly through HTTP. A local CLI may use the same single-item HTTP operations when its installation service is active. Operations not yet exposed through the service may be performed directly with the service stopped; never introduce a competing writer.

## 4. Common results, metadata and maintenance

One acquired input can produce zero, one or many documents. All producers return typed finalized document packets, coverage, evidence links and bounded diagnostic results. The common persistence core owns source/version identity, deduplication, approval, generated paths, shared assets, deletion, and optional delivery. Preserve both meaningful source identity and exact input/artifact hashes; unchanged repeats do not trigger redundant extraction, notes or delivery events. A changed extraction result or source revision may be a new version, with provenance and the review rules defined in the core. Never make acquisition handlers independently write the permanent library or maintain their own registry.

Provide explicit inspect/reprocess/retry commands or options for books, documents, screenshot extraction and transcripts. Offer a cheap library metadata/index reconciliation operation that does not re-run OCR, transcription, vision or source retrieval. Provide author/year views, tag indexing, counts/diagnostics and author/timeline/filtered exports as shared registry/library functions. Generated views are rebuildable. Local personal and remote headless profiles have the same acquisition and maintenance semantics; no downstream consumer is required.

Acceptance includes synthetic fixtures for each required local format/profile, multi-post and overlapping screenshots (including incomplete date/identity evidence), source-derived EPUB chapters and PDF outlines, transcript/caption coverage, missing dependencies, duplicate input skipping, selective reprocessing, tag attribution, shared-asset deletion, local batch partial failure/retry, and a single JPEG/PNG HTTP upload proving exact bytes, server-side screenshot parsing, receipt replay and optional downstream delivery. Remote bulk/file-transfer protocols are not MVP gates. Exercise model-dependent paths with deterministic adapters/fixtures; real provider/model use is separately configured and commissioned.


## Author timeline acquisition

Use the same native CLI and library lifecycle for bounded manual X/Twitter author imports. For example:

    doc --collection biology add https://x.com/example_author --since 2026-01-01 --until 2026-02-01 --page-size 20 --max-pages 5 --media images --image-max-mib 8

The normal add/stage command recognizes plain author-profile URLs automatically (or use --profile tweet-author). A status URL still captures one tweet/thread, and --bookmark retains only the locator. Group one or more author-profile URLs in a single invocation (up to 16); do not mix timeline batches with other input types. Timeline-specific flags are rejected for other profiles; ordinary --tag and --reprocess apply. Use the stage command for private review. Defaults: last seven days, 20 statuses per page, one page per author, download images only, maximum 8 MiB per image and 25 MiB per video (hard registry maximum 25 MiB per artifact). Date-only bounds are UTC midnights; --since is inclusive, --until exclusive. Timestamps must contain a timezone. --media none/images/videos/all selects download types; skipped or failed media remain source links, with incomplete archive status. --include-replies additionally requests the watched author's replies to others. Third-party conversation reply collection is future work.

Use the documented FxTwitter /2/profile/{handle}/statuses timeline, with a bounded count and opaque cursor.bottom. Supply the exact displayed handle spelling: FxTwitter may return HTTP 404 if a mixed-case handle is lowercased. Manual and recurring requests preserve that spelling while deduplicating and matching authors case-insensitively. For previously configured accounts whose spelling was lowercased, edit the URL to the correct case; this does not change the logical connector identity. Filter the declared date interval and native author identity locally; no completeness claim or guessed pagination. Each discovered native status uses the existing acquisition, identity, rendering, media storage and Save/Stage lifecycle. The default retrieves the available author thread via the existing /2/thread/{id} path, including available self-replies and embedded quotes. Thread completeness is not guaranteed by the provider. --focal-only uses the supplied timeline object directly without additional status/thread retrieval. --reprocess explicitly refreshes already observed statuses/threads. The stage command retains the bounded discovery record without thread/media retrieval until review. Provider content, date and author are checked; engagement counters do not define timeline revision identity. Retain the parsed provider object and original page digest as observation evidence, not unrelated whole pages. Distinct focal status IDs remain distinct sources; do not guess thread-root identity or merge merely overlapping text.

In Staging, previously fetched images appear with the candidate. For known X image attachments, **Load image** fetches the selected image within the configured image size and Staging storage limits. **Save + media** reuses the verified preview bytes. Preview bytes stay with the candidate. Staging shows a capacity error if there’s no room for the image.

The returned report includes actual since/until bounds, per-author counts, per-status receipts/errors, coverage and next_cursor. Continue an author with the same explicit date bounds/options and returned --cursor; a page failure leaves its input cursor unchanged. Re-running safely uses the existing canonical source identity and cache. Page/time/budget caps may omit older posts, pinned posts can be out of order, and a provider failure is not proof of an empty timeline. No automatic deletion from missing timeline posts. Same-user CLI service routing works without a second registry; remote bulk-author HTTP/Firefox UI is not part of this slice. The recurring connector uses the same timeline and intake code.



Codex extraction and semantic inference share the installed CLI and native login. Docsrc inherits allowlisted model/provider/endpoint/reasoning settings only and requires a restrictive no-host-filesystem/no-tool-networking profile, no approvals, disabled agent capabilities and ephemeral execution. A tool-bearing event transcript or invalid structured response fails; incompatible CLI versions do not receive a weaker fallback. See `docs/SEMANTIC-INDEXING.md` for supported configuration and qualification limits.

## Firefox single and batch posts

For public reply acquisition, a successful provider thread can still omit earlier parents. Docsrc follows explicit parent status IDs from the focal reply, reuses returned posts, and requests only missing ancestors within the existing depth and acquisition budgets. It stops on unavailable or inconsistent links. This lookup does not run for supplied Firefox posts.

CaptureCapabilities/v2 advertises `supplied_tweet`. A restricted or uncertain page observation uses `profile_hint=tweet`, `acquisition_policy=none`, a canonical post locator, `observed_at` and a typed `supplied_tweet`. The item’s separate `download_attachments` consent covers only validated observed photos on pbs.twimg.com and direct MP4 files on video.twimg.com. The server uses the native image size, request, per-file and packet budgets, verifies media types and rejects redirects to different locations. No X credentials, public lookup, article expansion, translation, hosted inference or protected thread retrieval is involved. Staging freezes the resulting packet. Approval alone gives no permission for delivery or backfill.

Servers advertising `supplied_tweet_thread` accept one ordered `parents` or `replies` array inside `supplied_tweet`. Up to 49 rendered posts supplement the selected status. Parents run oldest to newest before the focal post. Replies follow it and must share its handle. Firefox reads conversation rows in rendered vertical order, checking status order and available reply bylines. A shortened parent contributes the visible excerpt without the expansion control. The selected post still requires expansion. The server validates distinct increasing IDs, publication order, attachment ownership per status and the shared text budget. Each post can include a `quote` with its own observed status and attachments or just attributed text when the card lacks a permalink. No external quote or thread lookup is performed. The author-aware renderer records the focal ID, post boundaries and inferred reply links in native thread provenance. The complete supplied observation stays under restricted handling.

With `supplied_tweet_nested_quotes`, a text quote may also carry a linked `status_id` without a publication timestamp. For deeper cards, `nested_quotes` lists up to 11 more quotes after the direct `quote`, outermost first. Known IDs decrease at each level. The same validation, media ownership and total text limits apply throughout. Firefox reads links scoped to the card, including implicit link attributes, without following them. Ambiguous links and links in the body do not establish identity.

For standalone posts and threads, native `observation.json` stores the selected `status_id` and, when quotes exist, `quote_chains` keyed by enclosing thread post ID. For example, `{"42":["31",null,"17"]}` preserves the nesting depth when the middle card exposes no ID. IDs are decimal strings. Restricted Markdown includes source links for known quote IDs. Only the selected post determines Library identity.

The native focal renderer creates a collection-scoped `tweet_status` document with Firefox provenance, partial coverage, ordered media evidence and owned local assets. Private capture observations preserve sensitivity and original locators. Missing media is described in the note without remote embeds. No usable content means rejection. CaptureStatus/v2 reports `tweet_status_id` and `missing_attachments` from the verified packet or saved version. A retry of an uncertain submission reconciles the exact capture ID first. Explicit reprocessing uses a fresh ID, preserves history and cannot downgrade verified provider content. Public batches use the existing native retrieval path without the optional single-post snapshot fallback. Generic snapshots retain their separate identity.
