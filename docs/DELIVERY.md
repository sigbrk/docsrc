# Docsrc consumer delivery

A consumer subscribes to one domain collection. There is no domain processing
in Docsrc, no broker database and no push worker. Save completes after its
own durable file/registry transaction, independently of consumers.

## Operator workflow

Source policy authorizes a document for delivery, independently of archival.
A consumer defaults to all forwarded documents; it may optionally narrow
the stream to relevant, relevant and time-sensitive, or archived-only.
There is one delivery contract, including transient and archived custody.

New subscriptions are active immediately in both CLI and dashboard. Each
subscription accumulates authorized, matching events while paused or active. Select backfill explicitly: from_now queues only versions
accepted after creation; current additionally queues each active source's
current accepted version (not withdrawn sources, private staged candidates
or older historical versions). Later revisions have independent events.

    doc --collection biology consumers create etiograph --backfill current
    doc --collection biology consumers list

Use the Consumers page for creation, activation, pause, configuration,
revocation, token issuance, connection details and queue counts, without
switching to the CLI. The external Git adapter still runs independently: start the dashboard's copyable command in a terminal, where it continues polling (five seconds while idle by default) and reports ACKed commits. An empty queue or paused subscription does not terminate it. Use `--once` only for scheduled one-shot execution. It revalidates its pinned identity and Git remote before publishing; transient operational failures retry with bounded backoff, while authorization and identity failures stop it.
When the dashboard is behind a reverse proxy, run the Git adapter where it
can reach the private Docsrc HTTP listener shown in **Connect an external
consumer**. The copied command uses that listener.
The subscription ID is stable and distinct from the name. Pause/resume/revoke controls require
the displayed revision. Pause cancels outstanding leases without losing their
events; resume starts leasing again. Permanent subscription revocation cancels
unacknowledged work and removes its token; historical ACKs remain. It does
not erase independently retained downstream copies. Use a new subscription
name for a new authorization, or delete the old feed to free its name.

**Delete feed** permanently removes the subscription, its credential, queue
and per-feed acknowledgment history. The dashboard uses the browser's Undo
timeout from **Settings → General → Undo**, which defaults to 30 seconds.
Saved documents and copies already held by the consumer remain available
under their respective ownership. CLI equivalent:

    doc --collection biology consumers delete SUBSCRIPTION_ID --revision N --confirm SUBSCRIPTION_ID

**Consumer audit** lists document delivery records independently of the classifier.
Filter by feed, period and outcome. Acknowledged means the consumer confirmed
receipt. Pending rows show their scheduled attempt time, expired rows show their
expiry, and cancelled rows show their last scheduled time.
The audit refreshes while Consumers is open and keeps the selected filters.

In **Library**, use **Forward** on a document or **Forward selected** on a batch.
Docsrc queues the selected current versions for all matching feeds in the
collection, honoring their filters and expiry rules. Existing offers and
acknowledgments are reused. If no feed matches, the version appears under
**Consumers → Waiting for consumer**.
The forwarding notification opens the audit or the waiting list. Delivery
badges on visible Library and Staging cards refresh as consumers acknowledge
their offers.

**Save to library** in the Firefox popup or dashboard Capture page retains the
item and any capture note privately. A capture saved this way is excluded from
automatic offers and consumer backfill. Use **Forward** in Capture or
**Library → Forward** to send the item.

In the Firefox popup and dashboard Capture, **Forward** uses the selected
collection's consumer filters and the same retrieval choices as Save. It
sends the item straight to matching consumer queues. Docsrc stores the
payload in private delivery custody and checks available disk space. The
popup reports when delivery is queued, acknowledged, or waiting for a
consumer. Library cards show forwarding state from retained delivery
records across versions of each saved document.

**Save & forward** in the Firefox popup records the Library save and queues
delivery of that version with the same consumer filters. If no consumer
matches, the forward waits for routing. The popup reports both the Library
result and the delivery state. User context appears as a separate delivery
artifact for Forward and Save & forward.

### Waiting for consumer

An explicit forwarding approval with zero matching subscriptions is shown
under **Consumers → Waiting for consumer**. The same commit records the
exact approved version and holds its temporary payload before staging can
release it. Archived versions stay in the library. Temporary holds remain
available across restarts and are exempt from the transient recovery grace
period until routed or explicitly dismissed.

