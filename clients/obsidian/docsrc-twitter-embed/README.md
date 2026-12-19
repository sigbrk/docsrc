# Docsrc Twitter Embed

Replaces the supplied X/Twitter Post Embed plugin's legacy ingest-source integration. This is a directly installable Obsidian plugin (no build or Node dependency installation). The original disabled Ingest Source desktop GUI plugin is not required.

## Installation

Use the version of Docsrc containing the Obsidian bridge. Install/update the `doc` executable first. Copy this directory, containing `manifest.json` and `main.js`, into `VAULT/.obsidian/plugins/docsrc-twitter-embed/`. Or download the `docsrc-twitter-embed` ZIP from this repository's successful GitHub Actions regression run, extract its inner plugin folder there. Disable **X/Twitter Post Embed** and leave **Ingest Source** disabled. Do not delete their old data or the old reference directory. Reload Obsidian and enable **Docsrc Twitter Embed**.

On first load the plugin reads only compatible presentation preferences from the old plugin's data.json (including your save-on-paste setting). It never copies credentials or changes the old plugin's data. Configure the backend before pasting. No legacy CLI invocation or direct registry access remains.

## Desktop

Choose **Local CLI** (default on desktop), `doc` on PATH or an absolute executable, and an optional installation directory. Leave **Collection** blank for a single collection or enter its ID from `doc collections list`. Use the same Docsrc installation as your CLI. When the library is inside the current vault, saved note links can be copied/opened and owned media links are rebased to the receiving annotation note. When the library is outside this vault, Save still works, but the plugin cannot promise a vault-local note or media link.

The new CLI bridge works both offline and with a running service through Docsrc's private same-user socket. A preview uses the shared extractor without registry writes or media downloads. Saving uses a persistent request ID and the ordinary intake/cache; no second provider fetch is necessary to generate a desktop save-on-paste embed. A successful exact receipt determines the saved path. Inline copies are user annotations, not canonical registry files.

## Desktop/mobile service mode

Choose **Server** and set the exact configured Docsrc origin. Leave **Collection** blank when there is one authorized destination. After a UUID split, clear an existing `reference` setting or set it to the new collection ID. Loopback works on the same device only. For another host use its trusted private IPv4 address and explicitly enable unencrypted private LAN HTTP, or an operator-configured HTTPS endpoint. Do not expose the service publicly. A capture-only credential can be created with:

```sh
doc --collection COLLECTION_ID auth create --role capture --label obsidian
```

Enter it in the plugin's session-token command; it is not written to plugin settings or the pending request. Trusted mode needs no token. Use Reconnect to confirm the server installation and principal. HTTP capture and preview use the scoped v2 API. On mobile the archive stays on the server; there is no unregistered local save fallback. The inline preview can use public media URLs; server-side Save retains media according to the configured policy. Remote save-on-paste uses a transient preview plus a separate canonical capture; it does not read a private library or create a local note. A remote capture token cannot read the server's general library.

## Workflows

- Paste X/Twitter status URLs into an ordinary note: full available thread and quotes are rendered as plain, blockquote or callout. Save-on-paste is optional.
- Save X post (ribbon or command palette), Stage X post for review, and Parse unparsed tweet links in current note.
- Retry pending Docsrc capture if a response was lost. Pending local or remote requests retain exact request IDs and destination bindings across reloads. Discard clears only the local pending receipt, not a potentially committed source.
- Author/year aggregation is a Docsrc function: run `doc library views`. The plugin never creates its own author registry or rewrites managed notes. Disable old generated pages as appropriate only after migration is verified.

Media archive choices are none/images/all, with Docsrc's independent limits. The backend's shared translation, media sizing and metadata settings replace the old provider-specific presentation knobs. The legacy bulk media-migration commands and manual sync are intentionally not ported: managed canonical artifacts must not be mutated by an Obsidian plugin. No real Obsidian desktop/mobile session has been commissioned yet; mocked Node tests and the Python/service regressions are the pre-cutover checks.

## Attribution

The original supplied X/Twitter Post Embed plugin was by Mathieu Lohr (MIT), inspired by x-post-saver. The new plugin adapts its capture and presentation workflow to Docsrc. See LICENSE.

### Provenance and local media

Every new inline embed includes the author, publication date (or explicit unknown date), and canonical source URL, regardless of archive mode or previously saved date-display settings. Metadata placement remains configurable. Existing notes are not rewritten.

Obsidian omits dot-prefixed directories from its file index. The plugin provides a render-time adapter for digest-named images, video and audio under `.docsrc/assets/<collection>/`, resolving paths against the containing Markdown file. Reading view uses a Markdown post-processor and Live Preview uses the CodeMirror editor extension lifecycle. Existing digest-named hidden media is resolved directly through the vault adapter; a bounded image-only, in-memory fallback handles resource URL failures. No file copies or canonical Markdown edits are made. Missing resources remain visible as failures. Actual Obsidian rendering still needs desktop/mobile commissioning; mocked tests verify path handling, unresolved placeholders and the adapter, not the application's internal DOM or device codecs. Persistent fetching notifications are dismissed when a request completes or fails.
