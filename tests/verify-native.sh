#!/bin/sh
set -eu
git submodule update --init --recursive
uv sync --locked
uv run --offline --locked python -m dardatech_platform.guidance --check
uv run --locked python -m dardatech_platform.conformance
uv build
uv run --locked python -m unittest discover -s tests
if [ -n "${CAPTURE_TEST_CHROMIUM:-}" ]; then uv run --locked python tests/browser_scroll.py; fi