Choose a subscription and route the selected items. Its filters and expiry
policy still apply, and items it cannot accept remain waiting. **Include
current archived documents** is independent of routing waiting forwards.
An offline or paused worker with a matching subscription continues to build
its ordinary queue. The same waiting forwards can be inspected or routed
using `doc consumers waiting` and `doc consumers route-waiting`.

### Set up an independent consumer with current backfill

In **Consumers**, create a new feed for the intended collection. Select
**Include current archived documents** and **All forwarded documents**.
Set **Maximum queue age (days)** to a generous window such as 365 days, or
leave it blank for no queue-age expiry. Leave **Expire stale time-sensitive
posts only** unchecked to disable publication-horizon expiry. Issue a
credential for this feed and keep its ACKs and storage independent of any
existing subscriptions.

    doc --collection COLLECTION consumers create NAME --backfill current --filter all_admitted --max-age-seconds 31536000
    doc --collection COLLECTION consumers waiting
    doc --collection COLLECTION consumers route-waiting SUBSCRIPTION_ID --revision N EVENT_ID

Use **Waiting for consumer** to route eligible approvals to the new feed.
Current backfill covers delivery-eligible current archived versions.
Older events already preserved by a previous consumer can be imported
downstream from its Git repository. Docsrc does not rebuild or replay that
history for the new feed.

The temporary holding limit is per collection and defaults to 100. At
capacity, an otherwise unroutable temporary forward from Staging stays in
the Inbox, protected from automatic eviction, for the owner to retry.
Firefox keeps an unroutable direct submission in **Pending submissions**
when the holding queue is full. Archive-backed
holds reference existing library versions and use no temporary slots.
Dismiss releases the hold and starts normal grace-period cleanup for
temporary bytes. An explicit withdrawal or deletion can also cancel a hold.
The v31 upgrade protects older unoffered transient approvals whose payloads
are still retained.

On localhost the default trusted listener requires no token. The consumer
sends X-Docsrc-Client: 1; on a required-auth listener issue its independent
token with:

    doc --collection biology consumers token SUBSCRIPTION_ID

Supply the one-time returned token privately to that consumer. Issuing again
rotates the token and fences outstanding leases. Tokens are stored only as
digests on the server and never enter a transfer bundle. On a trusted
listener all reachable peers can claim configured subscription identities;
this is intentional operator trust, not peer authentication. A supplied bad
token is rejected rather than downgraded. Separate capture/owner credentials
cannot authenticate as consumers. Public listeners, browser cookie sessions,
cross-origin requests and redirects are not part of this delivery API.

## Wire contract

Native consumers use the selected private HTTP origin, no cookies, and a
fixed base path /api/v2/delivery/SUBSCRIPTION_ID. Authenticated clients send
Authorization: Bearer TOKEN; trusted clients may omit it and send
X-Docsrc-Client: 1. Discovery GET /capabilities returns:

    schema: DocsrcDelivery/v2
    installation_id: current serving installation ID
    subscription_id: stable subscription ID
    collection: authorized domain collection
    profile: admitted-artifacts/v2
    state: paused or active
    lease_seconds: 120
    authentication: required or trusted

Pin the expected origin, current installation, subscription and collection
in consumer configuration. Every operation after discovery MUST include
X-Docsrc-Installation with the configured installation ID. Refuse mismatched
identity or schema rather than falling back to another destination. On
transfer, verify and explicitly change the serving installation pin; the
event's original origin_installation must not be rewritten.

POST /pull with JSON {} returns a single event and a fenced lease:

    {
      "schema": "DocsrcDelivery/v2",
      "event": {
        "id": "32 lowercase hex digits",
        "collection": "biology",
        "sequence": 1,
        "origin_installation": "32 lowercase hex digits",
        "source_id": "32 lowercase hex digits",
        "version_id": "32 lowercase hex digits",
        "prior_version_id": null,
        "kind": "accepted",
        "accepted_event_id": null,
        "manifest_digest": "SHA-256 hex",
        "occurred_at": "ISO 8601 UTC timestamp",
        "assessment": {},
        "event_digest": "SHA-256 hex"
      },
      "artifacts": [
        {"role":"markdown","name":"document.md","media_type":"text/markdown",
         "sha256":"SHA-256 hex","size":123}
      ],
      "lease_id": "32 lowercase hex digits",
      "lease_until": "ISO 8601 UTC timestamp",
      "attempt": 1,
      "deadline": null,
      "expiry_rule": null,
      "representation": "archive"
    }

