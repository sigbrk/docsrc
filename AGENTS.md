# Working on Docsrc

Before edits read [core rules](docs/agent/core.md) and all relevant task instructions below. These files contain the continuing local requirements from the previous root instructions.

- [Access, delivery, admission, X and Firefox destinations](docs/agent/delivery.md)
- [CLI, parity gates, native installation, completion and restricted inference](docs/agent/extraction.md)
- [Independent actions, deletion, dashboard controls and classification forms](docs/agent/dashboard.md)
- [Review, notifications, viewport stability, metrics and queues](docs/agent/review.md)
- [Connector panels, source policy, progress and staging](docs/agent/connectors.md)
- [Firefox popup and settings](docs/agent/firefox.md)
- [Historical archival, quotas and deletion fences](docs/agent/history.md)

Preserve established commands, layouts, explicit migration, private credentials, collection isolation, single-writer and forwarding behavior. Use only disposable synthetic data. Inspect the original ingestor before changing extraction. The installed command remains doc. Never touch a running installation during development.

The dashboard serves the pinned vendor/dardatech-ui/assets distribution at the existing root routes. Initialize with `git submodule update --init --recursive`. Review the gitlink under src/docsrc/server/static/vendor and run the installed CLI and browser tests on updates.

<!-- BEGIN generated dardatech/platform -->
## Shared native conventions

Read [the pinned reference](docs/platform/native.md) for installation, diagnostics, AI and UI work. Inspect existing implementations first. Extend shared Python mechanisms upstream in dardatech/platform and browser controls in dardatech/ui. Test and push upstream first, update the full dependency pin or UI gitlink and lock, then run the consumer's integration tests. Keep prompts, permissions, sensitive data, schema, scheduling, transactions, consent and workflows local. Use synthetic fixtures and private disposable state. Exercise the installed CLI and service outside the checkout including restart and recovery. Do not deploy, send notifications or spend inference quota in tests. Keep credentials out of arguments, logs, fixtures and version control.

After changing the platform pin run `uv run --locked python -m dardatech_platform.guidance --update`. Check offline with `uv run --offline --locked python -m dardatech_platform.guidance --check` after sync. Never edit the generated section directly.
<!-- END generated dardatech/platform -->
