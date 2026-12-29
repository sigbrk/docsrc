# Native service contract

| Area | Default and exceptions | Example | Acceptance |
| --- | --- | --- | --- |
| Installation and upgrade | Install immutable code via uv, pin Git commits, back up mutable data first. Existing service managers retain their commands. Only explicit migrations change schemas. | `uv tool install --python 3.12 .` then `uv tool install --reinstall .` in a reviewed checkout | From an unrelated directory read an existing synthetic record after reinstall. Verify version using installed metadata and PEP 610 when present. |
| Runtime and configuration | One owner per installation. Keep private state outside tool and source, write atomically. Host controls listeners, paths and security. Browser edits routine settings with origin, scope, CSRF and revision checks. | `doc --installation "$HOME/prod/docsrc/state" serve --port 8766 --auth trusted` on loopback | A second writer fails. Stop, restart and confirm the same identity. CLI-only services may delegate supervision and logs to the host. |
| Diagnostics | Read-only status and doctor report process, storage/schema, scheduler, input and optional model separately. Use a local adapter for existing output. Include last success, age, wait reason and remedy. | `{"scheduler":"idle","pending":0,"inference":"disabled","last_success":null,"age_seconds":null,"reason":"no inputs"}` | Distinguish stopped, busy, blocked, stale, failed and unknown. Empty is healthy. A missing installation stays absent. No ACK, work or repair. |
| Credentials | Use native login or owner-only regular files (0600, parent 0700). Use host keychains where required. | `umask 077` before creating an installation | Check status, logs, URLs and argv for a synthetic secret. Fail closed on invalid authentication. |
| AI | Use dardatech_platform.codex_provider and codex_catalog for restricted Codex. Separate explicit approval and application-owned claims. Existing non-Codex providers retain local policy. | `parse_codex_model("codex:sample@low")` returns `("sample","low")` | Discovery does no inference. Reject tool events and unsupported effort. Never silently switch provider or repeat an ambiguous invocation. |
| UI | Pin dardatech/ui by HTTPS gitlink for shared dashboards. Serve only packaged assets including notices and fonts. Dedicated portals keep their own assets. | `git submodule update --init --recursive` | Verify installed HTTP assets, keyboard navigation, unavailable saved models and exact values on narrow screens. |
| Verification | Python 3.12, isolated dependencies, locked development, real installed commands and synthetic integrations. Platform tools may be dev-only. | `uv run --locked python -m dardatech_platform.conformance` | Run the capability map and local lifecycle tests. Separate fake provider, disposable and live evidence. |

Each application's platform.json maps command names and installation option position. Start may initialize, or a host manager may own start, stop and logs. Back up the complete installation with its matching database and credential recovery plan before upgrading. Never infer installed revisions from the working directory.

## macOS deployment layout

Standardize a single-user host on the following paths. These are deployment conventions, not hard-coded application state paths.

| Location | Purpose |
| --- | --- |
| `~/repos/<repository>` | Git checkouts for development, reviewed builds and maintenance; not production state |
| Homebrew installation prefix | System dependencies such as PostgreSQL and uv |
| uv tool environment and bin directory | Installed application code and entry points; pin reviewed commits |
| `~/prod/<service>/state/` | Persistent private application installation, configuration and runtime state |
| `~/prod/postgres/data/` | Native PostgreSQL cluster, including database configuration |
| `~/prod/postgres/logs/` | PostgreSQL service logs |
| `~/prod/backups/` | Private local backup staging, not the sole durable backup location |
| `~/Library/LaunchAgents/` | Optional per-user macOS startup, with logs and installation paths bound explicitly |

Pass an absolute installation path such as `$HOME/prod/<service>/state` with `--installation`. Replace `<service>` with the installed service name. Honor existing installations and custom paths; do not silently move, reinitialize or adopt mutable data to enforce this layout. Back up and verify the application/database identity before any intentional migration. Keep secrets in the system keychain or permission-restricted files such as libpq's standard `~/.pgpass`. Never commit production state.

Prefer one local PostgreSQL instance for services that require it, with dedicated databases and least-privilege roles per application. SQLite-based applications need not migrate to PostgreSQL. Initialize a custom cluster only if one does not already exist; do not start a second Homebrew default cluster on the same port. Keep database listeners private. Use database-aware backups, not a live filesystem copy of database files.

For private repositories, use an already-authorized Git SSH identity or a reviewed checkout; HTTPS does not use SSH keys. Install production tools independently of their checkout. For unattended operation use opt-in launchd supervision with absolute resolved executable/state paths, explicit configuration, bounded retries and database-readiness checks. Do not assume a login agent inherits interactive shell aliases, PATH or credentials. Never launch competing supervisors or couple an application's upgrade to unrelated running services.

## Service logs

Configure `dardatech_platform.service_logging.configure_service_logging` at each service entry point. Log to stderr or the existing private service log. Command results such as status and doctor keep their own output format. Text records show a UTC timestamp, severity, service, process ID, logger and message. Terminals highlight the severity and service name. Files and pipes receive plain text. Use `NO_COLOR=1` to disable styling or `DARDATECH_LOG_FORMAT=json` in the service environment for JSON Lines. Use `write_service_log` when displaying saved text logs so terminal styling never enters the log file.

Use INFO for lifecycle events and meaningful work, WARNING for recoverable failures, and ERROR for failed operations that need attention. Include safe reason codes and correlation IDs when available. Keep idle polls quiet. Use fixed messages and allowlisted values. The formatter records exception types and source locations without exception text or locals. Request URLs, document or patient data, tokens and third-party error bodies belong outside the service log. Access logging stays disabled by default. The existing service manager owns file placement, rotation and retention.

Verify by starting and stopping a disposable installation and provoking a recoverable failure. Check the timestamps and severity, then confirm that synthetic secret values stay out of both text and JSON output.