An empty queue (or a backed-off head) returns schema, event:null and
next_due_at (ISO timestamp or null). Only one live lease per subscription.
A repeated pull during its validity returns that same lease. Expiry permits
a new lease and increments attempt. Consumers must finish within the bounded
lease or safely replay; there is no automatic renewal or concurrent leases
in the contract. Revocation notices take priority over pending acceptance; within each
class preserve sequence. An existing live lease is not preempted by unrelated
events. There is no guarantee that a consumer sees consecutive sequence
numbers: scope, backfill and revocation determine its queue. prior_version_id
is the actual predecessor version ID or null, preserved even when current-only
backfill skips historical versions. Consumers must not invent missing predecessors
or silently assert complete research lineage.

Native X thread deliveries may include `event.assessment.extensions["tweet_thread/v1"]`.
The verified `focal_id` selects one post in `posts` even when later posts by the same
author follow it. Each entry has a status `id`, `author` handle, inclusive one-based
`line` and `end_line` in the Markdown body (excluding the managed header and its
separator), and nullable `published_at`, `reply_to` and embedded `quote_id`. These
describe available posts only. Earlier deliveries retain their original digests.
Consumers must check boundaries against the delivered text before using them.

New accepted events with a verified monitored-source binding may include this
optional entry under `event.assessment.extensions`.

```json
{
  "source_profile/v1": {
    "monitored_source_id": "<canonical source ID>",
    "research_priority": "standard"
  }
}
```

The priority is `high`, `standard` or `experimental`. It is frozen when the
event is created and covered by the event digest. Docsrc uses the exact
connector or archival record, including when a monitored item passes through
staging. Standalone captures without that binding omit the entry.
Private monitoring reasons are excluded from the event and ordinary consumer responses.
Changing a source's priority applies to future events. Existing event headers,
including those offered by current backfill, keep their original content.

### Optional source context

After upgrading to registry v42, set `DOCSRC_SOURCE_CONTEXT_SUBSCRIPTIONS`
in the Docsrc service environment to a comma-separated list of exact subscription
IDs and restart the service. Default is empty. This grants access to **all source
profiles in each selected collection**, including private monitoring reasons.
Use a dedicated subscription and required authentication on shared networks.
Trusted mode grants access to reachable native clients with the subscription ID.
Grants stay on the host across transfers. Remove the ID and restart to stop future
sharing. Previous recipients may retain snapshots. Never include a publisher
subscription unless it may receive these private data.

Clients opt in with `X-Docsrc-Source-Context: 1`. Only granted clients see
`source_directory: "v1"` on capabilities. Normal installation, authentication
and active-subscription checks apply. GET `/source-directory` returns
`SourceDirectory/v1` in schema, installation_id, subscription_id, collection,
digest and items keyed by canonical monitored source ID. Replace the local mirror
atomically after validating the identity and SHA-256 digest of canonical JSON
items. Send the last digest in `X-Docsrc-Directory-Digest` to omit unchanged
items. An empty object clears the mirror.

Each profile includes monitored_source_id, name, kind, aliases, categories,
monitoring_reason, research_priority, revision, modified_at (UTC or null for
unknown pre-upgrade edits), and polling_priorities keyed by SHA-256 of the
canonical JSON X locator. A schedule change can change the directory digest
independently of source revision. No capture annotations or credentials are shared.

For a newly accepted, exactly bound item, POST `/pull` may also return a
top-level `source_context` snapshot frozen at acceptance. It replaces the tier
map with polling_priority (high, standard, low or null) and an optional endpoint
key for a unique X account. Verify `source_context_digest` over canonical JSON
`[event.event_digest, source_context]` and the ID and priority against
source_profile/v1. Older events, one-off captures and notices need no snapshot.
Ordinary digests, lease recovery and ACKs stay identical for every client.

### Artifacts and digests

