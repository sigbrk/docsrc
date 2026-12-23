# Installation and operation target

This guide specifies the intended installation experience; implementation and acceptance are tracked in [the implementation plan](../docs/IMPLEMENTATION.md).

## Defaults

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

Use `uv tool run --isolated --from "git+https://github.com/sigbrk/docsrc.git@obsidian-legacy-migration" doc --version` to inspect a preview build without replacing your installed tool. To choose an existing interpreter, use `--python /absolute/path/to/python3.12 --no-managed-python`. Developers can install from a checkout with `uv tool install .` or use an editable installation in a separate test environment. The checkout-free GitHub installation, explicit ref switching, and tool upgrade path are exercised by CI on macOS and Linux.

The CLI uses the host's native TLS trust store, with explicitly configured additional CAs allowed. SQLite is included with Python. Optional native extraction tools are installed only for selected capabilities. No separate database, container runtime or persistent process is needed.

`doc init` creates a private state directory in the platform-appropriate application state location, a SQLite registry and a Markdown library at `~/Documents/Docsrc` by default. The user may select another root using `--library`, including their Obsidian vault. Explicit installation paths support multiple independent libraries. Use one default collection (`reference`); create additional domain collections as needed in the same SQLite registry. No connectors or consumers enabled initially.

## Use locally

```sh
doc init
doc add URL
doc add /path/to/document.pdf
doc add /path/to/books --profile book
doc add /path/to/screenshots --profile tweet-screenshot
doc stage URL
doc review list
doc library list
doc get ...
```

The CLI opens the shared core directly when no service is running and exits after its operation. No idle scheduler or HTTP listener is necessary.

## Use as a service

Install the same CLI as a dedicated unprivileged service user; invoke its installed `doc` executable by absolute path from the service manager. Stop the service before updating its tool installation, then restart it against the same private state/library. No separate server package, shell activation or per-request environment setup is required. Native certificate updates are handled by the host trust store. 

`doc serve` starts the HTTP API and dashboard, defaulting to loopback and port 8765. The dashboard configures connectors, intervals, per-item admission, review, saved history, consumer subscriptions and operational state. Continuous polling and delivery occur only for explicitly enabled instances/subscriptions.

`doc serve` writes ongoing service logs to stderr, with colored levels and a bold service name on a terminal. Each line includes UTC time, severity, service, process ID and logger. Logs report startup, shutdown, connector failures and safe HTTP failure references. Configure your service manager to retain stderr as plain text or set `DARDATECH_LOG_FORMAT=json` for JSON Lines. Set `NO_COLOR=1` to disable terminal styling.

Local CLI commands route to the active service for the same installation. For trusted LAN access, explicitly select the server's private IPv4 interface, for example `doc serve --lan 192.168.1.50 --port 8765`, and connect to that HTTP address with a scoped credential. Loopback remains the default. LAN HTTP is unencrypted; use only a trusted network, with no public port forwarding. There is no mandatory domain or certificate setup. Named remote CLI profiles support bounded URL/image capture. For screenshots, the HTTP capture API or dashboard accepts one JPEG/PNG or other supported image per request and processes it on the server. Local directory processing remains a CLI capability. Generalized remote CLI file/directory uploads are post-MVP. See the [acquisition specification](../docs/ACQUISITION.md). A standard operating-system service manager is optional for continuous operation. Use one writer authority and local filesystem storage; do not share the active SQLite database through a network mount or sync directory.

## Collection placement and transfer

