# Docsrc for Firefox

The extension is a client of the current Docsrc capture API, not a separate library. No legacy wire protocol or fallback is supported.

## Setup and capture

In Settings, choose **New server**, enter a name and exact server address (for example http://127.0.0.1:8765), and click **Save changes** to grant access to that host. Localhost defaults to credential-free access. For token-authenticated servers, select the existing profile to add each collection's capture token. Tokens are session-only and are never copied to the persistent outbox. Re-enter them after browser restart. HTTP on a private LAN is unencrypted.

Choose an existing server in Settings, edit its label or connection details, and click **Save changes**. The label is local to Firefox. Enter a capture token to add or refresh a collection grant. For an address change, resolve that server's pending submissions first. The add-on verifies the same Docsrc installation and carries its recent capture history to the new address. Enter the capture tokens again at the new address on token-authenticated servers.

The popup has two selectors, Server and Collection. Server names come from the add-on's Settings. Collection names come from the selected Docsrc server, with the collection ID shown when no display name is set. Trusted access can discover multiple collections, while independent scoped tokens may add more collections to the same authenticated server. The popup remembers the last server and each server's last collection across restarts. Each selector is hidden when only one choice is available and selected. If a remembered collection becomes unavailable, choose another explicitly.

The popup checks the selected server before enabling capture. It shows the Firefox add-on version and the Docsrc build reported by that server. An incompatible capture contract blocks sending and identifies which side to update. Older servers may show **Server version unavailable** and a compatibility warning while still offering the capture actions they support. For example, sending **User context** with Forward requires the server to advertise that capability. If a server changes after the check, a rejected capture stays in **Pending submissions** for status checking after you update.

From an article tab, press **Option–Shift–S** to open Capture with **Save to library** focused, or **Option–Shift–F** for **Forward**. Use **Alt** in place of **Option** on Windows and Linux. Press **Enter** after checking the destination, or tab into the form to edit the capture. The add-on’s Settings shows your current bindings. Change them in **`about:addons` → gear → Manage Extension Shortcuts** if you already use either combination.

Choose **Save to library**, **Forward**, or **Send to staging** to capture a page, selection, URL, bookmark or supplied text. The actions appear above the tags and private note fields. Forward queues delivery to matching consumers without creating a Library item. Before submission the popup shows its exact server and collection. Each request binds the server origin, verified installation, collection and capture principal. Firefox stores each exact submission before sending it, within the server's per-request limit and browser storage capacity. Use **Pending submissions** to manage individual requests while continuing to capture or switch collections and servers. Replacing or removing a server requires resolving its own pending submissions. Trusted servers reconnect without credentials on reopening. A locked server requires explicit reconnect.

Select **Bookmark when saved** above Tags to add a capture to Library → Bookmarks when it is saved directly or from staging. For a link-only capture, select **Bookmark only** as the input mode. All capture modes restore unsubmitted edits when you reopen the popup on the same tab, page and destination in the same browser session. The popup clears the draft once the capture is submitted or placed in Pending submissions.

The popup highlights the current capture step and shows elapsed time. For retrieval, it displays details such as media download, caption lookup and Whisper transcription as Docsrc reports them. An animated ring on the toolbar icon stays visible if you close the popup after submitting. Reopen it to see the current step and check the outcome in **Recent captures** or **Pending submissions**. Phase details require a Docsrc service that reports capture progress. The meter shows activity because download and transcription totals are unknown.

For an unconfirmed submission, **Check status** looks up that exact request. **Retry same request** first checks its receipt and replays identical bytes to the original destination only when needed. A status check concerns that attempt, even if the same item was saved earlier. When Docsrc confirms a rejection before saving, the popup shows the reason and keeps the draft ready for a new submission.

**Automatic** captures readable text directly from Firefox for websites and open X Articles, including articles you can read while signed in. It keeps the source URL with the capture. If a public website has no readable snapshot, Docsrc can retrieve its URL. For public X posts, the server uses the URL to archive the post and available author thread. Firefox also sends the matched visible post when available, so Docsrc can save it as a partial capture if native retrieval fails. For public YouTube videos, including Shorts, the server tries matching creator or automatic captions and uses its local Whisper audio fallback when no matching track is available. Audio transcription requires FFmpeg and MLX Whisper on the server. Use **Retrieve a URL** to request YouTube captions alone. A selection takes priority in **Automatic**. **Page text** and **Selected text** let you capture what is visible explicitly.

When you open the popup on a public page, Docsrc checks the selected collection for a matching saved document and delivery history. **Already forwarded** means at least one consumer acknowledged the item. **Forward queued** means a consumer offer is pending, and **Waiting for consumer** means delivery was approved and is waiting to be routed. This also works for tweets forwarded by the classifier without a Library copy. The check uses only the page URL and never submits the page text.

When saving an individual public X post, **Include images and videos** in Capture options is on by default. Turn it off to skip downloading media. Use **Save again** with media enabled to add media to the existing Library document. Enter a **Video caption language** such as `en` or `pt-BR` to save an existing caption track. Leave the field blank to turn caption retrieval off. The server needs `yt-dlp` to offer this option. When a matching track is unavailable, Docsrc still saves the post. Caption retrieval uses the same acquisition path as [X connector captions](../../docs/CONNECTORS.md#optional-x-video-captions).

In **Capture options**, turn on **Allow larger media for this capture** for an individual public X post with media enabled or a public YouTube video. The override applies to one submission and follows that submission into Staging or a retry. For video, Docsrc tries matching captions first. When there is no matching track, it uses local Whisper on the verified focal X video or downloads the YouTube audio stream for transcription.

The server defaults to a 256 MiB budget for a capture using the override and a 120-minute limit per transcribed audio track. To tune them, set `DOCSRC_MAX_MANUAL_MEDIA_MIB` and `DOCSRC_MAX_MANUAL_AUDIO_MINUTES` to positive whole numbers in the server environment, then restart the service. Explicit server storage caps in `DOCSRC_MAX_ARTIFACT_MIB` and `DOCSRC_MAX_PACKET_MIB` also apply.

When the full X Article is visible in your tab, open the Docsrc popup and choose **Save to library**. Docsrc recognizes the reader even when the address still ends in `/status/<id>`. For public captures Firefox first downloads recognized images from X's image CDN and includes what fits in the server's capture request limit. The server downloads any remaining images from their URLs. For a media permalink or a text-only capture, it uses the exact public post to recover the images. Firefox keeps waiting for the receipt while Docsrc confirms the capture is still running. If the connection is interrupted, use **Check status** in Pending submissions. Unavailable images are kept as links when their URLs are safe. The capture covers the open article body. Replies and comments are outside that capture scope.

## Monitor authors

Unsubmitted author edits, including a new author setup or an incomplete classification example, are restored when you reopen the same profile in the same tab and collection during the browser session. Your edits are applied to the current server settings for review. **Monitor author** or **Save changes** sends the form.

On an X author profile (including replies and media tabs), open Docsrc to go directly into author monitoring. No capture buttons appear on author profiles: the browser capture API does not ingest author timelines. Open an individual X post to capture it, or use the CLI for a deliberate one-time author timeline acquisition. New monitoring forms show the initial collection mode directly. Select the destination collection first. Choose an existing source identity when adding an account to reuse its shared monitoring reason. Edit the monitoring reason (shared across linked platforms), inherited processing/archival/delivery policies, author-specific classifier criteria and examples, and optional polling/media and reply-mode settings. Edit the discovery note, origin reference and pasted excerpt in Followed because; fetching the verified origin post remains in the central dashboard. Existing verified snapshots are preserved when editing unrelated settings. Existing backfill boundaries remain fixed. Changes during polling enter the same durable configuration queue as dashboard edits. Creating the first watch list starts it; editing an existing paused connector never resumes it. The author editor is available on trusted listeners (including default localhost); ordinary bearer capture tokens retain their restricted capture-only grants. Existing saved/rejected-post example browsing remains in the dashboard.

When following a new X author, choose High, Standard or Low under **Polling tier**. Standard is the default.

Set **Research priority** to High, Standard or Experimental in author monitoring. A new source starts at Standard. Linking an existing source loads its shared priority, and any edit applies to all its endpoints.

Tags autocomplete from the selected collection when the tag field is focused. Choose a suggestion by mouse or arrow keys and Enter, or enter your own comma-separated tag paths. Trusted access suggests existing library tags, semantic topic paths and defined vocabulary; scoped capture tokens receive only explicitly defined vocabulary. Selected tags are manual tags, not semantic classifier assignments.

## Distribution and verification

Requires Node.js 22 and the `zip` and `unzip` commands (available on macOS and Linux). From this directory:

```sh
npm ci
npm run build
```

The build produces **`artifacts/docsrc-firefox.xpi`**, an unsigned package, and the unpacked `dist/` directory. The same XPI is available from a successful GitHub Actions run under the `docsrc-firefox-unsigned` artifact (extract the outer Actions download ZIP first).

- **Persistent local installation:** use Firefox 140+ Developer Edition, Nightly or a compatible ESR with unsigned extension installation allowed (`xpinstall.signatures.required=false`). Open `about:addons` → gear menu → **Install Add-on From File…**, and select the XPI. Reinstall the same package path after future builds to update the extension; the extension ID remains unchanged. Install only packages you trust.
- **Temporary development testing:** open `about:debugging#/runtime/this-firefox` → **Load Temporary Add-on…** and select `dist/manifest.json`. This installation disappears on browser restart.
- Ordinary Firefox release/beta installation requires a Mozilla-signed package (not yet commissioned).

Run `npm run lint` and `npm test` to verify the build. Tests cover current protocol, independent server/collection choices, per-server defaults, credential scopes, simulated restart-safe outbox, exact receipt verification and the XPI's contents. The real Firefox installation and permissions/consent UI remain a separate gate. See [privacy](PRIVACY.md), [design](../../docs/DESIGN.md) and [implementation](../../docs/IMPLEMENTATION.md).