For an accepted event, artifacts are sorted by (role,name), contain the exact
admitted version's exact Markdown (canonical for archive, prepared packet for
transient), registered version artifacts, and, only when explicitly attached by an owner during a new forwarding approval, a registered delivery-only Markdown companion. All other review notes, physical paths, private staging, review reasons, observation-only artifacts and credentials are excluded. SHA-256 of canonical JSON of the entire artifacts
array is manifest_digest. Canonical JSON is UTF-8, Unicode unescaped, object
keys sorted, separators comma and colon without spaces, as Python
json.dumps(sort_keys=True,separators=(",",":"),ensure_ascii=False).
event_digest is SHA-256 of the same canonical encoding of event excluding
event_digest. A later note replacement may change a physical path but not
the original manifest or header. If managed bytes are edited or missing,
the server refuses to claim or serve them under an old digest.

GET /events/EVENT_ID/artifacts/INDEX with X-Docsrc-Lease: LEASE_ID returns
application/octet-stream; zero-based index identifies an entry in the
leased manifest, never a filesystem path. Server verifies exact version
bytes and active visibility; the consumer verifies count, digest, size and
event digest independently. Store exact verified artifacts and the immutable
header under consumer-owned private custody before ACK. Never treat an ACK
as scientific review, public release, clinical intake, or analysis success.

Manual X saves with a successful local transcription keep the input video as a private observation. The accepted version, including the transcript and source link, can be delivered independently of that copy. Purging observation videos leaves the delivered manifest intact. Direct forwards keep their own delivery custody.

Docsrc excludes video files larger than 100 MiB from consumer offers. The post,
available transcript, and other admitted artifacts keep their original bytes.
The video stays under its existing private retention policy. Set
`DOCSRC_MAX_FORWARD_VIDEO_MIB` to a positive whole number of MiB on the server
to use a different video limit. The default fits GitHub's ordinary Git file
limit. The selected manifest is frozen per subscription and carries
`event.assessment.extensions["delivery_media/v1"]` with `omitted_large_videos`
and `max_video_bytes` when any video was excluded.

Queued older events also get the smaller manifest. If an active lease still
references the full video, the next pull replaces it with a lease for the
smaller manifest. Prior acknowledgments retain their original digest and replay
behavior. A deployment that already pushed the full event to a different Git
host without acknowledging it may need operator reconciliation. The consumer
refuses to replace an existing event tree that disagrees with its lease.

The Git adapter checks all manifest sizes before downloading files. Its
`--max-artifact-mib` and `--max-event-mib` options default to 100 and 512 MiB.
Only raise the per-file limit if the destination accepts larger ordinary Git
blobs. If a size or integrity check fails, the adapter reports the affected
event and leaves it unacknowledged.

Write an optional **User context** note during Firefox or dashboard Capture
(up to 2,000 characters), or in a single-document Inbox review (up to
16,000 characters). Save and Send to staging keep capture notes private.
In Inbox review, **Use capture note** explicitly copies a private note into
the field for forwarding. Only **Forward** or **Save & forward** attaches
this field during a new approval, for matching feeds in the selected
collection. The attachment becomes a `user_context` artifact named
`user-context.md`, with its own size and SHA-256 in the delivery manifest.
The original document and classifier inputs and feedback remain independent.
**Library → Forward** routes the existing admitted version and its existing
attachments to all matching feeds. Previously admitted events cannot receive
new context. The note is accessible
only under an authorized content lease, survives exact replay and collection
transfer, and is purged on delivery revocation or transient custody expiry
unless the version was archived. Non-content digests survive for ACK replay.
The Git consumer stores the companion next to document.md in the same event
directory. Downstream readers decide how to interpret the owner-authored
context. Update the Git adapter before forwarding notes if it still stores
additional artifacts by content hash. Git
revocations remove the event directory from the current tree, not Git history.

POST /events/EVENT_ID/ack with JSON:

    {"lease_id":"...", "ack_id":"32 lowercase hex digits",
     "event_digest":"...", "manifest_digest":"..."}

returns event_id, ack_id, acked_at and status:acked. Replaying identical
acknowledgment identity/digests/lease returns the original receipt. A
different ACK identity, expired or wrong lease, wrong event/digest or another
subscription's event fails closed. An already ACKed immutable receipt can
replay even when source content has subsequently been withdrawn. A consumer
must durably record its own import before ACK and use stable local event
identity (origin_installation,event.id), independently of serving host or
lease. On a lost ACK response, retry its original receipt; if local commit
succeeded but the lease expired, verify the newly leased identical header,
then ACK the new lease without importing the payload again.