Initially biology and finance can share a Docsrc installation and subscribe independent backends to their authorized collections. Later deploy a separate Docsrc installation on each host; use the planned explicit verified collection bundle transfer to a fresh same-schema registry and managed library. Preserve collection/source/version/event IDs and state, pause work and fence the old authority before resuming at the new host, reprovision secrets and update only the migrated destination profile in each client. Do not manually copy active SQLite/WAL files or filter only the sources table. Use the offline transfer commands below. Multi-destination client profiles remain an implementation target; see [Design §6](../docs/DESIGN.md#6-collection-export-and-optional-delivery).

### Transfer procedure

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

## Maintenance

`doc status` and `doc doctor` check library/registry health, permissions, SQLite capabilities, free storage and optional extraction dependencies. Quiesce the installation for a verified coordinated backup using `doc backup BACKUP`; restore into a fresh target with `doc restore BACKUP --installation NEW_ROOT`. Reprovision secrets separately and keep external collection and delivery paused until reviewed. See the [design](../docs/DESIGN.md) for recovery and deletion guarantees.

These CLI examples describe the target behavior, not commands guaranteed to work before the corresponding implementation gates pass.

### Trusted access and remote capture destinations (U5c)

- `doc serve` starts localhost without credentials. `doc serve --auth required` enables tokens even on localhost.
- `doc serve --lan 192.168.1.50` requires credentials by default; add `--auth trusted` to explicitly permit credential-free access on the trusted private LAN. Anyone able to reach that listener then has full owner access through its dashboard. HTTP is unencrypted; never expose the port publicly.
- In Firefox Settings create a named profile, set the exact local/LAN server, grant the host and opt in to HTTP. Leave collection blank if only one is authorized. Leave token blank for trusted access; otherwise enter a collection capture token. Switch profiles in the popup. Reconcile pending requests before changing their destination.
- Remote CLI capture profiles live privately on the client; no local registry is required. Configure with `doc destinations connect local http://127.0.0.1:8765` (singleton auto-selected) or `doc --collection biology destinations connect biology http://192.168.1.50:8765 --allow-lan`. For token mode, supply `--token-env DOCSRC_BIOLOGY_TOKEN` and set that environment variable privately. The token itself is not saved. Use `doc --destination biology add --bookmark https://example.org/paper`, `stage URL`, or `add --profile image FILE.png` (one JPEG/PNG). Use `capture-status UUID`, `retry-remote`, or `discard-remote --confirm UUID` with the same `--destination`. `destinations list` shows pending request IDs, not payloads. To change the host after migration, reconcile pending work and explicitly use `destinations connect NAME ORIGIN --replace` with the required collection/auth options. No local fallback, arbitrary remote files or owner commands via capture profiles.

### Consumer subscriptions (U5d)

Create an independent consumer for the authorized collection: `doc --collection biology consumers create etiograph --backfill current` (or `from_now`). It starts paused. Use `consumers list` and `consumers resume SUBSCRIPTION_ID --revision 1`, or the Consumers dashboard page. On required-auth listeners issue an independent token with `consumers token SUBSCRIPTION_ID`; trusted localhost/LAN needs none. Use the [delivery API contract](../docs/DELIVERY.md) for consumer pulls, artifact verification, ACKs and withdrawal/delete notices. Each accepted version commits its delivery event with Save, and consumer availability never blocks saving. Pause subscriptions before collection transfer; event identities and ACKs travel, credentials do not. Consumer-owned copies are not remotely erased. Etiograph's direct research receiver passed its integration gate.


### Shell completion

After installing `doc`, enable tab completion once in your shell configuration (after any existing completion initialization). For zsh, add to `~/.zshrc`:

```sh
autoload -Uz compinit
compinit
eval "$(doc completion zsh)"
```

If your zsh framework already calls `compinit`, only add the last line after it. For Bash, add `eval "$(doc completion bash)"` to `~/.bashrc` (or the startup file sourced by your interactive Bash). Start a new shell or source the configuration. Complete commands, nested subcommands, options, option values and input paths with Tab. Local completion also suggests saved author keys, tags, named destinations and collection IDs; it reads only the selected installation, never retrieves documents, starts the service, or contacts remote hosts. A missing, busy or ambiguous local registry does not block ordinary command completion. Shell registration is explicit; installation never edits shell files.