GET /events/EVENT_ID returns schema, the immutable event header, delivery_state
and current access_state (available, expired or revoked), even after ACK.
Per-offer deadline and expiry_rule are included. It is scoped to
events actually offered to this subscription and requires active subscription
and serving authority. Availability verifies registered bytes; frozen, retired,
incoming, paused or integrity-conflicted authorities fail closed. Consumers
must use this check before consequential research use and periodic reconciliation,
not infer current access from a historical ACK. No lease or content is returned.

POST /events/EVENT_ID/retry with {"lease_id":"..."} clears the lease and
schedules bounded exponential backoff (up to one hour). No private error text
is retained. HTTP 401/403 means authorization rejected, 409 a state/identity/
lease/digest conflict, 422 invalid scope/contract, 503 an uncertain or integrity
failure. No silent alternate profile or source is permitted. Never ACK a failed
or unverified import.

## Withdrawal and deletion

Accepted event headers survive deletion without content or filenames. For
each accepted version, withdrawal and deletion independently append a new
event with kind withdraw or delete and accepted_event_id pointing to the
original accepted event. manifest_digest is the original accepted digest;
artifacts is empty (do not hash the empty array as the original manifest).
Their new event digests differ. The same transaction fences normal content
reads, cancels pending/leased acceptance and queues revocation for all
non-revoked subscriptions that were offered that version, including previously
ACKed and uncertain leases. Local deletion does not wait for an offline
consumer. It retains minimal technical event and ACK history; no consumer
payload remains available only under its own custody/retention rules. A deletion plan binds the affected delivery
inventory; intervening claims or ACKs invalidate stale confirmation.

Consumer-side action is independent: tombstone the exact accepted version,
remove it from normal downstream use, preserve only permitted audit metadata,
and ACK the revocation only after the local policy change commits. Already
copied bytes are not remotely erased by Docsrc. A permanently revoked
subscription cannot receive further notices, and its owner must reconcile
any retained copies separately. New explicit re-admission gets a new source
and version identity.

## Host transfer

Pause all subscriptions before the offline collection transfer; active
subscriptions or live leases block export. The bundle carries event headers,
sequence, stable subscription IDs, independent delivery/ACK/retry state and
revocations, but no consumer credentials. Imported subscriptions remain
paused; resume only after activation and verified client reconfiguration.
Events retain original origin_installation and digest even on the new host.
Reissue tokens if required. The consumer's local ledger must deduplicate on
the stable event identity, not the serving installation. No re-import or
backfill is needed simply because the server moves.

## Qualification boundary

This is the domain-neutral producer contract. Etiograph must consume it into
its existing private research custody, never its clinical chart or publication
pipeline. The legacy Docbroker SourceDelivery/v1 contract is not wire-compatible
with the Docsrc delivery contract; adapt and test the actual Etiograph research receiver
rather than silently mapping old receipts. End-to-end Etiograph qualification
and periodic downstream reconciliation are separate next gates.

## Admission and expiry

[Admission](ADMISSION.md) defines independent archival and delivery policy.
`delivery_enabled=false` prevents offers, including current backfill. The
optional subscription filter never overrides source authorization or
performs new inference. Archived-only is a content filter, not a separate
protocol.

Accepted event headers always include an immutable assessment object. Its
document attribution, effective labels and confidence/horizon values are
independent of archive policy; an explicit owner override has null
confidence. Missing assessment is represented by an empty object. All
header fields except event_digest participate in its SHA-256 canonical JSON
digest. Each offer retains its own archive or transient representation;
promotion never changes a prior offer's digest or payload.

The per-offer deadline and expiry_rule are reported outside the immutable
header. Maximum queue age starts at enqueue time. Publication-date expiry applies only to confidently time-sensitive documents with known publication time and horizon (default hours: 24h, days: 7d, weeks: 28d). The earlier deadline wins. This is a hard cutoff rather than a continuous time-value score. A paused subscription still queues offers but cannot pull them until activated. Unacknowledged expired offers have delivery_state: expired; settled
transient payloads may later have access_state: expired even if ACKed.
Expiry is not revocation, and committed ACK replay does not require
retained payload bytes. At-least-once delivery is not exactly-once external
processing. The Git adapter verifies its remote delivery before ACK; the
downstream processor's cursor is independent.
